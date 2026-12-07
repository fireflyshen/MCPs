#!/usr/bin/env python3
"""Deterministic monthly KPI, expense breakdown, subscription, and balance sheet reporter.

Reads main.bean via beancount.loader so automated and manual reviews share a single
mathematically verified numeric source of truth without LLM arithmetic drift.
"""

from __future__ import annotations

import argparse
import calendar
import datetime as dt
import json
import os
import re
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from beancount import loader
from beancount.core import data, prices

LIQUID_ASSET_PREFIXES = ("Assets:Bank:", "Assets:Cash:", "Assets:Investments:")
FAMILY_DEBT_ACCOUNT = "Liabilities:Family:Debt"
OPEN_COMMENT_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}\s+open\s+(\S+)[^;]*;\s*(.+?)\s*$"
)


def load_account_labels(root: Path) -> dict[str, str]:
    labels: dict[str, str] = {}
    for bean in sorted((root / "accounts").glob("*.bean")):
        for line in bean.read_text(encoding="utf-8").splitlines():
            m = OPEN_COMMENT_RE.match(line)
            if m:
                labels[m.group(1)] = m.group(2)
    return labels


def account_category(acct: str) -> str:
    if acct.startswith(("Assets:Bank:", "Assets:Cash:")):
        return "流动现金"
    if acct.startswith("Assets:Investments:"):
        return "货币基金"
    if acct.startswith("Assets:Deposit:"):
        return "定期储备"
    if acct.startswith("Assets:StoredValue:"):
        return "外币储值"
    if acct.startswith(("Assets:Clearing:", "Assets:Receivable:")):
        return "清算应收"
    if acct == FAMILY_DEBT_ACCOUNT:
        return "长期家庭负债"
    if acct.startswith("Liabilities:"):
        return "即期信用负债"
    return "其他"


def q2(val: Decimal) -> str:
    return f"{val.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"


def fmt_num(val: Decimal | str, signed: bool = False, prefix: str = "") -> str:
    d = Decimal(val) if not isinstance(val, Decimal) else val
    d = d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if d < 0:
        return f"-{prefix}{abs(d):,.2f}"
    if signed and d > 0:
        return f"+{prefix}{d:,.2f}"
    return f"{prefix}{d:,.2f}"


def month_end_date(ym: str) -> dt.date:
    year, month = map(int, ym.split("-"))
    last_day = calendar.monthrange(year, month)[1]
    return dt.date(year, month, last_day)


def prev_month(ym: str, offset: int = 1) -> str:
    year, month = map(int, ym.split("-"))
    idx = year * 12 + (month - 1) - offset
    return f"{idx // 12:04d}-{idx % 12 + 1:02d}"


def resolve_fx_rates(
    entries: list[data.Directive],
    as_of: dt.date,
    currencies: set[str],
) -> dict[str, dict[str, str]]:
    price_map = prices.build_price_map(entries)
    price_entries = [
        e
        for e in entries
        if isinstance(e, data.Price) and e.amount.currency == "CNY"
    ]
    rates: dict[str, dict[str, str]] = {
        "CNY": {"rate": "1.000000", "date": str(as_of), "mode": "base"}
    }

    for cur in sorted(currencies):
        if cur == "CNY":
            continue
        pdate, prate = prices.get_price(price_map, (cur, "CNY"), date=as_of)
        if prate is not None:
            rates[cur] = {
                "rate": f"{prate:.6f}",
                "date": str(pdate),
                "mode": "latest_settled_on_or_before",
            }
            continue
        # Nearest later settled rate if month precedes first implicit price (e.g. 2025-11)
        later = sorted(
            (e for e in price_entries if e.currency == cur),
            key=lambda e: e.date,
        )
        if later:
            rates[cur] = {
                "rate": f"{later[0].amount.number:.6f}",
                "date": str(later[0].date),
                "mode": "nearest_later_settled",
            }
        else:
            raise ValueError(
                f"No CNY conversion price found for currency {cur}"
            )
    return rates


def to_cny(
    amt_map: dict[str, Decimal], rates: dict[str, dict[str, str]]
) -> Decimal:
    total = Decimal("0")
    for cur, amt in amt_map.items():
        total += amt * Decimal(rates[cur]["rate"])
    return total


def compute_summary(root: Path, target_ym: str) -> dict:
    entries, errors, _ = loader.load_file(str(root / "main.bean"))
    if errors:
        raise RuntimeError(
            f"main.bean failed load with {len(errors)} error(s): {errors[0]}"
        )

    cutoff = month_end_date(target_ym)
    prev_ym = prev_month(target_ym, 1)
    prev_cutoff = month_end_date(prev_ym)
    trail_yms = [prev_month(target_ym, i) for i in range(3)]

    flux_labels: dict[str, str] = {}
    account_labels = load_account_labels(root)
    used_currencies: set[str] = {"CNY"}

    monthly_income: dict[str, dict[str, dict[str, Decimal]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(Decimal))
    )
    monthly_expense: dict[str, dict[str, dict[str, Decimal]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(Decimal))
    )
    eom_balances: dict[str, dict[str, Decimal]] = defaultdict(
        lambda: defaultdict(Decimal)
    )
    prev_eom_balances: dict[str, dict[str, Decimal]] = defaultdict(
        lambda: defaultdict(Decimal)
    )
    subscriptions: dict[str, list[dict]] = defaultdict(list)
    flagged_items: list[dict] = []
    balance_dates: set[dt.date] = set()
    target_tx_entries: list[data.Transaction] = []
    tx_count_in_month = 0

    for entry in entries:
        if isinstance(entry, data.Open):
            if entry.account.startswith("Expenses:"):
                flux_labels[entry.account] = entry.meta.get(
                    "flux_label", entry.account
                )
            for cur in entry.currencies or []:
                used_currencies.add(cur)
        elif isinstance(entry, data.Balance):
            balance_dates.add(entry.date)
        elif isinstance(entry, data.Transaction):
            ym = entry.date.strftime("%Y-%m")
            in_target = ym == target_ym
            if in_target:
                target_tx_entries.append(entry)
                if "/journal/" in entry.meta.get("filename", "").replace(
                    "\\", "/"
                ):
                    tx_count_in_month += 1
            if in_target and entry.flag == "!":
                flagged_items.append(
                    {
                        "date": str(entry.date),
                        "payee": entry.payee or "",
                        "narration": entry.narration or "",
                        "note": entry.meta.get("note", ""),
                    }
                )

            sub_id = entry.meta.get("subscription_id")
            if sub_id and ym in (target_ym, prev_ym):
                exp_posts = [
                    {
                        "account": p.account,
                        "amount": q2(p.units.number),
                        "currency": p.units.currency,
                    }
                    for p in entry.postings
                    if not p.account.startswith(("Assets:", "Liabilities:"))
                ]
                subscriptions[ym].append(
                    {
                        "date": str(entry.date),
                        "subscription_id": sub_id,
                        "period": entry.meta.get("period", ym),
                        "payee": entry.payee or "",
                        "narration": entry.narration or "",
                        "postings": exp_posts
                        or [
                            {
                                "account": p.account,
                                "amount": q2(p.units.number),
                                "currency": p.units.currency,
                            }
                            for p in entry.postings
                            if p.units.number > 0
                        ],
                    }
                )

            for p in entry.postings:
                cur = p.units.currency
                amt = p.units.number
                used_currencies.add(cur)
                if entry.date <= cutoff and p.account.startswith(
                    ("Assets:", "Liabilities:")
                ):
                    eom_balances[p.account][cur] += amt
                if entry.date <= prev_cutoff and p.account.startswith(
                    ("Assets:", "Liabilities:")
                ):
                    prev_eom_balances[p.account][cur] += amt
                if p.account.startswith("Income:"):
                    monthly_income[ym][p.account][cur] -= amt
                elif p.account.startswith("Expenses:"):
                    monthly_expense[ym][p.account][cur] += amt

    fx_rates = resolve_fx_rates(entries, cutoff, used_currencies)
    prev_fx_rates = resolve_fx_rates(
        entries, month_end_date(prev_ym), used_currencies
    )
    trail_fx_rates = {
        ym: fx_rates
        if ym == target_ym
        else resolve_fx_rates(entries, month_end_date(ym), used_currencies)
        for ym in trail_yms
    }

    # Income & Expense totals
    def aggregate_flow(
        flow_by_acct: dict[str, dict[str, Decimal]],
        rates_map: dict[str, dict[str, str]],
    ) -> tuple[Decimal, dict[str, str], list[dict]]:
        raw_cur: dict[str, Decimal] = defaultdict(Decimal)
        rows = []
        total_cny = Decimal("0")
        for acct, cmap in sorted(flow_by_acct.items()):
            acct_cny = to_cny(cmap, rates_map)
            total_cny += acct_cny
            for c, v in cmap.items():
                raw_cur[c] += v
            rows.append(
                {
                    "account": acct,
                    "label": flux_labels.get(acct, acct),
                    "raw": {
                        c: q2(v) for c, v in sorted(cmap.items()) if v != 0
                    },
                    "cny": acct_cny,
                }
            )
        rows.sort(key=lambda r: r["cny"], reverse=True)
        return (
            total_cny,
            {c: q2(v) for c, v in sorted(raw_cur.items()) if v != 0},
            rows,
        )

    cur_inc_cny, cur_inc_raw, cur_inc_rows = aggregate_flow(
        monthly_income[target_ym], fx_rates
    )
    cur_exp_cny, cur_exp_raw, cur_exp_rows = aggregate_flow(
        monthly_expense[target_ym], fx_rates
    )
    prev_inc_cny, _, _ = aggregate_flow(monthly_income[prev_ym], prev_fx_rates)
    prev_exp_cny, _, prev_exp_rows = aggregate_flow(
        monthly_expense[prev_ym], prev_fx_rates
    )
    prev_exp_map = {r["account"]: r["cny"] for r in prev_exp_rows}

    expense_breakdown = []
    for r in cur_exp_rows:
        if r["cny"] == 0 and not r["raw"]:
            continue
        prev_v = prev_exp_map.get(r["account"], Decimal("0"))
        share = (
            (r["cny"] / cur_exp_cny * 100) if cur_exp_cny > 0 else Decimal("0")
        )
        expense_breakdown.append(
            {
                "account": r["account"],
                "flux_label": r["label"],
                "raw": r["raw"],
                "cny": q2(r["cny"]),
                "share_pct": f"{share:.1f}",
                "prev_month_cny": q2(prev_v),
                "mom_delta_cny": q2(r["cny"] - prev_v),
            }
        )

    income_breakdown = [
        {
            "account": r["account"],
            "label": account_labels.get(r["account"], r["account"]),
            "raw": r["raw"],
            "cny": q2(r["cny"]),
        }
        for r in cur_inc_rows
        if r["cny"] != 0 or r["raw"]
    ]

    net_flow_cny = cur_inc_cny - cur_exp_cny
    savings_rate = (
        (net_flow_cny / cur_inc_cny * 100) if cur_inc_cny > 0 else Decimal("0")
    )
    prev_net_flow_cny = prev_inc_cny - prev_exp_cny
    prev_savings_rate = (
        (prev_net_flow_cny / prev_inc_cny * 100)
        if prev_inc_cny > 0
        else Decimal("0")
    )

    # Trailing 3-month average expense (only among months that had expense entries)
    trail_vals = []
    for ym in trail_yms:
        t_exp, _, _ = aggregate_flow(monthly_expense[ym], trail_fx_rates[ym])
        if t_exp > 0:
            trail_vals.append(t_exp)
    avg_3m_exp = (
        (sum(trail_vals) / Decimal(len(trail_vals)))
        if trail_vals
        else cur_exp_cny
    )

    # Balance Sheet buckets
    liquid_cny = Decimal("0")
    deposit_cny = Decimal("0")
    stored_value_cny = Decimal("0")
    clearing_cny = Decimal("0")
    credit_float_cny = Decimal("0")
    family_debt_cny = Decimal("0")
    account_balances = []

    for acct in sorted(eom_balances):
        cmap = {c: v for c, v in eom_balances[acct].items() if v != 0}
        cny_val = to_cny(cmap, fx_rates)
        if acct.startswith(LIQUID_ASSET_PREFIXES):
            liquid_cny += cny_val
        elif acct.startswith("Assets:Deposit:"):
            deposit_cny += cny_val
        elif acct.startswith("Assets:StoredValue:"):
            stored_value_cny += cny_val
        elif acct.startswith(("Assets:Clearing:", "Assets:Receivable:")):
            clearing_cny += cny_val
        elif acct == FAMILY_DEBT_ACCOUNT:
            family_debt_cny += cny_val
        elif acct.startswith("Liabilities:"):
            credit_float_cny += cny_val

        if cmap:
            account_balances.append(
                {
                    "account": acct,
                    "label": account_labels.get(acct, acct),
                    "category": account_category(acct),
                    "raw": {c: q2(v) for c, v in sorted(cmap.items())},
                    "cny": q2(cny_val),
                }
            )

    operating_net_worth = (
        liquid_cny
        + deposit_cny
        + stored_value_cny
        + clearing_cny
        + credit_float_cny
    )
    total_net_worth = operating_net_worth + family_debt_cny

    prev_operating_net_worth = Decimal("0")
    prev_total_net_worth = Decimal("0")
    for acct, cmap in prev_eom_balances.items():
        clean_cmap = {c: v for c, v in cmap.items() if v != 0}
        if not clean_cmap:
            continue
        prev_val = to_cny(clean_cmap, prev_fx_rates)
        prev_total_net_worth += prev_val
        if acct != FAMILY_DEBT_ACCOUNT:
            prev_operating_net_worth += prev_val

    runway_3m = (liquid_cny / avg_3m_exp) if avg_3m_exp > 0 else Decimal("0")
    runway_cur = (liquid_cny / cur_exp_cny) if cur_exp_cny > 0 else Decimal("0")

    # Up to 6-month trend ending at target_ym
    trend_yms = sorted(
        (
            {
                ym
                for ym in (set(monthly_income) | set(monthly_expense))
                if ym <= target_ym
            }
            | {target_ym}
        )
    )[-6:]
    monthly_trend = []
    for ym in trend_yms:
        if ym == target_ym:
            t_rates = fx_rates
        elif ym == prev_ym:
            t_rates = prev_fx_rates
        elif ym in trail_fx_rates:
            t_rates = trail_fx_rates[ym]
        else:
            t_rates = resolve_fx_rates(
                entries, month_end_date(ym), used_currencies
            )
        t_inc, _, _ = aggregate_flow(monthly_income[ym], t_rates)
        t_exp, _, _ = aggregate_flow(monthly_expense[ym], t_rates)
        t_net = t_inc - t_exp
        t_sr = (t_net / t_inc * 100) if t_inc > 0 else Decimal("0")
        monthly_trend.append(
            {
                "month": ym,
                "income_cny": q2(t_inc),
                "expense_cny": q2(t_exp),
                "net_cashflow_cny": q2(t_net),
                "savings_rate_pct": f"{t_sr:.1f}",
                "is_target": ym == target_ym,
            }
        )

    # Top single-transaction expenses inside target_ym
    top_expenses = []
    for entry in target_tx_entries:
        exp_posts = [
            p
            for p in entry.postings
            if p.account.startswith("Expenses:") and p.units.number > 0
        ]
        if not exp_posts:
            continue
        raw_exp: dict[str, Decimal] = defaultdict(Decimal)
        exp_cny = Decimal("0")
        labels_seen: list[str] = []
        accts_seen: list[str] = []
        for p in exp_posts:
            cur = p.units.currency
            num = p.units.number
            raw_exp[cur] += num
            exp_cny += num * Decimal(fx_rates[cur]["rate"])
            lbl = flux_labels.get(p.account, p.account)
            if lbl not in labels_seen:
                labels_seen.append(lbl)
            if p.account not in accts_seen:
                accts_seen.append(p.account)
        pay_accts = []
        for p in entry.postings:
            if (
                p.account.startswith(("Assets:", "Liabilities:"))
                and p.units.number < 0
            ):
                short = p.account.split(":")[-1]
                full_lbl = account_labels.get(p.account, p.account)
                if not any(pa["short"] == short for pa in pay_accts):
                    pay_accts.append(
                        {
                            "account": p.account,
                            "short": short,
                            "label": full_lbl,
                        }
                    )
        top_expenses.append(
            {
                "date": str(entry.date),
                "pay_time": entry.meta.get("pay_time", ""),
                "payee": entry.payee or "",
                "narration": entry.narration or "",
                "flux_label": " / ".join(labels_seen),
                "accounts": accts_seen,
                "payment_accounts": pay_accts,
                "raw": {c: q2(v) for c, v in sorted(raw_exp.items())},
                "cny": q2(exp_cny),
                "_sort_cny": exp_cny,
            }
        )
    top_expenses.sort(key=lambda r: (r["_sort_cny"], r["date"]), reverse=True)
    top_expenses = [
        {k: v for k, v in r.items() if k != "_sort_cny"}
        for r in top_expenses[:8]
    ]

    latest_balance_date = str(max(balance_dates)) if balance_dates else None
    next_month_start = cutoff + dt.timedelta(days=1)
    covering_dates = sorted(d for d in balance_dates if d >= next_month_start)
    closing_balance_date = str(covering_dates[0]) if covering_dates else None
    month_end_covered = bool(covering_dates)

    def sub_sum_map(items: list[dict]) -> dict[tuple[str, str], Decimal]:
        totals: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
        for item in items:
            for p in item["postings"]:
                totals[(item["subscription_id"], p["currency"])] += Decimal(
                    p["amount"]
                )
        return totals

    cur_subs = sub_sum_map(subscriptions[target_ym])
    prev_subs = sub_sum_map(subscriptions[prev_ym])
    sub_comparison = []
    for sub_id, cur in sorted(set(cur_subs) | set(prev_subs)):
        c_amt = cur_subs.get((sub_id, cur), Decimal("0"))
        p_amt = prev_subs.get((sub_id, cur), Decimal("0"))
        delta = c_amt - p_amt
        if c_amt == 0 and p_amt > 0:
            status = "当月未发生"
        elif p_amt == 0 and c_amt > 0:
            status = "本月新增"
        elif delta == 0:
            status = "金额持平"
        else:
            status = "金额波动"
        sub_comparison.append(
            {
                "subscription_id": sub_id,
                "currency": cur,
                "current_amount": q2(c_amt),
                "prev_amount": q2(p_amt),
                "delta": q2(delta),
                "status": status,
            }
        )

    return {
        "month": target_ym,
        "as_of_date": str(cutoff),
        "reconciliation": {
            "ledger_errors": 0,
            "latest_balance_date": latest_balance_date,
            "closing_balance_date": closing_balance_date,
            "month_end_covered": month_end_covered,
            "flagged_count": len(flagged_items),
        },
        "fx_rates_cny": fx_rates,
        "cashflow": {
            "tx_count_in_month": tx_count_in_month,
            "prev_month": prev_ym,
            "income_cny": q2(cur_inc_cny),
            "income_raw": cur_inc_raw,
            "expense_cny": q2(cur_exp_cny),
            "expense_raw": cur_exp_raw,
            "net_cashflow_cny": q2(net_flow_cny),
            "savings_rate_pct": f"{savings_rate:.1f}",
            "prev_month_income_cny": q2(prev_inc_cny),
            "prev_month_expense_cny": q2(prev_exp_cny),
            "prev_month_net_cashflow_cny": q2(prev_net_flow_cny),
            "prev_month_savings_rate_pct": f"{prev_savings_rate:.1f}",
            "income_mom_cny": q2(cur_inc_cny - prev_inc_cny),
            "expense_mom_cny": q2(cur_exp_cny - prev_exp_cny),
            "net_cashflow_mom_cny": q2(net_flow_cny - prev_net_flow_cny),
            "trailing_3m_avg_expense_cny": q2(avg_3m_exp),
        },
        "balance_sheet": {
            "liquid_buffer_cny": q2(liquid_cny),
            "time_deposit_cny": q2(deposit_cny),
            "stored_value_cny": q2(stored_value_cny),
            "clearing_receivable_cny": q2(clearing_cny),
            "credit_float_cny": q2(credit_float_cny),
            "family_debt_cny": q2(family_debt_cny),
            "operating_net_worth_cny": q2(operating_net_worth),
            "prev_operating_net_worth_cny": q2(prev_operating_net_worth),
            "operating_net_worth_mom_cny": q2(
                operating_net_worth - prev_operating_net_worth
            ),
            "total_net_worth_cny": q2(total_net_worth),
            "prev_total_net_worth_cny": q2(prev_total_net_worth),
            "total_net_worth_mom_cny": q2(
                total_net_worth - prev_total_net_worth
            ),
            "runway_months_vs_3m_avg": f"{runway_3m:.1f}",
            "runway_months_vs_current": f"{runway_cur:.1f}",
            "non_zero_accounts": account_balances,
        },
        "monthly_trend": monthly_trend,
        "expense_breakdown": expense_breakdown,
        "top_expenses": top_expenses,
        "income_breakdown": income_breakdown,
        "subscriptions": {
            "current_month": subscriptions[target_ym],
            "prev_month": subscriptions[prev_ym],
            "comparison": sub_comparison,
        },
        "flagged_transactions": flagged_items,
    }


def render_markdown(summary: dict) -> str:
    cf = summary["cashflow"]
    bs = summary["balance_sheet"]
    lines = [
        f"# Bills 月度确定性财务简报 ({summary['month']})",
        f"- 统计基准日: `{summary['as_of_date']}`",
        "- 汇率口径: "
        + ", ".join(
            f"`{c}/CNY = {info['rate']}` ({info['date']}, {info['mode']})"
            for c, info in sorted(summary["fx_rates_cny"].items())
            if c != "CNY"
        ),
        "",
        "## 1. 核心现金流与流动性",
        f"- 实收总额: **¥{cf['income_cny']}** (`{cf['income_raw']}`)",
        f"- 实付总额: **¥{cf['expense_cny']}** (`{cf['expense_raw']}`)",
        f"- 净现金流: **¥{cf['net_cashflow_cny']}** | 储蓄率: **{cf['savings_rate_pct']}%**",
        f"- 近 3 月均支出: ¥{cf['trailing_3m_avg_expense_cny']}",
        f"- 即时可用流动性: **¥{bs['liquid_buffer_cny']}**（覆盖近 3 月均支出 **{bs['runway_months_vs_3m_avg']} 个月** / 当月 **{bs['runway_months_vs_current']} 个月**）",
        f"- 信用卡即期负债: **¥{bs['credit_float_cny']}** | 家庭长期负债: **¥{bs['family_debt_cny']}**",
        f"- 个人经营净资产（不含家庭长期负债）: **¥{bs['operating_net_worth_cny']}**",
        f"- 全口径净资产（含家庭长期负债）: **¥{bs['total_net_worth_cny']}**",
        "",
        "## 2. 支出结构（按 flux_label，折合 CNY）",
        "| `flux_label` | 科目 | 原币种 | 折合 CNY | 占比 | 环比变化 |",
        "| --- | --- | --- | ---: | ---: | ---: |",
    ]
    for r in summary["expense_breakdown"]:
        raw_str = ", ".join(f"{v} {k}" for k, v in r["raw"].items())
        lines.append(
            f"| {r['flux_label']} | `{r['account']}` | {raw_str} | ¥{r['cny']} | {r['share_pct']}% | {r['mom_delta_cny']} |"
        )

    lines += ["", "## 3. 期末非零资产负债账户"]
    for a in bs["non_zero_accounts"]:
        raw_str = ", ".join(f"{v} {k}" for k, v in a["raw"].items())
        lines.append(f"- `{a['account']}`: {raw_str}（折合 ¥{a['cny']}）")

    subs = summary["subscriptions"]["current_month"]
    if subs:
        lines += ["", "## 4. 周期订阅记录"]
        for s in subs:
            amt_s = ", ".join(
                f"{p['amount']} {p['currency']}" for p in s["postings"]
            )
            lines.append(
                f"- `{s['subscription_id']}` ({s['date']}): {s['payee']} / {s['narration']} -> {amt_s}"
            )

    if summary["flagged_transactions"]:
        lines += ["", "## 5. 待人工核实标记 (`!`)"]
        for fitem in summary["flagged_transactions"]:
            lines.append(
                f"- {fitem['date']} `{fitem['payee']}` | {fitem['narration']} ({fitem['note']})"
            )

    return "\n".join(lines) + "\n"


def detect_latest_month(root: Path) -> str:
    journal_files = sorted(
        p.stem
        for p in (root / "journal").rglob("*.bean")
        if p.name != "index.bean"
    )
    if not journal_files:
        raise RuntimeError("No journal month files found")
    return journal_files[-1]

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Compute deterministic monthly ledger metrics."
    )
    parser.add_argument(
        "--root",
        default=None,
        help="Ledger root directory (defaults to repo root)",
    )
    parser.add_argument(
        "--month",
        default=None,
        help="Target month YYYY-MM (defaults to latest journal month)",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Stdout output format",
    )
    args = parser.parse_args()

    root = (
        Path(args.root).expanduser().resolve()
        if args.root
        else Path(os.environ.get("BILLS_ROOT", Path.home() / "Nexus" / "Bills")).expanduser().resolve()
    )
    target_ym = args.month or detect_latest_month(root)
    summary = compute_summary(root, target_ym)

    if args.format == "json":
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
