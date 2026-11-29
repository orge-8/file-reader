# 更新日志

本文件记录 `org.mai-mai.file-reader` 的行为变更。
README 只保留「原理 / 安装 / 配置 / 命令 / 安全策略 / 常见问题」等使用文档；
**版本细节一律记在这里** —— 新版本先改这里，再改 `_manifest.json` 的 `version`。

## 版本速查

| 版本 | 日期 | 主题 |
|---|---|---|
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
parts[0] = "<message msg_id=\"1760538762\" time=\"15:38:08\" user=\"用户B\">\n"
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

## v1.9.2（2026-11-21）纯音频 MP4 不再被误判成视频

> 真机 11-21 11:59 日志：群成员上传 `12.mp3`（6382994 字节，实为 MP4 容器封装的纯音频）。
> 适配器把真实 file 段的 name 落成占位符「附件」（无扩展名），群文件上传通知虽带真名
> `12.mp3` 但**晚到**。日志：`视频预检通过 附件.mp4：时长=3 分 23 秒 大小=6.09MB` →
> Files API 上传 → 视频理解 → `已入库文件 附件：1 块`（合计 57.12s）；随后
> `文件 12.mp3 与已入库的《附件》内容相同（sha256=42c6c68e3fca…），直接复用`。
> 一段 3 分 23 秒的音频被当成视频送进更贵的视频理解通道，只产出 1 块，
> Planner 还会按「已看过（画面+音轨）」措辞公告——语义分类错。

### 根因：内容嗅探只看 ftyp 品牌，不读轨道

无扩展名时 `_parse_to_text` 走内容嗅探兜底，顺序**先视频后音频**（防止改名的 .mp4
视频被 `fr_audio.sniff_audio_format` 误认成 m4a）。但 `fr_video.sniff_video_format`
只看 16 字节头部的 ftyp 品牌：`M4A `/`M4B ` 让位给音频，**`mp42`/`isom`/`mp41` 一律
返回 `"mp4"`**。纯音频 MP4（m4a 家族）常用 `mp42`/`isom` 品牌封装，只有音轨没有视轨，
ftyp 品牌无法区分——于是被抢先判成视频，名字回填成 `附件.mp4`，`is_video=True`。

两条加剧因素（非根因，但让真名没机会纠正）：
- v1.3.1 的文件名回填依赖 `napcat_path`；这次走 SnowLuma 通道（`get_group_file_url`
  → URL → 下载），返回 `napcat_path=None`，回填条件不成立，名字停在「附件」。
- 带真名 `12.mp3` 的群文件通知晚到，sha256 去重命中已入库的「附件」→「直接复用」，
  正确名字与正确通道都没机会生效。

### 修法：容器命中后读 moov 轨道复核（治本）

- `fr_video.py` 新增 `probe_media_kind(path)`：ftyp 为 mp4 家族时，顺序扫顶层 box 取
  moov（复用时长探测的扫描口径，不整读文件），再进 `trak→mdia→hdlr` 读 handler_type：
  **含 `vide` 轨 → 视频；只有 `soun` 轨 → 纯音频；读不到任何轨道 → 回退容器判定（视频）**。
  最后一条保住无轨道信息时的旧行为（合成最小 MP4、moov 损坏等），不引入回归。
  `M4A `/`M4B ` 品牌直接判音频，无需读轨道。
- `plugin._sniff_video_head`：头部嗅探命中 `mp4`/`mov` 后调用 `probe_media_kind` 复核，
  判音频则返回空 → 分派落到 `fr_audio.sniff_audio_format`（mp42/isom → m4a）→ 音频通道。
- `sniff_video_format(head)` 契约**不变**（纯头部、只看容器品牌），既有调用与测试不受影响。

修复后同一文件：占位名「附件」+ 纯音频 MP4 → 嗅探判音频 → 名字 `附件.m4a` → 走 Omni
音频理解（更便宜、语义正确），不再占用视频日预算。

### 兼容范围

纯内部解析逻辑修复，**无新增配置键、无能力变更**。声明区间沿用 v1.9.1：
host_application 1.2.0~1.4.99、sdk 2.5.1~2.23.99（覆盖官方最新 MaiBot v1.4.8 / SDK 2.23.0，
2026-11-21 核实）。`config_version` 1.9.1→1.9.2 仅版本标记对齐。

### 测试与验证

- 新增 10 用例（`tests/test_video_channel.py` 第 13 节）：纯音频 mp42/isom/mp41 → audio、
  含 vide 轨（带/不带音轨）→ video、M4A 品牌 → audio、无轨道回退 video、moov 损坏回退、
  非 mp4 家族返回空、`_sniff_video_head` 音频/视频两路、**11-21 真机回归**（占位名「附件」
  + 纯音频 MP4 → 音频通道 名字 附件.m4a）、含 vide 轨无扩展名仍走视频。
- 全量 **409 passed**（399 + 10）；gate **PASS 3 / SKIP 0 / FAIL 0**（check_plugin PASS 41 WARN 4）。
- 反向验证 2 组红绿闭环：① 禁用 `_sniff_video_head` 轨道复核 → 音频分派 2 用例红
  （失败信息精确复现 `{'video': '附件.mp4'}`）；② `probe_media_kind` 把 soun 轨误判 video
  → 轨道探测用例红。还原后全绿，`grep RV-TEMP` = 0。

---

## v1.9.1（2026-11-19）QQ「视频」消息（video 段）接入读取链路

> 真机 11-19 21:14 日志：用户私聊直接发 QQ「视频」，
> `[所见] 测试用户: [视频] 文件: 0123456789abcdef0123456789abcdef.mp4，大小: 3977255`（文件名已脱敏）。
> **全程零 file-reader 日志**（连 `file hook[before][FILE] 触发` 诊断都没有），
> 视频没进解析链路；Planner 空转 7 次 tool_search（约 90 秒）后错误宣称
> 「这视频我这边放不出来」「m4a也放不出来，我这边音频一律听不了」。
> 对比 12:12 成功那次：`[文件] 附件，大小: 1998522`（file 段）诊断行齐全、41.88s 入库。

### 根因：三道门全只认 file 段，video 段被整体丢弃

QQ 里「发文件」走 OneBot **file 段**，「发视频」走 **video 段**——两种消息形态。
SnowLuma 适配器把 video 段降级成纯文本 `[视频] 文件: xxx.mp4，大小: N`
（官方文档 04 §6 段编解码表：`video`/`file` → 纯文本）。旧版：

1. `_looks_like_file` 只认 `[文件]` 标记与 file/attachment 段 → video 消息连
   FILE 诊断都不打（普通消息诊断每阶段只打一次，早被别的消息消耗）；
2. `_RE_HINT_NAME` 只匹配 `[文件]` → `[视频]` 降级文本解析不出 hint；
3. 即便解析出 hint，`_acquire_source` 对只有 message_id 的 hint 在
   `napcat.enabled=false`（真机默认）时直接抛 `napcat_disabled`——
   而视频段根本没有 file_id，`get_private_file_url` 那类文件 API 用不上。

### 修法

- **文本门**：`_RE_HINT_NAME` 标记扩为 `[文件]|[视频]`，并剥掉视频形态的
  可选 `文件:` 前缀；`_looks_like_file` / `_parse_file_hints` 同步认 `[视频]`。
  `[文件]` 行为逐字节不变（回归守卫用例）。
- **段门**：`_extract_files` / `_pick_onebot_file_segs` 认 video 段
  （url / base64 / 本地路径 / 仅 file_id 各形态）；`_match_file_seg` 对
  video 段按 `file` 字段 basename 匹配、size 消歧照旧。
- **取字节门（核心）**：新增 `_get_msg_via_adapter`——经
  `adapter.napcat.action.call_data` 调 OneBot `get_msg` 回溯原始事件
  （通用 action 入口不做 message_id 正整数规范化，**负数 ID 合法**；
  强类型 `message.get_msg` 会拒负数，故不用它）。拿到 video 段 URL 后走
  既有 SSRF 防护下载器，`trusted_source` 与 SL 通道同规（v1.8.1 语义：
  首跳公网校验放行裸 IP，内网仍拒）。**不依赖 napcat.enabled**。
  新配置 `[snowluma].msg_backtrack_api`（默认即上述 API，置空关闭），
  `config_version` 1.7.0 → **1.9.1**。
- **兜底链**：SL file_id 通道（有 file_id 时仍首选）→ RPC get_msg 回溯 →
  NapCat HTTP 兜底（若启用；`_resolve_via_napcat` 也接住 video 段 URL，
  同步下载 + 内网/非公网 IP 拒绝 + 大小上限）。确定性拒绝（超限/内网）不回退。
- **失败语义**：`napcat_disabled` 文案与 `_REASON_TEXT` 补「适配器消息回溯
  未取到内容」；加载日志打出消息回溯 API 与 NapCat 兜底新语义。
- 视频入库后 Planner 公告沿用 v1.8.0 的「已看过（画面+音轨）」语义，
  不再给「看不了视频」的自我否定留空间。

### 兼容范围

- `host_application.max_version` 1.4.6 → **1.4.99**、`sdk.max_version` 2.23.0 → **2.23.99**
  （用户明示放宽，覆盖 1.4.x / 2.23.x 后续补丁版；与 cv_lyric_context v2.22.0 同口径）。
  实测基线仍为 host 1.4.6 / SDK 2.23.0（2026-11-19 gate + 真机），上限为声明性放宽。
  市场机械校验只看前两段禁 99/999，第三位 99 合规；sdk 节市场不校验。

### 测试与验证

- 新增 `tests/test_video_message.py` **29 用例**：文本解析 6 / 段提取 4 /
  段匹配 3 / RPC 回溯契约 7 / `_acquire_source` 端到端 6 / HTTP 兜底 2 / 配置 1。
- 全量 **399 passed**（370 既有 + 29 新增）；gate.sh **PASS 3 / SKIP 0 / FAIL 0**
  （WARN 4 为既有命名风格）。
- 反向验证 3 组红绿闭环：①正则回退只认 `[文件]` → 4 红；②禁用 RPC 回溯 →
  3 红（端到端/base64/安全拒绝）；③段提取不认 video → 5 红。还原后全绿，
  无 RV-TEMP 残留。
- **真机待验**：重发同一条 QQ 视频消息，预期出现 `[诊断] file hook[before][FILE]`
  + `[snowluma] get_msg 回溯成功` + 视频理解入库日志。

---

## v1.9.0（2026-11-19）音频默认模型升级 qwen3.8-omni-flash + 闸门放宽

> 用户问「音频模型使用 qwen3.8-omni-flash 可以放宽默认值吗」。核实百炼官方
> 文档（Qwen-Omni 输入限制 + OpenAI 兼容 Chat 参数表，2026-11-19）后结论：
> **时长可以大幅放宽，大小放宽不了——卡在 base64 传输方式，不是模型。**
> 用户拍板：换默认模型 / 时长放到 1 小时 / 显式关思考。

### 官方限制对比（决策依据）

| 项 | qwen3-omni-flash（旧默认） | qwen3.8-omni-flash（新默认） |
|---|---|---|
| 音频时长 | 20 分钟 | 3 小时（中文文档两处一致；英文页写 2 小时，取保守口径） |
| 大小·公网 URL | ≤100MB | ≤2GB |
| 大小·Base64 | 编码后 <10MB | **编码后 <10MB（通用约束，不区分型号）** |
| 思考模式 | 无 | 默认开启，思考 token 计入输出预算 |
| 音频计费 | 约 12.5 token/秒 | 约 7 token/秒 |

### 变更明细

- `audio.model` 默认 `qwen3-omni-flash` → **`qwen3.8-omni-flash`**。
- `audio.max_duration_seconds` 默认 1200 → **3600**（1 小时）。base64 通道下
  7MB 大小闸门通常先命中（128kbps mp3 约 7 分钟、32kbps 语音约 30 分钟），
  时长闸门只兜底；官方 3 小时上限在 base64 通道下吃不满。
- `audio.request_timeout` 默认 180 → **300s**（配合更长音频；分派兜底同步）。
- `audio.max_file_mb` **保持 7.0 不变**：10MB 是 base64 传输通道通用硬上限，
  qwen3.8 也一样；想吃 2GB/3 小时红利须改走公网 URL 直传
  （`input_audio.data` 填 URL，官方支持），涉及 QQ 临时链接可达性与 SSRF
  信任边界设计，列为后续功能项，本版不做。
- `audio.max_output_tokens` 保持 3000：关思考后输出预算全归转写，无需调大。
- **`_ask_omni` 请求体顶层加 `enable_thinking: false`**：qwen3.8 思考默认开启
  会挤占 max_tokens 预算导致转写截断；转写/赏析是直给任务不需要思考。
  参数写法依据官方 OpenAI 兼容文档：raw HTTP 放 body 顶层（SDK 才走
  extra_body），且参数适用表明确列出 Qwen3.8-Omni-Flash。
- 无新增配置节，config_version 不变（1.7.0）。

### 测试与验证

- 新增 2 用例（默认值契约：模型/时长/超时升级而大小闸门不放宽；时长闸门
  按配置值判定 30 分钟音频新默认放行/旧默认拒绝），更新既有契约用例
  （payload 断言 enable_thinking=false 顶层、_KW 与头部断言换新模型名）。
- 全量 **370 passed**；gate PASS 3 / SKIP 0 / FAIL 0。
- 反向验证 2 组红绿闭环：① 去掉 enable_thinking → payload 契约用例红；
  ② 时长默认回退 1200 → 默认值契约用例红。
- 真机验证待用户发音频文件（建议 20~30 分钟低码率录音，覆盖旧默认拒绝、
  新默认放行的区间）。

---

## v1.8.2（2026-11-19）视频链路真机热修：预处理轮询 + 日志口径（真机日志驱动）

> 真机复验（2026-11-19 10:04，v1.8.1 部署后）：下载修复**已生效**——
> `[snowluma] URL 解析成功` → 落盘 → 预检通过（33 秒 / 1.9MB）→ 上传成功
> `file-20261119100451-95z5c`。但视频理解仍失败，暴露两个新缺陷：
> 1. **致命**：上传后立即调 Chat → `HTTP 403 OperationDenied.InvalidState:
>    The specified file ... is in invalid state: processing`；
> 2. **刷屏**：`--- Logging error --- TypeError: not all arguments converted
>    during string formatting`（Message: 'info'，Arguments: ('视频预检通过 %s…', …)）。

### 缺陷 1：Files API 上传成功 ≠ 可用（异步预处理竞态）

- **根因**：方舟 Files API 上传后视频先经服务端**异步抽帧预处理**
  （`status=processing`），此时引用 `file_id` 调 Chat 一律 403。
  v1.8.0 上传拿到 id 就直接调 Chat，必然撞竞态（文件越大预处理越久）。
- **修法**：新增 `_wait_file_active`——`GET {base_url}/files/{file_id}`
  轮询 `status` 至 `active` 再调 Chat（官方《查询文件详情》语义 +
  官方 SDK 示例同款循环，2026-11-19 核实）：
  - 间隔 2s 起步、指数退避封顶 8s；总等待上限 = `video.request_timeout`
    （默认 300s，**不新增配置项**，config_version 不变）；
  - `failed` → 确定性 RuntimeError 携带服务端 `error.code/message`，不重试；
  - 单次查询瞬时网络错误退避重试（总超时兜底）；HTTP 4xx/5xx 立即失败；
  - 超时给明确文案（提示调大 request_timeout），走既有 runtime_error 通知链路。
- 日志新增两行进度：`视频已上传 …，等待服务端预处理` / `视频预处理完成 …，开始理解`。

### 缺陷 2：日志回调签名错配（fr_video / fr_audio 同病）

- **根因**：模块内按 `_log("info", fmt, *args)` 调用，plugin 传的却是
  `log=self.ctx.logger.info`（签名 `(msg, *args)`）——首参 `'info'` 被
  logger 当成消息正文，fmt 与参数变成格式化参数 → 每条日志刷一次
  Logging error（不致命但污染日志、掩盖真错误）。音频通道同款调用，
  真机尚未跑到音频所以未暴露，本次一并修复。
- **修法**：两模块各加 `_normalize_log`（口径一致）：首参是合法级别名
  （debug/info/warning/error/critical/exception）→ 剥掉级别再调原回调；
  否则视为直接收 `(fmt, *args)` 的回调原样透传；回调自身异常吞掉降级
  debug，绝不影响解析主流程。plugin 侧调用点不改（继续传 logger.info）。

### 测试与验证

- 新增 14 用例（视频 12 + 音频 2）：轮询状态机（processing→active / failed
  带错误详情 / 总超时 / HTTP 错误快失败 / 瞬时网络错误重试）、端到端顺序
  契约（上传→轮询→才 Chat；failed 后绝不 Chat）、日志契约（剥级别 /
  透传 / 真实 logger.info 全链路无 Logging error，含 plugin 分派端到端）。
- 全量 **368 passed**（354 既有 + 14 新增）；gate PASS 3 / SKIP 0 / FAIL 0。
- 反向验证 3 组红绿闭环：① 取消轮询 → 顺序/failed 契约 2 用例红；
  ② fr_video 不剥级别 → 日志契约 3 用例红；③ fr_audio 不剥级别 → 2 用例红。
- 附带观察（非本插件）：真机 LongCat-2.5 频繁 30s APITimeoutError，
  建议调大对应 Provider 的 timeout，与本次修复无关。

---

## v1.8.1（2026-11-19）修复 QQ 离线文件下载被白名单误拒（真机日志驱动）

> 真机复现（2026-11-19 09:19:40，狸猫私聊发 1.9MB 离线文件）：
> `[snowluma] 文件下载 URL 解析成功` → `[下载拒绝] URL 未通过安全校验（host_not_allowed）: http://183.60.230.81:80/qqdownloadftnv5`。
> QQ **离线文件**服务器返回**裸 IP + HTTP** 链接（域名白名单只认 `ftn.qq.com` 等域名，天然覆盖不了）；v1.7.0 的 SL 通道把这类 URL 一律拒掉，bot 只能回「下载被安全策略拦了」。

### 根因与修法（信任边界，不是放开白名单）

- **威胁模型区分**：v1.2.0 的域名白名单防的是「URL 来自**消息正文**、完全由发消息的人控制」。SL 通道的 URL 来自**适配器 RPC 返回**（`ctx.api.call` → NapCat get_file_url），发消息的人控制不了适配器返回什么——两者信任级别不同，不该共用同一把域名锁。
- **修法**：`_download` / `_download_to_temp` 新增 keyword-only `trusted_source`；仅 SL 通道传 `True`。**首跳**策略从 whitelist 放宽为 public（跳过域名层，**IP 层公网校验原样保留**：内网/回环/链路本地/云元数据仍拒绝，DNS 钉定防重绑定不变）；**重定向跳回退用户配置策略**——Location 由远端服务器控制，不再享受信任。scheme/内嵌凭据检查任何情况下不放开。
- **消息正文 URL（`fdata.url`）路径零改动**：始终走域名白名单，攻击面不变。
- **回滚开关**：`[snowluma].trust_adapter_urls`（默认 `true`，修复开箱即用）；设 `false` 回到 v1.8.0 行为。`config_version` 1.6.0 → **1.7.0**（存量实例补键）。
- 兼容性：host/sdk 区间不动（1.2.0–1.4.6 / 2.5.1–2.23.0，已覆盖官方最新）；capabilities 无新增。

### 测试与门禁（2026-11-19 实测）

- 新增 7 用例（test_snowluma_channel.py 第 10 节）：真机裸 IP 端到端下载落盘、可信来源仍拒 4 类内网 IP（零出站）、trust=False 回滚、正文 URL 不享信任（零 RPC）、302 域外拒绝、302 QQ 域正常跟随（第二跳独立钉定）、默认值与 config_version 契约。
- 既有契约更新：`test_acquire_url_rejected_does_not_fallback` 判据从「域外公网域名」改为「内网地址」（可信来源下域外公网不再拒，确定性拒绝语义由 IP 层承担）；4 个 `_download_to_temp` 测试桩补 `**kwargs`。
- 全量 pytest **354 passed**（347 + 7）；gate.sh **PASS 3 / SKIP 0 / FAIL 0**。
- **反向验证 3 组**（注入缺陷→红→还原→绿）：① 取消首跳放宽 → 裸 IP 端到端等 3 用例红；② 信任泄漏到重定向跳（去掉 hop==0 条件）→ 302 域外拒绝用例红；③ 正文 URL 路径误传 trusted_source=True → 威胁模型边界用例红。
- 顺带把 `test_video_channel.py` 的 config_version 钉子断言改为 `>=` 下限（与 snowluma 同口径，避免每次 bump 误报）。

---

## v1.8.0（2026-11-19）视频文件理解（P1：豆包全模态，音画一次调用）

> 来源：《file-reader 插件改进建议汇总》文档方案评审（2026-11-18，grill 式追问定案 D1~D8，决策记录在工作区会话内存档，不入插件 docs/）。文档中「复用现有图片理解通道」为假前提（本插件从无图片通道），已修正为独立视频模块。模型选型二次核对（2026-11-19 调研表：MiMo/Kimi/MiniMax/GLM/百炼VL/混元/Gemini/OpenAI）后维持豆包 `doubao-seed-2-1-lite-260915`：唯一「音轨+画面单模型一次调用 + 国内 + 有托管上传接口」的选项。

### 新增：视频理解通道（`fr_video.py` + `[video]` 配置节）

- **链路**：已落盘视频 → 确定性预检 → 方舟 **Files API multipart 流式上传**（httpx `files=` 传文件对象，**不做 base64 整读**，绕开 fr_audio 的内存放大）→ Chat API 以 `video_url.file_id` 引用 → 一次调用同时得到画面描述 + 音轨转写 → 带【视频理解】头部回流 `add_file`，分块/检索/追问全部复用现有管线。
- **支持格式**：`mp4` `mov` `m4v` `avi` `mkv` `webm`；`flv` `wmv` `rmvb` `rm` `3gp` 明确拒绝并提示转 mp4（`ts` 不进拒绝表，避免与 TypeScript 冲突）。无扩展名/改名文件按文件头嗅探兜底。
- **分派边界（先视频后音频）**：`fr_audio.sniff_audio_format` 会把 `mp42`/`isom` 的 ftyp 品牌认成 m4a；分派与嗅探顺序均为视频优先，M4A /M4B 品牌视频嗅探让位（纯音频仍走 Omni）。
- **闸门（超限确定性拒绝，绝不截断偷发）**：`max_file_mb=20` / `max_duration_seconds=600` / `daily_budget=20`（惰性滚动跨天清零，0=不限）/ Files API 512MB 硬上限（不可配置放宽）。时长探测纯标准库（MP4 moov/mvhd v0+v1、AVI avih），无 ffmpeg 依赖；**读不出时长 fail-closed 拒绝**。`VideoUnsupportedError` 继承 ValueError，走既有 value_error 失败通知链路：**只注入模型、不发群**，模型可向用户转述「剪辑/压缩后重发」。
- **日预算口径**：只计通过预检并真正发起上传的次数；拒绝/失败不扣预算。
- **输出纪律写代码层**（`VIDEO_SYSTEM_PROMPT`，不提供用户可改 prompt 配置）：内容类型首行、[mm:ss] 时间点、不编造、（看不清）/（听不清）标注、歌词最多引一两句、简体中文输出。
- **Planner 公告视频语义**：独立公告「已完整看过（画面+音轨）…不要声称自己看不了视频」（沿用 v1.5.1 音频「我没耳朵」教训）；视频不混进文档公告。`is_video` 标记贯穿 FileEntry / add_file / add_chunks / 磁盘重试包（重试不重新上传/理解）。
- **未配 Key 不报错**：给配置指引（指向 README「视频文件」节），其他文件类型不受影响。`/file_status` 增加视频状态行（模型/闸门/Key/今日预算）；自检增加视频通道项。
- **配置**：`config_version` 1.5.0 → **1.6.0**（新增 `[video]` 节：enabled/base_url/api_key/model/max_file_mb/max_duration_seconds/fps=1.0/daily_budget/max_output_tokens=4000/request_timeout=300）。WebUI 配置节默认收起；**label 覆盖表从扁平键改为 (section, field) 元组键**，修复 video.model 被标成「音频理解模型」的串节 bug。

### 测试与门禁（2026-11-19 实测）

- 新增 `tests/test_video_channel.py` **44 用例**（12 个覆盖面：判定/嗅探边界、mvhd v0/v1 与 AVI 时长探测、预检 fail-closed、Key 指引、上传契约（multipart+preprocess_configs+流式文件对象）、Chat 契约（file_id 引用+无 base64）、is_video 入库+公告、分派优先级、日预算、端到端失败通知、重试包 roundtrip、配置默认值/状态/WebUI label），全程离线桩，不发真实请求。
- 全量 pytest **347 passed**（基线 303 + 新增 44）；devkit `gate.sh` **PASS 3 / SKIP 0 / FAIL 0**（check_plugin PASS 40 / WARN 4 / FAIL 0，WARN 均为既有命名风格提示，非本版引入）。
- **反向验证 3 组**（注入缺陷→用例变红→还原→变绿）：① 无扩展名分派改回「先音频后视频」→ `test_dispatch_no_extension_sniffs_video_first` 红；② 时长 fail-closed 改 fail-open → `test_precheck_rejects_unknown_duration` 红；③ M4A 品牌嗅探改抢占 → `test_sniff_video_format` 红。
- 开发中修掉 3 个真实缺陷：mvhd v1 测试合成 version 字节全零、**AVI avih 解析偏移错位**（size 字段被当数据读、total_frames 偏移 +16 误写 +12——真机 AVI 会全部误拒）、模型空白输出未 strip 导致空文本入库。
- 兼容区间不动：host `1.2.0–1.4.6` / sdk `2.5.1–2.23.0`，已覆盖官方最新（MaiBot v1.4.6 / SDK 2.23.0，2026-11-19 官方渠道核实）。capabilities 无新增（复用既有 hook/command/tool/api.call）。
- `tests/test_snowluma_channel.py` 两处版本钉子断言改为 `>=` 下限断言（原断言把 config_version/manifest version 钉死在旧值，功能演进即误报）。

### 已知边界（P2 待办，本版不做）

- MKV/WebM 时长读不出（EBML 不解析）→ fail-closed 拒绝；QQ 短视频以 mp4 为主，影响面小。
- 公网 URL 直传（≤50MB）可省一次上传流量，留作 P2 优化。
- 真机验证待用户开通方舟 Key 后进行（上传/理解契约已离线锁定，但未打真实接口）。

---

## v1.7.0（2026-11-18）SnowLuma 适配器取文件通道 + size 预检 + 失败文案 + css

> 来源：调研 [schxar/file-reader](https://github.com/schxar/file-reader) fork（2 提交 4 文件 +223/-7）后决定**自写移植**（不 merge）：fork 的 CHANGELOG 声称有测试但 diff 里没有任何测试文件，且有两处代码边界缺陷（多 URL 响应取第一个 http URL、裸 `id` 兜底当 user_id）。决策记录见工作区 `docs/decisions-snowluma-fork.md`。
>
> 真机基线（2026-11-18 21:12–21:15 日志）：napcat-adapter 已合并进 snowluma-adapter，结构化 file 段 → `[napcat] get_file 命中` 本地 temp 路径 → 文件名回填 → 入库正常（README (1).md 22 块 7.52s）。本版是**简化加固**（去掉对 NapCat OneBot HTTP 服务的依赖），不是急救。日志同时暴露 `.css` 被拒（style.css「不支持的文件类型」），一并补上。

### 新增：适配器取文件通道（首选，`[snowluma]` 配置节）

- **链路**：结构化 file 段（只有 file_id/name/size/busid）→ `ctx.api.call` 调适配器 public API 换短期下载 URL → 走插件自带 SSRF 防护下载（白名单 + DNS 钉定 + 逐跳重定向校验）落临时文件。**不再依赖 NapCat OneBot HTTP 服务（127.0.0.1:3001）**。
- **API 契约**（MaiBot-SnowLuma-Adapter v1.3.1 `apis/file.py` 源码核实）：私聊 `adapter.napcat.file.get_private_file_url(file_id, user_id)`、群聊 `adapter.napcat.file.get_group_file_url(file_id, group_id[, busid])`，均 public=True；参数包在 `params` 字典里；**busid=0 必须省略**（适配器 v1.1.10 修复，传 0 会参数错误）；`adapter.files.resolve` 是 public=False 的内部 API，不用。
- **URL 提取**：优先 `data.url`（OneBot 标准形态）→ 顶层 `url` → 递归兜底（深度 ≤5）。修掉 fork「取第一个 http URL」在多 URL 响应里拿错预览链接的缺陷。
- **上下文提取**：`_message_context` 只从 kwargs 顶层 / message_info 平铺 / user_info / group_info 嵌套取 user_id / group_id，**不用裸 `id` 兜底**（message_info.id 可能是消息/会话 ID，误当 user_id 会解析到别人的文件）——修掉 fork 的第二处缺陷。
- **降级**：能力关闭 / RPC 异常（含 E_CAPABILITY_DENIED）/ 无 URL / 缺 user_id → 返回 None 回退 NapCat 兜底（若启用）；SL 下载失败（非确定性）同样回退；**超限与白名单拒绝是确定性结论，直接上抛不回退**。
- **配置**：`snowluma.enabled`（默认 true）、`private_file_url_api` / `group_file_url_api`（可改名适配别名）；`config_version` 1.4.0 → **1.5.0**（不 bump 新节不会出现在已部署实例的 config.toml 里）；加载日志与 `/file_status` 新增通道状态行。
- **manifest**：capabilities 新增 **`api.call`**——Host 1.4.6 源码 `authorization.py` 证实只有 `api.replace_dynamic` 免声明（此前 02 篇文档口径有误，已勘误）。**真机部署必须同步替换 `_manifest.json` 并完整重启**（capabilities 变更不热更新）。

### 新增：size 预检与失败原因精确化

- 结构化 file 段自带 size 且超过 `reader.max_file_size` 时**零 RPC 直接拒绝**（旧行为会先走一轮 SL/NapCat 回溯再报超限，且可能误报「未返回文件内容」）。恰好等于上限不拒绝。
- 失败原因拆分：file_id 链路 → `no_content_file_id`（新文案「适配器只提供了 file_id，经适配器解析下载地址后仍未取回文件内容」+ 可操作排查指引）；文本降级 + message_id 回溯链路 → `napcat_no_content`（文案改「文件回溯未返回内容」，不再把两条链路混为一谈）。

### 新增：css / scss / less 解析支持

- 真机 11-18 日志：style.css 被拒「不支持的文件类型」。三者按纯文本解析（`_read_txt`），`describe_supported_types()` 与 README 同步。

### 官方最新版本实测（2026-11-18，交付准入依据）

| 项目 | 结果 |
|---|---|
| 官方版本核对 | MaiBot **v1.4.6**（GitHub latest release）/ maibot-plugin-sdk **2.23.0**（PyPI）——与 v1.6.0 交付时一致，host/sdk 区间无需再放宽 |
| v1.4.6 宿主源码 PluginLoader 加载探针 | **PASS**：loaded=1（v1.7.0, type=data）、capabilities 含 `api.call`、组件 **4 HOOK_HANDLER + 3 COMMAND + 1 TOOL**、SDK 契约 OK |
| SDK 2.23.0 隔离环境全量 pytest | **303 passed / 0 failed**（262 + 新增 41） |
| 根目录功能自测 `test_file_reader.py` | 全部通过 |
| devkit `gate.sh`（唯一门禁入口） | **PASS 3 / SKIP 0 / FAIL 0**（check_plugin PASS 40 / WARN 4 均既有；冒烟 12/12；pytest 303） |

### 测试（新增 `tests/test_snowluma_channel.py`，41 项）

- 私聊/群聊参数契约（params 包装、int 化、busid=0 省略 / >0 才传、群优先、非数字 openid 不强转、API 名可配置）；
- URL 提取（data.url 优先于预览链接、顶层 url、多层包裹递归、非 http/空/超深度拒绝、list 形态）；
- 降级（enabled=false 零 RPC、缺 file_id/user_id、RPC 异常、无 URL、fakehost 默认空 data）；
- `_acquire_source`（首选 SL 下载落盘、下载失败回退 NapCat、白名单拒绝不回退、bytes/path 内容优先）；
- size 预检（超大零 RPC + 超限回执、等于上限不误伤）；
- 失败原因（no_content_file_id 通知文案、napcat_no_content 口径不变、silent_errors 不发群）；
- `_message_context`（嵌套/平铺/kwargs 优先、裸 id 不取、别名字段）+ hook 端到端上下文注入；
- css/scss/less 解析 + describe 口径 + **css 经 SL 通道端到端入库**；
- 配置默认值 / config_version=1.5.0 / manifest 声明 api.call / `/file_status` 通道行。

**反向验证（实测，不是声称）**：
- 还原 fork「取第一个 http URL」策略 → `test_pick_prefers_data_url_over_preview` 立刻变红 ✓
- 还原「裸 id 兜底」→ `test_message_context_bare_id_not_used` 立刻变红 ✓
- 去掉 size 预检（直接进 `_acquire_source`）→ 超大文件确实先发起 SL RPC，证明预检省掉这次调用 ✓

### 升级须知

1. **整目录替换 + 完整重启**：`_manifest.json` 新增 `api.call` 能力声明，热重载不生效。
2. 已部署实例的 config.toml 会由宿主按 config_version=1.5.0 补 `[snowluma]` 新节（默认 enabled=true）；旧字段值保留。
3. 真机验证要点：发一个文件，日志应出现 `适配器取文件(SnowLuma): 启用`（加载时）与 `[snowluma] 文件下载 URL 解析成功`（取文件时）；若出现 `[snowluma] ... 调用失败` 先看适配器是否在线、api.call 是否被授权。NapCat HTTP 兜底可保持关闭。
4. 发版（插件中心提交）待真机验证通过后另起。

## v1.6.0（2026-11-18）

### 性能与内存

- **统一临时文件获取层**：bytes / 本地路径 / URL / NapCat 全部限长流式落盘并同步计算 SHA-256；处理期间不再让 `fdata["bytes"]` 与解析文本、向量同时驻留。
- **URL 下载去除完成点双份字节**：保留逐跳 SSRF 校验与 IP 钉定，改为边下边写临时文件，不再构造 chunks 列表后 `b"".join`。
- **BM25 入库预建**：新增 `ensure_index()` 主动构建；首次查询不再同步分词建倒排。postings 改为 `array('I')` 扁平结构，并在构建过程中逐块检查 token/posting 上限，超限立即释放部分索引。
- **向量矩阵预建与原地归一化**：`mat /= norms` 消除重建时的额外整份矩阵；预算不足时明确停用矩阵副本并回退逐条向量，下一次查询也不再偷偷重建。
- **查询 CPU 移出事件循环**：BM25 与向量检索统一在 `asyncio.to_thread` 中、同一把会话锁下执行，首次查询不会冻结 main loop。
- **流式下载/本地复制**：单文件原始字节不再整体读入内存；活跃处理默认串行 1 个，队列最多 3 个。
- **磁盘重试包**：embedding 失败只保存 chunks + 元信息到临时 JSON，重试只做 embedding，不再重新解析 PDF、重新跑分块或重新调用 Omni。
- **批量词法删除**：多文件同时过期时一次过滤 `_texts/_refs`，避免 O(R×N) 复制。

### 正确性与资源边界

- 同名文件覆盖时词法索引同步替换，不再残留旧文本；向量 entry 仍保持“新文件成功后才覆盖”的原子语义。
- 新增全局核心数据预算、全局 BM25 token 额度、单会话 posting 上限、队列长度、重试磁盘预算。
- 新增 GZ 实际解压上限、ZIP 实际读取成员累计上限；非 PDF 解析文本超限明确拒绝，PDF 保持页数截断并提示。
- 失败通知、摘要任务作用域、全文缓存与空会话键按生命周期清理；摘要任务按会话+文件代次去重，删除/覆盖时取消旧任务。
- `/file_status` 新增 PID、数据占用估算、处理槽/拒绝计数、重试包磁盘量、BM25 tokens/postings 与构建耗时。

### 兼容与已知边界

- **官方最新基线实测（2026-11-18）**：MaiBot v1.4.6 源码 `PluginLoader`（force=False）加载成功，组件 `COMMAND=3 / TOOL=1 / HOOK_HANDLER=4`；SDK 2.23.0 隔离环境 `262 passed` + 冒烟 `12/12 PASS`。因此 `host_application.max_version` 由 1.4.5 放宽到 **1.4.6**。
- 新增配置字段只在 `config_version=1.4.0` 时进入新实例；存量 `config.toml` 的旧字段值仍按宿主规则保留，必要项需手动调整或删除后重建。
- 活跃/队列槽位在插件加载时创建，修改后需完整重启；数据预算、重试预算与解析预算可热重载。
- 视频、图片型 PDF OCR、跨会话缓存仍不在本版本范围。

## v1.0.1（2026-09-02）

- 修复真机 `AttributeError: 'ReaderConfig' object has no attribute 'enabled'`：`on_file_message` 中误从 `reader` 段访问 `enabled`，改为正确的 `plugin` 段。
- 新增首次触发一次性诊断日志（`[诊断] file hook 首次触发: ...`），用于采集真机消息载荷的实际字段结构。
- 增强 OneBot 段兼容：`{"type": "file", "data": {...}}` 嵌套形态、`raw_message.message` 数组、扩展字段名（file_id/filename/title 等）。
- 新增 `reader.insecure_download` 配置项，应对 MITM 代理环境下的证书校验失败。
- 测试增强：新增 hook 直调回归用例（`test_file_reader.py`），拦截配置误访问类错误。

## v1.0.2（2026-09-02）


- 诊断日志增强：`[诊断] file hook 首次触发` 移至 hook 入口最前（插件停用/载荷异常时也会留派发证据），新增 `message_type` 字段；`plugin.enabled=false` 时补一行提示。日志里出现该行 = 插件已加载且 hook 已派发；缺失 = 插件未加载或 hook 未派发。
- 排障指引：若文件消息进来后无任何 file-reader 日志，先发 `/file_status` 验证插件是否加载（无响应即未加载，查启动日志）。

## v1.0.3（2026-09-02）


- **适配 napcat 真机载荷**（v1.0.2 诊断日志实测采集）：`raw_message` 本身是消息段数组（list），直接扫描其中的 file 段——此前只处理 dict 形态导致提取不到；`session_id`/`stream_id` 从 `message.session_id` 顶层取（hook kwargs 无 session_id）；`message_info` 的 `user_info`/`group_info` 嵌套结构适配。
- 诊断日志增强：`raw_message` 为 list 时打印每段的 `type` 与 `data` 键名，后续字段适配无需再猜。
- 测试新增 napcat 真机形态回归用例（raw_message=list + message_info 嵌套 + kwargs 无 session_id）。
- 注意：解析 docx 需要 `docx2txt`（`pip install docx2txt`），真机未装时收到文件会提示安装。

## v1.0.4（2026-09-02）


- **新增 `chat.receive.before_process` hook（detect_file_early）**：v1.0.3 诊断证实 after_process 阶段文件已被宿主转成文本描述（`raw=list[text(-)]`）拿不到文件本体；官方事件管线中 before_process 在 `SessionMessage.process()` 之前触发，raw_message 仍可能是原始消息段——文件提取改由该阶段承担。
- 双阶段共用提取逻辑 + **10 秒去重**（key = session_id:文件名），同一文件在 before/after 各被看到一次也只处理一次。
- 诊断日志分阶段输出（`[诊断] file hook[before|after] 首次触发`），一次部署即可对比两阶段载荷结构。

## v1.0.5（2026-09-02）


- 修复诊断采样缺陷：v1.0.4 的「每阶段一次性」诊断会被第一条普通文本消息消耗，导致文件消息的载荷结构采不到（真机 12:36 日志踩到）。改为**疑似文件消息（`[文件]` 标记或含 file 段）每阶段最多打 5 条完整结构**，普通消息仍只打一行。
- 段 `data` 非 dict 时打印类型与值（此前一律显示 `-`，看不出 text 段到底存了什么）；诊断行增加 `plain=` 纯文本预览。
- 日志格式：`[诊断] file hook[before|after][FILE|msg] 触发: ...`。

## v1.0.6（2026-09-02）


- **新增 NapCat HTTP 兜底（文件读取的关键路径）**：真机证实 napcat-adapter 在 `chat.receive.before_process` **之前**就已把 file 段降级成 `[文件] xxx.docx，大小: N` 纯文本，hook 层拿不到任何文件本体。改为从降级文本解析文件名、取 `message_id`，再调 NapCat `get_msg` → `get_file` 拿回原始文件。
- 新增 `napcat` 配置段（enabled / http_url / access_token / timeout / verify_ssl / cache_dir）；`cache_dir` 为 `get_file` 失败时的目录兜底（按文件名+大小精确匹配）。
- 用标准库 `urllib` 实现 HTTP 客户端（不新增依赖），同步调用包 `asyncio.to_thread` 避免阻塞事件循环。
- 诊断增强：诊断行加 `mid=`（message_id，回溯 NapCat 的关键）；`/file_status` 新增「NapCat 兜底」状态行与「最近文件消息」（名称/大小/mid/阶段），便于核对回溯是否对得上。
- 未启用兜底时给出可操作回执（提示去开 `napcat.enabled`），不再静默失败。
- 修复文件名解析正则：非贪婪 `(.+?)` 未锚定会把「文章.txt」截成「文」——已用 `$` 锚定，测试覆盖。
- 回归 14/14 PASS（新增「NapCat 兜底取文件」与「未启用时的可操作提示」两个用例）+ GATE PASS。

## v1.0.7（2026-09-02）


- **Office 三件套零依赖解析**：docx / xlsx / pptx 本质是 zip + XML，改用标准库 `zipfile` + `ElementTree` 直接解析（docx 按段落收集 `w:t` 含页眉页脚；xlsx 解析 sharedStrings + 多 sheet；pptx 按幻灯片顺序），**docx2txt / python-pptx / pandas 不再是 docx/xlsx/pptx/csv 的必要依赖**——真机不用再找插件子进程的 python.exe 装库，本地与真机行为一致。第三方库仅作兜底（结果为空或异常时自动重试）。
- XML 容错：部分 OOXML 写入器引用 `r:` 等前缀却不声明（`unbound prefix`），自动降级为本地名匹配重试。
- csv 改用标准库 `csv` 模块（原依赖 pandas）。
- 回归 15/15 PASS + GATE PASS。

## v1.0.8（2026-09-02）


- **修复群聊文件消息解析失败**：群聊降级文本带下载链接尾巴（`[文件] x.docx，大小: 9547，链接: https://tjc-download.ftn.qq.com/...`），长 URL 被吞进文件名导致「不支持的文件类型: .(无扩展名)」（真机 13:27 日志踩到）。解析器先摘出链接再匹配文件名，URL 内部逗号保留完整。
- **新增下载兜底**：群聊形态的纯文本自带 QQ 文件下载链接，hint 解析出 url 后 `_handle_file` 优先走 HTTP 下载（受 `reader.insecure_download` 控制），NapCat 回溯降为第二道兜底。
- 回归 16/16 PASS（新增「群聊降级形态解析」用例）+ GATE PASS。

## v1.0.9（2026-09-02）


- **新增 `reader.silent_success`（默认 true）**：文件入库成功后不再发送「📄 已解析…」回执，保持静默（日志仍记录 `已入库文件 xxx：N 块`）；解析失败/依赖缺失等错误提示照常发送。需要恢复成功回执时把 `reader.silent_success` 设为 `false`。
- 回归 17/17 PASS（新增静默模式用例）+ GATE PASS。

## v1.0.10（2026-09-02）


- **embedding 自动重试**：`llm.embed` 失败时自动重试 2 次（退避 2s/4s），对瞬时拥塞（真机 14:05 日志：cap.call 30s 超时，同期 A_Memorix 也故障）基本免疫；重试过程有 WARNING 日志，耗尽后仍失败才报「embedding 返回为空」。`/file_status` 的嵌入模型状态在单次成功后即恢复「正常」。
- 回归 19/19 PASS（新增「重试后成功」「重试耗尽」两用例，用超时注入验证调用次数与状态翻转）+ GATE PASS。

## v1.0.11（2026-09-02）


- **embedding 后台重试队列**：真机 14:27 日志显示 embedding 服务拥塞可持久超过 v1.0.10 的 6s 退避窗口（3 次尝试全撞 30s 超时），文件最终未入库。现在入库失败时把已解析文本放入内存队列，后台任务每 20s 扫描、按 `reader.embed_retry_interval`（默认 2 分钟）节奏自动重试，最多 `reader.embed_max_retries`（默认 10）次；成功后按 `silent_success` 决定是否回执，对用户基本透明。重试期间无需重发文件。
- **失败回执措辞修正**：原「⚠️ embedding 返回为空」会让 bot 之后从空检索结果瞎猜成「链接拉取超时」（真机 14:28 回复踩到）；改为「⚠️ 文件已收到、内容也读出来了，但嵌入模型暂时无响应，我会每隔 N 分钟自动重试入库」，bot 有据可依。
- `/file_status` 新增「⏳ 待重试入库」行（队列数量与文件名/已重试次数）；同名文件重复失败只保留一条队列记录（覆盖）。
- 回归 22/22 PASS（新增「失败入队+准确回执」「重试入库成功」「同名覆盖」三用例）。

## v1.0.12（2026-09-02）


- **`embed_max_retries` 默认 10 → 30**：真机 15:00–15:20 日志显示 embedding 拥塞实际由宿主 LLM（LongCat-2.0）长调用拖垮事件循环引起，持续远超 10 次 × 2 分钟窗口；默认提到 30 次 ≈ 覆盖 1 小时拥塞。
- **max_retries 改为重试时实时读配置**：原先入队时把上限写死进条目，热调配置对已排队文件无效；现在每次重试实时读 `reader.embed_max_retries`，热改配置立即生效（正在排队的文件也能受益）。
- 回归 23/23 PASS（新增「max_retries 实时读配置」用例）。
- 另：真机日志确认 v1.0.11 的准确回执与队列重试节奏（约 3.5 分钟/轮）均按设计工作，bot 未再出现「链接超时」错误归因。

## v1.0.13（2026-09-02）


- **embedding 大批量拆批调用（关键修复）**：真机 15:38 日志对比发现——黄石区 docx（38996 字节 ≈ 78 块）从 14:05 起**每次**都 30s 超时，而同期 A_Memorix / 表达向量的嵌入都成功；根因不只是拥塞，而是**把 78 块塞进一次 `llm.embed` RPC，单次调用本身就撞 cap.call 30s 上限**。现在按 `reader.embed_batch_size`（默认 16）拆批逐个调用再拼回结果，每次 RPC 远低于上限；某批失败则整单返回空（不拼残缺向量），由既有后台队列重试机制兜底。拆批进度有 INFO 日志。
- 回归 25/25 PASS（新增「10 条拆 4+4+2 三批合并」「拆批部分失败整单返回空」两用例）。

## v1.0.14（2026-09-02）


- **小文件全文直注**：新增 `reader.direct_inject_max_chars`（默认 6000 字）——会话内所有文件解析后全文合计不超过该值时，注入 hook 跳过 RAG 检索，**直接把文件全文注入 LLM 上下文**。小文件不再被 Top-K 检索截断丢内容，且完全绕开查询 embedding 调用（拥塞期查询也可能超时，直注路径零 RPC）；`search_file` 工具同步受益，小文件直接返回全文。超过阈值回落原检索路径，`0` 可关闭直注。
- `/file_status` 新增「全文直注阈值」行。
- 回归 30/30 PASS（新增直注命中、超阈值回落、阈值 0 关闭、幂等标记、search_file 全文 5 个用例）。

## v1.0.15（2026-09-02）


- **search_file 会话兜底（真机 18:51 日志修复）**：狸猫私聊场景——文件 18:51:30 已成功入库（81 块），但 Planner 三次调用 `search_file` 全部返回「当前会话还没有已入库的文件」。日志显示第一次调用传了 `session_id=''`、之后干脆不传——不能指望 LLM 每次都传对参数。现在 `_resolve_tool_session` 兜底：显式 session_id 命中直接用；否则自动定位「最近有文件入库的会话」（单会话场景必命中，多会话取最近上传的）；库为空时仍如实报告。工具描述同步注明「session_id 可留空」，返回结果携带实际会话 ID 与文件名清单，帮助 LLM 后续调用对齐。
- 回归 31/31 PASS（新增「空/错 session_id 兜底定位、空库如实报告」用例）。

## v1.0.16（2026-09-02）


- **修复 search_file 装饰器错绑（真机 19:15 日志，v1.0.15 回归）**：v1.0.15 把辅助方法 `_resolve_tool_session` 插在了 `@Tool` 装饰器与 `search_file` 定义之间——装饰器绑定的是紧随其后的函数，导致 search_file 工具被注册到辅助方法上，真机每次调用报 `unexpected keyword argument 'query'`。本地测试是直调方法所以没暴露。已把辅助方法移到装饰器之前，并同类排查出 v1.0.14 的 `@HookHandler` 与 `inject_file_context` 之间也插了 `_full_text_within_limit`（同一错误模式），一并修复。
- **新增装饰器绑定回归测试**：静态检查全部 6 处 `@Tool/@HookHandler/@Command` 装饰器-函数配对，辅助方法误插装饰器后立即 FAIL——本地即可拦截此类「直调测不出、真机必炸」的错误。
- 回归 32/32 PASS，GATE PASS。

## v1.0.17（2026-09-02）


- **大文件 LLM 概要注入**：全文超 `direct_inject_max_chars` 的文件，入库后用 `llm.generate` 生成一段概要（`FileEntry.summary` 缓存），注入上下文时概要附在检索片段之前——LLM 对大文件先有整体认识，再按需引用检索片段，缓解「只看到零散 chunk 不知道文件在讲什么」的问题。
- **概要取样策略**：源文本超 `summary_source_chars`（默认 12000 字）时按头/中/尾三段均匀取样拼接，控制摘要调用的 token 开销。
- **入库后后台预热**：大文件入库成功即 `asyncio.create_task` 预生成概要，不阻塞回执；注入时若发现还没生成会懒生成兜底（`_ensure_summary`）。
- **降级链路**：生成失败/异常一律静默降级，检索与注入不受影响；查询 embedding 失败但有概要时至少注入概要兜底；检索无命中但有概要时也注入概要。
- **manifest 变更**：capabilities 新增 `llm.generate` 声明——**真机部署时 `_manifest.json` 必须同步替换**（capabilities 变更不热更新，需完整重启）。

## v1.0.18（2026-09-02）性能优化专项


五项优化（C1–C5），全部带独立开关可回滚旧行为；回归 49/49 PASS + GATE PASS。

- **C1 分块合并**（`chunk_merge_enabled`，默认开）：递归切分出的相邻短碎片合并到接近 `chunk_size` 再成块，块数降至约 1/3，入库向量化耗时同步下降；`FileEntry` 新增 `source_chars` 记录原文长度，直注/概要阈值判定不再被 overlap 膨胀误导。
- **C2 embedding 并发提速**（`embed_concurrency` + `embed_batch_size`）：入库拆批后多批并发调用 `llm.embed`（默认并发 2），`embed_batch_size` 默认 16 → 64；新增 `query_embed_timeout`（默认 8s）——提问时查询 embedding 仅单次调用、超时立即降级概要兜底不重试，避免拥塞期把用户卡在请求模型之前。
- **C3 注入 memo 去重**（`inject_memo_enabled` / `inject_memo_ttl`）：同一会话同一问题在 TTL（默认 90s）内直接复用上次注入文本，零 embedding、零检索；hook 检索路径与 search_file 工具输出共享幂等标记，互不重复注入；文件入库、清文件、会话清理时自动失效。
- **C3 轮数去重**：`_tick_rounds_once` 按（问题，120s 窗口）计数，同问题跨 hook/tool/attempt 多次触发只算 1 轮——修复 5 轮配额被双触发减半的问题。
- **C4 概要异步化**（`summary_await_on_inject`，默认 false）：提问注入不再同步等待概要生成（旧行为会把 BLOCKING hook 卡住数秒），概要在后台生成、下次提问自然带上；`id(entry)` in-flight 去重防止重复起任务；`summary_retry_interval`（默认 600s）失败冷却，避免每次提问都撞一次超时；入库预热与懒生成共用同一入口。
- **C5 矩阵化检索**（`retrieve_use_matrix`，默认开）：缓存 L2 归一化向量矩阵，查询时一次点积算全库相似度；入库/清理/删文件自动置脏重建；块数多时检索开销显著下降，结果与逐条余弦一致，异常自动回退旧路径。
- **测试**：42 → 49 用例，新增异步概要（不阻塞/in-flight 去重/失败冷却）、注入 memo（去重/失效/轮数去重/tool 标记）、矩阵检索（一致性/置脏/回退）等；新增 2b5 前排空后台任务等时序隔离措施。

## v1.0.19（2026-09-03）防抖合并消息多文件修复


- **修复：message-debounce-cn 防抖合并消息里只有第一个文件被处理**（真机 09-03 10:49 日志）：防抖插件会把连续多条文件消息合并成一条（最多观测到 14 个文件合并成 1 条），文本含多行 `[文件] xxx，大小: N，链接: https://...`；旧版 `re.search` 只取第一个 `[文件]`，其余文件全部静默丢弃——批量发 20 个文件只有 3~4 个入库，且无任何报错。
- **修复方案**：新增 `_parse_file_hints`（复数）逐行解析全部 `[文件]` 行，每行独立摘出自己的下载链接（URL 各自归属，不再只认第一个）；`_detect_file` 对所有解析出的文件各自入库。单文件旧语义经 `_parse_file_hint` 兼容保留。
- **测试**：新增防抖合并 3 行解析（文件名/大小/URL 逐行正确）+ 多文件端到端入库（各自走 URL 下载）2 个用例，52/52 PASS + GATE PASS。

## v1.0.20（2026-09-04）错误回执静默


- **新增 `silent_errors` 配置（默认 true）**：文件处理失败（不支持类型、下载失败、超限、embedding 失败/重试耗尽、NapCat 未启用等）不再发送 ⚠️ 错误回执到群，只写 `logger.warning` 日志；需要恢复错误回执时设为 `false`。
- **收口方法**：新增 `_reply_error(stream_id, text, *, reason)` 统一处理所有错误回执点，所有错误路径替换为 `_reply_error`，受 `silent_errors` 开关控制。
- **测试**：新增 silent_errors 静默测试（默认静默不回执，开关关闭恢复 ⚠️ 提示）+ 6 处既有测试适配（临时 `silent_errors = False` 验证错误回执可见性），53/53 PASS + GATE PASS。

## v1.1.0（2026-09-07）性能与内存专项优化


审计报告见 `PERF_AUDIT.md`（11 项），本版全部修复：

**事件循环阻塞（P0）**
- **本地路径读文件进线程**：`_handle_file` 里 `Path.read_bytes()`（含 NapCat 落盘路径分支）是同步 IO，100MB 级文件会冻结整个事件循环（所有聊天/hook 全停顿）；现包 `asyncio.to_thread`，与解析路径行为对齐。
- **分块进线程**：递归分块是 CPU 密集任务（百万字文本可达秒级），`VectorStore.add_file` 的 `chunker.chunk()` 同样包 `to_thread`。
- **下载流式化 + 双重预检**：Content-Length 超限直接中断（不开始下载）；流式边下边累计，超限立即抛 `_DownloadTooLargeError`——旧版 `resp.content` 全量入内存且大小检查在下载完成之后，超限文件也先全下（瞬时内存 2~3 倍文件大小）。超限回执措辞不变。
- **httpx AsyncClient 单例**：连接池复用，免每次下载新建 client + SSL 上下文；`insecure_download` 配置变化时自动重建。

**内存无界增长（P1）**
- **空会话回收**：文件全过期后，(session_id, conversation_id) → 空 VectorStore 壳永久驻留（每群/每人一个）；清理循环现 `drop` 空库。
- **后台任务句柄注册表**：`create_task` 裸调只靠事件循环弱引用持有（有 GC 提前回收风险），且进行中的下载/解析/概要任务在 `on_unload` 后泄漏、插件重载后仍写旧 store；现统一走 `_spawn_bg()` 注册，卸载时全部取消并等待收尾。
- **重试队列不再持有全文**：条目从「解析全文」（可达数 MB × 最长 1 小时驻留）改为「临时文件路径」，重试到期时重新读取解析；成功/放弃/覆盖/on_unload 时均删除临时文件；临时文件丢失（系统清 temp）时明确提示重发。

**内存占用与计算效率（P2）**
- **向量统一 float32 ndarray**：入库后 `List[List[float]]`（Python float 每维 ~32B）转 `np.float32` 单块数组，内存约降 8 倍；矩阵构建/余弦直接复用；无 numpy 时自动回退列表。
- **检索 Top-K 用 argpartition**：O(N log N) 全排序 → O(N) 选 K 再排序；库大时有感。
- **注入幂等检查早退**：逐项检查 marker 即停，不再把全部上下文 items 拼成大字符串。
- **直注/概要全文缓存**：`FileEntry.full_text()` 缓存 join 结果，memo 未命中时不再每次 hook 重新拼接。
- **概要 pending 键修正**：`id(entry)` → `file_name`——CPython 下 entry 释放后 id 可能被新对象复用，理论上误判 in-flight 导致某文件概要永不生成。
- **概要冷却表裁剪**：`_summary_failed_ts` 24h 过期 + 总量封顶 256，随清理周期执行。
- **正则预编译**：降级文本解析 2 个正则、OOXML 前缀修正 3 个正则提到模块级。
- **NapCat SSL 上下文缓存**：`ssl.create_default_context()` 是 ms 级 CPU 调用，旧版每次 `_napcat_post` 新建；现实例级缓存（verify_ssl 变化时重建）。

**依赖与配置**
- **manifest 补声明 `httpx>=0.24`**：URL 下载路径的必需依赖，旧版漏声明——真机未装 httpx 时下载功能直接废掉。
- **`max_file_size` 默认 100 → 30MB**：与流式预检配合，内存峰值可控；大内存机器可调回。
- **`cleanup_interval` 默认 15 → 5 分钟**：过期文件最长多驻留时间同步下降；空会话回收/冷却表裁剪也挂在这个周期上。

## v1.2.0（2026-09-20）下载 SSRF 防护 + 依赖声明修正


针对插件市场 review 的三条阻断项与一条提醒：

- **【安全·阻断】URL 下载加白名单与地址校验（SSRF）**。旧版 `_download` 对 URL 不做任何域名或目标地址校验：
  而该 URL 来自消息正文（`_parse_file_hints` 从 `链接: ...` 抠出来），等于任何群成员都能
  让插件去 GET `http://127.0.0.1:...` 或 `http://169.254.169.254/latest/meta-data` 并把响应解析进上下文。
  现新增模块级校验层，下载前必过：协议（仅 http/https）→ 拒绝内嵌凭据 → 域名后缀白名单
  → **解析后每个 IP 必须为公网**。默认白名单为 QQ 文件域，**只比域名字符串挡不住**
  `http://2130706433/`、`http://0x7f000001/`、`http://127.0.0.1.nip.io/` 这类写法，所以校验落在解析结果上。
  新增配置：`download_url_policy` / `download_allowed_hosts` / `download_max_redirects` /
  `download_allow_private_hosts`（详见「下载安全策略」一节）。
- **【安全】重定向逐跳校验**。httpx 自动跟随关闭，改为手动逐跳：每一跳重新过完整校验，
  跳数受 `download_max_redirects` 限制——否则白名单域名 302 到内网即可绕过。
  副作用是修复了旧版「QQ 链接 302 时下载直接失败」的行为。
- **【安全】`insecure_download` 不再是绕开 TLS 的唯一手段**。新增 `download_ca_bundle`：
  指向 MITM 代理根证书即可保持证书校验开启（更推荐）。启动自检会把
  `insecure_download` / `download_allow_private_hosts` / `policy=off` 这些风险配置
  以 `[自检][安全] 风险配置：...` 显式打日志。
- **【安全】下载日志脱敏**：QQ 下载链接 query 带凭据，日志只留 scheme+host+path。
- **【阻断】manifest `urls.repository` 修正**为实际仓库 `github.com/orge-8/file-reader`
  （旧值误写为 `maibot-file-reader`）。
- **【阻断】manifest 补声明 `pdfminer.six`**：PDF 无标准库解析路径，缺库时只报「缺少依赖」，
  而描述里 PDF 是核心能力——属功能与声明不符，现作为必需依赖由 manifest 声明。
- **【修复】两处测试用例缺陷**（v1.1.0 自测里就存在，是它掩盖了上面的问题）：
  - `1j2 拆批部分失败` 用例引用了未定义的 `batch_seq`，首次调用即抛 `NameError`，
    于是"第 1 批失败 → 整单返回空"也满足断言 `result == {}`，**用例本身完全没验证到目标场景**。
    已改为按批内容区分失败批，并反查模拟调用序列 `["a","d","d"]` 锁死"第 2 批重试全失败"。
  - `1g3 多文件端到端` 用固定 `await asyncio.sleep(0.5)` 等并发后台任务，属竞态（偶发误报少文件）。
    已改为轮询等待条件成立。
- **【修复】`is_public_ip` 不能只依赖 `is_global`**：CPython 的 IPv4 `is_global` 不把组播
  `224.0.0.0/4` 算作非公网（实测返回 True），已显式叠加 `is_multicast`/`is_reserved`/
  `is_link_local`/`is_loopback`/`is_private`/`is_unspecified` 判定（由新增测试抓出）。
- 新增 15 条 SSRF 回归用例，含"白名单域名被 302 到云元数据后 **169.254.169.254 从未被请求**"
  与"首跳即被拒时零请求发出"两条以"实际发包记录"为证据的断言。
- **补齐测试基建，让门禁不再是假绿**（v1.1.0 门禁只跑了 `check_plugin` 一项，
  冒烟与 pytest 都是缺席状态，所以"全绿"毫无意义）：
  - 新增 `tests/smoke_test.py`（9 项）与 `tests/fakehost.py`：装入插件跑完整生命周期，
    覆盖组件清单（数量/类型/处理器名，专抓装饰器绑错人）、manifest 一致性、
    SSRF 守卫、风险配置告警、卸载收尾、hook 只读性、命令回执。
  - 新增 `tests/test_download_guard.py`（60 项参数化用例）：把下载安全契约做成
    门禁能跑到的一份，含"解析结果而非域名字符串""混合 DNS 结果也拒""非法策略退回 whitelist"。
  - 门禁结果从 `PASS 1 SKIP 0 FAIL 0`（假绿）变为 `PASS 3 SKIP 0 FAIL 0`。
  - 另修：`tests/smoke_test.py` 里日志断言的 `_LogCapture` 曾把 `getMessage()` 二次格式化，
    退化成未填参的模板文本，导致告警断言永远不匹配（自测写错，非产品缺陷）。

## v1.2.1（2026-10-07）市场 review 加固：跨会话兜底收紧 + DNS 重绑定 + verify_ssl 默认值


三条加固全部来自插件中心 AI review（均非阻断项，本轮主动收掉）：

- **search_file 跨会话兜底收紧（隐私向，review 第 1 条）**：旧版 LLM 不传/传错 session_id 时回退「最近有文件入库的会话」——多人群场景下等于把 A 会话上传的文件正文塞进 B 会话的 LLM 上下文，且真机日志证明 Planner 确实经常不传该参数，不是纸上风险。现在 `_resolve_tool_session` 规则改为：显式 session_id 命中直接用；**仅当全局只有一个会话存有文件时**才自动定位（v1.0.15 的单会话场景不回退）；多会话歧义时**拒绝兜底**（fail-closed），返回可执行的指引（提示补传 session_id）并打 WARNING 日志留痕，拒绝路径不泄露任何会话信息。hook 侧 `inject_file_context` 本就是精确匹配注入，不受影响。工具描述同步更新，帮助 LLM 在多会话场景主动带上 session_id。
- **下载连接钉定，关闭 DNS 重绑定窗口（review 第 2 条）**：旧版 `validate_download_target` 校验时解析一次 DNS，httpx 连接时**再解析一次**——两次解析之间域名可以换 IP；`download_url_policy = public`（README 明写的逃生口）下，攻击者自持 DNS 的域名可以先解析到公网 IP 过检、连接时再解析回内网 IP。现在校验通过的解析结果经 `collect_ips` 带出，实际请求直接连这些已校验 IP（`build_pinned_request`：Host 头/SNI/证书校验仍按原主机名，https 用 httpcore 的 `sni_hostname` 扩展，证书校验不降级），重定向每一跳独立「校验 → 钉定」，多个已校验 IP 只有连接类错误才依次尝试、绝不重新解析。`policy = off` 不解析也就无从钉定，维持旧行为。顺带把阻塞的 `getaddrinfo` 挪进 `asyncio.to_thread`，不再卡事件循环。
- **napcat.verify_ssl 默认 false → true（review 第 3 条）**：旧默认在 https 地址下会连主机名校验一起关掉（CERT_NONE）。新实例默认开启校验；**存量实例的 config.toml 不会跟随新默认值**，因此启动自检新增一条风险告警：`napcat.verify_ssl=false` 且 `napcat.http_url` 为 https 地址时打 WARNING（与 download 风险配置告警同款机制），提示改用系统信任的证书而不是关校验。
- 测试：pytest 门禁用例 72 项（新增连接钉定 6 项：`build_pinned_request` 单元契约、collect_ips 拒绝路径不带出 IP、端到端「出站请求打到已校验 IP」、重定向逐跳钉定）；smoke 新增「下载连接钉定」「search_file 跨会话兜底护栏」两项防回归，并把 verify_ssl 告警纳入风险配置告警检查；根套件新增 2a6b（多会话歧义拒绝兜底、拒绝不泄露内容、显式 session_id 各自命中）与 3h/4h/4i。两项修复均做了**反向验证**：还原旧实现后新用例确实 FAIL（钉定还原 → 域名参与连接；旧兜底还原 → LLM 幻觉 session_id 时拿到其他会话内容）。

## v1.5.0（2026-11-16）音频文件理解（Omni 听一次 → 文本入库 → 免费追问）

> 需求与设计决策经三轮 grill 追问定案；参考 [SengokuCola/music_appreciation_plugin](https://github.com/SengokuCola/music_appreciation_plugin) 的音频调用方式（OpenAI 兼容 `input_audio` + base64 data URI + `stream=true` SSE），但定位为 file-reader 的一种**文件解析器**而非一次性赏析 Tool。

### 已定决策（用户确认）

| 决策点 | 结论 |
|---|---|
| 路线 | Omni 直接理解（非 ASR 转写管线）；仅上传音频文件，不含 QQ 语音消息 |
| 追问架构 | 听一次 → 产出文本入库，走现有分块 + 向量/BM25 混合检索；追问免费不重发音频 |
| 触发 | 上传自动解析（与现有文件流程一致，`audio.enabled` 可关） |
| 产出 | 按内容自适应：语音→完整转写+要点；音乐→赏析；输出纪律写代码层（不编造/歌词最多引一两句） |
| 长音频 | **超限直接拒绝，不截断不分段**；时长为主（默认 ≤1200s=20min，qwen3-omni-flash 官方上限）+ 7MB 大小上限（base64 后 ≈9.3MB < 接口 10MB 硬上限，硬上限不可配置放宽） |
| 格式 | mp3/wav/flac/ogg/m4a/aac 直发，无 ffmpeg 依赖；silk/slk/amr/wma 明确拒绝并提示转格式 |
| 未配 Key | 友好配置指引（经解析失败通知注入模型），不当故障报错 |

### 改动清单

| 文件 | 改动 |
|---|---|
| `fr_audio.py`（新增） | 异步音频理解模块：扩展名/文件头嗅探、mutagen 时长预检（fail-closed：时长读不出也拒绝）、`_ask_omni` 流式调用与 SSE 拼接（心跳/坏 JSON 行跳过、HTTP 错误带 body 前 500 字符）、产出文本带元信息头部。无 self.ctx（铁律 8），日志经回调注入 |
| `file_parser.py` | `RECOGNIZED_UNSUPPORTED` 并入 silk/slk/amr/wma（单一来源 fr_audio）；同步入口对音频扩展名给准确原因（正常路径由插件先拦截，gz 内层音频/旧调用路径兜底）；`describe_supported_types` 补音频 |
| `plugin.py` | 新增 `_parse_to_text` 统一分派（音频→fr_audio 异步；其余→原同步解析器 to_thread），`_handle_file` 与 embedding 重试循环两处调用点收敛；无扩展名时文件头嗅探兜底；重试队列对音频确定性拒绝（未配 Key/超限）立即放弃不空转；`[audio]` 配置节（8 字段，api_key password 控件）；config_version 1.2.0→1.3.0；启动自检补音频通道 + 未配 Key 告警；WebUI 收起 audio 节 + 中文 label |
| `_manifest.json` | version 1.5.0；依赖增 `mutagen>=1.47`；host max 1.3.99→**1.4.5**、sdk max 2.21.99→**2.23.0**（实测后 bump，见下） |
| `tests/test_audio.py`（新增） | 17 项：判定/嗅探/预检 fail-closed（超大小/超时长/时长读不出/空文件/base64 硬上限）/Key 指引/Omni 请求形态（payload 契约）/SSE 解析/HTTP 错误/产出头部 |
| `tests/smoke_test.py` | 新增「音频通道」检查（分派/预检/Key 指引/silk 拒绝/文本入库检索/enabled=false，全程桩 Omni 离线）；依赖一致性检查纳入 mutagen 与 fr_audio |
| `tests/host_load_probe.py`（新增） | 官方宿主源码 PluginLoader 加载探针（严格区间 force=False + SDK 契约 + 组件数 4H/3C/1T）；Windows symlink 假成功检测 + junction 兜底 |
| `README.md` | 「音频文件」章节（开通指引/限制/成本）+ 故障排查章节 + 音频 FAQ |

### 官方最新版本实测（2026-11-16，交付准入依据）

| 项目 | 结果 |
|---|---|
| 官方版本核对 | MaiBot **v1.4.5**（GitHub latest release，2026-11-14）/ maibot-plugin-sdk **2.23.0**（PyPI，2026-11-14） |
| v1.4.5 宿主源码 PluginLoader 加载探针 | Host 1.4.5 + SDK 2.23.0，manifest 严格区间 `host 1.2.0~1.4.5 / sdk 2.5.1~2.23.0`、`force_plugin_compatibility=False`：**加载成功 1 个插件、8 个组件（4 HOOK_HANDLER + 3 COMMAND + 1 TOOL）、失败 0、契约 OK** |
| SDK 2.23.0 隔离环境全量测试 | 独立 venv（Python 3.13 + SDK 2.23.0 + pytest 9.2.0）：**237 passed / 0 failed**；冒烟 **12/12 PASS**；根目录功能自测 `test_file_reader.py` **全部通过** |
| devkit 门禁回归 | `gate.sh`：**PASS 3 / SKIP 0 / FAIL 0**（check_plugin PASS 40 / WARN 5 / FAIL 0；WARN 均为既有 ASCII 组件名配对提示与 README 章节建议，后者本次已补） |

注：1.4.5 宿主对超区间 Host 版本走「兼容模式放行 + WARN」、SDK 超区间仅 WARN（`manifest_validator._validate_runtime_compatibility` 源码核实）；本次仍按纪律实测后才 bump，未依赖该放行路径。

### 真机验证（2026-11-16 22:00~22:03，三份请求日志，v1.5.1 补记）

真机配置 `[audio]` Key 并部署后，端到端闭环验证通过（测试素材为一首 3 分 1 秒的中文流行歌曲母带 mp3）：

| 环节 | 证据 |
|---|---|
| 预检 | 7,259,576 字节 = **6.92MiB < 7.0 上限**（适配器显示 7.2MB 为十进制，非超限）；时长 3 分 1 秒；base64 ≈9.2MB < 10MB 硬上限 |
| Omni 产出 | 817 字赏析入库：「内容类型：音乐」+ 风格/编曲/人声/结构/歌词意象五段；歌词仅引一两句——输出纪律全部生效 |
| search_file | 小文件直注路径返回【音频理解】全文（planner 调用成功） |
| replyer 注入 | `file-reader:direct:` 条目注入 817 字全文 |
| 最终回复 | 给出具体听感（钢琴开头的安静氛围、副歌真声的情绪推进、结尾反复短句的感染力）——逐条对应赏析内容，无编造歌手身份 |

暴露的体验缺口（v1.5.1 修复）：planner 公告只说「已读入文件（817 字）」，planner（LongCat-2.5）不知道 mp3 已被听过，reasoning 纠结「我没有耳朵/817 字可能是歌词元数据」，首轮回复只围绕文件名，靠自发调 search_file 才答到点上（多耗一次工具 + 一轮 planner）。

## v1.5.1（2026-11-16）Planner 公告补音频语义

> 真机证据：见上方 v1.5.0「真机验证」节。行为变更仅公告文案与入库标记，解析/检索/注入链路零改动。

### 改动清单

| 文件 | 改动 |
|---|---|
| `vector_store.py` | `FileEntry` 新增 `is_audio: bool = False`；`add_file` 增 keyword-only 参数 `is_audio`（缺省 False，文档路径零影响） |
| `plugin.py` | 两处 `add_file` 调用点按 `text.startswith("【音频理解】")` 打标（fr_audio 产出头部契约）；`announce_file_context` 把音频与文档分开公告——音频段明示「已由音频理解模型完整听过，并转成理解文本入库（转写或赏析）」「你可以据此谈论音频内容、给出听感与评价，不要声称自己听不了音频」；文档段文案保持 v1.3.2 原口径不变 |
| `tests/test_audio.py` | 新增 5 项（17→22）：纯音频公告语义 / 文档公告口径不变 / 混合会话分段公告 / `_handle_file` 端到端打标 / `add_file` 缺省非音频 |
| `_manifest.json` | version 1.5.0→1.5.1（host/sdk 区间不变，官方最新仍为 1.4.5 / 2.23.0，本次复测通过） |

### 验证（2026-11-16，SDK 2.23.0 隔离环境 + 官方 v1.4.5 宿主源码）

| 项目 | 结果 |
|---|---|
| 官方版本核对 | MaiBot **v1.4.5** / SDK **2.23.0**（GitHub/PyPI 复核，与 v1.5.0 交付时一致，无新版本） |
| v1.4.5 PluginLoader 加载探针 | **PASS**：8 组件（4H/3C/1T）、manifest 严格区间、SDK 契约 OK |
| SDK 2.23.0 隔离全量 pytest | **242 passed / 0 failed**（237+5） |
| 根目录自测 `test_file_reader.py` | 全部通过（含 Planner 公告既有契约用例） |
| devkit `gate.sh` | **PASS 3 / SKIP 0 / FAIL 0**（check 41 PASS / 4 WARN 均既有；冒烟 12/12） |

注：本次修复效果（planner 不再自称听不了）需真机重发音频验证；离线测试已覆盖公告文案与打标链路。

## v1.4.0（2026-11-04）读取提速专项（方案 A0–A5 全量落地）

> 施工蓝图：`docs/perf-plan.md`。基线 v1.3.9；真机证据来自 11-03 15:21~15:48「鸟の小窝」19MB PDF 事故。

### 六项改动

| 项 | 改动 | 真机/本机效果 |
|---|---|---|
| A0 | `_handle_file` 用 `perf_counter` 包住取字节 / 解析 / 分块 / embedding / 词法索引五段，入库后打一条汇总日志；`VectorStore.add_file` 新增 `timing` 出参 | 26min 级空窗从「不可归因」变成「一眼看出卡在哪段」 |
| A1 | 新增插件实例级 `_file_inflight` 注册表（键 = `session\|file_id` > `url` > `(name,size)`，取到 NapCat 真实路径后再补一道 `path:` 强身份），检查与登记在同一段同步代码内完成 | 同一文件并发双触发只解析 1 次、embedding 只跑 1 次（旧版 `_recent_file_keys` 是 check-then-act，两任务同时通过） |
| A2 | PDF 引擎改为 `pypdfium2` 优先 + `pdfminer` 兜底，新增 `reader.pdf_max_pages`（默认 500）；纯扫描件直接给准确原因，不再让 pdfminer 白跑 | 18.4MB/141 页教材 **4.01s → 1.12s**；解析期 main loop 最大滞后 **59ms → 21ms**（C 扩展释放 GIL） |
| A3 | 默认分块 `512/100` → `1024/128` | 52 万字日志 **1351 块/22 批 → 591 块/10 批**；教材 PDF 179 块/3 批 → 81 块/2 批 |
| A4 | `_read_txt` 走 UTF-8 快路径，`chardet` 只探前 64KB | 31MB 日志编码探测 **0.22s → 0.03s**（UTF-8 命中时零探测） |
| A5 | 会话内 sha256 重发缓存（`_hash_index`，不落盘），命中即 `touch_files` 复用 | 同会话重发同一文件：回执秒回、零解析、零 embedding |

### 关键实现细节

- **A1 为什么不用旧去重**：`_recent_file_keys` 的「查时刻 → 写时刻」中间没有原子性，双 hook 并发进入时两个任务都能通过。新注册表登记的是 `asyncio.Task` 本身，`finally` 里按「键仍指向自己」撤销，不会误删后到任务的新登记。
- **A2 的空文本语义**：pypdfium2 解析成功但提取不到文字 ⇒ **直接报「可能是扫描件/图片型 PDF」**，不再降级 pdfminer（那只会再白跑几分钟拿到同样的空）。只有**引擎异常**才降级。双引擎都失败时报错信息带两边各自的原因。
- **A2 的提示通道**：解析器需要回话（「共 N 页、只读前 M 页」）但 `SUPPORTED_EXTENSIONS` 的签名是 `Callable[[str], str]`，加参数会破坏扩展名分派表。改用 `ContextVar` + `collect_parse_notes`：`asyncio.to_thread` 会复制上下文，并发文件互不串台（有专门用例验证）。
- **A5 的边界**（D5）：只做**会话内、不持久化**。跨会话复用有侧信道语义（B 会话能感知「此文件被处理过」），持久化则要引入缓存目录管理。`/clear_file`、清理循环回收会话、文件过期三条路径都会让对应键失效。

### 配置变更

| 配置 | 变更 | 说明 |
|---|---|---|
| `plugin.config_version` | 1.1.0 → **1.2.0** | 新增 `pdf_max_pages`，不 bump 旧实例的 config.toml 里不会出现该键 |
| `reader.chunk_size` | **512 → 1024** | 已部署实例的 config.toml 会保留旧值 512；想吃到提速需手动改或删掉重新生成 |
| `reader.chunk_overlap` | **100 → 128** | 同上 |
| `reader.pdf_max_pages` | 新增 500 | 0 = 不限制 |

### 依赖变更

- `_manifest.json` 新增 `pypdfium2 >=4.30`（BSD-3，预编译轮子，无 AGPL 冲突）。安装失败/缺轮子时 try-import 自动落回 pdfminer，行为与 v1.3.9 完全一致，无新故障面。

### 顺带修掉的测试债（不是代码回归）

- 根套件 `test_file_reader.py` 的装饰器配对白名单停留在 v1.3.0，缺 `announce_file_context`（v1.3.2 新增）——该 assert 一直红着，导致后面 3 条用例从未跑到。
- 白名单修好后暴露两处**测试内状态泄漏**：1g/1h 把 `napcat.enabled` 置 False 未恢复（1i4 回填用例因此走不到取字节）；1i 系列把 `ctx.llm.embed` 换成恒失败桩后未恢复（1i4 在取字节之后才失败，报错误导）。
- 矩阵检索清理用例：Windows `time.time()` 分辨率 15.6ms，入库与清理落在同一 tick 时 `retention=0` 不成立 ⇒ 偶发不清理。用例改为显式推进一个 tick，**不改产品语义**。

### 测试

- `pytest tests`：**220 项**全过（新增 `tests/test_perf_v140.py` 21 项：PDF 引擎分层 / 截断 / 扫描件 / 双失败原因 / ContextVar 贯通 / 编码快路径 / 分块耗时出参 / in-flight 去重 / 重发缓存 / 默认参数）。
- 根套件 `test_file_reader.py`：**75 项**全过（此前因上述测试债红着）。
- 冒烟 `tests/smoke_test.py`：11 项全过。
- 门禁 `gate.sh`：PASS 3 / SKIP 0 / FAIL 0。
- 反向验证（实测，不是声称）：
  - 把 `_claim_inflight_file` 改成永远放行（还原 v1.3.9 行为）⇒ 并发双触发解析次数变成 **2**，`test_concurrent_duplicate_triggers_parsed_once` 立刻变红 —— 去重确由注册表守住。
  - 把 `file_parser._pdfium` 置 None（模拟没装 pypdfium2）⇒ 真实 18.4MB 教材仍由 pdfminer 解出 72176 字 / 4.49s —— 降级路径可用，未装依赖不会变成读不了 PDF。

### 未做（见 perf-plan §3/§4）

- OCR（图片型 PDF）、解析↔embedding 流水线重叠、分块器预切、lxml/iterparse 改写、进程池 —— 均无实测支撑，明确不做。
- 真机验收待办：发一次奶蛙学 PDF，确认日志出现五段耗时且「已入库」只出现一次。

## v1.3.9（2026-11-03）Planner 公告补「正在解析」状态


### 问题

真机 11-03 15:21 群的完整时间线：

```
15:21:43  希然发文件（19MB PDF）
15:22:00  Planner：19MB 可能是视频，文件内容未知 → stop
15:48:13  岚 @我「来个观后感」
15:48:55  search_file → 还没有已入库的文件
15:50~54  绕去 web_search / moegirl / web_fetch，用 GitHub README 写观后感
15:47:46  （文件此时才入库，26 分钟）
```

`announce_file_context` 在 store 为空时直接 `return`，所以**整个解析窗口内 Planner
对文件一无所知**，只能猜「可能是视频」，或者断言「群文件我读不到」。

### 改动

- `_parsing: dict[token, {session_id, name, started_at}]`：`_handle_file` 一进来登记，
  `finally` 撤销；NapCat 回填真名时同步更新（公告显示真名而不是「附件」）。
- `_parsing_notice()`：拼一句公告，秒级说「约 N 秒」、超过 90 秒说「约 N 分钟」，
  最多列 3 个再收敛成计数。
- `announce_file_context`：文件已入库 → 原有那句；有解析中的 → 追加一句；
  两者都没有才不注入。会话隔离：只取 `session_id` 相同的记录。
- `_parsing_for()`：超过 3 小时的记录视为泄漏（只在异常取消路径才可能留下），
  裁掉并告警，避免永久说「正在解析」。
- `/file_status` 增加一行 `⏳ 解析中: N 个 — 《x》(已等 Ns)`：长解析期间
  「已入库文件 = 0」很容易被误读成文件丢了，这行直接回答「是不是还在处理」。

### 公告文案（不到 100 字，不注正文）

```
《奶蛙学 必修第一册.pdf》 正在解析入库（已等待约 26 分钟），当前还检索不到内容。
这不等于文件读不到：不要断言内容缺失，也不要重复调用文件读取工具；
需要回应时说明还在读、稍后再问即可。
```

### 新增测试

`tests/test_parsing_notice.py`（9 例）：秒/分钟两种量级、多文件收敛、仅解析时注入、
无状态不注入、跨会话不串、失败后不残留、处理中可见且用真名、陈旧记录被裁剪。

### 兼容性

无配置变更。

## v1.3.8（2026-11-03）长解析期间会话壳被回收 + 同一文件处理两遍

### 现象（真机 11-03 15:21 群「鸟の小窝」）

```
15:21:47  [napcat] get_file 命中: ...奶蛙学 必修第一册.pdf
15:47:46  已入库文件 奶蛙学 必修第一册.pdf：182 块（session=a9ce37…）
15:48:55  search_file → 当前会话还没有已入库的文件，请先上传文件。
15:54:20  replyer 注入 → 也没有「文件全文直注」日志
```

日志说入库成功，检索说库里空的。两者都真：写进去的是一个**没人引用的孤儿对象**。

### 根因

`_handle_file` 在**函数开头**就 `get_or_create`，于是 store 里立刻挂上一个 0 文件的
`VectorStore`；随后 19 MB PDF 解析了 26 分钟。而清理循环（`cleanup_interval=5` 分钟）
里有：

```python
if not vs.files:
    self._store.drop(sid, cid)      # 空壳回收（v1.1.0 防会话数无界增长）
```

26 分钟里它跑了 5 次，早已把这个壳 drop 掉。`_handle_file` 仍持有引用，`add_file`
照常写进孤儿对象 —— 日志「已入库 182 块」，store 里什么都没有。

**而且全程零日志**：空壳被回收时 `cleanup_expired` 返回 `[]`，`total_removed == 0`，
「后台清理：移除 N 个过期文件」这条根本不会打。所以从日志看像文件凭空消失。

小文件几秒入库，永远踩不到这个窗口——这就是为什么私聊的 docx 一直正常。

### 改动

1. **向量库延迟创建**：`get_or_create` 从函数开头移到 `add_file` 之前（抽成 `_get_vs`），
   解析期间不再存在空壳；
2. **in-flight 保护**：`_handle_file` 把 `(session_id, conversation_id)` 登记进
   `self._inflight`（**计数**，不是集合——防抖合并会把同一条消息里的 N 个文件并发丢进来，
   用集合时先完成的会抹掉 key），`_cleanup_once` 跳过这些键，`finally` 里减计数；
3. **兜底挂回**：`_reassert_vs` 在入库成功后检查实例是否还挂在 store 上，脱管则挂回
   （不覆盖已有文件的实例）；
4. **同一文件只处理一次**：去重键从 `name` 改为 `file_id`。同一个群文件会以两条消息
   出现——真实 `file` 段（name 常是占位符「附件」）与 `[事件-群文件上传]` 通知（带真名），
   按 name 去重时两者不同名，双双通过 ⇒ 2× 解析 + 2× embedding + 群里连收两条
   「已读取《…》」。`file_id` 才是稳定标识（文本降级形态没有 file_id，回退到 name）。

### 新增测试

`tests/test_inflight_race.py`（8 例）：空闲空壳仍会被回收（守住 v1.1.0 行为）、
in-flight 空壳不被回收、保护精确到会话键、脱管挂回、不覆盖已有实例、
两文件并发时计数为 2 且解析期间无空壳、解析失败不留壳、
`file_id` 相同的两条消息只处理一次。

### 兼容性

无配置变更，`_manifest.json` 仅版本号。

## v1.3.7（2026-11-03）入库回执默认关闭

### 问题

真机 22:10 私聊日志：

```
[消息发送服务] 鸣澜: 已读取《VoidMeleeAura.cs》，共 60 段
[消息发送服务] 鸣澜: 能看到，Python代码主体完整
```

两条消息并列发出。第一条是插件在 `_handle_file` 末尾直发的**独立消息**，与模型自己的人格化回复
完全无关——用户看到的是「机器人一句机械播报 + 一句正常回答」。

### 根因

`reader.ack_min_chars` 默认 20000，且判定是「原文字符数 ≥ 阈值 **或** 处理耗时 ≥ 10s」。
21KB 的 `.cs` 原文约 21551 字，命中第一个条件；60 块向量化又跑了 11s，命中第二个条件。
两条路都能触发，等于默认几乎必发。

### 改动

- `reader.ack_min_chars` 默认 `20000` → **`0`（关闭）**，语义从「大文件才发」改为「可选露头」
- 耗时兜底 `10s` → **`30s`**：10s 太容易踩到（21KB 文件因 embedding 就超了）
- README 配置表与字段描述同步说明「这是插件直发的独立消息，会与人格化回复并列」

### 升级注意

**已部署实例的 `config.toml` 不会自动补/改键**（宿主只在文件不存在时初始化），
所以升级后仍需手工把下面这行改成 0，否则回执照旧：

```toml
[reader]
ack_min_chars = 0
```

### 保留而非删除的理由

超大文件（几百页 PDF、几十 MB 代码库）真实入库要几十秒，全程静默会让人以为插件卡死。
所以保留开关，只是不再默认开启；`silent_success`（另一条「📄 已解析…」）仍为 `True`。

## v1.3.6（2026-11-02）插件中心提交准备

按 plugin-repo 现行规则（`CONTRIBUTING.md` + 2026-10 新增审核项）做的提交前整改，**无功能变更**。

### 兼容范围收敛（2026-10 新增的审核阻断项）

`1.99.99` / `2.99.99` 这类「永远兼容」写法已被列为阻断项，要求按**实际验证过**的范围填写：

| 字段 | v1.3.5 | v1.3.6 | 依据 |
|---|---|---|---|
| `host_application` | `1.0.0 – 1.99.99` | `1.2.0 – 1.3.99` | 真机 1.3.19；插件系统 v2 自 1.2.0 起；`1.0.x` 从未验证 |
| `sdk` | `2.5.1 – 2.99.99` | `2.5.1 – 2.21.99` | 本地 2.8.0 跑通全量测试；devkit 门禁 2.21.0；真机 ≥2.19.0（SnowLuma 要求） |

### 补齐仓库必需项

- **新增 `LICENSE`**（MIT，与 `_manifest.json` 的 `license: MIT` 一致）——通道 A 表单必勾项。
- **新增 `plugin_type: "data"`**：核心行为是「文件解析 → 知识入库 → 检索注入」，对应「数据与知识」类。

### README 依赖章节修正

- 删掉过时的 `pip install python-docx # 仅 .doc 老格式`（v1.3.5 已移除 `_read_doc`，`.doc` 现在走 `RECOGNIZED_UNSUPPORTED` 明确报错）。
- 补上 `docx2txt` / `python-pptx`（标准库主路径失败后的兜底）。
- 说明这些**刻意不写进 `dependencies`** 的理由：`pandas` 随宿主基线安装，其余是边缘格式兜底，写进 dependencies 会让每次部署多装重依赖。

### 隐私清理（提交前必做）

- 测试夹具里的真实 QQ 号 `3816023959`（与作者 Windows 用户名同源）→ 替换为 `1000000001`，昵称 `狸猫` → `测试用户`，共 2 处。
- 复查旧值**零残留**；179 项测试全绿。

### 关于 TLS 校验（审核会问，此处留档）

`reader.insecure_download` 与 `napcat.verify_ssl` 都**默认安全**：前者默认 `False`（即默认校验证书），后者默认 `True`；开启前者或关闭后者时都会打 warning 日志，README 有专章说明「优先用 `download_ca_bundle` 保持校验开启」。

保留该开关的原因：运行环境存在 TLS 中间人代理（如安全软件的 `proxy-root-ca.cer`）时，硬关校验会让**全部文件下载不可用**；把它做成默认关闭、显式开启、有替代方案的配置项，比直接删除更符合实际部署需要。

## v1.3.5（2026-11-02）死代码清理

用 AST 扫全仓库（含测试）逐个核实「定义了但没有调用点」与「只写不读」的符号，清理如下。

### 移除：只写不读的会话元数据落盘

- `SessionStore.save_meta()` 有两处调用（`on_unload`、后台清理循环），但 **`load_meta()` 从未被调用** —— 写了没人读。
- 更关键：`save_meta()` 只记文件名 / 轮数 / 上传时间，**不存向量也不存正文**，即使读回来也无法恢复检索能力（重启后文件必须重传）。
- 于是它唯一的实际效果是：每次文件入库、每次清理周期、每次卸载都做一次全量 JSON 序列化并写盘。
- 一并移除 `save_meta()` / `load_meta()` / `_meta_path()` 及 `plugin.py` 两处调用。`data_dir` 保留（启动日志用，便于排查部署路径）。
- 影响：实例 `data/plugins/org.mai-mai.file-reader/file_reader/sessions_meta.json` 不再生成，已有的可以直接删。

### 移除：无调用点的方法

| 位置 | 符号 | 说明 |
|---|---|---|
| `vector_store.py` | `FileEntry.touch()` | 与 `touch_files()` 重复，后者直接写 `entry.last_used` |
| `vector_store.py` | `VectorStore.list_files()` | 无调用（`files` property 已覆盖） |
| `vector_store.py` | `SessionStore.list_sessions()` | 无调用 |
| `lexical_index.py` | `LexicalIndex.mark_dirty()` | `add()` / `remove_file()` 内部已直接置 `_dirty` |
| `lexical_index.py` | `LexicalIndex.reset()` | 无调用；会话级释放走 `LexicalIndex(...)` 重建 |

### 移除：孤立函数与导入

- `file_parser.py::_pdf_from_stdlib()` —— 无人调用；`SUPPORTED_EXTENSIONS["pdf"]` 注册的是 `_read_pdf`（pdfminer）。
- `file_parser.py::_read_doc()` + 配套 `from docx import Document` 可选导入 —— `.doc` 不在支持列表（走 `RECOGNIZED_UNSUPPORTED` 提示另存为 docx），该函数永远不会被调用。
- 未使用的 `import json`（`vector_store.py`）、`Optional`（`lexical_index.py`）。

### 保留说明

`on_config_update()` 虽然没有本仓库内的调用点，但它是 SDK `Plugin` 基类的生命周期方法（`maibot_sdk/plugin.py`），由宿主调用，必须保留。

## v1.3.4（2026-11-02）全文直注去重叠

### 现象

真机 22:04 日志，`search_file` 明文路径返回的文件内容里有成段重复：

```text
content: """  ... eference:2]。本代码的软件限制是第二道防线...
""" from __future__ import annotations
import asyncio
eference:2]。
本代码的软件限制是第二道防线...
""" from __future__ import annotations
import asyncio
import time
```

模型在 Reply 思考里据此写下 “The extracted document has repetition and some corruption”，并在候选回复里准备说「有些段落重复」。

### 根因

`FileEntry.full_text()` 是 `"".join(self.chunks)`。而 chunks 由 `RecursiveCharacterChunker(chunk_size, chunk_overlap)` 切出，**相邻块带 `chunk_overlap` 长度的重叠**。直接拼接 = 每个重叠区被重复一次。

15 块 × overlap 100 ≈ 1400 字重复（原文 5875 字、实际注入约 7300 字，多出 24%）。块数越多膨胀越狠。

注：阈值判定用的是 `source_chars`（原文长度，v1.0.18 已修对），所以「5875 字 ≤ 6000」的判定是对的——**膨胀只影响注入给模型的内容本身**。

### 修复

- `FileEntry` 新增 `chunk_overlap` 字段，`add_file` 写入实际配置值；旧数据默认 0 → 退化为原行为。
- `full_text()` 拼接时**按最长重叠搜索**去掉相邻块重复：上限取 `chunk_overlap`，找不到重叠就不切。
  为什么不用「固定切掉 N 字符」：`chunk_merge_enabled` 开启时块边界并非等距，固定切会切掉正文。
- 没有真实重叠的块（短块 / 合并块）不会被误切。

### 影响

- 注入给模型的全文恢复为原文本身，不再出现「看似损坏」的重复段。
- 直注 token 消耗下降约 overlap×(块数-1)；块数多的长文档收益更明显。
- 检索路径（单块返回）不受影响。

## v1.3.3（2026-11-02）`search_file` 接住宿主注入的会话标识

### 现象

真机 21:53 日志：

```text
[推理中工具调用] 工具=search_file
search_file 未收到（有效）session_id，回退到唯一存有文件的会话 79588bdc971fac73433f5ec062aa1576
```

这次能回退成功，**只是因为当时全局只有一个会话存有文件**。一旦其他群聊也上传过文件，就会命中 v1.2.1 的 fail-closed 分支直接拒绝检索。

### 根因

`search_file` 第一行是 `del kwargs`，把宿主注入的上下文字段一并丢弃。而 Host 1.3.x 的 `_build_tool_context_payload`（`src/plugin_runtime/component_query.py:740-773`）本来就会补：

```python
stream_id = str(context.stream_id or context.session_id or "").strip()
if stream_id:
    payload["stream_id"] = stream_id
    payload["chat_id"] = stream_id
```

合并规则是「模型没传才补」。所以宿主一直在给，插件一直在扔。

### 修复

- `search_file` 先从 `kwargs` 取 `stream_id` / `chat_id`，仅在模型没显式传 `session_id` 时使用；
- 解析优先级：**显式 `session_id` > 宿主注入 `stream_id` > 全局唯一有文件的会话 > 拒绝**；
- 这**不是猜测**：值由宿主按当前执行上下文注入，与 `_store` 的 `session_id` 同口径，属已知归属。v1.2.1 收紧时「工具链路拿不到当前会话」的前提，在 Host 1.3.x 已不成立。
- 显式 `session_id` 与注入值冲突时以显式为准（尊重模型的显式意图）。
- 工具描述同步改为「会话归属由宿主自动带入，正常情况下不需要传 session_id」，减少模型无谓填参。

### 未改动

- 多会话**且宿主未注入**时仍 fail-closed，隐私护栏不变。
- 新增用例覆盖：注入 stream_id 命中各自会话、不串会话、显式优先。

## v1.3.2（2026-11-02）结构化 file 段直通 + Planner 文件状态公告

v1.3.1 真机验证通过后（`文件段匹配 mode=size` → `get_file 命中` → `文件名回填` → `已入库 6 块` → `全文直注 2264 字` → 回复正确），日志暴露两个遗留问题。

### 修复 1：结构化 file 段不再被丢弃

- 现象：`文件段无法提取内容: payload_keys=['file_id', 'name', 'size']` 每文件打两次（before/after）。
- 原因：SnowLuma v1.1.10+ 的 file 段只有 `file_id/name/size/busid`，`_seg_to_file` 只认 `base64/path/url` → 返回 `None` → 整段丢弃，只能退到 `[文件]` 文本 + `get_msg` 回溯。
- v1.3.2：`_seg_to_file` 在无内容字段但有 `file_id` 时返回 `{name, file_id, busid, size_hint}`，`_handle_file` 直接 `get_file` 取本地路径。
- 收益：省一次 `get_msg` RPC；不再依赖 `size` 消歧定位段（同名同大小也能对上）；warning 消失。
- 失败回执分支同步覆盖 `file_id`（`reason=napcat_no_content`），不再误报「没有可用于回溯的 message_id」。

### 修复 2：向 Planner 公告文件状态（信息对称）

- 现象（真机 11-02 21:39）：全文已直注 replyer 且答得正确，但 Planner 上下文没有这份内容 → 轮次 6 判定「我根本没读到文件内容，却编出了一个标题」→ 触发 `recall_last_message` 撤回重答。
- 根因：注入只注册在 `maisaka.replyer.before_model_request`，Planner 侧完全看不见 ⇒ 两侧信息不对称，**Planner 的自我校对反而制造故障**。
- v1.3.2：新增 `maisaka.planner.before_request` hook，只注入一句公告（文件名 + 总字数 + 「全文/片段会在生成回复时附上」+ 不必再调文件工具），**不注入正文**（Planner 逐轮 attempt 灌全文会把 token 打爆）。
- 文案按 `direct_inject_max_chars` 区分「全文」与「片段」，与实际供给一致，避免 Planner 依据错误前提决策。

### 兼容性

- 无 `file_id` 的旧形态（≤ v1.1.9 文本降级）走原路径，行为不变。
- `napcat.enabled=false` 时 file_id 分支不启用，仍按原逻辑报 `napcat_disabled`。

## v1.3.1（2026-11-02）适配 SnowLuma v1.1.10+ 结构化 file 段

真机环境：MaiBot Host **1.3.19** + SnowLuma Adapter **v1.1.13**（接 NapCat）+ `capabilities.files = true`。
故障现象（11-02 21:26 私聊实测）：文件字节其实已经拿到，最后一步被解析器拒收。

```text
[napcat] get_msg 成功: message_id='1556341576'
[napcat] get_file 命中: ...\NapCat\temp\飞天显卡呜呜转神教_白话版.docx   ← 真实文件名在这里
文件处理失败（silent_errors=True）: value_error | ⚠️ 不支持的文件类型: .(无扩展名)
```

### 背景：入站 `file` 段的两种形态

| SnowLuma Adapter | 入站 `file` 段 | `[文件]` 文本由谁生成 |
|---|---|---|
| ≤ v1.1.9 | 降级为 **text 段** | 适配器 `_build_file_text_segment()`，尾部带 `链接: {url}` |
| ≥ v1.1.10 | 结构化 `{"type":"file","data":{name,size,file_id,busid}}` | Host `FileComponent.to_plain_text()` |

`v1.1.10` 起（manifest `host min 1.3.18`）结构化段**不含 url**，且 NapCat 私聊 file 段的真实文件名在 `file` 字段而非 `name`，适配器的 `or "附件"` 兜底于是产出占位名。Host 1.3.16 又把 `to_plain_text()` 改成 `[文件] name，大小: N[，类型: mime][，file_ref: ref]`（删掉了 `链接:` 与 `文件ID:`）。

### 修复 1：`[文件]` 解析不再吞整行

- 旧正则 `\[文件\]\s*(?P<name>.+?)(?:\s*[，,]\s*大小[:：]\s*(?P<size>\d+))?\s*[，,]?\s*$` 用 `$` 锚定行尾，`.+?` 会一路吃到末尾：`附件，大小: 15397，file_ref: 11a7…` 整串被当成文件名 ⇒ `suffix` 为空 ⇒ 解析器按扩展名分派直接拒收。
- 新正则 `\[文件\]\s*(?P<name>[^，,]+?)(?:\s*[，,]\s*大小[:：]\s*(?P<size>\d+))?(?:\s*[，,].*)?$`：名字不含逗号、`类型:`/`file_ref:` 尾巴一律忽略。
- 代价：文件名本身含中英文逗号时会被截断——历史版本同样处理不了，非回归。

### 修复 2：用 NapCat 返回的真实文件名回填

- `_handle_file` 在拿到 `napcat_path` 后判断：占位/降级名**没有可用扩展名**而路径 basename 有时，用 basename 替换 `name`，并在写临时文件**之前**生效。
- 收益不止于解析成功：入库索引、注入上下文、回执里显示的都是真实文件名，`_search_cache_dir` 等按名回溯的兜底也能命中。
- 只做「无扩展名 → 有扩展名」单向回填，不覆盖适配器给的正确名字。

### 修复 3：占位名改用 size 消歧，不再 fallback

- `_match_file_seg` 新增 `size` 匹配方式：名字全未命中、但 `size_hint` 唯一命中一个 file 段时直接采用。
- 为什么需要：占位名「附件」永远匹配不上段内真实文件名，旧逻辑退到「取第一个」并打 WARNING —— 单文件消息每次文件都刷一条噪音，多文件消息则可能串档（v1.3.0 专门修过的静默故障）。
- `size_hint=0` 或 size 也不唯一时保持旧 `fallback` 语义，不改既有行为。

### 兼容性

- 文本降级路径（≤ v1.1.9）行为不变；`链接:` URL 下载路径不受影响。
- 已实测的 SFF（silent fallback）链路：`get_msg → file 段 → get_file → 本地路径` 在 Host 1.3.19 上仍然可用，无需改动。
- 新增回归用例：新 `[文件]` 文本形态解析、占位名回填入库。`pytest` 168 passed。

## v1.3.0（2026-10-30）正确性 + 混合检索 + 注入体验 + 格式层重建

按 `docs/IMPLEMENTATION_PLAN.md` 的批次 1–4 一次成型。四条主线：**答得准**（分块不再丢结构、补关键词召回）、**更像人类**（注入去机器味、没读到就说没读到）、**更耐用**（文件不再 5 轮就消失、长文档可持续追问）、**格式可信**（声明的格式真能读，读不了给准确原因）。

### 修复：分块器把文本结构吃掉了

- `chunker.py` 的 `_split_text` 旧实现 `text.split(sep)` 切完**直接丢弃分隔符**，递归也不拼回：`"你好。世界"` 变成 `"你好世界"`，段落换行、代码缩进全部消失。注入给模型的文本没有标点与分段，代码/表格最严重。这个 bug 不报错、不少块，只能靠 `join(chunks) == 原文` 的等价性断言发现。
- 现在分隔符**附着在前一片段末尾**，且递归只传剩余分隔符（`seps[i+1:]`，否则会在「片段+分隔符」上再次命中同一分隔符而无限递归）。
- 连续分隔符（`\n\n\n`、代码缩进空格）产生的空片段，其分隔符会**并进相邻片段**而不是被丢弃；`chunk()` 里原本的 `if c.strip()` 也会把 `"\n\n"` 整段扔掉——两处都改了，否则段落照样丢。

### 修复：一次发多个文件会静默串档

- 防抖合并后 N 条 `[文件]` 提示共用同一个 `message_id`（消息体里是 N 个 file 段），旧 `_pick_onebot_file_seg` 永远返回**第一个** file 段 → 14 个文件全被读成第一个文件的内容，再按各自文件名分别入库：静默串档，并且污染检索（库里出现 N 份「同一份内容 + N 个不同文件名」）。
- 新增 `_pick_onebot_file_segs`（取全部段）+ `_match_file_seg`（按 `Path(x).name` 精确匹配，`size_hint` 与段内 `file_size` 不等时排除，候选字段兼容 `file_name`/`name`/`file`/`title`）。
- 匹配方式进日志：`[napcat] 文件段匹配: name=xx.docx mode=name|fallback|ambiguous segs=N`，`fallback`/`ambiguous` 走 WARNING（串档是静默故障，不把匹配方式打出来真机无从排查）。

### 新增：BM25 词法检索 + RRF 融合（`lexical_index.py`）

- 纯向量对「查具体符号」近乎无能：函数名、报错码、编号、表格专名——语义相近但字面不同的块常排前面。
- 分词零依赖：中文按二元组（「第三章」→ 第三/三章），英文标识符**同时保留整体与子词**（查 `read_any_file_to_text` 整体命中，查 `file` 也能命中），`. _ -` 连接的写法（`deploy.sh`、`报告.pdf`）作为整体命中。
- 两路分数量纲不同（余弦 0~1 vs BM25 无界），用 **RRF（k=60）融合排名**而不是加权求和。
- 降级矩阵：向量可用+词法可用 → 融合；向量可用+词法停用 → 纯向量；**向量失败+词法可用 → 纯词法**（本次额外收益：embedding 拥塞时代码/报错码类问题仍能答）；两者都不可用 → 概要兜底。
- 内存护栏 `reader.lexical_max_tokens`（默认 200 万 token）：超限即停用该会话词法索引、释放倒排表、退回纯向量，**不抛错**，原因在 `/file_status` 可见。
- **回滚开关**：`reader.hybrid_retrieve_enabled` + 运行期命令 `/file_bm25 on|off`。为什么两者都要：宿主只在 `config.toml` **不存在**时才初始化，`config_version` 相同时完全不写回，即使 bump 也是「新默认值为骨架 + 旧值覆盖」——只改 `Field(default)` 对已部署实例永远无效。体感变差时必须有立刻可用的代码层退路。

### 新增：追问改写、相关度阈值、检索诊断

- 追问改写（纯规则、不调 LLM）：当前问句 ≤12 字 / 含指代词（这|那|它|上面|刚才|第X章…）/ ≤20 字且以「呢|吗」结尾 → 拼成「上一问 + 当前问」再检索。「那第三章呢」不再检索不到东西。不调 LLM 的原因：注入 hook 是 BLOCKING 且只有 11s 预算。
- 相关度阈值 `retrieve_min_score`（向量绝对下限 0.15）+ `retrieve_min_ratio`（相对 Top1 比例 0.5）。前者只作用于**有向量分**的候选——否则纯词法降级通路会被余弦阈值整条掐死。
- **无命中不再注入概要**（旧版拿概要顶上，等于给模型一份无法定位、无法引用的内容，反而诱导它编）。
- `/file_status` 新增环形诊断（最近 20 条）：模式 / 原始提问与改写后查询 / 向量候选数 / 词法候选数 / 融合后与过阈后条数 / Top1 分数 / 耗时 / 来源分布。只出模式与分数，不出正文。
- 工具侧与 hook 侧走**同一套**混合检索，避免「工具查得到、注入查不到」。

### 变更：注入体验（去机器味 + item_id 幂等）

- 注入文案改为事实式：`以下是本会话已读过的文件内容：` + `《文件.pdf》` + 正文；同一文件多块合并到同一标题下。**不再带** `【文件检索】`、`相关度 0.723`、`[1]` 编号、「供参考，仅在相关时引用」——模型会复述这套元信息。
- 幂等判定改看 `item_id` 前缀（`file-reader:{kind}:{uuid}`），与正文彻底解耦。旧版靠正文 marker 判重，marker 被配成空串就变成**永不注入**。`search_file` 的工具结果不是我们构造的 item，拿不到该前缀，所以正文标记降级为**代码层常量**，仅用于识别「工具已经把内容给过模型了」，避免紧接着重复注入。

### 变更：生命周期（滑动续期）

- `FileEntry.last_used`：过期判定从 `upload_time` 改为 `last_used`，**只有实际被注入的文件**才续期。
- 轮数只加给被注入的文件（旧版 `increment_rounds()` 给会话内所有文件 +1，没被问到的也跟着过期）；轮数去重 key 加入 `session_id`（旧 key 不含会话，A 会话问过「总结」后 B 会话问同样的话会被误判成「本轮已计数」，表现为文件永不过期）。
- `file_max_rounds` 5 → 20；新增 `file_absolute_ttl`（默认 720 分钟）：一直被问到的文件也不能永久驻留。
- 大文件回执：原文 ≥ 20000 字或处理耗时 ≥ 10s 时发一条中性的「已读取《X》，共 N 段」，其余保持静默。入库动辄几十秒，全程静默会让用户以为插件坏了。

### 新增：解析失败只告诉模型（不刷群）

- `silent_errors=true` 时旧版失败**只写日志**，用户和模型都不知道发生了什么，追问时模型只能凭空猜。
- 现在所有失败点登记到会话通知队列（单会话上限 10 条、TTL 600s、同名覆盖），注入 hook 在**任何情况下**先检查（包括本会话已经没有文件库时），注入一次即标记 delivered；同名文件成功入库或 `/clear_file` 时清除。
- `silent_errors=false`（旧行为）仍发群消息且不再重复注入，避免双重告知。

### 格式层重建（声明支持的必须真能读）

| 格式 | v1.2.1 实际 | v1.3.0 |
|---|---|---|
| odt | 走 `_read_txt` → zip 乱码（假支持） | zip + ElementTree 真解析 |
| ods | 需 pandas（假支持） | 真解析，数值取 `office:value` |
| odp | 走 pptx 解析器 → 必然失败（假支持） | 真解析，按 `draw:page` 输出幻灯片 |
| rtf | 走 `_read_txt` → 控制字乱码（假支持） | 移出支持列表，明确提示另存为 docx/txt |
| doc / ppt | 报「缺少 python-docx」等莫名错误 | 判 OLE 魔数 → 提示另存为 docx/pptx；不是 OLE 则按内容试 OOXML |
| xls | 缺依赖就失败 | OLE 时需 pandas+xlrd 并说明；扩展名错则按内容解析 |
| html | 原文入库（脚本样式吃 token） | `HTMLParser` 去标签，跳过 script/style/noscript/svg |
| ipynb | 按 JSON 原文入库（base64 图片撑爆分块） | 结构化取 cells，**跳过 outputs** |
| epub / eml / gz | 不支持 | 零依赖新增（epub 走 spine 顺序；gz 解压后按内层扩展名递归解析） |
| srt / vtt / ass / tex / rst / bib | 不支持 | 纯文本映射 |

- 新增 `detect_format()` 内容嗅探：读前 8 字节 + ZIP 中央目录（最多再读 `mimetype` 一个几十字节的小文件，**不解压正文**）。扩展名未知 → 用嗅探结果；扩展名与内容冲突 → 以内容为准并打 INFO（`.bin` 其实是 docx、转发后扩展名丢失都能读）。
- `describe_supported_types()` 重写：只列真能读的，与 README 同一口径。

### 配置变更

| 配置 | 变更 | 说明 |
|---|---|---|
| `plugin.config_version` | 1.0.0 → 1.1.0 | 新增键要落盘必须 bump（否则旧 config.toml 里看不到、也改不了） |
| `reader.file_max_rounds` | 5 → 20 | 已部署实例的 config.toml 保留旧值 5，需手动改或删掉重新生成 |
| `reader.file_absolute_ttl` | 新增 720 | 分钟；0 = 不限制 |
| `reader.hybrid_retrieve_enabled` | 新增 true | BM25 总开关 |
| `reader.hybrid_candidate_k` | 新增 20 | 每路参与融合的候选数 |
| `reader.rrf_k` | 新增 60 | RRF 常数 |
| `reader.lexical_max_tokens` | 新增 2000000 | 词法索引 token 上限，超限停用 |
| `reader.retrieve_min_score` | 新增 0.15 | 向量绝对下限；0 = 关闭 |
| `reader.retrieve_min_ratio` | 新增 0.5 | 相对 Top1 比例；0 = 关闭 |
| `reader.query_rewrite_enabled` | 新增 true | 追问改写开关 |
| `reader.ack_min_chars` | 新增 20000 | 大文件回执阈值；0 = 不发 |
| `reader.parse_notice_ttl` | 新增 600 | 失败通知存活秒数 |
| `reader.injection_marker` | **废弃（保留字段）** | 不再读取；保留是为兼容旧 config.toml，正文判重已改 `item_id` |

### 升级须知

1. **新版配置项不会自动出现在已部署实例的 `config.toml` 里**（宿主只在文件不存在时初始化）。bump 了 `config_version` 后宿主会补**新增**字段，但**已存在字段的值一律保留**——所以 `file_max_rounds` 若想用新的 20，需手动改。
2. 分块语义变了（保留分隔符），已入库的会话不受影响（内存态），重启后新文件按新语义切分。
3. 混合检索出问题先试 `/file_bm25 off`，不要急着改配置文件（改完要重启，且旧实例可能没这个键）。
4. `.doc/.ppt/.rtf` 现在会**明确报不支持**，不再是"读出一堆乱码"。若群里常发这些格式，请在群公告里提示另存为新格式。

### 测试

- `pytest tests`：168 项（新增 `test_chunker.py` 13 项、`test_napcat_multifile.py` 11 项、`test_lexical.py` 26 项、`test_injection.py` 20 项、`test_formats.py` 26 项；新增 `tests/conftest.py` 把插件根目录放进 `sys.path`，否则新测试全部 ImportError）。
- 根套件 `test_file_reader.py`：71 项全过（按新语义更新了分块等价性、注入文案、概要与轮数用例）。
- 冒烟 `tests/smoke_test.py`：11 项（组件清单加入 `file_bm25`）。
- 门禁 `run_gates.py --plugin file-reader`：PASS 3 / SKIP 0 / FAIL 0。
- 分块修复做了**反向验证**：还原旧 `_split_text` 后 6 项新用例立刻变红。

### 已知限制

- 长文档大纲式分段概要、独立 recall@k 评测集、OCR、rerank、老二进制 Office 真正解析——均未做，理由见 `docs/IMPLEMENTATION_PLAN.md` 的「非目标」。
- 批次 5（逐文件管理 `/file_list` `/file_del`、会话配额、zip 递归）未实施。
- 本地门禁覆盖不到宿主的两道硬闸（Host 版本区间校验、`_validate_sdk_plugin_contract`），真机首启仍需看日志确认进「已加载」。
