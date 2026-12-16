"""DART 이벤트 백테스트 엔진 — 진입/청산 규칙과 비용 반영 검증.

합성 가격으로 '공시 다음 거래일 시가 진입 → D+n 종가 청산'과 왕복 0.23% 비용,
코스피 대비 초과 계산이 의도대로 도는지 확인한다.
"""

import sys
from datetime import date
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import backtest_dart_events as bt  # noqa: E402


def _frame(prices):
    """prices: date → (open, close). adj_close == close (분할 없음)."""
    rows = []
    for d, (o, c) in prices.items():
        rows.append({"date": pd.Timestamp(d), "open": o, "high": max(o, c), "low": min(o, c),
                     "close": c, "adj_close": c, "volume": 1000})
    df = pd.DataFrame(rows).set_index("date").sort_index()
    df["adj_factor"] = df["adj_close"] / df["close"]
    return df


def test_entry_is_next_day_open_and_cost_is_subtracted():
    frame = _frame({
        "2026-01-05": (1000, 1000),   # 공시일
        "2026-01-06": (1100, 1200),   # 진입 = 이 시가 1100
        "2026-01-07": (1200, 1300),
        "2026-01-08": (1300, 1400),
        "2026-01-09": (1400, 1500),
        "2026-01-12": (1500, 1600),
        "2026-01-13": (1600, 1650),   # D+5 종가 1650
    })
    bench = pd.Series({pd.Timestamp(d): 1000.0 for d in frame.index})

    result = bt.compute_event_return(frame, bench, pd.Timestamp("2026-01-05"), 5)

    assert result["entry_date"] == "2026-01-06"
    assert result["exit_date"] == "2026-01-13"
    assert abs(result["gross"] - (1650 / 1100 - 1)) < 1e-9
    assert abs(result["net"] - (1650 / 1100 - 1 - bt.COST_ROUND_TRIP)) < 1e-9
    # 벤치마크가 평평하면 초과 = 비용 후 수익
    assert abs(result["abnormal"] - result["net"]) < 1e-9


def test_benchmark_is_subtracted():
    frame = _frame({
        "2026-01-05": (1000, 1000),
        "2026-01-06": (1000, 1000),
        "2026-01-07": (1000, 1000),
        "2026-01-08": (1000, 1000),
        "2026-01-09": (1000, 1000),
        "2026-01-12": (1000, 1000),
        "2026-01-13": (1000, 1100),
    })
    bench = pd.Series({
        pd.Timestamp("2026-01-06"): 100.0, pd.Timestamp("2026-01-13"): 110.0,
    })
    result = bt.compute_event_return(frame, bench, pd.Timestamp("2026-01-05"), 5)
    assert abs(result["bench"] - 0.10) < 1e-9
    assert abs(result["abnormal"] - (0.10 - bt.COST_ROUND_TRIP - 0.10)) < 1e-9


def test_insufficient_history_returns_none():
    frame = _frame({"2026-01-05": (1000, 1000), "2026-01-06": (1000, 1000)})
    bench = pd.Series({pd.Timestamp("2026-01-05"): 100.0})
    assert bt.compute_event_return(frame, bench, pd.Timestamp("2026-01-05"), 5) is None


def test_summarize_reports_median_and_trimmed_mean():
    records = [{"net": x, "abnormal": x} for x in (0.10, 0.02, 0.01, -0.01, -0.02, 0.0, 0.03, -0.03, 0.04, 0.0, 5.0)]
    out = bt.summarize(records)
    assert out["n"] == 11
    assert out["median"] == 1.0  # 0.01
    assert out["win"] < 60
    # 상위 10% 제거 시 평균이 크게 줄어든다 (5.0 하나가 만든 착시)
    assert out["mean_ex_top10pct"] < out["mean"]


def test_dedupe_keeps_first_filing_per_window():
    evs = [bt.Event("1", "000001", date(2026, 1, 1), "INSIDER", "MARKET_BUY", "홍길동"),
           bt.Event("2", "000001", date(2026, 1, 10), "INSIDER", "MARKET_BUY", "홍길동"),
           bt.Event("3", "000001", date(2026, 3, 1), "INSIDER", "MARKET_BUY", "홍길동"),
           bt.Event("4", "000001", date(2026, 1, 20), "INSIDER", "MARKET_BUY", "김철수")]
    out = bt.dedupe(evs, 30, by="ticker_who")
    assert [e.rcept_no for e in out] == ["1", "4", "3"]
