"""v2.0.0：入库回执阈值 ack_min_chars 已从配置移除（固定为 0=不发直发回执）。

历史背景（v1.3.7）：旧版 ack_min_chars 默认 20000 + 耗时 ≥10s 双触发，会直发
「已读取《X》，共 N 段」独立消息，与人格化回复并列；v1.3.7 已把默认关掉。
v2.0.0 配置简化时该旋钮收敛为固定常量 0（不再可在 config.toml 配置）。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from plugin import FileReaderConfig, FileReaderPlugin  # noqa: E402


def test_ack_knob_removed_and_listed_as_removed():
    """ack_min_chars 不再是配置字段，且出现在「已删除键」清单里（旧配置会得到警告）。"""
    cfg = FileReaderConfig()
    assert "ack_min_chars" not in type(cfg.reader).model_fields
    assert "ack_min_chars" in FileReaderPlugin._REMOVED_READER_KEYS
    assert not hasattr(cfg.reader, "ack_min_chars")


def test_silent_success_still_default():
    """另一条「📄 已解析…」回执同样默认静默，简化配置时不能被顺手改坏。"""
    assert FileReaderConfig().reader.silent_success is True


def test_old_ack_key_still_accepted_but_ignored():
    """旧 config.toml 里残留 ack_min_chars 不报错（extra=ignore），只是不再生效。"""
    cfg = FileReaderConfig(reader={"ack_min_chars": 50000})
    assert "ack_min_chars" not in type(cfg.reader).model_fields
