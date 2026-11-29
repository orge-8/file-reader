# -*- coding: utf-8 -*-
"""v1.10.0：search_file 的跨会话回退必须按「归属是否已知」二分。

真机 11-26 21:38 日志（私聊）：

    21:38:40  发文件，file 段占位名「附件」，5,142,824 字节
    21:38:41  文件处理失败：value_error 无法识别文件格式（无扩展名且内容嗅探未命中）
    21:39:10  search_file 传入 session_id=79588bdc… 无文件，
              回退到唯一存有文件的会话 80c6c2eb…
    21:39:10  返回【音频理解】附件.mp3（2 分 48 秒）——上一轮另一个会话的歌
    21:40:31  模型答「能看到，刚点开听了…音乐盒配钢琴」

根因链：**本次文件解析失败没入库**（1.9.0 无图片魔数）→ 本会话无文件 → 旧版
`_resolve_tool_session` 对「已指明 session_id 但查无文件」也执行单会话回退 →
把另一个会话的内容当成本次文件返回。「查不到」被放大成「查到别人的」，
从功能不可用恶化成语义错答。

修法：归属已知（session_id 有值）时**绝不回退**；只有归属未知（空 session_id）
才允许「全局唯一会话」兜底。本文件守三条边界，其中第 2 条是回归保护——
收紧不能把 v1.0.15 的真机场景（LLM 从不传 session_id、只上传过一个文件）
重新变成「文件明明在、工具说没有」。
"""

import logging
from types import SimpleNamespace

import pytest

from plugin import FileReaderPlugin
from vector_store import FileEntry, SessionStore

LOGGER = logging.getLogger("test.session_isolation")


async def _fake_embed(texts):
    return [[float(len(t) % 7), 1.0] for t in texts]


def _stub_with(entries: dict[str, tuple[str, str]]) -> SimpleNamespace:
    """构造只带 `_resolve_tool_session` 所需状态的最小 self。

    entries: session_id -> (file_name, text)
    """
    store = SessionStore.__new__(SessionStore)
    store._sessions = {}
    for sid, (name, text) in entries.items():
        vs = store.get_or_create(
            sid, sid, _fake_embed, chunk_size=64, chunk_overlap=0, retrieve_top_k=3
        )
        vs.files[name] = FileEntry(file_name=name, chunks=[text], vectors=[])
    stub = SimpleNamespace(_store=store, ctx=SimpleNamespace(logger=LOGGER))
    # 未绑定方法要显式绑定：SimpleNamespace 不会自动带上类的方法
    stub._has_any_file_session = FileReaderPlugin._has_any_file_session.__get__(stub)
    stub._resolve_tool_session = FileReaderPlugin._resolve_tool_session.__get__(stub)
    return stub


def test_known_session_without_files_never_falls_back():
    """归属已知（sid 有值）+ 该会话无文件 → 即使全局只有一个会话有文件也不回退。

    这正是 11-26 21:38 真机的形态：79588bdc… 解析失败无文件，
    80c6c2eb… 有上一轮的 mp3。旧版会返回后者。
    """
    stub = _stub_with({"other-session": ("上一轮的歌.mp3", "音乐盒配钢琴，尾段念白好呀")})

    vs, sid = stub._resolve_tool_session("current-session")

    assert vs is None, "归属已知且本会话无文件时必须返回 None，不得回退到其他会话"
    assert sid == "", "拒绝兜底时不得回传任何会话 ID"


def test_unknown_session_single_candidate_still_falls_back():
    """归属未知（空 sid）+ 全局唯一会话有文件 → 仍回退（v1.0.15 场景的回归保护）。

    真机 18:51：Planner 全程不传 session_id，文件已入库却三次报「没有文件」。
    收紧隔离不能把这个场景一起打死。
    """
    stub = _stub_with({"only-session": ("报告.pdf", "第三章 讨论了注意力机制")})

    vs, sid = stub._resolve_tool_session("")

    assert vs is not None, "唯一会话场景必须回退，否则重演 v1.0.15「文件在却报没有」"
    assert sid == "only-session"


def test_unknown_session_multiple_candidates_rejected():
    """归属未知 + 多会话都有文件 → 拒绝（v1.2.1 既有护栏，不得回归）。"""
    stub = _stub_with(
        {
            "session-a": ("A.txt", "A 会话独有的内容甲乙丙"),
            "session-b": ("B.txt", "B 会话独有的隐私内容丁戊己"),
        }
    )

    vs, sid = stub._resolve_tool_session("")

    assert vs is None
    assert sid == ""


def test_explicit_correct_session_hits():
    """显式传对 session_id → 正常命中（能力不能因收紧而丢失）。"""
    stub = _stub_with({"target": ("目标.docx", "目标文件正文内容")})

    vs, sid = stub._resolve_tool_session("target")

    assert vs is not None
    assert sid == "target"
    assert "目标文件正文内容" in vs.files["目标.docx"].chunks[0]


def test_known_session_with_no_files_anywhere():
    """归属已知 + 全局一个文件都没有 → 返回 None（不误报为跨会话拒绝）。"""
    stub = _stub_with({})

    vs, sid = stub._resolve_tool_session("current-session")

    assert vs is None
    assert sid == ""