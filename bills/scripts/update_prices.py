#!/usr/bin/env python3
"""Fetch and idempotently merge FX price directives via official `beanprice`.

Reads `commodity` `price:` metadata declared in `main.bean` (for example
`CNY:ecbrates/USD-CNY,yahoo/USDCNY=X`), fetches rates with `beanprice.price`
preserving 4-decimal FX precision (instead of truncating to CNY's 2-decimal
transaction precision), merges them into `prices/fx.bean` without duplicate
`(date, base, quote)` entries, and writes the file only when content changes.
"""

from __future__ import annotations

import argparse
from concurrent import futures
from decimal import ROUND_HALF_UP, Decimal
import functools
import logging
import os
import re
import sys
from pathlib import Path

PRICE_HEADER = (
    "; Market FX rates (USD / GBP -> CNY) maintained automatically via `bean-price`.\n"
    "; Updated by Bills MCP (`bills_update_fx` / `scripts/update_prices.py`).\n"
    "; Do not hand-edit; actual credit card repayment FX rates remain recorded via `@@` in `journal/`.\n"
)

PRICE_LINE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})\s+price\s+([A-Z][A-Z0-9._-]*)\s+(\d+(?:\.\d+)?)\s+([A-Z][A-Z0-9._-]*)$"
)
FX_QUANT = Decimal("0.0001")


def parse_price_lines(text: str) -> dict[tuple[str, str, str], str]:
    entries: dict[tuple[str, str, str], str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(";"):
            continue
        m = PRICE_LINE_RE.match(line)
        if m:
            pdate, cur, rate, quote = m.groups()
            entries[(pdate, cur, quote)] = rate
    return entries


def format_rate(number: Decimal) -> str:
    return f"{number.quantize(FX_QUANT, rounding=ROUND_HALF_UP):.4f}"


def format_prices(entries: dict[tuple[str, str, str], str]) -> str:
    if not entries:
        return PRICE_HEADER
    lines = [PRICE_HEADER.rstrip("\n"), ""]
    for pdate, cur, quote in sorted(entries):
        rate = entries[(pdate, cur, quote)]
        lines.append(f"{pdate} price {cur:<6s} {rate:>12s} {quote}")
    return "\n".join(lines) + "\n"


def fetch_with_beanprice(
    main_bean: Path,
    date_str: str | None,
    backfill: bool,
    update_rate: str,
    verbose: bool,
) -> tuple[int, dict[tuple[str, str, str], str]]:
    try:
        from beanprice import price as bp
    except ImportError as exc:
        raise RuntimeError(
            f"beanprice is not available ({exc}); run via "
            "`uv run --with beancount --with beanprice python3 .script/update_prices.py`"
        ) from exc

    bp_argv = ["bean-price", "--no-cache", "--inactive", "--clobber"]
    if date_str:
        bp_argv.extend(["-d", date_str])
    elif backfill:
        bp_argv.extend(["--update", "--update-rate", update_rate])
    if verbose:
        bp_argv.append("-v")
    bp_argv.append(str(main_bean))

    old_argv = sys.argv
    try:
        sys.argv = bp_argv
        bp_args, jobs, _entries, _dcontext = bp.process_args()
    finally:
        sys.argv = old_argv

    if not verbose:
        logging.getLogger().setLevel(logging.WARNING)

    if not jobs:
        return 0, {}

    with futures.ThreadPoolExecutor(max_workers=bp_args.workers) as executor:
        raw_results = list(
            executor.map(
                functools.partial(bp.fetch_price, swap_inverted=bp_args.swap_inverted),
                jobs,
            )
        )

    fetched: dict[tuple[str, str, str], str] = {}
    for entry in raw_results:
        if entry is None:
            continue
        key = (str(entry.date), entry.currency, entry.amount.currency)
        fetched[key] = format_rate(entry.amount.number)
    return len(jobs), fetched


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Update prices/fx.bean using Beancount's official beanprice."
    )
    parser.add_argument(
        "--root",
        default=None,
        help="Ledger root directory (defaults to repo root)",
    )
    parser.add_argument(
        "--date",
        default=None,
        help="Fetch FX rates for a specific date (YYYY-MM-DD)",
    )
    parser.add_argument(
        "--backfill",
        action="store_true",
        help="Use `bean-price --update` to backfill missing rates up to today",
    )
    parser.add_argument(
        "--update-rate",
        choices=("daily", "weekday", "weekly"),
        default="weekday",
        help="Backfill cadence when --backfill is set (default: weekday)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print merged prices without modifying prices/fx.bean",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show verbose beanprice logs",
    )
    args = parser.parse_args()

    root = (
        Path(args.root).expanduser().resolve()
        if args.root
        else Path(os.environ.get("BILLS_ROOT", Path.home() / "Nexus" / "Bills")).expanduser().resolve()
    )
    main_bean = root / "main.bean"
    fx_bean = root / "prices" / "fx.bean"

    if not main_bean.is_file():
        print(f"ERROR: main.bean not found under {root}", file=sys.stderr)
        return 2

    existing_text = fx_bean.read_text(encoding="utf-8") if fx_bean.is_file() else ""
    existing = parse_price_lines(existing_text)

    try:
        job_count, fetched = fetch_with_beanprice(
            main_bean=main_bean,
            date_str=args.date,
            backfill=args.backfill,
            update_rate=args.update_rate,
            verbose=args.verbose,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if job_count == 0:
        print("UNCHANGED: no missing FX price jobs to fetch.")
        return 0

    if not fetched:
        print(
            f"ERROR: beanprice failed to fetch all {job_count} job(s).",
            file=sys.stderr,
        )
        return 1

    merged = dict(existing)
    added = 0
    updated = 0
    for key, rate in sorted(fetched.items()):
        if key not in merged:
            added += 1
        elif merged[key] != rate:
            updated += 1
        merged[key] = rate

    new_text = format_prices(merged)
    if args.dry_run:
        sys.stdout.write(new_text)
        return 0

    if new_text == existing_text:
        latest_date = max(k[0] for k in fetched)
        print(f"UNCHANGED: prices/fx.bean already up to date (latest: {latest_date}).")
        return 0

    fx_bean.parent.mkdir(parents=True, exist_ok=True)
    fx_bean.write_text(new_text, encoding="utf-8", newline="\n")
    latest_date = max(k[0] for k in fetched)
    print(
        f"UPDATED: prices/fx.bean (+{added} added, ~{updated} updated, "
        f"{len(merged)} total, latest: {latest_date})."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
