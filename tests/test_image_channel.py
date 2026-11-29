# -*- coding: utf-8 -*-
"""v1.10.0：文件内嵌图片视觉通道（fr_image）。

这套测试守的是「图片是增强项，不能拖垮正文」这条底线（D5 定案）：
一张图识别失败、模型没配 vlm 任务、超时、预算用尽，都必须**安静降级**，
绝不能让整份文档的正文入库失败。

另外守住三组容易写错的细节：
  - 尺寸解析必须零依赖（PNG/GIF/BMP/JPEG/WebP 四种变体，BMP 负高度要取绝对值）；
  - 去重必须在**过滤之后**做（省哈希），且在**截断之前**（同 logo 不重复烧钱）；
  - 预算必须**部分放行**（差 1 张也不让整份文档无图）且失败**退回**名额。
"""

import asyncio
import struct

import pytest

import fr_image as fi


# ─── 工具：造最小合法图片头（不用 Pillow） ─────────────────────
def png(w: int = 200, h: int = 200, payload: int = 5000) -> bytes:
    """PNG：签名 + IHDR(宽高) + 填充字节（内容不同 ⇒ 哈希不同）。"""
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">II", w, h)
        + b"\x08\x02\x00\x00\x00"
        + b"x" * payload
    )


def gif(w: int = 320, h: int = 240) -> bytes:
    return b"GIF89a" + struct.pack("<HH", w, h) + b"\x00" * 100


def bmp(w: int = 100, h: int = 50) -> bytes:
    return b"BM" + b"\x00" * 16 + struct.pack("<ii", w, h) + b"\x00" * 100


def jpeg(w: int = 1920, h: int = 1080) -> bytes:
    data = b"\xff\xd8"
    data += b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    data += b"\xff\xc0" + struct.pack(">H", 17) + b"\x08" + struct.pack(">HH", h, w)
    data += b"\x03" + b"\x01" * 9
    return data


def webp_vp8x(w: int = 1024, h: int = 768) -> bytes:
    return (
        b"RIFF"
        + struct.pack("<I", 30)
        + b"WEBP"
        + b"VP8X"
        + struct.pack("<I", 10)
        + b"\x00" * 4
        + (w - 1).to_bytes(3, "little")
        + (h - 1).to_bytes(3, "little")
    )


def img(data: bytes, fmt: str = "png", origin: str = "p", index: int = 0) -> fi.ExtractedImage:
    return fi.ExtractedImage(data=data, fmt=fmt, origin=origin, index=index)


# ─── 尺寸解析（零依赖） ──────────────────────────────────────────
@pytest.mark.parametrize(
    "maker,expected",
    [
        (lambda: png(800, 600), (800, 600)),
        (lambda: gif(320, 240), (320, 240)),
        (lambda: jpeg(1920, 1080), (1920, 1080)),
        (lambda: webp_vp8x(1024, 768), (1024, 768)),
    ],
)
def test_image_size_zero_dependency(maker, expected):
    """四种格式都要能读宽高，且不依赖 Pillow。"""
    assert fi.image_size(maker()) == expected


def test_image_size_bmp_negative_height_is_absolute():
    """BMP 用负高度表示自上而下位图——不能返回负数，否则宽高比判据会算出负值。"""
    assert fi.image_size(bmp(100, -50)) == (100, 50)


def test_image_size_unknown_returns_none():
    """读不出尺寸返回 None（退化为只看字节数），不当错误。"""
    assert fi.image_size(b"") is None
    assert fi.image_size(b"not an image at all") is None


# ─── 过滤 ────────────────────────────────────────────────────────
def test_filter_rejects_vector_formats():
    """EMF/WMF 是矢量，VLM 读不了——必须带可读原因跳过。"""
    reason = fi.filter_reason(img(b"x" * 50000, fmt="emf"))
    assert "EMF" in reason


def test_filter_rejects_heic_with_actionable_hint():
    """HEIC 是 iPhone 相册默认格式，必须给「转 JPG/PNG」这种可执行动作。"""
    reason = fi.filter_reason(img(b"x" * 50000, fmt="heic"))
    assert "HEIC" in reason and "JPG" in reason


def test_filter_rejects_tiny_pixels():
    """小于 64×64 多是图标/项目符号，送模型纯浪费。"""
    reason = fi.filter_reason(img(png(20, 20, payload=5000)))
    assert "像素过小" in reason


def test_filter_rejects_tiny_bytes():
    """小于 4KB 压缩后已无信息量。"""
    reason = fi.filter_reason(img(png(200, 200, payload=100)))
    assert "过小" in reason


def test_filter_rejects_oversized():
    """超过单张上限不送（VLM 会自行缩放，白传字节）。"""
    big = img(png(200, 200, payload=int(3 * 1024 * 1024)))
    reason = fi.filter_reason(big, max_image_bytes=2 * 1024 * 1024)
    assert "过大" in reason


def test_filter_rejects_extreme_aspect():
    """>10:1 是分隔线/横幅。"""
    reason = fi.filter_reason(img(png(1200, 80, payload=5000)))
    assert "宽高比" in reason


def test_filter_passes_normal_image():
    assert fi.filter_reason(img(png(800, 600, payload=5000))) == ""


# ─── 候选准备：过滤 → 去重 → 截断 ────────────────────────────────
def test_dedup_same_content():
    """同一 logo 出现多次只识别一次（一份 docx 里出现 20 次是常态）。"""
    same = png(200, 200, payload=5000)
    images = [img(same, origin=f"p{i}", index=i) for i in range(3)]
    st = fi.DescribeStats()
    kept = fi.prepare_candidates(images, stats=st)
    assert len(kept) == 1
    assert st.deduped == 2


def test_max_images_truncation_reported():
    """单文件上限要截断并记一条提示（用户能知道「只识别了前 N 张」）。

    每张的内容必须**显著不同**——只差 1 字节的填充会被 sha256 去重合并，
    测到的就变成「去重」而不是「截断」了（这个坑第一次写测试时踩到过）。
    """
    images = [img(png(200, 200, payload=5000 + i * 500), origin=f"p{i}", index=i) for i in range(5)]
    st = fi.DescribeStats()
    kept = fi.prepare_candidates(images, max_images=2, stats=st)
    assert len(kept) == 2
    assert st.deduped == 0, "内容各不相同，不该发生去重"
    assert any("上限 2 张" in n for n in st.notes)


def test_media_total_budget_stops_extraction():
    """文件媒体总量闸门：防止「8 张各 1.9MB」把内存与 base64 放大撑爆。

    每张内容要各不相同，否则会被先去重、走不到总量闸门。
    """
    images = [
        img(png(200, 200, payload=1000 * 1000 + i * 1000), origin=f"p{i}", index=i)
        for i in range(5)
    ]
    st = fi.DescribeStats()
    kept = fi.prepare_candidates(images, max_media_bytes=2 * 1024 * 1024, stats=st)
    assert 1 <= len(kept) <= 2, "总量上限 2MB 下只应留下 1~2 张 1MB 的图"
    assert st.deduped == 0, "内容各不相同，不该发生去重"
    assert any("总量达上限" in n for n in st.notes)


# ─── 预算：部分放行 + 失败退回 ──────────────────────────────────
def test_budget_partial_grant():
    """差 1 张也不整份拒绝——只剩 3 个名额就识别 3 张，其余记提示。"""
    b = fi.ImageBudget(limit=3)
    assert b.take(8) == 3
    assert b.remaining == 0
    assert b.take(1) == 0


def test_budget_unlimited():
    b = fi.ImageBudget(limit=0)
    assert b.take(100) == 100
    assert b.remaining == -1


def test_budget_refund():
    """失败的名额要退回：一次模型抖动不该吃掉一整天配额。"""
    b = fi.ImageBudget(limit=5)
    b.take(4)
    assert b.used_today == 4
    b.refund(2)
    assert b.used_today == 2


def test_budget_rolls_over_on_new_day(monkeypatch):
    """跨天惰性清零（与 video.daily_budget 同一套实现，不引入定时任务）。"""
    b = fi.ImageBudget(limit=2)
    b.take(2)
    assert b.remaining == 0
    monkeypatch.setattr(fi.time, "strftime", lambda fmt: "1970-01-02")
    assert b.remaining == 2


# ─── 调用链路：失败必须安静降级（D5 底线） ──────────────────────
def _imgs(n: int = 3) -> list[fi.ExtractedImage]:
    return [img(png(200, 200, payload=5000 + i), origin=f"p{i}", index=i) for i in range(n)]


def test_vlm_task_missing_degrades_silently():
    """宿主没配 vlm 任务（Host 抛 ValueError）→ 不抛出，只返回失败结果。

    这是市场发布的硬伤场景：别人装了插件但没建 vlm 任务，
    不能因此让每份带图文档的正文都入不了库。
    """

    async def gen(**_kw):
        raise ValueError("未找到名为 `vlm` 的模型配置")

    async def run():
        st = fi.DescribeStats()
        b = fi.ImageBudget(limit=10)
        return await fi.describe_images(
            _imgs(), generate=gen, budget=b, stats=st, concurrency=2, timeout=1.0
        )

    results = asyncio.run(run())
    assert all(r.failed for r in results), "任务缺失时应全部标记失败"
    assert all(not r.text for r in results)
    assert fi.format_descriptions(results) == "", "全失败时描述块必须为空，正文照常入库"


def test_timeout_does_not_raise():
    """单张超时只影响这一张。"""

    async def gen(**_kw):
        await asyncio.sleep(5)
        return {"success": True, "response": "不该到这"}

    async def run():
        st = fi.DescribeStats()
        return await fi.describe_images(_imgs(2), generate=gen, stats=st, timeout=0.05)

    results = asyncio.run(run())
    assert all(r.failed for r in results)
    assert any("超时" in r.reason for r in results)


def test_model_failure_flag_handled():
    """模型返回 success=False（内容审核等）→ 记为失败，不当作成功。"""

    async def gen(**_kw):
        return {"success": False, "reasoning": "content filtered"}

    async def run():
        return await fi.describe_images(_imgs(2), generate=gen, timeout=1.0)

    results = asyncio.run(run())
    assert all(r.failed for r in results)


def test_failed_calls_refund_budget():
    """失败调用必须退回预算名额。"""

    async def gen(**_kw):
        raise RuntimeError("network down")

    async def run():
        b = fi.ImageBudget(limit=10)
        await fi.describe_images(_imgs(3), generate=gen, budget=b, timeout=1.0)
        return b

    b = asyncio.run(run())
    assert b.used_today == 0, "全部失败时应全额退回，否则一次网络故障吃掉一天配额"


def test_budget_exhausted_notes():
    """预算用尽时，未识别张数要有明确提示（而不是静默少给几张）。"""

    async def gen(**_kw):
        return {"success": True, "response": "描述"}

    async def run():
        b = fi.ImageBudget(limit=2)
        st = fi.DescribeStats()
        rs = await fi.describe_images(_imgs(5), generate=gen, budget=b, stats=st, timeout=1.0)
        return rs, st

    results, st = asyncio.run(run())
    assert len(results) == 2
    assert st.budget_denied == 3
    assert any("预算" in n for n in st.notes)


# ─── 组装与注入格式 ────────────────────────────────────────────
def test_build_prompt_uses_data_url():
    """必须用宿主 `_append_image_content` 认得的 data URL 写法。

    宿主 `_parse_data_url_image` 会强校验 `data:image/` 前缀与 `;base64,`，
    前缀不对直接 ValueError —— 格式写错会在真机才炸，这里先拦住。
    """
    msg = fi.build_prompt(img(png(200, 200)))
    parts = msg[0]["content"]
    assert parts[0]["type"] == "text" and parts[0]["text"]
    url = parts[1]["image_url"]
    assert url.startswith("data:image/png;base64,"), f"data URL 前缀不对: {url[:40]}"


def test_build_prompt_normalizes_jpg_to_jpeg():
    """`.jpg` 要规范成 MIME 子类型 `jpeg`（部分提供商只认 image/jpeg）。"""
    msg = fi.build_prompt(img(b"\xff\xd8\xff" + b"x" * 5000, fmt="jpg"))
    assert msg[0]["content"][1]["image_url"].startswith("data:image/jpeg;base64,")


def test_format_descriptions_marks_source():
    """每条描述要带「[图片 n/N · 位置：…]」前缀——模型才知道这是图不是正文。"""
    results = [
        fi.ImageDescription(text="一张折线图", origin="第 12 页", index=0),
        fi.ImageDescription(text="组织架构图", origin="word/media/image2.png", index=1),
    ]
    text = fi.format_descriptions(results)
    assert "[图片 1/2 · 位置：第 12 页]" in text
    assert "[图片 2/2 · 位置：word/media/image2.png]" in text


def test_format_descriptions_respects_char_budget():
    """D10：图片描述单独限额度，超了截断并显式说明。"""
    results = [fi.ImageDescription(text="很长的描述" * 50, origin="p", index=i) for i in range(5)]
    text = fi.format_descriptions(results, max_chars=200)
    assert len(text) <= 260, "应按字符预算截断"
    assert "截断" in text


def test_format_descriptions_skips_failed():
    """失败项不进注入文本（避免「这是一张白纸」式噪声）。"""
    results = [
        fi.ImageDescription(text="正常描述", origin="p1", index=0),
        fi.ImageDescription(reason="超时", origin="p2", index=1, failed=True),
    ]
    text = fi.format_descriptions(results)
    assert "正常描述" in text
    assert "超时" not in text

# ─── v1.10.0 压缩接入：闸门短路与统计 ───────────────────────────
def test_filter_reason_prefers_compress_note():
    """压缩阶段给出的准确原因必须优先于泛化的「图片过大」。

    否则用户看到「图片过大」——他刚等过压缩、还是不行，无从下手。
    """
    over = fi.ExtractedImage(data=png(payload=9000), fmt="png", compress_note="")
    # 先确认泛化原因确实是「图片过大」，否则这条测不到优先级
    assert "图片过大" in fi.filter_reason(over, max_image_bytes=1024)

    noted = fi.ExtractedImage(
        data=png(payload=9000),
        fmt="png",
        compress_note="已压缩至 0.12MB 仍超过单张上限 0.03MB（质量已降至 70 地板）",
    )
    reason = fi.filter_reason(noted, max_image_bytes=1024)
    assert reason == noted.compress_note, f"应原样透出压缩原因，实际: {reason}"
    assert "质量已降至" in reason, "准确原因里要含「已到底线」这一层"


def test_filter_reason_still_gates_other_cases_without_note():
    """没有压缩原因时，既有四道闸门照旧生效（不能让短路逻辑掩盖尺寸/宽高比过滤）。"""
    tiny = fi.ExtractedImage(data=png(w=32, h=32, payload=9000), fmt="png")
    assert "像素过小" in fi.filter_reason(tiny)
    banner = fi.ExtractedImage(data=png(w=2000, h=100, payload=9000), fmt="png")
    assert "宽高比极端" in fi.filter_reason(banner)
    emf = fi.ExtractedImage(data=b"x" * 9000, fmt="emf")
    assert "不支持" in fi.filter_reason(emf)


def test_summary_reports_compression():
    """统计行要报压缩张数与省下的字节（排查「图为什么变小了」的第一眼）。"""
    st = fi.DescribeStats(candidates=3, compressed=2, saved_bytes=3 * 1024 * 1024, described=2)
    text = st.summary()
    assert "压缩 2" in text, f"应报压缩张数: {text}"
    assert "省 3.0MB" in text, f"应报省下的字节: {text}"


def test_summary_omits_compression_when_zero():
    """没有压缩时不出现「压缩 0」这类噪声（与既有条件拼接风格一致）。"""
    text = fi.DescribeStats(candidates=3, described=2).summary()
    assert "压缩" not in text, f"零压缩不该出现该字段: {text}"


def test_compress_note_defaults_empty_and_roundtrips():
    """`compress_note` 默认空、构造可传，且不影响既有的 digest 语义。"""
    a = fi.ExtractedImage(data=b"abc", fmt="png")
    assert a.compress_note == ""
    b = fi.ExtractedImage(data=b"abc", fmt="png", compress_note="原因")
    assert b.digest == a.digest, "压缩原因不该影响内容哈希（去重键只看字节）"
