"""누적(이동평균) 세력 평단 — 5% 최초 진입 이후 매수/매도 누적.

The collector's original Priority 1 average (``dart_document``) is a
quantity-weighted average of **one report's** purchase rows — "이번 보고서
매수 평단". The design (2026-12-09) extends it to the reporter's whole
post-entry position: every report's 세부변동내역 rows are parsed once,
sorted by trade date and folded into a moving-average cost basis, so a
sale removes shares at the running unit cost and the reported average is
the remaining position's cost per share.

    buy : qty += n ; cost += n * price
    sell: unit = cost / qty ; cost -= n_out * unit ; qty -= n_out

Verified against ``work/er-analysis/prototype_chained_avg.py`` (two
reports, 600,000 shares at 10,500 before the sale, 550,000 shares at
10,500 after it) by ``tests/test_five_pct_chain.py``.

Limits, stated honestly in the price label: the report text carries no
prices for shares acquired **before** the first 5% filing, so this is the
average since the 5% entry, not the reporter's lifetime average. When
only one report is parseable the result equals the original single-report
average and is labelled ``DISCLOSED_PERIOD`` instead.
"""

from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any, Iterable, Optional


def _as_date(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y.%m.%d"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    return None


def _price(value: Any) -> Optional[float]:
    try:
        number = float(str(value).replace(",", "") if not isinstance(value, (int, float)) else value)
    except (TypeError, ValueError):
        return None
    if number != number or number <= 0:  # NaN / non-positive
        return None
    return number


def chain_position(
    reports: Iterable[Iterable[dict]],
    entry_date: Any = None,
    *,
    is_us: bool = False,
) -> Optional[dict]:
    """Fold per-report position rows into a moving-average cost basis.

    ``reports`` is an iterable of row lists, each row a dict with
    ``date``, ``delta`` (+buy / -sell) and optional ``price``. Rows dated
    before ``entry_date`` (the first 5% filing) are ignored when that date
    is known. Returns ``None`` when no usable purchase exists.
    """
    cutoff = _as_date(entry_date)
    rows: list[dict] = []
    for report_rows in reports or []:
        for row in report_rows or []:
            day = _as_date(row.get("date"))
            if day is None:
                continue
            if cutoff is not None and day < cutoff:
                continue
            try:
                delta = int(row.get("delta") or 0)
            except (TypeError, ValueError):
                continue
            if delta == 0:
                continue
            rows.append({"date": day, "delta": delta, "price": _price(row.get("price"))})
    rows.sort(key=lambda item: item["date"])

    qty = 0
    cost = 0.0
    buys = 0
    sells = 0
    unpriced_buys = 0
    for row in rows:
        delta = row["delta"]
        if delta > 0:
            price = row["price"]
            if price is None:
                # A purchase without a readable unit price cannot enter the
                # cost basis; it is counted so the label can stay honest.
                unpriced_buys += 1
                continue
            qty += delta
            cost += delta * price
            buys += 1
        elif qty > 0:
            qty_out = min(qty, -delta)
            unit = cost / qty if qty else 0.0
            cost -= qty_out * unit
            qty -= qty_out
            sells += 1

    if qty <= 0 or cost <= 0:
        return None

    raw_avg = cost / qty
    if is_us:
        avg: float | int = round(raw_avg, 2)
    else:
        avg = int(math.floor(raw_avg + 0.5))  # JS Math.round, half-up

    return {
        "avg_price": avg,
        "shares": qty,
        "cost": round(cost, 2),
        "buys": buys,
        "sells": sells,
        "unpriced_buys": unpriced_buys,
        "window_start": rows[0]["date"].isoformat() if rows else None,
        "window_end": rows[-1]["date"].isoformat() if rows else None,
        "rows": len(rows),
    }


def chained_price_source(chained: dict, reports_used: int) -> str:
    """Label for the export/detail: method, window and share basis."""
    return (
        "DISCLOSED_CHAINED: 5% 진입 이후 누적 이동평균"
        f"({chained['shares']:,}주, {chained['window_start']}~{chained['window_end']},"
        f" 보고서 {reports_used}건)"
    )
