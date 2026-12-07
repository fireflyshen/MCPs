#!/usr/bin/env python3
"""PIM Bills MCP.

职责边界：
- 处理本地账单文件（ZIP/CSV/XLSX/PDF），提供账本去重、校验、月报、ROI 审计与汇率抓取。
- ZIP 解压密码优先从 macOS Keychain 读取；可选 6 位数字穷举；密码不返回给模型。
- 解析结果只在 MCP 响应中返回，不落盘；每条交易生成 20 位纯数字 tx_id。
- `update_fx` 在记账/对账时按需通过官方 `beanprice` 抓取最新外汇汇率并幂等写入 `prices/fx.bean`。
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
import sys
import time
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from beancount import loader
from beancount.core import data
from mcp.server.mcpserver import MCPServer
from openpyxl import load_workbook
from pypdf import PdfReader

def _default_config_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "mcps"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "mcps"


def _default_inbox_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "PIM" / "inbox"
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "PIM" / "inbox"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "PIM" / "inbox"


CONFIG_DIR = Path(
    os.environ.get("MCP_CONFIG_DIR", _default_config_dir())
).expanduser()
BILLS_CONFIG_DIR = Path(
    os.environ.get("BILLS_CONFIG_DIR", CONFIG_DIR / "bills")
).expanduser()
DEFAULT_INBOX = Path(
    os.environ.get("PIM_BILLS_INBOX", _default_inbox_dir())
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
    """从系统凭据库读取密码（macOS Keychain / Windows 凭据管理器 / Linux Secret Service）；找不到返回 None。"""
    if sys.platform == "darwin" and shutil.which("security"):
        result = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-w"],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            password = result.stdout.strip()
            if password:
                return password
    try:
        import keyring

        password = keyring.get_password(service, "pim-bills")
        return password.strip() if password and password.strip() else None
    except Exception:
        return None


def _store_keychain(service: str, password: str) -> None:
    """把密码写回系统凭据库（macOS Keychain / Windows 凭据管理器 / Linux Secret Service）；密码不返回给模型。"""
    if sys.platform == "darwin" and shutil.which("security"):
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
        return
    try:
        import keyring

        keyring.set_password(service, "pim-bills", password)
    except Exception:
        pass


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


CANONICAL_SOURCES = ("Alipay", "WeChat", "ICBC", "CNCB", "Manual")
TX_ID_DIGITS = 20
TX_ID_BYTES = 8


def _canonical_source(source: str) -> str:
    text = str(source or "").strip()
    for canonical in CANONICAL_SOURCES:
        if text.lower() == canonical.lower():
            return canonical
    raise ValueError(f"unsupported source: {source!r}")


def _canonical_key(source: str, raw_key: str) -> str:
    key = " ".join(str(raw_key or "").strip().split())
    if not key:
        raise ValueError("raw_key must not be empty")
    if source in {"ICBC", "CNCB"}:
        parts = [part.strip() for part in key.split(":")]
        if parts:
            parts[0] = parts[0].lower()
        key = ":".join(parts)
    return key


def make_tx_id(source: str, raw_key: str) -> str:
    """Return the canonical 20-digit numeric tx_id.

    Matches `scripts/txid.py` in this MCP package.
    """
    canonical_source = _canonical_source(source)
    key = _canonical_key(canonical_source, raw_key)
    material = f"{canonical_source}\x1f{key}"
    digest = hashlib.sha256(material.encode("utf-8")).digest()
    value = int.from_bytes(digest[:TX_ID_BYTES], "big")
    return f"{value:0{TX_ID_DIGITS}d}"


def _row_tx_id(source: str, raw_key: str) -> str:
    return make_tx_id(source, raw_key) if raw_key else ""


@mcp.tool()
def compute_tx_id(source: str, raw_key: str) -> dict[str, Any]:
    """计算统一 tx_id：20 位纯数字；导入前先用它判断重复。"""
    try:
        return {
            "source": _canonical_source(source),
            "raw_key": _canonical_key(_canonical_source(source), raw_key),
            "tx_id": make_tx_id(source, raw_key),
        }
    except ValueError as exc:
        return {"error": str(exc)}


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


BILLS_ROOT = Path(
    os.environ.get("BILLS_ROOT", Path.home() / "Nexus" / "Bills")
).expanduser()
PIM_ROOT = Path(
    os.environ.get("PIM_ROOT", Path.home() / "Nexus" / "PIM")
).expanduser()
DEFAULT_LEDGER = (
    BILLS_ROOT / "main.bean"
    if (BILLS_ROOT / "main.bean").exists()
    else PIM_ROOT / "bills" / "main.bean"
)


def _ledger_path(ledger_path: str | None) -> Path:
    return (
        Path(ledger_path).expanduser().resolve()
        if ledger_path
        else DEFAULT_LEDGER
    )


def _parse_row_date(value: str) -> date | None:
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _time_kind(value: str) -> str | None:
    """Return 'date' / 'full' for a valid statement timestamp, else None."""
    text = str(value or "").strip()
    try:
        if len(text) == 10:
            date.fromisoformat(text)
            return "date"
        if len(text) == 19:
            datetime.fromisoformat(text)
            return "full"
    except ValueError:
        return None
    return None


def classify_rows(
    rows: list[dict[str, Any]],
    source_title: str,
    ledger_path: str | None = None,
) -> dict[str, Any]:
    """Read-only ledger match: already / linked / duplicate_candidate / non_event / new."""
    path = _ledger_path(ledger_path)
    if not path.exists():
        return {"error": "ledger_not_found", "ledger": str(path)}

    entries, errors, _ = loader.load_file(str(path))
    if errors:
        return {
            "error": "ledger_load_failed",
            "ledger": str(path),
            "error_count": len(errors),
        }

    ledger_keys: set[tuple[str, str]] = set()
    ledger_linked: set[str] = set()
    ledger_rows: list[dict[str, Any]] = []
    for txn in (
        entry for entry in entries if isinstance(entry, data.Transaction)
    ):
        meta = txn.meta or {}
        source = meta.get("source")
        tx_id = meta.get("tx_id")
        if source and tx_id:
            ledger_keys.add((source, tx_id))
        if meta.get("linked_id"):
            ledger_linked.add(meta["linked_id"])
        amounts = [
            abs(posting.units.number)
            for posting in txn.postings
            if posting.units and posting.units.number is not None
        ]
        ledger_rows.append({"date": txn.date, "amounts": amounts})

    report: dict[str, list[dict[str, Any]]] = {
        "already": [],
        "linked": [],
        "duplicate_candidate": [],
        "non_event": [],
        "new": [],
    }
    time_invalid: list[dict[str, Any]] = []
    time_full = 0
    time_date_only = 0
    for row in rows:
        kind = _time_kind(row.get("datetime", ""))
        if kind is None:
            time_invalid.append(row)
            continue
        if kind == "full":
            time_full += 1
        else:
            time_date_only += 1

        tx_id = row.get("tx_id")
        amount = abs(float(row.get("amount", 0) or 0))
        status = str(row.get("status", ""))

        if tx_id and (source_title, tx_id) in ledger_keys:
            report["already"].append(row)
            continue
        if tx_id and tx_id in ledger_linked:
            report["linked"].append(row)
            continue
        if (
            amount == 0
            or any(
                token in status
                for token in ("等待付款", "已关闭", "已取消", "失败")
            )
            or "已全额退款" in status
        ):
            report["non_event"].append(row)
            continue

        row_date = _parse_row_date(row.get("datetime", ""))
        fuzzy = False
        if row_date:
            for existing in ledger_rows:
                if abs(existing["date"] - row_date) > timedelta(days=2):
                    continue
                if any(
                    abs(value - amount) <= 0.01 for value in existing["amounts"]
                ):
                    fuzzy = True
                    break
        if fuzzy:
            report["duplicate_candidate"].append(row)
            continue
        report["new"].append(row)

    return {
        "source": source_title,
        "ledger": str(path),
        "rows": len(rows),
        "time": {
            "invalid": len(time_invalid),
            "full": time_full,
            "date_only": time_date_only,
        },
        "summary": {key: len(value) for key, value in report.items()},
        "items": report,
        "time_invalid": time_invalid,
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
        raw_tx_id = _clean(row.get("交易订单号"))
        rows.append(
            {
                "source": "alipay",
                "tx_id": _row_tx_id("Alipay", raw_tx_id),
                "raw_tx_id": raw_tx_id,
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

    headers = [
        str(cell).strip() if cell is not None else ""
        for cell in rows[header_index]
    ]
    out: list[dict[str, Any]] = []
    for row in rows[header_index + 1 :]:
        data = dict(zip(headers, row))
        if not _clean(data.get("交易时间")):
            continue
        raw_tx_id = _clean(data.get("交易单号"))
        out.append(
            {
                "source": "wechat",
                "tx_id": _row_tx_id("WeChat", raw_tx_id),
                "raw_tx_id": raw_tx_id,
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
def parse_statement(
    zip_path: str,
    source: str = "auto",
    keychain_service: str | None = None,
    allow_bruteforce: bool = False,
    max_rows: int = 500,
    ledger_path: str | None = None,
) -> dict[str, Any]:
    """一键完成：解压/破解 ZIP -> 解析 CSV/XLSX -> 计算 20 位数字 tx_id -> 账本去重。

    这是 AI 导入流程的统一入口；只读加载账本，不写账本。
    """
    unlock = unlock_zip(
        zip_path,
        keychain_service=keychain_service,
        allow_bruteforce=allow_bruteforce,
    )
    if not unlock.get("found"):
        return {"stage": "unlock", "unlock": unlock}

    extracted = unlock.get("paths", [])
    wanted = str(source or "auto").strip().lower()
    if wanted == "auto":
        suffix = Path(extracted[0]["path"]).suffix.lower() if extracted else ""
        wanted = (
            "alipay"
            if suffix == ".csv"
            else "wechat"
            if suffix == ".xlsx"
            else ""
        )
    if wanted not in {"alipay", "wechat"}:
        return {
            "stage": "detect",
            "error": "unsupported_source",
            "unlock": unlock,
        }

    suffix = ".csv" if wanted == "alipay" else ".xlsx"
    match = next(
        (
            item
            for item in extracted
            if Path(item["path"]).suffix.lower() == suffix
        ),
        None,
    )
    if match is None:
        return {
            "stage": "detect",
            "error": "no_matching_file",
            "unlock": unlock,
        }

    parsed = (
        parse_alipay_csv(match["path"], max_rows)
        if wanted == "alipay"
        else parse_wechat_xlsx(match["path"], max_rows)
    )
    source_title = "Alipay" if wanted == "alipay" else "WeChat"
    dedupe = classify_rows(
        parsed.get("transactions", []), source_title, ledger_path
    )
    return {
        "stage": "parsed",
        "source": wanted,
        "zip_path": str(Path(zip_path).expanduser().resolve()),
        "unlock": unlock,
        "parse": parsed,
        "dedupe": dedupe,
    }


@mcp.tool()
def check_overlap(
    statement_path: str,
    source: str,
    ledger_path: str | None = None,
    max_rows: int = 500,
) -> dict[str, Any]:
    """解析已解压的 CSV/XLSX，按 20 位数字 tx_id 与账本去重。"""
    wanted = str(source or "").strip().lower()
    if wanted == "alipay":
        parsed = parse_alipay_csv(statement_path, max_rows)
        source_title = "Alipay"
    elif wanted == "wechat":
        parsed = parse_wechat_xlsx(statement_path, max_rows)
        source_title = "WeChat"
    else:
        return {"error": "unsupported_source", "source": source}
    if parsed.get("error"):
        return {"stage": "parse", "parse": parsed}
    return {
        "stage": "checked",
        "statement": str(Path(statement_path).expanduser().resolve()),
        "parse_summary": parsed.get("summary"),
        **classify_rows(
            parsed.get("transactions", []), source_title, ledger_path
        ),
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


SCRIPTS_DIR = Path(__file__).resolve().parent / "scripts"


def _resolve_ledger_root(ledger_root: str | None) -> Path:
    return (
        Path(ledger_root).expanduser().resolve()
        if ledger_root
        else BILLS_ROOT.resolve()
    )


def _run_bundled_script(
    script_name: str,
    args: list[str],
    ledger_root: Path,
    timeout: int | None = 120,
) -> tuple[int, str]:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["BILLS_ROOT"] = str(ledger_root)
    try:
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / script_name), *args],
            cwd=str(ledger_root),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 124, f"TIMEOUT: {script_name} exceeded {timeout}s"
    out = proc.stdout.strip()
    if proc.stderr.strip():
        out = f"{out}\n{proc.stderr.strip()}" if out else proc.stderr.strip()
    return proc.returncode, out


@mcp.tool()
def check_ledger(
    ledger_root: str | None = None,
    written: list[str] | None = None,
    balances: bool = True,
    strict: bool = False,
) -> dict[str, Any]:
    """校验 Beancount 账本格式、规范元数据、去重键、时序与余额估值。"""
    root = _resolve_ledger_root(ledger_root)
    args = ["--root", str(root)]
    if written:
        args.extend(["--written", *written])
    if balances:
        args.append("--balances")
    if strict:
        args.append("--strict")
    code, out = _run_bundled_script("check.py", args, root)
    return {"ok": code == 0, "exit_code": code, "root": str(root), "output": out}


@mcp.tool()
def update_fx(
    ledger_root: str | None = None,
    date_str: str | None = None,
    backfill: bool = False,
    update_rate: str = "weekday",
    dry_run: bool = False,
) -> dict[str, Any]:
    """通过官方 beanprice 抓取最新外汇汇率并幂等更新 `prices/fx.bean`。

    每次记账或导入账单时调用，取代原 GitHub Actions 定时任务。
    """
    root = _resolve_ledger_root(ledger_root)
    args = ["--root", str(root)]
    if date_str:
        args.extend(["--date", date_str])
    elif backfill:
        args.extend(["--backfill", "--update-rate", update_rate])
    if dry_run:
        args.append("--dry-run")
    code, out = _run_bundled_script("update_prices.py", args, root, timeout=45)
    status = "error"
    if code == 0:
        if out.startswith("UPDATED:"):
            status = "updated"
        elif out.startswith("UNCHANGED:"):
            status = "unchanged"
        else:
            status = "ok"
    return {
        "ok": code == 0,
        "exit_code": code,
        "status": status,
        "root": str(root),
        "output": out,
    }


@mcp.tool()
def monthly_summary(
    month: str | None = None,
    ledger_root: str | None = None,
    fmt: str = "json",
) -> dict[str, Any]:
    """生成指定月份的收支统计、账户余额与按人民币估值汇总。"""
    root = _resolve_ledger_root(ledger_root)
    wanted_fmt = "markdown" if str(fmt).lower() == "markdown" else "json"
    args = ["--root", str(root), "--format", wanted_fmt]
    if month:
        args.extend(["--month", month])
    code, out = _run_bundled_script("monthly_summary.py", args, root)
    result: dict[str, Any] = {
        "ok": code == 0,
        "exit_code": code,
        "root": str(root),
        "format": wanted_fmt,
    }
    if code == 0 and wanted_fmt == "json":
        try:
            result["summary"] = json.loads(out)
        except json.JSONDecodeError:
            result["output"] = out
    else:
        result["output"] = out
    return result


@mcp.tool()
def generate_roi(
    month: str | None = None,
    annual: str | None = None,
    ledger_root: str | None = None,
) -> dict[str, Any]:
    """生成月度或年度消费 ROI 审计报告并写入 `roi/`。"""
    root = _resolve_ledger_root(ledger_root)
    args = ["--root", str(root)]
    if annual:
        args.extend(["--annual", annual])
    elif month:
        args.extend(["--month", month])
    else:
        return {"ok": False, "error": "month or annual is required"}
    code, out = _run_bundled_script("roi_monthly.py", args, root)
    return {"ok": code == 0, "exit_code": code, "root": str(root), "output": out}


if __name__ == "__main__":
    mcp.run()
