# -*- coding: utf-8 -*-
"""v1.10.0：plugin 侧图片链路接入测试。

`fr_image` 自己的单测在 `test_image_channel.py`，`file_parser` 的抽取旁路在
`test_media_extraction.py`。本文件只守**接线**——接错不会报错、只会静默不生效：

1. `file` 段直送的图片（D4=C）走 VLM，产出【图片理解】头部文本；
2. 内嵌图片（docx media）走**同一条** VLM 通道，描述拼在正文之后；
3. 图片全失败时**正文照常入库**（D5 底线：图片是增强项）；
4. `image.enabled=false` 时明确拒绝图片文件、内嵌图片跳过但正文保留；
5. 日预算跨文件累计 + 失败退回（按张累计，不是按文件）；
6. 入库 `is_image` 标记 + Planner 公告「已看过并写成描述」语义；
7. 重试包透传 `is_image`，重试不重新识别；
8. 状态命令输出图片通道状态与最近统计；
9. 无扩展名 png 按内容嗅探进图片通道（真机占位名「附件」形态）。

全程离线：VLM 用桩替换 `plugin.ctx.llm.generate`，不发真实请求。
"""

import asyncio
import base64
import struct
import sys
import zipfile
import zlib
from pathlib import Path

import pytest

import fr_image as fi
import fr_consts
from file_parser import describe_supported_types

PLUGIN_DIR = Path(__file__).resolve().parent.parent


# ─── 合成样本 ────────────────────────────────────────────────────


def png(
    w: int = 200,
    h: int = 200,
    pad: int = 5000,
    tag: bytes = b"",
    noise: int = 0,
) -> bytes:
    """**可解码**的最小 PNG，用 `pad` 把字节撑到指定量级。

    v1.10.0 压缩引入后，这个样例必须真的能被 Pillow 解开——压缩要读像素。
    早期版本只拼 IHDR 头 + 填充（假 PNG），在「快速通道」下碰巧能过全部断言；
    一旦走到解码路径就会 `UnidentifiedImageError`，是假绿陷阱。

    `tag` 写进一个私有 chunk（`tEXt`），让「同内容不同 tag」的图字节不同——
    sha256 去重用例靠它区分。

    `noise>0` 时像素改成伪随机（`noise` 是种子）。纯色图压缩率极高
    （900×700 平面色 PNG vs WebP 是 3935→1288），要验证「压到地板仍超限」
    这类场景必须用噪声图——它才是压缩器的最差输入。
    """
    if noise:
        rows = []
        for y in range(h):
            row = bytearray([0])
            for x in range(w):
                s = (x * 1103515245 + y * 12345 + noise) & 0x7FFFFFFF
                row += bytes(((s >> 16) & 0xFF, (s >> 8) & 0xFF, s & 0xFF))
            rows.append(bytes(row))
        raw = b"".join(rows)
    else:
        raw = b"".join(b"\x00" + bytes((40, 90, 160)) * w for _ in range(h))
    idat = zlib.compress(raw, 6)
    body = (
        _png_chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + (_png_chunk(b"tEXt", b"tag\x00" + tag) if tag else b"")
        + _png_chunk(b"IDAT", idat)
        + (_png_chunk(b"tEXt", b"pad\x00" + b"x" * pad) if pad else b"")
        + _png_chunk(b"IEND", b"")
    )
    return b"\x89PNG\r\n\x1a\n" + body


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


_DOCX_XML = (
    '<?xml version="1.0"?>'
    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    "<w:body><w:p><w:r><w:t>正文内容：本季度营收同比增长 12%。</w:t></w:r></w:p></w:body></w:document>"
)


def make_docx(path: Path, media: dict, body: str = _DOCX_XML) -> Path:
    """造一个标准库可解的最小 docx（media 进 word/media/）。"""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types/>')
        zf.writestr("word/document.xml", body)
        for name, data in media.items():
            zf.writestr(f"word/media/{name}", data)
    return path


def _new_plugin(tag="v1110"):
    from fakehost import bind_context, build_context, get_default_config, load_plugin_module

    mod = load_plugin_module(PLUGIN_DIR, f"file_reader_{tag}_under_test")
    plugin = mod.create_plugin()
    bind_context(plugin, build_context("org.mai-mai.file-reader"), get_default_config(mod.FileReaderConfig))
    asyncio.run(plugin.on_load())
    return plugin, mod


def _stub_generate(plugin, replies=None, calls=None):
    """替换宿主 VLM 调用。默认每张图返回一段带序号的描述。"""
    n = {"i": 0}
    recorded = calls if calls is not None else []

    async def _generate(**kwargs):
        n["i"] += 1
        recorded.append(kwargs)
        if replies is not None:
            return replies(n["i"] - 1, kwargs)
        prompt = kwargs.get("prompt")  # 记录调用形态，供契约断言
        assert isinstance(prompt, list), f"图片必须传消息列表，实际 {type(prompt)}"
        content = prompt[0]["content"]
        assert content[1]["type"] == "image_url"
        assert content[1]["image_url"].startswith("data:image/"), "必须是 data URL"
        return {"success": True, "response": f"第 {n['i']} 张图的描述", "reasoning": ""}

    plugin.ctx.llm.generate = _generate
    return recorded


# ── 1. `file` 段直送图片（D4=C） ────────────────────────────────


def test_direct_image_file_goes_vlm(tmp_path):
    """`file` 段送来的 png 走 VLM，产出【图片理解】头部（旧版直接拒收）。"""
    plugin, mod = _new_plugin("imgdirect")
    p = tmp_path / "shot.png"
    p.write_bytes(png())
    calls = _stub_generate(plugin)
    try:
        text = asyncio.run(plugin._parse_to_text(str(p), "shot.png", []))
        assert text.startswith("【图片理解】shot.png"), f"头部不对: {text[:60]}"
        assert "第 1 张图的描述" in text
        assert len(calls) == 1, f"单张图片应只调一次 VLM，实际 {len(calls)}"
        assert calls[0].get("task_name") == "vlm", "默认应走宿主 vlm 任务"
    finally:
        asyncio.run(plugin.on_unload())


def test_direct_image_no_extension_sniffed(tmp_path):
    """占位名「附件」（无扩展名）的 png：靠内容嗅探进图片通道。

    真机 11-26 00:36：适配器把文件名退化成占位名，扩展名丢失。
    """
    plugin, mod = _new_plugin("imgnosuffix")
    p = tmp_path / "attachment"
    p.write_bytes(png(tag=b"sniff"))
    _stub_generate(plugin)
    try:
        text = asyncio.run(plugin._parse_to_text(str(p), "附件", []))
        assert text.startswith("【图片理解】附件.png"), f"应回填扩展名并走图片通道: {text[:60]}"
    finally:
        asyncio.run(plugin.on_unload())


def test_direct_image_renamed_not_image(tmp_path):
    """扩展名是 .png 但内容是文本：必须明确报「不是图片」，不能当图片硬送 VLM。"""
    plugin, mod = _new_plugin("imgfake")
    p = tmp_path / "fake.png"
    p.write_bytes(b"this is plain text, just renamed to .png")
    calls = _stub_generate(plugin)
    try:
        with pytest.raises(ValueError) as ei:
            asyncio.run(plugin._parse_to_text(str(p), "fake.png", []))
        msg = str(ei.value)
        assert "不是可识别的图片格式" in msg, f"原因不准确: {msg}"
        assert not calls, "内容不是图片时不该发起任何 VLM 调用"
    finally:
        asyncio.run(plugin.on_unload())


def test_direct_image_disabled_gives_reason(tmp_path):
    """image.enabled=false：给可操作的拒绝原因，走 value_error 链路。"""
    plugin, mod = _new_plugin("imgdisabled")
    plugin.config.image.enabled = False
    p = tmp_path / "shot.png"
    p.write_bytes(png())
    calls = _stub_generate(plugin)
    try:
        with pytest.raises(ValueError) as ei:
            asyncio.run(plugin._parse_to_text(str(p), "shot.png", []))
        assert "image.enabled=false" in str(ei.value), f"应指出开关: {ei.value}"
        assert not calls
    finally:
        asyncio.run(plugin.on_unload())


def test_direct_image_oversize_is_compressed_then_described(tmp_path):
    """超 `max_image_mb` 的图**先压再识别**（v1.10.0 语义变更，D12/D15）。

    `max_image_mb` 已从「硬拒线」变成「压缩目标」：2.5MB 的正常截图能压到目标
    以下就照常识别。这条守的是「压缩插在闸门之前」——若挪到 `prepare_candidates`
    之后，图会先被 `continue` 掉，压缩永远跑不到。
    """
    plugin, mod = _new_plugin("imgrescue")
    plugin.config.image.max_image_mb = 0.7  # 700KB，压缩目标
    # 噪声图：压缩率低，才能真正跨过「原图超目标」这条线（纯色图一压就掉到几 KB，
    # 那会让这条用例在「什么都没压」的情况下也变绿）。
    p = tmp_path / "big.png"
    p.write_bytes(png(w=900, h=700, pad=300_000, noise=7))  # 原图约 2.1MB > 目标
    assert p.stat().st_size > 700 * 1024, "样例必须真的超过目标，否则这条测不到压缩"
    calls = _stub_generate(plugin)
    try:
        text = asyncio.run(plugin._parse_to_text(str(p), "big.png", []))
        assert text.startswith("【图片理解】big.png"), f"压下来后应正常识别: {text[:80]}"
        assert len(calls) == 1, f"应识别一张，实际 {len(calls)}"
        # 送模型的字节必须变小了，而且形态是 WebP（本题结论的落地点）
        data_url = calls[0]["prompt"][0]["content"][1]["image_url"]
        assert data_url.startswith("data:image/webp;base64,"), f"应转 WebP: {data_url[:40]}"
        sent = len(base64.b64decode(data_url.split(",", 1)[1]))
        assert sent <= 700 * 1024, f"送模型 {sent} 字节仍超目标 {700 * 1024}"
    finally:
        asyncio.run(plugin.on_unload())


def test_direct_image_still_oversize_after_floor_gives_accurate_reason(tmp_path):
    """压到质量地板仍超限：给**准确原因**，不能只说泛化的「图片过大」。

    准确原因由 `ExtractedImage.compress_note` 透出（`filter_reason` 开头短路）。
    否则用户看到的是「图片过大」——他刚压过、还是不行，无从下手。
    """
    plugin, mod = _new_plugin("imgfloor")
    plugin.config.image.max_image_mb = 0.03  # 30KB，噪声图压到 q70 也到不了
    p = tmp_path / "hopeless.png"
    p.write_bytes(png(w=900, h=700, pad=10_000, noise=11))
    calls = _stub_generate(plugin)
    try:
        with pytest.raises(ValueError) as ei:
            asyncio.run(plugin._parse_to_text(str(p), "hopeless.png", []))
        msg = str(ei.value)
        assert "已压缩至" in msg, f"应说清已尝试压缩: {msg}"
        assert "质量已降至" in msg and "地板" in msg, f"应指出已到底线: {msg}"
        assert not calls, "救不回来时不该发起 VLM 调用（白花钱）"
    finally:
        asyncio.run(plugin.on_unload())


def test_direct_image_over_entry_gate_rejected(tmp_path, monkeypatch):
    """超**压缩入口上限**：不解码直接拒（防解压炸弹：大图解码动辄上 GB）。

    v2.0.0：compress_max_input_mb 收敛为 fr_consts 常量（默认 20MB），测试里 monkeypatch 常量。
    """
    plugin, mod = _new_plugin("imgbomb")
    monkeypatch.setattr(fr_consts, "COMPRESS_MAX_INPUT_MB", 0.01)  # 10KB
    p = tmp_path / "huge.png"
    p.write_bytes(png(w=200, h=200, pad=100_000))
    calls = _stub_generate(plugin)
    try:
        with pytest.raises(ValueError) as ei:
            asyncio.run(plugin._parse_to_text(str(p), "huge.png", []))
        msg = str(ei.value)
        assert "压缩入口上限" in msg, f"应指出是入口闸门: {msg}"
        assert not calls
    finally:
        asyncio.run(plugin.on_unload())


# ── 2. 内嵌图片：正文之后附描述（D3=A） ────────────────────────


def test_docx_embedded_images_appended(tmp_path):
    """docx media 里的图走 VLM，描述拼在正文之后，并带分隔头。"""
    plugin, mod = _new_plugin("imgdocx")
    p = make_docx(
        tmp_path / "report.docx",
        {"image1.png": png(tag=b"a"), "image2.png": png(tag=b"b")},
    )
    calls = _stub_generate(plugin)
    try:
        text = asyncio.run(plugin._parse_to_text(str(p), "report.docx", []))
        assert "本季度营收同比增长" in text, "正文必须保留"
        assert "文件内图片" in text, f"应有图片分隔头: {text[-200:]}"
        assert "第 1 张图的描述" in text and "第 2 张图的描述" in text
        assert text.index("本季度营收") < text.index("文件内图片"), "描述应附在正文之后"
        assert len(calls) == 2, f"两张不同内容的图应各调一次，实际 {len(calls)}"
        # 来源标注要能让模型知道这段是图
        assert "word/media/image1.png" in text
    finally:
        asyncio.run(plugin.on_unload())


def test_docx_dedup_same_image(tmp_path):
    """同一 logo 在 docx 里出现多次只识别一次（sha256 去重）。"""
    plugin, mod = _new_plugin("imgdedup")
    same = png(tag=b"logo")
    p = make_docx(tmp_path / "dup.docx", {"image1.png": same, "image2.png": same, "image3.png": same})
    calls = _stub_generate(plugin)
    try:
        asyncio.run(plugin._parse_to_text(str(p), "dup.docx", []))
        assert len(calls) == 1, f"三张同内容图应只识别一次，实际 {len(calls)}"
    finally:
        asyncio.run(plugin.on_unload())


def test_docx_all_images_fail_keeps_body(tmp_path):
    """VLM 全失败 → 正文照常返回（D5 底线：图片是增强项，不让整份文档失败）。"""
    plugin, mod = _new_plugin("imgfail")
    p = make_docx(tmp_path / "r.docx", {"image1.png": png(tag=b"a")})

    async def _boom(**kwargs):
        raise RuntimeError("宿主未配置 vlm 任务")

    plugin.ctx.llm.generate = _boom
    notes: list = []
    try:
        text = asyncio.run(plugin._parse_to_text(str(p), "r.docx", notes))
        assert "本季度营收同比增长" in text, f"正文必须保住: {text[:120]}"
        assert "文件内图片" not in text, "全失败时不该留悬空分隔头"
        assert any("均未识别" in n or "未识别" in n for n in notes), f"应留一条原因: {notes}"
    finally:
        asyncio.run(plugin.on_unload())


def test_docx_images_disabled_keeps_body(tmp_path):
    """image.enabled=false：内嵌图片跳过，正文照常入库，note 留原因。"""
    plugin, mod = _new_plugin("imgdocxoff")
    plugin.config.image.enabled = False
    p = make_docx(tmp_path / "r.docx", {"image1.png": png(tag=b"a")})
    calls = _stub_generate(plugin)
    notes: list = []
    try:
        text = asyncio.run(plugin._parse_to_text(str(p), "r.docx", notes))
        assert "本季度营收同比增长" in text
        assert not calls, "关闭后不该发起 VLM 调用"
        assert any("image.enabled=false" in n for n in notes), f"应说明关闭原因: {notes}"
    finally:
        asyncio.run(plugin.on_unload())


def test_docx_no_images_unchanged(tmp_path):
    """没有内嵌图时行为完全不变（不引入多余分隔头/note）。"""
    plugin, mod = _new_plugin("imgdocxnone")
    p = make_docx(tmp_path / "plain.docx", {})
    notes: list = []
    try:
        text = asyncio.run(plugin._parse_to_text(str(p), "plain.docx", notes))
        assert "本季度营收同比增长" in text
        assert "文件内图片" not in text
        assert not [n for n in notes if "图片" in n], f"不该有图片相关提示: {notes}"
    finally:
        asyncio.run(plugin.on_unload())


# ── 3. 日预算：按张累计 + 失败退回 ─────────────────────────────


def test_budget_accumulates_across_files(tmp_path):
    """预算按**张**累计：第一份吃 3 张，第二份只剩 2 张（部分放行，不整份拒绝）。"""
    plugin, mod = _new_plugin("imgbudget")
    plugin.config.image.daily_budget = 5
    plugin.config.image.max_images_per_file = 10
    plugin._apply_image_config()  # 预算上限是运行期状态，改配置后需同步（与热重载同路径）
    f1 = make_docx(
        tmp_path / "a.docx",
        {f"i{i}.png": png(tag=bytes([i])) for i in range(3)},
    )
    f2 = make_docx(
        tmp_path / "b.docx",
        {f"j{i}.png": png(tag=bytes([100 + i])) for i in range(4)},
    )
    calls = _stub_generate(plugin)
    try:
        asyncio.run(plugin._parse_to_text(str(f1), "a.docx", []))
        assert len(calls) == 3
        assert plugin._image_budget.used_today == 3
        asyncio.run(plugin._parse_to_text(str(f2), "b.docx", []))
        assert len(calls) == 5, f"第二份只剩 2 个名额，总调用应为 5，实际 {len(calls)}"
        assert plugin._image_budget.remaining == 0
    finally:
        asyncio.run(plugin.on_unload())


def test_budget_refunded_on_failure(tmp_path):
    """识别失败的名额要退回：一次模型抖动不该吃掉当天配额。"""
    plugin, mod = _new_plugin("imgrefund")
    plugin.config.image.daily_budget = 10
    plugin._apply_image_config()
    p = make_docx(tmp_path / "r.docx", {"image1.png": png(tag=b"a")})

    async def _fail(**kwargs):
        return {"success": False, "reasoning": "quota exceeded"}

    plugin.ctx.llm.generate = _fail
    try:
        asyncio.run(plugin._parse_to_text(str(p), "r.docx", []))
        assert plugin._image_budget.used_today == 0, (
            f"失败应退回名额，实际已用 {plugin._image_budget.used_today}"
        )
    finally:
        asyncio.run(plugin.on_unload())


def test_budget_zero_means_unlimited(tmp_path):
    """daily_budget=0 表示不限（与 video.daily_budget 同语义）。"""
    plugin, mod = _new_plugin("imgunlim")
    plugin.config.image.daily_budget = 0
    plugin.config.image.max_images_per_file = 10
    plugin._apply_image_config()
    p = make_docx(tmp_path / "m.docx", {f"i{i}.png": png(tag=bytes([i])) for i in range(6)})
    calls = _stub_generate(plugin)
    try:
        asyncio.run(plugin._parse_to_text(str(p), "m.docx", []))
        assert len(calls) == 6, f"不限时 6 张全识别，实际 {len(calls)}"
        assert plugin._image_budget.limit == 0
    finally:
        asyncio.run(plugin.on_unload())


# ── 4. 入库标记 / Planner 公告 ─────────────────────────────────


def test_is_image_marker_reaches_entry(tmp_path):
    """【图片理解】文本入库时带 is_image 标记（供 Planner 公告与状态区分）。"""
    plugin, mod = _new_plugin("imgmark")
    _stub_generate(plugin)
    vs = plugin._store.get_or_create(
        "mark-session", "mark-session", plugin._embed,
        plugin.config.reader.chunk_size, plugin.config.reader.chunk_overlap,
        plugin.config.reader.retrieve_top_k,
    )

    async def _run():
        return await vs.add_file(
            "shot.png",
            "【图片理解】shot.png\n[图片 1/1] 一张折线图。",
            is_image=True,
        )

    try:
        entry = asyncio.run(_run())
        assert entry.is_image is True
        assert entry.is_audio is False and entry.is_video is False
        vs2 = plugin._store.get_or_create(
            "mark-session", "mark-session", plugin._embed,
            plugin.config.reader.chunk_size, plugin.config.reader.chunk_overlap,
            plugin.config.reader.retrieve_top_k,
        )
        doc = [e for e in vs2.files.values() if e.is_image]
        assert len(doc) == 1, "is_image 应能按标记筛出"
    finally:
        asyncio.run(plugin.on_unload())


def test_planner_notice_mentions_images(tmp_path):
    """Planner 公告必须明说「图已被看过并写成描述」，否则模型会自我否定。

    v1.5.1 音频、v1.8.0 视频都踩过同一个坑：不说清楚媒体已被理解过，
    planner 会按「图片不可能有文本」否定自己。这是第三次同类防护。
    """
    plugin, mod = _new_plugin("imgnotice")
    vs = plugin._store.get_or_create(
        "img-notice", "img-notice", plugin._embed,
        plugin.config.reader.chunk_size, plugin.config.reader.chunk_overlap,
        plugin.config.reader.retrieve_top_k,
    )

    async def _seed():
        await vs.add_file("截图.png", "【图片理解】截图.png\n[图片 1/1] 登录界面截图。", is_image=True)
        await vs.add_file("报告.txt", "普通文档正文。")

    asyncio.run(_seed())
    try:
        res = asyncio.run(
            plugin.announce_file_context(
                session_id="img-notice", items=[], item_schema_version=1, task_name="planner"
            )
        )
        # 「注入发生了」= items 末尾多出一条（action 正常恒为 continue，
        # `_inject_items` 的约定就是 continue + modified_kwargs）。
        # 旧写法用 `if action != continue` 包裹后续断言 —— 该条件永远不成立，
        # 整段断言被静默跳过，测试照样绿。这类"条件型断言"是最隐蔽的假绿。
        items = (res.get("modified_kwargs") or {}).get("items") or []
        assert len(items) == 1, f"应注入 1 条公告，实际 {len(items)}（hook 可能异常被吞）"
        text = str(items[-1]["parts"][0]["text"])
        assert "图片文件" in text, f"公告应单列图片: {text}"
        assert "视觉模型" in text, f"应说明已被视觉模型理解: {text}"
        assert "不要声称自己看不了图片" in text, f"应给明确行为约束: {text}"
        # 图片与普通文档必须分开公告（否则 planner 会说「已读入文件」而不敢谈画面）
        assert "已读入文件" in text, "普通文档仍应有独立一句"
        assert text.index("已读入文件") < text.index("图片文件"), "文档段在前、图片段在后"
    finally:
        asyncio.run(plugin.on_unload())


# ── 5. 重试包透传 is_image ─────────────────────────────────────


def test_retry_bundle_carries_is_image(tmp_path):
    """重试包要带 is_image：重试入库时不能再重新识别一次（会重复花钱）。"""
    plugin, mod = _new_plugin("imgretry")
    try:
        path, _size = plugin._persist_retry_bundle(
            "shot.png", ["【图片理解】shot.png\n描述"], 20, False, "abc123", is_image=True
        )
        bundle = plugin._read_retry_bundle(path)
        assert bundle.get("is_image") is True, f"重试包缺 is_image: {bundle}"
        # 老版本重试包没有该键 ⇒ 读到 False，行为与 v1.10 一致（向后兼容）
        path2, _ = plugin._persist_retry_bundle("a.txt", ["正文"], 2, False, "d4")
        assert plugin._read_retry_bundle(path2).get("is_image") is False
    finally:
        for p in list(plugin.__dict__.get("_tmp_cleanup", [])) or []:
            pass
        asyncio.run(plugin.on_unload())


# ── 6. 状态命令 ────────────────────────────────────────────────


def test_status_reports_image_channel():
    """状态命令要输出图片通道（开关/任务名/闸门/预算）与最近一次统计。"""
    plugin, mod = _new_plugin("imgstatus")
    plugin._last_image_stats = fi.DescribeStats(
        candidates=3, deduped=1, described=2, seconds=1.2
    )
    try:
        ok, text, _ = asyncio.run(plugin.cmd_status())
        assert ok
        assert "图片理解" in text, f"状态缺图片通道行: {text}"
        assert "task_name=vlm" in text
        assert "扫描件 PDF" in text
        assert "最近一次" in text and "候选 3" in text, f"应输出最近统计: {text}"
    finally:
        asyncio.run(plugin.on_unload())


def test_status_image_budget_reflects_usage():
    """预算用量要随识别张数增长（排查「图为什么没识别」的第一眼）。"""
    plugin, mod = _new_plugin("imgstatus2")
    plugin.config.image.daily_budget = 12
    plugin._apply_image_config()
    plugin._image_budget.take(5)
    try:
        ok, text, _ = asyncio.run(plugin.cmd_status())
        assert "今日预算=5/12" in text, f"预算用量不对: {text}"
    finally:
        asyncio.run(plugin.on_unload())


# ── 7. 能力口径 ────────────────────────────────────────────────


def test_describe_supported_types_mentions_images():
    """能力口径要含内嵌图片（否则 /file_status 与 README 不一致）。"""
    text = describe_supported_types()
    assert "zip" in text, f"zip 单层支持应列出: {text}"
    assert "内嵌图片" in text, f"内嵌图片应列出: {text}"


def test_image_config_defaults_are_sane():
    """默认值护栏：闸门太松会烧钱，太紧会全被过滤。

    这里不测「实现细节」，测的是**改默认值时的自觉**——任何一项被调到
    明显不合理的值，都应该先想清楚为什么。
    """
    plugin, mod = _new_plugin("imgdefault")
    try:
        cfg = plugin.config.image
        assert cfg.enabled is True
        assert cfg.task_name == "vlm"
        assert 1 <= cfg.max_images_per_file <= 20, f"单文件张数不合理: {cfg.max_images_per_file}"
        assert 0.1 <= cfg.max_image_mb <= 10, f"单张大小不合理: {cfg.max_image_mb}"
        assert cfg.max_media_total_mb >= cfg.max_image_mb, "媒体总量上限应不小于单张上限"
        assert 0 <= cfg.daily_budget <= 200, f"日预算不合理: {cfg.daily_budget}"
        # v2.0.0：并发/过滤/压缩调优已从配置收敛到 fr_consts（固定默认，护栏仍守）
        assert 1 <= fr_consts.IMAGE_CONCURRENCY <= 4, f"并发不合理: {fr_consts.IMAGE_CONCURRENCY}"
        assert fr_consts.IMAGE_MIN_PIXELS >= 32, "最小边长太小会让图标混进来"
        assert fr_consts.IMAGE_MIN_BYTES >= 1024, "最小字节太小会让无信息量的图混进来"
        assert cfg.request_timeout >= 10
        # ── 压缩默认值（v1.10.0；v2.0.0 起参数固定为常量，总开关仍可配）──
        assert cfg.compress_enabled is True, "压缩应默认开启（超限图才救得回来）"
        assert 512 <= fr_consts.COMPRESS_MAX_EDGE <= 4096, f"压缩长边不合理: {fr_consts.COMPRESS_MAX_EDGE}"
        assert fr_consts.COMPRESS_MAX_EDGE <= 2048, (
            "长边超过 2048 就与 provider 自己的缩放上限脱节，等于白传字节"
        )
        assert 50 <= fr_consts.COMPRESS_QUALITY <= 95, f"起始质量不合理: {fr_consts.COMPRESS_QUALITY}"
        assert fr_consts.COMPRESS_QUALITY_FLOOR <= fr_consts.COMPRESS_QUALITY, (
            "质量地板高于起始质量会让阶梯第一档就撞地板（越压越大）"
        )
        assert 40 <= fr_consts.COMPRESS_QUALITY_FLOOR <= 90, f"质量地板不合理: {fr_consts.COMPRESS_QUALITY_FLOOR}"
        assert 0 <= fr_consts.COMPRESS_MAX_RETRIES <= 3, f"重试次数超上限（耗时翻倍）: {fr_consts.COMPRESS_MAX_RETRIES}"
        assert fr_consts.COMPRESS_MAX_INPUT_MB >= cfg.max_image_mb, (
            "入口闸门必须不小于压缩目标，否则目标区间内的图根本进不来"
        )
        assert fr_consts.COMPRESS_MAX_INPUT_MB <= 20, (
            "入口上限超过 20MB 是死代码：reader.max_file_size 与 MediaCollector 都是 20MB"
        )
        assert fr_consts.COMPRESS_MAX_PIXELS >= 20_000_000, "像素上限太小会拒掉正常手机原图"
        assert fr_consts.COMPRESS_FORMAT == "webp"
    finally:
        asyncio.run(plugin.on_unload())