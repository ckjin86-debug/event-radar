"""자사주 취득결정 × 20일선 눌림 트랙 — 2026-12-17 백테스트 §6.1~§6.3.

검증하는 계약:
* 4단계 판정(눌림 진입 / 관찰 / 추격 금지 / 대상 아님)의 경계값,
* 20일 **중위** 거래대금(평균이 아님), 3억/30억 기준,
* 손절 ``min(10일 스윙저점, 진입가 − 2.5×ATR14)``·하한 −15%, 목표 60일 고점(+12% 대체)·+10% 분할,
* 공시일 기준 판정(미래 봉 차단),
* 수급은 진입 신호가 아니라 회피 필터·동반 배지,
* ``price_plan`` / ``radar_export`` / ``export_site_data`` 연결.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pandas as pd

from event_radar import buyback_rules as bb
from event_radar.models import Event, EventSecurity
from event_radar.price_plan import _apply_buyback_track, build_price_plan
from event_radar.setup_features import median_turnover
from event_radar.radar_export import (
    build_buyback_map,
    build_schedule_rows,
    compact_buyback,
    export_radar_data,
)

END = date(2026, 12, 17)
NOW = datetime(2026, 12, 18, 8, 30, 0)


def _candles(
    closes: list[float],
    *,
    volumes: list[float] | None = None,
    highs: list[float] | None = None,
    lows: list[float] | None = None,
    end: date = END,
) -> list[dict]:
    volumes = volumes or [60_000.0] * len(closes)
    rows = []
    for index, close in enumerate(closes):
        high = highs[index] if highs else close * 1.01
        low = lows[index] if lows else close * 0.99
        rows.append({
            "date": end - timedelta(days=len(closes) - 1 - index),
            "open": close,
            "high": high,
            "low": low,
            "close": close,
            "volume": volumes[index],
        })
    return rows


def _flat_then_pullback(volume: float = 60_000.0) -> list[dict]:
    """20일선 아래로 5% 눌린 일봉.

    마지막 5봉만 9,400원이므로 20봉 중위 거래대금은 10,000원 구간(15봉)의
    6.0억이다 — 중위값이라 하루 이틀 급락에 흔들리지 않는다.
    """
    closes = [10_000.0] * 45 + [9_400.0] * 5
    return _candles(closes, volumes=[volume] * 50)


# ── 4단계 판정 ────────────────────────────────────────────────
def test_pullback_below_ma20_with_liquidity_is_buy_ready():
    plan = bb.judge_buyback(_flat_then_pullback(), cutoff=END, today=END, market="KR")
    assert plan is not None
    assert plan.stage == bb.BUY_READY
    assert plan.label == "눌림 진입"
    assert plan.allowed is True
    assert plan.ma20_gap_pct < 0
    # 20봉 중 15봉이 10,000 × 60,000 = 6.0억 (중위값) → 3억↑, 30억 미만
    assert plan.turnover_20d_median == 600_000_000
    assert plan.liquidity == "OK"
    assert any("눌림" in reason for reason in plan.reasons)


def test_below_ma20_but_illiquid_is_watch():
    plan = bb.judge_buyback(_flat_then_pullback(volume=1_000.0), cutoff=END, today=END)
    assert plan.stage == bb.WATCH
    assert plan.allowed is False
    assert plan.liquidity == "RISK"
    assert any("3억" in reason for reason in plan.reasons)


def test_chase_ban_when_filing_close_is_5pct_above_ma20():
    closes = [10_000.0] * 45 + [10_000.0 * 1.08] * 5
    plan = bb.judge_buyback(_candles(closes), cutoff=END, today=END)
    assert plan.ma20_gap_pct >= 5.0
    assert plan.stage == bb.CHASE_BAN
    assert plan.allowed is False


def test_gap_between_zero_and_five_percent_is_watch_not_ban():
    closes = [10_000.0] * 45 + [10_000.0 * 1.02] * 5
    plan = bb.judge_buyback(_candles(closes), cutoff=END, today=END)
    assert 0 <= plan.ma20_gap_pct < 5
    assert plan.stage == bb.WATCH
    assert any("미충족" in reason for reason in plan.reasons)


def test_large_cap_turnover_is_not_a_target_even_below_ma20():
    # 9,400 × 4,000,000 = 376억 → 대형주 무알파
    plan = bb.judge_buyback(_flat_then_pullback(volume=4_000_000.0), cutoff=END, today=END)
    assert plan.turnover_20d_median >= bb.DEFAULT_CONFIG["turnover_large"]
    assert plan.stage == bb.NA
    assert plan.label == "대상 아님"
    assert plan.liquidity == "LARGE"


def test_mid_liquidity_is_flagged_as_position_caution():
    # 9,400 × 1,500,000 = 141억 → 30억 이상이므로 NA. 10~30억은 비중 축소 배지.
    plan = bb.judge_buyback(_flat_then_pullback(volume=200_000.0), cutoff=END, today=END)
    assert 10e8 <= plan.turnover_20d_median < 30e8
    assert plan.stage == bb.BUY_READY
    assert plan.liquidity == "CAUTION"
    assert any("비중 축소" in warning for warning in plan.warnings)


def test_median_turnover_ignores_a_single_spike():
    """하루 폭발 거래가 평균을 끌어올려도 중위값은 그대로여야 한다."""
    volumes = [10_000.0] * 19 + [2_000_000.0]
    candles = _candles([10_000.0] * 20, volumes=volumes)
    mean_amount = sum(c["close"] * c["volume"] for c in candles[-20:]) / 20
    assert mean_amount > 1e9                       # 평균은 10억을 넘지만
    assert median_turnover(candles) == 100_000_000  # 중위값은 1억
    assert bb.median_turnover(candles) == 100_000_000


# ── 손절·목표 ────────────────────────────────────────────────
def test_stop_uses_the_wider_of_swing_low_and_2_5_atr():
    closes = [10_000.0] * 45 + [9_400.0] * 5
    # (1) 2.5×ATR 손절이 스윙저점보다 아래 → ATR 기준
    shallow = [9_900.0] * 45 + [9_300.0, 9_200.0, 9_100.0, 9_000.0, 8_900.0]
    atr_case = bb.judge_buyback(_candles(closes, lows=shallow), cutoff=END, today=END)
    assert atr_case.stop == bb_market_round(atr_case.entry - 2.5 * atr_case.atr14)
    assert "ATR14" in atr_case.stop_basis
    # (2) 스윙저점이 더 아래 → min() 이 스윙저점을 고른다
    deep = [9_900.0] * 45 + [9_300.0, 9_200.0, 9_100.0, 9_000.0, 8_000.0]
    swing_case = bb.judge_buyback(_candles(closes, lows=deep), cutoff=END, today=END)
    assert swing_case.swing_low_10 == 8_000.0
    assert swing_case.stop == 8_000.0
    assert "10일 스윙저점" in swing_case.stop_basis


def test_stop_floor_is_minus_15_percent():
    closes = [10_000.0] * 45 + [9_400.0] * 5
    # ATR을 크게(하루 변동 8%) 만들어 2.5×ATR 손절이 -15%보다 아래로 내려가게 한다.
    highs = [10_000.0] * 45 + [10_100.0] * 5
    lows = [9_200.0] * 50
    plan = bb.judge_buyback(_candles(closes, highs=highs, lows=lows), cutoff=END, today=END)
    floor = plan.entry * 0.85
    assert plan.stop >= floor - 1
    assert "하한" in plan.stop_basis or plan.stop == min(plan.swing_low_10, plan.entry - 2.5 * plan.atr14)


def test_target_is_60_day_high_or_12_percent_fallback():
    closes = [10_000.0] * 45 + [9_400.0] * 5
    highs = [10_200.0] * 45 + [9_500.0] * 5
    plan = bb.judge_buyback(_candles(closes, highs=highs), cutoff=END, today=END)
    assert plan.target_1 == 10_200.0
    assert "60일 고점" in plan.target_1_basis
    # 2차 분할 목표는 +10% 고정
    assert plan.target_2 == bb_market_round(plan.entry * 1.10)

    flat = _candles([9_400.0] * 50, highs=[9_410.0] * 50, lows=[9_390.0] * 50)
    fallback = bb.judge_buyback(flat, cutoff=END, today=END)
    assert "+12" in fallback.target_1_basis
    assert fallback.target_1 == bb_market_round(fallback.entry * 1.12)


def test_holding_is_20_days_with_40_day_cap():
    plan = bb.judge_buyback(_flat_then_pullback(), cutoff=END, today=END)
    assert (plan.holding, plan.holding_max) == (20, 40)


def test_cutoff_ignores_candles_after_the_filing_date():
    """공시일 이후 봉이 판정을 바꾸면 미래 정보 누수다."""
    candles = _flat_then_pullback()
    after = _candles([20_000.0] * 6, end=END + timedelta(days=6))
    with_future = candles + after
    at_filing = bb.judge_buyback(candles, cutoff=END, today=END)
    leaked = bb.judge_buyback(with_future, cutoff=END, today=END)
    assert leaked.ma20_gap_pct == at_filing.ma20_gap_pct
    assert leaked.stage == at_filing.stage


def test_entry_late_is_flagged_after_the_valid_window():
    # 12-01 시점에도 20일선 아래인 시계열(앞 25봉 10,000 → 뒤 25봉 9,400)
    closes = [10_000.0] * 25 + [9_400.0] * 25
    plan = bb.judge_buyback(
        _candles(closes), cutoff=date(2026, 12, 1), today=END
    )
    assert plan.stage == bb.BUY_READY
    assert plan.days_since_filing == 16
    assert plan.entry_late is True
    assert any("유효 구간" in warning for warning in plan.warnings)


# ── 수급(전략 B) 용도 ────────────────────────────────────────
def test_supply_is_a_filter_not_a_signal():
    below = bb.supply_role(-1_000, -500, below_ma20=True)
    assert below["role"] == "AVOID"
    companion = bb.supply_role(1_000, 500, below_ma20=True)
    assert companion["role"] == "COMPANION"
    # 숫자가 없으면 역할을 만들지 않는다
    assert bb.supply_role(None, 500, below_ma20=True) is None


def test_dual_selling_demotes_buy_ready_to_watch():
    plan = bb.judge_buyback(
        _flat_then_pullback(), cutoff=END, today=END,
        foreign_net=-120_000, institution_net=-80_000,
    )
    assert plan.stage == bb.WATCH
    assert plan.supply["role"] == "AVOID"
    assert any("회피" in warning for warning in plan.warnings)


def test_companion_supply_keeps_the_stage_and_only_adds_a_badge():
    plan = bb.judge_buyback(
        _flat_then_pullback(), cutoff=END, today=END,
        foreign_net=120_000, institution_net=80_000,
    )
    assert plan.stage == bb.BUY_READY
    assert plan.supply["role"] == "COMPANION"
    assert plan.compact()["supply"] == "COMPANION"


# ── price_plan 연결 (§6.2 "허용/금지 상태만 덮어쓴다") ──────────
def test_overlay_keeps_buy_actions_when_the_track_allows():
    plan = bb.BuybackPlan(stage=bb.BUY_READY, label="눌림 진입",
                          ma20_gap_pct=-3.2, turnover_20d_median=564_000_000)
    action, basis, note = _apply_buyback_track("BUY_NOW", "현재가가 1차 진입가 이내", plan)
    assert action == "BUY_NOW"
    assert basis == "현재가가 1차 진입가 이내"
    assert note and "보유 20일" in note


def test_overlay_demotes_buy_actions_when_the_track_blocks():
    plan = bb.BuybackPlan(stage=bb.CHASE_BAN, label="추격 금지",
                          ma20_gap_pct=6.1, reasons=("20일선 +6.1% — 추격 구간",))
    action, basis, note = _apply_buyback_track("BUY_ON_BREAKOUT", "1차 목표 돌파", plan)
    assert action == "WATCH"
    assert "추격 금지" in basis
    assert note and "관찰" in note


def test_price_plan_attaches_buyback_block_for_share_buyback_events():
    frame = pd.read_csv("tests/fixtures/prices/001450.csv")
    plain = build_price_plan(frame, ticker="001450", market="KR", as_of=date(2026, 12, 10))
    result = build_price_plan(
        frame, ticker="001450", market="KR", as_of=date(2026, 12, 10),
        event_type="SHARE_BUYBACK",
    )
    assert plain.plan["buyback"] is None
    track = result.plan["buyback"]
    assert track is not None
    assert track["stage"] in {bb.BUY_READY, bb.WATCH, bb.CHASE_BAN, bb.NA}
    # 대상 아님/추격 금지/관찰이면 매수 계열 행동은 내려간다.
    if track["stage"] != bb.BUY_READY:
        assert not str(result.plan["action"]).startswith("BUY")
    # 기존 ATR 계획은 그대로 남아 있다(진입가 계산을 바꾸지 않는다).
    assert result.plan["entries"]
    assert result.plan["hard_stop"] is not None


# ── radar / export 연결 ─────────────────────────────────────
class _FrameProvider:
    def __init__(self, frame: pd.DataFrame):
        self.frame = frame

    def history(self, ticker: str, start: date, end: date) -> pd.DataFrame:
        frame = self.frame.copy()
        frame["date"] = pd.to_datetime(frame["date"]).dt.date
        return frame[(frame["date"] >= start) & (frame["date"] <= end)].reset_index(drop=True)


def _frame_from(candles: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(candles)


def _buyback_event(event_id: str = "bb1", *, event_date: date = END, ticker: str = "009240") -> Event:
    return Event(
        event_id=event_id, country="KR", event_type="SHARE_BUYBACK",
        event_name="테스트 한샘 주요사항보고서(자기주식취득결정)",
        primary_ticker=ticker, primary_company="테스트한샘",
        announced_at=NOW, event_date=event_date, date_precision="EXACT_DATE",
        window_start=event_date, window_end=event_date, status="CONFIRMED",
        source_kind="REGULATOR", source_name="DART",
        source_event_uid=event_id, evidence_text="자기주식취득결정",
        ingest_mode="AUTO", first_seen_at=NOW, last_seen_at=NOW,
    )


def test_buyback_map_reads_the_price_provider():
    event = _buyback_event()
    provider = _FrameProvider(_frame_from(_flat_then_pullback()))
    mapping = build_buyback_map([event], date(2026, 12, 18), provider)
    assert event.event_id in mapping
    assert mapping[event.event_id]["stage"] == bb.BUY_READY
    assert mapping[event.event_id]["price"] == 9_400


def test_buyback_map_is_empty_without_a_price_provider():
    event = _buyback_event()
    assert build_buyback_map([event], date(2026, 12, 18), None) == {}


def test_buyback_map_skips_old_filings():
    event = _buyback_event(event_date=date(2026, 9, 1))
    provider = _FrameProvider(_frame_from(_flat_then_pullback()))
    assert build_buyback_map([event], date(2026, 12, 18), provider) == {}


def test_schedule_rows_and_meta_carry_the_stage(tmp_path):
    event = _buyback_event(event_date=date(2026, 12, 18))
    securities = {event.event_id: [EventSecurity(
        event_id=event.event_id, ticker="009240", relation_grade="A",
        relation_score=90, relation_type="DIRECT", evidence_text="자사주 취득결정",
    )]}
    provider = _FrameProvider(_frame_from(_flat_then_pullback()))
    mapping = build_buyback_map([event], date(2026, 12, 18), provider)
    assert mapping  # 판정이 먼저 있어야 한다

    rows = build_schedule_rows([event], securities, date(2026, 12, 18), stats={})
    assert rows
    compact = compact_buyback(mapping[event.event_id])
    assert compact["stage"] == bb.BUY_READY

    meta = export_radar_data(
        events=[event], event_securities=securities, output_dir=tmp_path,
        now_iso=NOW.isoformat(), today=date(2026, 12, 18),
        schedule_events=[event], price_provider=None, buyback_map=mapping,
    )
    written = (tmp_path / "radar" / "kr_schedule.json").read_text(encoding="utf-8")
    assert '"buyback"' in written
    assert meta["markets"]["KR"]["buyback"]["by_stage"][bb.BUY_READY] >= 1


def test_export_site_data_writes_buyback_for_events_and_details(tmp_path):
    from event_radar.export import export_site_data

    event = _buyback_event(event_date=date(2026, 12, 17))
    provider = _FrameProvider(_frame_from(_flat_then_pullback()))
    export_site_data(
        events=[event], revisions=[], event_securities={}, event_scores={},
        event_returns_df=None, strategy_results={}, backtest_summaries={},
        output_dir=tmp_path, collector_status={}, now=datetime(2026, 12, 18, 8, 30),
        price_provider=provider,
    )
    import json

    rows = json.loads((tmp_path / "events.json").read_text(encoding="utf-8"))
    assert rows and rows[0]["buyback"]["stage"] == bb.BUY_READY
    details = json.loads((tmp_path / "event_details.json").read_text(encoding="utf-8"))
    detail = next(iter(details.values()))
    assert detail["buyback"]["stop"] and detail["buyback"]["target_1"]
    meta = json.loads((tmp_path / "metadata.json").read_text(encoding="utf-8"))
    assert meta["buyback"]["by_stage"][bb.BUY_READY] == 1


def bb_market_round(value: float) -> float:
    """국내 호가 단위 반올림(테스트 기대값 계산용)."""
    ticks = ((2_000, 1), (5_000, 5), (20_000, 10), (50_000, 50),
             (200_000, 100), (500_000, 500), (float("inf"), 1_000))
    for upper, tick in ticks:
        if value < upper:
            return float(round(value / tick) * tick)
    return float(round(value))
