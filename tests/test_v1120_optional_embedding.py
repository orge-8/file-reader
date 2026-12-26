# -*- coding: utf-8 -*-
"""v1.12.0：向量模型不强制依赖（reader.embed_mode + 失败自动降级）。

背景：v1.11.5 之前入库硬依赖 llm.embed——`add_chunks()` 必调向量模型，失败就落重试包
等 1 小时，期间文件完全不可检索，哪怕 BM25 词法索引根本不需要向量模型。本文件守：

- off 模式：入库与检索全程不调 llm.embed，不写重试包；
- auto 模式入库失败：立刻以纯词法条目入库可用，同时保留重试包后台补向量；
- 补向量成功：按内容指纹替换为带向量条目，并继承概要/留存期/轮次；
- 补向量不能覆盖用户后来重发的同名新版文件（EntrySuperseded）；
- 补向量重试耗尽 / 预算不足 / 重试包丢失：纯词法版本保留，回执不得说「未入库」；
- D5 给模型的提示：关键词模式注入/工具返回带说明；/file_status 显示模式；
- D7 纯词法无命中 = 已检索无结果（不注入），概要兜底只留给两路全挂。
"""

import asyncio
import logging
from pathlib import Path

from fakehost import FakeHost, bind_context, build_context, get_default_config, load_plugin_module

PLUGIN_DIR = Path(__file__).resolve().parent.parent
PLUGIN_ID = "org.mai-mai.file-reader"

TEXT = (
    "量子计算利用量子比特的叠加与纠缠来加速某些计算任务。"
    "量子计算的错误纠正目前仍是工程难点，量子比特数量与相干时间是两条主线。"
)

BIG_BODY = "光合作用是植物利用光能把二氧化碳和水转化为有机物的过程。" * 260  # > 6000 字


async def _embed_ok(texts, **_kwargs):
    return [[1.0, float(len(t) % 7) + 1.0] for t in texts]


async def _embed_dead(texts, **_kwargs):
    """模拟宿主没有可用嵌入模型：插件侧收到空结果（_embed 的契约是失败返回 {}）。"""
    return {}


def _new_plugin(mod_name="file_reader_v1120_under_test", embed_mode="auto"):
    mod = load_plugin_module(PLUGIN_DIR, mod_name)
    plugin = mod.create_plugin()
    host = FakeHost(PLUGIN_ID)
    bind_context(
        plugin,
        build_context(PLUGIN_ID, rpc_call=host.rpc_call),
        get_default_config(mod.FileReaderConfig),
    )
    plugin.config.reader.embed_mode = embed_mode
    asyncio.run(plugin.on_load())
    return plugin, mod, host


def _msg_item(text: str) -> dict:
    return {
        "item_type": "UserMessageItem",
        "meta": {"item_id": "u", "logical_turn_id": None, "timestamp": "2026-12-25T20:00:00"},
        "parts": [{"type": "text", "text": text}],
    }


def _inject_text(result) -> str:
    items = result.get("modified_kwargs", {}).get("items") or []
    if not items:
        return ""
    return "\n".join(
        str(p.get("text", "")) for p in (items[-1].get("parts") or []) if isinstance(p, dict)
    )


# ── off 模式：全链路纯词法 ───────────────────────────────────


def test_off_mode_skips_embedding_and_lexical_retrieval_works():
    plugin, _, host = _new_plugin("fr_v1120_off", embed_mode="off")
    try:
        embed_calls: list[object] = []

        async def _forbidden(texts, **_kw):
            embed_calls.append(texts)
            raise AssertionError("embed_mode=off 时不应调用向量模型")

        plugin._embed = _forbidden
        asyncio.run(plugin._handle_file("s1", "c1", "", {"name": "笔记.txt", "bytes": TEXT.encode("utf-8")}))

        assert not embed_calls, f"off 模式调用了向量模型: {embed_calls}"
        assert not host.calls_of("llm.embed"), "宿主侧不应收到 llm.embed 调用"
        vs = plugin._store.get("s1", "c1")
        assert vs is not None, "文件应以纯词法条目入库"
        entry = vs.files["笔记.txt"]
        assert not entry.has_vectors, "off 模式条目不应带向量"
        assert entry.sha256, "条目应记录内容指纹（供补向量回填校验）"
        assert plugin._embed_retry_queue == [], "off 模式不应写重试队列"
        assert plugin._retry_disk_bytes == 0, "off 模式不应写重试包"

        hits, diag = asyncio.run(plugin._retrieve_hybrid(vs, "量子计算"))
        assert diag["mode"] == "lexical", diag
        assert diag["vector_enabled"] is False and diag["embed_mode"] == "off", diag
        assert hits and "量子计算" in hits[0]["text"], hits
        assert not embed_calls, "检索阶段同样不应调用向量模型"
    finally:
        asyncio.run(plugin.on_unload())


def test_off_mode_injection_adds_keyword_note_and_skips_summary_on_miss(caplog):
    plugin, _, _ = _new_plugin("fr_v1120_off_inject", embed_mode="off")
    try:
        vs = plugin._get_vs("s2", "s2")
        entry = asyncio.run(vs.add_file("生物.txt", BIG_BODY, use_embedding=False))
        entry.summary = "这是一篇关于光合作用的概要"
        assert entry.total_chars() > 6000, "构造失败：必须超过全文直注阈值才会走检索"

        # 命中：注入片段 + 给模型的关键词模式说明
        res = asyncio.run(
            plugin.inject_file_context(
                session_id="s2",
                items=[_msg_item("光合作用是什么过程")],
                item_schema_version=1,
                task_name="replyer",
            )
        )
        text = _inject_text(res)
        assert "以下是本会话已读过的文件内容" in text, text[:200]
        assert "光合作用" in text, text[:200]
        assert plugin._KEYWORD_MODE_NOTE in text, "关键词模式注入应带说明给模型"

        # 未命中（D7）：纯词法检索过但字面没对上 → 不注入，不能拿概要兜底
        with caplog.at_level(logging.INFO):
            res2 = asyncio.run(
                plugin.inject_file_context(
                    session_id="s2",
                    items=[_msg_item("zzzqqq完全无关的查询xyz")],
                    item_schema_version=1,
                    task_name="replyer",
                )
            )
        assert res2 == {"action": "continue"}, res2
        assert "光合作用的概要" not in _inject_text(res2)
        assert plugin._retrieval_diag[-1]["mode"] == "lexical", plugin._retrieval_diag[-1]
    finally:
        asyncio.run(plugin.on_unload())


def test_off_mode_status_reports_pure_lexical():
    plugin, _, _ = _new_plugin("fr_v1120_status", embed_mode="off")
    try:
        async def _forbidden(texts, **_kw):
            raise AssertionError("off 模式不应调用向量模型")

        plugin._embed = _forbidden
        asyncio.run(plugin._handle_file("st", "st", "", {"name": "状态.txt", "bytes": TEXT.encode("utf-8")}))
        ok, text, _code = asyncio.run(plugin.cmd_status())
        assert ok is not False
        assert "embed_mode=off" in text, text
        assert "纯词法(BM25" in text, text
        assert "纯词法文件: 1 个" in text, text
    finally:
        asyncio.run(plugin.on_unload())


# ── auto 模式：失败降级入库 + 后台补向量 ─────────────────────


def test_auto_degrade_commits_lexical_entry_and_backfill_upgrades():
    plugin, _, _ = _new_plugin("fr_v1120_auto_degrade", embed_mode="auto")
    try:
        plugin._embed = _embed_dead
        asyncio.run(
            plugin._handle_file("s1", "c1", "", {"name": "降级文档.txt", "bytes": TEXT.encode("utf-8")})
        )
        vs = plugin._store.get("s1", "c1")
        assert vs is not None
        entry = vs.files["降级文档.txt"]
        assert not entry.has_vectors, "首次 embed 失败应立即以纯词法条目入库"
        assert len(plugin._embed_retry_queue) == 1
        item = plugin._embed_retry_queue[0]
        assert item["degraded"] is True and item["sha256"] == entry.sha256 and entry.sha256
        assert plugin._retry_disk_bytes > 0, "应保留磁盘重试包用于后台补向量"

        # 立即可关键词检索（查询 embed 也失败时降级纯词法）
        hits, diag = asyncio.run(plugin._retrieve_hybrid(vs, "量子计算"))
        assert diag["mode"] == "lexical", diag
        assert hits and "量子计算" in hits[0]["text"]

        # 概要已经生成过，补向量替换时应继承
        entry.summary = "旧词法版本的概要"

        # 模拟嵌入模型恢复 → 后台补向量
        plugin._embed = _embed_ok
        vs._embed_fn = plugin._embed
        item["next_ts"] = 0
        asyncio.run(plugin._process_due_retries())

        new_entry = vs.files["降级文档.txt"]
        assert new_entry.has_vectors, "补向量成功后应升级为带向量条目"
        assert new_entry.sha256 == item["sha256"], "替换后指纹不变"
        assert new_entry.summary == "旧词法版本的概要", "补向量不应清空已生成的概要"
        assert plugin._embed_retry_queue == [], "成功后应释放队列"
        assert plugin._retry_disk_bytes == 0, "成功后应删除重试包并归还磁盘额度"
    finally:
        asyncio.run(plugin.on_unload())


def test_backfill_exhausted_keeps_lexical_version_and_receipt_says_so():
    plugin, _, host = _new_plugin("fr_v1120_exhaust", embed_mode="auto")
    try:
        plugin.config.reader.silent_errors = False
        plugin.config.reader.embed_max_retries = 1
        plugin._embed = _embed_dead
        asyncio.run(
            plugin._handle_file("s1", "c1", "st1", {"name": "耗尽.txt", "bytes": TEXT.encode("utf-8")})
        )
        vs = plugin._store.get("s1", "c1")
        assert not vs.files["耗尽.txt"].has_vectors
        item = plugin._embed_retry_queue[0]
        item["next_ts"] = 0
        host.calls.clear()

        asyncio.run(plugin._process_due_retries())

        assert "耗尽.txt" in vs.files, "补向量耗尽后纯词法版本必须保留"
        assert not vs.files["耗尽.txt"].has_vectors
        assert plugin._embed_retry_queue == []
        assert plugin._retry_disk_bytes == 0
        # 回执不能再谎称「仍未入库」
        assert any("保留关键词检索版本" in t for t in host.sent_texts), host.sent_texts
        assert not any("仍未入库" in t for t in host.sent_texts), host.sent_texts
    finally:
        asyncio.run(plugin.on_unload())


def test_backfill_does_not_overwrite_newer_same_name_file():
    plugin, _, _ = _new_plugin("fr_v1120_superseded", embed_mode="auto")
    try:
        old_bytes = "旧版文档内容：苹果富含维生素C，旧版关键词是苹果香蕉橘子。".encode("utf-8")
        new_bytes = "新版文档内容：量子计算利用量子比特叠加，新版关键词是量子比特纠缠。".encode("utf-8")

        plugin._embed = _embed_dead
        asyncio.run(plugin._handle_file("s", "c", "", {"name": "同名.txt", "bytes": old_bytes}))
        vs = plugin._store.get("s", "c")
        old_sha = vs.files["同名.txt"].sha256
        item = plugin._embed_retry_queue[0]
        assert item["degraded"] and item["sha256"] == old_sha

        # 嵌入恢复后用户又发了同名新版文件
        plugin._embed = _embed_ok
        vs._embed_fn = plugin._embed
        asyncio.run(plugin._handle_file("s", "c", "", {"name": "同名.txt", "bytes": new_bytes}))
        new_entry = vs.files["同名.txt"]
        assert new_entry.sha256 and new_entry.sha256 != old_sha
        assert "新版文档内容" in new_entry.full_text()

        # 旧内容的补向量这时才到期 → 必须放弃，不能覆盖新版
        item["next_ts"] = 0
        asyncio.run(plugin._process_due_retries())
        kept = vs.files["同名.txt"]
        assert kept.sha256 == new_entry.sha256, "旧重试包不能覆盖新版文件"
        assert "新版文档内容" in kept.full_text()
        assert plugin._embed_retry_queue == [], "被替代的补向量任务应直接放弃"
        assert plugin._retry_disk_bytes == 0
    finally:
        asyncio.run(plugin.on_unload())


# ── 关键词模式对模型可见 & 自动降级下的无命中语义 ─────────────


def test_auto_query_embed_failure_lexical_miss_does_not_inject_summary():
    plugin, _, _ = _new_plugin("fr_v1120_auto_miss", embed_mode="auto")
    try:
        vs = plugin._get_vs("s4", "s4")
        entry = asyncio.run(vs.add_file("生物.txt", BIG_BODY, use_embedding=False))
        entry.summary = "这是不该被注入的概要ZZZ"
        plugin._embed = _embed_dead  # 查询 embedding 也取不到向量

        res = asyncio.run(
            plugin.inject_file_context(
                session_id="s4",
                items=[_msg_item("zzzqqq完全无关的查询xyz")],
                item_schema_version=1,
                task_name="replyer",
            )
        )
        assert res == {"action": "continue"}, f"词法检索无命中不应拿概要兜底: {res}"
        assert "不该被注入的概要ZZZ" not in _inject_text(res)
        assert plugin._retrieval_diag[-1]["mode"] == "lexical", plugin._retrieval_diag[-1]
    finally:
        asyncio.run(plugin.on_unload())


def test_search_file_tool_adds_keyword_note_in_off_mode():
    plugin, _, _ = _new_plugin("fr_v1120_tool", embed_mode="off")
    try:
        async def _forbidden(texts, **_kw):
            raise AssertionError("off 模式不应调用向量模型")

        plugin._embed = _forbidden
        asyncio.run(plugin._handle_file("st", "ct", "", {"name": "资料.txt", "bytes": BIG_BODY.encode("utf-8")}))
        out = asyncio.run(plugin.search_file(query="光合作用的过程", session_id="st"))
        content = out.get("content", "")
        assert "检索到以下相关片段" in content, content[:200]
        assert plugin._KEYWORD_MODE_NOTE in content, "工具返回也应带关键词模式说明"
    finally:
        asyncio.run(plugin.on_unload())
