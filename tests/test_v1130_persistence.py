# -*- coding: utf-8 -*-
"""v1.13.0：会话文件库持久化——重启后文件仍可读（方案 A：chunks + 向量 + 元数据全落盘）。

用户裁决（grill 4 问全选推荐项）：
- A 全量持久化（含向量）：重启后立刻向量+词法检索，零重解析、零重新 embedding；
- 落盘范围全量、启动装载按保留期过滤 + data_budget_mb 内从最近使用开始装；
- 磁盘上限 persist_disk_budget_mb 默认 256MB，超限按最久未使用淘汰整个会话（同时移出内存）；
- 向量维度与当前嵌入模型不一致：丢弃旧向量 + 后台按新模型重算；
- 启动同步加载。
"""

import asyncio
import hashlib
import time
from pathlib import Path

import fr_persist
from fakehost import FakeHost, FakePaths, bind_context, build_context, get_default_config, load_plugin_module
from vector_store import FileEntry

PLUGIN_DIR = Path(__file__).resolve().parent.parent
PLUGIN_ID = "org.mai-mai.file-reader"

TEXT = "量子计算利用量子比特的叠加与纠缠来加速某些计算任务，量子纠错目前仍是工程难点。"


async def _embed_dim8(texts, **_kw):
    return [[1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0] for _ in texts]


async def _embed_dim16(texts, **_kw):
    return [[1.0] + [0.0] * 15 for _ in texts]


def _counting(embed_fn):
    calls: list[object] = []

    async def _fn(texts, **kw):
        calls.append(list(texts))
        return await embed_fn(texts, **kw)

    return _fn, calls


def _new_plugin(root: Path, embed_fn, mod_name: str, overrides: dict | None = None):
    mod = load_plugin_module(PLUGIN_DIR, mod_name)
    plugin = mod.create_plugin()
    host = FakeHost(PLUGIN_ID)
    paths = FakePaths(root=Path(root))
    bind_context(
        plugin,
        build_context(PLUGIN_ID, rpc_call=host.rpc_call, paths=paths),
        get_default_config(mod.FileReaderConfig),
    )
    for key, value in (overrides or {}).items():
        setattr(plugin.config.reader, key, value)
    if embed_fn is not None:
        plugin._embed = embed_fn
    asyncio.run(plugin.on_load())
    return plugin, mod, host


def _rows(vectors):
    return [list(map(float, row)) for row in vectors]


# ── 编解码单元 ──────────────────────────────────────────────


def test_fr_persist_roundtrip_entry_and_validation():
    entry = FileEntry(
        file_name="手册.pdf",
        chunks=["第一段内容", "第二段内容"],
        vectors=[[0.5, -0.5], [0.25, 0.75]],
        source_chars=12,
        chunk_overlap=2,
        upload_time=1000.0,
        last_used=2000.0,
        rounds=7,
        summary="手工概要",
        is_video=True,
        sha256="abc123",
    )
    payload = fr_persist.loads_session(fr_persist.dumps_session("s", "c", [entry]))
    assert payload["session_id"] == "s" and payload["conversation_id"] == "c"
    restored = fr_persist.deserialize_entry("手册.pdf", payload["files"]["手册.pdf"])
    assert restored.chunks == entry.chunks
    assert restored.has_vectors and len(restored.vectors) == 2
    rows = _rows(restored.vectors)
    assert abs(rows[0][0] - 0.5) < 1e-6 and abs(rows[1][1] - 0.75) < 1e-6
    assert restored.summary == "手工概要" and restored.rounds == 7 and restored.sha256 == "abc123"
    assert restored.is_video is True and restored.is_audio is False
    assert restored.source_chars == 12 and restored.chunk_overlap == 2
    assert restored.upload_time == 1000.0 and restored.last_used == 2000.0

    # 结构/长度不合法必须拒绝，不能静默恢复半截数据
    for bad in (
        {"chunks": ["a"], "dim": 2, "vectors": "AAAA"},  # 字节数与 1 块 × 2 维不符
        {"chunks": []},
        {"chunks": ["a"], "dim": 2, "vectors": ""},  # 声明维度却没有任何向量字节
    ):
        try:
            fr_persist.deserialize_entry("x", bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"应拒绝非法条目: {bad}")
    for raw in (b"not json", b'{"version": 99, "session_id": "s", "conversation_id": "c", "files": {}}'):
        try:
            fr_persist.loads_session(raw)
        except ValueError:
            pass
        else:
            raise AssertionError(f"应拒绝非法会话文件: {raw!r}")


# ── 重启恢复（方案 A） ──────────────────────────────────────


def test_restart_restores_files_chunks_vectors_summary_and_resend_cache(tmp_path):
    root = Path(tmp_path)
    p1, _, _ = _new_plugin(root, _embed_dim8, "fr_v1130_restart_a")
    try:
        asyncio.run(p1._handle_file("s1", "c1", "", {"name": "持久.txt", "bytes": TEXT.encode("utf-8")}))
        vs = p1._store.get("s1", "c1")
        entry = vs.files["持久.txt"]
        entry.summary = "手工生成的概要"
        assert p1._persist_session("s1", "c1") is True, "同步落盘应成功"
        chunks_before = list(entry.chunks)
        vectors_before = _rows(entry.vectors)
        sha_before = entry.sha256
        assert sha_before and p1._persist_path("s1", "c1").exists()
    finally:
        asyncio.run(p1.on_unload())

    # 模拟重启：同一 data_dir、全新插件实例
    counter, calls = _counting(_embed_dim8)
    p2, _, _ = _new_plugin(root, counter, "fr_v1130_restart_b")
    try:
        vs2 = p2._store.get("s1", "c1")
        assert vs2 is not None and "持久.txt" in vs2.files, "重启后应恢复会话文件"
        e2 = vs2.files["持久.txt"]
        assert e2.chunks == chunks_before
        assert e2.summary == "手工生成的概要"
        assert e2.sha256 == sha_before
        assert e2.has_vectors and len(e2.vectors) == len(vectors_before)
        rows2 = _rows(e2.vectors)
        for r1, r2 in zip(vectors_before, rows2):
            for a, b in zip(r1, r2):
                assert abs(a - b) < 1e-6
        assert ("s1", "c1", sha_before) in p2._hash_index, "重发缓存应随恢复重建"
        assert not calls, "恢复本身不应调用向量模型"

        # 恢复后立刻能向量检索（混合模式，不需重新 embedding 入库）
        hits, diag = asyncio.run(p2._retrieve_hybrid(vs2, "量子计算"))
        assert diag["vector_candidates"] >= 1, f"恢复的向量应参与检索: {diag}"
        assert diag["mode"] in ("hybrid", "vector"), diag
        assert hits and "量子计算" in hits[0]["text"]

        # 同会话重发同一文件命中重建的重发缓存：零解析、零 embedding
        calls.clear()
        asyncio.run(p2._handle_file("s1", "c1", "", {"name": "持久.txt", "bytes": TEXT.encode("utf-8")}))
        assert not calls, "重发同一文件应命中重发缓存，不重复 embedding"
        assert list(vs2.files.keys()) == ["持久.txt"]

        ok, status_text, _ = asyncio.run(p2.cmd_status())
        assert ok is not False and "持久化落盘" in status_text, status_text
    finally:
        asyncio.run(p2.on_unload())


def test_restart_drops_expired_entries_and_rewrites_disk(tmp_path):
    root = Path(tmp_path)
    p1, _, _ = _new_plugin(root, _embed_dim8, "fr_v1130_exp_a")
    try:
        asyncio.run(p1._handle_file("s", "c", "", {"name": "过期.txt", "bytes": b"expired content old data"}))
        vs = p1._store.get("s", "c")
        vs.files["过期.txt"].last_used = time.time() - 1500 * 60  # 超过默认 1440 分钟空闲
        asyncio.run(p1._handle_file("s", "c", "", {"name": "保留.txt", "bytes": b"keep this file content"}))
        assert p1._persist_session("s", "c") is True
    finally:
        asyncio.run(p1.on_unload())

    p2, _, _ = _new_plugin(root, _embed_dim8, "fr_v1130_exp_b")
    try:
        vs2 = p2._store.get("s", "c")
        assert vs2 is not None
        assert "过期.txt" not in vs2.files, "过期条目不应被装回"
        assert "保留.txt" in vs2.files
        payload = fr_persist.loads_session(p2._persist_path("s", "c").read_bytes())
        assert list(payload["files"].keys()) == ["保留.txt"], "磁盘也应重写掉过期条目"
    finally:
        asyncio.run(p2.on_unload())


def test_restart_loads_within_memory_budget_newest_first(tmp_path):
    root = Path(tmp_path)
    pdir = root / "data" / "file_reader" / "persist"
    pdir.mkdir(parents=True, exist_ok=True)
    now = time.time()

    def big_entry(name, last_used, marker):
        text = (marker * 600_000)[:600_000]  # 约 600KB 堆占用
        return FileEntry(
            file_name=name,
            chunks=[text],
            vectors=[[1.0, 0.0, 0.0, 0.0]],
            upload_time=last_used,
            last_used=last_used,
            source_chars=len(text),
            sha256=f"sha-{marker}",
        )

    for sid, entry in (
        ("old", big_entry("旧会话.txt", now - 3600, "A")),
        ("new", big_entry("新会话.txt", now - 60, "B")),
    ):
        data = fr_persist.dumps_session(sid, sid, [entry])
        fname = hashlib.sha1(f"{sid}\x1f{sid}".encode("utf-8")).hexdigest() + ".json"
        (pdir / fname).write_bytes(data)

    plugin, _, _ = _new_plugin(root, _embed_dim8, "fr_v1130_budget", overrides={"data_budget_mb": 1})
    try:
        vs_new = plugin._store.get("new", "new")
        assert vs_new is not None and "新会话.txt" in vs_new.files, "最近使用的新会话应优先装入"
        assert plugin._store.get("old", "old") is None, "超出内存预算的旧会话应留盘不装"
        assert ("old", "old") in plugin._persist_meta, "留盘不装的会话仍应在落盘索引里"
        assert plugin._persist_path("old", "old").exists(), "落盘文件不能被删，留待后续恢复"
    finally:
        asyncio.run(plugin.on_unload())


# ── 磁盘上限 LRU 淘汰 ───────────────────────────────────────


def test_disk_budget_evicts_lru_session_from_disk_and_memory(tmp_path):
    root = Path(tmp_path)
    plugin, _, _ = _new_plugin(
        root, _embed_dim8, "fr_v1130_disk", overrides={"persist_disk_budget_mb": 1}
    )
    try:
        now = time.time()

        def seed(sid, marker, last_used):
            vs = plugin._get_vs(sid, sid)
            entry = FileEntry(
                file_name=f"{marker}.txt",
                chunks=[marker * 600_000],
                vectors=[[1.0, 0.0, 0.0, 0.0]],
                upload_time=last_used,
                last_used=last_used,
                source_chars=600_000,
                sha256=f"sha-{marker}",
            )
            vs.files[entry.file_name] = entry

        seed("a", "a", now - 3600)  # 最久未使用
        seed("b", "b", now - 60)
        assert plugin._persist_session("a", "a") is True
        assert plugin._persist_path("a", "a").exists()
        assert plugin._persist_session("b", "b") is True, "淘汰旧会话后新会话应能落盘"
        assert not plugin._persist_path("a", "a").exists(), "超限应淘汰最久未使用会话的落盘数据"
        assert plugin._store.get("a", "a") is None and ("a", "a") not in plugin._persist_meta
        assert plugin._persist_path("b", "b").exists() and plugin._store.get("b", "b") is not None
    finally:
        asyncio.run(plugin.on_unload())


# ── 模型变更：丢旧向量 + 后台重算 ───────────────────────────


def test_dimension_change_drops_old_vectors_and_rebuilds_with_new_model(tmp_path):
    root = Path(tmp_path)
    p1, _, _ = _new_plugin(root, _embed_dim8, "fr_v1130_dim_a")
    try:
        asyncio.run(p1._handle_file("s", "c", "", {"name": "换模型.txt", "bytes": TEXT.encode("utf-8")}))
        e1 = p1._store.get("s", "c").files["换模型.txt"]
        assert e1.has_vectors and len(_rows(e1.vectors)[0]) == 8
    finally:
        asyncio.run(p1.on_unload())

    p2, _, _ = _new_plugin(root, _embed_dim16, "fr_v1130_dim_b")
    try:
        vs2 = p2._store.get("s", "c")
        e2 = vs2.files["换模型.txt"]
        assert e2.has_vectors and len(_rows(e2.vectors)[0]) == 8, "恢复的旧向量是 8 维"

        async def _trigger_and_wait():
            hits, diag = await p2._retrieve_hybrid(vs2, "量子计算")
            for _ in range(5):
                tasks = list(p2._bg_tasks)
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                if p2._embed_retry_queue:
                    break
                await asyncio.sleep(0)
            return hits, diag

        hits, diag = asyncio.run(_trigger_and_wait())
        assert diag["mode"] == "lexical", f"维度不一致应退回纯词法: {diag}"
        assert hits, "纯词法仍应能检索到"
        assert not e2.has_vectors, "旧向量应被丢弃"
        assert p2._embed_retry_queue, "应把文件排入向量重算队列"
        item = p2._embed_retry_queue[0]
        assert item["degraded"] is True and item["name"] == "换模型.txt"

        item["next_ts"] = 0
        asyncio.run(p2._process_due_retries())
        e3 = vs2.files["换模型.txt"]
        assert e3.has_vectors, "重算后应带新模型向量"
        assert len(_rows(e3.vectors)[0]) == 16, "新向量应为当前模型的 16 维"
        assert p2._embed_retry_queue == []
    finally:
        asyncio.run(p2.on_unload())


# ── 清理联动 ────────────────────────────────────────────────


def test_clear_file_and_cleanup_remove_or_rewrite_persisted_data(tmp_path):
    root = Path(tmp_path)
    plugin, _, _ = _new_plugin(root, _embed_dim8, "fr_v1130_clear")
    try:
        asyncio.run(plugin._handle_file("s1", "c1", "", {"name": "A.txt", "bytes": b"alpha content for clear test"}))
        assert plugin._persist_path("s1", "c1").exists()
        asyncio.run(plugin.cmd_clear_file(session_id="s1", stream_id=""))
        assert not plugin._persist_path("s1", "c1").exists(), "清文件应同步删掉落盘数据"
        assert ("s1", "c1") not in plugin._persist_meta

        asyncio.run(plugin._handle_file("s2", "c2", "", {"name": "B.txt", "bytes": b"beta content for expiry test"}))
        path2 = plugin._persist_path("s2", "c2")
        assert path2.exists()
        plugin._store.get("s2", "c2").files["B.txt"].last_used = time.time() - 2000 * 60
        removed = plugin._cleanup_once()
        assert removed == 1
        assert not path2.exists(), "过期清理后空会话的落盘文件应删除"
        assert ("s2", "c2") not in plugin._persist_meta
    finally:
        asyncio.run(plugin.on_unload())
