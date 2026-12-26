# -*- coding: utf-8 -*-
"""v1.11.1：修「唤醒后没内容可看」的三个断点。

真机证据（11-29 14:26~14:33 日志 + planner reasoning JSON）：

1. **概要是 0 字**。`summary_max_chars=500` 同时被写进 prompt 的「不超过 500 字」
   和 `max_tokens`；宿主用带思考的 LongCat-2.5，500 token 被 reasoning 吃光，
   `success=True` 但 `response=""`，而旧日志照样打「已生成…（0 字）」。
2. **唤醒轮把元指令当检索 query**。`inject_file_context` 取「最后一条 user item」，
   而 proactive 轮的最后一条正是插件自己注入的 `<plugin_proactive_task …>` 正文。
   拿它去 embed 一份 16 万字文档几乎必不命中，而无命中就不注入（v1.3.0 决策）
   → 模型手上什么都没有，只能回「你想让我拿它做什么」。
3. **公告空头支票**。「相关片段会在生成回复时自动附上」+「规划阶段不需要再调用
   文件读取工具」，前者实际不成立，后者与 persona 的「必须派发 subagent」互相抵消。

本文件守：概要比与空串语义、唤醒轮概览兜底、公告新措辞、描述与 persona 对齐。
"""

import ast
import asyncio
import logging
from pathlib import Path

from packaging.version import Version

from fakehost import FakeHost, bind_context, build_context, get_default_config, load_plugin_module
from vector_store import FileEntry

PLUGIN_DIR = Path(__file__).resolve().parent.parent
PROACTIVE_ID = "org.mai-mai.file-reader"


async def _embed_ok(texts):
    return [[float(len(t) % 7), 1.0] for t in texts]


def _new_plugin(mod_name="file_reader_v1111_under_test"):
    mod = load_plugin_module(PLUGIN_DIR, mod_name)
    plugin = mod.create_plugin()
    host = FakeHost(PROACTIVE_ID)
    bind_context(plugin, build_context(PROACTIVE_ID, rpc_call=host.rpc_call),
                 get_default_config(mod.FileReaderConfig))
    plugin._embed = _embed_ok
    asyncio.run(plugin.on_load())
    return plugin, mod, host


def _inject_text(result) -> str:
    """只取最后一条注入项（插件追加的那条），避免把原始 user item 混进来。"""
    items = result.get("modified_kwargs", {}).get("items") or []
    if not items:
        return ""
    return "\n".join(
        str(p.get("text", ""))
        for p in (items[-1].get("parts") or [])
        if isinstance(p, dict)
    )


def _proactive_items(plugin_id: str = PROACTIVE_ID) -> list[dict]:
    text = (
        f'<plugin_proactive_task id="proactive:{plugin_id}:1795933972776" plugin_id="{plugin_id}">\n'
        "插件请求你主动处理一轮聊天：《附件》已解析入库（共 204 段），现在可以检索了。\n"
        "触发原因：file_reader:file_ready\n"
        "请结合当前聊天关系、记忆和上下文，自行决定是否回复以及如何表达。\n"
        "</plugin_proactive_task>"
    )
    return [{
        "item_type": "UserMessageItem",
        "meta": {"item_id": "proactive-item", "logical_turn_id": None,
                 "timestamp": "2026-11-29T14:32:52"},
        "parts": [{"type": "text", "text": text}],
    }]


def _user_items(text: str) -> list[dict]:
    return [{
        "item_type": "UserMessageItem",
        "meta": {"item_id": "u1", "logical_turn_id": None, "timestamp": "2026-11-29T14:33:00"},
        "parts": [{"type": "text", "text": text}],
    }]


def _big_entry(name="附件", chunks=204, chunk_text="这是一份很长的文档正文内容，用来验证概览兜底是否被走到而不是全文直注。"):
    """造一个**超过** direct_inject 阈值的文件条目（204 段 × 约 35 字 ≈ 7100 字 > 6000）。"""
    entry = FileEntry(file_name=name, chunks=[chunk_text] * chunks, vectors=[])
    assert entry.total_chars() > 6000, "构造失败：必须超过直注阈值才会走到概览分支"
    return entry


# ── ① 概要 token 预算与空串语义 ──────────────────────────────


def test_summary_max_tokens_leaves_reasoning_headroom():
    """max_tokens 必须是字数的 2 倍且不低于 1200——500 会被思考吃光。"""
    plugin, _, _ = _new_plugin()
    try:
        calls: list[dict] = []

        async def _gen(**kwargs):
            calls.append(dict(kwargs))
            return {"success": True, "response": "本文是一份长文档。", "model": "fake"}

        plugin.ctx.llm.generate = _gen
        vs = plugin._get_vs("tok", "tok")
        entry = asyncio.run(vs.add_file("big.txt", "长文本文本。" * 1500))
        assert entry.total_chars() > int(plugin.config.reader.direct_inject_max_chars)
        asyncio.run(plugin._generate_file_summary(entry))

        expected = max(int(plugin.config.reader.summary_max_chars) * 2, 1200)
        assert calls and calls[0]["max_tokens"] == expected, calls
        assert expected >= 1200 and expected > int(plugin.config.reader.summary_max_chars)
    finally:
        asyncio.run(plugin.on_unload())


def test_empty_summary_is_failure_not_success(caplog):
    """success=True + 空正文 → 返回空串、打 warning、不写 entry.summary、进冷却。"""
    plugin, _, _ = _new_plugin()
    try:
        async def _gen(**kwargs):
            return {"success": True, "response": "   ", "model": "fake"}

        plugin.ctx.llm.generate = _gen
        vs = plugin._get_vs("empty", "empty")
        entry = asyncio.run(vs.add_file("big.txt", "长文本文本。" * 1500))
        with caplog.at_level(logging.WARNING):
            text = asyncio.run(plugin._generate_file_summary(entry))
        assert text == "", "空正文必须返回空串"
        assert any("概要返回空文本" in r.getMessage() for r in caplog.records), [
            r.getMessage() for r in caplog.records
        ]
        assert not any("已生成文件" in r.getMessage() for r in caplog.records), \
            "空结果不得打印「已生成」"

        # v2.0.0：summary_await_on_inject 已删，概要始终异步生成——等后台任务跑完再断言
        async def _run_ensure():
            await plugin._ensure_summary(vs, "empty")
            tasks = list(plugin._bg_tasks)
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

        asyncio.run(_run_ensure())
        assert entry.summary == "", "空概要不得写入 entry.summary"
        assert plugin._summary_failed_ts, "应记录失败冷却，避免每次注入都重试"
    finally:
        asyncio.run(plugin.on_unload())


def test_good_summary_still_written(caplog):
    plugin, _, _ = _new_plugin()
    try:
        async def _gen(**kwargs):
            return {"success": True, "response": "本文评测了多款产品，分为三部分。", "model": "fake"}

        plugin.ctx.llm.generate = _gen
        vs = plugin._get_vs("good", "good")
        entry = asyncio.run(vs.add_file("big.txt", "长文本文本。" * 1500))
        with caplog.at_level(logging.INFO):
            text = asyncio.run(plugin._generate_file_summary(entry))
        assert text.startswith("本文评测了多款产品")
        assert any("已生成文件" in r.getMessage() for r in caplog.records)
    finally:
        asyncio.run(plugin.on_unload())


# ── ② 唤醒轮概览兜底 ────────────────────────────────────────


def test_proactive_turn_injects_overview_without_embedding():
    """唤醒轮注入概览（文件名/段数/字数），且不拿元指令去检索。"""
    plugin, _, _ = _new_plugin()
    try:
        embed_calls: list[object] = []

        async def _counting_embed(texts):
            embed_calls.append(texts)
            return await _embed_ok(texts)

        vs = plugin._get_vs("p1", "p1")
        vs.files["附件"] = _big_entry()
        plugin._embed = _counting_embed

        res = asyncio.run(plugin.inject_file_context(
            session_id="p1", items=_proactive_items(), item_schema_version=1, task_name="replyer",
        ))
        text = _inject_text(res)
        assert "以下是本会话已就绪的文件" in text, text
        assert "《附件》" in text and "204 段" in text and "字" in text, text
        assert not embed_calls, f"唤醒轮不应触发检索 embedding: {embed_calls}"
    finally:
        asyncio.run(plugin.on_unload())


def test_proactive_overview_includes_summary_when_ready():
    plugin, _, _ = _new_plugin()
    try:
        vs = plugin._get_vs("p2", "p2")
        entry = _big_entry()
        entry.summary = "这是一份讲注意力机制的综述。"
        vs.files["附件"] = entry
        res = asyncio.run(plugin.inject_file_context(
            session_id="p2", items=_proactive_items(), item_schema_version=1, task_name="replyer",
        ))
        text = _inject_text(res)
        assert "概要：这是一份讲注意力机制的综述。" in text, text
    finally:
        asyncio.run(plugin.on_unload())


def test_proactive_overview_says_summary_pending():
    """概要没就绪时明确写出来，免得模型以为文件没内容。"""
    plugin, _, _ = _new_plugin()
    try:
        vs = plugin._get_vs("p3", "p3")
        vs.files["附件"] = _big_entry()
        res = asyncio.run(plugin.inject_file_context(
            session_id="p3", items=_proactive_items(), item_schema_version=1, task_name="replyer",
        ))
        text = _inject_text(res)
        assert "概要尚未生成" in text, text
        assert "search_file" in text, text
    finally:
        asyncio.run(plugin.on_unload())


def test_other_plugin_proactive_does_not_get_overview():
    """别的插件的主动任务（定时提醒等）不该触发文件概览。"""
    plugin, _, _ = _new_plugin()
    try:
        vs = plugin._get_vs("p4", "p4")
        vs.files["附件"] = _big_entry()
        res = asyncio.run(plugin.inject_file_context(
            session_id="p4", items=_proactive_items("other.plugin"),
            item_schema_version=1, task_name="replyer",
        ))
        assert "以下是本会话已就绪的文件" not in _inject_text(res), res
    finally:
        asyncio.run(plugin.on_unload())


def test_small_file_proactive_still_full_text():
    """小文件仍走全文直注，概览不能抢走全文（顺序不能反）。"""
    plugin, _, _ = _new_plugin()
    try:
        vs = plugin._get_vs("p5", "p5")
        vs.files["小笔记.txt"] = FileEntry(
            file_name="小笔记.txt", chunks=["苹果富含维生素C。"], vectors=[],
        )
        res = asyncio.run(plugin.inject_file_context(
            session_id="p5", items=_proactive_items(), item_schema_version=1, task_name="replyer",
        ))
        text = _inject_text(res)
        assert "以下是本会话已读过的文件内容" in text, text
        assert "以下是本会话已就绪的文件" not in text, text
    finally:
        asyncio.run(plugin.on_unload())


# ── ③ 公告文案 ──────────────────────────────────────────────


def _notice_text(result) -> str:
    items = result.get("modified_kwargs", {}).get("items") or []
    assert items, f"应注入一条公告: {result}"
    return str(items[-1]["parts"][0]["text"])


def test_notice_drops_empty_promise_and_opens_the_exit():
    plugin, _, _ = _new_plugin()
    try:
        async def _drive():
            vs = plugin._get_vs("n1", "n1")
            vs.files["附件"] = _big_entry()
            res = await plugin.announce_file_context(session_id="n1", items=[])
            text = _notice_text(res)
            assert "按你的问题检索后自动附上" in text, text
            assert "派 subagent 并把 search_file 授权给它" in text, text
            assert "规划阶段不需要再调用文件读取工具" not in text, text

        asyncio.run(_drive())
    finally:
        asyncio.run(plugin.on_unload())


def test_notice_keeps_full_text_wording_for_small_files():
    """直注分支的「全文会在生成回复时自动附上」是既有契约，不得改。"""
    plugin, _, _ = _new_plugin()
    try:
        async def _drive():
            vs = plugin._get_vs("n2", "n2")
            vs.files["小笔记.txt"] = FileEntry(
                file_name="小笔记.txt", chunks=["苹果富含维生素C。"], vectors=[],
            )
            res = await plugin.announce_file_context(session_id="n2", items=[])
            text = _notice_text(res)
            assert "全文会在生成回复时自动附上" in text, text

        asyncio.run(_drive())
    finally:
        asyncio.run(plugin.on_unload())


# ── ④ 描述与 persona 对齐 ───────────────────────────────────


def _search_file_description() -> str:
    src = (PLUGIN_DIR / "plugin.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "search_file":
            dec = node.decorator_list[0]
            for kw in dec.keywords:
                if kw.arg == "description":
                    v = kw.value
                    return v.value if isinstance(v, ast.Constant) else "".join(
                        n.value for n in v.values
                    )
    raise AssertionError("找不到 search_file 的 @Tool 描述")


def test_description_no_longer_invites_self_retry():
    """persona 明令「禁止自己连续调用检索工具超过两次」，描述不能反着说。"""
    desc = _search_file_description()
    assert "自己连续查几次" not in desc, desc
    assert "派发 subagent" in desc and "search_file 授权给它" in desc, desc
    # 既有契约仍逐字保留
    assert "未在文件中检索到相关内容" in desc
    assert "最多再试 2~3 次" in desc
    assert "小文件会直接返回全文" in desc


def test_config_version_tracks_manifest():
    """config_version 是插件自维护标记，仓库守卫（test_video_message::test_config_defaults_v191）
    要求它与 manifest 版本相等——PATCH 也必须同步，否则那条用例直接红。"""
    import json

    plugin, mod, _ = _new_plugin()
    try:
        cfg = mod.FileReaderConfig()
        manifest_version = json.loads(
            (PLUGIN_DIR / "_manifest.json").read_text(encoding="utf-8")
        )["version"]
        assert Version(cfg.plugin.config_version) == Version(manifest_version), (
            cfg.plugin.config_version, manifest_version,
        )
    finally:
        asyncio.run(plugin.on_unload())
