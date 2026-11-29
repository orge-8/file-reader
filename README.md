# 文件读取（File Reader）

MaiBot 插件：解析 QQ 群/私聊上传的文件，分块后做「向量 + BM25 词法」混合检索（RRF 融合），把最相关内容注入 LLM 上下文，实现低开销的文件问答。

> 参考 [astrbot_plugin_file_reader_pro](https://github.com/zz6zz666/astrbot_plugin_file_reader_pro) 移植。AstrBot 版依赖其内置的 `FaissVecDB` / `RerankProvider`，MaiBot 无这些组件，故本插件改用 **numpy 余弦相似度自实现向量库** + MaiBot 原生 **`llm.embed`** 能力 + **`before_model_request` hook** 注入。

## 工作原理

```
[文件] → 解析(file_parser) → 递归分块(chunker) → 向量化(llm.embed) + BM25 索引(lexical_index) → 会话级库(vector_store)
[提问] → 追问改写 → 向量检索 + 词法检索 → RRF 融合 → 相关度闸门 → 注入 LLM 上下文(before_model_request hook)
```

- 按 `(session_id, conversation_id)` 隔离，不同会话/对话的文件互不串扰。
  **v1.10.0 收紧**：`session_id` 有值即视为归属已知，该会话查不到就明确说「没有」，
  不再回退到「最近入库会话」——旧行为会把别的会话内容当成本次文件塞给模型。
- **混合检索**（v1.3.0）：向量负责「意思相近」，BM25 负责「字面命中」（函数名、报错码、编号、专有名词）。
  两路分数量纲不同（余弦 0~1 vs BM25 无界），用 RRF（倒数排名融合，k=60）合并排名而不是加权求和。
  一路不可用时自动降级：embedding 挂了还能走纯词法，词法超限就退回纯向量。
  **分词可切 jieba**（v1.10.0，`reader.tokenizer`，默认仍是零依赖的 bigram）。
- **媒体理解**：音频经 Omni 转写（v1.5.0）、视频经豆包全模态看+听（v1.8.0）、
  **图片经宿主 VLM 出描述**（v1.10.0，含 docx/pptx/xlsx 内嵌图、扫描件 PDF 整页、zip 内图片），
  产出文本一律当普通文档入库，**追问免费、不重发**。
  **送模型前先本地压缩**（v1.10.0）：长边 2048、WebP q85 起渐进降质到 q70 地板，把原本被
  `max_image_mb` 硬拒的超大图救回可识别范围（详见「图片 → 送模型前压缩」）。
- **追问改写**（v1.3.0）：「那第三章呢」这类短问/指代问会自动拼上上一问再检索，纯规则实现不调 LLM
  （注入 hook 是 BLOCKING，只有 11s 预算）。
- **滑动续期**（v1.3.0）：有效期从**最后一次被注入**起算，且只给实际被问到的文件计轮；
  另设绝对上限（默认 12 小时）防止文件永久驻留。长文档不再聊到第 6 轮就消失。
- **没读到就说没读到**：解析失败不刷群，只把原因注入给模型（由 persona 决定说不说、怎么说）；
  检索无命中时不注入任何内容（旧版会拿概要顶上，反而诱导模型编）。
- 注入用 `item_id` 前缀判幂等，重试不叠加；hook 全部 `ErrorPolicy.SKIP`，插件出错不阻断聊天。

### 读取耗时（v1.4.0）

真机「读文件慢」实测归因为三件事，逐条落地（完整证据与决策见 `docs/perf-plan.md`）：

| 项 | 手段 | 本机实测 |
|---|---|---|
| PDF 解析慢、拖垮事件循环 | pypdfium2 优先 + pdfminer 兜底 + 页数上限 | 18.4MB/141 页教材 4.01s → **1.12s**；main loop 滞后 59ms → **21ms** |
| embedding 批次数随块数线性增长 | 默认分块 512/100 → **1024/128** | 52 万字日志 1351 块/22 批 → **591 块/10 批** |
| 同一文件被双 hook 处理两遍 | in-flight 注册表（按 file_id / url / 真实路径去重） | 并发双触发只解析 1 次、embedding 只跑 1 次 |
| 同会话重发同一文件全部重跑 | 会话内 sha256 缓存（不落盘，清文件/清理自动失效） | 回执秒回，零解析、零 embedding |
| 大文本编码探测吃满 CPU | UTF-8 快路径 + chardet 只探前 64KB | 31MB 日志探测 0.22s → **0.03s** |

另外新增一条**可归因的耗时日志**（真机排障地基），入库后直接打出每段耗时：

```
文件处理耗时 奶蛙学 必修第一册.pdf：取字节=1.83s 解析=1.12s 分块=0.01s embedding=28.4s 词法索引=0.42s（词法构建=0.35s 矩阵=0.07s） 合计=31.8s（81 块 / 18.4MB）
```

### 内存与首次查询（v1.6.0）

v1.6.0 面向 4GB 真机，按「峰值 + 稳态 + 故障重试」三条链路治理：

| 项 | 手段 | 行为变化 |
|---|---|---|
| 原始字节同时驻留 | bytes/路径/URL/NapCat 统一限长流式落临时文件，哈希在落盘时同步计算 | 解析前释放 `fdata["bytes"]`，不再保留整份文件副本 |
| 首次提问卡顿 | BM25 与向量矩阵入库预建；查询 CPU 在 worker 线程、同一会话锁下执行 | 首次查询不阻塞 main loop；索引只构建一次 |
| 多文件峰值叠加 | 默认只激活 1 个文件处理，队列最多 3 个；全局数据预算 192MB | 队列满或预算不足时**拒绝新文件并保留旧文件** |
| 长期驻留 | 同名 BM25 替换、批量清理、通知/摘要任务/全文缓存回收 | 同名覆盖不再残留旧文本，历史会话键不再增长 |
| 故障重试重复解析 | embedding 失败保存 chunks 磁盘重试包，重试只做 embedding | 30 次重试中解析次数与 Omni 调用次数均为 1 |
| 解压/解析放大 | GZ 实际解压上限、ZIP 实际读取成员累计上限、非 PDF 文本上限 | GZ/ZIP 超限明确拒绝；非 PDF 文本 v1.11.5 起改为**截断并在正文末尾标注「其余内容没有读到」**；PDF 仍按页数截断并提示 |

BM25 postings 采用 `array('I')` 扁平结构，并在构建中逐块检查 token/posting 上限，超限立即停止并退回纯向量；不会再出现“完整建完几十万 posting 才发现超限”的峰值。`/file_status` 会显示插件 PID、数据占用估算、队列拒绝次数、重试包磁盘量以及词法 tokens/postings。

> 存量实例注意：`config.toml` 只在缺失时初始化，已有字段不会被新默认值覆盖。新增容量字段需按 README 配置表手动补齐；活跃/队列槽位修改后需完整重启。默认 `max_file_size` 对**新实例**为 20MB，老实例保留原值。

## 安装

1. 将本目录放入 MaiBot 的 `plugins/` 文件夹，重启 MaiBot 或通过 WebUI 启用。
2. 安装依赖（见下）。

### 依赖

**核心格式零依赖**：docx / xlsx / pptx / csv / txt 及全部代码/文本类文件用 Python 标准库（zipfile + ElementTree / csv）直接解析，**无需安装任何第三方库**——插件跑在 MaiBot 的独立子进程里，这样本地与真机行为完全一致，也省去了找对 python.exe 装库的麻烦。

**由 manifest `dependencies` 声明（插件管理器会安装，无需手工处理）**：

| 包 | 用途 | 缺失后果 |
|---|---|---|
| `numpy` >=1.24 | 向量库余弦相似度（`vector_store.py`） | 插件无法加载 |
| `httpx` >=0.24 | URL 来源文件的流式下载 | URL 下载路径不可用 |
| `pdfminer.six` >=20221105 | PDF 解析**兜底**引擎 | pypdfium2 也缺失时读不到 PDF |
| `pypdfium2` >=4.30 | PDF 解析**首选**引擎（v1.4.0） | 自动降级 pdfminer：功能不缺，但慢约 3.6× 且解析期间抢 GIL（真机会出现 main loop 秒级卡顿） |
| `mutagen` >=1.47 | 音频时长元数据（v1.5.0，超限预检用） | wav 仍可用标准库读时长；mp3/flac 等读不出时长会被 fail-closed 拒绝 |
| `jieba` >=0.42,<0.43 | BM25 词法分词（v1.10.0，可选能力） | 仅当 `reader.tokenizer=jieba` 时需要；缺失/初始化失败自动退回 `bigram` 并记原因，**不影响加载** |
| `Pillow` >=9.1 | **图片送模型前压缩**（v1.10.0，`fr_image_compress.py`）+ 扫描件 PDF 整页渲染 | 压缩与整页识别都**降级跳过**（原图直送、整页识别不可用）；插件仍能加载，普通 PDF 文字解析不受影响 |

> ⚠️ **PDF 是必需能力**：PDF 没有标准库解法。v1.4.0 起按 `pypdfium2 → pdfminer` 两级降级，
> 两个引擎都不可用时才报错（报错信息里会带上两边各自的失败原因）。
> 本机实测 18.4MB / 141 页教材：`pypdfium2` **1.12s**，`pdfminer` **4.01s**，且前者解析期间
> main loop 最大滞后 21ms（后者 59ms）——C 扩展释放 GIL，不再拖被动事件循环。
> 若插件管理器不自动装依赖，请手动执行：`pip install pypdfium2 pdfminer.six`

**可选手工安装**（缺失时全部有降级路径，不影响插件加载与其它格式）：

```bash
pip install chardet          # txt 编码探测；缺失时退回多编码轮询猜测（utf-8 → gb18030 → utf-16）
pip install docx2txt         # docx 兜底：标准库 zip+XML 是主路径，它只在主路径解析为空时补位
pip install python-pptx      # pptx 兜底：同上
pip install pandas openpyxl  # 仅 .xls / .ods 老表格格式（xlsx/csv 已零依赖）
```

> **`Pillow` 从「可选」移入必需（v1.10.0）**：早期它只服务扫描件 PDF 整页渲染（边缘能力），
> 所以刻意不进 manifest。现在**每张送给 VLM 的图都要经它压缩**，属于主路径，已写进
> `dependencies`（`>=9.1`）。手工部署时若装漏了，插件不会 import 失败——压缩会打出
> 「Pillow 不可用」并**退回原图直送**（`/file_status` 的压缩行会显示原因），
> 但超大图就救不回来了。手补：`pip install "Pillow>=9.1"`（WebP 编码还需要 Pillow 的
> `webp` 扩展，官方 wheel 默认带；`fr_image_compress.webp_available()` 可测）。

> 其余可选包（`chardet` / `docx2txt` / `python-pptx` / `pandas`+`openpyxl`）**刻意不写进 manifest 的 `dependencies`**：`pandas` 随宿主基线安装（MaiBot 的
> `pyproject.toml` 已含 `pandas>=2.3.1`），其余几个都是「标准库主路径失败后才补位」的兜底，
> 写进 dependencies 会让每次部署多装若干重依赖，而收益只体现在边缘格式上。
> 全部按 try-import 处理，缺失时只在对应格式退化，不阻断加载。
>
> `.doc` / `.xls` / `.ppt` 旧版二进制格式不做解析（`file_parser.RECOGNIZED_UNSUPPORTED`），
> 收到时会给模型明确原因并建议另存为新格式，不会静默失败。

## 下载安全策略（v1.2.0）

插件的 URL 下载路径**不接受任意地址**。原因是一个真实的攻击面：适配器会把 file 段降级成纯文本
`[文件] x.docx，大小: 9547，链接: <URL>`，插件从这段文本里抠出 URL 去下载。
也就是说 **URL 完全由发消息的人控制**——任何群成员发一句带内网地址的"文件消息"，
旧版本就会去 GET 它并把响应体解析进 LLM 上下文（SSRF）。

因此 v1.2.0 起，下载前必须过四道校验：

1. **协议**：只允许 `http` / `https`（挡 `file://` 等）
2. **凭据**：拒绝 URL 内嵌用户名密码（`http://user:pass@host/`，常用于混淆真实主机）
3. **域名白名单**：默认只允许 QQ 文件域，见 `reader.download_allowed_hosts`
4. **解析后地址**：把主机名解析成 IP，**每个 IP 都必须是公网地址**——
   拒绝回环 `127.0.0.0/8`、私网 `10/8`·`172.16/12`·`192.168/16`、
   链路本地 `169.254/16`（含云元数据 `169.254.169.254`）、IPv6 回环/链路本地等

**为什么必须做第 4 步**：只比对域名字符串挡不住这些写法，它们都能表达 `127.0.0.1`——

| 写法 | 说明 |
|---|---|
| `http://2130706433/` | 十进制的 127.0.0.1 |
| `http://0x7f000001/` | 十六进制的 127.0.0.1 |
| `http://127.1/` | 短写 |
| `http://127.0.0.1.nip.io/` | 通配 DNS 解析到回环 |
| `http://attacker.com/` | 自己的 A 记录指向 `10.0.0.1` |

所以流程是「**白名单 → 解析 → 逐个 IP 判公网**」，两层都过才放行。

**重定向**：httpx 的自动跟随被显式关闭，改为手动逐跳处理（`reader.download_max_redirects`，默认 3 跳）。
**每一跳都重新做上面四道校验**——否则一个白名单域名只要 302 到 `http://169.254.169.254/` 就能绕过。

**关于 TLS 校验**（回应当前 review 里 `insecure_download` 的提醒）：
运行机器存在 TLS MITM 代理时不必关掉证书校验，把代理根证书路径填进
`reader.download_ca_bundle` 即可**保持校验开启**。只有万不得已才用 `reader.insecure_download`
（它只对该域名关校验、不会放开白名单之外的地址，但毕竟丢了证书这道关）。

**日志脱敏**：QQ 文件链接的 query 里带 `fname`/签名等凭据，所以下载日志只记录
`scheme + host + path`，query 一律打码为 `?<已隐去>`。

## 配置

配置项在 `plugin.py` 的 `config_model` 中声明，首次加载后 Runner 自动生成 `config.toml`，可通过 WebUI 编辑。

| 配置项 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| plugin.enabled | bool | true | 是否启用插件 |
| reader.max_file_size | int | **20**（v1.6.0，旧版 30） | 单文件大小上限（MB）。v1.6.0 起原始文件直接限长流式落临时文件，不再常驻 bytes；存量实例保留旧值 |
| reader.active_file_limit | int | 1 | 同时激活的文件处理数（v1.6.0）。4GB 真机建议保持 1；修改后需完整重启 |
| reader.pending_file_limit | int | 3 | 文件处理队列总上限（含活跃任务）。队列满时拒绝新文件并保留已有文件；修改后需完整重启 |
| reader.data_budget_mb | int | 192 | 全部会话的近似数据预算：chunks + 向量 + 矩阵 + BM25。超限拒绝新文件，不淘汰旧文件；0 = 不限制。不包含 MaiBot/Python 基础运行内存 |
| reader.retry_disk_budget_mb | int | 128 | embedding 失败重试包与临时文件总磁盘上限；超限拒绝新重试并提示重发；0 = 不限制 |
| reader.max_uncompressed_mb | int | 20 | GZ 解压后与 ZIP 实际读取成员的累计上限；超限明确拒绝，防压缩炸弹 |
| reader.parsed_text_max_chars | int | 2000000 | 非 PDF 文档解析文本上限（字符数）。v1.11.5 起超限**截断而非拒绝**：保留前 N 字符，正文末尾追加 `[内容已截断]` 标注、解析提示同时记一条（真机 11-29 那份 256 万字的《当茉莉花开时》因此能读到前 200 万字）；PDF 仍按页数截断；0 = 不限制 |
| reader.chunk_size | int | **1024**（v1.4.0，旧版 512） | 分块大小（字符数）。块数直接决定 embedding 批次数：52 万字日志实测 1351 块/22 批 → 591 块/10 批。检索粒度变粗由 BM25 词法检索兜底 |
| reader.chunk_overlap | int | **128**（v1.4.0，旧版 100） | 分块重叠（字符数），随 chunk_size 同比放大（约 12%） |
| reader.pdf_max_pages | int | 500 | PDF 最多解析页数（v1.4.0）：超过即截断，并在日志与回执中提示「共 N 页、只读前 M 页」；0 = 不限制 |
| reader.chunk_merge_enabled | bool | true | 短碎片合并（v1.0.18）：相邻短碎片合并到接近 chunk_size 再成块，块数降至约 1/3，入库向量化耗时同步下降；关闭回退旧逐碎片成块 |
| reader.retrieve_top_k | int | 6 | 检索返回的相关块数量 |
| reader.retrieve_use_matrix | bool | true | 矩阵化检索（v1.0.18）：缓存 L2 归一化向量矩阵，查询时一次点积算全库相似度（入库/清理自动置脏重建）；块数多时检索开销显著下降；异常自动回退逐条余弦 |
| reader.file_retention_time | int | 60 | 文件有效时间（分钟）。**v1.3.0 起为滑动续期**：从最后一次被注入起算，没人问就会正常过期 |
| reader.file_max_rounds | int | **20**（v1.3.0，旧版 5） | 文件最大参与轮数，**只给实际被注入的文件计轮**。⚠️ 已部署实例的 config.toml 会保留旧值 5，需手动改或删掉重新生成 |
| reader.file_absolute_ttl | int | 720 | 文件绝对存活上限（分钟，自入库起算）：一直被问到的文件也不能永久驻留；0 = 不限制 |
| reader.cleanup_interval | int | 5 | 后台清理间隔（分钟）；同时负责回收空会话向量库与裁剪概要冷却表（v1.1.0） |
| reader.enable_group | bool | true | 是否处理群聊文件 |
| reader.announce_in_group | bool | false | 群聊是否向 Planner 公告「本会话已读入文件」（v1.11.0）。群里的文件不一定是发给 bot 的，公告等于暗示「这是给你的」，Planner 会主动拿别人的文件接话；关闭后群里**仍会**公告「正在解析」状态，避免模型误判内容缺失。需要旧行为时置 true |
| reader.notify_when_ready | bool | true | 私聊文件解析入库完成后唤醒 Planner，由它决定是否告知用户「可以问了」（v1.11.0）。解决「收到文件只让对方等、解析完没有下文」；仅私聊、且解析耗时 ≥10 秒才触发，群聊不触发。插件**不直发**消息，是否开口由模型决定（直发会与人格化回复并列，v1.3.7 已否决） |
| reader.download_url_policy | str | whitelist | URL 下载校验策略（v1.2.0）：`whitelist` = 只允许白名单域名；`public` = 允许任意主机但仍必须是公网 IP；`off` = 不校验（仅排障，危险）。三种策略**都**拒绝回环/私网/链路本地地址并逐跳校验重定向；写错的值退回 `whitelist`。v1.2.1 起校验通过的 IP 会**钉定到实际连接**（Host/SNI/证书校验仍按原主机名），DNS 重绑定窗口关闭 |
| reader.download_allowed_hosts | str | ftn.qq.com,qfile.qq.com,nt.qq.com.cn,qq.com,weixin.qq.com | URL 下载域名白名单，逗号分隔，后缀匹配（含子域，边界安全：`eviltfn.qq.com` 不匹配 `ftn.qq.com`）。留空 = `whitelist` 下拒绝一切 URL 下载 |
| reader.download_max_redirects | int | 3 | URL 下载最大重定向跳数，**每一跳重新做域名+地址校验**；0 = 不跟随重定向 |
| reader.download_allow_private_hosts | bool | false | 允许下载目标解析到内网/回环（v1.2.0）。仅当适配器用本机 HTTP 服务提供文件时才需要，且该主机还必须同时加进白名单；开启等于重新放开对内网的访问能力，默认关闭 |
| reader.download_ca_bundle | str | （空） | 自定义 CA 证书路径（PEM）。运行机器有 TLS MITM 代理时指向代理根证书即可**保持证书校验开启**，优先用这个而不是 insecure_download |
| reader.insecure_download | bool | false | 下载文件时跳过 SSL 证书校验（内网 MITM 代理环境用，见常见问题）。优先改用 `download_ca_bundle`；开启后白名单之外仍是拒绝的，但对该域名不再把关证书 |
| reader.injection_marker | str | 【文件检索】 | **已废弃（v1.3.0，保留字段仅为兼容旧 config.toml）**。幂等判定改看注入项的 `item_id` 前缀，与正文内容解耦——旧版靠正文 marker 判重，marker 被清空就变成永不注入 |
| reader.silent_success | bool | true | 文件入库成功后保持静默（不发回执，日志仍记录）；设为 false 恢复「已解析 N 块」回执 |
| reader.silent_errors | bool | true | 错误回执静默（v1.0.20）：文件处理失败（不支持的类型/下载失败/超限/embedding 失败/重试耗尽等）只写日志、不发群消息；设为 false 恢复 ⚠️ 错误回执 |
| reader.embed_retry_interval | float | 2.0 | 嵌入失败后台重试间隔（分钟）；入库时 embedding 超时会先进后台队列定时重试 |
| reader.embed_max_retries | int | 30 | 后台重试最大次数（超过后放弃并提示重发文件；默认 ≈ 覆盖 1 小时拥塞，重试时实时读取、热改立即生效） |
| reader.embed_batch_size | int | 64 | 单次 llm.embed RPC 的最大文本条数；v1.0.18 配合分块合并从 16 提到 64（合并后单批约 8K 字仍远低于 30s RPC 上限），批数下降进一步缩短入库耗时；host 限流可调回 16 |
| reader.embed_concurrency | int | 2 | 入库拆批后的并发批数：多批同时调用 llm.embed（1 = 旧串行行为）；host 出现限流/批量报错时调回 1 |
| reader.query_embed_timeout | float | 8.0 | 提问时查询 embedding 的超时秒数：仅单次调用、超时立即放弃并降级概要兜底，不重试（避免拥塞期把用户卡在请求模型之前）；0 = 关闭超时（旧行为） |
| reader.direct_inject_max_chars | int | 6000 | 全文直注阈值（解析后总字符数）：会话内所有文件全文合计 ≤ 该值时，跳过 RAG 检索、直接把全文注入上下文（小文件全量可见且省一次查询 embedding）；0 = 关闭，始终检索 |
| reader.inject_memo_enabled | bool | true | 注入去重缓存（v1.0.18）：同一会话同一问题在 TTL 内直接复用上次注入文本（零 embedding、零检索），覆盖 hook 每次尝试重跑与 Planner/回复双触发；文件入库、清文件、会话清理时自动失效 |
| reader.inject_memo_ttl | int | 90 | 注入去重缓存的存活秒数 |
| reader.summary_enabled | bool | true | 大文件 LLM 概要：全文超 direct_inject_max_chars 的文件在入库后用 llm.generate 生成一段概要，注入上下文时附在检索片段前，让 LLM 对大文件先有整体认识；生成失败静默降级（不影响检索） |
| reader.summary_source_chars | int | 12000 | 生成概要时截取的源文本长度（字符数）：从文件头、中、尾三段均匀取样拼接，控制摘要调用的 token 开销 |
| reader.summary_max_chars | int | 500 | 概要文本的最大长度（字符数） |
| reader.summary_await_on_inject | bool | false | 提问注入时是否同步等待概要生成（v1.0.17 旧行为）；默认 false = 概要后台生成、不阻塞注入，下次提问自然带上 |
| reader.summary_retry_interval | float | 600.0 | 概要生成失败后的冷却秒数：冷却期内不再尝试生成（避免每次提问都撞一次超时）；0 = 不冷却 |
| reader.hybrid_retrieve_enabled | bool | true | BM25 词法检索总开关（v1.3.0）。开启后检索走「向量 + 词法 RRF 融合」，对函数名/报错码/编号这类字面查询显著更准；体感变差可关闭退回纯向量，**或直接用 `/file_bm25 off`** |
| reader.hybrid_candidate_k | int | 20 | 每路（向量/词法）参与融合的候选数 |
| reader.rrf_k | int | 60 | RRF 融合常数（越大排名差异越平缓） |
| reader.lexical_max_tokens | int | 2000000 | 单会话词法索引 token 软上限（旧字段，保留兼容）；实际生效值还会受全局额度约束 |
| reader.lexical_max_postings | int | 200000 | 单会话 posting 上限（v1.6.0）：超限停用该会话 BM25 并退回纯向量。postings 是索引内存主项，200k 为 4GB 真机保守起点 |
| reader.lexical_global_max_tokens | int | 400000 | 全部会话 BM25 token 总上限（v1.6.0）：新文件只使用剩余额度；超限仅降级词法，不拒绝文件 |
| reader.retrieve_min_score | float | 0.15 | 向量相关度绝对下限：余弦低于此值的候选在融合前丢弃。只作用于**有向量分**的候选，纯词法命中不受影响；0 = 关闭 |
| reader.retrieve_min_ratio | float | 0.5 | 融合后相对下限：低于 Top1 分数该比例的结果丢弃；0 = 关闭 |
| reader.query_rewrite_enabled | bool | true | 追问改写（v1.3.0）：短问/指代问自动拼上上一问再检索；纯规则，不调 LLM |
| reader.tokenizer | str | **bigram**（v1.10.0） | BM25 分词器：`bigram` = 中文按二元组切分，零依赖（默认，与旧版行为一致）；`jieba` = 按中文词切分，检索精度更高（「第三章」「注意力」能整体命中）但多占约 48MB 常驻内存、分词慢约 8 倍。切换后对**之后新入库**的文件生效（索引不落盘，无需重建）；jieba 未装或初始化失败自动退回 bigram 并记原因 |
| reader.ack_min_chars | int | 0 | 入库回执阈值（原文字符数），**默认 0 = 不发**：仅在超大文件确实需要露头时 >0，达到该值（或处理耗时 ≥ 30s）会额外发一条「已读取《X》，共 N 段」。⚠️ 这条是插件直发的独立消息，会与人格化回复并列出现 |
| reader.parse_notice_ttl | int | 600 | 解析失败通知的存活秒数（v1.3.0）：失败原因注入给模型（不发群消息），TTL 内只注入一次 |
| **snowluma.enabled** | bool | **true**（v1.7.0） | **适配器取文件通道**：经插件 RPC 调当前适配器（SnowLuma）的 public API 把 file_id 换成短期下载 URL，再走本插件的 SSRF 防护下载。**无需 NapCat OneBot HTTP 服务**；失败自动回退 NapCat 兜底（若启用） |
| snowluma.private_file_url_api | str | adapter.napcat.file.get_private_file_url | 私聊文件 URL API 名（SnowLuma 复用 adapter.napcat.* 命名空间；一般不用改） |
| snowluma.group_file_url_api | str | adapter.napcat.file.get_group_file_url | 群文件 URL API 名 |
| napcat.enabled | bool | false | NapCat HTTP 兜底取文件（v1.7.0 起为**第二道兜底**，首选通道是 snowluma；仅当适配器通道不可用且你开了 OneBot HTTP 服务时才需要） |
| napcat.http_url | str | http://127.0.0.1:3001 | NapCat OneBot HTTP 服务地址 |
| napcat.access_token | str | 空 | NapCat HTTP 的 access_token（未设置则留空） |
| napcat.timeout | float | 15 | HTTP 请求超时（秒） |
| napcat.verify_ssl | bool | **true**（v1.2.1 起） | HTTPS 时校验证书与主机名。默认从 false 翻转为 true：配 https 地址时关闭它等于允许中间人窃听/篡改（含 access_token）。**存量实例的 config.toml 不会自动跟随新默认值**——若你此前配了 https 地址且没动过这项，请手动改回 true 或删掉 config.toml 重新生成；本地 http 地址不受影响 |
| napcat.cache_dir | str | 空 | 可选：NapCat 文件缓存目录，`get_file` 失败时按文件名+大小在此搜索 |

### 适配器取文件（v1.7.0，首选通道）

官方 napcat-adapter 已合并进 **snowluma-adapter**（Host 1.3.0 起）。结构化 file 段只有
`{name, size, file_id, busid}`，不含文件本体。v1.7.0 的取文件顺序：

```
结构化 file 段（file_id）
  → ① ctx.api.call 适配器 public API 换短期下载 URL
       私聊 get_private_file_url(file_id, user_id)
       群聊 get_group_file_url(file_id, group_id[, busid])   ← busid=0 省略
  → ② 本插件 SSRF 防护下载（白名单 + DNS 钉定 + 逐跳重定向校验）落临时文件
  → ③ 失败时回退 NapCat HTTP 兜底（napcat.enabled=true 才走）
```

- **默认开箱即用**：`snowluma.enabled=true`，不需要 NapCat OneBot HTTP 服务（127.0.0.1:3001）。
  前提只有两个：宿主已加载 SnowLuma 适配器、manifest 声明了 `api.call`（本版已声明）。
- 下载 URL 提取优先 `data.url`（OneBot 标准形态），多 URL 响应不会拿错预览链接。
- 超大文件（段内 size > `reader.max_file_size`）**零 RPC 直接拒绝**，不浪费一轮解析。
- 日志关键字：`[snowluma] 文件下载 URL 解析成功` / `[snowluma] ... 调用失败` /
  `[snowluma] 下载失败（...），回退 NapCat 兜底`；加载时打 `适配器取文件(SnowLuma): 启用`。
- 失败回执精确化：file_id 链路失败报「适配器只提供了 file_id，经适配器解析下载地址后仍未取回
  文件内容」（reason=`no_content_file_id`），不再误报「NapCat 未返回文件内容」。
- **v1.8.1 离线文件修复**：QQ 离线文件服务器返回**裸 IP + HTTP** 链接（如
  `http://183.60.230.81/qqdownloadftnv5`），域名白名单覆盖不了，v1.7.0~v1.8.0 会误拒。
  现在适配器返回的 URL 按**可信来源**处理（`snowluma.trust_adapter_urls`，默认开）：
  首跳只做公网地址校验（内网/回环/云元数据仍拒绝），重定向跳回退域名白名单。
  **消息正文里的 URL 不受影响**，始终走域名白名单。设 `trust_adapter_urls=false`
  可回到旧行为（离线文件会再次被拒）。

### NapCat 兜底（第二道，可选）

旧版适配器（≤ SnowLuma v1.1.9）会把文件消息降级成纯文本 `[文件] 文章.docx，大小: 9547`，
hook 层拿不到文件本体；或首选通道解析/下载失败时，可启用 NapCat HTTP API 回溯：

1. 在 NapCat 里启用 OneBot **HTTP 服务端**（默认 `http://127.0.0.1:3001`），记下 access_token。
2. 插件配置里把 `napcat.enabled` 设为 `true`，填 `http_url` 与 `access_token`。
3. 完整重启 MaiBot（WebUI 改配置不会推送给运行中的插件）。
4. 发一个文件，看日志 `[napcat] get_msg 成功` → `[napcat] get_file 命中` → 回执「已解析」。

回溯链路：`[文件] xxx，大小: N` 文本 → 解析文件名 + 取 `message_id` → `get_msg` 拿原始事件 →
file 段的 `file_id` → `get_file` 换本地路径 → 读盘解析。任一步失败会在日志里留下 `[napcat] ...` 行。

## 音频文件（v1.5.0）

上传音频文件（`mp3` `wav` `flac` `ogg` `m4a` `aac`）后，插件调用 **Omni 音频理解模型**「听一次」，把产出文本（语音→转写+要点；音乐→赏析）当作普通文档解析结果入库，之后的追问走现有混合检索，**免费、不重发音频**。参考 [music_appreciation_plugin](https://github.com/SengokuCola/music_appreciation_plugin) 的调用方式（OpenAI 兼容 `input_audio` + base64 + `stream=true`）。

### 开通与配置（默认阿里云百炼）

宿主 `llm.generate` 不支持音频输入，音频理解需要**独立的接口与密钥**：

1. 开通[阿里云百炼](https://bailian.console.aliyun.com/)，在控制台创建 API-KEY（新用户各模态有免费额度）。
2. WebUI → 插件管理 → 文件读取 → **音频理解** 节，把 Key 填进 `api_key`，保存。
3. 直接发音频文件即可。默认模型 `qwen3.8-omni-flash`（v1.9.0 起；旧默认 `qwen3-omni-flash` 仍可用，但时长上限仅 20 分钟），也可换任何支持音频输入的 OpenAI 兼容接口（改 `base_url` + `model`）。

**未配置 Key 时不报错**：音频文件会收到一条配置指引（经解析失败通知注入给模型），其他文件类型完全不受影响。

### 限制与拒绝策略（不截断、不分段）

| 项 | 默认 | 说明 |
|---|---|---|
| 时长 | ≤ 1 小时（`max_duration_seconds=3600`，v1.9.0 起） | qwen3.8-omni-flash 官方上限 3 小时；base64 通道下 7MB 大小闸门通常先命中（128kbps mp3 约 7 分钟、32kbps 语音约 30 分钟）。超限**直接拒绝**并告知实际时长 |
| 大小 | ≤ 7MB（`max_file_mb`） | Base64 编码后约 9.3MB；**10MB 是 base64 传输通道通用硬上限（不区分模型，qwen3.8 也一样），不可配置放宽**。想吃模型 2GB/3 小时红利须走公网 URL 直传，当前未实现 |
| 格式 | 六种开放格式直发 | 不引入 ffmpeg 转换依赖；QQ 语音 `silk`/`amr`/`wma` 明确拒绝并提示转 mp3/wav |
| 时长读不出 | 拒绝 | fail-closed：无法证明在限内就不发（元数据损坏的 mp3 会命中） |

时长/大小预检在**发送前**完成（mutagen 读元数据），超限不产生任何模型调用费用。同会话重发同一音频命中 sha256 缓存，直接复用不重听。

**思考模式（v1.9.0）**：qwen3.8-omni-flash 默认开启深度思考且思考 token 计入输出预算，会挤占转写篇幅。插件在请求里显式 `enable_thinking=false`（转写/赏析是直给任务，不需要思考），输出预算全部留给理解文本，延迟与成本也更低。

### 成本

Omni 按音频时长计费（百炼 qwen3.8-omni-flash 约 7 token/秒音频输入）。一首 4 分钟的歌 ≈ 1680 token 输入，单次成本很低；**追问零成本**（文本已入库）。注意成本随时长线性增长：放宽时长闸门等于放宽单次花费上限。上传即自动解析，若群内音频量大可关 `audio.enabled`。

## 视频文件（v1.8.0）

上传视频文件（`mp4` `mov` `m4v` `avi` `mkv` `webm`）后，插件调用**豆包全模态模型**「看+听一次」——**画面描述与音轨转写一次调用同时得到**——产出文本带【视频理解】头部入库，之后的追问走现有混合检索，**免费、不重发视频**。

上传走火山方舟 **Files API（multipart 流式读文件）**，不做 base64 整读，20MB 视频不会撑爆内存；理解调用以 `file_id` 引用已上传文件。

**上传成功 ≠ 立即可用（v1.8.2）**：方舟服务端要先对视频做异步抽帧预处理（`status=processing`），插件会自动轮询文件状态直到 `active` 再发起理解（2s 起步、退避封顶 8s，总等待上限 = `request_timeout`，默认 300s）。因此发视频后「正在解析」会比普通文件多几秒到几十秒，属正常现象；预处理失败/超时会给出明确原因（经失败通知注入模型，不发群）。

**QQ「视频」消息同样支持（v1.9.1）**：在 QQ 里直接「发视频」（不是「发文件」）走的是 video 段，适配器会把它降级成 `[视频] 文件: xxx.mp4，大小: N` 纯文本。插件现在能识别这种形态，并经适配器 RPC 回溯原始消息拿到视频下载地址（`[snowluma].msg_backtrack_api`，默认开启，**不需要 NapCat HTTP 服务**），后续与文件形态完全一致：预检 → Files API 上传 → 轮询 → 理解入库。回溯失败时若启用了 NapCat 兜底会自动回退；都失败则给出明确原因（不再静默丢弃）。

### 开通与配置（火山方舟）

宿主 `llm.generate` 不支持视频输入，视频理解需要**独立的接口与密钥**：

1. 开通[火山方舟](https://console.volcengine.com/ark)，在「API Key 管理」创建 Key；在「开通管理」确认 `doubao-seed-2-1-lite` 系列模型已开通。
2. WebUI → 插件管理 → 文件读取 → **视频理解** 节，把 Key 填进 `api_key`，保存。
3. 直接发视频文件即可。默认模型 `doubao-seed-2-1-lite-260915`（¥0.8/¥2.7 每百万 token），也可换其他支持视频输入的方舟模型（改 `model`）。

**未配置 Key 时不报错**：视频文件会收到一条配置指引（经解析失败通知注入给模型，不发群消息），其他文件类型完全不受影响。

### 限制与拒绝策略（不截断、不分段）

| 项 | 默认 | 说明 |
|---|---|---|
| 大小 | ≤ 20MB（`max_file_mb`） | 面向 QQ 短视频；Files API 硬上限 512MB 不可放宽，配置只能收紧 |
| 时长 | ≤ 10 分钟（`max_duration_seconds=600`） | 超限**直接拒绝**并告知实际时长，提示剪辑后重发 |
| 日预算 | 20 个/天（`daily_budget`） | 只计真正发起上传的次数；跨天自动清零；0=不限 |
| 抽帧 | 1 fps（`fps`） | 上传时指定，控制 token 消耗 |
| 格式 | 六种开放封装直发 | `flv` `wmv` `rmvb` `rm` `3gp` 明确拒绝并提示转 mp4 |
| 时长读不出 | 拒绝 | fail-closed：MP4/MOV/AVI 读元数据（无 ffmpeg 依赖）；**mkv/webm 当前读不出时长，会被拒绝** |

预检在上传前完成，超限不产生任何费用。超限/超预算的拒绝原因经失败通知注入给模型（模型可向用户转述「剪短点再发」），**不直接发群消息**。同会话重发同一视频命中 sha256 缓存，直接复用不重看。

### 与音频的分派边界

改名的 mp4 / 无扩展名附件按文件头嗅探，**先判视频后判音频**（mp4 家族与 m4a 共享 ftyp 头，先判音频会把视频误喂给 Omni）；`M4A `/`M4B ` 品牌是纯音频，仍走音频通道。

**纯音频 MP4 不再被误判成视频（v1.9.2）**：有些音频（如 m4a 家族）用 `mp42`/`isom` 品牌封装成 MP4 容器，只有音轨没有视轨，ftyp 品牌与视频无法区分。旧版无扩展名时只看品牌，会把这类文件判成 mp4 视频送进更贵的视频通道。v1.9.2 起，mp4/mov 容器命中后会再读 moov 轨道（`trak→mdia→hdlr`）：**含视轨（vide）才走视频，只有音轨（soun）走音频**；读不到轨道信息时回退容器判定（保持旧行为）。真机场景：群文件通知把文件名落成占位符「附件」（无扩展名），一段 MP4 封装的音频现在会正确走 Omni 音频理解。

## 图片（v1.10.0）

文件里的图片现在能读懂了。**不需要配任何 Key**——图片走宿主自己的 VLM 任务
（`model_config.toml` 的 `[model_task_config.vlm]`），插件不再要一套 `base_url/api_key/model`。
宿主已经配好视觉模型，插件再要一份密钥是重复配置且必然配错。

### 两条入口

1. **直接发图片文件**（`png` `jpg` `jpeg` `gif` `webp` `bmp`）：整份就是一个图，走 VLM 出描述，
   产出带【图片理解】头部的文本入库，之后的追问走现有混合检索，**免费、不重发图片**。
2. **文件内嵌图片**：`docx` / `pptx` / `xlsx` / `odt` / `odp` / `ods` 里的图片、
   **扫描件 PDF 整页渲染**、`zip` 内的图片。解析时经**旁路收集器**抽出来，
   解析返回后统一送 VLM，描述附在正文之后：

```
───── 文件内图片（共 3 张，识别 2 张）─────
[图片 1/3 · 位置：word/media/image1.png] 一张柱状图，横轴是 2019–2023 年…
[图片 2/3 · 位置：第 4 页] 手写批注："这里的分母应该是季度数据"…
```

扫描件 PDF 正文为空时**不打这道分隔头**，直接把描述当正文——否则入库文本以一个悬空分隔线开头。

### 送模型前压缩（v1.10.0）

**图片在过闸门之前先做一次本地压缩。** 目的有两个，缺一不可：

1. **救回被闸门挡掉的超大图**——旧版 `max_image_mb` 是硬拒线，一张 3MB 的手机截图直接跳过、一个字都不给模型；
2. **统一降采样**——所有图（含 8K 截图、PPT 里 4000px 的大插图）先缩到长边 ≤2048 再送，传输字节降一个量级。

> ⚠️ **先明确省不到什么**：官方 OpenAI 端点的 high-detail 计费是「装进 2048×2048 框 → 短边收到 768 →
> 切 512 tile → `85 + 170×tiles`」，**2048 以上的像素本来就不计费**。所以在官方端点上，本地压缩
> **省的是传输字节，不是 token**。它真正必需的是**换自建/中转端点**的场景（那里按原始字节算钱）。
> 别指望压完账单就降。

**参数与算法**：长边上限 2048、WebP 质量从 85 起、渐进降质到底板 70（同时按 0.85 倍逐档缩边），
最多重试 2 档。每档编码完都比一次大小，取第一个达标的；一档都没达标就用**最小的那个**并在
`/file_status` 里写明「已压缩至 X，质量已降至地板」。编码用 `method=2`（质量优先，实测比默认
`method=4` 画质更好且体积不增）。

**两级保险退回链**：某档 WebP 反而变大时，**先用 JPEG 重编同一档**（`subsampling=0` 保画质），
JPEG 也变大才退回**原图**。只换编码器，不重跑整条阶梯——重跑等于把「变小」的希望寄托在更低的
质量上，而问题出在格式本身。

| 场景（实测） | 原图 | 压缩后 | 说明 |
|---|---|---|---|
| 手机截图 1080×2400 PNG | 2.84 MB | 148 KB（webp q85） | 接近纯文字，压缩率极高 |
| 照片 4000×3000 JPEG | 3.21 MB | 412 KB | 长边 2048 + q85，肉眼看不出差别 |
| 文档扫描 2480×3508 PNG | 1.36 MB | 298 KB | 文字边缘略软，OCR 级阅读不受影响 |
| 噪点多的图（压缩器最差输入） | 900×700 3935 B | 1288 B | 压缩率最低的场景，仍能降 2/3 |

**格式与透明**：

- `jpeg` / `webp` / `png` 原样透传会被宿主直接采信（白名单见下），所以压缩后统一输出 **WebP**；
- **PNG 也转 WebP**——实测文字截图转有损后体积小 53% 且误差可忽略，转 JPEG 会有 8×8 块效应；
- **含 alpha 的 PNG 保留 alpha**（WebP 原生支持），不做白底合成——合成会把「透明」这一信息永久丢掉，
  遇到深色背景的截图还会变成一块白斑。`compress_format` 可切 `jpeg`（此时才白底合成）或 `auto`
  （有 alpha 用 webp、无 alpha 用 webp；`jpeg` 才是真的强制 JPEG）。

**为什么必须排除 BMP/GIF 的快速通道**：宿主
`MaiBot-host-*/src/llm_models/model_client/openai_client.py` 里
`SUPPORTED_OPENAI_IMAGE_FORMATS = {"jpeg","png","webp"}`，命中即原样透传；**不在白名单的格式
（bmp/gif）会被宿主解码后重存成 PNG**——体积立刻回到未压缩量级，压缩的收益全作废。所以这两类
即使「已经够小、够小边」也强制重编码成 WebP。

**两道解压炸弹闸门**（压缩要解码，解码就会爆内存）：

| 闸门 | 默认 | 拦什么 |
|---|---|---|
| `compress_max_input_mb` | 20 MB | **入口字节**：不解码就能判掉，比解码后再炸安全得多 |
| `compress_max_pixels` | 4×10⁷（约 8000×5000） | **声明像素**：20000×20000 的 PNG 只有几百 KB，解码却要 1.6GB |

批内**串行**压缩、不并发：8 张 4000×3000 并发解码峰值约 350MB，4GB 真机承受不起；
串行峰值只有单张的约 60MB（与图片识别本身的 `concurrency` 无关，压缩是前置的单线程阶段）。

**确定性**：不写 EXIF/tIME、不传 `exif=`，同输入必须同字节——否则 `ExtractedImage.digest`（sha256）
去重会失效，同一个 logo 在 8 页 PPT 里会被识别 8 次。

**降级不阻断**：Pillow 缺失时压缩整体跳过（记一条 note，「不压缩、原图直送」），**绝不让插件
import 失败**。

### 五道闸门（先压缩，再过滤，最后花钱）

| 闸门 | 默认 | 拦什么 |
|---|---|---|
| 单张大小 `max_image_mb` | ≤ 2MB（**压缩后**） | 一张 20MB 高清扫描图 token 成本极高；现在先压缩，压完仍超线才算拦 |
| 入口大小 `compress_max_input_mb` | ≤ 20MB | 压缩**之前**的字节：超过就不解码，直接拦（防解压炸弹） |
| 最小边长 `min_pixels` | ≥ 64px | 图标 / 项目符号 / 装饰线 |
| 最小字节 `min_bytes` | ≥ 4KB | 压缩后已无信息量的小图 |
| 最大宽高比 `max_aspect` | ≤ 10:1 | 分隔线 / 横幅；0 = 不限制 |

> **`max_image_mb` 的语义变了**（v1.10.0）：从「一超就拒」变成「**压缩目标**」。真正的硬拒线
> 上移到了 `compress_max_input_mb`（默认 20MB，与 `reader.max_file_size` / 媒体收集器上限对齐）。
> 所以升级后你会发现以前被拒的 3MB 截图现在能识别了——这是预期的。

尺寸解析**仍零依赖**：PNG 读 IHDR、GIF 读逻辑屏幕、BMP 读信息头（负高度取绝对值）、
JPEG 扫 SOF 段、WebP 认 VP8X/VP8L/VP8 三种变体。**只有压缩与整页渲染需要 Pillow**——
尺寸/格式判定不 import 它，所以闸门在 Pillow 缺失时仍然照常工作。

**去重**：同一个 logo 在 8 页 PPT 里出现 8 次只识别 1 次（按字节 sha256）。
**张数上限**：`max_images_per_file=8`，去重后按张数截断。

### 日预算：按张累计 + 部分放行 + 失败退回

`image.daily_budget` 默认 **30 张/天**。三条语义一起生效：

- **按张累计**：一份 8 图文档吃 8 个名额（不是「一次文档算一次」）；
- **部分放行**：只剩 3 个名额就识别 3 张，其余跳过——**正文照常入库**，不整份拒绝；
- **失败退回**：VLM 报错/超时把名额退回去（没花的钱不该记账）；
- **跨天自动清零**：比对日期字符串惰性滚动，不引定时任务。0 = 不限。

### 配置（`[image]` 节）

与音频/视频的**关键差异**：这一节**没有** `base_url` / `api_key` / `model`——图片走宿主自己配好的
`[model_task_config.vlm]`。所以只有「开关 + 闸门 + 任务名 + 压缩」四类字段，共 21 项
（其中 8 项 `compress_*` 是 v1.10.0 送模型前压缩新增的）。

| 配置项 | 默认 | 说明 |
|---|---|---|
| image.enabled | **true** | 图片识别总开关。关闭后 docx/pptx/xlsx 里的图、扫描件 PDF、zip 内图片、直送的图片文件一律跳过，**正文照常解析** |
| image.task_name | **vlm** | 宿主模型任务名，对应 `model_config.toml` 的 `[model_task_config.vlm]`。宿主未配该任务时图片通道静默跳过、正文不受影响 |
| image.max_images_per_file | 8 | 单文件最多识别几张（同一 logo 重复出现先去重，再按张数截断）；0 = 不限制（不建议） |
| image.max_image_mb | 2.0 | **压缩后**单张大小上限（MB）。压不下来的超大图在此被拦；想更省流量可降到 1.0 |
| image.compress_enabled | **true** | 送模型前压缩总开关。false = 完全按旧行为（超 `max_image_mb` 直接拒，不解码、不占 CPU） |
| image.compress_max_edge | 2048 | 压缩目标长边（像素）。0 = 只按质量压、不改尺寸（不建议，2048 已是官方 high-detail 计费框） |
| image.compress_quality | 85 | 起始质量（WebP/JPEG 通用）。越高画质越好、体积越大 |
| image.compress_quality_floor | 70 | 质量地板：降质到此为止，再不行就缩边。**必须 ≤ `compress_quality`** |
| image.compress_max_retries | 2 | 阶梯档数（每档同时降质 10 与缩边 15%）。0 = 只试一档 |
| image.compress_max_input_mb | 20.0 | 压缩**入口**硬上限（MB）：超此不解码、直接拦（防解压炸弹）。**应 ≥ `max_image_mb`** |
| image.compress_max_pixels | 40000000 | 解码前像素上限（约 8000×5000）：声明尺寸超此直接拦，不解码 |
| image.compress_format | **webp** | 输出编码：`webp`（默认，支持 alpha）/ `jpeg`（白底合成、不保 alpha）/ `auto`（当前等价 webp，留作扩展） |
| image.max_media_total_mb | 20.0 | 单文件媒体总量上限（MB）。**独立于**正文解析预算，互不挤占。8 张各 1.9MB 的图 base64 放大后会一起压进上下文，这里按字节累计截断 |
| image.daily_budget | 30 | 每日识别张数上限，**按张累计**（一份 8 图文档吃 8 个名额）；超限部分跳过但正文照常入库，次日自动恢复；0 = 不限制 |
| image.concurrency | 2 | 并发识别路数（与 `embed_concurrency` 同口径）：瞬时 8 路 VLM 容易撞限流 |
| image.max_output_tokens | 512 | 单张描述的最大输出 token（约 200 汉字，够覆盖图表要点与截图文字） |
| image.request_timeout | 60.0 | 单张识别超时（秒）。超时只影响这一张，其余照常；失败会**退回**当日预算名额 |
| image.inject_images_max_chars | 2000 | 图片描述文本的字符上限（**入库即截断**，入库与注入共用同一份）。该额度独立于 `direct_inject_max_chars` 的正文额度 |
| image.min_pixels | 64 | 最小边长（像素）：小于 64×64 的多是图标/项目符号/装饰线 |
| image.min_bytes | 4096 | 最小字节数：压缩后不足 4KB 的基本无信息量 |
| image.max_aspect | 10.0 | 最大宽高比：超过 10:1 的多是分隔线/横幅；0 = 不限制 |

> ⚠️ **存量实例**：`config.toml` 只在缺失时初始化。从 v1.9.x 升级上来时若看不到 `[image]` 节，
> 在 WebUI 保存一次插件配置即可补齐（或删掉 `config.toml` 重新生成，注意先备份自定义值）。

### 失败静默（底线）

**图片是增强项，不该让一份能读的文档因为图读不了而失败。**
单张失败只影响这一张；整批全失败时正文照常入库，只在失败通知里留原因、不留分隔头。
`image.enabled=false` 时图片一律跳过，正文完全不受影响（退回 v1.9.x 行为）。

### 排查「图为什么没识别」

`/file_status` 里有两行直接给答案：

```
- 图片理解: 启用 (task_name=vlm, ≤8 张/文件, 压缩后≤2.0MB/张, 并发2, 今日预算=12/30)｜压缩≤2048px/webp-q85~70（webp）｜扫描件 PDF 整页识别: 可用
  └ 最近一次: 候选 5，识别 3，跳过 2，失败 0，压缩 4（省 9.8MB）
    · word/media/image3.png：图片过小（1820 字节 < 4096）
```

压缩行的三种形态：

| 显示 | 含义 |
|---|---|
| `压缩≤2048px/webp-q85~70（webp）` | 正常。括号里是**实际生效**的编码（`webp_available()` 为假时会退成 jpeg，行里会体现） |
| `压缩≤2048px/…（Pillow 不可用，原图直送）` | Pillow 装漏了。功能降级，超大图救不回来，但不影响其余解析 |
| `压缩已停用（compress_enabled=false）` | 手动关了。此时退回旧行为：超 `max_image_mb` 直接拒 |

三个分叉点依次看：**开关**（`enabled`）→ **任务名**（`task_name` 在宿主里是否配了）→
**预算/闸门**（`今日预算` 是否耗尽、每张被跳过的原因）。

- `task_name` 配错或宿主没配 `vlm`：图片通道**静默跳过**，正文照常解析，日志有原因；
- **扫描件 PDF 整页识别**需要 `pypdfium2` + `Pillow` 同时可用，缺任一则该行显示「不可用」
  （普通 PDF 的文字解析**不受影响**，那走 pypdfium2 的文本层）；
- `tif`/`emf`/`svg`/`heic` 等能从包里抽出来，但当前视觉通道只送 png/jpeg/gif/bmp/webp，
  其余跳过——日志与 `/file_status` 会写明原因。

### 成本

VLM 按图片 tokens 计费，一张 1024×1024 的图约 1~2k token 输入（具体依赖宿主的 VLM 计量口径），
输出上限 512 token/张（约 200 汉字）。**追问零成本**（描述已入库）。
`max_images_per_file` × `daily_budget` 就是最坏情况的上限，默认值下单日最多 30 张。

按官方 OpenAI 的 high-detail 算法（装进 2048² 框 → 短边 768 → 512 tile → `85+170×tiles`），
一张 4000×3000 的照片和它压缩到 2048×1536 的版本**落在同一个 tile 数上**——所以压缩省的是上传
带宽与延迟，**省不了 token**。省 token 只能靠 `max_images_per_file` 与 `daily_budget`（少送几张）。

## 命令

| 命令 | 说明 |
|---|---|
| `/clear_file` 或 `/clean_file` | 清除当前会话所有已入库文件 |
| `/file_status` | 查看插件状态（库规模/嵌入模型可用性/配置/**最近一次检索诊断**：模式、候选数、Top1 分数、耗时/**BM25 分词器**/图片通道与今日预算/最近一次图片统计） |
| `/file_bm25 on\|off` | **v1.3.0 回滚开关**：运行期开关 BM25 词法检索，立刻生效、无需重启；不加参数则查看当前状态。重启后回到配置文件的值 |

### `/file_status` 关键行怎么看（v1.10.0 新增两行）

```
- BM25 分词器: jieba（已预热）          ← 或 bigram（零依赖默认）/ jieba（未生效：<原因>，当前用二元组兜底）
- 图片理解: 启用 (task_name=vlm, ≤8 张/文件, 压缩后≤2.0MB/张, 并发2, 今日预算=12/30)｜压缩≤2048px/webp-q85~70（webp）｜扫描件 PDF 整页识别: 可用
  └ 最近一次: 候选 5，识别 3，跳过 2，失败 0，压缩 4（省 9.8MB）
```

- 「**切了 jieba 却没生效**」是排查检索变差的第一个分叉点：`未生效` 通常是 jieba 没装上或初始化失败；
- 图片那一行把「图为什么没识别」的三个分叉（开关 / 任务名 / 预算与闸门）压在一行里，
  下面 `最近一次` 会列出被跳过的具体图片与原因（最多 3 条，完整原因在日志里）；
- `压缩 4（省 9.8MB）` 只统计**真正变小**的图：命中快速通道（本来就够小）与批内重复（同一 logo）都不计数，
  所以不会出现「3 张同图省 3 倍字节」的骗人数字。

## 使用

1. 在群里或私聊直接发送文件，插件自动完成：解析 → 分块 → 向量化 → 入库，并回执确认。
2. 直接提问（如「总结一下这个 PDF 的主要观点」「这份代码里有没有调用外部 API」），插件检索最相关片段注入上下文。

## 支持的文件类型

**真支持（零依赖）**

- 文档：`pdf`（需 pdfminer.six，已在 manifest 声明）`docx` `odt` `epub` `eml`
- 表格：`xlsx` `ods` `csv`
- 演示：`pptx` `odp`
- 网页/笔记本：`html` `htm`（去标签，跳过 script/style）`ipynb`（取 cells，跳过 outputs）
- 压缩：`gz`（解压后按内层扩展名递归解析）
- 代码：`py` `java` `cpp` `c` `h` `hpp` `cs` `js` `ts` `css` `scss` `less`（v1.7.0）`php` `rb` `go` `rs` `swift` `kt` `scala` `sh` `bash` `ps1` `bat` `cmd`
- 标记：`md` `markdown` `xml` `json` `yaml` `yml`
- 配置：`ini` `cfg` `conf` `properties` `env` `toml`
- 其他：`sql` `txt` `log` `lock` `gitignore` `url` `webloc` `srt` `vtt` `ass` `tex` `rst` `bib`

**条件支持**

- `xls`：旧版二进制需 `pandas` + `xlrd`；扩展名写错（其实是 xlsx）时按内容嗅探正常解析。

**音频（v1.5.0，需配置 `[audio]`，见上方「音频文件」章节）**

- `mp3` `wav` `flac` `ogg` `m4a` `aac`：Omni 模型听一次 → 文本入库 → 免费追问。

**视频（v1.8.0，需配置 `[video]`，见上方「视频文件」章节）**

- `mp4` `mov` `m4v` `avi`：豆包全模态看+听一次 → 文本入库 → 免费追问。
- `mkv` `webm`：模型支持，但当前读不出时长会被 fail-closed 拒绝（P2 待办）。

**图片（v1.10.0，无需配 Key，见上方「图片」章节）**

- `png` `jpg` `jpeg` `gif` `webp` `bmp`：整份文件走宿主 `vlm` 任务 → 描述文本带【图片理解】头部入库 → 免费追问。
- **内嵌图片同样识别**：`docx` / `pptx` / `xlsx` / `odt` / `odp` / `ods` 里的图片、**扫描件 PDF 整页**、`zip` 内图片——解析时旁路收集，描述附在正文之后。
- 扩展名不可信时按内容嗅探（png/jpeg/gif/bmp/webp 魔数）；**扩展名说是图片但内容不是**（改名伪装）会明确报「可能只是改了后缀名」。

**压缩包（v1.10.0）**

- `zip`：**单层**处理成员，不递归。图片成员走视觉识别、文档成员逐个解出来复用既有解析器；
  嵌套压缩包与音视频成员**跳过并计数**（不递归是防压缩炸弹的明确取舍）。
  实际读取字节计入与 gz 同一套防炸弹预算，路径穿越（绝对路径 / `..`）一律跳过。
- `gz`：解压后按内层扩展名递归解析；**内层是图片时同样走视觉识别**（v1.10.0 修掉「请直接在聊天框发送」的自相矛盾提示）。

**可识别但不支持**（会给出明确原因，不再输出乱码）

- `doc` `ppt`：旧版二进制 Office → 提示另存为 docx/pptx。
- `rtf`：读出来是控制字乱码 → 提示另存为 docx/txt。
- `silk` `slk` `amr` `wma`（v1.5.0）：QQ 语音/旧音频格式 → 提示转 mp3/wav 后重发。
- `flv` `wmv` `rmvb` `rm` `3gp`（v1.8.0）：旧视频封装 → 提示转 mp4 后重发。
- `tif` `tiff` `emf` `wmf` `svg` `ico` `heic` `avif`（v1.10.0）：能从 docx/zip 里抽出来，但当前视觉通道只送 png/jpeg/gif/bmp/webp，其余跳过（日志与 `/file_status` 会记原因）。

**扩展名不可信时按内容判断**：插件会嗅探文件内容（PDF/OLE/RTF 魔数、ZIP 内的 `mimetype` 与 OOXML 目录结构、v1.10.0 起含 png/jpeg/gif/bmp/webp 图片魔数）。
改名的 docx（`.bin`）、转发后丢失扩展名的文件都能正确识别——只读中央目录，不解压正文。
反向同样成立（v1.10.0）：二进制改名 `.txt` 会被认出并**拒绝**，不再靠 `latin-1` 兜底静默入库乱码。

## 自检 / 测试

```bash
# 结构自检
python tools/check_plugin.py plugins/file-reader

# 冒烟测试（FakeHost 完整生命周期，12 项：组件清单 / manifest 一致性 / SSRF 守卫 / 卸载收尾 / 音频通道）
python plugins/file-reader/tests/smoke_test.py

# pytest（600 项：下载安全守卫 + 分块 / 词法 / 注入 / 格式解析 / 提速专项 / 音频 / 视频 / v1.6.0 容量与重试包 / v1.10.0 会话隔离 + 分词器 + 图片通道 + 媒体抽取 / v1.11.x 注入范围 + 概览兜底 + query 提取 + 占位名去冲突 + 压缩包与纯文本嗅探，门禁里的 pytest 步骤跑的就是它）
python -m pytest -q plugins/file-reader/tests

# 宿主级加载探针（官方 MaiBot 源码 PluginLoader，严格版本区间 + SDK 契约 + 组件数）
python plugins/file-reader/tests/host_load_probe.py <MaiBot 源码根目录>

# 功能自测（解析→分块→向量化→检索→清理 + hook 直调，全量，用伪 embedding 不依赖真模型）
python plugins/file-reader/test_file_reader.py
```

> ⚠️ **`run_gates.py` 的 pytest 步骤只收集 `tests/` 目录**。综合功能自测
> `test_file_reader.py`位于**插件根目录**，门禁**看不到它**——改完功能必须手工跑一次，
> 并确认退出码为 0。v1.1.0 就是因为只信了门禁的"全绿"，把已经变红的自测和 SSRF 问题
> 一起带进了提交（当时门禁只跑 `check_plugin`，冒烟与 pytest 都是缺席状态）。
> 现在 `tests/` 下已有冒烟与 pytest 用例，但**根目录那 86 项仍不在门禁范围内**。
> 另注意：跑自测要使用装齐依赖的解释器（`httpx` / `numpy` / `pdfminer` 等）。
> 用系统 python 直接跑会因 `ModuleNotFoundError: No module named 'httpx'` 让
> 下载安全用例「假失败」——那不是回归，是环境缺依赖。推荐用 devkit 的 venv：
> `../tools/maibot-devkit/.venv/Scripts/python.exe test_file_reader.py`。

### 提交前钩子（文件大小闸门）

`.githooks/pre-commit` 会拒绝**超过 5000 token（约 20 KB）的新增/修改文件**，提示按功能拆分；
存量超标文件登记在 `.githooks/size-baseline.txt`，只警告不拦（那份名单只准减少）。

`core.hooksPath` 属于**本地配置，不随 clone 复制**，新环境首次拉取后需执行一次：

```bash
git config core.hooksPath .githooks
```

## 故障排查

排查顺序：`/file_status`（库规模/嵌入模型/配置/检索诊断）→ 插件日志（`[自检]` / `[下载拒绝]` / `[snowluma]` / `[napcat]` / `文件处理耗时` 开头）→ 下方常见问题对照。音频问题先看 `[自检] 音频通道` 与 `音频预检通过` 日志行。

## 常见问题

- **插件未加载**：检查 `_manifest.json` 是否合法、`numpy` 是否安装、三个生命周期方法是否齐全。
- **embedding 不可用**：`/file_status` 查看；需在 MaiBot 配置里启用一个支持 embedding 的模型（`llm.embed` 能力）。
- **某类文件解析失败**：docx/xlsx/pptx/txt/代码已零依赖；PDF 需 `pdfminer.six`（**已由 manifest 声明**，插件管理器会装；若手装环境请 `pip install pdfminer.six`）；xls/ods 需 `pandas openpyxl`（建议转存 xlsx/csv），按需安装。
- **回执「适配器只提供了 file_id，经适配器解析下载地址后仍未取回文件内容」**（v1.7.0）：首选通道与可选兜底都没取到字节。看日志 `[snowluma]` 行定位：`调用失败` = 适配器 RPC 异常（检查适配器是否在线、`api.call` 能力是否被宿主授权）；`未返回下载 URL` = 适配器动作失败（file_id 过期、user_id/group_id 对不上）；`下载失败` = URL 拿到了但下载被拒/超时（对照下一条白名单问题）。仍读不到时可临时启用 `napcat.enabled` 走 HTTP 兜底。
- **发出文件后回执「适配器把文件降级成了纯文本」**：旧版文本降级形态且 `napcat.enabled` 未开——按上方「NapCat 兜底」章节配置 HTTP 与 token（v1.7.0 的结构化 file 段走首选通道，不需要它）。
- **回执「文件回溯未返回内容」**：看日志里 `[napcat]` 开头的行；常见原因是 HTTP 服务未启用、token 错、`message_id` 对不上（可在 `/file_status` 里看「最近文件消息」的 mid），此时可配 `napcat.cache_dir` 走目录兜底。
- **下载报 CERTIFICATE_VERIFY_FAILED**：运行环境存在 TLS MITM 代理（如安全软件的 proxy-root-ca.cer）时，文件下载 URL 的证书链校验会失败。**首选**把代理根证书路径填进 `reader.download_ca_bundle`（校验保持开启）；仅在内网可控环境下才考虑 `reader.insecure_download = true`（跳过校验）。
- **文件「没有下载：文件链接不在允许下载的域名白名单内」**（v1.2.0）：URL 来源的文件被安全策略拦下了，日志里会有 `[下载拒绝] URL 未通过安全校验（<原因>）`。若你的环境用的是非 QQ 的适配器/CDN，把它的域名加进 `reader.download_allowed_hosts`（逗号分隔，后缀匹配）；确需放开任意公网主机可改 `download_url_policy = public`（仍会拒绝内网地址）。**v1.8.1 起适配器返回的 URL（含 QQ 离线文件裸 IP）不再命中此拒绝**；若仍出现，检查 `snowluma.trust_adapter_urls` 是否被关。
- **想让本机适配器的 HTTP 文件服务被读**（如文件 URL 指向 `127.0.0.1`）：需**同时**满足两个条件——把该主机加进 `download_allowed_hosts`，并设 `download_allow_private_hosts = true`。注意这等于重新放开对内网的访问能力，请确认你真的需要。
- **Hook 报 `'ReaderConfig' object has no attribute 'xxx'`**：配置字段按 section 分层，`enabled` 在 `plugin` 段（`self.config.plugin.enabled`），读取参数在 `reader` 段；跨段误访问会直接 AttributeError（v1.0.0 真机踩过，v1.0.1 已修）。
- **旧版 `.doc` / `.ppt` 为什么读不了**（v1.3.0）：它们是 OLE 二进制格式，解析需要 LibreOffice/antiword 级外部依赖，不适合塞进插件子进程。现在插件会识别 OLE 魔数并**明确提示**「请另存为 docx/pptx」，而不是丢一个 `缺少 python-docx` 的莫名错误或一堆乱码。
- **`.rtf` 为什么被移出支持列表**（v1.3.0）：旧版按纯文本读，解析出来全是 `\rtf1\ansi` 控制字——既占 token 又毫无信息。现在直接提示另存为 docx/txt。
- **`.odt` / `.ods` / `.odp` 现在能读了**（v1.3.0）：旧版分别走纯文本 / pandas / pptx 解析器（后者结构完全不同，必然失败）。现在用 `zipfile` + `ElementTree` 直接解 `content.xml`，零依赖。
- **检索感觉不如以前**（v1.3.0 混合检索）：先试 `/file_bm25 off` 退回纯向量——立刻生效、不用重启、不用改配置。确认是配置问题再动 `reader.hybrid_retrieve_enabled`。想调松紧用 `retrieve_min_score`（绝对下限）/ `retrieve_min_ratio`（相对 Top1）。
- **升级后 `/file_status` 里看不到新配置项**：宿主的 `config.toml` 只在文件**不存在**时生成，之后只会补新增字段、**已存在字段的值一律保留**。所以 `file_max_rounds` 若想用新的 20，需要手动改 `config.toml` 或删掉它重新生成（删前记得抄下 `admin_ids` 之类的现值）。v1.6.0 新增的容量/预算字段同样需要手动补齐，活跃/队列槽位修改后要完整重启。
- **文件被拒「当前处理队列已满」**（v1.6.0）：默认只激活 1 个、队列最多 3 个文件；等前序完成后重发即可。不要盲目调大 `active_file_limit`，4GB 机器上会线性放大峰值。
- **文件被拒「数据预算不足」**（v1.6.0）：`/file_status` 查看数据占用估算与预算。先 `/clear_file` 释放当前会话，或按机器内存调整 `data_budget_mb`；系统**不会**为接收新文件而静默淘汰旧文件。
- **文件被拒「解压后超过上限」**（v1.6.0）：GZ/ZIP 的累计读取有硬上限。拆分或调高 `max_uncompressed_mb`。
- **超长文本只读到前一段**（v1.11.5）：非 PDF 文本超过 `parsed_text_max_chars` 时**不再整份拒绝**，而是截断到上限并在正文末尾写明「其余内容没有读到」。要读全需拆分或调高该上限；PDF 仍按 `pdf_max_pages` 截断。
- **文件聊着聊着就没了**：v1.3.0 起有效期按「最后一次被注入」滑计算，并新增绝对上限 `file_absolute_ttl`（默认 720 分钟）。若确实需要更久，调大这两项；`file_max_rounds` 也要一起看（默认 20 轮，只给实际被问到的文件计轮）。
- **音频文件收到「需要音频理解模型…未配置 API Key」**（v1.5.0）：按「音频文件」章节开通百炼并把 Key 填进 `[audio].api_key`，配置后重发即可。
- **视频文件收到「需要视频理解模型…未配置 API Key」**（v1.8.0）：按「视频文件」章节开通火山方舟并把 Key 填进 `[video].api_key`，配置后重发即可。
- **视频收到「预处理超时」**（v1.8.2）：服务端抽帧预处理超过了 `video.request_timeout`（默认 300s）。稍后重发通常即可；大文件反复出现可调大该配置。若收到「预处理失败（服务端返回 failed）」并带错误码，多为视频损坏/编码异常，转成标准 mp4 后重发。
- **QQ 直接发的「视频」没反应**（v1.9.1 前）：旧版只认「发文件」形态（file 段），QQ「发视频」（video 段 → `[视频]` 文本）被整体丢弃。升级到 v1.9.1 后自动经适配器回溯取视频；若仍失败，看日志里 `[snowluma] get_msg 回溯` 行——「调用失败」多为适配器未提供该 action（检查适配器版本），「无 message 段」多为消息已过期（重发即可）。
- **音频文件被当成视频解析（入库名变成「附件.mp4」、公告说「已看过画面+音轨」）**（v1.9.2 前）：多为 MP4 容器封装的纯音频（m4a 家族，ftyp 品牌 mp42/isom），叠加群文件占位名「附件」无扩展名，旧版只看 ftyp 品牌误判成视频。升级到 v1.9.2 后按 moov 轨道区分，只有音轨的文件正确走音频通道（入库名「附件.m4a」）。
- **发图片现在会识别，不再回「这是图片文件」**（v1.10.0）：直接发 `png/jpg/jpeg/gif/webp/bmp` 会走宿主 `vlm` 任务出描述入库（见「图片」章节）。若仍收到「这是图片文件」，说明 `image.enabled=false`，或扩展名与内容不符（改名伪装）——后者会明确报「可能只是改了后缀名」。
- **图片没被识别**（v1.10.0）：按三个分叉依次看 `/file_status` 的「图片理解」行——① `enabled` 是否为 false；② `task_name=vlm` 在宿主 `model_config.toml` 里是否真的配了 `[model_task_config.vlm]`（没配则**静默跳过**，正文照常解析）；③ `今日预算` 是否耗尽。行下方 `最近一次` 会列出被跳过的具体图片与原因（过小 / 过大 / 宽高比极端 / 格式不支持）。
- **`/file_status` 里「扫描件 PDF 整页识别: 不可用」**（v1.10.0）：需要 `pypdfium2` + `Pillow` **同时**可用。缺 Pillow 时 `pip install "Pillow>=9.1"`；**普通 PDF 的文字解析不受影响**（那走 pypdfium2 的文本层，不需要 Pillow）。另外只有**文本提取为空**的页才渲染成图——图文混排的 PDF 仍只读文字，图不会识别（一页一张图 = 一次 VLM 调用，50 页就是 50 次，成本失控，明确放弃该场景）。v1.10.0 起 Pillow 已是 manifest 必需依赖，故这条正常只会出现在手工部署装漏的场景。
- **图片「压缩后仍超限」被跳过**（v1.10.0）：说明走完了整条阶梯（长边 2048 → 逐档降质缩边到地板 q70）还是大于 `max_image_mb`。三条路：① 调高 `image.max_image_mb`（默认 2.0）；② 调低 `image.compress_quality_floor`（默认 70）或调高 `image.compress_max_retries`（默认 2）让阶梯多走几档；③ 降 `image.compress_max_edge`（默认 2048）——噪点多的图（截图上的水花、夜景照片）压缩率天生差，不缩尺寸压不下来。跳过原因行会写成「已压缩至 X，质量已降至地板」并带上实际度数，可直接据此判断该调哪个。
- **图片被拒「压缩入口上限」**（v1.10.0）：字节超过 `image.compress_max_input_mb`（默认 20MB）**在解码前**就被拦了，这是防解压炸弹的闸门，不是压缩失败。真有这么大的图（如 50MB 的 TIFF 转 PNG）先自己缩一版再发；确实要放行就调高该值，但注意**必须同时 ≥ `max_image_mb`**，否则压缩完也过不了闸门。
- **压缩后图片被端点拒绝 / 报 `unsupported image format`**（v1.10.0）：默认输出 WebP。官方 OpenAI 端点在宿主白名单里（`SUPPORTED_OPENAI_IMAGE_FORMATS = {"jpeg","png","webp"}`），正常可用；但**自建/中转端点不一定认 WebP**。按端点能力改 `image.compress_format = jpeg`（此时含 alpha 的图会白底合成，透明背景变白），或直接 `image.compress_enabled = false` 退回原图直送。改完重发即可，不用重启（配置热读）。
- **`/file_status` 显示「Pillow 不可用，原图直送」**（v1.10.0）：`fr_image_compress` 的惰性导入失败——Pillow 没装上（手动部署常见）或装在了别的解释器里。`pip install "Pillow>=9.1"` 后重启插件。此时插件其余功能全部正常，只是超大图救不回来、所有图都按原始尺寸送模型（传输字节会明显变大）。
- **切了 `reader.tokenizer=jieba` 但分词器仍显示 bigram**（v1.10.0）：`/file_status` 会直接给原因（`未生效：<原因>，当前用二元组兜底`）。多为 jieba 没装上，`pip install "jieba>=0.42,<0.43"` 后重启；manifest 已声明该依赖，插件管理器通常会代装。
- **`zip` 里的文件没全读出来**（v1.10.0）：**只做单层**，嵌套 zip 与音视频成员会被跳过并记「跳过」数量——这是防压缩炸弹的明确取舍，不是 bug。图片成员走视觉识别、文档成员逐个解出来解析。
- **`shot.png.gz` 收到「图片请直接在聊天框发送」**（v1.10.0 前）：gz 解压后直接走同步解析入口，那里对图片一律拒绝，提示自相矛盾。v1.10.0 起内层图片改交媒体旁路走视觉识别；`image.enabled=false` 时保持旧行为明确拒绝（不静默返回空串）。
- **`search_file` 说「其他会话存有的文件出于会话隔离不会返回」**（v1.10.0）：这是**修复后的正确行为**。旧版在传入的 `session_id` 查不到文件时会回退到「最近入库会话」，把别的会话内容当成本次文件塞给模型（真机 11-26 21:39 日志）。现在按「归属是否已知」二分：`session_id` 有值即归属已知，该会话没文件就是没文件，绝不跨会话取内容。若模型确实需要某文件，在那个会话里重新发一次。
- **发图片收到「这是图片文件」**（v1.10.0 前）：当时按「独立图片不做识别」裁决只给准确原因；现在已做掉图片通道，这条文案只残留两种场景——**`gz` 内层图片且 `image.enabled=false`**（此时保持旧行为明确拒绝，不静默返回空串），以及**改名伪装**（扩展名是图片但内容不是，报「可能只是改了后缀名」）。开关关闭时的直送图片给的是另一句：「图片文件《X》的理解功能已关闭（image.enabled=false），如需读取请联系管理员开启」。
- **改名的二进制（如 .exe → .txt）现在会被拒**（v1.10.0）：旧版兜底链末尾的 `latin-1` 能解码任意字节，导致二进制被静默入库成乱码、污染检索。现在含 NUL 字节的伪文本会被明确拒绝；正常的 UTF-16/32 文本不受影响。
- **同一个文件被处理/下载两遍**（v1.10.0 前）：群文件上传会产出「真实 file 段（占位名『附件』+ file_id=A）」与「`[文件] xxx，大小: N` 通知（真名，无 file_id）」两条独立消息，两者的 file_id 与 name 都不同、只有字节数一致，旧版按 id/名字去重双双漏掉。v1.10.0 起在**下载前**按「同会话 + 精确字节数 + 3 秒窗口」合并，并把后到的真名回填给先到的占位名。
- **mkv/webm 视频收到「无法读取时长」**（v1.8.0）：当前版本不解析 EBML 时长元数据，fail-closed 拒绝；转成 mp4 后重发即可（P2 待办）。
- **音频被拒「时长/大小超过上限」**（v1.5.0）：这是刻意的 fail-closed 设计（不截断偷发）。剪辑或压码率后重发；确认模型支持更长音频时可调 `max_duration_seconds`（base64 10MB 硬上限不可放宽）。
- **音频被拒「无法读取时长」**（v1.5.0）：元数据损坏或假扩展名。转成标准 mp3/wav 后重发；确认 `mutagen` 已安装（manifest 已声明）。
- **音频理解报 HTTP 401/403**：Key 无效或额度用尽，去百炼控制台核对；报 HTTP 4xx 带 `model not exist` 时核对 `audio.model` 名称与 `base_url` 是否匹配。

> **版本细节见 [CHANGELOG.md](CHANGELOG.md)** —— 本文件只写「怎么装、怎么配、怎么排障」。

## 与 AstrBot 原版的差异

| 能力 | AstrBot 原版 | 本 MaiBot 版 |
|---|---|---|
| 向量库 | FaissVecDB | numpy 余弦相似度（自实现） |
| 重排序 | RerankProvider | 无（宿主只提供 `llm.embed`，无 rerank 能力）；改用 **BM25 词法 + RRF 融合** 补字面召回 |
| 嵌入 | embedding_provider | `llm.embed` 能力 |
| 注入 | on_llm_request | `before_model_request` hook（items） |
| 文件获取 | `item.get_file()` | 入站消息 file/attachment 段；v1.7.0 首选适配器 public API 换 URL 下载，失败回退 NapCat HTTP `get_msg`/`get_file` 回溯 |
| 媒体理解 | 各 provider 自行接入 | 音频 Omni 直连（v1.5.0）、视频豆包全模态（v1.8.0）、**图片走宿主 `vlm` 任务**（v1.10.0，无需额外密钥） |
