"""2026-12-17 P1-3 — 셋업 축 상수(12점) 해제·눌림·저유동·과열 감점."""

from datetime import date, datetime, timedelta

import pandas as pd

from event_radar.models import Event, EventSecurity
from event_radar.radar_export import build_schedule_rows, LOW_LIQUIDITY_IMPACT_CAP
from event_radar.scoring import ScoreInput, calculate_event_score
from event_radar.setup_features import (
    EMPTY,
    LOW_LIQUIDITY_TURNOVER,
    SetupFeatures,
    build_setup_map,
    excess_return,
    from_candles,
    from_returns_frame,
    trailing_return,
    turnover_stats,
)

NOW = datetime(2026, 12, 17, 9, 0, 0)


def _candles(closes: list[float], volumes: list[float] | None = None,
             end: date = date(2026, 12, 16)) -> list[dict]:
    volumes = volumes or [1_000_000.0] * len(closes)
    rows = []
    for index, close in enumerate(closes):
        rows.append({
            "date": end - timedelta(days=len(closes) - 1 - index),
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": volumes[index],
        })
    return rows


# ---------------------------------------------------------------------------
# 점수 셋업 축
# ---------------------------------------------------------------------------
def test_setup_axis_is_not_a_constant_anymore():
    base = calculate_event_score(ScoreInput(status="CONFIRMED", relation_score=100))
    # 자료가 없으면 중립 10점 — 이전에는 어떤 입력에도 12점 고정이었다.
    assert base.setup_points == 10

    pulled_back = calculate_event_score(ScoreInput(
        status="CONFIRMED", relation_score=100, recent_runup=-0.05,
    ))
    assert pulled_back.setup_points == 12

    overheated = calculate_event_score(ScoreInput(
        status="CONFIRMED", relation_score=100, recent_runup=0.45,
    ))
    assert overheated.setup_points == 5

    active = calculate_event_score(ScoreInput(
        status="CONFIRMED", relation_score=100, volume_trend=2.0,
    ))
    assert active.setup_points == 12


def test_low_liquidity_costs_three_setup_points():
    normal = calculate_event_score(ScoreInput(status="EXPECTED", relation_score=80))
    illiquid = calculate_event_score(ScoreInput(
        status="EXPECTED", relation_score=80, low_liquidity=True,
    ))
    assert illiquid.setup_points == normal.setup_points - 3


def test_setup_points_stay_inside_zero_to_fifteen():
    # 과열 감점 상한(-5) + 저유동(-3) → 10 - 8 = 2
    worst = calculate_event_score(ScoreInput(
        status="RUMORED", relation_score=0, recent_runup=5.0, low_liquidity=True,
    ))
    assert worst.setup_points == 2
    best = calculate_event_score(ScoreInput(
        status="CONFIRMED", relation_score=100, recent_runup=-0.10, volume_trend=1.5,
    ))
    assert best.setup_points == 14


# ---------------------------------------------------------------------------
# 피처 계산
# ---------------------------------------------------------------------------
def test_trailing_return_uses_sessions_before_cutoff():
    candles = _candles([100, 101, 102, 103, 104, 105, 106, 90])
    # 공시일(마지막 봉) 이전 5거래일: 101 → 106
    assert trailing_return(candles, 5, cutoff=date(2026, 12, 16)) == round(106 / 101 - 1, 6)


def test_excess_return_subtracts_benchmark_and_reports_basis():
    stock = _candles([100, 100, 100, 100, 100, 110])
    benchmark = _candles([100, 100, 100, 100, 100, 105])
    value, basis = excess_return(stock, benchmark, 5, cutoff=date(2026, 12, 17))
    assert basis == "EXCESS"
    assert value > 0
    raw_value, raw_basis = excess_return(stock, None, 5, cutoff=date(2026, 12, 17))
    assert raw_basis == "RAW"
    assert raw_value == round(110 / 100 - 1, 6)


def test_turnover_stats_flags_low_liquidity():
    candles = _candles([1_000] * 25, volumes=[10_000] * 25)  # 20일 평균 1,000만원
    turnover_20d, ratio = turnover_stats(candles)
    assert turnover_20d == 10_000_000
    assert ratio is None  # 5+60봉이 없어 배수는 계산하지 않는다
    features = from_candles(candles, cutoff=None)
    assert features.low_liquidity is True
    assert any("저유동" in badge for badge in features.badges())


def test_from_returns_frame_reads_pre_disclosure_five_day_excess():
    frame = pd.DataFrame([
        {"event_id": "ev1", "ticker": "005930", "offset": -6, "abnormal_return": 0.01},
        {"event_id": "ev1", "ticker": "005930", "offset": -1, "abnormal_return": -0.03},
        {"event_id": "ev2", "ticker": "000660", "offset": -1, "abnormal_return": 0.02},
    ])
    features = from_returns_frame(frame)
    assert features[("ev1", "005930")].recent_runup == -0.04
    assert features[("ev1", "005930")].runup_basis == "EXCESS"
    assert features[("ev1", "005930")].pulled_back is True
    assert ("ev2", "000660") not in features  # D-6 없음 → 계산하지 않는다


def test_build_setup_map_prefers_realized_window_over_snapshot():
    event = Event(
        event_id="ev1", country="KR", event_type="CONTRACT", event_name="테스트 수주",
        primary_ticker="005930", primary_company="삼성전자",
        announced_at=NOW, event_date=date(2026, 12, 24), window_start=date(2026, 12, 24),
        window_end=date(2026, 12, 24), status="EXPECTED", source_kind="SECONDARY",
        source_name="NEWS_FUTURE", source_event_uid="ev1",
        evidence_text="삼성전자, 12월 24일 대규모 공급 계약 수주 예정이다.",
        ingest_mode="AUTO", first_seen_at=NOW, last_seen_at=NOW,
    )
    frame = pd.DataFrame([
        {"event_id": "ev1", "ticker": "005930", "offset": -6, "abnormal_return": 0.05},
        {"event_id": "ev1", "ticker": "005930", "offset": -1, "abnormal_return": 0.01},
    ])
    snapshots = {"005930": {"return_5d": -0.2, "avg_turnover_20d": 5e9,
                            "turnover_ratio_5_60": 2.5}}
    setup = build_setup_map([event], {}, frame, snapshots)["ev1"]
    assert setup.source == "event_window"
    assert setup.recent_runup == -0.04

    fallback = build_setup_map([event], {}, None, snapshots)["ev1"]
    assert fallback.source == "market_snapshot"
    assert fallback.volume_trend == 2.5
    assert fallback.pulled_back is True


def test_build_setup_map_uses_security_ticker_when_primary_blank():
    event = Event(
        event_id="ev9", country="KR", event_type="CONTRACT", event_name="테스트",
        primary_ticker="", primary_company="삼성전자",
        announced_at=NOW, event_date=date(2026, 12, 24), window_start=date(2026, 12, 24),
        window_end=date(2026, 12, 24), status="EXPECTED", source_kind="SECONDARY",
        source_name="NEWS_FUTURE", source_event_uid="ev9",
        evidence_text="삼성전자, 12월 24일 대규모 공급 계약 수주 예정이다.",
        ingest_mode="AUTO", first_seen_at=NOW, last_seen_at=NOW,
    )
    security = EventSecurity(
        event_id="ev9", ticker="005930", relation_grade="A", relation_score=90,
        relation_type="DIRECT_MENTION", evidence_text="본문 언급",
    )
    snapshots = {"005930": {"return_5d": -0.03, "avg_turnover_20d": 1e9,
                            "turnover_ratio_5_60": 1.2}}
    setup = build_setup_map([event], {"ev9": [security]}, None, snapshots)["ev9"]
    assert setup.recent_runup == -0.03


# ---------------------------------------------------------------------------
# 일정 행: 셋업 배지 + 저유동 impact 상한
# ---------------------------------------------------------------------------
def _schedule_event() -> Event:
    return Event(
        event_id="sched1", country="KR", event_type="CLINICAL_RESULT", event_name="삼성전자 임상 결과",
        primary_ticker="005930", primary_company="삼성전자",
        announced_at=NOW, event_date=date(2027, 1, 10), date_precision="EXACT_DATE",
        window_start=date(2027, 1, 10), window_end=date(2027, 1, 10),
        status="CONFIRMED", source_kind="SECONDARY", source_name="NEWS_FUTURE",
        source_event_uid="sched1",
        evidence_text="삼성전자, 2027년 1월 10일 임상 3상 결과를 발표할 예정이다.",
        ingest_mode="AUTO", first_seen_at=NOW, last_seen_at=NOW,
    )


def test_schedule_row_carries_setup_badges():
    event = _schedule_event()
    securities = {event.event_id: [EventSecurity(
        event_id=event.event_id, ticker="005930", relation_grade="A",
        relation_score=90, relation_type="DIRECT_MENTION", evidence_text="공식 일정",
    )]}
    candles = _candles([10_000] * 64 + [9_500], volumes=[1_000] * 65)
    rows = build_schedule_rows(
        [event], securities, date(2026, 12, 17), stats={},
        leading_provider=lambda ticker: {"candles": candles, "recent": []},
    )
    assert rows
    setup = rows[0]["setup"]
    assert setup is not None
    assert setup["recent_runup"] is not None
    assert any("눌림" in badge for badge in setup["badges"])
    assert setup["low_liquidity"] is True
    # 저유동 상한이 impact_breakdown 에 근거로 남는다.
    assert rows[0]["impact_score"] <= LOW_LIQUIDITY_IMPACT_CAP
    assert any(item["factor"] == "저유동 상한" for item in rows[0]["impact_breakdown"])


def test_schedule_row_without_candles_has_no_setup():
    event = _schedule_event()
    securities = {event.event_id: [EventSecurity(
        event_id=event.event_id, ticker="005930", relation_grade="A",
        relation_score=90, relation_type="DIRECT_MENTION", evidence_text="공식 일정",
    )]}
    rows = build_schedule_rows([event], securities, date(2026, 12, 17), stats={})
    assert rows and rows[0]["setup"] is None


def test_setup_features_serialization_contract():
    payload = SetupFeatures(
        recent_runup=-0.031, runup_basis="EXCESS", volume_trend=1.8,
        turnover_20d=LOW_LIQUIDITY_TURNOVER, source="event_window",
    ).as_dict()
    assert payload["low_liquidity"] is False
    assert payload["pulled_back"] is True
    assert payload["badges"][0].startswith("눌림")
    assert EMPTY.as_dict()["badges"] == []


def test_badge_window_label_matches_the_source():
    filing = SetupFeatures(recent_runup=-0.05, runup_basis="RAW", source="filing")
    assert "공시 전 5일" in filing.badges()[0]
    window = SetupFeatures(recent_runup=-0.05, runup_basis="EXCESS", source="event_window")
    assert "이벤트 전 5일" in window.badges()[0]
    assert "지수 대비" in window.badges()[0]
    today = SetupFeatures(recent_runup=-0.05, runup_basis="RAW", source="market_snapshot")
    assert "최근 5일" in today.badges()[0]
