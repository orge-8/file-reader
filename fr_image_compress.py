# -*- coding: utf-8 -*-
"""送 VLM 前的图片压缩（v1.10.0，决策 D12-D21）。

定位
----
本模块只做一件事：把 `ExtractedImage` 的字节压到「VLM 能吃、且不超单张上限」
的形态，返回新的字节与**与之匹配的 `fmt`**。它不判断该不该识别（那是
`fr_image.filter_reason`）、不调模型、不碰磁盘。

为什么单独成模块
----------------
`fr_image.py` 现有一套用例全部用 `struct` 手拼图片头、一次 Pillow 都不调，
证明「闸门语义」可以在零依赖下回归。把 Pillow 引进去会让那批测试与 C 扩展
版本耦合。拆开后两个模块各自可单测，`fr_image` 的「无宿主环境可测」承诺
继续成立。

为什么长边是 2048（D13）
------------------------
OpenAI high-detail 的预处理是「装进 2048×2048 框（不放大）→ 短边收到 768 →
切 512×512 tile」。所以长边压到 2048 与 provider 自己压**结果一致**，
再往下压（如 1568）纯损失小字清晰度，而长边 4000 的图压到 2048 能省下大半
传输字节。

⚠️ **不会省 token**：provider 无论如何都会压到同一尺寸，4000×3000 与
2048×1536 都变成相近的 tile 数。本模块买的是传输字节、超时风险、请求体
上限，不是省钱。

为什么编 WebP 而不是 JPEG（D18）
--------------------------------
真机四场景实测（长边统一 2048，Pillow 12.3.0）：

| 场景 | PNG | JPEG q85 4:4:4 | WebP q85 method=2 |
| --- | --- | --- | --- |
| 文字表格截图 | 633 KB | 305 KB | **175 KB**（−42%） |
| UI/代码截图 | 273 KB | 175 KB | **73 KB**（−58%） |
| 自然照片 | 4291 KB | 1214 KB | 1211 KB（−0%） |
| 图表 | 11 KB | 62 KB | **8 KB**（−87%） |

画质还更好（文字截图平均绝对误差 0.34 vs 0.55，P99 6 vs 9）——WebP 的预测
模式对强边缘更聪明，不需要靠色度子采样让步。但**纯随机噪声上是反例**：
WebP 4656 KB vs JPEG 2592 KB（+80%）。这正是 D20 退回链存在的理由。

三级保险（D20）
---------------
任一档若压完**比原图还大**，就换编码器再试一次，仍大则用原图：

    WebP(q) → JPEG(q, subsampling=0) → 原图

只对「当前这一档」换编码器，不重跑整个阶梯（否则耗时翻倍）。三者都变大时
返回原始字节且 `changed=False`。

两条硬约束
----------
1. **确定性**：不写 EXIF、不写 tIME/chunk 时间戳。同输入必须同输出，否则
   `ExtractedImage.digest`（sha256）去重失效——一份 docx 里同一个 logo 会
   被识别 20 次。
2. **`fmt` 必须与字节同步**：宿主 `_parse_data_url_image` 强校验 `data:image/`
   前缀，改了字节不改 `fmt` 会拼出「声称 png 实为 webp」的 data URL。

架构约束（maibot-plugin-dev 铁律 8）
------------------------------------
不出现 `self.ctx`；不 import `maibot_sdk`；不发起网络请求。Pillow 缺失时
整模块降级为「不压缩」，绝不让插件加载失败。
"""

from __future__ import annotations

import asyncio
import io
import time
from dataclasses import dataclass, field, replace
from typing import Any, Optional

from fr_image import ExtractedImage, image_size

# ─── 默认值（与 plugin.ImageConfig 的字段默认值一一对应） ────────
#: 长边上限。对齐 OpenAI high-detail 的 2048 框，见模块 docstring。
DEFAULT_MAX_EDGE = 2048
#: 起始质量。
DEFAULT_QUALITY = 85
#: 硬地板。降到这条线仍超限就拒，不再为省字节把图压成马赛克。
DEFAULT_QUALITY_FLOOR = 70
#: 重试次数（连同首轮共 3 档）。上限 3，再多耗时翻倍而收益趋零。
DEFAULT_MAX_RETRIES = 2
#: 入口闸门（MB）。不解码先看字节，防解压炸弹。
DEFAULT_MAX_INPUT_MB = 20.0
#: 入口像素闸门。≈8000×5000，覆盖手机原图；PNG 头可声明 20000×20000，
#: 那种图解码要 1.6GB 内存。
DEFAULT_MAX_PIXELS = 40_000_000
#: WebP 编码 method。m2 是实测性价比拐点（截图 137ms / 照片 330ms）；
#: m4/m6 只再省 2% 而耗时翻 2-4 倍。
DEFAULT_WEBP_METHOD = 2

#: 每档的缩放递减量。首轮 1.00，重试 1 → 0.85，重试 2 → 0.70。
_SCALE_STEP = 0.15
#: 每档的质量递减量。首轮 q0，重试 1 → q0−10，重试 2 → q0−20（撞地板则取地板）。
_QUALITY_STEP = 10

#: 宿主 `openai_client.py:345` 原样透传的格式集合。
#: 不在这里的格式（bmp / gif）会被宿主解码后**重存成 PNG**——体积极可能回到
#: 未压缩量级，压缩的收益全作废。所以快速通道必须排除它们，强制重编码。
#: 参考：`SUPPORTED_OPENAI_IMAGE_FORMATS = {"jpeg", "png", "webp"}`（宿主 1.4.8）。
_HOST_PASSTHROUGH_FORMATS: frozenset = frozenset({"jpeg", "png", "webp"})


# ─── Pillow 延迟导入与哨兵降级 ───────────────────────────────────
#: (Image, ImageOps) 或 None。模块级缓存，避免每次压缩都走一遍 import 开销。
_PIL_MODULES: Optional[tuple[Any, Any]] = None
_PIL_TRIED = False
_PIL_ERROR = ""


def _pil() -> Optional[tuple[Any, Any]]:
    """惰性导入 Pillow。失败只记原因、返回 None，绝不抛。

    为什么不在模块顶部直接 `from PIL import ...`：Pillow 虽是 manifest 硬依赖，
    但手工部署（把插件目录拷进 plugins 而没跑 pip）时仍可能缺。缺了应当
    「不压缩、原图直送」，而不是让整个插件 import 失败。
    """
    global _PIL_MODULES, _PIL_TRIED, _PIL_ERROR
    if _PIL_TRIED:
        return _PIL_MODULES
    _PIL_TRIED = True
    try:
        from PIL import Image, ImageOps  # noqa: PLC0415  # 刻意延迟

        _PIL_MODULES = (Image, ImageOps)
    except Exception as e:  # noqa: BLE001  # ImportError / 损坏的安装都在这里
        _PIL_ERROR = f"{type(e).__name__}: {e}"
        _PIL_MODULES = None
    return _PIL_MODULES


def pil_available() -> bool:
    """Pillow 是否可用。供状态命令与自检显示。"""
    return _pil() is not None


def pil_error() -> str:
    """Pillow 不可用时的原因（可用时为空串）。"""
    _pil()
    return _PIL_ERROR


def webp_available() -> bool:
    """Pillow 是否带 WebP 编码支持。

    个别精简打包（如某些 Alpine wheel）会缺 libwebp，此时 `features.check("webp")`
    为 False —— 整条链自动降级为 JPEG，等价于未上 WebP 前的方案。
    """
    if _pil() is None:
        return False
    try:
        from PIL import features  # noqa: PLC0415

        return bool(features.check("webp"))
    except Exception:  # noqa: BLE001
        return False


# ─── 结果数据结构 ────────────────────────────────────────────────
@dataclass
class CompressOutcome:
    """一张图的压缩结果。

    `reason` 非空 = **送到这里就救不回来了**（入口闸门拒 / 解码失败 /
    压到地板仍超限）。调用方应把它写进 `ExtractedImage.compress_note`，
    让 `filter_reason` 原样透出这条准确原因，而不是泛化成「图片过大」。

    `changed=False` 且 `reason` 为空 = 快速通道命中（原样返回，零成本零损失）。
    """

    data: bytes
    fmt: str
    changed: bool = False
    before_bytes: int = 0
    after_bytes: int = 0
    quality: int = 0
    scale: float = 1.0
    steps: int = 0
    reason: str = ""
    note: str = ""

    @property
    def saved_bytes(self) -> int:
        return max(0, self.before_bytes - self.after_bytes)


@dataclass
class CompressBatch:
    """一批图的压缩汇总，供 plugin 侧一次性并入 `DescribeStats`。"""

    images: list[ExtractedImage] = field(default_factory=list)
    compressed: int = 0
    saved_bytes: int = 0
    rejected: int = 0
    deduped: int = 0
    seconds: float = 0.0
    notes: list[str] = field(default_factory=list)


# ─── 编解码小工具 ────────────────────────────────────────────────
def _mb(n: int) -> str:
    return f"{max(0, int(n)) / 1024 / 1024:.2f}MB"


def _resampling(Image: Any) -> Any:
    """LANCZOS 重采样。Pillow <9.1 没有 `Image.Resampling` 枚举，回落顶层常量。"""
    return getattr(getattr(Image, "Resampling", Image), "LANCZOS")


def _has_alpha(im: Any) -> bool:
    if im.mode in ("RGBA", "LA", "PA"):
        return True
    return im.mode == "P" and "transparency" in im.info


def _flatten(im: Any, Image: Any) -> Any:
    """带 alpha 的图合成到白底，返回 RGB。

    为什么必须自己 paste 而不是 `convert("RGB")`：后者对 RGBA 是**丢弃 alpha
    通道**，透明区域会保留它原来的 RGB 值——PNG 里通常是 (0,0,0)，于是透明背景
    变成**黑底**，深色文字全部消失。白底合成才是「看起来和截图一致」的做法。

    只在退回 JPEG 那一档用（WebP 原生支持 alpha，见 D19）。
    """
    if im.mode != "RGBA":
        im = im.convert("RGBA")
    canvas = Image.new("RGB", im.size, (255, 255, 255))
    canvas.paste(im, mask=im.split()[-1])
    return canvas


def _prepare_mode(im: Any, fmt: str, Image: Any) -> Any:
    """把任意模式规范成目标编码器能吃的模式。

    WebP：有 alpha → RGBA（原生保透明，D19），无 alpha → RGB。
    JPEG：有 alpha → 白底合成，无 alpha → RGB。
    """
    if fmt == "jpeg":
        if _has_alpha(im):
            return _flatten(im, Image)
        return im if im.mode == "RGB" else im.convert("RGB")
    if _has_alpha(im):
        return im if im.mode == "RGBA" else im.convert("RGBA")
    return im if im.mode == "RGB" else im.convert("RGB")


def _open_image(Image: Any, data: bytes) -> Any:
    """解码入口。单独抽出来是为了让测试能 monkeypatch 它，证明「闸门在解码前生效」。"""
    return Image.open(io.BytesIO(data))


def _encode(im: Any, fmt: str, quality: int, method: int) -> bytes:
    """编码一帧。

    **刻意不传 `exif=` / `icc_profile=`**：任何元数据都可能带时间戳，
    让同输入产生不同字节，digest 去重会整条失效（见模块 docstring 硬约束 1）。
    """
    buf = io.BytesIO()
    if fmt == "webp":
        im.save(buf, format="WEBP", quality=int(quality), method=int(method))
    else:
        # subsampling=0 = 4:4:4，不做色度子采样。文档类图像的文字边缘全靠它，
        # 4:2:0 会让小字发虚；体积代价在 WebP 方案里本来也不吃（默认走 WebP）。
        im.save(buf, format="JPEG", quality=int(quality), subsampling=0, optimize=True)
    return buf.getvalue()


def _resolve_format(prefer: str) -> str:
    """把配置值解析成实际编码格式。"""
    p = str(prefer or "").strip().lower()
    if p == "jpeg":
        return "jpeg"
    # "webp" 与 "auto" 在这里行为一致：缺 WebP 支持时只能退 JPEG，没有第三种选择。
    # 保留两个取值是为了让配置语义可读（auto = 「谁可用用谁」）。
    return "webp" if webp_available() else "jpeg"


def _ladder(quality: int, floor: int, retries: int) -> list[tuple[float, int]]:
    """生成压缩阶梯：[(scale, quality), ...]，首档为 (1.0, q0)。"""
    q0 = max(1, min(100, int(quality or DEFAULT_QUALITY)))
    f = max(1, min(q0, int(floor or DEFAULT_QUALITY_FLOOR)))
    n = max(0, min(3, int(retries)))
    out: list[tuple[float, int]] = []
    for i in range(n + 1):
        scale = round(max(0.1, 1.0 - _SCALE_STEP * i), 2)
        out.append((scale, max(f, q0 - _QUALITY_STEP * i)))
    return out


def _resize(im: Any, max_edge: int, scale: float, Image: Any) -> Any:
    """按「长边上限 × 档位缩放」等比缩小；**绝不放大**。

    不放大这条不是优化而是正确性：把小图放大后再编 WebP，字节变多、像素变糊、
    模型看到的还是同一张图，纯亏。测试 `test_no_upscale_when_scale_needed`
    专门守它。

    `max_edge<=0` 表示用户关掉了缩放这一层（只靠降质控字节），此时**完全不动尺寸**
    ——阶梯里的 scale 也不该生效，否则「0 = 不缩放」就名不副实。
    """
    if max_edge <= 0:
        return im
    w, h = im.size
    long_edge = max(w, h)
    cap = min(long_edge, int(max_edge))
    target = int(cap * scale)
    if target <= 0 or target >= long_edge:
        return im
    if w >= h:
        nw, nh = target, max(1, round(h * target / w))
    else:
        nh, nw = target, max(1, round(w * target / h))
    if nw >= w and nh >= h:  # 舍入后没变小，同样不放大
        return im
    return im.resize((nw, nh), _resampling(Image))


# ─── 单张压缩主流程 ──────────────────────────────────────────────
def compress_one(
    img: ExtractedImage,
    *,
    target_bytes: int,
    max_edge: int = DEFAULT_MAX_EDGE,
    quality: int = DEFAULT_QUALITY,
    quality_floor: int = DEFAULT_QUALITY_FLOOR,
    max_retries: int = DEFAULT_MAX_RETRIES,
    max_input_bytes: int = int(DEFAULT_MAX_INPUT_MB * 1024 * 1024),
    max_pixels: int = DEFAULT_MAX_PIXELS,
    fmt_pref: str = "webp",
    method: int = DEFAULT_WEBP_METHOD,
) -> CompressOutcome:
    """压一张图。任何异常都转成 `reason`，绝不向上抛。

    `target_bytes` 是**压缩目标**（单张上限），≤0 表示只控长边不限字节。
    """
    before = img.size_bytes
    unchanged = CompressOutcome(
        data=img.data, fmt=img.fmt, changed=False, before_bytes=before, after_bytes=before
    )

    if _pil() is None:
        unchanged.note = f"Pillow 不可用，原图直送（{_PIL_ERROR or '未知原因'}）"
        return unchanged
    Image, ImageOps = _pil()  # type: ignore[misc]

    # ① 入口闸门：只看字节，不解码。20MB 的图若真是 20000×20000，
    #    解码那一下就要 1.6GB，先把炸弹挡在 decode 之前。
    if max_input_bytes and before > max_input_bytes:
        unchanged.reason = (
            f"图片原始大小 {_mb(before)} 超过入口上限 {_mb(max_input_bytes)}"
            "（远大于正常图片，未解压以免内存爆）"
        )
        return unchanged

    # ② 快速通道：长边已在上限内、字节也不超目标 → 原样返回，不解码不重编。
    #    真实 8 图 docx 里通常 6-7 张命中此路，一条 PNG 小 logo 不会被无谓重编码。
    #    **但 BMP/GIF 例外**：它们不在宿主透传白名单里，宿主会把它们解码后
    #    重存成 PNG（体积回到未压缩量级）。对它们必须主动重编码成 webp/jpeg，
    #    否则「压了等于没压」，收益全被宿主那一步吃掉。
    size = image_size(img.data)
    fits_bytes = target_bytes <= 0 or before <= target_bytes
    fits_edge = max_edge <= 0 or (size is not None and max(size) <= max_edge)
    passthrough_ok = img.fmt in _HOST_PASSTHROUGH_FORMATS
    if fits_bytes and fits_edge and passthrough_ok:
        return unchanged

    # ③ 像素闸门：读头部声明即可判。声明与实际不符的畸形图由解码后的二次校验兜。
    if size and max_pixels and size[0] * size[1] > max_pixels:
        unchanged.reason = (
            f"图片像素 {size[0]}×{size[1]} 超过上限 {max_pixels}"
            "（解压需大量内存，已跳过）"
        )
        return unchanged

    # ④ 解码。exif_transpose 顺带摆正手机原图（Orientation=6 不摆正会送躺倒的图），
    #    并且剥掉 GPS 等隐私元数据。
    try:
        im = _open_image(Image, img.data)
        im.load()
        # 帧数必须在 exif_transpose **之前**读：它返回的是新对象，`n_frames`
        # 属性在复制后丢失（实测 GIF 走完变成 1，导致「只取首帧」的说明消失）。
        try:
            n_frames = int(getattr(im, "n_frames", 1) or 1)
        except Exception:  # noqa: BLE001
            n_frames = 1
        im = ImageOps.exif_transpose(im)
    except Exception as e:  # noqa: BLE001
        unchanged.reason = f"图片解码失败（{type(e).__name__}: {e}）；可能已损坏"
        return unchanged

    notes: list[str] = []
    if n_frames > 1:
        try:
            im.seek(0)
        except Exception:  # noqa: BLE001
            pass
        notes.append(f"动图（{n_frames} 帧）只取首帧")

    # ⑤ 解码后的像素复核：头部声明可能撒谎（也兜住没有头部尺寸可读的格式）。
    w, h = im.size
    if max_pixels and w * h > max_pixels:
        unchanged.reason = f"图片像素 {w}×{h} 超过上限 {max_pixels}（解压需大量内存，已跳过）"
        return unchanged

    fmt_primary = _resolve_format(fmt_pref)
    ladder = _ladder(quality, quality_floor, max_retries)
    best: Optional[tuple[bytes, str, int, float, int]] = None

    for idx, (scale, q) in enumerate(ladder):
        working = _resize(im, max_edge, scale, Image)

        # 主编码器。WebP 编码整体失败（缺 libwebp 但 features 却报 True 的边角
        # 打包）时降级为 JPEG 并把后续档位一起改掉，避免每档都白试一次。
        try:
            data = _encode(_prepare_mode(working, fmt_primary, Image), fmt_primary, q, method)
            fmt_used = fmt_primary
        except Exception as e:  # noqa: BLE001
            if fmt_primary != "jpeg":
                notes.append(f"{fmt_primary} 编码不可用（{type(e).__name__}），改用 JPEG")
                fmt_primary = "jpeg"
                try:
                    data = _encode(_prepare_mode(working, "jpeg", Image), "jpeg", q, method)
                    fmt_used = "jpeg"
                except Exception as e2:  # noqa: BLE001
                    unchanged.reason = f"图片重新编码失败（{type(e2).__name__}: {e2}）"
                    return unchanged
            else:
                unchanged.reason = f"图片重新编码失败（{type(e).__name__}: {e}）"
                return unchanged

        # ⑥ D20 退回链：压完反而更大 → 换 JPEG 试这一档，取小者。
        #    只换当前这档的编码器，不重跑阶梯（重跑会把耗时翻倍）。
        if len(data) > before and fmt_used != "jpeg":
            try:
                alt = _encode(_prepare_mode(working, "jpeg", Image), "jpeg", q, method)
                if len(alt) < len(data):
                    data, fmt_used = alt, "jpeg"
            except Exception:  # noqa: BLE001  # 备选编码失败就用主编码结果，不影响主流程
                pass

        # 两者都比原图大 ⇒ 这一档对「省字节」无贡献，跳过（scale 更小的档还有机会）
        if len(data) >= before:
            continue

        # `target_bytes<=0` = 只控长边、不限字节。此时**第一档就收工**：
        # 后续档位只会为了字节继续降画质，而用户已经说了不关心字节。
        # （这里若继续循环取「最小者」，就是在没有任何指标要求的情况下
        #  白白把 2048 压成 1433，纯损失清晰度。）
        if target_bytes <= 0:
            return CompressOutcome(
                data=data,
                fmt=fmt_used,
                changed=True,
                before_bytes=before,
                after_bytes=len(data),
                quality=q,
                scale=scale,
                steps=idx + 1,
                note="；".join(notes),
            )

        if len(data) <= target_bytes:
            return CompressOutcome(
                data=data,
                fmt=fmt_used,
                changed=True,
                before_bytes=before,
                after_bytes=len(data),
                quality=q,
                scale=scale,
                steps=idx + 1,
                note="；".join(notes),
            )

        if best is None or len(data) < len(best[0]):
            best = (data, fmt_used, q, scale, idx + 1)

    # ⑦ 走完阶梯
    if best is None:
        # 所有档都压完仍然 ≥ 原图字节。两种原因要分开说，否则用户看到
        # 「为什么没压」无从判断：是格式选错了，还是本来就压不动。
        why = "压缩后反而更大，已用原图"
        if not webp_available() and fmt_pref != "jpeg" and _resolve_format(fmt_pref) == "jpeg":
            why += "（当前环境缺少 WebP 编码支持，已退到 JPEG）"
        return CompressOutcome(
            data=img.data,
            fmt=img.fmt,
            changed=False,
            before_bytes=before,
            after_bytes=before,
            steps=len(ladder),
            note="；".join(notes + [why]),
        )

    best_data, best_fmt, best_q, best_scale, best_steps = best
    # 能到这里只剩一种情况：`target_bytes>0` 且所有档都超目标。
    # 报 best（最小者）的准确字节，让用户知道「压到地板还有多大」。
    return CompressOutcome(
        data=best_data,
        fmt=best_fmt,
        changed=True,
        before_bytes=before,
        after_bytes=len(best_data),
        quality=best_q,
        scale=best_scale,
        steps=best_steps,
        reason=(
            f"已压缩至 {_mb(len(best_data))} 仍超过单张上限 {_mb(target_bytes)}"
            f"（质量已降至 {best_q} 地板）"
        ),
        note="；".join(notes),
    )


# ─── 批量入口（异步） ────────────────────────────────────────────
def _run_batch(images: list[ExtractedImage], **kw: Any) -> CompressBatch:
    """同步跑一整批。**批内串行**，理由见 `compress_for_vlm`。"""
    batch = CompressBatch()
    cache: dict[str, CompressOutcome] = {}
    for img in images:
        digest = img.digest
        cached = cache.get(digest)
        is_repeat = cached is not None
        if is_repeat:
            # 同一 logo 在一份 docx 里出现 20 次是常态，压一次就够。
            batch.deduped += 1
            outcome = cached
        else:
            outcome = compress_one(img, **kw)
            cache[digest] = outcome

        batch.images.append(
            replace(img, data=outcome.data, fmt=outcome.fmt, compress_note=outcome.reason)
        )
        origin = img.origin or "一张图"
        if outcome.reason:
            batch.rejected += 1
            batch.notes.append(f"{origin}：{outcome.reason}")
        elif outcome.changed:
            # 计数只算「真的发生了一次压缩」，缓存命中不重复计：
            # 否则 3 张同图会报「压缩 3、省 3 倍字节」，日志直接骗人。
            if not is_repeat:
                batch.compressed += 1
                batch.saved_bytes += outcome.saved_bytes
        elif outcome.note and not is_repeat:
            batch.notes.append(f"{origin}：{outcome.note}")
    return batch


async def compress_for_vlm(
    images: list[ExtractedImage],
    *,
    target_bytes: int,
    max_edge: int = DEFAULT_MAX_EDGE,
    quality: int = DEFAULT_QUALITY,
    quality_floor: int = DEFAULT_QUALITY_FLOOR,
    max_retries: int = DEFAULT_MAX_RETRIES,
    max_input_bytes: int = int(DEFAULT_MAX_INPUT_MB * 1024 * 1024),
    max_pixels: int = DEFAULT_MAX_PIXELS,
    fmt_pref: str = "webp",
    method: int = DEFAULT_WEBP_METHOD,
) -> CompressBatch:
    """把一批图压到可送 VLM 的形态。**必须在闸门（`filter_reason`）之前调用。**

    为什么必须在前：`max_image_mb` 的语义已从「硬拒」变成「压缩目标」。若先
    过闸门，超限图会先被 `continue` 掉（`prepare_candidates`）或更早被
    `_read_image_file` 的磁盘预检 raise，压缩永远跑不到，「救超限图」就是空话。

    为什么整批一次 `to_thread` 且批内串行：8 张 4000×3000 并发解码的峰值内存
    约 350MB（真机 4GB 内存 + `data_budget_mb=192` 承受不起）；串行峰值≈单张
    60MB。实测 4000×3000 解码+缩放+编码约 0.39s/张，8 张全需压约 3.1s，
    而 8 张 VLM 调用本身要 12–24s —— 压缩不是瓶颈，没必要为它冒 OOM 的风险。

    Pillow 不可用或 `images` 为空时原样返回，`notes` 里留一条原因。
    """
    if not images:
        return CompressBatch()
    if not pil_available():
        return CompressBatch(
            images=list(images),
            notes=[f"Pillow 不可用，跳过压缩（{_PIL_ERROR or '未知原因'}）"],
        )

    started = time.perf_counter()
    batch = await asyncio.to_thread(
        _run_batch,
        list(images),
        target_bytes=target_bytes,
        max_edge=max_edge,
        quality=quality,
        quality_floor=quality_floor,
        max_retries=max_retries,
        max_input_bytes=max_input_bytes,
        max_pixels=max_pixels,
        fmt_pref=fmt_pref,
        method=method,
    )
    batch.seconds = round(time.perf_counter() - started, 3)
    return batch


# ─── 自检样例 ────────────────────────────────────────────────────
def _self_check_sample(width: int = 320, height: int = 200) -> bytes:
    """现造一张**可解码**的样例图，供 `_run_self_check` 用。

    为什么不能用 plugin 里那个 `_SELF_CHECK_PNG`：它是 1×1、70 字节的硬编码
    PNG，`im.load()` 实抛 `OSError: broken data stream when reading image file`
    —— 连解码都过不了，压不了。这里用 `effect_noise` 生成带真实像素数据的图
    （噪声也恰好是 WebP 的最差场景，能让 D20 退回链在自检里也跑一遍）。
    """
    pil = _pil()
    if pil is None:
        return b""
    Image, _ = pil
    im = Image.effect_noise((int(width), int(height)), 64).convert("RGB")
    buf = io.BytesIO()
    im.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


__all__ = [
    "DEFAULT_MAX_EDGE",
    "DEFAULT_QUALITY",
    "DEFAULT_QUALITY_FLOOR",
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_MAX_INPUT_MB",
    "DEFAULT_MAX_PIXELS",
    "DEFAULT_WEBP_METHOD",
    "CompressOutcome",
    "CompressBatch",
    "pil_available",
    "pil_error",
    "webp_available",
    "compress_one",
    "compress_for_vlm",
]