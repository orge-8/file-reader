# -*- coding: utf-8 -*-
"""v1.12.1：放宽文件保留期默认值（24h 滑动续期 / 500 轮 / 不限绝对寿命）。

用户选定「整天常驻」档并保持内存预算 192MB 不变：
- file_retention_time 60 → 1440 分钟
- file_max_rounds 20 → 500
- file_absolute_ttl 720 → 0（不限制；原本就有的语义，只改默认值）
"""

import asyncio
import json
import time
from pathlib import Path

from fakehost import FakeHost, bind_context, build_context, get_default_config, load_plugin_module
from vector_store import FileEntry

PLUGIN_DIR = Path(__file__).resolve().parent.parent
PLUGIN_ID = "org.mai-mai.file-reader"


def _new_plugin(mod_name="fr_v1121_retention"):
    mod = load_plugin_module(PLUGIN_DIR, mod_name)
    plugin = mod.create_plugin()
    host = FakeHost(PLUGIN_ID)
    bind_context(
        plugin,
        build_context(PLUGIN_ID, rpc_call=host.rpc_call),
        get_default_config(mod.FileReaderConfig),
    )
    asyncio.run(plugin.on_load())
    return plugin, mod


def test_retention_defaults_expanded_and_version_synced():
    mod = load_plugin_module(PLUGIN_DIR, "fr_v1121_cfg")
    cfg = mod.FileReaderConfig()
    assert cfg.reader.file_retention_time == 1440, cfg.reader.file_retention_time
    assert cfg.reader.file_max_rounds == 500, cfg.reader.file_max_rounds
    assert cfg.reader.file_absolute_ttl == 0, cfg.reader.file_absolute_ttl
    assert cfg.reader.data_budget_mb == 192, "内存预算按用户裁决保持不变"
    manifest = json.loads((PLUGIN_DIR / "_manifest.json").read_text(encoding="utf-8"))
    assert cfg.plugin.config_version == manifest["version"], "config_version 必须与 manifest 同步"


def test_default_cleanup_keeps_old_upload_if_recently_used_and_drops_idle_24h():
    plugin, _ = _new_plugin("fr_v1121_cleanup")
    try:
        vs = plugin._get_vs("s", "c")
        now = time.time()
        # 30 天前上传但 1 分钟前刚被注入：absolute_ttl=0 不限绝对寿命 → 保留
        recent = FileEntry(file_name="刚问过的旧文件.txt", chunks=["内容甲"])
        recent.upload_time = now - 30 * 86400
        recent.last_used = now - 60
        recent.rounds = 3
        # 超过 24 小时没人问 → 清理
        idle = FileEntry(file_name="长时间没人问.txt", chunks=["内容乙"])
        idle.upload_time = now - 2 * 86400
        idle.last_used = now - 1441 * 60
        vs.files[recent.file_name] = recent
        vs.files[idle.file_name] = idle

        removed = plugin._cleanup_once()
        assert removed == 1, removed
        assert "刚问过的旧文件.txt" in vs.files, "上传很久但最近被使用的文件不应过期"
        assert "长时间没人问.txt" not in vs.files, "超过 24 小时空闲应清理"
    finally:
        asyncio.run(plugin.on_unload())
