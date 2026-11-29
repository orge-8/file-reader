# -*- coding: utf-8 -*-
"""文件内嵌图片的视觉理解通道（v1.10.0）。

路线
----
文件里的内嵌图片（docx/pptx/xlsx 的 media、PDF 扫描页、zip 内图片、`file` 段直送的
图片文件）→ 抽取字节 → 闸门过滤 → **宿主 `llm.generate` + data URL** 送 VLM →
拿回文字描述 → 作为独立 chunk 回流入库，追问免费不重发图片。

为什么不走独立直连（与 fr_audio / fr_video 不同）
--------------------------------------------------
宿主已经配好了 VLM（`model_task_config.vlm`），插件用 `llm.embed` 也已在复用宿主
模型配置。图片若再要用户配一套 `base_url`/`api_key`/`model`，是重复配置且容易配错。
所以本通道**不引入网络客户端**，只接一个 `generate` 回调（由 plugin 传入
`self.ctx.llm.generate`），可脱机单测。

宿主能力边界（2026-11-26 源码核实，MaiBot 1.4.8 / SDK 2.23.0）
-------------------------------------------------------------
- `maisaka.context.resolve_image` 只能取**已存在**的图片（要 stream_id/source_id/index），
  不接受任意字节；
- `ImageManager.get_image_description` 能力存在但插件跨包不可用；
- `llm.generate` 是唯一可用通路口：`_append_image_content` 支持三种写法
  （data URL / 嵌套 url / 显式 image_format+image_base64），且 `_parse_data_url_image`
  会强校验 `data:image/` 前缀与 `;base64,`。
本模块用**最省事的 data URL 写法**。

架构约束（maibot-plugin-dev 铁律 8）
------------------------------------
本模块不出现 `self.ctx`；不 import `maibot_sdk`；不发起自己的网络请求。
日志经注入的 `log` 回调输出。全部函数可在无宿主环境下单测。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import struct
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

_LOGGER = logging.getLogger(__name__)

# ─── 格式白名单 ──────────────────────────────────────────────────
#: VLM 能吃、且宿主 `_append_image_content` 认识的格式。
#: 只收位图。`emf`/`wmf` 是矢量格式，VLM 不认识，抽取时直接跳过并记原因。
IMAGE_EXTENSIONS: frozenset = frozenset({"png", "jpg", "jpeg", "gif", "webp", "bmp"})

#: 扩展名规范化：抽取出来的 media 文件常是 `.jpeg` / `.JPG`，统一成 MIME 子类型。
_FORMAT_ALIASES: dict[str, str] = {
    "jpg": "jpeg",
    "jpe": "jpeg",
    "jfif": "jpeg",
}

#: 抽取时明确跳过、但要记一条原因的格式。
IMAGE_RECOGNIZED_UNSUPPORTED: dict[str, str] = {
    "emf": "EMF 矢量图（VLM 不支持）",
    "wmf": "WMF 矢量图（VLM 不支持）",
    "tif": "TIFF 图片（VLM 不支持）",
    "tiff": "TIFF 图片（VLM 不支持）",
    "svg": "SVG 矢量图（VLM 不支持）",
    "ico": "ICO 图标（无信息量）",
    "heic": "HEIC/HEIF 图片（iPhone 相册格式，VLM 不支持，请转 JPG/PNG）",
    "heif": "HEIC/HEIF 图片（iPhone 相册格式，VLM 不支持，请转 JPG/PNG）",
    "avif": "AVIF 图片（VLM 不支持，请转 JPG/PNG）",
}

# ─── 默认闸门（与 ImageConfig 默认值对齐，配置由 plugin 注入覆盖） ──
DEFAULT_MAX_IMAGES_PER_FILE = 8
DEFAULT_MAX_IMAGE_MB = 2.0
DEFAULT_MAX_MEDIA_TOTAL_MB = 20.0
DEFAULT_MIN_PIXELS = 64
DEFAULT_MIN_BYTES = 4 * 1024
DEFAULT_MAX_ASPECT = 10.0
DEFAULT_CONCURRENCY = 2
DEFAULT_DAILY_BUDGET = 30
DEFAULT_MAX_OUTPUT_TOKENS = 512
DEFAULT_TIMEOUT = 60.0

#: 提示词（与方案 §2.3 一致）。要求自包含：模型看不到用户对话，只看到这张图。
_PROMPT = (
    "描述这张图片。若含文字请完整转录；若为图表请说明数据要点（坐标轴、图例、"
    "关键数值与趋势）；若为界面截图请说明界面元素与功能。"
    "不要臆测图片之外的内容，不要输出「这张图片显示」这类空话。不超过 200 字。"
)


# ─── 数据结构 ────────────────────────────────────────────────────
@dataclass
class ExtractedImage:
    """从文件里抽出来的一张待识别图片。

    `origin` 是给模型看的来源标注（如「第 12 页」「word/media/image3.png」），
    最终会拼进描述文本的前缀里，让模型知道这段文字来自图而不是正文。

    `compress_note` 非空表示**压缩阶段就已经判定这张图救不回来**（入口超限 /
    解码失败 / 压到质量地板仍超单张上限）。它由 `fr_image_compress` 填写，
    `filter_reason` 会原样透出——否则一条准确的「已压缩至 2.6MB 仍超限」会被
    泛化的「图片过大」覆盖掉，用户不知道为什么压了还不行。
    """

    data: bytes
    fmt: str  # 已规范化的 MIME 子类型：png/jpeg/gif/webp/bmp
    origin: str = ""
    index: int = 0
    compress_note: str = ""

    @property
    def size_bytes(self) -> int:
        return len(self.data)

    @property
    def digest(self) -> str:
        """内容哈希。同图去重键（一份 docx 里同一个 logo 出现 20 次是常态）。"""
        return hashlib.sha256(self.data).hexdigest()


@dataclass
class ImageDescription:
    """一张图片的识别结果。`text` 为空表示未识别（跳过或失败），`reason` 说明原因。"""

    text: str = ""
    origin: str = ""
    index: int = 0
    reason: str = ""
    skipped: bool = False
    failed: bool = False


@dataclass
class DescribeStats:
    """一次文件处理里图片通道的统计，供日志与状态命令使用。"""

    candidates: int = 0
    deduped: int = 0
    filtered: int = 0
    described: int = 0
    failed: int = 0
    budget_denied: int = 0
    compressed: int = 0
    saved_bytes: int = 0
    seconds: float = 0.0
    notes: list[str] = field(default_factory=list)

    def summary(self) -> str:
        parts = [f"候选 {self.candidates}"]
        if self.deduped:
            parts.append(f"去重 {self.deduped}")
        if self.compressed:
            saved = self.saved_bytes / 1024
            saved_txt = f"{saved:.0f}KB" if saved < 1024 else f"{saved / 1024:.1f}MB"
            parts.append(f"压缩 {self.compressed}（省 {saved_txt}）")
        if self.filtered:
            parts.append(f"过滤 {self.filtered}")
        if self.budget_denied:
            parts.append(f"预算拒绝 {self.budget_denied}")
        parts.append(f"识别 {self.described}")
        if self.failed:
            parts.append(f"失败 {self.failed}")
        parts.append(f"{self.seconds:.1f}s")
        return "，".join(parts)


# ─── 尺寸读取（零依赖，只读头部） ────────────────────────────────
def image_size(data: bytes) -> Optional[tuple[int, int]]:
    """读图片像素尺寸；读不出返回 None（不当错误，退化为只看字节数）。

    刻意不引 Pillow：插件「核心格式零依赖」的原则，且只为拿宽高装一个图像库不值当。
    PNG 读 IHDR、GIF/BMP 读固定偏移、JPEG 扫 SOF 段、WebP 按变体分流。
    """
    if not data:
        return None
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            # IHDR 紧跟签名：长度(4) + "IHDR"(4) + 宽(4) + 高(4) —— 大端
            if len(data) >= 24 and data[12:16] == b"IHDR":
                w, h = struct.unpack(">II", data[16:24])
                return int(w), int(h)
            return None
        if data[:6] in (b"GIF87a", b"GIF89a"):
            if len(data) >= 10:
                w, h = struct.unpack("<HH", data[6:10])
                return int(w), int(h)
            return None
        if data[:2] == b"BM":
            if len(data) >= 26:
                w, h = struct.unpack("<ii", data[18:26])
                return abs(int(w)), abs(int(h))
            return None
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return _webp_size(data)
        if data[:3] == b"\xff\xd8\xff":
            return _jpeg_size(data)
    except (struct.error, ValueError, IndexError):
        return None
    return None


def _webp_size(data: bytes) -> Optional[tuple[int, int]]:
    """WebP 三种变体：VP8X（扩展，含 canvas 尺寸）/ VP8L（无损）/ VP8（有损）。"""
    if len(data) < 30:
        return None
    chunk = data[12:16]
    try:
        if chunk == b"VP8X":
            # canvas 宽度/高度各 3 字节（24 位小端），值 = 实际像素 - 1
            w = int.from_bytes(data[24:27], "little") + 1
            h = int.from_bytes(data[27:30], "little") + 1
            return w, h
        if chunk == b"VP8L":
            bits = int.from_bytes(data[21:25], "little")
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            return w, h
        if chunk == b"VP8 ":
            # 起始码 9d 01 2a 之后是 14 位宽、14 位高
            if data[23:26] == b"\x9d\x01\x2a" and len(data) >= 30:
                w = struct.unpack("<H", data[26:28])[0] & 0x3FFF
                h = struct.unpack("<H", data[28:30])[0] & 0x3FFF
                return int(w), int(h)
    except (struct.error, IndexError):
        return None
    return None


#: JPEG SOF 标记（C0-CF 除去 C4/C8/CC，那几个不是帧头）
_SOF_MARKERS = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
)


def _jpeg_size(data: bytes) -> Optional[tuple[int, int]]:
    """扫 JPEG 段找 SOF：跳过非 SOF 段，遇到 SOF 读高度与宽度。

    只扫前 64KB —— SOF 一定在图像数据（SOS）之前，正常文件前几百字节就能命中；
    限制扫描长度是为了防止畸形文件让这段跑满整个 buffer。
    """
    pos = 2
    limit = min(len(data), 65536)
    while pos + 4 <= limit:
        if data[pos] != 0xFF:
            pos += 1
            continue
        marker = data[pos + 1]
        if marker == 0xFF:  # 填充字节
            pos += 1
            continue
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:  # 无长度字段
            pos += 2
            continue
        seg_len = struct.unpack(">H", data[pos + 2 : pos + 4])[0]
        if marker in _SOF_MARKERS and pos + 9 <= limit:
            h, w = struct.unpack(">HH", data[pos + 5 : pos + 9])
            return int(w), int(h)
        if marker == 0xDA:  # SOS：之后是压缩数据，SOF 不该在这之后
            return None
        pos += 2 + seg_len
    return None


# ─── 单张过滤 ────────────────────────────────────────────────────
def sniff_image_format(head: bytes) -> str:
    """按文件头魔数判图片格式；认不出返回空串。

    为什么需要它：`file` 段送来的图片常带着错扩展名甚至没有扩展名（真机形态：
    适配器把文件名退化成占位名「附件」），而 `_append_image_content` 会拿 MIME
    去拼 data URL —— 用错扩展名会让 VLM 收到「声称是 png 实为 jpeg」的字节。
    判定依据与 `file_parser.detect_format` 的图片分支保持一致（同一组魔数），
    但这里返回的是**规范化后的 MIME 子类型**（jpeg 而非 jpg），直接可用。
    """
    if not head:
        return ""
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:2] == b"BM":
        return "bmp"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return ""


def filter_reason(
    img: ExtractedImage,
    *,
    max_image_bytes: int = int(DEFAULT_MAX_IMAGE_MB * 1024 * 1024),
    min_pixels: int = DEFAULT_MIN_PIXELS,
    min_bytes: int = DEFAULT_MIN_BYTES,
    max_aspect: float = DEFAULT_MAX_ASPECT,
) -> str:
    """返回跳过该图的原因；空串表示可以通过。

    四道过滤都对应「送了纯浪费钱」的明确形态：小于 64×64 多是图标/项目符号，
    压缩后仍不足 4KB 说明已无信息量，宽高比 >10:1 是分隔线/横幅，格式不在白名单则
    VLM 读不了。

    **`compress_note` 优先**：压缩阶段已给出更准确的原因（「已压缩至 2.6MB 仍超
    上限」），不该被这里泛化的「图片过大」覆盖。
    """
    if img.compress_note:
        return img.compress_note
    if img.fmt not in IMAGE_EXTENSIONS:
        return IMAGE_RECOGNIZED_UNSUPPORTED.get(img.fmt, f"格式 {img.fmt} 不支持")
    if img.size_bytes < max(0, min_bytes):
        return f"图片过小（{img.size_bytes} 字节 < {min_bytes}）"
    if max_image_bytes and img.size_bytes > max_image_bytes:
        return (
            f"图片过大（{img.size_bytes / 1024 / 1024:.1f}MB > "
            f"{max_image_bytes / 1024 / 1024:.1f}MB）"
        )
    size = image_size(img.data)
    if size:
        w, h = size
        if w < min_pixels or h < min_pixels:
            return f"像素过小（{w}×{h} < {min_pixels}×{min_pixels}）"
        if h > 0:
            aspect = max(w / h, h / w)
            if max_aspect and aspect > max_aspect:
                return f"宽高比极端（{w}×{h}，{aspect:.1f}:1）"
    return ""


# ─── 日预算（按张累计 + 惰性滚动） ────────────────────────────────
class ImageBudget:
    """每日图片识别张数预算。

    语义（v1.10.0 定案）：**按张累计**，一份 8 图文档吃掉 8 个名额；跨天**惰性滚动**
    清零（比对 `time.strftime("%Y-%m-%d")`，与 video.daily_budget 同一套实现，不引入
    定时任务）。`limit<=0` 表示不限制。

    `take(count)` 采用**部分放行**：只剩 3 个名额时申请 8 张，返回 3——
    识别前 3 张、其余记「预算不足跳过」。这比「整份拒绝」有用：至少能给出一部分图的内容，
    而整份拒绝会让一份 8 图文档因差 1 个名额完全无图。
    """

    def __init__(self, limit: int = DEFAULT_DAILY_BUDGET) -> None:
        self.limit = max(0, int(limit or 0))
        self._day = ""
        self._used = 0

    def _roll(self) -> None:
        today = time.strftime("%Y-%m-%d")
        if self._day != today:
            self._day = today
            self._used = 0

    @property
    def used_today(self) -> int:
        self._roll()
        return self._used

    @property
    def remaining(self) -> int:
        if self.limit <= 0:
            return -1  # 不限
        self._roll()
        return max(0, self.limit - self._used)

    def take(self, count: int) -> int:
        """申请 count 个名额，返回实际授予数（0 表示全拒）。"""
        n = max(0, int(count or 0))
        if n == 0:
            return 0
        if self.limit <= 0:
            return n
        self._roll()
        available = max(0, self.limit - self._used)
        granted = min(n, available)
        self._used += granted
        return granted

    def refund(self, count: int) -> None:
        """调用失败时退回名额：失败不该计入预算，否则一次网络抖动会白吃一天配额。"""
        n = max(0, int(count or 0))
        if n:
            self._used = max(0, self._used - n)


# ─── 去重与候选准备 ──────────────────────────────────────────────
def prepare_candidates(
    images: list[ExtractedImage],
    *,
    max_images: int = DEFAULT_MAX_IMAGES_PER_FILE,
    max_media_bytes: int = int(DEFAULT_MAX_MEDIA_TOTAL_MB * 1024 * 1024),
    max_image_bytes: int = int(DEFAULT_MAX_IMAGE_MB * 1024 * 1024),
    min_pixels: int = DEFAULT_MIN_PIXELS,
    min_bytes: int = DEFAULT_MIN_BYTES,
    max_aspect: float = DEFAULT_MAX_ASPECT,
    stats: Optional[DescribeStats] = None,
) -> list[ExtractedImage]:
    """过滤 + 去重 + 截断，产出真正要送 VLM 的清单。

    顺序有意义：
    1. **先过滤**（格式/大小/尺寸）——省掉后面的哈希计算；
    2. **再去重**（sha256）——同一 logo 出现 20 次只识别一次；
    3. **再按文件媒体总量截断**——防止「8 张各 1.9MB」把内存与 base64 放大撑爆；
    4. **最后按张数截断**——`max_images` 是最终上限。
    """
    st = stats if stats is not None else DescribeStats()
    st.candidates += len(images)

    kept: list[ExtractedImage] = []
    seen: set[str] = set()
    total_bytes = 0

    for img in images:
        reason = filter_reason(
            img,
            max_image_bytes=max_image_bytes,
            min_pixels=min_pixels,
            min_bytes=min_bytes,
            max_aspect=max_aspect,
        )
        if reason:
            st.filtered += 1
            st.notes.append(f"跳过一图：{reason}")
            continue
        digest = img.digest
        if digest in seen:
            st.deduped += 1
            continue
        seen.add(digest)
        # 文件媒体总量闸门：超了就停（不是跳过单张继续找小的，那会让「顺序」决定结果，
        # 不如明确截断——用户能从前缀看到「仅识别前 N 张」）
        if max_media_bytes and total_bytes + img.size_bytes > max_media_bytes:
            remaining = len(images) - len(kept)
            st.filtered += max(0, remaining)
            st.notes.append(
                f"图片总量达上限 {max_media_bytes / 1024 / 1024:.0f}MB，"
                f"其余 {max(0, remaining)} 张不再送识别"
            )
            break
        total_bytes += img.size_bytes
        kept.append(img)
        if max_images and len(kept) >= max_images:
            leftover = len(images) - len(kept)
            if leftover > 0:
                st.filtered += leftover
                st.notes.append(f"单文件图片上限 {max_images} 张，其余 {leftover} 张未识别")
            break
    return kept


# ─── VLM 调用 ────────────────────────────────────────────────────
def build_prompt(img: ExtractedImage) -> list[dict[str, Any]]:
    """构造宿主 `llm.generate` 的消息体（data URL 写法）。

    格式不符合 `_parse_data_url_image` 的强校验会直接 ValueError，
    所以这里用 `_FORMAT_ALIASES` 规范化过 MIME 子类型，并确保 base64 无换行。
    """
    fmt = _FORMAT_ALIASES.get(img.fmt, img.fmt)
    b64 = base64.b64encode(img.data).decode("ascii")
    return [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": _PROMPT},
                {"type": "image_url", "image_url": f"data:image/{fmt};base64,{b64}"},
            ],
        }
    ]


GenerateFn = Callable[..., Awaitable[Any]]


async def _describe_one(
    img: ExtractedImage,
    *,
    generate: GenerateFn,
    task_name: str,
    max_tokens: int,
    timeout: float,
    log: Callable[[str], None] = _LOGGER.info,
) -> ImageDescription:
    """识别一张图。任何异常都转成 `failed` 结果，绝不向上抛。

    为什么不抛：图片是**增强项**。一张图识别失败不该让整份文档的正文入库失败
    （D5 定案：无 vlm 任务时跳过图片、正文照常入库）。同理单张超时/模型拒答
    也只影响这一张。
    """
    prompt = build_prompt(img)
    try:
        coro = generate(
            prompt=prompt,
            task_name=task_name,
            max_tokens=max_tokens,
        )
        if timeout and timeout > 0:
            result = await asyncio.wait_for(coro, timeout=timeout)
        else:
            result = await coro
    except asyncio.TimeoutError:
        return ImageDescription(
            origin=img.origin, index=img.index, reason=f"识别超时（{timeout:.0f}s）", failed=True
        )
    except Exception as e:  # noqa: BLE001  # 模型拒答/网络/路由缺失都在这里
        return ImageDescription(
            origin=img.origin, index=img.index, reason=f"{type(e).__name__}: {e}", failed=True
        )

    if not isinstance(result, dict):
        return ImageDescription(
            origin=img.origin, index=img.index, reason="返回结构异常（非 dict）", failed=True
        )
    if not result.get("success"):
        reason = str(result.get("reasoning") or result.get("error") or "unknown")
        return ImageDescription(
            origin=img.origin, index=img.index, reason=f"模型未返回结果（{reason}）", failed=True
        )
    text = str(result.get("response") or "").strip()
    if not text:
        return ImageDescription(
            origin=img.origin, index=img.index, reason="模型返回空描述", failed=True
        )
    return ImageDescription(text=text, origin=img.origin, index=img.index)


async def describe_images(
    images: list[ExtractedImage],
    *,
    generate: GenerateFn,
    task_name: str = "vlm",
    max_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
    concurrency: int = DEFAULT_CONCURRENCY,
    timeout: float = DEFAULT_TIMEOUT,
    budget: Optional[ImageBudget] = None,
    stats: Optional[DescribeStats] = None,
    log: Callable[[str], None] = _LOGGER.info,
) -> list[ImageDescription]:
    """并发识别一批图片（D6 定案：并发 2 路、**阻塞入库**）。

    并发为什么不取 8：瞬时 8 路 VLM 容易撞宿主限流，而 8 张 × 单张 3s 串行要 24s，
    已经超出「用户以为文件丢了」的感知窗口。2 路约 10s，与 `embed_concurrency`
    的既有默认值同口径。

    为什么阻塞入库：非阻塞（正文先入库、描述后台补）需要处理「描述晚到如何追加
    chunk」，v1.10.0 不值得为省 10 秒引入这套复杂度。10s 在 `_parsing` 通告的容忍内。
    """
    st = stats if stats is not None else DescribeStats()
    if not images:
        return []

    started = time.perf_counter()
    # 预算申请在**调用前**一次性完成（按张累计，部分放行）
    granted = len(images)
    if budget is not None:
        granted = budget.take(len(images))
        if granted < len(images):
            st.budget_denied += len(images) - granted
            st.notes.append(
                f"今日图片识别名额不足：申请 {len(images)} 张，授予 {granted} 张"
                + (f"（上限 {budget.limit}/天）" if budget.limit else "")
            )
    todo = images[:granted]

    results: list[ImageDescription] = []
    if todo:
        sem = asyncio.Semaphore(max(1, int(concurrency or 1)))

        async def _run(img: ExtractedImage) -> ImageDescription:
            async with sem:
                return await _describe_one(
                    img,
                    generate=generate,
                    task_name=task_name,
                    max_tokens=max_tokens,
                    timeout=timeout,
                    log=log,
                )

        gathered = await asyncio.gather(*(_run(img) for img in todo), return_exceptions=True)
        refund = 0
        for item in gathered:
            if isinstance(item, BaseException):
                # gather(return_exceptions=True) 理论上不会到这里（_describe_one 已全兜住），
                # 但保留一道防线：任何漏出的异常都当作失败，不让它中断整批。
                results.append(ImageDescription(reason=f"{type(item).__name__}: {item}", failed=True))
                refund += 1
                continue
            results.append(item)
            if item.failed:
                refund += 1
        # 失败的名额退回：一次模型抖动不该吃掉当天配额
        if budget is not None and refund:
            budget.refund(refund)

    described = sum(1 for r in results if r.text)
    failed = sum(1 for r in results if r.failed)
    st.described += described
    st.failed += failed
    st.seconds += time.perf_counter() - started
    for r in results:
        if r.failed and r.reason:
            st.notes.append(f"一图未识别：{r.reason}")
    if images[granted:]:
        st.notes.append(f"{len(images) - granted} 张因预算不足未识别")
    return results


def format_descriptions(
    results: list[ImageDescription],
    *,
    total: Optional[int] = None,
    max_chars: int = 0,
) -> str:
    """把识别结果拼成注入用的文本块。

    形态（方案 §2.9）：每行一条，带「[图片 3/8 · 位置：第 12 页]」这样的来源前缀——
    既让检索能命中「那张销售图说明了什么」，也让模型知道这段是**图**不是正文。

    `max_chars>0` 时按字符预算截断（D10 定案：图片描述单独限一个额度，
    不占 `direct_inject_max_chars` 的正文额度）。
    """
    ok = [r for r in results if r.text]
    if not ok:
        return ""
    n = total if total else len(ok)
    lines: list[str] = []
    used = 0
    for r in ok:
        label = f"[图片 {r.index + 1}/{n}"
        if r.origin:
            label += f" · 位置：{r.origin}"
        label += "]"
        line = f"{label} {r.text}"
        if max_chars and used + len(line) > max_chars:
            if not lines:  # 第一条就超限：截断正文而不是整条丢弃
                lines.append(line[:max_chars])
            lines.append(f"（图片描述已按 {max_chars} 字上限截断，其余未展示）")
            break
        lines.append(line)
        used += len(line)
    return "\n".join(lines)


__all__ = [
    "IMAGE_EXTENSIONS",
    "IMAGE_RECOGNIZED_UNSUPPORTED",
    "ExtractedImage",
    "ImageDescription",
    "DescribeStats",
    "ImageBudget",
    "image_size",
    "sniff_image_format",
    "filter_reason",
    "prepare_candidates",
    "build_prompt",
    "describe_images",
    "format_descriptions",
]