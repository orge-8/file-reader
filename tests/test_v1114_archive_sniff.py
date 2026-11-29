# -*- coding: utf-8 -*-
"""v1.11.4：压缩包魔数辨识 + 失败通知的事实澄清与投递日志。

真机 11-29 17:12：

    17:12:55  用户发 7.4MB 文件（名「附件」，无扩展名）
    17:12:56  文件处理失败：value_error | 无法识别文件格式（无扩展名且内容嗅探未命中）
    17:13:20  模型回复「这份七兆的收到了，你该不会是把一堆东西打了个包吧」

两处问题：

1. **嗅探表缺压缩格式。** `detect_format` 只认图片/PDF/RTF/OLE/ZIP，RAR/7z/bzip2/xz
   一律落到「无法识别文件格式」——这句话没有行动建议，用户不知道该重发什么。
   插件本来就只支持 zip（单层解压），认出魔数才能说「这是 RAR，请解包或改用 zip」。
2. **失败通知说了状态但没说后果。** 原文案「读取失败：X」只讲状态，
   模型容易圆场成「收到了」；而且投递过程零日志，出问题时无法判断是没投递
   还是投递了模型没理。
"""

import asyncio
import logging
import tempfile
from pathlib import Path

import file_parser
from fakehost import FakeHost, bind_context, build_context, get_default_config, load_plugin_module

PLUGIN_DIR = Path(__file__).resolve().parent.parent
PLUGIN_ID = "org.mai-mai.file-reader"

# 各类压缩包的魔数（只够触发嗅探，不解压）
_MAGICS = {
    "rar": b"Rar!\x1a\x07\x00",
    "7z": b"7z\xbc\xaf\x27\x1c",
    "bzip2": b"BZh9",
    "xz": b"\xfd7zXZ\x00",
}


def _new_plugin(mod_name="file_reader_v1114_under_test"):
    mod = load_plugin_module(PLUGIN_DIR, mod_name)
    plugin = mod.create_plugin()
    host = FakeHost(PLUGIN_ID)
    bind_context(plugin, build_context(PLUGIN_ID, rpc_call=host.rpc_call),
                 get_default_config(mod.FileReaderConfig))
    asyncio.run(plugin.on_load())
    return plugin, mod, host


def _write(tmpdir: str, name: str, payload: bytes) -> str:
    p = Path(tmpdir) / name
    p.write_bytes(payload + b"\x00" * 32)
    return str(p)


# ── 压缩包嗅探 ───────────────────────────────────────────────


def test_detect_format_recognizes_compressed_archives():
    """四类解不开的压缩格式都能按魔数认出，不再落进「未命中」。"""
    with tempfile.TemporaryDirectory() as td:
        for fmt, magic in _MAGICS.items():
            assert file_parser.detect_format(_write(td, "x", magic)) == (fmt, "magic"), fmt


def test_extensionless_rar_gives_actionable_reason():
    """真机形态：名字是「附件」、无扩展名、内容是 RAR。

    必须给出「这是 RAR 压缩包 + 怎么办」，而不是「无法识别文件格式」。
    """
    with tempfile.TemporaryDirectory() as td:
        path = _write(td, "附件", _MAGICS["rar"])
        try:
            file_parser.read_any_file_to_text(path, "附件")
        except ValueError as e:
            msg = str(e)
        else:
            raise AssertionError("RAR 内容不应被当成可解析文件")
    assert "RAR 压缩包" in msg, msg
    assert "zip" in msg, "必须给出可执行的替代方案"
    assert "无法识别文件格式" not in msg, f"不得再报无行动建议的兜底文案: {msg}"


def test_named_7z_suffix_gives_same_reason():
    """带 .7z 扩展名时走扩展名分支，文案与嗅探分支一致（同一份字典）。"""
    with tempfile.TemporaryDirectory() as td:
        path = _write(td, "包.7z", _MAGICS["7z"])
        try:
            file_parser.read_any_file_to_text(path, "包.7z")
        except ValueError as e:
            msg = str(e)
        else:
            raise AssertionError("7z 不应被解析")
    assert "7z 压缩包" in msg, msg
    assert "无法识别文件格式" not in msg, msg


def test_bzip2_and_xz_are_covered():
    """.bz2 / .xz 不在支持表里，靠嗅探给准确原因。"""
    with tempfile.TemporaryDirectory() as td:
        for fmt, magic in (("bzip2", _MAGICS["bzip2"]), ("xz", _MAGICS["xz"])):
            path = _write(td, "附件", magic)
            try:
                file_parser.read_any_file_to_text(path, "附件")
            except ValueError as e:
                msg = str(e)
            else:
                raise AssertionError(f"{fmt} 不应被解析")
            assert f"{fmt} 压缩包" in msg, msg


def test_gzip_magic_stays_unrecognized_by_design():
    """gzip 有意不认：`.gz` 在支持表内，映射成 "gz" 会让无扩展名 gz 在内层
    再报一次「无法识别」，比现状更绕。这条守着「不要顺手加」。"""
    with tempfile.TemporaryDirectory() as td:
        assert file_parser.detect_format(_write(td, "x", b"\x1f\x8b\x08\x00")) == ("", "")
    assert "gz" not in file_parser.ARCHIVE_UNSUPPORTED


def test_zip_still_parses():
    """zip 仍是支持格式——压缩包识别不能把 zip 一起拒掉。"""
    import zipfile

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "包.zip"
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("笔记.txt", "苹果富含维生素C。")
        assert file_parser.detect_format(str(p)) == ("zip", "zip")
        text = file_parser.read_any_file_to_text(str(p), "包.zip")
    assert "苹果" in text, text


# ── 失败通知 ─────────────────────────────────────────────────


def test_notice_forbids_claiming_read():
    """通知必须说清「这条消息没有可读内容」，避免模型回「收到了」。"""
    plugin, _, _ = _new_plugin()
    try:
        plugin._add_notice("s1", "附件", "无法识别文件格式（无扩展名且内容嗅探未命中）")
        text = plugin._take_notice("s1")
    finally:
        asyncio.run(plugin.on_unload())
    assert "读取失败" in text, text
    assert "不要声称已读到" in text, text
    assert "不要用更早文件的内容代替它" in text, text


def test_notice_delivery_is_logged(caplog):
    """投递留痕：能回答「通知到底发出去了吗」。"""
    plugin, _, _ = _new_plugin()
    try:
        plugin._add_notice("s2", "附件", "这是 RAR 压缩包")

        async def _drive():
            return await plugin.inject_file_context(session_id="s2", items=[], item_schema_version=1)

        with caplog.at_level(logging.INFO, logger=f"plugin.{PLUGIN_ID}"):
            res = asyncio.run(_drive())
    finally:
        asyncio.run(plugin.on_unload())
    assert res.get("modified_kwargs", {}).get("items"), "通知应被注入"
    joined = "\n".join(r.getMessage() for r in caplog.records)
    assert "投递文件失败通知 1 条" in joined, joined
    assert "附件" in joined, joined


def test_notice_logged_only_once():
    """同名通知投递一次后不再重复（既有语义，改日志不得破坏幂等）。"""
    plugin, _, _ = _new_plugin()
    try:
        plugin._add_notice("s3", "附件", "这是 RAR 压缩包")
        first = plugin._take_notice("s3")
        second = plugin._take_notice("s3")
    finally:
        asyncio.run(plugin.on_unload())
    assert first and not second, (first, second)


def test_config_version_tracks_manifest():
    """仓库守卫：config_version 必须等于 manifest.version。

    比对 manifest 而不是写死字面量：写死的话每次 bump 都要改测试，
    改着改着就变成「为了让测试过而改测试」，反而失去守卫意义。
    """
    import json

    manifest = json.loads((PLUGIN_DIR / "_manifest.json").read_text(encoding="utf-8"))
    plugin, mod, _ = _new_plugin("fr_v1114_ver")
    try:
        cfg = mod.FileReaderConfig()
        assert cfg.plugin.config_version == manifest["version"], (
            cfg.plugin.config_version,
            manifest["version"],
        )
    finally:
        asyncio.run(plugin.on_unload())
