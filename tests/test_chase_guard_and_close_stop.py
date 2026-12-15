"""추격 차단·종가 손절·눌림 게이트 — 2026-12-15 백테스트로 반영한 규칙.

`scripts/backtest_price_plan.py --compare`가 근거다(계획 84건, D+20).
"""

from __future__ import annotations

import importlib.util
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest

from event_radar.indicators import compute_indicators
from event_radar.price_plan import (
    _chase_guard,
    _pullback_plan,
    build_price_plan,
    load_config,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).parent / "fixtures" / "prices" / "001450.csv"


# ── frames ────────────────────────────────────────────────────
def _candles(closes: list[float], volumes: list[float] | None = None) -> list[dict]:
    start = date(2025, 1, 1)
    rows = []
    for index, close in enumerate(closes):
        volume = volumes[index] if volumes else 1000
        rows.append({
            "date": start + timedelta(days=index),
            "open": close,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "adj_close": close,
            "volume": volume,
        })
    return rows


def _hot_frame() -> list[dict]:
    """70일 횡보 뒤 5일 +10% — 공시 전 단기 급등."""
    closes = [1000.0] * 70 + [1020.0, 1040.0, 1060.0, 1080.0, 1100.0]
    return _candles(closes)


def _hot_frame_off_high(off_pct: float) -> list[dict]:
    """5일 급등(고점 +10%) 뒤 마지막 날 고점 대비 off_pct% 자리(거래대금 6배)."""

    base = 1000.0
    peak = base * 1.10
    closes = [base] * 70 + [peak * 0.94, peak * 0.96, peak * 0.98, peak]
    closes.append(peak * (1 + off_pct / 100))
    volumes = [200_000.0] * len(closes)
    for index in range(len(closes) - 5, len(closes)):
        volumes[index] = 1_200_000.0
    return _candles(closes, volumes)


# ── 추격 차단 ─────────────────────────────────────────────────
def test_hot_frame_is_blocked_without_catalyst():
    candles = _hot_frame()
    indicators = compute_indicators(candles)
    guard = _chase_guard(candles, indicators, load_config())

    assert guard["hot"] is True
    assert guard["blocked"] is True
    assert guard["exempt"] is None
    assert any("5일" in item for item in guard["limits"])
    assert "추격 금지" in (guard["basis"] or "")


def test_catalyst_exempts_hot_frame():
    """수급+일정 교집합은 추격으로 보지 않는다."""

    candles = _hot_frame()
    indicators = compute_indicators(candles)
    guard = _chase_guard(candles, indicators, load_config(), catalyst_d_day=7)

    assert guard["hot"] is True
    assert guard["blocked"] is False
    assert "일정 촉매" in (guard["exempt"] or "")


def test_turnover_and_pullback_exempts_hot_frame():
    """거래대금 5배 + 고점 대비 2~6% 눌림은 예외(선행 수급 동반 눌림)."""

    candles = _hot_frame_off_high(-2.0)
    indicators = compute_indicators(candles)
    guard = _chase_guard(candles, indicators, load_config())

    assert guard["blocked"] is False
    assert "눌림" in (guard["exempt"] or "")
    assert guard["turnover_ratio"] >= 1.2


def test_at_high_pullback_exception_does_not_apply():
    """고점 바로 아래(0%)는 추격 — 눌림 예외에서 빠진다."""

    candles = _hot_frame_off_high(0.0)
    indicators = compute_indicators(candles)
    guard = _chase_guard(candles, indicators, load_config())

    assert guard["blocked"] is True


def test_guard_disabled_by_config():
    candles = _hot_frame()
    indicators = compute_indicators(candles)
    config = load_config()
    config["chase_guard"]["enabled"] = False
    guard = _chase_guard(candles, indicators, config)

    assert guard["hot"] is True
    assert guard["blocked"] is False


def test_guard_demotes_buy_now_action(monkeypatch):
    """게이트를 통과한 '지금 매수'도 과열이면 WAIT으로 내린다."""

    import event_radar.price_plan as module

    frame = pd.read_csv(FIXTURE)
    config = load_config()
    config["chase_guard"].update({
        "runup_5d_pct": -999, "runup_20d_pct": -999, "ma20_gap_pct": -999,
    })
    monkeypatch.setattr(module, "decide_action", lambda **_: ("BUY_NOW", "test"))

    plan = build_price_plan(frame, ticker="001450", as_of=date(2026, 12, 10),
                            config=config).plan
    assert plan is not None
    assert plan["action"] == "WAIT"
    assert "추격 금지" in plan["action_basis"]
    assert plan["chase_guard"]["blocked"] is True


def test_catalyst_keeps_buy_now(monkeypatch):
    import event_radar.price_plan as module

    frame = pd.read_csv(FIXTURE)
    config = load_config()
    config["chase_guard"].update({
        "runup_5d_pct": -999, "runup_20d_pct": -999, "ma20_gap_pct": -999,
    })
    monkeypatch.setattr(module, "decide_action", lambda **_: ("BUY_NOW", "test"))

    plan = build_price_plan(frame, ticker="001450", as_of=date(2026, 12, 10),
                            config=config, catalyst_d_day=10).plan
    assert plan is not None
    assert plan["action"] == "BUY_NOW"
    assert plan["chase_guard"]["exempt"]


def test_pullback_action_is_not_demoted(monkeypatch):
    """눌림 지정가는 추격이 아니라 대기 주문이라 유지한다."""

    import event_radar.price_plan as module

    frame = pd.read_csv(FIXTURE)
    config = load_config()
    config["chase_guard"].update({
        "runup_5d_pct": -999, "runup_20d_pct": -999, "ma20_gap_pct": -999,
    })
    monkeypatch.setattr(module, "decide_action", lambda **_: ("BUY_ON_PULLBACK", "test"))

    plan = build_price_plan(frame, ticker="001450", as_of=date(2026, 12, 10),
                            config=config).plan
    assert plan is not None
    assert plan["action"] == "BUY_ON_PULLBACK"
    assert plan["chase_guard"]["blocked"] is True


# ── 눌림 게이트: require_above_ma20 ───────────────────────────
def test_pullback_gate_honors_require_above_ma20():
    """설정을 끄면(기본) MA20 아래 눌림도 지정가 대기로 인정한다."""

    config = load_config()
    assert config["pullback"]["require_above_ma20"] is False

    plan = _pullback_plan(
        price=100.0, chase_limit=95.0, hard_stop=80.0, base_price=120.0,
        first_entry=101.0, atr_value=3.0, ma20=110.0, config=config,
    )
    assert plan is not None
    assert plan["trend_ok"] is True and plan["trend_note"] is None

    config["pullback"]["require_above_ma20"] = True
    plan = _pullback_plan(
        price=100.0, chase_limit=95.0, hard_stop=80.0, base_price=120.0,
        first_entry=101.0, atr_value=3.0, ma20=110.0, config=config,
    )
    assert plan is not None
    assert plan["trend_ok"] is False
    assert "MA20" in plan["trend_note"]


# ── 종가 손절 ─────────────────────────────────────────────────
def _load_backtest_module():
    import sys

    path = ROOT / "scripts" / "backtest_price_plan.py"
    name = "_bt_price_plan"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def test_close_stop_ignores_intraday_wick():
    bt = _load_backtest_module()
    forward = [
        {"open": 100.0, "high": 101.0, "low": 94.0, "close": 99.0},
        {"open": 99.0, "high": 100.0, "low": 96.0, "close": 97.0},
    ]
    intrabar = bt._hold_trade(forward, 100.0, 95.0, 20, policy={"mode": "intrabar"})
    assert intrabar["exit"] == "STOP" and intrabar["return_pct"] == pytest.approx(-5.0)
    assert intrabar["touched"] is True

    closed = bt._hold_trade(forward, 100.0, 95.0, 20, policy={"mode": "close"})
    assert closed["exit"] == "TIME" and closed["return_pct"] == pytest.approx(-3.0)
    assert closed["touched"] is True and closed["close_broke"] is False


def test_close_stop_exits_on_close_break():
    bt = _load_backtest_module()
    forward = [
        {"open": 100.0, "high": 100.0, "low": 97.0, "close": 98.0},
        {"open": 97.0, "high": 97.0, "low": 92.0, "close": 93.0},
    ]
    closed = bt._hold_trade(forward, 100.0, 95.0, 20, policy={"mode": "close"})
    assert closed["exit"] == "STOP"
    assert closed["judge"] == "close"
    assert closed["return_pct"] == pytest.approx(-7.0)


def test_close_stop_tail_guard_cuts_gap():
    """종가 확인 모드라도 저가가 손절선 -1ATR 아래면 장중에 자른다."""

    bt = _load_backtest_module()
    forward = [
        {"open": 92.0, "high": 92.0, "low": 88.0, "close": 89.0},
    ]
    closed = bt._hold_trade(forward, 100.0, 95.0, 20,
                            policy={"mode": "close", "tail_atr": 1.0}, atr=3.0)
    assert closed["exit"] == "STOP"
    assert closed["judge"] == "tail"


def test_stop_policy_from_config():
    bt = _load_backtest_module()
    config = load_config()
    policy = bt.stop_policy_from_config(config)
    assert policy == {"mode": "close", "tail_atr": 1.0}
