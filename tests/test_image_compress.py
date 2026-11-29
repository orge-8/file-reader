# -*- coding: utf-8 -*-
"""v1.10.0：送 VLM 前的图片压缩（fr_image_compress）。

这套测试守的是四条**会静默出错**的性质——它们都不会崩，只会悄悄变差：

1. **不放大**：小图被硬拉到 2048 就是字节膨胀 + 画质变糊，且看不出异常；
2. **`fmt` 与字节同步**：改了编码格式不改 `fmt`，宿主 `_parse_data_url_image`
   会拼出「声称 png 实为 webp」的 data URL —— 到模型端才 400；
3. **确定性**：编码带时间戳 ⇒ 同图两次压缩字节不同 ⇒ sha256 去重全废
   （一份 docx 里同一个 logo 被识别 20 次，白烧 20 份钱）；
4. **压完不能变大**：WebP 在纯噪声上比 JPEG 大 80%，没有退回链就是负优化。

另守两条安全性质（解压炸弹）：入口字节闸门与像素闸门都必须在**解码之前**生效，
否则一张声明 20000×20000 的 PNG 一解码就要 1.6GB。
"""

import asyncio
import io
import struct
import zlib

import pytest

import fr_image as fi
import fr_image_compress as fc

# Pillow 是 manifest 硬依赖，但测试环境（如手工部署）可能缺——缺了跳过而非误报
pytestmark = pytest.mark.skipif(
    not fc.pil_available(), reason=f"Pillow 不可用：{fc.pil_error()}"
)


# ─── 造可解码样例（零额外依赖：手拼 PNG） ────────────────────────
def _chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def png(w: int = 200, h: int = 200, *, alpha: bool = False, noise: int = 0, palette: bool = False) -> bytes:
    """手拼一张**真正可解码**的 PNG。

    `noise>0` → 伪随机像素（压缩器的最差输入，用来触发 D20 退回链）；
    `alpha` → 带 alpha 通道，四角全透明（验证 WebP 保 alpha）；
    `palette` → 调色板模式 + tRNS 透明（验证 P 模式转换路径）。
    """
    if alpha:
        color_type, px = 6, 4  # RGBA
        m = 40  # 边框宽度：必须够宽，否则 LANCZOS 缩放会把单像素透明角插值成半透明
        def _px(x, y):
            if x < m or y < m or x >= w - m or y >= h - m:
                return bytes((0, 0, 0, 0))
            return bytes((200, 60, 40, 255))
    elif palette:
        color_type, px = 3, 1  # 调色板索引
        def _px(x, y):
            return bytes((0 if (x + y) % 2 else 1,))
    else:
        color_type, px = 2, 3  # RGB
        def _px(x, y):
            if noise:
                s = (x * 1103515245 + y * 12345 + noise) & 0x7FFFFFFF
                return bytes(((s >> 16) & 0xFF, (s >> 8) & 0xFF, s & 0xFF))
            return bytes((40, 90, 160))

    raw = b"".join(b"\x00" + b"".join(_px(x, y) for x in range(w)) for y in range(h))
    body = _chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, color_type, 0, 0, 0))
    if palette:
        body += _chunk(b"PLTE", bytes((255, 0, 0, 0, 0, 255)))
        body += _chunk(b"tRNS", bytes((0, 255)))  # 索引 0 全透明
    body += _chunk(b"IDAT", zlib.compress(raw, 6)) + _chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + body


def bmp(w: int = 120, h: int = 90) -> bytes:
    """手拼 24 位 BMP（BMP 不在宿主白名单之外的通道会出现，验证转码）。"""
    row = b"".join(bytes((30, 120, 200)) for _ in range(w))
    pad = (-w * 3) % 4
    rows = b"".join(row + b"\x00" * pad for _ in range(h))
    header = struct.pack("<2sIHHI", b"BM", 54 + len(rows), 0, 0, 54)
    info = struct.pack("<IiiHHIIiiII", 40, w, h, 1, 24, 0, len(rows), 2835, 2835, 0, 0)
    return header + info + rows


def gif2frame(w: int = 300, h: int = 200) -> bytes:
    """两帧 GIF89a，用 Pillow 现造。

    手拼 GIF 的 LZW 数据流很容易写出解不开的文件（实测连 Pillow 都报
    `UnidentifiedImageError`），而 Pillow 本来就在依赖里，没必要自己造轮子。
    这里只需要「真的是两帧」，不关心画面内容。
    """
    Image, _ = fc._pil()
    frames = [Image.new("P", (w, h), color=0), Image.new("P", (w, h), color=1)]
    for f in frames:
        # 必须给调色板：没有 palette 时 Pillow 会把两帧当同一张图合并成单帧，
        # `n_frames` 变成 1，整个「只取首帧」的用例就是空跑。
        f.putpalette([0, 0, 0, 255, 255, 255] + [0] * (256 * 3 - 6))
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
    data = buf.getvalue()
    assert Image.open(io.BytesIO(data)).n_frames == 2, "样例必须真的是两帧"
    return data


def img(data: bytes, fmt: str = "png", origin: str = "test") -> fi.ExtractedImage:
    return fi.ExtractedImage(data=data, fmt=fmt, origin=origin)


def size_of(data: bytes):
    return fi.image_size(data)


# ─── 1. 快速通道：不该动的图一个字节都不动 ─────────────────────
def test_fast_path_returns_identical_bytes():
    """长边在上限内、字节也达标：原样返回，不解码不重编。

    真实 8 图 docx 里通常 6-7 张命中此路。重编码会无谓地损失一丢丢画质，
    还会把「本来能过的图」压成另一种格式（多一层不确定性）。
    """
    src = png(300, 200)
    out = fc.compress_one(img(src), target_bytes=10 * 1024 * 1024, max_edge=2048)
    assert out.changed is False
    assert out.data is src or out.data == src, "快速通道必须原样返回原始字节"
    assert out.fmt == "png", "不该改格式"
    assert out.before_bytes == out.after_bytes == len(src)
    assert not out.reason and not out.note


def test_fast_path_skips_decode_for_undecodable_bytes():
    """假 PNG（只有头没有数据）也必须走快速通道通过——证明不解码。

    这同时是一条性能证据：不解码意味着连 Pillow 都没碰，纯头部读尺寸。
    """
    fake = (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">II", 200, 200)
        + b"\x08\x02\x00\x00\x00"
        + b"x" * 5000
    )
    out = fc.compress_one(img(fake), target_bytes=10 * 1024 * 1024, max_edge=2048)
    assert out.changed is False, "不解码就该走通，不能报解码失败"
    assert out.data == fake
    assert not out.reason


def test_fast_path_respects_target_bytes():
    """字节超目标时**不能**走快速通道（否则超限图永远救不回来）。"""
    src = png(900, 700)  # 约 3.9KB，超过 1.5KB 目标但可达（纯色图压缩率高）
    assert len(src) > 1500, "样例必须真的超过目标，否则这条测不到压缩"
    out = fc.compress_one(img(src), target_bytes=1500, max_edge=2048)
    assert out.changed is True, "字节超目标必须真的压"
    assert out.after_bytes <= 1500, f"压完 {out.after_bytes} 仍超目标 1500"


# ─── 2. 不放大 ─────────────────────────────────────────────────
def test_no_upscale_when_scale_needed():
    """小图不论怎么压都不该变大：scale 阶梯只缩不放。

    删掉 `_resize` 里 `target >= long_edge: return im` 这行，这条必红。
    """
    src = png(120, 90)
    out = fc.compress_one(img(src), target_bytes=0, max_edge=2048)
    if out.changed:
        w, h = size_of(out.data)
        assert max(w, h) <= 120, f"小图被放大了：{w}×{h} > 120"


def test_no_upscale_at_ladder_scales():
    """直接测 `_resize`：任何 scale 都不能让长边超过原图。

    **必须包含 scale>1**：阶梯里的 scale 恒 ≤1，所以「不放大」若不测这条边界，
    实现里拆掉保护也照样绿。scale=2.0/10.0 是对未来的防御——有人调阶梯步长或
    引入新的放大档（比如「小图放大到 2048 再送」这种想法）时不至于静默变大。
    """
    Image, _ = fc._pil()
    im = Image.open(io.BytesIO(png(120, 90)))
    for max_edge in (2048, 100, 60, 0):
        for scale in (1.0, 0.85, 0.7, 0.5, 2.0, 10.0):
            out = fc._resize(im, max_edge, scale, Image)
            assert max(out.size) <= max(im.size), (
                f"max_edge={max_edge} scale={scale} 把图放大了: {out.size} > {im.size}"
            )


# ─── 3. 长边上限 ───────────────────────────────────────────────
def test_long_edge_capped_to_2048():
    """长边超 2048 的图必须被压到 ≤2048，且保持宽高比。"""
    src = png(600, 400)
    out = fc.compress_one(img(src), target_bytes=0, max_edge=200)
    assert out.changed
    w, h = size_of(out.data)
    assert max(w, h) <= 200, f"长边未压到上限: {w}×{h}"
    assert abs(w / h - 600 / 400) < 0.05, f"宽高比失真: {w}×{h}"


def test_max_edge_zero_means_no_scaling():
    """`compress_max_edge=0` = 不缩放，只按字节降质（用户可关掉这一层）。

    此时阶梯里的 scale 也不该生效——否则「0 = 不缩放」名不副实。
    """
    src = png(900, 700)  # 3935B > 1500B 目标，且 webp 不缩放能压到 1250B 左右
    out = fc.compress_one(img(src), target_bytes=1500, max_edge=0)
    assert out.changed, "只降质也必须真的压"
    assert out.fmt == "webp", "应重新编码过（不靠尺寸也能降下来）"
    w, h = size_of(out.data)
    assert (w, h) == (900, 700), f"max_edge=0 时不该缩放，实际 {w}×{h}"


# ─── 4. 格式与 fmt 同步 ────────────────────────────────────────
def test_text_screenshot_becomes_webp():
    """文档类图像默认编 WebP——这是本轮四场景实测结论的落地点。

    实测（长边 2048，Pillow 12.3.0）：文字表格截图 PNG 633KB → JPEG 305KB
    → WebP 175KB。若哪天改回 JPEG，这条会红，逼人回头看重测数据。

    ⚠️ 用长边而不是字节触发压缩：纯色图 PNG 只有几 KB，`target_bytes` 要么
    大到不触发压缩、要么小到只能交给阶梯。用「长边超限」既稳定又贴合真实场景
    （文档截图通常远超 2048）。
    """
    # 照片型（噪声）不是必需，但纯色图 PNG 只有几 KB，压完 WebP 未必更小，
    # 会撞上 D20 退回链而看不出「选了哪种编码器」。噪声图才稳定落在 WebP 胜出区。
    src = png(900, 700, noise=3)
    out = fc.compress_one(img(src), target_bytes=0, max_edge=512)
    assert out.changed
    assert out.fmt == "webp", f"默认应编 WebP，实际 {out.fmt}"
    assert fi.sniff_image_format(out.data[:12]) == "webp", "字节必须是真 WebP"
    assert max(size_of(out.data)) <= 512, "长边应被压到上限"


def test_bmp_converted_to_webp():
    """BMP 不在宿主白名单里：必须借压缩转成 WebP（否则宿主会过一遍 PNG 重编码）。

    宿主 `openai_client.py:345` 只对 `{jpeg,png,webp}` 原样透传，其余格式
    （含 BMP）会解码后重存 PNG——体积回到未压缩量级，压缩的收益全部作废。
    """
    src = bmp(600, 450)
    out = fc.compress_one(img(src, "bmp"), target_bytes=0, max_edge=2048)
    assert out.changed, f"BMP 必须被转码（不在宿主透传白名单）: {out.note}"
    assert out.fmt == "webp", f"BMP 应转成 WebP，实际 {out.fmt}"
    assert out.after_bytes < out.before_bytes


def test_declared_fmt_matches_sniffed_bytes():
    """`fmt` 必须与实际字节一致——宿主 `_parse_data_url_image` 强校验前缀。

    把返回值里的 `fmt` 强行写成 `img.fmt`（原来的格式），这条必红，
    `test_direct_image_oversize_is_compressed_then_described` 也会红。
    """
    for src, src_fmt in ((png(900, 700, noise=3), "png"), (bmp(600, 450), "bmp")):
        out = fc.compress_one(img(src, src_fmt), target_bytes=0, max_edge=512)
        assert out.changed, f"{src_fmt} 应被压缩（缩放或格式转码）"
        sniffed = fi.sniff_image_format(out.data[:12])
        assert out.fmt == sniffed, f"声明 {out.fmt} 实际 {sniffed}（data URL 前缀会错配）"


def test_format_jpeg_when_configured():
    """`compress_format="jpeg"`：给不认 WebP 的中转端点留的退路。"""
    src = png(900, 700, noise=3)
    out = fc.compress_one(img(src), target_bytes=0, max_edge=512, fmt_pref="jpeg")
    assert out.fmt == "jpeg"
    assert fi.sniff_image_format(out.data[:12]) == "jpeg"


def test_format_auto_falls_back_when_webp_unavailable(monkeypatch):
    """`auto` 在 WebP 不可用时自动降 JPEG（精简打包缺 libwebp 的兜底）。"""
    monkeypatch.setattr(fc, "webp_available", lambda: False)
    src = png(900, 700, noise=3)
    out = fc.compress_one(img(src), target_bytes=0, max_edge=512, fmt_pref="auto")
    assert out.fmt == "jpeg", f"WebP 不可用时该降 JPEG，实际 {out.fmt}"


# ─── 5. 质量阶梯 ───────────────────────────────────────────────
def test_quality_steps_down_but_never_below_floor():
    """压不下来时逐档降质，但每档质量都不低于地板。"""
    src = png(600, 400, noise=5)
    out = fc.compress_one(
        img(src), target_bytes=1024, max_edge=2048, quality=85, quality_floor=70, max_retries=2
    )
    assert out.quality >= 70, f"质量降到地板以下: {out.quality}"
    assert out.steps <= 3, f"档数超上限: {out.steps}"


def test_quality_floor_is_hard():
    """地板是硬的：`_ladder` 任何一档都不该低于 floor。

    去掉 `_ladder` 里的 `max(f, ...)`，这条必红（会产出 q65/q55）。
    """
    ladder = fc._ladder(85, 70, 2)
    assert [q for _s, q in ladder] == [85, 75, 70], f"阶梯不对: {ladder}"
    ladder2 = fc._ladder(50, 70, 1)  # floor 高于起始质量：地板要能兜住
    assert all(q >= 50 for _s, q in ladder2), f"地板高于起始时不该越压越低: {ladder2}"


def test_max_retries_caps_ladder():
    """重试次数受配置控制，且硬上限 3（再多耗时翻倍而收益趋零）。"""
    assert len(fc._ladder(85, 70, 0)) == 1
    assert len(fc._ladder(85, 70, 1)) == 2
    assert len(fc._ladder(85, 70, 2)) == 3
    assert len(fc._ladder(85, 70, 9)) == 4, "应被硬钳到 3 次重试（共 4 档）"


def test_ladder_scales_shrink_monotonically():
    """每档 scale 递减且不小于 0.1（防止压成缩略图）。"""
    scales = [s for s, _q in fc._ladder(85, 70, 2)]
    assert scales == sorted(scales, reverse=True), f"scale 应递减: {scales}"
    assert min(scales) >= 0.1, f"scale 过小: {scales}"


# ─── 6. 透明通道（D19：WebP 原生保 alpha） ─────────────────────
def test_transparent_png_keeps_alpha_as_webp():
    """含 alpha 的 PNG 转 WebP 后透明区域仍是透明的（不做白底合成）。

    D19 曾计划「白底合成再转」，实测 RGBA→WebP 回读 `(0,0,0,0)` 完好，
    于是撤销白底那一步。这条锁住那个结论。
    """
    src = png(1000, 800, alpha=True)
    out = fc.compress_one(img(src), target_bytes=0, max_edge=512)
    assert out.fmt == "webp"
    Image, _ = fc._pil()
    im = Image.open(io.BytesIO(out.data)).convert("RGBA")
    # 不查最外沿像素：WebP 有损会把 alpha 边缘做平滑（实测角落从 0 变 195），
    # 这是编码器特性不是缺陷。查「中心仍不透明」+「整体存在透明白色区域」即可。
    assert im.getpixel((im.size[0] // 2, im.size[1] // 2))[3] == 255, "实体区域应仍不透明"
    corner = im.getpixel((3, 3))[3]
    assert corner < 64, f"边框应保留透明（alpha 通道丢了），实际 alpha={corner}"
    assert out.after_bytes < out.before_bytes, "不该比原图大"


def test_alpha_flattened_only_when_falling_back_to_jpeg():
    """退回 JPEG 那一档才做白底合成，且必须是**白**底不是黑底。

    把 `_flatten` 换成 `convert("RGB")`，这条必红（透明区域会变 (0,0,0)）。
    """
    src = png(1000, 800, alpha=True)
    out = fc.compress_one(img(src), target_bytes=0, max_edge=512, fmt_pref="jpeg")
    assert out.fmt == "jpeg"
    Image, _ = fc._pil()
    im = Image.open(io.BytesIO(out.data)).convert("RGB")
    # 取四角与上边缘若干点：透明区域必须接近纯白（黑底会明显变暗）
    pts = [(3, 3), (im.size[0] - 4, 3), (3, im.size[1] - 4)]
    for pt in pts:
        r, g, b = im.getpixel(pt)
        assert r > 180 and g > 180 and b > 180, f"{pt} 透明区域应是白底，实际 {(r, g, b)}"


def test_palette_with_transparency_is_converted():
    """P 模式带 tRNS：必须先转 RGBA 再编 WebP，否则透明信息丢失或报错。"""
    # 调色板 + 两色棋盘 PNG 只有 1.7KB，压完 WebP 反而更大 → 会走 D20 退回原图。
    # 这条只验证「能正常编码不抛异常」，不要求 net 变小（体积大小另有用例守）。
    src = png(400, 300, palette=True)
    out = fc.compress_one(img(src), target_bytes=0, max_edge=512, fmt_pref="jpeg")
    assert not out.reason, f"调色板图压不了: {out.reason}"
    assert out.fmt in ("jpeg", "png")


# ─── 7. D20 退回链：压完变大就退 ──────────────────────────────
def test_grows_then_falls_back_to_jpeg(monkeypatch):
    """WebP 压完更大时，退回链要改用 JPEG 把图救下来，不能直接交白卷。

    WebP 在纯噪声上比 JPEG 大 80%（实测 4656KB vs 2592KB），所以 D20 规定
    「变大就换编码器再试」。删掉这段退回逻辑，这条必红：`continue` 跳过后
    `best is None`，会退回**原图**并 `changed=False` —— 一张本来 JPEG 能压到
    一半的图就这么白放过去了。

    这里用桩编码器精确构造「webp 变大、jpeg 变小」的场景，而不是靠找一张
    真图碰运气（真图上很难同时满足这两个条件）。
    """
    src = png(900, 700)  # 长边 900 > 512，确保走压缩路径而不是快速通道
    before = len(src)

    def _encode(im, fmt, quality, method):
        if fmt == "webp":
            return b"W" * (before * 2)   # 模拟 WebP 变大
        return b"J" * (before // 2)      # 模拟 JPEG 明显变小

    monkeypatch.setattr(fc, "_encode", _encode)
    out = fc.compress_one(img(src), target_bytes=0, max_edge=512)
    assert out.changed is True, f"JPEG 明明更小，不该放弃压缩: {out.note}"
    assert out.fmt == "jpeg", f"应退回 JPEG，实际 {out.fmt}"
    assert out.after_bytes == before // 2, f"应取 JPEG 那份，实际 {out.after_bytes}"


def test_all_larger_returns_original(monkeypatch):
    """三级都变大 → 返回原图且 `changed=False`（负优化不如不压）。"""
    src = png(1000, 800)

    # 把编码器换成「永远输出比输入大」的假实现，模拟最坏情况
    def _huge(im, fmt, quality, method):
        return b"Z" * (2 * len(src))

    monkeypatch.setattr(fc, "_encode", _huge)
    out = fc.compress_one(img(src), target_bytes=1024, max_edge=2048)
    assert out.changed is False, "全都变大时不该声称压成功"
    assert out.data == src, "应退回原图"
    assert out.fmt == "png", "退回原图时 fmt 也要还原"
    assert "反而更大" in out.note, f"应说明为什么没压: {out.note}"
    assert not out.reason, "变大不算「救不回来」，不该报 reason（用户仍可识别原图）"


# ─── 8. GIF：只取首帧 ─────────────────────────────────────────
def test_gif_uses_first_frame_only():
    """动图只取首帧并说明原因（VLM 拿不到动画，传全场帧是浪费）。"""
    src = gif2frame()
    out = fc.compress_one(img(src, "gif"), target_bytes=0, max_edge=2048)
    assert "首帧" in out.note, f"应说明只取首帧: {out.note}"


# ─── 9. 安全闸门：必须在解码之前 ───────────────────────────────
def test_entry_gate_rejects_before_decode(monkeypatch):
    """超入口字节上限：不解码直接拒。

    用 monkeypatch 把 `_open_image` 换成会抛异常的桩——如果实现先解码，
    这条会拿到「解码失败」而不是「超过入口上限」，测试就红了。
    """
    def _boom(*a, **kw):
        raise AssertionError("入口闸门失效：不应解码")

    monkeypatch.setattr(fc, "_open_image", _boom)
    out = fc.compress_one(img(png(200, 200), fmt="png"), target_bytes=0, max_input_bytes=100)
    assert "入口上限" in out.reason, f"应报入口闸门: {out.reason}"
    assert out.data == png(200, 200) or not out.changed


def test_pixel_bomb_rejected_before_decode(monkeypatch):
    """头部声明超大像素：解码前就拒（20000×20000 RGBA 解码要 1.6GB）。"""
    def _boom(*a, **kw):
        raise AssertionError("像素闸门失效：不应解码")

    monkeypatch.setattr(fc, "_open_image", _boom)
    src = (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">II", 20000, 20000)
        + b"\x08\x06\x00\x00\x00"
        + b"x" * 5000
    )
    out = fc.compress_one(img(src), target_bytes=0, max_pixels=1_000_000)
    assert "像素" in out.reason and "上限" in out.reason, f"应报像素闸门: {out.reason}"


def test_corrupt_oversize_reports_decode_failure():
    """过得了两道闸门但解不开：报解码失败（不能说「过大」，那会误导）。"""
    src = (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">II", 800, 600)
        + b"\x08\x02\x00\x00\x00"
        + b"x" * 50000  # IDAT 全是垃圾
    )
    out = fc.compress_one(img(src), target_bytes=1024, max_edge=2048)
    assert "解码失败" in out.reason, f"应报解码失败: {out.reason}"
    assert not out.changed


# ─── 10. 确定性（去重的前提） ─────────────────────────────────
def test_deterministic_two_runs_identical():
    """同输入两次压缩必须字节完全相同。

    编码里带 EXIF/tIME 时间戳，这条必红；而它的后果是
    `ExtractedImage.digest`（sha256）去重全废，同 logo 被识别 N 次。
    """
    src = png(400, 300, noise=13)
    a = fc.compress_one(img(src), target_bytes=0, max_edge=2048)
    b = fc.compress_one(img(src), target_bytes=0, max_edge=2048)
    assert a.data == b.data, "两次压缩结果不同（去重会失效）"
    assert a.fmt == b.fmt and a.quality == b.quality and a.steps == b.steps


def test_deterministic_across_quality_ladder():
    """走完整阶梯（多档）也要确定性——多档更容易混进随机量。"""
    src = png(600, 400, noise=17)
    kw = dict(target_bytes=1024, max_edge=2048, quality=85, quality_floor=70, max_retries=2)
    a = fc.compress_one(img(src), **kw)
    b = fc.compress_one(img(src), **kw)
    assert a.data == b.data
    assert a.steps == b.steps >= 1


# ─── 11. 批量：去重与顺序 ─────────────────────────────────────
def test_batch_dedupes_encode_by_digest():
    """批内同内容的图只压一次（同 logo 出现 20 次是 docx 常态）。"""
    same = png(900, 700)
    batch = asyncio.run(
        fc.compress_for_vlm(
            [img(same, "png", "a"), img(same, "png", "b"), img(same, "png", "c")],
            target_bytes=0,
            max_edge=512,  # 必须触发重编码，否则三张都走快速通道、dedup 测不到
        )
    )
    assert batch.deduped == 2, f"应命中 2 次缓存，实际 {batch.deduped}"
    assert batch.compressed == 1, f"只该压 1 次，实际 {batch.compressed}"
    assert len(batch.images) == 3, "顺序与张数必须保留（编号不能错乱）"


def test_batch_keeps_order_and_marks_rejections():
    """批内拒绝的图要带 `compress_note`，其余原样，顺序不变。"""
    good = png(900, 700)
    hopeless = (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">II", 800, 600)
        + b"\x08\x02\x00\x00\x00"
        + b"x" * 50000
    )
    batch = asyncio.run(
        fc.compress_for_vlm(
            [img(good, "png", "好图"), img(hopeless, "png", "坏图")],
            target_bytes=1500,
            max_edge=512,
        )
    )
    assert [i.origin for i in batch.images] == ["好图", "坏图"], "顺序必须保留"
    assert batch.rejected == 1
    assert "解码失败" in batch.images[1].compress_note
    assert batch.images[0].compress_note == ""
    assert any("坏图" in n for n in batch.notes), f"notes 应指明是哪张: {batch.notes}"


def test_batch_empty_returns_empty():
    """空批不报错、不做任何事（少数文件没有图的常规路径）。"""
    batch = asyncio.run(fc.compress_for_vlm([], target_bytes=1024))
    assert batch.images == [] and batch.compressed == 0


def test_batch_records_saved_bytes():
    """批量统计要能报出省下多少字节（供 DescribeStats 汇总）。"""
    batch = asyncio.run(
        fc.compress_for_vlm([img(png(900, 700), "png")], target_bytes=0, max_edge=200)
    )
    assert batch.compressed == 1
    assert batch.saved_bytes > 0, "应统计省下的字节"


# ─── 12. 降级：Pillow 缺失 ────────────────────────────────────
def test_pil_missing_degrades(monkeypatch):
    """Pillow 不可用时压缩整体跳过：原图直送，不让插件加载失败。"""
    monkeypatch.setattr(fc, "_PIL_MODULES", None)
    monkeypatch.setattr(fc, "_PIL_TRIED", True)
    monkeypatch.setattr(fc, "_PIL_ERROR", "ImportError: 模拟缺失")
    assert fc.pil_available() is False

    src = png(400, 300)
    out = fc.compress_one(img(src), target_bytes=1024, max_edge=2048)
    assert out.changed is False
    assert out.data == src
    assert "Pillow" in out.note, f"应说明为何没压: {out.note}"

    batch = asyncio.run(fc.compress_for_vlm([img(src)], target_bytes=1024))
    assert batch.compressed == 0
    assert batch.images[0].data == src
    assert any("Pillow" in n for n in batch.notes)


def test_self_check_sample_is_decodable():
    """自检样例必须真的能解码——`_SELF_CHECK_PNG`（1×1、70 字节）实测解不开。"""
    sample = fc._self_check_sample(320, 200)
    assert sample, "样例为空"
    Image, _ = fc._pil()
    im = Image.open(io.BytesIO(sample))
    im.load()  # 抛 OSError 就说明样例不可用
    assert im.size == (320, 200)


def test_self_check_sample_exercises_real_compression():
    """自检样例要走完整压缩路径且满足三条自检断言（与 plugin 自检同口径）。"""
    sample = fc._self_check_sample(320, 200)
    a = fc.compress_one(img(sample), target_bytes=8 * 1024 * 1024, max_edge=200)
    b = fc.compress_one(img(sample), target_bytes=8 * 1024 * 1024, max_edge=200)
    assert a.changed, "自检样例必须真的被压缩（否则自检变空跑）"
    assert max(size_of(a.data)) <= 200
    assert fi.sniff_image_format(a.data[:12]) == a.fmt
    assert a.data == b.data