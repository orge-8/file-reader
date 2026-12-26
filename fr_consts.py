# -*- coding: utf-8 -*-
"""固定常量（v2.0.0 配置简化）。

v2.0.0 把 26 个「纯调优常数 / 已废弃」配置项从 config.toml 收敛为这里的代码常量
（默认值与原配置默认值完全一致，行为不变；只是不再允许在 config.toml 里覆写）。
老 config.toml 里若仍有这些键，会被 `extra="ignore"` 忽略，并在启动/热重载日志里
打一行中文警告列出被忽略的键名。
"""

# ── reader ──────────────────────────────────────────────────
#: BM25 + 向量 RRF 融合常数
RRF_K = 60
#: 每路（向量/词法）参与融合的候选数
HYBRID_CANDIDATE_K = 20
#: 单会话词法索引 token / posting 上限
LEXICAL_MAX_TOKENS = 2_000_000
LEXICAL_MAX_POSTINGS = 200_000
#: 全部会话 BM25 token 总上限
LEXICAL_GLOBAL_MAX_TOKENS = 400_000
#: 矩阵化检索开关
RETRIEVE_USE_MATRIX = True
#: 短碎片合并开关
CHUNK_MERGE_ENABLED = True
#: 生成大文件概要时截取的源文本长度（字符）
SUMMARY_SOURCE_CHARS = 12_000
#: 概要生成失败后的冷却秒数
SUMMARY_RETRY_INTERVAL = 600.0
#: 注入去重缓存 TTL（秒）
INJECT_MEMO_TTL = 90
#: 解析失败通知 TTL（秒）
PARSE_NOTICE_TTL = 600
#: 后台清理间隔（分钟）
CLEANUP_INTERVAL_MIN = 5

# ── image ───────────────────────────────────────────────────
IMAGE_CONCURRENCY = 2
IMAGE_MIN_PIXELS = 64
IMAGE_MIN_BYTES = 4096
IMAGE_MAX_ASPECT = 10.0
# ── 送模型前压缩 ──
COMPRESS_MAX_EDGE = 2048
COMPRESS_QUALITY = 85
COMPRESS_QUALITY_FLOOR = 70
COMPRESS_MAX_RETRIES = 2
COMPRESS_MAX_INPUT_MB = 20.0
COMPRESS_MAX_PIXELS = 40_000_000
COMPRESS_FORMAT = "webp"
