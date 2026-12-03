#!/usr/bin/env python3
"""PIM Bills MCP.

职责边界：
- 只处理本地账单文件（ZIP/CSV/XLSX/PDF），不访问网络。
- ZIP 解压密码优先从 macOS Keychain 读取；可选 6 位数字穷举。
- 解析结果只在 MCP 响应中返回，不落盘、不直接修改 Beancount 账本。
- 返回给模型的结果不包含 ZIP 密码。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from openpyxl import load_workbook
from pypdf import PdfReader

CONFIG_DIR = Path(
    os.environ.get("MCP_CONFIG_DIR", Path.home() / ".config" / "mcps")
).expanduser()
BILLS_CONFIG_DIR = Path(
    os.environ.get("BILLS_CONFIG_DIR", CONFIG_DIR / "bills")
).expanduser()
DEFAULT_INBOX = Path(
    os.environ.get(
        "PIM_BILLS_INBOX",
        Path.home() / "Library" / "Application Support" / "PIM" / "inbox",
    )
).expanduser()
mcp = MCPServer("bills")


def _resolve_dest_dir(dest_dir: str | None, default_name: str) -> Path:
    """下载/解压目录必须位于 inbox 根目录内。"""
    root = DEFAULT_INBOX.resolve()
    destination = (
        Path(dest_dir).expanduser().resolve()
        if dest_dir
        else root / default_name
    )
    if destination != root and root not in destination.parents:
        raise ValueError(f"dest_dir must be under {root}")
    destination.mkdir(parents=True, exist_ok=True)
    return destination


def _safe_filename(name: str) -> str:
    """清洗文件名，禁止路径穿越和过长文件名。"""
    base = os.path.basename(name or "file")
    base = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_", base)
    base = base.strip("._") or "file"
    if len(base) > 180:
        stem, dot, suffix = base.rpartition(".")
        base = (stem[:170] + dot + suffix) if dot else base[:180]
    return base


def _unique_path(directory: Path, filename: str) -> Path:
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


def _keychain_password(service: str) -> str | None:
    """从 Keychain 读取密码；找不到返回 None。"""
    result = subprocess.run(
        ["security", "find-generic-password", "-s", service, "-w"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    password = result.stdout.strip()
    return password or None


def _store_keychain(service: str, password: str) -> None:
    """把密码写回 Keychain；密码不返回给模型。"""
    subprocess.run(
        [
            "security",
            "add-generic-password",
            "-U",
            "-s",
            service,
            "-a",
            "pim-bills",
            "-w",
            password,
        ],
        capture_output=True,
        check=False,
    )


def _open_zip(path: Path) -> zipfile.ZipFile:
    # 国内银行/支付机构的 ZIP 文件名常为 GBK，指定 metadata_encoding 避免乱码。
    return zipfile.ZipFile(path, metadata_encoding="gbk")


@mcp.tool()
def inspect_zip(zip_path: str) -> dict[str, Any]:
    """列出 ZIP 内容、大小和加密状态，不解压。"""
    path = Path(zip_path).expanduser().resolve()
    with _open_zip(path) as zf:
        entries = []
        for info in zf.infolist():
            entries.append(
                {
                    "filename": info.filename,
                    "size": info.file_size,
                    "compressed_size": info.compress_size,
                    "encrypted": bool(info.flag_bits & 0x1),
                }
            )
    return {
        "zip_path": str(path),
        "count": len(entries),
        "encrypted": any(item["encrypted"] for item in entries),
        "entries": entries,
    }


@mcp.tool()
def unlock_zip(
    zip_path: str,
    dest_dir: str | None = None,
    keychain_service: str | None = None,
    allow_bruteforce: bool = False,
    max_attempts: int = 1_000_000,
) -> dict[str, Any]:
    """解压 ZIP：Keychain -> 可选 6 位数字穷举。

    成功时返回解压路径和尝试次数，不返回密码。
    """
    path = Path(zip_path).expanduser().resolve()
    destination = _resolve_dest_dir(dest_dir, path.stem)
    start = time.time()
    attempts = 0
    password: str | None = None
    source = "none"

    with _open_zip(path) as zf:
        infos = [info for info in zf.infolist() if not info.is_dir()]
        if not infos:
            return {"found": False, "error": "empty_zip", "attempts": 0}
        encrypted = any(info.flag_bits & 0x1 for info in infos)
        if not encrypted:
            extracted = _extract_zip(zf, infos, destination, None)
            return {
                "found": True,
                "encrypted": False,
                "attempts": 0,
                "elapsed": round(time.time() - start, 2),
                "paths": extracted,
            }

        if keychain_service:
            candidate = _keychain_password(keychain_service)
            if candidate:
                attempts += 1
                try:
                    zf.read(infos[0], pwd=candidate.encode())
                    password = candidate
                    source = "keychain"
                except Exception:  # noqa: BLE001
                    password = None

        if password is None and allow_bruteforce:
            # 银行/支付账单密码通常是 6 位数字；只做这一种有界搜索。
            limit = max(1, min(int(max_attempts), 1_000_000))
            for i in range(limit):
                attempts += 1
                candidate = f"{i:06d}"
                try:
                    zf.read(infos[0], pwd=candidate.encode())
                    password = candidate
                    source = "bruteforce"
                    break
                except Exception:  # noqa: BLE001
                    continue

        if password is None:
            return {
                "found": False,
                "encrypted": True,
                "attempts": attempts,
                "elapsed": round(time.time() - start, 2),
                "error": "password_not_found",
            }

        # 只有穷举出来的新密码才写回 Keychain；Keychain 命中的不重复写。
        if keychain_service and source == "bruteforce":
            _store_keychain(keychain_service, password)

        extracted = _extract_zip(zf, infos, destination, password)
        return {
            "found": True,
            "encrypted": True,
            "source": source,
            "attempts": attempts,
            "elapsed": round(time.time() - start, 2),
            "paths": extracted,
        }


def _extract_zip(
    zf: zipfile.ZipFile,
    infos: list[zipfile.ZipInfo],
    destination: Path,
    password: str | None,
) -> list[dict[str, Any]]:
    """安全落盘；同名文件自动追加序号。"""
    out: list[dict[str, Any]] = []
    for info in infos:
        data = zf.read(info, pwd=password.encode() if password else None)
        filename = _safe_filename(info.filename)
        path = _unique_path(destination, filename)
        path.write_bytes(data)
        out.append(
            {
                "filename": filename,
                "path": str(path),
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    return out


def _read_text(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "gb18030", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _amount(value: Any) -> float:
    if value is None:
        return 0.0
    text = str(value).strip().replace(",", "")
    if not text:
        return 0.0
    try:
        return float(text)
    except ValueError:
        return 0.0


def _direction(value: Any) -> str:
    text = str(value or "").strip()
    if text == "支出":
        return "expense"
    if text == "收入":
        return "income"
    return "neutral"


def _clean(value: Any) -> str:
    return str(value or "").strip().replace("\t", "")


def _summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    expense = sum(r["amount"] for r in rows if r["direction"] == "expense")
    income = sum(r["amount"] for r in rows if r["direction"] == "income")
    neutral = sum(r["amount"] for r in rows if r["direction"] == "neutral")
    return {
        "count": len(rows),
        "expense_count": sum(1 for r in rows if r["direction"] == "expense"),
        "income_count": sum(1 for r in rows if r["direction"] == "income"),
        "neutral_count": sum(1 for r in rows if r["direction"] == "neutral"),
        "expense_total": round(expense, 2),
        "income_total": round(income, 2),
        "neutral_total": round(neutral, 2),
    }


@mcp.tool()
def parse_alipay_csv(csv_path: str, max_rows: int = 500) -> dict[str, Any]:
    """解析支付宝 GBK CSV；只返回标准化结果，不写账本。"""
    path = Path(csv_path).expanduser().resolve()
    text = _read_text(path)
    lines = text.splitlines()
    header_index = next(
        (i for i, line in enumerate(lines) if line.startswith("交易时间,")),
        None,
    )
    if header_index is None:
        return {"error": "alipay_header_not_found", "path": str(path)}

    reader = csv.DictReader(io.StringIO("\n".join(lines[header_index:])))
    rows: list[dict[str, Any]] = []
    for row in reader:
        if not _clean(row.get("交易时间")):
            continue
        rows.append(
            {
                "source": "alipay",
                "tx_id": _clean(row.get("交易订单号")),
                "datetime": _clean(row.get("交易时间")),
                "amount": _amount(row.get("金额")),
                "direction": _direction(row.get("收/支")),
                "counterparty": _clean(row.get("交易对方")),
                "description": _clean(row.get("商品说明")),
                "funding_account": _clean(row.get("收/付款方式")),
                "status": _clean(row.get("交易状态")),
                "raw_category": _clean(row.get("交易分类")),
                "merchant_order": _clean(row.get("商家订单号")),
            }
        )
    rows = rows[: max(1, min(int(max_rows), 500))]
    summary = _summary(rows)
    # 不落盘任何标准化 JSON；结果只在 MCP 响应中返回。
    return {
        "source": "alipay",
        "path": str(path),
        "summary": summary,
        "transactions": rows,
    }


@mcp.tool()
def parse_wechat_xlsx(xlsx_path: str, max_rows: int = 500) -> dict[str, Any]:
    """解析微信 XLSX 账单；只返回标准化结果，不写账本。"""
    path = Path(xlsx_path).expanduser().resolve()
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    header_index = next(
        (
            i
            for i, row in enumerate(rows)
            if row and str(row[0]).strip() == "交易时间"
        ),
        None,
    )
    if header_index is None:
        return {"error": "wechat_header_not_found", "path": str(path)}

    headers = [str(cell).strip() if cell is not None else "" for cell in rows[header_index]]
    out: list[dict[str, Any]] = []
    for row in rows[header_index + 1 :]:
        data = dict(zip(headers, row))
        if not _clean(data.get("交易时间")):
            continue
        out.append(
            {
                "source": "wechat",
                "tx_id": _clean(data.get("交易单号")),
                "datetime": _clean(data.get("交易时间")),
                "amount": _amount(data.get("金额(元)")),
                "direction": _direction(data.get("收/支")),
                "counterparty": _clean(data.get("交易对方")),
                "description": _clean(data.get("商品")),
                "funding_account": _clean(data.get("支付方式")),
                "status": _clean(data.get("当前状态")),
                "raw_category": _clean(data.get("交易类型")),
                "merchant_order": _clean(data.get("商户单号")),
            }
        )
    out = out[: max(1, min(int(max_rows), 500))]
    summary = _summary(out)
    # 不落盘任何标准化 JSON；结果只在 MCP 响应中返回。
    return {
        "source": "wechat",
        "path": str(path),
        "summary": summary,
        "transactions": out,
    }


@mcp.tool()
def parse_pdf_text(pdf_path: str, max_chars: int = 8000) -> dict[str, Any]:
    """提取 PDF 文本，供后续账单解析或人工核对。"""
    path = Path(pdf_path).expanduser().resolve()
    reader = PdfReader(path)
    text = "\n".join((page.extract_text() or "") for page in reader.pages)
    return {
        "path": str(path),
        "pages": len(reader.pages),
        "chars": len(text),
        "text": text[: max(1, int(max_chars))],
        "truncated": len(text) > max_chars,
    }


@mcp.tool()
def cleanup(paths: list[str]) -> dict[str, Any]:
    """删除本批已处理完的原始账单文件/解压目录。

    只允许删除 ~/Library/Application Support/PIM/inbox 下的路径；
    账本、Keychain、~/.config/mcps 永远不会被删除。
    只有本批账单成功对账/写入并通过 check 后才调用。
    """
    root = DEFAULT_INBOX.resolve()
    deleted: list[str] = []
    skipped: list[dict[str, str]] = []
    for raw in paths:
        path = Path(raw).expanduser().resolve()
        if path == root or root not in path.parents:
            skipped.append({"path": str(path), "reason": "outside_inbox"})
            continue
        if not path.exists():
            skipped.append({"path": str(path), "reason": "not_found"})
            continue
        try:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
            deleted.append(str(path))
        except OSError as exc:
            skipped.append({"path": str(path), "reason": type(exc).__name__})
    return {"deleted": deleted, "skipped": skipped}


if __name__ == "__main__":
    mcp.run()
