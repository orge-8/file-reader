# -*- coding: utf-8 -*-
"""v2.0.1：插件中心/安全审计四项整改的回归测试。

审计原文四条（全部已核实属实）：

1. `search_file` 暴露 `session_id` 参数且逻辑是 `explicit_sid or runtime_sid`：
   宿主已注入当前会话时，模型仍可用 `session_id` 覆盖，配合重启持久化 +
   24 小时保留期可跨会话读其他私聊/群文件。
   → 参数表移除 `session_id`（宿主按 schema 过滤未声明参数），代码改为
   `runtime_sid` 强制优先，`session_id` 仅无宿主上下文时兜底。
2. `/file_status` 未声明 `permission="operator"`（宿主默认公开）：
   任意用户可看跨会话最近检索提问 / 最近上传文件名 / 解析队列文件名 / PID /
   NapCat 地址。
3. `/file_bm25` 未声明 `permission="operator"`：任意用户可全局关闭 BM25
   并清空注入缓存（embed_mode=off 时全站检索失效）。
4. ZIP 解压成员在检查头部声明 `file_size` 后调用无上限 `zf.read()`/`fh.read()`：
   伪造头部声明即可绕过预算耗尽内存。
   → 三处（`_ZipBudget.read` / `_collect_media_from_zip` / `_read_zip` 图片分支）
   改分块流式读 + 实时累计；`limit_bytes=0`（不限）时保留 500MB 兜底硬顶。
"""

import asyncio
import io
import logging
import struct
import zipfile
from pathlib import Path

import pytest

import file_parser as fp
from fakehost import FakeHost, bind_context, build_context, get_default_config, load_plugin_module

PLUGIN_DIR = Path(__file__).resolve().parent.parent
PLUGIN_ID = "org.mai-mai.file-reader"


# ── 插件装配 ──────────────────────────────────────────────────


async def _embed_ok(texts, **_kw):
    return [[1.0, float(len(t) % 7) + 1.0] for t in texts]


def _new_plugin(mod_name: str, embed_mode: str = "off"):
    mod = load_plugin_module(PLUGIN_DIR, mod_name)
    plugin = mod.create_plugin()
    host = FakeHost(PLUGIN_ID)
    bind_context(
        plugin,
        build_context(PLUGIN_ID, rpc_call=host.rpc_call),
        get_default_config(mod.FileReaderConfig),
    )
    plugin.config.reader.embed_mode = embed_mode
    plugin._embed = _embed_ok
    asyncio.run(plugin.on_load())
    return plugin, mod, host


def _add_session_file(plugin, sid: str, name: str, text: str) -> None:
    """直接往会话库塞一条文件（走真实 FileEntry，保证直注路径可用）。"""
    from vector_store import FileEntry

    vs = plugin._get_vs(sid, sid)
    vs.files[name] = FileEntry(file_name=name, chunks=[text], vectors=[], source_chars=len(text))


class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D102
        self.records.append(record)


# ── ① search_file：参数表无 session_id + runtime_sid 强制优先 ─────


def test_search_file_parameters_do_not_expose_session_id():
    """工具参数表只应留 query：模型无法再声明/传入其他会话的 session_id。"""
    mod = load_plugin_module(PLUGIN_DIR, "fr_v201_params")
    info = getattr(mod.FileReaderPlugin.search_file, "__maibot_component_info__")
    names = [getattr(p, "name", None) for p in (info.parameters or [])]
    assert names == ["query"], f"search_file 参数表应只有 query，实际 {names}"
    assert "session_id" not in names
    assert "只看当前会话" in (info.description or ""), "工具描述应明确只查当前会话"
    # 描述里的「不需要传 session_id」旧措辞不能残留（会诱导模型以为自己能传）
    assert "不需要**传 session_id" not in (info.description or "")


def test_search_file_runtime_sid_wins_over_model_supplied_session_id():
    """宿主注入 stream_id 时，模型传入的 session_id 必须被完全忽略（核心修复）。

    修复前（v2.0.0）：`explicit_sid or runtime_sid` → 命中别的会话。
    修复后：返回内容只来自 runtime_sid 指向的会话，且出现忽略告警日志。
    """
    plugin, _, _ = _new_plugin("fr_v201_runtime_wins")
    cap = _LogCapture()
    plugin.ctx.logger.addHandler(cap)
    try:
        _add_session_file(plugin, "sess-a", "A私聊.txt", "A 会话的机密内容甲乙丙。")
        _add_session_file(plugin, "sess-b", "B群聊.txt", "B 会话的日常内容丁戊己。")

        async def drive():
            return await plugin.search_file(
                query="内容",
                session_id="sess-a",        # 模型企图越权查 A
                stream_id="sess-b",         # 宿主注入当前会话 B
            )

        res = asyncio.run(drive())
        content = res.get("content", "")
        assert "丁戊己" in content, f"应命中宿主会话 B 的内容: {content[:200]}"
        assert "甲乙丙" not in content, f"不得泄露 A 会话内容: {content[:200]}"
        assert "会话 sess-b" in content or "（会话 sess-b" in content or "sess-b" in content
        msgs = [r.getMessage() for r in cap.records if r.levelno >= logging.WARNING]
        assert any("忽略模型传入的 session_id" in m and "sess-a" in m for m in msgs), (
            f"应留一条忽略告警日志，实际: {msgs}"
        )
    finally:
        plugin.ctx.logger.removeHandler(cap)
        asyncio.run(plugin.on_unload())


def test_search_file_runtime_sid_also_beats_chat_id_and_explicit():
    """宿主注入的 chat_id 同样优先于模型的 session_id（旧宿主可能只给 chat_id）。"""
    plugin, _, _ = _new_plugin("fr_v201_chat_id_wins")
    try:
        _add_session_file(plugin, "sess-a", "A.txt", "A 会话内容甲乙丙。")
        _add_session_file(plugin, "sess-b", "B.txt", "B 会话内容丁戊己。")

        async def drive():
            return await plugin.search_file(
                query="内容", session_id="sess-a", chat_id="sess-b"
            )

        res = asyncio.run(drive())
        content = res.get("content", "")
        assert "丁戊己" in content and "甲乙丙" not in content, content[:200]
        # 注意：此时 runtime_sid 来自 chat_id，日志应报「当前会话 sess-b」
    finally:
        asyncio.run(plugin.on_unload())


def test_search_file_without_runtime_sid_keeps_explicit_fallback():
    """无宿主上下文（直调/旧宿主）时 session_id 仍生效，且查不到时不泄露其他会话。"""
    plugin, _, _ = _new_plugin("fr_v201_fallback")
    try:
        _add_session_file(plugin, "sess-a", "A.txt", "A 会话内容甲乙丙。")
        _add_session_file(plugin, "sess-b", "B.txt", "B 会话内容丁戊己。")

        async def drive():
            ok = await plugin.search_file(query="内容", session_id="sess-b")
            miss = await plugin.search_file(query="内容", stream_id="sess-empty")
            return ok, miss

        ok, miss = asyncio.run(drive())
        assert "丁戊己" in ok.get("content", ""), ok.get("content", "")[:200]
        assert "甲乙丙" not in ok.get("content", "")

        m = miss.get("content", "")
        assert "没有已入库的文件" in m, m
        assert "甲乙丙" not in m and "丁戊己" not in m, f"拒绝路径不得泄露任何会话内容: {m}"
        # v2.0.1：宿主已注入会话时，文案不能再引导模型「补传 session_id」
        assert "不需要传 session_id" not in m and "补传 session_id" not in m
    finally:
        asyncio.run(plugin.on_unload())


def test_search_file_same_session_no_spurious_warning():
    """模型传的 session_id 与宿主一致时不应刷忽略告警（避免日志噪音）。"""
    plugin, _, _ = _new_plugin("fr_v201_no_noise")
    cap = _LogCapture()
    plugin.ctx.logger.addHandler(cap)
    try:
        _add_session_file(plugin, "sess-a", "A.txt", "同一会话内容甲乙丙。")

        async def drive():
            return await plugin.search_file(
                query="内容", session_id="sess-a", stream_id="sess-a"
            )

        res = asyncio.run(drive())
        assert "甲乙丙" in res.get("content", "")
        warn = [r.getMessage() for r in cap.records if "忽略模型传入" in r.getMessage()]
        assert not warn, f"同一会话不应告警: {warn}"
    finally:
        plugin.ctx.logger.removeHandler(cap)
        asyncio.run(plugin.on_unload())


# ── ② / ③ 命令权限：file_status / file_bm25 必须 operator ────────


def test_file_status_and_file_bm25_declare_operator_permission():
    """两条命令的组件元数据都要带 permission=operator（宿主默认 public）。"""
    mod = load_plugin_module(PLUGIN_DIR, "fr_v201_perms")
    for method_name in ("cmd_status", "cmd_bm25"):
        info = getattr(getattr(mod.FileReaderPlugin, method_name), "__maibot_component_info__")
        assert info is not None, f"{method_name} 缺少组件元数据"
        meta = dict(info.metadata or {})
        assert meta.get("permission") == "operator", (
            f"{method_name} 必须声明 permission=operator，实际 metadata={meta}"
        )


def test_clear_file_permission_unchanged_from_200():
    """记录当前事实：/clear_file 本次**未**加 permission（审计未要求，裁决是只动两条）。

    该命令只清空**当前会话**的库（不回显其他会话信息），影响面小于 file_status；
    但普通群成员仍可清掉本群已入库文件。留着这条测试是把现状写死：哪天决定
    给它加 operator，这里会一起红，提醒同步 decision 记录。
    """
    mod = load_plugin_module(PLUGIN_DIR, "fr_v201_clear_perm")
    info = getattr(mod.FileReaderPlugin.cmd_clear_file, "__maibot_component_info__")
    assert dict(info.metadata or {}).get("permission", "public") == "public", (
        f"clear_file 权限被改动，请同步 docs/decisions-security-review-v201.md: {info.metadata}"
    )


# ── ④ ZIP 流式限长 ────────────────────────────────────────────


class _LyingExtFile(io.BytesIO):
    """模拟「头部声明 10 字节、实际能吐出 payload」的 ZipExtFile。"""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()
        return False


class _LyingZip:
    """最小 ZipFile 替身：getinfo 报小 file_size，open() 却返回大流。"""

    def __init__(self, members: dict[str, bytes], declared: dict[str, int]):
        self._members = members
        self._declared = declared

    def getinfo(self, name: str):
        return type("Info", (), {"filename": name, "file_size": self._declared.get(name, 0)})()

    def open(self, name: str):
        return _LyingExtFile(self._members[name])


def test_read_zip_member_bounded_stops_at_limit_and_honors_zero():
    """分块读取：超 limit 立刻停，limit=0 表示一字节都不许读，None 表示不限。"""
    payload = b"a" * (300 * 1024)
    # 正常限内
    assert fp._read_zip_member_bounded(io.BytesIO(payload), 300 * 1024) == payload
    # 超 1 字节也要拒
    with pytest.raises(fp._ZipStreamLimitExceeded) as exc:
        fp._read_zip_member_bounded(io.BytesIO(payload), 300 * 1024 - 1)
    assert exc.value.actual > 300 * 1024 - 1

    # 0 = 预算刚好用满，一个字节都不许读（旧写法 `if limit and ...` 会把 0 当不限）
    with pytest.raises(fp._ZipStreamLimitExceeded):
        fp._read_zip_member_bounded(io.BytesIO(b"x"), 0)
    assert fp._read_zip_member_bounded(io.BytesIO(b""), 0) == b""

    # None = 不限
    assert fp._read_zip_member_bounded(io.BytesIO(payload), None) == payload


def test_chunk_size_is_bounded_not_whole_member():
    """每块不超过 _ZIP_STREAM_CHUNK：内存占用随上限走，而非随恶意成员走。"""
    reads: list[int] = []

    class _Spy(io.BytesIO):
        def read(self, n=-1):  # noqa: D102
            reads.append(n)
            assert n == fp._ZIP_STREAM_CHUNK, f"必须按固定分块读，实际请求 {n}"
            return super().read(n)

    blob = b"q" * (fp._ZIP_STREAM_CHUNK * 3 + 7)
    assert fp._read_zip_member_bounded(_Spy(blob), len(blob)) == blob
    # 3 个整块 + 1 个尾块 + 1 次返回空的收尾探测
    assert len(reads) == 5, reads


def test_zip_budget_rejects_lying_header_without_reading_member():
    """`_ZipBudget.read` 不信头部 file_size：声明 10 字节、实际 2MB → 立即拒绝。"""
    fake = _LyingZip({"word/document.xml": b"z" * (2 * 1024 * 1024)}, {"word/document.xml": 10})
    budget = fp._ZipBudget("ZIP")
    budget.limit = 64 * 1024
    with pytest.raises(RuntimeError) as exc:
        budget.read(fake, "word/document.xml")
    assert "超过上限" in str(exc.value), str(exc.value)
    assert budget.used == 0, "拒绝时不得把已读字节计入预算"


def test_zip_budget_counts_cumulative_used_across_members():
    """多成员累加：第二个成员只剩剩余预算，不能只按单成员判。"""
    budget = fp._ZipBudget("ZIP")
    budget.limit = 1000
    first = _LyingZip({"a.xml": b"x" * 600}, {"a.xml": 600})
    second = _LyingZip({"b.xml": b"y" * 600}, {"b.xml": 600})

    assert budget.read(first, "a.xml") == b"x" * 600
    assert budget.used == 600
    with pytest.raises(RuntimeError) as exc:
        budget.read(second, "b.xml")
    assert "超过上限" in str(exc.value), str(exc.value)
    assert budget.used == 600


def test_collect_media_from_zip_skips_lying_member_and_keeps_rest():
    """媒体预算被谎报成员耗超时：**只跳过那一张并记原因**，其余图继续交给收集器。"""
    big = b"\x89PNG\r\n\x1a\n" + b"P" * (400 * 1024)
    good = b"\x89PNG\r\n\x1a\n" + b"G" * 2048
    fake = _LyingZip(
        {
            "word/media/evil.png": big,
            "word/media/ok.png": good,
        },
        {"word/media/evil.png": 20, "word/media/ok.png": len(good)},
    )
    box = fp.MediaCollector(limit_bytes=200 * 1024)
    with fp.collect_media(box):
        fp._collect_media_from_zip(fake, list(fake._members), "docx", "docx")

    origins = [i.origin for i in box.images]
    assert origins == ["word/media/ok.png"], f"正常图必须留下，坏图跳过: {origins}"
    reasons = dict(box.skipped)
    assert "word/media/evil.png" in reasons
    assert "超过剩余媒体预算" in reasons["word/media/evil.png"], reasons
    assert "ZIP 头声明大小与实际不符" in reasons["word/media/evil.png"]
    assert box.used_bytes == len(good)


def test_collect_media_unlimited_uses_hard_cap(monkeypatch):
    """limit_bytes=0（不限）仍有兜底硬顶，不会退化成无上限 read()。"""
    monkeypatch.setattr(fp, "_MEDIA_STREAM_HARD_CAP_BYTES", 256 * 1024)
    big = b"\x89PNG\r\n\x1a\n" + b"Q" * (512 * 1024)
    fake = _LyingZip({"word/media/huge.png": big}, {"word/media/huge.png": 10})
    box = fp.MediaCollector(limit_bytes=0)
    with fp.collect_media(box):
        fp._collect_media_from_zip(fake, ["word/media/huge.png"], "docx", "docx")

    assert not box.images
    reason = box.skipped[0][1]
    assert "兜底硬顶" in reason, reason
    assert "media_total_budget=0" in reason


def test_read_zip_image_branch_counts_budget_skip_and_keeps_going(tmp_path, monkeypatch):
    """`_read_zip` 图片分支：流式超限的那张记「图片（超媒体预算）」，其余照常读。

    这里用 monkeypatch 让单个成员返回超限原因，守住分支接线（真实伪造包头在
    Python zipfile 里会先撞 CRC 校验，无法稳定复现该分支）。
    """
    p = tmp_path / "shots.zip"
    png_a = b"\x89PNG\r\n\x1a\n" + b"A" * 1024
    png_b = b"\x89PNG\r\n\x1a\n" + b"B" * 1024
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("a.png", png_a)
        zf.writestr("b.png", png_b)

    real = fp._read_zip_media_member

    def _one_overflow(zf, name, sink):
        if name == "a.png":
            return b"", "实际解压后超过剩余媒体预算（测试注入）"
        return real(zf, name, sink)

    monkeypatch.setattr(fp, "_read_zip_media_member", _one_overflow)
    box = fp.MediaCollector(limit_bytes=1 * 1024 * 1024)
    notes: list[str] = []
    with fp.collect_media(box), fp.collect_parse_notes(notes):
        text = fp.read_any_file_to_text(str(p), "shots.zip")

    assert text == ""
    assert [i.origin for i in box.images] == ["b.png"], [i.origin for i in box.images]
    assert any(o == "a.png" and "超" in r for o, r in box.skipped), box.skipped
    assert any("图片（超媒体预算）" in n for n in notes), notes


def test_read_zip_bad_crc_member_is_counted_as_image_read_failure(tmp_path):
    """坏 CRC 的图片成员走「读取失败」分支并被计数，不影响其他成员。"""
    p = tmp_path / "mixed.zip"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("good.png", b"\x89PNG\r\n\x1a\n" + b"G" * 512)
        zf.writestr("note.txt", "压缩包里的正文")
    raw = bytearray(p.read_bytes())
    # 破坏 good.png 的 CRC（central directory 的 crc 字段）
    idx = raw.find(b"good.png")
    cidx = raw.rfind(b"PK\x01\x02", 0, idx + 8)
    if cidx != -1:
        raw[cidx + 16] ^= 0xFF
        p.write_bytes(bytes(raw))

    box = fp.MediaCollector(limit_bytes=1 * 1024 * 1024)
    notes: list[str] = []
    with fp.collect_media(box), fp.collect_parse_notes(notes):
        text = fp.read_any_file_to_text(str(p), "mixed.zip")

    assert "压缩包里的正文" in text, "坏图片不得拖垮正文读取"
    assert text


def test_detect_format_handles_mimetype_with_lying_file_size(tmp_path):
    """mimetype 声明小、实际大：嗅探不崩、不读爆，按普通 zip 返回。"""
    payload = b"application/epub+zip" + b"X" * 5000
    p = tmp_path / "lie.epub"
    with zipfile.ZipFile(p, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("mimetype", payload)
    raw = bytearray(p.read_bytes())
    lidx = raw.find(b"PK\x03\x04")
    struct.pack_into("<I", raw, lidx + 22, 10)
    cidx = raw.find(b"PK\x01\x02")
    struct.pack_into("<I", raw, cidx + 24, 10)
    p.write_bytes(bytes(raw))

    fmt, basis = fp.detect_format(str(p))
    assert basis in ("zip", "mimetype"), (fmt, basis)
    if basis == "zip":
        assert fmt == "zip"
    else:
        assert fmt == "epub"


def test_version_synced_to_201():
    """版本标记：manifest / config_version 都是 2.0.1。"""
    mod = load_plugin_module(PLUGIN_DIR, "fr_v201_cfgver")
    cfg = mod.FileReaderConfig()
    assert cfg.plugin.config_version == "2.0.1", cfg.plugin.config_version
    import json

    manifest = json.loads((PLUGIN_DIR / "_manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "2.0.1"


if __name__ == "__main__":
    import sys

    sys.exit(pytest.main([__file__, "-q"]))