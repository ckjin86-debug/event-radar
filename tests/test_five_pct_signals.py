"""5% 신호 등급 게이트·점수 (설계 §3-2)."""

from event_radar.five_pct_signals import (
    avg_price_method,
    classify_five_pct,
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
