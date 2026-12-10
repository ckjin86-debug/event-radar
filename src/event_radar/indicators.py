"""지표 계산 — 가격 캐시에서 ATR·이동평균·스윙 고저·수익률·상대강도.

bb-invest가 요구하는 가격 구조 입력(MASTER §7 CHART DATA ACQUISITION)을
event-radar가 스스로 만들기 위한 순수 함수 모음이다. 입력은 항상
:func:`event_radar.prices.sanity.sanitize_history`를 거친 일봉 프레임이고,
출력은 JSON에 그대로 실을 수 있는 plain 값이다.

확정한 정의(설계 2026-12-10 §7-2, bb-invest 실측과 같은 값이 나오는 쪽):

* **ATR14** = 최근 14봉 True Range의 **단순평균**(SMA). Wilder 평활이 아니다.
  001450 실측 1,514.29원 — bb-invest 산출과 일치.
* 이동평균은 종가 단순평균 20/50/60/120/200/240일.
* 52주 고저는 최근 245거래일(≈1년) 창.
* 스윙 고저는 창 안의 최고가·최저가(정의는 호출부가 창을 정한다).
* 수익률은 20/60/120/245거래일 전 종가 대비.
* 시장 상대강도는 같은 20거래일 수익률의 차이(%p).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

import pandas as pd

TRADING_DAYS_52W = 245


def _closes(candles: list[dict]) -> list[float]:
    return [float(candle["close"]) for candle in candles]


def _value(candle: dict, key: str) -> float:
    return float(candle.get(key) or 0.0)


def sma(values: list[float], window: int) -> Optional[float]:
    if window <= 0 or len(values) < window:
        return None
    window_values = values[-window:]
    return sum(window_values) / window


def true_ranges(candles: list[dict]) -> list[float]:
    """TR series aligned to candles[1:] (each needs the previous close)."""

    ranges: list[float] = []
    for index in range(1, len(candles)):
        high = _value(candles[index], "high")
        low = _value(candles[index], "low")
        prev_close = _value(candles[index - 1], "close")
        ranges.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    return ranges


def atr(candles: list[dict], period: int = 14) -> Optional[float]:
    ranges = true_ranges(candles)
    if len(ranges) < period:
        return None
    return sum(ranges[-period:]) / period


def window_extreme(candles: list[dict], window: int, key: str, *, high: bool) -> Optional[float]:
    if not candles:
        return None
    window = min(window, len(candles))
    values = [_value(candle, key) for candle in candles[-window:]]
    values = [value for value in values if value > 0]
    if not values:
        return None
    return max(values) if high else min(values)


def trailing_return(closes: list[float], lookback: int) -> Optional[float]:
    if lookback <= 0 or len(closes) <= lookback:
        return None
    base = closes[-1 - lookback]
    if base <= 0:
        return None
    return round((closes[-1] / base - 1) * 100, 2)


@dataclass
class Indicators:
    price: float
    price_asof: Optional[str]
    bars: int
    atr14: Optional[float]
    atr_method: str = "SMA14"
    ma: dict[str, float] = field(default_factory=dict)
    high52w: Optional[float] = None
    low52w: Optional[float] = None
    swing: dict[str, Optional[float]] = field(default_factory=dict)
    ret: dict[str, Optional[float]] = field(default_factory=dict)
    rs_market: Optional[float] = None
    market_above_ma20: Optional[bool] = None


def compute_indicators(
    candles: list[dict],
    *,
    ma_windows: tuple[int, ...] = (20, 50, 60, 120, 200, 240),
    swing_windows: tuple[int, ...] = (8, 10, 20, 60),
    benchmark: Optional[list[dict]] = None,
) -> Optional[Indicators]:
    """Compute the indicator block; ``None`` when the series is too short."""

    if not candles:
        return None
    closes = _closes(candles)
    if len(closes) < 20 or closes[-1] <= 0:
        return None

    ma_values: dict[str, float] = {}
    for window in ma_windows:
        value = sma(closes, window)
        if value is not None:
            ma_values[str(window)] = round(value, 2)

    swing: dict[str, Optional[float]] = {}
    for window in swing_windows:
        swing[f"high{window}"] = window_extreme(candles, window, "high", high=True)
        swing[f"low{window}"] = window_extreme(candles, window, "low", high=False)

    atr_value = atr(candles, 14)
    indicators = Indicators(
        price=round(closes[-1], 4),
        price_asof=(
            candles[-1]["date"].isoformat()
            if hasattr(candles[-1].get("date"), "isoformat")
            else str(candles[-1].get("date"))
        ),
        bars=len(candles),
        atr14=round(atr_value, 2) if atr_value is not None else None,
        ma=ma_values,
        high52w=window_extreme(candles, TRADING_DAYS_52W, "high", high=True),
        low52w=window_extreme(candles, TRADING_DAYS_52W, "low", high=False),
        swing=swing,
        ret={
            "1m": trailing_return(closes, 20),
            "3m": trailing_return(closes, 60),
            "6m": trailing_return(closes, 120),
            "1y": trailing_return(closes, TRADING_DAYS_52W),
        },
    )

    if benchmark:
        benchmark_closes = _closes(benchmark)
        index_ma20 = sma(benchmark_closes, 20)
        if index_ma20 is not None:
            indicators.market_above_ma20 = benchmark_closes[-1] > index_ma20
        index_return = trailing_return(benchmark_closes, 20)
        if index_return is not None and indicators.ret["1m"] is not None:
            indicators.rs_market = round(indicators.ret["1m"] - index_return, 2)
    return indicators


def to_frame(candles: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(candles)


def as_dict(indicators: Optional[Indicators]) -> dict:
    if indicators is None:
        return {}
    return {
        "price": indicators.price,
        "price_asof": indicators.price_asof,
        "bars": indicators.bars,
        "atr14": indicators.atr14,
        "atr_method": indicators.atr_method,
        "ma": dict(indicators.ma),
        "high52w": indicators.high52w,
        "low52w": indicators.low52w,
        "swing": dict(indicators.swing),
        "ret": dict(indicators.ret),
        "rs_market": indicators.rs_market,
        "market_above_ma20": indicators.market_above_ma20,
    }
