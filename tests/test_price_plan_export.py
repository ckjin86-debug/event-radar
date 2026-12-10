"""radar/*_five_pct.json 의 plan 계약 — 게이트 통과 행만 계산된다."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from event_radar.export import export_site_data
from event_radar.models import Event
from event_radar.radar_export import attach_price_plans

NOW = datetime(2026, 12, 10, 9, 0, 0)
FIXTURE = Path(__file__).parent / "fixtures" / "prices" / "001450.csv"


class FakePriceProvider:
    """001450 일봉을 모든 티커에 돌려주는 가짜 프로바이더(네트워크 없음)."""

    def __init__(self, frame: pd.DataFrame):
        self.frame = frame
        self.calls: list[str] = []

    def history(self, ticker: str, start: date, end: date) -> pd.DataFrame:
        self.calls.append(ticker)
        if ticker.lstrip("^_") in {"KS11", "GSPC"}:
            return pd.DataFrame(columns=["date", "open", "high", "low", "close", "adj_close", "volume"])
        frame = self.frame.copy()
        frame["date"] = pd.to_datetime(frame["date"], errors="coerce").dt.date
        return frame[(frame["date"] >= start) & (frame["date"] <= end)]


def _frame() -> pd.DataFrame:
    return pd.read_csv(FIXTURE)


def _event(event_id, *, company, ticker, analysis):
    ev = Event(
        event_id=event_id,
        country="KR",
        event_type="5PCT_OWNERSHIP",
        event_name=f"{company} 5%",
        primary_ticker=ticker,
        primary_company=company,
        announced_at=NOW,
        event_date=date(2026, 12, 3),
        date_precision="EXACT_DATE",
        window_start=date(2026, 12, 3),
        window_end=date(2026, 12, 3),
        status="CONFIRMED",
        source_kind="REGULATOR",
        source_name="DART_5PCT",
        source_url="https://example.com",
        source_event_uid=event_id,
        evidence_text="주식등의대량보유상황보고서",
        ingest_mode="AUTO",
        first_seen_at=NOW,
        last_seen_at=NOW,
    )
    ev.five_pct_analysis = analysis
    return ev


def _analysis(**overrides):
    analysis = {
        "score_input": {
            "rcept_no": "20261203000001",
            "rcept_dt": "2026-12-03",
            "corp_name": "테스트전자",
            "rpror_nm": "피델리티인스티튜셔널에셋매니지먼트",
            "hold_stock_rt": 5.21,
            "stk_rt_var": 5.21,
            "stk_cnt_var": "+1,000,000",
            "is_new_entry": True,
        },
        "investor_class": "가치투자/구루",
        "investor_type": "VALUE",
        "freshness": "CURRENT",
        "est_avg_price": 34_809,
        "current_price": 39_300,
        "price_gap_pct": 12.9,
        "price_source": "DISCLOSED: 이번 보고 단가",
        "avg_price_method": "DISCLOSED_PERIOD",
        "alpha_score": 69,
        "reporter": "피델리티",
    }
    analysis.update(overrides)
    return analysis


def test_export_attaches_plan_only_to_gated_rows(tmp_path):
    provider = FakePriceProvider(_frame())
    events = [
        _event("kr-hi", company="현대해상", ticker="001450", analysis=_analysis()),
        _event("kr-noise", company="잡음전자", ticker="001450",
               analysis=_analysis(investor_class="패시브", investor_type="PASSIVE",
                                  reporter="블랙록인덱스펀드", is_new_entry=False)),
    ]
    export_site_data(
        events=events,
        revisions=[],
        event_securities={},
        event_scores={},
        event_returns_df=None,
        strategy_results={},
        backtest_summaries={},
        output_dir=tmp_path,
        collector_status={},
        now=NOW,
        price_provider=provider,
    )
    radar = tmp_path / "radar"
    data = json.loads((radar / "kr_five_pct.json").read_text(encoding="utf-8"))
    meta = json.loads((radar / "meta.json").read_text(encoding="utf-8"))
    rows = {row["event_id"]: row for row in data["rows"]}

    high = rows["kr-hi"]
    assert high["signal_class"] in {"HIGH_IMPACT", "WATCH"}
    assert "plan" in high
    plan = high["plan"]
    assert plan["action"] in {"WAIT", "BUY_NOW", "BUY_ON_PULLBACK", "BUY_ON_BREAKOUT", "PASS"}
    assert plan["chase_limit"] and plan["hard_stop"] and plan["entries"]
    # NOISE 행은 rows가 아니라 noise_summary로 빠지고, 계획도 붙지 않는다.
    assert "kr-noise" not in rows
    noise_ids = {item["event_id"] for item in data["noise_summary"]}
    assert "kr-noise" in noise_ids
    assert all("plan" not in item for item in data["noise_summary"])

    plan_meta = meta["markets"]["KR"]["plan"]
    assert plan_meta["gated_rows"] >= 1
    assert plan_meta["computed"] >= 1
    assert meta["plan_policy"]["scope"] == ["HIGH_IMPACT", "WATCH"]


def test_export_without_provider_keeps_contract_unchanged(tmp_path):
    events = [_event("kr-hi", company="현대해상", ticker="001450", analysis=_analysis())]
    export_site_data(
        events=events,
        revisions=[],
        event_securities={},
        event_scores={},
        event_returns_df=None,
        strategy_results={},
        backtest_summaries={},
        output_dir=tmp_path,
        collector_status={},
        now=NOW,
    )
    data = json.loads((tmp_path / "radar" / "kr_five_pct.json").read_text(encoding="utf-8"))
    assert "plan" not in data["rows"][0]
    meta = json.loads((tmp_path / "radar" / "meta.json").read_text(encoding="utf-8"))
    assert meta["markets"]["KR"]["plan"]["skipped"]["no_price_provider"] >= 1


def test_attach_plans_counts_missing_price_data():
    rows = [{"ticker": "000000", "signal_class": "HIGH_IMPACT", "avg_price": None,
             "avg_price_method": None}]

    class EmptyProvider:
        def history(self, ticker, start, end):
            return pd.DataFrame()

    stats = attach_price_plans(
        rows, "KR", price_provider=EmptyProvider(), today=date(2026, 12, 10)
    )
    assert stats["computed"] == 0
    assert stats["skipped"].get("가격 데이터 없음") == 1


def test_overlap_rows_carry_compact_plan(tmp_path):
    provider = FakePriceProvider(_frame())
    events = [
        _event("kr-hi", company="현대해상", ticker="001450", analysis=_analysis()),
        _event("catalyst", company="현대해상", ticker="001450", analysis=_analysis()),
    ]
    events[1].event_type = "EARNINGS"
    events[1].source_name = "DART"
    events[1].event_date = date(2026, 12, 20)
    events[1].window_start = date(2026, 12, 20)
    events[1].window_end = date(2026, 12, 20)
    events[1].status = "CONFIRMED"
    export_site_data(
        events=events,
        revisions=[],
        event_securities={},
        event_scores={},
        event_returns_df=None,
        strategy_results={},
        backtest_summaries={},
        output_dir=tmp_path,
        collector_status={},
        now=NOW,
        price_provider=provider,
    )
    overlap = json.loads((tmp_path / "radar" / "kr_overlap.json").read_text(encoding="utf-8"))
    rows = [row for row in overlap["rows"] if row["market"] == "KR"]
    assert rows, "교집합 행이 있어야 한다"
    plan = rows[0].get("plan")
    assert plan and plan["avg_entry"] and plan["hard_stop"] and plan["rr_at_avg"]
