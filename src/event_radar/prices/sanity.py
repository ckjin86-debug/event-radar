"""일봉 캐시 위생 점검 — 0원 OHLC 행 처리(설계 2026-12-10 §7-4).

The local price cache (``data/cache/prices/*.csv``) is written by the
incremental ``CachedPriceProvider``: a day captured while it was "the
latest" keeps whatever the source returned at that moment, and a day the
source answered with nulls was stored as ``open=high=low=0``. Both leave
the series unusable for volatility work — 001450's ATR14 came out 3,711
against the true 1,514 because of two such rows.

This module is the single place that decides what a *usable* candle is.
It never mutates its input and it reports exactly what it changed, so a
caller can surface "가격 결측 2건 보정" instead of silently smoothing the
data:

    frame, report = sanitize_history(raw)
    if report:
        print(report.summary())

Rules
-----
* a row without a positive, finite close is dropped (it carries no price);
* a row with a missing/invalid open/high/low is kept only when
  ``patch_ohlc`` is on: the missing legs are filled from the close, which
  keeps its close-to-close gap in True Range terms;
* high/low are widened to contain open and close (a source that reports
  ``high < close`` would otherwise produce a negative bar range);
* duplicate dates collapse to the last row; rows sort ascending.

Prices stay raw: no rounding, no forward fill, no adjustment. The caller
that computes indicators decides what to do with a shorter history.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

import pandas as pd

CANONICAL_COLUMNS = ["date", "open", "high", "low", "close", "adj_close", "volume"]
_PRICE_COLUMNS = ("open", "high", "low", "close")


def _is_positive_number(value: Any) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return number == number and number > 0 and number != float("inf")


def _as_date(value: Any) -> Optional[Any]:
    if value is None or value == "":
        return None
    try:
        stamp = pd.to_datetime(value)
    except (TypeError, ValueError):
        return None
    if pd.isna(stamp):
        return None
    return stamp.date()


@dataclass
class SanitizeReport:
    """What sanitize_history changed, in the terms the UI should say."""

    dropped: int = 0
    patched: int = 0
    dropped_dates: list[str] = field(default_factory=list)
    patched_dates: list[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return self.dropped == 0 and self.patched == 0

    @property
    def changed(self) -> int:
        return self.dropped + self.patched

    def summary(self) -> str:
        parts = []
        if self.dropped:
            parts.append(f"가격 없는 행 {self.dropped}건 제외")
        if self.patched:
            parts.append(f"OHLC 결측 {self.patched}건 보정")
        return " · ".join(parts)

    def as_dict(self) -> dict:
        return {
            "dropped": self.dropped,
            "patched": self.patched,
            "dropped_dates": self.dropped_dates[:10],
            "patched_dates": self.patched_dates[:10],
        }

    def __bool__(self) -> bool:
        return self.changed > 0


def sanitize_history(
    frame: Optional[pd.DataFrame],
    *,
    patch_ohlc: bool = True,
) -> tuple[pd.DataFrame, SanitizeReport]:
    """Return a clean ascending OHLCV frame plus a report of the repairs."""

    report = SanitizeReport()
    empty = pd.DataFrame(columns=CANONICAL_COLUMNS)
    if frame is None or not isinstance(frame, pd.DataFrame) or frame.empty:
        return empty, report

    work = frame.copy()
    if "date" not in work.columns or "close" not in work.columns:
        return empty, report

    rows: list[dict] = []
    for record in work.to_dict("records"):
        candle_date = _as_date(record.get("date"))
        if candle_date is None or not _is_positive_number(record.get("close")):
            report.dropped += 1
            report.dropped_dates.append(str(record.get("date")))
            continue

        close = float(record["close"])
        values: dict[str, float] = {"close": close}
        patched = False
        for column in ("open", "high", "low"):
            raw = record.get(column)
            if _is_positive_number(raw):
                values[column] = float(raw)
            else:
                values[column] = close
                patched = True
        # A bar must contain its own open and close.
        high = max(values["high"], values["open"], close)
        low = min(values["low"], values["open"], close)
        if high != values["high"] or low != values["low"]:
            patched = True
        values["high"], values["low"] = high, low

        if patched and patch_ohlc:
            report.patched += 1
            report.patched_dates.append(candle_date.isoformat())
        elif patched and not patch_ohlc:
            report.dropped += 1
            report.dropped_dates.append(candle_date.isoformat())
            continue

        adj = record.get("adj_close")
        volume = record.get("volume")
        try:
            volume_value = int(float(volume)) if volume is not None and volume != "" else 0
        except (TypeError, ValueError):
            volume_value = 0
        rows.append({
            "date": candle_date,
            "open": values["open"],
            "high": values["high"],
            "low": values["low"],
            "close": close,
            "adj_close": float(adj) if _is_positive_number(adj) else close,
            "volume": volume_value,
        })

    if not rows:
        return empty, report

    clean = pd.DataFrame(rows, columns=CANONICAL_COLUMNS)
    clean = clean.drop_duplicates(subset=["date"], keep="last")
    clean = clean.sort_values("date").reset_index(drop=True)
    return clean, report


def frame_health(frame: Optional[pd.DataFrame]) -> dict:
    """Cheap health snapshot used to decide whether a cache file needs repair."""

    if frame is None or not isinstance(frame, pd.DataFrame) or frame.empty:
        return {"rows": 0, "bad_ohlc": 0, "bad_close": 0, "zero_volume": 0, "last_date": None}
    bad_ohlc = 0
    bad_close = 0
    zero_volume = 0
    for record in frame.to_dict("records"):
        if not _is_positive_number(record.get("close")):
            bad_close += 1
            continue
        if not all(_is_positive_number(record.get(column)) for column in ("open", "high", "low")):
            bad_ohlc += 1
        try:
            if int(float(record.get("volume") or 0)) == 0:
                zero_volume += 1
        except (TypeError, ValueError):
            zero_volume += 1
    dates = [_as_date(value) for value in frame["date"].tolist()] if "date" in frame.columns else []
    dates = [value for value in dates if value is not None]
    return {
        "rows": len(frame),
        "bad_ohlc": bad_ohlc,
        "bad_close": bad_close,
        "zero_volume": zero_volume,
        "last_date": max(dates) if dates else None,
    }


def candles_from_frame(frame: Optional[pd.DataFrame]) -> list[dict]:
    """Clean frame → plain dicts (what the planner works on internally)."""

    clean, _ = sanitize_history(frame)
    return clean.to_dict("records")


def frame_from_candles(candles: Iterable[dict]) -> pd.DataFrame:
    rows = list(candles)
    if not rows:
        return pd.DataFrame(columns=CANONICAL_COLUMNS)
    frame = pd.DataFrame(rows)
    for column in CANONICAL_COLUMNS:
        if column not in frame.columns:
            frame[column] = None
    return frame[CANONICAL_COLUMNS]
