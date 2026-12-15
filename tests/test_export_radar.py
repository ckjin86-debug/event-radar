"""radar/*.json 계약 — 시장 분리·상한 제거·결속 규칙·교집합."""

import json
from datetime import date, datetime, timedelta

from event_radar.export import export_site_data
from event_radar.models import Event, EventSecurity
from event_radar.radar_export import build_overlap_rows


NOW = datetime(2026, 12, 10, 9, 0, 0)


def _event(event_id, event_type, *, country="KR", source="DART_5PCT",
           event_date=date(2026, 12, 3), company=" 테스트전자", ticker="123456",
           evidence="주식등의대량보유상황보고서", analysis=None,
           date_precision="EXACT_DATE"):
    ev = Event(
        event_id=event_id,
        country=country,
        event_type=event_type,
        event_name=f"{company} {event_type}",
        primary_ticker=ticker,
        primary_company=company,
        announced_at=NOW,
        event_date=event_date,
        date_precision=date_precision,
        window_start=event_date,
        window_end=event_date,
        status="CONFIRMED",
        source_kind="REGULATOR",
        source_name=source,
        source_url="https://example.com",
        source_event_uid=event_id,
        evidence_text=evidence,
        ingest_mode="AUTO",
        first_seen_at=NOW,
        last_seen_at=NOW,
    )
    if analysis is not None:
        ev.five_pct_analysis = analysis
    return ev


def _five_analysis(**overrides):
    analysis = {
        "score_input": {
            "rcept_no": "20261203000001",
            "rcept_dt": "2026-12-03",
            "corp_name": "테스트전자",
            "rpror_nm": "얼라인파트너스자산운용",
            "hold_stock_rt": 7.3,
            "stk_rt_var": 1.2,
            "stk_cnt_var": "+110,000",
            "curr_purpose": "경영권 영향",
            "prev_purpose": "단순투자",
            "report_resn": "장내매수에 따른 보유주식수 증가",
            "is_new_entry": False,
        },
        "investor_class": "행동주의",
        "investor_type": "ACTIVIST",
        "accumulation_count": 3,
        "freshness": "CURRENT",
        "est_avg_price": 10_000,
        "current_price": 8_600,
        "price_gap_pct": -14.0,
        # PIT(점수 기준) — 공시일 종가와 그 대비 괴리.
        "disclosure_close": 8_600,
        "disclosure_close_date": "2026-12-03",
        "price_gap_pit_pct": -14.0,
        "price_source": "DISCLOSED_CHAINED: 5% 진입 이후 누적 이동평균",
        "avg_price_method": "DISCLOSED_CHAINED",
        "avg_price_shares": 550_000,
        "avg_price_window": {"start": "2026-09-02", "end": "2026-11-25"},
        "alpha_score": 17,
        "reporter": "얼라인파트너스자산운용",
    }
    analysis.update(overrides)
    return analysis


def _export(tmp_path, events, securities=None):
    export_site_data(
        events=events,
        revisions=[],
        event_securities=securities or {},
        event_scores={},
        event_returns_df=None,
        strategy_results={},
        backtest_summaries={},
        output_dir=tmp_path,
        collector_status={},
        now=NOW,
    )
    radar = tmp_path / "radar"
    return {
        name: json.loads((radar / name).read_text(encoding="utf-8"))
        for name in (
            "kr_five_pct.json", "us_five_pct.json", "kr_schedule.json",
            "us_schedule.json", "kr_overlap.json", "us_overlap.json", "meta.json",
        )
    }


def test_five_pct_rows_are_split_by_market_without_cap(tmp_path):
    events = [
        _event(f"kr-five-{i}", "5PCT_OWNERSHIP", company=f"테스트전자{i}",
               analysis=_five_analysis())
        for i in range(305)
    ]
    events.append(_event("us-five-1", "5PCT_OWNERSHIP", country="US",
                         source="SEC_13DG", company="ACME CORP", ticker="ACME",
                         analysis=_five_analysis(price_source="DERIVED: Item 3",
                                                 avg_price_method="ITEM3_DERIVED")))
    data = _export(tmp_path, events)

    assert data["kr_five_pct.json"]["counts"]["total"] == 305  # 상한 300 없음
    assert data["us_five_pct.json"]["counts"]["total"] == 1
    assert len(data["kr_five_pct.json"]["rows"]) == 305
    row = data["kr_five_pct.json"]["rows"][0]
    assert row["signal_class"] == "HIGH_IMPACT"
    assert row["avg_price_method"] == "DISCLOSED_CHAINED"
    assert row["avg_price_shares"] == 550_000
    assert row["impact_score"] >= row["impact_score"]  # 값이 존재
    assert data["us_five_pct.json"]["rows"][0]["avg_price_method"] == "ITEM3_DERIVED"
    # 기존 300건 상한 파일도 더 이상 잘리지 않는다.
    five = json.loads((tmp_path / "five_pct.json").read_text(encoding="utf-8"))
    assert len(five) == 306


def test_schedule_binding_rejects_maturity_and_keeps_real_catalyst(tmp_path):
    maturity = _event(
        "news-maturity", "M_AND_A", country="KR", source="NEWS_FUTURE",
        event_date=date(2026, 12, 20), ticker="123456",
        evidence="합병 계약 종료일을 2027년 4월 30일로 연장했다.",
    )
    real = _event(
        "news-real", "M_AND_A", country="KR", source="NEWS_FUTURE",
        event_date=date(2027, 2, 15), ticker="123456",
        evidence="거래 종결 예정일은 내년 2월 15일이다.",
    )
    broad = _event(
        "news-broad", "M_AND_A", country="KR", source="NEWS_FUTURE",
        event_date=date(2027, 1, 1), date_precision="YEAR",
        ticker="123456", evidence="내년 중 합병을 완료할 예정이다.",
    )
    data = _export(tmp_path, [maturity, real, broad])
    rows = {row["event_id"]: row for row in data["kr_schedule.json"]["rows"]}

    assert "news-maturity" not in rows
    assert rows["news-real"]["actionable"] is True
    assert rows["news-real"]["display_mode"] == "D_DAY"
    assert rows["news-real"]["date_binding"]["predicate"]
    assert rows["news-broad"]["actionable"] is False
    assert rows["news-broad"]["display_mode"] == "LONG_TERM"
    assert data["meta.json"]["news_filter"]["news_rejected"] >= 1


def test_overlap_joimes_five_pct_holding_with_catalyst():
    five = [{
        "event_id": "five-1", "market": "KR", "ticker": "123456",
        "company": "테스트전자", "signal_class": "HIGH_IMPACT", "impact_score": 80,
        "avg_price": 10_000, "avg_price_method_label": "누적 평단(5% 진입 이후)",
        "current_price": 8_600, "price_gap_pct": -14.0, "source_url": "u",
    }]
    schedule = [{
        "event_id": "sched-1", "market": "KR", "ticker": "123456",
        "company": "테스트전자", "catalyst_class": "CLINICAL_RESULT",
        "event_name": "임상 3상 톱라인", "window_start": "2026-12-18",
        "d_day": 8, "impact_score": 82, "actionable": True,
        "display_mode": "D_DAY", "confidence": "EXPECTED",
        "date_binding": {"clause": "12월 18일 톱라인 발표 예정"}, "source_url": "s",
    }, {
        "event_id": "sched-far", "market": "KR", "ticker": "123456",
        "company": "테스트전자", "catalyst_class": "CAPEX",
        "window_start": "2027-06-01", "d_day": 170, "impact_score": 40,
        "actionable": False, "display_mode": "LONG_TERM",
        "confidence": "EXPECTED", "date_binding": {},
    }]
    overlaps = build_overlap_rows(five, schedule)
    assert len(overlaps) == 1
    assert overlaps[0]["catalyst_d_day"] == 8
    assert five[0]["next_catalyst"]["event_id"] == "sched-1"


def test_radar_payload_has_disclaimer_and_counts(tmp_path):
    data = _export(tmp_path, [_event("kr-five-1", "5PCT_OWNERSHIP",
                                     analysis=_five_analysis())])
    meta = data["meta.json"]
    assert "추천이 아니" in meta["disclaimer"]
    assert meta["markets"]["KR"]["five_pct"]["high_impact"] == 1


def _schedule_event(event_id, *, ticker="123456", days_ahead=5, event_type="CLINICAL_RESULT",
                    source="CT_GOV", precision="EXACT_DATE"):
    when = date(2026, 12, 10) + timedelta(days=days_ahead)
    return _event(
        event_id, event_type, source=source, event_date=when,
        company="테스트바이오", ticker=ticker, date_precision=precision,
        evidence="임상 3상 결과 발표",
    )


def _schedule_rows(events, *, provider=None, today=date(2026, 12, 10)):
    from event_radar.radar_export import build_schedule_rows

    securities = {ev.event_id: [EventSecurity(
        event_id=ev.event_id, ticker=ev.primary_ticker, relation_grade="A",
        relation_score=90, relation_type="DIRECT", evidence_text="공식 일정",
    )] for ev in events}
    return build_schedule_rows(
        events, securities, today, stats={}, leading_provider=provider
    )


def test_schedule_row_carries_leading_material_bonus():
    """수급이 확인된 종목은 impact_score에 선행 재료 가점이 더해진다."""
    from event_radar.leading_catalyst import leading_material

    base_rows = _schedule_rows([_schedule_event("e1")])
    boosted = _schedule_rows([_schedule_event("e1")], provider=lambda ticker: {
        "candles": None,
        "recent": [
            {"event_type": "SHARE_CANCELLATION", "label": "자기주식소각결정", "days_ago": 2},
            {"event_type": "CONTRACT", "label": "단일판매·공급계약", "days_ago": 4},
        ],
    })
    assert base_rows[0]["leading"] is None
    assert boosted[0]["leading"]["points"] > 0
    assert boosted[0]["impact_score"] > base_rows[0]["impact_score"]
    factors = [item["factor"] for item in boosted[0]["impact_breakdown"]]
    assert "선행 재료(수급·임박도)" in factors
    # 구체 근거가 같이 남는다
    assert any("최근 30일 공시" in signal for signal in boosted[0]["leading"]["signals"])


def test_schedule_row_leading_provider_failure_is_graceful():
    def boom(ticker):
        raise RuntimeError("price down")

    rows = _schedule_rows([_schedule_event("e1")], provider=boom)
    assert rows and rows[0]["leading"] is None


def test_vague_precision_lowers_impact_score():
    """'내년 상반기' 같은 추정 일정은 같은 촉매라도 점수가 낮다."""
    exact = _schedule_rows([_schedule_event("e1", precision="EXACT_DATE")])[0]
    half = _schedule_rows([_schedule_event("e1", precision="HALF_YEAR")])[0]
    assert exact["impact_score"] > half["impact_score"]
    assert any(item["factor"] == "날짜 정밀도" for item in half["impact_breakdown"])
