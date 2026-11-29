# AGENTS.md — file-reader（MaiBot 插件）

把 QQ 收到的文件读成文本、分块入向量库，供 Planner 用 `search_file` 检索；本身不做内容生成。
插件 id `org.mai-mai.file-reader`。宿主 MaiBot 1.4.x，插件 SDK 2.23.x。

## 目录与职责

| 路径 | 职责 |
|---|---|
| `plugin.py` | 入口：hook、`search_file` 工具、下载与队列、注入、命令。5642 行，改动最集中 |
| `file_parser.py` | 各格式 → 纯文本；魔数/文本嗅探；解析提示走 ContextVar 旁路 |
| `vector_store.py` | 会话级向量库（**纯内存**）+ 数据预算；入库是「同名替换」 |
| `lexical_index.py` | BM25 索引与 RRF 融合 |
| `chunker.py` | 递归切分 + 短碎片合并 |
| `fr_audio.py` `fr_video.py` `fr_image.py` `fr_image_compress.py` | 音视频、内嵌图片通道与送模型前压缩 |
| `tests/` | pytest 用例（`fakehost.py` 造宿主）；`test_file_reader.py` 在根目录，是直跑脚本 |

## 跑测试

需要装齐依赖的解释器（httpx / numpy / pdfminer / pypdfium2 / Pillow；jieba 可选）：

```bash
PY=<maibot-devkit>/.venv/Scripts/python.exe   # devkit 与本仓库同级时即 ../tools/maibot-devkit
$PY -m pytest tests/ -q          # 600 项，约 50s
$PY test_file_reader.py          # 86 项直跑，必须单独跑（门禁看不到它）
$PY tests/smoke_test.py          # FakeHost 完整生命周期
```

`run_gates.py` 的 pytest 步骤**只收集 `tests/`**，根目录自测永远不在门禁里——改完功能手工跑一次。

## 本仓库特有的坑

1. **`config_version` 必须等于 `_manifest.json` 的 `version`**，PATCH 也要同步。
   `tests/test_video_message.py::test_config_defaults_v191` 守着这条，写死字面量的测试反而要避免。
2. **`file_parser` 的分派表签名是 `Callable[[str], str]`，不能加参数**。预算/上限一律走模块级
   `set_parse_limits()` / `set_pdf_max_pages()` / `set_pdf_scan_image_limit()`，解析提示走 `_note()`。
3. **会话库是内存态**：`SessionStore._sessions` 不落盘，进程重启即全部消失；
   另有 `retention_minutes`（默认 60）按时间清理。真机「文件没了」先分辨是重启还是过期。
4. **入库按文件名替换**：两个不同文件都叫「附件」会互相顶掉（真机 16 万字手册被 3 块覆盖）。
   `_dedupe_placeholder_name()` 给撞名的占位名加内容指纹，改这块注意别把真名也改了。
5. **插件工具默认 deferred**：描述每轮都在 Planner 的 `<system-reminder>` 里，Planner 自己
   `tool_search` 后可直接调用。不要试图加 `visibility` / `core_tool`（SDK 2.23 没有这些参数）。
6. **「正在解析」公告只进 Planner，且发出去就收不回**：请求在飞行中时文件可能已入库，
   于是会出现「说还在解析、其实已读完」的 20~30 秒错位。这不是 bug，别改成插件直发消息。
7. **超长文本是截断不是拒绝**（v1.11.5）：正文末尾有 `[内容已截断]` 标记，解析提示同时记一条。
   默认上限 `DEFAULT_MAX_TEXT_CHARS = 2_000_000`，改动只改 `file_parser` 里的常量。
8. **占位名判定有两套，别合并**：`_PLACEHOLDER_FILE_NAMES` 判文件名（存储键），
   `_RE_FILE_PLACEHOLDER_ONLY` 判消息文本（检索 query），管的不是一件事。
9. **失败通知是一次性的**：`_take_notice` 取出即标 delivered，注入失败不重投。

## 交付清单

1. 改行为 → bump `_manifest.json` 的 `version` + `config_version`（两者相等）
2. CHANGELOG 顶部速查表加一行 + 详细条目（v1.10.0 之前的详细条目在 `docs/CHANGELOG-archive.md`）
3. `pytest tests/` 与 `test_file_reader.py` 全绿；新逻辑配至少一处变异验证
4. 提交被 `.githooks/pre-commit` 拒 → 按报错把文件拆到 5000 token 以下，别往
   `.githooks/size-baseline.txt` 里加行（那份名单只准减少）
5. 写新函数/新规则前，先搜仓库里有没有现成实现（同一个默认值曾经写在三个地方）

## 文档路标

- `README.md`：安装、配置表、各通道的限制与成本（面向使用者）
- `CHANGELOG.md`：v1.10.0 起的版本细节；`docs/CHANGELOG-archive.md`：更早的
- `docs/perf-plan.md`：v1.3.9~v1.4.0 提速改造的决策记录与真机证据
