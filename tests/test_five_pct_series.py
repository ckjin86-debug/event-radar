"""미국 5% 정정 보고의 캐노니컬 시계열 매칭 (2026-12-17).

수집기는 7일 수집창 안에서만 직전 보고를 찾는다. 정정 보고의 직전 보고가
창 밖(또는 이전 실행)에 있으면 증감이 결측으로 남고 `five_pct_signals` 의
게이트가 ‘순매수 없음(0주 변동)’으로 단정해 미국 신호가 전멸했다.
`five_pct_series.apply_sec_series` 는 캐노니컬 시계열에서 직전 보고를 찾아
실제 증감을 복원하고, 직전 보고가 전혀 없으면 0주가 아니라 ‘증감 미상’으로
표시한다.
"""

from __future__ import annotations

from datetime import date, datetime

from event_radar.five_pct_series import apply_sec_series
from event_radar.five_pct_signals import classify_five_pct
from event_radar.models import Event

NOW = datetime(2026, 12, 17, 9, 0, 0)


def _sec_event(
    adsh: str,
    rcept_dt: str,
    *,
    ticker: str = "NEXN",
    cik: str = "0001849396",
    reporter: str = "Mithaq Capital SPC",
    company: str = "Nexxen International Ltd.",
    hold_rt: float = 29.0,
    hold_cnt: str = "16,523,406",
    amend: bool = True,
    extra_analysis: dict | None = None,
    extra_score_input: dict | None = None,
) -> Event:
    report_nm = (
        "SCHEDULE 13D/A (Active Ownership)" if amend
        else "SCHEDULE 13D (Active Ownership)"
    )
    delta_status = "UNKNOWN" if amend else "KNOWN"
    score_input = {
        "market": "US",
        "rcept_no": adsh,
        "rcept_dt": rcept_dt,
        "prev_rcept_dt": None,
        "first_entry_dt": rcept_dt,
        "corp_code": cik,
        "corp_name": company,
        "stock_code": ticker,
        "rpror_nm": reporter,
        "hold_stock_cnt": hold_cnt,
        "stk_cnt_var": "-",
        "hold_stock_rt": hold_rt,
        "stk_rt_var": None if amend else hold_rt,
        "curr_purpose": "경영권 영향",
        "prev_purpose": "경영권 영향",
        "report_resn": "SCHEDULE 13D (amendment) — open market purchase",
        "report_nm": report_nm,
        "is_new_entry": False,
        "accum_count": 0,
        "est_avg_price": None,
        "price_source": None,
        "current_price": None,
        "ownership_freshness": "CURRENT",
        "delta_status": delta_status,
    }
    if extra_score_input:
        score_input.update(extra_score_input)
    analysis = {
        "score_input": score_input,
        "alpha_score": 3,
        "score_breakdown": [],
        "factor_scores": {},
        "investor_class": "일반법인/기타",
        "investor_type": "GENERAL",
        "purpose_prev": "경영권 영향",
        "purpose_current": "경영권 영향",
        "purpose_current_normalized": "경영권 영향 (13D)",
        "accumulation_count": 0,
        "freshness": "CURRENT",
        "category": "PURPOSE",
        "categories": ["PURPOSE"],
        "first_entry_dt": rcept_dt,
        "hold_stock_rt": hold_rt,
        "stk_rt_var": None if amend else hold_rt,
        "stk_cnt_var": "-",
        "reporter": reporter,
        "delta_status": delta_status,
        "history_basis": "NO_PRIOR" if amend else "FIRST_FILING",
        "sec_form": {
            "efst_form": report_nm.split(" (")[0],
            "document_type": report_nm.split(" (")[0],
            "amendment_no": 1 if amend else 0,
            "date_of_event": rcept_dt,
        },
    }
    if extra_analysis:
        analysis.update(extra_analysis)
    return Event(
        event_id=f"US_SEC_13DG_{adsh}",
        country="US",
        event_type="5PCT_OWNERSHIP",
        event_name=f"{company} {report_nm}",
        primary_ticker=ticker,
        primary_company=company,
        announced_at=datetime.strptime(rcept_dt, "%Y-%m-%d"),
        event_date=date.fromisoformat(rcept_dt),
        status="CONFIRMED",
        source_kind="REGULATOR",
        source_name="SEC_13DG",
        source_url=f"https://www.sec.gov/{adsh}",
        source_event_uid=adsh,
        evidence_text=report_nm,
        ingest_mode="AUTO",
        first_seen_at=NOW,
        last_seen_at=NOW,
        five_pct_analysis=analysis,
    )


def test_series_finds_prior_outside_seven_day_window_and_restores_delta():
    """직전 보고가 7일 수집창 밖(42일 전)이어도 캐노니컬 시계열에서 찾아 복원한다."""
    original = _sec_event(
        "0001834600-26-000100", "2026-10-01", amend=False,
        hold_rt=30.2, hold_cnt="17,210,272",
    )
    amendment = _sec_event(
        "0001834600-26-000031", "2026-11-12", amend=True,
        hold_rt=29.0, hold_cnt="16,523,406",
    )
    assert amendment.five_pct_analysis["delta_status"] == "UNKNOWN"

    updated = apply_sec_series([original, amendment])
    analysis = updated[1].five_pct_analysis
    score_input = analysis["score_input"]

    assert analysis["delta_status"] == "KNOWN"
    assert analysis["history_basis"] == "CANONICAL_SERIES"
    assert score_input["delta_status"] == "KNOWN"
    assert score_input["prev_rcept_dt"] == "2026-10-01"
    assert score_input["stk_rt_var"] == -1.2          # 29.0 - 30.2
    assert score_input["stk_cnt_var"] == "-686,866"    # 16,523,406 - 17,210,272
    assert score_input["first_entry_dt"] == "2026-10-01"
    assert analysis["stk_rt_var"] == -1.2
    assert analysis["stk_cnt_var"] == "-686,866"
    # 재채점: 지분 축소(-1.2%p, -686,866주)는 전략 7 감점으로 반영된다.
    assert analysis["factor_scores"]["s7_exit_risk"] < 0
    assert analysis["alpha_score"] != 3
    # 원보고(10-01)는 그대로 — 직전 보고가 없어도 신규 진입 증감은 알 수 있다.
    assert updated[0].five_pct_analysis["delta_status"] == "KNOWN"
    assert updated[0].five_pct_analysis["score_input"]["stk_rt_var"] == 30.2


def test_series_without_any_prior_marks_unknown_not_zero():
    """캐노니컬에도 직전 보고가 없는 최초 관측 정정 — 0주가 아니라 '증감 미상'."""
    amendment = _sec_event("0001834600-26-000031", "2026-11-12", amend=True)
    updated = apply_sec_series([amendment])
    analysis = updated[0].five_pct_analysis
    score_input = analysis["score_input"]

    assert analysis["delta_status"] == "UNKNOWN"
    assert analysis["history_basis"] == "NO_PRIOR"
    assert score_input["delta_status"] == "UNKNOWN"
    assert score_input["stk_rt_var"] is None
    assert score_input["stk_cnt_var"] == "-"
    assert score_input["prev_rcept_dt"] is None

    signal = classify_five_pct(
        analysis, country="US", company="Nexxen International Ltd.",
        reporter="Mithaq Capital SPC",
    )
    assert signal["signal_class"] == "NOISE"
    assert signal["noise_reason"] == "직전 보고 미확인(증감 미상)"
    assert "0주 변동" not in (signal["noise_reason"] or "")
    assert signal["entry_type"] == "HOLD"
    assert signal["buy_flow"]["net_shares"] is None
    assert signal["buy_flow"]["pct_change"] is None


def test_series_ignores_same_day_filings():
    """같은 접수일의 다른 펀드·시리즈 보고를 '직전 보고'로 잘못 잇지 않는다."""
    first = _sec_event(
        "0002052113-26-001176", "2026-12-02", ticker="", cik="0000930667",
        reporter="BlackRock Portfolio Management LLC", hold_rt=76.4,
        hold_cnt="21,423,205",
    )
    second = _sec_event(
        "0002052113-26-001177", "2026-12-02", ticker="", cik="0000930667",
        reporter="BlackRock Portfolio Management LLC", hold_rt=46.9,
        hold_cnt="23,083,486",
    )
    updated = apply_sec_series([first, second])
    for ev in updated:
        analysis = ev.five_pct_analysis
        assert analysis["delta_status"] == "UNKNOWN"
        assert analysis["score_input"]["stk_rt_var"] is None
        assert analysis["score_input"]["stk_cnt_var"] == "-"


def test_series_positive_delta_revives_watch_signal():
    """직전 대비 실제 매수(+1.5%p, +150,000주)가 복원되면 WATCH 신호가 살아난다."""
    prior = _sec_event(
        "0001493152-26-050001", "2026-11-01", ticker="TEST", cik="0001111111",
        reporter="ALPHA FUND LP", company="TEST CORP",
        amend=False, hold_rt=10.0, hold_cnt="1,000,000",
    )
    current = _sec_event(
        "0001493152-26-050002", "2026-12-01", ticker="TEST", cik="0001111111",
        reporter="ALPHA FUND LP", company="TEST CORP",
        amend=True, hold_rt=11.5, hold_cnt="1,150,000",
        extra_analysis={
            "est_avg_price": 10.0,
            "price_source": "DISCLOSED_PERIOD: 원문 이번 보고 단가",
            "avg_price_method": "DISCLOSED_PERIOD",
            "disclosure_close": 8.5,
            "price_gap_pit_pct": -15.0,
        },
        extra_score_input={"est_avg_price": 10.0, "price_source": "DISCLOSED_PERIOD: 원문 이번 보고 단가"},
    )

    before = classify_five_pct(
        current.five_pct_analysis, country="US", company="TEST CORP", reporter="ALPHA FUND LP",
    )
    assert before["signal_class"] == "NOISE"
    assert before["noise_reason"] == "직전 보고 미확인(증감 미상)"

    updated = apply_sec_series([prior, current])[1].five_pct_analysis
    assert updated["score_input"]["stk_rt_var"] == 1.5
    assert updated["score_input"]["stk_cnt_var"] == "+150,000"

    after = classify_five_pct(
        updated, country="US", company="TEST CORP", reporter="ALPHA FUND LP",
    )
    assert after["signal_class"] == "WATCH"
    assert after["noise_reason"] is None
    assert after["entry_type"] == "ADD"
    assert after["buy_flow"]["net_shares"] == 150_000
    assert after["buy_flow"]["pct_change"] == 1.5


def test_known_zero_delta_is_not_labeled_unknown():
    """직전 보고를 확인했는데 변동이 없으면 '증감 미상'과 구분해 0주 변동으로 남긴다."""
    prior = _sec_event(
        "0001493152-26-050010", "2026-11-01", amend=False,
        hold_rt=6.0, hold_cnt="500,000",
    )
    unchanged = _sec_event(
        "0001493152-26-050011", "2026-12-01", amend=True,
        hold_rt=6.0, hold_cnt="500,000",
    )
    updated = apply_sec_series([prior, unchanged])[1].five_pct_analysis
    assert updated["delta_status"] == "KNOWN"
    assert updated["score_input"]["stk_rt_var"] == 0.0
    assert updated["score_input"]["stk_cnt_var"] == "+0"

    signal = classify_five_pct(updated, country="US", company="Nexxen International Ltd.")
    assert signal["signal_class"] == "NOISE"
    assert signal["noise_reason"] != "직전 보고 미확인(증감 미상)"
    assert signal["noise_reason"] in {"순매수 없음(0주 변동)", "기계적 변동·내부이체"}

    # 주식수는 못 읽었지만 지분율 변동이 0으로 확인된 경우 → '순매수 없음(0주 변동)'.
    prior_no_cnt = _sec_event(
        "0001493152-26-050012", "2026-11-01", amend=False,
        hold_rt=6.0, hold_cnt="-",
    )
    flat_no_cnt = _sec_event(
        "0001493152-26-050013", "2026-12-01", amend=True,
        hold_rt=6.0, hold_cnt="-",
    )
    updated2 = apply_sec_series([prior_no_cnt, flat_no_cnt])[1].five_pct_analysis
    assert updated2["delta_status"] == "KNOWN"
    assert updated2["score_input"]["stk_rt_var"] == 0.0
    assert updated2["score_input"]["stk_cnt_var"] == "-"
    signal2 = classify_five_pct(updated2, country="US", company="Nexxen International Ltd.")
    assert signal2["signal_class"] == "NOISE"
    assert signal2["noise_reason"] == "순매수 없음(0주 변동)"


def test_series_is_idempotent_and_leaves_other_events_untouched():
    original = _sec_event("0001834600-26-000100", "2026-10-01", amend=False, hold_rt=30.2, hold_cnt="17,210,272")
    amendment = _sec_event("0001834600-26-000031", "2026-11-12", amend=True, hold_rt=29.0, hold_cnt="16,523,406")
    kr = Event(
        event_id="KR_DART_5PCT_20261101000001",
        country="KR",
        event_type="5PCT_OWNERSHIP",
        event_name="테스트전자 주식등의대량보유상황보고서",
        primary_ticker="123456",
        primary_company="테스트전자",
        announced_at=NOW,
        event_date=date(2026, 11, 1),
        source_name="DART_5PCT",
        first_seen_at=NOW,
        last_seen_at=NOW,
        five_pct_analysis={"score_input": {"stk_rt_var": 1.2, "stk_cnt_var": "+10,000"}},
    )
    once = apply_sec_series([original, amendment, kr])
    twice = apply_sec_series(once)

    assert once[1].five_pct_analysis == twice[1].five_pct_analysis
    assert once[2].five_pct_analysis == kr.five_pct_analysis
    assert once[0].five_pct_analysis["score_input"]["stk_rt_var"] == 30.2
