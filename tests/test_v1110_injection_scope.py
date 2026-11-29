# -*- coding: utf-8 -*-
"""v1.11.0：文件注入的作用域——群聊不公告已读入文件，私聊入库完成唤醒 Planner。

两个真机问题驱动：

1. **群聊文件不一定是发给 bot 的。**
   `reader.enable_group` 只管「读不读」，不管「是否为你而读」——群里任何成员发的文件
   都会被解析入库，而 `announce_file_context` 又会公告「本会话已读入文件：《x.pdf》」。
   公告等于替上传者把文件推到 Planner 面前，它就会主动拿别人的文件接话。
   修法只压「已读入」这一段，**保留**「正在解析」——后者防的是模型断言内容缺失
   （v1.3.9 真机事故），压掉会制造反向误判。

2. **私聊收到文件只让对方等，解析完没有下文。**
   `silent_success=True` 且 `ack_min_chars=0` 时，解析完成不会有任何消息；
   `_parsing_notice` 又只注入 Planner、不发聊天。用户不知道何时能问。
   修法走 `maisaka.proactive.trigger` 唤醒 Planner，由模型自己决定说不说 ——
   插件直发「已读取《x》」是 v1.3.7 否决过的做法（与人格化回复并列、纯噪音）。

另守一条边界：群聊压掉公告后若 `parts` 为空，不得注入空公告
（`_inject_items` 无条件追加 item）。
"""

import asyncio
import logging
import time
from pathlib import Path

from packaging.version import Version

from fakehost import FakeHost, bind_context, build_context, get_default_config, load_plugin_module

LOGGER = logging.getLogger("test.v1110_injection_scope")
PROACTIVE = "maisaka.proactive.trigger"
FIXED_TEXT = "苹果富含维生素C，这一章的结论是每日一颗。"


async def _embed_stub(texts):
    return [[float(len(t) % 7), 1.0] for t in texts]


def _new_plugin(rpc_call=None, mod_name="file_reader_v1110_scope_under_test"):
    """建一个真插件 + FakeHost；返回 (plugin, mod, host)。"""
    plugin_dir = Path(__file__).resolve().parent.parent
    mod = load_plugin_module(plugin_dir, mod_name)
    plugin = mod.create_plugin()
    host = FakeHost("org.mai-mai.file-reader")
    ctx = build_context(
        "org.mai-mai.file-reader", rpc_call=rpc_call or host.rpc_call
    )
    bind_context(plugin, ctx, get_default_config(mod.FileReaderConfig))
    # 解析结果固定化：不依赖真实文件魔数/编码嗅探
    mod.read_any_file_to_text = lambda _path, _name: FIXED_TEXT * 20
    plugin._embed = _embed_stub
    asyncio.run(plugin.on_load())
    return plugin, mod, host


def _notice_text(result) -> str:
    items = result.get("modified_kwargs", {}).get("items") or []
    assert items, f"应注入一条公告: {result}"
    return str(items[-1]["parts"][0]["text"])


async def _ingest(plugin, session_id: str, name: str = "笔记.txt") -> None:
    await plugin._handle_file(
        session_id=session_id, conversation_id=session_id,
        stream_id=f"stream-{session_id}",
        fdata={"name": name, "bytes": b"abc"},
    )


# ── 群聊不公告已读入文件 ──────────────────────────────────────


def test_group_session_does_not_announce_loaded_files():
    """群聊 + 已入库文件 → 不注入「本会话已读入文件」，且不注入空公告。"""
    plugin, _, _ = _new_plugin()
    try:
        async def _drive():
            await _ingest(plugin, "g1")
            plugin._session_is_group["g1"] = True
            res = await plugin.announce_file_context(session_id="g1", items=[])
            assert res == {"action": "continue"}, f"群聊不应注入任何公告: {res}"

        asyncio.run(_drive())
    finally:
        asyncio.run(plugin.on_unload())


def test_private_session_still_announces_loaded_files():
    """私聊行为不得改动（回归保护）。"""
    plugin, _, _ = _new_plugin()
    try:
        async def _drive():
            await _ingest(plugin, "p1")
            res = await plugin.announce_file_context(session_id="p1", items=[])
            text = _notice_text(res)
            assert "本会话已读入文件" in text and "《笔记.txt》" in text, text

        asyncio.run(_drive())
    finally:
        asyncio.run(plugin.on_unload())


def test_announce_in_group_switch_restores_old_behaviour():
    """announce_in_group=True → 群聊恢复公告（回滚路径必须可用）。"""
    plugin, _, _ = _new_plugin()
    try:
        async def _drive():
            await _ingest(plugin, "g2")
            plugin._session_is_group["g2"] = True
            plugin.config.reader.announce_in_group = True
            res = await plugin.announce_file_context(session_id="g2", items=[])
            assert "本会话已读入文件" in _notice_text(res)

        asyncio.run(_drive())
    finally:
        asyncio.run(plugin.on_unload())


def test_group_still_announces_parsing_state():
    """群聊压掉「已读入」，但「正在解析」必须保留——它防的是「断言内容缺失」。"""
    plugin, _, _ = _new_plugin()
    try:
        plugin._session_is_group["g3"] = True
        plugin._parsing[1] = {
            "session_id": "g3", "name": "大文件.pdf", "started_at": time.time() - 120,
        }
        res = asyncio.run(plugin.announce_file_context(session_id="g3", items=[]))
        text = _notice_text(res)
        assert "正在解析" in text and "《大文件.pdf》" in text, text
        assert "已读入文件" not in text, "群聊不得公告已读入"
    finally:
        asyncio.run(plugin.on_unload())


def test_new_config_keys_and_defaults():
    """默认值即修法：群聊误检是缺陷，不该要求用户先改配置。"""
    plugin, mod, _ = _new_plugin()
    try:
        reader = mod.ReaderConfig()
        assert reader.announce_in_group is False, "群聊公告默认关闭"
        assert reader.notify_when_ready is True, "私聊入库唤醒默认开启"
        assert reader.enable_group is True, "群聊读取总开关不得被动到"
    finally:
        asyncio.run(plugin.on_unload())


# ── 私聊入库完成唤醒 Planner ─────────────────────────────────


def test_private_parse_completion_triggers_proactive():
    """私聊 + 耗时达标 → 唤醒一次，intent 带上文件名。"""
    plugin, _, host = _new_plugin()
    assert plugin._NOTIFY_MIN_SECONDS > 0, "门槛常量应存在"
    try:
        async def _drive():
            # 门槛压到 0 以模拟「长解析」，否则测试要真等 10 秒
            plugin._NOTIFY_MIN_SECONDS = 0.0
            await _ingest(plugin, "pp1", name="长文档.txt")

        asyncio.run(_drive())
        calls = host.calls_of(PROACTIVE)
        assert len(calls) == 1, f"私聊入库完成应唤醒一次: {calls}"
        args = calls[0]
        assert args.get("stream_id") == "stream-pp1", args
        assert "长文档.txt" in str(args.get("intent") or ""), args
    finally:
        asyncio.run(plugin.on_unload())


def test_group_parse_completion_does_not_trigger_proactive():
    """群聊不唤醒：群里解析完就插话，等于替上传者点名 bot。"""
    plugin, _, host = _new_plugin()
    try:
        async def _drive():
            plugin._NOTIFY_MIN_SECONDS = 0.0
            plugin._session_is_group["gg1"] = True
            await _ingest(plugin, "gg1", name="群文件.txt")

        asyncio.run(_drive())
        assert host.calls_of(PROACTIVE) == [], "群聊不得唤醒 Planner"
    finally:
        asyncio.run(plugin.on_unload())


def test_fast_parse_does_not_trigger_proactive():
    """耗时未达门槛不唤醒：小文件秒读，用户没经历「等」，多一次模型调用没有收益。"""
    plugin, _, host = _new_plugin()
    try:
        asyncio.run(_ingest(plugin, "pp2", name="小文件.txt"))
        assert host.calls_of(PROACTIVE) == [], "耗时 <10s 不应唤醒"
    finally:
        asyncio.run(plugin.on_unload())


def test_notify_when_ready_switch_off():
    """notify_when_ready=False → 回到 v1.10.0 行为（回滚路径）。"""
    plugin, _, host = _new_plugin()
    try:
        async def _drive():
            plugin._NOTIFY_MIN_SECONDS = 0.0
            plugin.config.reader.notify_when_ready = False
            await _ingest(plugin, "pp4", name="文档.txt")

        asyncio.run(_drive())
        assert host.calls_of(PROACTIVE) == [], "开关关闭后不得唤醒"
    finally:
        asyncio.run(plugin.on_unload())


def test_proactive_failure_does_not_break_ingestion(caplog):
    """能力被拒/流不存在等异常必须静默降级：唤醒是体验优化，不能影响入库。"""
    host = FakeHost("org.mai-mai.file-reader")

    async def _raising_rpc(method, plugin_id="", payload=None, **kwargs):
        capability = dict(payload or {}).get("capability") or method
        if capability == PROACTIVE:
            raise RuntimeError("插件 org.mai-mai.file-reader 未获授权能力: maisaka.proactive.trigger")
        return await FakeHost.rpc_call(host, method, plugin_id, payload, **kwargs)

    plugin, _, _ = _new_plugin(rpc_call=_raising_rpc, mod_name="file_reader_v1110_fail_under_test")
    try:
        async def _drive():
            plugin._NOTIFY_MIN_SECONDS = 0.0
            with caplog.at_level(logging.WARNING):
                await _ingest(plugin, "pp3", name="文档.txt")
            vs = plugin._get_vs("pp3", "pp3")
            assert vs.files, "唤醒失败不得影响入库"
            assert "文档.txt" in vs.files

        asyncio.run(_drive())
        assert any("唤醒 Planner 失败" in r.getMessage() for r in caplog.records), [
            r.getMessage() for r in caplog.records
        ]
    finally:
        asyncio.run(plugin.on_unload())


# ── 版本 ──────────────────────────────────────────────────────


def test_config_version_bumped():
    """新增配置键必须 bump config_version，否则存量实例不补键（v1.7.0 起的既有规则）。"""
    plugin, mod, _ = _new_plugin()
    try:
        cfg = mod.FileReaderConfig()
        assert Version(cfg.plugin.config_version) >= Version("1.11.0"), cfg.plugin.config_version
    finally:
        asyncio.run(plugin.on_unload())
