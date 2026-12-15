"""5% 등급의 PIT(공시일 시점) 계약 — 사후 주가·사후 수익이 점수를 바꾸지 않는다.

2026-12-15 조합 백테스트가 찾은 미래 누수 두 가지를 고정한다:

1. 평단 괴리를 파이프라인 실행일 종가로 채점 → 공시 뒤 주가가 빠진 종목이
   사후에 '고영향'이 됐다. 이제 점수는 공시일 종가(``disclosure_close``)만 본다.
2. 과거 성과에 그 공시 자신의 D+20(``analysis["backtest"]``)을 넣었다. 이제
   같은 보고자의 '공시일 이전에 실현된' 직전 공시 실적만 본다.

같은 공시를 서로 다른 실행일(as_of)에 채점해도 ``impact_score``와
``signal_class``가 같아야 하고, 화면 표시용 값(``current_price`` /
``price_gap_pct``)만 달라져야 한다.
"""

from datetime import date, datetime

import pandas as pd

from event_radar.collectors.dart_five_pct import DartFivePctCollector
from event_radar.export import export_site_data
from event_radar.five_pct_pricing import enrich_five_pct_event
from event_radar.five_pct_rules import evaluate_signal_score
from event_radar.five_pct_signals import classify_five_pct
from event_radar.models import Event


RCEPT = date(2026, 10, 26)
AS_OF_EARLY = date(2026, 11, 2)
AS_OF_LATE = date(2026, 11, 16)
AVG_PRICE = 10_000
DISCLOSURE_CLOSE = 9_800          # 공시일 종가 (PIT 기준)
EARLY_CLOSE = 9_600               # 실행일(11-02) 종가
LATE_CLOSE = 5_000                # 실행일(11-16) 종가 — 공시 뒤 폭락


def _business_days(start: str, end: str) -> list[date]:
    return [d.date() for d in pd.bdate_range(start=start, end=end)]


def _frame(last_close: float) -> pd.DataFrame:
    rows = []
    for day in _business_days("2026-10-12", "2026-11-16"):
        if day < RCEPT:
            close = 10_000
        elif day == RCEPT:
            close = DISCLOSURE_CLOSE
        else:
            close = last_close
        rows.append({
            "date": day, "open": close, "high": close, "low": close,
            "close": close, "adj_close": close, "volume": 1000,
        })
    return pd.DataFrame(rows)


class StubProvider:
    def __init__(self, frame: pd.DataFrame):
        self.frame = frame

    def history(self, ticker: str, start: date, end: date) -> pd.DataFrame:
        frame = self.frame
        return frame[(frame["date"] >= start) & (frame["date"] <= end)].reset_index(drop=True)


def _score_input(**overrides) -> dict:
    base = {
        "market": "KR",
        "rcept_no": "20261026000117",
        "rcept_dt": RCEPT.isoformat(),
        "prev_rcept_dt": None,
        "first_entry_dt": RCEPT.isoformat(),
        "corp_code": "00100000",
        "corp_name": "테스트기업",
        "stock_code": "123456",
        "rpror_nm": "얼라인파트너스자산운용",
        "hold_stock_cnt": "1,500,000",
        "stk_cnt_var": "+500,000",
        "hold_stock_rt": 7.4,
        "stk_rt_var": 2.1,
        "curr_purpose": "경영권 영향",
        "prev_purpose": "단순투자",
        "report_resn": "장내매수",
        "report_nm": "주식등의대량보유상황보고서(일반)",
        "is_new_entry": True,
        "accum_count": 0,
        # 원문 단가(Priority 1) — VWAP 추정과 무관하게 괴리를 만들기 위해 고정.
        "est_avg_price": AVG_PRICE,
        "price_source": "DISCLOSED: 원문 제3부 세부변동내역 가중평균",
        "avg_price_method": "DISCLOSED_PERIOD",
        "current_price": None,
        "ownership_freshness": "CURRENT",
    }
    base.update(overrides)
    return base


def _analysis(score_input: dict) -> dict:
    processed = {
        **score_input,
        "eval": evaluate_signal_score(dict(score_input)),
        "history": [],
    }
    analysis = DartFivePctCollector._analysis_payload(processed)
    return analysis


def _event(analysis: dict, *, event_id: str = "five-pit-1") -> Event:
    return Event(
        event_id=event_id,
        country="KR",
        event_type="5PCT_OWNERSHIP",
        event_name="테스트기업 주식등의대량보유상황보고서(일반)",
        primary_ticker="123456",
        primary_company="테스트기업",
        announced_at=datetime(2026, 10, 26),
        event_date=RCEPT,
        event_time_context="DATE_ONLY",
        status="CONFIRMED",
        source_kind="REGULATOR",
        source_name="DART_5PCT",
        source_url="https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261026000117",
        source_event_uid="20261026000117",
        evidence_text="주식등의대량보유상황보고서(일반) · 대표보고자 얼라인파트너스자산운용",
        ingest_mode="AUTO",
        first_seen_at=datetime(2026, 10, 26),
        last_seen_at=datetime(2026, 10, 26),
        needs_review=False,
        five_pct_analysis=analysis,
    )


def _scored(close: float, as_of: date) -> dict:
    enriched = enrich_five_pct_event(_event(_analysis(_score_input())), StubProvider(_frame(close)), as_of)
    analysis = enriched.five_pct_analysis
    return classify_five_pct(
        analysis, country="KR", company="테스트기업", prior_filings=[]
    ) | {"analysis": analysis}


def test_impact_score_and_grade_survive_a_later_price_crash():
    early = _scored(EARLY_CLOSE, AS_OF_EARLY)
    late = _scored(LATE_CLOSE, AS_OF_LATE)

    # 점수·등급은 그대로 — 공시일 종가만 채점되기 때문.
    assert early["impact_score"] == late["impact_score"]
    assert early["signal_class"] == late["signal_class"]
    gap_points = lambda result: [
        item["points"] for item in result["impact_breakdown"] if item["factor"] == "평단 괴리"
    ][0]
    assert gap_points(early) == gap_points(late)

    # 표시용 값만 실행일에 따라 움직인다.
    assert early["analysis"]["current_price"] == EARLY_CLOSE
    assert late["analysis"]["current_price"] == LATE_CLOSE
    assert early["analysis"]["price_gap_pct"] == -4.0
    assert late["analysis"]["price_gap_pct"] == -50.0
    # PIT 기준가는 두 실행에서 같다.
    assert early["analysis"]["disclosure_close"] == DISCLOSURE_CLOSE
    assert late["analysis"]["disclosure_close"] == DISCLOSURE_CLOSE
    assert early["analysis"]["price_gap_pit_pct"] == -2.0
    assert late["analysis"]["price_gap_pit_pct"] == -2.0


def test_pit_grade_is_the_one_the_backtest_would_measure():
    """-50% 표시 괴리가 옛 산식이었다면 +15점을 더했을 것이다."""
    late = _scored(LATE_CLOSE, AS_OF_LATE)
    gap_entry = [
        item for item in late["impact_breakdown"] if item["factor"] == "평단 괴리"
    ][0]
    # PIT 괴리 -2.0% → +5점(평단 소폭 하회), -50%였다면 +15점.
    assert gap_entry["points"] == 5
    assert gap_entry["note"] == "평단 대비 -2.0%"


def _five_analysis(rcept_dt: str, *, d20: float | None, d20_date: str | None, reporter: str = "얼라인") -> dict:
    analysis = _analysis(_score_input(rcept_dt=rcept_dt, prev_rcept_dt=None))
    analysis["reporter"] = reporter
    analysis["disclosure_close"] = 9_800
    analysis["price_gap_pit_pct"] = -2.0
    analysis["backtest"] = {
        "latest": {"baseDate": rcept_dt, "d20": d20, "d20Date": d20_date},
        "firstEntry": {"baseDate": rcept_dt, "d20": d20, "d20Date": d20_date},
    }
    return analysis


def _export_rows(tmp_path, events: list[Event]) -> dict[str, dict]:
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
        now=datetime(2026, 11, 30, 9, 0),
    )
    import json

    radar = json.loads((tmp_path / "radar" / "kr_five_pct.json").read_text(encoding="utf-8"))
    return {row["event_id"]: row for row in radar["rows"]}


def _five_event(event_id: str, rcept_dt: str, analysis: dict) -> Event:
    event = _event(analysis, event_id=event_id)
    return event.model_copy(update={"event_date": date.fromisoformat(rcept_dt)})


def test_radar_export_scores_only_prior_realized_filings(tmp_path):
    # ① 10-26 공시 — D+20은 11-25에 +12%로 실현.
    earlier = _five_event(
        "five-earlier",
        "2026-10-26",
        _five_analysis("2026-10-26", d20=12.0, d20_date="2026-11-25"),
    )
    # ② 11-28 공시 — 직전 공시(①)의 D+20은 이미 실현 → +10점.
    later = _five_event(
        "five-later",
        "2026-11-28",
        _five_analysis("2026-11-28", d20=40.0, d20_date="2026-12-30"),
    )
    rows = _export_rows(tmp_path, [earlier, later])

    earlier_past = [
        item for item in rows["five-earlier"]["impact_breakdown"] if item["factor"] == "과거 성과"
    ][0]
    later_past = [
        item for item in rows["five-later"]["impact_breakdown"] if item["factor"] == "과거 성과"
    ][0]
    # ①은 직전 이력이 없어 0점 (자기 자신의 D+20 +12%는 쓰지 않는다).
    assert earlier_past["points"] == 0
    assert earlier_past["note"] == "직전 공시 실적 없음"
    # ②는 ①의 실현된 +12%를 받는다 — 그 공시 자신의 +40%는 아직 미래다.
    assert later_past["points"] == 10
    assert later_past["note"] == "직전 공시 1건 D+20 평균 +12.0%"
    assert rows["five-later"]["prior_track_record"] == {"n": 1, "avg_d20": 12.0}
    # 자기가 쓴 사후 수익은 여전히 행의 backtest로만 노출된다(점수 아님).
    assert rows["five-later"]["backtest"]["d20"] == 40.0
