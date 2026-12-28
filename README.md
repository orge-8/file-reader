# 文件读取（File Reader）

> MaiBot 插件 · `org.mai-mai.file-reader` · MIT License

读取 QQ 群聊 / 私聊上传的文件，把内容转成可检索的知识：**「向量 + BM25 关键词」混合检索**相关片段并注入模型上下文，实现低成本、可追问的文件问答；音视频与图片经理解模型转成文本后同样入库，追问不再重复调用模型。

## 核心特性

- **格式覆盖广**：PDF / Word（docx）/ Excel（xlsx/csv）/ PPT（pptx）/ EPUB / HTML / 代码 / 纯文本 / 压缩包（zip/gz 等）；旧格式 xls/ods/doc/odp 视环境可选支持。
- **混合检索**：向量负责语义相近，BM25 负责函数名、报错码、编号、专有名词等字面命中，RRF 融合后按相关度闸门截断；小文件直接全文注入，省一次查询 embedding。
- **向量模型可选**（`reader.embed_mode`）：
  - `auto`（默认）：正常调用 `llm.embed`；入库时若向量化失败，**立即以纯词法条目入库可用**，后台保留重试包补建向量，恢复后自动升级回「向量 + 词法」。
  - `off`：全程纯词法（BM25）入库与检索，**不调用向量模型**，也不写重试包、不跑重试。
  - 纯词法未命中时按「已检索无结果」处理，不注入内容；概要兜底只用于向量不可用且词法停用的两路全挂场景。
- **媒体理解**：音频经 Omni 模型转写、视频经全模态模型理解、图片经宿主 `vlm` 任务生成描述，均作为普通文本入库并可追问。音视频与图片有大小/时长/张数闸门、每日预算与失败退回；送模型前图片可先本地压缩到目标大小（WebP，固定参数见 `fr_consts.py`）。
- **重启后仍可读**（v1.13.0）：每个会话的文件库存盘到 `<data_dir>/file_reader/persist/`（chunks + 向量 + 概要/指纹等元数据）。启动时同步恢复，先按保留期过滤过期条目，再在 `data_budget_mb` 内按最近使用装入；磁盘上限 `persist_disk_budget_mb` 超限时按 LRU 淘汰最久未用的会话；嵌入模型维度变化时丢弃旧向量并后台重算。
- **配置精简**（v2.0.0）：107 个配置项收敛为 **42 个可见项**（全部带中文显示名）、**37 个隐藏保留项**（WebUI 不显示，手改 `config.toml` 仍生效）、**28 个已删除项**（固定为 `fr_consts.py` 常量，旧配置残留键会被忽略并在启动日志打一行中文提示）。
- **安全审计整改**（v2.0.1）：`search_file` 只查当前会话（参数表移除 `session_id`，宿主注入会话强制优先）；`/file_status`、`/file_bm25` 仅管理员可用（`permission="operator"`）；ZIP 成员流式分块解压并实时限长。
- **下载安全**：URL 下载默认域名白名单（`whitelist`）并拒绝内网/回环/链路本地地址，重定向逐跳校验并钉定已校验 IP；**TLS 证书校验恒开启**，不支持关闭校验。

## 工作原理

```
上传文件 → 下载/兜底取文件 → 解析(文本/音频/视频/图片) → 分块
        → 向量化(llm.embed，可选) + BM25 索引 → 会话级库（内存 + 落盘）
提问 → 追问改写 → 向量检索 + 词法检索 → RRF 融合 → 相关度闸门
     → 注入模型上下文(before_model_request hook) 或 search_file 工具返回
```

- 会话按 `(session_id, conversation_id)` 隔离，不同会话/对话的文件互不串扰。
- 核心入口：`plugin.py`（生命周期 `on_load`/`on_unload`、hook 与命令）；检索/索引在 `vector_store.py`、`lexical_index.py`；持久化编解码 `fr_persist.py`；固定常量 `fr_consts.py`；媒体通道 `fr_audio.py` / `fr_video.py` / `fr_image.py` / `fr_image_compress.py`；解析 `file_parser.py`。
- 所需宿主能力：`send.text`、`llm.embed`、`llm.generate`、`api.call`、`maisaka.proactive.trigger`。

## 安装

1. 将本目录放入 MaiBot 的 `plugins/` 目录（或通过插件管理器安装），启动或重载 MaiBot，在 WebUI 启用。
2. 依赖由 manifest 声明，插件管理器通常会自动安装；手动部署可执行：

```bash
pip install "numpy>=1.24" "httpx>=0.24" "pdfminer.six>=20221105" \
            "pypdfium2>=4.30" "mutagen>=1.47" "Pillow>=9.1" "jieba>=0.42,<0.43"
```

可选增强（缺失时静默降级、不影响加载）：`chardet`（编码检测）、`docx2txt`（旧版 docx 回退）、`pandas` / `xlrd`（xls/ods）、`python-pptx`（旧版 pptx 回退）。

## 配置

首次加载自动生成 `config.toml`，可在 WebUI 按中文名修改；`/file_status` 可查看关键配置与状态。

**可见配置（42 项）**

| 配置节 | 配置项（中文名） | 默认 |
|---|---|---|
| 插件 | `plugin.enabled` 启用插件 | true |
| 文件读取 | `max_file_size` 单文件大小上限（MB） | 20 |
| | `data_budget_mb` 内存数据预算（MB） | 192 |
| | `persist_disk_budget_mb` 落盘磁盘上限（MB，0=不限） | 256 |
| | `file_retention_time` 文件保留时间（分钟，空闲续期） | 1440 |
| | `embed_mode` 向量模型模式（auto/off） | auto |
| | `enable_group` 处理群聊文件 | true |
| | `silent_errors` 失败时静默（不刷群） | true |
| | `summary_enabled` 启用大文件概要 | true |
| | `tokenizer` 分词器（bigram/jieba） | bigram |
| NapCat 兜底 | `enabled` / `http_url` / `access_token` | false / `http://127.0.0.1:3001` / 空 |
| 适配器取文件 | `snowluma.enabled` 启用适配器取文件 | true |
| 音频理解 | `enabled` 启用、`base_url` 接口地址、`api_key` 密钥、`model` 模型名 | true / 百炼地址 / 空 / `qwen3.8-omni-flash` |
| | `max_duration_seconds` 时长上限（秒）、`max_file_mb` 大小上限（MB） | 3600 / 7.0 |
| | `max_output_tokens` 输出长度上限、`request_timeout` 请求超时（秒） | 3000 / 300 |
| 视频理解 | `enabled`、`base_url`、`api_key`、`model` | true / 方舟地址 / 空 / `doubao-seed-2-1-lite-260915` |
| | `max_file_mb` 大小上限（MB）、`max_duration_seconds` 时长上限（秒）、`fps` 抽帧帧率 | 20.0 / 600 / 1.0 |
| | `daily_budget` 每日理解数上限、`max_output_tokens` 输出长度上限、`request_timeout` 请求超时（秒） | 20 / 4000 / 300 |
| 图片理解 | `enabled` 启用、`task_name` 视觉模型任务名、`daily_budget` 每日识别上限、`compress_enabled` 送模型前压缩 | true / `vlm` / 30 / true |
| | `max_images_per_file` 单文件图片数、`max_image_mb` 单张上限（MB）、`max_media_total_mb` 单文件图片总量（MB） | 8 / 2.0 / 20.0 |
| | `max_output_tokens` 描述输出上限、`request_timeout` 识别超时（秒）、`inject_images_max_chars` 描述字符上限 | 512 / 60 / 2000 |

**隐藏保留（37 项，WebUI 不显示，手改 `config.toml` 可覆盖）**

- `reader`（31）：`file_max_rounds`、`file_absolute_ttl`、`announce_in_group`、`notify_when_ready`、`silent_success`、`direct_inject_max_chars`、`embed_max_retries`、`hybrid_retrieve_enabled`、`query_rewrite_enabled`、`inject_memo_enabled`、`chunk_size`、`chunk_overlap`、`pdf_max_pages`、`parsed_text_max_chars`、`max_uncompressed_mb`、`active_file_limit`、`pending_file_limit`、`retry_disk_budget_mb`、`embed_retry_interval`、`embed_batch_size`、`embed_concurrency`、`query_embed_timeout`、`retrieve_top_k`、`retrieve_min_score`、`retrieve_min_ratio`、`summary_max_chars`、`download_url_policy`、`download_allowed_hosts`、`download_max_redirects`、`download_allow_private_hosts`、`download_ca_bundle`。
- `napcat`（2）：`timeout`、`cache_dir`；`snowluma`（4）：`private_file_url_api`、`group_file_url_api`、`trust_adapter_urls`、`msg_backtrack_api`。

**已删除（28 项，固定为 `fr_consts.py` 常量，不可再配）**

- `reader`（16）：`injection_marker`、`ack_min_chars`、`summary_await_on_inject`、`rrf_k`、`hybrid_candidate_k`、`lexical_max_tokens`、`lexical_max_postings`、`lexical_global_max_tokens`、`retrieve_use_matrix`、`chunk_merge_enabled`、`summary_source_chars`、`summary_retry_interval`、`inject_memo_ttl`、`parse_notice_ttl`、`cleanup_interval`、`insecure_download`。
- `image`（11）：`concurrency`、`min_pixels`、`min_bytes`、`max_aspect`、`compress_max_edge`、`compress_quality`、`compress_quality_floor`、`compress_max_retries`、`compress_max_input_mb`、`compress_max_pixels`、`compress_format`；`napcat`（1）：`verify_ssl`。

> 旧 `config.toml` 里残留的已删除键会被忽略，启动或热重载日志会打印一行中文警告列出这些键；删掉即可消除。已部署实例的旧 `config.toml` 不会自动补新键，WebUI 保存一次或删除重新生成即可看到新默认值。

## 支持的文件类型

- **文档/数据**：pdf、docx、xlsx、csv、tsv、pptx、epub、html、txt/md、json/yaml/toml/ini/env、日志、srt、常见源码（py/java/cpp/js/ts/css/go/rs/sh 等）。
- **压缩包**：zip（单层，含内嵌媒体/图片抽取）、gz 解压、常见归档魔数识别（rar/7z/bzip2/xz 给出准确原因）。
- **媒体与图片**：mp3/wav/flac/ogg/m4a/aac 经音频理解；mp4/mov/m4v/avi/mkv/webm 经视频理解；图片文件与文档内嵌图片经视觉模型。
- 无扩展名或改名文件按内容魔数嗅探；二进制文件（如改名的错误格式）会被拒绝并给出准确原因。

## 使用

- **普通提问**：上传后直接问内容即可，插件按问题自动检索相关片段注入上下文。
- **工具调用**：模型可调用 `search_file(query)` 主动检索**当前会话**的文件；小文件直接返回全文，大文件返回最相关片段。会话归属由宿主按当前对话自动带入，工具不接受模型指定其他会话（v2.0.1 起参数表已无 `session_id`，模型即便传入也会被宿主过滤）。
- **命令**：
  - `/file_status`（**仅管理员**）：库规模、内存/磁盘占用、嵌入模型状态、检索模式与最近检索诊断、媒体预算。
  - `/clear_file`：清除当前会话已入库文件（同时删除落盘数据与重发缓存）。
  - `/file_bm25 on|off`（**仅管理员**）：运行期开关 BM25 词法检索（重启后回到配置值）。

## 数据存储与保留

- 运行时数据均位于宿主分配的 `ctx.paths.data_dir` 下：`file_reader/` 为会话文件库与落盘持久化数据；插件源码目录不写入用户数据。
- 保留期三条规则满足任一即清理：空闲超过 `file_retention_time`（滑动续期，仅被注入时续期）、被注入轮数超过 `file_max_rounds`（500）、绝对寿命 `file_absolute_ttl`（默认 0 不限）；清理与 `/clear_file` 会同步删除落盘文件。
- 重启恢复受内存预算 `data_budget_mb` 与磁盘上限 `persist_disk_budget_mb` 约束。

## 安全说明

- **SSRF 防护**：下载策略默认 `whitelist`，仅允许白名单域名解析到公网 IP；回环、私网、链路本地与云元数据地址一律拒绝；重定向逐跳校验并钉定已校验 IP；URL 内嵌凭据、非 http(s) 协议拒绝。
- **TLS 证书校验恒开启**：本插件不提供跳过证书校验的配置项。运行环境有 TLS 代理时，请将代理根证书路径填入隐藏项 `reader.download_ca_bundle`（PEM），保持校验开启；`napcat` 使用 HTTPS 且为自签证书时，请让系统信任该证书（或装入系统信任库）。
- **最小权限**：仅声明实际调用的宿主能力；日志只记录下载地址的 `scheme+host+path`，查询串与凭据不进日志。
- **管理命令仅管理员**：`/file_status`（含最近检索提问、上传文件名、解析/重试队列、PID、NapCat 地址等跨会话与宿主信息）与 `/file_bm25`（全局开关，会清空注入缓存）声明 `permission="operator"`，普通成员不可触发。
- **会话隔离**：`search_file` 只查当前会话（宿主注入的 `stream_id`/`chat_id` 强制优先，模型传入的 `session_id` 一律忽略并留告警日志）；归属已知但查无文件时绝不回退到其他会话。
- **压缩包限长**：ZIP 成员不信任头部声明的 `file_size`，一律按 64KB 分块流式读取并实时累计字节；超 `reader.max_uncompressed_mb`（默认 20MB）的正文成员明确拒绝，超媒体预算的图片跳过并记录原因（`/file_status` 可见），`media_total_budget=0` 时仍有 500MB 兜底硬顶。
- **风险配置自检**：启动时对 `download_url_policy=off`、`download_allow_private_hosts=true` 等风险组合打醒目告警，默认均为关闭/最严格策略。

## 故障排查

- **文件读不到 / 失败无提示**：看 `/file_status` 的嵌入模型、持久化落盘、纯词法文件数与待重试项，以及日志中的 `文件处理耗时`、`[自检]`、`[napcat]`、`[snowluma]` 行。
- **embedding 不可用**：可将 `reader.embed_mode` 设为 `off` 全程纯词法运行（大文件语义改写类问法可能漏检）；默认 `auto` 下入库失败会自动降级纯词法并后台补向量，无需重发。
- **采纳旧配置后出现「旧配置项已不再生效」日志**：从 v2.0.0 起部分调优/废弃项已固定为常量；从 `config.toml` 删除日志中点名的键即可。
- **图片未识别 / 被跳过**：`/file_status` 的「图片理解」行给出任务名、预算与最近一次跳过原因；压缩与过滤参数为固定常量，仅 `enabled`、大小/张数/总量闸门、预算与压缩总开关可配。

## 开发与测试

```bash
python -m pytest tests/ -q      # 单元与集成回归
python test_file_reader.py      # 端到端直跑自测
```

## 致谢

部分设计参考 `astrbot_plugin_file_reader_pro`；其余实现为本插件原创。作者：orge-8。许可：MIT（见 `LICENSE`）。
