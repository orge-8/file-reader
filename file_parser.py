"""文件解析模块（自包含，无 AstrBot 依赖）

把各类文件解析为纯文本，供分块向量化使用。
参考 astrbot_plugin_file_reader_pro 的解析器设计，但改用可选依赖 + 优雅降级：
解析器缺库时不抛硬错误，而是返回可读提示，让插件整体仍可加载。

支持类型（SUPPORTED_EXTENSIONS）：
  文档:  pdf / docx / doc / rtf / odt
  表格:  xlsx / xls / ods / csv
  演示:  pptx / ppt / odp
  代码:  py java cpp c h hpp cs js ts css scss less php rb go rs swift kt scala sh bash ps1 bat cmd
  标记:  md markdown html htm xml json yaml yml
  配置:  ini cfg conf properties env toml
  其他:  sql txt log lock gitignore url webloc
"""
from __future__ import annotations

import codecs
import csv as _csv_mod
import io
import logging
import os
import re
import zipfile
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

_LOGGER = logging.getLogger(__name__)

# v1.5.0：音频扩展名/拒绝原因的单一来源在 fr_audio（异步解析，插件侧分派）。
# fr_audio 只在函数内部反向 import get_extension，顶层无循环依赖。
from fr_audio import AUDIO_EXTENSIONS, AUDIO_RECOGNIZED_UNSUPPORTED
from fr_video import VIDEO_EXTENSIONS, VIDEO_RECOGNIZED_UNSUPPORTED

# ─── 可选依赖（try-import，缺失则降级） ──────────────────────────
try:
    import chardet  # type: ignore
except ImportError:  # pragma: no cover
    chardet = None

try:
    from pdfminer.high_level import extract_text  # type: ignore
except ImportError:  # pragma: no cover
    extract_text = None

# v1.4.0：PDF 首选引擎（C 扩展，解析期间**释放 GIL**，且比 pdfminer 快约 2.5×）。
# 用宽口径 except：轮子/DLL 损坏时抛的是 OSError 而不是 ImportError，
# 一律按"不可用"降级到 pdfminer，不能因为装了半个包就让 PDF 彻底读不了。
try:
    import pypdfium2 as _pdfium  # type: ignore
except Exception:  # noqa: BLE001  pragma: no cover
    _pdfium = None


# ─── 解析预算的默认值（v1.11.5 收拢，唯一出处）────────────────────
# 这三个数字原来各写三处：模块常量、`set_parse_limits()`/`set_pdf_max_pages()` 的签名
# 默认值、plugin.py 里 pydantic Field 的 default。改一处漏两处不会报错，只会静默不一致
# （比如把文本上限调到 500 万，插件仍按 200 万注入），所以统一到这里，其余全部引用。
DEFAULT_MAX_TEXT_CHARS = 2_000_000
DEFAULT_MAX_UNCOMPRESSED_MB = 20
DEFAULT_PDF_MAX_PAGES = 500

# PDF 页数上限（v1.4.0）：由插件配置 reader.pdf_max_pages 注入，0 = 不限制。
# 放在模块级是因为解析函数签名要走 SUPPORTED_EXTENSIONS 的 `Callable[[str], str]`，
# 加参数会破坏扩展名分派表；插件侧用 set_pdf_max_pages() 同步。
_PDF_MAX_PAGES = DEFAULT_PDF_MAX_PAGES

# 扫描件 PDF 最多渲染几页送识别（v1.11.3）：由插件用 [image].max_images_per_file 注入。
# 0 = 不限制（退回按 pdf_max_pages 全渲染，即 v1.10.0 的旧行为）。
# 为什么要在渲染阶段就截断：一页一张 PNG 进内存是解析耗时的大头，渲染完再截断等于白干。
_PDF_SCAN_IMAGE_LIMIT = 0

# v1.6.0：解压/解析输出硬预算。GZ 与 ZIP 的实际读取成员共用一个累计上限；
# 非 PDF 文本在统一入口检查字符数。PDF 继续使用页数截断语义。
_MAX_UNCOMPRESSED_BYTES = DEFAULT_MAX_UNCOMPRESSED_MB * 1024 * 1024
_MAX_TEXT_CHARS = DEFAULT_MAX_TEXT_CHARS


def set_parse_limits(
    *,
    max_uncompressed_mb: int = DEFAULT_MAX_UNCOMPRESSED_MB,
    max_text_chars: int = DEFAULT_MAX_TEXT_CHARS,
) -> None:
    """由插件加载/热重载时注入解析预算（0 = 关闭对应预算）。"""
    global _MAX_UNCOMPRESSED_BYTES, _MAX_TEXT_CHARS
    _MAX_UNCOMPRESSED_BYTES = max(0, int(max_uncompressed_mb or 0)) * 1024 * 1024
    _MAX_TEXT_CHARS = max(0, int(max_text_chars or 0))


#: v2.0.1：流式读取 ZIP 成员的分块大小与硬顶缺省。
#: 不依赖 ZIP 头声明的 file_size（畸形包可以谎报成 1KB 却解压出 500MB）：
#: 每次只向 ZipExtFile 要一个 chunk，边读边累加，超限立刻停手。
_ZIP_STREAM_CHUNK = 64 * 1024
#: 媒体流式读取的兜底硬顶（字节）：仅在 sink.limit_bytes=0（配置不限）时生效，
#: 防止「把总量闸门关掉」后旧式 fh.read() 的无上限内存占用重演。
_MEDIA_STREAM_HARD_CAP_BYTES = 500 * 1024 * 1024


class _ZipStreamLimitExceeded(Exception):
    """流式读取 ZIP 成员时超过字节上限（v2.0.1）。"""

    def __init__(self, actual: int) -> None:
        super().__init__(f"stream limit exceeded: {actual}")
        self.actual = actual


def _read_zip_member_bounded(fh: Any, limit: Optional[int]) -> bytes:
    """分块读 zip 成员，并把累计字节实时卡在 limit 以内（v2.0.1）。

    `limit` 为 `None` 表示不限制（调用方负责兜底硬顶）；`0` 表示**一个字节都不许读**
    （预算刚好用满）。超限时抛 `_ZipStreamLimitExceeded`，已读到的字节不返回——防止
    调用方把半截内容当成完整成员。
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = fh.read(_ZIP_STREAM_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if limit is not None and total > limit:
            raise _ZipStreamLimitExceeded(total)
        chunks.append(chunk)
    return b"".join(chunks)


class _ZipBudget:
    """ZIP 实际读取成员的累计预算；只统计被读取的正文/XML，不计图片等媒体。"""

    def __init__(self, label: str = "ZIP") -> None:
        self.label = label
        self.used = 0
        self.limit = _MAX_UNCOMPRESSED_BYTES

    def read(self, zf, name: str) -> bytes:
        info = zf.getinfo(name)
        declared = int(getattr(info, "file_size", 0) or 0)
        if self.limit and declared > self.limit:
            raise RuntimeError(
                f"{self.label} 成员 {name} 解压后约 {declared / 1024 / 1024:.1f}MB，"
                f"超过上限 {self.limit / 1024 / 1024:.0f}MB（reader.max_uncompressed_mb）"
            )
        # v2.0.1：声明大小只做「明显超标」的快速拒绝，不能作为唯一防线——
        # 畸形包可以把头部 file_size 写成 1KB 却解压出几百 MB。真正兜底的是
        # 分块读取 + 实时累计（与 _read_gz 同一套口径）。
        remaining = (self.limit - self.used) if self.limit else None
        with zf.open(name) as fh:
            try:
                data = _read_zip_member_bounded(fh, remaining)
            except _ZipStreamLimitExceeded:
                raise RuntimeError(
                    f"{self.label} 实际读取成员累计超过上限 {self.limit} 字节"
                    "（reader.max_uncompressed_mb）"
                ) from None
        if self.limit and self.used + len(data) > self.limit:
            raise RuntimeError(
                f"{self.label} 实际读取成员累计 {self.used + len(data)} 字节，"
                f"超过上限 {self.limit} 字节（reader.max_uncompressed_mb）"
            )
        self.used += len(data)
        return data


# 解析提示（v1.4.0）：解析器需要回话给调用方的内容（如"PDF 已截取前 N 页"）。
# 用 ContextVar 而不是返回值：`asyncio.to_thread` 会复制当前上下文，
# 所以事件循环里 with 住的列表在工作线程里同样可见，且并发文件互不串台。
_PARSE_NOTES: ContextVar[Optional[list]] = ContextVar("file_parser_notes", default=None)


def set_pdf_max_pages(pages: int) -> None:
    """设置 PDF 解析页数上限（0 或负数 = 不限制）。由插件在加载/热重载时同步。"""
    global _PDF_MAX_PAGES
    try:
        _PDF_MAX_PAGES = max(0, int(pages or 0))
    except (TypeError, ValueError):
        _PDF_MAX_PAGES = DEFAULT_PDF_MAX_PAGES


def set_pdf_scan_image_limit(images: int) -> None:
    """设置扫描件 PDF 最多渲染几页送识别（0 = 不限制，按 pdf_max_pages）。

    v1.11.3：真机 11-29 16:11——一份 166 页扫描件把 166 页全渲染成 PNG 进内存，
    最后只有 `[image].max_images_per_file`（默认 8）张被送 VLM，其余 158 张直接丢弃。
    渲染是 `解析=27.39s` 的大头，等于白干；而日志还写着「已按图片识别前 166 页」，
    把「渲染页数」冒充成「识别页数」，模型据此以为读完了整本。
    把张数上限提前到渲染阶段，既省掉无效渲染，也让提示文案能说实话。
    由插件在加载/热重载时用 `[image].max_images_per_file` 同步。
    """
    global _PDF_SCAN_IMAGE_LIMIT
    try:
        _PDF_SCAN_IMAGE_LIMIT = max(0, int(images or 0))
    except (TypeError, ValueError):
        _PDF_SCAN_IMAGE_LIMIT = 0


def get_pdf_scan_image_limit() -> int:
    """当前扫描件渲染页数上限（0 = 不限制）。"""
    return _PDF_SCAN_IMAGE_LIMIT


def _scan_page_limit(total: int, max_pages: int, image_limit: int) -> int:
    """扫描件最多渲染几页：先受 pdf_max_pages，再受单文件图片张数上限。"""
    limit = total if max_pages <= 0 else min(total, max_pages)
    if image_limit > 0:
        limit = min(limit, image_limit)
    return max(0, limit)


def _scan_limit_note(total: int, rendered: int, image_limit: int, max_pages: int) -> str:
    """扫描件被截断时的提示文案（v1.11.3）。

    必须同时给出三个数：总页数、实际送识别的页数、上限来自哪一条配置。
    旧文案把 `rendered`（渲染页数）写成「已按图片识别前 N 页」，而真正的张数上限
    在 fr_image 里才生效——真机 166 页扫描件只识别 8 页，日志却说识别了 166 页。
    """
    if max_pages > 0 and max_pages < total and (image_limit <= 0 or max_pages <= image_limit):
        why = f"reader.pdf_max_pages={max_pages}"
    elif image_limit > 0 and image_limit < total:
        why = f"单文件图片上限 {image_limit} 张（[image].max_images_per_file）"
    else:
        why = "媒体总量上限"
    return (
        f"PDF 共 {total} 页（扫描件/无文字），已渲染前 {rendered} 页送识别，"
        f"其余未识别（上限来自{why}）"
    )


@contextmanager
def collect_parse_notes(notes: list) -> Iterator[None]:
    """收集本次解析的提示信息（线程安全）。

    用法：`with collect_parse_notes(buf): text = await asyncio.to_thread(read_any_file_to_text, p, n)`。
    """
    token = _PARSE_NOTES.set(notes)
    try:
        yield
    finally:
        _PARSE_NOTES.reset(token)


def _note(notes: Optional[list], text: str) -> None:
    """写一条解析提示：显式传入的列表优先，否则落到当前上下文的收集器。"""
    sink = notes if notes is not None else _PARSE_NOTES.get()
    if sink is not None:
        sink.append(text)


# ─── v1.10.0：媒体（图片）抽取旁路 ────────────────────────────────
# 为什么用 ContextVar 而不是改返回值/签名：
# `SUPPORTED_EXTENSIONS` 的表类型是 `Callable[[str], str]`（同步、只返回字符串），
# 整个分派表都依赖这个签名。图片字节必须走**旁路**，不能改签名——那会破坏分派表。
# 这里复刻 `collect_parse_notes` 的既有模式：`asyncio.to_thread` 会复制当前 context，
# 所以在事件循环里 with 住的容器，在工作线程里的解析器同样可见，且并发文件互不串台。

@dataclass
class MediaCollector:
    """一次解析中收集到的媒体。仅收集**字节 + 来源标注**，不做识别。

    `used_bytes` 单独记账，不复用 `_ZipBudget`：后者注释明确写着
    「只统计被读取的正文/XML，不计图片等媒体」。若让媒体挤进同一个池子，
    一份正文很小的 docx 会因为内含大图而在解析中途被拒绝，正文与图片互相拖累。
    """

    images: list = field(default_factory=list)
    used_bytes: int = 0
    limit_bytes: int = 0  # 0 = 不限制
    skipped: list = field(default_factory=list)  # [(来源, 原因)]

    def add(self, data: bytes, ext: str, origin: str) -> bool:
        """登记一张图；超出媒体预算返回 False 并记原因。"""
        if self.limit_bytes and self.used_bytes + len(data) > self.limit_bytes:
            self.skipped.append(
                (origin, f"媒体总量超上限 {self.limit_bytes / 1024 / 1024:.0f}MB")
            )
            return False
        # 延迟导入：file_parser 不依赖 fr_image（保持解析层独立可测），
        # 但 ExtractedImage 是共享的数据结构，用同一个类避免两处定义漂移。
        from fr_image import ExtractedImage

        self.images.append(
            ExtractedImage(data=data, fmt=_normalize_media_ext(ext), origin=origin, index=len(self.images))
        )
        self.used_bytes += len(data)
        return True


#: 抽取时认识的媒体扩展名（含明确不支持的，交给 fr_image 的 filter_reason 判）。
#: 只收**可能会出现在 Office 包里的**，避免把 zip 里任意文件都当图试。
_MEDIA_EXTS: frozenset = frozenset(
    {"png", "jpg", "jpeg", "jpe", "jfif", "gif", "bmp", "webp", "tif", "tiff",
     "emf", "wmf", "svg", "ico", "heic", "heif", "avif"}
)

_MEDIA_DIR_PATTERNS: dict[str, tuple[str, ...]] = {
    "docx": ("word/media/",),
    "pptx": ("ppt/media/",),
    "xlsx": ("xl/media/",),
    "odt": ("Pictures/",),
    "odp": ("Pictures/",),
    "ods": ("Pictures/",),
}

_MEDIA_PRESENT: ContextVar[Optional[MediaCollector]] = ContextVar(
    "file_parser_media", default=None
)


def _normalize_media_ext(ext: str) -> str:
    """扩展名规范化：`jpg`→`jpeg` 等由 fr_image 负责语义，这里只做小写与去点。"""
    return str(ext or "").lstrip(".").lower()


@contextmanager
def collect_media(collector: MediaCollector) -> Iterator[None]:
    """在当前上下文登记媒体收集器。

    用法：
        box = MediaCollector(limit_bytes=...)
        with collect_media(box):
            text = await asyncio.to_thread(read_any_file_to_text, path, name)
        images = box.images
    """
    token = _MEDIA_PRESENT.set(collector)
    try:
        yield
    finally:
        _MEDIA_PRESENT.reset(token)


def _media_sink() -> Optional[MediaCollector]:
    return _MEDIA_PRESENT.get()


def _media_read_budget(sink: Any) -> int:
    """单张媒体流式读取可用字节数（v2.0.1）。

    有总量预算时 = 剩余预算（sink.limit_bytes - used_bytes）；
    配成 0（不限）时退回 `_MEDIA_STREAM_HARD_CAP_BYTES` 硬顶，
    绝不让「关了闸门」变成无上限内存读取。
    """
    if sink.limit_bytes:
        return max(0, int(sink.limit_bytes) - int(sink.used_bytes))
    return _MEDIA_STREAM_HARD_CAP_BYTES


def _read_zip_media_member(zf: Any, name: str, sink: Any) -> tuple[bytes, str]:
    """流式读取 zip 成员作为媒体（v2.0.1）：返回 (bytes, 失败原因)。

    与旧版 `fh.read()` 的差别：不信任 ZIP 头的 file_size，按剩余预算分块读、
    实时累加；超限立刻停手并返回原因（调用方记入 sink.skipped），不把半截图塞进收集器。
    """
    budget = _media_read_budget(sink)
    with zf.open(name) as fh:
        try:
            data = _read_zip_member_bounded(fh, budget)
        except _ZipStreamLimitExceeded:
            # 原因说明「实际解压超过剩余预算/硬顶」：头部声明可能造假，必须按实际字节说话
            if sink.limit_bytes:
                return b"", (
                    f"实际解压后超过剩余媒体预算 {sink.limit_bytes / 1024 / 1024:.0f}MB"
                    "（ZIP 头声明大小与实际不符）"
                )
            return b"", (
                f"实际解压后超过兜底硬顶 {_MEDIA_STREAM_HARD_CAP_BYTES / 1024 / 1024:.0f}MB"
                "（media_total_budget=0 不限，仍受此硬顶约束）"
            )
    return data, ""


def _collect_media_from_zip(
    zf: Any, names: list[str], kind: str, budget_label: str
) -> None:
    """从 OOXML/ODF 包里抽 media 目录下的图片（不参与 `_ZipBudget` 的正文预算）。

    图片**按需逐个解压**：用 `zf.open` 流式读到内存后立即交给收集器，
    不在内存里同时持有全部图片。媒体总量由 `MediaCollector.limit_bytes` 控。
    v2.0.1：流式分块读取（`_read_zip_media_member`），声明大小只做快速预检。
    """
    sink = _media_sink()
    if sink is None:
        return
    prefixes = _MEDIA_DIR_PATTERNS.get(kind, ())
    if not prefixes:
        return
    for name in sorted(names):
        if not any(name.startswith(p) for p in prefixes):
            continue
        ext = _normalize_media_ext(name.rsplit(".", 1)[-1] if "." in name else "")
        if ext not in _MEDIA_EXTS:
            continue
        info = zf.getinfo(name)
        declared = int(getattr(info, "file_size", 0) or 0)
        # 先按声明大小预检：避免「声明 500MB」的压缩炸弹被真的读进内存再判超限
        if sink.limit_bytes and sink.used_bytes + declared > sink.limit_bytes:
            sink.skipped.append(
                (name, f"声明大小 {declared / 1024 / 1024:.1f}MB，媒体总量将超上限"
                       f" {sink.limit_bytes / 1024 / 1024:.0f}MB")
            )
            continue
        try:
            data, reason = _read_zip_media_member(zf, name, sink)
        except (zipfile.BadZipFile, KeyError, OSError) as e:
            sink.skipped.append((name, f"读取失败：{type(e).__name__}"))
            continue
        if reason:
            sink.skipped.append((name, reason))
            continue
        sink.add(data, ext, name)


def pdf_engine_available() -> tuple[bool, bool]:
    """(pypdfium2 可用, pdfminer 可用)，供自检与状态命令使用。"""
    return (_pdfium is not None, extract_text is not None)

try:
    import docx2txt  # type: ignore
except ImportError:  # pragma: no cover
    docx2txt = None

try:
    import pandas as pd  # type: ignore
except ImportError:  # pragma: no cover
    pd = None

try:
    from pptx import Presentation  # type: ignore
except ImportError:  # pragma: no cover
    Presentation = None


# ─── 扩展名 → 处理函数映射 ────────────────────────────────────────
# Office 开放格式（docx / xlsx / pptx）本质是 zip 包 + XML，用标准库 zipfile /
# ElementTree 就能零依赖解析——插件跑在 MaiBot 的独立子进程里，装第三方库必须先
# 找准那个进程用的 python.exe，成本高还容易装错环境。策略：标准库优先（本地与
# 真机行为一致，便于排障）→ 失败或结果为空时退回第三方库兜底。

_NS_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_NS_S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"

# _parse_xml 兜底分支的替换正则（模块级预编译，v1.1.0）
_RE_XML_PREFIX_TAG = re.compile(r"<(/?)([A-Za-z0-9]+):")
_RE_XML_NS_DECL = re.compile(r'xmlns:[A-Za-z0-9]+="[^"]*"')
_RE_XML_PREFIX_ATTR = re.compile(r"\s([A-Za-z0-9]+):([A-Za-z0-9]+)=")


def _docx_from_zip(path: str) -> str:
    """标准库解析 docx：按段落 <w:p> 收集 <w:t> 文本，制表/换行转字符。"""
    import zipfile
    import xml.etree.ElementTree as ET

    w = f"{{{_NS_W}}}"
    out: list[str] = []
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        budget = _ZipBudget("DOCX")
        # v1.10.0：媒体旁路抽取（图片不参与上面的正文预算，见 MediaCollector 说明）
        _collect_media_from_zip(zf, names, "docx", "DOCX")
        parts = [n for n in names if n == "word/document.xml"]
        # 页眉页脚作为补充内容
        parts += sorted(n for n in names if n.startswith("word/header") or n.startswith("word/footer"))
        if not parts:
            raise RuntimeError("找不到 word/document.xml，可能不是有效的 docx")
        for name in parts:
            root = _parse_xml(budget.read(zf, name))
            for para in root.iter(w + "p"):
                buf: list[str] = []
                for node in para.iter():
                    if node.tag == w + "t":
                        buf.append(node.text or "")
                    elif node.tag == w + "tab":
                        buf.append("\t")
                    elif node.tag in (w + "br", w + "cr"):
                        buf.append("\n")
                line = "".join(buf).strip()
                if line:
                    out.append(line)
    return "\n".join(out)


def _ooxml_slide_or_sheet_order(name: str) -> int:
    """'xl/worksheets/sheet3.xml' / 'ppt/slides/slide12.xml' → 序号。"""
    m = re.search(r"(\d+)\.xml$", name)
    return int(m.group(1)) if m else 0


def _xlsx_col_index(ref: str) -> int:
    """单元格引用 'AB12' → 列序号（0 基）；解析不出时返回大数保持原顺序。"""
    n = 0
    for ch in ref:
        if ch.isalpha():
            n = n * 26 + (ord(ch.upper()) - 64)
        else:
            break
    return n - 1 if n else 10**6


def _xlsx_from_zip(path: str) -> str:
    """标准库解析 xlsx：sharedStrings + worksheets，按行制表符拼接。"""
    import zipfile
    import xml.etree.ElementTree as ET

    s = f"{{{_NS_S}}}"
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        budget = _ZipBudget("XLSX")
        # v1.10.0：媒体旁路（表格里图片较少，总量仍受 MediaCollector 约束）
        _collect_media_from_zip(zf, names, "xlsx", "XLSX")

        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            root = _parse_xml(budget.read(zf, "xl/sharedStrings.xml"))
            for si in root.iter(s + "si"):
                shared.append("".join(t.text or "" for t in si.iter(s + "t")))

        sheet_titles: list[str] = []
        if "xl/workbook.xml" in names:
            wb = _parse_xml(budget.read(zf, "xl/workbook.xml"))
            sheet_titles = [str(sh.get("name") or "") for sh in wb.iter(s + "sheet")]

        sheets = sorted(
            (n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")),
            key=_ooxml_slide_or_sheet_order,
        )
        if not sheets:
            raise RuntimeError("找不到工作表，可能不是有效的 xlsx")

        blocks: list[str] = []
        for i, sheet in enumerate(sheets):
            root = _parse_xml(budget.read(zf, sheet))
            rows: list[str] = []
            for row in root.iter(s + "row"):
                cells: list[tuple[int, str]] = []
                for c in row.iter(s + "c"):
                    ctype = c.get("t")
                    if ctype == "s":  # 共享字符串索引
                        v = c.find(s + "v")
                        try:
                            val = shared[int(v.text)] if v is not None and v.text else ""
                        except (ValueError, IndexError):
                            val = ""
                    elif ctype == "inlineStr":
                        is_el = c.find(s + "is")
                        val = "".join(x.text or "" for x in is_el.iter(s + "t")) if is_el is not None else ""
                    else:
                        v = c.find(s + "v")
                        val = v.text if v is not None and v.text is not None else ""
                    cells.append((_xlsx_col_index(str(c.get("r") or "")), val))
                if cells:
                    cells.sort(key=lambda x: x[0])
                    rows.append("\t".join(v for _, v in cells))
            if rows:
                title = sheet_titles[i] if i < len(sheet_titles) and sheet_titles[i] else f"Sheet{i + 1}"
                blocks.append(f"=== {title} ===\n" + "\n".join(rows))
    return "\n\n".join(blocks)


def _pptx_from_zip(path: str) -> str:
    """标准库解析 pptx：按幻灯片顺序收集 <a:p> 段落文本。"""
    import zipfile
    import xml.etree.ElementTree as ET

    a = f"{{{_NS_A}}}"
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        slides = [n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)]
        slides.sort(key=_ooxml_slide_or_sheet_order)
        if not slides:
            raise RuntimeError("找不到幻灯片，可能不是有效的 pptx")
        out: list[str] = []
        budget = _ZipBudget("PPTX")
        # v1.10.0：媒体旁路。ppt/media 按 slide 序号排序抽取，
        # 首期不做 rels 对齐（D3 裁决：图片描述统一附在正文之后）。
        _collect_media_from_zip(zf, names, "pptx", "PPTX")
        for i, name in enumerate(slides, 1):
            root = _parse_xml(budget.read(zf, name))
            texts: list[str] = []
            for para in root.iter(a + "p"):
                line = "".join(t.text or "" for t in para.iter(a + "t")).strip()
                if line:
                    texts.append(line)
            if texts:
                out.append(f"=== 幻灯片 {i} ===\n" + "\n".join(texts))
    return "\n\n".join(out)


def _parse_xml(data: bytes) -> "ET.Element":
    """容错解析 OOXML 内的 XML：r: 等前缀未声明时退化为本地名匹配。"""
    import xml.etree.ElementTree as ET

    try:
        return ET.fromstring(data)
    except ET.ParseError:
        # 部分 OOXML 写入器会引用 r: / mc: 等前缀却不声明；去掉所有前缀后重试
        text = data.decode("utf-8", errors="replace")
        text = _RE_XML_PREFIX_TAG.sub(r"<\1\2_", text)  # <r:id> → <r_id>，避免 unbound prefix
        text = _RE_XML_NS_DECL.sub("", text)
        text = _RE_XML_PREFIX_ATTR.sub(r" \1_\2=", text)  # 属性 r:id → r_id
        return ET.fromstring(text)


def _parse_office(stdlib_fn: Callable[[str], str], third_party: Optional[Callable[[str], str]], label: str, path: str) -> str:
    """Office 解析：标准库优先，第三方库兜底，都失败给出可操作提示。"""
    errors: list[str] = []
    try:
        text = stdlib_fn(path)
        if text and text.strip():
            return text
        errors.append("标准库解析结果为空")
    except Exception as e:  # noqa: BLE001
        errors.append(f"标准库解析失败({type(e).__name__}: {e})")
    if third_party is not None:
        try:
            text = third_party(path)
            if text and text.strip():
                return text
            errors.append("第三方库解析结果为空")
        except Exception as e:  # noqa: BLE001
            errors.append(f"第三方库解析失败({type(e).__name__}: {e})")
    raise RuntimeError(f"{label} 解析失败：{'；'.join(errors)}。文件可能是加密/损坏/纯图片扫描件")


def _pd_read_excel_all(path: str) -> str:
    """pandas 兜底：读全部 sheet。"""
    sheets = pd.read_excel(path, sheet_name=None)
    parts = []
    for name, df in sheets.items():
        parts.append(f"=== {name} ===\n{df.to_string(index=False)}")
    return "\n\n".join(parts)


# ─── v1.3.0 新增格式（全部零依赖） ──────────────────────────────
# ODF 家族（odt/ods/odp）此前是**假支持**：odt 走 _read_txt 读成 zip 乱码、
# ods 走 pandas、odp 走 pptx 解析器（结构完全不同，必然失败）。这里用 zipfile +
# ElementTree 直解，与其它 OOXML 解析器同一套路。
_NS_ODF_TEXT = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
_NS_ODF_TABLE = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
_NS_ODF_DRAW = "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
_NS_ODF_OFFICE = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"

# 老二进制 Office（doc/xls/ppt）的 OLE 复合文档魔数
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _is_ole(path: str) -> bool:
    """是否 OLE 复合文档（旧版二进制 Office）。"""
    try:
        with open(path, "rb") as f:
            return f.read(8) == _OLE_MAGIC
    except OSError:
        return False


def _odf_collect(node, t: str, buf: list[str]) -> None:
    """递归收集文本：tab → \\t，line-break → \\n，s（空格）按 c 属性展开。

    递归而不是 `node.iter()`：ElementTree 把「标签之间的文字」放在 `.text` / `.tail`，
    只遍历子孙会漏掉节点自身的 text（`<text:p>正文</text:p>` 的文字就在 p.text 上）。
    """
    if node.text:
        buf.append(node.text)
    for child in node:
        tag = child.tag
        if tag == t + "tab":
            buf.append("\t")
        elif tag == t + "line-break":
            buf.append("\n")
        elif tag == t + "s":
            try:
                buf.append(" " * max(1, int(child.get(t + "c") or 1)))
            except (TypeError, ValueError):
                buf.append(" ")
        else:
            _odf_collect(child, t, buf)
        if child.tail:
            buf.append(child.tail)


def _odf_para_text(node, t: str) -> str:
    """ODF 段落 → 纯文本。"""
    buf: list[str] = []
    _odf_collect(node, t, buf)
    return "".join(buf).strip()


def _odf_from_zip(path: str, kind: str) -> str:
    """标准库解析 ODF：content.xml 一个文件就装下了正文、表格与幻灯片。"""
    import zipfile

    t = "{%s}" % _NS_ODF_TEXT
    tb = "{%s}" % _NS_ODF_TABLE
    dr = "{%s}" % _NS_ODF_DRAW
    of = "{%s}" % _NS_ODF_OFFICE

    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        if "content.xml" not in names:
            raise RuntimeError("找不到 content.xml，可能不是有效的 ODF 文件")
        budget = _ZipBudget("ODF")
        root = _parse_xml(budget.read(zf, "content.xml"))

    if kind == "ods":
        blocks: list[str] = []
        for table in root.iter(tb + "table"):
            title = table.get(tb + "name") or ""
            rows: list[str] = []
            for row in table.iter(tb + "table-row"):
                cells: list[str] = []
                for cell in row.iter(tb + "table-cell"):
                    txt = " ".join(_odf_para_text(p, t) for p in cell.iter(t + "p")).strip()
                    if not txt:
                        val = cell.get(of + "value")
                        txt = "" if val is None else str(val)
                    cells.append(txt)
                if any(cells):
                    rows.append("\t".join(cells))
            if rows:
                blocks.append(f"=== {title or 'Sheet'} ===\n" + "\n".join(rows))
        if not blocks:
            raise RuntimeError("ODS 里没有可读取的表格内容（可能是空的或纯图片）")
        return "\n\n".join(blocks)

    if kind == "odp":
        out: list[str] = []
        for i, page in enumerate(root.iter(dr + "page"), 1):
            texts = [
                line
                for line in (_odf_para_text(p, t) for p in page.iter(t + "p"))
                if line
            ]
            if texts:
                out.append(f"=== 幻灯片 {i} ===\n" + "\n".join(texts))
        if not out:
            raise RuntimeError("ODP 里没有可读取的文本（可能是纯图片幻灯片）")
        return "\n\n".join(out)

    # odt：段落/标题按文档顺序；表格单独成块（表格内的段落不再重复输出）
    inside_table = set()
    for cell in root.iter(tb + "table-cell"):
        for p in cell.iter(t + "p"):
            inside_table.add(id(p))
    lines: list[str] = []
    for node in root.iter():
        if node.tag in (t + "h", t + "p") and id(node) not in inside_table:
            line = _odf_para_text(node, t)
            if line:
                lines.append(line)
    for table in root.iter(tb + "table"):
        rows = []
        for row in table.iter(tb + "table-row"):
            cells = []
            for cell in row.iter(tb + "table-cell"):
                txt = " ".join(_odf_para_text(p, t) for p in cell.iter(t + "p")).strip()
                if not txt:
                    val = cell.get(of + "value")
                    txt = "" if val is None else str(val)
                cells.append(txt)
            if any(cells):
                rows.append("\t".join(cells))
        if rows:
            lines.append("\n".join(rows))
    if not lines:
        raise RuntimeError("ODT 里没有可读取的文本（可能是加密、损坏或纯图片）")
    return "\n".join(lines)


class _TextHTMLParser(HTMLParser):
    """HTML → 文本：跳过 script/style/noscript/svg，块级标签补换行。"""

    _SKIP = {"script", "style", "noscript", "svg", "head"}
    _BLOCK = {"p", "div", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "table"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):  # noqa: D102
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):  # noqa: D102
        if tag in self._SKIP:
            if self._skip_depth:
                self._skip_depth -= 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):  # noqa: D102
        if not self._skip_depth and data.strip():
            self.parts.append(data.strip())


def _html_to_text(raw: str) -> str:
    """HTML 去标签。script/style 内容不得进入上下文（占 token 且毫无信息）。"""
    parser = _TextHTMLParser()
    try:
        parser.feed(raw)
        parser.close()
    except Exception:  # noqa: BLE001  畸形 HTML 退回粗暴去标签
        return re.sub(r"<[^>]+>", " ", raw)
    text = "".join(parser.parts)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n\s*", "\n\n", text)
    return text.strip()


def _read_html(path: str) -> str:
    """html/htm：此前按原文入库，脚本与样式会吃掉大量 token。"""
    text = _html_to_text(_read_txt(path))
    if not text.strip():
        raise RuntimeError("HTML 里没有可读取的正文（可能是纯脚本页面）")
    return text


def _read_epub(path: str) -> str:
    """epub：container.xml → OPF spine 顺序 → XHTML 去标签。"""
    import zipfile

    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        budget = _ZipBudget("EPUB")
        opf_path = None
        if "META-INF/container.xml" in names:
            root = _parse_xml(budget.read(zf, "META-INF/container.xml"))
            for node in root.iter():
                if str(node.tag).endswith("rootfile"):
                    opf_path = node.get("full-path")
                    break
        if not opf_path:
            opf_path = next((n for n in names if n.endswith(".opf")), None)
        if not opf_path:
            raise RuntimeError("找不到 OPF 描述文件，可能不是有效的 epub")

        opf_root = _parse_xml(budget.read(zf, opf_path))

        base = opf_path.rsplit("/", 1)[0] + "/" if "/" in opf_path else ""

        manifest: dict[str, tuple[str, str]] = {}
        for node in opf_root.iter():
            if str(node.tag).endswith("item"):
                manifest[node.get("id") or ""] = (node.get("href") or "", node.get("media-type") or "")
        spine: list[tuple[str, str]] = []
        for node in opf_root.iter():
            if str(node.tag).endswith("itemref"):
                item = manifest.get(node.get("idref") or "")
                if item:
                    spine.append(item)
        if not spine:
            spine = [v for v in manifest.values() if "html" in v[1] or v[0].endswith((".xhtml", ".html"))]

        out: list[str] = []
        total = 0
        for href, _mt in spine:
            if len(out) >= 200 or total > 2_000_000:  # 上限：文档 200 个 / 正文 200 万字
                break
            target = (base + href if base else href).split("#")[0]
            if target not in names:
                tail = href.split("/")[-1]
                target = next((n for n in names if n.endswith(tail)), "")
                if not target:
                    continue
            try:
                text = _html_to_text(budget.read(zf, target).decode("utf-8", errors="replace"))
            except Exception:  # noqa: BLE001
                continue
            if text.strip():
                out.append(text)
                total += len(text)
        if not out:
            raise RuntimeError("epub 里没有可读取的正文（可能是加密或异常结构）")
        return "\n\n".join(out)


def _read_ipynb(path: str) -> str:
    """ipynb：此前按 JSON 原文入库，outputs 里的 base64 图片会把分块撑爆。"""
    import json

    try:
        data = json.loads(_read_txt(path))
    except json.JSONDecodeError as e:
        raise RuntimeError(f"ipynb 不是合法 JSON：{e}") from e
    cells = data.get("cells") or []
    out: list[str] = []
    for cell in cells:
        if not isinstance(cell, dict):
            continue
        src = cell.get("source") or []
        text = "".join(src) if isinstance(src, list) else str(src)
        if not text.strip():
            continue  # 跳过 outputs：base64 图片/HTML 表格对检索是纯噪音
        tag = "[code]" if cell.get("cell_type") == "code" else "[md]"
        out.append(f"{tag} {text.strip()}")
    if not out:
        raise RuntimeError("ipynb 里没有单元格内容")
    return "\n\n".join(out)


def _read_eml(path: str) -> str:
    """eml：优先 text/plain，回退 html 去标签。"""
    import email
    from email import policy

    try:
        raw = Path(path).read_bytes()
    except OSError as e:
        raise RuntimeError(f"读取邮件失败：{e}") from e
    if len(raw) > 20 * 1024 * 1024:
        raise RuntimeError("邮件超过 20MB，已跳过")
    msg = email.message_from_bytes(raw, policy=policy.default)
    subject = str(msg.get("Subject") or "")
    body_plain = ""
    body_html = ""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_maintype() != "text":
                continue
            try:
                content = part.get_content()
            except Exception:  # noqa: BLE001
                continue
            if part.get_content_subtype() == "plain" and not body_plain:
                body_plain = str(content)
            elif part.get_content_subtype() == "html" and not body_html:
                body_html = str(content)
    else:
        try:
            content = str(msg.get_content())
        except Exception:  # noqa: BLE001
            content = ""
        if msg.get_content_subtype() == "html":
            body_html = content
        else:
            body_plain = content
    body = body_plain.strip() or _html_to_text(body_html).strip()
    if not body:
        raise RuntimeError("邮件里没有可读取的正文")
    return (f"主题：{subject}\n\n{body}" if subject else body)


def _read_gz(path: str) -> str:
    """gz：解压到临时文件，按内层扩展名递归解析（v1.6.0 实测累计解压上限）。"""
    import gzip
    import tempfile

    inner = Path(path).name
    if inner.lower().endswith(".gz"):
        inner = inner[:-3]
    fd, tmp_path = tempfile.mkstemp(suffix=Path(inner).suffix or "")
    written = 0
    try:
        with os.fdopen(fd, "wb") as out_f:
            with gzip.open(path, "rb") as src:
                while True:
                    chunk = src.read(1024 * 256)
                    if not chunk:
                        break
                    written += len(chunk)
                    if _MAX_UNCOMPRESSED_BYTES and written > _MAX_UNCOMPRESSED_BYTES:
                        raise RuntimeError(
                            f"gzip 解压后超过 {_MAX_UNCOMPRESSED_BYTES / 1024 / 1024:.0f}MB "
                            "上限（reader.max_uncompressed_mb），已拒绝以防止压缩炸弹"
                        )
                    out_f.write(chunk)
        # v1.10.0：内层是图片时不走同步解析入口（那里对图片一律拒绝），
        # 改为交媒体旁路——否则「shot.png.gz」会得到一句「这是图片文件，请直接发」，
        # 而用户明明已经把它发过来了。没有收集器（图片通道关闭）时保持旧行为：
        # 明确拒绝并给可操作提示，不静默失败。
        if get_extension(inner) in IMAGE_EXTENSIONS:
            sink = _media_sink()
            if sink is not None:
                with open(tmp_path, "rb") as inner_f:
                    data = inner_f.read()
                if sink.add(data, get_extension(inner), f"gz 内层 {inner}"):
                    _note(None, f"GZ 内层是图片（{inner}），已按图片识别")
                    return ""
            raise ValueError(f"{_IMAGE_REJECT_REASON}（{inner}，来自 gz）")
        return read_any_file_to_text(tmp_path, inner)
    except OSError as e:
        raise RuntimeError(f"gzip 解压失败：{e}") from e
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def _read_zip(path: str) -> str:
    """zip 压缩包（v1.10.0，D8=A）：**单层**处理成员，不递归。

    覆盖的真实场景：群里有人把一堆截图打包发上来。这类包通常是一层、全是图片。
    **不递归**是明确取舍：嵌套 zip 是压缩炸弹的典型载体，做完要额外写深度限制 +
    累计字节 + 路径穿越防护，收益与成本不成比例。遇到嵌套成员直接记一条「跳过」，
    不给用户「看起来成功了但里面没读」的错觉。

    成员分四类处理：
      1. 图片（png/jpg/…）→ 交媒体收集器，走 VLM；
      2. 嵌套压缩包 → 跳过并计数（不递归）；
      3. 音视频 → 跳过并说明（走插件侧异步通道才能读，解析层拿不到配置）；
      4. 文档类（且在同一分派表里）→ 解到临时文件复用既有解析器，文本聚合。

    所有「实际读取字节」计入 `_MAX_UNCOMPRESSED_BYTES`（与 gz 同一套预算），
    防止压缩炸弹。
    """
    import tempfile

    if not zipfile.is_zipfile(path):
        raise RuntimeError("不是有效的 zip 压缩包（可能已损坏，或只是改名的其他文件）")

    texts: list[str] = []
    member_notes: list[str] = []
    used = 0
    nested: list[str] = []
    skipped_kinds: dict[str, int] = {}
    doc_ok = 0
    image_ok = 0
    sink = _media_sink()

    # 音视频应走各自的异步通道，但那需要插件侧配置（base_url/api_key），
    # 解析层拿不到，所以这里只登记跳过并说明该怎么做。
    # 注意 AUDIO_EXTENSIONS 是 dict（扩展名→格式说明），VIDEO_EXTENSIONS 是 frozenset，
    # 不能直接 `|`，统一用 set() 转换。
    media_async = set(AUDIO_EXTENSIONS) | set(VIDEO_EXTENSIONS)

    with zipfile.ZipFile(path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = info.filename
            # 路径穿越防护：绝对路径与 .. 一律跳过（虽然只解到临时目录，仍不信任成员名）
            if name.startswith(("/", "\\")) or ".." in Path(name).parts:
                skipped_kinds["不安全路径"] = skipped_kinds.get("不安全路径", 0) + 1
                continue
            ext = _normalize_media_ext(name.rsplit(".", 1)[-1] if "." in name else "")

            # ① 图片 → 媒体旁路
            if ext in _MEDIA_EXTS:
                if sink is None:
                    key = "图片（未启用图片识别）"
                    skipped_kinds[key] = skipped_kinds.get(key, 0) + 1
                    continue
                declared = int(getattr(info, "file_size", 0) or 0)
                if sink.limit_bytes and sink.used_bytes + declared > sink.limit_bytes:
                    sink.skipped.append((name, "媒体总量超上限"))
                    key = "图片（超媒体预算）"
                    skipped_kinds[key] = skipped_kinds.get(key, 0) + 1
                    continue
                try:
                    data, reason = _read_zip_media_member(zf, name, sink)
                except (zipfile.BadZipFile, KeyError, OSError) as e:
                    sink.skipped.append((name, f"读取失败：{type(e).__name__}"))
                    key = "图片读取失败"
                    skipped_kinds[key] = skipped_kinds.get(key, 0) + 1
                    continue
                if reason:
                    sink.skipped.append((name, reason))
                    key = "图片（超媒体预算）"
                    skipped_kinds[key] = skipped_kinds.get(key, 0) + 1
                    continue
                if sink.add(data, ext, name):
                    image_ok += 1
                continue

            # ② 嵌套压缩包 → 明确跳过（不递归）
            if ext == "zip":
                nested.append(name)
                continue

            # ③ 音视频 → 明确跳过
            if ext in media_async:
                key = "音视频（需在聊天中单独发送）"
                skipped_kinds[key] = skipped_kinds.get(key, 0) + 1
                continue

            # ④ 文档类 → 解到临时文件复用既有解析器
            if ext in SUPPORTED_EXTENSIONS and ext != "gz":
                declared = int(getattr(info, "file_size", 0) or 0)
                if _MAX_UNCOMPRESSED_BYTES and used + declared > _MAX_UNCOMPRESSED_BYTES:
                    key = "超出解压预算"
                    skipped_kinds[key] = skipped_kinds.get(key, 0) + 1
                    continue
                fd, tmp = tempfile.mkstemp(suffix=f".{ext}")
                try:
                    with os.fdopen(fd, "wb") as out:
                        with zf.open(name) as src:
                            while True:
                                chunk = src.read(1024 * 256)
                                if not chunk:
                                    break
                                used += len(chunk)
                                if _MAX_UNCOMPRESSED_BYTES and used > _MAX_UNCOMPRESSED_BYTES:
                                    raise RuntimeError(
                                        f"zip 解压后累计超过 "
                                        f"{_MAX_UNCOMPRESSED_BYTES / 1024 / 1024:.0f}MB 上限"
                                        "（reader.max_uncompressed_mb），已拒绝以防止压缩炸弹"
                                    )
                                out.write(chunk)
                    try:
                        # 递归调用会重入挂在 context 上的媒体收集器：嵌套 docx 里的图
                        # 也会被收集，符合「包里文档该读全」的预期。深度只有一层，
                        # 因为嵌套 zip 在上面已经被拒绝。
                        body = read_any_file_to_text(tmp, name)
                    except (ValueError, RuntimeError) as e:
                        key = "成员解析失败"
                        skipped_kinds[key] = skipped_kinds.get(key, 0) + 1
                        member_notes.append(f"{name}: {e}")
                        continue
                    if body.strip():
                        texts.append(f"── {name} ──\n{body}")
                        doc_ok += 1
                finally:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                continue

            # ⑤ 其余 → 归类计数（不逐条刷日志，只给汇总）
            key = f".{ext}" if ext else "无扩展名"
            skipped_kinds[key] = skipped_kinds.get(key, 0) + 1

    summary: list[str] = []
    if doc_ok:
        summary.append(f"读取 {doc_ok} 个文档成员")
    if image_ok:
        summary.append(f"提取 {image_ok} 张图片")
    if nested:
        shown = "、".join(nested[:3])
        summary.append(
            f"跳过 {len(nested)} 个嵌套压缩包（{shown}{'…' if len(nested) > 3 else ''}）"
        )
    if skipped_kinds:
        parts = "、".join(f"{k}×{v}" for k, v in list(skipped_kinds.items())[:5])
        summary.append(f"其余跳过：{parts}")
    if summary:
        _note(None, "ZIP：" + "；".join(summary))
    for n in member_notes[:5]:
        _note(None, f"ZIP 成员：{n}")

    if not texts and not image_ok:
        raise RuntimeError(
            "压缩包里没有可读内容（未找到文档或图片成员）。"
            "本插件只处理单层 zip，嵌套压缩包与音视频不会读取"
        )
    return "\n\n".join(texts)


def _read_legacy_office(path: str, kind: str) -> str:
    """老二进制 Office（doc/ppt）：是 OLE 就给准确提示，不是就按内容试 OOXML。

    为什么不静默失败：旧版把 .doc 丢给 python-docx，报的是「缺少依赖 python-docx」
    或一堆 XML 解析异常，用户（和模型）完全看不懂。真正的原因是**格式不支持**，
    必须直说，并给出可执行动作（另存为 .docx）。
    """
    if _is_ole(path):
        raise RuntimeError(
            f"这是旧版二进制 Office 格式（.{kind}），本插件无法直接解析，请另存为 .{kind}x 后重发"
        )
    sniffed, _basis = detect_format(path)
    if sniffed == "docx":
        return _read_docx(path)
    if sniffed == "pptx":
        return _read_pptx(path)
    if sniffed == "xlsx":
        return _read_excel(path)
    raise RuntimeError(
        f"无法解析 .{kind} 文件：内容既不是可解析的 Office 开放格式包，也读不出文本，"
        f"建议另存为 .{kind}x 或 .txt 后重发"
    )


def _read_xls(path: str) -> str:
    """xls：OLE 二进制需 pandas + xlrd；不是 OLE 说明只是扩展名错，按内容解析。"""
    if _is_ole(path):
        if pd is None:
            raise RuntimeError("旧版二进制 .xls 需要 pandas + xlrd，请另存为 .xlsx / .csv 后重发")
        try:
            return _pd_read_excel_all(path)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"旧版二进制 .xls 解析失败（{e}），建议另存为 .xlsx / .csv 后重发") from e
    sniffed, _basis = detect_format(path)
    if sniffed == "xlsx":
        return _read_excel(path)
    raise RuntimeError("无法解析 .xls：不是有效的 Excel 包，建议另存为 .xlsx / .csv 后重发")


#: v1.11.5：文本嗅探读取的字节数。16KB 足以让控制字符占比稳定，成本可忽略。
_TEXT_SNIFF_BYTES = 16384
#: 控制字符（\x00-\x1f 中除 \t\n\r 外）占比上限。正常文本里几乎不出现，二进制则满地都是。
_TEXT_SNIFF_MAX_CTRL = 0.01


def sniff_text_encoding(path: str) -> str:
    """判断无扩展名文件是否是**可读文本**，返回编码名；不是文本返回 `""`。

    真机 11-29 17:12：7.4MB 的《当茉莉花开时》被 QQ 抹成无扩展名的「附件」，
    它是合法 UTF-8 纯文本（2,562,228 字符、0 个控制字符），却因为**纯文本没有
    魔数**而被 `detect_format` 判成「无法识别文件格式」，用户只看到「打不开」。

    为什么不用魔数：文本格式没有稳定魔数，只能按「能不能解码 + 像不像人写的东西」判。
    判定顺序 UTF-8 → GBK（中文老文件多是 GBK），两者都不成立才认作非文本。

    为什么用增量解码器：前 16KB 的截断点常落在多字节字符中间，`bytes.decode` 会
    因此抛 UnicodeDecodeError，把一份正常文本误判成二进制。增量解码器（final=False）
    把残缺的尾部字节留在缓冲区，不抛错——这正是它比手工回退末 1~3 字节更稳的地方。
    """
    try:
        with open(path, "rb") as f:
            head = f.read(_TEXT_SNIFF_BYTES)
    except OSError:
        return ""
    if not head:
        return ""
    # NUL 是二进制最强的信号：文本文件不会出现裸 0x00（UTF-16 除外，那种按文本处理也没用）
    if b"\x00" in head:
        return ""
    for enc in ("utf-8", "gbk"):
        dec = codecs.getincrementaldecoder(enc)(errors="strict")
        try:
            text = dec.decode(head, False)
        except UnicodeDecodeError:
            continue
        if not text:
            continue
        ctrl = sum(1 for ch in text if ch < " " and ch not in "\t\n\r")
        if ctrl / len(text) > _TEXT_SNIFF_MAX_CTRL:
            continue
        return enc
    return ""


def detect_format(path: str) -> tuple[str, str]:
    """内容嗅探：返回 `(格式名, 依据)`，无法识别返回 `("", "")`。
    安全性：只读文件头 12 字节与 ZIP 的**中央目录**，最多额外读 `mimetype`
    （一个几十字节的小文件），绝不解压正文。

    v1.10.0：读取长度 8→12 字节并新增图片魔数。真机 11-26 00:36 日志：
    群文件上传的 png 走到 file 段时，扩展名可能退化成占位名「附件」（无后缀），
    旧版嗅探不认图片 ⇒ 报「无法识别文件格式」。加魔数后可按内容认回图片。
    12 字节是 WebP 的要求（`RIFF` + 4 字节长度 + `WEBP` 共 12 字节），
    PNG(8)/JPEG(3)/GIF(6)/BMP(2) 均在此范围内，读取成本不变。
    """
    try:
        with open(path, "rb") as f:
            head = f.read(12)
    except OSError:
        return "", ""
    # 图片魔数（v1.10.0）：只判类型，不做解码
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", "magic"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg", "magic"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif", "magic"
    if head.startswith(b"BM"):
        return "bmp", "magic"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "webp", "magic"
    if head.startswith(b"%PDF-"):
        return "pdf", "magic"
    if head.startswith(b"{\\rtf"):
        return "rtf", "magic"
    if head[:8] == _OLE_MAGIC:
        return "ole", "magic"
    # v1.11.4：常见压缩包魔数。真机 11-29 17:12：7.4MB 的「附件」落进
    # 「无法识别文件格式（无扩展名且内容嗅探未命中）」，用户看到这句话不知道该
    # 怎么重发。插件只能读 zip（单层），RAR/7z/bzip2/xz 一律解不开——认出魔数
    # 才能给「这是 RAR，请解包或改用 zip」这种可执行的原因。
    # 不含 gzip：`.gz` 本就在 SUPPORTED_EXTENSIONS 里，把魔数映射成 "gz" 会让
    # 无扩展名的 gzip 进入 handler 后在**内层**再报一次「无法识别」，比现状更绕。
    if head.startswith(b"Rar!\x1a\x07"):
        return "rar", "magic"
    if head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z", "magic"
    if head.startswith(b"BZh"):
        return "bzip2", "magic"
    if head.startswith(b"\xfd7zXZ\x00"):
        return "xz", "magic"
    if head.startswith(b"PK\x03\x04"):
        import zipfile

        try:
            with zipfile.ZipFile(path) as zf:
                names = zf.namelist()
                if "mimetype" in names:
                    info = zf.getinfo("mimetype")
                    if int(getattr(info, "file_size", 0) or 0) <= 1024:
                        # v2.0.1：同样不信头部声明大小，流式读且硬卡 1KB
                        try:
                            with zf.open("mimetype") as mf:
                                mime = _read_zip_member_bounded(mf, 1024).decode(
                                    "ascii", errors="ignore"
                                ).strip()
                        except (_ZipStreamLimitExceeded, zipfile.BadZipFile, OSError):
                            mime = ""
                    else:
                        mime = ""
                    mapping = {
                        "application/epub+zip": "epub",
                        "application/vnd.oasis.opendocument.text": "odt",
                        "application/vnd.oasis.opendocument.spreadsheet": "ods",
                        "application/vnd.oasis.opendocument.presentation": "odp",
                    }
                    if mime in mapping:
                        return mapping[mime], "mimetype"
                if "word/document.xml" in names:
                    return "docx", "zip"
                if any(n.startswith("ppt/slides/") for n in names):
                    return "pptx", "zip"
                if any(n.startswith("xl/worksheets/") for n in names):
                    return "xlsx", "zip"
                if "content.xml" in names:
                    return "odt", "zip"
                # v1.10.0：普通 zip（既不是 epub/odt 也不是任何 OOXML 包）。
                # 放在最后判定：真实的 docx/xlsx/pptx/odt 上面都已命中，
                # 落到这里的就是用户打包的普通压缩包（截图包等）。
                return "zip", "zip"
        except (zipfile.BadZipFile, OSError):
            return "", ""
    return "", ""


#: v1.11.4：嗅探得到、但插件解不开的压缩格式。名字与 RECOGNIZED_UNSUPPORTED 的键
#: 保持一致，文案复用同一份，避免两处措辞漂移。
ARCHIVE_UNSUPPORTED: frozenset = frozenset({"rar", "7z", "bzip2", "xz"})

#: v1.10.0：图片扩展名。走 file 段送来的图片不解析内容——
#: 真机 11-26 00:36 日志：群文件上传 png 一句「不支持的文件类型: .png」，
#: 用户看不懂。这里只用于给**准确原因**，与「不识别独立图片消息」的设计一致。
IMAGE_EXTENSIONS: frozenset = frozenset({"png", "jpg", "jpeg", "gif", "webp", "bmp"})

_IMAGE_REJECT_REASON = (
    "这是图片文件，本插件只读文档/表格/代码等文本类内容；"
    "图片请直接在聊天框发送（走宿主视觉识别），或把图放进 docx/pdf 后重发"
)

# 识别但没有（或不值得）解析器的格式：给出**准确原因**而不是乱码
RECOGNIZED_UNSUPPORTED: dict[str, str] = {
    "rtf": "RTF 暂不支持（读出来是控制字乱码），请另存为 .docx 或 .txt 后重发",
    # v1.11.4：压缩包。插件只支持 zip（单层解压），其余格式没有纯 Python 解码器，
    # 与其报「无法识别」不如直接告诉用户怎么办。
    "rar": "这是 RAR 压缩包，本插件不解压 RAR；请先解压再发其中的文件，或改用 zip（zip 支持单层解析）",
    "7z": "这是 7z 压缩包，本插件不解压 7z；请先解压再发其中的文件，或改用 zip（zip 支持单层解析）",
    "bzip2": "这是 bzip2 压缩包，本插件只支持 zip；请解压后重发，或改用 zip",
    "xz": "这是 xz 压缩包，本插件只支持 zip；请解压后重发，或改用 zip",
    # v1.5.0：音频类拒绝原因与 fr_audio 保持单一来源（silk/amr/wma 明确拒绝）
    **AUDIO_RECOGNIZED_UNSUPPORTED,
    # v1.8.0：视频类拒绝原因与 fr_video 保持单一来源（flv/wmv/rmvb/ts/3gp 明确拒绝）。
    # 注意 "ts" 与 TypeScript 冲突：同步入口的 ts 仍按文本解析（见 read_any_file_to_text
    # 的豁免），这里只供视频分派与提示文案使用。
    **{k: v for k, v in VIDEO_RECOGNIZED_UNSUPPORTED.items() if k != "ts"},
    # v1.10.0：图片给准确原因（真机 11-26 00:36：png 被拒只说「不支持的文件类型」）
    **{ext: _IMAGE_REJECT_REASON for ext in IMAGE_EXTENSIONS},
}

#: v1.5.0：音频扩展名由插件侧异步分派（fr_audio.read_audio_to_text，需要网络调用），
#: 不进 SUPPORTED_EXTENSIONS 同步分派表。这里只作**标记**：同步入口遇到音频要给
#: 准确原因而不是笼统的"不支持的文件类型"。
AUDIO_ASYNC_EXTENSIONS: frozenset = frozenset(AUDIO_EXTENSIONS)

#: v1.8.0：视频扩展名同理——插件侧异步分派（fr_video.read_video_to_text），
#: 同步入口遇到视频给准确原因。
VIDEO_ASYNC_EXTENSIONS: frozenset = frozenset(VIDEO_EXTENSIONS)


# ─── 扩展名 → 处理函数（原映射表，函数体改为标准库优先） ────────────
def _pdfium_extract(path: str, max_pages: int, notes: Optional[list] = None) -> str:
    """pypdfium2 提取全文（v1.4.0）。超过 max_pages 时截断并登记提示。"""
    pdf = _pdfium.PdfDocument(path)
    try:
        total = len(pdf)
        limit = total if max_pages <= 0 else min(total, max_pages)
        parts: list[str] = []
        for i in range(limit):
            page = pdf[i]
            try:
                parts.append(page.get_textpage().get_text_range())
            finally:
                page.close()
        if limit < total:
            _note(notes, f"PDF 共 {total} 页，已只读取前 {limit} 页（reader.pdf_max_pages={max_pages}）")
        return "\n".join(parts)
    finally:
        pdf.close()


_PIL_AVAILABLE = None


def pil_available() -> bool:
    """Pillow 是否可用（v1.10.0）：PDF 扫描件页渲染 + 图片压缩共用这一道探测。

    **Pillow 自 v1.10.0 起已是 manifest 声明的硬依赖**（图片送模型前压缩需要它：
    长边缩放 + WebP 编码没有标准库替代）。所以这里不再是「为了一个可选分支值不值
    引入 12MB C 扩展」的取舍，而是**手工部署装漏**的防线：有人把插件目录拷进
    plugins 却没跑 pip，缺库时应当「扫描件整页渲染不可用 + 压缩跳过（原图直送）」，
    而不是让整个插件 import 失败。正常通过插件市场安装的环境里这里恒为 True。
    """
    global _PIL_AVAILABLE
    if _PIL_AVAILABLE is None:
        try:
            import PIL.Image  # noqa: F401

            _PIL_AVAILABLE = True
        except Exception:  # noqa: BLE001
            _PIL_AVAILABLE = False
    return bool(_PIL_AVAILABLE)


def pdf_page_render_available() -> bool:
    """PDF 页渲染能力（需要 pypdfium2 + Pillow 同时可用）。"""
    return _pdfium is not None and pil_available()


def _pdfium_render_pages(
    path: str, max_pages: int, collector: "MediaCollector", notes: Optional[list] = None
) -> int:
    """扫描件兜底（v1.10.0，D2 裁决）：整页渲染成 PNG 交给媒体收集器。

    为什么**只在文本提取为空时**才渲染：
    一页一张图 = 一次 VLM 调用。图文混排的 PDF 如果也渲染，50 页就是 50 次调用，
    成本失控。代价是「有文字也有重要图表」的 PDF 里图仍然丢失——这是明确放弃的场景。

    为什么保持 72 DPI：
    pypdfium2 的 `render()` 默认按 72 DPI，一页 A4 约 620×877。提高到 150 DPI
    字节数涨 4 倍，而 VLM 对 72 DPI 的文字扫描件识别率已够用。若实测不够再调。

    ⚠️ **待办（不在 v1.10.0）**：照片型扫描页在 72 DPI 下 PNG 约 1.36MB，已逼近
    单张 2MB 上限且细节不足；同样一页改 150 DPI + JPEG q85 只有 894KB，像素却多 4 倍。
    下版应按页类型分流（文字页保 72 DPI PNG、照片页走 150 DPI JPEG），
    而不是一刀切。用户已明确本版不动这一处（D17）。

    页数先受 `pdf_max_pages` 约束，再受单文件图片张数上限（`_PDF_SCAN_IMAGE_LIMIT`，
    v1.11.3 起在**渲染阶段**生效）与 `MediaCollector.limit_bytes` 约束。
    返回实际渲染的张数。
    """
    if _pdfium is None:
        return 0
    if not pil_available():
        _note(
            notes,
            "扫描件 PDF 无法按图片识别：需要 Pillow（pypdfium2 只能渲染位图，转 PNG 依赖 PIL）。",
        )
        return 0
    rendered = 0
    pdf = _pdfium.PdfDocument(path)
    try:
        total = len(pdf)
        image_limit = _PDF_SCAN_IMAGE_LIMIT
        limit = _scan_page_limit(total, max_pages, image_limit)
        if limit <= 0:
            return 0
        for i in range(limit):
            page = pdf[i]
            try:
                bitmap = page.render(scale=1)  # scale=1 ⇒ 72 DPI，不要再放大
                try:
                    pil_image = bitmap.to_pil()
                    buf = io.BytesIO()
                    pil_image.save(buf, format="PNG", optimize=True)
                    data = buf.getvalue()
                except Exception as e:  # noqa: BLE001  to_pil 依赖 PIL，缺失时降级
                    _note(notes, f"PDF 第 {i + 1} 页渲染失败（{type(e).__name__}），无法按图片识别")
                    break
                finally:
                    try:
                        bitmap.close()
                    except Exception:  # noqa: BLE001
                        pass
            finally:
                page.close()
            if not collector.add(data, "png", f"第 {i + 1} 页"):
                break
            rendered += 1
        if rendered < total:
            # v1.11.3：说清「总页数 / 实际渲染并送识别的页数 / 被谁截断」。
            # 旧文案把 rendered（渲染页数）写成「已按图片识别前 N 页」，而真正的
            # 张数上限在 fr_image 里才生效——真机 166 页扫描件只识别 8 页，日志却说
            # 识别了 166 页，模型据此以为读完了整本。
            _note(notes, _scan_limit_note(total, rendered, image_limit, max_pages))
    finally:
        pdf.close()
    return rendered


def _read_pdf(path: str, notes: Optional[list] = None) -> str:
    """PDF 解析：pypdfium2 优先 → pdfminer 兜底 → 双失败报两个引擎的原因。

    v1.4.0：旧版只有 pdfminer（纯 Python、慢、抢 GIL，真机 18MB 教材解析 26min
    期间 main loop 被拖出多次秒级卡顿）。pypdfium2 是 C 扩展且释放 GIL，
    同时把「纯扫描件无文字」这种情形提前识别，不再让 pdfminer 白跑几分钟。
    """
    max_pages = _PDF_MAX_PAGES
    errors: list[str] = []

    if _pdfium is not None:
        try:
            text = _pdfium_extract(path, max_pages, notes)
        except Exception as e:  # noqa: BLE001  引擎异常一律降级，不让单点故障终止解析
            errors.append(f"pypdfium2 {type(e).__name__}: {e}")
            _LOGGER.warning("pypdfium2 解析失败，回退 pdfminer: %s (%s)", e, path)
        else:
            if text.strip():
                return text
            # v1.10.0（D2）：文本为空 ⇒ 可能是扫描件。若开着图片通道就整页渲染，
            # 交给 VLM 出描述；否则保持旧行为（给准确原因，不静默失败）。
            sink = _media_sink()
            if sink is not None:
                rendered = _pdfium_render_pages(path, max_pages, sink, notes)
                if rendered:
                    # v1.11.3：只说「本次识别了几页」，不再暗示整本都读了。
                    # 总页数与截断原因由 _pdfium_render_pages 在截断时另行公告。
                    _note(
                        notes,
                        f"PDF 无文字层，本次按图片识别 {rendered} 页"
                        "（扫描件；图文混排 PDF 的图仍不识别）",
                    )
                    return ""  # 正文为空，内容全部来自图片描述
            raise RuntimeError(
                "PDF 未提取到任何文字，可能是扫描件或图片型 PDF（本插件不含 OCR，"
                "如需识别图片文字请先用工具转成文本再发）"
            )

    if extract_text is None:
        if errors:
            raise RuntimeError("PDF 解析失败（" + "；".join(errors) + "），且未安装 pdfminer.six 兜底")
        raise RuntimeError("缺少 PDF 解析依赖：请安装 pypdfium2（推荐）或 pdfminer.six")

    try:
        text = extract_text(path, maxpages=max_pages if max_pages > 0 else 0)
    except Exception as e:  # noqa: BLE001  双引擎都失败时把两边原因都带上
        errors.append(f"pdfminer {type(e).__name__}: {e}")
        raise RuntimeError("PDF 解析失败（" + "；".join(errors) + "）") from e
    if not text.strip():
        raise RuntimeError(
            "PDF 未提取到任何文字，可能是扫描件或图片型 PDF（本插件不含 OCR，"
            "如需识别图片文字请先用工具转成文本再发）"
        )
    return text


def _read_docx(path: str) -> str:
    """docx = zip + XML，标准库直解；docx2txt 仅作兜底（不再必装）。"""
    return _parse_office(_docx_from_zip, docx2txt.process if docx2txt else None, "docx", path)


def _read_excel(path: str) -> str:
    """xlsx 走标准库；xls/ods 仍需 pandas（建议另存为 xlsx/csv）。"""
    if str(path).lower().endswith(".xlsx"):
        return _parse_office(_xlsx_from_zip, _pd_read_excel_all if pd is not None else None, "xlsx", path)
    if pd is None:
        raise RuntimeError("xls/ods 需要 pandas，请安装：pip install pandas openpyxl（或另存为 .xlsx / .csv）")
    return _pd_read_excel_all(path)


def _read_csv(path: str) -> str:
    """csv 用标准库 csv 模块解析（无需 pandas）。"""
    text = _read_txt(path)
    rows = ["\t".join(row) for row in _csv_mod.reader(io.StringIO(text))]
    return "\n".join(rows)


def _read_pptx(path: str) -> str:
    """pptx = zip + XML，标准库直解；python-pptx 仅作兜底。"""
    return _parse_office(_pptx_from_zip, Presentation if Presentation is not None else None, "pptx", path)


def _looks_like_utf16_32(raw: bytes) -> bool:
    """判断字节流是否像 UTF-16/32 文本（v1.10.0）。

    这类编码天然含大量 NUL，不能靠「有 NUL 就是二进制」判死。三条依据：
    1. **BOM**：UTF-16/32 的 BOM 是最强信号，命中即可放行；
    2. **无 chardet 时的 NUL 分布**：正规 UTF-16LE 里，`raw[1::2]` 几乎全为 0；
       UTF-16BE 则 `raw[0::2]` 几乎全为 0。用「奇数位/偶数位 NUL 占比 > 0.6」
       作为判据，二进制文件的 NUL 分布通常无明显奇偶规律。
    chardet 可用时优先信它的判定（`_read_txt` 里已单独判断）。
    """
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return True  # UTF-32 BOM
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return True  # UTF-16 BOM
    head = raw[:4096]
    if len(head) < 8:
        return False
    even = head[0::2]
    odd = head[1::2]
    odd_nul = odd.count(0) / max(len(odd), 1)
    even_nul = even.count(0) / max(len(even), 1)
    return odd_nul > 0.6 or even_nul > 0.6


def _read_txt(path: str) -> str:
    """纯文本读取（v1.4.0 提速）：UTF-8 快路径 + chardet 只探前 64KB。

    旧版对**全量字节**跑 `chardet.detect`——50MB 的日志光探测就要几秒，
    而这批文件占实际使用量的绝大多数。现在绝大多数文件（UTF-8）
    连一次探测都不做；只有解码失败才探测，且只探头部 64KB。

    v1.10.0：新增二进制防护。`latin-1` 能解码任意字节序列，旧版兜底链让
    任何二进制文件改名成 .txt 都「成功」解析成乱码并入库污染检索，且不报错。
    宿主 `files_read_text` 有同样的 NUL 检查，这里对齐。

    UTF-16/32 文本天然含大量 NUL，三条放行依据：chardet 判定、BOM、
    奇偶位 NUL 分布（见 `_looks_like_utf16_32`）。软依赖 chardet 缺失时
    仍靠后两条兜住，不会把正常的 UTF-16 文件当成二进制拒掉。
    """
    with open(path, "rb") as f:
        raw = f.read()
    try:
        return raw.decode("utf-8")  # ① 快路径：命中即返回，零探测
    except UnicodeDecodeError:
        pass
    encoding = "utf-8"
    if chardet is not None:
        det = chardet.detect(raw[:65536])  # ② 只探前 64KB，成本恒定
        if det and det.get("encoding") and det.get("confidence", 0) > 0.5:
            encoding = det["encoding"]
    # ③ v1.10.0 二进制防护：NUL 出现在非 UTF-16/32 语境下即为二进制
    if b"\x00" in raw[:8192]:
        enc_key = (encoding or "").lower().replace("-", "").replace("_", "")
        is_utf16_32 = enc_key.startswith(("utf16", "utf32")) or _looks_like_utf16_32(raw)
        if not is_utf16_32:
            raise ValueError(
                f"文件包含二进制内容（NUL 字节），不是文本文件；"
                f"疑似二进制被改名为文本后缀（探测编码 {encoding or '未知'}）"
            )
    for enc in (encoding, "utf-8", "utf-16", "gbk", "gb18030", "latin-1"):  # ④ 兜底链（v1.10.0 补 utf-16）
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


SUPPORTED_EXTENSIONS: dict[str, Callable[[str], str]] = {
    # 文档
    "pdf": _read_pdf,
    "docx": _read_docx,
    # v1.3.0：doc/ppt 不再"假装支持"——先判 OLE，是就给准确提示，不是就按内容试 OOXML
    "doc": lambda p: _read_legacy_office(p, "doc"),
    # v1.3.0：rtf 移出支持列表（旧版走 _read_txt，读出来全是控制字乱码）
    "odt": lambda p: _odf_from_zip(p, "odt"),
    "epub": _read_epub,
    "eml": _read_eml,
    # 表格
    "xlsx": _read_excel,
    "xls": _read_xls,
    "ods": lambda p: _odf_from_zip(p, "ods"),
    "csv": _read_csv,
    # 演示
    "pptx": _read_pptx,
    "ppt": lambda p: _read_legacy_office(p, "ppt"),
    "odp": lambda p: _odf_from_zip(p, "odp"),
    # 代码
    "py": _read_txt,
    "java": _read_txt,
    "cpp": _read_txt,
    "c": _read_txt,
    "h": _read_txt,
    "hpp": _read_txt,
    "cs": _read_txt,
    "js": _read_txt,
    "ts": _read_txt,
    # v1.7.0：样式表（真机 11-18：style.css 被拒「不支持的文件类型」）
    "css": _read_txt,
    "scss": _read_txt,
    "less": _read_txt,
    "php": _read_txt,
    "rb": _read_txt,
    "go": _read_txt,
    "rs": _read_txt,
    "swift": _read_txt,
    "kt": _read_txt,
    "scala": _read_txt,
    "sh": _read_txt,
    "bash": _read_txt,
    "ps1": _read_txt,
    "bat": _read_txt,
    "cmd": _read_txt,
    # 标记
    "md": _read_txt,
    "markdown": _read_txt,
    # v1.3.0：html/htm 去标签（旧版原文入库，脚本样式吃掉大量 token）
    "html": _read_html,
    "htm": _read_html,
    "xml": _read_txt,
    "json": _read_txt,
    # v1.3.0：ipynb 走结构化解析，跳过 outputs（base64 图片会把分块撑爆）
    "ipynb": _read_ipynb,
    "yaml": _read_txt,
    "yml": _read_txt,
    # 配置
    "ini": _read_txt,
    "cfg": _read_txt,
    "conf": _read_txt,
    "properties": _read_txt,
    "env": _read_txt,
    "toml": _read_txt,
    # 其他
    "sql": _read_txt,
    "txt": _read_txt,
    "log": _read_txt,
    "lock": _read_txt,
    "gitignore": _read_txt,
    "url": _read_txt,
    "webloc": _read_txt,
    # v1.3.0 新增：字幕 / 排版 / 参考文献 / 压缩包
    "srt": _read_txt,
    "vtt": _read_txt,
    "ass": _read_txt,
    "tex": _read_txt,
    "rst": _read_txt,
    "bib": _read_txt,
    "gz": _read_gz,
    # v1.10.0：zip 单层（D8=A）。成员里的文档与图片会被读取，嵌套压缩包不递归。
    "zip": _read_zip,
}


def get_extension(file_name: str) -> str:
    """取小写扩展名（无扩展名返回空串）。"""
    stem = Path(file_name).stem if file_name else ""
    if "." in stem:  # 如 .gitignore：Path 会把整个当 stem
        pass
    suffix = Path(file_name).suffix.lstrip(".").lower()
    if not suffix:
        # 无扩展名但以 . 开头的特殊文件（.gitignore / .env）
        if file_name and file_name.startswith(".") and "." not in file_name[1:]:
            return file_name[1:].lower()
    return suffix


def is_supported(file_name: str) -> bool:
    return get_extension(file_name) in SUPPORTED_EXTENSIONS


def read_any_file_to_text(file_path: str, file_name: str = "") -> str:
    """统一入口：按扩展名分发到对应解析器。

    Raises:
        ValueError: 不支持的类型 / 文件不存在
        RuntimeError: 解析失败（含缺依赖提示）
    """
    path = Path(file_path)
    if not path.exists():
        raise ValueError(f"文件不存在: {file_path}")

    name = file_name or path.name
    ext = get_extension(name)
    sniffed, basis = detect_format(str(path))

    # ① 能识别但明确不支持的：给**准确原因**，不要让模型对着乱码猜
    if ext in RECOGNIZED_UNSUPPORTED:
        raise ValueError(f"{RECOGNIZED_UNSUPPORTED[ext]}（{name}）")
    # v1.5.0：音频走插件侧异步解析（Omni 网络调用），同步入口给准确原因。
    # 正常路径不会走到这里（plugin._parse_to_text 先拦截）；gz 内层音频、
    # 直接调用本函数的旧路径靠这条兜底，不落入笼统的"不支持的文件类型"。
    if ext in AUDIO_ASYNC_EXTENSIONS:
        raise ValueError(
            f"音频文件（.{ext}）需要经插件的音频理解通道解析，不能走同步文本解析入口（{name}）"
        )
    # v1.8.0：视频同理（Files API 上传 + 理解调用是异步网络链路）。
    if ext in VIDEO_ASYNC_EXTENSIONS:
        raise ValueError(
            f"视频文件（.{ext}）需要经插件的视频理解通道解析，不能走同步文本解析入口（{name}）"
        )
    if sniffed == "rtf":
        raise ValueError(f"{RECOGNIZED_UNSUPPORTED['rtf']}（{name}）")
    if sniffed == "ole" and ext not in ("doc", "xls", "ppt"):
        raise ValueError(
            f"这是旧版二进制 Office 格式（doc/xls/ppt），本插件无法直接解析，"
            f"请另存为 docx/xlsx/pptx 后重发（{name}）"
        )

    # v1.10.0：图片优先按内容判定（覆盖扩展名退化成占位名「附件」的真机形态）。
    # 放在 ② 之前，否则无名 png 会先落进「无法识别文件格式」分支。
    _img_ext = ext if ext in IMAGE_EXTENSIONS else (sniffed if sniffed in IMAGE_EXTENSIONS else "")
    if _img_ext:
        raise ValueError(f"{_IMAGE_REJECT_REASON}（{name}）")

    # v1.11.4：嗅探出已知但解不开的压缩格式（扩展名可能退化成占位名「附件」）。
    # 放在 ② 之前，否则会先落进「无法识别文件格式」这个没有行动建议的分支。
    if sniffed in ARCHIVE_UNSUPPORTED:
        raise ValueError(f"{RECOGNIZED_UNSUPPORTED[sniffed]}（{name}）")

    # ② 扩展名不可信（转发/改名/无扩展名）时以内容嗅探为准
    if not ext:
        if sniffed and sniffed in SUPPORTED_EXTENSIONS:
            ext = sniffed
        else:
            # v1.11.5：纯文本没有魔数，`detect_format` 认不出来。真机 11-29 17:12
            # 那份 7.4MB 的《当茉莉花开时》就是这样被判成「无法识别文件格式」的
            # ——内容完全正常，只是 QQ 把文件名抹成了「附件」。这里补一次文本嗅探。
            enc = sniff_text_encoding(str(path))
            if enc:
                ext = "txt"
                _note(None, f"无扩展名，按内容判定为 {enc.upper()} 纯文本并解析")
            else:
                raise ValueError(f"无法识别文件格式（无扩展名且内容嗅探未命中）：{name}")
    elif sniffed and sniffed in SUPPORTED_EXTENSIONS and sniffed != ext:
        _LOGGER.info(
            "扩展名 .%s 与内容嗅探 %s(%s) 冲突，以内容为准: %s", ext, sniffed, basis, name
        )
        ext = sniffed

    handler = SUPPORTED_EXTENSIONS.get(ext)
    if handler is None:
        raise ValueError(f"不支持的文件类型: .{ext or '(无扩展名)'}")

    text = handler(str(path))
    # v1.6.0 原本是「超上限明确拒绝」，为的是不让人把读了一半当全文。
    # v1.11.5 改为**截断 + 明说**：拒绝的代价是整份 256 万字连一个字都拿不到，
    # 而截断能拿到前 200 万（78%），前提是正文末尾和解析提示都写清「后面没读」。
    # 这与 v1.11.3 扫描件「共 166 页 / 只识别 8 页」的处理方式同源：宁可少读，不可假称读完。
    if ext != "pdf" and _MAX_TEXT_CHARS and len(text) > _MAX_TEXT_CHARS:
        total = len(text)
        kept = text[:_MAX_TEXT_CHARS]
        # 尽量切在行边界，避免把最后一句话劈成半个词（只在前 200 字符内回退）
        # 必须显式要求 cut > 0：rfind 找不到换行时返回 -1，而 -1 会通过「靠近末尾」
        # 那个比较（-1 >= cap-200 恒真），跟着 kept[:cut] 就白砍掉最后一个字。
        cut = kept.rfind("\n")
        if cut > 0 and cut >= _MAX_TEXT_CHARS - 200:
            kept = kept[:cut]
        _note(
            None,
            f"原文 {total} 字符，超过上限 {_MAX_TEXT_CHARS}"
            f"（reader.parsed_text_max_chars），只读到前 {len(kept)} 字符",
        )
        return kept + (
            f"\n\n[内容已截断] 原文共 {total} 字符，这里只有前 {len(kept)} 字符"
            f"（上限 reader.parsed_text_max_chars={_MAX_TEXT_CHARS}），**其余内容没有读到**。"
            "涉及后段内容的问题请如实说明这一点，不要把这里当成全文。"
        )
    return text


def describe_supported_types() -> str:
    """供状态命令 / 提示使用。

    v1.3.0 重写：旧版把 doc/rtf/ppt/odt/ods/odp 都列进"支持"，实际多半读不出来，
    /file_status 与 README 两边还不一致。现在只写**真能读**的。
    """
    return (
        "pdf/docx/odt/epub/eml, xlsx/ods/csv, pptx/odp, html/ipynb/gz/zip, "
        "代码与文本(py/java/cpp/js/ts/css/go/rs/sh/md/json/yaml/txt/srt/xml...), "
        "ini/env/toml/log/sql, "
        "音频(mp3/wav/flac/ogg/m4a/aac，需配置 [audio] 音频理解模型，v1.5.0), "
        "视频(mp4/mov/m4v/avi/mkv/webm，需配置 [video] 视频理解模型，v1.8.0), "
        "内嵌图片(docx/pptx/xlsx/zip 内的图片与扫描件 PDF 按页，v1.10.0)"
    )
