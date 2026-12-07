#!/usr/bin/env python3
"""Generate monthly / annual ROI audit reports from the Bills ledger.

The report keeps the same 7-section structure as roi/roi-audit-2026-annual.md:

1. 审计结论
2. 支出结构
3. 重点发现与建议
4. 优先行动
5. 30 天跟踪
6. 不建议事项
7. 审计限制与假设
8. 附录

All numbers come from `scripts/monthly_summary.py`; this script only groups,
classifies, and renders. It does not modify the ledger.
"""

from __future__ import annotations

import argparse
import calendar
import datetime as dt
import os
import sys
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

ROOT = Path(os.environ.get("BILLS_ROOT", Path.home() / "Nexus" / "Bills")).expanduser().resolve()
sys.path.insert(0, str(Path(__file__).resolve().parent))

import monthly_summary as ms  # noqa: E402

REPORT_DIR = ROOT / "roi"

CATEGORY_ORDER = [
    "家庭责任",
    "技术/订阅",
    "餐饮",
    "交通",
    "通信",
    "家居/日用",
    "社交/礼金",
    "个人护理/配饰",
    "健康",
    "电子配件",
    "教育",
    "服务/金融",
    "娱乐",
    "其他",
]

CATEGORY_PREFIXES = [
    ("Expenses:Family:", "家庭责任"),
    ("Expenses:Technology:", "技术/订阅"),
    ("Expenses:Food:", "餐饮"),
    ("Expenses:Transport:", "交通"),
    ("Expenses:Communication:", "通信"),
    ("Expenses:Household:", "家居/日用"),
    ("Expenses:Social:", "社交/礼金"),
    ("Expenses:Personal:", "个人护理/配饰"),
    ("Expenses:Health:", "健康"),
    ("Expenses:Electronics:", "电子配件"),
    ("Expenses:Education:", "教育"),
    ("Expenses:Services:", "服务/金融"),
    ("Expenses:Financial:", "服务/金融"),
    ("Expenses:Entertainment:", "娱乐"),
]

NATURE_ORDER = ["annual_fixed", "one_time", "recurring"]
NATURE_LABELS = {
    "annual_fixed": "年度固定/大额",
    "one_time": "一次性",
    "recurring": "经常性",
}
NATURE_NOTES = {
    "annual_fixed": "保险、物业、年付订阅等",
    "one_time": "交通工具、礼金、电子配件、教育等",
    "recurring": "日常可持续支出",
}

ONE_TIME_ACCOUNTS = {
    "Expenses:Transport:Vehicle",
    "Expenses:Social:Wedding",
    "Expenses:Electronics:Accessories",
    "Expenses:Education:Professional",
    "Expenses:Technology:GiftCards",
}

SHORT_LABELS = {
    "Expenses:Family:MomInsurance": "保险",
    "Expenses:Family:Property": "物业",
    "Expenses:Family:Electricity": "电费",
    "Expenses:Family:Gas": "燃气",
    "Expenses:Family:Support": "家庭支持",
    "Expenses:Technology:GoogleOne": "Google One",
    "Expenses:Technology:Codex": "Codex",
    "Expenses:Technology:Cloud": "云",
    "Expenses:Technology:Proxy": "代理",
    "Expenses:Technology:Domains": "域名",
    "Expenses:Technology:Software": "软件",
    "Expenses:Technology:ICloud": "iCloud",
    "Expenses:Technology:DeveloperTools": "开发工具",
    "Expenses:Technology:GiftCards": "礼品卡",
    "Expenses:Food:Snacks": "零食",
    "Expenses:Food:Groceries": "食材",
    "Expenses:Food:Meals": "正餐",
    "Expenses:Transport:Vehicle": "交通工具",
    "Expenses:Transport:Taxi": "打车",
    "Expenses:Transport:Bike": "单车",
    "Expenses:Transport:Transit": "公交",
    "Expenses:Communication:Domestic": "国内通信",
    "Expenses:Communication:International": "国际通信",
    "Expenses:Household:Supplies": "日用品",
    "Expenses:Household:Water": "水费",
    "Expenses:Household:Fragrance": "香氛",
    "Expenses:Social:Wedding": "礼金",
    "Expenses:Personal:Accessories": "配饰",
    "Expenses:Personal:Haircut": "理发",
    "Expenses:Personal:Toiletries": "洗护",
    "Expenses:Personal:Stationery": "文具",
    "Expenses:Personal:SleepAids": "助眠",
    "Expenses:Health:Medication": "药品",
    "Expenses:Health:Supplements": "营养补充",
    "Expenses:Electronics:Accessories": "电子配件",
    "Expenses:Education:Professional": "教育",
    "Expenses:Services:PowerBank": "充电宝",
    "Expenses:Services:Administrative": "行政",
    "Expenses:Services:Logistics": "物流",
    "Expenses:Financial:Fees": "手续费",
    "Expenses:Entertainment:Music": "音乐",
}


def dec(value: object) -> Decimal:
    if value is None:
        return Decimal("0")
    return Decimal(str(value))


def q2(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def money(value: Decimal) -> str:
    return f"{q2(value):,.2f}"


def pct(part: Decimal, total: Decimal) -> str:
    if total == 0:
        return "n/a"
    return f"{part / total * 100:.1f}%"


def md_cell(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def fx_rate(data: dict, currency: str) -> str:
    item = data.get("fx", {}).get(currency)
    if isinstance(item, dict):
        return str(item.get("rate", "n/a"))
    return str(item) if item is not None else "n/a"


def month_end(ym: str) -> dt.date:
    year, month = map(int, ym.split("-"))
    return dt.date(year, month, calendar.monthrange(year, month)[1])


def next_month(ym: str) -> str:
    year, month = map(int, ym.split("-"))
    idx = year * 12 + (month - 1) + 1
    return f"{idx // 12:04d}-{idx % 12 + 1:02d}"


def category_of(account: str) -> str:
    for prefix, category in CATEGORY_PREFIXES:
        if account.startswith(prefix):
            return category
    return "其他"


def short_label(account: str) -> str:
    if account in SHORT_LABELS:
        return SHORT_LABELS[account]
    return account.rsplit(":", 1)[-1]


def nature_of(account: str, amount: Decimal) -> str:
    if account in {"Expenses:Family:MomInsurance", "Expenses:Family:Property"}:
        return "annual_fixed"
    if account == "Expenses:Technology:GoogleOne" and amount >= Decimal("1000"):
        return "annual_fixed"
    if account in ONE_TIME_ACCOUNTS:
        return "one_time"
    return "recurring"


def collect_month(ym: str) -> tuple[dict, list[dict]]:
    summary = ms.compute_summary(ROOT, ym)
    items: list[dict] = []
    for row in summary.get("expense_breakdown", []):
        amount = dec(row.get("cny"))
        if amount == 0:
            continue
        account = row["account"]
        items.append(
            {
                "account": account,
                "label": short_label(account),
                "flux_label": row.get("flux_label", ""),
                "category": category_of(account),
                "nature": nature_of(account, amount),
                "cny": amount,
            }
        )
    return summary, items


def aggregate(periods: list[tuple[str, dict, list[dict]]]) -> dict:
    income = sum((dec(s["cashflow"]["income_cny"]) for _, s, _ in periods), Decimal("0"))
    expense = sum(
        (dec(s["cashflow"]["expense_cny"]) for _, s, _ in periods), Decimal("0")
    )
    by_category: dict[str, Decimal] = defaultdict(Decimal)
    by_nature: dict[str, Decimal] = defaultdict(Decimal)
    cat_accounts: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    cat_natures: dict[str, set[str]] = defaultdict(set)
    account_totals: dict[str, Decimal] = defaultdict(Decimal)

    for _, _, items in periods:
        for item in items:
            amount = item["cny"]
            by_category[item["category"]] += amount
            by_nature[item["nature"]] += amount
            cat_accounts[item["category"]][item["account"]] += amount
            cat_natures[item["category"]].add(item["nature"])
            account_totals[item["account"]] += amount

    top_items: list[dict] = []
    for ym, summary, _ in periods:
        for item in summary.get("top_expenses", []):
            top_items.append(
                {
                    "month": ym,
                    "date": item.get("date", ""),
                    "payee": item.get("payee") or "",
                    "narration": item.get("narration") or "",
                    "cny": dec(item.get("cny")),
                    "accounts": item.get("accounts", []),
                    "raw": item.get("raw", {}),
                }
            )
    top_items.sort(key=lambda item: item["cny"], reverse=True)

    subscriptions: list[dict] = []
    comparisons: list[dict] = []
    for ym, summary, _ in periods:
        sub = summary.get("subscriptions", {})
        for item in sub.get("current_month", []):
            subscriptions.append({"month": ym, **item})
        for item in sub.get("comparison", []):
            comparisons.append({"month": ym, **item})

    flagged = sum(
        int(s.get("reconciliation", {}).get("flagged_count", 0))
        for _, s, _ in periods
    )
    latest = periods[-1][1]
    return {
        "months": [ym for ym, _, _ in periods],
        "income": income,
        "expense": expense,
        "net": income - expense,
        "by_category": by_category,
        "by_nature": by_nature,
        "cat_accounts": cat_accounts,
        "cat_natures": cat_natures,
        "account_totals": account_totals,
        "top_items": top_items,
        "subscriptions": subscriptions,
        "comparisons": comparisons,
        "flagged": flagged,
        "fx": latest.get("fx_rates_cny", {}),
        "reconciliation": latest.get("reconciliation", {}),
    }


def category_rows(data: dict) -> list[dict]:
    rows = []
    for category in CATEGORY_ORDER:
        amount = data["by_category"].get(category, Decimal("0"))
        if amount == 0:
            continue
        accounts = sorted(
            data["cat_accounts"][category].items(),
            key=lambda item: item[1],
            reverse=True,
        )[:2]
        composition = "、".join(
            f"{short_label(account)} {money(value)}" for account, value in accounts
        )
        natures = [
            NATURE_LABELS[n]
            for n in NATURE_ORDER
            if n in data["cat_natures"][category]
        ]
        rows.append(
            {
                "category": category,
                "amount": amount,
                "composition": composition,
                "nature": " + ".join(natures),
            }
        )
    rows.sort(key=lambda row: row["amount"], reverse=True)
    return rows


def nature_rows(data: dict) -> list[dict]:
    rows = []
    for nature in NATURE_ORDER:
        amount = data["by_nature"].get(nature, Decimal("0"))
        if amount == 0:
            continue
        rows.append({"nature": nature, "amount": amount})
    return rows


def top_items_table(items: list[dict], total: Decimal, limit: int = 5) -> list[dict]:
    rows = []
    for item in items[:limit]:
        account = next(
            (a for a in item.get("accounts", []) if a.startswith("Expenses:")),
            "",
        )
        nature = nature_of(account, item["cny"]) if account else "recurring"
        label = item.get("payee") or item.get("narration") or "—"
        if item.get("narration") and item.get("payee"):
            label = f"{item['payee']} · {item['narration']}"
        rows.append(
            {
                "date": item.get("date", ""),
                "label": md_cell(label),
                "amount": item["cny"],
                "share": pct(item["cny"], total),
                "nature": NATURE_LABELS[nature],
            }
        )
    return rows


def subscription_rows(data: dict, annual: bool) -> list[dict]:
    if annual:
        totals: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
        counts: dict[tuple[str, str], int] = defaultdict(int)
        for item in data["subscriptions"]:
            for posting in item.get("postings", []):
                key = (item.get("subscription_id", "—"), posting.get("currency", ""))
                totals[key] += dec(posting.get("amount"))
                counts[key] += 1
        return [
            {
                "subscription_id": key[0],
                "currency": key[1],
                "amount": value,
                "count": counts[key],
            }
            for key, value in sorted(totals.items(), key=lambda kv: kv[1], reverse=True)
        ]
    return [
        {
            "subscription_id": item.get("subscription_id", "—"),
            "currency": item.get("currency", ""),
            "current": dec(item.get("current_amount")),
            "previous": dec(item.get("prev_amount")),
            "delta": dec(item.get("delta")),
            "status": item.get("status", ""),
        }
        for item in data["comparisons"]
    ]


def build_actions(
    data: dict,
    rows: list[dict],
    annual: bool,
    deadline: str,
) -> list[dict]:
    actions: list[dict] = []
    income = data["income"]
    expense = data["expense"]

    if income > 0 and expense > income:
        actions.append(
            {
                "priority": "P0",
                "action": "当月净流出，检查一次性/大额支出",
                "impact": f"净流出 {money(expense - income)} 元",
                "basis": f"支出/收入 = {pct(expense, income)}",
                "difficulty": "低",
                "deadline": deadline,
                "verify": "月度账单/账户余额",
            }
        )

    annual_fixed = data["by_nature"].get("annual_fixed", Decimal("0"))
    if annual_fixed > 0:
        actions.append(
            {
                "priority": "P0"
                if expense and annual_fixed / expense >= Decimal("0.20")
                else "P1",
                "action": "年度固定/大额支出复核并按年预提",
                "impact": f"本期 {money(annual_fixed)} 元",
                "basis": f"占支出 {pct(annual_fixed, expense)}、占收入 {pct(annual_fixed, income)}",
                "difficulty": "中",
                "deadline": deadline,
                "verify": "保单/合同/年度预算表",
            }
        )

    if rows:
        largest = rows[0]
        actions.append(
            {
                "priority": "P0"
                if expense and largest["amount"] / expense >= Decimal("0.20")
                else "P1",
                "action": f"复核最大类别：{largest['category']}",
                "impact": f"本期 {money(largest['amount'])} 元",
                "basis": f"占支出 {pct(largest['amount'], expense)}、占收入 {pct(largest['amount'], income)}",
                "difficulty": "中",
                "deadline": deadline,
                "verify": "分类账单/合同/家庭决策记录",
            }
        )

    discretionary = {"餐饮", "个人护理/配饰", "娱乐", "家居/日用", "社交/礼金"}
    for row in rows:
        if (
            row["category"] in discretionary
            and expense
            and row["amount"] / expense >= Decimal("0.05")
        ):
            actions.append(
                {
                    "priority": "P1",
                    "action": f"为{row['category']}设置月度上限",
                    "impact": f"当前 {money(row['amount'])} 元；目标上限按当前 90% 情景估算",
                    "basis": f"占支出 {pct(row['amount'], expense)}、占收入 {pct(row['amount'], income)}",
                    "difficulty": "低",
                    "deadline": deadline,
                    "verify": "月度账单",
                }
            )
            break

    tech = data["by_category"].get("技术/订阅", Decimal("0"))
    if tech > 0:
        actions.append(
            {
                "priority": "P1"
                if income and tech / income >= Decimal("0.10")
                else "P2",
                "action": "复核订阅与工具续费",
                "impact": f"本期 {money(tech)} 元",
                "basis": f"占支出 {pct(tech, expense)}、占收入 {pct(tech, income)}",
                "difficulty": "低",
                "deadline": deadline,
                "verify": "订阅页/使用时长（未取证）",
            }
        )

    if not actions:
        actions.append(
            {
                "priority": "P2",
                "action": "保持月度复盘",
                "impact": "—",
                "basis": "本期无异常大类",
                "difficulty": "低",
                "deadline": deadline,
                "verify": "本报告",
            }
        )
    return actions[:5]


def render_report(
    title: str,
    data: dict,
    annual: bool,
    data_period: str,
    coverage_note: str = "",
) -> str:
    today = dt.date.today().isoformat()
    income = data["income"]
    expense = data["expense"]
    net = data["net"]
    rows = category_rows(data)
    natures = nature_rows(data)
    top_items = top_items_table(data["top_items"], expense)
    if annual:
        deadline = f"{int(data['months'][-1][:4]) + 1}-03-31"
    else:
        deadline = f"{next_month(data['months'][-1])}-15"
    actions = build_actions(data, rows, annual, deadline)

    period_label = "本期" if annual else "本月"
    if annual:
        period_label = "本期"
    if expense == 0:
        conclusion = f"{period_label}无支出记录。"
    else:
        top_text = []
        income_share = lambda amount: pct(amount, income) if income else "n/a"
        for row in rows[:3]:
            top_text.append(
                f"{row['category']}占 **{pct(row['amount'], expense)}**"
                f"（占收入 {income_share(row['amount'])}）"
            )
        top5 = sum((row["amount"] for row in rows[:5]), Decimal("0"))
        largest = top_items[0] if top_items else None
        conclusion = (
            f"{period_label}总支出 **{money(expense)} 元**，同期收入 **{money(income)} 元**，"
            f"支出为收入的 **{pct(expense, income)}**，净现金流 **{money(net)} 元**。\n\n"
            f"按性质：年度固定/大额支出占 **{pct(data['by_nature'].get('annual_fixed', Decimal('0')), expense)}**"
            f"（占收入 {income_share(data['by_nature'].get('annual_fixed', Decimal('0')))}），"
            f"一次性支出占 **{pct(data['by_nature'].get('one_time', Decimal('0')), expense)}**"
            f"（占收入 {income_share(data['by_nature'].get('one_time', Decimal('0')))}），"
            f"经常性支出占 **{pct(data['by_nature'].get('recurring', Decimal('0')), expense)}**"
            f"（占收入 {income_share(data['by_nature'].get('recurring', Decimal('0')))}）。\n\n"
            f"按类别：{'、'.join(top_text)}。前五类合计占支出 **{pct(top5, expense)}**。"
        )
        if largest:
            conclusion += (
                f"\n\n最大单项为 **{largest['label']}** {money(largest['amount'])} 元，"
                f"占支出 **{largest['share']}**、占收入 **{income_share(largest['amount'])}**。"
            )
        if data["flagged"]:
            conclusion += f"\n\n本期存在 **{data['flagged']}** 笔 `!` 未核实分录，关账前必须清零。"
        else:
            conclusion += "\n\n本期无 `!` 未核实分录。"

    lines: list[str] = [
        f"# {title}支出 ROI 审计报告",
        "",
        f"> 审计日期：{today} · 数据期间：{data_period}",
        ">",
        "> 审计范围：全部 `Expenses:*`；按金额覆盖 80% 的头部项目，小额项目合并",
        ">",
        "> 审计依据：[AGENTS.md](../AGENTS.md) §4 · 报告性质：只读审计，不修改账本",
    ]
    if coverage_note:
        lines += [">", f"> 说明：{coverage_note}"]
    lines += ["", "## 1. 审计结论", "", conclusion, "", "## 2. 支出结构", ""]

    lines += [
        f"### 2.1 按类别（{period_label}实际支出）",
        "",
        "| 类别 | 金额（元） | 占支出 | 占收入 | 主要构成 | 性质 |",
        "|---|---:|---:|---:|---|---|",
    ]
    for row in rows:
        lines.append(
            f"| {row['category']} | {money(row['amount'])} | {pct(row['amount'], expense)} | "
            f"{pct(row['amount'], income)} | {row['composition']} | {row['nature']} |"
        )
    lines += [
        f"| **合计** | **{money(expense)}** | **100%** | **{pct(expense, income)}** | — | — |",
        "",
        f"说明：占收入 = 金额 ÷ 同期收入 {money(income)} 元。若收入为 0，占收入显示 `n/a`；"
        "分项金额按类别四舍五入至 0.01，分项合计与总计可能存在 0.01 元尾差，以总计为准。",
        "",
        "### 2.2 按性质（本期现金口径）",
        "",
        "| 性质 | 金额（元） | 占支出 | 占收入 | 说明 |",
        "|---|---:|---:|---:|---|",
    ]
    for row in natures:
        note = NATURE_NOTES[row["nature"]]
        if row["nature"] == "recurring" and len(data["months"]) > 0:
            note = f"月均约 {money(row['amount'] / len(data['months']))} 元"
        lines.append(
            f"| {NATURE_LABELS[row['nature']]} | {money(row['amount'])} | "
            f"{pct(row['amount'], expense)} | {pct(row['amount'], income)} | {note} |"
        )
    lines += [
        f"| **合计** | **{money(expense)}** | **100%** | **{pct(expense, income)}** | — |",
        "",
        "## 3. 重点发现与建议",
        "",
    ]

    if rows:
        largest = rows[0]
        lines += [
            f"### 3.1 最大类别：{largest['category']}",
            "",
            f"- {largest['category']} {money(largest['amount'])} 元，占支出 **{pct(largest['amount'], expense)}**、"
            f"占收入 **{pct(largest['amount'], income)}**。",
            f"- 主要构成：{largest['composition']}。",
        ]
        if largest["category"] == "家庭责任":
            lines.append("- 建议：属于家庭决策，优先核对保险/物业/水电的年度安排，不建议单方面压缩。")
        elif largest["category"] == "技术/订阅":
            lines.append("- 建议：核对续费与工具使用；未取证使用时长前不建议取消生产工具。")
        elif largest["category"] == "餐饮":
            lines.append("- 建议：优先设置零食/外卖上限，区分必要正餐与可选消费。")
        else:
            lines.append("- 建议：结合月度上限观察，优先处理可避免的可变支出。")
        lines.append("")

    if top_items:
        lines += [
            "### 3.2 重点单项",
            "",
            "| 日期 | 对方/摘要 | 金额（元） | 占支出 | 性质 |",
            "|---|---|---:|---:|---|",
        ]
        for item in top_items:
            lines.append(
                f"| {item['date']} | {item['label']} | {money(item['amount'])} | "
                f"{item['share']} | {item['nature']} |"
            )
        lines.append("")

    subs = subscription_rows(data, annual)
    lines += ["### 3.3 订阅与通信", ""]
    if subs:
        if annual:
            lines += [
                "| 订阅 | 币种 | 年度发生额 | 笔数 |",
                "|---|---|---:|---:|",
            ]
            for row in subs:
                lines.append(
                    f"| {row['subscription_id']} | {row['currency']} | "
                    f"{money(row['amount'])} | {row['count']} |"
                )
        else:
            lines += [
                "| 订阅 | 币种 | 本期 | 上期 | 变化 | 状态 |",
                "|---|---|---:|---:|---:|---|",
            ]
            for row in subs:
                lines.append(
                    f"| {row['subscription_id']} | {row['currency']} | "
                    f"{money(row['current'])} | {money(row['previous'])} | "
                    f"{money(row['delta'])} | {row['status']} |"
                )
        lines.append("")
    else:
        lines += ["本期无订阅记录。", ""]
    tech = data["by_category"].get("技术/订阅", Decimal("0"))
    comm = data["by_category"].get("通信", Decimal("0"))
    lines += [
        f"- 技术/订阅 {money(tech)} 元，占支出 **{pct(tech, expense)}**、占收入 **{pct(tech, income)}**。",
        f"- 通信 {money(comm)} 元，占支出 **{pct(comm, expense)}**、占收入 **{pct(comm, income)}**。",
        "- 订阅金额按原币列示，未单独折算；年度固定/一次性按科目归类。",
        "",
    ]

    annual_fixed = data["by_nature"].get("annual_fixed", Decimal("0"))
    one_time = data["by_nature"].get("one_time", Decimal("0"))
    lines += ["### 3.4 年度固定与一次性支出", ""]
    if annual_fixed:
        top_annual = sorted(
            (
                (account, amount)
                for account, amount in data["account_totals"].items()
                if nature_of(account, amount) == "annual_fixed"
            ),
            key=lambda item: item[1],
            reverse=True,
        )[:3]
        lines.append(
            f"- 年度固定/大额 {money(annual_fixed)} 元，占支出 **{pct(annual_fixed, expense)}**、"
            f"占收入 **{pct(annual_fixed, income)}**。"
        )
        lines.append(
            "- 主要构成："
            + "、".join(f"{short_label(a)} {money(v)}" for a, v in top_annual)
            + "。"
        )
        lines.append("- 建议按月预提，避免集中月份动用储蓄或信用卡。")
    if one_time:
        lines.append(
            f"- 一次性 {money(one_time)} 元，占支出 **{pct(one_time, expense)}**、"
            f"占收入 **{pct(one_time, income)}**；不纳入月度基线。"
        )
    if not annual_fixed and not one_time:
        lines.append("本期无年度固定/一次性支出。")
    lines.append("")

    if income > 0:
        if net < 0:
            cash_text = (
                f"本期净流出 **{money(-net)} 元**，储蓄率 **{pct(net, income)}**；"
                "优先检查一次性/大额支出，不建议用单月数据判断长期趋势。"
            )
        else:
            cash_text = (
                f"本期净流入 **{money(net)} 元**，储蓄率 **{pct(net, income)}**；保持观察。"
            )
    else:
        cash_text = "本期无收入记录，现金流比例不适用。"
    lines += ["### 3.5 现金流", "", cash_text, ""]

    lines += [
        "## 4. 优先行动",
        "",
        "优先级规则：占支出 ≥20% 或占收入 ≥10% 为 P0；占支出 5%–20% 为 P1；占支出 <5% 为 P2；风险或生产工具可上调一级。一次性支出按性质单独处理，占比高不等于需要削减。",
        "",
        "| 优先级 | 行动 | 金额/影响 | 占比依据 | 难度 | 截止 | 验证 |",
        "|---|---|---|---|---|---|---|",
    ]
    for action in actions:
        lines.append(
            f"| {action['priority']} | {action['action']} | {action['impact']} | "
            f"{action['basis']} | {action['difficulty']} | {action['deadline']} | {action['verify']} |"
        )
    lines += ["", "## 5. 30 天跟踪", ""]

    if annual:
        track_dates = [f"{int(data['months'][-1][:4]) + 1}-03-31", f"{int(data['months'][-1][:4]) + 1}-06-30", f"{int(data['months'][-1][:4]) + 1}-12-31"]
        track_items = ["Q1 支出结构复核", "H1 预算与订阅复核", "年度预提与下一年预算"]
    else:
        nxt = next_month(data["months"][-1])
        track_dates = [f"{nxt}-07", f"{nxt}-14", f"{nxt}-{calendar.monthrange(int(nxt[:4]), int(nxt[5:]))[1]:02d}"]
        track_items = ["重点类别月度账单核对", "订阅续费/工具使用确认", "本月 ROI 复盘；更新预算"]
    lines += ["| 日期 | 事项 | 验证方式 |", "|---|---|---|"]
    for date, item in zip(track_dates, track_items):
        lines.append(f"| {date} | {item} | 账单/订阅页/账户余额 |")
    lines += ["", "## 6. 不建议事项", ""]

    not_recommended = []
    if expense and annual_fixed / expense >= Decimal("0.30"):
        not_recommended.append("不建议用单月支出判断年度固定/大额项目；应按年预提。")
    if expense and one_time / expense >= Decimal("0.15"):
        not_recommended.append("不建议把一次性支出当作月度基线。")
    if income and tech / income < Decimal("0.10"):
        not_recommended.append("不建议继续压缩订阅与通信；剩余空间有限。")
    if rows and rows[0]["category"] == "家庭责任":
        not_recommended.append("不建议在未取得保单/物业明细前调整家庭责任支出。")
    if income > 0 and expense <= income:
        not_recommended.append("不建议为追求更高储蓄率取消必要保障或生产工具。")
    not_recommended.append("不建议在未取证使用时长前取消生产工具/订阅。")
    lines += [f"- {item}" for item in not_recommended]
    lines += ["", "## 7. 审计限制与假设", ""]

    recon = data["reconciliation"]
    lines += [
        f"- 数据期间：{data_period}；数据源为 `monthly_summary.py` 的账面现金口径。",
        "- 全面收付实现制，不建预提/摊销科目；年度固定支出在支付当月一次性体现。",
        f"- 外币按各月月末汇率折算 CNY；本期参考汇率：USD = {fx_rate(data, 'USD')}、GBP = {fx_rate(data, 'GBP')}。",
        "- 年度固定/一次性分类按 `Expenses:*` 科目映射；同一科目内混合付款节奏时可能误分类。",
        "- 未取证 Screen Time、WakaTime 或厂商后台使用时长；订阅/工具的单项 ROI 未量化。",
        f"- 月末关账覆盖：{recon.get('month_end_covered', 'n/a')}；最新 balance 日期：{recon.get('latest_balance_date', 'n/a')}。",
        f"- `!` 未核实分录：{data['flagged']} 笔；关账前必须清零。",
        "- 各分项占比四舍五入至 0.1%，合计可能存在 0.1%–0.2% 尾差。",
    ]
    if coverage_note:
        lines.append(f"- 覆盖说明：{coverage_note}")
    lines += ["", "## 8. 附录", "", "### 8.1 数据源", ""]

    if annual:
        years = sorted({ym[:4] for ym in data["months"]})
        for year in years:
            lines.append(f"- `journal/{year}/` 下对应月份文件")
    else:
        year, month = data["months"][-1].split("-")
        lines.append(f"- `journal/{year}/{year}-{month}.bean`")
    lines += [
        "- `main.bean`、`accounts/*.bean`、`prices/fx.bean`",
        "- `reconciliation/` 对应年度文件",
        f"- `bills monthly_summary --month {data['months'][-1]} --format json`",
        "",
        "### 8.2 修订记录",
        "",
        "| 版本 | 日期 | 说明 |",
        "|---|---|---|",
        f"| v1.0 | {today} | 由 `bills/scripts/roi_monthly.py` 生成 |",
        "",
    ]
    return "\n".join(lines)


def write_report(title: str, data: dict, annual: bool, data_period: str, coverage_note: str = "") -> Path:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    if annual:
        year = data["months"][-1][:4]
        path = REPORT_DIR / f"roi-audit-{year}-annual.md"
    else:
        path = REPORT_DIR / f"roi-audit-{data['months'][-1]}.md"
    path.write_text(
        render_report(title, data, annual, data_period, coverage_note),
        encoding="utf-8",
        newline="\n",
    )
    return path


def ledger_months() -> list[str]:
    months = []
    for path in sorted((ROOT / "journal").glob("*/*.bean")):
        if path.stem == "index":
            continue
        if len(path.stem) == 7 and path.stem[4] == "-":
            months.append(path.stem)
    return months


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate monthly / annual ROI reports")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--month", help="YYYY-MM")
    group.add_argument("--annual", help="YYYY")
    group.add_argument("--backfill", action="store_true", help="generate all ledger months")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.backfill:
        months = ledger_months()
        for ym in months:
            summary, items = collect_month(ym)
            data = aggregate([(ym, summary, items)])
            path = write_report(f"{ym} 月度", data, False, f"{ym}-01 至 {month_end(ym)}")
            print(f"wrote {path}")
        # 2025 is complete in the ledger (Nov-Dec); generate its annual report.
        if months and months[0].startswith("2025"):
            periods = []
            for ym in [m for m in months if m.startswith("2025")]:
                summary, items = collect_month(ym)
                periods.append((ym, summary, items))
            data = aggregate(periods)
            path = write_report(
                "2025 年度",
                data,
                True,
                "2025-11-01 至 2025-12-31",
                "账本自 2025-11-20 建账，本报告仅覆盖 2025-11 至 2025-12。",
            )
            print(f"wrote {path}")
        return 0

    if args.month:
        ym = args.month
        summary, items = collect_month(ym)
        data = aggregate([(ym, summary, items)])
        title = f"{ym} 月度"
        period = f"{ym}-01 至 {month_end(ym)}"
        if args.dry_run:
            print(render_report(title, data, False, period))
            return 0
        path = write_report(title, data, False, period)
        print(f"wrote {path}")
        return 0

    year = args.annual
    periods = []
    for ym in [m for m in ledger_months() if m.startswith(year)]:
        summary, items = collect_month(ym)
        periods.append((ym, summary, items))
    if not periods:
        print(f"no ledger months for {year}", file=sys.stderr)
        return 2
    data = aggregate(periods)
    coverage = ""
    if year == "2025":
        coverage = "账本自 2025-11-20 建账，本报告仅覆盖 2025-11 至 2025-12。"
    if args.dry_run:
        print(render_report(f"{year} 年度", data, True, f"{year}-01-01 至 {year}-12-31", coverage))
        return 0
    path = write_report(f"{year} 年度", data, True, f"{year}-01-01 至 {year}-12-31", coverage)
    print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
