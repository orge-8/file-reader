# -*- coding: utf-8 -*-
"""v1.11.3：占位名去冲突 + 扫描件渲染前截断与文案如实。

真机 11-29 16:02 / 16:11 两次连续发「附件」：

    16:02  16 万字《业余无线电爱好者实用手册》→ 入库 `附件` 204 块
    16:11  另一份 166 页扫描件（2.1MB）→ 入库 `附件` 3 块
    16:12  search_file 返回 1797 字全文，模型的 reasoning 写
           "The 已读文件内容 says 《附件》全文 is about 诡辩的起源...
            wait that seems unrelated to 《业余无线电手册》"

两个独立缺陷：

1. **同名即覆盖。** `vector_store` 的 `self._files[file_name] = entry` 是刻意的
   「同名替换」（同一文件重发应当替换），但它分不清「同一个文件」和「两个不同文件
   恰好都叫『附件』」。QQ 无后缀附件的 name 恒为「附件」，于是前一份被整份顶掉。
2. **扫描件只识别 8 页，日志却说识别了 166 页。** `_pdfium_render_pages` 把 166 页
   全部渲染成 PNG（解析 27.39s），`fr_image` 里才按 `max_images_per_file=8` 截断，
   其余 158 张直接丢弃；而 `_read_pdf` 的提示用 `rendered`（渲染页数）冒充「识别页数」。
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import file_parser
from fakehost import FakeHost, bind_context, build_context, get_default_config, load_plugin_module
from vector_store import FileEntry

PLUGIN_DIR = Path(__file__).resolve().parent.parent
PLUGIN_ID = "org.mai-mai.file-reader"


async def _embed_ok(texts, **_kwargs):
    return [[float(len(t) % 7), 1.0] for t in texts]


def _new_plugin(mod_name="file_reader_v1113_under_test"):
    mod = load_plugin_module(PLUGIN_DIR, mod_name)
    plugin = mod.create_plugin()
    host = FakeHost(PLUGIN_ID)
    bind_context(plugin, build_context(PLUGIN_ID, rpc_call=host.rpc_call),
                 get_default_config(mod.FileReaderConfig))
    plugin._embed = _embed_ok
    asyncio.run(plugin.on_load())
    return plugin, mod, host


# ── 占位名去冲突 ────────────────────────────────────────────


def test_placeholder_name_gets_digest_suffix_on_collision():
    """已有「附件」时，新文件改名 `附件·<指纹>`，旧 entry 不被覆盖。"""
    plugin, _, _ = _new_plugin()
    try:
        vs = plugin._get_vs("s1", "s1")
        vs.files["附件"] = FileEntry(file_name="附件", chunks=["旧内容"], vectors=[])
        renamed = plugin._dedupe_placeholder_name(vs, "附件", "abcdef123456")
        assert renamed == "附件·abcdef", renamed

        # 真机形态：入库后两份共存
        vs.files[renamed] = FileEntry(file_name=renamed, chunks=["新内容"], vectors=[])
        assert "附件" in vs.files and "附件·abcdef" in vs.files
        assert vs.files["附件"].chunks == ["旧内容"], "旧文件内容不得被顶掉"
    finally:
        asyncio.run(plugin.on_unload())


def test_real_filename_never_renamed():
    """真名不参与去冲突——同名替换对真名是正确语义。"""
    plugin, _, _ = _new_plugin()
    try:
        vs = plugin._get_vs("s2", "s2")
        vs.files["报告.pdf"] = FileEntry(file_name="报告.pdf", chunks=["旧"], vectors=[])
        assert plugin._dedupe_placeholder_name(vs, "报告.pdf", "abcdef123456") == "报告.pdf"
    finally:
        asyncio.run(plugin.on_unload())


def test_placeholder_without_collision_keeps_name():
    """没有同名冲突时保持原样（不要给第一个文件就加后缀）。"""
    plugin, _, _ = _new_plugin()
    try:
        vs = plugin._get_vs("s3", "s3")
        assert plugin._dedupe_placeholder_name(vs, "附件", "abcdef123456") == "附件"
        assert plugin._dedupe_placeholder_name(vs, "unsupported", "abcdef123456") == "unsupported"
    finally:
        asyncio.run(plugin.on_unload())


def test_no_digest_keeps_name():
    """拿不到内容指纹时宁可保持原名，也不要编一个假后缀。"""
    plugin, _, _ = _new_plugin()
    try:
        vs = plugin._get_vs("s4", "s4")
        vs.files["附件"] = FileEntry(file_name="附件", chunks=["旧"], vectors=[])
        assert plugin._dedupe_placeholder_name(vs, "附件", "") == "附件"
    finally:
        asyncio.run(plugin.on_unload())


# ── 扫描件渲染截断 ──────────────────────────────────────────


def test_scan_page_limit_applies_image_cap():
    """166 页扫描件 + 上限 8 ⇒ 只渲染 8 页（旧行为是渲染 166 页再丢弃 158 页）。"""
    assert file_parser._scan_page_limit(166, 500, 8) == 8
    assert file_parser._scan_page_limit(166, 500, 0) == 166, "0 = 不限制，退回旧行为"
    assert file_parser._scan_page_limit(3, 500, 8) == 3, "不足上限时按实际页数"
    assert file_parser._scan_page_limit(166, 50, 8) == 8, "两个上限取最小"
    assert file_parser._scan_page_limit(166, 5, 8) == 5, "pdf_max_pages 更小时听它的"
    assert file_parser._scan_page_limit(0, 500, 8) == 0


def test_scan_image_limit_synced_from_config():
    """插件把 [image].max_images_per_file 推给解析层。"""
    plugin, _, _ = _new_plugin()
    try:
        assert file_parser.get_pdf_scan_image_limit() == plugin.config.image.max_images_per_file

        plugin.config.image.max_images_per_file = 24
        plugin._apply_image_config()
        assert file_parser.get_pdf_scan_image_limit() == 24, "改了配置要立刻生效"

        plugin.config.image.max_images_per_file = 0
        plugin._apply_image_config()
        assert file_parser.get_pdf_scan_image_limit() == 0, "0 = 不限制"
    finally:
        file_parser.set_pdf_scan_image_limit(0)
        asyncio.run(plugin.on_unload())


def test_scan_note_reports_total_and_cap():
    """截断提示必须同时给出「总页数 / 实际送识别页数 / 上限来源」。"""
    text = file_parser._scan_limit_note(166, 8, 8, 500)
    assert "共 166 页" in text and "前 8 页送识别" in text, text
    assert "max_images_per_file" in text, text
    assert "166 页送识别" not in text, "不得再把渲染页数说成识别页数"

    # pdf_max_pages 更小时，上限来源要说它
    text2 = file_parser._scan_limit_note(166, 5, 8, 5)
    assert "pdf_max_pages=5" in text2, text2

    # 媒体总量上限触发时（首页就加不进去）也不能撒谎
    text3 = file_parser._scan_limit_note(166, 3, 8, 500)
    assert "共 166 页" in text3 and "前 3 页" in text3, text3


def test_scanned_pdf_note_no_longer_overclaims():
    """静态守：`_read_pdf` 不再用 rendered 冒充「整本已识别」。"""
    src = (PLUGIN_DIR / "file_parser.py").read_text(encoding="utf-8")
    assert "PDF 无文字层，已按图片识别前" not in src, "旧文案（把渲染页数说成识别页数）应已删除"
    assert "PDF 无文字层，本次按图片识别" in src
