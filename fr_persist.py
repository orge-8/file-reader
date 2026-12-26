# -*- coding: utf-8 -*-
"""会话文件库持久化编解码（v1.13.0）。

把 `FileEntry`（chunks + 向量 + 元数据）序列化成单个 JSON 文件、原子写入，
供插件在 on_load 时恢复会话库（重启后文件仍可读，免重新解析与 embedding）。

设计要点：
- 每会话一个 `.json` 文件（文件名 = sha1(session_id + 0x1f + conversation_id)），
  向量用 float32 小端 base64 内嵌，不依赖 numpy 也能读写（缺失时退回 array('f')）；
- 只做「编解码 + 原子写」，预算/淘汰/保留期过滤由插件层负责（fr_persist 保持纯函数、好测）；
- 读取严格校验：结构不对/向量长度与 chunk 数或维度对不上 → 抛 ValueError，由插件跳过该文件或条目，
  绝不静默恢复半截数据。
"""
from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, List

from vector_store import FileEntry

try:
    import numpy as np  # type: ignore
except ImportError:  # pragma: no cover
    np = None

FORMAT_VERSION = 1


# ── 向量编码 ────────────────────────────────────────────────────

def _vectors_to_b64(vectors: Any) -> tuple[str, int]:
    """向量 → (base64 float32 小端, 维度)。空/不可用返回 ('', 0)。"""
    if vectors is None:
        return "", 0
    if np is not None and isinstance(vectors, np.ndarray):
        if vectors.ndim != 2 or vectors.size == 0:
            return "", 0
        arr = np.asarray(vectors, dtype="<f4")
        return base64.b64encode(arr.tobytes()).decode("ascii"), int(arr.shape[1])
    try:
        rows = list(vectors)
    except TypeError:
        return "", 0
    if not rows:
        return "", 0
    try:
        dim = len(rows[0])
    except TypeError:
        return "", 0
    if dim <= 0:
        return "", 0
    if np is not None:
        arr = np.asarray(rows, dtype="<f4")
        if arr.ndim != 2 or arr.shape[0] != len(rows):
            return "", 0
        return base64.b64encode(arr.tobytes()).decode("ascii"), int(arr.shape[1])
    # 无 numpy 回退
    from array import array

    flat = array("f")
    for row in rows:
        if len(row) != dim:
            return "", 0
        flat.extend(float(x) for x in row)
    if sys.byteorder != "little":
        flat.byteswap()
    return base64.b64encode(flat.tobytes()).decode("ascii"), dim


def _vectors_from_b64(b64: str, dim: int, n_chunks: int) -> Any:
    """(base64, 维度, 块数) → 向量矩阵；无向量返回 []。长度对不上抛 ValueError。"""
    if not b64:
        if dim > 0:
            raise ValueError("声明了向量维度但缺少向量数据")
        return []
    raw = base64.b64decode(b64)
    expected = dim * n_chunks * 4
    if len(raw) != expected:
        raise ValueError(f"向量字节数 {len(raw)} 与 {n_chunks} 块 × {dim} 维不符（应为 {expected}）")
    if np is not None:
        arr = np.frombuffer(raw, dtype="<f4")
        return arr.reshape(n_chunks, dim).astype("float32", copy=True)
    from array import array

    flat = array("f")
    flat.frombytes(raw)
    if sys.byteorder != "little":
        flat.byteswap()
    return [list(flat[i * dim:(i + 1) * dim]) for i in range(n_chunks)]


# ── 条目编解码 ──────────────────────────────────────────────────

def serialize_entry(entry: FileEntry) -> dict[str, Any]:
    """FileEntry → 可 JSON 化的 dict。"""
    b64, dim = _vectors_to_b64(entry.vectors)
    return {
        "chunks": list(entry.chunks),
        "source_chars": int(entry.source_chars or 0),
        "chunk_overlap": int(entry.chunk_overlap or 0),
        "upload_time": float(entry.upload_time or 0.0),
        "last_used": float(entry.last_used or 0.0),
        "rounds": int(entry.rounds or 0),
        "summary": str(entry.summary or ""),
        "is_audio": bool(entry.is_audio),
        "is_video": bool(entry.is_video),
        "is_image": bool(entry.is_image),
        "sha256": str(entry.sha256 or ""),
        "dim": int(dim),
        "vectors": b64,
    }


def deserialize_entry(name: str, data: Any) -> FileEntry:
    """dict → FileEntry；结构非法抛 ValueError。"""
    if not isinstance(data, dict):
        raise ValueError("条目不是对象")
    chunks = data.get("chunks")
    if not isinstance(chunks, list) or not chunks:
        raise ValueError("chunks 非法")
    chunks = [str(c) for c in chunks]
    try:
        dim = int(data.get("dim") or 0)
    except (TypeError, ValueError) as e:
        raise ValueError("dim 非法") from e
    vectors = _vectors_from_b64(str(data.get("vectors") or ""), dim, len(chunks))
    now = time.time()
    try:
        upload_time = float(data.get("upload_time") or 0.0) or now
        last_used = float(data.get("last_used") or 0.0) or upload_time
    except (TypeError, ValueError) as e:
        raise ValueError("时间戳非法") from e
    return FileEntry(
        file_name=str(name),
        chunks=chunks,
        vectors=vectors,
        upload_time=upload_time,
        last_used=last_used,
        rounds=int(data.get("rounds") or 0),
        summary=str(data.get("summary") or ""),
        source_chars=int(data.get("source_chars") or 0),
        chunk_overlap=int(data.get("chunk_overlap") or 0),
        is_audio=bool(data.get("is_audio")),
        is_video=bool(data.get("is_video")),
        is_image=bool(data.get("is_image")),
        sha256=str(data.get("sha256") or ""),
    )


# ── 会话文件读写 ────────────────────────────────────────────────

def dumps_session(session_id: str, conversation_id: str, entries: List[FileEntry]) -> bytes:
    """会话 → JSON 字节串（含 last_active_at = 文件里最大的 last_used，供 LRU 淘汰用）。"""
    last_active = 0.0
    files: dict[str, Any] = {}
    for entry in entries:
        files[entry.file_name] = serialize_entry(entry)
        last_active = max(last_active, float(entry.last_used or 0.0))
    payload = {
        "version": FORMAT_VERSION,
        "session_id": str(session_id),
        "conversation_id": str(conversation_id),
        "last_active_at": last_active or time.time(),
        "files": files,
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def loads_session(raw: bytes) -> dict[str, Any]:
    """JSON 字节串 → 会话 dict；缺字段/版本不符抛 ValueError。"""
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"解析失败: {e}") from e
    if not isinstance(payload, dict):
        raise ValueError("顶层不是对象")
    if int(payload.get("version") or 0) != FORMAT_VERSION:
        raise ValueError(f"不支持的持久化版本: {payload.get('version')!r}")
    if not isinstance(payload.get("files"), dict):
        raise ValueError("files 非法")
    if "session_id" not in payload or "conversation_id" not in payload:
        raise ValueError("缺少会话标识")
    return payload


def write_atomic(path: Path, data: bytes) -> None:
    """同目录临时文件 + os.replace 原子写入。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".persist-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.remove(tmp_name)
        except OSError:
            pass
        raise
