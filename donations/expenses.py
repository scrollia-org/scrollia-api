"""Scrollia's costs for «Cuentas claras»: invoices plus self-hosting estimates.

`expenses.json` holds two kinds of entries:

- invoices: a dated amount with its receipts (a redacted invoice, a public record);
- estimates: costs without a bill (the server's electricity and a share of the
  home internet connection). Their monthly amount comes from published averages
  is charged once per calendar month from `since` until today (the first and
  the current month by their share of days), one ledger row per month, so
  nobody types a figure each month and anyone can redo the arithmetic from the
  parameters, which are published once per estimate.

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
    """(first day, last day) of [start, end] inside every month it touches."""
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        first = max(date(year, month, 1), start)
        last = min(date(year, month, calendar.monthrange(year, month)[1]), end)
        if first <= last:
            yield first, last
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


def _estimate_by_month(estimate: dict, today: date) -> list[tuple[date, date, int]]:
    """(first day, last day, cents) per month: one ledger row each. A whole month
    costs exactly the monthly figure; the first and the current one, the share of
    their calendar days covered."""
    start = date.fromisoformat(estimate["since"])
    end = date.fromisoformat(estimate["until"]) if estimate.get("until") else today
    monthly = monthly_usd(estimate)
    rows = []
    for first, last in _months(start, min(end, today)):
        in_month = calendar.monthrange(first.year, first.month)[1]
        share = Decimal((last - first).days + 1) / in_month
        rows.append((first, last, int((monthly * share * 100).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))))
    return rows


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
                          "amount": amount / 100, "receipts": item.get("receipts", []), "paid_by": item["paid_by"]})
    methods = []
    grouped: dict[tuple, dict] = {}
    for estimate in data.get("estimates", []):
        rows = _estimate_by_month(estimate, today)
        if not rows:
            continue
        group = estimate.get("group", estimate["id"])
        for first, last, value in rows:
            spent += value
            founder += value if estimate["paid_by"] == "founder" else 0
            months[first.isoformat()[:7]] = months.get(first.isoformat()[:7], 0) + value
            # Estimates of one group (electricity + internet = hosting) share a row per month.
            key = (group, first.isoformat()[:7], estimate["paid_by"])
            row = grouped.get(key)
            if row is None:
                row = grouped[key] = {"date": first.isoformat(), "until": last.isoformat(), "estimate": group,
                                      "kind": estimate["kind"], "amount": 0, "paid_by": estimate["paid_by"], "parts": {}}
                movements.append(row)
            row["date"], row["until"] = min(row["date"], first.isoformat()), max(row["until"], last.isoformat())
            row["parts"][estimate["id"]] = value / 100
            row["amount"] = round(row["amount"] + value / 100, 2)
        # How the monthly figure is built, published once rather than on every row.
        methods.append({
            "id": estimate["id"], "group": estimate.get("group", estimate["id"]), "since": estimate["since"],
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
        "estimates": methods,
        "unmeasured": data.get("unmeasured", []),
    }
