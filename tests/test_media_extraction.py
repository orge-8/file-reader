# -*- coding: utf-8 -*-
"""v1.10.0：媒体抽取旁路（file_parser 侧）。

关键设计约束（改错了不会报错、只会静默失效，所以必须单测守住）：

1. **媒体不参与 `_ZipBudget` 正文预算** —— 后者注释明确写「不计图片等媒体」。
   若让媒体挤进同一个池子，一份正文很小的 docx 会因为内含大图而在解析中途被拒绝，
   正文与图片互相拖累。
2. **媒体总量有独立闸门** —— 否则 500KB 的 docx 可以内含 300MB 图片全部解进内存。
3. **并发文件的媒体不能串台** —— `ContextVar` + `asyncio.to_thread` 的既有模式必须成立。
4. **zip 只单层不递归** —— 嵌套包是压缩炸弹的典型载体，必须明确跳过并记原因。
"""

import asyncio
import struct
import zipfile

import pytest

import file_parser as fp


def png(w: int = 200, h: int = 200, pad: int = 5000, tag: bytes = b"") -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">II", w, h)
        + b"\x08\x02\x00\x00\x00"
        + tag
        + b"x" * pad
    )


_DOCX_XML = (
    '<?xml version="1.0"?>'
    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    "<w:body><w:p><w:r><w:t>正文内容</w:t></w:r></w:p></w:body></w:document>"
)


def make_docx(path, images: dict[str, bytes], body: str = "正文内容") -> str:
    xml = (
        '<?xml version="1.0"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{body}</w:t></w:r></w:p></w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", xml)
        for name, data in images.items():
            zf.writestr(f"word/media/{name}", data)
    return str(path)


# ─── 抽取正确性 ────────────────────────────────────────────────
def test_docx_media_extracted(tmp_path):
    """docx 的 word/media 下图片要全部抽出，扩展名规范化。"""
    p = make_docx(tmp_path / "a.docx", {"image1.png": png(), "image2.jpeg": png(tag=b"b")})
    box = fp.MediaCollector(limit_bytes=20 * 1024 * 1024)
    with fp.collect_media(box):
        text = fp.read_any_file_to_text(p, "a.docx")

    assert "正文内容" in text, "正文解析不能因抽图而受影响"
    assert len(box.images) == 2
    origins = {i.origin for i in box.images}
    assert "word/media/image1.png" in origins
    fmts = {i.fmt for i in box.images}
    assert "png" in fmts


def test_no_media_sink_no_extraction(tmp_path):
    """没挂收集器时抽图是空操作——解析层不能因为有抽取逻辑就改变既有行为。"""
    p = make_docx(tmp_path / "b.docx", {"image1.png": png()})
    # 不挂 collect_media
    assert fp.read_any_file_to_text(p, "b.docx").strip()


def test_media_not_counted_in_zip_budget(tmp_path):
    """媒体**不能**吃掉正文的 `_MAX_UNCOMPRESSED_BYTES`。

    构造：正文 XML 很小、图片很大。若媒体计入同一预算，正文解析会被拒绝。
    """
    p = make_docx(tmp_path / "c.docx", {"big.png": png(pad=200_000)})
    box = fp.MediaCollector(limit_bytes=50 * 1024 * 1024)
    old = fp._MAX_UNCOMPRESSED_BYTES
    fp._MAX_UNCOMPRESSED_BYTES = 50_000  # 比图片小得多
    try:
        with fp.collect_media(box):
            text = fp.read_any_file_to_text(p, "c.docx")
        assert "正文内容" in text, "正文不能因为包内有图而被预算拒绝"
        assert len(box.images) == 1, "媒体应仍被抽出（走独立预算）"
    finally:
        fp._MAX_UNCOMPRESSED_BYTES = old


def test_media_total_budget_enforced(tmp_path):
    """媒体总量独立闸门：超限的图在**解压前**就被拒（防压缩炸弹）。"""
    imgs = {f"i{i}.png": png(pad=1_000_000, tag=str(i).encode()) for i in range(5)}
    p = make_docx(tmp_path / "d.docx", imgs)
    box = fp.MediaCollector(limit_bytes=2 * 1024 * 1024)
    with fp.collect_media(box):
        fp.read_any_file_to_text(p, "d.docx")

    assert len(box.images) <= 2, "2MB 预算下不该抽出 5 张各 1MB 的图"
    assert box.skipped, "被跳过的大图必须留下原因"
    assert any("超上限" in reason for _name, reason in box.skipped)


def test_unsupported_media_still_collected(tmp_path):
    """emf/wmf 也收进来，由 fr_image 的 filter_reason 判——职责不重叠。

    这样「为什么这张图没被识别」的原因由图片通道统一给出，
    而不是解析层静默丢弃。
    """
    p = make_docx(tmp_path / "e.docx", {"vec.emf": b"emf" + b"x" * 5000})
    box = fp.MediaCollector(limit_bytes=20 * 1024 * 1024)
    with fp.collect_media(box):
        fp.read_any_file_to_text(p, "e.docx")
    assert any(i.fmt == "emf" for i in box.images)


def test_concurrent_parse_does_not_mix_media(tmp_path):
    """两个文件并发解析时，媒体必须各归各的收集器（ContextVar 隔离）。"""
    pa = make_docx(tmp_path / "x.docx", {"a.png": png(tag=b"AAA")}, body="AAA")
    pb = make_docx(tmp_path / "y.docx", {"b.png": png(tag=b"BBB")}, body="BBB")

    async def work(path: str, name: str):
        box = fp.MediaCollector(limit_bytes=20 * 1024 * 1024)
        with fp.collect_media(box):
            text = await asyncio.to_thread(fp.read_any_file_to_text, path, name)
        return text, [i.origin for i in box.images]

    async def run():
        return await asyncio.gather(work(pa, "x.docx"), work(pb, "y.docx"))

    (ta, oa), (tb, ob) = asyncio.run(run())
    assert "AAA" in ta and "BBB" in tb
    assert oa == ["word/media/a.png"], f"A 的收集器串入了其他文件: {oa}"
    assert ob == ["word/media/b.png"], f"B 的收集器串入了其他文件: {ob}"


def test_media_collector_add_enforces_budget_directly(tmp_path):
    """`MediaCollector.add()` **自身**必须拒超限，而不是只靠调用方预检。

    为什么单独测：媒体预算有**两层**防护——`_collect_media_from_zip` 里的
    「声明大小预检」和 `add()` 里的「实际字节校验」。只测前者的话，
    把 `add()` 的校验删掉测试仍然全绿（第一次写这里时就是这么漏的）。
    直接调 `add()` 才能守住第二层：预检基于 zip 头声明的 file_size，
    而畸形包可以谎报大小，最终仍需按真实字节兜一次。
    """
    box = fp.MediaCollector(limit_bytes=250_000)
    ok1 = box.add(png(pad=100_000, tag=b"a"), "png", "img1.png")
    ok2 = box.add(png(pad=100_000, tag=b"b"), "png", "img2.png")
    ok3 = box.add(png(pad=100_000, tag=b"c"), "png", "img3.png")

    assert ok1 is True
    assert ok2 is True
    assert ok3 is False, "第三张会超 250KB 预算（每张约 100KB），add() 必须返回 False"
    assert len(box.images) == 2
    assert any("超上限" in reason for _o, reason in box.skipped)


def test_media_collector_unlimited_allows_all():
    """limit_bytes=0 表示不限（配置成 0 关闭该闸门）。"""
    box = fp.MediaCollector(limit_bytes=0)
    for i in range(3):
        assert box.add(png(pad=100_000, tag=str(i).encode()), "png", f"{i}.png") is True
    assert len(box.images) == 3


# ─── zip 支持（D8=A：单层不递归） ───────────────────────────────
def test_zip_reads_document_members(tmp_path):
    """zip 内的文档成员要被读取（最常见的是打包的 txt/pdf）。"""
    p = tmp_path / "pack.zip"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("readme.txt", "压缩包里的文本内容")
        zf.writestr("notes.md", "# 标题\n正文")
    notes: list[str] = []
    with fp.collect_parse_notes(notes):
        text = fp.read_any_file_to_text(str(p), "pack.zip")
    assert "压缩包里的文本内容" in text
    assert "── readme.txt ──" in text
    assert any("读取 2 个文档成员" in n for n in notes)


def test_zip_extracts_images(tmp_path):
    """zip 里的图片走媒体旁路（用户的真实场景：把一堆截图打包发上来）。"""
    p = tmp_path / "shots.zip"
    with zipfile.ZipFile(p, "w") as zf:
        for i in range(3):
            zf.writestr(f"shot{i}.png", png(tag=str(i).encode()))
    box = fp.MediaCollector(limit_bytes=20 * 1024 * 1024)
    with fp.collect_media(box):
        fp.read_any_file_to_text(str(p), "shots.zip")
    assert len(box.images) == 3


def test_zip_nested_is_skipped_not_recursed(tmp_path):
    """嵌套压缩包必须**跳过并记原因**，不能让用户以为读到了。"""
    inner = tmp_path / "inner.zip"
    with zipfile.ZipFile(inner, "w") as zf:
        zf.writestr("deep.txt", "深层内容")
    p = tmp_path / "outer.zip"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("top.txt", "顶层内容")
        zf.write(inner, "inner.zip")

    notes: list[str] = []
    with fp.collect_parse_notes(notes):
        text = fp.read_any_file_to_text(str(p), "outer.zip")

    assert "顶层内容" in text
    assert "深层内容" not in text, "嵌套 zip 不该被递归读取"
    assert any("嵌套压缩包" in n for n in notes), "跳过嵌套包必须留下提示"


def test_zip_empty_reports_clearly(tmp_path):
    """包内无可读内容时给明确原因，不返回空串当成功。"""
    p = tmp_path / "onlybin.zip"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("data.bin", b"\x00\x01\x02" * 100)
    with pytest.raises(RuntimeError, match="没有可读内容"):
        fp.read_any_file_to_text(str(p), "onlybin.zip")


def test_zip_path_traversal_skipped(tmp_path):
    """成员名带 `..` 或绝对路径 → 跳过（不信任成员名）。"""
    p = tmp_path / "evil.zip"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("ok.txt", "安全内容")
        zf.writestr("../../escape.txt", "穿越内容")
    notes: list[str] = []
    with fp.collect_parse_notes(notes):
        text = fp.read_any_file_to_text(str(p), "evil.zip")
    assert "安全内容" in text
    assert "穿越内容" not in text


def test_zip_detected_by_content(tmp_path):
    """普通 zip 要被内容嗅探认出来（不只是靠扩展名）。"""
    p = tmp_path / "x.zip"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("a.txt", "hello")
    assert fp.detect_format(str(p)) == ("zip", "zip")


def test_zip_not_confused_with_docx(tmp_path):
    """真实 docx 仍应嗅探成 docx，不能被新加的 zip 分支抢走。"""
    p = make_docx(tmp_path / "real.docx", {"i.png": png()})
    assert fp.detect_format(p)[0] == "docx"


# ─── PDF 扫描件页渲染（D2） ────────────────────────────────────
def test_pdf_render_capability_reported():
    """渲染能力要可探测（PIL 缺失时如实说不可用，而不是解析中途炸）。"""
    ok = fp.pdf_page_render_available()
    assert isinstance(ok, bool)
    if fp._pdfium is not None and not ok:
        # pypdfium2 在但 Pillow 不在 ⇒ 必须能说明原因
        assert not fp.pil_available()


def test_pdf_without_text_layer_renders_pages(tmp_path):
    """无文字层的 PDF 在挂了收集器时要整页渲染（D2 的核心价值）。"""
    if not fp.pdf_page_render_available():
        pytest.skip("需要 pypdfium2 + Pillow 才能渲染页")

    p = tmp_path / "scan.pdf"
    p.write_bytes(
        b"%PDF-1.4\n"
        b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
        b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]>>endobj\n"
        b"trailer<</Root 1 0 R>>\n%%EOF\n"
    )
    box = fp.MediaCollector(limit_bytes=50 * 1024 * 1024)
    notes: list[str] = []
    with fp.collect_media(box), fp.collect_parse_notes(notes):
        text = fp.read_any_file_to_text(str(p), "scan.pdf")

    assert text == "", "扫描件正文为空，内容全部来自图片描述"
    assert len(box.images) >= 1, "应渲染出至少一页"
    assert box.images[0].origin.startswith("第"), "页码来源要标进 origin"
    assert any("无文字层" in n for n in notes)


def test_pdf_without_text_and_without_sink_still_errors(tmp_path):
    """没挂收集器（未启用图片通道）时保持旧行为：明确报错，不静默返回空。"""
    p = tmp_path / "scan2.pdf"
    p.write_bytes(
        b"%PDF-1.4\n"
        b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
        b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]>>endobj\n"
        b"trailer<</Root 1 0 R>>\n%%EOF\n"
    )
    with pytest.raises(RuntimeError, match="未提取到任何文字"):
        fp.read_any_file_to_text(str(p), "scan2.pdf")

# ─── gz 内层图片（v1.10.0 真实缺陷回归） ────────────────────────
def test_gz_inner_image_goes_to_media_sink(tmp_path):
    """`shot.png.gz`：内层是图片时必须交媒体旁路，不能报「这是图片文件，请直接发」。

    踩到的真实缺陷：`_read_gz` 递归调 `read_any_file_to_text`，而同步入口对图片
    一律拒绝（v1.10.0 的准确原因分支）。用户明明已经把图发过来了，却被告知
    「图片请直接在聊天框发送」——提示自相矛盾。
    """
    import gzip

    p = tmp_path / "shot.png.gz"
    with gzip.open(p, "wb") as f:
        f.write(png())

    box = fp.MediaCollector(limit_bytes=10 * 1024 * 1024)
    notes: list[str] = []
    with fp.collect_media(box), fp.collect_parse_notes(notes):
        text = fp.read_any_file_to_text(str(p), "shot.png.gz")

    assert text == "", "正文为空，内容全部来自图片描述"
    assert len(box.images) == 1, f"应抽出 1 张，实际 {len(box.images)}"
    assert "gz 内层" in box.images[0].origin, f"来源要标清是 gz 内层: {box.images[0].origin}"
    assert any("GZ 内层是图片" in n for n in notes), f"应留一条提示: {notes}"


def test_gz_inner_image_without_sink_still_rejected(tmp_path):
    """没挂收集器（图片通道关闭）时保持旧行为：明确拒绝，不静默返回空串。

    静默返回空串会让上层拿到「解析成功但没内容」，那是最难排查的失败形态。
    """
    import gzip

    p = tmp_path / "shot2.png.gz"
    with gzip.open(p, "wb") as f:
        f.write(png())
    with pytest.raises(ValueError, match="来自 gz"):
        fp.read_any_file_to_text(str(p), "shot2.png.gz")
