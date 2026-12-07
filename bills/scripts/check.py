#!/usr/bin/env python3
"""Bills ledger validation script.

Checks Beancount integrity, file inclusion, formatting rules,
canonical metadata schema, deduplication keys, chronological order,
link/HTML hygiene, flux_label coverage, and non-negative liquid assets.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections import Counter, defaultdict
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from txid import TX_ID_RE  # noqa: E402

FORBIDDEN_DIRS = ("accruals", "assertion", "budgets", "init", "accounts/data")
FORBIDDEN_ACCOUNT_TOKENS = ("FIXME", "Unknown", "Other", "Prepaid", "Accrued")
FORBIDDEN_TAGS = {"planned"}
HTML_ENTITY_RE = re.compile(r"&(?:amp|lt|gt|quot|apos);")

CANONICAL_META_ORDER = (
    "source",
    "pay_time",
    "tx_id",
    "linked_id",
    "subscription_id",
    "period",
    "note",
)
CANONICAL_META_INDEX = {k: i for i, k in enumerate(CANONICAL_META_ORDER)}
CANONICAL_SOURCES = {"Alipay", "WeChat", "ICBC", "CNCB", "Manual"}
PAY_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2}:\d{2})?$")
PERIOD_RE = re.compile(r"^\d{4}-\d{2}$")

NON_NEGATIVE_ASSET_PREFIXES = (
    "Assets:Bank:",
    "Assets:Cash:",
    "Assets:Investments:",
    "Assets:StoredValue:",
)
# Documented historical cross-day auto-repayment timing (repaid 05-14, YuEBao arrived 05-15 00:03:46).
ALLOWED_NEGATIVE_ASSET_EVENTS = {
    ("Assets:Bank:ICBC-4931", "CNY", "2026-05-14"),
}

POSTING_RE = re.compile(
    r"^(\s+)((?:Assets|Liabilities|Equity|Income|Expenses):[A-Za-z0-9:_-]+)(\s+)(.+)$"
)
SIMPLE_AMOUNT_RE = re.compile(r"^(-?\d+(?:\.\d+)?)\s+([A-Z][A-Z0-9._-]*)$")
TX_HEAD_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s+([*!])(?:\s+(.*))?$")
OPEN_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s+open\s+(\S+)(.*)$")
META_RE = re.compile(r"^(\s+)([a-zA-Z0-9_-]+):\s*(.*)$")
PRICE_LINE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})\s+price\s+([A-Z][A-Z0-9._-]*)\s+(\d+(?:\.\d+)?)\s+([A-Z][A-Z0-9._-]*)$"
)
FAMILY_DEBT_ACCOUNT = "Liabilities:Family:Debt"


def check_text_boundaries(
    path: Path, rel: str, errors: list[str]
) -> str | None:
    raw = path.read_bytes()
    if b"\r" in raw:
        errors.append(f"{rel}: contains CR (CRLF) line endings; use LF only")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        errors.append(f"{rel}: invalid UTF-8 ({exc})")
        return None

    if not text:
        return text
    if text.startswith("\n"):
        errors.append(f"{rel}: leading blank line at start of file")
    if not text.endswith("\n") or text.endswith("\n\n"):
        errors.append(f"{rel}: file must end with a single newline")
    for idx, line in enumerate(text.splitlines(), 1):
        if line != line.rstrip(" \t"):
            errors.append(f"{rel}:{idx}: trailing whitespace")
    return text


def check_forbidden_paths(root: Path, errors: list[str]) -> None:
    for rel in FORBIDDEN_DIRS:
        if (root / rel).exists():
            errors.append(f"forbidden legacy directory exists: {rel}")
    for p in sorted((root / "journal").glob("*/income.bean")):
        errors.append(
            f"forbidden annual income file exists: {p.relative_to(root)}"
        )


def check_accounts_file(path: Path, rel: str, errors: list[str]) -> None:
    text = check_text_boundaries(path, rel, errors)
    if text is None or not text:
        return
    for idx, line in enumerate(text.splitlines(), 1):
        m = OPEN_RE.match(line)
        if m:
            prefix, acct, rest = m.group(1), m.group(2), m.group(3)
            for token in FORBIDDEN_ACCOUNT_TOKENS:
                if token in acct:
                    errors.append(
                        f"{rel}:{idx}: forbidden account token '{token}' in {acct}"
                    )
            stripped = rest.strip()
            if stripped and not stripped.startswith(";"):
                cur_part = stripped.split(";", 1)[0].strip()
                if cur_part:
                    col = line.index(cur_part) + 1
                    open_prefix = f"{prefix} open {acct}"
                    expected_col = max(74, len(open_prefix) + 3)
                    if col != expected_col:
                        errors.append(
                            f"{rel}:{idx}: currency starts at col {col}, expected {expected_col}"
                        )
            continue
        mm = META_RE.match(line)
        if mm and len(mm.group(1)) != 4:
            errors.append(
                f"{rel}:{idx}: metadata '{mm.group(2)}' indent is {len(mm.group(1))}, expected 4"
            )


def compute_amount_end_col(blocks: list[str]) -> int:
    amount_end_col = 72
    for b in blocks:
        for line in b.splitlines():
            pm = POSTING_RE.match(line)
            if pm:
                acct, amt_expr = pm.group(2), pm.group(4).strip()
                if SIMPLE_AMOUNT_RE.match(amt_expr):
                    amt_text = amt_expr.split()[0]
                    needed = len("    " + acct) + 2 + len(amt_text)
                    if needed > amount_end_col:
                        amount_end_col = needed
    return amount_end_col


def check_tx_block(
    lines: list[str],
    line_no: int,
    rel: str,
    expected_ym: str | None,
    amount_end_col: int,
    errors: list[str],
    seen_tx_ids: dict[tuple[str, str], str],
    flagged_txs: list[str],
    link_counts: Counter[str],
    prev_date: str | None,
    last_timed_by_date: dict[str, str],
) -> str | None:
    head = lines[0]
    hm = TX_HEAD_RE.match(head)
    if not hm:
        errors.append(
            f"{rel}:{line_no}: expected transaction header, got: {head!r}"
        )
        return prev_date

    tx_date, flag = hm.group(1), hm.group(2)
    if expected_ym and not tx_date.startswith(expected_ym):
        errors.append(
            f"{rel}:{line_no}: date {tx_date} does not belong to {expected_ym}"
        )
    if prev_date and tx_date < prev_date:
        errors.append(
            f"{rel}:{line_no}: date {tx_date} precedes previous date {prev_date}"
        )
    prev_date = tx_date

    if HTML_ENTITY_RE.search(head):
        errors.append(f"{rel}:{line_no}: raw HTML entity in header: {head!r}")
    if flag == "!":
        flagged_txs.append(f"{rel}:{line_no}: {head}")

    unquoted = re.sub(r'"(?:[^"\\]|\\.)*"', "", head)
    for tag in re.findall(r"#([A-Za-z0-9_-]+)", unquoted):
        if tag in FORBIDDEN_TAGS:
            errors.append(f"{rel}:{line_no}: forbidden tag #{tag}")
    for link in re.findall(r"\^([A-Za-z0-9._-]+)", unquoted):
        link_counts[link] += 1

    meta_seen: dict[str, str] = {}
    seen_posting = False
    last_meta_order = -1

    for offset, line in enumerate(lines[1:], 1):
        cur_ln = line_no + offset
        pm = POSTING_RE.match(line)
        if pm:
            seen_posting = True
            indent, acct, sep, expr = pm.groups()
            if len(indent) != 4:
                errors.append(
                    f"{rel}:{cur_ln}: posting indent {len(indent)}, expected 4"
                )
            if len(sep) < 2:
                errors.append(
                    f"{rel}:{cur_ln}: posting needs >= 2 spaces before amount"
                )
            for token in FORBIDDEN_ACCOUNT_TOKENS:
                if token in acct:
                    errors.append(
                        f"{rel}:{cur_ln}: forbidden account token '{token}' in {acct}"
                    )
            sm = SIMPLE_AMOUNT_RE.match(expr.strip())
            if sm:
                amt_text, currency = sm.groups()
                actual_amt_end = (
                    len(indent) + len(acct) + len(sep) + len(amt_text)
                )
                actual_cur_col = line.rfind(currency) + 1
                if (
                    actual_amt_end != amount_end_col
                    or actual_cur_col != amount_end_col + 2
                ):
                    errors.append(
                        f"{rel}:{cur_ln}: amount ends at col {actual_amt_end} / currency at {actual_cur_col}, "
                        f"expected {amount_end_col} / {amount_end_col + 2}"
                    )
            continue

        mm = META_RE.match(line)
        if mm:
            indent, key, raw_val = mm.groups()
            if seen_posting:
                errors.append(
                    f"{rel}:{cur_ln}: metadata '{key}' must appear before postings"
                )
            if len(indent) != 4:
                errors.append(
                    f"{rel}:{cur_ln}: metadata '{key}' indent {len(indent)}, expected 4"
                )
            if key not in CANONICAL_META_INDEX:
                errors.append(
                    f"{rel}:{cur_ln}: non-canonical metadata key '{key}' "
                    f"(allowed: {', '.join(CANONICAL_META_ORDER)})"
                )
            else:
                if key in meta_seen:
                    errors.append(
                        f"{rel}:{cur_ln}: duplicate metadata key '{key}'"
                    )
                idx = CANONICAL_META_INDEX[key]
                if idx < last_meta_order:
                    errors.append(
                        f"{rel}:{cur_ln}: metadata '{key}' out of canonical order "
                        f"({', '.join(CANONICAL_META_ORDER)})"
                    )
                last_meta_order = idx

            val = raw_val.strip().strip('"')
            meta_seen[key] = val

            if key == "source" and val not in CANONICAL_SOURCES:
                errors.append(
                    f"{rel}:{cur_ln}: non-canonical source {val!r} "
                    f"(allowed: {', '.join(sorted(CANONICAL_SOURCES))})"
                )
            if key == "pay_time":
                if not PAY_TIME_RE.match(val):
                    errors.append(
                        f"{rel}:{cur_ln}: invalid pay_time format {val!r}"
                    )
                elif val[:10] != tx_date:
                    errors.append(
                        f"{rel}:{cur_ln}: pay_time date {val[:10]} differs from tx date {tx_date}"
                    )
                elif len(val) == 19:
                    prev_timed = last_timed_by_date.get(tx_date)
                    if prev_timed and val < prev_timed:
                        errors.append(
                            f"{rel}:{cur_ln}: timed pay_time {val!r} precedes earlier same-day entry {prev_timed!r}"
                        )
                    last_timed_by_date[tx_date] = val
            if key == "period" and not PERIOD_RE.match(val):
                errors.append(f"{rel}:{cur_ln}: invalid period format {val!r}")
            continue

        if line.lstrip().startswith(";"):
            continue

        errors.append(
            f"{rel}:{cur_ln}: unrecognized line inside transaction: {line!r}"
        )

    src = meta_seen.get("source")
    tid = meta_seen.get("tx_id")
    lid = meta_seen.get("linked_id")

    for req_key in ("source", "pay_time", "tx_id"):
        if not meta_seen.get(req_key):
            errors.append(
                f"{rel}:{line_no}: transaction is missing required metadata {req_key}"
            )
    if tid and not TX_ID_RE.fullmatch(tid):
        errors.append(
            f"{rel}:{line_no}: tx_id must be a 20-digit numeric string "
            f"(got {tid!r})"
        )
    if lid and not TX_ID_RE.fullmatch(lid):
        errors.append(
            f"{rel}:{line_no}: linked_id must be a 20-digit numeric string "
            f"(got {lid!r})"
        )
    if lid and tid and lid == tid:
        errors.append(
            f"{rel}:{line_no}: linked_id must differ from tx_id ({tid!r})"
        )

    if src and tid:
        dedup_key = (src, tid)
        if dedup_key in seen_tx_ids:
            errors.append(
                f"{rel}:{line_no}: duplicate (source={src!r}, tx_id={tid!r}) "
                f"already seen at {seen_tx_ids[dedup_key]}"
            )
        else:
            seen_tx_ids[dedup_key] = f"{rel}:{line_no}"

    return prev_date


def check_journal_file(
    path: Path,
    rel: str,
    errors: list[str],
    seen_tx_ids: dict[tuple[str, str], str],
    flagged_txs: list[str],
    link_counts: Counter[str],
) -> None:
    text = check_text_boundaries(path, rel, errors)
    if text is None or not text:
        return

    expected_ym = path.stem
    blocks = text.split("\n\n\n")
    amount_end_col = compute_amount_end_col(blocks)
    prev_date: str | None = None
    last_timed_by_date: dict[str, str] = {}

    line_no = 1
    for block in blocks:
        if not block.strip():
            errors.append(
                f"{rel}:{line_no}: unexpected blank block separator (must be 2 blank lines)"
            )
            line_no += len(block.splitlines()) + 2
            continue

        lines = block.splitlines()
        for offset, line in enumerate(lines):
            if not line.strip():
                errors.append(
                    f"{rel}:{line_no + offset}: blank line inside transaction block"
                )

        if lines[0].lstrip().startswith(";"):
            line_no += len(lines) + 2
            continue

        prev_date = check_tx_block(
            lines=lines,
            line_no=line_no,
            rel=rel,
            expected_ym=expected_ym,
            amount_end_col=amount_end_col,
            errors=errors,
            seen_tx_ids=seen_tx_ids,
            flagged_txs=flagged_txs,
            link_counts=link_counts,
            prev_date=prev_date,
            last_timed_by_date=last_timed_by_date,
        )
        line_no += len(lines) + 2


def check_opening_file(
    path: Path,
    rel: str,
    errors: list[str],
    seen_tx_ids: dict[tuple[str, str], str],
    flagged_txs: list[str],
    link_counts: Counter[str],
) -> None:
    text = check_text_boundaries(path, rel, errors)
    if text is None or not text:
        return

    # If an opening file contains transaction directives, validate metadata & dedup too.
    blocks = text.split("\n\n\n")
    amount_end_col = compute_amount_end_col(blocks)
    line_no = 1
    prev_date: str | None = None
    last_timed_by_date: dict[str, str] = {}
    for block in blocks:
        lines = block.splitlines()
        non_comment = [
            ln for ln in lines if ln.strip() and not ln.lstrip().startswith(";")
        ]
        if non_comment and TX_HEAD_RE.match(non_comment[0]):
            # Skip leading comments to transaction header
            offset = next(
                i for i, ln in enumerate(lines) if TX_HEAD_RE.match(ln)
            )
            prev_date = check_tx_block(
                lines=lines[offset:],
                line_no=line_no + offset,
                rel=rel,
                expected_ym=None,
                amount_end_col=amount_end_col,
                errors=errors,
                seen_tx_ids=seen_tx_ids,
                flagged_txs=flagged_txs,
                link_counts=link_counts,
                prev_date=prev_date,
                last_timed_by_date=last_timed_by_date,
            )
        line_no += len(lines) + 2


def check_prices_file(path: Path, rel: str, errors: list[str]) -> None:
    text = check_text_boundaries(path, rel, errors)
    if text is None or not text:
        return
    prev_date: str | None = None
    seen: dict[tuple[str, str, str], int] = {}
    for idx, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith(";"):
            continue
        m = PRICE_LINE_RE.match(stripped)
        if not m:
            errors.append(
                f"{rel}:{idx}: invalid price directive (expected 'YYYY-MM-DD price CUR RATE QUOTE'): {line!r}"
            )
            continue
        pdate, cur, _rate, quote = m.groups()
        if prev_date and pdate < prev_date:
            errors.append(
                f"{rel}:{idx}: price date {pdate} precedes previous date {prev_date}"
            )
        prev_date = pdate
        key = (pdate, cur, quote)
        if key in seen:
            errors.append(
                f"{rel}:{idx}: duplicate price directive for {pdate} {cur}->{quote} (first at line {seen[key]})"
            )
        else:
            seen[key] = idx


def _fmt_cny(val: Decimal) -> str:
    q = val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{q:,.2f} CNY"


def _compute_cny_valuation(
    entries: list,
    options: dict,
    balances: dict[str, dict[str, Decimal]],
) -> tuple[dict[str, tuple[str, Decimal] | None], dict[str, Decimal], list[tuple[str, str, Decimal | None]]]:
    from beancount.core import prices

    price_map = prices.build_price_map(entries)
    currencies: set[str] = set()
    for cur in options.get("operating_currency", []):
        if cur != "CNY":
            currencies.add(cur)
    for acct, cmap in balances.items():
        if acct.startswith(("Assets:", "Liabilities:")):
            for cur, amt in cmap.items():
                if cur != "CNY" and amt != 0:
                    currencies.add(cur)

    fx_rates: dict[str, tuple[str, Decimal] | None] = {}
    for cur in sorted(currencies):
        pdate, prate = prices.get_price(price_map, (cur, "CNY"))
        fx_rates[cur] = (str(pdate), prate) if prate is not None else None

    buckets: dict[str, Decimal] = {
        "liquid": Decimal("0"),
        "deposit": Decimal("0"),
        "stored_value": Decimal("0"),
        "receivable": Decimal("0"),
        "other_assets": Decimal("0"),
        "credit_cards": Decimal("0"),
        "family_debt": Decimal("0"),
    }
    account_rows: list[tuple[str, str, Decimal | None]] = []

    for acct in sorted(balances):
        if not acct.startswith(("Assets:", "Liabilities:")):
            continue
        non_zero = {c: v for c, v in sorted(balances[acct].items()) if v != 0}
        raw_str = ", ".join(
            f"{amt:.2f} {cur}" for cur, amt in sorted(balances[acct].items())
        )
        cny_val: Decimal | None = Decimal("0")
        for cur, amt in non_zero.items():
            if cur == "CNY":
                cny_val += amt
            elif fx_rates.get(cur) is not None:
                cny_val += amt * fx_rates[cur][1]
            else:
                cny_val = None
                break
        account_rows.append((acct, raw_str, cny_val))
        if cny_val is None or cny_val == 0:
            continue
        if acct.startswith(("Assets:Bank:", "Assets:Cash:", "Assets:Investments:")):
            buckets["liquid"] += cny_val
        elif acct.startswith("Assets:Deposit:"):
            buckets["deposit"] += cny_val
        elif acct.startswith("Assets:StoredValue:"):
            buckets["stored_value"] += cny_val
        elif acct.startswith(("Assets:Clearing:", "Assets:Receivable:")):
            buckets["receivable"] += cny_val
        elif acct.startswith("Assets:"):
            buckets["other_assets"] += cny_val
        elif acct == FAMILY_DEBT_ACCOUNT:
            buckets["family_debt"] += cny_val
        elif acct.startswith("Liabilities:"):
            buckets["credit_cards"] += cny_val

    buckets["total_assets"] = (
        buckets["liquid"]
        + buckets["deposit"]
        + buckets["stored_value"]
        + buckets["receivable"]
        + buckets["other_assets"]
    )
    buckets["operating_net"] = buckets["total_assets"] + buckets["credit_cards"]
    buckets["full_net"] = buckets["operating_net"] + buckets["family_debt"]
    return fx_rates, buckets, account_rows


def _write_summary_markdown(
    path: Path,
    fx_rates: dict[str, tuple[str, Decimal] | None],
    buckets: dict[str, Decimal],
    account_rows: list[tuple[str, str, Decimal | None]],
) -> None:
    fx_parts = []
    for cur, info in sorted(fx_rates.items()):
        if info:
            fx_parts.append(f"`1 {cur} = {info[1]:.4f} CNY` ({info[0]})")
        else:
            fx_parts.append(f"`{cur}`: N/A")
    lines = [
        "## Bills 真实资产概览（按最新汇率折算 CNY）",
        "",
        f"**采用汇率**：{' · '.join(fx_parts) if fx_parts else 'CNY 基准'}",
        "",
        "| 指标 | 人民币折算 (CNY) |",
        "| --- | ---: |",
        f"| 流动现金与货基 (Bank / Cash / Money Funds) | {_fmt_cny(buckets['liquid'])} |",
        f"| 定期存款 (Deposit) | {_fmt_cny(buckets['deposit'])} |",
        f"| 外币储值 (StoredValue) | {_fmt_cny(buckets['stored_value'])} |",
        f"| 应收与清算 (Receivable / Clearing) | {_fmt_cny(buckets['receivable'])} |",
        f"| **总资产 (Total Assets)** | **{_fmt_cny(buckets['total_assets'])}** |",
        f"| 信用卡即期负债 (Credit Cards) | {_fmt_cny(buckets['credit_cards'])} |",
        f"| **个人经营净资产（不含家庭长期负债）** | **{_fmt_cny(buckets['operating_net'])}** |",
        f"| 家庭长期负债 (Family Debt) | {_fmt_cny(buckets['family_debt'])} |",
        f"| **全口径净资产 (Full Net Worth)** | **{_fmt_cny(buckets['full_net'])}** |",
        "",
        "### 非零账户明细",
        "",
        "| 账户 | 原币种余额 | 折合 CNY |",
        "| --- | ---: | ---: |",
    ]
    for acct, raw_str, cny_val in account_rows:
        if cny_val is not None and cny_val == 0 and all(
            part.strip().startswith("0.00 ") for part in raw_str.split(",")
        ):
            continue
        cny_text = _fmt_cny(cny_val) if cny_val is not None else "N/A"
        lines.append(f"| `{acct}` | `{raw_str}` | {cny_text} |")
    lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")


def check_beancount(
    root: Path,
    written_files: list[str],
    errors: list[str],
    print_balances: bool,
    summary_md: Path | None = None,
) -> None:
    try:
        from beancount import loader
        from beancount.core import data
    except ImportError as exc:
        errors.append(
            f"beancount is not available in this Python environment ({exc}); "
            "run with your Beancount venv or `uv run --offline --with beancount python3 .script/check.py`"
        )
        return

    main_text = (root / "main.bean").read_text(encoding="utf-8")
    if "beancount.plugins.auto_accounts" in main_text:
        errors.append(
            "main.bean must not enable beancount.plugins.auto_accounts"
        )

    entries, load_errors, options = loader.load_file(str(root / "main.bean"))
    for err in load_errors:
        errors.append(f"beancount: {err}")

    loaded_files = {Path(p).resolve() for p in options.get("include", [])}
    required_files: list[Path] = []
    for folder in ("accounts", "opening", "prices", "journal", "reconciliation"):
        folder_path = root / folder
        if folder_path.exists():
            required_files.extend(
                p
                for p in sorted(folder_path.rglob("*.bean"))
                if p.name != "index.bean"
            )
    for wf in written_files:
        p = Path(wf)
        required_files.append(p if p.is_absolute() else (root / p))

    for p in required_files:
        if p.resolve() not in loaded_files:
            errors.append(f"file not included from main.bean: {p}")

    balances: dict[str, dict[str, Decimal]] = defaultdict(
        lambda: defaultdict(Decimal)
    )
    running_asset_bal: dict[tuple[str, str], Decimal] = defaultdict(Decimal)

    for entry in entries:
        if isinstance(entry, data.Open):
            fn = entry.meta.get("filename", "").replace("\\", "/")
            if "/accounts/" not in fn:
                errors.append(
                    f"Open directive outside accounts/: {entry.account} ({fn})"
                )
            if entry.account.startswith("Expenses:"):
                fl = entry.meta.get("flux_label", "")
                if not isinstance(fl, str) or " · " not in fl:
                    errors.append(
                        f"Expense account missing valid '领域 · 类别' flux_label: {entry.account}"
                    )
        elif isinstance(entry, data.Transaction):
            tx_date = str(entry.date)
            for posting in entry.postings:
                if posting.units is not None:
                    cur = posting.units.currency
                    amt = posting.units.number
                    balances[posting.account][cur] += amt
                    if posting.account.startswith(NON_NEGATIVE_ASSET_PREFIXES):
                        running_asset_bal[(posting.account, cur)] += amt
                        cur_bal = running_asset_bal[(posting.account, cur)]
                        if (
                            cur_bal < 0
                            and (posting.account, cur, tx_date)
                            not in ALLOWED_NEGATIVE_ASSET_EVENTS
                        ):
                            errors.append(
                                f"negative liquid asset balance on {tx_date}: {posting.account} = {cur_bal:.2f} {cur} "
                                f"({entry.meta.get('filename')}:{entry.meta.get('lineno')})"
                            )

    if print_balances or summary_md is not None:
        fx_rates, buckets, account_rows = _compute_cny_valuation(
            entries, options, balances
        )
        if print_balances:
            print("=== Current Account Balances (Assets & Liabilities) ===")
            for acct, raw_str, _cny_val in account_rows:
                print(f"  {acct:34s} {raw_str}")
            fx_label = " · ".join(
                f"{cur} = {info[1]:.4f} CNY ({info[0]})"
                if info
                else f"{cur} = N/A"
                for cur, info in sorted(fx_rates.items())
            )
            print("=== Real Net Worth Summary (CNY, Mark-to-Market) ===")
            if fx_label:
                print(f"  {'FX Rates':22s} {fx_label}")
            print(f"  {'Liquid Cash & Funds':22s} {_fmt_cny(buckets['liquid']):>18s}")
            print(f"  {'Fixed Deposit':22s} {_fmt_cny(buckets['deposit']):>18s}")
            print(f"  {'Stored Value (FX)':22s} {_fmt_cny(buckets['stored_value']):>18s}")
            print(f"  {'Receivable/Clearing':22s} {_fmt_cny(buckets['receivable']):>18s}")
            print(f"  {'Total Assets':22s} {_fmt_cny(buckets['total_assets']):>18s}")
            print(f"  {'Credit Cards':22s} {_fmt_cny(buckets['credit_cards']):>18s}")
            print(f"  {'Operating Net Worth':22s} {_fmt_cny(buckets['operating_net']):>18s}")
            print(f"  {'Family Debt':22s} {_fmt_cny(buckets['family_debt']):>18s}")
            print(f"  {'Full Net Worth':22s} {_fmt_cny(buckets['full_net']):>18s}")
        if summary_md is not None:
            _write_summary_markdown(summary_md, fx_rates, buckets, account_rows)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Validate Bills Beancount ledger."
    )
    parser.add_argument(
        "--root",
        default=None,
        help="Ledger root directory (defaults to repo root)",
    )
    parser.add_argument(
        "--written",
        nargs="*",
        default=[],
        help="Files written in current batch",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail if any '!' flagged transaction exists",
    )
    parser.add_argument(
        "--balances", action="store_true", help="Print Asset/Liability balances and CNY valuation"
    )
    parser.add_argument(
        "--summary-md",
        default=None,
        help="Append a Markdown CNY net-worth summary table to the given path (e.g. $GITHUB_STEP_SUMMARY)",
    )
    parser.add_argument(
        "--skip-beancount",
        action="store_true",
        help="Skip Beancount loader check",
    )
    args = parser.parse_args()

    root = (
        Path(args.root).expanduser().resolve()
        if args.root
        else Path(os.environ.get("BILLS_ROOT", Path.home() / "Nexus" / "Bills")).expanduser().resolve()
    )
    if not (root / "main.bean").is_file():
        print(f"ERROR: main.bean not found under {root}", file=sys.stderr)
        return 2

    errors: list[str] = []
    flagged_txs: list[str] = []
    seen_tx_ids: dict[tuple[str, str], str] = {}
    link_counts: Counter[str] = Counter()

    check_forbidden_paths(root, errors)

    for p in sorted((root / "accounts").glob("*.bean")):
        if p.name != "index.bean":
            check_accounts_file(p, str(p.relative_to(root)), errors)

    for p in sorted((root / "opening").glob("*.bean")):
        if p.name != "index.bean":
            check_opening_file(
                p,
                str(p.relative_to(root)),
                errors,
                seen_tx_ids,
                flagged_txs,
                link_counts,
            )

    if (root / "prices").exists():
        for p in sorted((root / "prices").glob("*.bean")):
            if p.name != "index.bean":
                check_prices_file(p, str(p.relative_to(root)), errors)

    if (root / "reconciliation").exists():
        for p in sorted((root / "reconciliation").glob("*.bean")):
            if p.name != "index.bean":
                check_text_boundaries(p, str(p.relative_to(root)), errors)

    for p in sorted((root / "journal").rglob("*.bean")):
        if p.name != "index.bean":
            check_journal_file(
                p,
                str(p.relative_to(root)),
                errors,
                seen_tx_ids,
                flagged_txs,
                link_counts,
            )

    for link, cnt in sorted(link_counts.items()):
        if cnt < 2:
            errors.append(
                f"orphaned link ^{link} referenced only {cnt} time(s); must connect >= 2 entries or be removed"
            )

    if not args.skip_beancount:
        summary_md = Path(args.summary_md) if args.summary_md else None
        check_beancount(root, args.written, errors, args.balances, summary_md)

    if flagged_txs:
        print(
            f"WARN: {len(flagged_txs)} transaction(s) flagged '!' for review:"
        )
        for item in flagged_txs:
            print(f"  - {item}")
        if args.strict:
            errors.append(
                f"--strict enabled and {len(flagged_txs)} flagged transaction(s) exist"
            )

    if errors:
        print(f"FAILED ({len(errors)} error(s)):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print(
        "OK: ledger format, canonical metadata, deduplication keys, chronological order, balances, and Beancount checks passed."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
