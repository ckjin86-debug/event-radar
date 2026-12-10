"""가격 캐시 위생 — 0원 행 처리(설계 2026-12-10 §7-4)."""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from event_radar.prices.sanity import frame_health, sanitize_history


def _frame(rows):
    return pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "adj_close", "volume"])


def test_zero_ohlc_rows_are_patched_and_reported():
    frame = _frame([
        {"date": date(2026, 11, 6), "open": 42400, "high": 42500, "low": 40100, "close": 41800,
         "adj_close": 41800, "volume": 358089},
        {"date": date(2026, 11, 9), "open": 0, "high": 0, "low": 0, "close": 41400,
         "adj_close": 41400, "volume": 0},
        {"date": date(2026, 11, 10), "open": 42100, "high": 42400, "low": 39600, "close": 39900,
         "adj_close": 39900, "volume": 214554},
    ])
    clean, report = sanitize_history(frame)

    assert len(clean) == 3
    assert report.patched == 1
    assert report.dropped == 0
    assert "2026-11-09" in report.patched_dates
    row = clean[clean["date"] == date(2026, 11, 9)].iloc[0]
    # 결측 봉은 종가로 보정 — True Range에 종가 갭이 남는다.
    assert row["open"] == row["high"] == row["low"] == row["close"] == 41400
    assert "OHLC 결측" in report.summary()


def test_rows_without_price_are_dropped():
    frame = _frame([
        {"date": date(2026, 12, 8), "open": 100, "high": 105, "low": 99, "close": 104,
         "adj_close": 104, "volume": 10},
        {"date": date(2026, 12, 9), "open": 0, "high": 0, "low": 0, "close": 0,
         "adj_close": 0, "volume": 0},
        {"date": "not-a-date", "open": 100, "high": 100, "low": 100, "close": 100,
         "adj_close": 100, "volume": 1},
    ])
    clean, report = sanitize_history(frame)

    assert len(clean) == 1
    assert report.dropped == 2


def test_high_and_low_are_widened_to_contain_close():
    frame = _frame([
        {"date": date(2026, 12, 9), "open": 100, "high": 99, "low": 101, "close": 105,
         "adj_close": 105, "volume": 10},
    ])
    clean, report = sanitize_history(frame)

    row = clean.iloc[0]
    assert row["high"] == 105
    assert row["low"] == 100
    assert report.patched == 1


def test_duplicate_dates_keep_last_and_sort_ascending():
    frame = _frame([
        {"date": date(2026, 12, 9), "open": 10, "high": 11, "low": 9, "close": 10,
         "adj_close": 10, "volume": 1},
        {"date": date(2026, 12, 8), "open": 9, "high": 10, "low": 8, "close": 9,
         "adj_close": 9, "volume": 1},
        {"date": date(2026, 12, 9), "open": 10, "high": 12, "low": 9, "close": 11,
         "adj_close": 11, "volume": 2},
    ])
    clean, report = sanitize_history(frame)

    assert report.clean
    assert list(clean["date"]) == [date(2026, 12, 8), date(2026, 12, 9)]
    assert clean.iloc[-1]["close"] == 11


def test_patch_off_drops_instead_of_fixing():
    frame = _frame([
        {"date": date(2026, 12, 9), "open": 0, "high": 0, "low": 0, "close": 100,
         "adj_close": 100, "volume": 5},
    ])
    clean, report = sanitize_history(frame, patch_ohlc=False)

    assert clean.empty
    assert report.dropped == 1


def test_empty_and_malformed_input():
    clean, report = sanitize_history(None)
    assert clean.empty and report.clean

    clean, report = sanitize_history(pd.DataFrame({"foo": [1]}))
    assert clean.empty


def test_frame_health_counts_bad_rows():
    frame = _frame([
        {"date": date(2026, 11, 9), "open": 0, "high": 0, "low": 0, "close": 41400,
         "adj_close": 41400, "volume": 0},
        {"date": date(2026, 11, 10), "open": 42100, "high": 42400, "low": 39600, "close": 39900,
         "adj_close": 39900, "volume": 214554},
    ])
    health = frame_health(frame)

    assert health["bad_ohlc"] == 1
    assert health["zero_volume"] == 1
    assert health["last_date"] == date(2026, 11, 10)


def test_real_cache_001450_atr_after_cleaning():
    """P0 검증 — 현대해상 ATR14가 1,514원대(0행 제외)로 나오는지."""

    from pathlib import Path

    from event_radar.indicators import atr

    path = Path(__file__).parent / "fixtures" / "prices" / "001450.csv"
    frame = pd.read_csv(path)
    clean, report = sanitize_history(frame)
    assert report.clean  # 캐시가 정리된 상태(0원 행 없음)
    candles = clean.to_dict("records")
    value = atr(candles, 14)
    assert value == pytest.approx(1514.29, rel=0.01)
    lows = [candle["low"] for candle in candles[-60:]]
    assert min(lows) > 0
