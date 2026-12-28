# 更新日志

本文件记录 `org.mai-mai.file-reader` 的行为变更。
README 只保留「原理 / 安装 / 配置 / 命令 / 安全策略 / 常见问题」等使用文档；
**版本细节一律记在这里** —— 新版本先改这里，再改 `_manifest.json` 的 `version`。

## 版本速查

| 版本 | 日期 | 主题 |
|---|---|---|
| v2.0.1 | 2026-12-28 | **安全审计整改**（插件中心对 2.0.0 四条意见）：`search_file` 移除 `session_id` 参数 + 宿主注入会话时强制以 `runtime_sid` 为准（堵跨会话读取）；`/file_status`、`/file_bm25` 补 `permission="operator"`；ZIP 成员解压改 64KB 分块流式读 + 实时累计字节上限（正文预算与媒体预算都按实际字节拦，`media_total_budget=0` 时保留 500MB 硬顶） |
| v2.0.0 | 2026-12-26 | **配置简化**：107 项 → 可见 42（全配中文显示名）/ 隐藏保留 39（config.toml 仍可覆盖）/ 删除 26（固定为 `fr_consts.py` 常量，旧键启动打一行中文警告）；用户圈回可见 16 项（tokenizer、audio 全部 8 项、video 全部 10 项、image 部分闸门/输出项） |
| v1.13.0 | 2026-12-25 | 会话文件库持久化：**重启后文件仍可读**——每会话落盘 chunks+向量+元数据（`<data_dir>/file_reader/persist/`），启动同步恢复（保留期过滤 + `data_budget_mb` 内从最近使用装入）；新增 `reader.persist_disk_budget_mb`（默认 256MB，超限 LRU 淘汰最久未用会话）；嵌入模型维度变化丢旧向量并后台重算 |
| v1.12.1 | 2026-12-25 | 放宽文件保留期默认值：`file_retention_time` 60→1440 分钟（24 小时滑动续期）、`file_max_rounds` 20→500、`file_absolute_ttl` 720→0（不限绝对寿命）；`data_budget_mb` 保持 192 不变。存量实例 config.toml 里的旧值不会自动跟随 |
| v1.12.0 | 2026-12-25 | 向量模型不再强制依赖：新增 `reader.embed_mode`（默认 `auto`＝入库失败立即以纯词法条目入库可用、后台继续补向量，恢复后自动升级回向量+词法；`off`＝全程纯词法、绝不调用 `llm.embed`、不写重试包）。关键词模式给模型加说明、`/file_status` 显示模式；纯词法「已检索无命中」不再触发概要兜底；补向量按内容指纹校验、不覆盖同名新版文件 |
| v1.11.5 | 2026-11-29 | 那份 7.4MB「附件」的真身是 256 万字的 UTF-8 纯文本：补无扩展名文本嗅探（UTF-8→GBK，二进制仍拒）+ 超 `parsed_text_max_chars` 从「整份拒绝」改为截断并在正文与提示里说明「其余内容没有读到」（v1.6.0 裁决变更，理由见条目） |
| v1.11.4 | 2026-11-29 | 补 RAR/7z/bzip2/xz 魔数辨识（7.4MB 无扩展名附件原报「无法识别文件格式」，无行动建议）+ 失败通知补「这条消息没有可读内容，不要声称已读到」并给投递加日志（此前零日志，无法判断是没投递还是模型没理） |
| v1.11.3 | 2026-11-29 | 修「不同文件都叫『附件』时互相覆盖」导致整份文档被顶掉（真机 16 万字手册被 3 块扫描件替换）+ 扫描件 PDF 改为渲染前按图片上限截断、提示如实报告「共 N 页 / 只识别 M 页」 |
| v1.11.2 | 2026-11-29 | 修检索 query 被宿主 `<message …>` 头污染（文件消息被拆成两段，旧法只取第一段 ⇒ 拿消息头去检索）+ 「只发了文件还没提问」的轮次改注入文件概览（v1.11.1 的兜底只认 proactive 文本，真机从未触发） |
| v1.11.1 | 2026-11-29 | 修「唤醒后没内容可看」：概要 max_tokens 不再被思考预算吃光（500→`max(2×字数,1200)`，空正文按失败处理）+ 唤醒轮改注入文件概览（不再拿 proactive 元指令当检索 query）+ 公告不再承诺「片段会自动附上」、与 persona 的「禁止连续检索超两次」对齐 |
| v1.11.0 | 2026-11-29 | `search_file` 描述补多轮检索与 subagent 派发指引（deferred 目录可见，引导大文件问答派发子代理；行为逻辑无改动）+ 群聊不再公告「已读入文件」+ 私聊入库完成唤醒 Planner |
| v1.10.0 | 2026-11-26 | **会话隔离修复** + **文件内嵌图片视觉化** + **图片送模型前压缩** + **jieba 分词开关** + **zip 单层解析**；同一批还含图片准确原因/二进制改名防护/双消息同一下载（真机 11-26 00:36 + 21:39 日志）。图片走宿主 `vlm` 任务（docx/pptx/xlsx 内 media、扫描件 PDF 整页、zip 内图片、`file` 段直送图片），8 图/文件 + 闸门 + 日预算 30 张；送模型前本地压到长边 ≤2048、WebP q85 起渐进降到 q70 地板，`max_image_mb` 由「硬拒线」改为「压缩目标」；`search_file` 按「归属是否已知」二分，已知会话无文件时**不再跨会话回退**；BM25 可选 jieba 分词（默认 bigram 不变） |
| v1.9.2 | 2026-11-21 | 修复纯音频 MP4 被误判成视频（真机 11-21 11:59 日志）：无扩展名占位名内容嗅探时，mp4/mov 容器命中后读 moov 轨道（trak/mdia/hdlr），只有 soun 轨判音频走 Omni、含 vide 轨才走视频；修「12.mp3 实为 MP4 封装音频却被当 附件.mp4 送进视频通道」 |
| v1.9.1 | 2026-11-19 | QQ「视频」消息（video 段）接入读取链路（真机 21:14 日志）：`[视频]` 降级文本解析 + video 段提取 + 适配器 RPC get_msg 回溯取 URL（不依赖 NapCat HTTP）；修「视频全程零日志、Planner 误称看不了视频」 |
| v1.9.0 | 2026-11-19 | 音频默认模型升级 qwen3.8-omni-flash：时长闸门 20 分钟→1 小时、请求超时 180→300s、显式关思考（enable_thinking=false 防挤占转写输出预算）；7MB 大小闸门不变（base64 10MB 是传输通道通用硬上限，不区分模型） |
| v1.8.2 | 2026-11-19 | 视频链路真机热修（10:04 日志）：Files API 上传后轮询预处理状态至 active 再调 Chat（修 403 OperationDenied.InvalidState）；统一 fr_video/fr_audio 日志回调口径（修 Logging error 刷屏） |
| v1.8.1 | 2026-11-19 | 修复 QQ 离线文件下载被白名单误拒（真机 09:19 日志）：适配器 URL 按可信来源首跳公网校验，内网仍拒、重定向回退白名单；[snowluma].trust_adapter_urls 回滚开关 |
| v1.8.0 | 2026-11-19 | 视频文件理解：豆包全模态音画一次调用（Files API 流式上传，不 base64）→【视频理解】文本入库免费追问；[video] 独立配置 + 日预算；超限确定性拒绝 |
| v1.7.0 | 2026-11-18 | SnowLuma 适配器取文件通道（api.call 换 URL，无需 NapCat HTTP）+ size 预检 + 失败原因精确化 + css/scss/less |
| v1.6.0 | 2026-11-18 | 性能与内存专项：统一临时文件获取、入库预建索引、全局预算/准入、解析硬上限、磁盘重试包 |
| v1.5.1 | 2026-11-16 | Planner 公告补音频语义：明示「已由音频理解模型听过」，消除 planner「mp3 哪来文本/我没耳朵」误判（真机 22:01 日志驱动） |
| v1.5.0 | 2026-11-16 | 音频文件理解：Omni 听一次→文本入库→免费追问（mp3/wav/flac/ogg/m4a/aac；超限拒绝不截断；[audio] 独立配置） |
| v1.4.0 | 2026-11-04 | 读取提速专项：PDF 换 pypdfium2（3.6×）+ 分块 1024/128 + 双触发去重 + 重发缓存 + 分段耗时日志 |
| v1.3.9 | 2026-11-03 | Planner 公告补「正在解析」状态（长解析期间不再被当成读不到） |
| v1.3.8 | 2026-11-03 | 长解析期间空会话壳被清理回收（文件「入库成功」却检索不到）+ 同一文件被处理两遍 |
| v1.3.7 | 2026-11-03 | 入库回执默认关闭（不再直发「已读取《X》，共 N 段」） |
| v1.3.6 | 2026-11-02 | 插件中心提交准备：兼容范围收敛、LICENSE、分类与隐私清理 |
| v1.3.5 | 2026-11-02 | 死代码清理：移除只写不读的落盘与无调用私有方法 |
| v1.3.4 | 2026-11-02 | 全文直注去重叠（`full_text()` 不再重复拼接 overlap） |
| v1.3.3 | 2026-11-02 | `search_file` 接住宿主注入的 stream_id（多会话不再误拒） |
| v1.3.2 | 2026-11-02 | 结构化 file 段直通（file_id）+ Planner 文件状态公告 |
| v1.3.1 | 2026-11-02 | 适配 SnowLuma v1.1.10+ 结构化 file 段：文件名回填 + 新 `[文件]` 文本解析 |
| v1.3.0 | 2026-10-30 | 正确性 + 混合检索（向量+BM25）+ 注入体验 + 格式层重建 |
| v1.2.1 | 2026-10-07 | 市场 review 加固：跨会话兜底收紧 + DNS 重绑定 + verify_ssl 默认值 |
| v1.2.0 | 2026-09-20 | 下载 SSRF 防护 + 依赖声明修正 |
| v1.1.0 | 2026-09-07 | 性能与内存专项优化 |
| v1.0.20 | 2026-09-04 | 错误回执静默 |
| v1.0.19 | 2026-09-03 | 防抖合并消息多文件修复 |
| v1.0.18 | 2026-09-02 | 性能优化专项 |
| v1.0.17 | 2026-09-02 |  |
| v1.0.16 | 2026-09-02 |  |
| v1.0.15 | 2026-09-02 |  |
| v1.0.14 | 2026-09-02 |  |
| v1.0.13 | 2026-09-02 |  |
| v1.0.12 | 2026-09-02 |  |
| v1.0.11 | 2026-09-02 |  |
| v1.0.10 | 2026-09-02 |  |
| v1.0.9 | 2026-09-02 |  |
| v1.0.8 | 2026-09-02 |  |
| v1.0.7 | 2026-09-02 |  |
| v1.0.6 | 2026-09-02 |  |
| v1.0.5 | 2026-09-02 |  |
| v1.0.4 | 2026-09-02 |  |
| v1.0.3 | 2026-09-02 |  |
| v1.0.2 | 2026-09-02 |  |
| v1.0.1 | 2026-09-02 |  |

---

## v2.0.1（2026-12-28）插件中心安全审计整改：跨会话读取 / 命令权限 / ZIP 流式限长

**背景**：插件中心对 `2.0.0` 的完整源码安全审计提出四条（详见 `docs/decisions-security-review-v201.md`，
该文件按 2026-12-20 约定只留本地不推远端）。四条经核实全部属实，逐条修复如下。**无新增配置键**，
版本号仅作标记与审核对齐。

**① `search_file` 跨会话读取（审计第 1 条，最严重）**

- 旧：`@Tool` 参数表里暴露 `session_id`，逻辑是 `explicit_sid or runtime_sid`——宿主已注入当前会话
  `stream_id`/`chat_id` 时，模型传入的 `session_id` 仍能把它覆盖；配合 v1.13.0 重启持久化与 v1.12.1
  的 24h / 500 轮保留期，提示词注入即可读其他私聊/群聊已上传文件。
- 改 **A 双保险**（两层都上）：
  - 参数表：`@Tool("search_file", parameters=[...])` **删除 `session_id`**，只留 `query`。宿主 Host 1.4.3+
    `filter_tool_arguments`（1.5.0 `tooling.py:540`）与 `maisaka/tool_arguments.py` 会按 schema 过滤未声明
    参数，模型再也传不进来。工具描述改为「会话归属由宿主自动带入，本工具**只看当前会话**」。
  - 代码：方法签名保留 `session_id: str = ""` 仅为兼容直调测试/旧宿主，逻辑改为
    `runtime_sid` 非空 → **强制只认 `runtime_sid`**；`runtime_sid` 为空（无宿主上下文）才用 `session_id` 兜底。
    模型传了与宿主不同的 `session_id` 时打一条 `WARNING`（`search_file 忽略模型传入的 session_id=…`）留审计痕迹，
    相同则不告警。
  - 未命中文案分三支：宿主已注入 → 「当前会话 X 下没有已入库的文件…本工具只查当前会话」
    （不再引导模型补传 `session_id`，该参数已不存在）；无宿主但显式 sid → 保留旧指引；两者皆无 → 拒兜底。

**② `/file_status` 缺权限（审计第 2 条）**

- 旧：`@Command("file_status", ...)` 未声明 `permission`，宿主 `component_query.py:127` 默认按 `public` 放行，
  任意普通成员可看到**其他会话**的最近检索提问原文、最近上传文件名与大小、全部会话解析中/重试队列文件名，
  以及进程 PID 与 NapCat HTTP 地址。
- 改：`permission="operator"`，描述加「（仅管理员）」。

**③ `/file_bm25` 缺权限（审计第 3 条）**

- 旧：同为 `public`，任意用户可全局关闭所有会话的 BM25 并清空注入缓存；`embed_mode=off` 纯词法模式下等于全站检索失效。
- 改：`permission="operator"`，描述加「（仅管理员；v1.3.0 回滚开关）」。

**④（加固）ZIP 解压流式限长（审计第 4 条）**

- 旧：`_ZipBudget.read`、`_collect_media_from_zip`、`_read_zip` 图片分支检查头部声明 `file_size` 后直接
  `zf.read(name)` / `fh.read()`，伪造头部即可绕过预算。**实测 Python 3.13**：`ZipExtFile._read1` 对
  `ZIP_STORED` 成员会先把整份压缩数据读进内存再按声明大小截断——声明 1KB 挡不住内存先花出去，随后才报
  `BadZipFile: Bad CRC-32`。
- 改（`file_parser.py`）：
  - 新增 `_ZIP_STREAM_CHUNK = 64KB`、`_MEDIA_STREAM_HARD_CAP_BYTES = 500MB`、`_ZipStreamLimitExceeded`、
    `_read_zip_member_bounded(fh, limit)`（`limit=None` 不限、`0` 表示一字节都不许读）、
    `_media_read_budget(sink)`、`_read_zip_media_member(zf, name, sink) -> (bytes, reason)`。
  - `_ZipBudget.read`：声明大小只做「明显超标」快速拒，真正防线是分块读 + 实时累计剩余预算，超限抛
    `RuntimeError`（文案含「实际读取成员累计超过上限…（reader.max_uncompressed_mb）」）。
  - `_collect_media_from_zip` 与 `_read_zip` 图片分支改走 `_read_zip_media_member`。按用户裁决 **A**：超预算的
    **那一张跳过并记原因**，其余图片与文档继续读（原因进 `MediaCollector.skipped`，`/file_status` 的跳过原因可见）；
    `limit_bytes=0`（人工关掉总量闸门）时退回 500MB 兜底硬顶，绝不无上限读。`_read_zip` 的 `skipped_kinds` 细分
    「图片读取失败」/「图片（超媒体预算）」。
  - `detect_format` 的 `mimetype` 分支同样流式读并硬卡 1KB，异常退化为按普通 zip 识别。

**测试与验证**

- 新增 `tests/test_v201_security_review.py` 17 项（参数表/描述、`runtime_sid` 与 `chat_id` 均压过模型 sid 且留告警、
  同一会话不告警、无宿主兜底与不泄露、两条命令 `permission` 元数据、`/clear_file` 现状写死、
  流式限长的 0/None/超 1 字节/分块粒度、谎报头被拒且不计入 `used`、跨成员累计、媒体跳过单张留其余、
  `limit_bytes=0` 走硬顶、`_read_zip` 图片分支计数、坏 CRC 不拖垮正文、谎报 `mimetype` 嗅探不崩、版本同步）。
- `test_file_reader.py` 2a4b 段改写：模型 `session_id="inject-session"` + 宿主 `stream_id="priv-session-b"`
  → 必须命中 B 且不含 A 内容；删掉 B 后同参数不得返回 A 内容。
- 变异验证 2 处（均还原并 `cmp` 确认逐字节一致）：① `plugin.py` 还原 `explicit_sid or runtime_sid` → 2 项转红；
  ② `_read_zip_member_bounded` 还原 `fh.read()` → 4 项转红。
- 全量 `pytest tests/` 641 passed；`test_file_reader.py` 全绿；门禁 `gate.sh` PASS 3 / SKIP 0 / FAIL 0。
- `README.md`：`/file_status`、`/file_bm25` 标「仅管理员」，`search_file(query)` 说明只看当前会话，
  安全说明补 ZIP 流式限长一段；`_manifest.json` description 补审计整改一句。
- **未做**：`/clear_file` 未加 `operator`（审计只点两条，且该命令只清当前会话、不回显跨会话信息）；
  是否收紧留待裁决。记录见 v2.0.1 决策文件。

## v2.0.0（2026-12-26）配置简化：107 项 → 可见 42 / 隐藏 37 / 删除 28 + 提交前安全整改

**背景**：配置页 7 节 107 个可见字段（`reader` 独占 56），大量偏门调优项平铺，难找且增加误配排查成本。
经 grill 定稿（`docs/decisions-config-simplify.md`，D1~D11）：
- 手段 **丙 混合**：常用保留可配；冷门项从模型**真删**（值固定常量）；删除后旧配置键**忽略 + 启动一行中文警告**；
- 可见项全部配**短中文显示名 + 中文说明**；隐藏项仍可在 `config.toml` 手写覆盖（WebUI 标 `hidden`）；
- 安全/网络类默认与校验**不放宽**（`whitelist`/`insecure_download=false`/`download_allow_private_hosts=false`/`trust_adapter_urls` 原样保留）；
- 用户中途把 16 项**圈回可见**（`tokenizer`；audio 全部 8 项；video 全部 10 项；image 的 `max_images_per_file`/`max_image_mb`/`max_media_total_mb`/`inject_images_max_chars`/`max_output_tokens`/`request_timeout`），原拟删除的 7 个媒体项从常量撤出恢复为配置字段。

**最终分类（107 项）**：

| 层 | 数量 | 内容 |
|---|---|---|
| T1 WebUI 可见 | 42 | plugin 1（enabled）；reader 9（max_file_size、data_budget_mb、persist_disk_budget_mb、file_retention_time、embed_mode、enable_group、silent_errors、summary_enabled、tokenizer）；napcat 3（enabled、http_url、access_token）；snowluma 1（enabled）；audio 8（全）；video 10（全）；image 10（enabled、task_name、max_images_per_file、max_image_mb、max_media_total_mb、daily_budget、max_output_tokens、request_timeout、inject_images_max_chars、compress_enabled） |
| T2 隐藏保留 | 39 | reader 32（安全/网络 6 + 适配器/行为开关 + 容量与分块/检索/词法/embed 调优 + 保留期细节 + direct_inject_max_chars 等）；napcat 3（timeout、verify_ssl、cache_dir）；snowluma 4（private/group_file_url_api、trust_adapter_urls、msg_backtrack_api）。模型保留、WebUI hidden、手写 config.toml 仍生效 |
| T3 真删 | 26 | reader 15（injection_marker、ack_min_chars、summary_await_on_inject、rrf_k、hybrid_candidate_k、lexical_max_tokens/postings/global_max_tokens、retrieve_use_matrix、chunk_merge_enabled、summary_source_chars/retry_interval、inject_memo_ttl、parse_notice_ttl、cleanup_interval）；image 11（concurrency、min_pixels、min_bytes、max_aspect、compress_max_edge/quality/quality_floor/max_retries/max_input_mb/max_pixels/format）。值固定到 `fr_consts.py`（默认值全部不变） |

**行为与实现**：

- 新增 `fr_consts.py`（26 项固定常量）；`plugin.py` 中对应读取全部改读常量；
  `ack_min_chars` 回执分支、`summary_await_on_inject` 同步概要分支直接删除（概要始终异步生成，不卡 BLOCKING hook）。
- WebUI 展示层：`_WEBUI_HIDDEN_FIELDS`（按节 39 项）→ `_apply_webui_display_polish` 标 `hidden`；
  `_WEBUI_LABEL_OVERRIDES` 补齐 T1 42 项短中文显示名（`napcat.access_token` 用「HTTP 访问令牌（Token）」保证含中文）。
- **旧配置警告**：覆写 `set_plugin_config` 记录原始配置 dict 中残留的已删键，`on_load` 与 `on_config_update`
  各打一行中文日志「旧配置项已不再生效（v2.0.0 配置简化，以下键已改为固定默认值，可从 config.toml 删除）：…」
  （只写日志：不刷群、不进模型上下文；隐藏保留字段不告警）。
- `image` 入口上限报错文案改为「压缩入口上限（固定 20MB）」；`/file_status` 压缩行显示常量值；状态/日志全部中文。
- 版本 1.13.0 → **2.0.0**（删配置键属破坏性变更）；`config_version` 同步 2.0.0；
  `_manifest.json` 描述补配置简化一句。
- 测试适配：`test_ack_default.py` 改守「ack_min_chars 已删且列入 REMOVED 清单」；
  `test_image_integration.py` 压缩/过滤默认值断言改查 `fr_consts`、入口闸门用例 monkeypatch 常量；
  `test_injection.py` 通知 TTL 改 monkeypatch `fr_consts.PARSE_NOTICE_TTL`；
  `test_v1111_ready_overview.py` 空概要失败用例改走异步路径；
  `test_file_reader.py` 概要 2b 组改为先驱动后台任务再断言（不再有同步开关）。
- 新增 `tests/test_v2000_config_simplify.py` 7 项：删/隐/留字段集合、隐藏字段可覆盖 + 删键被忽略 + 安全默认不变、
  常量值对照、运行时用常量、schema 42 可见全中文 + 39 隐藏(+config_version)、
  旧 config 启动单行警告（点名旧键、不刷群）、热重载警告与干净配置不告警。
- README 配置表增「v2.0.0 配置简化」说明、移除已删行、隐藏行标 🔒、图片压缩段/FQA 改为常量口径。
- 测试：全量 `pytest tests/` 见下；直跑 `test_file_reader.py` 全绿；门禁见交付汇总。

**提交前整改（2026-12-26，插件中心自查）**：

- 自查 `check_submission.py` 报 `[FAIL] 关闭 TLS 证书校验`（命中 `ssl.CERT_NONE`）。按插件中心规则移除两个「关闭 TLS 校验」开关：
  `reader.insecure_download` 与 `napcat.verify_ssl`。下载路径恒用系统 CA 或 `download_ca_bundle` 自定义 CA（校验恒开启）；
  NapCat HTTPS 恒用 `ssl.create_default_context()` 校验证书与主机名，自签证书需让系统信任。
- 配置分类随之更新：隐藏保留 39→**37**（reader 32→31，napcat 3→2），删除 26→**28**（新增 `reader.insecure_download`、
  `napcat.verify_ssl`，旧配置残留同样进中文警告清单）；可见仍为 42。
- `_manifest.json`：`description` 精简重写；`host_application.max_version` 1.4.99→**1.5.99**、`sdk.max_version` 2.23.99→**2.24.99**
  （对应官方最新 MaiBot v1.5.0 / SDK 2.24.0 所在线）；`README.md` 重写为精简版（简介/特性/原理/安装/配置/类型/使用/存储/安全/排障/开发）。
- 测试：`tests/smoke_test.py` 去掉 insecure/verify_ssl 告警断言；`tests/test_v2000_config_simplify.py` 同步 37 隐藏 + 28 删除集合与 schema 断言。

## v1.13.0（2026-12-25）会话文件库持久化——重启后文件仍可读

**背景**：此前会话文件库纯内存（`SessionStore._sessions` 不落盘），进程重启/插件重载即全部清空，
保留期调多长都与此无关。用户裁决采用 **A 全量持久化（含向量）**，其余四项按推荐：全量落盘 + 预算装载、
磁盘 256MB + LRU 淘汰、维度不一致丢旧向量并后台重算、启动同步加载（详见 `docs/decisions-persist-restart.md`）。

**配置**（新增 `[reader].persist_disk_budget_mb`，默认 `256`，`0` = 不限）：

- 落盘总上限（MB）。超限时按最久未使用（LRU）**淘汰整个会话**的落盘数据，同时把该会话移出内存与重发缓存；
  受保护会话（当前正在写入的、处理中的）不参与淘汰；淘汰后仍放不下（如受保护会话已占满）则放弃本次落盘、内存照常可用。

**行为**：

- **落盘内容**：每个会话一个 JSON（`<data_dir>/file_reader/persist/<sha1(sid\x1fcid)>.json`，原子写），
  含每个文件的 chunks、向量（float32 小端 base64）、source_chars、chunk_overlap、upload_time、last_used、
  rounds、summary、is_audio/is_video/is_image、sha256；`fr_persist.py` 单独承载编解码与校验
  （向量字节数与块数×维度不符、声明维度但无向量字节、版本不符等情况一律拒绝该条目/文件，不静默恢复半截数据）。
- **落盘时机**：入库成功（含 `embed_mode=auto` 降级/`off` 的纯词法条目）、补向量成功、概要生成完成、
  被注入后的滑动续期/轮次变化（后台合并回写）、过期清理后重写、`/clear_file` 删除、磁盘超限淘汰删除。
- **启动恢复（同步）**：`on_load` 时扫 persist 目录 → 按当前保留期三条判定过滤过期条目（过期条目重写掉/删盘）
  → 按 `last_used` 从新到旧、在 `data_budget_mb` 内存预算内装入，装不下留盘不装
  → 重建 BM25 / 向量矩阵与 `_hash_index` 重发缓存（重启后重发同一文件仍秒回、不重新 embedding）。
- **嵌入模型变更**：加载时无法得知当前模型维度，校验放在**首次查询拿到查询向量时**——库内 `vector_dim`
  （0=无向量、正数=统一维度、-1=混合维度）与查询向量维度不一致即判定换模型：`drop_all_vectors()` 丢弃旧向量、
  本轮退回纯词法，后台把会话落盘为纯词法状态并逐文件写重试包排入重算队列（复用补向量机制），
  重算成功后落盘保留新向量。同维度不同模型的语义漂移不可检测（已知限制，已记录）。
- **清理联动**：`/clear_file` 与该会话的落盘文件同步删除；后台清理剔除过期文件后重写该会话落盘，
  会话清空则删盘，避免过期文件重启后复活。
- `/file_status` 新增一行：「持久化落盘: 会话 N 个 / X MB / 上限 256MB（重启后据此恢复）」。
- 升级注意：存量实例 `config.toml` 不含新键 `persist_disk_budget_mb`，需 WebUI 保存一次或删掉重新生成；
  旧配置下插件按代码默认 256MB 生效（配置对象补默认值），但显式想改要在 config.toml 里能看到该键。

**测试**：新增 `tests/test_v1130_persistence.py` 7 项（编解码与非法数据拒绝、重启恢复+重发缓存、
过期条目装载剔除并重写盘、内存预算由新到旧装入、磁盘上限 LRU 淘汰、维度变化丢旧向量+后台重算、
清文件/过期清理联动删盘）。变异验证 2 处：① 关闭内存预算装载过滤 → 预算测试转红；② 关闭向量维度校验 → 换模型测试转红。
`test_file_reader.py` 直跑脚本在 3 处 `on_load` 后清理内存态（库/重发缓存/落盘索引），避免上次运行的落盘文件恢复进来导致断言串味。
全量 `pytest tests/` 617 passed；门禁 PASS 3 / SKIP 0 / FAIL 0。

## v1.12.1（2026-12-25）放宽文件保留期默认值（24h 滑动续期 / 500 轮 / 不限绝对寿命）

**背景**：文件入库后「能读多久」受三道闸门共同约束（任一满足即清理）：空闲过期 `file_retention_time`、
轮数耗尽 `file_max_rounds`（只给实际被注入的文件计轮）、绝对寿命 `file_absolute_ttl`。
原默认 60 分钟 / 20 轮 / 720 分钟对长对话或隔天追问偏短，经常轮到一半文件就没了。
用户选定「整天常驻」档，内存预算保持 192MB 不动。

| 配置项 | 旧默认 | 新默认 |
|---|---|---|
| `reader.file_retention_time` | 60 分钟 | **1440 分钟（24 小时）** |
| `reader.file_max_rounds` | 20 | **500** |
| `reader.file_absolute_ttl` | 720 分钟（12 小时） | **0（不限制绝对寿命）** |

- 语义不变：三者仍是「或」关系；滑动续期仍只在被注入时续；`file_absolute_ttl=0` 原本就表示不限，
  本版只是把默认值改成它，**没有新增「0=不限」之类的新语义**（`file_retention_time` / `file_max_rounds`
  写 0 仍会让文件立即过期）。
- `data_budget_mb` 保持 192MB：留得越久攒的文件越多，预算满仍拒绝新文件、不淘汰旧文件；
  需要更长保留且大文件多时自行调大。
- 仅影响新装或重新生成 `config.toml` 的实例；**存量实例 config.toml 里的旧值不会自动跟随**，
  需要手改或删掉重新生成。
- 文件库仍为纯内存，进程重启/插件重载即清空，与保留期长短无关。
- 测试：新增 `tests/test_v1121_retention_defaults.py`（默认值与版本同步断言 + 默认配置下过期行为：
  30 天前上传但刚被用过不被清、24 小时未用被清）。

## v1.12.0（2026-12-25）向量模型不再强制依赖（embed_mode + 失败自动降级 + 后台补向量）

**背景**：v1.11.5 之前入库对 `llm.embed` 是硬依赖——`VectorStore.add_chunks()` 必调向量模型，
失败就抛 `EmbeddingFailed`，文件进重试包等最多 1 小时，期间哪怕 BM25 词法索引根本不需要
向量模型，文件也完全不可检索；宿主没有可用 embedding 模型时更是所有文件都读不进来。
（检索侧 v1.3.0 起本来就有降级：向量失败→纯词法；词法停用→纯向量。）

**配置**（新增 `[reader].embed_mode`，默认 `auto`）：

| 值 | 行为 |
|---|---|
| `auto`（默认） | 正常调用 `llm.embed`；**入库失败时立刻以纯词法条目入库**（文件立即可被关键词检索），同时保留磁盘重试包由后台补向量；补向量成功后按内容指纹替换为向量条目（继承旧条目的概要/留存期/轮次），检索升级回向量+词法 |
| `off` | 永不调用 `llm.embed`：入库直接建纯词法条目，检索跳过查询 embedding（省掉 BLOCKING hook 最长 8s 等待），不写重试包、不进重试队列。适合宿主没有 embedding 模型、或想省掉向量调用开销的部署 |

写错的值按 `auto` 处理。存量实例的 `config.toml` 不会自动出现新键（不升 `config_version`
这些键不会出现）——旧实例按 `auto` 行为不变；要用纯词法模式需在 WebUI 保存一次或删掉重新生成。

**行为细节**：

- **降级入库与补向量**：入库 embed 失败→先 `add_chunks(use_embedding=False)` 提交纯词法条目，
  再写重试包入队（条目带 `degraded=True`，回执文案不变、仍受 `silent_errors` 控制）。
  后台重试成功→`add_chunks(require_digest=sha256)` 替换同名条目为带向量版本。
  补向量重试耗尽 / 数据预算不足 / 重试包丢失：**纯词法版本保留不删**（回执改为说明
  「已保留关键词检索版本，可直接提问」，不再谎称「仍未入库」）。
- **防覆盖**：补向量回填只在库内同名条目仍是这份内容（`sha256` 一致）时才提交；
  用户之后重发了同名新版文件时旧重试包直接放弃（`EntrySuperseded`），不会把新文件盖回旧内容。
- **给模型的提示（D5）**：检索走关键词模式（`mode="lexical"`）时，注入文本与 `search_file`
  返回末尾追加一句「当前为关键词匹配检索，未做语义检索……」。群回执文案不因此改变；
  `/file_status` 新增/调整：「嵌入模型」在 `off` 下显示「已关闭（embed_mode=off，纯词法模式）」、
  「检索模式」显示「纯词法(BM25，embed_mode=off 不调用向量模型)」、存在无向量文件时多一行
  「纯词法文件: N 个」、待重试项标注「补向量」。
- **无命中的语义（D7）**：纯词法模式下（`embed_mode=off`，或 `auto` 下查询 embedding 失败但词法
  索引在工作）查不到→ `mode="lexical"`、**不注入**；`unavailable` + 概要兜底只留给「向量不可用
  且 BM25 停用」的两路全挂。这保持了 v1.3.0「无命中不注入」的决策，不让纯词法常态触发概要兜底。
- **验收线（D6）**：≤ `direct_inject_max_chars` 的小文件仍走全文直注，不经检索、不受影响；
  大文件的语义改写/概括类问法在纯词法下命中率下降——已确认接受，不给词法索引另加补丁。
- **实现**：`VectorStore.add_file/add_chunks` 新增 `use_embedding` / `digest` / `require_digest`；
  `FileEntry` 新增 `sha256` 与 `has_vectors`；`VectorStore.lexical_active` 供「两路全挂」判定；
  重试循环体抽成 `_process_due_retries()` 便于单测直接驱动。

**测试**：新增 `tests/test_v1120_optional_embedding.py`（8 项：off 模式不调 embed + 纯词法检索、
关键词模式注入说明 + 无命中不兜底、降级入库/补向量升级/概要继承、重试耗尽保留词法版本、
不覆盖同名新版、auto 下查询失败无命中、工具返回说明、`/file_status`）。
变异验证两处：① D7 判定回退旧逻辑 → 2 项转红；② 去掉同名指纹校验 → 覆盖测试转红。
全量 `pytest tests/` 608 passed，根目录 `test_file_reader.py` 全绿。

## v1.11.5（2026-11-29）无扩展名纯文本嗅探 + 超上限改为截断并说明

真机 11-29 17:12 那份 7.4MB「附件」被追到了源头。它不是压缩包——是网文
《当茉莉花开时》，`7,419,538` 字节 / **2,562,228 字符**的合法 UTF-8 文本，
0 个控制字符、0 个 NUL。v1.11.4 补的 RAR/7z 魔数对它**一点用都没有**。

两道闸叠在一起：

1. **纯文本没有魔数。** `detect_format` 只认图片 / PDF / RTF / OLE / zip / rar /
   7z / bz2 / xz，纯文本一律返回 `("", "")`；而 QQ 又把文件名抹成「附件」，
   无扩展名 + 无魔数 ⇒ `无法识别文件格式（无扩展名且内容嗅探未命中）`。
   用原件逐字复现过，报错与真机完全一致。
2. **就算认出来，也会撞字符上限。** 改名为 `.txt` 再走一遍：
   `解析文本 2562228 字符，超过上限 2000000 字符（reader.parsed_text_max_chars）`。

改法：

- 新增 `sniff_text_encoding()`：读前 16KB，**NUL 一票否决**，然后 UTF-8 → GBK
  依次严格解码，控制字符（`\x00-\x1f` 除去 `\t\n\r`）占比超过 1% 判为非文本。
  只在**无扩展名**分支调用——有扩展名时走原分派，未知扩展名（`.dat`）仍拒绝，
  范围不扩大。用增量解码器（`final=False`）而非 `bytes.decode`：16KB 的截断点
  常落在多字节字符中间，`decode` 会因此抛错，把正常文本误判成二进制。
- 超上限从 **拒绝** 改为 **截断 + 明说**（v1.6.0 的裁决变更）：
  - 正文末尾追加 `[内容已截断] 原文共 N 字符，这里只有前 M 字符…**其余内容没有读到**`
  - 解析提示记一条 `原文 N 字符，超过上限 M（reader.parsed_text_max_chars），只读到前 K 字符`
  - 切点尽量回退到行边界（只在末 200 字符内回退），避免劈开半个词
  - 为什么改：v1.6.0 原意是「不能把读了一半当全文」，拒绝确实守住了这条，
    但代价是整份 256 万字一个字都拿不到。截断能拿到前 200 万（78%），
    且正文里的标记让模型无法把前 78% 当成全文——与 v1.11.3「共 166 页 / 只识别 8 页」
    同一思路：宁可少读，不可假称读完。
  - 踩到的坑：`rfind("\n")` 找不到换行返回 `-1`，而 `-1 >= cap-200` 恒真，
    会让 `kept[:cut]` 白砍最后一个字。测试 `test_non_pdf_text_limit` 当场抓住，
    已加 `cut > 0` 守卫。

版本 1.11.4 → 1.11.5（PATCH，无新增配置键）；`config_version` 同步，
仓库守卫 `test_video_message.py::test_config_defaults_v191` 强制两者相等。
`tests/test_v1114_archive_sniff.py::test_config_version_tracks_manifest` 从写死
`"1.11.4"` 改为比对 `_manifest.json`——写死的话每次 bump 都要改测试，守卫会失灵。
检索、分块、轮数配额、会话解析、预算逻辑均未改动。

**已知残留**：这份文件截断到 200 万字符后，按 `chunk_size=1024/overlap=128` 约
2,200 块、向量约 9MB，仍会走一遍完整 embedding（默认 `data_budget_mb=192` 够用）。
`.tar/.iso` 等罕见容器在没有扩展名时仍落进「无法识别」。

测试：新增 `tests/test_v1115_text_sniff.py`（14 例：UTF-8/GBK 嗅探、随机二进制 /
NUL / 控制字符密集 / 空文件仍拒、有扩展名路径不受影响、截断标记位置、行边界切分、
小文件不动、PDF 仍按页数）；`test_perf_v160.py::test_non_pdf_text_limit` 按新语义改写。
`pytest tests/` **600 passed**；`test_file_reader.py` 全部通过。
3 处变异各被抓住：不嗅探文本 → 3 红；恢复超限拒绝 → 5 红；去掉 `cut>0` 守卫 → 1 红。

---

## v1.11.4（2026-11-29）压缩包魔数辨识 + 失败通知说清「没有可读内容」

> 真机 11-29 17:12：用户发 7.4MB 文件（名「附件」、无扩展名），
> `17:12:56 文件处理失败：value_error | 无法识别文件格式（无扩展名且内容嗅探未命中）`，
> 紧接着 `17:13:20` 模型回复「这份七兆的收到了，你该不会是把一堆东西打了个包吧」。
>
> 同一批日志还验证了 v1.11.3 的去冲突已生效：17:13:41 入库名变成 `附件·3fda51`，
> `search_file` 报「已入库文件：附件、附件·3fda51」，两份内容各自可检索。

### 一、嗅探表缺压缩格式，报错没有行动建议

`detect_format` 的魔数表只覆盖图片、PDF、RTF、OLE、ZIP。RAR / 7z / bzip2 / xz
一律返回 `("", "")`，于是无扩展名时落到「无法识别文件格式（无扩展名且内容嗅探未命中）」
——用户看到这句话不知道该怎么重发。

插件本来就只支持 zip（单层解压），所以正确做法是**认出来再说人话**：

| 格式 | 魔数 | 文案 |
|---|---|---|
| RAR | `Rar!\x1a\x07` | 这是 RAR 压缩包，本插件不解压 RAR；请先解压再发其中的文件，或改用 zip（zip 支持单层解析） |
| 7z | `7z\xbc\xaf\x27\x1c` | 同上（7z） |
| bzip2 | `BZh` | 这是 bzip2 压缩包，本插件只支持 zip；请解压后重发，或改用 zip |
| xz | `\xfd7zXZ\x00` | 同上（xz） |

两处判定：扩展名在 `RECOGNIZED_UNSUPPORTED` 里（带 `.rar`/`.7z`/`.bz2`/`.xz` 后缀），
以及嗅探命中 `ARCHIVE_UNSUPPORTED`（名字退化成「附件」）。文案共用同一份字典，
不会漂移。判定位置在 v1.10.0 的图片魔数之后、无扩展名兜底之前，否则会先落进兜底。

**有意不认 gzip**：`.gz` 本就在 `SUPPORTED_EXTENSIONS` 里。若把魔数映射成 `"gz"`，
无扩展名的 gzip 会进入 handler、在内层再报一次「无法识别文件格式」（内层名字仍是
「附件」），比现状更绕。`test_gzip_magic_stays_unrecognized_by_design` 守着这条。

### 二、失败通知只说了状态，没说后果

原文案：`[文件状态] 用户上传了《附件》，读取失败：无法识别文件格式（…）`

这句话只讲状态，模型容易圆场成「收到了」。而且同一轮它确实这么做了。补一句事实：

> 这条消息没有任何可读内容：不要声称已读到，也不要用更早文件的内容代替它。

后半句针对的是真机那次的真实误读——17:13:13 那次 `search_file` 命中的是**更早文件**
（剧毒物品品名表）的片段，模型把那份内容当成了这份 7.4MB 的。

### 三、投递过程零日志

`_reply_error` → `_add_notice` → `_take_notice` → 注入，四个环节一条日志都没有。
出问题只能靠猜是「没投递」还是「投递了模型没理」。现在投递时打一行：

```
投递文件失败通知 1 条（会话 79588bdc…）：[文件状态] 用户上传了《附件》，读取失败：…
```

日志打在 `inject_file_context` 的调用点（那里一定有 ctx），`_take_notice` 保持纯状态机
——既有测试用 `SimpleNamespace` stub 直接调它，不该为了打日志给它加依赖。

### 四、验收

- `pytest tests/` **586 passed**（576 + 新增 10）；`test_file_reader.py` 全部通过
- 3 处变异各被抓住：删掉 RAR 魔数判定 → 2 红；去掉事实澄清 → 1 红；去掉投递日志 → 1 红
- 版本 1.11.3 → **1.11.4**（PATCH，无新增配置键）；`config_version` 同步
- 检索、分块、轮数配额、会话解析零改动

**未验证**：v1.11.3 的扫描件截断（需要一份几十页扫描件 PDF）、v1.11.4 的
RAR/7z 文案（需要真发一个 RAR）。以及 7.4MB 那份文件到底是哪种格式，仍未知——
如果是其他罕见格式（如 tar、ISO），嗅探仍会报「无法识别」。

## v1.11.3（2026-11-29）占位名不再互相覆盖 + 扫描件渲染前截断

> 真机 11-29 16:02 / 16:11 连续两次发「附件」：
>
> ```
> 16:02  16 万字《业余无线电爱好者实用手册》→ 入库 `附件` 204 块
> 16:11  另一份 166 页扫描件（2.1MB）      → 入库 `附件` 3 块（1797 字）
> 16:12  search_file 只返回 1797 字全文；模型的 reasoning 里写
>        "The 已读文件内容 says 《附件》全文 is about 诡辩的起源...
>         wait that seems unrelated to 《业余无线电手册》"
> ```
>
> 表面看这轮是成功的（模型最后正确答出「是讲诡辩的书，166 页」），底下是两个静默故障。

### 1. 占位名互相覆盖，整份文档被顶掉（数据丢失）

`vector_store.py` 的 `self._files[entry.file_name] = entry` 是**刻意的同名替换**
（注释：同名替换：先删旧词法文档，再登记新文档），对「同一文件重发」完全正确。
但它分不清「同一个文件」和「两个不同文件恰好都叫『附件』」——而 QQ 无后缀附件的
`name` 恒为「附件」（适配器填的占位名），于是第二份把第一份整份顶掉。

证据链：16:11 之后 `文件全文直注（1797 字 ≤ 阈值 6000）` 连打三次——若 204 块
（16 万字）还在，合计远超 6000，不可能走直注。

修法：新增 `_PLACEHOLDER_FILE_NAMES` 与 `_dedupe_placeholder_name()`，在 `add_file` **之前**
把占位名与已入库名冲突的文件改名为 `附件·<sha256 前 6 位>`。

- 只在「占位名 + 该名已存在」时改名；真名（`报告.pdf`）永不改动
- 同一份文件重发会在更早的 sha256 缓存分支直接返回，不会走到改名
- 改名后 `parse_record["name"]` 同步，公告/回执/检索都显示实际入库名
- 已知残留：`_hash_index` 被裁剪后重发同一文件，可能以 `<原名>` 与 `<原名·指纹>` 各存一份
  （内容相同，不影响检索，可接受）

### 2. 扫描件 PDF：166 页渲染完只识别 8 页，日志却说识别了 166 页

`_pdfium_render_pages` 把 166 页**全部**渲染成 72DPI PNG 进内存（`解析=27.39s` 的大头），
而 `[image].max_images_per_file`（默认 8）的截断发生在 `fr_image.prepare_candidates`——
158 页渲染完直接丢弃。更糟的是 `_read_pdf` 的提示用 `rendered`（渲染页数）冒充识别页数：

```
PDF 无文字层，已按图片识别前 166 页   ← 实际只识别 8 页
```

模型据此以为读完了整本 166 页，实际只有前 8 页的内容可引用（「166 页」这个数字是从
`[图片 1/166]` 的编号里读出来的元数据，不是内容）。

修法：

- 新增模块级 `_PDF_SCAN_IMAGE_LIMIT` + `set_pdf_scan_image_limit()`，由插件在
  `_apply_image_config()` 里用 `[image].max_images_per_file` 同步（每次取用前都同步，
  理由同预算护栏：护栏值必须始终等于配置值）
- `_scan_page_limit(total, max_pages, image_limit)` 在**渲染前**取三者最小值，
  不再先渲染后截断
- `_scan_limit_note()` 输出完整信息：`PDF 共 166 页（扫描件/无文字），已渲染前 8 页送识别，
  其余未识别（上限来自单文件图片上限 8 张（[image].max_images_per_file））`
- `_read_pdf` 的提示改为「本次按图片识别 N 页」，不再暗示整本都读了

### 版本与配置

- 插件版本 `1.11.2` → `1.11.3`（PATCH，无新增配置键）
- `config_version` → `1.11.3`（同步 manifest，仓库守卫要求两者相等）
- 检索 / 向量化 / 分块 / 轮数配额 / 会话解析零改动

### 测试

- 新增 `tests/test_v1113_placeholder_and_scan.py`（8 个用例）：占位名撞名改 `·<指纹>`、
  真名不改、无冲突不改、无指纹不改名、`_scan_page_limit` 五种组合、配置同步即时生效、
  截断文案三项齐全、旧文案已删除（静态守）
- 3 处变异验证：去冲突恒返回原名 → 1 红；不注入扫描件上限 → 1 红；渲染不按上限截断 → 1 红
- `pytest tests/` 576 passed；`test_file_reader.py` 全部通过

### 已知未解（不在插件侧）

真机 16:11–16:13 期间 `A_Memorix.FactDeduplication` / `ChatSummarization` /
`EpisodeSegmentation` 多次 `LongCat-2.5` 网络超时（30s 打满、重试耗尽后切换模型）；
另有 `corpus-callosum` 插件驳回 Replyer 一次导致重生成。均与 file-reader 无关。

---

## v1.11.2（2026-11-29）修检索 query 被消息头污染 + 文件占位文本轮次注入概览

> v1.11.1 交付后真机复测（11-29 15:38~15:43）：**概要修好了**（`已生成文件 附件 的概要（444 字）`，
> 对比 v1.11.0 的「0 字」）、**公告与描述也都生效**（`request_items[91]` 是新文案，
> `15:39:40` tool_search 返回的 search_file 定义是新版）。
> 但「唤醒后没内容可看」仍在，根因换到了另一处。

### 1. 检索 query 被宿主的 `<message …>` 头污染

真机 `request_items[32]`（15:38:08 的文件消息）序列化形态：

```
parts[0] = "<message msg_id=\"1000000001\" time=\"15:38:08\" user=\"用户B\">\n"
parts[1] = "[文件] 附件，大小: 1190685"
```

而 `_extract_last_user_query` 只取**第一个**非空 text part（循环里第一次命中就 `return`），
于是检索 query 变成那个消息头——**零语义**。后果二选一：无命中（v1.3.0 决定不注入），
或命中一堆无关片段灌给 Replyer。两种都让模型只能回「你到底想让我从里面找啥」。

- `_extract_last_user_query` 改为拼接该 user item 的**全部** text parts，再剥掉开头的
  `<message …>` 标签
- `_collect_user_queries`（追问改写取历史 query）同样修正——否则「上一问 + 当前问」
  会把两轮的 `<message …>` 头一起拼进去
- 普通消息同样受益：query 从「消息头 + 正文」变成纯正文

### 2. 「只发了文件、还没提问」的轮次改注入文件概览

v1.11.1 加的概览兜底认的是 `<plugin_proactive_task …>` 文本，但那轮 **replyer 的最后一条
user item 是文件消息**（proactive 文本只进 Planner 侧），所以条件永远不成立——
真机日志里也确实没有 `文件就绪唤醒轮：注入文件概览代替检索` 这一行。

- 新增 `_is_file_placeholder_query()`：整条消息只有一个文件占位（`[文件]` / `[视频]` /
  `[音频]` / `[图片]` / `[附件]` / `[unsupported]` + 可选 `，大小: N`）时命中
- 带正文的形态**不**命中（`[文件] x.pdf，大小: 1024 帮我总结` 要照常检索）
- 命中时注入 `_build_ready_overview()`（文件名 / 段数 / 字数 / 概要），proactive 分支保留
- v1.3.0「检索无命中不注入」的决策不变；空文本（纯表情消息）仍不注入

### 版本与配置

- 插件版本 `1.11.1` → `1.11.2`（PATCH，无新增配置键）
- `config_version` → `1.11.2`（同步 manifest，仓库守卫要求两者相等）
- 检索算法（向量 / BM25 / RRF 融合 / 分块 / 轮数配额）**零改动**

### 测试

- 新增 `tests/test_v1112_query_extraction.py`（11 个用例）：两段式/单段式提取都剥头、
  只取最后一条 user item、历史 query 也剥头、占位识别四种形态、「文件+追问」不误判、
  占位轮注入概览且不触发 embedding、追问轮仍走检索、小文件仍全文直注、
  proactive 分支回归、空文本仍不注入
- 2 处变异验证：不剥 `<message …>` 头 → 5 红；去掉占位文本分支 → 1 红
- `pytest tests/` 568 passed；`test_file_reader.py` 全部通过
- 测试环境：maibot-plugin-sdk 2.23.0（devkit venv）

### 已知未解（不在插件侧）

真机 `15:39:35`–`15:43:13` 之间 Planner 连续 **16 轮** reasoning 都写「先调一次 search_file」，
实际每轮发出的却是 `search_and_play_music('placeholder')`（被 music-request 的点歌闸门
`block:no_echo_no_intent` 拦下，没有真的放歌）。原因是 `search_file` 为 deferred，
每轮都要 `tool_search` 才进 tools 数组；工具不在数组里时模型退化成调名字相近的音乐工具。
devkit 的 SDK 2.23.0 里 `@Tool` 没有 `core_tool` / `visibility` 参数，**插件侧无法把它设成
常驻工具**，这条路堵死。

---

## v1.11.1（2026-11-29）修「唤醒后没内容可看」的三个断点

> v1.11.0 的私聊唤醒**链路是通的**：真机 planner 记录的 `request_items` 里能看到
> `<plugin_proactive_task id="proactive:org.mai-mai.file-reader:…">`，模型也正确理解
> （reasoning："The file is now parsed: 204 段, ~165375 字"）。
> 但唤醒之后它**手上什么都没有**，三个断点叠加，最后只能回
> 「这份终于能读了，两百来段、十六万字；你想让我拿它做什么？」

### 1. 概要 max_tokens 不再等于「字数」

`[reader].summary_max_chars=500` 同时被写进 prompt 的「不超过 500 字」和 `max_tokens`。
真机宿主日志：`模型LongCat-2.5 因为达到最大输出 token 限制（max_tokens=500，任务=utils）`——
带思考的模型把 500 个 token 全花在 reasoning 上，`success=True` 但 `response=""`，
而旧日志照样打「已生成文件 附件 的概要（0 字）」，排查时看不出异常。

- `max_tokens` 改为 `max(summary_max_chars * 2, 1200)`（中文 1 字约 1~1.5 token，再给思考留余量）
- prompt 里的「不超过 N 字」仍用 `summary_max_chars`，截断也仍按字数
- **`success=True` 但正文为空按失败处理**：打 warning「概要返回空文本（模型可能把 N token
  预算用在思考上）」，返回空串，由调用方写入 600s 冷却——不再打印「已生成」

### 2. 唤醒轮改注入文件概览，不再拿元指令当检索 query

`inject_file_context` 取「最后一条 user item 的文本」当检索问题。而 proactive 轮的最后
一条 user item 正是插件自己注入的 `<plugin_proactive_task …>插件请求你主动处理一轮聊天…`。
拿这段元指令去 embed 一份 16 万字的文档几乎必然无命中，而 v1.3.0 的决策是
**无命中就不注入**；概要又是空的（见第 1 条），兜底也进不去 → 零注入。

- 新增 `_is_file_ready_proactive()`：识别 `<plugin_proactive_task` + 本插件 `plugin_id`
- 命中时不检索，直接注入「文件名 / 段数 / 字数 / 概要（就绪则附，否则写明「概要尚未生成，
  需要具体内容请用 search_file 检索」）」，`kind="ready-overview"`
- **只认本插件的 proactive**：别的插件（定时提醒等）的主动任务不受影响
- 小文件仍先走全文直注，概览不会抢走全文
- **不动** v1.3.0「检索无命中不注入」的决策——兜底只加在唤醒轮这一个分支

### 3. 公告去掉空头支票，与 persona 对齐

`announce_file_context` 四段（文档/音频/视频/图片）原本写：

> 本会话已读入文件：《附件》（合计约 165375 字）。**相关片段会在生成回复时自动附上**，
> **规划阶段不需要再调用文件读取工具**；需要精确定位某段时用 search_file。

前半句在 16 万字 + 唤醒轮下不成立（见第 2 条）；后半句在语义上等于「不要查」，
与 persona 的「凡是需要两次以上查询的任务，必须派发 subagent」互相抵消——真机 reasoning
显示模型至少四次想调 `search_file` 又放弃。

- 非直注供给措辞：「相关片段会在生成回复时自动附上」→「相关片段会按你的问题检索后自动附上」
  （直注分支的「全文会在生成回复时自动附上」不变，`test_audio` / `test_file_reader` 依赖它）
- 出口指引（四处）：「规划阶段不需要再调用文件读取工具；需要精确定位某段时用 search_file。」
  →「需要具体内容时用 search_file 检索；要多次检索或会返回大量原文，派 subagent 并把
  search_file 授权给它。」

### 4. 工具描述去掉「你也可以自己连续查几次」

v1.11.0 刚加的这句与 persona 里「禁止自己连续调用检索工具超过两次」方向相反，
真机 reasoning 反复「先试试 search_file」又放弃，就是在两条指令之间摇摆。
改为「需要多次检索、或会返回大量原文的任务，请派发 subagent 并把 search_file 授权给它」。
其余四条契约（小文件返回全文、无命中文案逐字、最多 2~3 次、task 自包含）不变。

### 版本与配置

- 插件版本 `1.11.0` → `1.11.1`（PATCH：文案 + 缺陷修复，**无新增配置键**）
- `config_version` → `1.11.1`：仓库守卫 `tests/test_video_message.py::test_config_defaults_v191`
  直接断言 `config_version == manifest.version`，PATCH 也必须同步（v1.9.2 同样如此）
- 检索 / 向量化 / 分块 / 轮数配额 / 会话解析算法零改动

### 测试

- 新增 `tests/test_v1111_ready_overview.py`（12 个用例）：max_tokens 公式、空正文按失败处理
  并进冷却、正常概要仍写入、唤醒轮注入概览且不触发 embedding、概览含/缺概要两种形态、
  非本插件 proactive 不兜底、小文件仍走全文直注、公告新措辞（含直注契约保留）、
  描述不含「自己连续查几次」、config_version 与 manifest 同步
- 更新 `test_file_reader.py` 的 `max_tokens == 500` 断言为 `max(字数×2, 1200)`
- 2 处变异验证：`token_budget` 退回 `max_len` → 1 红；去掉唤醒轮分支 → 3 红
- `pytest tests/` 557 passed；`test_file_reader.py` 全部通过
- 测试环境：maibot-plugin-sdk 2.23.0（devkit venv；未装 jieba，BM25 走 bigram 兜底）

---

## v1.11.0（2026-11-29）search_file 描述引导多轮检索 + 群聊不公告已读入 + 私聊入库完成唤醒

> 起因是两条使用体验反馈：**群里别人互传的文件会被 bot 当自己的接话**、
> **私聊发了文件只得到「还在读」，解析完就没有下文**。
> 同一批还补了 `search_file` 描述缺多轮检索信号的问题（Planner 查一次不中就放弃）。

### 1. `search_file` 描述：补多轮检索与子代理派发指引

**先纠正一个机制误解**：MaiBot 1.4.x 里插件工具默认确实是 `deferred`
（`src/plugin_runtime/component_query.py` 的 `_get_tool_visibility`：无 `visibility`
metadata 且 `core_tool` 为假 → `deferred`），但 `deferred` **不等于「只在子代理可见」**。
宿主 `runtime.build_deferred_tools_reminder()` 会把每个 deferred 工具的
`name: 完整描述` 写进每轮 Planner 的 `<system-reminder>`，Planner 经 `tool_search`
发现后也能**自己直接调用**（`reasoning_engine._build_action_tool_definitions`，
`active_specs = visible + discovered`）。也就是说这段描述每轮都在 Planner 眼前，
改它直接生效，不需要靠子代理转达。

描述本体做三处增补（原有语义逐字保留）：

| 增补 | 原因 |
|---|---|
| 「群聊里文件不一定是发给你的：与当前对话无关时不必主动检索」 | 群聊没有相关性闸门（`enable_group` 只管读不读） |
| 「若公告或提示说文件仍在解析……不要反复重试，等入库后再查」 | 解析未完成时 `search_file` 返回的也是「未检索到相关内容」，与新加的「换关键词再查 2~3 次」正面冲突；而 `_parsing_notice` 又明确要求「不要重复调用文件读取工具」 |
| 「你也可以自己连续查几次；片段量很大时建议派发 subagent」 | 原描述只写了子代理路径，容易让 Planner 以为不能自己查 |

保留不动的四条契约：「小文件会直接返回全文」（对应 `direct_inject_max_chars` 直注路径）、
「未在文件中检索到相关内容」逐字（无命中文案）、「最多再试 2~3 次」（`_touch_injected`
→ `_tick_rounds_once` 按 `(session, query_key)` 120s 去重，`file_max_rounds` 默认 20）、
「把 search_file 授权给它」+ task 自包含（子代理看不到聊天记录）。

**没有**加 `visibility="visible"` / `core_tool=True` —— 保持 deferred 是本轮的设计意图。

### 2. 群聊不再公告「已读入文件」（`[reader].announce_in_group`，默认 false）

群里任何成员发的文件都会解析入库（`enable_group` 默认 true，且没有「是否 @bot」判断），
而 `announce_file_context` 又会公告「本会话已读入文件：《x.pdf》，全文会自动附上」。
这条公告等于替上传者把文件推到 Planner 面前，它就会主动拿别人的文件接话。

- 群聊默认**不**公告「已读入文件」（文档 / 音频 / 视频 / 图片四段全压）
- 「正在解析」状态**保留**：它防的是模型断言「内容缺失」（v1.3.9 真机事故），压掉会制造反向误判
- 私聊行为完全不变
- 压掉后若 `parts` 为空则直接返回 `continue` —— `_inject_items` 无条件追加 item，不拦就会注入一条空公告
- 需要旧行为时置 `announce_in_group = true`

### 3. 私聊入库完成唤醒 Planner（`[reader].notify_when_ready`，默认 true）

`silent_success=true` 与 `ack_min_chars=0` 双默认关闭，加上 `_parsing_notice` 只注入
Planner、不发聊天，导致私聊里文件解析完成后**没有任何消息**，用户不知道何时能问。

修法走 `maisaka.proactive.trigger`：宿主注入的原文是「插件请求你主动处理一轮聊天……
**自行决定是否回复以及如何表达**」，语气仍归 persona。

- 仅在**私聊** + `notify_when_ready=true` + 解析耗时 ≥ `_NOTIFY_MIN_SECONDS = 10` 秒时触发
- 插件**不直发**聊天消息 —— 直发「已读取《x》，共 N 段」是 v1.3.7 否决过的做法（与人格化回复并列）
- 任何异常（能力未授权 / 流不存在 / 策略拒绝）只记 warning，绝不影响入库
- 10 秒门槛用类常量而非配置键：本次只新增两个键，配置面不再膨胀

**`_manifest.json` 的 `capabilities` 必须追加 `maisaka.proactive.trigger`**：这是运行时硬授权
（`host/authorization.py` 只永远放行 `api.replace_dynamic`，其余按
`payload.capabilities_required` 建令牌），漏声明会得到「插件 X 未获授权能力」而静默不唤醒。

### 版本与配置

- 插件版本 `1.10.0` → `1.11.0`（MINOR：新增配置键与新行为，参照 v1.10.0 加 `[image]` 整节的先例）
- `config_version` `1.10.0` → `1.11.0`：新增 `[reader].announce_in_group` / `[reader].notify_when_ready`，
  存量 `config.toml` 不含新键，需在 WebUI 保存一次或删除后重新生成
- 检索 / 向量化 / 分块 / 轮数配额 / 会话解析算法**零改动**

### 测试

- 新增 `tests/test_v1110_injection_scope.py`（11 个用例）：群聊不公告 / 私聊照旧公告 / 开关恢复 /
  群聊仍公告解析中 / 两个新键默认值 / 私聊唤醒一次且 intent 带文件名 / 群聊不唤醒 /
  短耗时不唤醒 / 开关关闭不唤醒 / 能力失败静默且入库不受影响 / config_version 断言
- 3 处变异验证：移除唤醒调用 → 2 红；群聊照旧公告 → 1 红；去掉耗时门槛 → 1 红
- `pytest tests/` 545 passed；`test_file_reader.py` 全部通过
- 测试环境：maibot-plugin-sdk 2.23.0（devkit venv）；该 venv 未装 jieba，BM25 走 bigram 兜底

---

## v1.10.0（2026-11-26）会话隔离修复 + 内嵌图片视觉化 + jieba 分词 + zip 单层

> **本条目合并两批改动，同属一个版本号。** 2026-11-26 21:18 已提交的
> `490ce5d`（图片准确原因 / 二进制改名防护 / 双下载合并）当时号记为 1.10.0 但**从未发版**
> （tag 只到 v1.9.1），所以这一版是 1.10.0 的**首次正式发布**，新能力直接并入，
> 不再另起 1.11.0。插件版本、`config_version`、manifest 三者一律 `1.10.0`。
>
> 起因两批真机日志：
> - **11-26 00:36**：一张 png 触发三处问题（下载两遍 / 报「无法识别文件格式」/ 只说「不支持的文件类型」）；
> - **11-26 21:39**：跨会话内容串用——`search_file` 拿错会话的转写当"本次文件内容"，
>   另有「文件里的图片读不出来」「检索偶尔字面命中差」「zip 里的截图全军覆没」。
>
> 四项新能力按依赖顺序落地：**分词（底层检索）→ 图片通道（新能力）→ 解析层媒体旁路（供给）→
> 插件接线（串起来）**；会话隔离独立于四项之外，是安全边界修复。

### 1. 会话隔离修复（D11，真机 11-26 21:39）

> 日志：会话 A 刚入库一段 mp3 转写，会话 B 里有人问「这个文件讲了什么」，
> `search_file` 没传 `session_id`（或传了 B 但 B 无文件），旧逻辑**回退到最近入库会话**，
> 把 A 的转写当成 B 的文件内容塞进上下文——内容串会话，属于越权级别的错误。

修法：按「**归属是否已知**」二分，而不是按「有几个会话」二分。

| `session_id` | 该会话有文件 | 行为 |
|---|---|---|
| 有值（已知） | 有 | 正常检索 |
| 有值（已知） | 无 | **明确拒绝并说明会话隔离**，绝不跨会话取内容 |
| 空（未知） | 恰好 1 个会话有文件 | 定位到该会话（唯一性推断，不是回退） |
| 空（未知） | 多个 / 0 个 | 要求指明会话，或如实报告空库 |

关键判据：`session_id` **有值就是归属已知**。已知却查不到，答案就是「这个会话没有文件」，
而不是「那你可能要的是别人的文件」。旧规则「唯一会话就回退」对已指明会话的请求是越权。

### 2. 文件内嵌图片视觉化（D4=C / D3=A）

文件里的图片现在能读懂了。走**宿主自己的** VLM 任务，不新增 `base_url/api_key/model`——
宿主已配好 `model_task_config.vlm`，插件再要一套密钥是重复配置且必然配错。

**两条入口**（D4=C 裁决：两条都要）：

1. **`file` 段直送的图片文件**：整份就是一个图，直接走 VLM，产出带【图片理解】头部的文本入库；
2. **内嵌图片**：docx/pptx/xlsx 的 `word|ppt|xl/media/`、ODT/ODP/ODS 的 `Pictures/`、
   扫描件 PDF 整页、zip 内图片——解析期间经 `collect_media` **旁路**收集，
   解析返回后统一送 VLM，描述拼在正文之后，带 `───── 文件内图片（共 N 张，识别 M 张）─────` 分隔头。

**为什么必须走旁路**：`SUPPORTED_EXTENSIONS` 的签名是 `Callable[[str], str]`（同步、只返回字符串），
改签名会炸掉整张分派表。改用 `ContextVar` 收集器——`asyncio.to_thread` 会复制当前 context，
所以并发文件各自看到自己的容器，与既有的 `collect_parse_notes` 完全同构。

**四道闸门**（省钱，先过滤再送模型）：

| 闸门 | 默认 | 拦什么 |
|---|---|---|
| 单张大小 | ≤ 2MB | 20MB 高清扫描图 token 成本极高 |
| 最小边长 | ≥ 64px | 图标 / 项目符号 / 装饰线 |
| 最小字节 | ≥ 4KB | 压缩后无信息量的小图 |
| 最大宽高比 | ≤ 10:1 | 分隔线 / 横幅 |

尺寸解析**零依赖**：PNG(IHDR) / GIF / BMP(负高度取绝对值) / JPEG(扫 SOF 段) / WebP(VP8X/VP8L/VP8)。

**去重**：同一 logo 在 8 页 ppt 里出现 8 次只识别 1 次（按字节 sha256）。

**日预算**：30 张/天（`image.daily_budget`），**按张累计**——一份 8 图文档吃 8 个名额。
三条语义一起生效：
- **部分放行**：只剩 3 个名额就识别 3 张，其余跳过但正文照常入库（不整份拒绝）；
- **失败退回**：VLM 报错/超时退回名额（没花的钱不该记账）；
- **惰性滚动**：比对 `time.strftime("%Y-%m-%d")`，跨天自动清零，不引定时任务。

**失败静默（D5 底线）**：图片是增强项。单张失败只影响这一张；**整批全失败时正文照常入库**，
只在 `parse_notes` 留原因、**不留分隔头**（否则入库文本以悬空分隔线开头）。
扫描件 PDF 正文为空时直接把描述当正文，也不打分隔头。

**Planner 公告第三次同类防护**：明说「已由视觉模型看过并写成描述文本入库」+
「不要声称自己看不了图片」。前两次是 v1.5.1 音频、v1.8.0 视频——同一个坑
（planner 按「mp3/图哪来文本」自我否定）第三次翻版，这次直接预防。

**`is_image` 元数据全链路**：`vector_store.FileEntry` / `EmbeddingFailed` → `add_file` →
重试包 → 重试循环 → Planner 公告单列 → `/file_status`。

**并发 2 路 + 失败退回**：瞬时 8 路 VLM 容易撞限流，默认 `concurrency=2`，与 `embed_concurrency` 同口径。

**`config_version` 不升版的替代保障**：`_apply_image_config()` 在 `on_load`、`on_config_update`
以及**三个使用点（`_read_image_file` / `_append_image_descriptions` / `cmd_status`）各自调用一次**。
预算是成本护栏，护栏值必须始终等于配置值——依赖「每条配置生效路径都记得同步」迟早漂移，
而漂移的表现是「预算设了 30 却花了 300」，且不报错。热重载只改 `limit`、不动 `_used`，
否则改一次配置就能绕过预算。

### 3. 图片送模型前压缩（D12-D21）

图片在进 VLM 之前先本地压一遍。两个目标同时要（D12）：**救超限图**（2.5MB 的正常截图
以前直接被「超过单张上限」拒掉）+ **统一降采样**（手机原图 4000×3000 压到长边 2048）。

#### 为什么长边是 2048（D13）

OpenAI high-detail 的预处理是「装进 2048×2048 框（不放大）→ 短边收到 768 → 切 512×512 tile
→ `85 + 170 × tiles`」。所以长边压到 2048 与 provider 自己压**结果一致**，但省下大半传输字节；
再往下压（1568）纯损失小字清晰度。

> ⚠️ **不省 token**。provider 无论如何都会压到同一尺寸，4000×3000 与 2048×1536 都是相近 tile 数。
> 本版买的是**传输字节、超时风险、请求体上限**，不是省钱。若将来换到会因超大分辨率直接报错的
> 自建端点（vLLM + Qwen-VL 的 `max_pixels`），压缩才从「优化」变成「必需」。

#### 为什么 WebP 不是 JPEG（D18）

本机实测（devkit venv，Pillow 12.3.0，长边统一 2048）：

| 场景 | PNG | JPEG q85 4:4:4 | **WebP q85 method=2** | vs JPEG |
|---|---|---|---|---|
| 文字表格截图 | 633 KB | 305 KB | **175 KB** | **−42%** |
| UI/代码截图 | 273 KB | 175 KB | **73 KB** | **−58%** |
| 自然照片 | 4291 KB | 1214 KB | 1211 KB | −0% |
| 图表 | 11 KB | 62 KB | **8 KB** | **−87%** |
| ⚠️ 纯随机噪声（反例） | — | 2592 KB | 4656 KB | **+80%** |

画质（文字截图，逐像素对比原图）：JPEG q85 平均误差 0.55 / P99 9 / max 30；
**WebP q85 m2 平均误差 0.34 / P99 6 / max 19** —— **体积小 41% 且画质更好**。
原因是 WebP 的预测模式对文字这类强边缘更聪明，不必靠色度子采样让步。

编码耗时（单张截图 / 照片）：m0 89/203ms、**m2 137/330ms**、m4 331/827ms、m6 490/1514ms。
m2 是性价比拐点；m4/m6 只再省 2% 而耗时翻 2–4 倍。8 图批量约 1.1s，而 8 张 VLM 调用本身
12–24s ⇒ 压缩不是瓶颈。

> **出处声明**：这张表是本轮自建实测，不是引用外部数据。调研过的 GitHub 实现
> （vimGPT 固定 1080 长边存 PNG、Openaibot 按 `detail` 分层、`langchain_core` 完全不压、
> `unstructured` 的 `pdf_image_dpi`）都没有「WebP vs JPEG 在 VLM 预处理场景」的横向对比，
> 也没有「用 VLM 反馈闭环调质量」的成熟实现（成本高、不确定性大，不做）。

#### 压缩阶梯与两级保险

| 档 | scale | 质量 | 格式 |
|---|---|---|---|
| 1（首次） | 1.00 | q0=85 | WebP method=2 |
| 2（重试 1） | 0.85 | max(70, q0−10)=75 | WebP method=2 |
| 3（重试 2） | 0.70 | 70（硬地板） | WebP method=2 |

每档同时降尺寸与质量；`≤ max_image_mb` 立即返回。三档都超 → 报
「已压缩至 X MB 仍超过单张上限 Y MB（质量已降至 70 地板）」，`compress_note` 里给准确原因。

**D20 退回链**：WebP 在纯噪声上比 JPEG 大 80%，所以任一步若**压完比原图还大**，
按序退 `WebP(q) → JPEG(q, subsampling=0) → 原图`。只对当前这一档换编码器，不重跑阶梯
（重跑耗时翻倍）。三者都变大则返回原图并记「压缩后反而更大，已用原图」——
**负优化不如不压**。

#### `max_image_mb` 语义变更（这是本版最需要留意的一点）

| | v1.9.x | v1.10.0 |
|---|---|---|
| `max_image_mb` | **硬拒线**：超了就跳过识别 | **压缩目标**：先压到这条线以下再判 |
| `compress_max_input_mb` | 不存在 | **硬拒线**：超了不解码直接拒（防解压炸弹，默认 20MB） |

顺序即语义（D15）：压缩必须插在闸门（`filter_reason`）**之前**。若放在
`prepare_candidates` 之后，超限图会先被 `continue` 掉；更早的 `_read_image_file` 磁盘预检
也会先 raise —— 压缩永远跑不到，「救超限图」就是空话。

`compress_max_input_mb` 取 **20 而非 32**：`reader.max_file_size` 与 `MediaCollector.limit_bytes`
都是 20MB，32 在插件内不可达 = 死代码。

#### 安全与确定性

- **两道解压炸弹闸门**：入口字节（`compress_max_input_mb`）+ 解码前像素（`compress_max_pixels`，
  默认 4e7 ≈ 8000×5000）。一张声明 20000×20000 的 PNG 解码要 1.6GB，必须在 `Image.open` 之前拦。
- **确定性**（去重的前提）：不写 EXIF / 不写 tIME / 不传 `exif=`。同输入必须同字节，
  否则 `ExtractedImage.digest`（sha256）去重失效 —— 一份 docx 里同一个 logo 会被识别 20 次。
- **`fmt` 与字节必须同步**：宿主 `_parse_data_url_image` 强校验 `data:image/` 前缀，
  改了字节不改 `fmt` 会拼出「声称 png 实为 webp」的 data URL，到模型端才 400。
- **批内串行而非并发**：8 张 4000×3000 并发解码峰值内存约 350MB（真机 4GB / `data_budget_mb=192`
  承受不起），串行峰值≈单张 60MB。
- **BMP / GIF 强制重编码**：它们不在宿主透传白名单
  （`SUPPORTED_OPENAI_IMAGE_FORMATS = {"jpeg","png","webp"}`，`openai_client.py:125`）里，
  宿主会解码后**重存成 PNG**，体积回到未压缩量级。所以快速通道对它们不生效，必须转 WebP/JPEG。
- **不放大**：`target >= long_edge` 直接返回，阶梯 scale 只缩不放。

#### 端点兼容性（已核实宿主源码）

`MaiBot-host-1.4.8/src/llm_models/model_client/openai_client.py:125` 定义
`SUPPORTED_OPENAI_IMAGE_FORMATS = {"jpeg", "png", "webp"}`，`:345-346` 命中即**原样透传**
（对比 gif 会被 `seek(0)` 转 PNG）。WebP 在白名单里 ⇒ 链路通。

另注：宿主自己的回复图片走 `_resize_reply_image`（`reply_prompt.py:66`），策略是
「有透明→PNG，无透明→JPEG q95」，它没选 WebP。这不影响插件侧，但说明这条路上 webp 属
「可用但非常规」，所以留了 `compress_format` 配置项 + D20 退回链应对不确定性。

#### Pillow 从「可选」升为 manifest 硬依赖（D16）

v1.10.0 图片通道原本把 Pillow 当可选（只用于 PDF 扫描页 `to_pil()`）。压缩需要长边缩放
+ WebP 编码，没有标准库替代，只能升为必需。`fr_image_compress.pil_available()` 仍保留哨兵降级：
缺库时「不压缩、原图直送」，绝不让插件 import 失败（手工部署装漏的防线）。

#### 不碰 PDF 扫描页渲染（D17）

PDF 扫描页仍按 72 DPI PNG 渲染。实测照片型扫描页 72 DPI PNG 约 1.36MB（逼近上限），
而 150 DPI JPEG q85 只有 894KB 且像素多 4 倍 —— 但按页类型分流是独立一版的事，
本版只在 `file_parser._pdfium_render_pages` 留了待办注释。

### 4. BM25 分词器可切 jieba（`reader.tokenizer`）

默认 `bigram`（按二元组切，零依赖）不变；可选 `jieba`（按中文词切，「第三章」「注意力」能整体命中）。
代价：常驻内存 +48MB、分词慢约 8 倍。切换后对**之后新入库**的文件生效（索引不落盘，无需重建）。
jieba 未安装或初始化失败时**自动退回 bigram** 并记一条原因，不会让插件起不来。

`/file_status` 新增分词器行：「切了 jieba 却没生效」是排查检索变差的第一个分叉点。

`jieba` 已在 manifest 声明为 `python_package`（`>=0.42,<0.43`）——它不是硬依赖，
但声明后插件中心会代为安装，用户不需要手动 pip。

### 5. zip 压缩包单层解析（D8=A）与 gz 内层图片

`zip` 现在能读了，但**只做单层，不递归**。覆盖的真实场景：群里有人把一堆截图打包发上来。
递归是压缩炸弹的典型载体，要额外写深度限制 + 累计字节 + 路径穿越防护，收益不抵成本。
成员分四类：图片 → 媒体旁路走 VLM；嵌套压缩包 → **跳过并计数**（不给"看起来成功了但里面没读"的错觉）；
音视频 → 跳过并说明；文档类 → 解到临时文件复用既有解析器。
「实际读取字节」计入 `_MAX_UNCOMPRESSED_BYTES`（与 gz 同一套预算），路径穿越（绝对路径 / `..`）一律跳过。

**gz 内层图片（真实缺陷）**：`shot.png.gz` 解压后直接走同步解析入口，那里对图片一律拒绝，
于是用户明明已经把图发过来了，却被告知「图片请直接在聊天框发送」——提示自相矛盾。
现在内层命中图片扩展名时改交媒体旁路；**没有收集器**（图片通道关闭）时保持旧行为明确拒绝，不静默返回空串。

### 6. 图片文件给准确原因 + 二进制改名防护 + 同一文件不再下载两遍

> 真机 11-26 00:36 日志：群成员上传一张 `2199081` 字节的 png。三处同时暴露：
> ① 同一个文件被**完整下载两遍**（`已下载 … 2.10MB` 出现两次，间隔不到 2s）；
> ② 解析报 `无法识别文件格式` / `不支持的文件类型: .`（占位名「附件」无扩展名，
>    内容嗅探又只认文档魔数、不认图片魔数）；
> ③ 群里收到的是一句笼统的「不支持的文件类型」，用户看不出问题在「这是图片」。
>
> 三件事都在「下载之后、解析之前」这一段，但根因各自独立，分三处修。
> **注**：第 ② 项当时按「独立图片不做识别」裁决只给原因；本次（第 2 节）已把图片通道做掉，
> 所以 `.png` 现在会真正识别，这条原因只在「改名伪装」等场景生效。

#### 5.1 同一文件被下载两遍（资源浪费 + 双份 embedding 风险）

群文件上传会产出**两条独立消息**：
- A. 真实 file 段：占位名「附件」、`file_id=A`、`file_size=2199081`；
- B. `[文件] xxx.png，大小: 2199081` 降级文本通知：真名、**没有 file_id**。

两者 `file_id` 不同 ⇒ v1.3.8 的「按 id 去重」必然漏；名字也不同 ⇒ `_file_identity`
的 `(name, size)` 兜底同样失效。`strong_key`（规范化路径）校验发生在**下载之后**，
挡得住第二次解析、挡不住第二次下载——2.2MB 白拉了一趟。

修法：在**下载之前**按「同 session + 精确字节数 + 3 秒窗口」合并（`_recent_size_keys`）。
- 键严格带 `session_id`，跨会话同大小文件不合并；
- 窗口 3s 远小于正常连发间隔，误合并也只是少解析一次、不丢内容；
- 后到者的名字若更完整（有扩展名）就**回填**给先到者——先到的常是占位名「附件」，
  否则解析器按扩展名分派会拒收（真名回填顺带修掉 v1.3.1 在 SnowLuma 通道下
  `napcat_path=None` 无法回填的老问题）。

#### 5.2 图片文件读取准确原因（而不是「不支持的文件类型」）

`detect_format` 原来只读 8 字节、只认文档魔数。改为读 **12 字节**并补图片魔数：
png(8B)、jpeg(3B)、gif(6B)、bmp(2B)、**webp(12B：`RIFF`+4B 长度+`WEBP`)**。
`read_any_file_to_text` 增加「图片优先」分支，**必须在扩展名词典判定之前**——
否则占位名「附件」会先落进「无法识别文件格式」。命中后抛出的原因改成：

> 这是图片文件，本插件只读文档/表格/代码等文本类内容；图片请直接在聊天框发送
> （走宿主视觉识别），或把图放进 docx/pdf 后重发

`RECOGNIZED_UNSUPPORTED` 同步登记 png/jpg/jpeg/gif/webp/bmp。

#### 5.3 二进制改名 `.txt` 不再静默入库乱码

`_read_txt` 的兜底链末尾是 `latin-1`——它能解码**任意**字节序列，于是任何二进制
（`.exe`、数据库、加密包）改名 `.txt` 都「成功」入库一堆乱码，还会被 embedding 和
BM25 索引吃进去污染检索。新增 NUL 防护：前 8192 字节出现 `\x00` 且不是 UTF-16/32
语境即拒绝，并明确提示「疑似二进制被改名为文本后缀」。

UTF-16/32 文本天然含大量 NUL，不能误杀：
- BOM 判定（`FF FE` / `FE FF` / `FF FE 00 00` / `00 00 FE FF`）；
- 无 BOM 时按奇偶位 NUL 占比 > 0.6 判定（`_looks_like_utf16_32`）；
- 兜底链补 `utf-16`（旧链没有它，devkit venv 未装 chardet 时 `encoding` 停在
  `utf-8`，NUL 防护会把正常 UTF-16 文本误杀）。

### 兼容范围与配置

**无破坏性变更**。所有新配置都有默认值，关掉 `image.enabled` 即回到 v1.9.x 的文件读取行为；
`reader.tokenizer` 默认 `bigram` 与旧版完全一致。

声明区间沿用 v1.9.1：host_application 1.2.0~1.4.99、sdk 2.5.1~2.23.99
（覆盖官方最新 MaiBot v1.4.8 / SDK 2.23.0，2026-11-21 核实）。

新增配置键：
- `[image]` 整节 **21 项**（`enabled` / `task_name` / `max_images_per_file` / `max_image_mb` /
  `max_media_total_mb` / `daily_budget` / `concurrency` / `max_output_tokens` /
  `request_timeout` / `inject_images_max_chars` / `min_pixels` / `min_bytes` / `max_aspect`
  + 压缩 8 项：`compress_enabled` / `compress_max_edge` / `compress_quality` /
  `compress_quality_floor` / `compress_max_retries` / `compress_max_input_mb` /
  `compress_max_pixels` / `compress_format`）；
- `[reader].tokenizer`（`bigram` | `jieba`）。

**新增 manifest 依赖：`Pillow >=9.1`**（`Image.Resampling` + 稳定 `ImageOps.exif_transpose`
的下限）。插件中心会代为安装；手工部署需自己 `pip install Pillow`。

`config_version` 保持 `1.10.0`：这个版本号**尚未发布**（tag 仅到 v1.9.1），
这次是它的首次发布，配置骨架随之一起生成，不需要靠升 `config_version` 触发重建。
**存量实例**（跑过 490ce5d 或更早）如果已经有 `config.toml`，需要在 WebUI 保存一次
配置或删除 `config.toml` 让 Runner 重新生成，否则看不到 `[image]` 节与 `tokenizer` 键
（详见「升级注意」）。

### 升级注意（存量实例）

`config.toml` 只在缺失时初始化，已有字段不会被新默认值覆盖。从 v1.9.x 或 490ce5d 升级：

1. **图片通道想开箱可用** → WebUI 插件管理里保存一次配置（触发骨架重建补 `[image]` 节），
   或直接删掉 `config.toml` 重新生成（会丢自定义值，注意先备份）。
2. **确认宿主配了 `vlm` 任务** → `model_config.toml` 的 `[model_task_config.vlm]`。
   没配也不报错，图片通道静默跳过、正文照常解析；`/file_status` 会显示 `task_name=vlm` 但识别张数为 0。
3. **扫描件 PDF 整页识别** 需要 `pypdfium2` + `Pillow`，缺任一则整页识别不可用
   （普通 PDF 文字解析不受影响，`/file_status` 会标明）。
4. **图片压缩依赖 Pillow**（manifest 已声明）。缺库时不会崩，但压缩整体跳过、原图直送，
   `/file_status` 会显示 `压缩=不可用（Pillow 缺失，原图直送）`——此时超大图仍按
   `max_image_mb` 被拒（回到 v1.9.x 行为）。
5. **`max_image_mb` 的语义变了**：它现在是**压缩目标**，不是原图硬拒线。
   一张 4MB 的图能通过是因为压到了 2MB 以下，不是检查失效。真正的硬拒线是
   `compress_max_input_mb`（默认 20MB）。
6. **想用 jieba** → 确认插件依赖已安装（`pip show jieba`），再改 `reader.tokenizer=jieba`；
   未安装会自动退回 bigram，日志有原因。
7. **活跃/队列槽位等容量字段**改动后需**完整重启** MaiBot（WebUI 改配置不会推送给运行中的插件）。

### 测试与验证

- 新增 `tests/test_image_integration.py`（**22 条**）：守 plugin 侧的**接线**——接错不会报错、只会静默不生效。
  覆盖 `file` 段直送图片（正常 / 无扩展名嗅探 / 改名伪装 / 通道关闭 / 超大被压缩后识别 /
  压到地板仍超限给准确原因 / 超压缩入口上限直接拒）、
  docx 内嵌图片（追加 / 去重 / 全失败保正文 / 通道关闭保正文 / 无图不变）、
  预算（跨文件累计 / 失败退回 / 0=不限）、`is_image` 标记到 `FileEntry`、
  Planner 公告文案、重试包透传、`/file_status` 图片行与压缩口径、配置默认值合理（含压缩 8 项护栏）。
- 新增 `tests/test_image_compress.py`（**34 条**）：压缩核心。分组守护：
  快速通道（原样返回 / 不解码 / 尊重目标）、不放大（含 `scale>1` 边界）、长边上限、
  格式与 `fmt` 同步（WebP / BMP 转码 / 声明与嗅探一致 / 强制 JPEG / auto 降级）、
  质量阶梯（逐档降质 / 硬地板 / 重试上限 / scale 单调）、
  透明（WebP 保 alpha / 只在退 JPEG 时白底合成 / P 模式 tRNS）、
  D20 退回链（WebP 变大改走 JPEG / 三级都大退回原图）、GIF 取首帧、
  安全（入口闸门在解码前 / 像素炸弹在解码前 / 损坏超限报解码失败）、
  确定性（两跑一致 / 多档一致）、批量（按 digest 去重 / 保序与标记拒绝 / 空批 / 省字节统计）、
  降级（Pillow 缺失 / 自检样例可解码且真被压缩）。
- 新增 `tests/test_media_extraction.py`（20 条，含 2 条 gz 内层图片回归）。
- `test_image_channel.py` 追加 5 条：`compress_note` 优先于泛化原因、无 note 时既有四道闸门照旧、
  统计行报压缩张数与省下字节、零压缩时不出现该字段、`compress_note` 不影响 digest。
- `test_file_reader.py` 两处断言同步：`.png` 拒绝文案改为断言「不落回『不支持的文件类型』」
  +「含『图片』」；错 `session_id` 由「应回退」改为「**不得回退** + 不得泄露其他会话正文」。
- 新增 `test_session_isolation.py` / `test_tokenizer.py`。
- 全量 **pytest 534 passed**；`test_file_reader.py` 全部通过 ✓；
  gate **PASS 3 / SKIP 0 / FAIL 0**（check_plugin PASS 41 WARN 4，4 条 WARN 为既有现象）。
- **变异测试 7/7 全拦截**（压缩相关 5 个）：删「不放大」双守卫（1 红）/
  地板失效（1 红）/ `fmt` 不同步（1 红，另有集成用例连带）/ 压缩挪到闸门之后
  （3 红）/ `_flatten` 改 `convert("RGB")`（1 红）/ 编码写时间戳（2 红）/
  删 D20 退回链（1 红）。既有 4 个（图片不走 VLM / 内嵌图不去重 / 全失败抛错 / 预算不退回 /
  媒体旁路不挂 / Planner 公告删图片段）保持全拦截。
- 反向验证：`grep -c MUTATION` 三文件均为 0，无残留。

> **本轮变异测试的教训（留档）**：最初「删掉不放大守卫」跑出来是**全绿**的。
> 原因是阶梯 scale 恒 ≤1，且 `cap = min(long_edge, max_edge)` 已经保证 `target ≤ long_edge`
> ⇒ `target >= long_edge` 那行对当前调用路径是死代码，测不到。
> 补了 `scale=2.0/10.0` 的**边界用例**（直接测 `_resize`）之后才真正打红。
> **「实现里有一行没人测得到」不等于「测试覆盖了那个语义」**——变异不红时先怀疑用例，
> 再怀疑变异脚本，最后才承认它是防御性冗余。

> 测试期间发现并修掉的两个自身缺陷（留档防退化）：
> ① `_read_image_file` 原写法 `f.read(max_image_mb*1MB + 1)` 会让闸门看到**被截断的**小
> `size_bytes`，限流形同失效 → 改为先 `os.path.getsize()` 按**真实大小**预检；
> ② Planner 公告测试初版用 `if action != "continue":` 包裹全部断言，而 `_inject_items`
> 正常返回就是 `continue` ⇒ 条件永假 ⇒ 整段断言被静默跳过、测试照样绿。
> **条件型断言是最隐蔽的假绿**，已改为断言「注入确实发生」+ 断言文案内容。
> ③ 本轮压缩实现自身修掉 4 处：`max_edge=0` 时阶梯 scale 仍生效（「0=不缩放」名不副实）；
> `target_bytes<=0` 时错误地取「最小者」而不是第一档（白白把 2048 压成 1433）；
> 批量 `compressed/saved_bytes` 在缓存命中时重复累加（3 张同图报「省 3 倍」）；
> `n_frames` 在 `exif_transpose` 之后读（该函数返回新对象，动画信息丢失 ⇒「只取首帧」说明消失）。
> ④ 测试样例本身也修了 3 处：既有 `png()` 只拼 IHDR 头 + 填充，是**解不开的假 PNG**
> （靠快速通道碰巧全绿，一旦走到解码就 `UnidentifiedImageError`）；手拼 GIF 的 LZW 数据流
> 连 Pillow 都解不开（改用 Pillow 现造，且必须给调色板否则两帧被合并成单帧）；
> alpha 样例单像素透明角会在 LANCZOS 缩放时被插值成半透明（改成 40px 透明边框）。

---

> v1.10.0 之前的详细条目已归档到 `docs/CHANGELOG-archive.md`（v1.0.1 ~ v1.9.2）；
> 上面的速查表仍覆盖全部版本。
