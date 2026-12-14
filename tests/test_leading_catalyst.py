"""선행 재료(수급) 점수 — 거래대금·바닥권·임박도·최근 공시 결합 규칙."""

from __future__ import annotations

from datetime import date, timedelta

from event_radar.leading_catalyst import (
    leading_material,
    price_position,
    recent_disclosures,
    turnover_ratio,
)


def _candles(closes, volumes=None, *, start=date(2025, 1, 1), spread=0.02):
    volumes = volumes or [20_000] * len(closes)  # 10,000원 × 20,000주 = 2억원대
    rows = []
    for index, close in enumerate(closes):
        rows.append({
            "date": start + timedelta(days=index),
            "open": close,
            "high": close * (1 + spread),
            "low": close * (1 - spread),
            "close": close,
            "adj_close": close,
            "volume": volumes[index],
        })
    return rows


def _flat_then_surge(*, base=10_000, days=80, surge_volume=80_000):
    closes = [base] * days
    volumes = [20_000] * (days - 5) + [surge_volume] * 5
    return _candles(closes, volumes)


def test_turnover_ratio_measures_5d_over_60d():
    candles = _flat_then_surge()
    ratio = turnover_ratio(candles)
    assert ratio is not None
    assert ratio >= 3.5  # 5일 4,000 vs 60일 평균 약 1,000


def test_turnover_ratio_needs_enough_history():
    assert turnover_ratio(_candles([10_000] * 30)) is None


def test_price_position_bottom_zone():
    closes = [20_000] * 40 + [10_000] * 40  # 52주 고점 20,400 / 저점 9,800 근처
    position = price_position(_candles(closes))
    assert position is not None
    assert position < 0.1


def test_leading_material_scores_supply_and_timing():
    material = leading_material(_flat_then_surge(), d_day=5)
    assert material.available
    assert material.points >= 10
    joined = " ".join(material.signals)
    assert "거래대금" in joined
    assert "D-5" in joined
    assert material.points <= 20


def test_leading_material_is_zero_without_data():
    material = leading_material(None, d_day=None)
    assert material.points == 0
    assert material.signals == []
    assert not material.available


def test_leading_material_recent_disclosure_bonus():
    recent = [{"event_type": "SHARE_CANCELLATION", "label": "자기주식소각결정", "days_ago": 3}]
    material = leading_material(_candles([10_000] * 80), d_day=60, recent_catalysts=recent)
    joined = " ".join(material.signals)
    assert "최근 30일 공시" in joined
    # D-60은 임박 가점이 없고, 공시만 +5~6점
    assert 5 <= material.points <= 6


def test_leading_material_caps_at_twenty():
    closes = [20_000] * 40 + [10_000] * 35 + [10_000] * 4 + [10_200]
    volumes = [20_000] * 75 + [80_000] * 5
    recent = [
        {"event_type": "SHARE_CANCELLATION", "label": "소각", "days_ago": 1},
        {"event_type": "CONTRACT", "label": "수주", "days_ago": 2},
        {"event_type": "SHARE_BUYBACK", "label": "자사주", "days_ago": 3},
    ]
    material = leading_material(_candles(closes, volumes), d_day=3, recent_catalysts=recent)
    assert material.points == 20


class _Event:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def test_recent_disclosures_filters_by_source_and_window():
    today = date(2026, 12, 15)
    events = [
        _Event(source_name="DART", status="CONFIRMED", event_type="CONTRACT",
               primary_ticker="111111", event_date=date(2026, 12, 10),
               event_id="a", event_name="가사 단일판매·공급계약", source_url="u1"),
        _Event(source_name="DART", status="CONFIRMED", event_type="CONTRACT",
               primary_ticker="222222", event_date=date(2026, 10, 1),
               event_id="b", event_name="나사 수주", source_url="u2"),  # 30일 초과
        _Event(source_name="NEWS_FUTURE", status="CONFIRMED", event_type="CONTRACT",
               primary_ticker="333333", event_date=date(2026, 12, 12),
               event_id="c", event_name="뉴스", source_url="u3"),  # 출처 불일치
        _Event(source_name="DART", status="CONFIRMED", event_type="RIGHTS_ISSUE",
               primary_ticker="444444", event_date=date(2026, 12, 12),
               event_id="d", event_name="유상증자", source_url="u4"),  # 가점 대상 아님
    ]
    result = recent_disclosures(events, today)
    assert set(result) == {"111111"}
    assert result["111111"][0]["days_ago"] == 5
