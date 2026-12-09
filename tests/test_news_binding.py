"""날짜-촉매 결속 · 주체 결속 · 광범위 창 분리 (설계 §3-4)."""

from datetime import date

from event_radar.collectors.news_future import (
    bind_future_catalyst,
    evaluate_future_catalyst,
    precision_policy,
)

REF = date(2026, 12, 9)
KNOWN = {"에어부산", "아시아나항공", "펄어비스", "대우건설", "SK디스커버리", "HLB바이오스텝"}


def _ok(text, company=""):
    result = evaluate_future_catalyst(text, REF, company=company, known_companies=KNOWN)
    return result["ok"], result


def test_real_catalyst_dates_are_bound():
    for text, company in [
        ("1심 선고기일은 내년 1월 15일이다.", "테스트"),
        ("합병기일 및 합병 등기 예정일은 2027년 3월 2일이다.", "테스트"),
        ("거래 종결 예정일은 내년 2월 15일이다.", "테스트"),
        ("다음달 12일 시공사 선정 총회를 연다.", "테스트"),
    ]:
        ok, result = _ok(text, company)
        assert ok, (text, result.get("reason"))
        assert result["date_binding"]["span"]


def test_maturity_and_promotion_dates_are_not_catalysts():
    for text in [
        "계약 종료일을 2027년 4월 30일로 연장했다.",
        "계약 기간은 오는 2031년 12월 2일까지 5년이다.",
        "12월 13일까지 피자 이벤트를 진행한다.",
        "이달 22일부터 내달 11일까지 홍보관을 운영한다.",
        "개정 자본시장법이 시행되는 이달 9일, 합병기일은 내년 2월 2일이다.",
    ]:
        ok, result = _ok(text, "테스트")
        assert not ok, (text, result.get("date_binding"))


def test_competing_subject_is_rejected():
    ok, result = _ok("에어부산은 내년 2월 3일 합병 승인 주총을 연다.", "아시아나항공")
    assert not ok
    assert "주체" in result["reason"]
    assert result["subject_binding"]["competing"] == ["에어부산"]


def test_same_subject_passes():
    ok, _ = _ok("아시아나항공은 내년 2월 3일 합병 승인 주총을 연다.", "아시아나항공")
    assert ok


def test_bind_returns_none_when_binding_fails():
    assert bind_future_catalyst("12월 13일까지 피자 이벤트를 진행한다.", REF) is None
    bound = bind_future_catalyst("1심 선고기일은 내년 1월 15일이다.", REF, company="테스트")
    assert bound and bound["event_type"] == "COURT_RULING"
    assert bound["confidence"] == "EXPECTED"


def test_precision_policy_separates_broad_windows():
    assert precision_policy("EXACT_DATE") == {"actionable": True, "display_mode": "D_DAY"}
    assert precision_policy("MONTH") == {"actionable": False, "display_mode": "THIS_MONTH"}
    for precision in ("QUARTER", "HALF_YEAR", "YEAR"):
        assert precision_policy(precision)["display_mode"] == "LONG_TERM"
        assert precision_policy(precision)["actionable"] is False
