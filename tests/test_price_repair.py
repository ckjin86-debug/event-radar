"""가격 캐시 꼬리 복구 — RepairingPriceProvider."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from event_radar.prices.repair import RepairingPriceProvider


def _write_cache(path: Path, rows: list[dict]) -> None:
    pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "adj_close", "volume"]).to_csv(
        path, index=False
    )


class FakeProvider:
    def __init__(self, rows: list[dict]):
        self.rows = rows
        self.calls: list[tuple[str, date, date]] = []
        self.fail = False

    def history(self, ticker: str, start: date, end: date) -> pd.DataFrame:
        self.calls.append((ticker, start, end))
        if self.fail:
            raise RuntimeError("network down")
        frame = pd.DataFrame(self.rows)
        frame["date"] = pd.to_datetime(frame["date"]).dt.date
        return frame[(frame["date"] >= start) & (frame["date"] <= end)]


def test_dirty_tail_is_replaced_and_written_back(tmp_path: Path):
    cache = tmp_path / "001450.csv"
    _write_cache(cache, [
        {"date": "2026-12-04", "open": 35950, "high": 36550, "low": 35150, "close": 35600,
         "adj_close": 35600, "volume": 338921},
        {"date": "2026-12-07", "open": 36200, "high": 37350, "low": 36000, "close": 37300,
         "adj_close": 37300, "volume": 144065},
        {"date": "2026-12-08", "open": 0, "high": 0, "low": 0, "close": 38800,
         "adj_close": 38800, "volume": 0},
    ])
    delegate = FakeProvider([
        {"date": "2026-12-04", "open": 35950, "high": 36550, "low": 35150, "close": 35600,
         "adj_close": 35600, "volume": 338921},
        {"date": "2026-12-07", "open": 36200, "high": 38500, "low": 36000, "close": 38450,
         "adj_close": 38450, "volume": 557368},
        {"date": "2026-12-08", "open": 38450, "high": 39600, "low": 38400, "close": 39200,
         "adj_close": 39200, "volume": 442564},
    ])
    provider = RepairingPriceProvider(delegate, cache_dir=tmp_path, write_back=True)

    frame = provider.history("001450", date(2026, 12, 1), date(2026, 12, 9))

    assert len(frame) == 3
    last = frame.iloc[-1]
    assert last["high"] == 39600 and last["close"] == 39200
    assert delegate.calls  # 원천에서 꼬리를 다시 받았다
    saved = pd.read_csv(cache)
    assert saved.iloc[-1]["close"] == 39200
    assert provider.stats()["repaired_tickers"] == 1


def test_clean_tail_is_not_refetched(tmp_path: Path):
    cache = tmp_path / "005930.csv"
    rows = [
        {"date": "2026-12-08", "open": 100, "high": 105, "low": 99, "close": 104,
         "adj_close": 104, "volume": 10},
        {"date": "2026-12-09", "open": 104, "high": 108, "low": 103, "close": 107,
         "adj_close": 107, "volume": 12},
    ]
    _write_cache(cache, rows)
    delegate = FakeProvider(rows)
    provider = RepairingPriceProvider(delegate, cache_dir=tmp_path)

    frame = provider.history("005930", date(2026, 12, 1), date(2026, 12, 9))

    assert len(frame) == 2
    assert delegate.calls == []


def test_same_ticker_is_fetched_once_per_run(tmp_path: Path):
    # 장 마감 전에는 마지막 봉이 end보다 하루 전이라 매번 다시 받게 된다 — 실행 내 1회로 제한.
    _write_cache(tmp_path / "000080.csv", [
        {"date": "2026-12-08", "open": 100, "high": 105, "low": 99, "close": 104,
         "adj_close": 104, "volume": 10},
    ])
    delegate = FakeProvider([
        {"date": "2026-12-08", "open": 100, "high": 105, "low": 99, "close": 104,
         "adj_close": 104, "volume": 10},
    ])
    provider = RepairingPriceProvider(delegate, cache_dir=tmp_path)

    for _ in range(3):
        provider.history("000080", date(2026, 12, 1), date(2026, 12, 9))
    assert len(delegate.calls) == 1


def test_provider_failure_keeps_cached_rows(tmp_path: Path):
    _write_cache(tmp_path / "000100.csv", [
        {"date": "2026-12-08", "open": 0, "high": 0, "low": 0, "close": 104,
         "adj_close": 104, "volume": 0},
    ])
    delegate = FakeProvider([])
    delegate.fail = True
    provider = RepairingPriceProvider(delegate, cache_dir=tmp_path)

    frame = provider.history("000100", date(2026, 12, 1), date(2026, 12, 9))

    assert len(frame) == 1
    assert frame.iloc[0]["close"] == 104


def test_write_back_off_keeps_file_untouched(tmp_path: Path):
    cache = tmp_path / "000150.csv"
    _write_cache(cache, [
        {"date": "2026-12-08", "open": 0, "high": 0, "low": 0, "close": 104,
         "adj_close": 104, "volume": 0},
    ])
    before = cache.read_text(encoding="utf-8")
    delegate = FakeProvider([
        {"date": "2026-12-08", "open": 100, "high": 105, "low": 99, "close": 104,
         "adj_close": 104, "volume": 10},
    ])
    provider = RepairingPriceProvider(delegate, cache_dir=tmp_path, write_back=False)

    frame = provider.history("000150", date(2026, 12, 1), date(2026, 12, 9))

    assert frame.iloc[-1]["high"] == 105
    assert cache.read_text(encoding="utf-8") == before
