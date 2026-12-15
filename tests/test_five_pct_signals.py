"""5% 신호 등급 게이트·점수 (설계 §3-2)."""

from datetime import date

from event_radar.five_pct_signals import (
    avg_price_method,
    classify_five_pct,
    prior_track_record,
    sort_key,
)


def _analysis(**overrides):
    analysis = {
        "score_input": {
            "rcept_no": "20261201000001",
            "rcept_dt": "2026-12-01",
            "corp_name": "테스트전자",
            "rpror_nm": "얼라인파트너스자산운용",
            "hold_stock_rt": 7.3,
            "stk_rt_var": 1.2,
            "stk_cnt_var": "+110,000",
            "curr_purpose": "경영권 영향",
            "prev_purpose": "단순투자",
            "report_resn": "장내매수에 따른 보유주식수 증가 및 보유목적 변경",
            "is_new_entry": False,
            "report_nm": "주식대량보유보고서",
        },
        "investor_class": "행동주의",
        "investor_type": "ACTIVIST",
        "purpose_current": "경영권 영향",
        "purpose_prev": "단순투자",
        "accumulation_count": 3,
        "freshness": "CURRENT",
        "est_avg_price": 10_000,
        "current_price": 8_600,
        "price_gap_pct": -14.0,
        # PIT(점수 기준) — 공시일 종가와 그 대비 괴리.
        "disclosure_close": 8_600,
        "disclosure_close_date": "2026-12-01",
        "price_gap_pit_pct": -14.0,
        "price_source": "DISCLOSED_CHAINED: 5% 진입 이후 누적 이동평균",
        "avg_price_method": "DISCLOSED_CHAINED",
        "alpha_score": 17,
        "categories": ["ACCUM", "PURPOSE"],
    }
    for key, value in overrides.items():
        if key == "score_input":
            analysis["score_input"].update(value)
        else:
            analysis[key] = value
    return analysis


def test_activist_accumulation_below_average_is_high_impact():
    result = classify_five_pct(_analysis(), country="KR", company="테스트전자")
    assert result["signal_class"] == "HIGH_IMPACT"
    assert result["entry_type"] == "ADD"
    assert result["impact_score"] >= 70
    assert result["avg_price_method"] == "DISCLOSED_CHAINED"
    assert result["avg_price_method_label"] == "누적 평단(5% 진입 이후)"
    # breakdown 합 = impact_score
    assert sum(item["points"] for item in result["impact_breakdown"]) >= result["impact_score"]
    assert result["noise_reason"] is None


def test_passive_filer_is_noise():
    analysis = _analysis(investor_class="패시브/연기금", investor_type="PASSIVE")
    analysis["score_input"]["rpror_nm"] = "국민연금공단"
    result = classify_five_pct(analysis, country="KR", company="테스트전자")
    assert result["signal_class"] == "NOISE"
    assert "패시브" in result["noise_reason"]


def test_etf_subject_is_noise():
    result = classify_five_pct(
        _analysis(), country="US", company="FIRST TRUST EXCHANGE-TRADED FUND IV"
    )
    assert result["signal_class"] == "NOISE"
    assert "ETF" in result["noise_reason"]


def test_cb_reason_is_noise():
    analysis = _analysis()
    analysis["score_input"]["report_resn"] = "전환사채 행사가액 조정"
    analysis["score_input"]["stk_cnt_var"] = "-"
    result = classify_five_pct(analysis, country="KR", company="테스트전자")
    assert result["signal_class"] == "NOISE"
    assert "CB" in result["noise_reason"]


def test_below_five_percent_exit():
    analysis = _analysis()
    analysis["score_input"]["hold_stock_rt"] = 4.2
    analysis["score_input"]["stk_rt_var"] = -1.5
    analysis["score_input"]["stk_cnt_var"] = "-120,000"
    result = classify_five_pct(analysis, country="KR", company="테스트전자")
    assert result["signal_class"] == "EXIT"
    assert result["entry_type"] == "EXIT"


def test_no_accumulation_is_not_displayed_as_signal():
    analysis = _analysis()
    analysis["score_input"]["stk_rt_var"] = 0.0
    analysis["score_input"]["stk_cnt_var"] = "0"
    analysis["accumulation_count"] = 0
    result = classify_five_pct(analysis, country="KR", company="테스트전자")
    assert result["signal_class"] in {"NOISE", "WATCH"}
    assert result["entry_type"] in {"HOLD", "EXIT"}
    if result["signal_class"] == "NOISE":
        assert any(word in result["noise_reason"] for word in ("순매수", "기계적", "내부이체"))


def test_missing_price_caps_class_at_watch():
    analysis = _analysis(
        est_avg_price=None, current_price=None, price_gap_pct=None,
        price_source=None, avg_price_method=None,
    )
    result = classify_five_pct(analysis, country="KR", company="테스트전자")
    assert result["signal_class"] == "WATCH"
    assert any("가격 데이터 없음" in note for note in result["gate_notes"])


def test_sort_key_orders_high_impact_first():
    rows = [
        {"signal_class": "NOISE", "impact_score": 90, "event_id": "a"},
        {"signal_class": "HIGH_IMPACT", "impact_score": 50, "event_id": "b"},
        {"signal_class": "WATCH", "impact_score": 70, "event_id": "c"},
    ]
    assert [row["event_id"] for row in sorted(rows, key=sort_key)] == ["b", "c", "a"]


def test_avg_price_method_from_source_when_method_field_missing():
    analysis = _analysis()
    analysis.pop("avg_price_method")
    analysis["price_source"] = "DERIVED: SEC 13D Item 3 총취득금액($1,000,000)/취득주식수(100,000주)"
    assert avg_price_method(analysis) == "ITEM3_DERIVED"


# ----------------------------------------------------------------------
# PIT — 공시일 이후 주가가 바뀌어도 등급·점수는 바뀌지 않는다
# ----------------------------------------------------------------------
def test_display_price_gap_is_never_scored():
    """표시용 현재가 괴리(price_gap_pct)는 점수에 들어가지 않는다."""
    base = classify_five_pct(_analysis(), country="KR", company="테스트전자")

    # 공시 뒤 주가가 폭락한 상황: 표시 괴리만 -40%로 바뀐다.
    crashed = _analysis(
        current_price=6_000, price_gap_pct=-40.0,
    )
    after = classify_five_pct(crashed, country="KR", company="테스트전자")

    assert after["impact_score"] == base["impact_score"]
    assert after["signal_class"] == base["signal_class"]
    gap_entry = [
        item for item in after["impact_breakdown"] if item["factor"] == "평단 괴리"
    ][0]
    assert gap_entry["points"] == [
        item for item in base["impact_breakdown"] if item["factor"] == "평단 괴리"
    ][0]["points"]


def test_pit_gap_uses_disclosure_close_not_run_day_close():
    # 공시일 종가 8,600(-14%) vs 실행일 12,000(+20%): 점수는 공시일 기준.
    analysis = _analysis(current_price=12_000, price_gap_pct=20.0)
    pit = classify_five_pct(analysis, country="KR", company="테스트전자")
    gap_entry = [
        item for item in pit["impact_breakdown"] if item["factor"] == "평단 괴리"
    ][0]
    assert gap_entry["points"] == 15

    # 공시일 종가가 없으면(미확보) 가격 항목은 0점, 등급은 WATCH로 제한.
    missing = _analysis(disclosure_close=None, price_gap_pit_pct=None)
    result = classify_five_pct(missing, country="KR", company="테스트전자")
    gap_entry = [
        item for item in result["impact_breakdown"] if item["factor"] == "평단 괴리"
    ][0]
    assert gap_entry["points"] == 0
    assert result["signal_class"] == "WATCH"


def _filing(rcept_dt: str, d20, d20_date):
    return {
        "event_id": f"filing-{rcept_dt}",
        "rcept_dt": rcept_dt,
        "d20": d20,
        "d20_date": d20_date,
    }


def test_own_post_hoc_backtest_is_not_scored():
    """그 공시 자신의 사후 D+20(analysis['backtest'])은 과거 성과가 아니다."""
    analysis = _analysis(
        backtest={"latest": {"d20": 25.0}, "firstEntry": {"d20": 25.0}}
    )
    result = classify_five_pct(analysis, country="KR", company="테스트전자")
    past = [item for item in result["impact_breakdown"] if item["factor"] == "과거 성과"][0]
    assert past["points"] == 0
    assert past["note"] == "직전 공시 실적 없음"
    assert result["prior_track_record"] == {"n": 0, "avg_d20": None}


def test_prior_filings_drive_the_track_record_points():
    # 11-10 공시의 D+20은 11-25에 실현됨 → 12-01 공시 시점에 알 수 있던 성과.
    prior = [_filing("2026-11-10", 4.2, "2026-11-25"), _filing("2026-11-20", -2.0, "2026-12-10")]
    result = classify_five_pct(
        _analysis(), country="KR", company="테스트전자", prior_filings=prior
    )
    past = [item for item in result["impact_breakdown"] if item["factor"] == "과거 성과"][0]
    # 11-20 공시의 D+20은 12-10 실현 — 공시일(12-01) 이후라 쓰지 않는다.
    assert result["prior_track_record"] == {"n": 1, "avg_d20": 4.2}
    assert past["points"] == 10
    assert "직전 공시 1건" in past["note"]

    # 직전 공시의 성과가 모두 마이너스면 0점.
    negative = [_filing("2026-11-10", -6.0, "2026-11-25")]
    result = classify_five_pct(
        _analysis(), country="KR", company="테스트전자", prior_filings=negative
    )
    past = [item for item in result["impact_breakdown"] if item["factor"] == "과거 성과"][0]
    assert past["points"] == 0


def test_future_realized_outcome_is_excluded_from_track_record():
    # 공시일(12-01) 이후에 실현된 D+20만 있으면 실적 없음으로 본다(미래 누수 차단).
    future_only = [_filing("2026-11-28", 30.0, "2026-12-20")]
    result = classify_five_pct(
        _analysis(), country="KR", company="테스트전자", prior_filings=future_only
    )
    assert result["prior_track_record"] == {"n": 0, "avg_d20": None}


def test_prior_track_record_rejects_same_day_and_open_horizons():
    same_day = [_filing("2026-12-01", 5.0, "2026-11-20")]
    open_horizon = [_filing("2026-11-10", None, None)]
    assert prior_track_record(same_day, date(2026, 12, 1))["n"] == 0
    assert prior_track_record(open_horizon, date(2026, 12, 1))["n"] == 0
