"""Pipeline-side price enrichment for DART 5% ownership filings.

The scoring core (``five_pct_rules.evaluate_signal_score``) is pure: it
applies the price-dependent half of S6 (세력 평단 안전마진) only when the
scored item carries both an average acquisition price and a current
price. At collection time neither exists, so the collector's breakdown
keeps the explicit "미산출(가격 데이터 필요)" entry.

The original Chrome-extension radar closed that gap in its enrichment
batch (``runBacktestAndPriceEnrichBatch``): fetch daily candles, set the
current price to the latest close, fill a missing average price with
the acquisition-window VWAP estimate (Priority 3 — VWAP_ESTIMATE), then
re-run the scorer on the fully priced item. This module is that wiring
for the pipeline, with one deliberate difference: **the price the
scorer sees is the filing-day close (point-in-time), never the run-day
close**.

Why: the radar is graded and backtested as a signal, so its inputs must
be knowable on the disclosure date. Using the pipeline run day's close
for the 평단 괴리 factor let a stock that fell *after* the filing be
labelled "high impact" after the fact (a look-ahead leak — the 2026-12-15
combo backtest measured the rank reversal it causes). So the analysis
carries two separate prices:

- ``disclosure_close`` / ``price_gap_pit_pct`` — the filing-day close
  (or the last available close on/before it) and the gap against it.
  These are the only price inputs to ``impact_score`` / ``alpha_score``.
- ``current_price`` / ``price_gap_pct`` — the latest close as of the run
  date and the gap against it. Display only; never scored.

This module is the wiring for the pipeline:

- the daily frame comes from the pipeline's own price provider
  (``CachedPriceProvider(YahooPriceProvider)`` unless configured
  otherwise), the same infrastructure the backtest uses;
- the re-evaluation replays the collector's exact ``score_input`` plus
  the two prices, so every non-price factor, tag and breakdown entry is
  reproduced identically — only the S6 price entries change;
- events whose frame cannot be obtained (provider failure or empty)
  keep the collector's analysis untouched, "미산출" included. Nothing is
  estimated beyond the original's own VWAP rule, and Priority 1/2
  (DISCLOSED/DERIVED 원문 단가) remain out of scope: an average price
  already present on the item is never overwritten by the estimate.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any, Optional

from event_radar.five_pct_rules import (
    compute_acquisition_window_vwap,
    compute_price_gap,
    evaluate_signal_score,
    normalize_price_source_prefix,
)
from event_radar.models import Event
from event_radar.prices.base import PriceProvider
from event_radar.setup_features import from_candles as setup_from_candles


# The VWAP window needs at most 40 trading days before the filing candle
# (prev-filing anchor) plus the run-up to `as_of`; 200 calendar days of
# history covers both with ample buffer.
_HISTORY_LOOKBACK_DAYS = 200


def _is_five_pct_event(ev: Event) -> bool:
    return ev.event_type == "5PCT_OWNERSHIP" or ev.source_name == "DART_5PCT"


def _parse_score_date(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = re.sub(r"[^0-9]", "", str(value or ""))
    if len(text) == 8:
        try:
            return datetime.strptime(text, "%Y%m%d").date()
        except ValueError:
            return None
    return None


def _daily_candles(frame: Any, as_of: date) -> list[dict]:
    """Provider frame → ascending candle dicts (date objects), ≤ as_of.

    Mirrors the providers' contract (columns date/open/high/low/close/
    volume, date objects or strings). Rows without a usable date or a
    positive close are dropped; same-date rows keep the last value.
    """
    if frame is None:
        return []
    if hasattr(frame, "empty") and frame.empty:
        return []
    records = frame.to_dict("records") if hasattr(frame, "to_dict") else list(frame)

    candles: list[dict] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        candle_date = _parse_score_date(record.get("date"))
        if candle_date is None or candle_date > as_of:
            continue
        try:
            close = float(record.get("close"))
        except (TypeError, ValueError):
            continue
        if close != close or close <= 0:  # NaN or non-positive
            continue
        candles.append({
            "date": candle_date,
            "high": record.get("high"),
            "low": record.get("low"),
            "close": close,
            "volume": record.get("volume"),
        })
    candles.sort(key=lambda c: c["date"])
    deduped: list[dict] = []
    for candle in candles:
        if deduped and deduped[-1]["date"] == candle["date"]:
            deduped[-1] = candle
        else:
            deduped.append(candle)
    return deduped


def enrich_five_pct_event(
    ev: Event,
    price_provider: PriceProvider,
    as_of: date,
    candle_cache: Optional[dict[str, Optional[list[dict]]]] = None,
) -> Event:
    """Return `ev` with its five-pct analysis re-scored on real prices.

    Falls back to the unchanged event whenever the collector analysis
    has no replayable ``score_input`` or no price frame is available.
    """
    analysis = ev.five_pct_analysis or {}
    score_input = analysis.get("score_input")
    if not isinstance(score_input, dict) or not score_input:
        return ev
    ticker = (ev.primary_ticker or "").strip()
    if not ticker:
        return ev

    candles: Optional[list[dict]] = None
    if candle_cache is not None and ticker in candle_cache:
        candles = candle_cache[ticker]
    else:
        rcept_date = _parse_score_date(score_input.get("rcept_dt")) or ev.event_date
        start = min(rcept_date, as_of) - timedelta(days=_HISTORY_LOOKBACK_DAYS)
        try:
            frame = price_provider.history(ticker, start, as_of)
            candles = _daily_candles(frame, as_of)
        except Exception:
            # A price-provider failure for one filing must not stop the
            # pipeline; the filing keeps its price-free analysis.
            candles = None
        if candle_cache is not None:
            candle_cache[ticker] = candles
    if not candles:
        return ev

    rcept_date = _parse_score_date(score_input.get("rcept_dt")) or ev.event_date
    # PIT 기준가: 공시일 종가, 공시일이 휴장이면 그 직전 가용 종가.
    # (candles 는 as_of 이하·오름차순이므로 공시일을 넘는 첫 봉 직전이 기준봉)
    disclosure_candle: Optional[dict] = None
    for candle in candles:
        if candle["date"] <= rcept_date:
            disclosure_candle = candle
        else:
            break
    disclosure_price = disclosure_candle["close"] if disclosure_candle else None

    # 표시용 최신 종가 (점수 산정에는 쓰지 않는다 — 미래 누수).
    current_price = candles[-1]["close"]

    item = dict(score_input)
    # 채점 재생에는 공시일 종가만 넣는다. 공시일 봉이 없으면 None 으로 두어
    # S6(가격 항목)를 "미산출"로 남긴다 — 실행일 종가로 대신 채우지 않는다.
    item["current_price"] = disclosure_price
    is_us = ev.country == "US"
    if not item.get("est_avg_price"):
        # Priority 3 (VWAP_ESTIMATE): only when no DISCLOSED/DERIVED
        # average price exists, exactly as in the original. US filings
        # without a previous report widen the window to 60 trading days
        # (design §3-3 ③) so a long accumulation is not read as one week.
        vwap_result = compute_acquisition_window_vwap(
            candles,
            score_input.get("date_of_event") or score_input.get("rcept_dt"),
            score_input.get("prev_rcept_dt"),
            is_us=is_us,
            fallback_days=60 if is_us else 7,
        )
        if vwap_result and vwap_result["vwap"]:
            item["est_avg_price"] = vwap_result["vwap"]
            item["price_source"] = (
                f"VWAP_ESTIMATE: {vwap_result['start_date']}~{vwap_result['end_date']}"
                " 매집기간 일봉 VWAP"
            )

    result = evaluate_signal_score(item, reference_date=as_of)
    price_gap = result.get("price_gap") or {}
    investor = result.get("investor") or {}
    # 화면 표시용 괴리(최신 종가 기준). 점수와 분리해 따로 계산한다.
    display_gap = compute_price_gap(
        item.get("est_avg_price"), current_price, item.get("price_source")
    ) or {}

    method = str(item.get("avg_price_method") or "").upper()
    if method not in {"DISCLOSED_CHAINED", "DISCLOSED_PERIOD", "ITEM3_DERIVED", "VWAP_ESTIMATE"}:
        source = str(item.get("price_source") or "").upper()
        if source.startswith("DISCLOSED_CHAINED"):
            method = "DISCLOSED_CHAINED"
        elif source.startswith("DISCLOSED"):
            method = "DISCLOSED_PERIOD"
        elif source.startswith("DERIVED"):
            method = "ITEM3_DERIVED"
        elif source.startswith("VWAP"):
            method = "VWAP_ESTIMATE"
        else:
            method = ""

    updated = dict(analysis)
    # 현재 셋업 (2026-12-17 P1): 공시 전 5거래일 수익(눌림/과열)과 20일 평균
    # 거래대금(저유동)을 일봉에서 계산해 둔다. 점수는 아니고 카드 배지·판단 근거다.
    setup = setup_from_candles(candles, cutoff=rcept_date, source="event_window")
    updated.update({
        "alpha_score": result["score"],
        "score_breakdown": result["breakdown"],
        "factor_scores": result["factor_scores"],
        "investor_class": investor.get("label"),
        "investor_type": investor.get("type"),
        "purpose_current_normalized": result.get("curr_purpose_normalized"),
        "freshness": result.get("ownership_freshness"),
        "category": result.get("category"),
        "categories": result.get("categories") or [],
        "recent_accumulation_signal_active": result.get(
            "recent_accumulation_signal_active"
        ),
        "est_avg_price": item.get("est_avg_price"),
        # PIT(점수 기준): 공시일 종가와 그 대비 괴리.
        "disclosure_close": disclosure_price,
        "disclosure_close_date": (
            disclosure_candle["date"].isoformat() if disclosure_candle else None
        ),
        "price_gap_pit_pct": price_gap.get("gap_pct"),
        # 표시용: 실행일 최신 종가와 그 대비 괴리 (점수에 쓰지 않음).
        "current_price": current_price,
        "price_gap_pct": display_gap.get("gap_pct"),
        "avg_price_method": method or None,
        "price_asof": as_of.isoformat(),
        "price_source": price_gap.get("price_source") or (
            normalize_price_source_prefix(item.get("price_source"))
            if item.get("price_source")
            else None
        ),
        "setup": setup.as_dict(),
    })
    return ev.model_copy(update={"five_pct_analysis": updated})


def enrich_five_pct_prices(
    events: list[Event],
    price_provider: PriceProvider,
    as_of: date,
) -> list[Event]:
    """Price-enrich every five-pct event in `events` (order preserved)."""
    candle_cache: dict[str, Optional[list[dict]]] = {}
    enriched: list[Event] = []
    for ev in events:
        if _is_five_pct_event(ev) and ev.five_pct_analysis:
            enriched.append(
                enrich_five_pct_event(ev, price_provider, as_of, candle_cache)
            )
        else:
            enriched.append(ev)
    return enriched


def write_price_cache(events: list[Event], path: Path | str) -> int:
    """Persist the price enrichment so export can read it without refetching.

    Design §3-3: canonical 5% rows carry no prices; the pipeline re-derives
    them every run. This CSV makes the last verified price basis readable
    (`data/derived/five_pct_prices.csv`) instead of recomputing silently.
    Returns the number of rows written.
    """
    import csv
    from pathlib import Path as _Path

    rows: list[dict] = []
    for ev in events:
        if not _is_five_pct_event(ev):
            continue
        analysis = ev.five_pct_analysis or {}
        if analysis.get("est_avg_price") is None and analysis.get("current_price") is None:
            continue
        rows.append({
            "event_id": ev.event_id,
            "market": ev.country,
            "ticker": ev.primary_ticker or "",
            "rcept_no": (analysis.get("score_input") or {}).get("rcept_no") or "",
            "avg_price": analysis.get("est_avg_price"),
            "avg_price_method": analysis.get("avg_price_method") or "",
            "avg_price_shares": analysis.get("avg_price_shares") or "",
            "disclosure_close": analysis.get("disclosure_close"),
            "disclosure_close_date": analysis.get("disclosure_close_date") or "",
            "price_gap_pit_pct": analysis.get("price_gap_pit_pct"),
            "current_price": analysis.get("current_price"),
            "price_gap_pct": analysis.get("price_gap_pct"),
            "price_asof": analysis.get("price_asof") or "",
            "price_source": analysis.get("price_source") or "",
        })
    target = _Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = list(rows[0].keys()) if rows else [
        "event_id", "market", "ticker", "rcept_no", "avg_price", "avg_price_method",
        "avg_price_shares", "disclosure_close", "disclosure_close_date",
        "price_gap_pit_pct", "current_price", "price_gap_pct", "price_asof", "price_source",
    ]
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)
