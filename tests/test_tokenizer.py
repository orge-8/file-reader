# -*- coding: utf-8 -*-
"""v1.10.0：jieba 分词开关的三条硬约束。

jieba 是**可选**能力，不是默认路径。这三条守的是「开关没打开时绝不能有副作用」，
因为这类错误不会报错、只会静默吃掉内存或拖慢启动：

  1. 默认模式（bigram）**不允许**导入 jieba —— 模块顶层 import 会拉起约 48MB
     的 FREQ 词典，等于开关失效。判据是 `"jieba" not in sys.modules`。
  2. jieba 未安装/初始化失败时必须**静默退回二元组**，不能在 build-index 线程里
     抛异常（那会让整个文件的 chunk 入库失败）。
  3. 两种模式都要保住「英文标识符整体命中」——BM25 在文件检索场景的核心价值
     是查 `read_any_file_to_text` 能整串命中，jieba 会把标识符切碎，必须补回。
"""

import subprocess
import sys
from pathlib import Path

import pytest

import lexical_index as li

PLUGIN_DIR = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _restore_mode():
    """每个用例结束后恢复 bigram，避免模块级单例污染其他测试。"""
    yield
    li.set_tokenizer_mode("bigram")


def test_default_mode_does_not_import_jieba():
    """默认配置下 jieba 一个字节的词典都不该加载。

    在**子进程**里验证：本测试进程可能已被其他用例导入过 jieba，
    同进程里查 sys.modules 不可信。
    """
    code = (
        "import sys; sys.path.insert(0, r'%s');"
        "import lexical_index as li;"
        "t = li.tokenize('第三章讨论了注意力机制');"
        "assert t, 'tokenize 不应返回空';"
        "print('IMPORTED' if 'jieba' in sys.modules else 'CLEAN')" % PLUGIN_DIR
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120
    )
    assert out.returncode == 0, f"子进程失败: {out.stderr}"
    assert "CLEAN" in out.stdout, (
        "默认 bigram 模式下不得导入 jieba（模块顶层 import 会让 48MB 词典无条件加载）"
    )


def test_default_mode_tokenizes_bigram():
    """bigram 保持既有行为：CJK 切二元组，英文整体 + 子词。"""
    assert li.tokenize("第三章") == ["第三", "三章"]
    tokens = li.tokenize("read_any_file_to_text")
    assert tokens[0] == "read_any_file_to_text"
    assert "file" in tokens


def test_jieba_missing_falls_back_silently():
    """jieba 不可用时退回 bigram，不抛异常。

    本机 devkit 环境确实没有 jieba（ModuleNotFoundError 已实测），
    所以这条在无包环境下跑的是真实降级路径；装了包的机器上则走正常路径，
    两种结果都必须「不抛错且产出 token」。
    """
    li.set_tokenizer_mode("jieba")
    tokens = li.tokenize("第三章讨论了注意力机制")
    assert tokens, "jieba 不可用时必须退回二元组产出 token，而不是返回空/抛错"
    available, reason = li.jieba_state()
    if available:
        # 有包：应切出真词
        assert "注意力" in tokens or "机制" in tokens
    else:
        # 无包：退回二元组，且原因可读
        assert "jieba" in reason.lower() or "预热" in reason


def test_jieba_keeps_identifier_whole():
    """jieba 模式也必须保住英文标识符整体命中。

    `jieba.cut("read_any_file_to_text")` 会切成 read / any / file / to / text，
    那样查函数全名就再也命中不了——这正是 BM25 存在的理由，不能因为换分词器丢掉。
    """
    li.set_tokenizer_mode("jieba")
    tokens = li.tokenize("调用 read_any_file_to_text 解析")
    assert "read_any_file_to_text" in tokens


def test_invalid_mode_falls_back_to_bigram():
    """配置写错（大小写/拼写/空值）一律回落 bigram，不让入库链路崩。"""
    for bad in ("", "  ", "JIEBA2", "bigramx", None):
        li.set_tokenizer_mode(bad)  # type: ignore[arg-type]
        assert li.get_tokenizer_mode() == "bigram", f"{bad!r} 应回落 bigram"


def test_mode_normalization():
    """大小写与空白应被规范化，`JIEBA ` 等价于 `jieba`。"""
    li.set_tokenizer_mode("  JIEBA  ")
    assert li.get_tokenizer_mode() == "jieba"


def test_prewarm_returns_false_in_bigram_mode():
    """bigram 模式下预热是空操作（不能因为预热把 jieba 拉起来）。"""
    li.set_tokenizer_mode("bigram")
    assert li.prewarm_async_friendly() is False


def test_tokenize_dispatches_by_mode_without_jieba(monkeypatch):
    """分派本身必须按模式走，且**不依赖 jieba 是否安装**。

    为什么单独测：本机没有 jieba 时 `_tokenize_jieba` 会自行退回二元组，
    于是「开关失效（永远走 jieba 分支）」与「正常 bigram」的输出**完全一样**——
    上一条降级测试抓不到这种回退。这里用 monkeypatch 把两个分支换成标记函数，
    直接验证分派是否正确。
    """
    monkeypatch.setattr(li, "_tokenize_bigram", lambda text: ["BIGRAM"])
    monkeypatch.setattr(li, "_tokenize_jieba", lambda text: ["JIEBA"])

    li.set_tokenizer_mode("bigram")
    assert li.tokenize("任何文本") == ["BIGRAM"], "bigram 模式必须走二元组分支"

    li.set_tokenizer_mode("jieba")
    assert li.tokenize("任何文本") == ["JIEBA"], "jieba 模式必须走词级分支"


def test_empty_text_short_circuits():
    """空文本在任何模式下都返回空列表（不触发任何分词器初始化）。"""
    for mode in ("bigram", "jieba"):
        li.set_tokenizer_mode(mode)
        assert li.tokenize("") == []