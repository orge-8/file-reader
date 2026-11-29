# -*- coding: utf-8 -*-
"""v1.11.2：检索 query 被宿主 `<message …>` 头污染 + 文件占位文本轮次改注入概览。

真机证据（11-29 15:38 planner 记录 `request_items[32]`）：一条文件消息被宿主编成两段——

    parts[0] = "<message msg_id=\"1760538762\" time=\"15:38:08\" user=\"用户B\">\\n"
    parts[1] = "[文件] 附件，大小: 1190685"

而 `_extract_last_user_query` 只取**第一个**非空 text part，于是检索 query 变成那个
消息头，零语义。后果二选一：无命中（v1.3.0 决定不注入）或命中一堆无关片段——两种都让
模型只能回「你到底想让我从里面找啥」。

v1.11.1 加的概览兜底认的是 `<plugin_proactive_task …>` 文本，但那轮 replyer 的最后一条
user item 是文件消息（proactive 文本只在 Planner 侧），所以条件永远不成立，日志里也确实
没有那行注入记录。

本文件守：query 提取（拼全段 + 剥头）、占位文本识别边界、概览注入。
"""

import asyncio
import logging
from pathlib import Path

from fakehost import FakeHost, bind_context, build_context, get_default_config, load_plugin_module
from vector_store import FileEntry

PLUGIN_DIR = Path(__file__).resolve().parent.parent
PROACTIVE_ID = "org.mai-mai.file-reader"


async def _embed_ok(texts, **_kwargs):
    return [[float(len(t) % 7), 1.0] for t in texts]


def _new_plugin(mod_name="file_reader_v1112_under_test"):
    mod = load_plugin_module(PLUGIN_DIR, mod_name)
    plugin = mod.create_plugin()
    host = FakeHost(PROACTIVE_ID)
    bind_context(plugin, build_context(PROACTIVE_ID, rpc_call=host.rpc_call),
                 get_default_config(mod.FileReaderConfig))
    plugin._embed = _embed_ok
    asyncio.run(plugin.on_load())
    return plugin, mod, host


def _msg_item(*texts: str) -> dict:
    return {
        "item_type": "UserMessageItem",
        "meta": {"item_id": "u", "logical_turn_id": None, "timestamp": "2026-11-29T15:38:08"},
        "parts": [{"type": "text", "text": t} for t in texts],
    }


HEADER = '<message msg_id="1760538762" time="15:38:08" user="用户B">\n'


def _big_entry(name="附件", chunks=204,
               chunk_text="这是一份很长的文档正文内容，用来验证概览兜底是否被走到而不是全文直注。"):
    entry = FileEntry(file_name=name, chunks=[chunk_text] * chunks, vectors=[])
    assert entry.total_chars() > 6000, "构造失败：必须超过直注阈值才会走到概览分支"
    return entry


def _inject_text(result) -> str:
    items = result.get("modified_kwargs", {}).get("items") or []
    if not items:
        return ""
    return "\n".join(
        str(p.get("text", "")) for p in (items[-1].get("parts") or []) if isinstance(p, dict)
    )


# ── query 提取 ──────────────────────────────────────────────


def test_extract_strips_message_header_from_split_parts():
    """两段式文件消息 → 只剩占位正文，不能只剩消息头。"""
    plugin, mod, _ = _new_plugin()
    try:
        P = mod.FileReaderPlugin
        items = [_msg_item(HEADER, "[文件] 附件，大小: 1190685")]
        assert P._extract_last_user_query(items) == "[文件] 附件，大小: 1190685"
    finally:
        asyncio.run(plugin.on_unload())


def test_extract_strips_header_from_single_part():
    """单段形态（头与正文在同一段）同样要剥头。"""
    plugin, mod, _ = _new_plugin()
    try:
        P = mod.FileReaderPlugin
        items = [_msg_item('<message msg_id="1" user="A">\n同一个文件吧？你发第二遍了')]
        assert P._extract_last_user_query(items) == "同一个文件吧？你发第二遍了"
    finally:
        asyncio.run(plugin.on_unload())


def test_extract_picks_last_user_item_only():
    plugin, mod, _ = _new_plugin()
    try:
        P = mod.FileReaderPlugin
        items = [
            _msg_item('<message msg_id="1" user="A">\n第一句'),
            {"item_type": "AssistantMessageItem", "parts": [{"type": "text", "text": "助手回复"}]},
            _msg_item('<message msg_id="2" user="A">\n第二句'),
        ]
        assert P._extract_last_user_query(items) == "第二句"
    finally:
        asyncio.run(plugin.on_unload())


def test_collect_user_queries_also_strips_header():
    """追问改写取历史 query 时同样不能带头，否则越拼越没语义。"""
    plugin, mod, _ = _new_plugin()
    try:
        P = mod.FileReaderPlugin
        items = [
            _msg_item(HEADER, "这份文档讲什么"),
            _msg_item('<message msg_id="2" user="A">\n第三章呢'),
        ]
        assert P._collect_user_queries(items, limit=2) == ["这份文档讲什么", "第三章呢"]
    finally:
        asyncio.run(plugin.on_unload())


# ── 占位文本识别边界 ────────────────────────────────────────


def test_placeholder_recognised():
    plugin, mod, _ = _new_plugin()
    try:
        P = mod.FileReaderPlugin
        for text in (
            "[文件] 附件，大小: 1190685",
            "[文件] 奶蛙学 必修第一册.pdf，大小: 9547",
            "[视频] 文件: 7a76db9e3.mp4，大小: 3977255",
            "[unsupported]",
        ):
            assert P._is_file_placeholder_query(text) is True, text
    finally:
        asyncio.run(plugin.on_unload())


def test_placeholder_not_confused_with_real_question():
    """文件消息带正文/追问时必须照常检索，不能被概览顶掉。"""
    plugin, mod, _ = _new_plugin()
    try:
        P = mod.FileReaderPlugin
        for text in (
            "[文件] 报告.pdf，大小: 1024 帮我总结一下",
            "在吗",
            "第三章讲了什么",
            "",
        ):
            assert P._is_file_placeholder_query(text) is False, text
    finally:
        asyncio.run(plugin.on_unload())


# ── 注入行为 ────────────────────────────────────────────────


def test_file_placeholder_turn_injects_overview(caplog):
    """只发了文件、还没提问 → 注入概览，不拿占位文本去检索。"""
    plugin, _, _ = _new_plugin()
    try:
        embed_calls: list[object] = []

        async def _counting(texts):
            embed_calls.append(texts)
            return await _embed_ok(texts)

        vs = plugin._get_vs("f1", "f1")
        vs.files["附件"] = _big_entry()
        plugin._embed = _counting

        with caplog.at_level(logging.INFO):
            res = asyncio.run(plugin.inject_file_context(
                session_id="f1",
                items=[_msg_item(HEADER, "[文件] 附件，大小: 1190685")],
                item_schema_version=1, task_name="replyer",
            ))
        text = _inject_text(res)
        assert "以下是本会话已就绪的文件" in text, text
        assert "《附件》" in text and "204 段" in text, text
        assert not embed_calls, f"占位文本轮不应触发检索 embedding: {embed_calls}"
        assert any("注入文件概览代替检索" in r.getMessage() for r in caplog.records)
    finally:
        asyncio.run(plugin.on_unload())


def test_question_turn_still_searches_not_overview():
    """「文件 + 追问」这种正常形态仍走检索，概览不能抢。"""
    plugin, _, _ = _new_plugin()
    try:
        vs = plugin._get_vs("f2", "f2")
        entry = _big_entry()
        vs.files["附件"] = entry
        vs._lexical.add("附件", list(entry.chunks))

        res = asyncio.run(plugin.inject_file_context(
            session_id="f2",
            items=[_msg_item('<message msg_id="9" user="A">\n文档正文内容讲了什么')],
            item_schema_version=1, task_name="replyer",
        ))
        text = _inject_text(res)
        assert "以下是本会话已就绪的文件" not in text, text
        # 命中分支的注入文案是「以下是本会话已读过的文件内容：」+ 片段/概要。
        # 这里要确认走的是检索，而不是概览兜底。
        assert "以下是本会话已读过的文件内容" in text, f"应走检索而非概览: {text[:300]}"
        # 检索命中时不应只给概览：要带上文件正文块
        assert text.count("文档正文内容") >= 1, text[:300]
    finally:
        asyncio.run(plugin.on_unload())


def test_small_file_placeholder_still_full_text():
    """小文件仍走全文直注（它在概览分支之前）。"""
    plugin, _, _ = _new_plugin()
    try:
        vs = plugin._get_vs("f3", "f3")
        vs.files["小笔记.txt"] = FileEntry(
            file_name="小笔记.txt", chunks=["苹果富含维生素C。"], vectors=[],
        )
        res = asyncio.run(plugin.inject_file_context(
            session_id="f3",
            items=[_msg_item(HEADER, "[文件] 小笔记.txt，大小: 12")],
            item_schema_version=1, task_name="replyer",
        ))
        text = _inject_text(res)
        assert "以下是本会话已读过的文件内容" in text, text
        assert "以下是本会话已就绪的文件" not in text, text
    finally:
        asyncio.run(plugin.on_unload())


def test_proactive_branch_still_works():
    """v1.11.1 的唤醒轮分支保留（回归保护）。"""
    plugin, _, _ = _new_plugin()
    try:
        vs = plugin._get_vs("f4", "f4")
        vs.files["附件"] = _big_entry()
        task = (
            f'<plugin_proactive_task id="proactive:{PROACTIVE_ID}:1" plugin_id="{PROACTIVE_ID}">\n'
            "插件请求你主动处理一轮聊天：《附件》已解析入库（共 204 段）。\n</plugin_proactive_task>"
        )
        res = asyncio.run(plugin.inject_file_context(
            session_id="f4", items=[_msg_item(task)],
            item_schema_version=1, task_name="replyer",
        ))
        assert "以下是本会话已就绪的文件" in _inject_text(res)
    finally:
        asyncio.run(plugin.on_unload())


def test_empty_query_still_returns_continue():
    """完全无文本时保持原行为（不注入），避免给纯表情消息灌文件概览。"""
    plugin, _, _ = _new_plugin()
    try:
        vs = plugin._get_vs("f5", "f5")
        vs.files["附件"] = _big_entry()
        res = asyncio.run(plugin.inject_file_context(
            session_id="f5", items=[], item_schema_version=1, task_name="replyer",
        ))
        assert res == {"action": "continue"}, res
    finally:
        asyncio.run(plugin.on_unload())
