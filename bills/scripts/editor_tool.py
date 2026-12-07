#!/usr/bin/env python3
"""Compact editor helper for Bills (Emacs / Neovim / Vim).

Uses official `beancount` from the installed Bills MCP runtime `.venv`,
exposing the JSON/text interface expected by `editor/{emacs.el,nvim.lua,vim.vim}`:
  root | index | align | hover | new-tx | check | summary | update-fx | fava
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import socket
import subprocess
import sys
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("BILLS_ROOT", Path.home() / "Nexus" / "Bills")).expanduser().resolve()
MAIN_BEAN = ROOT / "main.bean"

ACCOUNT_RE = r"(?:Assets|Liabilities|Equity|Income|Expenses):[A-Za-z0-9:_-]+"
OPEN_RE = re.compile(
    rf"^(\d{{4}}-\d{{2}}-\d{{2}})\s+open\s+({ACCOUNT_RE})(?:\s+([A-Z0-9,._-]+))?[^;\n]*(?:;\s*(.*))?$"
)
CLOSE_RE = re.compile(rf"^\d{{4}}-\d{{2}}-\d{{2}}\s+close\s+({ACCOUNT_RE})\b")
META_RE = re.compile(r'^\s+([a-zA-Z0-9_-]+):\s+"([^"]*)"')
TX_HEAD_RE = re.compile(r'^\d{4}-\d{2}-\d{2}\s+[*!]\s+"([^"]*)"')
POSTING_RE = re.compile(
    rf"^(\s+)((?:[*!]\s+)?{ACCOUNT_RE})\s+(-?[0-9,]+(?:\.[0-9]+)?)\s+([A-Z][A-Z0-9._-]*)(.*)$"
)
BALANCE_RE = re.compile(
    rf"^(\d{{4}}-\d{{2}}-\d{{2}}\s+balance\s+{ACCOUNT_RE})\s+(-?[0-9,]+(?:\.[0-9]+)?)\s+([A-Z][A-Z0-9._-]*)(.*)$"
)
PRICE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}\s+price\s+[A-Z][A-Z0-9._-]*)\s+(-?[0-9,]+(?:\.[0-9]+)?)\s+([A-Z][A-Z0-9._-]*)(.*)$"
)
DIAG_RE = re.compile(r"^(.+?\.bean(?:count)?):(\d+):\s*(.+)$")


def _out(obj: object) -> int:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    return 0


def _ledger_files() -> list[dict[str, str]]:
    groups = [
        ("main", [MAIN_BEAN]),
        ("acct", sorted((ROOT / "accounts").glob("*.bean"))),
        ("open", sorted((ROOT / "opening").glob("*.bean"))),
        ("fx", sorted((ROOT / "prices").glob("*.bean"))),
        ("rec", sorted((ROOT / "reconciliation").glob("*.bean"))),
        ("jrnl", sorted((ROOT / "journal").rglob("*.bean"), reverse=True)),
    ]
    files: list[dict[str, str]] = []
    seen: set[Path] = set()
    for grp, paths in groups:
        for p in paths:
            rp = p.resolve()
            if rp.is_file() and rp not in seen:
                seen.add(rp)
                files.append({"group": grp, "rel": rp.relative_to(ROOT).as_posix(), "path": str(rp)})
    return files


def cmd_root() -> int:
    return _out({"root": str(ROOT), "main_bean": str(MAIN_BEAN) if MAIN_BEAN.is_file() else ""})


def cmd_index() -> int:
    files = _ledger_files()
    accounts: dict[str, dict] = {}
    closed: set[str] = set()
    currencies: set[str] = {"CNY", "USD", "GBP"}
    payees: set[str] = set()
    tags: set[str] = set()
    links: set[str] = set()

    for f in files:
        p = Path(f["path"])
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        cur_acct: str | None = None
        for lineno, line in enumerate(lines, 1):
            if m := OPEN_RE.match(line):
                name = m.group(2)
                curs = [c for c in (m.group(3) or "").split(",") if c]
                currencies.update(curs)
                accounts[name] = {
                    "name": name,
                    "file": str(p),
                    "line": lineno,
                    "currencies": curs,
                    "flux_label": "",
                    "label": (m.group(4) or "").strip(),
                    "closed": False,
                }
                cur_acct = name
                continue
            if cur_acct:
                if mm := META_RE.match(line):
                    if mm.group(1) == "flux_label":
                        accounts[cur_acct]["flux_label"] = mm.group(2)
                    continue
                if not line.startswith((" ", "\t")):
                    cur_acct = None
            if m := CLOSE_RE.match(line):
                closed.add(m.group(1))
            elif m := TX_HEAD_RE.match(line):
                if m.group(1):
                    payees.add(m.group(1))
                tags.update(re.findall(r"(?:^|\s)#([A-Za-z0-9_.-]+)", line))
                links.update(re.findall(r"(?:^|\s)\^([A-Za-z0-9_.-]+)", line))

    for name in closed:
        if name in accounts:
            accounts[name]["closed"] = True

    return _out({
        "root": str(ROOT),
        "main_bean": str(MAIN_BEAN),
        "accounts": [accounts[k] for k in sorted(accounts)],
        "currencies": sorted(currencies),
        "payees": sorted(payees),
        "tags": sorted(tags),
        "links": sorted(links),
        "files": files,
    })


def cmd_align(min_col: int) -> int:
    text = sys.stdin.read()
    out_lines: list[str] = []
    for line in text.splitlines():
        if m := POSTING_RE.match(line):
            left = f"    {m.group(2)}"
            amt, cur, tail = m.group(3), m.group(4), m.group(5)
            pad = max(2, min_col - len(left) - len(amt))
            out_lines.append(f"{left}{' ' * pad}{amt} {cur}{tail}")
        elif m := BALANCE_RE.match(line):
            left, amt, cur, tail = m.group(1), m.group(2), m.group(3), m.group(4)
            pad = max(2, min_col - len(left) - len(amt))
            out_lines.append(f"{left}{' ' * pad}{amt} {cur}{tail}")
        elif m := PRICE_RE.match(line):
            left, amt, cur, tail = m.group(1), m.group(2), m.group(3), m.group(4)
            pad = max(2, min_col - len(left) - len(amt))
            out_lines.append(f"{left}{' ' * pad}{amt} {cur}{tail}")
        else:
            out_lines.append(line)
    res = "\n".join(out_lines)
    if text.endswith("\n"):
        res += "\n"
    sys.stdout.write(res)
    return 0


def cmd_hover(account: str) -> int:
    from beancount import loader
    from beancount.core import data, prices

    entries, _, _ = loader.load_file(str(MAIN_BEAN))
    price_map = prices.build_price_map(entries)
    balances: dict[str, Decimal] = defaultdict(Decimal)
    recent: list[str] = []
    label = ""

    for e in entries:
        if isinstance(e, data.Open) and e.account == account:
            label = str(e.meta.get("flux_label", "") or "")
        elif isinstance(e, data.Transaction):
            for p in e.postings:
                if p.account == account and p.units is not None:
                    balances[p.units.currency] += p.units.number
                    recent.append(f"  {e.date}  {e.payee or e.narration or ''}  {p.units.number:,.2f} {p.units.currency}")

    lines = [account + (f"  ({label})" if label else "")]
    if balances:
        cny_total = Decimal(0)
        for cur, amt in sorted(balances.items()):
            lines.append(f"  Balance: {amt:,.2f} {cur}")
            if cur == "CNY":
                cny_total += amt
            else:
                _, rate = prices.get_latest_price(price_map, (cur, "CNY"))
                if rate is not None:
                    cny_total += amt * rate
        if set(balances) - {"CNY"}:
            lines.append(f"  Est CNY: {cny_total:,.2f} CNY")
    else:
        lines.append("  Balance: 0.00 CNY")

    if recent:
        lines.append("")
        lines.append("Recent postings:")
        lines.extend(recent[-5:])
    return _out({"lines": lines})


def cmd_new_tx() -> int:
    now = dt.datetime.now()
    today = now.strftime("%Y-%m-%d")
    pay_time = now.strftime("%Y-%m-%d %H:%M:%S")
    tx_id = f"manual:{now.strftime('%Y%m%d')}:01"
    lines = [
        f'{today} * "" ""',
        '    source: "Manual"',
        f'    pay_time: "{pay_time}"',
        f'    tx_id: "{tx_id}"',
        "    Expenses:Food:Meals                                             0.00 CNY",
        "    Assets:Cash:WeChat                                             -0.00 CNY",
    ]
    return _out({"lines": lines, "text": "\n".join(lines) + "\n"})


def _run_py(script_path: Path, extra: list[str]) -> tuple[int, str]:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["BILLS_ROOT"] = str(ROOT)
    proc = subprocess.run(
        [sys.executable, str(script_path), *extra],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    out = proc.stdout.strip()
    if proc.stderr.strip():
        out = f"{out}\n{proc.stderr.strip()}" if out else proc.stderr.strip()
    return proc.returncode, out


def cmd_check(strict: bool) -> int:
    args = ["--root", str(ROOT), "--balances"] + (["--strict"] if strict else [])
    code, out = _run_py(SCRIPT_DIR / "check.py", args)
    diags = []
    for ln in out.splitlines():
        if m := DIAG_RE.match(ln.strip()):
            fp = Path(m.group(1))
            if not fp.is_absolute():
                fp = (ROOT / fp).resolve()
            diags.append({"file": str(fp), "line": int(m.group(2)), "message": m.group(3).strip()})
    _out({"ok": code == 0, "code": code, "root": str(ROOT), "output": out, "diagnostics": diags})
    return 0 if code == 0 else 1


def cmd_summary(month: str | None, fmt: str) -> int:
    args = ["--root", str(ROOT), "--format", fmt] + (["--month", month] if month else [])
    code, out = _run_py(SCRIPT_DIR / "monthly_summary.py", args)
    _out({"ok": code == 0, "code": code, "root": str(ROOT), "output": out})
    return 0 if code == 0 else 1


def cmd_update_fx(backfill: bool) -> int:
    args = ["--root", str(ROOT)] + (["--backfill"] if backfill else [])
    code, out = _run_py(SCRIPT_DIR / "update_prices.py", args)
    _out({"ok": code == 0, "code": code, "root": str(ROOT), "output": out})
    return 0 if code == 0 else 1


def cmd_fava(port: int) -> int:
    url = f"http://127.0.0.1:{port}"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.2)
        if s.connect_ex(("127.0.0.1", port)) == 0:
            return _out({"ok": True, "url": url, "already_running": True, "main_bean": str(MAIN_BEAN)})
    fava_bin = Path(sys.executable).with_name("fava")
    if not fava_bin.exists():
        _out({"ok": False, "error": "未找到 Bills MCP 运行环境中的 fava"})
        return 1
    proc = subprocess.Popen(
        [str(fava_bin), "--host", "127.0.0.1", "--port", str(port), str(MAIN_BEAN)],
        cwd=str(ROOT),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return _out({"ok": True, "url": url, "pid": proc.pid, "already_running": False, "main_bean": str(MAIN_BEAN)})


def main() -> int:
    p = argparse.ArgumentParser(prog="editor_tool.py")
    p.add_argument("subcmd", choices=["root", "index", "align", "hover", "new-tx", "check", "summary", "update-fx", "fava"])
    p.add_argument("--file", default=None)
    p.add_argument("--min-col", type=int, default=72)
    p.add_argument("--account", default=None)
    p.add_argument("--month", default=None)
    p.add_argument("--format", default="markdown")
    p.add_argument("--strict", action="store_true")
    p.add_argument("--backfill", action="store_true")
    p.add_argument("--port", type=int, default=5000)
    args = p.parse_args()

    if args.subcmd == "root":
        return cmd_root()
    if args.subcmd == "index":
        return cmd_index()
    if args.subcmd == "align":
        return cmd_align(args.min_col)
    if args.subcmd == "hover":
        return cmd_hover(args.account or "")
    if args.subcmd == "new-tx":
        return cmd_new_tx()
    if args.subcmd == "check":
        return cmd_check(args.strict)
    if args.subcmd == "summary":
        return cmd_summary(args.month, args.format)
    if args.subcmd == "update-fx":
        return cmd_update_fx(args.backfill)
    if args.subcmd == "fava":
        return cmd_fava(args.port)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
