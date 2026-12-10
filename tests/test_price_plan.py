"""진입가·손절가·목표가 계산기 — bb-invest 실측값 회귀 + 게이트."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest

from event_radar.price_plan import (
    build_price_plan,
    decide_action,
    level_step,
    load_config,
    plan_summary,
)

FIXTURE = Path(__file__).parent / "fixtures" / "prices" / "001450.csv"


def _fixture_frame() -> pd.DataFrame:
    return pd.read_csv(FIXTURE)


def _synthetic(closes: list[float], *, start: date = date(2025, 1, 1)) -> pd.DataFrame:
    rows = []
    day = start
    for index, close in enumerate(closes):
        high = close * 1.02
        low = close * 0.98
        rows.append({
            "date": day + timedelta(days=index),
            "open": close,
            "high": high,
            "low": low,
            "close": close,
            "adj_close": close,
            "volume": 1000 + index,
        })
    return pd.DataFrame(rows)


def test_hyundai_matches_bb_invest_reference():
    """P1 검증 — 001450 계획이 bb-invest 산출과 ±1% 안에서 일치."""

    result = build_price_plan(_fixture_frame(), ticker="001450", market="KR", as_of=date(2026, 12, 10))
    plan = result.plan
    assert plan is not None, result.reason

    assert [entry["price"] for entry in plan["entries"]] == [37100, 36500]
    assert plan["avg_entry"] == 36800
    assert plan["chase_limit"] == 37300
    assert plan["soft_stop"] == 36000
    assert plan["hard_stop"] == 35000
    targets = {item["level"]: item["price"] for item in plan["targets"]}
    assert targets["T1"] == 39600
    assert targets["BASE"] == 42000
    assert plan["rr"]["at_avg"] == pytest.approx(2.89, abs=0.01)
    assert plan["rr"]["at_price"] == pytest.approx(0.63, abs=0.01)
    assert plan["rr"]["at_chase"] == pytest.approx(2.04, abs=0.02)
    assert plan["action"] == "WAIT"
    assert plan["setup"] == "PULLBACK"
    assert plan["entry_score"] == pytest.approx(48, abs=5)
    assert plan["atr14"] == pytest.approx(1514.29, rel=0.01)
    assert plan["price"] == 39300
    assert plan["holding"] == {"base": 10, "max": 20}


def test_plan_is_deterministic():
    first = build_price_plan(_fixture_frame(), ticker="001450").plan
    second = build_price_plan(_fixture_frame(), ticker="001450").plan
    assert first == second


def test_plan_carries_evidence_and_warnings():
    plan = build_price_plan(_fixture_frame(), ticker="001450").plan
    assert plan["warnings"]
    assert any("이벤트는 타이밍 근거일 뿐" in warning for warning in plan["warnings"])
    assert plan["fundamental_stop"] is None
    assert all(entry.get("basis") for entry in plan["entries"])
    assert plan["score_breakdown"] and sum(item["max"] for item in plan["score_breakdown"]) == 100


def test_short_history_returns_no_plan():
    frame = _synthetic([100 + index for index in range(10)])
    result = build_price_plan(frame, ticker="TEST")
    assert result.plan is None
    assert "이력" in (result.reason or "")


def test_missing_price_frame_returns_no_plan():
    result = build_price_plan(pd.DataFrame(), ticker="TEST")
    assert result.plan is None
    assert result.reason


def test_no_overhead_resistance_returns_no_plan():
    # 계속 상승만 하는 계열 — 현재가 위에 저항 근거가 없다(2근거 중첩 불가).
    closes = [100 * (1.01 ** index) for index in range(80)]
    result = build_price_plan(_synthetic(closes), ticker="TEST")
    assert result.plan is None
    assert "목표" in (result.reason or "")


def test_single_support_gate_is_wait():
    """지지 근거가 1개뿐이면 2근거 중첩 원칙으로 WAIT."""

    action, basis = decide_action(
        price=100, chase_limit=120, hard_stop=80, rr_at_avg=3.0,
        support_count=1, first_entry=95,
    )
    assert action == "WAIT"
    assert "1개" in basis


def test_price_above_chase_is_wait():
    action, _ = decide_action(
        price=130, chase_limit=120, hard_stop=80, rr_at_avg=3.0,
        support_count=2, first_entry=95,
    )
    assert action == "WAIT"


def test_rr_below_one_is_pass():
    action, _ = decide_action(
        price=100, chase_limit=120, hard_stop=80, rr_at_avg=0.8,
        support_count=2, first_entry=95,
    )
    assert action == "PASS"


def test_price_below_hard_stop_is_pass():
    action, _ = decide_action(
        price=70, chase_limit=120, hard_stop=80, rr_at_avg=3.0,
        support_count=2, first_entry=95,
    )
    assert action == "PASS"


def test_buy_actions():
    assert decide_action(price=95, chase_limit=120, hard_stop=80, rr_at_avg=3.0,
                         support_count=2, first_entry=95)[0] == "BUY_NOW"
    assert decide_action(price=110, chase_limit=120, hard_stop=80, rr_at_avg=3.0,
                         support_count=2, first_entry=95)[0] == "BUY_ON_PULLBACK"
    assert decide_action(price=125, chase_limit=130, hard_stop=80, rr_at_avg=3.0,
                         support_count=2, first_entry=95, t1=120)[0] == "BUY_ON_BREAKOUT"


def test_level_step_per_market():
    config = load_config()
    assert level_step(config, "KR") == 100
    assert level_step(config, "US") == 0.01


def test_plan_summary_line():
    plan = build_price_plan(_fixture_frame(), ticker="001450").plan
    summary = plan_summary(plan)
    assert "WAIT" in summary and "진입" in summary


def test_event_day_only_touches_score():
    """이벤트는 타이밍 근거일 뿐 — 촉매 D-Day가 가격을 바꾸지 않는다."""

    without = build_price_plan(_fixture_frame(), ticker="001450", catalyst_d_day=None).plan
    near = build_price_plan(_fixture_frame(), ticker="001450", catalyst_d_day=9).plan
    for key in ("entries", "avg_entry", "chase_limit", "soft_stop", "hard_stop", "targets", "rr"):
        assert without[key] == near[key]
    assert near["entry_score"] >= without["entry_score"]
