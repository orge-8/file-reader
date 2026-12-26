# -*- coding: utf-8 -*-
"""v2.0.0：配置简化——107 项 → 可见 42 / 隐藏保留 39 / 真删 26。

守三件事：
1. 26 个真删键从配置模型消失（旧 config.toml 残留被 extra=ignore 忽略），值固定到 fr_consts 常量；
2. 隐藏 39 键仍在模型里（config.toml 手写仍可覆盖），WebUI schema 标 hidden；
3. 可见 42 项全部有中文显示名 + 中文说明；旧配置残留被删键会在启动/热重载打一行中文警告。
"""

import asyncio
import logging

import fr_consts
from fakehost import FakeHost, bind_context, build_context, get_default_config, load_plugin_module

from fr_consts import (  # 便于断言值未被改
    CLEANUP_INTERVAL_MIN,
    COMPRESS_FORMAT,
    COMPRESS_MAX_EDGE,
    COMPRESS_MAX_INPUT_MB,
    COMPRESS_MAX_PIXELS,
    COMPRESS_MAX_RETRIES,
    COMPRESS_QUALITY,
    COMPRESS_QUALITY_FLOOR,
    HYBRID_CANDIDATE_K,
    IMAGE_CONCURRENCY,
    IMAGE_MAX_ASPECT,
    IMAGE_MIN_BYTES,
    IMAGE_MIN_PIXELS,
    INJECT_MEMO_TTL,
    LEXICAL_GLOBAL_MAX_TOKENS,
    LEXICAL_MAX_POSTINGS,
    LEXICAL_MAX_TOKENS,
    PARSE_NOTICE_TTL,
    RETRIEVE_USE_MATRIX,
    RRF_K,
    SUMMARY_RETRY_INTERVAL,
    SUMMARY_SOURCE_CHARS,
)
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
PLUGIN_ID = "org.mai-mai.file-reader"

VISIBLE = {
    "plugin": {"enabled"},
    "reader": {
        "max_file_size", "data_budget_mb", "persist_disk_budget_mb", "file_retention_time",
        "embed_mode", "enable_group", "silent_errors", "summary_enabled", "tokenizer",
    },
    "napcat": {"enabled", "http_url", "access_token"},
    "snowluma": {"enabled"},
    "audio": {
        "enabled", "base_url", "api_key", "model",
        "max_duration_seconds", "max_file_mb", "max_output_tokens", "request_timeout",
    },
    "video": {
        "enabled", "base_url", "api_key", "model", "max_file_mb", "max_duration_seconds",
        "fps", "daily_budget", "max_output_tokens", "request_timeout",
    },
    "image": {
        "enabled", "task_name", "max_images_per_file", "max_image_mb", "max_media_total_mb",
        "daily_budget", "max_output_tokens", "request_timeout", "inject_images_max_chars",
        "compress_enabled",
    },
}
HIDDEN = {
    "reader": {
        "file_max_rounds", "file_absolute_ttl", "announce_in_group", "notify_when_ready",
        "download_url_policy", "download_allowed_hosts", "download_max_redirects",
        "download_allow_private_hosts", "download_ca_bundle",
        "silent_success", "embed_max_retries", "direct_inject_max_chars",
        "hybrid_retrieve_enabled", "active_file_limit", "pending_file_limit",
        "retry_disk_budget_mb", "max_uncompressed_mb", "parsed_text_max_chars",
        "chunk_size", "chunk_overlap", "pdf_max_pages", "retrieve_top_k",
        "retrieve_min_score", "retrieve_min_ratio", "query_rewrite_enabled",
        "inject_memo_enabled", "embed_retry_interval", "embed_batch_size",
        "embed_concurrency", "query_embed_timeout", "summary_max_chars",
    },
    "napcat": {"timeout", "cache_dir"},
    "snowluma": {"private_file_url_api", "group_file_url_api", "trust_adapter_urls", "msg_backtrack_api"},
}
REMOVED_READER = {
    "injection_marker", "ack_min_chars", "summary_await_on_inject", "rrf_k", "hybrid_candidate_k",
    "lexical_max_tokens", "lexical_max_postings", "lexical_global_max_tokens", "retrieve_use_matrix",
    "chunk_merge_enabled", "summary_source_chars", "summary_retry_interval", "inject_memo_ttl",
    "parse_notice_ttl", "cleanup_interval", "insecure_download",
}
REMOVED_NAPCAT = {"verify_ssl"}
REMOVED_IMAGE = {
    "concurrency", "min_pixels", "min_bytes", "max_aspect", "compress_max_edge", "compress_quality",
    "compress_quality_floor", "compress_max_retries", "compress_max_input_mb", "compress_max_pixels",
    "compress_format",
}


def _load_mod(name):
    return load_plugin_module(PLUGIN_DIR, name)


def _new_plugin(mod_name, raw_config=None, embed=None):
    mod = _load_mod(mod_name)
    plugin = mod.create_plugin()
    host = FakeHost(PLUGIN_ID)
    cfg = raw_config if raw_config is not None else get_default_config(mod.FileReaderConfig)
    bind_context(plugin, build_context(PLUGIN_ID, rpc_call=host.rpc_call), cfg)
    if embed is not None:
        plugin._embed = embed
    return plugin, mod, host


async def _embed_ok(texts, **_kw):
    return [[1.0, 0.0, 0.0, 0.0] for _ in texts]


# ── 1. 模型字段：删掉的消失、隐藏的还在、可见的都在 ──────────


def test_removed_fields_gone_and_hidden_fields_still_in_model():
    mod = _load_mod("fr_v2000_models")
    cfg = mod.FileReaderConfig()
    reader_fields = set(type(cfg.reader).model_fields)
    image_fields = set(type(cfg.image).model_fields)
    for k in REMOVED_READER:
        assert k not in reader_fields, f"reader.{k} 应已从配置模型删除"
    for k in REMOVED_IMAGE:
        assert k not in image_fields, f"image.{k} 应已从配置模型删除"
    for k in REMOVED_NAPCAT:
        assert k not in set(type(cfg.napcat).model_fields), f"napcat.{k} 应已从配置模型删除"
    # 隐藏保留仍可配（config.toml 手写可覆盖）
    for k in HIDDEN["reader"]:
        assert k in reader_fields, f"reader.{k} 应隐藏保留在模型里"
    assert HIDDEN["napcat"] <= set(type(cfg.napcat).model_fields)
    assert HIDDEN["snowluma"] <= set(type(cfg.snowluma).model_fields)
    # 可见项（含被用户圈回可见的 16 项）仍在
    for sec, names in VISIBLE.items():
        sec_fields = set(type(getattr(cfg, sec)).model_fields)
        assert names <= sec_fields, f"{sec} 可见字段缺失: {names - sec_fields}"
    # 用户圈回可见的媒体项：audio/video 全部字段可见，image 10 项可见
    assert VISIBLE["audio"] == set(type(cfg.audio).model_fields)
    assert VISIBLE["video"] == set(type(cfg.video).model_fields)
    assert VISIBLE["image"] == set(type(cfg.image).model_fields)


def test_hidden_fields_still_overridable_and_removed_keys_ignored():
    mod = _load_mod("fr_v2000_override")
    # 隐藏字段：手写 config.toml 仍生效
    cfg = mod.FileReaderConfig(reader={"chunk_size": 512, "tokenizer": "jieba", "download_url_policy": "public"})
    assert cfg.reader.chunk_size == 512 and cfg.reader.tokenizer == "jieba"
    assert cfg.reader.download_url_policy == "public"
    # 已删字段：extra=ignore 不报错、不产生属性
    cfg2 = mod.FileReaderConfig(reader={"rrf_k": 123, "chunk_merge_enabled": False}, image={"compress_format": "jpeg"})
    assert not hasattr(cfg2.reader, "rrf_k")
    assert not hasattr(cfg2.reader, "chunk_merge_enabled")
    assert not hasattr(cfg2.image, "compress_format")
    # 安全默认不变（底线）
    assert cfg2.reader.download_url_policy == "whitelist"
    assert cfg2.reader.download_allow_private_hosts is False
    assert cfg2.snowluma.trust_adapter_urls is True
    # v2.0.0 提交前整改：跳过 TLS 校验的两个开关已删除（不可再配）
    assert not hasattr(cfg2.reader, "insecure_download")
    assert not hasattr(cfg2.napcat, "verify_ssl")
    assert "insecure_download" in REMOVED_READER
    assert "verify_ssl" in REMOVED_NAPCAT


def test_fr_consts_match_old_defaults():
    assert RRF_K == 60 and HYBRID_CANDIDATE_K == 20
    assert LEXICAL_MAX_TOKENS == 2_000_000 and LEXICAL_MAX_POSTINGS == 200_000
    assert LEXICAL_GLOBAL_MAX_TOKENS == 400_000
    assert RETRIEVE_USE_MATRIX is True
    assert SUMMARY_SOURCE_CHARS == 12_000 and SUMMARY_RETRY_INTERVAL == 600.0
    assert INJECT_MEMO_TTL == 90 and PARSE_NOTICE_TTL == 600 and CLEANUP_INTERVAL_MIN == 5
    assert IMAGE_CONCURRENCY == 2 and IMAGE_MIN_PIXELS == 64 and IMAGE_MIN_BYTES == 4096
    assert IMAGE_MAX_ASPECT == 10.0 and COMPRESS_MAX_EDGE == 2048
    assert COMPRESS_QUALITY == 85 and COMPRESS_QUALITY_FLOOR == 70 and COMPRESS_MAX_RETRIES == 2
    assert COMPRESS_MAX_INPUT_MB == 20.0 and COMPRESS_MAX_PIXELS == 40_000_000
    assert COMPRESS_FORMAT == "webp"
    assert fr_consts.CHUNK_MERGE_ENABLED is True


def test_runtime_uses_fixed_constants():
    plugin, mod, _ = _new_plugin("fr_v2000_runtime", embed=_embed_ok)
    try:
        asyncio.run(plugin.on_load())
        vs = plugin._get_vs("s", "c")
        assert vs.retrieve_use_matrix is fr_consts.RETRIEVE_USE_MATRIX
        assert vs._lexical.max_postings == fr_consts.LEXICAL_MAX_POSTINGS
        # 仍可运行的概要/通知路径不再依赖已被删的配置属性
        assert not hasattr(plugin.config.reader, "parse_notice_ttl")
        assert plugin._take_notice("no-such-session") == ""
    finally:
        asyncio.run(plugin.on_unload())


# ── 2. WebUI schema：42 可见全中文 + 39 隐藏 ────────────────


def _sections(plugin, mod):
    schema = plugin.get_webui_config_schema(
        plugin_id=PLUGIN_ID,
        plugin_name="file-reader",
        plugin_version="2.0.0",
        plugin_description="",
        plugin_author="",
    )
    sections = (schema or {}).get("sections") or {}
    assert sections, "schema 无 sections"
    return sections


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in (text or ""))


def test_schema_visible_42_hidden_39_and_chinese_labels():
    plugin, mod, _ = _new_plugin("fr_v2000_schema")
    sections = _sections(plugin, mod)
    visible: dict[str, set] = {}
    hidden: dict[str, set] = {}
    for sec, section in sections.items():
        for fname, field in (section.get("fields") or {}).items():
            if field.get("hidden"):
                hidden.setdefault(sec, set()).add(fname)
            else:
                visible.setdefault(sec, set()).add(fname)

    assert visible == VISIBLE, f"可见字段集合不符: {visible}"
    expected_hidden = {sec: set(names) for sec, names in HIDDEN.items()}
    expected_hidden["plugin"] = {"config_version"}
    assert hidden == expected_hidden, f"隐藏字段集合不符: {hidden}"
    assert sum(len(v) for v in visible.values()) == 42
    assert sum(len(v) for v in hidden.values()) == 38  # 37 隐藏 + config_version

    for sec, section in sections.items():
        for fname, field in (section.get("fields") or {}).items():
            if field.get("hidden"):
                continue
            label = str(field.get("label") or "").strip()
            assert label and label != fname, f"{sec}.{fname} 仍显示英文键名: {label!r}"
            assert _has_cjk(label), f"{sec}.{fname} label 不是中文: {label!r}"
            assert _has_cjk(str(field.get("hint") or "")), f"{sec}.{fname} 缺少中文说明"


# ── 3. 旧配置警告：一行中文日志，不刷群 ─────────────────────


def test_startup_warns_once_for_removed_keys_in_old_config(caplog):
    mod = _load_mod("fr_v2000_warn")
    raw = get_default_config(mod.FileReaderConfig)
    raw["reader"] = dict(raw.get("reader") or {})
    raw["reader"]["rrf_k"] = 60
    raw["reader"]["ack_min_chars"] = 0
    raw["image"] = dict(raw.get("image") or {})
    raw["image"]["compress_format"] = "jpeg"
    plugin, _, host = _new_plugin("fr_v2000_warn2", raw_config=raw, embed=_embed_ok)
    try:
        with caplog.at_level(logging.WARNING):
            asyncio.run(plugin.on_load())
        hits = [r.getMessage() for r in caplog.records if "旧配置项已不再生效" in r.getMessage()]
        assert len(hits) == 1, f"旧配置警告应只打一行: {hits}"
        msg = hits[0]
        assert "v2.0.0" in msg, f"警告应注明配置版本: {msg}"
        for key in ("reader.rrf_k", "reader.ack_min_chars", "image.compress_format"):
            assert key in msg, f"警告应点名旧键 {key}: {msg}"
        assert not host.sent_texts, "旧配置警告只进日志，不该往群里发消息"
    finally:
        asyncio.run(plugin.on_unload())


def test_clean_config_no_warning_and_hot_reload_warns_on_removed_key(caplog):
    plugin, _, _ = _new_plugin("fr_v2000_warn_clean", embed=_embed_ok)
    try:
        with caplog.at_level(logging.WARNING):
            asyncio.run(plugin.on_load())
        assert not [r for r in caplog.records if "旧配置项已不再生效" in r.getMessage()], \
            "没有旧键的干净配置不应打警告"
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            asyncio.run(
                plugin.on_config_update(
                    "self", {"reader": {"rrf_k": 60, "chunk_size": 512}, "image": {}}, "2.0.0"
                )
            )
        hits = [r.getMessage() for r in caplog.records if "旧配置项已不再生效" in r.getMessage()]
        assert len(hits) == 1 and "reader.rrf_k" in hits[0], hits
        assert "chunk_size" not in hits[0], "隐藏保留字段不是旧键，不应告警"
    finally:
        asyncio.run(plugin.on_unload())
