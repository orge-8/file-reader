"""MaiBot 文件读取插件（File Reader）—— 入口文件

参考 astrbot_plugin_file_reader_pro 移植，架构对齐：
  文件 → 解析(file_parser) → 递归分块(chunker) → 向量化(llm.embed) → 会话级向量库(vector_store)
  提问时 → 语义检索 Top-K → 注入 LLM 上下文(before_model_request hook)

与 AstrBot 版的差异（MaiBot 无内置 FaissVecDB / RerankProvider）：
  - 向量库用 numpy 余弦相似度自实现（vector_store.py）
  - 注入走 `maisaka.replyer.before_model_request`，传 items 而非 messages
  - 文件内容从入站消息的 file/attachment 段提取（chat.receive.after_process）

铁律遵循：入口文件不写 `from __future__ import annotations`（见 skill runtime-gotchas 5.1）。
"""
import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any, Callable, ClassVar, Iterable, Literal, Optional
from urllib.parse import urljoin, urlsplit, urlunsplit

# 补 sys.path，让同目录辅助模块可导入（runtime-gotchas 5.2）
_PLUGIN_DIR = str(Path(__file__).resolve().parent)
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

from maibot_sdk import (  # noqa: E402
    Command,
    EventHandler,
    Field,
    HookHandler,
    MaiBotPlugin,
    PluginConfigBase,
    Tool,
)
from maibot_sdk.types import (  # noqa: E402
    ErrorPolicy,
    EventType,
    HookMode,
    HookOrder,
    ToolParameterInfo,
    ToolParamType,
)

from chunker import RecursiveCharacterChunker  # noqa: E402
import fr_audio  # noqa: E402  （v1.5.0 音频理解；模块引用而非 from-import，便于测试替换）
import fr_video  # noqa: E402  （v1.8.0 视频理解；同上）
import fr_image  # noqa: E402  （v1.10.0 内嵌图片视觉通道；同上）
import fr_image_compress  # noqa: E402  （v1.10.0 送模型前压缩；同上）
import fr_persist  # noqa: E402  （v1.13.0 会话库持久化编解码；同上）
import fr_consts  # noqa: E402  （v2.0.0 配置简化：33 个调优/废弃项收敛为固定常量）
from file_parser import (  # noqa: E402
    DEFAULT_MAX_TEXT_CHARS,
    DEFAULT_MAX_UNCOMPRESSED_MB,
    DEFAULT_PDF_MAX_PAGES,
    MediaCollector,
    collect_media,
    collect_parse_notes,
    describe_supported_types,
    get_extension,
    pdf_engine_available,
    pdf_page_render_available,
    read_any_file_to_text,
    set_parse_limits,
    set_pdf_max_pages,
    set_pdf_scan_image_limit,
)
from lexical_index import apply_relevance_gate, rrf_fuse  # noqa: E402
import lexical_index  # noqa: E402  # v1.10.0：分词模式与 jieba 预热需要模块级访问
from vector_store import (  # noqa: E402
    EmbeddingFailed,
    EntrySuperseded,
    MemoryBudgetExceeded,
    SessionStore,
    entry_heap_bytes,
)

# v1.1.0：降级文本解析正则提到模块级预编译（每次 hook 现编译是无谓开销）
_RE_HINT_URL = re.compile(r"链接[:：]\s*(https?://\S+)")
# v1.3.1：不再用 `\s*[，,]?\s*$` 收尾。Host 1.3.16 起 `[文件]` 纯文本尾部会追加
# `类型: mime` / `file_ref: xxx`，旧式 `$` 锚定会让 `.+?` 一路吃到行尾，把
# `附件，大小: 15397，file_ref: 5a1b…` 整串当成文件名（真机实测：扩展名丢失 ⇒
# 解析器按扩展名分派直接拒收）。改为「名字不含逗号 + 可选大小组 + 其余尾巴一律忽略」。
# 代价：文件名自身含中文/英文逗号时会被截断（历史版本同样处理不了，非回归）。
# v1.9.1：标记扩为 `[文件]|[视频]`。真机 11-19 21:14：QQ「视频」消息是 video 段，
# 适配器降级成 `[视频] 文件: xxx.mp4，大小: 3977255`（官方文档 04 §6：video/file →
# 纯文本），旧正则只认 `[文件]` ⇒ 整条消息被丢弃，Planner 空转后误称「看不了视频」。
# 视频形态名字前可能带 `文件:` 前缀（真机实测），用可选组剥掉；`[文件]` 行为不变。
_RE_HINT_NAME = re.compile(
    r"\[(?:文件|视频)\]\s*(?:文件\s*[:：]\s*)?"
    r"(?P<name>[^，,]+?)(?:\s*[，,]\s*大小[:：]\s*(?P<size>\d+))?(?:\s*[，,].*)?$"
)


class _DownloadTooLargeError(Exception):
    """下载前/下载中即判定超限（v1.1.0）：不再把超限文件全量拉进内存。"""

    def __init__(self, size_bytes: float) -> None:
        super().__init__(f"download exceeds limit: {size_bytes:.0f} bytes")
        self.size_mb = size_bytes / 1024 / 1024


#: v1.10.0：图片通道自检用的 1×1 PNG（67 字节，硬编码避免运行时造数据）。
_SELF_CHECK_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="
)


# ─── URL 下载校验（v1.2.0 SSRF 防护） ────────────────────────────
# 威胁模型：待下载的 URL 来自**消息正文**——适配器把 file 段降级成
# `[文件] x.docx，大小: 9547，链接: <URL>` 纯文本，`_parse_file_hints` 再把 URL 抠出来。
# 也就是说 URL 完全由发消息的人控制：任何群成员发一句带内网地址的"文件消息"，
# 旧版就会直接 GET 它并把响应体解析进 LLM 上下文。
#
# 关键设计点：**必须校验"解析后的 IP"，不能只校验域名**。
#   只挡域名会被这些写法绕过（都能表达 127.0.0.1）：
#     http://2130706433/         十进制 IP
#     http://0x7f000001/         十六进制 IP
#     http://127.1/              短写
#     http://127.0.0.1.nip.io/   通配 DNS 解析到回环
#     http://attacker.com/       自己的 A 记录指向 10.0.0.1
#   所以流程是「域名白名单 → 解析 → 逐个 IP 判公网」，两层都过才放行。
DOWNLOAD_POLICY_WHITELIST = "whitelist"
DOWNLOAD_POLICY_PUBLIC = "public"
DOWNLOAD_POLICY_OFF = "off"
DOWNLOAD_POLICIES: tuple[str, ...] = (
    DOWNLOAD_POLICY_WHITELIST,
    DOWNLOAD_POLICY_PUBLIC,
    DOWNLOAD_POLICY_OFF,
)

# 默认白名单：QQ 侧提供文件下载的域名（子域一并放行）。
# ftn.qq.com 覆盖 tjc-download / gzc-download / hzfile 等实际出现过的 CDN 主机。
DEFAULT_DOWNLOAD_HOSTS = "ftn.qq.com,qfile.qq.com,nt.qq.com.cn,qq.com,weixin.qq.com"


class _UrlRejectedError(Exception):
    """URL 未通过下载前校验。reason 是稳定标识，便于日志检索与测试断言。"""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


class _SourceUnavailableError(Exception):
    """无法从消息/适配器取得文件内容（v1.6.0 统一获取层）。"""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


def normalize_download_policy(raw: Any) -> str:
    """归一化策略名；无法识别时**退回最严格的 whitelist**（配置写错不应导致校验被绕过）。"""
    value = str(raw or "").strip().lower()
    return value if value in DOWNLOAD_POLICIES else DOWNLOAD_POLICY_WHITELIST


def parse_allowed_hosts(raw: Any) -> list[str]:
    """白名单解析：既接受逗号/分号/空白分隔的字符串（TOML 友好），也接受列表形态。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        items: list[str] = re.split(r"[,;\s]+", raw)
    elif isinstance(raw, (list, tuple, set)):
        items = [str(x) for x in raw]
    else:
        items = [str(raw)]
    out: list[str] = []
    for item in items:
        item = item.strip()
        if item and item not in out:
            out.append(item)
    return out


def host_in_allowlist(host: str, allowed: Iterable[str]) -> bool:
    """后缀白名单匹配（含子域），且**边界安全**。

    边界安全指：`eviltfn.qq.com` 不能因为以 `ftn.qq.com` 结尾就放行——
    必须匹配 `host == suffix` 或 `host` 以 `.suffix` 结尾。
    顺手容忍用户把条目填成 `https://ftn.qq.com:443/` 这类形态。
    """
    target = str(host or "").strip().lower().rstrip(".")
    if not target:
        return False
    for entry in allowed:
        suffix = str(entry or "").strip().lower()
        suffix = suffix.split("://")[-1].split("/")[0]  # 容忍整条 URL
        suffix = suffix.split("@")[-1]  # 容忍内嵌凭据
        suffix = suffix.split(":")[0]  # 容忍带端口
        suffix = suffix.lstrip(".").rstrip(".")
        if not suffix:
            continue
        if target == suffix or target.endswith("." + suffix):
            return True
    return False


def resolve_host_ips(host: str, port: int) -> list[str]:
    """主机名 → 去重后的 IP 列表（含 IPv4/IPv6）。解析失败抛 OSError。"""
    ips: list[str] = []
    for info in socket.getaddrinfo(host, port or None, proto=socket.IPPROTO_TCP):
        addr = info[4][0]
        if addr and addr not in ips:
            ips.append(addr)
    return ips


def is_public_ip(ip_text: str) -> bool:
    """是否公网单播地址。回环/私网/链路本地/组播/保留/未指定一律 False。

    注意：**不能只信 `is_global`**。CPython 的 IPv4 `is_global` 只排除
    `_private_networks` 里那一段（0/8、10/8、127/8、169.254/16、172.16/12、
    192.0.0/29、192.0.2/24、192.168/16、198.18/15、198.51.100/24、
    203.0.113/24、240/4、255.255.255.255/32），**组播 224.0.0.0/4 不在其中**——
    实测 `is_global('224.0.0.1')` 返回 True。所以这里把 is_multicast /
    is_reserved / is_link_local / is_loopback / is_private / is_unspecified
    一并显式排掉，再叠加 is_global（本用例由测试抓出）。

    `169.254.169.254`（云元数据）落在 IPv4 链路本地段；`::1` 是 IPv6 回环；
    IPv4-mapped IPv6（`::ffff:127.0.0.1`）要拆成 IPv4 再判，否则会被当成公网。
    """
    try:
        ip = ipaddress.ip_address(str(ip_text).strip())
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_multicast
        or ip.is_reserved
        or ip.is_link_local
        or ip.is_loopback
        or ip.is_private
        or ip.is_unspecified
    ):
        return False
    return bool(ip.is_global)


def validate_download_target(
    url: str,
    *,
    policy: str = DOWNLOAD_POLICY_WHITELIST,
    allowed_hosts: Iterable[str] = (),
    allow_private_hosts: bool = False,
    resolver: Optional[Callable[[str, int], list[str]]] = None,
    collect_ips: Optional[list[str]] = None,
) -> tuple[str, str]:
    """下载前校验目标 URL，返回 (原始 URL, 主机名)；不合规抛 _UrlRejectedError。

    校验顺序（任一不过即拒绝）：
      1. scheme 只能是 http/https（挡 `file://`、`gopher://`、`ftp://`）
      2. 禁止 URL 内嵌凭据（`http://user:pass@host/`）——容易被用来混淆主机
      3. policy=whitelist：主机必须命中白名单（白名单为空则拒绝一切）
      4. 解析主机 → **每个** IP 都必须是公网地址

    resolver 可注入（默认 system DNS），便于脱机单测模拟"域名合法但解析到内网"。

    collect_ips（v1.2.1）：传入 list 时，校验通过后把本次依据的解析结果填进去，
    供调用方把实际连接**钉定**在这些 IP 上——否则 httpx 连接时会再解析一次 DNS，
    两次解析之间存在 DNS 重绑定窗口（校验看到公网 IP、连接时被换到内网 IP）。
    """
    raw = str(url or "").strip()
    if not raw:
        raise _UrlRejectedError("empty_url")
    try:
        parts = urlsplit(raw)
    except ValueError as e:
        raise _UrlRejectedError("bad_url", str(e)) from e

    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise _UrlRejectedError("bad_scheme", scheme or "(none)")
    if parts.username or parts.password:
        raise _UrlRejectedError("userinfo_not_allowed")

    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise _UrlRejectedError("no_host")
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as e:
        raise _UrlRejectedError("bad_port", str(e)) from e

    policy_norm = normalize_download_policy(policy)
    if policy_norm == DOWNLOAD_POLICY_OFF:
        # 显式关闭校验（排障用）。仍保留 scheme/凭据的前三条检查——这两项永不放开。
        return (raw, host)

    allowed = parse_allowed_hosts(allowed_hosts)
    if policy_norm == DOWNLOAD_POLICY_WHITELIST:
        if not allowed:
            raise _UrlRejectedError("allowlist_empty", "download_allowed_hosts 为空，默认拒绝")
        if not host_in_allowlist(host, allowed):
            raise _UrlRejectedError("host_not_allowed", host)

    resolve = resolver or resolve_host_ips
    try:
        ips = resolve(host, port)
    except OSError as e:
        raise _UrlRejectedError("dns_failed", f"{host}: {e}") from e
    if not ips:
        raise _UrlRejectedError("dns_empty", host)

    if not allow_private_hosts:
        blocked = [ip for ip in ips if not is_public_ip(ip)]
        if blocked:
            raise _UrlRejectedError("non_public_address", f"{host} → {','.join(blocked)}")

    if collect_ips is not None:
        collect_ips.extend(ips)

    return (raw, host)


def redact_url(url: str) -> str:
    """日志脱敏：QQ 文件链接的 query 里带 `fname`/signature 等凭据，只留 scheme+host+path。"""
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return "(unparsable url)"
    tail = "?<已隐去>" if parts.query else ""
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")) + tail


def build_pinned_request(url: str, host: str, ip: Optional[str]) -> tuple[str, dict[str, Any]]:
    """把请求钉到已校验的 IP 上（v1.2.1 防 DNS 重绑定）。

    validate_download_target 校验通过的 IP 经 collect_ips 带出后，用本函数生成
    实际请求参数：URL 主机替换为 IP 字面量，连接不再触发第二次 DNS 解析；
    同时：
      - Host 头固定为原主机名（带非默认端口），虚拟主机路由不丢；
      - https 附加 `sni_hostname` 扩展（httpcore 连 IP、按原主机名做 TLS），
        证书校验仍针对原主机名，**不降级**；
      - ip 为 None（policy=off 未解析，无从钉定）时原样返回，维持旧行为。

    返回 (实际请求 URL, 传给 client.stream 的额外 kwargs)。
    """
    if not ip:
        return url, {}
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return url, {}
    scheme = (parts.scheme or "").lower()
    netloc = f"[{ip}]" if ":" in ip else ip
    if port:
        netloc = f"{netloc}:{port}"
    pinned = urlunsplit((scheme, netloc, parts.path, parts.query, ""))
    req_extra: dict[str, Any] = {"headers": {"host": f"{host}:{port}" if port else host}}
    if scheme == "https":
        req_extra["extensions"] = {"sni_hostname": host}
    return pinned, req_extra


# ─── 配置模型 ────────────────────────────────────────────────────
class PluginSectionConfig(PluginConfigBase):
    """插件基础配置。"""

    __ui_label__ = "插件"
    __ui_icon__ = "file"
    __ui_order__ = 0

    enabled: bool = Field(default=True, description="是否启用插件")
    config_version: str = Field(default="2.0.1", description="配置版本（v2.0.1：无新增配置键，仅版本标记与 manifest 同步——安全审计整改：search_file 移除 session_id 参数并在宿主注入会话时强制以 runtime_sid 为准、/file_status 与 /file_bm25 加 permission=operator、ZIP 成员改流式分块读取（正文预算与媒体预算均按实际字节实时拦截，媒体不限时保留 500MB 硬顶）。v2.0.0：配置简化——删掉 26 个纯调优/废弃键（值固定到 fr_consts.py 常量），39 个冷门键改为隐藏保留（config.toml 手写仍可覆盖），可见 42 项全部配中文显示名；旧 config.toml 里残留的已删键会被忽略并在启动/热重载日志打一行中文警告。v1.13.0：新增 [reader].persist_disk_budget_mb（默认 256MB，0=不限）与会话库持久化——重启后文件仍可读（落盘 chunks+向量+元数据，启动时按保留期过滤与内存预算从最近使用开始装入，磁盘超限按 LRU 淘汰会话；向量维度与当前模型不一致时丢旧向量并后台重算）；存量 config.toml 不含新键需 WebUI 保存一次或删掉重新生成。v1.12.1：保留期默认值放宽——file_retention_time 60→1440（24 小时）、file_max_rounds 20→500、file_absolute_ttl 720→0（不限绝对寿命），data_budget_mb 保持 192；存量 config.toml 里的旧值不会自动跟随。v1.12.0：新增 [reader].embed_mode（auto/off，默认 auto），控制是否依赖向量模型；存量 config.toml 不含新键，旧实例按 auto 行为不变，需要纯词法模式时在 WebUI 保存一次或删除后重新生成。tests/test_video_message.py::test_config_defaults_v191 强制与 manifest 同步。v1.11.5：无新增配置键，仅版本标记与 manifest 同步。补无扩展名纯文本嗅探（UTF-8/GBK）、超 parsed_text_max_chars 改为截断并明说。v1.11.4：补 RAR/7z/bzip2/xz 魔数辨识给准确原因、失败通知补事实澄清并留投递日志。v1.11.3：修复占位名「附件」互相覆盖丢内容、扫描件 PDF 渲染前按图片上限截断并如实报告页数。v1.11.2：修复检索 query 被宿主 `<message …>` 头污染、文件占位文本轮次改注入文件概览。v1.11.1：修复概要 max_tokens 被思考吃光、唤醒轮改注入文件概览。v1.11.0：新增 [reader].announce_in_group 与 [reader].notify_when_ready。v1.10.0：新增 [image] 整节与 [reader].tokenizer。v1.9.1 补 [snowluma].msg_backtrack_api。不升版这些键不会出现在已部署实例的 config.toml 里）")


class ReaderConfig(PluginConfigBase):
    """文件读取与检索配置。"""

    __ui_label__ = "文件读取"
    __ui_icon__ = "folder"
    __ui_order__ = 1

    max_file_size: int = Field(default=20, description="单文件大小上限（MB）。v1.6.0 默认 30→20，面向 4GB 真机；处理时原始文件直接落临时文件，内存不再按文件大小 2~3 倍常驻。已部署实例的旧值不会自动跟随")
    active_file_limit: int = Field(default=1, description="同时激活的文件处理数（v1.6.0）。其余任务排队；4GB 内存环境建议保持 1，调高会线性放大解析/向量化峰值")
    pending_file_limit: int = Field(default=3, description="文件处理队列总上限（含活跃任务，v1.6.0）。队列满时拒绝新文件并保留已有文件，避免无界排队")
    data_budget_mb: int = Field(default=192, description="插件全部会话的近似数据预算（MB，v1.6.0）：chunks + 向量 + 矩阵 + BM25；超限拒绝新文件。该值不包含 Python/MaiBot 基础运行内存")
    retry_disk_budget_mb: int = Field(default=128, description="embedding 失败重试包与临时文件总磁盘上限（MB，v1.6.0）；超限拒绝新重试并提示重发")
    persist_disk_budget_mb: int = Field(
        default=256,
        description=(
            "会话文件库持久化落盘总上限（MB，v1.13.0）：重启后文件仍可读靠这些落盘文件（chunks+向量+元数据）。"
            "超限时按最久未使用（LRU）淘汰整个会话的落盘数据（同时移出内存，保留期逻辑照常）；0 = 不限制"
        ),
    )
    max_uncompressed_mb: int = Field(default=DEFAULT_MAX_UNCOMPRESSED_MB, description="GZ 解压后/ZIP 实际读取成员累计上限（MB，v1.6.0）。压缩炸弹或异常包超过即明确拒绝，不静默截断")
    parsed_text_max_chars: int = Field(default=DEFAULT_MAX_TEXT_CHARS, description="非 PDF 文档解析文本上限（字符数，v1.6.0）：v1.11.5 起超限改为截断并在正文末尾标注「其余内容没有读到」，不再整份拒绝。PDF 仍按 pdf_max_pages 截断并提示；0 = 不限制")
    chunk_size: int = Field(default=1024, description="分块大小（字符数）。v1.4.0 从 512 提到 1024：块数腰斩 ⇒ embedding 批次数腰斩（真机 1456 块 23 批 → 约 730 块 12 批），检索粒度变粗由 BM25 词法检索兜底")
    chunk_overlap: int = Field(default=128, description="分块重叠（字符数）。v1.4.0 从 100 调到 128（随 chunk_size 同比放大，保持约 12% 重叠）")
    pdf_max_pages: int = Field(default=DEFAULT_PDF_MAX_PAGES, description="PDF 最多解析页数（v1.4.0）：超过即截断并在日志/回执中提示；0 = 不限制。防超大 PDF 长时间占用解析线程")
    retrieve_top_k: int = Field(default=6, description="检索返回的相关块数量")
    file_retention_time: int = Field(default=1440, description="文件有效时间（分钟，自**最后一次被注入**起算，v1.3.0 起为滑动续期；v1.12.1 默认 60→1440＝24 小时）")
    file_max_rounds: int = Field(default=500, description="文件最大参与轮数（v1.3.0：5→20；v1.12.1 默认 20→500；只给实际被注入的文件计轮）")
    file_absolute_ttl: int = Field(default=0, description="文件绝对存活上限（分钟，自入库起算）：超过即清理，防文件永久驻留；v1.12.1 默认 720→0＝不限制（只靠空闲续期与轮数回收，内存预算兜底）；0 = 不限制")
    enable_group: bool = Field(default=True, description="是否处理群聊文件")
    announce_in_group: bool = Field(
        default=False,
        description=(
            "群聊是否向 Planner 公告「本会话已读入文件」（v1.11.0，默认关闭）："
            "群里的文件不一定是发给 bot 的，公告等于暗示「这是给你的」，"
            "Planner 会主动拿别人的文件接话。关闭后群里仍会公告「正在解析」状态，"
            "避免模型误判「文件读不到」。需要旧行为时置 true"
        ),
    )
    notify_when_ready: bool = Field(
        default=True,
        description=(
            "私聊文件解析入库完成后唤醒 Planner，由它决定是否告知用户「可以问了」（v1.11.0，默认开启）："
            "解决「收到文件只让对方等、解析完没有下文」。仅私聊、且解析耗时 ≥10 秒才触发，群聊不触发。"
            "插件不会直发消息，是否开口由模型决定。关闭后行为回到 v1.10.0"
        ),
    )
    download_url_policy: str = Field(
        default=DOWNLOAD_POLICY_WHITELIST,
        description=(
            "URL 下载校验策略（v1.2.0 防 SSRF）：whitelist = 只允许 download_allowed_hosts 内的域名（默认）；"
            "public = 允许任意主机但仍必须是公网 IP；off = 不校验（仅排障用，危险）。"
            "无论哪种策略都始终拒绝回环/私网/链路本地地址，并逐跳校验重定向。"
            "写错的值会退回最严格的 whitelist"
        ),
    )
    download_allowed_hosts: str = Field(
        default=DEFAULT_DOWNLOAD_HOSTS,
        description=(
            "URL 下载域名白名单，逗号分隔，后缀匹配（含子域）。"
            f"默认：{DEFAULT_DOWNLOAD_HOSTS}。留空 = whitelist 策略下拒绝一切 URL 下载"
        ),
    )
    download_max_redirects: int = Field(
        default=3,
        description="URL 下载允许的最大重定向跳数：每一跳重新做域名+地址校验（防白名单域名 302 到内网）；0 = 不跟随重定向",
    )
    download_allow_private_hosts: bool = Field(
        default=False,
        description=(
            "允许下载目标解析到内网/回环地址（v1.2.0）。"
            "仅当你的适配器用本机 HTTP 服务提供文件时才需要开启，且必须把该主机加进白名单；"
            "开启等于重新放开对内网的访问能力，默认保持关闭"
        ),
    )
    download_ca_bundle: str = Field(
        default="",
        description=(
            "自定义 CA 证书路径（PEM）：运行机器有 TLS MITM 代理时，指向代理根证书即可**保持证书校验开启**"
            "（v2.0.0 起 TLS 证书校验恒开启，不再提供跳过校验的开关）"
        ),
    )
    inject_memo_enabled: bool = Field(default=True, description="注入去重缓存（v1.0.18）：同一会话同一问题在 TTL 内直接复用上次注入文本（零 embedding、零检索），覆盖 hook 每次尝试重跑与 Planner/回复双触发；文件入库、清文件、会话清理时自动失效")
    silent_success: bool = Field(default=True, description="文件入库成功后保持静默（不发回执，日志仍记录）；关闭后每次入库都回复「已解析 N 块」")
    silent_errors: bool = Field(default=True, description="文件处理失败（不支持的类型/下载失败/超限/嵌入耗尽等）时保持静默（不发回执，日志仍记录，可用 /file_status 排查）；关闭后失败会回复 ⚠️ 提示")
    embed_mode: str = Field(
        default="auto",
        description=(
            "向量模型依赖模式（v1.12.0）：auto = 正常调用 llm.embed，入库失败时自动降级为纯词法入库"
            "（文件立即可用，后台保留重试包补向量，成功后自动升级回向量+词法）；"
            "off = 永不调用 llm.embed，文件直接按纯词法模式（BM25 关键词检索）入库与检索，"
            "不写重试包、不白跑重试——宿主没有可用 embedding 模型、或想省掉向量调用开销时使用。"
            "写错的值按 auto 处理；存量 config.toml 不含本键，旧实例需 WebUI 保存一次或删除后重新生成"
        ),
    )
    embed_retry_interval: float = Field(default=2.0, description="嵌入失败后台重试间隔（分钟）；入库时 embedding 超时会先在后台队列排队，定时重试")
    embed_max_retries: int = Field(default=30, description="后台重试最大次数（超过后放弃并提示重发文件；默认 30 次 × 2 分钟 ≈ 覆盖 1 小时拥塞）")
    embed_batch_size: int = Field(default=64, description="单次 llm.embed RPC 调用的最大文本条数；v1.0.18 配合分块合并把默认从 16 提到 64（合并后单批约 8K 字仍远低于 30s RPC 上限），批数下降进一步缩短入库耗时；若 host 限流可调回 16")
    embed_concurrency: int = Field(default=2, description="入库拆批后的并发批数：多批同时调用 llm.embed（1 = 旧串行行为）；host 出现限流/批量报错时调回 1")
    query_embed_timeout: float = Field(default=8.0, description="提问时查询 embedding 的超时秒数：仅单次调用、超时立即放弃并降级到概要兜底，不重试（避免拥塞期把用户卡在请求模型之前）；0 = 关闭超时（旧行为，最坏可卡 ~96s）")
    direct_inject_max_chars: int = Field(default=6000, description="全文直注阈值（解析后总字符数）：会话内所有文件全文合计不超过该值时，跳过 RAG 检索、直接把文件全文注入上下文（小文件无需检索即可全量可见，还省一次查询 embedding 调用）；设为 0 关闭该行为，始终走检索")
    summary_enabled: bool = Field(default=True, description="大文件 LLM 概要：全文超 direct_inject_max_chars 的文件在入库后用 llm.generate 生成一段概要，注入上下文时附在检索片段前，让 LLM 对大文件先有整体认识；生成失败静默降级（不影响检索）")
    summary_max_chars: int = Field(default=500, description="概要文本的最大长度（字符数）")
    # ── v1.3.0 混合检索（向量 + BM25，RRF 融合） ──
    hybrid_retrieve_enabled: bool = Field(default=True, description="BM25 词法检索总开关（v1.3.0）：开启后检索走「向量 + 词法 RRF 融合」，对函数名/报错码/编号这类字面查询显著更准；体感变差可关闭退回纯向量，也可用 /file_bm25 off 运行期关闭")
    retrieve_min_score: float = Field(default=0.15, description="向量相关度绝对下限：余弦低于此值的候选在融合前丢弃（只作用于有向量分的候选，纯词法命中不受影响）；0 = 关闭")
    retrieve_min_ratio: float = Field(default=0.5, description="融合后相对下限：低于 Top1 分数该比例的结果丢弃；0 = 关闭")
    query_rewrite_enabled: bool = Field(default=True, description="追问改写（v1.3.0）：「那第三章呢」这类指代/短问补回上一问再检索；纯规则实现，不调 LLM（BLOCKING hook 只有 11s 预算）")
    tokenizer: str = Field(
        default="bigram",
        description=(
            "BM25 分词器（v1.10.0）：bigram=中文按二元组切分，零依赖（默认）；"
            "jieba=按中文词切分，检索精度更高（「第三章」「注意力」能整体命中）但多占约 48MB "
            "常驻内存、分词慢约 8 倍。切换后对**之后新入库**的文件生效；索引不落盘，无需重建。"
            "jieba 未安装或初始化失败时自动退回 bigram（日志会记一条原因）"
        ),
    )
    # ── v1.3.0 生命周期与回执 ──


class NapcatConfig(PluginConfigBase):
    """NapCat HTTP API 兜底配置。

    真机实测（v1.0.6）：napcat-adapter 会把 file 段降级成纯文本
    `[文件] xxx.docx，大小: 9547`，**连 chat.receive.before_process（SessionMessage.process()
    之前）拿到的也已经是 text 段** —— hook 层拿不到文件本体，只能回头找 NapCat 要原始事件。
    """

    __ui_label__ = "NapCat 兜底"
    __ui_icon__ = "cloud-download"
    __ui_order__ = 2

    enabled: bool = Field(
        default=False,
        description="启用 NapCat HTTP API 兜底取文件（适配器会把文件段转成纯文本，不启用则读不到内容）",
    )
    http_url: str = Field(default="http://127.0.0.1:3001", description="NapCat OneBot HTTP 服务地址")
    access_token: str = Field(default="", description="NapCat HTTP access_token（未设置则留空）")
    timeout: float = Field(default=15.0, description="HTTP 请求超时（秒）")
    cache_dir: str = Field(
        default="",
        description="可选：NapCat 文件缓存目录，get_file 失败时按文件名+大小在此目录搜索",
    )


class SnowlumaConfig(PluginConfigBase):
    """SnowLuma 适配器取文件配置（v1.7.0）。

    官方 napcat-adapter 已合并进 snowluma-adapter（Host 1.3.0 起），结构化 file 段
    只有 {file_id, name, size, busid} 不含本体。本通道经 MaiBot 插件 RPC
    （ctx.api.call）调适配器 public API 换取短期下载 URL，再走插件自带的
    SSRF 防护下载通道，不依赖 NapCat OneBot HTTP 服务（127.0.0.1:3001）。

    源码依据（MaiBot-SnowLuma-Adapter v1.3.1 apis/file.py）：
    - 私聊 get_private_file_url(file_id, user_id)、群聊 get_group_file_url(file_id, group_id[, busid])
      均 public=True；busid=0 必须省略（适配器 v1.1.10 修复）。
    - adapter.files.resolve 是 public=False 的主程序内部 API，插件不可调用。
    """

    __ui_label__ = "适配器取文件"
    __ui_icon__ = "cloud-download"
    __ui_order__ = 3

    enabled: bool = Field(
        default=True,
        description="通过当前适配器（SnowLuma）的 public API 解析文件下载地址；无需 NapCat OneBot HTTP 服务。失败自动回退 NapCat 兜底（若启用）",
    )
    private_file_url_api: str = Field(
        default="adapter.napcat.file.get_private_file_url",
        description="私聊文件 URL API（SnowLuma public API，复用 adapter.napcat.* 命名空间）",
    )
    group_file_url_api: str = Field(
        default="adapter.napcat.file.get_group_file_url",
        description="群文件 URL API（SnowLuma public API）",
    )
    trust_adapter_urls: bool = Field(
        default=True,
        description=(
            "信任适配器返回的下载 URL（v1.8.1）：URL 来自适配器 RPC 而非消息正文，"
            "首跳按「公网地址校验」放行（QQ 离线文件服务器返回裸 IP+HTTP，如 "
            "http://183.60.230.81/qqdownloadftnv5，域名白名单天然覆盖不了）；"
            "内网/回环/云元数据地址仍然拒绝，重定向跳回退域名白名单校验。"
            "关闭后适配器 URL 与消息正文 URL 同规（裸 IP 会被拒）。"
            "消息正文里的 URL 不受本开关影响，始终走域名白名单"
        ),
    )
    msg_backtrack_api: str = Field(
        default="adapter.napcat.action.call_data",
        description=(
            "消息回溯 API（v1.9.1）：QQ「视频」消息被适配器降级成 `[视频] 文件: xxx.mp4，大小: N` "
            "纯文本，没有 file_id，只能拿 message_id 回头调 OneBot get_msg 取原始 video 段。"
            "默认走通用 action 入口 call_data（只取响应 data，且不做 message_id 正整数规范化，"
            "负数 ID 合法）。置空 = 关闭该回溯通道"
        ),
    )


class AudioConfig(PluginConfigBase):
    """音频理解配置（v1.5.0）。

    路线：Omni 模型听一次 → 产出文本入库（分块 + 混合检索），追问免费不重发音频。
    参考 SengokuCola/music_appreciation_plugin 的调用方式（OpenAI 兼容 input_audio
    + base64 + stream=true）。宿主 llm.generate 不支持音频输入，必须独立配置接口。
    """

    __ui_label__ = "音频理解"
    __ui_icon__ = "volume-2"
    __ui_order__ = 4

    enabled: bool = Field(
        default=True,
        description="是否启用音频文件理解（mp3/wav/flac/ogg/m4a/aac）。关闭后音频按不支持类型提示",
    )
    base_url: str = Field(
        default="https://dashscope.aliyuncs.com/compatible-mode/v1",
        description="模型接口地址（支持音频输入的 OpenAI 兼容接口，默认阿里云百炼）",
    )
    api_key: str = Field(
        default="",
        description="模型 API 密钥（未配置时音频文件给友好提示而非报错；开通指引见 README「音频文件」）",
        json_schema_extra={"x-widget": "password"},
    )
    model: str = Field(
        default="qwen3.8-omni-flash",
        description="音频理解模型名称（需支持音频输入；默认百炼 qwen3.8-omni-flash，v1.9.0 起；旧默认 qwen3-omni-flash 仍可用但时长上限仅 20 分钟）",
    )
    max_duration_seconds: int = Field(
        default=3600,
        description="音频时长上限（秒），超过直接拒绝不截断。默认 3600=1 小时（qwen3.8-omni-flash 官方上限 3 小时，base64 通道下 7MB 大小闸门通常先命中）；0 = 不限制",
    )
    max_file_mb: float = Field(
        default=7.0,
        description="音频大小上限（MB），超过直接拒绝。默认 7MB（Base64 编码后约 9.3MB，低于接口 10MB 硬上限，该硬上限不可配置放宽）",
    )
    max_output_tokens: int = Field(
        default=3000,
        description="理解文本的最大输出 token 数（语音转写需要较长输出；模型截断时入库文本会不完整）",
    )
    request_timeout: float = Field(
        default=300.0,
        description="模型请求超时（秒）。长音频理解可达分钟级，勿设太小（v1.9.0 起默认 300，配合 1 小时时长闸门）",
    )


class VideoConfig(PluginConfigBase):
    """视频理解配置（v1.8.0）。

    路线（2026-11-18 方案评审定案）：豆包 seed-2.1-lite 全模态，Files API 上传
    → 一次调用音画双收 → 带【视频理解】头部文本回流 add_file，追问免费。
    超限只登记不解析（确定性拒绝，通知注入模型不发群）；日预算防刷屏烧钱；
    缓存仅会话内（复用 reader 的 SHA-256 重发去重），不做跨会话共享。
    """

    __ui_label__ = "视频理解"
    __ui_icon__ = "video"
    __ui_order__ = 5

    enabled: bool = Field(
        default=True,
        description="是否启用视频文件理解（mp4/mov/m4v/avi/mkv/webm）。关闭后视频按不支持类型提示",
    )
    base_url: str = Field(
        default="https://ark.cn-beijing.volces.com/api/v3",
        description="模型接口地址（火山方舟 OpenAI 兼容接口；Files API 上传与理解调用共用）",
    )
    api_key: str = Field(
        default="",
        description="火山方舟 API 密钥（未配置时视频文件给友好提示而非报错；开通指引见 README「视频文件」）",
        json_schema_extra={"x-widget": "password"},
    )
    model: str = Field(
        default="doubao-seed-2-1-lite-260915",
        description="视频理解模型（需支持视频内嵌音轨；默认豆包 seed-2.1-lite，pro/turbo 不含音轨不要换）",
    )
    max_file_mb: float = Field(
        default=20.0,
        description="视频大小上限（MB），超过只登记不解析并提示剪辑后重发。默认 20 对齐 reader.max_file_size；Files API 硬上限 512MB 不可配置放宽",
    )
    max_duration_seconds: int = Field(
        default=600,
        description="视频时长上限（秒），超过直接拒绝不截断。默认 600=10 分钟（面向群内短视频）；0 = 不限制",
    )
    fps: float = Field(
        default=1.0,
        description="上传时指定的抽帧帧率（官方默认 1，可调 0.2~5）。越高画面细节越多、token 越贵；短视频保持 1 即可",
    )
    daily_budget: int = Field(
        default=20,
        description="每日自动理解视频数上限（防刷屏烧钱，单次约 ¥0.1）。超限只登记不解析，次日恢复；0 = 不限制",
    )
    max_output_tokens: int = Field(
        default=4000,
        description="理解文本的最大输出 token 数（画面描述+音轨转写需要较长输出）",
    )
    request_timeout: float = Field(
        default=300.0,
        description="上传与理解请求超时（秒）。视频理解可达分钟级，勿设太小",
    )


class ImageConfig(PluginConfigBase):
    """文件内嵌图片的视觉理解配置（v1.10.0）。

    与音频/视频通道的关键差异：**不引入 base_url/api_key/model**。
    图片走宿主自己的 `llm.generate(task_name="vlm")`——宿主已配好
    `model_task_config.vlm`，插件再要一套 key 是重复配置且容易配错。
    所以这一节只有「开关 + 闸门 + 任务名」三类字段。
    """

    __ui_label__ = "图片理解"
    __ui_icon__ = "image"
    __ui_order__ = 6

    enabled: bool = Field(
        default=True,
        description=(
            "是否识别文件内嵌图片（docx/pptx/xlsx 里的图、扫描件 PDF 整页、zip 内图片、"
            "file 段直送的图片文件）。关闭后这些图一律跳过，正文照常解析"
        ),
    )
    task_name: str = Field(
        default="vlm",
        description=(
            "宿主模型任务名（默认 vlm，对应 model_config.toml 的 [model_task_config.vlm]）。"
            "宿主未配置该任务时图片通道静默跳过、正文不受影响"
        ),
    )
    max_images_per_file: int = Field(
        default=8,
        description="单个文件最多识别几张图：同一 logo 重复出现先去重，再按张数截断。0 = 不限制（不建议）",
    )
    max_image_mb: float = Field(
        default=2.0,
        description="单张图片大小上限（MB）：超过不送识别并记一条原因。一张 20MB 高清扫描图 token 成本极高",
    )
    max_media_total_mb: float = Field(
        default=20.0,
        description=(
            "单个文件的媒体总量上限（MB）：8 张各 1.9MB 的图会把 base64 放大后一起压进上下文，"
            "这里按字节累计截断。该预算**独立于**正文解析预算，互不挤占"
        ),
    )
    daily_budget: int = Field(
        default=30,
        description=(
            "每日图片识别张数上限（防刷屏烧钱，按张累计：一份 8 图文档吃 8 个名额）。"
            "超限的部分跳过但正文照常入库，次日自动恢复；0 = 不限制"
        ),
    )
    max_output_tokens: int = Field(
        default=512,
        description="单张图片描述的最大输出 token 数（默认 512，约 200 汉字，足够覆盖图表要点与截图文字）",
    )
    request_timeout: float = Field(
        default=60.0,
        description="单张图片识别超时（秒）。超时只影响这一张，其余照常；失败会退回当日预算名额",
    )
    inject_images_max_chars: int = Field(
        default=2000,
        description=(
            "图片描述文本的字符上限（**入库即截断**，入库与注入共用同一份文本）："
            "超过按条截断并注明「其余未展示」。该额度独立于 direct_inject_max_chars 的正文额度"
        ),
    )
    # ── 送模型前压缩（D12-D21） ──
    compress_enabled: bool = Field(
        default=True,
        description=(
            "送模型前压缩：把长边压到上限、按逐步降质压到单张上限之内。关闭后退回"
            "「原图直送、超限即拒」的老行为"
        ),
    )


class FileReaderConfig(PluginConfigBase):
    """插件配置。"""

    plugin: PluginSectionConfig = Field(default_factory=PluginSectionConfig)
    reader: ReaderConfig = Field(default_factory=ReaderConfig)
    napcat: NapcatConfig = Field(default_factory=NapcatConfig)
    snowluma: SnowlumaConfig = Field(default_factory=SnowlumaConfig)
    audio: AudioConfig = Field(default_factory=AudioConfig)
    video: VideoConfig = Field(default_factory=VideoConfig)
    image: ImageConfig = Field(default_factory=ImageConfig)


class FileReaderPlugin(MaiBotPlugin):
    """文件读取插件。"""

    config_model = FileReaderConfig
    # 订阅全局模型配置热重载（embedding 模型变化时重建）
    config_reload_subscriptions: ClassVar[Iterable[str]] = ("model",)

    def get_webui_config_schema(self, **kwargs) -> dict:
        """覆写 SDK 的 WebUI 配置 Schema：做可视化模式的显示层补丁。

        Runner 调这个方法拿配置页 Schema 且异常会被吞掉（变成空 Schema、
        配置页整页空白），所以这里自己兜底：补丁失败就原样返回 SDK 输出。
        """

        schema = super().get_webui_config_schema(**kwargs)
        try:
            return _apply_webui_display_polish(schema)
        except Exception:  # noqa: BLE001 —— 显示补丁失败绝不能让配置页变空白
            logging.getLogger(__name__).exception("修正 WebUI 配置 Schema 失败，回退 SDK 原样输出")
            return schema

    #: v2.0.0 配置简化：从模型移除、值固定到 `fr_consts` 的键（旧 config.toml 出现时只记一条中文警告）
    _REMOVED_READER_KEYS: ClassVar[frozenset] = frozenset({
        "injection_marker", "ack_min_chars", "summary_await_on_inject", "rrf_k", "hybrid_candidate_k",
        "lexical_max_tokens", "lexical_max_postings", "lexical_global_max_tokens", "retrieve_use_matrix",
        "chunk_merge_enabled", "summary_source_chars", "summary_retry_interval", "inject_memo_ttl",
        "parse_notice_ttl", "cleanup_interval", "insecure_download",
    })
    _REMOVED_NAPCAT_KEYS: ClassVar[frozenset] = frozenset({"verify_ssl"})
    _REMOVED_IMAGE_KEYS: ClassVar[frozenset] = frozenset({
        "concurrency", "min_pixels", "min_bytes", "max_aspect", "compress_max_edge", "compress_quality",
        "compress_quality_floor", "compress_max_retries", "compress_max_input_mb", "compress_max_pixels",
        "compress_format",
    })

    @classmethod
    def _find_removed_config_keys(cls, config_data: Any) -> list[str]:
        """扫描原始配置 dict，列出已删配置键（如旧 config.toml 残留）→ ['reader.rrf_k', ...]。"""
        found: list[str] = []
        if not isinstance(config_data, dict):
            return found
        reader = config_data.get("reader")
        if isinstance(reader, dict):
            found.extend(f"reader.{k}" for k in reader if k in cls._REMOVED_READER_KEYS)
        napcat = config_data.get("napcat")
        if isinstance(napcat, dict):
            found.extend(f"napcat.{k}" for k in napcat if k in cls._REMOVED_NAPCAT_KEYS)
        image = config_data.get("image")
        if isinstance(image, dict):
            found.extend(f"image.{k}" for k in image if k in cls._REMOVED_IMAGE_KEYS)
        return sorted(found)

    def _log_removed_config_keys(self) -> None:
        """把旧配置里已失效的键打一行中文警告（只写日志：不刷群、不进模型上下文）。"""
        keys = getattr(self, "_removed_config_keys", []) or []
        if not keys:
            return
        self.ctx.logger.warning(
            "旧配置项已不再生效（v2.0.0 配置简化，以下键已改为固定默认值，可从 config.toml 删除）：%s",
            "、".join(keys),
        )

    def set_plugin_config(self, config: dict[str, Any]) -> None:
        """v2.0.0：SDK 注入/热更新配置时先记下旧配置里被删的键，on_load / on_config_update 打警告。"""
        try:
            self._removed_config_keys = self._find_removed_config_keys(config)
        except Exception:  # noqa: BLE001
            self._removed_config_keys = []
        super().set_plugin_config(config)

    # ─── 生命周期 ────────────────────────────────────────────────
    async def on_load(self) -> None:
        """插件加载时初始化。"""
        # v2.0.0：旧 config.toml 里被收敛删除的键 → 一行中文警告（不阻断加载）
        if getattr(self, "_removed_config_keys", []):
            self._log_removed_config_keys()
        self._store = SessionStore(Path(self.ctx.paths.data_dir) / "file_reader")
        # v1.13.0：落盘会话索引 (session_id, conversation_id) -> {path, bytes, last_active_at}
        self._persist_meta: dict[tuple[str, str], dict[str, Any]] = {}
        self._persist_pending: set[tuple[str, str]] = set()
        self._cleanup_task: Optional[asyncio.Task] = None
        # v1.6.0：准入与容量。队列任务在拿到活跃槽之前只持有路径/元数据或消息给出的
        # 原始字节；活跃槽 1 表示解析、embedding、索引构建串行，避免 3×20MB 峰值叠加。
        self._pending_sem = asyncio.Semaphore(max(1, int(self.config.reader.pending_file_limit or 1)))
        self._active_sem = asyncio.Semaphore(max(1, int(self.config.reader.active_file_limit or 1)))
        self._retry_disk_bytes = 0
        self._load_metrics = {"accepted": 0, "rejected_queue": 0, "rejected_memory": 0, "processed": 0}
        self._plugin_pid = os.getpid()
        self._embedding_ok = True
        self._embedding_err = ""
        # 双 hook（before/after）去重：key = f"{session_id}:{file_id 或 file_name}" -> 上次处理时刻
        self._recent_file_keys: dict[str, float] = {}
        # v1.10.0：同 session 同字节数的短窗口去重（真机 11-26 00:36：同一 png 被下载两遍）。
        # 群文件上传的「真实 file 段」与「[事件-群文件上传] 通知」是两条独立消息，
        # file_id 与 name 都不同，只有精确 size 一致 —— 用它在下游下载前合并。
        # 值存 (登记时刻, fdata)，后到者若名字更完整可回填给先到者。
        self._recent_size_keys: dict[str, tuple[float, dict[str, Any]]] = {}
        # v1.3.9：正在解析/向量化的文件（token -> {session_id, name, started_at}），
        # 只用于向 Planner 公告状态。长解析期间 store 里没有任何文件，Planner 只能靠猜，
        # 真机 11-03 的情况就是它直接断言「群文件我这边读不到」。有这条状态它能知道
        # 「文件正在处理」，回话时就不会说死。
        self._parsing: dict[int, dict[str, Any]] = {}
        self._parse_seq: int = 0
        # v1.11.0：会话 -> 是否群聊。收文件时记下，供两处使用：
        #   - announce_file_context 决定要不要公告「已读入文件」（群聊默认不公告）
        #   - 入库完成唤醒 Planner 只在私聊触发
        # 为什么必须自己记：maisaka.planner.before_request 的载荷只有
        # items / built_message_count / session_id，没有 is_group；宿主自己判 @ 是在
        # 更晚的 scene 阶段（src/maisaka/scenes/group/behavior.py）才写 message.is_at。
        # 未知会话按私聊处理——宁可多公告一次，也不静默吞掉私聊的文件。
        self._session_is_group: dict[str, bool] = {}
        # v1.3.8：正在处理中的会话键 (session_id, conversation_id) -> 并发计数。清理循环必须跳过它们，
        # 否则「解析/向量化耗时 > cleanup_interval」时，空壳会被 drop，而 _handle_file
        # 仍持有该 VectorStore 引用并往里写——日志显示入库成功，store 里却什么都没有。
        # 用计数而不是 set：防抖合并会把同一条消息里的 N 个文件并发丢进来，
        # 若用 set，先完成的任务会把 key 抹掉，剩下的文件又失去保护。
        self._inflight: dict[tuple[str, str], int] = {}
        # v1.4.0：同一文件的并发重复处理注册表（键 = 稳定文件身份 -> 处理它的 Task）。
        # v1.3.8 的 _recent_file_keys 是 check-then-act，两个 hook 同时进来会**双双通过**；
        # 真机 11-03 15:47 日志「已入库 奶蛙学…pdf：182 块」出现两次，解析与 embedding
        # 各做了一遍（成本 ×2）。这里在真正开始干活前登记，后到者直接放弃。
        self._file_inflight: dict[str, Any] = {}
        # v1.4.0：会话内重发缓存 (session_id, conversation_id, sha256) -> file_name。
        # 只在内存、不落盘（跨会话复用有侧信道语义：B 能感知"此文件被处理过"）。
        self._hash_index: dict[tuple[str, str, str], str] = {}
        # 最近一次"被降级成纯文本"的文件消息留档（供 /file_status 排查）
        self._last_file_hint: dict[str, Any] = {}
        # embedding 失败重试队列（v1.0.11）：[{session_id, conversation_id, stream_id, name, tmp_path, attempts, next_ts}]
        # v1.1.0：队列条目存临时文件路径而非解析全文——全文（可达数 MB）不再驻留队列最长 1 小时
        self._embed_retry_queue: list[dict[str, Any]] = []
        self._retry_task: Optional[asyncio.Task] = None
        # 注入去重缓存（v1.0.18 C3）：(session_id, query_key) -> (ts, inject_text)
        # 覆盖 hook 每次尝试重跑与 Planner/回复双触发；入库/清文件/会话清理时必须失效
        self._inject_memo: dict[tuple[str, str], tuple[float, str]] = {}
        # 概要异步化（v1.0.18 C4）：in-flight 去重（同一文件的概要任务不重复起）
        # 与失败冷却（file_name -> 上次失败时刻，冷却期内不再撞 llm.generate 超时）
        # v1.1.0：pending 键从 id(entry) 改为 file_name——id() 在 entry 释放后可能被新对象复用，
        # 理论上会误判 in-flight 导致该文件概要永远不生成
        self._summary_pending: set[str] = set()
        self._summary_failed_ts: dict[str, float] = {}
        self._summary_tasks: dict[str, asyncio.Task] = {}
        # 清理可能在 worker 线程执行；Task.cancel 必须回事件循环线程，先收集作用域。
        self._pending_cancel_scopes: list[tuple[str, str, str]] = []
        # v1.1.0：后台任务句柄注册表——create_task 裸调只靠事件循环弱引用持有，
        # 有 GC 提前回收风险；且 on_unload 需要统一取消，防任务泄漏到重载后的旧 store
        self._bg_tasks: set[asyncio.Task] = set()
        # v1.1.0：下载用 httpx 单例（连接复用，免每次新建 client + SSL 上下文）
        self._http_client: Optional[Any] = None
        # v1.2.0：缓存的是「实际传给 httpx 的 verify 值」——可能是 True / False / CA 证书路径
        self._http_client_verify: Any = True
        # v1.1.0：NapCat urllib SSL 上下文缓存（create_default_context 是 ms 级 CPU 调用）
        self._napcat_ssl_ctx: Optional[ssl.SSLContext] = None
        # v1.3.0：检索诊断环形缓冲（每会话最近 20 条）——没有 recall@k 评测集时，
        # 这是唯一能回答「为什么没检索到」的可观测窗口
        self._retrieval_diag: deque = deque(maxlen=20)
        # v1.3.0：解析失败通知队列 session_id -> [{name, reason, ts, delivered}]
        # 失败只告诉模型、不刷群；注入一次即标记 delivered
        self._file_notices: dict[str, list[dict]] = {}
        # v1.3.0：BM25 运行期开关（None = 跟随配置；True/False = /file_bm25 强制覆盖）
        # 为什么需要在代码层再留一道：已部署实例的 config.toml 不会自动补新键，
        # 只改 Field(default) 对老实例完全无效，体感变差时必须有立刻可用的退路
        self._hybrid_override: Optional[bool] = None
        # v1.8.0：视频日预算计数（防刷屏烧钱）。{"day": "YYYY-MM-DD", "used": N}
        # 惰性滚动：每次取用时比对日期，跨天自动清零；只在内存不落盘
        # （重启清零可接受——预算是成本护栏不是配额账本，重启多花几毛钱无妨）。
        self._video_budget: dict[str, Any] = {"day": "", "used": 0}
        # v1.10.0：图片日预算（按张累计 + 惰性滚动）。语义与视频预算一致，
        # 但实现收在 fr_image.ImageBudget 里——「部分放行 + 失败退回」的分支多，
        # 写进插件会与视频那套混在一起难以单测。
        self._image_budget = fr_image.ImageBudget(fr_image.DEFAULT_DAILY_BUDGET)
        # 最近一次图片通道的统计（供 /file_status 排查「图为什么没识别」）
        self._last_image_stats: Optional[fr_image.DescribeStats] = None

        # 行为自检：确认 chunker / 解析器在进程内可用（runtime-gotchas 5.1 的对策）
        self._run_self_check()
        # v1.4.0：把页数上限同步给解析器模块（模块级状态，热重载见 on_config_update）
        self._sync_parser_config()

        self.ctx.logger.info(
            "文件读取插件已加载：pid=%d，data_dir=%s，chunk_size=%d，top_k=%d，有效时间=%dmin，最大轮数=%d，"
            "活跃/队列=%d/%d，数据预算=%dMB",
            self._plugin_pid,
            self._store.data_dir,
            self.config.reader.chunk_size,
            self.config.reader.retrieve_top_k,
            self.config.reader.file_retention_time,
            self.config.reader.file_max_rounds,
            self.config.reader.active_file_limit,
            self.config.reader.pending_file_limit,
            self.config.reader.data_budget_mb,
        )
        # NapCat 兜底开关是"能否读到文件"的关键，加载时显式打出来
        # v1.9.1：停用不再等于「读不到」——适配器 RPC 回溯（get_msg）已能接住降级文本
        self.ctx.logger.info(
            "NapCat 兜底: %s (url=%s, token=%s, cache_dir=%s)",
            "启用" if self.config.napcat.enabled else "停用（首选适配器 RPC 回溯，失败才需要它）",
            self.config.napcat.http_url,
            "已设置" if (self.config.napcat.access_token or "").strip() else "空",
            self.config.napcat.cache_dir or "未设置",
        )
        # v1.7.0：适配器取文件通道开关同样在加载时显式打出来——
        # 真机排查「file_id 取不到文件」时，第一眼看的就是这两行
        self.ctx.logger.info(
            "适配器取文件(SnowLuma): %s (私聊=%s, 群=%s, 消息回溯=%s)",
            "启用" if self.config.snowluma.enabled else "停用",
            self.config.snowluma.private_file_url_api,
            self.config.snowluma.group_file_url_api,
            self.config.snowluma.msg_backtrack_api or "关闭",
        )
        # v1.13.0：重启恢复——同步读回落盘会话（保留期过滤 + 内存预算内从最近使用开始装）
        self._load_persisted_sessions()
        await self._start_cleanup_loop()
        await self._start_retry_loop()

    async def on_unload(self) -> None:
        """插件卸载时停止后台任务。"""
        if self._cleanup_task:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except (asyncio.CancelledError, Exception):
                pass
            self._cleanup_task = None
        if self._retry_task:
            self._retry_task.cancel()
            try:
                await self._retry_task
            except (asyncio.CancelledError, Exception):
                pass
            self._retry_task = None
        # v1.1.0：统一取消进行中的下载/解析/概要任务（旧版泄漏到重载后仍写旧 store）
        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
            self._bg_tasks.clear()
        # v1.1.0：关闭 httpx 单例连接池
        if self._http_client is not None:
            try:
                await self._http_client.aclose()
            except Exception:  # noqa: BLE001
                pass
            self._http_client = None
        # v1.1.0：清掉重试队列残留的临时文件（v1.6.0 条目改存 chunks 重试包）
        for item in self._embed_retry_queue:
            self._discard_retry_bundle(item)
        self._embed_retry_queue = []
        self._retry_disk_bytes = 0
        self.ctx.logger.info("文件读取插件已卸载")

    def _spawn_bg(self, coro: Any) -> asyncio.Task:
        """注册式 create_task（v1.1.0）：持句柄防 GC 提前回收，on_unload 统一取消。"""
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        """配置热重载。"""
        del scope, version
        # v2.0.0：旧配置里被收敛删除的键给一行中文警告（不刷群、不进模型上下文）
        self._removed_config_keys = self._find_removed_config_keys(config_data)
        if self._removed_config_keys:
            self._log_removed_config_keys()
        # v1.0.18 C5：热重载同步矩阵检索开关到已存在的会话库（v2.0.0 起矩阵/词法上限为固定常量）
        use_matrix = bool(fr_consts.RETRIEVE_USE_MATRIX)
        for vs in self._store._sessions.values():
            vs.retrieve_use_matrix = use_matrix
            vs._lexical.max_postings = max(0, int(fr_consts.LEXICAL_MAX_POSTINGS))
        # v1.6.0：PDF 页数上限与解析预算都是解析器模块级状态，热重载必须同步
        self._sync_parser_config()
        self.ctx.logger.info(
            "配置已热重载：chunk_size=%d, top_k=%d, retention=%dmin, max_rounds=%d, matrix_retrieve=%s, "
            "pdf_max_pages=%d, data_budget=%dMB（活跃/队列槽位变更需完整重启）",
            self.config.reader.chunk_size,
            self.config.reader.retrieve_top_k,
            self.config.reader.file_retention_time,
            self.config.reader.file_max_rounds,
            use_matrix,
            int(self.config.reader.pdf_max_pages or 0),
            int(self.config.reader.data_budget_mb or 0),
        )

    def _sync_parser_config(self) -> None:
        """把解析层相关的配置推给 file_parser（模块级状态，不是每文件读配置）。"""
        try:
            set_pdf_max_pages(int(self.config.reader.pdf_max_pages or 0))
        except (TypeError, ValueError):
            self.ctx.logger.warning(
                "reader.pdf_max_pages=%r 不是合法整数，PDF 页数上限保持默认",
                self.config.reader.pdf_max_pages,
            )
        try:
            set_parse_limits(
                max_uncompressed_mb=max(0, int(self.config.reader.max_uncompressed_mb or 0)),
                max_text_chars=max(0, int(self.config.reader.parsed_text_max_chars or 0)),
            )
        except (TypeError, ValueError):
            self.ctx.logger.warning("解析预算配置非法，保持上一组有效值")
        # v1.10.0：分词器模式与 jieba 预热（热重载时同样走这里，切回 bigram 立即生效）
        self._apply_tokenizer_config()
        # v1.10.0：图片日预算上限（热重载立即生效；已用张数保留，不清零）
        self._apply_image_config()

    def _apply_image_config(self) -> None:
        """同步图片通道的日预算上限与扫描件渲染页数上限（v1.10.0 / v1.11.3）。

        v1.11.3：扫描件 PDF 的渲染页数跟随 `[image].max_images_per_file`。
        真机 11-29 16:11——166 页扫描件把 166 页全渲染成 PNG（解析 27.39s），
        最后只有 8 张被送 VLM，其余 158 张丢弃。把上限提前到渲染阶段，
        既省掉无效渲染，也让日志能如实报「识别了几页」。

        只改 `limit`，**不动 `_used`**：热重载不该把今天已经花掉的张数抹掉，
        否则改一次配置就能绕过预算。跨天清零已由 `ImageBudget._roll()` 负责。

        为什么每次取用前也调一次（而不是只靠 on_load / on_config_update）：
        预算是**成本护栏**，护栏的值必须始终等于配置里的值。宿主有多条配置生效
        路径（首次加载、热重载、以及某些版本上直接回写 config 对象），
        依赖「每条路径都记得调同步」迟早会漂移——漂移的表现是「预算设了 30
        却花了 300」，而且不报错。对齐一次是几次属性赋值，成本可忽略。
        """
        try:
            set_pdf_scan_image_limit(int(self.config.image.max_images_per_file or 0))
        except (TypeError, ValueError):
            set_pdf_scan_image_limit(0)
        try:
            limit = max(0, int(self.config.image.daily_budget or 0))
        except (TypeError, ValueError):
            self.ctx.logger.warning(
                "image.daily_budget=%r 不是合法整数，保持上一组有效值",
                self.config.image.daily_budget,
            )
            return
        self._image_budget.limit = limit

    def _apply_tokenizer_config(self) -> None:
        """同步分词模式，并在启用 jieba 时**后台预热**（v1.10.0）。

        预热为什么必须后台：
        - `jieba.initialize()` 同步阻塞约 1.7 秒（首次建缓存可达数秒）；
        - 放在加载路径里会拖慢插件启动，甚至触发宿主加载超时；
        - 放在 BLOCKING hook 里用户可感知。
        所以这里只做三件事：设模式、起一个 to_thread 预热任务、记日志。
        预热完成前 `tokenize()` 会自动走二元组兜底，检索不会因此失败。
        """
        mode = str(self.config.reader.tokenizer or "bigram").strip().lower()
        if mode not in ("bigram", "jieba"):
            self.ctx.logger.warning(
                "reader.tokenizer=%r 不是合法值（bigram/jieba），已回落 bigram", mode
            )
            mode = "bigram"
        lexical_index.set_tokenizer_mode(mode)
        if mode != "jieba":
            self.ctx.logger.info("BM25 分词器: bigram（零依赖，默认）")
            return
        self.ctx.logger.info("BM25 分词器: jieba（后台预热中，完成前用二元组兜底）")

        async def _prewarm() -> None:
            ok = await asyncio.to_thread(lexical_index.prewarm_async_friendly)
            available, reason = lexical_index.jieba_state()
            if available:
                self.ctx.logger.info("jieba 预热完成，后续入库使用词级分词")
            else:
                self.ctx.logger.warning(
                    "jieba 预热失败（%s）：检索继续使用二元组分词。"
                    "如需 jieba，请确认运行环境的 python.exe 已安装 jieba",
                    reason,
                )

        try:
            self._spawn_bg(_prewarm())
        except Exception as e:  # noqa: BLE001  # 预热失败不该影响插件加载
            self.ctx.logger.warning("jieba 预热任务启动失败: %s", e)

    # ─── 行为自检 ────────────────────────────────────────────────
    def _run_self_check(self) -> None:
        """拿固定样例喂进程内函数对象，验证行为而非读源码文本（runtime-gotchas）。"""
        if self._embed_mode() == "off":
            self.ctx.logger.warning(
                "[自检] 向量模型已关闭（reader.embed_mode=off）——文件按纯词法模式入库与检索，不做语义匹配"
            )
        try:
            c = RecursiveCharacterChunker(10, 2)
            out = c.chunk("一二三四五六七八九十十一十二十三十四")
            assert isinstance(out, list) and out and all(isinstance(x, str) for x in out), "分块结果异常"
            self.ctx.logger.info("[自检] 分块器: PASS (%d 块)", len(out))
        except Exception as e:  # noqa: BLE001
            self.ctx.logger.error("[自检] 分块器: FAIL (%s)", e)

        try:
            from file_parser import get_extension, is_supported

            assert get_extension("a.PDF") == "pdf"
            assert is_supported("report.xlsx")
            assert not is_supported("photo.mp4")
            self.ctx.logger.info("[自检] 解析器类型表: PASS")
        except Exception as e:  # noqa: BLE001
            self.ctx.logger.error("[自检] 解析器类型表: FAIL (%s)", e)

        # v1.5.0：音频通道自检——扩展名表/嗅探/时长探测在进程内可用
        try:
            assert fr_audio.is_audio_file("song.MP3")
            assert not fr_audio.is_audio_file("voice.silk")
            assert fr_audio.sniff_audio_format(b"ID3\x04\x00\x00\x00\x00\x00\x00\x00\x00") == "mp3"
            assert fr_audio.sniff_audio_format(b"RIFF\x00\x00\x00\x00WAVEfmt ") == "wav"
            self.ctx.logger.info("[自检] 音频通道: PASS")
        except Exception as e:  # noqa: BLE001
            self.ctx.logger.error("[自检] 音频通道: FAIL (%s)", e)
        if bool(self.config.audio.enabled) and not str(self.config.audio.api_key or "").strip():
            self.ctx.logger.warning(
                "[自检] 音频理解已启用但未配置 audio.api_key——音频文件将收到配置指引而非解析结果"
            )

        # v1.8.0：视频通道自检——扩展名表/嗅探/时长探测在进程内可用
        try:
            assert fr_video.is_video_file("clip.MP4")
            assert not fr_video.is_video_file("song.mp3")
            assert fr_video.sniff_video_format(b"\x00\x00\x00\x20ftypisom\x00\x00") == "mp4"
            # M4A 品牌是纯音频，视频嗅探必须让位（分派先视频后音频的边界）
            assert fr_video.sniff_video_format(b"\x00\x00\x00\x20ftypM4A \x00\x00") == ""
            self.ctx.logger.info("[自检] 视频通道: PASS")
        except Exception as e:  # noqa: BLE001
            self.ctx.logger.error("[自检] 视频通道: FAIL (%s)", e)
        if bool(self.config.video.enabled) and not str(self.config.video.api_key or "").strip():
            self.ctx.logger.warning(
                "[自检] 视频理解已启用但未配置 video.api_key——视频文件将收到配置指引而非解析结果"
            )

        # v1.10.0：图片通道自检——零依赖尺寸解析与格式嗅探在进程内可用。
        # 这一条比音视频自检更要紧：图片通道依赖**宿主**的 vlm 任务，
        # 插件侧无法确知它是否配置，只能靠「任务缺失时静默跳过」兜底，
        # 所以至少要把「自己那半边」验通。
        try:
            assert fr_image.sniff_image_format(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16) == "png"
            assert fr_image.sniff_image_format(b"\xff\xd8\xff\xe0" + b"\x00" * 12) == "jpeg"
            assert fr_image.sniff_image_format(b"not an image at all") == ""
            assert fr_image.image_size(_SELF_CHECK_PNG) == (1, 1)
            self.ctx.logger.info("[自检] 图片通道: PASS")
        except Exception as e:  # noqa: BLE001
            self.ctx.logger.error("[自检] 图片通道: FAIL (%s)", e)
        if bool(self.config.image.enabled):
            _pdf_ok, _ = pdf_engine_available()
            self.ctx.logger.info(
                "[自检] 内嵌图片: 启用（task_name=%s，≤%d 张/文件，%sMB/张，今日预算=%s）"
                "｜扫描件 PDF 整页识别: %s",
                self.config.image.task_name,
                int(self.config.image.max_images_per_file or 0),
                self.config.image.max_image_mb,
                int(self.config.image.daily_budget or 0) or "不限",
                "可用" if (pdf_page_render_available() and _pdf_ok) else "不可用（需 pypdfium2 + Pillow）",
            )

        # v1.10.0：压缩自检——三条断言各对应一个真实故障，不是凑数：
        #   ① 不放大被删 → 小图被硬拉到 2048，字节膨胀且画质变糊；
        #   ② 改了格式没同步 fmt → data URL 前缀与实际字节错配，宿主
        #      `_parse_data_url_image` 强校验直接 ValueError；
        #   ③ 编码带了时间戳 → 同图两次压缩字节不同 ⇒ sha256 去重全废
        #      （一份 docx 里同一个 logo 会被识别 20 次）。
        # 样例必须现造：`_SELF_CHECK_PNG`（1×1、70 字节）实测 `im.load()` 抛
        # `OSError: broken data stream`，根本解不了码，压不了。
        if bool(self.config.image.compress_enabled) and fr_image_compress.pil_available():
            try:
                sample = fr_image_compress._self_check_sample(320, 200)
                outs = []
                for _ in range(2):
                    outs.append(
                        fr_image_compress.compress_one(
                            fr_image.ExtractedImage(data=sample, fmt="png"),
                            # 故意把长边压到 200 < 320：走完整解码+缩放+编码路径，
                            # 不让快速通道把这次自检变成空跑
                            target_bytes=8 * 1024 * 1024,
                            max_edge=200,
                        )
                    )
                first, second = outs
                assert first.changed, "压缩未生效（快速通道误命中）"
                size = fr_image.image_size(first.data)
                assert size and max(size) <= 200, f"压缩后长边 {size} 超过设定的 200（不放大/缩放失效）"
                assert fr_image.sniff_image_format(first.data[:12]) == first.fmt, (
                    f"声明格式 {first.fmt} 与实际字节 {fr_image.sniff_image_format(first.data[:12])} 不一致"
                )
                assert first.data == second.data, "两次压缩字节不同（编码带时间戳，去重会失效）"
                self.ctx.logger.info(
                    "[自检] 图片压缩: PASS（%d→%d 字节，%s q%d，webp 支持=%s）",
                    first.before_bytes,
                    first.after_bytes,
                    first.fmt,
                    first.quality,
                    "是" if fr_image_compress.webp_available() else "否",
                )
            except Exception as e:  # noqa: BLE001
                self.ctx.logger.error("[自检] 图片压缩: FAIL (%s)", e)
        elif bool(self.config.image.compress_enabled):
            self.ctx.logger.warning(
                "[自检] 图片压缩已启用但 Pillow 不可用（%s）——图片将原图直送，"
                "超大图会被「单张大小上限」拒绝。请确认依赖已安装（pip install Pillow）",
                fr_image_compress.pil_error() or "未知原因",
            )

        # v1.2.0：下载安全策略自检——把风险配置在启动时喊出来，而不是等出事
        try:
            raw_policy = str(self.config.reader.download_url_policy or "")
            if raw_policy.strip().lower() not in DOWNLOAD_POLICIES:
                self.ctx.logger.error(
                    "[自检] download_url_policy=%r 不是合法值，已退回最严格的 %s（可选：%s）",
                    raw_policy,
                    DOWNLOAD_POLICY_WHITELIST,
                    "/".join(DOWNLOAD_POLICIES),
                )
            policy = normalize_download_policy(raw_policy)
            hosts = parse_allowed_hosts(self.config.reader.download_allowed_hosts)
            risky: list[str] = []
            if policy == DOWNLOAD_POLICY_OFF:
                risky.append("download_url_policy=off（URL 下载不做任何域名/IP 校验）")
            if bool(self.config.reader.download_allow_private_hosts):
                risky.append("download_allow_private_hosts=true（允许下载目标指向内网/回环）")
            if policy == DOWNLOAD_POLICY_WHITELIST and not hosts:
                self.ctx.logger.warning(
                    "[自检] 下载白名单为空且策略为 whitelist —— 所有 URL 来源的文件都会被拒绝下载"
                )
            if risky:
                for line in risky:
                    self.ctx.logger.warning("[自检][安全] 风险配置：%s", line)
            else:
                self.ctx.logger.info(
                    "[自检] 下载安全策略: PASS (policy=%s, 白名单 %d 项, 重定向上限 %d)",
                    policy,
                    len(hosts),
                    int(self.config.reader.download_max_redirects),
                )
        except Exception as e:  # noqa: BLE001
            self.ctx.logger.error("[自检] 下载安全策略: FAIL (%s)", e)

        # v1.4.0：PDF 引擎自检——pypdfium2 缺失只影响速度（自动落 pdfminer），
        # 两个都没有才是真的读不了 PDF，必须在启动日志里喊出来。
        try:
            has_pdfium, has_pdfminer = pdf_engine_available()
            if has_pdfium:
                self.ctx.logger.info(
                    "[自检] PDF 引擎: PASS (pypdfium2 优先%s，页数上限 %d)",
                    " + pdfminer 兜底" if has_pdfminer else "，无 pdfminer 兜底",
                    int(self.config.reader.pdf_max_pages or 0),
                )
            elif has_pdfminer:
                self.ctx.logger.warning(
                    "[自检] PDF 引擎: 降级 (仅 pdfminer，纯 Python 且抢 GIL，大 PDF 会拖慢事件循环；"
                    "装 pypdfium2 可提速约 2.5×)"
                )
            else:
                self.ctx.logger.error(
                    "[自检] PDF 引擎: FAIL (pypdfium2 与 pdfminer.six 都不可用，PDF 文件将无法解析)"
                )
        except Exception as e:  # noqa: BLE001
            self.ctx.logger.error("[自检] PDF 引擎: FAIL (%s)", e)

    # ─── embedding 封装 ──────────────────────────────────────────
    def _embed_mode(self) -> str:
        """向量模型依赖模式（v1.12.0）：'off' = 纯词法模式，其余一律按 'auto'。"""
        try:
            raw = str(self.config.reader.embed_mode or "auto").strip().lower()
        except Exception:  # noqa: BLE001
            return "auto"
        return "off" if raw == "off" else "auto"

    def _vector_enabled(self) -> bool:
        """是否允许调用 llm.embed（embed_mode=off 时全链路纯词法）。"""
        return self._embed_mode() != "off"

    async def _embed(self, texts: list[str], *, query_mode: bool = False) -> Any:
        """调用 MaiBot llm.embed，带自动重试（指数退避），最终失败返回空（上层抛可读错误）。

        v1.0.18：拆批后多批并发（embed_concurrency，默认 2）+ 批大小提到 64；
        max_concurrent 一并透传给 host 侧调度。任一批失败仍整单返回 {}（防残缺向量）。
        query_mode=True 时走查询分层：单次调用 + wait_for 超时，不重试（拥塞期不卡用户）。
        v1.12.0：embed_mode=off 时直接返回 {}，绝不发起 RPC（调用方本就跳过，这里兜底）。
        """
        if not self._vector_enabled():
            return {}
        batch_size = max(1, int(self.config.reader.embed_batch_size))
        if len(texts) <= batch_size:
            return await self._embed_once(texts, query_mode=query_mode)

        # 拆批
        batches = [texts[i : i + batch_size] for i in range(0, len(texts), batch_size)]
        total_batches = len(batches)
        concurrency = max(1, int(self.config.reader.embed_concurrency)) if not query_mode else 1

        if concurrency <= 1:
            # 串行路径（embed_concurrency=1 等价旧行为）
            results: list[Any] = []
            for idx, part in enumerate(batches):
                part_result = await self._embed_once(part, query_mode=query_mode)
                if part_result == {} or part_result is None:
                    self.ctx.logger.warning(
                        "embedding 拆批调用第 %d/%d 批失败，整单失败待重试", idx + 1, total_batches
                    )
                    return {}
                results.append(part_result)
                self.ctx.logger.info("embedding 拆批进度: %d/%d 批（%d 块）", idx + 1, total_batches, len(part))
            return self._merge_embed_results(results)

        # 并发路径：Semaphore 限流，return_exceptions 收集失败批
        sem = asyncio.Semaphore(concurrency)
        done_log: dict[int, str] = {}

        async def _run_one(idx: int, part: list[str]) -> Any:
            async with sem:
                return await self._embed_once(part, query_mode=query_mode)

        async def _guarded(idx: int, part: list[str]) -> tuple[int, Any]:
            try:
                r = await _run_one(idx, part)
                done_log[idx] = "ok"
                return (idx, r)
            except Exception as e:  # noqa: BLE001
                done_log[idx] = f"{type(e).__name__}: {e}"
                return (idx, {})

        gathered = await asyncio.gather(*(_guarded(i, b) for i, b in enumerate(batches)))
        gathered.sort(key=lambda x: x[0])  # 按原批序拼回，保证向量与文本对齐

        failed = [i for i, r in gathered if r == {} or r is None]
        if failed:
            self.ctx.logger.warning(
                "embedding 并发拆批 %d/%d 批失败（%s），整单失败待重试",
                len(failed), total_batches, ",".join(str(i + 1) for i in failed),
            )
            return {}
        for i in range(total_batches):
            self.ctx.logger.info("embedding 拆批进度: %d/%d 批（%d 块）", i + 1, total_batches, len(batches[i]))
        return self._merge_embed_results([r for _, r in gathered])

    def _merge_embed_results(self, results: list[Any]) -> Any:
        """把多批 embed 结果拼成一个与单批同构的结果。"""
        # 纯 list 形态：直接拼接
        if all(isinstance(r, list) for r in results):
            merged: list[Any] = []
            for r in results:
                merged.extend(r)
            return merged
        # dict 形态：兼容 results / embeddings 两种键
        if all(isinstance(r, dict) for r in results):
            merged_dict: dict[str, Any] = {}
            for key in ("results", "embeddings"):
                if all(key in r for r in results):
                    items: list[Any] = []
                    for r in results:
                        items.extend(r[key])
                    merged_dict[key] = items
            if merged_dict:
                return merged_dict
            # 单条形态（embedding 键）：每批只有 1 条时退化为列表语义不可行，直接取第一键拼接不了，
            # 保守返回第一批（调用方 _embed_query 只用于单条查询，不会走拆批路径）
            return results[0]
        return results[0]

    async def _embed_once(self, texts: list[str], *, query_mode: bool = False) -> Any:
        """单批 embed 调用 + 自动重试。

        v1.0.18 重试分层：
        - 入库（query_mode=False）：2 次尝试、退避 2s——入库走后台任务，可等；
        - 查询（query_mode=True）：单次调用 + wait_for(query_embed_timeout)——
          BLOCKING hook 卡在请求模型之前是用户感知延迟主因（旧行为最坏 ~96s），
          超时立即返回 {}，上层注入路径会降级到概要兜底。
        """
        if query_mode:
            timeout = float(self.config.reader.query_embed_timeout or 0)
            try:
                if timeout > 0:
                    return await asyncio.wait_for(self.ctx.llm.embed(texts=texts), timeout=timeout)
                return await self.ctx.llm.embed(texts=texts)
            except (asyncio.TimeoutError, Exception) as e:  # noqa: BLE001
                self._embedding_ok = False
                self._embedding_err = f"{type(e).__name__}: {e}"
                self.ctx.logger.warning("查询 embedding 失败（不重试，降级概要兜底）: %s", e)
                return {}

        last_err: Optional[Exception] = None
        for attempt in range(2):
            try:
                result = await self.ctx.llm.embed(texts=texts)
                self._embedding_ok = True
                self._embedding_err = ""
                return result
            except Exception as e:  # noqa: BLE001
                last_err = e
                self._embedding_ok = False
                self._embedding_err = f"{type(e).__name__}: {e}"
                if attempt < 1:  # 还有重试机会
                    delay = 2.0
                    self.ctx.logger.warning(
                        "embedding 调用失败（第 %d 次），%.0fs 后重试: %s",
                        attempt + 1,
                        delay,
                        e,
                    )
                    await asyncio.sleep(delay)
        self.ctx.logger.error("embedding 调用失败（已重试 1 次）: %s", last_err)
        return {}

    async def _embed_query(self, query: str) -> Optional[list[float]]:
        result = await self._embed([query], query_mode=True)
        if isinstance(result, dict):
            if isinstance(result.get("results"), list) and result["results"]:
                item = result["results"][0]
                if isinstance(item, dict) and "embedding" in item:
                    return list(item["embedding"])
            if result.get("embedding") is not None:
                return list(result["embedding"])
        if isinstance(result, list) and result:
            return list(result[0])
        return None

    # ─── 文件消息检测（双阶段 hook：before_process 拿原始段，after_process 兜底） ───
    @HookHandler("chat.receive.before_process", name="detect_file_early", mode=HookMode.OBSERVE, error_policy=ErrorPolicy.SKIP)
    async def on_file_message_early(self, **kwargs: Any) -> dict[str, Any]:
        """预处理阶段检测文件。

        官方事件管线：before_process 在 SessionMessage.process() 轻量转换**之前**触发，
        raw_message 可能仍是原始消息段（含 file 段的 url/base64/file_id）——
        after_process 阶段实测文件已被转换成 text 描述（raw=list[text(-)]），故加此 hook。
        """
        return await self._detect_file("before", **kwargs)

    @HookHandler("chat.receive.after_process", name="detect_file", mode=HookMode.OBSERVE, error_policy=ErrorPolicy.SKIP)
    async def on_file_message(self, **kwargs: Any) -> dict[str, Any]:
        """处理完成阶段检测文件（兜底：before_process 未提取到时再试一次）。"""
        return await self._detect_file("after", **kwargs)

    async def _detect_file(self, stage: str, **kwargs: Any) -> dict[str, Any]:
        """双阶段共用的文件检测逻辑；同文件 10 秒窗口去重防重复入库。"""
        message = kwargs.get("message")

        # 诊断：疑似文件消息必打（看清载荷），普通消息每阶段只打一次
        self._log_file_hook_diag(stage, kwargs, message)

        if not isinstance(message, dict) or not message:
            return {"action": "continue"}

        if not self.config.plugin.enabled:
            self.ctx.logger.info("[诊断] 插件已停用（plugin.enabled=false），跳过文件检测")
            return {"action": "continue"}

        # 群聊开关（兼容 message_info.group_id 平铺与 group_info 嵌套两种形态）
        # 群聊判定（兼容 message_info.group_id 平铺与 group_info 嵌套两种形态）。
        # v1.11.0：从「只在 enable_group 关闭时才需要算」提升为无条件计算——下面两个新行为
        # 都要用它：群聊是否向 Planner 公告已读入文件、私聊入库完成是否唤醒 Planner。
        mi = message.get("message_info") or {}
        gi = mi.get("group_info") if isinstance(mi, dict) else None
        is_group = bool(
            (isinstance(mi, dict) and mi.get("group_id"))
            or (isinstance(gi, dict) and (gi.get("group_id") or gi.get("group_name") or gi.get("group_all")))
            or kwargs.get("is_group")
        )
        if not self.config.reader.enable_group and is_group:
            return {"action": "continue"}

        # 提取文件段
        files = self._extract_files(message)
        if not files and self._looks_like_file(message):
            # 真机形态：适配器已把 file 段降级成 `[文件] xxx.docx，大小: 9547` 纯文本，
            # 本体只能拿 message_id 回头找 NapCat 要。
            # v1.0.19：防抖插件会把连续文件消息合并成一条，需解析全部 [文件] 行
            hints = self._parse_file_hints(message)
            if hints:
                mid = message.get("message_id")
                for hint in hints:
                    hint["napcat_message_id"] = mid
                # 留档：/file_status 里能看到最近一次文件消息的 message_id，便于核对 NapCat 回溯
                self._last_file_hint = {
                    "name": "、".join(h["name"] for h in hints[:5]) + ("…" if len(hints) > 5 else ""),
                    "size": hints[0]["size_hint"],
                    "mid": repr(mid),
                    "stage": stage,
                }
                files = hints
        if not files:
            return {"action": "continue"}

        session_id = str(self._pick_session_id(message, kwargs) or "default")
        conversation_id = str(kwargs.get("session_id") or session_id)
        stream_id = str(self._pick_stream_id(message, kwargs) or "")
        # v1.11.0：把群聊标志留在会话上，供公告与入库唤醒复用（见 _session_is_group 注释）
        self._session_is_group[session_id] = is_group
        if len(self._session_is_group) > 256:
            # 只留 store 里还活着的会话，防止长期运行后这张表无限增长
            live_sids = {sid for (sid, _cid) in self._store._sessions}
            self._session_is_group = {
                k: v for k, v in self._session_is_group.items() if k in live_sids
            }

        # 去重：同一 session 同一文件 10 秒内只处理一次
        # （before/after 双 hook 各看到一次；同群同一文件还会以「真实 file 段 + 群文件上传通知」
        #   两条消息出现，也必须合并成一次）
        now = time.time()
        to_handle: list[dict[str, Any]] = []
        for fdata in files:
            # v1.3.8：优先按 file_id 去重。真机 11-03 15:21 事故：真实 file 段的 name 是占位符
            # 「附件」，而 `[事件-群文件上传]` 通知带真名「奶蛙学 必修第一册.pdf」——按 name
            # 去重时两者不同名，双双通过，于是同一个 19MB PDF 被解析两遍、embedding 两遍、
            # 群里连收两条「已读取《…》」。file_id 才是同一文件的稳定标识。
            ident = str(fdata.get("file_id") or "").strip() or str(fdata.get("name", ""))
            key = f"{session_id}:{ident}"
            last = self._recent_file_keys.get(key, 0.0)
            if now - last < 10.0:
                continue
            # v1.10.0：大小 + 短窗口去重（真机 11-26 00:36 日志：同一 2.2MB png 被下载两遍）。
            # 群文件上传会产出两条**独立消息**：一条真实 file 段（占位名「附件」、file_id=A），
            # 一条 `[事件-群文件上传]` 通知（真名 x.png、file_id=B）。两者 file_id 不同，
            # 上面按 id 的去重必然漏；而 `_file_identity` 的 (name,size) 兜底也因名字不同而失效。
            # 唯一在**下载前**就能对齐的稳定线索是精确字节数：同一 session 内若已有同 size
            # 文件在 3 秒窗口内登记过，视为同一文件，跳过。（不同文件碰巧同字节数的概率极低，
            # 且窗口远小于正常连发间隔，即使误合并也只损失一次解析、不会丢内容。）
            size_key = ""
            try:
                size_val = int(fdata.get("size_hint") or 0)
            except (TypeError, ValueError):
                size_val = 0
            if size_val > 0:
                size_key = f"{session_id}|sz:{size_val}"
                prev = self._recent_size_keys.get(size_key)
                if prev is not None and now - prev[0] < 3.0:
                    # 名字更完整的一方（有扩展名）回填给先到者：先到的常是占位名「附件」，
                    # 后到的 `[事件-群文件上传]` 通知才带真名。这样保住真名再合并下载。
                    prev_fdata = prev[1]
                    my_ext = get_extension(str(fdata.get("name", "")))
                    prev_ext = get_extension(str(prev_fdata.get("name", "")))
                    if my_ext and not prev_ext:
                        prev_fdata["name"] = str(fdata.get("name", ""))
                        self.ctx.logger.info(
                            "同源文件真名回填: %r（%.1fs 前同 size 消息的占位名已被替换）",
                            fdata.get("name"), now - prev[0],
                        )
                    self.ctx.logger.info(
                        "文件 %s 与 %.1fs 内同大小的另一条消息同源（%d 字节），合并为一次处理",
                        str(fdata.get("name", "")), now - prev[0], size_val,
                    )
                    continue
                self._recent_size_keys[size_key] = (now, fdata)
            self._recent_file_keys[key] = now
            to_handle.append(fdata)
        # 顺带清理过期键
        if len(self._recent_file_keys) > 64:
            self._recent_file_keys = {k: v for k, v in self._recent_file_keys.items() if now - v < 60.0}
        if len(self._recent_size_keys) > 64:
            self._recent_size_keys = {k: v for k, v in self._recent_size_keys.items() if now - v[0] < 60.0}

        # v1.7.0：适配器解析文件 URL 需要 user_id / group_id 上下文，先补给每个 fdata
        msg_ctx = self._message_context(message, kwargs)
        # 后台处理，不阻塞聊天主流程（runtime-gotchas 5.3）
        for fdata in to_handle:
            for key, value in msg_ctx.items():
                if value and not fdata.get(key):
                    fdata[key] = value
            self._spawn_bg(self._handle_file(session_id, conversation_id, stream_id, fdata))
        return {"action": "continue"}

    def _looks_like_file(self, message: dict[str, Any]) -> bool:
        """轻量判断：该消息是否疑似文件消息（不做内容提取，只判标记与段类型）。

        v1.9.1：video 段与 `[视频]` 降级文本同样算文件消息（真机 11-19 21:14：
        QQ 视频消息全程零 hook 诊断，就是这里只认 file/[文件] 漏掉的）。
        """
        plain = str(message.get("processed_plain_text") or "")
        text = str(message.get("text") or "")
        if "[文件]" in plain or "[文件]" in text or "[视频]" in plain or "[视频]" in text:
            return True
        segs = message.get("raw_message")
        if isinstance(segs, list):
            for s in segs:
                if isinstance(s, dict) and str(s.get("type", "")).lower() in ("file", "attachment", "video"):
                    return True
        return False

    def _parse_file_hints(self, message: dict[str, Any]) -> list[dict[str, Any]]:
        """从降级文本里解析全部文件（v1.0.19）：防抖插件会把连续多条文件消息合并成一条，
        文本里出现多行 `[文件] xxx，大小: N，链接: https://...`——必须逐行解析，漏一行丢一个文件。

        单行形态（v1.0.8 既有）：
        - 私聊：`[文件] 文章.docx，大小: 9547`
        - 群聊：`[文件] 文章.docx，大小: 9547，链接: https://tjc-download.ftn.qq.com/...`

        v1.9.1 新增视频形态（真机 11-19 21:14，QQ video 段降级文本）：
        - `[视频] 文件: 7a76…db9e3.mp4，大小: 3977255`（名字前带 `文件:` 前缀）
        - `[视频] xxx.mp4，大小: N`（无前缀形态同样兼容）

        返回 [{"name", "size_hint", "url"?}, ...]；一行解析不出则跳过该行。
        """
        plain = str(message.get("processed_plain_text") or "") or str(message.get("text") or "")
        if "[文件]" not in plain and "[视频]" not in plain:
            return []
        hints: list[dict[str, Any]] = []
        # 逐行解析：链接可能含逗号，先按行切分再在行内摘 URL
        for line in plain.splitlines():
            line = line.strip()
            if "[文件]" not in line and "[视频]" not in line:
                continue
            url_m = _RE_HINT_URL.search(line)
            url = url_m.group(1).rstrip("，,。") if url_m else ""
            # 去掉链接尾巴再匹配文件名，避免长 URL 被吞进 name
            name_part = line[: url_m.start()] if url_m else line
            m = _RE_HINT_NAME.search(name_part)
            if not m:
                continue
            name = m.group("name").strip()
            if not name:
                continue
            size_raw = m.group("size")
            hint: dict[str, Any] = {"name": name, "size_hint": int(size_raw) if size_raw else 0}
            if url:
                hint["url"] = url
            hints.append(hint)
        return hints

    def _parse_file_hint(self, message: dict[str, Any]) -> Optional[dict[str, Any]]:
        """单文件形态兼容入口（v1.0.8 版语义，内部走 _parse_file_hints）。"""
        hints = self._parse_file_hints(message)
        return hints[0] if hints else None

    def _log_file_hook_diag(self, stage: str, kwargs: dict[str, Any], message: Any) -> None:
        """诊断载荷结构。

        策略（v1.0.5）：
        - 疑似文件消息：每阶段最多打 5 条完整段结构——排障靠的就是这些行，
          不能让第一条普通文本消息把一次性标志消耗掉（v1.0.4 踩过）。
        - 普通消息：每阶段只打一行，防刷屏。
        """
        if not isinstance(message, dict) or not message:
            flag = f"_file_diag_logged_{stage}"
            if getattr(self, flag, False):
                return
            setattr(self, flag, True)
            self.ctx.logger.info(
                "[诊断] file hook[%s] 载荷非 dict: message_type=%s kwargs_keys=%s",
                stage,
                type(message).__name__,
                sorted(kwargs.keys()),
            )
            return
        looks_file = self._looks_like_file(message)
        if looks_file:
            cnt_attr = f"_file_diag_file_count_{stage}"
            cnt = int(getattr(self, cnt_attr, 0))
            if cnt >= 5:
                return
            setattr(self, cnt_attr, cnt + 1)
            tag = "FILE"
        else:
            flag = f"_file_diag_logged_{stage}"
            if getattr(self, flag, False):
                return
            setattr(self, flag, True)
            tag = "msg"
        self._log_diag_detail(stage, tag, kwargs, message)

    def _log_diag_detail(self, stage: str, tag: str, kwargs: dict[str, Any], message: dict[str, Any]) -> None:
        """打印单条诊断：载荷键结构 + raw_message 段细节 + 纯文本预览。"""
        try:
            mi = message.get("message_info")
            raw = message.get("raw_message")
            raw_desc = self._describe_raw(raw)
            plain = str(message.get("processed_plain_text") or "")
            self.ctx.logger.info(
                "[诊断] file hook[%s][%s] 触发: kwargs_keys=%s message_keys=%s message_info_keys=%s mid=%s raw=%s plain=%s",
                stage,
                tag,
                sorted(kwargs.keys()),
                sorted(message.keys()),
                sorted(mi.keys()) if isinstance(mi, dict) else "-",
                repr(message.get("message_id")),
                raw_desc,
                repr(plain[:80]),
            )
        except Exception:  # noqa: BLE001
            pass

    def _describe_raw(self, raw: Any) -> str:
        """描述 raw_message 结构：list → 各段 type + data 摘要（data 非 dict 时打印值与类型）。"""
        if isinstance(raw, list):
            descs = []
            for s in raw[:8]:
                if not isinstance(s, dict):
                    descs.append(f"{type(s).__name__}={str(s)[:40]!r}")
                    continue
                data = s.get("data")
                if isinstance(data, dict):
                    detail = "|".join(sorted(data.keys()))
                elif data is None:
                    detail = "-"
                else:
                    # data 为非 dict（如纯字符串）：打印类型与值，便于看清 text 段到底存了什么
                    detail = f"{type(data).__name__}={str(data)[:60]!r}"
                descs.append(f"{s.get('type')}({detail})")
            return f"list[{', '.join(descs)}]"
        if isinstance(raw, dict):
            return f"dict keys={sorted(raw.keys())}"
        return type(raw).__name__

    def _extract_files(self, message: dict[str, Any]) -> list[dict[str, Any]]:
        """从消息里找出文件段，返回 [{name, bytes|path|url}, ...]。

        兼容多种结构：
        - segments / message_chain / content / message 列表里的 {"type": "file", ...}
        - OneBot 风格 {"type": "file", "data": {...}}（napcat 等适配器）
        - raw_message 里嵌套的 file / attachment / files
        - raw_message.message 数组（OneBot 原始事件）

        v1.9.1：video 段同样提取（QQ「视频」消息；data 里通常是 file=文件名 + url，
        或仅 file/file_id——后者交给取字节层的适配器 get_msg 回溯）。
        """
        found: list[dict[str, Any]] = []

        def _scan_segments(segs: Any) -> None:
            if not isinstance(segs, list):
                return
            for seg in segs:
                if not isinstance(seg, dict):
                    continue
                stype = str(seg.get("type", "")).lower()
                if stype in ("file", "attachment", "video"):
                    # OneBot 风格：实际字段嵌在 data 里
                    payload = seg.get("data") if isinstance(seg.get("data"), dict) else seg
                    fdata = self._seg_to_file(payload)
                    if fdata:
                        found.append(fdata)
                    else:
                        self.ctx.logger.warning(
                            "文件段无法提取内容: payload_keys=%s", sorted(payload.keys())
                        )

        # 1) 消息级段列表
        for key in ("segments", "message_chain", "content", "message"):
            _scan_segments(message.get(key))

        # 2) raw_message：list（napcat 真机形态：消息段数组）或 dict（嵌套容器）
        raw = message.get("raw_message")
        if isinstance(raw, list):
            # 真机确认：raw_message 本身就是 [{"type": "file", "data": {...}}, ...] 段数组
            _scan_segments(raw)
        elif isinstance(raw, dict):
            for key in ("file", "attachment", "files"):
                val = raw.get(key)
                if isinstance(val, dict):
                    fdata = self._seg_to_file(val)
                    if fdata:
                        found.append(fdata)
                else:
                    _scan_segments(val)
            # OneBot 原始事件：message 数组
            if isinstance(raw.get("message"), list):
                _scan_segments(raw["message"])
        return found

    def _seg_to_file(self, seg: dict[str, Any]) -> Optional[dict[str, Any]]:
        """从单个文件段提取 name + 内容（base64 / 本地路径 / URL）。

        兼容字段名：name / file_name / filename / file / file_id / title；
        内容：base64 / data / content_base64 / url / file_url / path / file_path / local_path。
        OneBot 的 data.file 可能是 URL、本地缓存路径或纯文件名，按形态分发。
        """
        raw_file = str(seg.get("file") or "")
        name = (
            seg.get("name")
            or seg.get("file_name")
            or seg.get("filename")
            or seg.get("title")
            or Path(raw_file).name  # OneBot data.file 常带路径，取文件名
            or seg.get("file_id")
            or "unnamed_file"
        )
        content_b64 = seg.get("base64") or seg.get("content_base64")
        url = seg.get("url") or seg.get("file_url")
        path = seg.get("path") or seg.get("file_path") or seg.get("local_path") or seg.get("tmp_path")

        # OneBot data.file 形态分发：URL / 本地路径 / 纯文件名
        if raw_file:
            if raw_file.startswith(("http://", "https://")) and not url:
                url = raw_file
            elif not path and Path(raw_file).exists():
                path = raw_file

        if content_b64:
            try:
                raw_bytes = base64.b64decode(content_b64)
                return {"name": str(name), "bytes": raw_bytes}
            except Exception:  # noqa: BLE001
                pass
        if path and Path(str(path)).exists():
            return {"name": str(name), "path": str(path)}
        if url:
            return {"name": str(name), "url": str(url)}
        # v1.3.2：结构化 file 段（SnowLuma Adapter v1.1.10+）只有 file_id/name/size/busid，
        # **没有任何内容字段**。旧版在这里返回 None，整段被丢弃并打 warning，只能退到
        # `[文件]` 文本 → `get_msg` 回溯：多一次 RPC，且定位依赖 size 消歧（同名同大小就串档）。
        # 直接把 file_id 交出去，`_handle_file` 用 `get_file` 一步就能取到本地路径。
        file_id = seg.get("file_id") or seg.get("id")
        if file_id:
            try:
                size_hint = int(str(seg.get("size") or seg.get("file_size") or 0).strip())
            except (TypeError, ValueError):
                size_hint = 0
            try:
                busid = int(str(seg.get("busid") or 0).strip())
            except (TypeError, ValueError):
                busid = 0
            return {"name": str(name), "file_id": str(file_id), "busid": busid, "size_hint": size_hint}
        # 无可用内容
        return None

    @staticmethod
    def _message_context(message: dict[str, Any], kwargs: dict[str, Any]) -> dict[str, Any]:
        """提取适配器解析文件所需的会话上下文（user_id / group_id / platform）。

        v1.7.0：只在语义明确的来源里找——kwargs 顶层、message_info 平铺、
        user_info / group_info 嵌套。**不用裸 `id` 兜底**（message_info.id 可能是
        消息/会话 ID，误当 user_id 会让适配器解析到别人的文件）。
        """
        mi = message.get("message_info") or {}
        if not isinstance(mi, dict):
            mi = {}
        ui = mi.get("user_info") if isinstance(mi.get("user_info"), dict) else {}
        gi = mi.get("group_info") if isinstance(mi.get("group_info"), dict) else {}

        def _first(sources: tuple[dict[str, Any], ...], keys: tuple[str, ...]) -> str:
            for src in sources:
                for key in keys:
                    value = src.get(key)
                    if value not in (None, "", 0):
                        return str(value)
            return ""

        user_id = _first((kwargs, mi, ui), ("user_id", "sender_id", "qq", "user_openid"))
        group_id = _first((kwargs, mi, gi), ("group_id", "group_all"))
        return {
            "user_id": user_id,
            "group_id": group_id,
            "platform": str(mi.get("platform") or message.get("platform") or "qq"),
        }

    @staticmethod
    def _pick_url_from_response(payload: Any) -> Optional[str]:
        """从适配器 API 响应里取下载 URL。

        v1.7.0：优先明确路径 `data.url`（OneBot 标准形态），其次顶层 `url`；
        都没有才递归兜底（兼容多层包裹），避免「取第一个 http URL」在多 URL
        响应里拿错（如预览链接排在下载链接前面）。
        """
        if isinstance(payload, dict):
            data = payload.get("data")
            if isinstance(data, dict):
                candidate = data.get("url")
                if isinstance(candidate, str) and candidate.startswith(("http://", "https://")):
                    return candidate
            candidate = payload.get("url")
            if isinstance(candidate, str) and candidate.startswith(("http://", "https://")):
                return candidate

        def _walk(node: Any, depth: int) -> Optional[str]:
            if depth > 5:
                return None
            if isinstance(node, dict):
                for value in node.values():
                    found = _walk(value, depth + 1)
                    if found:
                        return found
            elif isinstance(node, list):
                for item in node:
                    found = _walk(item, depth + 1)
                    if found:
                        return found
            elif isinstance(node, str) and node.startswith(("http://", "https://")):
                return node
            return None

        return _walk(payload, 0)

    async def _resolve_via_snowluma(self, fdata: dict[str, Any]) -> Optional[str]:
        """通过 SnowLuma 适配器 public API 把 file_id 换成短期下载 URL（v1.7.0）。

        私聊 get_private_file_url(file_id, user_id)；群聊
        get_group_file_url(file_id, group_id[, busid])。全程走 MaiBot 插件 RPC，
        不需要 NapCat OneBot HTTP 服务。任何失败返回 None，由调用方回退旧路径。
        """
        cfg = self.config.snowluma
        if not cfg.enabled:
            return None
        file_id = str(fdata.get("file_id") or "").strip()
        if not file_id:
            return None

        def _numeric(value: Any) -> Any:
            """QQ 的 user_id/group_id 是数字，按适配器内部约定转成 int。"""
            text = str(value or "").strip()
            return int(text) if text.isdigit() else text

        group_id = str(fdata.get("group_id") or "").strip()
        params: dict[str, Any] = {"file_id": file_id}
        if group_id:
            params["group_id"] = _numeric(group_id)
            try:
                busid = int(fdata.get("busid") or 0)
            except (TypeError, ValueError):
                busid = 0
            # busid=0 必须省略：适配器 v1.1.10 修复，传 0 会导致 SnowLuma 参数错误
            if busid > 0:
                params["busid"] = busid
            api_name = cfg.group_file_url_api
        else:
            user_id = str(fdata.get("user_id") or "").strip()
            if not user_id:
                self.ctx.logger.warning("[snowluma] 私聊文件缺少 user_id，无法解析下载 URL")
                return None
            params["user_id"] = _numeric(user_id)
            api_name = cfg.private_file_url_api
        try:
            response = await self.ctx.api.call(api_name, params=params)
        except Exception as exc:  # noqa: BLE001
            # 能力未声明（E_CAPABILITY_DENIED）/ RPC 异常 / 适配器动作失败都走这里
            self.ctx.logger.warning("[snowluma] %s 调用失败: %s", api_name, exc)
            return None
        url = self._pick_url_from_response(response)
        if not url:
            self.ctx.logger.warning("[snowluma] %s 未返回下载 URL（file_id=%s）", api_name, file_id)
            return None
        self.ctx.logger.info("[snowluma] 文件下载 URL 解析成功: api=%s", api_name)
        return url

    async def _get_msg_via_adapter(self, message_id: Any) -> Optional[dict[str, Any]]:
        """经适配器 RPC 回溯原始 OneBot 事件（v1.9.1）。

        QQ「视频」消息（video 段）被适配器降级成 `[视频] 文件: xxx.mp4，大小: N`
        纯文本，没有 file_id——`get_private_file_url` 那类文件 API 用不上，只能拿
        message_id 回头调 OneBot `get_msg` 取原始 video 段（真机 11-19 21:14 教训）。

        走通用 action 入口 `adapter.napcat.action.call_data`（官方文档 04 §8）：
        - 只取响应 data，返回 get_msg 的原始 dict；
        - 不做 message_id 正整数规范化（强类型 message.get_msg 会拒负数 ID，
          而 QQ message_id 是带符号 int32，负数合法）。

        任何失败（能力被拒抛异常 / 执行失败返回错误字典 / 无 data）返回 None，
        由调用方回退 NapCat HTTP 兜底。不依赖 napcat.enabled。
        """
        api_name = str(self.config.snowluma.msg_backtrack_api or "").strip()
        if not api_name or message_id in (None, ""):
            return None
        try:
            response = await self.ctx.api.call(
                api_name, action_name="get_msg", params={"message_id": message_id}
            )
        except Exception as exc:  # noqa: BLE001
            self.ctx.logger.warning("[snowluma] get_msg 回溯调用失败: %s", exc)
            return None
        if not isinstance(response, dict):
            return None
        # Host 层失败（解析失败/目标插件异常/超时）返回 {"success": False, ...}
        if response.get("success") is False:
            self.ctx.logger.warning(
                "[snowluma] get_msg 回溯失败: %s", response.get("error") or response.get("wording") or "-"
            )
            return None
        # call_data 已剥到 data；兼容个别形态仍带 OneBot 外壳 {status, retcode, data}
        data = response.get("data") if isinstance(response.get("data"), dict) else response
        if not isinstance(data, dict) or not data:
            return None
        if "message" not in data and not (isinstance(data.get("data"), dict) and "message" in data["data"]):
            self.ctx.logger.warning(
                "[snowluma] get_msg 回溯无 message 段: keys=%s", sorted(data.keys())
            )
            return None
        self.ctx.logger.info("[snowluma] get_msg 回溯成功: message_id=%r", message_id)
        return data

    def _extract_from_msg_data(self, msg_data: dict[str, Any], name: str, size_hint: int) -> tuple[Optional[bytes], Optional[str], Optional[str]]:
        """从 get_msg 原始事件里取文件内容（file/video 段通用，v1.9.1 抽出共用）。

        返回 (bytes, path, url)：段内 base64 → bytes；本地路径 → path；
        http(s) URL → url（video 段常态）。三者皆无返回 (None, None, None)。
        """
        segs = self._pick_onebot_file_segs(msg_data)
        file_seg, match_mode = self._match_file_seg(segs, name, size_hint)
        if file_seg is None:
            return None, None, None
        log_fn = self.ctx.logger.info if match_mode in ("name", "size") else self.ctx.logger.warning
        log_fn("[回溯] 文件段匹配: name=%s mode=%s segs=%d", name, match_mode, len(segs))
        b64 = file_seg.get("base64")
        if b64:
            try:
                return base64.b64decode(b64), None, None
            except Exception as e:  # noqa: BLE001
                self.ctx.logger.error("[回溯] base64 解码失败: %s", e)
        for key in ("path", "file_path", "file"):
            val = file_seg.get(key)
            if val and Path(str(val)).exists():
                return None, str(val), None
        for key in ("url", "file"):
            val = str(file_seg.get(key) or "")
            if val.startswith(("http://", "https://")):
                return None, None, val
        return None, None, None

    def _pick_session_id(self, message: dict[str, Any], kwargs: dict[str, Any]) -> str:
        for key in ("session_id", "user_id", "sender_id", "user_openid"):
            if kwargs.get(key):
                return str(kwargs[key])
        # 真机形态：message 顶层 session_id（napcat，与 before_model_request 的 session 一致）
        if message.get("session_id"):
            return str(message["session_id"])
        mi = message.get("message_info") or {}
        if not isinstance(mi, dict):
            return ""
        # 真机形态：user_info / group_info 嵌套
        ui = mi.get("user_info")
        if isinstance(ui, dict):
            for key in ("user_id", "id", "qq", "user_openid"):
                if ui.get(key):
                    return str(ui[key])
        gi = mi.get("group_info")
        if isinstance(gi, dict):
            for key in ("group_id", "id", "group_all"):
                if gi.get(key):
                    return str(gi[key])
        for key in ("user_id", "sender_id", "user_openid", "group_id"):
            if mi.get(key):
                return str(mi[key])
        return ""

    def _pick_stream_id(self, message: dict[str, Any], kwargs: dict[str, Any]) -> str:
        for key in ("stream_id", "chat_id", "session_id", "stream"):
            if kwargs.get(key):
                return str(kwargs[key])
        # 真机形态：message 顶层 session_id（napcat，回执发送目标）
        if message.get("session_id"):
            return str(message["session_id"])
        mi = message.get("message_info") or {}
        if isinstance(mi, dict):
            for key in ("stream_id", "chat_id", "group_id"):
                if mi.get(key):
                    return str(mi[key])
            gi = mi.get("group_info")
            if isinstance(gi, dict):
                for key in ("group_id", "id"):
                    if gi.get(key):
                        return str(gi[key])
        return ""

    def _get_vs(self, session_id: str, conversation_id: str) -> Any:
        """按当前配置取（或建）会话向量库。

        v1.3.8：单独抽出来，让调用方能把「创建」推迟到真正要写数据的那一刻。
        旧版在 `_handle_file` **开头**就 get_or_create，于是解析期间 store 里挂着一个
        空 VectorStore；清理循环（cleanup_interval=5min）看到 `not vs.files` 就 drop，
        之后 `add_file` 写进的是脱管对象 —— 真机 11-03 15:21 的 19MB PDF 正是如此：
        解析跑了 26 分钟，日志打「已入库 182 块」，`search_file` 却报「没有已入库的文件」。
        """
        return self._store.get_or_create(
            session_id,
            conversation_id,
            self._embed,
            self.config.reader.chunk_size,
            self.config.reader.chunk_overlap,
            self.config.reader.retrieve_top_k,
            chunk_merge=bool(fr_consts.CHUNK_MERGE_ENABLED),
            retrieve_use_matrix=bool(fr_consts.RETRIEVE_USE_MATRIX),
            lexical_max_tokens=int(fr_consts.LEXICAL_MAX_TOKENS),
            lexical_max_postings=int(fr_consts.LEXICAL_MAX_POSTINGS),
        )

    def _reassert_vs(self, session_id: str, conversation_id: str, vs: Any) -> None:
        """入库完成后确保这个 VectorStore 仍挂在 store 上（v1.3.8 兜底）。

        正常路径下 `_get_vs` 就在 add 之前调用、且有 `_inflight` 保护，不会脱管；
        但 on_unload/重载期间仍可能出现「写入成功、store 已换新」。此时把已含文件的
        实例挂回去，比让用户重发一遍 26 分钟的解析要划算。
        """
        key = self._store.key(session_id, conversation_id)
        current = self._store._sessions.get(key)
        if current is vs:
            return
        if current is not None and getattr(current, "files", None):
            # 已被别的任务写了更新的实例，不覆盖
            return
        self._store._sessions[key] = vs
        self.ctx.logger.warning(
            "[v1.3.8] 会话 %s 的向量库在入库期间被回收，已挂回（文件 %d 个）",
            session_id, len(getattr(vs, "files", {}) or {}),
        )

    # ─── v1.4.0：重复处理去重 ────────────────────────────────────
    @staticmethod
    def _file_identity(session_id: str, conversation_id: str, fdata: dict[str, Any]) -> str:
        """稳定文件身份（v1.4.0）：file_id > url > (name, size)。

        真机 11-03 15:21 的双触发里，两条消息的 `name` 一个叫「附件」（占位符）、
        一个叫「奶蛙学 必修第一册.pdf」（真名），按名字去重永远漏；file_id 才是稳定标识。

        v1.4.0：键里带 `conversation_id`——同一 session 下不同对话各有独立向量库，
        若只按 session 去重，两处同时发同一文件会让其中一个库永远收不到文件。
        """
        scope = f"{session_id}|{conversation_id}"
        fid = str(fdata.get("file_id") or "").strip()
        if fid:
            return f"{scope}|id:{fid}"
        url = str(fdata.get("url") or "").strip()
        if url:
            return f"{scope}|url:{url}"
        name = str(fdata.get("name") or "").strip()
        size = fdata.get("size_hint") or fdata.get("size") or 0
        return f"{scope}|nm:{name}|{size}"

    def _claim_inflight_file(self, key: str, name: str) -> bool:
        """登记「正在处理」；已有同身份任务在跑则返回 False（本次直接放弃）。

        与 `_recent_file_keys` 的区别：那个是 check-then-act（两个 hook 同时进来会
        双双通过，于是同一 19MB PDF 被解析两遍、embedding 两遍）；这里"检查 + 登记"
        在同一段同步代码里完成，中间没有 await，不会被切换打断。
        """
        current = asyncio.current_task()
        if current is None:
            # 非任务上下文（单测直调等）：没有可复用的"并发主体"，不做登记也不拦
            return True
        holder = self._file_inflight.get(key)
        if holder is not None and holder is not current and not holder.done():
            self.ctx.logger.info("文件 %s 正在处理中（重复触发），本次直接复用", name)
            return False
        self._file_inflight[key] = current
        return True

    def _release_inflight_file(self, keys: list[str]) -> None:
        """释放登记（只撤销自己名下的，避免误删后到任务的新登记）。"""
        current = asyncio.current_task()
        if current is None:
            return
        for key in keys:
            if self._file_inflight.get(key) is current:
                self._file_inflight.pop(key, None)

    def _prune_hash_index(self, limit: int = 512) -> None:
        """裁剪重发缓存（v1.4.0）：先删指向「已不在库」文件的键，仍超量则按插入序淘汰。"""
        if not self._hash_index:
            return
        alive: set[str] = set()
        for vs in self._store._sessions.values():
            alive.update(vs.files.keys())
        for key in [k for k, v in self._hash_index.items() if v not in alive]:
            self._hash_index.pop(key, None)
        while len(self._hash_index) > limit:
            self._hash_index.pop(next(iter(self._hash_index)), None)

    def _log_file_timing(
        self,
        name: str,
        size_mb: float,
        t_fetch: float,
        t_parse: float,
        timing: dict[str, float],
        chunks: int,
    ) -> None:
        """A0：一条可归因的分段耗时日志（真机 26min 空窗的定位地基）。"""
        self.ctx.logger.info(
            "文件处理耗时 %s：取字节=%.2fs 解析=%.2fs 分块=%.2fs embedding=%.2fs 词法索引=%.2fs"
            "（词法构建=%.2fs 矩阵=%.2fs） 合计=%.2fs（%d 块 / %.1fMB）",
            name,
            t_fetch,
            t_parse,
            timing.get("chunk", 0.0),
            timing.get("embed", 0.0),
            timing.get("index", 0.0),
            timing.get("lexical", 0.0),
            timing.get("matrix", 0.0),
            t_fetch + t_parse + timing.get("total", 0.0),
            chunks,
            size_mb,
        )

    async def _handle_file(self, session_id: str, conversation_id: str, stream_id: str, fdata: dict[str, Any]) -> None:
        """后台：写临时文件 → 解析 → 向量化 → 落库 → 回执。

        embedding 失败（真机 14:27 日志：服务拥塞持续超 6s 退避窗口）时：
        已解析文本放入后台重试队列，由 _retry_loop 定时重试入库，对用户透明。
        """
        name = str(fdata.get("name", "unnamed_file"))
        # v1.4.0：先做 in-flight 去重登记（在下载/解析之前），重复触发的第二个任务在这里就退出
        claimed: list[str] = []
        primary_key = self._file_identity(session_id, conversation_id, fdata)
        if not self._claim_inflight_file(primary_key, name):
            return
        claimed.append(primary_key)
        # v1.4.0：分段耗时（A0）——取字节 / 解析 / 分块 / embedding / 词法索引
        t_begin = time.perf_counter()
        t_fetch = 0.0
        t_parse = 0.0
        timing: dict[str, float] = {}
        parse_notes: list[str] = []
        size_mb = 0.0
        # v1.3.8：先把会话键登记为 in-flight，清理循环会跳过它（见 _cleanup_once）；
        # 向量库推迟到 add 之前才创建（_get_vs），彻底消除「解析期间挂着空壳」的窗口。
        inflight_key = self._store.key(session_id, conversation_id)
        self._inflight[inflight_key] = self._inflight.get(inflight_key, 0) + 1
        # v1.3.9：登记「正在解析」状态，供 Planner 公告使用；name 可能在 napcat 回填后变真名，
        # 所以持有 record 引用、就地更新（公告读到的是当时最新的名字）。
        self._parse_seq += 1
        parse_token = self._parse_seq
        parse_record: dict[str, Any] = {
            "session_id": session_id,
            "name": name,
            "started_at": time.time(),
        }
        self._parsing[parse_token] = parse_record
        tmp_path: Optional[str] = None
        queued_for_retry = False  # 入队后临时文件归重试包持有，finally 不再删
        temp_bytes = 0
        pending_held = False
        active_held = False
        started_at = time.time()  # v1.3.0：大文件回执要用到处理耗时
        napcat_path: Optional[str] = None  # v1.3.1：NapCat 命中的真实路径，用于回填文件名
        # 大小上限提前算好：下载路径在下载前/下载中就要用它做预检（v1.1.0）
        max_bytes = self.config.reader.max_file_size * 1024 * 1024
        try:
            # v1.6.0：先受队列上限约束；队列满时保留现有文件、拒绝新任务。
            try:
                await asyncio.wait_for(self._pending_sem.acquire(), timeout=0.05)
                pending_held = True
            except asyncio.TimeoutError:
                self._load_metrics["rejected_queue"] += 1
                await self._reply_error(
                    stream_id,
                    f"⚠️ 文件「{name}」暂未接收：当前处理队列已满"
                    f"（上限 {self.config.reader.pending_file_limit}），请稍后重发。",
                    reason="queue_full",
                    session_id=session_id,
                    file_name=name,
                )
                return
            self._load_metrics["accepted"] += 1

            # v1.7.0：结构化 file 段自带 size 时先预检——超大附件直接拒绝，
            # 不再为它走一轮 SL/NapCat 回溯，也避免报出误导性的「未返回文件内容」。
            try:
                size_hint = int(fdata.get("size_hint") or 0)
            except (TypeError, ValueError):
                size_hint = 0
            if size_hint > max_bytes:
                raise _DownloadTooLargeError(size_hint)

            # 先落盘释放原始字节，再等活跃槽；排队任务只持有临时文件路径，
            # 不把最多 3 份 20MB 的 bytes 一直悬在任务帧里。
            tmp_path, napcat_path, _size, digest = await self._acquire_source(fdata, name, max_bytes)
            temp_bytes = int(_size)
            self._retry_disk_bytes += temp_bytes
            disk_budget = max(0, int(self.config.reader.retry_disk_budget_mb or 0)) * 1024 * 1024
            if disk_budget and self._retry_disk_bytes > disk_budget:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
                tmp_path = None
                self._retry_disk_bytes = max(0, self._retry_disk_bytes - temp_bytes)
                temp_bytes = 0
                await self._reply_error(
                    stream_id,
                    f"⚠️ 文件「{name}」暂未接收：临时文件磁盘已用满"
                    f"（上限 {self.config.reader.retry_disk_budget_mb}MB），请稍后重发。",
                    reason="temp_disk_full",
                    session_id=session_id,
                    file_name=name,
                )
                return
            # 活跃槽串行化解析/embedding/索引构建，避免多文件峰值叠加。
            await self._active_sem.acquire()
            active_held = True
            t_fetch = time.perf_counter() - t_begin
            size_mb = _size / 1024 / 1024

            # v1.4.0：拿到真实路径后做一次强身份校验。两条触发消息可能一条带 file_id、
            # 一条是降级文本（身份键不同），但最终落到同一个 NapCat 缓存文件——
            # 以规范化路径为键，能拦住"身份键不同、物理文件相同"的重复解析。
            if napcat_path:
                strong_key = f"{session_id}|{conversation_id}|path:{os.path.normcase(str(napcat_path))}"
                if not self._claim_inflight_file(strong_key, name):
                    return
                claimed.append(strong_key)

            # v1.4.0：会话内重发缓存（D5：会话内 + 不持久化）。哈希在落盘时同步算好，
            # 不再对整份原始字节二次扫描。
            cache_key = (session_id, conversation_id, digest)
            cached_name = self._hash_index.get(cache_key)
            if cached_name:
                vs_cached = self._store.get(session_id, conversation_id)
                if vs_cached is not None and cached_name in vs_cached.files:
                    vs_cached.touch_files([cached_name])
                    self.ctx.logger.info(
                        "文件 %s 与已入库的《%s》内容相同（sha256=%s…），直接复用，跳过解析与向量化",
                        name, cached_name, digest[:12],
                    )
                    if not bool(self.config.reader.silent_success):
                        await self._reply(stream_id, f"📄 已读取过《{cached_name}》，直接复用（未重复向量化）。")
                    return
                # 文件已被清理/清空：缓存条目作废，走完整流程
                self._hash_index.pop(cache_key, None)

            # v1.3.1：文件名回填（真机 11-02 21:26 故障）。SnowLuma 适配器 v1.1.10 起把
            # file 段转成结构化 {name,size,file_id,busid}，而 NapCat 私聊 file 段只有
            # `file`（真实文件名）没有 `name` ⇒ 适配器落到占位符「附件」；再叠加
            # Host 1.3.16+ 文本尾部带 `file_ref`，降级解析还会整行吞名。两条路径都会让
            # 扩展名为空，解析器按扩展名分派直接拒收（"不支持的文件类型: .(无扩展名)"）。
            # 但 NapCat `get_file` 已返回带真实文件名的路径，用它的 basename 回填最准，
            # 同时让入库索引 / 回执 / 后续检索都显示真名。
            if napcat_path:
                real_name = Path(str(napcat_path)).name
                if real_name and not get_extension(name) and get_extension(real_name):
                    self.ctx.logger.info("[napcat] 文件名回填: %r → %r", name, real_name)
                    name = real_name
                    parse_record["name"] = name  # v1.3.9：让 Planner 公告显示真名

            # 解析
            # v1.5.0：统一分派——音频走异步 Omni 理解，其余走同步解析器（to_thread）。
            text = await self._parse_to_text(str(tmp_path), name, parse_notes)
            t_parse = time.perf_counter() - t_begin - t_fetch
            for note in parse_notes:
                self.ctx.logger.warning("解析提示 %s：%s", name, note)

            # 向量化 + 入库。v1.6.0：全局核心数据预算 + 全局词法额度同时约束；
            # 预算不足时 VectorStore 在提交前抛错，旧 entry 保持不变。
            vs = self._get_vs(session_id, conversation_id)
            # v1.11.3：占位名去冲突（必须在 add_file 之前）。
            name = self._dedupe_placeholder_name(vs, name, digest)
            parse_record["name"] = name  # 公告/回执跟着显示实际入库名
            store_key = (session_id, conversation_id)
            other_bytes = self._store.total_estimated_bytes(exclude=store_key)
            budget_mb = max(0, int(self.config.reader.data_budget_mb or 0))
            budget_bytes = budget_mb * 1024 * 1024 if budget_mb else None
            global_lex = max(0, int(fr_consts.LEXICAL_GLOBAL_MAX_TOKENS))
            per_lex = max(0, int(fr_consts.LEXICAL_MAX_TOKENS))
            if global_lex:
                remaining_lex = max(0, global_lex - self._store.total_lexical_tokens(exclude=store_key))
                lexical_budget = min(per_lex, remaining_lex) if per_lex else remaining_lex
                lexical_budget = max(1, lexical_budget)  # 1 = 必然超限并停用，而不是“0 表示不限”
            else:
                lexical_budget = per_lex
            use_embedding = self._vector_enabled()
            degraded_vector = False
            try:
                entry = await vs.add_file(
                    name,
                    text,
                    timing=timing,
                    is_audio=text.startswith("【音频理解】"),
                    is_video=text.startswith("【视频理解】"),
                    # v1.10.0：`file` 段直送的图片整份都是 VLM 描述，正文为空
                    is_image=text.startswith("【图片理解】"),
                    budget_bytes=budget_bytes,
                    other_bytes=other_bytes,
                    lexical_token_budget=lexical_budget,
                    use_embedding=use_embedding,
                    digest=digest,
                )
            except MemoryBudgetExceeded as e:
                self._load_metrics["rejected_memory"] += 1
                await self._reply_error(
                    stream_id,
                    f"⚠️ 文件「{name}」未入库：{e}。已保留现有文件，请先 /clear_file 或稍后再试。",
                    reason="memory_full",
                    session_id=session_id,
                    file_name=name,
                )
                self._log_file_timing(name, size_mb, t_fetch, t_parse, timing, 0)
                return
            except EmbeddingFailed as e:
                # v1.12.0（D3）：向量化失败不再让文件等 1 小时才可用——先以纯词法条目入库，
                # 文件立刻可被关键词检索到；再写重试包由后台补向量，成功后按内容指纹替换。
                try:
                    entry = await vs.add_chunks(
                        name,
                        e.chunks,
                        source_chars=e.source_chars,
                        is_audio=e.is_audio,
                        is_video=getattr(e, "is_video", False),
                        is_image=getattr(e, "is_image", False),
                        budget_bytes=budget_bytes,
                        other_bytes=other_bytes,
                        lexical_token_budget=lexical_budget,
                        use_embedding=False,
                        digest=digest,
                    )
                except MemoryBudgetExceeded as mem_err:
                    self._load_metrics["rejected_memory"] += 1
                    await self._reply_error(
                        stream_id,
                        f"⚠️ 文件「{name}」未入库：{mem_err}。已保留现有文件，请先 /clear_file 或稍后再试。",
                        reason="memory_full",
                        session_id=session_id,
                        file_name=name,
                    )
                    self._log_file_timing(name, size_mb, t_fetch, t_parse, timing, 0)
                    return
                except Exception as lex_err:  # noqa: BLE001
                    self.ctx.logger.error("文件 %s 降级纯词法入库失败: %s", name, lex_err)
                    await self._reply_error(
                        stream_id,
                        f"⚠️ 文件「{name}」未能入库：{type(lex_err).__name__}",
                        reason="lexical_commit_failed",
                        session_id=session_id,
                        file_name=name,
                    )
                    self._log_file_timing(name, size_mb, t_fetch, t_parse, timing, 0)
                    return
                degraded_vector = True
                self.ctx.logger.warning(
                    "文件 %s 向量化失败（%s），已按纯词法模式降级入库：%d 块；后台继续补向量",
                    name,
                    e,
                    len(entry.chunks),
                )
                try:
                    bundle_path, bundle_bytes = await asyncio.to_thread(
                        self._persist_retry_bundle,
                        name,
                        e.chunks,
                        e.source_chars,
                        e.is_audio,
                        digest,
                        is_video=getattr(e, "is_video", False),
                        is_image=getattr(e, "is_image", False),
                    )
                except RuntimeError as budget_err:
                    # 重试包落盘失败不再等于「文件作废」：纯词法版本已入库，只是不再后台补向量
                    self.ctx.logger.warning(
                        "文件 %s 重试包落盘失败（%s），保留纯词法版本、不再后台补向量", name, budget_err
                    )
                else:
                    await self._enqueue_embed_retry(
                        session_id,
                        conversation_id,
                        stream_id,
                        name,
                        bundle_path,
                        bundle_bytes,
                        digest=digest,
                        degraded=True,
                    )
                    # 分块已在重试包中，原始临时文件立刻释放；finally 不再需要保留它。
                    if tmp_path:
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            pass
                        tmp_path = None
                        self._retry_disk_bytes = max(0, self._retry_disk_bytes - temp_bytes)
                        temp_bytes = 0
                queued_for_retry = False
            self.ctx.logger.info(
                "已入库文件 %s：%d 块（session=%s）",
                name,
                len(entry.chunks),
                session_id,
            )
            # v1.4.0：记住这次内容指纹，同会话重发同一文件时直接复用（零解析、零 embedding）
            self._hash_index[cache_key] = name
            self._prune_hash_index()
            # v1.4.0：分段耗时汇总（A0）
            self._log_file_timing(name, size_mb, t_fetch, t_parse, timing, len(entry.chunks))
            # v1.3.8：入库成功后确认该向量库仍挂在 store 上（极端情况下被回收/替换则挂回）
            self._reassert_vs(session_id, conversation_id, vs)
            # v1.13.0：入库成功即落盘（含纯词法/降级条目），重启后文件仍可读
            await self._persist_session_async(session_id, conversation_id)
            # v1.0.17：大文件后台预热概要（不阻塞回执；注入时 _ensure_summary 也会懒生成，这里只是让首次提问即命中）
            # v1.0.18 C4：改走 _ensure_summary_async（in-flight 去重 + 失败冷却），注入触发时不会重复起任务
            # v1.0.18 C1：阈值判定用 entry.total_chars()（原文长度），overlap 合并会让 join(chunks) 膨胀
            if (
                bool(self.config.reader.summary_enabled)
                and entry.total_chars() > max(1, int(self.config.reader.direct_inject_max_chars))
                and not entry.summary
            ):
                self._ensure_summary_async(entry, session_id, conversation_id)
            # v1.0.18 C3：文件变动必须失效注入缓存，否则同一问题会复用旧文件的注入内容
            self._memo_invalidate_session(session_id)
            # v1.3.0：同名文件这次读成功了，清掉之前留下的失败通知
            self._clear_notices(session_id, name)
            # v1.11.0：私聊入库完成 → 唤醒 Planner，让它自己决定要不要说一句。
            # 解决的是「收到文件只让对方等，解析完就没有下文」：silent_success=True 且
            # ack_min_chars=0 时，私聊里解析完成不会有任何消息，用户不知道能问了。
            # 刻意**不直发**聊天消息 —— 直发是被 v1.3.7 否决过的做法（与人格化回复并列）。
            await self._notify_ready(
                session_id, stream_id, name, len(entry.chunks), time.time() - started_at
            )
            # v2.0.0：原 ack_min_chars（入库直发回执阈值）已收敛为固定 0（旧默认即关闭，纯噪音）
            # v1.4.0：解析提示（如 PDF 截断页数）随回执一起说清楚，不能只躺在日志里
            note_suffix = ("\n" + "；".join(parse_notes)) if parse_notes else ""
            if not self.config.reader.silent_success:
                vec_desc = "并向量化" if (use_embedding and not degraded_vector) else "（关键词检索模式，未调用向量模型）"
                await self._reply(
                    stream_id,
                    f"📄 已解析「{name}」，切成 {len(entry.chunks)} 块{vec_desc}。现在可以直接问我文件内容了。"
                    f"{note_suffix}",
                )
        except _DownloadTooLargeError as e:
            await self._reply_error(
                stream_id,
                f"⚠️ 文件「{name}」大小约 {e.size_mb:.1f}MB 超过上限 {self.config.reader.max_file_size}MB，已跳过。",
                reason="too_large",
                session_id=session_id,
                file_name=name,
            )
        except _UrlRejectedError as e:
            await self._reply_error(
                stream_id,
                self._reject_reply_text(name, e),
                reason=f"url_rejected:{e.reason}",
                session_id=session_id,
                file_name=name,
            )
        except _SourceUnavailableError as e:
            await self._reply_error(
                stream_id,
                f"⚠️ {e.message}",
                reason=e.reason,
                session_id=session_id,
                file_name=name,
            )
        except ValueError as e:
            await self._reply_error(stream_id, f"⚠️ {e}", reason="value_error", session_id=session_id, file_name=name)
        except RuntimeError as e:
            await self._reply_error(stream_id, f"⚠️ {e}", reason="runtime_error", session_id=session_id, file_name=name)
        except Exception as e:  # noqa: BLE001
            self.ctx.logger.error("处理文件 %s 失败: %s", name, e, exc_info=True)
            await self._reply_error(
                stream_id,
                f"⚠️ 处理文件「{name}」失败：{type(e).__name__}",
                reason="exception",
                session_id=session_id,
                file_name=name,
            )
        finally:
            # v1.3.8：无论成功/失败/提前返回，都要解除 in-flight 保护，否则清理循环会永久跳过该会话
            left = self._inflight.get(inflight_key, 1) - 1
            if left > 0:
                self._inflight[inflight_key] = left
            else:
                self._inflight.pop(inflight_key, None)
            # v1.3.9：解析结束（成功/失败/入重试队列）都要撤掉「正在解析」状态
            self._parsing.pop(parse_token, None)
            # v1.4.0：释放 in-flight 去重登记（只撤自己名下的键）
            self._release_inflight_file(claimed)
            if tmp_path and not queued_for_retry:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            if temp_bytes:
                self._retry_disk_bytes = max(0, self._retry_disk_bytes - temp_bytes)
            self._load_metrics["processed"] += 1
            if active_held:
                self._active_sem.release()
            if pending_held:
                self._pending_sem.release()

    def _is_group_session(self, session_id: str) -> bool:
        """该会话是否为群聊（v1.11.0）。

        判定来源是收文件时记下的标志（`_detect_file` 写入）。插件侧没有别的可靠来源：
        `maisaka.planner.before_request` 的载荷只有 items / built_message_count / session_id，
        宿主自己判 @ 是在更晚的 scene 阶段才写 `message.is_at`。
        未知会话按私聊处理——宁可多公告一次，也不静默吞掉私聊的文件。
        """
        return bool(self._session_is_group.get(session_id, False))

    async def _notify_ready(
        self, session_id: str, stream_id: str, name: str, segments: int, elapsed: float
    ) -> None:
        """私聊入库完成后唤醒 Planner，由模型自己决定是否开口（v1.11.0）。

        为什么走 `maisaka.proactive.trigger` 而不是插件直发：宿主注入的原文是
        「插件请求你主动处理一轮聊天……自行决定是否回复以及如何表达」，语气归 persona；
        直发一条「已读取《X》」正是 v1.3.7 否决过的做法（与人格化回复并列、纯噪音）。
        任何失败都只记 warning，绝不让入库流程背锅。
        """
        if not bool(getattr(self.config.reader, "notify_when_ready", False)):
            return
        if self._is_group_session(session_id):
            return
        if elapsed < self._NOTIFY_MIN_SECONDS or not stream_id:
            return
        try:
            await self.ctx.maisaka.proactive.trigger(
                stream_id=stream_id,
                intent=(
                    f"《{name}》已解析入库（共 {segments} 段），现在可以检索了。"
                    "如果用户刚才在等这个文件，可以据此回应；没有在等就不必开口。"
                ),
                reason="file_reader:file_ready",
            )
            self.ctx.logger.info(
                "入库完成已唤醒 Planner：%s（会话 %s，耗时 %.1fs）", name, session_id, elapsed
            )
        except Exception as e:  # noqa: BLE001
            # 能力未授权（manifest 缺 maisaka.proactive.trigger）、流不存在、策略拒绝……
            # 一律静默降级：唤醒只是体验优化，不该影响入库结果。
            self.ctx.logger.warning(
                "入库完成唤醒 Planner 失败（不影响入库）：%s: %s", type(e).__name__, e
            )

    #: v1.11.3：适配器给「无后缀 / 无法识别」附件统一填的占位名。
    #: 对这些名字，「同名」不代表「同一个文件」，入库键不能直接沿用。
    _PLACEHOLDER_FILE_NAMES = frozenset(
        {"", "附件", "unsupported", "未命名", "unnamed_file", "文件"}
    )

    @classmethod
    def _dedupe_placeholder_name(cls, vs: Any, name: str, digest: str) -> str:
        """占位名与已入库文件撞名时，追加内容指纹避免互相覆盖（v1.11.3）。

        真机 11-29 16:02/16:11 连续两次发「附件」：先是 16 万字的《业余无线电手册》
        （204 块），再是一份 166 页扫描件（3 块）。`vector_store` 的
        `self._files[file_name] = entry` 是刻意的「同名替换」，于是**前一份手册被整份顶掉**，
        之后 search_file 只返回 1797 字，模型的 reasoning 里直接写出
        「这跟《业余无线电手册》对不上」。

        规则：只在「占位名 + 该名已存在」时改名，追加 `·<sha256 前 6 位>`。
        - 真名（`报告.pdf`）永不改动；
        - 同一份文件重发会在更早的 sha256 缓存分支直接返回，不会走到这里；
        - 追加的是**内容**指纹，所以「名字不同但内容相同」仍可能各存一份（可接受）。
        """
        base = str(name or "").strip()
        if base.lower() not in {n.lower() for n in cls._PLACEHOLDER_FILE_NAMES}:
            return name
        files = getattr(vs, "files", None) or {}
        if base not in files:
            return name
        suffix = str(digest or "")[:6]
        if not suffix:
            return name
        return f"{base}·{suffix}"

    def _video_budget_take(self) -> bool:
        """视频日预算：取一个名额。超限返回 False（调用方转「只登记不解析」）。

        惰性滚动跨天清零；daily_budget<=0 表示不限制。
        """
        limit = max(0, int(self.config.video.daily_budget or 0))
        if limit <= 0:
            return True
        today = time.strftime("%Y-%m-%d")
        if self._video_budget.get("day") != today:
            self._video_budget = {"day": today, "used": 0}
        if int(self._video_budget.get("used") or 0) >= limit:
            return False
        self._video_budget["used"] = int(self._video_budget.get("used") or 0) + 1
        return True

    async def _parse_to_text(self, tmp_path: str, name: str, parse_notes: list[str]) -> str:
        """解析分派（v1.5.0 音频 / v1.8.0 视频 / v1.10.0 图片）：媒体 → 异步理解；其余 → 同步解析器。

        分派顺序**先视频后音频**：fr_audio.sniff_audio_format 把 mp42/isom 的
        ftyp 品牌识别为 m4a，若先判音频，改名的 .mp4 视频会被误喂给 Omni。
        视频判定用 fr_video.is_video_file（扩展名）+ 无扩展名时内容嗅探兜底。
        关闭 enabled / 超限 / 超日预算时给准确原因（VideoUnsupportedError 继承
        ValueError，走既有 value_error 失败通知链路，模型能向用户转述）。

        v1.10.0 两条图片路径（D4=C 裁决）：
        - **`file` 段直送的图片文件**：整份就是一个图片，走 VLM 出描述；
        - **内嵌图片**：docx/pptx/xlsx 的 media、扫描件 PDF 整页、zip 内图片，
          解析期间经 `collect_media` 旁路收集，解析返回后统一送 VLM，描述拼到正文之后。
        """
        ext = get_extension(name)
        is_video = ext in fr_video.VIDEO_EXTENSIONS
        is_audio = ext in fr_audio.AUDIO_EXTENSIONS
        is_image = ext in fr_image.IMAGE_EXTENSIONS
        if not is_video and not is_audio and not is_image and not ext:
            # 无扩展名（适配器降级占位名且 napcat 回填失败）：嗅探文件头兜底。
            # 先视频后音频（mp4 家族 ftyp 与 m4a 共享头部，见 fr_video.sniff_video_format）。
            # v1.9.2：_sniff_video_head 对 mp4/mov 容器会再读 moov 轨道复核，
            # 纯音频 MP4（只有 soun 轨）返回空 → 落到下面的音频嗅探（m4a），
            # 不再被 ftyp 品牌（mp42/isom）误判成视频。
            sniffed_video = await asyncio.to_thread(self._sniff_video_head, tmp_path)
            if sniffed_video:
                is_video = True
                name = f"{name}.{sniffed_video}"
            else:
                sniffed = await asyncio.to_thread(self._sniff_audio_head, tmp_path)
                is_audio = bool(sniffed)
                if is_audio:
                    name = f"{name}.{sniffed}"
                else:
                    # v1.10.0：图片排在音视频之后嗅探。顺序理由——音视频有独立的
                    # 理解模型与预算闸门，一旦误判成图片会绕过那些成本护栏；
                    # 反过来把图片误判成音视频只是读不出内容，代价小得多。
                    sniffed_img = await asyncio.to_thread(self._sniff_image_head, tmp_path)
                    if sniffed_img:
                        is_image = True
                        name = f"{name}.{sniffed_img}"
        if is_video:
            if not bool(self.config.video.enabled):
                raise fr_video.VideoUnsupportedError(
                    f"视频文件「{name}」的理解功能已关闭（video.enabled=false），"
                    "如需读取请联系管理员开启"
                )
            vcfg = self.config.video
            # 日预算在预检之前判：超限视频连时长探测都不做，直接登记拒绝。
            if not self._video_budget_take():
                raise fr_video.VideoUnsupportedError(
                    f"视频文件「{name}」已收到，但今日自动理解名额已用完"
                    f"（video.daily_budget={int(vcfg.daily_budget)}），今天不再解析，"
                    "明天会自动恢复。如急需理解请联系管理员调高预算"
                )
            return await fr_video.read_video_to_text(
                tmp_path,
                name,
                base_url=str(vcfg.base_url or ""),
                api_key=str(vcfg.api_key or ""),
                model=str(vcfg.model or ""),
                max_duration_seconds=float(vcfg.max_duration_seconds or 0),
                max_file_mb=float(vcfg.max_file_mb or 0),
                max_output_tokens=int(vcfg.max_output_tokens or 4000),
                fps=float(vcfg.fps or 1.0),
                request_timeout=float(vcfg.request_timeout or 300.0),
                log=self.ctx.logger.info,
            )
        if is_audio:
            if not bool(self.config.audio.enabled):
                raise fr_audio.AudioUnsupportedError(
                    f"音频文件「{name}」的理解功能已关闭（audio.enabled=false），"
                    "如需读取请联系管理员开启"
                )
            acfg = self.config.audio
            return await fr_audio.read_audio_to_text(
                tmp_path,
                name,
                base_url=str(acfg.base_url or ""),
                api_key=str(acfg.api_key or ""),
                model=str(acfg.model or ""),
                max_duration_seconds=float(acfg.max_duration_seconds or 0),
                max_file_mb=float(acfg.max_file_mb or 0),
                max_output_tokens=int(acfg.max_output_tokens or 3000),
                request_timeout=float(acfg.request_timeout or 300.0),
                log=self.ctx.logger.info,
            )
        if is_image:
            # v1.10.0（D4=C）：`file` 段直送的图片文件。整份就是一个图，
            # 走同一条 VLM 通道，产出带【图片理解】头部的文本。
            return await self._read_image_file(tmp_path, name)
        # v1.4.0：用 collect_parse_notes 收集解析器侧的提示（PDF 截断页数等）。
        # ContextVar 会被 asyncio.to_thread 复制进工作线程，并发文件互不串台。
        # v1.10.0：`collect_media` 与 collect_parse_notes 同构——解析期间把内嵌图片
        # 收进旁路容器（ContextVar 同样随 to_thread 复制，并发文件互不串台）。
        box = MediaCollector(
            limit_bytes=max(0.0, float(self.config.image.max_media_total_mb or 0)) * 1024 * 1024
        )
        with collect_parse_notes(parse_notes), collect_media(box):
            text = await asyncio.to_thread(read_any_file_to_text, tmp_path, name)
        for origin, why in box.skipped:
            parse_notes.append(f"图片 {origin} 未抽取：{why}")
        if not box.images:
            return text
        return await self._append_image_descriptions(text, name, box.images, parse_notes)

    async def _read_image_file(self, tmp_path: str, name: str) -> str:
        """整份图片文件的识别（v1.10.0，D4=C）。

        与内嵌图片共用 `fr_image` 的闸门与预算，只是候选只有一张。
        关闭开关时给准确原因（ValueError 沿既有失败通知链路，模型能转述），
        不静默失败——用户明确发了一个文件，必须有交代。
        """
        icfg = self.config.image
        if not bool(icfg.enabled):
            raise ValueError(
                f"图片文件「{name}」的理解功能已关闭（image.enabled=false），"
                "如需读取请联系管理员开启"
            )
        # 先按**真实大小**预检再决定读多少：直接 read(max_image_mb + 1) 会让
        # filter_reason 看到一个被截断的小 size_bytes，闸门形同失效。
        try:
            total_bytes = os.path.getsize(tmp_path)
        except OSError as e:
            raise ValueError(f"图片文件「{name}」读取失败：{e}") from e
        # v1.10.0 压缩（D12）：预检门槛从「单张上限 max_image_mb」改成「压缩入口
        # 上限 compress_max_input_mb」——max_image_mb 现在是**压缩目标**而不是硬拒线，
        # 图先压再判，否则 2.5MB 的正常截图永远救不回来。压缩关闭时退回老语义。
        gate_mb = (
            float(fr_consts.COMPRESS_MAX_INPUT_MB)
            if bool(icfg.compress_enabled)
            else float(icfg.max_image_mb or 0)
        )
        gate_label = (
            "压缩入口上限（固定 20MB）"
            if bool(icfg.compress_enabled)
            else "单张上限（image.max_image_mb）"
        )
        gate_bytes = max(0.0, gate_mb) * 1024 * 1024
        if gate_bytes and total_bytes > gate_bytes:
            raise ValueError(
                f"图片文件「{name}」大小 {total_bytes / 1048576:.1f}MB 超过{gate_label} "
                f"{gate_bytes / 1048576:.1f}MB，已跳过识别；请压缩后重发"
            )
        with open(tmp_path, "rb") as f:
            data = f.read()
        fmt = fr_image.sniff_image_format(data[:12])
        if not fmt:
            # 扩展名说是图片但内容不是：多半是改名文件（txt.exe 之类）。
            raise ValueError(
                f"文件「{name}」的扩展名是图片，但内容不是可识别的图片格式"
                "（可能只是改了后缀名），无法识别"
            )
        self._apply_image_config()  # 预算上限始终跟随配置（见方法注释）
        stats = self._last_image_stats = fr_image.DescribeStats()
        # 压缩必须在闸门之前（D15）：超限图先压到目标以下，再过 prepare_candidates。
        # 入口闸门上面已经过了一遍，这里传 max_input_bytes=0 不再重复判。
        batch = await self._compress_images(
            [fr_image.ExtractedImage(data=data, fmt=fmt, origin="文件本身", index=0)],
            stats,
            apply_entry_gate=False,
        )
        img = batch.images[0]
        if img.compress_note:
            # 压缩阶段已判定救不回来（解码失败 / 压到地板仍超限）：给准确原因，
            # 不要落到下方泛化的「未通过闸门」上。
            self._log_image_stats(name, stats)
            raise ValueError(f"图片文件「{name}」未通过闸门（{img.compress_note}），已跳过识别")
        kept = fr_image.prepare_candidates(
            [img],
            max_images=1,
            max_media_bytes=max(0.0, float(icfg.max_media_total_mb or 0)) * 1024 * 1024,
            max_image_bytes=max(0.0, float(icfg.max_image_mb or 0)) * 1024 * 1024,
            min_pixels=int(fr_consts.IMAGE_MIN_PIXELS),
            min_bytes=int(fr_consts.IMAGE_MIN_BYTES),
            max_aspect=float(fr_consts.IMAGE_MAX_ASPECT),
            stats=stats,
        )
        if not kept:
            raise ValueError(
                f"图片文件「{name}」未通过闸门（{stats.notes[-1] if stats.notes else '尺寸/大小不达标'}），已跳过识别"
            )
        results = await fr_image.describe_images(
            kept,
            generate=self._image_generate,
            task_name=str(icfg.task_name or "vlm"),
            max_tokens=int(icfg.max_output_tokens or fr_image.DEFAULT_MAX_OUTPUT_TOKENS),
            concurrency=1,
            timeout=float(icfg.request_timeout or fr_image.DEFAULT_TIMEOUT),
            budget=self._image_budget,
            stats=stats,
            log=self.ctx.logger.info,
        )
        body = fr_image.format_descriptions(
            results, total=1, max_chars=int(icfg.inject_images_max_chars or 0)
        )
        self._log_image_stats(name, stats)
        if not body:
            reason = next((r.reason for r in results if r.reason), "未返回内容")
            raise ValueError(f"图片文件「{name}」识别失败：{reason}")
        return f"【图片理解】{name}\n{body}"

    async def _compress_images(
        self,
        images: list,
        stats: "fr_image.DescribeStats",
        *,
        apply_entry_gate: bool = True,
    ) -> Any:
        """把一批图压到可送 VLM 的形态，并把压缩统计并入 `stats`（v1.10.0）。

        **必须在 `prepare_candidates` 之前调用**（D15）：`max_image_mb` 已从
        「硬拒」变成「压缩目标」，若先过闸门，超限图会被直接 `continue` 掉，
        压缩永远跑不到。

        `apply_entry_gate`：整份图片文件（`_read_image_file`）已在磁盘预检里按
        `compress_max_input_mb` 判过一次，传 False 免得同一张图被判两遍；
        内嵌图片不需要入口闸（它们早已受 `MediaCollector.limit_bytes` 约束）。
        """
        icfg = self.config.image
        if not bool(icfg.compress_enabled):
            # 关掉压缩 = 退回「原图直送、超限即拒」的老行为，原样返回。
            return fr_image_compress.CompressBatch(images=list(images))

        entry_mb = float(fr_consts.COMPRESS_MAX_INPUT_MB) if apply_entry_gate else 0.0
        batch = await fr_image_compress.compress_for_vlm(
            list(images),
            target_bytes=max(0.0, float(icfg.max_image_mb or 0)) * 1024 * 1024,
            max_edge=max(0, int(fr_consts.COMPRESS_MAX_EDGE)),
            quality=int(fr_consts.COMPRESS_QUALITY),
            quality_floor=int(fr_consts.COMPRESS_QUALITY_FLOOR),
            max_retries=int(fr_consts.COMPRESS_MAX_RETRIES),
            max_input_bytes=max(0.0, entry_mb) * 1024 * 1024,
            max_pixels=max(0, int(fr_consts.COMPRESS_MAX_PIXELS)),
            fmt_pref=str(fr_consts.COMPRESS_FORMAT),
        )
        stats.compressed += batch.compressed
        stats.saved_bytes += batch.saved_bytes
        for note in batch.notes:
            stats.notes.append(note)
        return batch

    async def _append_image_descriptions(
        self, text: str, name: str, images: list, parse_notes: list[str]
    ) -> str:
        """把内嵌图片的描述拼到正文之后（v1.10.0，D3=A 首期「文末附件」降级）。

        为什么接受「文末附件」而不是插回原段落：位置对齐要解析
        `word/_rels/document.xml.rels` + `document.xml` 里 `<a:blip>` 的出现顺序，
        会动到 docx 解析主流程。图片描述本身是自包含的（VLM 输出已含「柱状图/
        截图」这类类型标识），用户问「那张销售图说什么」时靠 BM25/向量自然命中。

        全部图片都失败时**不改正文**：正文照常入库，只在 parse_notes 里留原因。
        这是 D5 定案的底线——图片是增强项，不该让一份能读的文档因为图读不了而失败。
        """
        icfg = self.config.image
        if not bool(icfg.enabled):
            parse_notes.append(f"文件内 {len(images)} 张图片未识别（image.enabled=false）")
            return text
        self._apply_image_config()  # 预算上限始终跟随配置（见方法注释）
        stats = self._last_image_stats = fr_image.DescribeStats()
        # 压缩在闸门之前（D15）。内嵌图不需入口闸：抽取时已受 MediaCollector
        # 的 limit_bytes 约束，再判一遍 compress_max_input_mb 属重复。
        batch = await self._compress_images(images, stats, apply_entry_gate=False)
        # 闸门与统计用**压缩后**的图：`max_image_mb` 是压缩目标，不是原图硬拒线。
        kept = fr_image.prepare_candidates(
            batch.images,
            max_images=max(0, int(icfg.max_images_per_file or 0)),
            max_media_bytes=max(0.0, float(icfg.max_media_total_mb or 0)) * 1024 * 1024,
            max_image_bytes=max(0.0, float(icfg.max_image_mb or 0)) * 1024 * 1024,
            min_pixels=int(fr_consts.IMAGE_MIN_PIXELS),
            min_bytes=int(fr_consts.IMAGE_MIN_BYTES),
            max_aspect=float(fr_consts.IMAGE_MAX_ASPECT),
            stats=stats,
        )
        if not kept:
            self._log_image_stats(name, stats)
            return text
        results = await fr_image.describe_images(
            kept,
            generate=self._image_generate,
            task_name=str(icfg.task_name or "vlm"),
            max_tokens=int(icfg.max_output_tokens or fr_image.DEFAULT_MAX_OUTPUT_TOKENS),
            concurrency=max(1, int(fr_consts.IMAGE_CONCURRENCY)),
            timeout=float(icfg.request_timeout or fr_image.DEFAULT_TIMEOUT),
            budget=self._image_budget,
            stats=stats,
            log=self.ctx.logger.info,
        )
        self._log_image_stats(name, stats)
        # total 用**原始张数**：编号「图片 3/8」指原文件里的位置，不随压缩/过滤变动。
        body = fr_image.format_descriptions(
            results, total=len(images), max_chars=int(icfg.inject_images_max_chars or 0)
        )
        if not body:
            reason = next((r.reason for r in results if r.reason), "未返回内容")
            parse_notes.append(f"内嵌 {len(kept)} 张图片均未识别出内容（{reason}）")
            return text
        ok = sum(1 for r in results if r.text)
        parse_notes.append(f"已识别文件内 {ok} 张图片（描述附在正文之后）")
        header = f"\n\n───── 文件内图片（共 {len(images)} 张，识别 {ok} 张）─────\n"
        if not text.strip():
            # 扫描件 PDF：正文为空，内容全部来自图片描述。此时不要打「附在正文之后」的
            # 分隔头，直接把描述当正文，否则入库文本以一个悬空分隔线开头。
            return body
        return f"{text}{header}{body}"

    async def _image_generate(self, **kwargs: Any) -> Any:
        """图片通道的 generate 回调（v1.10.0）。

        单独抽一层的原因：`fr_image` 刻意不依赖 maibot_sdk（架构约束：不出现
        `self.ctx`），只接一个 `generate` 可调用对象，这样模块能脱机单测。
        这里也是**唯一**能兜住「宿主未配置 vlm 任务」的地方——宿主抛什么异常都
        原样上抛，由 `fr_image._describe_one` 转成安静失败。
        """
        return await self.ctx.llm.generate(**kwargs)

    def _log_image_stats(self, name: str, stats: "fr_image.DescribeStats") -> None:
        """图片通道一次性汇总日志（不逐张刷：8 张图会刷 16 行）。"""
        if stats.candidates or stats.described or stats.failed:
            self.ctx.logger.info("图片通道 %s：%s", name, stats.summary())
        for note in stats.notes[:6]:
            self.ctx.logger.info("图片提示 %s：%s", name, note)

    @staticmethod
    def _sniff_audio_head(tmp_path: str) -> str:
        """读文件头 16 字节做音频嗅探（同步，调用处包 to_thread）。"""
        try:
            with open(tmp_path, "rb") as f:
                head = f.read(16)
        except OSError:
            return ""
        fmt = fr_audio.sniff_audio_format(head)
        return fmt if fmt in fr_audio.AUDIO_EXTENSIONS else ""

    @staticmethod
    def _sniff_video_head(tmp_path: str) -> str:
        """读文件头 16 字节做视频嗅探（同步，调用处包 to_thread）。

        返回的扩展名必须在 VIDEO_EXTENSIONS 内（flv 等明确拒绝的格式
        不在此列，嗅探命中也返回空，让后续分派给准确拒绝原因）。

        v1.9.2：mp4/mov 容器命中后再读 moov 轨道复核——纯音频 MP4（只有 soun 轨、
        ftyp 却是 mp42/isom）不能判视频，返回空让分派落到音频嗅探（m4a）。
        真机 11-21：群文件 12.mp3 实为纯音频 MP4，占位名「附件」无扩展名，
        旧版只看 ftyp 品牌把它误送进视频理解通道。
        """
        try:
            with open(tmp_path, "rb") as f:
                head = f.read(16)
        except OSError:
            return ""
        fmt = fr_video.sniff_video_format(head)
        if fmt not in fr_video.VIDEO_EXTENSIONS:
            return ""
        if fmt in ("mp4", "mov") and fr_video.probe_media_kind(tmp_path) == "audio":
            return ""  # 纯音频 MP4：让位给 fr_audio（mp42/isom → m4a）
        return fmt

    @staticmethod
    def _sniff_image_head(tmp_path: str) -> str:
        """读文件头 12 字节做图片嗅探（v1.10.0，同步，调用处包 to_thread）。

        与 `file_parser.detect_format` 用同一组魔数：真机 11-26 00:36 的形态是
        适配器把 png 的文件名退化成占位名「附件」，没有扩展名就只能靠内容。
        12 字节是 WebP 的下限（RIFF + 长度 + WEBP）。
        """
        try:
            with open(tmp_path, "rb") as f:
                head = f.read(12)
        except OSError:
            return ""
        return fr_image.sniff_image_format(head)

    def _napcat_ssl_context(self) -> ssl.SSLContext:
        """NapCat HTTPS 的 SSL 上下文缓存（v1.1.0；v2.0.0 起恒开启证书与主机名校验）。

        create_default_context 是 ms 级 CPU 调用，缓存复用；本地 http 地址不经过此上下文。
        自签证书请让系统信任该证书（或把 CA 装入系统信任库），不再提供跳过校验的开关。
        """
        if self._napcat_ssl_ctx is None:
            self._napcat_ssl_ctx = ssl.create_default_context()
        return self._napcat_ssl_ctx

    # ─── NapCat HTTP 兜底（同步实现，调用处包 asyncio.to_thread） ───
    def _napcat_post(self, endpoint: str, payload: dict[str, Any]) -> Optional[Any]:
        """调 NapCat OneBot HTTP API，返回 data 字段；失败返回 None。"""
        cfg = self.config.napcat
        url = f"{str(cfg.http_url).rstrip('/')}/{endpoint}"
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        token = (cfg.access_token or "").strip()
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        ctx = self._napcat_ssl_context()
        try:
            with urllib.request.urlopen(req, timeout=cfg.timeout, context=ctx) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as e:
            self.ctx.logger.error("[napcat] %s HTTP %s: %s", endpoint, e.code, e.read()[:200])
            return None
        except Exception as e:  # noqa: BLE001
            self.ctx.logger.error("[napcat] %s 请求失败: %s: %s", endpoint, type(e).__name__, e)
            return None
        if not isinstance(data, dict):
            return None
        status = str(data.get("status", ""))
        retcode = data.get("retcode")
        if status == "ok" or retcode == 0 or (status == "" and retcode is None and "data" in data):
            return data.get("data")
        self.ctx.logger.error(
            "[napcat] %s 返回异常: status=%s retcode=%s wording=%s",
            endpoint,
            status,
            retcode,
            data.get("wording") or data.get("message"),
        )
        return None

    def _napcat_get_msg(self, message_id: Any) -> Optional[dict[str, Any]]:
        """拿原始 OneBot 事件。message_id 形态未知，先原样试，失败再转 int 重试。"""
        if message_id in (None, ""):
            self.ctx.logger.error("[napcat] 消息没有 message_id，无法回溯原始事件")
            return None
        candidates: list[Any] = [message_id]
        try:
            as_int = int(str(message_id))
            if as_int != message_id:
                candidates.append(as_int)
        except (TypeError, ValueError):
            pass
        for cand in candidates:
            data = self._napcat_post("get_msg", {"message_id": cand})
            if isinstance(data, dict):
                self.ctx.logger.info(
                    "[napcat] get_msg 成功: message_id=%r raw_keys=%s",
                    cand,
                    sorted(data.keys()) if isinstance(data, dict) else "-",
                )
                return data
        return None

    @staticmethod
    def _pick_onebot_file_segs(msg_data: dict[str, Any]) -> list[dict[str, Any]]:
        """从原始事件的 message 段数组里取出**全部** file/video 段（OneBot：{type, data:{...}}）。

        v1.3.0：旧版 `_pick_onebot_file_seg` 只返回第一个 file 段。防抖合并后 N 条
        `[文件]` 提示共用同一个 message_id（消息体里却是 N 个 file 段），于是 N 个
        文件全被读成第一个文件的内容、再按各自文件名分别入库——静默串档，且污染检索
        （库里会出现 N 份「同一份内容 + N 个不同文件名」）。

        v1.9.1：video 段同样取出（QQ「视频」消息回溯）。video 段 data 通常是
        {file: 文件名或 URL, url: 下载地址}，没有 file_id/file_size 也能靠
        `_match_file_seg` 的 name（file 字段 basename）匹配。
        """
        segs = msg_data.get("message")
        if isinstance(msg_data.get("data"), dict) and "message" in msg_data["data"]:
            segs = msg_data["data"]["message"]
        if not isinstance(segs, list):
            return []
        out: list[dict[str, Any]] = []
        for seg in segs:
            if not isinstance(seg, dict):
                continue
            if str(seg.get("type", "")).lower() not in ("file", "video"):
                continue
            data = seg.get("data")
            out.append(data if isinstance(data, dict) else seg)
        return out

    @staticmethod
    def _match_file_seg(
        segs: list[dict[str, Any]], name: str, size_hint: int = 0
    ) -> tuple[Optional[dict[str, Any]], str]:
        """在多个 file 段里挑出与 (文件名, 大小) 对应的那一个。

        返回 `(段, 匹配方式)`，匹配方式 ∈ {name, ambiguous, fallback, none}，
        由调用方打日志。串档是**静默故障**——不把匹配方式打出来，真机上根本无从排查。

        匹配规则：
          1. `size_hint` 与段的 `file_size` 都存在且不等 → 排除该段（同名文件靠大小消歧）；
          2. 文件名按 `Path(x).name.lower()` 精确比较（段里可能是带路径的名字）；
             候选字段依次取 `file_name` / `name` / `file` / `title`（适配器命名不统一）；
          3. 唯一命中 → `name`；多个命中 → 取第一个并标 `ambiguous`；
          4. 名字全未命中但 `size_hint` 唯一命中一个段 → 采用并标 `size`
             （v1.3.1：适配器占位名「附件」的场景靠这条消歧）；
          5. 仍无解 → 回退第一个并标 `fallback`（保留旧行为，但可观测）。
        """
        if not segs:
            return None, "none"
        target = Path(str(name or "")).name.lower()
        try:
            hint = int(size_hint or 0)
        except (TypeError, ValueError):
            hint = 0

        hits: list[dict[str, Any]] = []
        sized: list[dict[str, Any]] = []  # 通过 size 过滤的候选（v1.3.1：占位名的消歧依据）
        for seg in segs:
            if not isinstance(seg, dict):
                continue
            try:
                seg_size = int(seg.get("file_size") or seg.get("size") or 0)
            except (TypeError, ValueError):
                seg_size = 0
            if hint > 0 and seg_size > 0 and seg_size != hint:
                continue
            sized.append(seg)
            if not target:
                hits.append(seg)
                continue
            for key in ("file_name", "name", "file", "title"):
                cand = seg.get(key)
                if not cand:
                    continue
                if Path(str(cand)).name.lower() == target:
                    hits.append(seg)
                    break
        if not hits:
            # v1.3.1：占位名（SnowLuma 把没有 name 的 file 段兜底成「附件」）永远匹配不上
            # 段内真实文件名，但 size_hint 通常能唯一锁定那一个段 —— 直接采用并标 `size`。
            # 不这么做的话：单文件消息每次文件都打 fallback WARNING（噪音），
            # 多文件消息则退回「取第一个」而可能串档。
            if hint > 0 and len(sized) == 1:
                return sized[0], "size"
            return segs[0], "fallback"
        if len(hits) > 1:
            return hits[0], "ambiguous"
        return hits[0], "name"

    def _napcat_resolve_path(self, file_seg: dict[str, Any]) -> Optional[str]:
        """file 段 → 本地路径：优先 get_file(file_id)，退化到段内路径。"""
        file_id = file_seg.get("file_id") or file_seg.get("id")
        if file_id:
            data = self._napcat_post("get_file", {"file_id": str(file_id)})
            if isinstance(data, dict):
                p = data.get("file") or data.get("path")
                if p and Path(str(p)).exists():
                    self.ctx.logger.info("[napcat] get_file 命中: %s", p)
                    return str(p)
                self.ctx.logger.warning("[napcat] get_file 返回路径不可用: %r", p)
            elif isinstance(data, str) and Path(data).exists():
                return data
        # 退路：段里的 file 字段本身就是本地路径
        for key in ("path", "file_path", "file"):
            val = file_seg.get(key)
            if val and Path(str(val)).exists():
                return str(val)
        return None

    def _search_cache_dir(self, name: str, size_hint: int) -> Optional[str]:
        """最后兜底：在 NapCat 缓存目录按 文件名+大小 精确匹配。"""
        root = (self.config.napcat.cache_dir or "").strip()
        if not root or not size_hint:
            return None
        base = Path(root)
        if not base.is_dir():
            self.ctx.logger.warning("[napcat] cache_dir 不存在: %s", root)
            return None
        try:
            for f in base.rglob(Path(name).name):
                if f.is_file() and f.stat().st_size == size_hint:
                    self.ctx.logger.info("[napcat] cache_dir 命中: %s", f)
                    return str(f)
        except Exception as e:  # noqa: BLE001
            self.ctx.logger.error("[napcat] cache_dir 扫描失败: %s", e)
        return None

    def _resolve_via_napcat(self, fdata: dict[str, Any]) -> tuple[Optional[bytes], Optional[str]]:
        """同步：拿 NapCat 原始事件 → file/video 段 → 文件内容。返回 (bytes, path)。

        v1.9.1：video 段的 http URL 在这里也接住——下载器是 async，本函数在
        to_thread 里跑，故用 urllib 同步拉取（NapCat HTTP 兜底路径专用；
        首选的适配器 RPC 回溯走 async 下载器，带完整 SSRF 防护）。
        """
        name = str(fdata.get("name", ""))
        size_hint = int(fdata.get("size_hint") or 0)
        msg_data = self._napcat_get_msg(fdata.get("napcat_message_id"))
        segs = self._pick_onebot_file_segs(msg_data) if isinstance(msg_data, dict) else []
        file_seg, match_mode = self._match_file_seg(segs, name, size_hint)
        if file_seg is None:
            self.ctx.logger.error(
                "[napcat] 原始事件里没有 file/video 段: message_id=%r data_keys=%s",
                fdata.get("napcat_message_id"),
                sorted(msg_data.keys()) if isinstance(msg_data, dict) else None,
            )
            # 原始事件都翻不到时，退到缓存目录
            path = self._search_cache_dir(name, size_hint)
            return (None, path)
        # v1.3.0：匹配方式必须可见。取错段是静默串档——只在 fallback/ambiguous 时报 WARNING，
        # 正常命中（name / v1.3.1 新增的 size 消歧）走 INFO，避免日志噪音淹没真正的异常。
        log_fn = self.ctx.logger.info if match_mode in ("name", "size") else self.ctx.logger.warning
        log_fn(
            "[napcat] 文件段匹配: name=%s mode=%s segs=%d",
            name,
            match_mode,
            len(segs),
        )
        b64 = file_seg.get("base64")
        if b64:
            try:
                return (base64.b64decode(b64), None)
            except Exception as e:  # noqa: BLE001
                self.ctx.logger.error("[napcat] base64 解码失败: %s", e)
        path = self._napcat_resolve_path(file_seg)
        if not path:
            # v1.9.1：video 段常态是 {file: 文件名, url: 下载地址}，无本地路径。
            for key in ("url", "file"):
                val = str(file_seg.get(key) or "")
                if val.startswith(("http://", "https://")):
                    data = self._napcat_download_url(val)
                    if data is not None:
                        return (data, None)
                    break
        if not path:
            path = self._search_cache_dir(name, size_hint)
        return (None, path)

    def _napcat_download_url(self, url: str) -> Optional[bytes]:
        """NapCat HTTP 兜底专用：同步下载回溯到的媒体 URL（v1.9.1）。

        只在适配器 RPC 回溯不可用、且用户显式启用 napcat.enabled 时才会走到。
        URL 来自 NapCat get_msg 原始事件（与 get_file 同源的可信服务端），
        但仍做基本防护：仅 http/https、拒绝内网/回环主机名、限大小。
        """
        try:
            parsed = urlsplit(url)
        except ValueError:
            return None
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        host = parsed.hostname.lower()
        if host in ("localhost",) or host.endswith((".local", ".internal")):
            self.ctx.logger.warning("[napcat] 回溯 URL 指向本机/内网主机名，拒绝: %s", host)
            return None
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None
        if ip is not None and not ip.is_global:
            self.ctx.logger.warning("[napcat] 回溯 URL 指向非公网 IP，拒绝: %s", host)
            return None
        limit = int(self.config.reader.max_file_size * 1024 * 1024)
        req = urllib.request.Request(url, headers={"User-Agent": "file-reader/1.9.1"})
        try:
            with urllib.request.urlopen(req, timeout=self.config.napcat.timeout) as resp:
                data = resp.read(limit + 1)
        except Exception as e:  # noqa: BLE001
            self.ctx.logger.error("[napcat] 回溯 URL 下载失败: %s: %s", type(e).__name__, e)
            return None
        if len(data) > limit:
            self.ctx.logger.warning("[napcat] 回溯 URL 内容超过大小上限，丢弃")
            return None
        return data

    def _download_verify_setting(self) -> Any:
        """下载用的 TLS 校验设置（v2.0.0：恒开启校验）：默认系统 CA；配了 CA 证书就用该路径。

        运行机器有 TLS MITM 代理时，把代理根证书路径填进 download_ca_bundle（校验照常生效）；
        不再提供跳过证书校验的开关。
        """
        bundle = str(self.config.reader.download_ca_bundle or "").strip()
        if bundle:
            if Path(bundle).is_file():
                return bundle
            self.ctx.logger.error(
                "download_ca_bundle 不是有效文件，已忽略并回到系统默认证书: %s", bundle
            )
        return True

    async def _get_http_client(self) -> Any:
        """下载用 httpx 单例（v1.1.0）：连接池复用，免每次下载新建 client 与 SSL 上下文。
        download_ca_bundle 变化时关闭旧 client 重建。

        v1.2.0：显式 `follow_redirects=False`——重定向改由 _download 手动逐跳处理，
        每一跳都要重新过域名+地址校验（否则白名单域名可以 302 到 169.254.169.254）。
        """
        import httpx  # type: ignore

        verify = self._download_verify_setting()
        if self._http_client is not None and self._http_client_verify != verify:
            try:
                await self._http_client.aclose()
            except Exception:  # noqa: BLE001
                pass
            self._http_client = None
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                timeout=30, verify=verify, follow_redirects=False
            )
            self._http_client_verify = verify
        return self._http_client

    async def _download(
        self,
        url: str,
        max_bytes: int,
        sink: Optional[Callable[[bytes], None]] = None,
        *,
        trusted_source: bool = False,
    ) -> Optional[bytes]:
        """流式下载文件（v1.1.0 重写，v1.2.0 加 SSRF 防护 + 逐跳重定向，v1.2.1 连接钉定）。

        v1.6.0：可选 `sink`。传 sink 时边下边交给调用方写盘，不再构造 chunks 列表
        与最终 `b"".join`；返回值变为 None。不传时保持原有 bytes 语义，兼容测试与
        旧调用。

        v1.2.0 新增的安全边界（URL 由消息正文控制，见文件顶部 URL 校验段说明）：
          - 请求前：validate_download_target 校验 scheme/凭据/域名白名单/解析后 IP 必须公网
          - 重定向：关闭 httpx 自动跟随，改为手动逐跳——**每一跳都重新校验**，
            并限制跳数（download_max_redirects）。这样即使白名单域名被 302 到
            169.254.169.254 也会在下一跳被拦下。
          - 失败原因全部落日志（含具体 host），但 URL 的 query 部分打码——
            QQ 文件链接的 query 里带下载凭据。

        v1.2.1 新增（review SSRF 项）：**连接钉定，关闭 DNS 重绑定窗口**。
        旧版校验时解析一次 DNS，把 URL 交给 httpx 后连接时会**再解析一次**——
        两次解析之间域名可以换 IP：download_url_policy=public 时，攻击者自持
        DNS 的域名能先解析到公网 IP 过检、连接时再解析回内网 IP。现在校验通过
        的解析结果经 collect_ips 带出，实际请求直接连这些 IP（build_pinned_request：
        Host 头/SNI/证书校验仍按原主机名），重定向每一跳独立「校验 → 钉定」。
        policy=off 不解析也就无从钉定，维持旧行为按主机名连接。

        连接细节：
          - 多个已校验 IP 依次尝试，只有连接类错误（ConnectError/ConnectTimeout）
            才换下一个，绝不重新解析 DNS；
          - 阻塞的 getaddrinfo 挪进 asyncio.to_thread，不再卡事件循环。

        运行机器若存在 TLS MITM 代理（proxy-root-ca.cer），HTTPS 会报
        CERTIFICATE_VERIFY_FAILED；建议配 reader.download_ca_bundle 指向代理根证书
        （校验保持开启；无跳过校验选项）。

        v1.8.1 `trusted_source`（仅 SnowLuma 适配器通道传 True）：URL 来自适配器
        RPC 而非消息正文（威胁模型不同——发消息的人控制不了适配器返回什么）。
        QQ 离线文件服务器返回**裸 IP + HTTP**（真机 2026-11-19 09:19：
        http://183.60.230.81:80/qqdownloadftnv5），域名白名单天然覆盖不了。
        首跳策略放宽为 public（跳过域名白名单，**IP 层公网校验原样保留**：
        内网/回环/云元数据仍拒绝）；重定向跳回退用户配置策略——Location 由
        远端服务器控制，不再享受信任。scheme/凭据检查任何策略下都不放开。
        """
        try:
            import httpx  # type: ignore  # noqa: F401
        except ImportError:
            self.ctx.logger.error("下载文件需要 httpx，请安装：pip install httpx")
            return None

        policy = normalize_download_policy(self.config.reader.download_url_policy)
        allowed_hosts = parse_allowed_hosts(self.config.reader.download_allowed_hosts)
        allow_private = bool(self.config.reader.download_allow_private_hosts)
        try:
            max_hops = max(0, int(self.config.reader.download_max_redirects))
        except (TypeError, ValueError):
            max_hops = 3

        current = str(url or "")
        try:
            client = await self._get_http_client()
            for hop in range(max_hops + 1):
                # ① 每一跳都先校验目标（首跳=原始 URL，后续=上一跳的 Location），
                #    校验依据的解析结果经 collect_ips 带出来，供 ② 钉定连接（v1.2.1）。
                #    顺带：getaddrinfo 是阻塞调用，挪进线程池不再卡事件循环。
                resolved: list[str] = []
                # v1.8.1：可信来源（适配器 RPC）仅首跳放宽域名层；重定向跳回退用户策略
                hop_policy = policy
                if trusted_source and hop == 0 and policy == DOWNLOAD_POLICY_WHITELIST:
                    hop_policy = DOWNLOAD_POLICY_PUBLIC
                target, host = await asyncio.to_thread(
                    validate_download_target,
                    current,
                    policy=hop_policy,
                    allowed_hosts=allowed_hosts,
                    allow_private_hosts=allow_private,
                    collect_ips=resolved,
                )
                # ② 连接钉定（v1.2.1 防 DNS 重绑定）：只连上面已通过校验的 IP，
                #    httpx 连接时不再二次解析。多个已校验 IP 依次尝试，**只有连接类
                #    错误才换下一个，绝不重新解析 DNS**。resolved 为空（policy=off
                #    不解析，无从钉定）时保持旧行为按主机名连接。
                candidate_ips: list[Optional[str]] = list(resolved) or [None]
                next_url: Optional[str] = None
                result: Optional[bytes] = None
                sink_total = 0
                connect_err: Optional[Exception] = None
                for ip in candidate_ips:
                    req_url, req_extra = build_pinned_request(target, host, ip)
                    try:
                        async with client.stream("GET", req_url, **req_extra) as resp:
                            # ③ 重定向：手动接管，绝不自动跟随
                            if resp.is_redirect:
                                location = resp.headers.get("location")
                                if not location:
                                    self.ctx.logger.warning(
                                        "[下载拒绝] %s 返回 %s 但没有 Location 头", host, resp.status_code
                                    )
                                    return None
                                if hop >= max_hops:
                                    self.ctx.logger.warning(
                                        "[下载拒绝] 重定向超过 %d 跳（最后一跳 %s → %s）",
                                        max_hops,
                                        host,
                                        redact_url(location),
                                    )
                                    return None
                                # 相对 Location 按当前 URL 解析为绝对地址，供下一轮重新校验
                                next_url = urljoin(target, location)
                                self.ctx.logger.info(
                                    "[下载] 第 %d 跳重定向：%s → %s", hop + 1, host, redact_url(next_url)
                                )
                                break
                            resp.raise_for_status()
                            # ④ 预检：Content-Length 已超限直接中断（不必开始下载）
                            cl = resp.headers.get("content-length")
                            if cl and cl.isdigit() and int(cl) > max_bytes:
                                raise _DownloadTooLargeError(float(cl))
                            chunks: list[bytes] = []
                            total = 0
                            async for chunk in resp.aiter_bytes(65536):
                                total += len(chunk)
                                if total > max_bytes:
                                    raise _DownloadTooLargeError(float(total))
                                if sink is None:
                                    chunks.append(chunk)
                                else:
                                    sink(chunk)
                                    sink_total = total
                            result = b"".join(chunks) if sink is None else None
                            break
                    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                        # 连接类错误才换下一个已校验 IP；读流/状态码/体积异常不在此列
                        connect_err = e
                        continue
                else:
                    self.ctx.logger.error(
                        "下载 %s 失败：%d 个已校验地址均连接失败（%s: %s）",
                        redact_url(target),
                        len(candidate_ips),
                        type(connect_err).__name__ if connect_err else "-",
                        connect_err or "",
                    )
                    return None
                if next_url is not None:
                    current = next_url
                    continue
                return result
            return None
        except _DownloadTooLargeError:
            raise
        except _UrlRejectedError as e:
            # 安全拦截：向上抛，让 _handle_file 回一句可读的拒绝原因（而不是"读不到内容"）
            self.ctx.logger.warning(
                "[下载拒绝] URL 未通过安全校验（%s）: %s", e.reason, redact_url(current)
            )
            raise
        except Exception as e:  # noqa: BLE001
            self.ctx.logger.error("下载 %s 失败: %s", redact_url(current), e)
            if sink is not None:
                # 写盘路径必须把异常抛给 _download_to_temp，避免把半截临时文件当成功
                raise
            return None

    async def _download_to_temp(
        self, url: str, max_bytes: int, suffix: str = "", *, trusted_source: bool = False
    ) -> tuple[str, int, str]:
        """URL 边下边写临时文件并计算 SHA-256（v1.6.0）。

        避免旧路径的 `chunks 列表 + join` 在完成点同时持有约 2 份原始字节。
        v1.8.1：trusted_source 透传给 _download（仅适配器通道使用）。
        """
        fd, path = tempfile.mkstemp(suffix=suffix)
        digest = hashlib.sha256()
        total = 0
        handle = os.fdopen(fd, "wb")
        try:
            def _sink(chunk: bytes) -> None:
                nonlocal total
                handle.write(chunk)
                digest.update(chunk)
                total += len(chunk)

            try:
                await self._download(url, max_bytes, sink=_sink, trusted_source=trusted_source)
            except TypeError as e:
                # 兼容测试/旧扩展点里只接受 (url, max_bytes) 的 _download 覆写；
                # 真实现已原生支持 sink/trusted_source，不会走这里。
                if "sink" not in str(e) and "trusted_source" not in str(e):
                    raise
                data = await self._download(url, max_bytes)
                if data:
                    handle.write(data)
                    digest.update(data)
                    total += len(data)
            handle.flush()
            os.fsync(handle.fileno())
            if total <= 0:
                raise _SourceUnavailableError("no_content", f"文件下载结果为空：{redact_url(url)}")
        except BaseException:
            handle.close()
            try:
                os.remove(path)
            except OSError:
                pass
            raise
        else:
            handle.close()
            return path, total, digest.hexdigest()

    @staticmethod
    def _copy_stream_to_temp(src: Any, suffix: str, max_bytes: int) -> tuple[str, int, str]:
        """把文件对象限长复制到临时文件并同步哈希（在工作线程中调用）。"""
        fd, path = tempfile.mkstemp(suffix=suffix)
        digest = hashlib.sha256()
        total = 0
        try:
            with os.fdopen(fd, "wb") as out:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise _DownloadTooLargeError(float(total))
                    digest.update(chunk)
                    out.write(chunk)
            return path, total, digest.hexdigest()
        except BaseException:
            try:
                os.remove(path)
            except OSError:
                pass
            raise

    @classmethod
    def _spool_bytes_to_temp(cls, data: bytes, suffix: str, max_bytes: int) -> tuple[str, int, str]:
        """直传 bytes → 临时文件（不复制整份 bytes，仅 1MB memoryview 切片）。"""
        fd, path = tempfile.mkstemp(suffix=suffix)
        digest = hashlib.sha256()
        total = 0
        try:
            with os.fdopen(fd, "wb") as out:
                view = memoryview(data)
                for offset in range(0, len(view), 1024 * 1024):
                    chunk = view[offset : offset + 1024 * 1024]
                    total += len(chunk)
                    if total > max_bytes:
                        raise _DownloadTooLargeError(float(total))
                    out.write(chunk)
                    digest.update(chunk)
            return path, total, digest.hexdigest()
        except BaseException:
            try:
                os.remove(path)
            except OSError:
                pass
            raise

    @classmethod
    def _spool_path_to_temp(cls, src_path: str, suffix: str, max_bytes: int) -> tuple[str, int, str]:
        """本地/NapCat 路径 → 临时文件；先 stat 预检，再限长流式复制。"""
        try:
            size = os.path.getsize(src_path)
        except OSError as e:
            raise _SourceUnavailableError("path_missing", f"文件路径不可读：{e}") from e
        if size > max_bytes:
            raise _DownloadTooLargeError(float(size))
        with open(src_path, "rb") as src:
            return cls._copy_stream_to_temp(src, suffix, max_bytes)

    async def _acquire_source(
        self,
        fdata: dict[str, Any],
        name: str,
        max_bytes: int,
    ) -> tuple[str, Optional[str], int, str]:
        """统一获取层：bytes / path / URL / NapCat 全部落到临时文件。

        返回 `(tmp_path, napcat_path, size, sha256)`。成功后从 fdata 移除 bytes，
        使原始字节在解析前即可释放。
        """
        suffix = Path(name).suffix or ""
        raw_bytes = fdata.get("bytes")
        if raw_bytes is not None:
            path, size, digest = await asyncio.to_thread(
                self._spool_bytes_to_temp, raw_bytes, suffix, max_bytes
            )
            fdata.pop("bytes", None)
            raw_bytes = None
            return path, None, size, digest

        src_path = fdata.get("path")
        if src_path:
            if not os.path.exists(str(src_path)):
                raise _SourceUnavailableError("path_missing", f"文件路径不存在：{src_path}")
            path, size, digest = await asyncio.to_thread(
                self._spool_path_to_temp, str(src_path), suffix, max_bytes
            )
            return path, None, size, digest

        url = fdata.get("url")
        if url:
            try:
                path, size, digest = await self._download_to_temp(str(url), max_bytes, suffix)
            except (_DownloadTooLargeError, _UrlRejectedError, _SourceUnavailableError):
                raise
            except Exception as e:  # noqa: BLE001
                raise _SourceUnavailableError(
                    "download_failed", f"文件「{name}」下载失败（{type(e).__name__}），请稍后重试"
                ) from e
            return path, None, size, digest

        # v1.7.0：首选适配器（SnowLuma）通道——public API 换短期 URL，再走
        # 自带 SSRF 防护的下载落盘。不需要 NapCat OneBot HTTP 服务；
        # 解析失败/下载失败都回退下面的 NapCat 兜底（若启用）。
        if fdata.get("file_id") and self.config.snowluma.enabled:
            sl_url = await self._resolve_via_snowluma(fdata)
            if sl_url:
                try:
                    # v1.8.1：适配器 URL 是可信来源（RPC 返回，非消息正文）——
                    # QQ 离线文件给裸 IP+HTTP，域名白名单覆盖不了；首跳按公网
                    # 地址校验放行，内网仍拒。trust_adapter_urls=False 回到旧行为。
                    path, size, digest = await self._download_to_temp(
                        sl_url,
                        max_bytes,
                        suffix,
                        trusted_source=bool(self.config.snowluma.trust_adapter_urls),
                    )
                    return path, None, size, digest
                except (_DownloadTooLargeError, _UrlRejectedError):
                    # 超限/安全拒绝是确定性结论，回退旧路径也不会变好，直接上抛
                    raise
                except Exception as e:  # noqa: BLE001
                    self.ctx.logger.warning(
                        "[snowluma] 下载失败（%s），回退 NapCat 兜底: %s", type(e).__name__, e
                    )

        napcat_path: Optional[str] = None
        raw_bytes = None
        if fdata.get("file_id") and self.config.napcat.enabled:
            napcat_path = await asyncio.to_thread(self._napcat_resolve_path, fdata)
        # v1.9.1：适配器 RPC 回溯（不依赖 NapCat HTTP 服务）。QQ「视频」消息被降级成
        # `[视频] 文件: xxx.mp4，大小: N` 纯文本，只有 message_id——经 action.call_data
        # 调 get_msg 取原始 video 段（url/base64/本地路径）。真机 11-19 21:14：旧版在
        # 这里直接抛 napcat_disabled，视频永远进不了理解链路。
        if napcat_path is None and fdata.get("napcat_message_id") and self.config.snowluma.enabled:
            msg_data = await self._get_msg_via_adapter(fdata.get("napcat_message_id"))
            if isinstance(msg_data, dict):
                raw_bytes, napcat_path, back_url = self._extract_from_msg_data(
                    msg_data, name, int(fdata.get("size_hint") or 0)
                )
                if back_url:
                    try:
                        # 回溯 URL 来自适配器 RPC（可信来源），与 SL 通道同规：
                        # 首跳公网地址校验放行裸 IP，内网仍拒（v1.8.1 语义）。
                        path, size, digest = await self._download_to_temp(
                            back_url,
                            max_bytes,
                            suffix,
                            trusted_source=bool(self.config.snowluma.trust_adapter_urls),
                        )
                        return path, None, size, digest
                    except (_DownloadTooLargeError, _UrlRejectedError):
                        raise
                    except Exception as e:  # noqa: BLE001
                        self.ctx.logger.warning(
                            "[snowluma] 回溯 URL 下载失败（%s），回退 NapCat 兜底: %s", type(e).__name__, e
                        )
        if napcat_path is None and raw_bytes is None and fdata.get("napcat_message_id"):
            if not self.config.napcat.enabled:
                raise _SourceUnavailableError(
                    "napcat_disabled",
                    f"文件「{name}」读不到内容：适配器把文件降级成了纯文本，"
                    "适配器消息回溯也未取到内容；可启用「NapCat 兜底」并填好 HTTP 地址与 token 再试。",
                )
            raw_bytes, napcat_path = await asyncio.to_thread(self._resolve_via_napcat, fdata)

        if napcat_path:
            path, size, digest = await asyncio.to_thread(
                self._spool_path_to_temp, str(napcat_path), suffix, max_bytes
            )
            return path, str(napcat_path), size, digest
        if raw_bytes is not None:
            path, size, digest = await asyncio.to_thread(
                self._spool_bytes_to_temp, raw_bytes, suffix, max_bytes
            )
            return path, None, size, digest

        if fdata.get("file_id"):
            # v1.7.0：适配器只给 file_id、不给本体；已尝试 SL 通道（及可选 NapCat 兜底）
            # 仍拿不到字节——说清尝试过什么，别再误报「NapCat 未返回文件内容」。
            raise _SourceUnavailableError(
                "no_content_file_id",
                f"文件「{name}」无法读取：当前适配器只提供了 file_id，未提供文件本体；"
                "已尝试通过适配器解析下载地址，但未取回文件内容"
                "（检查适配器连接、user_id/group_id、reader.download_allowed_hosts，"
                "或临时启用 napcat.enabled 走 HTTP 兜底）。",
            )
        if fdata.get("napcat_message_id"):
            raise _SourceUnavailableError(
                "napcat_no_content",
                f"文件「{name}」无法读取：文件回溯未返回内容"
                "（检查 HTTP 服务/token/message_id/file_id 是否对得上，或配置 cache_dir）。",
            )
        raise _SourceUnavailableError(
            "no_content",
            f"文件「{name}」无法读取：消息里没有文件内容，也没有可用于回溯的 message_id。",
        )

    def _reject_reply_text(self, name: str, err: _UrlRejectedError) -> str:
        """把 URL 拒绝原因翻译成一句人话（不透露解析到的内网地址等细节）。"""
        head = f"⚠️ 文件「{name}」没有下载："
        reason = err.reason
        if reason == "host_not_allowed":
            return head + "文件链接不在允许下载的域名白名单内（默认只允许 QQ 文件域）。"
        if reason == "allowlist_empty":
            return head + "插件未配置任何允许下载的域名（download_allowed_hosts 为空）。"
        if reason == "non_public_address":
            return head + "文件链接指向内网/本机地址，出于安全已拒绝下载。"
        if reason == "bad_scheme":
            return head + "文件链接的协议不受支持（仅支持 http/https）。"
        if reason == "userinfo_not_allowed":
            return head + "文件链接格式异常（含内嵌凭据），已拒绝下载。"
        if reason in ("dns_failed", "dns_empty"):
            return head + "文件链接的域名解析失败。"
        if reason == "bad_url":
            return head + "文件链接无法解析。"
        return head + f"文件链接未通过安全校验（{reason}）。"

    async def _reply(self, stream_id: str, text: str) -> None:
        if not stream_id:
            self.ctx.logger.warning("无 stream_id，跳过回执: %s", text[:50])
            return
        try:
            await self.ctx.send.text(text, stream_id)
        except Exception as e:  # noqa: BLE001
            self.ctx.logger.error("回执发送失败: %s", e)

    #: reason → 面向模型的失败原因（v1.3.0：失败要能被模型说清楚，而不是只进日志）
    _REASON_TEXT = {
        "too_large": "文件超过大小上限",
        "napcat_disabled": "适配器把文件降级成了纯文本，适配器消息回溯未取到内容，且未启用 NapCat 兜底",
        "napcat_no_content": "文件回溯未返回内容",
        "no_content_file_id": "适配器只提供了 file_id，经适配器解析下载地址后仍未取回文件内容",
        "no_content": "消息里没有文件内容",
        "embed_failed": "向量化失败",
        "exception": "处理过程异常",
    }

    async def _reply_error(
        self,
        stream_id: str,
        text: str,
        *,
        reason: str,
        session_id: str = "",
        file_name: str = "",
    ) -> None:
        """错误回执收口（v1.0.20）：silent_errors 开启时只写日志不发群，
        避免批量发文件时 ⚠️ 刷屏；日志带 reason 便于 /file_status 排查。

        v1.3.0：静默模式下失败**仍然要登记模型通知**——旧版失败只写日志，
        用户和模型都不知道发生过什么，用户追问时模型只能凭空猜。
        """
        self.ctx.logger.warning("文件处理失败（silent_errors=%s）: %s | %s",
                                bool(self.config.reader.silent_errors), reason, text)
        if session_id and file_name and bool(self.config.reader.silent_errors):
            detail = self._REASON_TEXT.get(reason, "")
            if reason.startswith("url_rejected"):
                detail = f"下载被安全策略拒绝（{reason.split(':', 1)[-1]}）"
            elif not detail:
                # value_error / runtime_error 的 text 本身就是「⚠️ 具体原因」
                detail = str(text).lstrip("⚠️ ").strip() or "读取失败"
            self._add_notice(session_id, file_name, detail)
        if not bool(self.config.reader.silent_errors):
            await self._reply(stream_id, text)

    # ─── LLM 上下文注入（before_model_request hook） ─────────────
    # v1.0.16 教训：辅助方法必须放在 @HookHandler/@Tool 装饰器之前——
    # 装饰器绑定的是紧随其后的函数，曾把 _full_text_within_limit 注册成
    # inject_file_context hook 本体（本地直调测试发现不了，真机必炸）。

    def _memo_get(self, session_id: str, query_key: str) -> Optional[str]:
        """查注入去重缓存：TTL 内命中返回上次注入文本，否则 None。"""
        if not bool(self.config.reader.inject_memo_enabled):
            return None
        item = self._inject_memo.get((session_id, query_key))
        if item is None:
            return None
        ts, text = item
        ttl = max(1, int(fr_consts.INJECT_MEMO_TTL))
        if time.time() - ts > ttl:
            self._inject_memo.pop((session_id, query_key), None)
            return None
        return text

    def _memo_put(self, session_id: str, query_key: str, text: str) -> None:
        """写注入去重缓存：LRU 上限 128 条，超限先淘汰最旧。"""
        if not bool(self.config.reader.inject_memo_enabled) or not text:
            return
        if len(self._inject_memo) >= 128:
            oldest_key = min(self._inject_memo, key=lambda k: self._inject_memo[k][0])
            self._inject_memo.pop(oldest_key, None)
        self._inject_memo[(session_id, query_key)] = (time.time(), text)

    def _memo_invalidate_session(self, session_id: str) -> None:
        """文件变动后失效该会话的全部注入缓存（防止注入陈旧内容）。"""
        for key in [k for k in self._inject_memo if k[0] == session_id]:
            self._inject_memo.pop(key, None)

    def _tick_rounds_once(
        self,
        vs: Any,
        query_key: str = "",
        session_id: str = "",
        file_names: Optional[list] = None,
    ) -> bool:
        """轮数去重（v1.0.18 C3，v1.3.0 修订）：同一会话同一问题在 120s 窗口内只计一轮。

        返回是否真的计了一轮。

        v1.3.0 两处修正：
          - key 加入 `session_id`：旧 key 不含会话，A 会话问过「总结一下」之后 B
            会话问同样的话会被误判成"本轮已计数"，轮数不再增长（表现为文件永不过期）；
          - 只给 `file_names` 里的文件计轮：旧版给会话内**所有**文件 +1，没被问到
            的文件也跟着提前过期。

        旧逻辑的问题（v1.0.18 已修一半）：hook 与 tool 各 +1、且每次 attempt 都 +1，
        5 轮配额实际 2-3 轮就用光 → 文件提前过期 → 用户重发 → 重新解析 + 重新 embedding。
        """
        key = ("__round__", session_id, query_key.strip() or str(time.time() // 120))
        item = self._inject_memo.get(key)
        now = time.time()
        if item is not None and now - item[0] < 120:
            return False  # 同一问题本轮已计数
        if len(self._inject_memo) >= 128:
            oldest_key = min(self._inject_memo, key=lambda k: self._inject_memo[k][0])
            self._inject_memo.pop(oldest_key, None)
        self._inject_memo[key] = (now, "")
        if file_names:
            for name in file_names:
                vs.increment_rounds(name)
        else:
            vs.increment_rounds()
        return True

    def _full_text_within_limit(self, vs: Any) -> Optional[str]:
        """直注判定：会话内所有文件全文合计 ≤ direct_inject_max_chars 时返回拼接全文，否则 None。

        小文件全文直注（v1.0.14）：检索只取 Top-K 块，小文件场景反而丢内容——
        全文直接可见比「相关度排序」更符合预期；同时省一次查询 embedding 调用
        （拥塞期查询也会超时，直注路径完全绕开）。
        """
        limit = int(self.config.reader.direct_inject_max_chars)
        if limit <= 0 or not vs.files:
            return None
        # v1.0.18：阈值判定用原文长度（source_chars），overlap 合并会让 join(chunks) 膨胀约 20%
        total = sum(entry.total_chars() for entry in vs.files.values())
        if total > limit:
            return None
        parts: list[str] = []
        for fname, entry in vs.files.items():
            parts.append(f"《{fname}》全文：\n{entry.full_text()}")
        return "\n\n".join(parts)

    @staticmethod
    def _sample_text_for_summary(entry: Any, max_chars: int) -> str:
        """为概要生成取样源文本：头 / 中 / 尾三段均匀取样拼接。

        大文件全文直接喂摘要 LLM token 开销大且易撞上下文限制；
        首尾段保留开头与结尾信息，中段保留主体内容。
        """
        full = entry.full_text()
        if len(full) <= max_chars:
            return full
        seg = max_chars // 3
        head = full[:seg]
        mid_start = max(0, (len(full) - seg) // 2)
        mid = full[mid_start : mid_start + seg]
        tail = full[-seg:]
        return f"{head}\n……（中略）……\n{mid}\n……（中略）……\n{tail}"

    async def _generate_file_summary(self, entry: Any) -> str:
        """为单个大文件生成 LLM 概要；失败返回空串（静默降级，不影响检索）。"""
        source_chars = max(1000, int(fr_consts.SUMMARY_SOURCE_CHARS))
        max_len = max(100, int(self.config.reader.summary_max_chars))
        # v1.11.1：max_tokens 不再等于「字数」。真机 11-29 14:33 证据：宿主给出
        # `max_tokens=500，任务=utils`，模型是带思考的 LongCat-2.5，500 个 token 全花在
        # reasoning 上，正文为空——而日志照旧打「已生成…（0 字）」，看起来像成功。
        # 中文 1 字约 1~1.5 token，再给思考留余量：2 倍 + 1200 下限。
        token_budget = max(max_len * 2, 1200)
        source = self._sample_text_for_summary(entry, source_chars)
        if not source.strip():
            return ""
        prompt = (
            "请为以下文档内容写一段简洁的中文概要，概括文档的主题、结构与主要内容，"
            f"不超过 {max_len} 字，不要逐句罗列，直接输出概要正文：\n\n"
            f"文档名：{entry.file_name}\n\n{source}"
        )
        try:
            result = await self.ctx.llm.generate(prompt=prompt, max_tokens=token_budget)
            if not isinstance(result, dict) or not result.get("success"):
                self.ctx.logger.warning(
                    "文件 %s 概要生成失败: %s", entry.file_name, result if not isinstance(result, dict) else result.get("reasoning", "unknown")
                )
                return ""
            text = str(result.get("response", "")).strip()
            # v1.11.1：success=True 但正文为空是本次真机的实际形态（思考预算吃满）。
            # 这不能算成功——旧版在这里直接打「已生成…（0 字）」，排查时看不出异常。
            if not text:
                self.ctx.logger.warning(
                    "文件 %s 概要返回空文本（模型可能把 %d token 预算用在思考上），本次按失败处理",
                    entry.file_name,
                    token_budget,
                )
                return ""
            if len(text) > max_len:
                text = text[:max_len]
            self.ctx.logger.info(
                "已生成文件 %s 的概要（%d 字）", entry.file_name, len(text)
            )
            return text
        except Exception as e:  # noqa: BLE001
            self.ctx.logger.warning("文件 %s 概要生成异常（静默降级）: %s", entry.file_name, e)
            return ""
        finally:
            # 大文件只需一次全文用于头/中/尾取样；缓存与 chunks 永久并存等于多一份正文。
            try:
                if entry.total_chars() > max(1, int(self.config.reader.direct_inject_max_chars)):
                    entry.release_full_text_cache()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _summary_scope(entry: Any, session_id: str = "", conversation_id: str = "") -> str:
        """概要任务作用域：会话 + 文件名 + entry 代次。

        `conversation_id` 保留参数以兼容调用方，但**不参与键**：replyer hook 只能
        拿到 session_id，入库路径有 conversation_id，若两者参与键就会对同一 entry
        起两份概要任务。entry.upload_time 已能区分同名文件的不同代次。
        """
        del conversation_id
        return f"{session_id}|{entry.file_name}|{float(getattr(entry, 'upload_time', 0.0)):.6f}"

    def _summary_cooling(self, entry: Any, session_id: str = "", conversation_id: str = "") -> bool:
        """概要失败冷却判断（v1.0.18 C4）：冷却期内不再尝试生成。"""
        interval = float(fr_consts.SUMMARY_RETRY_INTERVAL)
        if interval <= 0:
            return False
        last_fail = self._summary_failed_ts.get(self._summary_scope(entry, session_id, conversation_id))
        return last_fail is not None and (time.time() - last_fail) < interval

    def _ensure_summary_async(self, entry: Any, session_id: str = "", conversation_id: str = "") -> bool:
        """为单个大文件启动后台概要任务（v1.6.0 作用域化）。"""
        scope = self._summary_scope(entry, session_id, conversation_id)
        if entry.summary or scope in self._summary_pending or self._summary_cooling(entry, session_id, conversation_id):
            return False
        self._summary_pending.add(scope)

        async def _run() -> None:
            try:
                summary = await self._generate_file_summary(entry)
                if summary:
                    entry.summary = summary
                    self._summary_failed_ts.pop(scope, None)
                    if session_id and conversation_id:
                        # v1.13.0：概要落盘（重启后不用重新生成）
                        await self._persist_session_async(session_id, conversation_id)
                else:
                    self._summary_failed_ts[scope] = time.time()
            except Exception as e:  # noqa: BLE001
                self._summary_failed_ts[scope] = time.time()
                self.ctx.logger.warning("文件 %s 概要后台生成异常（已进入冷却）: %s", entry.file_name, e)
            finally:
                self._summary_pending.discard(scope)
                self._summary_tasks.pop(scope, None)

        self._summary_tasks[scope] = self._spawn_bg(_run())
        return True

    async def _ensure_summary(self, vs: Any, session_id: str = "", conversation_id: str = "") -> None:
        if not bool(self.config.reader.summary_enabled):
            return
        limit = max(1, int(self.config.reader.direct_inject_max_chars))
        # v2.0.0：原 summary_await_on_inject（注入时同步等概要）已删——始终异步生成，不卡 BLOCKING hook
        for entry in vs.files.values():
            if entry.total_chars() <= limit or entry.summary:
                continue
            self._ensure_summary_async(entry, session_id, conversation_id)

    def _cancel_summaries(self, session_id: str, conversation_id: str = "", file_name: str = "") -> None:
        """取消已删除/覆盖文件的概要任务，防止旧任务持有 entry 并回写新 entry。"""
        prefix = f"{session_id}|"
        for scope, task in list(self._summary_tasks.items()):
            if not scope.startswith(prefix):
                continue
            if file_name and f"|{file_name}|" not in scope:
                continue
            task.cancel()
            self._summary_tasks.pop(scope, None)
            self._summary_pending.discard(scope)
            self._summary_failed_ts.pop(scope, None)

    # ─── 混合检索（v1.3.0 批次 2） ──────────────────────────────
    # 以下都是普通辅助方法：必须排在 inject_file_context 的 @HookHandler 之前
    # （装饰器只认紧贴其后的 def，插队会让组件静默绑错人）。
    _RE_REFERENCE = re.compile(r"这|那|它|上面|刚才|前面|该|此|第[一二三四五六七八九十百\d]{1,3}[章节页条]")

    def _hybrid_enabled(self) -> bool:
        """BM25 总开关：运行期命令（/file_bm25）覆盖优先于配置文件。

        为什么要有运行期覆盖：已部署实例的 config.toml 不会自动补新键，只改
        Field(default) 对老实例完全无效——体感变差时必须有一条**立刻可用**的退路。
        """
        if self._hybrid_override is not None:
            return bool(self._hybrid_override)
        return bool(self.config.reader.hybrid_retrieve_enabled)

    @classmethod
    def _collect_user_queries(cls, items: list, limit: int = 2) -> list[str]:
        """按时间顺序取最近 N 条用户正文（用于追问改写）。

        v1.11.2：与 `_extract_last_user_query` 一样改为「拼全部段 + 剥 `<message …>` 头」。
        否则追问改写会把上一轮的 `<message …>` 头拼进新 query，越拼越没语义。
        """
        out: list[str] = []
        for item in reversed(items or []):
            if not isinstance(item, dict):
                continue
            if item.get("item_type") in ("UserMessageItem", "user"):
                text = cls._user_text_of(item)
                if text:
                    out.append(text)
            if len(out) >= limit:
                break
        out.reverse()
        return out

    def _rewrite_query(self, items: list, current: str) -> tuple[str, str]:
        """追问改写：「那第三章呢」→「上一问 + 当前问」。返回 (改写后, 原始)。

        刻意**不调 LLM**：注入 hook 是 BLOCKING 且只有 11s 预算，为改写再搭一次
        模型调用会把超时风险直接顶满。规则触发的收益已经覆盖了绝大部分追问形态。
        """
        cur = str(current or "").strip()
        if not cur or not bool(self.config.reader.query_rewrite_enabled):
            return cur, cur
        prev_queries = self._collect_user_queries(items, limit=2)
        prev = prev_queries[0] if len(prev_queries) >= 2 else ""
        if not prev or prev == cur or cur in prev:
            return cur, cur
        need = (
            len(cur) <= 12
            or bool(self._RE_REFERENCE.search(cur))
            or (len(cur) <= 20 and cur.endswith(("呢", "吗")))
        )
        if not need:
            return cur, cur
        return f"{prev} {cur}", cur

    def _record_diag(self, diag: dict) -> None:
        """记录一条检索诊断（环形缓冲 20 条）。"""
        try:
            self._retrieval_diag.append(diag)
        except Exception:  # noqa: BLE001  诊断绝不能影响主流程
            pass

    async def _retrieve_hybrid(self, vs: Any, query: str, session_id: str = "") -> tuple[list, dict]:
        """向量 + 词法 RRF 融合检索。返回 `(hits, diag)`。

        降级矩阵（向量 / 词法）：
          | 可用 | 可用 | → RRF 融合
          | 可用 | 停用 | → 纯向量 + 阈值
          | 失败 | 可用 | → **纯词法**（v1.3.0 新增：embedding 拥塞时代码/报错码类问题仍能答）
          | 失败 | 停用 | → 空（调用方走概要兜底）
        """
        started = time.time()
        cand_k = max(1, int(fr_consts.HYBRID_CANDIDATE_K))  # v2.0.0 固定常量
        try:
            top_k = max(1, int(self.config.reader.retrieve_top_k or 6))
        except (TypeError, ValueError):
            top_k = 6

        use_lexical = self._hybrid_enabled()
        vector_enabled = self._vector_enabled()
        # v1.12.0：embed_mode=off 时连查询 embedding 都不调（BLOCKING hook 省掉最长 8s 的等待）
        qvec = await self._embed_query(query) if vector_enabled else None
        if qvec is not None:
            stored_dim = int(getattr(vs, "vector_dim", 0) or 0)
            qdim = len(qvec)
            if stored_dim and (stored_dim < 0 or qdim != stored_dim):
                # v1.13.0：嵌入模型换了（维度不同/库内混合维度）→ 旧向量作废：
                # 本轮退回纯词法，丢弃旧向量并后台按新模型重算（D3）
                self.ctx.logger.warning(
                    "向量维度不一致（库内 %s 维 vs 当前查询 %d 维，嵌入模型可能已更换）：旧向量作废，本轮退回纯词法并后台重算",
                    stored_dim if stored_dim > 0 else "混合",
                    qdim,
                )
                qvec = None
                self._invalidate_vectors_bg(vs, reason=f"库内{stored_dim}维/查询{qdim}维")
        # v1.6.0：词法与向量的 CPU/大数组工作一起移出事件循环，并在同一索引代际
        # 与同一把锁下执行；查询 embedding 的网络等待不在锁内。
        lexical_hits, vector_hits = await asyncio.to_thread(
            vs.retrieve_both, qvec, query, cand_k, use_lexical=use_lexical
        )
        lexical_active = bool(getattr(vs, "lexical_active", False))

        if qvec is None:
            # v1.12.0（D7）：词法确实跑了（启用且未被停用）就算「已检索但无命中」，
            # 标 lexical 而不是 unavailable——概要兜底只留给两路全挂。
            mode = "lexical" if (lexical_hits or (use_lexical and lexical_active)) else "unavailable"
        elif not lexical_hits:
            mode = "vector"
        else:
            mode = "hybrid"

        fused = rrf_fuse(vector_hits, lexical_hits, rrf_k=int(fr_consts.RRF_K))
        gated = apply_relevance_gate(
            fused,
            min_score=float(self.config.reader.retrieve_min_score or 0.0),
            min_ratio=float(self.config.reader.retrieve_min_ratio or 0.0),
        )
        hits = gated[:top_k]

        sources: dict[str, int] = {}
        for h in hits:
            key = str(h.get("source", "?"))
            sources[key] = sources.get(key, 0) + 1
        diag = {
            "ts": time.time(),
            "session_id": session_id,
            "query": query,
            "mode": mode,
            "embed_mode": self._embed_mode(),
            "vector_enabled": vector_enabled,
            "lexical_active": lexical_active,
            "vector_candidates": len(vector_hits),
            "lexical_candidates": len(lexical_hits),
            "fused": len(fused),
            "after_gate": len(gated),
            "kept": len(hits),
            "top1_score": round(gated[0]["score"], 4) if gated else 0.0,
            "elapsed_ms": int((time.time() - started) * 1000),
            "sources": sources,
        }
        return hits, diag

    def _parsing_for(self, session_id: str) -> list[dict[str, Any]]:
        """取该会话正在解析的文件记录（v1.3.9）。

        顺带裁剪异常陈旧条目：任务正常结束会在 finally 里 pop，能留下的只有
        「进程异常/取消路径漏掉」的情况；超过 3 小时视为泄漏，删掉并告警，
        否则公告会永远说「正在解析」。
        """
        if not self._parsing:
            return []
        now = time.time()
        for token, rec in list(self._parsing.items()):
            if now - float(rec.get("started_at") or 0) > 3 * 3600:
                self._parsing.pop(token, None)
                self.ctx.logger.warning(
                    "[v1.3.9] 清理陈旧的「正在解析」记录：%s（session=%s）",
                    rec.get("name"), rec.get("session_id"),
                )
        return [rec for rec in self._parsing.values() if rec.get("session_id") == session_id]

    @staticmethod
    def _parsing_notice(records: list[dict[str, Any]]) -> str:
        """把「正在解析」状态拼成一句给 Planner 的公告（几十字，不注正文）。"""
        names = "、".join(f"《{str(r.get('name') or '未命名')}》" for r in records[:3])
        if len(records) > 3:
            names += f" 等 {len(records)} 个"
        waited = max(0, int(time.time() - min(float(r.get("started_at") or 0) for r in records)))
        # 60 秒以内说秒，超过说分钟——26 分钟的解析说「1560 秒」没有信息量
        span = f"{waited} 秒" if waited < 90 else f"{waited // 60} 分钟"
        return (
            f"{names} 正在解析入库（已等待约 {span}），当前还检索不到内容。"
            "这不等于文件读不到：不要断言内容缺失，也不要重复调用文件读取工具；"
            "需要回应时说明还在读、稍后再问即可。"
        )

    @HookHandler(
        "maisaka.planner.before_request",
        name="announce_file_context",
        mode=HookMode.BLOCKING,
        order=HookOrder.EARLY,
        error_policy=ErrorPolicy.SKIP,
        timeout_ms=2000,
    )
    async def announce_file_context(self, **kwargs: Any) -> dict[str, Any]:
        """向 Planner 公告「本会话文件状态」（v1.3.2 / v1.3.9）。

        真机 11-02 21:39 实测：文件全文已直注 replyer（2264 字）且答得正确，
        但 Planner 上下文里没有这份内容 —— 它据此判定「模型没读到却编了标题」，
        触发 `recall_last_message` 撤回重答。**只注入 replyer 会造成两侧信息不对称，
        Planner 的自我校对反而制造故障。**

        这里只注入一句公告（几十字），**不注入正文**：Planner 只需要知道
        「内容已有供给」，逐轮 attempt 灌全文会把 token 打爆。

        v1.3.9 补另一种状态：「已经收到、但还在解析」。真机 11-03 那个 19MB PDF
        解析了 26 分钟，这段时间 store 里空无一物，Planner 只能断言「群文件我读不到」，
        然后绕去联网搜索。有了这条状态它至少知道该说「还在读」。
        """
        try:
            session_id = str(kwargs.get("session_id") or "")
            items = kwargs.get("items")
            if not session_id or not isinstance(items, list):
                return {"action": "continue"}
            if self._already_injected(items):
                return {"action": "continue"}

            vs = None
            for (sid, _cid), candidate in self._store._sessions.items():
                if sid == session_id:
                    vs = candidate
                    break
            # v1.3.9：把「正在解析」也算作一种可用状态——否则长解析期间这里直接 return，
            # Planner 对文件一无所知（真机 11-03 就是这样绕去联网搜索的）。
            parsing = self._parsing_for(session_id)
            has_files = vs is not None and bool(vs.files)
            if not has_files and not parsing:
                return {"action": "continue"}

            parts: list[str] = []
            # v1.11.0：群聊默认不公告「已读入文件」。群里的文件不一定是发给 bot 的
            # （`enable_group` 只管「读不读」，不管「是否为你而读」），公告等于替上传者
            # 把文件推到 Planner 面前，它会主动拿别人的文件接话。
            # 「正在解析」状态**不压**（见下方 parsing 分支）：那条防的是模型断言内容缺失，
            # 压掉会制造反向误判。
            announce_loaded = (
                bool(getattr(self.config.reader, "announce_in_group", False))
                or not self._is_group_session(session_id)
            )
            if has_files and announce_loaded:
                supply = (
                    "全文会在生成回复时自动附上"
                    if self._full_text_within_limit(vs) is not None
                    else "相关片段会按你的问题检索后自动附上"
                )
                # v1.5.1：音频与文档分开公告。真机 11-16 22:01：公告只说「已读入
                # mp3（817 字）」，planner 按「mp3 不可能有文本」的常识自我否定
                # （reasoning 原文「我没有耳朵，听不了音频」「817 字可能是歌词/元数据？」），
                # 首轮回复只围绕文件名，靠自发调 search_file 才拿到赏析正文。
                # 音频必须明说「已经被听过、文本就是听的结果」，模型才敢据此作答。
                audio_entries = [e for e in vs.files.values() if getattr(e, "is_audio", False)]
                video_entries = [e for e in vs.files.values() if getattr(e, "is_video", False)]
                # v1.10.0：图片单列（`file` 段直送的图片文件整份都是 VLM 描述）
                image_entries = [e for e in vs.files.values() if getattr(e, "is_image", False)]
                doc_entries = [
                    e for e in vs.files.values()
                    if not getattr(e, "is_audio", False)
                    and not getattr(e, "is_video", False)
                    and not getattr(e, "is_image", False)
                ]
                if doc_entries:
                    names = [str(e.file_name) for e in doc_entries]
                    total = sum(int(e.total_chars()) for e in doc_entries)
                    listed = "、".join(f"《{n}》" for n in names[:3])
                    if len(names) > 3:
                        listed += f" 等 {len(names)} 个"
                    parts.append(
                        f"本会话已读入文件：{listed}（合计约 {total} 字）。{supply}，"
                        "需要具体内容时用 search_file 检索；要多次检索或会返回大量原文，"
                        "派 subagent 并把 search_file 授权给它。"
                    )
                if audio_entries:
                    names = [str(e.file_name) for e in audio_entries]
                    total = sum(int(e.total_chars()) for e in audio_entries)
                    listed = "、".join(f"《{n}》" for n in names[:3])
                    if len(names) > 3:
                        listed += f" 等 {len(names)} 个"
                    parts.append(
                        f"本会话的音频文件：{listed} 已由音频理解模型完整听过，"
                        f"并转成理解文本入库（合计约 {total} 字，转写或赏析）。{supply}。"
                        "你可以据此谈论音频内容、给出听感与评价，不要声称自己听不了音频；"
                        "需要具体内容时用 search_file 检索；要多次检索或会返回大量原文，"
                        "派 subagent 并把 search_file 授权给它。"
                    )
                # v1.8.0：视频与音频同理——明说「已看过、文本就是看+听的结果」，
                # 否则 planner 会按「视频不可能有文本」的常识自我否定（v1.5.1 教训翻版）。
                if video_entries:
                    names = [str(e.file_name) for e in video_entries]
                    total = sum(int(e.total_chars()) for e in video_entries)
                    listed = "、".join(f"《{n}》" for n in names[:3])
                    if len(names) > 3:
                        listed += f" 等 {len(names)} 个"
                    parts.append(
                        f"本会话的视频文件：{listed} 已由视频理解模型完整看过（画面+音轨），"
                        f"并转成理解文本入库（合计约 {total} 字，画面描述与语音转写）。{supply}。"
                        "你可以据此谈论视频内容，不要声称自己看不了视频；"
                        "需要具体内容时用 search_file 检索；要多次检索或会返回大量原文，"
                        "派 subagent 并把 search_file 授权给它。"
                    )
                # v1.10.0：图片与音视频同理——明说「已看过并描述成文本」，
                # 否则 planner 会按「图片不可能有文本」自我否定（v1.5.1 教训第三次翻版）。
                if image_entries:
                    names = [str(e.file_name) for e in image_entries]
                    total = sum(int(e.total_chars()) for e in image_entries)
                    listed = "、".join(f"《{n}》" for n in names[:3])
                    if len(names) > 3:
                        listed += f" 等 {len(names)} 个"
                    parts.append(
                        f"本会话的图片文件：{listed} 已由视觉模型看过并写成描述文本入库"
                        f"（合计约 {total} 字）。{supply}。"
                        "你可以据此谈论画面内容（物体、文字、布局、图表数据），"
                        "不要声称自己看不了图片；"
                        "需要具体内容时用 search_file 检索；要多次检索或会返回大量原文，"
                        "派 subagent 并把 search_file 授权给它。"
                    )
            if parsing:
                parts.append(self._parsing_notice(parsing))
            # v1.11.0：群聊压掉「已读入文件」后，若又没有解析中的文件，parts 会是空列表——
            # `_inject_items` 无条件追加一条 item，不拦就会注入一条空公告。
            if not parts:
                return {"action": "continue"}
            return self._inject_items(items, kwargs, "".join(parts), kind="planner-notice")
        except Exception as e:  # noqa: BLE001
            self.ctx.logger.error("向 Planner 公告文件状态失败: %s", e)
            return {"action": "continue"}

    @HookHandler(
        "maisaka.replyer.before_model_request",
        name="inject_file_context",
        mode=HookMode.BLOCKING,
        order=HookOrder.EARLY,
        error_policy=ErrorPolicy.SKIP,
        # v1.0.18：显式超时（查询 embedding 单次 8s + 检索/拼装余量），防止 BLOCKING hook 卡死请求
        timeout_ms=11000,
    )
    async def inject_file_context(self, **kwargs: Any) -> dict[str, Any]:
        """检索相关文件内容，注入 LLM 上下文。

        参考 runtime-gotchas 2：传的是 items 而非 messages；
        只回 modified_kwargs["items"]；带幂等标记避免重试叠加。
        """
        try:
            session_id = str(kwargs.get("session_id") or "")
            items = kwargs.get("items")
            if not session_id or not isinstance(items, list):
                return {"action": "continue"}

            # v1.3.0：解析失败通知优先处理——即使本会话已经没有文件库，也要让模型
            # 知道「用户传过文件但没读进来」，否则用户追问时模型只能凭空猜。
            # silent_errors=false 时失败已经发过群消息了，这里不再重复注入。
            if bool(self.config.reader.silent_errors):
                notice_text = self._take_notice(session_id)
                if notice_text:
                    # v1.11.4：投递此前无任何日志。真机 11-29 17:12 出现「文件嗅探
                    # 失败，模型却回『收到了』」，无法判断是没投递还是投递了没理。
                    # 记一条，名字与条数留痕。
                    self.ctx.logger.info(
                        "投递文件失败通知 %d 条（会话 %s）：%s",
                        notice_text.count("[文件状态]"),
                        session_id,
                        notice_text.replace("\n", " | "),
                    )
                    return self._inject_items(items, kwargs, notice_text, kind="notice")

            # 找当前会话的向量库
            vs = None
            for (sid, _cid), candidate in self._store._sessions.items():
                if sid == session_id:
                    vs = candidate
                    break
            if vs is None or not vs.files:
                return {"action": "continue"}

            # 幂等（v1.3.0）：先看 item_id 前缀——与正文内容解耦，改文案不会破坏幂等
            # （旧版靠正文里的 marker 判重，marker 被配成空串就变成永不注入）。
            if self._already_injected(items):
                return {"action": "continue"}

            # 直注路径（v1.0.14）：全文合计 ≤ 阈值 → 不做检索、不调查询 embedding，
            # 直接把文件全文注入。注意 query 为空（如纯表情消息）时也落这里兜底。
            full_text = self._full_text_within_limit(vs)
            if full_text:
                # v1.3.0：事实式文案，不带分数/编号/「供参考」——模型会复述这些元信息
                inject_text = "以下是本会话已读过的文件内容：\n\n" + full_text
                self.ctx.logger.info(
                    "文件全文直注（%.0f 字 ≤ 阈值 %d），跳过检索",
                    sum(e.total_chars() for e in vs.files.values()),
                    int(self.config.reader.direct_inject_max_chars),
                )
                self._touch_injected(vs, list(vs.files.keys()), session_id, "direct-inject")
                return self._inject_items(items, kwargs, inject_text, kind="direct")

            # 用最近一条用户消息做查询（v1.11.2：拼全部文本段并剥掉 `<message …>` 头）
            raw_query = self._extract_last_user_query(items)
            # 两类「本轮没有真实提问」的形态，都改用文件概览兜底：
            #   1. v1.11.1：插件 proactive 唤醒轮，最后一条 user item 是
            #      `<plugin_proactive_task …>插件请求你主动处理一轮聊天…` 元指令；
            #   2. v1.11.2：用户只发了文件、还没说要干什么，最后一条 user item 是
            #      `[文件] 附件，大小: N` 占位文本（真机 11-29 15:38 就是这一种）。
            # 两种文本拿去 embed 一份 16 万字的文档都几乎必然无命中，而无命中就不注入
            # （v1.3.0 的决策），于是模型手上什么都没有，只能回「你到底想让我从里面找啥」。
            if raw_query and (
                self._is_file_ready_proactive(raw_query)
                or self._is_file_placeholder_query(raw_query)
            ):
                self.ctx.logger.info(
                    "仅文件消息/唤醒轮：注入文件概览代替检索（避免拿占位文本或元指令当查询）"
                )
                return self._inject_items(
                    items, kwargs, self._build_ready_overview(vs), kind="ready-overview"
                )
            if not raw_query:
                return {"action": "continue"}
            query, _original = self._rewrite_query(items, raw_query)

            # 注入去重（v1.0.18 C3）：同一会话同一问题 TTL 内直接复用上次注入文本。
            # hook 每次 attempt 都会重跑、Planner 与回复各触发一次——旧幂等只挡 items 内的
            # marker，挡不住跨触发的重复 embedding 与重复检索。
            # memo key 用改写后的查询：同一句话在不同上下文里检索结果不该共用缓存
            memo_key = query.strip()
            memo_text = self._memo_get(session_id, memo_key)
            if memo_text:
                self.ctx.logger.info("文件注入命中去重缓存（同会话同问题 TTL 内），跳过检索")
                return self._inject_items(items, kwargs, memo_text, kind="context")

            # 大文件概要（v1.0.17）：检索前先确保大文件有概要（异步生成、失败静默），
            # 有概要时即使本次检索无命中也能给 LLM 一个整体认识
            await self._ensure_summary(vs, session_id)
            summaries = [
                (fname, entry.summary)
                for fname, entry in vs.files.items()
                if entry.summary
            ]

            hits, diag = await self._retrieve_hybrid(vs, query, session_id)
            diag["raw_query"] = _original
            self._record_diag(diag)

            if not hits:
                # v1.3.0：**无命中就不再注入**。旧版会用概要顶上，等于给模型一份
                # 它无法定位、无法引用的内容，反而诱导它编。只有两路检索都不可用
                # （embedding 失败且词法也不可用）才用概要兜底。
                if diag["mode"] == "unavailable" and summaries:
                    parts = ["以下是本会话已读过的文件概要："]
                    for fname, s in summaries:
                        parts.append(f"《{fname}》概要：\n{s}")
                    inject_text = "\n\n".join(parts)
                    self._memo_put(session_id, memo_key, inject_text)
                    self._touch_injected(vs, [f for f, _ in summaries], session_id, memo_key)
                    return self._inject_items(items, kwargs, inject_text, kind="summary")
                # 未命中分支的日志级别不能低于命中分支（否则"没检索到"永远查不出来）
                self.ctx.logger.warning(
                    "检索无命中，本次不注入（mode=%s，向量候选=%d，词法候选=%d，融合后=%d）",
                    diag["mode"],
                    diag["vector_candidates"],
                    diag["lexical_candidates"],
                    diag["after_gate"],
                )
                return {"action": "continue"}

            # 拼接注入文本（v1.3.0 去机器味）：不带分数、不带编号、不带「供参考」，
            # 同一文件的多块合并到同一标题下。
            parts = ["以下是本会话已读过的文件内容："]
            for fname, s in summaries:
                parts.append(f"《{fname}》概要：\n{s}")
            by_file: dict[str, list[str]] = {}
            for h in hits:
                by_file.setdefault(str(h.get("file_name")), []).append(str(h.get("text", "")))
            for fname, texts in by_file.items():
                parts.append(f"《{fname}》\n" + "\n".join(texts))
            if diag.get("mode") == "lexical":
                parts.append(self._KEYWORD_MODE_NOTE)
            inject_text = "\n\n".join(parts)
            self._memo_put(session_id, memo_key, inject_text)
            self._touch_injected(vs, list(by_file.keys()), session_id, memo_key)
            return self._inject_items(items, kwargs, inject_text, kind="context")
        except Exception as e:  # noqa: BLE001
            self.ctx.logger.error("注入文件上下文失败: %s", e, exc_info=True)
            return {"action": "continue"}

    @staticmethod
    def _item_text(item: Any) -> str:
        if not isinstance(item, dict):
            return ""
        parts = item.get("parts") or []
        texts = []
        for p in parts:
            if isinstance(p, dict) and p.get("type") == "text":
                texts.append(str(p.get("text", "")))
        return " ".join(texts)

    #: v1.11.2：宿主把一条消息序列化成「`<message msg_id=… user=…>` 头 + 正文」，
    #: 文件消息更狠——正文被拆成独立段，整条 item 长这样（真机 11-29 15:38 记录）：
    #:     parts[0] = "<message msg_id=\"1000000001\" time=\"15:38:08\" user=\"用户B\">\n"
    #:     parts[1] = "[文件] 附件，大小: 1190685"
    #: 旧版只取第一个非空 text part ⇒ 检索 query 变成那个头，零语义。
    _RE_MESSAGE_HEADER = re.compile(r"^<message\b[^>]*>\s*", re.IGNORECASE)

    #: v1.11.2：整条消息只有一个文件占位文本（用户发了文件但还没提问）。
    #: 带正文的形态不匹配（`[文件] x.pdf，大小: 1 帮我总结` 要照常检索）。
    _RE_FILE_PLACEHOLDER_ONLY = re.compile(
        r"^\[(?:文件|视频|音频|图片|附件|unsupported)\]"
        r"(?:\s*文件:)?\s*[^，,]{0,120}"
        r"(?:，\s*大小:\s*\d+)?\s*$",
        re.IGNORECASE,
    )

    @classmethod
    def _user_text_of(cls, item: Any) -> str:
        """把一条 user item 的全部文本段拼成正文，并剥掉宿主加的 `<message …>` 头。"""
        if not isinstance(item, dict):
            return ""
        texts = [
            str(p.get("text", ""))
            for p in (item.get("parts") or [])
            if isinstance(p, dict) and p.get("type") == "text"
        ]
        joined = "\n".join(t for t in texts if t.strip()).strip()
        return cls._RE_MESSAGE_HEADER.sub("", joined).strip()

    @classmethod
    def _extract_last_user_query(cls, items: list[Any]) -> str:
        """取最后一条用户消息的正文（v1.11.2：拼全部段并剥 `<message …>` 头）。"""
        for item in reversed(items or []):
            if not isinstance(item, dict):
                continue
            if item.get("item_type") in ("UserMessageItem", "user"):
                text = cls._user_text_of(item)
                if text:
                    return text
        return ""

    @classmethod
    def _is_file_placeholder_query(cls, text: str) -> bool:
        """整条消息只是一个文件占位文本（用户发了文件，还没说要干什么）。"""
        t = str(text or "").strip()
        return bool(t) and bool(cls._RE_FILE_PLACEHOLDER_ONLY.match(t))

    @staticmethod
    def _is_file_ready_proactive(text: str) -> bool:
        """本轮是否为「文件就绪」唤醒（v1.11.1）。

        宿主把 proactive 任务正文当一条普通 user item 塞进上下文，所以
        `_extract_last_user_query` 会把它当用户提问取出来。判定条件是
        `<plugin_proactive_task …>` 且 plugin_id 是本插件——别的插件的主动任务
        （定时提醒等）不该触发文件概览。
        """
        t = str(text or "")
        return "<plugin_proactive_task" in t and 'plugin_id="org.mai-mai.file-reader"' in t

    def _build_ready_overview(self, vs: Any) -> str:
        """唤醒轮的注入内容：文件名 / 段数 / 字数 / 概要（就绪则附）。

        刻意只给事实，不给「请这样回答」——语气归 persona。
        概要没就绪时明确写出来，免得模型以为这份文件没有内容。
        """
        lines = ["以下是本会话已就绪的文件（本轮由文件解析完成唤醒，用户还没提出具体问题）："]
        for entry in vs.files.values():
            head = f"《{entry.file_name}》{len(entry.chunks)} 段，约 {entry.total_chars()} 字"
            if entry.summary:
                lines.append(f"{head}；概要：{entry.summary}")
            else:
                lines.append(f"{head}；概要尚未生成，需要具体内容请用 search_file 检索")
        return "\n".join(lines)

    @staticmethod
    def _make_system_item(text: str, kind: str = "context") -> dict[str, Any]:
        """构造注入用的 SystemMessageItem。

        v1.3.0：`item_id` 统一带 `file-reader:{kind}:` 前缀。幂等判定改看这个前缀，
        与正文内容彻底解耦——旧版靠正文里的 marker 判重，marker 被配成空串就变成
        「永不注入」，改文案也会跟着失效。
        """
        import datetime
        import uuid

        return {
            "item_type": "SystemMessageItem",
            "meta": {
                "item_id": f"file-reader:{kind}:{uuid.uuid4().hex}",
                "logical_turn_id": None,
                "timestamp": datetime.datetime.now().isoformat(),
            },
            "parts": [{"type": "text", "text": text}],
        }

    # v1.3.0：search_file 工具返回内容时带的标记（代码层常量，不可配置）。
    # 工具结果不是 SystemMessageItem，拿不到我们的 item_id 前缀，只能靠它识别
    # 「模型已经拿到文件内容了」，否则 hook 会紧接着再注入一遍。
    _TOOL_TEXT_MARK = "【文件检索】"

    #: v1.12.0（D5）：纯词法（关键词）检索时给模型的说明，附在注入文本/工具返回末尾。
    #: 只给模型看，不改群回执文案；/file_status 里另有检索模式一行。
    _KEYWORD_MODE_NOTE = "（说明：当前为关键词匹配检索，未做语义检索；同义改写或概括类问法可能搜不到对应内容。）"

    #: v1.11.0：入库完成唤醒 Planner 的最小耗时门槛（秒）。低于这个值说明解析很快，
    #: 用户大概率没经历「等」的过程，多花一次模型调用没有收益。
    #: 用类常量而不是配置键——本次只打算新增两个键，配置面不再膨胀。
    _NOTIFY_MIN_SECONDS = 10.0

    @classmethod
    def _already_injected(cls, items: list) -> bool:
        """幂等判定：item_id 前缀（本插件注过的）+ 正文标记（工具已给过内容）。"""
        for item in items or []:
            if not isinstance(item, dict):
                continue
            meta = item.get("meta")
            if isinstance(meta, dict) and str(meta.get("item_id") or "").startswith("file-reader:"):
                return True
            if cls._TOOL_TEXT_MARK in cls._item_text(item):
                return True
        return False

    @classmethod
    def _inject_items(cls, items: list, kwargs: dict, text: str, kind: str = "context") -> dict[str, Any]:
        """统一构造 modified_kwargs（完整回传，不能只回传改动键）。"""
        modified = dict(kwargs)
        modified["items"] = list(items) + [cls._make_system_item(text, kind)]
        if "item_schema_version" in kwargs:
            modified["item_schema_version"] = kwargs["item_schema_version"]
        return {"action": "continue", "modified_kwargs": modified}

    def _touch_injected(self, vs: Any, file_names: list, session_id: str, query_key: str) -> None:
        """只对**实际被注入**的文件滑动续期并计一轮。

        v1.3.0 修正两点：
          - 旧版 `increment_rounds()` 给会话内**所有**文件加轮，没被问到的文件
            照样过期；
          - 轮数去重 key 不含 session_id，两个会话问同一句话会互相抑制。
        """
        vs.touch_files(list(file_names))
        if not self._tick_rounds_once(vs, query_key, session_id=session_id, file_names=file_names):
            return
        # v1.13.0：滑动续期/轮次变了就后台回写落盘（合并同会话重复请求），重启后过期判定用新鲜时间戳
        self._schedule_persist(vs)

    def _schedule_persist(self, vs: Any) -> None:
        """后台落盘某会话（轻量回写用）：同一会话已有待写任务时合并，不重复排队。"""
        key = self._find_session_key(vs)
        if key is None:
            return
        pending = getattr(self, "_persist_pending", None)
        if pending is None:
            pending = self._persist_pending = set()
        if key in pending:
            return
        pending.add(key)

        async def _run() -> None:
            try:
                await self._persist_session_async(key[0], key[1])
            finally:
                pending.discard(key)

        try:
            self._spawn_bg(_run())
        except Exception:  # noqa: BLE001
            pending.discard(key)

    # ─── 解析失败通知（v1.3.0） ──────────────────────────────────
    def _add_notice(self, session_id: str, name: str, reason: str) -> None:
        """登记一条解析失败通知：只告诉模型，不发群消息。

        为什么不是发群消息：语气归 persona 管，插件刷群等于替 bot 决定说什么。
        模型知道「用户传了《x.epub》但读不了」就够了，说不说由它判断。
        """
        if not session_id:
            return
        notices = self._file_notices.setdefault(session_id, [])
        # 同名文件重新失败 → 覆盖旧条目（保持 delivered=False，让模型重新知道）
        for notice in notices:
            if notice.get("name") == name:
                notice.update({"reason": reason, "ts": time.time(), "delivered": False})
                return
        notices.append({"name": name, "reason": reason, "ts": time.time(), "delivered": False})
        if len(notices) > 10:  # 单会话上限，防无界增长
            del notices[0]

    def _take_notice(self, session_id: str) -> str:
        """取出待投递通知，并立即清理已投递/过期/空条目（v1.6.0）。"""
        notices = self._file_notices.get(session_id) or []
        if not notices:
            self._file_notices.pop(session_id, None)
            return ""
        ttl = max(1, int(fr_consts.PARSE_NOTICE_TTL))
        now = time.time()
        lines: list[str] = []
        keep: list[dict] = []
        for notice in notices:
            if notice.get("delivered") or (now - float(notice.get("ts", 0)) > ttl):
                continue
            notice["delivered"] = True
            # v1.11.4：补一句事实澄清。真机 11-29 17:12：7.4MB 文件嗅探失败后，
            # 模型在同一轮回复「这份七兆的收到了」——它把更早文件的内容当成了这份。
            # 原文案「读取失败：X」只说状态，没说「这条消息是空的」，模型容易圆场。
            lines.append(
                f"[文件状态] 用户上传了《{notice.get('name')}》，读取失败：{notice.get('reason')}。"
                "这条消息没有任何可读内容：不要声称已读到，也不要用更早文件的内容代替它。"
            )
            keep.append(notice)
        if keep:
            self._file_notices[session_id] = keep
        else:
            self._file_notices.pop(session_id, None)
        return "\n".join(lines)

    def _clear_notices(self, session_id: str, name: str = "") -> None:
        """同名文件成功入库、或 /clear_file 时清掉对应通知。"""
        if not session_id:
            return
        if not name:
            self._file_notices.pop(session_id, None)
            return
        notices = self._file_notices.get(session_id) or []
        remaining = [n for n in notices if n.get("name") != name]
        if remaining:
            self._file_notices[session_id] = remaining
        else:
            self._file_notices.pop(session_id, None)

    # ─── 命令 ────────────────────────────────────────────────────
    @Command("clear_file", description="清除当前会话已入库的文件", pattern=r"^\s*[/／]\s*(?:clear_file|clean_file|清文件|清理文件)\s*$")
    async def cmd_clear_file(self, **kwargs: Any) -> tuple[bool, str, int]:
        """清除当前会话所有文件。"""
        session_id = ""
        for key in ("session_id", "user_id", "chat_id", "stream_id"):
            if kwargs.get(key):
                session_id = str(kwargs[key])
                break
        if not session_id:
            return True, "无法定位当前会话，清除失败。", 0

        # v1.13.0：先记下该会话所有对话键，清库后同步删除对应落盘文件（否则重启后又冒出来）
        persist_keys = {k for k in self._store._sessions if k[0] == session_id} | {
            k for k in self._persist_meta if k[0] == session_id
        }
        removed = self._store.drop(session_id)
        for _sid, _cid in persist_keys:
            await asyncio.to_thread(self._delete_persisted, _sid, _cid)
        self._memo_invalidate_session(session_id)  # v1.0.18 C3：清文件后失效注入缓存
        self._clear_notices(session_id)  # v1.3.0：连失败通知一起清掉
        self._cancel_summaries(session_id)
        for item in list(self._embed_retry_queue):
            if item.get("session_id") == session_id:
                self._discard_retry_bundle(item)
        self._embed_retry_queue = [
            item for item in self._embed_retry_queue if item.get("session_id") != session_id
        ]
        # v1.4.0：重发缓存跟着失效——否则重发同一文件会命中"已清理"的条目
        for hk in [k for k in self._hash_index if k[0] == session_id]:
            self._hash_index.pop(hk, None)
        text = f"🗑️ 已清除当前会话 {removed} 个文件块。" if removed else "当前会话没有已入库的文件。"
        await self._reply(str(kwargs.get("stream_id", "") or ""), text)
        return True, text, 2 if removed else 0

    @Command("file_status", description="查看文件读取插件状态（仅管理员）", pattern=r"^\s*[/／]\s*(?:file_status|文件状态|文件读取状态)\s*$", permission="operator")
    async def cmd_status(self, **kwargs: Any) -> tuple[bool, str, int]:
        """状态命令：库规模 / 嵌入模型可用性 / 关键配置。"""
        total_files = sum(len(vs.files) for vs in self._store._sessions.values())
        total_chunks = sum(vs.total_chunks() for vs in self._store._sessions.values())
        sessions = len(self._store._sessions)
        embed_mode = self._embed_mode()
        if embed_mode == "off":
            embed_state = "已关闭（embed_mode=off，纯词法模式）"
        else:
            embed_state = "正常" if self._embedding_ok else f"异常({self._embedding_err})"
        lexical_only_files = sum(
            1 for vs in self._store._sessions.values() for entry in vs.files.values() if not entry.has_vectors
        )
        diag = self._store.diagnostics()
        lines = [
            "📊 文件读取插件状态：",
            f"- 进程 PID: {self._plugin_pid}",
            f"- 会话数: {sessions}",
            f"- 已入库文件: {total_files}",
            f"- 向量块总数: {total_chunks}",
            f"- 数据占用估算: {diag['estimated_bytes'] / 1048576:.1f}MB / {int(self.config.reader.data_budget_mb or 0)}MB",
            f"- 处理槽: 活跃≤{int(self.config.reader.active_file_limit or 0)} / 队列≤{int(self.config.reader.pending_file_limit or 0)}"
            f"（累计接收 {self._load_metrics['accepted']}，队列拒绝 {self._load_metrics['rejected_queue']}，预算拒绝 {self._load_metrics['rejected_memory']}）",
            f"- 临时/重试包磁盘: {self._retry_disk_bytes / 1048576:.1f}MB / {int(self.config.reader.retry_disk_budget_mb or 0)}MB（{len(self._embed_retry_queue)} 项）",
            f"- 持久化落盘: 会话 {len(self._persist_meta)} 个 / {sum(int(v.get('bytes') or 0) for v in self._persist_meta.values()) / 1048576:.1f}MB / 上限 {int(self.config.reader.persist_disk_budget_mb or 0) or '不限'}MB（重启后据此恢复）",
            f"- 嵌入模型: {embed_state}",
            *(
                [f"- 纯词法文件: {lexical_only_files} 个（仅关键词检索可命中，未建立语义向量）"]
                if lexical_only_files
                else []
            ),
            f"- 分块: {self.config.reader.chunk_size}/{self.config.reader.chunk_overlap}",
            f"- PDF 页数上限: {int(self.config.reader.pdf_max_pages or 0) or '不限'}",
            f"- 检索 Top-K: {self.config.reader.retrieve_top_k}",
            f"- 全文直注阈值: {self.config.reader.direct_inject_max_chars} 字" + ("（关闭）" if int(self.config.reader.direct_inject_max_chars) <= 0 else ""),
            f"- 有效时间: {self.config.reader.file_retention_time}min / 最大 {self.config.reader.file_max_rounds} 轮",
            f"- 支持类型: {describe_supported_types()}",
            f"- NapCat 兜底: {'启用' if self.config.napcat.enabled else '停用'} ({self.config.napcat.http_url})",
            f"- 适配器取文件(SnowLuma): {'启用' if self.config.snowluma.enabled else '停用'}",
        ]
        # v1.8.0：视频通道状态 + 今日预算用量（排查「视频为什么没被理解」的第一眼）
        vcfg = self.config.video
        budget_limit = max(0, int(vcfg.daily_budget or 0))
        today = time.strftime("%Y-%m-%d")
        used_today = int(self._video_budget.get("used") or 0) if self._video_budget.get("day") == today else 0
        budget_text = f"{used_today}/{budget_limit}" if budget_limit else "不限"
        key_state = "已配置" if str(vcfg.api_key or "").strip() else "未配置（视频将收到配置指引）"
        lines.append(
            f"- 视频理解: {'启用' if vcfg.enabled else '停用'} (model={vcfg.model}, "
            f"≤{vcfg.max_file_mb}MB/≤{vcfg.max_duration_seconds}s, Key={key_state}, 今日预算={budget_text})"
        )
        # v1.10.0：图片通道状态 + 今日预算用量 + 最近一次统计。
        # 「图为什么没识别」的三个分叉都在这一行里：开关、vlm 任务名、预算/闸门。
        icfg = self.config.image
        self._apply_image_config()  # 状态行必须报**当前配置**的上限，不是上次同步时的
        img_budget = f"{self._image_budget.used_today}/{self._image_budget.limit}" if self._image_budget.limit else "不限"
        img_pdf_ok = pdf_page_render_available()
        # 压缩口径必须写清：`max_image_mb` 现在是**压缩后**的上限，不再是原图硬拒线。
        # 排查「这张 4MB 的图为什么能识别」时，第一个坑就是以为它被拒过。
        if bool(icfg.compress_enabled):
            if fr_image_compress.pil_available():
                _webp = "webp" if fr_image_compress.webp_available() else "webp不可用→jpeg"
                compress_text = (
                    f"压缩≤{int(fr_consts.COMPRESS_MAX_EDGE)}px/"
                    f"{fr_consts.COMPRESS_FORMAT}-q{int(fr_consts.COMPRESS_QUALITY)}"
                    f"~{int(fr_consts.COMPRESS_QUALITY_FLOOR)}（{_webp}）"
                )
            else:
                compress_text = "压缩=不可用（Pillow 缺失，原图直送）"
        else:
            compress_text = "压缩=停用（原图直送、超限即拒）"
        lines.append(
            f"- 图片理解: {'启用' if icfg.enabled else '停用'} (task_name={icfg.task_name}, "
            f"≤{int(icfg.max_images_per_file or 0)} 张/文件, "
            f"压缩后≤{icfg.max_image_mb}MB/张, "
            f"并发{int(fr_consts.IMAGE_CONCURRENCY)}, 今日预算={img_budget})"
            f"｜{compress_text}"
            f"｜扫描件 PDF 整页识别: {'可用' if img_pdf_ok else '不可用（需 pypdfium2 + Pillow）'}"
        )
        last_img = self._last_image_stats
        if last_img is not None and (last_img.candidates or last_img.failed):
            lines.append(f"  └ 最近一次: {last_img.summary()}")
            for note in last_img.notes[:3]:
                lines.append(f"    · {note}")
        if self._embed_retry_queue:
            names = "、".join(
                f"{item['name']}(第{item['attempts']}次{',补向量' if item.get('degraded') else ''})"
                for item in self._embed_retry_queue[:5]
            )
            lines.append(f"- ⏳ 待重试入库: {len(self._embed_retry_queue)} 个 — {names}")
        # v1.3.9：解析中的文件单独列出来。长解析期间「已入库文件 = 0」很容易被误读成文件丢了，
        # 这一行直接回答「是不是还在处理」。
        if self._parsing:
            now = time.time()
            items = sorted(self._parsing.values(), key=lambda r: float(r.get("started_at") or 0))
            shown = "、".join(
                f"《{rec.get('name')}》(已等 {int(now - float(rec.get('started_at') or now))}s)"
                for rec in items[:5]
            )
            lines.append(f"- ⏳ 解析中: {len(items)} 个 — {shown}")
        hint = getattr(self, "_last_file_hint", {}) or {}
        if hint:
            lines.append(
                f"- 最近文件消息: {hint.get('name')} 大小={hint.get('size')} mid={hint.get('mid')} 阶段={hint.get('stage')}"
            )
        # v1.3.0 检索诊断：没有 recall@k 评测集时，这是唯一能回答「为什么没检索到」的窗口。
        # 只输出模式/候选数/分数/耗时，不输出正文。
        override_note = "（运行期覆盖）" if self._hybrid_override is not None else ""
        if embed_mode == "off":
            retrieval_mode = (
                "纯词法(BM25，embed_mode=off 不调用向量模型)"
                if self._hybrid_enabled()
                else "无（向量已关闭且 BM25 已停用）"
            )
        else:
            retrieval_mode = "向量 + 词法(BM25)" if self._hybrid_enabled() else "纯向量"
        lines.append(f"- 检索模式: {retrieval_mode}{override_note}")
        # v1.10.0：分词器状态——「切了 jieba 却没生效」是排查检索变差的第一个分叉点
        _tok_mode = lexical_index.get_tokenizer_mode()
        _tok_ok, _tok_reason = lexical_index.jieba_state()
        if _tok_mode == "jieba":
            lines.append(
                f"- BM25 分词器: jieba"
                f"{'（已预热）' if _tok_ok else f'（未生效：{_tok_reason}，当前用二元组兜底）'}"
            )
        else:
            lines.append("- BM25 分词器: bigram（零依赖默认）")
        total_tokens = 0
        total_postings = 0
        disabled_reason = ""
        for candidate in self._store._sessions.values():
            st = candidate.lexical_state
            total_tokens += int(st.get("tokens") or 0)
            total_postings += int(st.get("postings") or 0)
            if st.get("disabled") and not disabled_reason:
                disabled_reason = str(st.get("reason") or "")
        if disabled_reason:
            lines.append(f"- 词法索引: {total_tokens} tokens / {total_postings} postings（已停用：{disabled_reason}）")
        else:
            lines.append(f"- 词法索引: {total_tokens} tokens / {total_postings} postings")
        if self._retrieval_diag:
            d = self._retrieval_diag[-1]
            lines.append(
                f"- 最近检索: 模式={d['mode']} 向量候选={d['vector_candidates']} "
                f"词法候选={d['lexical_candidates']} 融合={d['fused']}→过阈={d['after_gate']} "
                f"Top1={d['top1_score']} 耗时={d['elapsed_ms']}ms 来源={d['sources']}"
            )
            raw_q = str(d.get("raw_query") or "")
            if raw_q and raw_q != str(d.get("query") or ""):
                lines.append(f"  └ 原始提问: {raw_q[:40]} → 改写: {str(d.get('query'))[:60]}")
            elif str(d.get("query") or ""):
                lines.append(f"  └ 查询: {str(d.get('query'))[:60]}")
        text = "\n".join(lines)
        stream_id = str(kwargs.get("stream_id", "") or "")
        if stream_id:
            await self._reply(stream_id, text)
        return True, text, 2

    @Command(
        "file_bm25",
        description="运行期开关 BM25 词法检索（仅管理员；v1.3.0 回滚开关）：体感变差时可立即退回纯向量，无需改配置文件",
        pattern=r"^\s*[/／]\s*(?:file_bm25|词法检索|混合检索)\s*(?P<state>on|off|开|关|status|状态)?\s*$",
        permission="operator",
    )
    async def cmd_bm25(self, **kwargs: Any) -> tuple[bool, str, int]:
        """BM25 运行期开关。

        为什么命令与配置并存：已部署实例的 config.toml **不会自动补新键**，只改
        Field(default) 对老实例完全无效（宿主只在 config.toml 不存在时才初始化，
        config_version 相同时干脆不写回）。真机上发现混合检索变差时，靠配置关不掉，
        必须有一条立刻生效的退路。这里改的是内存里的覆盖值，重启后回到配置值。
        """
        raw = str(self._command_arg(kwargs, "state") or "").strip().lower()
        if raw in ("off", "关", "false", "0"):
            self._hybrid_override = False
            self._inject_memo.clear()  # 检索通路变了，缓存的注入文本必须作废
            text = "✅ 已关闭 BM25 词法检索，退回纯向量检索（运行期生效，重启后回到配置文件的值）"
        elif raw in ("on", "开", "true", "1"):
            self._hybrid_override = True
            self._inject_memo.clear()
            text = "✅ 已开启 BM25 词法检索（运行期生效，重启后回到配置文件的值）"
        else:
            cfg = bool(self.config.reader.hybrid_retrieve_enabled)
            effective = self._hybrid_enabled()
            text = (
                f"BM25 词法检索：配置={'开' if cfg else '关'}，当前生效={'开' if effective else '关'}"
                + ("（已被运行期命令覆盖）" if self._hybrid_override is not None else "")
                + "。用法：/file_bm25 on|off"
            )
        stream_id = str(kwargs.get("stream_id", "") or "")
        if stream_id:
            await self._reply(stream_id, text)
        return True, text, 2

    @staticmethod
    def _command_arg(kwargs: dict, name: str) -> str:
        """取命令参数：优先用正则命名组（宿主支持时直接传进来），
        拿不到再从常见消息字段里抠一遍——不同宿主版本传参形态并不统一，
        命令开关这种「必须能用」的入口不能只赌一种。"""
        val = kwargs.get(name)
        if isinstance(val, str) and val.strip():
            return val.strip()
        for key in ("raw_message", "text", "full_text", "content", "message"):
            raw = kwargs.get(key)
            if isinstance(raw, dict):
                for sub in ("text", "raw_message", "processed_plain_text"):
                    v = raw.get(sub)
                    if isinstance(v, str) and v.strip():
                        raw = v
                        break
            if isinstance(raw, str) and raw.strip():
                m = re.search(r"(?:file_bm25|词法检索|混合检索)\s*([A-Za-z\u4e00-\u9fff]+)?", raw)
                if m:
                    return str(m.group(1) or "").strip()
        return ""

    # ─── Tool：手动查询文件内容（供 LLM 主动调用） ────────────────
    def _has_any_file_session(self) -> bool:
        """是否存在任何存有文件的会话（仅用于区分报错文案，不暴露会话信息）。"""
        return any(candidate.files for candidate in self._store._sessions.values())

    def _resolve_tool_session(self, session_id: str) -> tuple[Optional[Any], str]:
        """工具调用的会话兜底解析。

        真机 18:51 日志教训：Planner 调 search_file 时首次传 session_id=''、
        之后干脆不传——文件 18:51:30 已入库，工具却三次误报「没有文件」。
        不能指望 LLM 每次都传对 session_id。规则（v1.2.1 收紧，v1.3.3 接住宿主注入，
        v1.10.0 按「归属是否已知」二分）：
        1) 显式 session_id（或宿主注入的 stream_id/chat_id）且该会话有文件 → 直接用；
        2) **归属已知（session_id 有值）但该会话无文件 → 绝不回退**，直接返回 None。
           调用方明确告诉我们要查哪个会话，此时回退到别的会话等于跨会话取内容；
        3) 归属未知（session_id 为空）且全局只有一个会话存有文件 → 回退到该会话
           （单会话场景必命中，v1.0.15 的真机问题不回退）；
        4) 归属未知且多个会话都有文件 → **拒绝兜底**。

        v1.10.0 修复（真机 11-26 21:38 日志）：旧版规则里「唯一会话就回退」对**已指明
        session_id** 也生效，于是私聊 79588bdc… 发文件解析失败（本会话无文件）时，
        工具被回退到唯一存有文件的 80c6c2eb…，把上一轮另一个会话的 mp3 转写文本
        当作本次文件内容返回——模型据此答「能看到，刚点开听了…音乐盒配钢琴」。
        那次错误的根因是「解析失败没有入库」，但回退把「查不到」放大成「查到别人的」，
        从功能不可用恶化成语义错答。归属已知时不该猜。

        v1.3.3：入参可能来自 `search_file` 接住的 `kwargs["stream_id"]`——那是 Host
        `_build_tool_context_payload` 按当前执行上下文注入的权威值（= context.stream_id
        or context.session_id），与 `_store` 的 session_id 同口径，属**已知归属**而非猜测。
        v1.2.1 收紧时以为「工具调用链路拿不到当前会话」，那个前提在 Host 1.3.x 已不成立。

        v1.2.1 收紧原因（市场 review 隐私项）：旧版兜底是「最近有文件入库的会话」，
        多人群场景下 Planner 不传 session_id 时，会把 A 会话上传的文件正文塞进
        B 会话的 LLM 上下文——真机日志证明 Planner 确实经常不传该参数，不是纸上
        风险。工具调用链路拿不到当前消息所在的 stream/chat，无法做会话归属校验，
        所以歧义时宁可如实报告并提示补传 session_id（fail-closed），不猜。
        hook 侧 inject_file_context 做的是精确匹配注入，不受本问题影响。

        返回 (VectorStore 或 None, 实际采用的 session_id)；None = 没有可用的会话。

        v1.0.16 教训：本方法曾插在 @Tool 装饰器与 search_file 定义之间，
        导致 @Tool 把 _resolve_tool_session 注册成了工具本体（真机报
        unexpected keyword argument 'query'）。普通辅助方法必须放在
        @Tool 装饰器之前定义。
        """
        if session_id:
            for (sid, _cid), candidate in self._store._sessions.items():
                if sid == session_id and candidate.files:
                    return candidate, session_id
            # v1.10.0：归属已知但该会话无文件 —— 不回退（真机 11-26 21:38：本会话
            # 解析失败 ⇒ 无文件，旧版回退到另一会话把它的 mp3 转写当成本次答案）。
            # 这里只在确实存在其他会话存有文件时留一条 explain 级日志，便于审计
            # 「为什么工具报了查不到」，但绝不把内容交出去。
            if self._has_any_file_session():
                self.ctx.logger.warning(
                    "search_file 拒绝跨会话回退：本次调用指明 session_id=%s（归属已知）但该会话"
                    "没有已入库文件，其他会话内容按会话隔离原则不返回",
                    session_id,
                )
            return None, ""
        # 以下只处理「归属未知」（session_id 为空）：兜底候选按 sid 聚合「存有文件」的会话
        sessions_with_files: dict[str, list[Any]] = {}
        for (sid, _cid), candidate in self._store._sessions.items():
            if candidate.files:
                sessions_with_files.setdefault(sid, []).append(candidate)
        if not sessions_with_files:
            return None, ""
        if len(sessions_with_files) > 1:
            # 隐私护栏：没有可靠依据判断调用方在哪个会话，回退「最近入库」
            # 等于把别的会话的文件喂给当前调用方——拒绝并留痕（审计可查）。
            self.ctx.logger.warning(
                "search_file 会话兜底被拒：%d 个会话存有已入库文件且本次调用未指明 "
                "session_id（归属未知），按会话隔离原则不做跨会话回退",
                len(sessions_with_files),
            )
            return None, ""
        the_sid, stores = next(iter(sessions_with_files.items()))
        best = max(stores, key=lambda s: max(e.upload_time for e in s.files.values()))
        self.ctx.logger.info(
            "search_file 未收到 session_id（归属未知），回退到唯一存有文件的会话 %s", the_sid
        )
        return best, the_sid

    @Tool(
        "search_file",
        description=(
            "当前会话已上传的文件中检索与问题相关的片段。"
            "当用户上传过文件（PDF/Word/Excel/PPT/代码等）或询问文件内容时调用。"
            "会话归属由宿主自动带入，本工具**只看当前会话**，不接受模型指定其他会话。"
            # v1.11.0：群聊里文件不一定是发给 bot 的，本插件没有相关性闸门
            # （enable_group 只管「读不读」，不管「是否为你而读」），只能靠这段提示收口。
            "群聊里文件不一定是发给你的：与当前对话无关时不必主动检索。"
            "单次只返回最相关的片段；小文件会直接返回全文，一次就够。"
            "大文件的概括、对比、跨章节问题，或返回「未在文件中检索到相关内容」时，"
            "可以换关键词再查：同义改写、拆成子问题、改用具体的人名/章节/字段名，"
            "最多再试 2~3 次，仍查不到就如实说明，不要编造。"
            # v1.11.0：解析未完成时 search_file 同样返回上面那句「未检索到」，
            # 而 _parsing_notice 又要求「不要重复调用文件读取工具」——不加这句会正面打架。
            "若公告或提示说文件仍在解析，说明还没读完，此时不要反复重试，等入库后再查。"
            # v1.11.1：删掉 v1.11.0 那句「你也可以自己连续查几次」。真机 reporter 记录显示
            # Planner 会在这句与 persona 的「禁止自己连续调用检索工具超过两次」之间摇摆，
            # 四条 reasoning 反复「先试试 search_file」又放弃。改为与 persona 同向：多次检索 → 子代理。
            "需要多次检索、或会返回大量原文的任务，请派发 subagent 并把 search_file 授权给它，"
            "task 里写清要查的问题、涉及的文件名和期望的结论形式；"
            "子代理只把结论交回，原始片段不占你的上下文。"
        ),
        parameters=[
            ToolParameterInfo(
                name="query",
                param_type=ToolParamType.STRING,
                description="要在文件中检索的问题或关键词",
                required=True,
            ),
            # v2.0.1（安全审计）：移除对外暴露的 session_id 参数。
            # 旧版声明了它、且逻辑是 `explicit_sid or runtime_sid`——宿主注入的
            # 当前会话 stream_id/chat_id 会被模型传入的 session_id 覆盖，配合重启
            # 持久化与 24 小时保留期即可跨会话读私聊/群文件。现在参数表里不再有
            # session_id，宿主会按 schema 过滤未声明参数（tooling.py:540）；方法签名
            # 保留 session_id 形参只为兼容直调测试/旧宿主，且**仅在 runtime_sid 为空时**
            # 才作为兜底，宿主一旦给了当前会话就只认 runtime_sid。
        ],
    )
    async def search_file(self, query: str, session_id: str = "", **kwargs: Any) -> dict[str, str]:
        """检索并返回相关片段。"""
        # v1.3.3：接住 Host 注入的权威会话标识。
        # Host 1.3.x 的 `_build_tool_context_payload`（src/plugin_runtime/component_query.py）
        # 会往工具参数里补 `stream_id`/`chat_id`（= context.stream_id or context.session_id），
        # 且只在模型没传同名字段时才补。旧版开头 `del kwargs` 把它一起丢掉，
        # 于是工具永远拿不到会话 ⇒ 只能靠「全局唯一有文件的会话」兜底；
        # 一旦群聊与私聊都传过文件，search_file 直接 fail-closed 拒绝（真机 21:53 日志即此状态）。
        # 这不是猜：值由 Host 按当前执行上下文注入，口径与 `_store` 的 session_id 一致。
        runtime_sid = str(kwargs.get("stream_id") or kwargs.get("chat_id") or "").strip()
        del kwargs
        if not query.strip():
            return {"content": "请提供要检索的问题。"}
        # v2.0.1（安全审计修复）：宿主已注入当前会话时**强制以 runtime_sid 为准**，
        # 模型传入的 session_id 一律忽略（防跨会话读取）。仅当宿主未提供
        # runtime_sid（直调测试/旧宿主）时才允许用 session_id 定位。
        explicit_sid = str(session_id or "").strip()
        if runtime_sid:
            target_sid = runtime_sid
        else:
            target_sid = explicit_sid
        if runtime_sid and explicit_sid and explicit_sid != runtime_sid:
            self.ctx.logger.warning(
                "search_file 忽略模型传入的 session_id=%s：宿主已注入当前会话 %s，按会话隔离只查当前会话",
                explicit_sid, runtime_sid,
            )
        vs, resolved_sid = self._resolve_tool_session(target_sid)
        if vs is None or not vs.files:
            # v1.2.1：区分「确实没有文件」与「有文件但拒绝跨会话兜底」，
            # 给 LLM 可执行的指引，而不是含糊的"没有文件"。
            if self._has_any_file_session():
                if runtime_sid:
                    # v2.0.1：宿主已注入当前会话——只查当前会话，文案不再引导模型
                    # 「补传 session_id」（该参数已从工具声明中移除，宿主会过滤掉）。
                    return {
                        "content": (
                            f"当前会话 {runtime_sid} 下没有已入库的文件。"
                            "本工具只查当前会话，其他会话存有的文件出于会话隔离不会返回；"
                            "如当前会话确实刚上传过文件，可能仍在解析，请稍后再试。"
                        )
                    }
                if explicit_sid:
                    # 无宿主上下文（直调/旧宿主）时 session_id 仍作兜底，保留旧指引
                    return {
                        "content": (
                            f"会话 {explicit_sid} 下没有已入库的文件。"
                            "其他会话存有的文件出于会话隔离不会返回；"
                            "如需检索当前会话的文件，请确认 session_id 是否正确后重试。"
                        )
                    }
                return {
                    "content": (
                        "无法确定要检索哪个会话：本插件有多个会话存有已入库文件，"
                        "而本次调用未带当前会话标识。为避免把其他会话的文件内容错误地"
                        "带入当前对话，本次不做自动定位；请在当前会话中重新调用 search_file。"
                    )
                }
            return {"content": "当前会话还没有已入库的文件，请先上传文件。"}

        # 直注路径（v1.0.14）：小文件直接返回全文，不检索
        full_text = self._full_text_within_limit(vs)
        if full_text:
            self._touch_injected(vs, list(vs.files.keys()), resolved_sid, query)
            names = "、".join(vs.files.keys())
            return {
                "content": (
                    # 标记用于让 hook 识别「工具已经把内容给过模型」，不再重复注入
                    f"{self._TOOL_TEXT_MARK} 当前会话文件较小（≤ {int(self.config.reader.direct_inject_max_chars)} 字），"
                    # 会话 ID 是给 Planner 的定位信息（多会话场景它要能说清查的是哪个会话），
                    # 「去机器味」只针对注入给用户对话的 hook 文案，工具返回保留
                    f"直接给出全文（会话 {resolved_sid}，文件：{names}）：\n\n{full_text}"
                )
            }

        # v1.3.0：工具侧与 hook 侧走同一套混合检索，避免"工具查得到、注入查不到"
        hits, diag = await self._retrieve_hybrid(vs, query, resolved_sid)
        self._record_diag(diag)
        if not hits:
            return {"content": "未在文件中检索到相关内容。"}
        parts = [
            f"{self._TOOL_TEXT_MARK} 检索到以下相关片段"
            f"（会话 {resolved_sid}，已入库文件：{'、'.join(vs.files.keys())}）："
        ]
        by_file: dict[str, list[str]] = {}
        for h in hits:
            by_file.setdefault(str(h.get("file_name")), []).append(str(h.get("text", "")))
        for fname, texts in by_file.items():
            parts.append(f"《{fname}》\n" + "\n".join(texts))
        if diag.get("mode") == "lexical":
            parts.append(self._KEYWORD_MODE_NOTE)
        self._touch_injected(vs, list(by_file.keys()), resolved_sid, query)
        return {"content": "\n\n".join(parts)}

    # ─── 后台清理循环 ────────────────────────────────────────────
    def _cleanup_once(self) -> int:
        """执行一轮清理，返回移除的文件数（抽出来便于单测直接调用，v1.3.8）。"""
        retention = self.config.reader.file_retention_time * 60
        max_rounds = self.config.reader.file_max_rounds
        # v1.3.0：绝对上限（分钟→秒），防「一直被问到」的文件永久驻留
        try:
            absolute_ttl = float(self.config.reader.file_absolute_ttl or 0) * 60
        except (TypeError, ValueError):
            absolute_ttl = 0.0
        total_removed = 0
        if not hasattr(self, "_pending_cancel_scopes"):
            self._pending_cancel_scopes = []
        if not hasattr(self, "_persist_meta"):
            self._persist_meta = {}
        dirty_persist: set[tuple[str, str]] = set()
        in_flight = set(self._inflight)  # v1.3.8：快照，避免迭代中被改（dict 取键，计数>0 即保护）
        for (sid, cid), vs in list(self._store._sessions.items()):
            if (sid, cid) in in_flight:
                # v1.3.8：正在解析/向量化的会话不参与清理与空壳回收。
                # 真机 11-03 15:21 事故：19MB PDF 解析 26 分钟，期间空 VectorStore
                # 被这里 drop，add_file 写进脱管对象 ⇒ 日志「已入库 182 块」但
                # search_file 报「没有已入库的文件」，且因为 total_removed==0 全程无日志。
                continue
            removed = vs.cleanup_expired(retention, max_rounds, absolute_ttl)
            if removed:
                self._memo_invalidate_session(sid)  # v1.0.18 C3：清理后失效该会话注入缓存
                for fname in removed:
                    self._pending_cancel_scopes.append((sid, cid, fname))
                dirty_persist.add((sid, cid))  # v1.13.0：过期删除后同步重写/删除落盘
            total_removed += len(removed)
            # v1.1.0：文件清空后回收空会话壳——旧版 (sid,cid)→空 VectorStore 永久驻留，
            # 长期运行的 bot 会话数无界增长
            if not vs.files:
                self._pending_cancel_scopes.append((sid, cid, ""))
                self._store.drop(sid, cid)
                # v1.13.0：会话清空则删掉落盘文件，避免重启后过期文件复活
                if hasattr(self, "_delete_persisted"):
                    self._delete_persisted(sid, cid)
                dirty_persist.discard((sid, cid))
                # v1.4.0：会话被回收，重发缓存的键一并失效（否则下次重发会命中不存在的库）
                for hk in [k for k in self._hash_index if k[0] == sid and k[1] == cid]:
                    self._hash_index.pop(hk, None)
        # v1.13.0：还有剩余文件的会话把剔除后的状态落盘
        if hasattr(self, "_persist_session"):
            for sid, cid in dirty_persist:
                self._persist_session(sid, cid)
        if total_removed:
            self.ctx.logger.info("后台清理：移除 %d 个过期文件", total_removed)
        # v1.4.0：重发缓存跟着库状态走——指向已删文件/已回收会话的键一律作废，
        # 否则重发时会命中一个不存在的库（表现为"直接复用"但检索不到内容）。
        self._prune_hash_index()
        # v1.1.0：概要失败冷却表随清理周期裁剪——旧版按文件名无界增长
        self._prune_summary_failed()
        if hasattr(self, "_prune_notices"):
            self._prune_notices()
        return total_removed

    def _prune_notices(self) -> None:
        """清理已投递、超 TTL、空列表和空会话键（v1.6.0）。"""
        now = time.time()
        ttl = max(1, int(fr_consts.PARSE_NOTICE_TTL))
        for sid in list(self._file_notices.keys()):
            keep = [
                n for n in (self._file_notices.get(sid) or [])
                if not n.get("delivered") and now - float(n.get("ts", 0)) <= ttl
            ]
            if keep:
                self._file_notices[sid] = keep
            else:
                self._file_notices.pop(sid, None)

    async def _start_cleanup_loop(self) -> None:
        async def loop() -> None:
            while True:
                try:
                    await asyncio.sleep(fr_consts.CLEANUP_INTERVAL_MIN * 60)
                    self._pending_cancel_scopes = []
                    # 清理只做短列表操作（BM25 有 200k token 上限）；保持在事件循环线程，
                    # 避免与 hook 并发修改 _hash_index/_memo/_notices 等字典。
                    self._cleanup_once()
                    for sid, cid, name in self._pending_cancel_scopes:
                        self._cancel_summaries(sid, cid, name)
                    self._pending_cancel_scopes = []
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    self.ctx.logger.error("后台清理异常: %s", e)

        self._cleanup_task = asyncio.create_task(loop())

    def _prune_summary_failed(self) -> None:
        """裁剪概要失败冷却表（v1.1.0）：删 24 小时前的记录，且总量封顶 256 条（超了删最旧）。"""
        if not self._summary_failed_ts:
            return
        now = time.time()
        self._summary_failed_ts = {
            k: v for k, v in self._summary_failed_ts.items() if now - v < 86400.0
        }
        while len(self._summary_failed_ts) > 256:
            oldest = min(self._summary_failed_ts, key=lambda k: self._summary_failed_ts[k])
            self._summary_failed_ts.pop(oldest, None)

    # ─── 会话文件库持久化（v1.13.0：重启后文件仍可读） ───────────
    # 每会话一个 JSON（chunks+向量 float32 base64+元数据），原子写；启动时同步恢复。
    # 预算：内存按 data_budget_mb 从最近使用开始装；磁盘按 persist_disk_budget_mb LRU 淘汰。
    def _persist_dir(self) -> Path:
        return Path(self._store.data_dir) / "persist"

    def _persist_path(self, session_id: str, conversation_id: str) -> Path:
        key = f"{session_id}\x1f{conversation_id}".encode("utf-8")
        return self._persist_dir() / f"{hashlib.sha1(key).hexdigest()}.json"

    @staticmethod
    def _entry_expired(
        entry: Any, now: float, retention_seconds: float, max_rounds: int, absolute_ttl_seconds: float
    ) -> bool:
        """与 VectorStore.cleanup_expired 同口径的三条过期判定（装载/重写落盘时复用）。"""
        if (now - float(entry.last_used or 0.0)) > retention_seconds:
            return True
        if entry.rounds >= max_rounds:
            return True
        if absolute_ttl_seconds and (now - float(entry.upload_time or 0.0)) > absolute_ttl_seconds:
            return True
        return False

    def _delete_persisted(self, session_id: str, conversation_id: str) -> None:
        """删除某会话的落盘文件与索引。"""
        key = (session_id, conversation_id)
        meta = self._persist_meta.pop(key, None)
        path = Path(meta["path"]) if meta and meta.get("path") else self._persist_path(session_id, conversation_id)
        try:
            if path.exists():
                os.remove(path)
        except OSError:
            pass

    def _evict_persisted(self, session_id: str, conversation_id: str, reason: str) -> None:
        """淘汰一个会话的落盘数据（同时移出内存与重发缓存），供磁盘上限 LRU 用。"""
        meta = self._persist_meta.get((session_id, conversation_id)) or {}
        size = int(meta.get("bytes") or 0)
        self._delete_persisted(session_id, conversation_id)
        removed = self._store.drop(session_id, conversation_id)
        self._memo_invalidate_session(session_id)
        for hk in [k for k in self._hash_index if k[0] == session_id and k[1] == conversation_id]:
            self._hash_index.pop(hk, None)
        self.ctx.logger.info(
            "持久化磁盘超限（%s）：淘汰最久未使用的会话 %s/%s（%d 字节，移出 %d 个文件）",
            reason,
            session_id,
            conversation_id,
            size,
            removed,
        )

    def _persist_session(self, session_id: str, conversation_id: str) -> bool:
        """把某会话当前文件库落盘（v1.13.0）。同步、可在工作线程调用；失败只记日志不抛。

        超 `persist_disk_budget_mb` 时按最久未使用淘汰其它会话的落盘数据（同时移出内存）；
        淘汰后仍放不下（受保护/单会话就超限）则放弃本次落盘、内存照常可用，返回 False。
        """
        if not hasattr(self, "_persist_meta"):
            self._persist_meta = {}
        key = (session_id, conversation_id)
        try:
            vs = self._store.get(session_id, conversation_id)
            path = self._persist_path(session_id, conversation_id)
            if vs is None or not vs.files:
                self._delete_persisted(session_id, conversation_id)
                return True
            entries = list(vs.files.values())
            last_active = max(float(e.last_used or 0.0) for e in entries) or time.time()
            data = fr_persist.dumps_session(session_id, conversation_id, entries)
            budget_mb = max(0, int(self.config.reader.persist_disk_budget_mb or 0))
            budget = budget_mb * 1024 * 1024 if budget_mb else 0
            if budget:
                protected = {key} | set(self._inflight.keys())
                while True:
                    victims = [
                        (k, m)
                        for k, m in self._persist_meta.items()
                        if k != key and k not in protected
                    ]
                    total_other = sum(int(m.get("bytes") or 0) for _, m in victims)
                    if total_other + len(data) <= budget or not victims:
                        break
                    victim_key, _victim_meta = min(
                        victims, key=lambda kv: float(kv[1].get("last_active_at") or 0.0)
                    )
                    self._evict_persisted(victim_key[0], victim_key[1], f"上限{int(budget_mb)}MB")
                total_other = sum(
                    int(m.get("bytes") or 0) for k, m in self._persist_meta.items() if k != key
                )
                if total_other + len(data) > budget:
                    self.ctx.logger.warning(
                        "会话 %s/%s 落盘放弃：%d 字节会超过持久化上限 %dMB（其它受保护会话已占用 %dMB）",
                        session_id,
                        conversation_id,
                        len(data),
                        int(budget_mb),
                        total_other // 1048576,
                    )
                    return False
            fr_persist.write_atomic(path, data)
            self._persist_meta[key] = {
                "path": str(path),
                "bytes": len(data),
                "last_active_at": last_active,
            }
            return True
        except Exception as e:  # noqa: BLE001  持久化失败绝不能影响主流程
            self.ctx.logger.warning("持久化会话 %s/%s 失败: %s", session_id, conversation_id, e)
            return False

    async def _persist_session_async(self, session_id: str, conversation_id: str) -> None:
        """工作线程里落盘，避免大文件 JSON 序列化阻塞事件循环。"""
        try:
            await asyncio.to_thread(self._persist_session, session_id, conversation_id)
        except Exception as e:  # noqa: BLE001
            self.ctx.logger.warning("持久化会话异常: %s", e)

    def _load_persisted_sessions(self) -> None:
        """启动时同步恢复落盘会话（v1.13.0）。

        1. 扫 persist 目录 → 逐会话解码；过期条目（按当前保留期三条判定）剔除并重写/删盘；
        2. 全局内存预算 data_budget_mb 内按 last_used 从新到旧装入条目，装不下的留盘不装；
        3. 重建重发缓存 _hash_index（同会话重发同一文件仍可秒回）。
        """
        pdir = self._persist_dir()
        if not pdir.is_dir():
            return
        now = time.time()
        retention = float(self.config.reader.file_retention_time or 0) * 60.0
        max_rounds = int(self.config.reader.file_max_rounds or 0)
        try:
            absolute_ttl = float(self.config.reader.file_absolute_ttl or 0) * 60.0
        except (TypeError, ValueError):
            absolute_ttl = 0.0
        budget_mb = max(0, int(self.config.reader.data_budget_mb or 0))
        budget_bytes = budget_mb * 1024 * 1024 if budget_mb else None

        candidates: list[tuple[float, str, str, Any]] = []
        expired_dropped = 0
        corrupt = 0
        for path in sorted(pdir.glob("*.json")):
            try:
                payload = fr_persist.loads_session(path.read_bytes())
                sid = str(payload["session_id"])
                cid = str(payload["conversation_id"])
                raw_files = payload.get("files") or {}
                kept: dict[str, Any] = {}
                for fname, fdata in raw_files.items():
                    try:
                        entry = fr_persist.deserialize_entry(str(fname), fdata)
                    except Exception as e:  # noqa: BLE001
                        corrupt += 1
                        self.ctx.logger.warning("持久化文件 %s 的条目《%s》非法，跳过: %s", path.name, fname, e)
                        continue
                    if self._entry_expired(entry, now, retention, max_rounds, absolute_ttl):
                        expired_dropped += 1
                        continue
                    kept[str(fname)] = entry
                # 过期/损坏条目剔除后同步磁盘（避免下次启动重复扫描）
                if len(kept) != len(raw_files):
                    if kept:
                        data = fr_persist.dumps_session(sid, cid, list(kept.values()))
                        fr_persist.write_atomic(path, data)
                    else:
                        self._delete_persisted(sid, cid)
                        continue
                last_active = float(payload.get("last_active_at") or 0.0) or max(
                    (float(e.last_used or 0.0) for e in kept.values()), default=now
                )
                self._persist_meta[(sid, cid)] = {
                    "path": str(path),
                    "bytes": int(path.stat().st_size),
                    "last_active_at": last_active,
                }
                for entry in kept.values():
                    candidates.append((float(entry.last_used or 0.0), sid, cid, entry))
            except Exception as e:  # noqa: BLE001
                corrupt += 1
                self.ctx.logger.warning("持久化文件 %s 无法读取，跳过: %s", path.name, e)

        # 内存预算内从最近使用开始装（装不下留盘不装，下次启动/腾出预算后仍可恢复）
        candidates.sort(key=lambda item: item[0], reverse=True)
        used = 0
        skipped_budget = 0
        per_session: dict[tuple[str, str], list[Any]] = {}
        for _last_used, sid, cid, entry in candidates:
            size = entry_heap_bytes(entry)
            if budget_bytes is not None and used + size > budget_bytes:
                skipped_budget += 1
                continue
            used += size
            per_session.setdefault((sid, cid), []).append(entry)

        restored_files = 0
        for (sid, cid), entries in per_session.items():
            vs = self._get_vs(sid, cid)
            vs.restore_entries(entries)
            for entry in entries:
                if entry.sha256:
                    self._hash_index[(sid, cid, entry.sha256)] = entry.file_name
            restored_files += len(entries)
        if self._persist_meta or restored_files or expired_dropped or corrupt:
            self.ctx.logger.info(
                "持久化恢复完成：落盘会话 %d 个，装入会话 %d / 文件 %d（约 %.1fMB）；剔除过期条目 %d 个、损坏 %d 项、超内存预算留盘 %d 个",
                len(self._persist_meta),
                len(per_session),
                restored_files,
                used / 1048576,
                expired_dropped,
                corrupt,
                skipped_budget,
            )

    def _find_session_key(self, vs: Any) -> Optional[tuple[str, str]]:
        """按对象身份反查 VectorStore 的 (session_id, conversation_id) 键。"""
        for key, candidate in self._store._sessions.items():
            if candidate is vs:
                return key
        return None

    def _invalidate_vectors_bg(self, vs: Any, reason: str = "") -> None:
        """会话向量与当前嵌入模型不一致：同步清掉旧向量（轻），后台落盘 + 排入重算队列。"""
        try:
            dropped = vs.drop_all_vectors()
        except Exception as e:  # noqa: BLE001
            self.ctx.logger.warning("丢弃旧向量失败: %s", e)
            return
        if not dropped:
            return
        key = self._find_session_key(vs)
        if key is None:
            return
        sid, cid = key
        self._memo_invalidate_session(sid)
        self.ctx.logger.warning(
            "会话 %s/%s 的 %d 个文件旧向量已丢弃（%s），本轮退回纯词法，后台按新模型重算",
            sid,
            cid,
            dropped,
            reason or "嵌入模型维度变化",
        )
        try:
            self._spawn_bg(self._rebuild_vectors_task(vs, sid, cid))
        except Exception as e:  # noqa: BLE001
            self.ctx.logger.warning("排入向量重算任务失败: %s", e)

    async def _rebuild_vectors_task(self, vs: Any, sid: str, cid: str) -> None:
        """后台把被清掉向量的条目按当前模型重算（复用补向量重试队列/重试包机制）。"""
        try:
            await self._persist_session_async(sid, cid)  # 先落盘「仅词法」状态
            if not self._vector_enabled():
                return
            enqueued = 0
            for entry in list(vs.files.values()):
                if entry.has_vectors:
                    continue
                digest = str(entry.sha256 or "")
                try:
                    bundle_path, bundle_bytes = await asyncio.to_thread(
                        self._persist_retry_bundle,
                        entry.file_name,
                        list(entry.chunks),
                        int(entry.source_chars or 0),
                        bool(entry.is_audio),
                        digest,
                        is_video=bool(entry.is_video),
                        is_image=bool(entry.is_image),
                    )
                except Exception as e:  # noqa: BLE001
                    self.ctx.logger.warning("向量重算：文件 %s 重试包落盘失败（%s）", entry.file_name, e)
                    continue
                await self._enqueue_embed_retry(
                    sid,
                    cid,
                    "",
                    entry.file_name,
                    bundle_path,
                    bundle_bytes,
                    digest=digest,
                    degraded=True,
                    notify=False,
                )
                enqueued += 1
            self.ctx.logger.info("已为会话 %s/%s 的 %d 个文件排入向量重算队列", sid, cid, enqueued)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self.ctx.logger.warning("向量重算任务异常: %s", e)

    # ─── embedding 失败后台重试队列（v1.0.11 / v1.6.0 重试包） ─────
    def _persist_retry_bundle(
        self,
        name: str,
        chunks: list[str],
        source_chars: int,
        is_audio: bool,
        digest: str,
        *,
        is_video: bool = False,
        is_image: bool = False,
    ) -> tuple[str, int]:
        """把已分块文本写为磁盘重试包；在工作线程中调用。"""
        payload = {
            "version": 1,
            "name": name,
            "chunks": chunks,
            "source_chars": int(source_chars or 0),
            "is_audio": bool(is_audio),
            "is_video": bool(is_video),
            "is_image": bool(is_image),
            "sha256": digest,
        }
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        budget = max(0, int(self.config.reader.retry_disk_budget_mb or 0)) * 1024 * 1024
        if budget and self._retry_disk_bytes + len(data) > budget:
            raise RuntimeError(
                f"重试磁盘已用 {self._retry_disk_bytes / 1048576:.1f}MB，"
                f"再写入 {len(data) / 1048576:.1f}MB 会超过 {budget / 1048576:.0f}MB 上限"
            )
        fd, path = tempfile.mkstemp(prefix="file-reader-retry-", suffix=".json")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
        except BaseException:
            try:
                os.remove(path)
            except OSError:
                pass
            raise
        self._retry_disk_bytes += len(data)
        return path, len(data)

    @staticmethod
    def _read_retry_bundle(path: str) -> dict[str, Any]:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get("chunks"), list):
            raise RuntimeError("重试包结构非法")
        return data

    async def _enqueue_embed_retry(
        self,
        session_id: str,
        conversation_id: str,
        stream_id: str,
        name: str,
        bundle_path: str,
        bundle_bytes: int,
        *,
        digest: str = "",
        degraded: bool = False,
        notify: bool = True,
    ) -> None:
        """把已分块文本的重试包放进后台队列。

        v1.12.0：`degraded=True` 表示文件已按纯词法入库，这里补的是语义向量
        （成功后替换同名条目升级为向量+词法）；False = 旧行为（文件尚未入库）。
        v1.13.0：`notify=False` 用于向量重算（后台触发、无原始消息流，不发回执）。
        """
        # 同会话同名文件只保留最新一代重试包
        for item in list(self._embed_retry_queue):
            if item["session_id"] == session_id and item["name"] == name:
                self._discard_retry_bundle(item)
        self._embed_retry_queue = [
            item for item in self._embed_retry_queue
            if not (item["session_id"] == session_id and item["name"] == name)
        ]
        max_retries = max(1, int(self.config.reader.embed_max_retries))
        self._embed_retry_queue.append(
            {
                "session_id": session_id,
                "conversation_id": conversation_id,
                "stream_id": stream_id,
                "name": name,
                "bundle_path": bundle_path,
                "bundle_bytes": int(bundle_bytes),
                "sha256": digest,
                "attempts": 0,
                "next_ts": time.time() + 30.0,
                "degraded": bool(degraded),
            }
        )
        if not notify:
            return
        await self._reply_error(
            stream_id,
            f"⚠️ 文件「{name}」已收到、内容也读出来了，但嵌入模型暂时无响应。"
            f"我会每隔 {self.config.reader.embed_retry_interval:.0f} 分钟自动重试入库（最多 {max_retries} 次），"
            "成功后无需重新发送。",
            reason="embed_queued",
        )

    def _discard_retry_bundle(self, item: dict[str, Any]) -> None:
        """删除重试包并归还磁盘额度（成功 / 放弃 / 卸载）。"""
        path = str(item.get("bundle_path") or item.get("tmp_path") or "")
        if path:
            try:
                os.remove(path)
            except OSError:
                pass
        size = int(item.get("bundle_bytes") or 0)
        self._retry_disk_bytes = max(0, self._retry_disk_bytes - size)
        item["bundle_path"] = ""
        item["tmp_path"] = ""

    # 兼容旧名
    _discard_retry_tmp = _discard_retry_bundle

    async def _start_retry_loop(self) -> None:
        """后台定时扫描重试队列：到期的条目重新尝试入库。"""

        async def loop() -> None:
            while True:
                try:
                    await asyncio.sleep(20.0)  # 扫描频率 20s；条目自身带 next_ts 控制实际节奏
                    await self._process_due_retries()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    self.ctx.logger.error("embedding 重试循环异常: %s", e)

        self._retry_task = asyncio.create_task(loop())

    async def _process_due_retries(self) -> None:
        """处理一轮到期的重试队列条目（v1.12.0 从循环体抽出，测试可直接驱动）。"""
        if not self._embed_retry_queue:
            return
        now = time.time()
        due = [item for item in self._embed_retry_queue if now >= item["next_ts"]]
        if not due:
            return
        interval = max(0.5, float(self.config.reader.embed_retry_interval)) * 60.0
        still_queued: list[dict[str, Any]] = [
            item for item in self._embed_retry_queue if now < item["next_ts"]
        ]
        for item in due:
            item["attempts"] += 1
            # max_retries 重试时实时读配置（长拥塞里热改立即生效）
            max_retries = max(1, int(self.config.reader.embed_max_retries))
            bundle_path = str(item.get("bundle_path") or item.get("tmp_path") or "")
            if not bundle_path or not os.path.exists(bundle_path):
                if item.get("degraded"):
                    # v1.12.0：纯词法版本已在库里，重试包丢了只是不再补向量
                    self.ctx.logger.warning(
                        "文件 %s 的补向量重试包已丢失，保留关键词检索版本、不再补向量",
                        item["name"],
                    )
                    self._discard_retry_bundle(item)
                    continue
                self.ctx.logger.error(
                    "文件 %s 的重试包已丢失，放弃重试（请重新发送文件）", item["name"]
                )
                self._discard_retry_bundle(item)
                await self._reply_error(
                    item["stream_id"],
                    f"⚠️ 文件「{item['name']}」的缓存已被系统清理，无法自动重试，麻烦重新发送一次文件。",
                    reason="embed_retry_bundle_lost",
                )
                continue
            prev_entry: Optional[Any] = None
            try:
                bundle = await asyncio.to_thread(self._read_retry_bundle, bundle_path)
                chunks = [str(c) for c in bundle.get("chunks") or []]
                source_chars = int(bundle.get("source_chars") or 0)
                is_audio = bool(bundle.get("is_audio"))
                is_video = bool(bundle.get("is_video"))
                is_image = bool(bundle.get("is_image"))
                await self._active_sem.acquire()
                try:
                    store_key = (item["session_id"], item["conversation_id"])
                    vs = self._store.get_or_create(
                        item["session_id"],
                        item["conversation_id"],
                        self._embed,
                        self.config.reader.chunk_size,
                        self.config.reader.chunk_overlap,
                        self.config.reader.retrieve_top_k,
                        chunk_merge=bool(fr_consts.CHUNK_MERGE_ENABLED),
                        retrieve_use_matrix=bool(fr_consts.RETRIEVE_USE_MATRIX),
                        lexical_max_tokens=int(fr_consts.LEXICAL_MAX_TOKENS),
                        lexical_max_postings=int(fr_consts.LEXICAL_MAX_POSTINGS),
                    )
                    budget_mb = max(0, int(self.config.reader.data_budget_mb or 0))
                    budget_bytes = budget_mb * 1024 * 1024 if budget_mb else None
                    other_bytes = self._store.total_estimated_bytes(exclude=store_key)
                    global_lex = max(0, int(fr_consts.LEXICAL_GLOBAL_MAX_TOKENS))
                    per_lex = max(0, int(fr_consts.LEXICAL_MAX_TOKENS))
                    if global_lex:
                        remaining = max(
                            0,
                            global_lex - self._store.total_lexical_tokens(exclude=store_key),
                        )
                        lex_budget = min(per_lex, remaining) if per_lex else remaining
                        lex_budget = max(1, lex_budget)
                    else:
                        lex_budget = per_lex
                    if item.get("degraded"):
                        prev_entry = vs.files.get(item["name"])
                    entry = await vs.add_chunks(
                        item["name"],
                        chunks,
                        source_chars=source_chars,
                        is_audio=is_audio,
                        is_video=is_video,
                        is_image=is_image,
                        budget_bytes=budget_bytes,
                        other_bytes=other_bytes,
                                    lexical_token_budget=lex_budget,
                                    digest=str(item.get("sha256") or ""),
                                    # v1.12.0：降级条目的补向量回填只在同名文件仍是这份内容时才替换，
                                    # 防止旧重试包覆盖用户后来重发的新版文件
                                    require_digest=(
                                        str(item.get("sha256") or "") if item.get("degraded") else ""
                                    ),
                    )
                finally:
                    self._active_sem.release()
            except EntrySuperseded as e:
                self._discard_retry_bundle(item)
                self.ctx.logger.info("文件 %s 放弃补向量：%s", item["name"], e)
                continue
            except MemoryBudgetExceeded as e:
                self._discard_retry_bundle(item)
                if item.get("degraded"):
                    # v1.12.0：纯词法版本还在库里可用，只是加不进向量（预算不足）
                    self.ctx.logger.warning(
                        "文件 %s 补向量时数据预算不足（%s），保留关键词检索版本、不再补向量",
                        item["name"],
                        e,
                    )
                    continue
                await self._reply_error(
                    item["stream_id"],
                    f"⚠️ 文件「{item['name']}」重试时数据预算仍不足：{e}。"
                    "请先 /clear_file 或稍后重新发送。",
                    reason="memory_full",
                )
                continue
            except fr_audio.AudioUnsupportedError as e:
                self.ctx.logger.warning("音频 %s 重试中被确定性拒绝，放弃: %s", item["name"], e)
                self._discard_retry_bundle(item)
                await self._reply_error(
                    item["stream_id"], f"⚠️ {e}", reason="audio_rejected",
                )
                continue
            except fr_video.VideoUnsupportedError as e:
                self.ctx.logger.warning("视频 %s 重试中被确定性拒绝，放弃: %s", item["name"], e)
                self._discard_retry_bundle(item)
                await self._reply_error(
                    item["stream_id"], f"⚠️ {e}", reason="video_rejected",
                )
                continue
            except Exception as e:  # noqa: BLE001
                if item["attempts"] >= max_retries:
                    self._discard_retry_bundle(item)
                    if item.get("degraded"):
                        # v1.12.0：纯词法版本保留、文件仍可用；只是语义索引补建失败
                        self.ctx.logger.warning(
                            "文件 %s 补向量 %d 次仍未成功，保留关键词检索版本: %s",
                            item["name"],
                            item["attempts"],
                            e,
                        )
                        await self._reply_error(
                            item["stream_id"],
                            f"⚠️ 文件「{item['name']}」的语义索引补建 {item['attempts']} 次仍未成功"
                            "（嵌入模型持续无响应），已保留关键词检索版本，可直接提问；"
                            "同义改写或概括类问法可能搜不到。",
                            reason="embed_backfill_exhausted",
                        )
                        continue
                    self.ctx.logger.error(
                        "文件 %s 重试 %d 次仍失败，放弃: %s", item["name"], item["attempts"], e
                    )
                    await self._reply_error(
                        item["stream_id"],
                        f"⚠️ 文件「{item['name']}」自动重试 {item['attempts']} 次仍未入库"
                        "（嵌入模型持续无响应），麻烦重新发送一次文件。",
                        reason="embed_retries_exhausted",
                    )
                    continue
                item["next_ts"] = time.time() + interval
                still_queued.append(item)
                self.ctx.logger.warning(
                    "文件 %s 重试第 %d/%d 次失败，%.0f 分钟后再试: %s",
                    item["name"],
                    item["attempts"],
                    max_retries,
                    interval / 60.0,
                    e,
                )
                continue
            # 成功入库：释放重试包并走正常入库收尾
            self._discard_retry_bundle(item)
            self._reassert_vs(item["session_id"], item["conversation_id"], vs)
            if item.get("degraded") and prev_entry is not None:
                # 回填是「同名替换」生成的新 entry：把旧词法版本的概要、留存期与轮次接过来，
                # 否则概要会被清空重生成、滑动续期也被重置
                entry.summary = entry.summary or prev_entry.summary
                entry.upload_time = prev_entry.upload_time
                entry.last_used = prev_entry.last_used
                entry.rounds = prev_entry.rounds
            digest = str(item.get("sha256") or "")
            if digest:
                self._hash_index[(item["session_id"], item["conversation_id"], digest)] = item["name"]
                self._prune_hash_index()
            self._memo_invalidate_session(item["session_id"])
            self._clear_notices(item["session_id"], item["name"])
            if (
                bool(self.config.reader.summary_enabled)
                and entry.total_chars() > max(1, int(self.config.reader.direct_inject_max_chars))
                and not entry.summary
            ):
                self._ensure_summary_async(entry, item["session_id"], item["conversation_id"])
            # v1.13.0：补向量结果（含继承的元数据）落盘，重启后保留升级后的向量
            await self._persist_session_async(item["session_id"], item["conversation_id"])
            if item.get("degraded"):
                self.ctx.logger.info(
                    "补向量成功 %s：%d 块已升级为向量+词法检索（第 %d 次尝试，session=%s）",
                    item["name"],
                    len(entry.chunks),
                    item["attempts"],
                    item["session_id"],
                )
            else:
                self.ctx.logger.info(
                    "重试入库成功 %s：%d 块（第 %d 次尝试，session=%s）",
                    item["name"],
                    len(entry.chunks),
                    item["attempts"],
                    item["session_id"],
                )
            if not self.config.reader.silent_success:
                done_text = (
                    "已补建语义索引，升级为语义+关键词检索"
                    if item.get("degraded")
                    else "已重试入库成功"
                )
                await self._reply(
                    item["stream_id"],
                    f"📄 文件「{item['name']}」{done_text}，切成 {len(entry.chunks)} 块。现在可以直接问我内容了。",
                )
        self._embed_retry_queue = still_queued


# ================================================================ WebUI 显示层补丁
#
# 可视化模式的 FieldRenderer（dashboard/src/routes/plugin-config.tsx:163-361，
# 1.3.1 布局）按 ui_type 渲染控件时只输出 label / hint / placeholder，
# **从不渲染 description**；本插件字段的填法说明都写在 description 里，
# 不搬进 hint，用户在配置页上一个字都看不到（源代码模式才见得到）。
# 这里只改展示元数据，不碰任何配置键与校验语义。

#: 默认收起的 section：标题自带「可选 / 默认关闭」的功能节。收起后标题
#: 与说明仍可见，点开即可配置，避免整页卡片全开淹没常用配置。
_WEBUI_COLLAPSED_SECTIONS: frozenset = frozenset({"napcat", "audio", "video"})

#: 手工指定的 section 标题（键 = section 名）；仅在 SDK 输出标题等于
#: 节名（未配置 __ui_label__）时采用。
_WEBUI_SECTION_TITLES: dict = {}

#: 手工指定的字段 label（键 = (section 名, 字段名)）。仅在自动推导不可用时采用。
#: v1.8.0 起带 section 维度：model 在 [audio] 叫「音频理解模型」、在 [video] 叫
#: 「视频理解模型」，旧的扁平键会把视频节的 model 标成音频（显示层 bug）。
_WEBUI_LABEL_OVERRIDES: dict = {
    # v2.0.0：可见 42 项全部配短中文显示名（WebUI 不再出现英文键名）
    ("plugin", "enabled"): "启用插件",
    ("reader", "max_file_size"): "单文件大小上限（MB）",
    ("reader", "data_budget_mb"): "内存数据预算（MB）",
    ("reader", "persist_disk_budget_mb"): "落盘磁盘上限（MB）",
    ("reader", "file_retention_time"): "文件保留时间（分钟）",
    ("reader", "embed_mode"): "向量模型模式（auto/off）",
    ("reader", "enable_group"): "处理群聊文件",
    ("reader", "silent_errors"): "失败时静默（不刷群）",
    ("reader", "summary_enabled"): "启用大文件概要",
    ("reader", "tokenizer"): "分词器（bigram/jieba）",
    ("napcat", "enabled"): "启用 NapCat 兜底",
    ("napcat", "http_url"): "HTTP 服务地址",
    ("napcat", "access_token"): "HTTP 访问令牌（Token）",
    ("snowluma", "enabled"): "启用适配器取文件",
    ("audio", "enabled"): "启用音频理解",
    ("audio", "base_url"): "模型接口地址",
    ("audio", "api_key"): "模型 API 密钥",
    ("audio", "model"): "音频理解模型",
    ("audio", "max_duration_seconds"): "时长上限（秒）",
    ("audio", "max_file_mb"): "大小上限（MB）",
    ("audio", "max_output_tokens"): "输出长度上限",
    ("audio", "request_timeout"): "请求超时（秒）",
    ("video", "enabled"): "启用视频理解",
    ("video", "base_url"): "模型接口地址",
    ("video", "api_key"): "方舟 API 密钥",
    ("video", "model"): "视频理解模型",
    ("video", "max_file_mb"): "大小上限（MB）",
    ("video", "max_duration_seconds"): "时长上限（秒）",
    ("video", "fps"): "抽帧帧率",
    ("video", "daily_budget"): "每日理解数上限",
    ("video", "max_output_tokens"): "输出长度上限",
    ("video", "request_timeout"): "请求超时（秒）",
    ("image", "enabled"): "启用图片理解",
    ("image", "task_name"): "视觉模型任务名",
    ("image", "max_images_per_file"): "单文件最多识别图片数",
    ("image", "max_image_mb"): "单张图片大小上限（MB）",
    ("image", "max_media_total_mb"): "单文件图片总量上限（MB）",
    ("image", "daily_budget"): "每日图片识别上限",
    ("image", "max_output_tokens"): "图片描述输出上限",
    ("image", "request_timeout"): "图片识别超时（秒）",
    ("image", "inject_images_max_chars"): "图片描述字符上限",
    ("image", "compress_enabled"): "送模型前压缩图片",
}

#: v2.0.0：隐藏保留字段（模型保留、config.toml 手写仍可覆盖，WebUI 不渲染）
#: 39 项：安全/网络与适配器差异、行为开关、容量与调优、保留期细节
_WEBUI_HIDDEN_FIELDS: dict = {
    "reader": frozenset({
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
    }),
    "napcat": frozenset({"timeout", "cache_dir"}),
    "snowluma": frozenset({
        "private_file_url_api", "group_file_url_api", "trust_adapter_urls", "msg_backtrack_api",
    }),
}


#: 推导 label 用的中文分隔符（取最靠左的一个）
_WEBUI_CJK_SEPS = "。！？；，：（(、"


def _webui_label_from_description(description: str) -> str:
    """从中文 description 里取第一小句当显示标题（取不到返回空串）。

    在中英文标点里找**最靠左**的分隔符，取它前面的短语——通常是字段
    本身的名字；超长时截到 12 字符并避免把英文单词截一半。
    """
    text = (description or "").strip()
    if not text:
        return ""
    cut = len(text)
    for sep in _WEBUI_CJK_SEPS:
        idx = text.find(sep)
        if 0 < idx < cut:
            cut = idx
    text = text[:cut].strip()
    if len(text) > 12:
        text = text[:12]
        if " " in text[4:]:
            text = text[: text.rfind(" ")].rstrip() or text
    while text and text[-1] in "（(\"“：:，,；;、":
        text = text[:-1].rstrip()
    return text if len(text) >= 2 else ""


def _apply_webui_display_polish(schema: dict) -> dict:
    """把 description 抄进 hint、补中文 label / 节标题、收起可选功能节。"""
    if not isinstance(schema, dict):
        return schema
    sections = schema.get("sections")
    if not isinstance(sections, dict):
        return schema
    for name, section in sections.items():
        if not isinstance(section, dict):
            continue
        if name in _WEBUI_COLLAPSED_SECTIONS:
            section["collapsed"] = True
        title = section.get("title")
        if not title or title == name:
            new_title = _WEBUI_SECTION_TITLES.get(name) or _webui_label_from_description(
                section.get("description") or ""
            )
            if new_title and new_title != name:
                section["title"] = new_title
        for fname, field in (section.get("fields") or {}).items():
            if not isinstance(field, dict):
                continue
            if fname == "config_version":
                field["hidden"] = True  # 插件自维护字段：可视化模式不渲染，源代码模式仍可见
            if fname in _WEBUI_HIDDEN_FIELDS.get(name, frozenset()):
                field["hidden"] = True  # v2.0.0：冷门项藏进 config.toml，仍可手写覆盖
            if not field.get("hint") and field.get("description"):
                field["hint"] = field["description"]
            label = field.get("label")
            if (not label or label == fname) and field.get("description"):
                new_label = _WEBUI_LABEL_OVERRIDES.get((name, fname)) or _webui_label_from_description(
                    field["description"]
                )
                if new_label and new_label != fname:
                    field["label"] = new_label
    return schema


def create_plugin() -> FileReaderPlugin:
    """创建插件实例。"""
    return FileReaderPlugin()
