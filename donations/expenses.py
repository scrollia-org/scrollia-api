"""Scrollia's costs for «Cuentas claras»: invoices plus self-hosting estimates.

`expenses.json` holds two kinds of entries:

- invoices: a dated amount with a public (or redacted) receipt;
- estimates: costs without a bill (the server's electricity and a share of the
  home internet connection). Their monthly amount comes from published averages
  and is prorated by day from `since` until today, so nobody types a figure each
  month and anyone can redo the arithmetic from the parameters shown.

Amounts are handled in integer cents. `paid_by` says who paid: the founder out
of pocket, or the donation fund. Donations are never reduced by costs the
founder paid: the page says so instead.
"""
from __future__ import annotations

import calendar
import json
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path

PATH = Path(__file__).with_name("expenses.json")
DAYS_PER_MONTH = Decimal("30.436875")  # 365.2425 / 12: a "month" in the estimate parameters


def load(path: Path | None = None) -> dict:
    return json.loads(Path(path or PATH).read_text())


def cents(value) -> int:
    return int((Decimal(str(value)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))


def monthly_usd(estimate: dict) -> Decimal:
    """What one month of an estimate costs, from its published parameters."""
    if estimate["id"] == "energy":
        kwh = Decimal(str(estimate["watts"])) * Decimal(str(estimate["hours_per_month"])) / 1000
        return kwh * Decimal(str(estimate["usd_per_kwh"]))
    if estimate["id"] == "internet":
        share = Decimal(str(estimate["server_gb_per_month"])) / Decimal(str(estimate["household_gb_per_month"]))
        return share * Decimal(str(estimate["plan_usd_per_month"]))
    raise ValueError(f"unknown estimate {estimate['id']}")


def _months(start: date, end: date):
    """(month "YYYY-MM", days of [start, end] inside it) for every month touched."""
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        first = date(year, month, 1)
        last = date(year, month, calendar.monthrange(year, month)[1])
        days = (min(last, end) - max(first, start)).days + 1
        if days > 0:
            yield f"{year:04d}-{month:02d}", days
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


def _estimate_by_month(estimate: dict, today: date) -> dict[str, int]:
    start = date.fromisoformat(estimate["since"])
    end = date.fromisoformat(estimate["until"]) if estimate.get("until") else today
    daily = monthly_usd(estimate) / DAYS_PER_MONTH
    return {m: int((daily * days * 100).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))
            for m, days in _months(start, min(end, today))}


def _params(estimate: dict) -> dict:
    keys = {"energy": ("watts", "hours_per_month", "usd_per_kwh"),
            "internet": ("server_gb_per_month", "household_gb_per_month", "plan_usd_per_month")}[estimate["id"]]
    return {k: estimate[k] for k in keys}


def summarize(data: dict | None, today: date | None = None) -> dict | None:
    """Public cost figures: per-month outflows, totals and the movement list."""
    if not data:
        return None
    today = today or datetime.now(timezone.utc).date()
    months: dict[str, int] = {}
    spent = founder = 0
    movements = []
    for item in data.get("invoices", []):
        when = date.fromisoformat(item["date"])
        if when > today:
            continue
        amount = cents(item["amount"])
        spent += amount
        founder += amount if item["paid_by"] == "founder" else 0
        months[item["date"][:7]] = months.get(item["date"][:7], 0) + amount
        movements.append({"date": item["date"], "label": item["label"], "kind": item["kind"],
                          "amount": amount / 100, "receipt": item.get("receipt"), "paid_by": item["paid_by"]})
    for estimate in data.get("estimates", []):
        by_month = _estimate_by_month(estimate, today)
        if not by_month:
            continue
        total = sum(by_month.values())
        spent += total
        founder += total if estimate["paid_by"] == "founder" else 0
        for month, value in by_month.items():
            months[month] = months.get(month, 0) + value
        last = min(date.fromisoformat(estimate["until"]) if estimate.get("until") else today, today)
        movements.append({
            "date": estimate["since"], "until": last.isoformat(), "estimate": estimate["id"],
            "kind": estimate["kind"], "amount": total / 100, "paid_by": estimate["paid_by"],
            "monthly": float(monthly_usd(estimate).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)),
            "params": _params(estimate), "sources": estimate.get("sources", []),
        })
    movements.sort(key=lambda m: m.get("until", m["date"]), reverse=True)
    first = min((m["date"] for m in movements), default=None)
    return {
        "months": months,
        "spent": spent,
        "paid_by_founder": founder,
        "since": first,
        "chart_since": data.get("chart_since"),
        "movements": movements,
        "unmeasured": data.get("unmeasured", []),
    }
