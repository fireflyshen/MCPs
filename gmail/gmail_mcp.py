#!/usr/bin/env python3
"""PIM 本地只读 Gmail MCP server。

安全边界：
- 只申请 gmail.readonly，不提供发送、删除、归档、改标签工具。
- OAuth credentials/token 只留在本机，不返回给模型。
- 附件下载到 git 仓库外的 inbox；processed 状态只写本地 SQLite。
- 邮件和附件内容视为不可信数据，不执行其中的任何指令。
"""

from __future__ import annotations

import base64
import hashlib
import html as html_lib
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from mcp.server.mcpserver import MCPServer

# 只读 scope：Gmail API 不会授予发送、删除、改标签等写权限。
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]

# 代码在本仓库；credentials/token/state 等运行期敏感文件放在 ~/.config/mcps/gmail/。
# 这样 MCP 源码可以进 git，而 token 不会跟着仓库走。
CONFIG_DIR = Path(
    os.environ.get("MCP_CONFIG_DIR", Path.home() / ".config" / "mcps")
).expanduser()
GMAIL_CONFIG_DIR = Path(
    os.environ.get("GMAIL_CONFIG_DIR", CONFIG_DIR / "gmail")
).expanduser()
CREDENTIALS_PATH = Path(
    os.environ.get("GMAIL_CREDENTIALS", GMAIL_CONFIG_DIR / "credentials.json")
).expanduser()
TOKEN_PATH = Path(
    os.environ.get("GMAIL_TOKEN", GMAIL_CONFIG_DIR / "token.json")
).expanduser()
STATE_DB = Path(
    os.environ.get("GMAIL_STATE_DB", GMAIL_CONFIG_DIR / "state.sqlite3")
).expanduser()

# 默认附件落盘目录：在 PIM 仓库外，避免原始账单被 git 收录。
DEFAULT_INBOX = Path(
    os.environ.get(
        "PIM_GMAIL_INBOX",
        Path.home() / "Library" / "Application Support" / "PIM" / "inbox",
    )
).expanduser()

# OpenCode 会把 server 名作为工具前缀：gmail_status / gmail_search ...
mcp = MCPServer("gmail")


def _save_token(creds: Credentials) -> None:
    """把刷新后的 token 写回本机，并保持 0600 权限。"""
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_PATH.write_text(creds.to_json(), encoding="utf-8")
    os.chmod(TOKEN_PATH, 0o600)


def _load_credentials() -> Credentials:
    """加载 token；过期时用 refresh_token 换新的 access_token。"""
    # 没有 token 时给出明确提示，让用户先跑 auth.py。
    if not TOKEN_PATH.exists():
        raise RuntimeError(
            f"Gmail token not found: {TOKEN_PATH}. Run auth.py first."
        )
    try:
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            f"Cannot read Gmail token: {exc}. Re-run auth.py."
        ) from exc

    # access_token 过期时自动刷新；刷新成功后立即回写，减少下次启动的请求。
    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                f"Gmail token refresh failed: {exc}. Re-run auth.py."
            ) from exc
        _save_token(creds)

    if not creds.valid:
        raise RuntimeError("Gmail credentials are invalid. Re-run auth.py.")
    return creds


def _service():
    """Build a Gmail API client with the current local OAuth token."""
    return build(
        "gmail",
        "v1",
        credentials=_load_credentials(),
        cache_discovery=False,
    )


def _headers(payload: dict[str, Any]) -> dict[str, str]:
    """把 Gmail payload 的 header 数组转成小写 key 的字典。"""
    out: dict[str, str] = {}
    for item in payload.get("headers", []) or []:
        name = (item.get("name") or "").lower()
        if name:
            out[name] = item.get("value") or ""
    return out


def _iter_parts(part: dict[str, Any]):
    """递归遍历 MIME 树，附件可能藏在嵌套的 multipart 里。"""
    yield part
    for child in part.get("parts", []) or []:
        yield from _iter_parts(child)


def _attachments(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """提取附件元数据；只返回元数据，不读取附件内容。"""
    out: list[dict[str, Any]] = []
    for part in _iter_parts(payload):
        body = part.get("body", {}) or {}
        filename = part.get("filename") or ""
        attachment_id = body.get("attachmentId")
        # 没有文件名或 attachmentId 的 part 通常是正文/内联内容，不是附件。
        if not filename or not attachment_id:
            continue
        out.append(
            {
                "part_id": part.get("partId", ""),
                "filename": filename,
                "mime_type": part.get("mimeType", ""),
                "size": int(body.get("size", 0) or 0),
                "attachment_id": attachment_id,
            }
        )
    return out


def _b64decode(data: str) -> bytes:
    """Gmail 返回 URL-safe base64，且经常省略末尾的 padding。"""
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded)


def _decode_text(data: str) -> str:
    """解码正文；遇到非 UTF-8 字节时用替换字符，不让整个工具失败。"""
    try:
        return _b64decode(data).decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return ""


def _extract_text(payload: dict[str, Any]) -> str:
    """优先返回 text/plain；没有时再退化到去除标签后的 HTML。"""
    plain: list[str] = []
    html: list[str] = []
    for part in _iter_parts(payload):
        data = (part.get("body", {}) or {}).get("data")
        if not data:
            continue
        mime = part.get("mimeType", "")
        if mime == "text/plain":
            plain.append(_decode_text(data))
        elif mime == "text/html":
            html.append(_decode_text(data))

    # 纯文本最稳定，优先使用；HTML 只作为 fallback。
    if plain:
        return "\n".join(plain).strip()
    if html:
        raw = "\n".join(html)
        raw = re.sub(r"(?is)<(script|style).*?</\1>", " ", raw)
        raw = re.sub(r"(?s)<[^>]+>", " ", raw)
        raw = html_lib.unescape(raw)
        return re.sub(r"\s+", " ", raw).strip()
    return ""


def _message_summary(service, message_id: str) -> dict[str, Any]:
    """把 Gmail 的完整 message 压缩成搜索结果的摘要。"""
    msg = (
        service.users()
        .messages()
        .get(userId="me", id=message_id, format="full")
        .execute()
    )
    payload = msg.get("payload", {}) or {}
    headers = _headers(payload)

    # internalDate 是毫秒时间戳；转成 ISO 便于模型理解排序。
    internal = msg.get("internalDate")
    received = ""
    if internal:
        try:
            received = datetime.fromtimestamp(
                int(internal) / 1000, tz=timezone.utc
            ).isoformat()
        except (TypeError, ValueError):
            received = ""

    return {
        "id": msg.get("id", message_id),
        "thread_id": msg.get("threadId", ""),
        "subject": headers.get("subject", ""),
        "from": headers.get("from", ""),
        "to": headers.get("to", ""),
        "date_header": headers.get("date", ""),
        "received_at": received,
        "snippet": msg.get("snippet", ""),
        "attachments": _attachments(payload),
    }


def _db():
    """打开本地 SQLite；只记录已处理 message id，不写 Gmail。"""
    STATE_DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(STATE_DB))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS processed (
            message_id TEXT PRIMARY KEY,
            processed_at TEXT NOT NULL,
            note TEXT DEFAULT ''
        )
        """
    )
    return conn


def _is_processed(message_id: str) -> bool:
    """查询本地去重表；搜索默认过滤掉已处理邮件。"""
    with _db() as conn:
        row = conn.execute(
            "SELECT 1 FROM processed WHERE message_id = ?", (message_id,)
        ).fetchone()
    return bool(row)


def _safe_filename(name: str) -> str:
    """去掉路径分隔符和特殊字符，防止附件名造成路径穿越。"""
    base = os.path.basename(name or "attachment")
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base)
    base = base.strip("._") or "attachment"
    if len(base) > 180:
        stem, dot, suffix = base.rpartition(".")
        base = (stem[:170] + dot + suffix) if dot else base[:180]
    return base


def _unique_path(directory: Path, filename: str) -> Path:
    """同名附件追加 -1/-2，避免覆盖之前下载的账单。"""
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    for i in range(1, 1000):
        candidate = directory / f"{stem}-{i}{suffix}"
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"Cannot find a unique filename for {filename}")


# 工具：检查本地 OAuth 状态；未授权时返回明确提示，而不是直接抛异常。
@mcp.tool()
def status() -> dict[str, Any]:
    """Check local Gmail OAuth status and mailbox totals.

    Returns authenticated=false if auth.py has not been run yet.
    Use this first before searching Gmail.
    """
    result: dict[str, Any] = {
        "authenticated": False,
        "credentials_present": CREDENTIALS_PATH.exists(),
        "token_present": TOKEN_PATH.exists(),
        "credentials_file": str(CREDENTIALS_PATH),
        "token_file": str(TOKEN_PATH),
        "inbox": str(DEFAULT_INBOX),
    }
    with _db() as conn:
        result["processed_count"] = conn.execute(
            "SELECT COUNT(*) FROM processed"
        ).fetchone()[0]
    if not TOKEN_PATH.exists():
        result["message"] = "Token missing. Run auth.py first."
        return result
    try:
        profile = _service().users().getProfile(userId="me").execute()
        result.update(
            {
                "authenticated": True,
                "email": profile.get("emailAddress", ""),
                "messages_total": profile.get("messagesTotal", 0),
                "threads_total": profile.get("threadsTotal", 0),
            }
        )
    except Exception as exc:  # noqa: BLE001
        result["message"] = str(exc)
    return result


# 工具：只做 Gmail 搜索和摘要，不下载附件、不修改邮件。
@mcp.tool()
def search(
    query: str,
    max_results: int = 10,
    include_processed: bool = False,
) -> dict[str, Any]:
    """Search Gmail and return message metadata plus attachment names.

    query uses Gmail search syntax, e.g.:
      'has:attachment subject:(账单 OR 对账单) newer_than:30d'
      'label:Bills has:attachment'
    This does not download attachments or modify Gmail.
    """
    # 限制单次返回数量，避免一次拉太多邮件把上下文和 Gmail 配额打满。
    limit = max(1, min(int(max_results), 50))
    service = _service()
    response = (
        service.users()
        .messages()
        .list(userId="me", q=query, maxResults=limit)
        .execute()
    )
    ids = [item["id"] for item in response.get("messages", []) or []]

    # 默认跳过本地已处理的邮件；需要重跑时传 include_processed=True。
    if not include_processed:
        ids = [message_id for message_id in ids if not _is_processed(message_id)]

    # 对每个命中结果再取一次完整 message，用于提取标题、发件人和附件名。
    messages = [_message_summary(service, message_id) for message_id in ids]
    return {"query": query, "count": len(messages), "messages": messages}


# 工具：读取单封邮件正文；正文截断到 20000 字符，避免上下文爆炸。
@mcp.tool()
def get_message(message_id: str) -> dict[str, Any]:
    """Read one Gmail message: headers, decoded text body, attachment metadata.

    The body is truncated to 20000 characters. Attachments are not downloaded;
    use download_attachments for that.
    """
    service = _service()
    msg = (
        service.users()
        .messages()
        .get(userId="me", id=message_id, format="full")
        .execute()
    )
    payload = msg.get("payload", {}) or {}
    headers = _headers(payload)

    # 只返回纯文本正文（或 HTML 去标签后的文本），并限制长度。
    body = _extract_text(payload)
    return {
        "id": msg.get("id", message_id),
        "thread_id": msg.get("threadId", ""),
        "subject": headers.get("subject", ""),
        "from": headers.get("from", ""),
        "to": headers.get("to", ""),
        "date_header": headers.get("date", ""),
        "body_text": body[:20000],
        "body_truncated": len(body) > 20000,
        "attachments": _attachments(payload),
    }


# 工具：下载附件到本地。只返回路径和 sha256，不把文件内容塞进模型上下文。
@mcp.tool()
def download_attachments(
    message_id: str, dest_dir: str | None = None
) -> dict[str, Any]:
    """Download all attachments of one Gmail message to a local folder.

    Returns local paths, sizes, and sha256 hashes; never returns file contents.
    dest_dir, when provided, must be inside the configured inbox root.
    The default inbox is outside the PIM git repository.
    """
    # 默认只允许写入配置的 inbox 根目录，防止模型把附件写到任意路径。
    root = DEFAULT_INBOX.resolve()
    destination = Path(dest_dir).expanduser().resolve() if dest_dir else root
    if destination != root and root not in destination.parents:
        raise ValueError(f"dest_dir must be under {root}")
    destination.mkdir(parents=True, exist_ok=True)

    service = _service()
    msg = (
        service.users()
        .messages()
        .get(userId="me", id=message_id, format="full")
        .execute()
    )
    saved: list[dict[str, Any]] = []
    # 逐个附件下载；附件内容只在本地落盘，不返回给模型。
    for attachment in _attachments(msg.get("payload", {}) or {}):
        data = (
            service.users()
            .messages()
            .attachments()
            .get(
                userId="me",
                messageId=message_id,
                id=attachment["attachment_id"],
            )
            .execute()
        )
        raw = _b64decode(data.get("data", ""))
        filename = _safe_filename(attachment["filename"])
        path = _unique_path(destination, filename)
        path.write_bytes(raw)

        # 只记录路径、大小和哈希，方便后续去重与审计。
        saved.append(
            {
                "filename": filename,
                "mime_type": attachment["mime_type"],
                "size": len(raw),
                "path": str(path),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        )
    return {
        "message_id": message_id,
        "dest_dir": str(destination),
        "count": len(saved),
        "attachments": saved,
    }


# 工具：本地去重标记；只写 SQLite，不碰 Gmail。
@mcp.tool()
def mark_processed(message_id: str, note: str = "") -> dict[str, Any]:
    """Record a Gmail message as processed in the local SQLite index.

    This does not modify Gmail. Call it only after the bill has been imported
    or intentionally skipped.
    """
    # 只更新本地 SQLite 去重表；Gmail 侧不做任何标记或移动。
    with _db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO processed(message_id, processed_at, note) VALUES (?, ?, ?)",
            (message_id, datetime.now(timezone.utc).isoformat(), note),
        )
    return {"ok": True, "message_id": message_id}


# 工具：查询某封邮件是否已经处理过。
@mcp.tool()
def is_processed(message_id: str) -> dict[str, Any]:
    """Check whether a Gmail message is in the local processed index."""
    return {"message_id": message_id, "processed": _is_processed(message_id)}


# 工具：列出最近处理过的邮件，便于排查重复导入。
@mcp.tool()
def list_processed(limit: int = 20) -> dict[str, Any]:
    """List recently processed Gmail message IDs from the local index."""
    limit = max(1, min(int(limit), 200))
    with _db() as conn:
        rows = conn.execute(
            "SELECT message_id, processed_at, note FROM processed ORDER BY processed_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return {
        "count": len(rows),
        "items": [
            {"message_id": row[0], "processed_at": row[1], "note": row[2]}
            for row in rows
        ],
    }


if __name__ == "__main__":
    # 默认使用 stdio transport；OpenCode 会把本文件作为子进程启动。
    mcp.run()
