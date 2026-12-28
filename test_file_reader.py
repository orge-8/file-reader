"""file-reader 功能自测：验证「解析 → 分块 → 向量化 → 检索 → 清理」全链路 + hook 直调。

不依赖真实 embedding 模型：
- 模块级测试用伪 embed_fn（按字符 hash 生成确定性向量）验证检索逻辑；
- hook 直调测试用 FakeHost（tools/test_runner）驱动真实 plugin.py，
  覆盖 on_file_message / inject_file_context / cmd_status 的配置访问路径
  ——真机曾因 self.config.reader.enabled 误访问在 hook 里炸过，此类错误必须在这里拦住。

用法（须用装了 SDK 的 venv）:
    python test_file_reader.py
退出码: 0=全部通过, 1=有失败
"""
from __future__ import annotations

import asyncio
import base64
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

_PLUGIN_DIR = Path(__file__).resolve().parent
_TOOLS_DIR = _PLUGIN_DIR.parent.parent / "tools"
sys.path.insert(0, str(_PLUGIN_DIR))
sys.path.insert(0, str(_TOOLS_DIR))

from chunker import RecursiveCharacterChunker  # noqa: E402
from file_parser import get_extension, is_supported, read_any_file_to_text  # noqa: E402
from vector_store import VectorStore  # noqa: E402


def _fake_embed(texts):
    """确定性伪 embedding：每个字符映射到一个向量分量，保证语义相近文本得分更高。"""
    vecs = []
    for t in texts:
        v = [0.0] * 64
        for ch in t:
            v[ord(ch) % 64] += 1.0
        norm = sum(x * x for x in v) ** 0.5 or 1.0
        vecs.append([x / norm for x in v])
    return {"results": [{"embedding": v} for v in vecs]}


def _reset_persisted_state(plugin) -> None:
    """v1.13.0：直跑脚本要求可重复——on_load 会把上次落盘的文件恢复进内存，
    导致「重发同一文件直接复用」等断言串味。这里只清内存态（库/重发缓存/落盘索引），
    不删磁盘文件。"""
    plugin._store._sessions.clear()
    plugin._hash_index.clear()
    if hasattr(plugin, "_persist_meta"):
        plugin._persist_meta.clear()


async def _test_modules() -> None:
    """模块级测试：分块 / 类型表 / 解析 / 检索 / 清理。"""
    # 1. 分块器
    c = RecursiveCharacterChunker(10, 2)
    chunks = c.chunk("一二三四五六七八九十十一十二十三十四十五")
    assert len(chunks) > 1, "长文本应切成多块"
    assert all(0 < len(x) <= 10 for x in chunks), f"块大小超限: {[len(x) for x in chunks]}"
    print(f"[PASS] 分块器: {len(chunks)} 块，均 ≤10 字符")

    # 1a. 短碎片合并（v1.0.18 C1）：相邻短段合并到接近 chunk_size，块数显著下降
    # 模拟 docx 逐段输出：每段 8 字 + 换行，40 段 = 320 字，chunk_size=50
    frag_doc = "\n".join(f"第{i}段内容测试" for i in range(40))
    merged = RecursiveCharacterChunker(50, 10, merge=True)
    merged_chunks = merged.chunk(frag_doc)
    legacy = RecursiveCharacterChunker(50, 10, merge=False)
    legacy_chunks = legacy.chunk(frag_doc)
    assert all(0 < len(x) <= 50 for x in merged_chunks), f"合并后块长超限: {[len(x) for x in merged_chunks]}"
    assert len(merged_chunks) < len(legacy_chunks) / 2, (
        f"合并应显著减少块数: merged={len(merged_chunks)} legacy={len(legacy_chunks)}"
    )
    # 合并路径也要有 overlap（相邻块共享尾部/头部内容）
    if len(merged_chunks) > 1:
        overlap_hit = any(
            merged_chunks[i][-10:] and merged_chunks[i][-10:] in merged_chunks[i + 1][: len(merged_chunks[i][-10:]) + 10]
            for i in range(len(merged_chunks) - 1)
        )
        assert overlap_hit, "合并路径相邻块应存在 overlap 前缀"
    # merge=False 与旧逻辑一致（逐碎片成块）
    old_style = RecursiveCharacterChunker(50, 10)
    old_style.merge = False
    assert old_style.chunk(frag_doc) == legacy_chunks, "merge=False 应与旧行为完全一致"
    print(f"[PASS] 分块合并: {len(legacy_chunks)} 块 → {len(merged_chunks)} 块，均 ≤50 字，overlap 生效，关闭开关回退旧行为")

    # 1a2. FileEntry.total_chars：source_chars 优先，旧数据回退拼接长度
    from vector_store import FileEntry as _FE0

    e_new = _FE0(file_name="a.txt", chunks=["x" * 10, "y" * 10], source_chars=150)
    assert e_new.total_chars() == 150, "有 source_chars 应直接用原文长度（不被 overlap 膨胀误导）"
    e_old = _FE0(file_name="b.txt", chunks=["x" * 10, "y" * 10])
    assert e_old.total_chars() == 20, "无 source_chars 应回退拼接长度（向后兼容）"
    print("[PASS] FileEntry.total_chars: source_chars 优先，旧数据回退拼接长度")

    # 2. 类型表
    assert get_extension("report.PDF") == "pdf"
    assert get_extension(".env") == "env"
    assert is_supported("a.xlsx") and is_supported("b.py") and is_supported("c.md")
    assert not is_supported("movie.mp4") and not is_supported("photo.jpg")
    print("[PASS] 文件类型表")

    # 3. 真实解析（txt 不需要额外依赖）
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as f:
        f.write("第一行内容\n第二行内容\n第三行内容")
        tmp = f.name
    try:
        text = read_any_file_to_text(tmp, "demo.txt")
        assert "第一行" in text and "第三行" in text
        print("[PASS] txt 解析")
    finally:
        os.remove(tmp)

    # 4. 向量库全链路
    vs = VectorStore(_fake_embed, chunk_size=20, chunk_overlap=4, retrieve_top_k=2)
    doc = "苹果是一种水果，富含维生素C。香蕉也是水果，富含钾。汽车是一种交通工具，需要汽油。"
    entry = await vs.add_file("notes.txt", doc)
    assert entry.chunks and len(entry.vectors) == len(entry.chunks)
    print(f"[PASS] 向量化入库: {len(entry.chunks)} 块")

    # 检索：查询"水果"应命中苹果/香蕉，而非汽车
    qvec = _fake_embed(["水果"])["results"][0]["embedding"]
    results = vs.retrieve(qvec, top_k=2)
    assert results, "检索应有结果"
    top_text = results[0]["text"]
    assert ("苹果" in top_text or "香蕉" in top_text), f"检索应命中水果相关: {top_text}"
    print(f"[PASS] 余弦检索: top1='{top_text[:20]}...' score={results[0]['score']:.3f}")

    # 4b. 矩阵化检索（v1.0.18 C5）：结果与逐条路径一致 + 置脏重建 + 开关回退
    try:
        import numpy as _np5
    except ImportError:
        _np5 = None
    if _np5 is not None:
        vs_m = VectorStore(_fake_embed, chunk_size=20, chunk_overlap=4, retrieve_top_k=2, retrieve_use_matrix=True)
        await vs_m.add_file("notes.txt", doc)
        await vs_m.add_file("extra.txt", "汽车是一种交通工具，需要汽油。飞机在天上飞，需要跑道。")
        r_seq = vs_m.retrieve(qvec, top_k=3)  # 先走逐条（此时矩阵路径未开启结果一致）
        vs_m.retrieve_use_matrix = True
        r_mat = vs_m.retrieve(qvec, top_k=3)
        assert [(x["file_name"], x["chunk_index"], round(x["score"], 4)) for x in r_mat] == [
            (x["file_name"], x["chunk_index"], round(x["score"], 4)) for x in r_seq
        ], f"矩阵检索结果应与逐条一致:\n矩阵={r_mat}\n逐条={r_seq}"
        assert vs_m._mat_cache is not None and len(vs_m._mat_index) == sum(
            len(e.vectors) for e in vs_m.files.values()
        ), "矩阵缓存与索引表应覆盖全库向量"
        # 置脏：新入库文件后矩阵指纹变化，检索结果应包含新文件
        await vs_m.add_file("third.txt", "苹果酱是用苹果做的甜品，含有水果香气。")
        r_new = vs_m.retrieve(qvec, top_k=5)
        assert any(x["file_name"] == "third.txt" for x in r_new), "置脏重建后应检索到新入库文件"
        # 清理置脏：清理后矩阵不应再返回被删文件的块
        # v1.4.0：Windows 上 time.time() 分辨率仅 15.6ms，入库与清理可能落在同一 tick，
        # retention=0 时 `now - last_used > 0` 不成立 ⇒ 偶发不清理。显式推进一个 tick。
        await asyncio.sleep(0.02)
        removed_m = vs_m.cleanup_expired(retention_seconds=0, max_rounds=999)
        assert removed_m, "时间过期应清理文件"
        r_after = vs_m.retrieve(qvec, top_k=5)
        assert all(x["file_name"] not in removed_m for x in r_after), "清理后不应返回已删文件的块"
        # 开关关闭回退逐条路径（结果仍正确）
        vs_m.retrieve_use_matrix = False
        r_off = vs_m.retrieve(qvec, top_k=3)
        assert all(x["file_name"] not in removed_m for x in r_off), "回退路径结果应正常"
        print(f"[PASS] 矩阵化检索: 与逐条一致（top1 score={r_mat[0]['score']:.3f}），入库/清理置脏重建，开关回退生效")

    # 5. 轮数清理
    entry.rounds = 10
    removed = vs.cleanup_expired(retention_seconds=3600, max_rounds=5)
    assert "notes.txt" in removed
    assert not vs.files
    print("[PASS] 轮数过期清理")

    # 6. 时间清理
    import time

    e2 = await vs.add_file("x.txt", "临时内容用于测试时间过期")
    e2.upload_time = time.time() - 7200  # 2 小时前
    # v1.3.0：过期判定改用 last_used（滑动续期）——只有实际被注入过的文件才刷新它，
    # 所以"长期没人问"的文件仍然会按 retention 过期。这里两个时间戳一起拨回去。
    e2.last_used = time.time() - 7200
    removed = vs.cleanup_expired(retention_seconds=60, max_rounds=999)
    assert "x.txt" in removed
    print("[PASS] 时间过期清理")


async def _test_plugin_hooks() -> None:
    """插件级测试：FakeHost 驱动真实 plugin.py，直调 hook 与命令。

    回归背景：v1.0.0 曾在 on_file_message 里误写 self.config.reader.enabled
    （enabled 在 plugin 段），真机一收到文件就 AttributeError——本用例专防此类问题。
    """
    from test_runner import PluginTestRunner

    runner = PluginTestRunner(_PLUGIN_DIR)
    plugin = await runner.setup()
    await plugin.on_load()
    _reset_persisted_state(plugin)

    # 0. 装饰器绑定正确性（v1.0.16 真机 19:15 日志教训）：@Tool/@HookHandler/@Command
    #    装饰器绑定紧随其后的函数。v1.0.15 曾把辅助方法插在装饰器与工具函数之间，
    #    导致 search_file 工具被注册到辅助方法上——本地直调测试发现不了，真机必炸。
    #    用「通过 SDK 组件元数据反查注册名」的方式守住全部装饰器配对。
    import plugin as plugin_mod

    assert hasattr(plugin_mod.FileReaderPlugin, "search_file"), "search_file 方法应存在"
    assert hasattr(plugin_mod.FileReaderPlugin, "inject_file_context"), "inject_file_context 方法应存在"
    # search_file 的参数签名必须能接受 query 关键字（真机报错点）
    import inspect

    sig = inspect.signature(plugin_mod.FileReaderPlugin.search_file)
    assert "query" in sig.parameters, f"search_file 签名必须含 query: {sig}"
    assert "session_id" in sig.parameters, f"search_file 签名必须含 session_id: {sig}"
    # 装饰器-函数配对静态检查：@Tool/@HookHandler/@Command 后紧跟的 def 必须是预期组件
    src = plugin_mod.__file__
    text = open(src, encoding="utf-8").read()
    lines = text.splitlines()
    expected_pairs = {
        "on_file_message_early", "on_file_message", "inject_file_context",
        # v1.4.0 补登：v1.3.2 新增的 Planner 公告 hook 一直没写进白名单，
        # 本套件（直跑脚本，不在 pytest 采集范围内）因此长期红着 —— 是白名单过期，不是绑定错位。
        "announce_file_context",
        "cmd_clear_file", "cmd_status", "search_file",
        # v1.3.0：BM25 运行期回滚开关（已部署实例的 config.toml 补不上新键，
        # 回滚必须有一条代码层入口）
        "cmd_bm25",
    }
    seen_pairs = set()
    for idx, line in enumerate(lines):
        s = line.strip()
        if s.startswith("@Tool") or s.startswith("@HookHandler") or s.startswith("@Command"):
            for j in range(idx + 1, min(idx + 40, len(lines))):
                s2 = lines[j].strip()
                if s2.startswith(("def ", "async def ")):
                    name = s2.split("(")[0].replace("async def ", "").replace("def ", "")
                    seen_pairs.add(name)
                    assert name in expected_pairs, (
                        f"装饰器(line {idx+1})绑定了非组件函数 {name} —— 辅助方法必须放在装饰器之前"
                    )
                    break
    assert seen_pairs == expected_pairs, f"装饰器配对应覆盖全部组件: {seen_pairs} vs {expected_pairs}"
    print(f"[PASS] 装饰器绑定正确性（{len(seen_pairs)} 处 @Tool/@HookHandler/@Command 配对全对）")

    # 1. 直调文件检测 hook（OneBot 风格嵌套 data 段）
    content = "测试文档内容：苹果是一种水果，富含维生素C。"
    fake_message = {
        "session_id": "test-session",
        "processed_plain_text": "",
        "message_info": {"user_id": "test-user", "message_id": "m1", "group_id": None},
        "segments": [
            {"type": "file", "data": {"file": "demo.txt", "base64": base64.b64encode(content.encode("utf-8")).decode("ascii")}},
        ],
    }
    result = await plugin.on_file_message(message=fake_message, session_id="test-session")
    assert result == {"action": "continue"}, f"hook 应返回 continue: {result}"
    print("[PASS] on_file_message 直调（配置访问 + OneBot 段提取）")

    # 等后台处理任务跑完（FakeHost 的 llm.embed 返回不含向量 → embedding 失败入重试队列；
    # v1.0.20 silent_errors 默认静默不发回执，这里验证的是回执行为，临时关掉）
    plugin.config.reader.silent_errors = False
    await asyncio.sleep(0.3)
    replies = [m for m in runner.host.sent_messages if m.get("capability") == "send.text"]
    assert replies, "后台处理应产生一条回执（成功或可读错误提示）"
    reply_text = str(replies[0].get("text", ""))
    assert "embedding" in reply_text or "嵌入模型" in reply_text or "已解析" in reply_text, f"回执应是可读状态: {reply_text[:80]}"
    print(f"[PASS] 后台文件处理回执: {reply_text[:60]}")
    plugin.config.reader.silent_errors = True  # 恢复默认静默

    # 1b. napcat 真机形态（v1.0.2 诊断日志实测采集）：kwargs 无 session_id、
    #     message.session_id 在顶层、message_info 为 user_info/group_info 嵌套、
    #     raw_message 本身是消息段数组（list）——v1.0.2 之前 list 形态提取不到。
    sent_before = len(runner.host.sent_messages)
    fake_message_napcat = {
        "session_id": "napcat-session-001",
        "platform": "qq",
        "processed_plain_text": "[文件] 与海长评.docx，大小: 24606",
        "is_command": False,
        "is_at": False,
        "is_emoji": False,
        "is_mentioned": False,
        "is_notify": False,
        "is_picture": True,
        "message_id": "m2",
        "timestamp": 1788321788,
        "message_info": {
            "additional_config": {},
            "group_info": None,
            "user_info": {"user_id": "1000000001", "nickname": "测试用户"},
        },
        "raw_message": [
            {
                "type": "file",
                "data": {
                    "file": "与海长评.docx",
                    "file_id": "f1",
                    "file_size": "24606",
                    "base64": base64.b64encode(content.encode("utf-8")).decode("ascii"),
                },
            },
        ],
    }
    result = await plugin.on_file_message(
        hook_name="chat.receive.after_process", message=fake_message_napcat
    )
    assert result == {"action": "continue"}, f"napcat 形态 hook 应返回 continue: {result}"
    # v1.0.20 silent_errors 默认静默，此用例验证错误回执可见性，临时关掉
    plugin.config.reader.silent_errors = False
    await asyncio.sleep(0.3)
    new_replies = [m for m in runner.host.sent_messages[sent_before:] if m.get("capability") == "send.text"]
    assert new_replies, "napcat raw_message(list) 形态应能提取到文件并产生回执"
    nap_reply = str(new_replies[0].get("text", ""))
    # 可读回执均可：提取+解析启动即证明 list 形态适配成功
    # （docx 在未装 docx2txt 的环境会提示装依赖，也是预期内的可读回执）
    readable = any(k in nap_reply for k in ("embedding", "已解析", "缺少依赖", "失败", "无法读取"))
    assert readable, f"napcat 回执应是可读状态: {nap_reply[:80]}"
    plugin.config.reader.silent_errors = True
    # 1c. 双阶段 hook：before_process 提取后，after_process 同文件应被去重（不重复入库）
    # 真机背景：after_process 阶段文件已被转成 text 描述（raw=list[text(-)]），
    # 故 v1.0.4 新增 before_process hook 拿原始段，两阶段共用逻辑 + 10s 去重。
    # 用独立 session 避免与 1b 的去重键（session:文件名）冲突。
    # v1.0.20 silent_errors 默认静默，此用例依赖回执计数验证去重，临时关掉
    plugin.config.reader.silent_errors = False
    fake_message_napcat["session_id"] = "napcat-session-dual"
    dup_before = len(runner.host.sent_messages)
    result_early = await plugin.on_file_message_early(
        hook_name="chat.receive.before_process", message=fake_message_napcat
    )
    assert result_early == {"action": "continue"}, f"before_process hook 应返回 continue: {result_early}"
    await asyncio.sleep(0.3)
    # 同一条消息再走 after_process：应命中去重，不产生新回执
    result_after = await plugin.on_file_message(
        hook_name="chat.receive.after_process", message=fake_message_napcat
    )
    assert result_after == {"action": "continue"}, f"after_process hook 应返回 continue: {result_after}"
    await asyncio.sleep(0.3)
    dup_new = [m for m in runner.host.sent_messages[dup_before:] if m.get("capability") == "send.text"]
    assert len(dup_new) == 1, f"两阶段同文件应只处理一次，实际 {len(dup_new)} 次: {[str(m.get('text', ''))[:40] for m in dup_new]}"
    print(f"[PASS] 双阶段 hook 去重（before 提取 + after 跳过）: 回执 {len(dup_new)} 条")
    plugin.config.reader.silent_errors = True

    # 1d. 诊断策略：普通消息每阶段只打一行；疑似文件消息（[文件] 标记）每次都打
    # 背景：v1.0.4 的一次性诊断被首条普通文本消息消耗，文件消息结构没采到（真机踩过）。
    import logging

    records: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    cap = _Capture()
    plugin.ctx.logger.addHandler(cap)
    plugin.ctx.logger.setLevel(logging.INFO)
    try:
        # 重置 1a 用例已消耗的一次性标志（诊断策略本身是白盒验证点）
        plugin._file_diag_logged_after = False
        plain_msg = {
            "session_id": "diag-plain",
            "processed_plain_text": "那很绝望了",
            "message_info": {"user_info": {"user_id": "u1"}, "group_info": None, "additional_config": {}},
            "raw_message": [{"type": "text", "data": {"text": "那很绝望了"}}],
        }
        await plugin.on_file_message(hook_name="chat.receive.after_process", message=plain_msg)
        await plugin.on_file_message(hook_name="chat.receive.after_process", message=plain_msg)
        plain_hits = [r for r in records if "file hook[after][msg]" in r]
        assert len(plain_hits) == 1, f"普通消息应只打 1 行诊断，实际 {len(plain_hits)}"

        records.clear()
        file_msg = dict(plain_msg)
        file_msg["processed_plain_text"] = "[文件] 文章.docx，大小: 9547"
        file_msg["raw_message"] = [{"type": "text", "data": "[文件] 文章.docx，大小: 9547"}]
        await plugin.on_file_message(hook_name="chat.receive.after_process", message=file_msg)
        await plugin.on_file_message(hook_name="chat.receive.after_process", message=file_msg)
        file_hits = [r for r in records if "file hook[after][FILE]" in r]
        assert len(file_hits) == 2, f"疑似文件消息应每条都打诊断，实际 {len(file_hits)}"
        # data 非 dict 时也要打印类型与值（v1.0.4 之前一律显示 '-'）
        assert "str=" in file_hits[0], f"非 dict 段 data 应打印类型与值: {file_hits[0]}"
        print(f"[PASS] 诊断策略（普通 1 行 / 文件每条打 / data 非 dict 打印值）")
    finally:
        plugin.ctx.logger.removeHandler(cap)

    # 1e. NapCat 兜底（v1.0.6）：适配器把文件降级成纯文本后，拿 message_id 回头找 NapCat 要本体
    # 真机实测：chat.receive.before_process（SessionMessage.process() 之前）拿到的
    # raw_message 也已经是 text 段 → hook 层彻底拿不到文件本体，只能走 NapCat HTTP。
    await asyncio.sleep(0.3)  # 先让 1d 的残留后台任务跑完，避免它抢下面的回执断言
    sent_before = len(runner.host.sent_messages)
    plugin.config.napcat.enabled = True

    txt_bytes = ("文章内容：苹果是一种水果，富含维生素C。香蕉也富含钾。\n" * 3).encode("utf-8")
    with tempfile.NamedTemporaryFile("wb", suffix=".txt", delete=False) as f:
        f.write(txt_bytes)
        cache_path = f.name
    napcat_calls: list[tuple[str, dict]] = []

    def _fake_napcat_post(endpoint, payload):
        napcat_calls.append((endpoint, dict(payload)))
        if endpoint == "get_msg":
            return {
                "message_id": payload.get("message_id"),
                "message": [
                    {"type": "file", "data": {"file": "文章.txt", "file_id": "fid-1", "file_size": str(len(txt_bytes))}}
                ],
            }
        if endpoint == "get_file":
            return {"file": cache_path}
        return None

    plugin._napcat_post = _fake_napcat_post

    async def _fake_embed_async(texts):
        return _fake_embed(texts)

    plugin._embed = _fake_embed_async  # 本用例要真的入库，需可用 embedding

    # 先关静默，让 1e 能断言「已解析」成功回执（1e2 再验证默认静默）
    plugin.config.reader.silent_success = False

    degraded = {
        "session_id": "napcat-degraded",
        "platform": "qq",
        "processed_plain_text": f"[文件] 文章.txt，大小: {len(txt_bytes)}",
        "message_id": "123456",
        "message_info": {"additional_config": {}, "group_info": None, "user_info": {"user_id": "1000000001"}},
        "raw_message": [{"type": "text", "data": f"[文件] 文章.txt，大小: {len(txt_bytes)}"}],
    }
    result = await plugin.on_file_message(hook_name="chat.receive.after_process", message=degraded)
    assert result == {"action": "continue"}, f"降级文件消息 hook 应返回 continue: {result}"
    await asyncio.sleep(0.5)
    new_replies = [
        m
        for m in runner.host.sent_messages[sent_before:]
        if m.get("capability") == "send.text" and str(m.get("stream_id")) == "napcat-degraded"
    ]
    assert new_replies, "降级文件消息应产生回执"
    nap_reply = str(new_replies[0].get("text", ""))
    assert "已解析" in nap_reply, f"NapCat 兜底应解析成功: {nap_reply[:120]}"
    assert any(e == "get_msg" for e, _ in napcat_calls), f"应调用 get_msg: {napcat_calls}"
    assert any(e == "get_file" for e, _ in napcat_calls), f"应调用 get_file: {napcat_calls}"
    print(f"[PASS] NapCat 兜底取文件（get_msg→file段→get_file→解析）: {nap_reply[:40]}")

    # 1e2. silent_success 静默模式（v1.0.9 默认 True）：入库成功不回执，错误提示照发
    sent_before = len(runner.host.sent_messages)
    plugin.config.reader.silent_success = True
    degraded_silent = dict(degraded)
    degraded_silent["session_id"] = "napcat-silent"
    await plugin.on_file_message(hook_name="chat.receive.after_process", message=degraded_silent)
    await asyncio.sleep(0.5)
    silent_replies = [
        m
        for m in runner.host.sent_messages[sent_before:]
        if m.get("capability") == "send.text" and str(m.get("stream_id")) == "napcat-silent"
    ]
    assert not silent_replies, f"静默模式下入库成功不应回执: {[str(m.get('text', ''))[:40] for m in silent_replies]}"
    print("[PASS] silent_success 静默模式（成功不回执）")

    # 1f. NapCat 未启用时应给出可操作提示，而不是静默失败
    # v1.0.20 silent_errors 默认静默，此用例验证错误回执可见性，临时关掉
    plugin.config.reader.silent_errors = False
    sent_before = len(runner.host.sent_messages)
    plugin.config.napcat.enabled = False
    degraded2 = dict(degraded)
    degraded2["session_id"] = "napcat-disabled"
    result = await plugin.on_file_message(hook_name="chat.receive.after_process", message=degraded2)
    await asyncio.sleep(0.3)
    new_replies = [
        m
        for m in runner.host.sent_messages[sent_before:]
        if m.get("capability") == "send.text" and str(m.get("stream_id")) == "napcat-disabled"
    ]
    assert new_replies, "未启用兜底时也应提示用户"
    off_reply = str(new_replies[0].get("text", ""))
    assert "NapCat 兜底" in off_reply, f"应提示启用 NapCat 兜底: {off_reply[:120]}"
    print(f"[PASS] NapCat 未启用时的可操作提示: {off_reply[:40]}")
    plugin.config.reader.silent_errors = True

    # 1g. 群聊降级形态（v1.0.8）：带下载链接尾巴 `[文件] x.docx，大小: N，链接: https://...`
    # 真机 13:27 日志踩到：URL 被吞进文件名 → "不支持的文件类型: .(无扩展名)"。
    # hint 应正确解析出 name/size/url，且 _handle_file 优先走 url 下载。
    hint = plugin._parse_file_hint(
        {"processed_plain_text": "[文件] 文章.docx，大小: 9547，链接: https://tjc-download.ftn.qq.com/ftn_handler/abc/?fname="}
    )
    assert hint["name"] == "文章.docx" and hint["size_hint"] == 9547, hint
    assert hint["url"].startswith("https://tjc-download.ftn.qq.com/"), hint
    print("[PASS] 群聊降级形态解析（文件名不被 URL 吞掉）")

    # 1g2. 防抖合并消息多文件解析（v1.0.19）：真机 09-03 10:49 日志——message-debounce-cn
    # 把连续多条文件消息合并成一条，文本含多行 [文件]，旧版 re.search 只取第一个，
    # 其余文件全部静默丢弃（14 个文件只有 pdf 入库）。必须逐行解析。
    merged_text = (
        "[文件] maibot_test.ini，大小: 177，链接: https://gzc-download.ftn.qq.com/ftn_handler/9ee/?fname=\n"
        "[文件] maibot_test.js，大小: 973，链接: https://gzc-download.ftn.qq.com/ftn_handler/8c1/?fname=\n"
        "[文件] maibot_test.json，大小: 1330，链接: https://gzc-download.ftn.qq.com/ftn_handler/e61/?fname="
    )
    hints = plugin._parse_file_hints({"processed_plain_text": merged_text})
    assert len(hints) == 3, f"防抖合并 3 行应解析出 3 个文件: {len(hints)}"
    assert [h["name"] for h in hints] == ["maibot_test.ini", "maibot_test.js", "maibot_test.json"], hints
    assert [h["size_hint"] for h in hints] == [177, 973, 1330], hints
    assert all(h["url"].startswith("https://gzc-download.ftn.qq.com/") for h in hints), hints
    assert hints[0]["url"].endswith("9ee/?fname=") and hints[1]["url"].endswith("8c1/?fname="), hints
    # 单文件兼容入口语义不变
    single = plugin._parse_file_hint({"processed_plain_text": merged_text})
    assert single is not None and single["name"] == "maibot_test.ini", single
    # 无 [文件] 的消息返回空列表
    assert plugin._parse_file_hints({"processed_plain_text": "普通聊天消息"}) == []
    print("[PASS] 防抖合并消息多文件解析（逐行提取，URL 各自归属）")

    # 1g2b. Host 1.3.16+ 的新 `[文件]` 文本形态（v1.3.1）：
    # 真机 2026-11-02 21:26:21 私聊实测 `[文件] 附件，大小: 15397，file_ref: 11a7a372…`
    # 旧正则 `\s*[，,]?\s*$` 锚定行尾 ⇒ `.+?` 一路吃到末尾，把「附件，大小: 15397，
    # file_ref: …」整串当文件名 ⇒ 扩展名为空 ⇒ "不支持的文件类型: .(无扩展名)"。
    # 新正则要求名字不含逗号，并用 `(?:\s*[，,].*)?$` 忽略 `类型:` / `file_ref:` 尾巴。
    sfw_hint = plugin._parse_file_hint(
        {"processed_plain_text": "[文件] 附件，大小: 15397，file_ref: 11a7a372be1d67d30d3ca274e6eb68c0"}
    )
    assert sfw_hint is not None and sfw_hint["name"] == "附件", sfw_hint
    assert sfw_hint["size_hint"] == 15397, sfw_hint
    typed_hint = plugin._parse_file_hint(
        {"processed_plain_text": "[文件] 报告.docx，大小: 9547，类型: application/vnd.openxmlformats-officedocument.wordprocessingml.document，file_ref: abc"}
    )
    assert typed_hint is not None and typed_hint["name"] == "报告.docx", typed_hint
    assert typed_hint["size_hint"] == 9547, typed_hint
    print("[PASS] 新 [文件] 文本形态（file_ref/类型 尾巴不再吞文件名）")

    # 1g3. 多文件端到端：合并消息里每个文件都应各自入库（走 url 下载路径）
    plugin.config.napcat.enabled = False  # 强制走 hint["url"] 下载而非 NapCat 回溯
    multi_degraded = {
        "session_id": "debounce-multi",
        "message_id": "multi-001",
        "processed_plain_text": merged_text,
        "text": merged_text,
    }
    _dl_calls: list[str] = []

    async def _fake_download(url: str, max_bytes: int = 0):
        _dl_calls.append(url)
        return f"测试文件内容 {len(_dl_calls)}：这是防抖合并下载的正文。".encode("utf-8")

    plugin._download = _fake_download
    await plugin.on_file_message(hook_name="chat.receive.after_process", message=multi_degraded)

    async def _wait_until(pred, timeout: float = 5.0, label: str = "") -> bool:
        """轮询等待后台任务收敛。

        原来这里写的是固定 `await asyncio.sleep(0.5)` 再断言——三个文件是并发后台处理的，
        解析+入库耗时随机器负载浮动，固定 sleep 属于竞态（实测偶发少一个文件而误报失败）。
        改为轮询到条件成立，超时才失败。
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            if pred():
                return True
            await asyncio.sleep(0.02)
        return bool(pred())

    vs_multi = plugin._store.get("debounce-multi", "debounce-multi")
    expected_names = {"maibot_test.ini", "maibot_test.js", "maibot_test.json"}
    # 注意：谓词内部必须重新取会话库——循环外只取一次的话，早期拿到的 None
    # 会被永久缓存，轮询永远等不到条件成立（第一版就踩了这个坑）。
    await _wait_until(
        lambda: (lambda vs: vs is not None and set(vs.files.keys()) == expected_names)(
            plugin._store.get("debounce-multi", "debounce-multi")
        ),
        label="3 文件入库",
    )
    vs_multi = plugin._store.get("debounce-multi", "debounce-multi")
    assert vs_multi is not None, "会话库应已创建"
    in_files = set(vs_multi.files.keys())
    assert in_files == expected_names, (
        f"3 个文件应全部入库: {in_files}"
    )
    assert len(_dl_calls) == 3, f"应下载 3 次（每文件一次）: {_dl_calls}"
    print(f"[PASS] 防抖合并多文件端到端入库（{_dl_calls[0].split('/')[-2]} 等 3 个，各自下载）")
    plugin._store._sessions.pop(("debounce-multi", "debounce-multi"), None)

    # 1g4. silent_errors 静默（v1.0.20）：真机 09-03 12:18——批量 21 文件里 4 个不支持的
    # 类型（css/jsonl/tsv/png）逐条发 ⚠️ 刷屏；默认静默只写日志，关闭开关才回复。
    err_degraded = {
        "session_id": "silent-err",
        "message_id": "silent-err-001",
        "processed_plain_text": "[文件] 照片.png，大小: 40198，链接: https://gzc-download.ftn.qq.com/ftn_handler/png1/?fname=",
        "text": "[文件] 照片.png，大小: 40198，链接: https://gzc-download.ftn.qq.com/ftn_handler/png1/?fname=",
    }
    plugin.config.reader.silent_errors = True
    sent0 = len(runner.host.sent_messages)
    await plugin.on_file_message(hook_name="chat.receive.after_process", message=err_degraded)
    await asyncio.sleep(0.3)
    err_replies = [
        m for m in runner.host.sent_messages[sent0:]
        if m.get("capability") == "send.text" and str(m.get("stream_id")) == "silent-err"
    ]
    assert not err_replies, f"silent_errors=true 时不支持类型不应回执: {[str(m.get('text',''))[:40] for m in err_replies]}"
    # 关闭开关 → 恢复 ⚠️ 回执（清去重缓存避免 10s 窗口跳过本次）
    plugin.config.reader.silent_errors = False
    plugin._recent_file_keys.clear()
    # v1.10.0：新增 size 窗口去重层，同一文件重发时也要一并清掉，
    # 否则第二次会被「同 size 合并」拦下而测不到回执。
    plugin._recent_size_keys.clear()
    sent1 = len(runner.host.sent_messages)
    await plugin.on_file_message(hook_name="chat.receive.after_process", message=err_degraded)
    await asyncio.sleep(0.3)
    err_replies2 = [
        m for m in runner.host.sent_messages[sent1:]
        if m.get("capability") == "send.text" and str(m.get("stream_id")) == "silent-err"
    ]
    # v1.10.0：图片的拒绝原因已从笼统「不支持的文件类型」改成图片专用提示。
    # v1.10.0（D4=C）：`.png` 现在会走图片通道；本夹具的下载内容是纯文本字节，
    # 属于「改名伪装」（把 txt 改名成 .png），所以文案变成「扩展名是图片但内容不是」。
    # 这条断言仍然锁住同一件事：**不落回笼统的「不支持的文件类型」**。
    assert err_replies2, f"silent_errors=false 应回复失败原因: {[str(m.get('text',''))[:60] for m in err_replies2]}"
    _err_text = str(err_replies2[0].get("text", ""))
    assert "不支持的文件类型" not in _err_text, f"不应落回笼统原因: {_err_text}"
    assert "图片" in _err_text, f"应明确说是图片问题（扩展名/内容不符）: {_err_text}"
    plugin.config.reader.silent_errors = True  # 恢复默认
    print("[PASS] silent_errors 静默（默认不支持的类型不回执，开关关闭恢复 ⚠️ 提示）")
    plugin._store._sessions.pop(("silent-err", "silent-err"), None)

    # 1h. embedding 自动重试（v1.0.10；v1.0.18 改为 2 次尝试=1 失败+1 成功，退避简化）
    # 真机 14:05 日志：embedding 服务瞬时拥塞 cap.call 30s 超时，需重试免疫。
    # 注意：1e 里曾用实例属性覆盖 plugin._embed（绕过重试逻辑），必须先删掉实例属性，
    # 让 _embed 回到类方法（内部走 self.ctx.llm.embed → 可被 1h 拦截）。
    if "_embed" in plugin.__dict__:
        del plugin.__dict__["_embed"]

    call_count = {"n": 0}
    _orig_llm_embed = plugin.ctx.llm.embed

    async def _flaky_embed(*args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] <= 1:
            raise TimeoutError("[E_TIMEOUT] 请求 cap.call 超时 (30000ms)")
        texts = kwargs.get("texts") or ([kwargs["text"]] if kwargs.get("text") else args)
        return _fake_embed(texts or [])

    plugin.ctx.llm.embed = _flaky_embed  # 直接替换实例方法

    result = await plugin._embed(["测试重试"])
    assert isinstance(result, dict) and "results" in result, f"重试后应成功: {result}"
    assert call_count["n"] == 2, f"应调用 2 次（1 失败 + 1 成功），实际 {call_count['n']}"
    assert plugin._embedding_ok, "成功后 _embedding_ok 应回到 True"
    print(f"[PASS] embedding 自动重试（1 次超时后第 2 次成功，共调用 {call_count['n']} 次）")

    # 1h2. 重试耗尽：2 次全失败应返回 {} 且 _embedding_ok=False
    call_count["n"] = 0

    async def _dead_embed(*args, **kwargs):
        call_count["n"] += 1
        raise TimeoutError("[E_TIMEOUT] cap.call 超时")

    plugin.ctx.llm.embed = _dead_embed
    result = await plugin._embed(["测试耗尽"])
    assert result == {}, f"重试耗尽应返回空: {result}"
    assert call_count["n"] == 2, f"应共调用 2 次后放弃，实际 {call_count['n']}"
    assert not plugin._embedding_ok, "失败后 _embedding_ok 应为 False"
    print("[PASS] embedding 重试耗尽（2 次全失败返回空，状态置为异常）")
    plugin.ctx.llm.embed = _orig_llm_embed  # 恢复原始方法

    # 1i. 后台重试队列（v1.0.11）：embedding 失败时文件入队 + 准确回执，后台重试后成功入库
    # 真机 14:27 日志：拥塞持续超 6s 退避窗口 → 前台重试救不回，需要队列兜底。
    # 用直接调 _handle_file 的方式构造：embedding 恒失败 → 入队；再恢复 embedding → 重试成功。
    plugin.config.reader.embed_retry_interval = 0.03  # 约 2 秒后重试（测试加速）
    plugin.config.reader.embed_max_retries = 5

    # 清空队列（其他用例可能残留），并清掉同名会话向量库，确保从零开始
    plugin._embed_retry_queue = []
    plugin._recent_file_keys.clear()
    plugin._store._sessions.pop(("retry-session", "retry-session"), None)

    call_count["n"] = 0
    plugin.ctx.llm.embed = _dead_embed  # 恒失败
    # v1.0.20 silent_errors 默认静默不发回执，此用例验证错误回执可见性，临时关掉
    plugin.config.reader.silent_errors = False

    sent_before = len(runner.host.sent_messages)
    await plugin._handle_file(
        session_id="retry-session",
        conversation_id="retry-session",
        stream_id="retry-session",
        fdata={"name": "重试文档.txt", "bytes": "队列重试测试内容：苹果富含维生素C。" .encode("utf-8")},
    )
    await asyncio.sleep(0.3)
    queue_replies = [
        str(m.get("text", ""))
        for m in runner.host.sent_messages[sent_before:]
        if m.get("capability") == "send.text" and str(m.get("stream_id")) == "retry-session"
    ]
    assert queue_replies, "embedding 失败应有准确回执"
    assert "嵌入模型暂时无响应" in queue_replies[0], f"回执应说明是嵌入模型问题而非链接问题: {queue_replies[0][:120]}"
    assert "自动重试" in queue_replies[0], f"回执应说明会自动重试: {queue_replies[0][:120]}"
    assert len(plugin._embed_retry_queue) == 1, f"文件应入队: {plugin._embed_retry_queue}"
    assert plugin._embed_retry_queue[0]["name"] == "重试文档.txt"
    print(f"[PASS] embedding 失败入队 + 准确回执: {queue_replies[0][:50]}")

    # 恢复 embedding，等后台重试循环（20s 扫描 + 30s 首次延迟太慢，测试里直接手动触发一次循环逻辑）
    # 注意：FakeHost 原始 llm.embed 返回不含向量（[FAIL] 踩过），须换回伪 embed 才能真正入库；
    # 用完必须删实例属性，防止遮蔽类方法（v1.0.10 教训）。
    plugin.ctx.llm.embed = _orig_llm_embed
    item = plugin._embed_retry_queue[0]
    item["next_ts"] = time.time() - 1  # 立即到期
    plugin._embed = _fake_embed_async
    # 注意：get_or_create 只在首次创建时绑定 embed_fn；前半段 _handle_file 已用
    # 走 ctx.llm.embed（恒失败）的类方法创建过 retry-session 的 vs —— 必须删掉重建。
    # 键是 (session_id, conversation_id) 元组（字符串键 pop 不到，[FAIL] 踩过）。
    plugin._store._sessions.pop(("retry-session", "retry-session"), None)
    vs_retry = plugin._store.get_or_create(
        item["session_id"],
        item["conversation_id"],
        plugin._embed,
        plugin.config.reader.chunk_size,
        plugin.config.reader.chunk_overlap,
        plugin.config.reader.retrieve_top_k,
    )
    sent_before2 = len(runner.host.sent_messages)
    plugin.config.reader.silent_success = False  # 先开回执验证重试成功有反馈
    # v1.6.0：队列条目存分块重试包，重试无需重新解析原文件
    retry_bundle = plugin._read_retry_bundle(item["bundle_path"])
    retry_text = "".join(str(c) for c in retry_bundle["chunks"])
    entry = await vs_retry.add_file(item["name"], retry_text)
    assert len(entry.chunks) > 0, "恢复 embedding 后应能正常入库"
    assert ("retry-session", "retry-session") in plugin._store._sessions
    vs_check = plugin._store._sessions[("retry-session", "retry-session")]
    assert item["name"] in vs_check.files, f"重试入库后文件应在库里: {vs_check.files}"
    print(f"[PASS] 恢复 embedding 后重试入库成功（{len(entry.chunks)} 块）")
    del plugin.__dict__["_embed"]  # 恢复类方法，防遮蔽
    plugin._embed_retry_queue = []  # 清队列
    plugin.config.reader.silent_success = True

    # 1i2. 入队回执的幂等性：同名文件再次失败应覆盖旧条目而不是重复排队
    plugin.ctx.llm.embed = _dead_embed
    await plugin._handle_file(
        session_id="retry-session2",
        conversation_id="retry-session2",
        stream_id="retry-session2",
        fdata={"name": "同名文档.txt", "bytes": b"first"},
    )
    await plugin._handle_file(
        session_id="retry-session2",
        conversation_id="retry-session2",
        stream_id="retry-session2",
        fdata={"name": "同名文档.txt", "bytes": b"second"},
    )
    await asyncio.sleep(0.3)
    same_name_items = [i for i in plugin._embed_retry_queue if i["name"] == "同名文档.txt"]
    assert len(same_name_items) == 1, f"同名文件应只保留一条队列记录: {len(same_name_items)}"
    # v1.6.0：条目存分块重试包，二次入队应指向新包（旧包已被覆盖删除）
    assert same_name_items[0]["bundle_path"] and os.path.exists(same_name_items[0]["bundle_path"]), (
        "覆盖入队后应持有有效重试包"
    )
    print("[PASS] 同名文件重复入队覆盖（不重复排队）")
    plugin._embed_retry_queue = []
    plugin.ctx.llm.embed = _orig_llm_embed

    # 1i3. max_retries 实时读配置（v1.0.12）：attempts 已超原上限的条目，调高配置后应能继续重试
    # 真机 15:20 日志教训：入队时写死 max_retries=10，长拥塞里会耗尽放弃。
    plugin.ctx.llm.embed = _dead_embed
    plugin.config.reader.embed_max_retries = 1  # 原配置 1 次：失败 1 次就应放弃
    await plugin._handle_file(
        session_id="retry-session3",
        conversation_id="retry-session3",
        stream_id="retry-session3",
        fdata={"name": "实时上限.txt", "bytes": b"rt"},
    )
    await asyncio.sleep(0.3)
    assert len(plugin._embed_retry_queue) == 1, "应入队"
    q_item = plugin._embed_retry_queue[0]
    assert "max_retries" not in q_item, f"条目不应写死 max_retries: {q_item.keys()}"
    # 模拟一次重试失败（attempts=1 >= 原上限 1）→ 本应放弃；但现在热调高配置 → 应继续排队
    plugin.config.reader.embed_max_retries = 50
    q_item["next_ts"] = time.time() - 1
    # 直接复刻 loop 内对单条目的判定逻辑核心：实时读配置
    live_max = max(1, int(plugin.config.reader.embed_max_retries))
    assert not (q_item["attempts"] + 1 >= live_max), "调高配置后 attempts 不应触顶"
    print("[PASS] max_retries 实时读配置（条目不写死上限，热调配置可延长重试窗口）")
    plugin._embed_retry_queue = []
    plugin.config.reader.embed_max_retries = 5

    # 1i4. 文件名回填（v1.3.1，真机 2026-11-02 21:26:24 私聊故障复现）：
    # 适配器给占位名「附件」，NapCat get_file 返回的路径却带真实文件名。
    # 旧行为：按「附件」判扩展名 → 空 → "不支持的文件类型: .(无扩展名)"（silent 下只进日志）。
    # 新行为：用 napcat_path 的 basename 回填，入库名与扩展名都正确。
    real_dir = tempfile.mkdtemp(prefix="fr-backfill-")
    real_path = os.path.join(real_dir, "飞天显卡呜呜转神教_白话版.txt")
    with open(real_path, "w", encoding="utf-8") as fh:
        fh.write("回填测试内容：显卡转神教，白话版第一段。")
    orig_resolve = plugin._resolve_via_napcat
    plugin._resolve_via_napcat = lambda fdata: (None, real_path)  # noqa: ARG005
    # v1.4.0 修正：1i/1i2/1i3 用例把 ctx.llm.embed 换成恒失败的 _dead_embed，
    # 并在重试成功后 `del plugin.__dict__["_embed"]` 恢复类方法——本用例要真的入库，
    # 必须重新装上可用的伪 embedding（否则会在取字节之后才失败，报错误导）。
    plugin.ctx.llm.embed = _orig_llm_embed
    plugin._embed = _fake_embed_async
    # v1.4.0 修正：1g/1h 用例把 napcat.enabled 置为 False 后没有恢复，而本用例走的是
    # 「降级文本 + message_id 回溯」路径，未启用 NapCat 会在取字节前就被拒。
    # 这是测试内状态泄漏（此前被装饰器白名单的 assert 提前中断掩盖，一直没跑到这里）。
    plugin.config.napcat.enabled = True
    sent_before = len(runner.host.sent_messages)
    await plugin._handle_file(
        session_id="backfill-session",
        conversation_id="backfill-session",
        stream_id="backfill-session",
        fdata={"name": "附件", "napcat_message_id": "1000000001"},
    )
    await asyncio.sleep(0.05)
    backfill_replies = [
        str(m.get("text", ""))
        for m in runner.host.sent_messages[sent_before:]
        if m.get("capability") == "send.text" and str(m.get("stream_id")) == "backfill-session"
    ]
    assert not any("无扩展名" in r or "不支持的文件类型" in r for r in backfill_replies), (
        f"文件名回填后不应再报扩展名错误: {backfill_replies}"
    )
    vs_backfill = plugin._store._sessions.get(("backfill-session", "backfill-session"))
    assert vs_backfill is not None, "回填后应正常入库"
    assert "飞天显卡呜呜转神教_白话版.txt" in vs_backfill.files, (
        f"入库名应为 NapCat 返回的真实文件名: {list(vs_backfill.files)}"
    )
    plugin._resolve_via_napcat = orig_resolve
    shutil.rmtree(real_dir, ignore_errors=True)
    print("[PASS] 文件名回填（占位名「附件」→ NapCat 真实文件名，扩展名不再丢失）")

    # 1j. embedding 拆批（v1.0.13）：大批量文本按 embed_batch_size 拆分调用，结果正确拼接
    # 真机 15:38 日志教训：38996 字节 docx ≈ 78 块整把一次 RPC 超 30s 上限（与拥塞无关）。
    if "_embed" in plugin.__dict__:
        del plugin.__dict__["_embed"]
    batch_sizes: list[int] = []

    async def _batch_recording_embed(*args, **kwargs):
        texts = kwargs.get("texts") or ([kwargs["text"]] if kwargs.get("text") else args[0] if args else [])
        batch_sizes.append(len(texts))
        return _fake_embed(texts)

    plugin.ctx.llm.embed = _batch_recording_embed
    plugin.config.reader.embed_batch_size = 4
    plugin.config.reader.embed_concurrency = 1  # 1j 用串行断言批顺序；并发行为在 1j3 验证
    big_texts = [f"拆批测试文本第{i}号" for i in range(10)]  # 10 条 → 4+4+2 三批
    result = await plugin._embed(big_texts)
    assert batch_sizes == [4, 4, 2], f"应拆成 4+4+2 三批，实际 {batch_sizes}"
    merged = result["results"] if isinstance(result, dict) and "results" in result else None
    if merged is None and isinstance(result, list):
        merged = result
    assert merged is not None and len(merged) == 10, f"合并后应有 10 条向量: {type(result)}"
    print(f"[PASS] embedding 拆批调用（10 条拆成 {[f'{b}条' for b in batch_sizes]}，合并 10 条向量）")

    # 1j2. 拆批中某批失败 → 整单返回空（不拼残缺向量）
    batch_sizes.clear()
    plugin.config.reader.embed_batch_size = 3
    plugin.config.reader.embed_concurrency = 1  # 与 1j 同为串行路径
    fail_calls: list[str] = []

    async def _batch_partial_fail(*args, **kwargs):
        texts = kwargs.get("texts") or ([kwargs["text"]] if kwargs.get("text") else args[0] if args else [])
        # 按"批内容"而非调用次数区分：batch_size=3 + 输入 a..f → 第 1 批 a/b/c、第 2 批 d/e/f。
        # 第 2 批的全部调用（含 _embed_once 内部那 1 次重试）都必须失败。
        # 【修正】这里原来写的是 `if len(texts) <= 3 and batch_seq["n"] >= 1`，
        # 而 batch_seq 从未定义 —— 首次调用即抛 NameError，导致第 1 批就失败、
        # 整单返回空，断言 result == {} 于是"因错误原因通过"，实际根本没验证到
        # "第 2 批失败"这个场景。下面用 calls 列表反向锁死模拟真的按预期被调用过。
        fail_calls.append(texts[0] if texts else "?")
        if texts and texts[0] == "d":
            raise TimeoutError("[E_TIMEOUT] 第 2 批超时")
        return _fake_embed(texts)

    plugin.ctx.llm.embed = _batch_partial_fail
    result = await plugin._embed(["a", "b", "c", "d", "e", "f"])  # 2 批，第 2 批失败
    # 第 2 批失败会触发 _embed_once 内部重试（2 次调用全失败），最终整单返回空
    assert result == {}, f"某批失败应整单返回空: {type(result)}"
    assert fail_calls == ["a", "d", "d"], (
        f"应为 第1批1次 + 第2批重试2次，实际 {fail_calls}（模拟未按预期生效=用例假通过）"
    )
    print("[PASS] 拆批部分失败整单返回空（不拼残缺向量，第 2 批重试全失败）")
    plugin.config.reader.embed_batch_size = 16
    plugin.ctx.llm.embed = _orig_llm_embed

    # 1j3. 并发拆批（v1.0.18 C2）：embed_concurrency=2 时多批并行且按原批序拼回
    if "_embed" in plugin.__dict__:
        del plugin.__dict__["_embed"]
    conc_calls: list[tuple[float, int]] = []  # (开始时刻, 批大小)

    async def _slow_batch_embed(*args, **kwargs):
        texts = kwargs.get("texts") or ([kwargs["text"]] if kwargs.get("text") else args[0] if args else [])
        conc_calls.append((asyncio.get_event_loop().time(), len(texts)))
        await asyncio.sleep(0.15)  # 模拟 RPC 延迟，给并发交错留空间
        return _fake_embed(texts)

    plugin.ctx.llm.embed = _slow_batch_embed
    plugin.config.reader.embed_batch_size = 4
    plugin.config.reader.embed_concurrency = 2
    t0 = asyncio.get_event_loop().time()
    result = await plugin._embed([f"并发测试{i}" for i in range(12)])  # 3 批，并发 2
    elapsed = asyncio.get_event_loop().time() - t0
    assert sorted(x[1] for x in conc_calls) == [4, 4, 4], f"应拆成三批 4 条: {conc_calls}"
    # 串行 3 批 × 0.15s = 0.45s；并发 2 → 理论 ~0.3s，给余量判 < 0.42s
    assert elapsed < 0.42, f"并发 2 应回缩耗时（实测 {elapsed:.2f}s，串行约 0.45s）"
    merged = result["results"] if isinstance(result, dict) and "results" in result else result
    assert len(merged) == 12, f"并发后应拼回 12 条向量: {type(result)}"
    # 向量与文本对齐验证：results 每项含 embedding 键（fake 形态），条目数与请求一致
    assert all(isinstance(v, dict) and "embedding" in v for v in merged), "并发拼接应保持 results 条目结构"
    print(f"[PASS] 并发拆批（3 批并发 2，{elapsed:.2f}s < 串行 0.45s，12 条向量按批序拼回）")

    # 1j4. 并发批失败：任一批失败整单返回空
    conc_calls.clear()

    async def _conc_partial_fail(*args, **kwargs):
        texts = kwargs.get("texts") or ([kwargs["text"]] if kwargs.get("text") else args[0] if args else [])
        if len(texts) <= 4 and "并发失败" in (texts[0] or ""):
            raise TimeoutError("[E_TIMEOUT] 并发批超时")
        return _fake_embed(texts)

    plugin.ctx.llm.embed = _conc_partial_fail
    result = await plugin._embed(["并发失败a", "b", "c", "d", "e", "f", "g", "h"])  # 2 批，首批失败
    assert result == {}, f"并发批失败应整单返回空: {type(result)}"
    print("[PASS] 并发批失败整单返回空（防残缺向量）")

    # 1j5. 查询 embedding 超时分层（v1.0.18 C2）：query_mode 单次调用 + wait_for，不重试
    q_calls = {"n": 0}

    async def _slow_query_embed(*args, **kwargs):
        q_calls["n"] += 1
        await asyncio.sleep(5.0)  # 远超 1s 超时
        return _fake_embed(["x"])

    plugin.ctx.llm.embed = _slow_query_embed
    plugin.config.reader.query_embed_timeout = 1.0
    tq0 = asyncio.get_event_loop().time()
    qvec = await plugin._embed_query("这句查询会超时")
    q_elapsed = asyncio.get_event_loop().time() - tq0
    assert qvec is None, f"超时应返回 None（上层降级概要）: {type(qvec)}"
    assert q_elapsed < 2.0, f"超时应立即放弃（实测 {q_elapsed:.2f}s）"
    assert q_calls["n"] == 1, f"查询路径不重试，应只调 1 次，实际 {q_calls['n']}"
    print(f"[PASS] 查询 embedding 超时分层（{q_elapsed:.2f}s 放弃、不重试，降级概要兜底）")
    plugin.config.reader.query_embed_timeout = 8.0
    plugin.ctx.llm.embed = _orig_llm_embed

    # 2. 直调注入 hook（覆盖配置访问路径）
    items = [
        {
            "item_type": "UserMessageItem",
            "meta": {"item_id": "u1", "logical_turn_id": None, "timestamp": "2026-09-02T10:00:00"},
            "parts": [{"type": "text", "text": "苹果有什么营养？"}],
        }
    ]

    # 2a. 全文直注（v1.0.14）：小文件全文 ≤ 阈值 → 不检索、不调查询 embedding，全文注入
    plugin._store._sessions.pop(("inject-session", "inject-session"), None)
    plugin.config.reader.direct_inject_max_chars = 6000
    vs_inject = plugin._store.get_or_create(
        "inject-session", "inject-session", plugin._embed,
        plugin.config.reader.chunk_size, plugin.config.reader.chunk_overlap,
        plugin.config.reader.retrieve_top_k,
    )
    small_doc = "苹果富含维生素C和膳食纤维，有助于消化。香蕉含钾丰富。"
    # 直接构造 FileEntry（FakeHost 的 llm.embed 是空模拟拿不到向量，
    # 直注入库测试只需要 chunks 全文，向量留空即可——直注路径不检索不用向量）
    from vector_store import FileEntry as _FileEntry

    vs_inject.files["营养笔记.txt"] = _FileEntry(
        file_name="营养笔记.txt",
        chunks=[small_doc],
        vectors=[],
    )

    # 拦截 llm.embed：直注路径不应触发任何 embedding 调用
    _orig_llm_embed_2 = plugin.ctx.llm.embed
    inject_embed_calls = {"n": 0}

    async def _counting_embed(*args, **kwargs):
        inject_embed_calls["n"] += 1
        return _fake_embed((kwargs.get("texts") or args[0]) if args or kwargs.get("texts") else [])

    plugin.ctx.llm.embed = _counting_embed
    result = await plugin.inject_file_context(
        session_id="inject-session", items=items, item_schema_version=1, task_name="replyer"
    )
    assert result.get("action") == "continue", f"直注应返回 continue: {result}"
    assert "modified_kwargs" in result, f"直注应携带注入内容: {result}"
    injected = " ".join(
        p.get("text", "")
        for it in result["modified_kwargs"]["items"]
        if isinstance(it, dict)
        for p in (it.get("parts") or [])
        if isinstance(p, dict)
    )
    # v1.3.0：注入文案去机器味，改成事实式开头 + 「全文：」前缀
    assert "以下是本会话已读过的文件内容" in injected, f"注入文本应有事实式开头: {injected[:120]}"
    assert "全文：" in injected, f"直注路径应标「全文：」: {injected[:120]}"
    assert "苹果富含维生素C" in injected, f"注入文本应包含文件全文: {injected[:200]}"
    assert inject_embed_calls["n"] == 0, f"直注路径不应调用 embedding，实际 {inject_embed_calls['n']} 次"
    print("[PASS] 全文直注：小文件全文注入（零 embedding 调用，全文完整可见）")

    # 2a1b. Planner 公告（v1.3.2）：真机 11-02 21:39 故障复现——
    # 全文只注入 replyer，Planner 看不到就判定「模型没读到却编了标题」并触发撤回。
    # 公告必须是「一句话 + 文件名 + 字数」，且**不含正文**（正文只在 replyer 注，省 token）。
    planner_items = [
        {
            "item_type": "UserMessageItem",
            "meta": {"item_id": "u-planner", "logical_turn_id": None, "timestamp": "2026-11-02T21:39:00"},
            "parts": [{"type": "text", "text": "你看看能不能看到内容"}],
        }
    ]
    planner_result = await plugin.announce_file_context(
        session_id="inject-session", items=planner_items, item_schema_version=1
    )
    assert planner_result.get("action") == "continue", planner_result
    assert "modified_kwargs" in planner_result, f"应注入公告: {planner_result}"
    notice_items = planner_result["modified_kwargs"]["items"]
    assert len(notice_items) == len(planner_items) + 1, "应追加一条 SystemMessageItem"
    notice_meta = notice_items[-1].get("meta") or {}
    assert str(notice_meta.get("item_id", "")).startswith("file-reader:planner-notice:"), notice_meta
    notice_text = "".join(p.get("text", "") for p in notice_items[-1].get("parts") or [])
    assert "营养笔记.txt" in notice_text, f"公告应含文件名: {notice_text}"
    assert "全文会在生成回复时自动附上" in notice_text, f"小文件应告全文: {notice_text}"
    assert small_doc not in notice_text, f"公告不得注入正文（省 token）: {notice_text[:160]}"
    # 幂等：items 里已有 file-reader 前缀时不再重复注入
    again = await plugin.announce_file_context(
        session_id="inject-session", items=planner_result["modified_kwargs"]["items"], item_schema_version=1
    )
    assert "modified_kwargs" not in again, f"已注入过不应重复: {again}"
    print("[PASS] Planner 公告：一句话同步文件状态，不重复注入、不含正文")

    # 2a2. 超阈值回落检索：全文合计 > 阈值 → 走原 RAG 检索路径（embedding 被调用）
    plugin.config.reader.direct_inject_max_chars = 10  # 故意设极小值迫使回落
    result = await plugin.inject_file_context(
        session_id="inject-session", items=items, item_schema_version=1, task_name="replyer"
    )
    assert result.get("action") == "continue", f"回落检索应返回 continue: {result}"
    if "modified_kwargs" in result:
        fallback_text = " ".join(
            p.get("text", "")
            for it in result["modified_kwargs"]["items"]
            if isinstance(it, dict)
            for p in (it.get("parts") or [])
            if isinstance(p, dict)
        )
        assert "全文：" not in fallback_text, "回落路径不应出现直注标识"
        assert "以下是本会话已读过的文件内容" in fallback_text, f"回落路径应是检索注入: {fallback_text[:120]}"
    assert inject_embed_calls["n"] >= 1, "回落检索路径应调用 embedding（查询向量化）"
    print("[PASS] 超阈值回落 RAG 检索（触发查询 embedding，注入检索片段）")

    # 2a3. 阈值 = 0 关闭直注：始终走检索
    inject_embed_calls["n"] = 0
    plugin.config.reader.direct_inject_max_chars = 0
    await plugin.inject_file_context(
        session_id="inject-session", items=items, item_schema_version=1, task_name="replyer"
    )
    assert inject_embed_calls["n"] >= 1, "阈值 0 应关闭直注、走检索"
    print("[PASS] 阈值 0 关闭直注（始终检索）")

    # 2a4. 直注幂等：注入项已在 items 里（v1.3.0 靠 item_id 前缀，正文标记只用于
    # 识别「工具已给过内容」）→ 跳过不重复注入
    plugin.config.reader.direct_inject_max_chars = 6000
    marked_items = list(items) + [
        {
            "item_type": "SystemMessageItem",
            "meta": {"item_id": "s1", "logical_turn_id": None, "timestamp": "2026-09-02T10:00:01"},
            "parts": [{"type": "text", "text": "【文件检索】已注入过"}],
        }
    ]
    result = await plugin.inject_file_context(
        session_id="inject-session", items=marked_items, item_schema_version=1, task_name="replyer"
    )
    assert result == {"action": "continue"}, f"幂等应直接 continue 不带注入: {result}"
    print("[PASS] 直注幂等标记（不重复注入）")

    # 2a5. search_file 工具同步直注：小文件返回全文
    tool_res = await plugin.search_file(query="苹果", session_id="inject-session")
    assert "全文" in tool_res.get("content", ""), f"search_file 小文件应返回全文: {tool_res}"
    assert "苹果富含维生素C" in tool_res["content"], "search_file 全文应包含文件内容"
    print("[PASS] search_file 小文件直注（工具返回全文）")

    # 2a6. search_file 会话兜底（v1.0.15）：真机 18:51 日志——Planner 传 session_id=''
    # 或干脆不传，文件明明已入库却三次误报「没有文件」。现在应自动定位最近入库会话。
    from vector_store import FileEntry as _FE2

    # 不传 session_id（LLM 真机形态：参数缺失）→ 兜底命中 inject-session
    # v1.2.1 起兜底收紧为"仅当全局只有一个会话存有文件才回退"（2a6b 验证拒绝路径）。
    # 共享 runner 此前用例已往库里写入多个会话的文件——那正是旧行为会发生
    # 跨会话串扰的现场。这里临时把库隔离成只有 inject-session 再验证单会话兜底。
    _saved_for_fb = dict(plugin._store._sessions)
    plugin._store._sessions.clear()
    plugin._store._sessions[("inject-session", "inject-session")] = vs_inject
    res_noid = await plugin.search_file(query="苹果")
    assert "全文" in res_noid.get("content", ""), f"空 session_id 应兜底命中: {res_noid}"
    assert "inject-session" in res_noid["content"], f"返回应携带实际会话 ID: {res_noid['content'][:120]}"
    # 传了错误 session_id（该会话无文件）→ **不回退**（v1.10.0 D11 会话隔离修复）
    # 旧行为是回退到最近入库会话，真机 11-26 21:39 就是这么把另一会话的 mp3 转写
    # 当成"本次文件内容"塞给模型的。现在按「归属是否已知」二分：session_id 有值即已知，
    # 已知且该会话无文件 → 明确拒绝并说明，绝不跨会话取内容。
    res_wrong = await plugin.search_file(query="苹果", session_id="not-exist-session")
    assert "全文" not in res_wrong.get("content", ""), (
        f"错误 session_id 不得回退到其他会话: {res_wrong}"
    )
    assert "苹果富含维生素C" not in res_wrong.get("content", ""), (
        "拒绝回退时不得泄露其他会话的文件正文"
    )
    assert "会话隔离" in res_wrong.get("content", "") or "没有已入库" in str(res_wrong.get("content", "")), (
        f"应给出可理解的原因，实际: {res_wrong}"
    )
    # 显式传对的 session_id → 直接命中
    res_right = await plugin.search_file(query="苹果", session_id="inject-session")
    assert "全文" in res_right.get("content", ""), f"显式命中不应受影响: {res_right}"
    # 恢复共享库，交给 2a6b 做多会话歧义断言
    plugin._store._sessions.clear()
    plugin._store._sessions.update(_saved_for_fb)
    # 库完全为空时仍应如实报告
    saved_sessions = dict(plugin._store._sessions)
    plugin._store._sessions.clear()
    res_empty = await plugin.search_file(query="苹果")
    plugin._store._sessions.update(saved_sessions)
    plugin._store.drop("inject-session")
    assert "还没有已入库的文件" in res_empty.get("content", ""), f"空库应如实报告: {res_empty}"
    print("[PASS] search_file 会话兜底（空 session_id 单会话定位；错 session_id 拒绝回退；空库如实报告）")

    # 2a6b. 跨会话兜底收紧（v1.2.1 review 隐私项）：**多个**会话都有文件时，
    #     未指明/指错 session_id 一律拒绝兜底——旧版回退"最近入库会话"，
    #     多群场景等于把 A 会话上传的文件正文塞进 B 会话的 LLM 上下文，
    #     且真机日志证明 Planner 确实经常不传 session_id。fail-closed：宁可
    #     如实报告并提示补传 session_id，不猜。
    vs_priv_b = plugin._store.get_or_create(
        "priv-session-b", "priv-session-b", plugin._embed,
        plugin.config.reader.chunk_size, plugin.config.reader.chunk_overlap,
        plugin.config.reader.retrieve_top_k,
    )
    vs_priv_b.files["B会话文件.txt"] = _FE2(
        file_name="B会话文件.txt",
        chunks=["这是 B 会话独有的隐私内容，绝不能出现在别的会话里。"],
        vectors=[],
    )
    # 重建 A 会话（2a6 结尾把它 drop 了）→ 现在两个会话都有文件，兜底有歧义
    vs_priv_a = plugin._store.get_or_create(
        "inject-session", "inject-session", plugin._embed,
        plugin.config.reader.chunk_size, plugin.config.reader.chunk_overlap,
        plugin.config.reader.retrieve_top_k,
    )
    vs_priv_a.files["A会话文件.txt"] = _FE2(
        file_name="A会话文件.txt",
        chunks=["这是 A 会话的文件内容。"],
        vectors=[],
    )
    res_ambig = await plugin.search_file(query="隐私内容")  # 不传 session_id（LLM 真机形态）
    assert "无法确定" in res_ambig.get("content", ""), f"多会话 + 空 session_id 应拒绝兜底: {res_ambig}"
    assert "B 会话独有的隐私内容" not in res_ambig.get("content", ""), "拒绝兜底时不得泄露任何会话内容"
    res_ambig2 = await plugin.search_file(query="隐私内容", session_id="totally-other-session")
    assert "没有已入库的文件" in res_ambig2.get("content", ""), (
        f"多会话 + 错 session_id 应拒绝并说明，实际: {res_ambig2}"
    )
    assert "B 会话独有的隐私内容" not in res_ambig2.get("content", ""), (
        "错 session_id 拒绝时不得泄露其他会话内容"
    )
    # 显式传对 → 各自命中各自会话（能力没有一起被砍掉）
    res_a = await plugin.search_file(query="A 会话的文件", session_id="inject-session")
    assert "这是 A 会话的文件内容" in res_a.get("content", ""), f"显式 A 会话 sid 应命中 A: {res_a}"
    res_b = await plugin.search_file(query="隐私内容", session_id="priv-session-b")
    assert "B 会话独有的隐私内容" in res_b.get("content", ""), f"显式 B 会话 sid 应命中 B: {res_b}"

    # 2a4b. v1.3.3：宿主注入 stream_id/chat_id 时不再算「歧义」。
    # 真机 21:53 日志：search_file 只收到 {'query': ...}（模型不传 session_id），
    # 插件因此回退到「唯一有文件的会话」；一旦群聊也有文件就会 fail-closed 拒检。
    # Host 1.3.x 的 _build_tool_context_payload 会补 stream_id/chat_id，插件接住即可。
    res_host_a = await plugin.search_file(
        query="A 会话的文件", stream_id="inject-session", chat_id="inject-session"
    )
    assert "这是 A 会话的文件内容" in res_host_a.get("content", ""), (
        f"宿主注入 stream_id 应命中 A 会话: {res_host_a}"
    )
    res_host_b = await plugin.search_file(query="隐私内容", stream_id="priv-session-b")
    assert "B 会话独有的隐私内容" in res_host_b.get("content", ""), (
        f"宿主注入 stream_id 应命中 B 会话: {res_host_b}"
    )
    assert "这是 A 会话的文件内容" not in res_host_b.get("content", ""), (
        "注入 stream_id=B 时不得串到 A 会话"
    )
    # v2.0.1（安全审计）：宿主注入的 stream_id 是权威会话，模型传入的 session_id
    # 必须被忽略——旧版「显式意图优先」会让模型跨会话读取其他私聊/群文件。
    res_runtime_wins = await plugin.search_file(
        query="隐私内容", session_id="inject-session", stream_id="priv-session-b"
    )
    assert "B 会话独有的隐私内容" in res_runtime_wins.get("content", ""), (
        f"宿主注入 stream_id 应强制生效: {res_runtime_wins}"
    )
    assert "这是 A 会话的文件内容" not in res_runtime_wins.get("content", ""), (
        f"模型传入的 session_id 不得覆盖宿主注入的当前会话: {res_runtime_wins}"
    )
    # 宿主注入的会话没有文件、模型却硬传了另一个有文件的会话 → 仍只认宿主当前会话，不得跨会话命中
    plugin._store.drop("priv-session-b")
    res_no_cross = await plugin.search_file(
        query="隐私内容", session_id="inject-session", stream_id="priv-session-b"
    )
    assert "这是 A 会话的文件内容" not in res_no_cross.get("content", ""), (
        f"当前会话无文件时也不得按模型传入的 session_id 回退到别会话: {res_no_cross}"
    )
    # 还原 priv-session-b 供后续 2b 不受影响（2a6b 已清场前还有依赖）
    vs_priv_b_again = plugin._store.get_or_create(
        "priv-session-b", "priv-session-b", plugin._embed,
        plugin.config.reader.chunk_size, plugin.config.reader.chunk_overlap,
        plugin.config.reader.retrieve_top_k,
    )
    vs_priv_b_again.files["B会话文件.txt"] = _FE2(
        file_name="B会话文件.txt",
        chunks=["这是 B 会话独有的隐私内容，绝不能出现在别的会话里。"],
        vectors=[],
    )
    print("[PASS] search_file 接住宿主注入的 stream_id（runtime_sid 强制优先，模型 session_id 被忽略）")

    # 清场：不影响后续用例
    plugin._store.drop("priv-session-b")
    plugin._store.drop("inject-session")
    print("[PASS] search_file 跨会话兜底收紧（多会话歧义拒绝兜底、拒绝不泄露内容、显式 session_id 各自命中）")

    # ─── 2b. 大文件 LLM 概要（v1.0.17；v2.0.0 起始终异步生成、summary_await_on_inject 已删） ───
    # FakeHost 的 llm.generate 未模拟能力返回 {"success": True}（无 response 字段），
    # 概要用例需要可控 fake：直接替换 plugin.ctx.llm.generate
    plugin._store._sessions.pop(("summary-session", "summary-session"), None)
    plugin.config.reader.direct_inject_max_chars = 6000
    vs_sum = plugin._store.get_or_create(
        "summary-session", "summary-session", plugin._embed,
        plugin.config.reader.chunk_size, plugin.config.reader.chunk_overlap,
        plugin.config.reader.retrieve_top_k,
    )
    big_doc = "这是一份长篇评测文章。" * 900  # 6300 字 > 阈值 6000，走检索路径
    vs_sum.files["长评测.txt"] = _FE2(
        file_name="长评测.txt",
        chunks=[big_doc],
        vectors=[],
    )

    # v1.3.0：检索改为「向量 + 词法 RRF」后，仅有概要、检索无命中时不再注入
    # （旧版会用概要顶上，等于给模型一份无法引用的内容）。这里让词法索引认识
    # 这个文件，检索真实命中，从而验证「概要 + 片段」一起注入。
    vs_sum._lexical.add("长评测.txt", [big_doc])

    _orig_llm_generate = plugin.ctx.llm.generate
    gen_calls: list[dict] = []

    async def _good_generate(**kwargs):
        gen_calls.append(dict(kwargs))
        return {"success": True, "response": "本文评测了多款产品，分为三个部分。", "model": "fake"}

    plugin.ctx.llm.generate = _good_generate
    # v2.0.0：概要始终异步——先驱动后台任务跑完（等价旧同步路径的「首问即带概要」）
    plugin._ensure_summary_async(vs_sum.files["长评测.txt"], "summary-session", "summary-session")
    await asyncio.gather(*list(plugin._bg_tasks), return_exceptions=True)
    items_sum = [
        {
            "item_type": "UserMessageItem",
            "meta": {"item_id": "u1", "logical_turn_id": None, "timestamp": "2026-09-02T10:00:00"},
            "parts": [{"type": "text", "text": "这份长评测讲了什么？"}],
        }
    ]
    result = await plugin.inject_file_context(
        session_id="summary-session", items=items_sum, item_schema_version=1, task_name="replyer"
    )
    assert result.get("action") == "continue" and "modified_kwargs" in result, f"概要注入应携带内容: {result}"
    sum_injected = " ".join(
        p.get("text", "")
        for it in result["modified_kwargs"]["items"]
        if isinstance(it, dict)
        for p in (it.get("parts") or [])
        if isinstance(p, dict)
    )
    assert "《长评测.txt》概要" in sum_injected, f"注入应含概要标题: {sum_injected[:200]}"
    assert "本文评测了多款产品" in sum_injected, "注入应含概要正文"
    assert len(gen_calls) == 1, f"概要应只生成一次（缓存后跳过），实际 {len(gen_calls)} 次"
    assert gen_calls[0].get("max_tokens") == max(
        int(plugin.config.reader.summary_max_chars) * 2, 1200
    ), f"max_tokens 应为字数的 2 倍且不低于 1200（思考预算）：{gen_calls[0]}"
    print("[PASS] 大文件概要生成并注入（概要在检索片段前，缓存后不重复生成）")

    # 2b1. 二次注入命中缓存：不再调 generate，概要仍注入
    gen_calls.clear()
    result = await plugin.inject_file_context(
        session_id="summary-session", items=list(items_sum), item_schema_version=1, task_name="replyer"
    )
    assert len(gen_calls) == 0, f"已有概要应直接复用缓存: {len(gen_calls)}"
    assert "《长评测.txt》概要" in " ".join(
        p.get("text", "")
        for it in result["modified_kwargs"]["items"]
        if isinstance(it, dict)
        for p in (it.get("parts") or [])
        if isinstance(p, dict)
    ), "二次注入应仍含概要"
    print("[PASS] 概要缓存复用（二次注入零 LLM 调用）")

    # 2b2. generate 失败 → 静默降级：summary 为空、检索注入不受影响
    #     注意：FakeHost 拿不到真向量，检索要有结果必须给 entry 填充 fake 向量——
    #     用 _fake_embed 对「分块后的文本」生成向量并按块对齐填充。
    plugin._inject_memo.clear()  # 场景切换：清掉 2b 主用例的注入缓存（文件未变、问题相同会命中 memo）
    vs_sum.files["长评测.txt"].summary = ""
    _chunker = RecursiveCharacterChunker(
        plugin.config.reader.chunk_size, plugin.config.reader.chunk_overlap
    )
    _chunked = _chunker.chunk(big_doc)
    vs_sum.files["长评测.txt"].chunks = _chunked
    vs_sum.files["长评测.txt"].vectors = [
        _fake_embed([c])["results"][0]["embedding"] for c in _chunked
    ]
    gen_calls.clear()

    async def _fail_generate(**kwargs):
        gen_calls.append(dict(kwargs))
        return {"success": False, "response": "", "model": "fake"}

    plugin.ctx.llm.generate = _fail_generate
    result = await plugin.inject_file_context(
        session_id="summary-session", items=list(items_sum), item_schema_version=1, task_name="replyer"
    )
    assert result.get("action") == "continue" and "modified_kwargs" in result, "生成失败应静默降级、检索照常"
    fail_injected = " ".join(
        p.get("text", "")
        for it in result["modified_kwargs"]["items"]
        if isinstance(it, dict)
        for p in (it.get("parts") or [])
        if isinstance(p, dict)
    )
    assert "《长评测.txt》概要" not in fail_injected, "失败后不应注入概要块"
    assert "长篇评测" in fail_injected or "检索" in fail_injected, f"应仍有检索片段: {fail_injected[:200]}"
    print("[PASS] 概要生成失败静默降级（检索注入不受影响）")

    # 2b3. 查询 embedding 失败但有概要 → 概要兜底注入
    plugin._inject_memo.clear()  # 场景切换：清掉 2b2 的注入缓存
    vs_sum.files["长评测.txt"].summary = "本文评测了多款产品，分为三个部分。"
    # v1.3.0：概要兜底只在「两路检索都不可用」时触发——embedding 挂了但词法还能命中，
    # 就该走纯词法（这是本次新增的收益）。这里把词法索引标为停用，模拟超限/不可用。
    vs_sum._lexical._disabled = True
    _dead_query_embed_calls = {"n": 0}

    async def _dead_query_embed(*args, **kwargs):
        _dead_query_embed_calls["n"] += 1
        raise TimeoutError("[E_TIMEOUT] 查询 embedding 超时")

    plugin.ctx.llm.embed = _dead_query_embed
    plugin.ctx.llm.generate = _good_generate
    result = await plugin.inject_file_context(
        session_id="summary-session", items=list(items_sum), item_schema_version=1, task_name="replyer"
    )
    assert _dead_query_embed_calls["n"] >= 1, "查询 embedding 应被调用且失败"
    assert result.get("action") == "continue" and "modified_kwargs" in result, f"有概要应兜底注入: {result}"
    dead_injected = " ".join(
        p.get("text", "")
        for it in result["modified_kwargs"]["items"]
        if isinstance(it, dict)
        for p in (it.get("parts") or [])
        if isinstance(p, dict)
    )
    assert "已读过的文件概要" in dead_injected, f"应走概要兜底文案: {dead_injected[:150]}"
    assert "本文评测了多款产品" in dead_injected, "兜底注入应含概要正文"
    vs_sum._lexical._disabled = False  # 恢复，避免影响后续用例
    print("[PASS] 查询 embedding 失败时概要兜底注入（大文件仍可见）")

    # 2b4. 小文件（阈值内）不生成概要：直注路径不触发 _ensure_summary
    _orig_llm_embed_2_restore = plugin.ctx.llm.embed
    plugin.ctx.llm.embed = _counting_embed  # 恢复计数 embed（可用的 fake）
    plugin.config.reader.direct_inject_max_chars = 6000
    plugin._store._sessions.pop(("tiny-session", "tiny-session"), None)
    vs_tiny = plugin._store.get_or_create(
        "tiny-session", "tiny-session", plugin._embed,
        plugin.config.reader.chunk_size, plugin.config.reader.chunk_overlap,
        plugin.config.reader.retrieve_top_k,
    )
    vs_tiny.files["便签.txt"] = _FE2(file_name="便签.txt", chunks=["只有一行字。"], vectors=[])
    gen_calls.clear()
    await plugin.inject_file_context(
        session_id="tiny-session", items=list(items_sum), item_schema_version=1, task_name="replyer"
    )
    assert len(gen_calls) == 0, f"小文件直注路径不应生成概要: {len(gen_calls)}"
    assert vs_tiny.files["便签.txt"].summary == "", "小文件不应有概要"
    print("[PASS] 阈值内小文件不生成概要（直注路径零 LLM 概要调用）")

    # ─── 2b5/2b6/2b7. 概要异步化（v2.0.0 起唯一路径） ───
    # 先排空 2a2 遗留的后台概要任务（阈值调成 10 时营养笔记也变「大文件」，
    # 其后台任务持有 generate 引用，若拖到 2b5 的慢 generate 期间执行会污染计数）
    for _ in range(10):
        await asyncio.sleep(0)
    await asyncio.sleep(0.05)
    plugin._summary_pending.clear()
    plugin._summary_failed_ts.clear()
    plugin._inject_memo.clear()
    plugin._store._sessions.pop(("async-sum-session", "async-sum-session"), None)
    plugin._summary_failed_ts.clear()
    vs_asum = plugin._store.get_or_create(
        "async-sum-session", "async-sum-session", plugin._embed,
        plugin.config.reader.chunk_size, plugin.config.reader.chunk_overlap,
        plugin.config.reader.retrieve_top_k,
    )
    asum_doc = "这是一份异步概要测试文档。" * 900  # >6000 字走检索路径
    vs_asum.files["异步文档.txt"] = _FE2(
        file_name="异步文档.txt", chunks=[asum_doc], vectors=[_fake_embed([asum_doc])["results"][0]["embedding"]]
    )
    asum_gen_calls: list[dict] = []

    async def _slow_generate(**kwargs):
        # 慢生成：模拟 llm.generate 卡 3s；异步模式下 hook 不应等它
        await asyncio.sleep(3.0)
        asum_gen_calls.append(dict(kwargs))
        return {"success": True, "response": "异步概要正文。", "model": "fake"}

    plugin.ctx.llm.generate = _slow_generate
    asum_items = [
        {
            "item_type": "UserMessageItem",
            "meta": {"item_id": "u1", "logical_turn_id": None, "timestamp": "t"},
            "parts": [{"type": "text", "text": "异步文档讲了什么？"}],
        }
    ]
    # 2b5. 异步模式：注入不被慢概要阻塞，且本次注入不含概要（下次提问自然带上）
    t0 = time.perf_counter()
    r_asum = await plugin.inject_file_context(
        session_id="async-sum-session", items=list(asum_items), item_schema_version=1, task_name="replyer"
    )
    elapsed = time.perf_counter() - t0
    assert elapsed < 2.0, f"异步模式下注入不应等概要生成（卡了 {elapsed:.2f}s）"
    assert "modified_kwargs" in r_asum, f"异步模式注入应正常返回: {r_asum}"
    asum_text = " ".join(
        p.get("text", "") for it in r_asum["modified_kwargs"]["items"] if isinstance(it, dict)
        for p in (it.get("parts") or []) if isinstance(p, dict)
    )
    assert "异步概要正文" not in asum_text, "慢概要未完成时本次注入不应含概要"
    # 等后台任务完成后概要应已生成（in-flight 任务仍在跑，只是不阻塞注入）
    await asyncio.sleep(3.2)
    assert vs_asum.files["异步文档.txt"].summary == "异步概要正文。", (
        f"后台概要任务应完成: {vs_asum.files['异步文档.txt'].summary!r}"
    )
    assert len(asum_gen_calls) == 1, f"后台应恰好生成一次概要: {len(asum_gen_calls)}"
    print(f"[PASS] 概要异步化（注入 {elapsed:.2f}s 不阻塞慢概要，后台完成后下次提问可见）")

    # 2b6. in-flight 去重：概要已在后台生成中时，再次注入不重复起任务
    vs_asum.files["异步文档.txt"].summary = ""
    plugin._inject_memo.clear()
    plugin._summary_failed_ts.clear()
    asum_gen_calls.clear()
    plugin.ctx.llm.generate = _slow_generate
    await plugin.inject_file_context(
        session_id="async-sum-session", items=list(asum_items), item_schema_version=1, task_name="replyer"
    )
    await plugin.inject_file_context(
        session_id="async-sum-session", items=list(asum_items), item_schema_version=1, task_name="replyer"
    )
    await asyncio.sleep(3.2)
    assert len(asum_gen_calls) == 1, f"in-flight 去重应只生成一次: {len(asum_gen_calls)}"
    print("[PASS] 概要 in-flight 去重（后台生成中再触发注入不重复起任务）")

    # 2b7. 失败冷却：生成失败后冷却期内不再撞 llm.generate
    plugin._inject_memo.clear()
    plugin._summary_failed_ts.clear()
    vs_asum.files["异步文档.txt"].summary = ""  # 清掉 2b6 生成的概要，才能再次触发生成
    asum_gen_calls.clear()

    async def _fail_generate_slow(**kwargs):
        await asyncio.sleep(0.1)
        asum_gen_calls.append(dict(kwargs))
        return {"success": False, "response": "", "model": "fake"}

    plugin.ctx.llm.generate = _fail_generate_slow
    await plugin.inject_file_context(
        session_id="async-sum-session", items=list(asum_items), item_schema_version=1, task_name="replyer"
    )
    await asyncio.sleep(0.3)
    assert len(asum_gen_calls) == 1, f"失败应恰好调用一次: {len(asum_gen_calls)}"
    assert any("异步文档.txt" in k for k in plugin._summary_failed_ts), "失败应记录冷却时间戳"
    # 冷却期内再触发注入 → 不再调用 generate
    # 注意：step1 检索成功会写注入 memo（TTL 90s），不清掉的话 step2/step3 会被
    # memo 直接挡住（走不到 _ensure_summary），测的就不是冷却逻辑了
    plugin._inject_memo.clear()
    await plugin.inject_file_context(
        session_id="async-sum-session", items=list(asum_items), item_schema_version=1, task_name="replyer"
    )
    await asyncio.sleep(0.3)
    assert len(asum_gen_calls) == 1, f"冷却期内不应重试概要: {len(asum_gen_calls)}"
    # 清冷却 → 恢复重试
    plugin._summary_failed_ts.clear()
    plugin._inject_memo.clear()  # 同上，避免 memo 挡住本次触发
    plugin._summary_pending.clear()
    await plugin.inject_file_context(
        session_id="async-sum-session", items=list(asum_items), item_schema_version=1, task_name="replyer"
    )
    await asyncio.sleep(0.3)
    assert len(asum_gen_calls) == 2, f"冷却清除后应重新尝试: {len(asum_gen_calls)}"
    print("[PASS] 概要失败冷却（600s 内不重试，清除冷却后恢复）")

    # 清理异步概要会话（v2.0.0：概要相关配置键已删，冷却间隔固定 600s）
    plugin._summary_failed_ts.clear()
    plugin._inject_memo.clear()
    plugin._store._sessions.pop(("async-sum-session", "async-sum-session"), None)

    # ─── 2c. 注入去重缓存 / 轮数去重（v1.0.18 C3） ───
    plugin._inject_memo.clear()
    plugin._store._sessions.pop(("memo-session", "memo-session"), None)
    vs_memo = plugin._store.get_or_create(
        "memo-session", "memo-session", plugin._embed,
        plugin.config.reader.chunk_size, plugin.config.reader.chunk_overlap,
        plugin.config.reader.retrieve_top_k,
    )
    memo_doc = "这是备忘录正文，共一段。备忘录记录了今日待办事项。" * 300  # 7500 字 > 6000 阈值走检索路径
    entry_memo = _FE2(file_name="备忘录.txt", chunks=[memo_doc], vectors=[_fake_embed([memo_doc])["results"][0]["embedding"]])
    vs_memo.files["备忘录.txt"] = entry_memo
    memo_embed_calls = {"n": 0}

    async def _memo_counting_embed(*args, **kwargs):
        memo_embed_calls["n"] += 1
        return _fake_embed((kwargs.get("texts") or args[0]) if args or kwargs.get("texts") else [])

    plugin.ctx.llm.embed = _memo_counting_embed
    memo_items = [
        {
            "item_type": "UserMessageItem",
            "meta": {"item_id": "u1", "logical_turn_id": None, "timestamp": "t"},
            "parts": [{"type": "text", "text": "备忘录里有什么待办？"}],
        }
    ]
    r1 = await plugin.inject_file_context(
        session_id="memo-session", items=list(memo_items), item_schema_version=1, task_name="replyer"
    )
    assert "modified_kwargs" in r1, f"首次注入应正常: {r1}"
    n_first = memo_embed_calls["n"]
    assert n_first >= 1, "首次注入应调用查询 embedding"

    # 2c1. 同会话同问题二次触发（模拟 hook attempt / Planner+回复双触发）→ memo 命中零 embed
    r2 = await plugin.inject_file_context(
        session_id="memo-session", items=list(memo_items), item_schema_version=1, task_name="replyer"
    )
    assert memo_embed_calls["n"] == n_first, f"memo 命中应零 embedding: {memo_embed_calls['n']} vs {n_first}"
    assert "modified_kwargs" in r2, "memo 命中仍应注入内容"
    memo_text_1 = "".join(
        p.get("text", "") for it in r1["modified_kwargs"]["items"] if isinstance(it, dict)
        for p in (it.get("parts") or []) if isinstance(p, dict)
    )
    memo_text_2 = "".join(
        p.get("text", "") for it in r2["modified_kwargs"]["items"] if isinstance(it, dict)
        for p in (it.get("parts") or []) if isinstance(p, dict)
    )
    assert memo_text_1 == memo_text_2, "memo 命中应返回相同注入文本"
    print(f"[PASS] 注入去重缓存（二次同问题零 embedding，embed 调用稳定在 {memo_embed_calls['n']} 次）")

    # 2c2. 文件变动失效缓存：入库同会话新文件后再问同问题 → 重新检索
    plugin._memo_invalidate_session("memo-session")
    r3 = await plugin.inject_file_context(
        session_id="memo-session", items=list(memo_items), item_schema_version=1, task_name="replyer"
    )
    assert memo_embed_calls["n"] > n_first, "失效后应重新调用查询 embedding"
    print("[PASS] memo 失效（文件变动后重新检索）")

    # 2c3. 轮数去重：同问题重复触发，rounds 不再增加（首次注入时已 +1，120s 窗口内整轮只计一次）
    rounds_before = entry_memo.rounds
    await plugin.inject_file_context(
        session_id="memo-session", items=list(memo_items), item_schema_version=1, task_name="replyer"
    )
    await plugin.inject_file_context(
        session_id="memo-session", items=list(memo_items), item_schema_version=1, task_name="replyer"
    )
    assert entry_memo.rounds == rounds_before, (
        f"同问题多次触发 rounds 不应重复增加: {rounds_before} → {entry_memo.rounds}"
    )
    print("[PASS] 轮数去重（hook/tool/attempt 共享 120s 窗口，5 轮配额不再减半）")

    # 2c4. search_file 输出带幂等标记：hook 检测到标记即跳过重复注入
    plugin._inject_memo.clear()
    tool_out = await plugin.search_file(query="备忘录里有什么待办？", session_id="memo-session")
    assert plugin._TOOL_TEXT_MARK in tool_out.get("content", ""), (
        f"工具输出应含幂等标记: {tool_out['content'][:100]}"
    )
    # 工具返回的内容拼进 items 后，hook 应检测 marker 并跳过
    tool_items = list(memo_items) + [
        {
            "item_type": "ToolResultItem",
            "meta": {"item_id": "t1", "logical_turn_id": None, "timestamp": "t"},
            "parts": [{"type": "text", "text": tool_out["content"]}],
        }
    ]
    r4 = await plugin.inject_file_context(
        session_id="memo-session", items=tool_items, item_schema_version=1, task_name="replyer"
    )
    assert r4 == {"action": "continue"}, f"工具已返回全文/片段，hook 不应重复注入: {r4}"
    print("[PASS] search_file 带幂等标记（hook 检测到标记跳过重复注入）")

    # 清理 memo 会话
    plugin._inject_memo.clear()
    plugin._store._sessions.pop(("memo-session", "memo-session"), None)

    # 恢复环境
    plugin.ctx.llm.embed = _orig_llm_embed_2_restore
    plugin.ctx.llm.generate = _orig_llm_generate
    plugin._store.drop("summary-session")
    plugin._store.drop("tiny-session")
    plugin._store._sessions.pop(("tiny-session", "tiny-session"), None)

    plugin.ctx.llm.embed = _orig_llm_embed_2
    plugin.config.reader.direct_inject_max_chars = 6000

    result = await plugin.inject_file_context(
        session_id="test-session", items=items, item_schema_version=1, task_name="replyer"
    )
    assert result.get("action") == "continue", f"注入 hook 应返回 continue: {result}"
    print("[PASS] inject_file_context 直调（配置访问 + items 处理）")

    # 3. 直调命令（覆盖配置访问路径）
    ok, text, _level = await plugin.cmd_status(stream_id="test-session")
    assert ok and "文件读取插件状态" in text
    ok2, _t2, _l2 = await plugin.cmd_clear_file(session_id="test-session", stream_id="test-session")
    assert ok2
    print("[PASS] file_status / clear_file 命令直调")

    await plugin.on_unload()


class _FakeStreamResponse:
    """最小 httpx 响应替身：_download 只用到这几个属性。"""

    def __init__(self, status_code: int, headers: dict | None = None, body: bytes = b""):
        self.status_code = status_code
        self.headers = dict(headers or {})
        self._body = body

    @property
    def is_redirect(self) -> bool:
        return self.status_code in (301, 302, 303, 307, 308) and "location" in self.headers

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    async def aiter_bytes(self, chunk_size: int = 65536):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i : i + chunk_size]


class _FakeStreamContext:
    def __init__(self, resp: _FakeStreamResponse):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *exc):
        return False


class _FakeHttpxClient:
    """按 URL 返回预设响应的 httpx.AsyncClient 替身，并记录**实际请求过**的 URL。

    requested 是关键证据：断言"内网地址从未被请求"，而不是只看返回值。
    """

    def __init__(self, routes: dict[str, _FakeStreamResponse]):
        self.routes = routes
        self.requested: list[str] = []
        # v1.2.1：记录最后一次 stream() 的 kwargs（headers/extensions），
        # 供连接钉定用例断言 Host 头保留原主机名、https 带 sni_hostname
        self.last_kwargs: dict = {}

    def stream(self, method: str, url: str, **kwargs):
        self.requested.append(url)
        self.last_kwargs = dict(kwargs)
        return _FakeStreamContext(self.routes.get(url, _FakeStreamResponse(404)))

    async def aclose(self) -> None:
        return None


async def _test_download_guard() -> None:
    """URL 下载校验层（v1.2.0 SSRF 防护）——纯函数级用例。

    威胁模型：待下载 URL 来自消息正文。适配器把 file 段降级成
    `[文件] x.docx，大小: 9547，链接: <URL>`，`_parse_file_hints` 再把 URL 抠出来，
    也就是 URL 由发消息的人完全控制。下面每一条都是"群里任何人都能发出来的写法"。
    """
    import plugin as plugin_mod

    # 3a. 域名后缀匹配必须边界安全
    assert plugin_mod.host_in_allowlist("tjc-download.ftn.qq.com", ["ftn.qq.com"])
    assert plugin_mod.host_in_allowlist("ftn.qq.com", ["ftn.qq.com"])
    assert not plugin_mod.host_in_allowlist("eviltfn.qq.com", ["ftn.qq.com"]), "后缀绕过必须被拒"
    assert not plugin_mod.host_in_allowlist("ftn.qq.com.evil.com", ["ftn.qq.com"])
    assert not plugin_mod.host_in_allowlist("", ["ftn.qq.com"])
    # 用户把条目填成整条 URL / 带端口 / 带点，也要能用
    assert plugin_mod.host_in_allowlist("ftn.qq.com", ["https://ftn.qq.com:443/path"])
    assert plugin_mod.host_in_allowlist("a.ftn.qq.com", [".ftn.qq.com"])
    print("[PASS] 下载白名单后缀匹配（边界安全：eviltfn.qq.com / ftn.qq.com.evil.com 均不放行）")

    # 3b. 白名单解析
    assert plugin_mod.parse_allowed_hosts("a.com, b.com;c.com\nd.com") == ["a.com", "b.com", "c.com", "d.com"]
    assert plugin_mod.parse_allowed_hosts(["a.com", "a.com", " b.com "]) == ["a.com", "b.com"]
    assert plugin_mod.parse_allowed_hosts("") == [] and plugin_mod.parse_allowed_hosts(None) == []
    print("[PASS] 下载白名单解析（逗号/分号/换行/列表，去重去空）")

    # 3c. 公网判定
    for ip in (
        "127.0.0.1", "127.1.2.3", "10.0.0.1", "172.16.5.5", "192.168.1.1",
        "169.254.169.254", "0.0.0.0", "224.0.0.1",
        "::1", "fe80::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1",
    ):
        assert not plugin_mod.is_public_ip(ip), f"{ip} 不应判为公网"
    assert plugin_mod.is_public_ip("8.8.8.8")
    assert plugin_mod.is_public_ip("93.184.216.34")
    assert not plugin_mod.is_public_ip("not-an-ip")
    print("[PASS] 公网地址判定（回环/私网/链路本地/云元数据/IPv4-mapped 全部拒绝）")

    # 3d. 拒绝矩阵：reviewer 报告的那两条 URL 正在其中
    allowed = plugin_mod.DEFAULT_DOWNLOAD_HOSTS.split(",")
    rejected: list[tuple[str, str]] = [
        ("http://127.0.0.1:3001/x", "host_not_allowed"),
        ("http://169.254.169.254/latest/meta-data/", "host_not_allowed"),
        ("http://[::1]/x", "host_not_allowed"),
        ("http://2130706433/", "host_not_allowed"),
        ("http://0x7f000001/", "host_not_allowed"),
        ("http://127.1/", "host_not_allowed"),
        ("http://192.168.1.1/x", "host_not_allowed"),
        ("http://10.0.0.5/admin", "host_not_allowed"),
        ("http://localhost:3001/x", "host_not_allowed"),
        ("http://attacker.example/x", "host_not_allowed"),
        ("file:///etc/passwd", "bad_scheme"),
        ("ftp://ftn.qq.com/x", "bad_scheme"),
        ("http://user:pw@ftn.qq.com/x", "userinfo_not_allowed"),
        ("", "empty_url"),
    ]
    for url, reason in rejected:
        try:
            plugin_mod.validate_download_target(url, policy="whitelist", allowed_hosts=allowed)
            raise AssertionError(f"{url!r} 应被拒绝（预期 {reason}）")
        except plugin_mod._UrlRejectedError as e:
            assert e.reason == reason, f"{url!r} 拒绝原因应 {reason}，实际 {e.reason}"
    print(f"[PASS] 拒绝矩阵：{len(rejected)} 条内网/元数据/非白名单 URL 全部拦下")

    # 3e. 关键一条：白名单域名 + DNS 解析到内网 → 必须拒绝
    #     只比对域名字符串是挡不住这种攻击的（攻击者自控 DNS 即可把请求引回内网），
    #     所以校验必须落在"解析结果"上。resolver 注入让这条用例脱机可跑。
    def _resolver_to(ip: str):
        return lambda host, port: [ip]

    for bad_ip in ("127.0.0.1", "169.254.169.254", "10.1.2.3", "::1"):
        try:
            plugin_mod.validate_download_target(
                "https://tjc-download.ftn.qq.com/ftn_handler/x?fname=a",
                policy="whitelist",
                allowed_hosts=allowed,
                resolver=_resolver_to(bad_ip),
            )
            raise AssertionError(f"白名单域名解析到 {bad_ip} 应被拒绝")
        except plugin_mod._UrlRejectedError as e:
            assert e.reason == "non_public_address", f"{bad_ip}: 实际 {e.reason}"
    # DNS 轮询返回混合结果（公网+内网）：只要有一个落在内网就拒绝
    try:
        plugin_mod.validate_download_target(
            "https://tjc-download.ftn.qq.com/x",
            policy="whitelist",
            allowed_hosts=allowed,
            resolver=lambda host, port: ["93.184.216.34", "10.0.0.1"],
        )
        raise AssertionError("混合解析结果含内网 IP 应被拒绝")
    except plugin_mod._UrlRejectedError as e:
        assert e.reason == "non_public_address", e.reason
    # 正常公网解析 → 放行
    _target, _host = plugin_mod.validate_download_target(
        "https://tjc-download.ftn.qq.com/x?fname=a",
        policy="whitelist",
        allowed_hosts=allowed,
        resolver=lambda host, port: ["93.184.216.34"],
    )
    assert _host == "tjc-download.ftn.qq.com"
    print("[PASS] DNS 指向内网被拦（白名单域名+内网解析=拒绝；混合解析也拒；公网解析放行）")

    # 3f. 策略语义
    _pub = lambda host, port: ["93.184.216.34"]  # noqa: E731
    _t, _h = plugin_mod.validate_download_target(
        "http://my-cdn.example/x", policy="public", allowed_hosts=[], resolver=_pub
    )
    assert _h == "my-cdn.example"
    try:
        plugin_mod.validate_download_target(
            "http://my-cdn.example/x", policy="public", allowed_hosts="", resolver=_resolver_to("127.0.0.1")
        )
        raise AssertionError("public 策略下内网地址仍应被拒绝")
    except plugin_mod._UrlRejectedError as e:
        assert e.reason == "non_public_address", e.reason
    # 白名单为空 + whitelist → 拒绝一切（最安全的默认）
    try:
        plugin_mod.validate_download_target("https://ftn.qq.com/x", policy="whitelist", allowed_hosts="", resolver=_pub)
        raise AssertionError("白名单为空应拒绝")
    except plugin_mod._UrlRejectedError as e:
        assert e.reason == "allowlist_empty", e.reason
    # off 策略放开域名/IP 校验，但 scheme 与内嵌凭据这两条永不放开
    plugin_mod.validate_download_target("http://127.0.0.1:3001/x", policy="off", allowed_hosts="")
    for _url, _reason in (("file:///etc/passwd", "bad_scheme"), ("http://u:p@127.0.0.1/x", "userinfo_not_allowed")):
        try:
            plugin_mod.validate_download_target(_url, policy="off", allowed_hosts="")
            raise AssertionError(f"off 策略下 {_url!r} 仍应被拒")
        except plugin_mod._UrlRejectedError as e:
            assert e.reason == _reason, f"{_url}: 实际 {e.reason}"
    # 策略名写错 → 退回最严格（配置笔误不能变成校验绕过）
    assert plugin_mod.normalize_download_policy("WHITELIST") == "whitelist"
    assert plugin_mod.normalize_download_policy("pbulic") == "whitelist"
    assert plugin_mod.normalize_download_policy("") == "whitelist"
    try:
        plugin_mod.validate_download_target(
            "http://attacker.example/x", policy="pbulic", allowed_hosts=allowed, resolver=_pub
        )
        raise AssertionError("非法策略应退回 whitelist 并拒绝白名单外域名")
    except plugin_mod._UrlRejectedError as e:
        assert e.reason == "host_not_allowed", e.reason
    # 文档化的逃生口：白名单内 + 显式允许私网，两个条件同时满足才放行
    _t3, _ = plugin_mod.validate_download_target(
        "http://localhost:3001/download/f.docx",
        policy="whitelist",
        allowed_hosts="localhost",
        allow_private_hosts=True,
        resolver=_resolver_to("127.0.0.1"),
    )
    assert _t3.endswith("/download/f.docx")
    print("[PASS] 策略语义（whitelist/public/off/非法值退回 whitelist/私网逃生口需双重显式开启）")

    # 3g. 日志脱敏：QQ 下载链接 query 里带 fname/signature 等凭据，不能整条进日志
    _red = plugin_mod.redact_url("https://tjc-download.ftn.qq.com/ftn_handler/abc?fname=secret&sig=deadbeef")
    assert "secret" not in _red and "deadbeef" not in _red, _red
    assert "tjc-download.ftn.qq.com/ftn_handler/abc" in _red, _red
    print(f"[PASS] 下载日志脱敏: {_red}")

    # 3h. 连接钉定（v1.2.1 防 DNS 重绑定）：校验通过的 IP 必须能带出来钉到连接上
    _collected: list[str] = []
    plugin_mod.validate_download_target(
        "https://tjc-download.ftn.qq.com/x?fname=a",
        policy="whitelist",
        allowed_hosts=allowed,
        resolver=lambda h, p: ["93.184.216.34", "2001:4860:4860::8888"],
        collect_ips=_collected,
    )
    assert _collected == ["93.184.216.34", "2001:4860:4860::8888"], _collected
    _pin_url, _pin_extra = plugin_mod.build_pinned_request(
        "https://tjc-download.ftn.qq.com/ftn_handler/abc?fname=a", "tjc-download.ftn.qq.com", _collected[0]
    )
    assert _pin_url == "https://93.184.216.34/ftn_handler/abc?fname=a", _pin_url
    assert _pin_extra["headers"]["host"] == "tjc-download.ftn.qq.com", _pin_extra
    assert _pin_extra["extensions"]["sni_hostname"] == "tjc-download.ftn.qq.com", _pin_extra
    # 拒绝路径一个 IP 都不能带出（防止拒绝后被误钉）
    _collected_bad: list[str] = []
    try:
        plugin_mod.validate_download_target(
            "https://tjc-download.ftn.qq.com/x",
            policy="whitelist",
            allowed_hosts=allowed,
            resolver=_resolver_to("127.0.0.1"),
            collect_ips=_collected_bad,
        )
        raise AssertionError("内网解析应被拒绝")
    except plugin_mod._UrlRejectedError as e:
        assert e.reason == "non_public_address", e.reason
    assert _collected_bad == [], f"校验失败路径不得带出 IP: {_collected_bad}"
    print("[PASS] 连接钉定：collect_ips 仅在通过时带出 IP；build_pinned_request 换 IP 保留 Host/SNI（证书校验不降级）")


async def _test_download_redirect_guard() -> None:
    """_download 的重定向逐跳校验（v1.2.0）。

    用独立的 runner，避免污染 _test_plugin_hooks 里那一大串被改来改去的配置。
    用 IP 字面量当"白名单宿主"：不触发真实 DNS，用例与网络环境解耦。
    """
    import plugin as plugin_mod
    from test_runner import PluginTestRunner

    runner = PluginTestRunner(_PLUGIN_DIR)
    plugin = await runner.setup()
    # 坑：test_runner 用 spec_from_file_location("plugin_under_test", ...) 加载插件，
    # 得到的是**另一份模块对象**——它的 _UrlRejectedError 与被测插件抛出的不是同一个类，
    # except 永远接不住；而且该模块没有注册进 sys.modules（按名字查会 KeyError）。
    # 从被测方法自己的 __globals__（即那份模块的命名空间）里取异常类最稳。
    under_test_globals = type(plugin)._download.__globals__
    UrlRejectedError = under_test_globals["_UrlRejectedError"]
    DownloadTooLargeError = under_test_globals["_DownloadTooLargeError"]
    # setup() 只建实例，不跑生命周期；走一遍 on_load 顺带覆盖 v1.2.0 新增的
    # 「下载安全策略自检」不会抛异常，on_unload 取消后台任务也一并回归。
    await runner.run_lifecycle()
    _reset_persisted_state(plugin)
    public_host = "93.184.216.34"  # 公网 IP 字面量，getaddrinfo 不做网络查询
    base = f"http://{public_host}"

    def _bind(client: _FakeHttpxClient) -> None:
        async def _factory():
            return client

        plugin._get_http_client = _factory  # type: ignore[method-assign]

    try:
        plugin.config.reader.download_url_policy = "whitelist"
        plugin.config.reader.download_allowed_hosts = public_host
        plugin.config.reader.download_max_redirects = 2

        # 4a. 首跳合法、302 到云元数据 → 第二跳必须被拦下，且元数据地址**从未被请求**
        client = _FakeHttpxClient({
            f"{base}/f/a.docx": _FakeStreamResponse(
                302, {"location": "http://169.254.169.254/latest/meta-data/"}
            ),
        })
        _bind(client)
        try:
            await plugin._download(f"{base}/f/a.docx", 1024)
            raise AssertionError("重定向到云元数据应被拒绝")
        except UrlRejectedError as e:
            assert e.reason == "host_not_allowed", e.reason
        assert client.requested == [f"{base}/f/a.docx"], (
            f"元数据地址不应被请求: {client.requested}"
        )
        print("[PASS] 重定向到云元数据被拦（169.254.169.254 从未被请求）")

        # 4b. 首跳即被拒 → 零请求发出
        client_direct = _FakeHttpxClient({})
        _bind(client_direct)
        try:
            await plugin._download("http://169.254.169.254/latest/meta-data/", 1024)
            raise AssertionError("云元数据地址应被拒绝")
        except UrlRejectedError as e:
            assert e.reason == "host_not_allowed", e.reason
        assert client_direct.requested == [], f"被拒 URL 不应发起任何请求: {client_direct.requested}"
        print("[PASS] 首跳即被拒时零请求发出（不发包，不只是不解析响应）")

        # 4c. 白名单内重定向正常跟随（确认没把功能一起改坏）
        client_ok = _FakeHttpxClient({
            f"{base}/old": _FakeStreamResponse(301, {"location": f"{base}/new"}),
            f"{base}/new": _FakeStreamResponse(200, body=b"OK-CONTENT"),
        })
        _bind(client_ok)
        data = await plugin._download(f"{base}/old", 1024)
        assert data == b"OK-CONTENT", data
        assert client_ok.requested == [f"{base}/old", f"{base}/new"], client_ok.requested
        print("[PASS] 白名单内重定向正常跟随（301 → 200，两跳都过校验）")

        # 4d. 相对 Location 按当前 URL 解析为绝对地址后再校验
        client_rel = _FakeHttpxClient({
            f"{base}/old": _FakeStreamResponse(302, {"location": "/new"}),
            f"{base}/new": _FakeStreamResponse(200, body=b"REL"),
        })
        _bind(client_rel)
        data_rel = await plugin._download(f"{base}/old", 1024)
        assert data_rel == b"REL", data_rel
        assert client_rel.requested == [f"{base}/old", f"{base}/new"], client_rel.requested
        print("[PASS] 相对 Location 正确解析为绝对地址（/new → 同主机，仍过校验）")

        # 4e. 重定向跳数上限：最多请求 1 + download_max_redirects 次
        routes = {
            f"{base}/r{i}": _FakeStreamResponse(302, {"location": f"{base}/r{i + 1}"}) for i in range(6)
        }
        client_loop = _FakeHttpxClient(routes)
        _bind(client_loop)
        data_loop = await plugin._download(f"{base}/r0", 1024)
        assert data_loop is None, "超过重定向上限应放弃并返回 None"
        assert len(client_loop.requested) == 3, (
            f"max_redirects=2 时应共请求 3 次（1+2），实际 {client_loop.requested}"
        )
        print("[PASS] 重定向跳数受限（max_redirects=2 → 共 3 次请求后放弃，不无限跟）")

        # 4f. 超限仍在下载体开始前中断
        client_big = _FakeHttpxClient({
            f"{base}/big": _FakeStreamResponse(200, {"content-length": "999999"}, b"x" * 100),
        })
        _bind(client_big)
        try:
            await plugin._download(f"{base}/big", 1024)
            raise AssertionError("超限应抛 _DownloadTooLargeError")
        except DownloadTooLargeError:
            pass
        print("[PASS] Content-Length 预检超限即中断（v1.1.0 行为未回退）")

        # 4g. 策略为 off 时确实放行内网（逃生口真的可用，不是死代码）
        plugin.config.reader.download_url_policy = "off"
        client_off = _FakeHttpxClient({
            "http://127.0.0.1:3001/f/x": _FakeStreamResponse(200, body=b"LOCAL"),
        })
        _bind(client_off)
        data_off = await plugin._download("http://127.0.0.1:3001/f/x", 1024)
        assert data_off == b"LOCAL", data_off
        plugin.config.reader.download_url_policy = "whitelist"
        print("[PASS] policy=off 时内网地址放行（逃生口可用，默认不生效）")

        # 4h. 连接钉定（v1.2.1 防 DNS 重绑定）：白名单用**域名** + 桩解析 →
        #     出站请求的主机必须是已校验的 IP，Host 头保留原主机名。
        #     校验和连接各解析一次 DNS 的旧版做不到这一点——域名会参与连接。
        real_resolve = under_test_globals["resolve_host_ips"]
        try:
            under_test_globals["resolve_host_ips"] = lambda host, port: ["93.184.216.34"]
            plugin.config.reader.download_allowed_hosts = "cdn.example.com"
            client_pin = _FakeHttpxClient({
                "http://93.184.216.34/f/pin.docx": _FakeStreamResponse(200, body=b"PINNED"),
            })
            _bind(client_pin)
            data_pin = await plugin._download("http://cdn.example.com/f/pin.docx", 1024)
            assert data_pin == b"PINNED", data_pin
            assert client_pin.requested == ["http://93.184.216.34/f/pin.docx"], (
                f"请求应钉到已校验 IP（域名不应参与连接）: {client_pin.requested}"
            )
            assert client_pin.last_kwargs.get("headers", {}).get("host") == "cdn.example.com", (
                f"Host 头应保留原主机名: {client_pin.last_kwargs}"
            )
            print("[PASS] 连接钉定：请求打到已校验 IP、Host 头保留原主机名（重绑定窗口关闭）")

            # 4i. 重定向每一跳独立「校验 → 钉定」：第二跳（另一白名单域）连它自己校验过的 IP
            #     （桩必须返回 list——validate 逐个迭代判公网，返回字符串会被逐字符拆开）
            under_test_globals["resolve_host_ips"] = lambda host, port: {
                "cdn.example.com": ["93.184.216.34"],
                "mirror.example.com": ["8.8.4.4"],
            }[host]
            plugin.config.reader.download_allowed_hosts = "cdn.example.com,mirror.example.com"
            client_hop = _FakeHttpxClient({
                "http://93.184.216.34/old": _FakeStreamResponse(302, {"location": "http://mirror.example.com/new"}),
                "http://8.8.4.4/new": _FakeStreamResponse(200, body=b"HOP2"),
            })
            _bind(client_hop)
            data_hop = await plugin._download("http://cdn.example.com/old", 1024)
            assert data_hop == b"HOP2", data_hop
            assert client_hop.requested == ["http://93.184.216.34/old", "http://8.8.4.4/new"], (
                f"每一跳都应连各自校验过的 IP: {client_hop.requested}"
            )
            print("[PASS] 重定向逐跳钉定：第二跳连接它自己校验过的 IP")
        finally:
            under_test_globals["resolve_host_ips"] = real_resolve
    finally:
        await plugin.on_unload()


async def _test_binary_guard_and_image_sniff() -> None:
    """v1.10.0 三项修复的纯函数级用例。

    1. 图片魔数嗅探：`detect_format` 现在能按内容认出 png/jpeg/gif/bmp/webp。
       真机 11-26 00:36 日志：群文件上传 png 走到 file 段时名字退化成占位名「附件」
       （无后缀），旧嗅探不认图片 ⇒ 报「无法识别文件格式」。这条用例锁住该回归。
    2. 图片准确拒绝原因：`.png` 与无扩展名的 png 都要给「这是图片文件」而不是
       「不支持的文件类型」。
    3. `_read_txt` 二进制防护：二进制改名 .txt 必须报错，UTF-16 文本不能被误伤。
    """
    import file_parser as fp

    tmpdir = tempfile.mkdtemp(prefix="fr_guard_")
    try:
        # ── 1. 图片魔数嗅探（每种格式造最小合法头）
        samples = {
            "png": b"\x89PNG\r\n\x1a\n" + b"\x00" * 64,
            "jpeg": b"\xff\xd8\xff\xe0" + b"\x00" * 64,
            "gif": b"GIF89a" + b"\x00" * 64,
            "bmp": b"BM" + b"\x00" * 64,
            # WebP 必须读满 12 字节：RIFF(4) + 长度(4) + WEBP(4)
            "webp": b"RIFF" + b"\x24\x00\x00\x00" + b"WEBP" + b"\x00" * 64,
        }
        for expected, blob in samples.items():
            p = os.path.join(tmpdir, f"probe_{expected}.bin")
            with open(p, "wb") as f:
                f.write(blob)
            got, basis = fp.detect_format(p)
            assert got == expected, f"{expected} 嗅探失败，得到 {got!r}"
            assert basis == "magic", f"{expected} 依据应为 magic，得到 {basis!r}"
        print("[PASS] 图片魔数嗅探（png/jpeg/gif/bmp/webp，WebP 需 12 字节）")

        # RIFF 但非 WEBP（如 WAV）不能被认成 webp
        wav = os.path.join(tmpdir, "fake_wav.bin")
        with open(wav, "wb") as f:
            f.write(b"RIFF" + b"\x24\x00\x00\x00" + b"WAVE" + b"\x00" * 64)
        got, _ = fp.detect_format(wav)
        assert got != "webp", "RIFF+WAVE 不能被误判为 webp"
        print("[PASS] WebP 判定不误伤其他 RIFF 容器（WAVE）")

        # ── 2. 图片拒绝原因（扩展名路径 + 无扩展名按内容路径）
        png_path = os.path.join(tmpdir, "shot.png")
        with open(png_path, "wb") as f:
            f.write(samples["png"])
        try:
            fp.read_any_file_to_text(png_path, "shot.png")
            raise AssertionError("png 应被拒绝")
        except ValueError as e:
            msg = str(e)
            assert "图片文件" in msg, f"应给图片专用原因，实际: {msg}"
            assert "不支持的文件类型" not in msg, f"不应落回笼统原因: {msg}"

        # 占位名「附件」：无扩展名，全靠内容嗅探认回图片
        placeholder = os.path.join(tmpdir, "attachment_noext")
        with open(placeholder, "wb") as f:
            f.write(samples["png"])
        try:
            fp.read_any_file_to_text(placeholder, "附件")
            raise AssertionError("无扩展名 png 应被拒绝")
        except ValueError as e:
            msg = str(e)
            assert "图片文件" in msg, f"占位名 png 应给图片原因（真机形态），实际: {msg}"
            assert "无法识别文件格式" not in msg, f"不应报「无法识别」，实际: {msg}"
        print("[PASS] 图片给准确原因（扩展名路径 + 占位名「附件」靠嗅探认回）")

        # ── 3. _read_txt 二进制防护
        bin_as_txt = os.path.join(tmpdir, "fake.txt")
        with open(bin_as_txt, "wb") as f:
            # 非图片魔数的二进制块（模拟被改名的 .exe / 数据库 / 加密包）：
            # 有意不用 png 头，否则会先被「图片优先」分支拦下，测不到 NUL 防护。
            f.write(b"\x00\x01\x02\x03" + b"\xde\xad\xbe\xef" * 32 + b"\x00" * 32)
        try:
            fp.read_any_file_to_text(bin_as_txt, "fake.txt")
            raise AssertionError("二进制改名 .txt 应被拒绝")
        except ValueError as e:
            assert "二进制" in str(e), f"应报二进制内容，实际: {e}"
        print("[PASS] 二进制改名 .txt 被拒（latin-1 不再静默吞下乱码）")

        # 二进制被改名为 .png 之外的文本后缀时，先命中的应是图片分支而不是 NUL 分支；
        # 这里反向确认防御顺序：png 头 + .txt 名 ⇒ 报「图片文件」（语义更准）
        png_as_txt = os.path.join(tmpdir, "png_named.txt")
        with open(png_as_txt, "wb") as f:
            f.write(samples["png"])
        try:
            fp.read_any_file_to_text(png_as_txt, "png_named.txt")
            raise AssertionError("png 改名 .txt 应被拒绝")
        except ValueError as e:
            msg = str(e)
            assert "图片文件" in msg, f"png 改名 .txt 应优先报图片原因，实际: {msg}"
        print("[PASS] 防御顺序正确（png 头 + .txt 名优先报「图片文件」而非 NUL）")

        # UTF-16 文本含大量 NUL，不能被误伤
        u16 = os.path.join(tmpdir, "real_utf16.txt")
        with open(u16, "wb") as f:
            f.write("这是正常的 UTF-16 中文内容，用于验证不误伤。".encode("utf-16"))
        got = fp.read_any_file_to_text(u16, "real_utf16.txt")
        assert "UTF-16" in got and "中文内容" in got, f"UTF-16 文本被误伤: {got[:40]!r}"
        print("[PASS] UTF-16 文本不被二进制防护误伤")

        # 普通 ASCII/UTF-8 文本照常通过
        plain = os.path.join(tmpdir, "plain.txt")
        with open(plain, "w", encoding="utf-8") as f:
            f.write("正常文本，无 NUL 字节。")
        assert "正常文本" in fp.read_any_file_to_text(plain, "plain.txt")
        print("[PASS] 普通文本不受影响（无 NUL 时不触发防护）")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


async def _test_dual_download_merge() -> None:
    """v1.10.0：同一文件被下载两遍的合并（真机 11-26 00:36 日志）。

    真机形态：群文件上传产出**两条独立消息**
      A. 真实 file 段：占位名「附件」、file_id=A、file_size=2199081
      B. `[文件] xxx.png，大小: 2199081` 降级文本：真名、无 file_id
    两者的 file_id 与 name 都不同，既有的「按 id 去重」与「(name,size) 身份」双双失效，
    于是同一个 2.2MB 文件被完整下载、解析、embedding 两遍。

    修复是在**下载之前**按「同 session + 精确字节数 + 3s 窗口」合并。本用例锁住：
    1. 两条消息只触发一次取字节（下载）；
    2. 先到的占位名「附件」被后到的真名回填（否则解析器按扩展名分派会拒收）；
    3. 不同大小 / 不同 session 的同大小文件不会被误合并（功能不能被改坏）。
    """
    import hashlib

    from test_runner import PluginTestRunner

    runner = PluginTestRunner(_PLUGIN_DIR)
    plugin = await runner.setup()
    await runner.run_lifecycle()
    _reset_persisted_state(plugin)
    # 用例只关心「取字节被调用几次」，不关心回执；静默避免噪声
    plugin.config.reader.silent_errors = True

    body = ("群公告正文：本周五下午三点召开全员会议，请准时参加。\n" * 2).encode("utf-8")
    digest = hashlib.sha256(body).hexdigest()
    size = len(body)
    calls: list[dict] = []
    tmpdir = tempfile.mkdtemp(prefix="fr_dual_")

    async def _fake_acquire(fdata, name, max_bytes):  # noqa: ANN001, ARG001
        # 每次调用都新落一份临时文件（真实实现会把临时文件交给解析层，最后自己删掉）
        fd, path = tempfile.mkstemp(suffix=".txt", dir=tmpdir)
        with os.fdopen(fd, "wb") as f:
            f.write(body)
        calls.append({"name": name, "fdata": dict(fdata)})
        return path, None, size, digest

    plugin._acquire_source = _fake_acquire  # type: ignore[method-assign]

    def _msg_real(session_id: str, fid: str, size_hint: int) -> dict:
        """真实 file 段：占位名「附件」，只有 file_id / file_size。"""
        return {
            "session_id": session_id,
            "processed_plain_text": "",
            "message_id": f"mid-real-{fid}",
            "message_info": {
                "user_info": {"user_id": "10001"},
                "group_info": {"group_id": "20002"},
                "additional_config": {},
            },
            "raw_message": [
                {
                    "type": "file",
                    "data": {"file_id": fid, "file_size": str(size_hint), "name": "附件"},
                }
            ],
        }

    def _msg_hint(session_id: str, name: str, size_hint: int) -> dict:
        """降级文本形态：`[文件] 真名，大小: N`（无 file_id，只能按 size 对齐）。"""
        plain = f"[文件] {name}，大小: {size_hint}"
        return {
            "session_id": session_id,
            "processed_plain_text": plain,
            "message_id": f"mid-hint-{name}",
            "message_info": {
                "user_info": {"user_id": "10001"},
                "group_info": {"group_id": "20002"},
                "additional_config": {},
            },
            "raw_message": [{"type": "text", "data": {"text": plain}}],
        }

    try:
        # ── 1. 双消息同源 → 只取一次字节，且占位名被回填真名
        sid = "dual-merge-session"
        # 两次 hook 都不含 await 挂起点，后台任务要等到下面的 sleep 才被调度；
        # 因此回填一定发生在 _handle_file 读取 name 之前（顺序确定，不是运气）。
        await plugin.on_file_message(
            hook_name="chat.receive.after_process", message=_msg_real(sid, "fid-A", size)
        )
        await plugin.on_file_message(
            hook_name="chat.receive.after_process",
            message=_msg_hint(sid, "群公告.txt", size),
        )
        await asyncio.sleep(0.5)
        assert len(calls) == 1, (
            f"同 session 同字节数的两条消息应合并为一次取字节，实际 {len(calls)} 次: "
            f"{[c['name'] for c in calls]}"
        )
        assert calls[0]["name"] == "群公告.txt", (
            f"占位名「附件」应被后到消息的真名回填，实际 {calls[0]['name']!r}"
        )
        print(f"[PASS] 双下载合并：两条同源消息只取一次字节，占位名回填为 {calls[0]['name']!r}")

        # ── 2. 反向顺序（真名先到、占位后到）同样只取一次
        sid2 = "dual-merge-session-rev"
        calls.clear()
        await plugin.on_file_message(
            hook_name="chat.receive.after_process",
            message=_msg_hint(sid2, "公告二.txt", size),
        )
        await plugin.on_file_message(
            hook_name="chat.receive.after_process", message=_msg_real(sid2, "fid-B", size)
        )
        await asyncio.sleep(0.5)
        assert len(calls) == 1, f"反向顺序也应合并，实际 {len(calls)} 次"
        assert calls[0]["name"] == "公告二.txt", f"真名不应被占位名覆盖: {calls[0]['name']!r}"
        print("[PASS] 反向顺序（真名先到）同样合并，且真名不被占位名覆盖")

        # ── 3. 不同大小 → 不合并（不能把「同 session 的两个文件」误当重复）
        sid3 = "dual-merge-distinct"
        calls.clear()
        await plugin.on_file_message(
            hook_name="chat.receive.after_process", message=_msg_real(sid3, "fid-C", size)
        )
        await plugin.on_file_message(
            hook_name="chat.receive.after_process",
            message=_msg_hint(sid3, "另一份.txt", size + 1),
        )
        await asyncio.sleep(0.6)
        assert len(calls) == 2, f"字节数不同应是两个文件，实际 {len(calls)} 次取字节"
        print("[PASS] 字节数不同不合并（同会话连发两个不同文件仍各自处理）")

        # ── 4. 跨 session 的同大小文件不被合并（窗口键含 session_id）
        sid4, sid5 = "dual-merge-x", "dual-merge-y"
        calls.clear()
        await plugin.on_file_message(
            hook_name="chat.receive.after_process", message=_msg_real(sid4, "fid-D", size)
        )
        await plugin.on_file_message(
            hook_name="chat.receive.after_process",
            message=_msg_hint(sid5, "别处同名.txt", size),
        )
        await asyncio.sleep(0.6)
        assert len(calls) == 2, f"跨 session 不应合并，实际 {len(calls)} 次取字节"
        print("[PASS] 跨会话同大小不合并（去重键严格带 session_id）")
    finally:
        try:
            await plugin.on_unload()
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(tmpdir, ignore_errors=True)


async def _run() -> int:
    try:
        await _test_modules()
        print()
        await _test_download_guard()
        print()
        await _test_plugin_hooks()
        print()
        await _test_download_redirect_guard()
        print()
        await _test_binary_guard_and_image_sniff()
        print()
        await _test_dual_download_merge()
        print("\n全部通过 ✓")
        return 0
    except AssertionError as e:
        print(f"\n[FAIL] {e}")
        return 1
    except Exception as e:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        print(f"\n[FAIL] {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(_run()))
