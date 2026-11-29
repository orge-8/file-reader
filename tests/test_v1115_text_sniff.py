# -*- coding: utf-8 -*-
"""v1.11.5：无扩展名纯文本嗅探 + 超上限改为截断并明说。

真机 11-29 17:12 那份 7.4MB「附件」被追到了源头：它是网文《当茉莉花开时》，
2,562,228 个字符的合法 UTF-8 文本（0 个控制字符），因为 QQ 抹掉了扩展名、
而**纯文本没有魔数**，被 `detect_format` 判成「无法识别文件格式」。

两道闸叠加：

1. 无扩展名 + 无魔数 ⇒ 直接拒绝，哪怕内容完全正常。
2. 就算认出来，2,562,228 > `parsed_text_max_chars`(2,000,000) 也会被拒绝。

v1.6.0 对第 2 道闸的裁决是「明确拒绝，不假装读全」，代价是整份文件一个字都拿不到。
v1.11.5 改成截断 + 在正文末尾与解析提示里都写明「其余内容没有读到」——
与 v1.11.3 扫描件「共 166 页 / 只识别 8 页」同源：宁可少读，不可假称读完。
"""

import asyncio

import file_parser

# 一份足够像正文、又很小的 UTF-8 样本（真实文件的前几行）
_SAMPLE_UTF8 = (
    "当茉莉花开时\n"
    "作者：一只废物a\n"
    "分类：奇幻仙侠、奇幻、玄幻、穿越、单女主、架空、异世大陆\n"
    "苏北尝试打通游戏《幻想世界》，熬夜通宵努力了一百次后，终于结束了这次糟糕的体验。\n"
)


# ── ① 文本嗅探 ────────────────────────────────────────────────


def test_extensionless_utf8_text_is_parsed(tmp_path):
    """QQ 把文件名抹成「附件」时，UTF-8 纯文本必须能读。"""
    p = tmp_path / "附件"
    p.write_text(_SAMPLE_UTF8, encoding="utf-8")

    assert file_parser.sniff_text_encoding(str(p)) == "utf-8"

    notes: list[str] = []
    with file_parser.collect_parse_notes(notes):
        text = file_parser.read_any_file_to_text(str(p), "附件")

    assert "当茉莉花开时" in text, text[:100]
    assert any("UTF-8" in n for n in notes), notes


def test_extensionless_gbk_text_is_parsed(tmp_path):
    """中文老文件多是 GBK，也要认（UTF-8 优先，失败再 GBK）。"""
    p = tmp_path / "附件"
    p.write_bytes(_SAMPLE_UTF8.encode("gbk"))

    assert file_parser.sniff_text_encoding(str(p)) == "gbk"

    notes: list[str] = []
    with file_parser.collect_parse_notes(notes):
        text = file_parser.read_any_file_to_text(str(p), "附件")

    assert "当茉莉花开时" in text
    assert any("GBK" in n for n in notes), notes


def test_random_binary_is_still_rejected(tmp_path):
    """放开文本嗅探不能把二进制也放进来。"""
    import random

    random.seed(11)
    blob = bytes(random.randrange(1, 256) for _ in range(8192))
    p = tmp_path / "附件"
    p.write_bytes(blob)

    assert file_parser.sniff_text_encoding(str(p)) == ""
    try:
        file_parser.read_any_file_to_text(str(p), "附件")
    except ValueError as e:
        assert "无法识别文件格式" in str(e), e
    else:
        raise AssertionError("随机二进制不应被当成文本")


def test_nul_bytes_reject_text_sniff(tmp_path):
    """NUL 是二进制最强信号，一条就够否定。"""
    p = tmp_path / "附件"
    p.write_bytes(b"abc\x00def" * 100)
    assert file_parser.sniff_text_encoding(str(p)) == ""


def test_control_heavy_stream_reject_text_sniff(tmp_path):
    p = tmp_path / "附件"
    p.write_bytes(bytes([7, 8, 11, 12, 27, 1, 2, 3]) * 2000)
    assert file_parser.sniff_text_encoding(str(p)) == ""


def test_empty_file_has_no_encoding(tmp_path):
    p = tmp_path / "附件"
    p.write_bytes(b"")
    assert file_parser.sniff_text_encoding(str(p)) == ""


def test_named_txt_still_works_unchanged(tmp_path):
    """有扩展名时走原有分派，嗅探不介入。"""
    p = tmp_path / "notes.txt"
    p.write_text("苹果富含维生素C。", encoding="utf-8")
    assert file_parser.read_any_file_to_text(str(p), "notes.txt") == "苹果富含维生素C。"


def test_unknown_extension_still_rejected(tmp_path):
    """只放开「无扩展名」，未知扩展名不在本次范围内。"""
    p = tmp_path / "x.dat"
    p.write_text("苹果", encoding="utf-8")
    try:
        file_parser.read_any_file_to_text(str(p), "x.dat")
    except ValueError as e:
        assert "不支持的文件类型" in str(e), e
    else:
        raise AssertionError("未知扩展名应保持拒绝")


# ── ② 超上限截断 ─────────────────────────────────────────────


def _truncate_case(monkeypatch, tmp_path, text: str, cap: int = 50):
    p = tmp_path / "big.txt"
    p.write_text(text, encoding="utf-8")
    monkeypatch.setattr(file_parser, "_MAX_TEXT_CHARS", cap)
    notes: list[str] = []
    with file_parser.collect_parse_notes(notes):
        out = file_parser.read_any_file_to_text(str(p), "big.txt")
    return out, notes


def test_over_limit_is_truncated_not_rejected(monkeypatch, tmp_path):
    out, notes = _truncate_case(monkeypatch, tmp_path, "中" * 200)

    assert out.startswith("中"), "必须保留原文开头"
    assert "[内容已截断]" in out
    assert "其余内容没有读到" in out
    assert len(out) < 400, "截断后不应接近原文长度"
    assert any("原文 200 字符" in n for n in notes), notes


def test_truncation_marker_is_at_the_end(monkeypatch, tmp_path):
    """标记必须在正文末尾，检索命中的片段才不会把它当成开头内容。"""
    out, _ = _truncate_case(monkeypatch, tmp_path, "中" * 200)
    assert out.rstrip().endswith("不要把这里当成全文。"), out[-120:]


def test_truncation_cuts_on_line_boundary(monkeypatch, tmp_path):
    """切点附近有换行时应回退到换行，避免劈开半个词。"""
    text = "\n".join(f"第{i}段内容在这里" for i in range(40))
    out, _ = _truncate_case(monkeypatch, tmp_path, text, cap=100)

    body = out.split("[内容已截断]")[0]
    assert body.endswith("\n"), repr(body[-20:])
    assert "第0段内容在这里" in body


def test_small_file_is_untouched(monkeypatch, tmp_path):
    out, notes = _truncate_case(monkeypatch, tmp_path, "中" * 20, cap=50)
    assert out == "中" * 20
    assert "[内容已截断]" not in out
    assert notes == []


def test_pdf_still_uses_page_limit(monkeypatch, tmp_path):
    """PDF 走 pdf_max_pages 截断，不受文本上限影响（既有契约）。"""
    p = tmp_path / "doc.pdf"
    p.write_bytes(b"%PDF-1.4 fake")
    monkeypatch.setitem(file_parser.SUPPORTED_EXTENSIONS, "pdf", lambda _p: "中" * 200)
    monkeypatch.setattr(file_parser, "_MAX_TEXT_CHARS", 10)
    assert file_parser.read_any_file_to_text(str(p), "doc.pdf") == "中" * 200


# ── ③ 与真实文件形态对齐的端到端（不依赖 7.4MB 原件） ──────────


def test_extensionless_large_text_end_to_end(tmp_path, monkeypatch):
    """无扩展名 + 超上限：两个洞一起补上，才能拿到「前 N 字 + 明确告知」。"""
    p = tmp_path / "附件"
    p.write_text(_SAMPLE_UTF8 * 60, encoding="utf-8")  # 远超下面设的上限
    monkeypatch.setattr(file_parser, "_MAX_TEXT_CHARS", 500)

    notes: list[str] = []
    with file_parser.collect_parse_notes(notes):
        text = file_parser.read_any_file_to_text(str(p), "附件")

    assert "当茉莉花开时" in text
    assert "[内容已截断]" in text
    assert any("UTF-8" in n for n in notes), notes
    assert any("只读到前" in n for n in notes), notes
