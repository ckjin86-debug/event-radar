"""선행 재료 — 일정 촉매에 "수급"을 붙여 주가를 움직이는 재료만 남긴다.

왜 필요한가
-----------
2026-12-14 실측에서 국내 일정 410건 중 253건이 M&A 뉴스였고, 그 상당수는
"내년 상반기", "연내" 같은 분기·연간 단위 추정 날짜였다. 날짜가 정해진
촉매(임상·학회·정책·실적·수주·자사주·CB)만 남겨도 목록이 절반 가까이 줄고,
남은 것도 매매와 거리가 먼 경우가 많다(2026-12-13 "잡다한 뉴스 비중이 높다").

이 모듈은 **가격·거래량에서 확인되는 수급**을 촉매에 결합한다. 촉매가 있어도
거래대금이 늘지 않고 바닥권에서 매수 주체가 안 보이면 주가는 움직이지 않는다.
반대로 재료가 임박한데 거래대금이 3배로 늘고 52주 하단에 있다면 그건
선행 재료가 실제로 작동하기 시작한 신호다.

원칙
----
* 모든 값은 일봉 캐시(시가·고가·저가·종가·거래량)에서만 계산한다. 데이터가
  없으면 ``None``이고 가점도 없다 — 추정값으로 점수를 만들지 않는다.
* 같은 입력 → 같은 점수. 확률·기대수익 같은 가짜 숫자를 만들지 않는다.
* 점수는 일정 행의 ``impact_score``에 **가산**된다(최대 +20).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Optional

TRADING_DAYS_52W = 245

# 거래대금(종가×거래량) 급증 기준 — 5일 평균 ÷ 직전 60일 평균
TURNOVER_TIERS = ((3.0, 10), (2.0, 7), (1.5, 4))
# 52주 범위에서의 위치 — 0이 52주 최저, 1이 최고
BOTTOM_POSITION = 0.25
BOTTOM_SURGE_MIN = 1.2
# 촉매 임박도
DDAY_NEAR = 7
DDAY_WINDOW = 30
# 최근 공시 촉매(선행 재료) 가중 — 지난 30일 안에 나온 것만
RECENT_DISCLOSURE_DAYS = 30
RECENT_WEIGHTS = {
    "CONTRACT": 4,
    "SHARE_BUYBACK": 4,
    "SHARE_CANCELLATION": 5,
    "CB_CALL_OPTION": 2,
    "EARNINGS": 3,
    "APPROVAL": 3,
    "M_AND_A": 3,
}
MAX_BONUS = 20
# 12-16 백테스트 유동성 필터: 20일 평균 거래대금 1억원 미만 = 저유동.
LOW_LIQUIDITY_TURNOVER = 100_000_000


@dataclass
class LeadingMaterial:
    """일정 행에 붙는 선행 재료 근거."""

    points: int = 0
    signals: list[str] = field(default_factory=list)
    turnover_ratio: Optional[float] = None
    price_position: Optional[float] = None
    ret20: Optional[float] = None
    # 현재 셋업 (2026-12-17 P1) — 점수 셋업 축·카드 배지.
    ret5: Optional[float] = None
    turnover_20d: Optional[float] = None
    low_liquidity: bool = False
    d_day: Optional[int] = None
    recent_catalysts: list[dict] = field(default_factory=list)
    available: bool = False

    def as_dict(self) -> dict:
        payload = asdict(self)
        payload["points"] = max(0, min(MAX_BONUS, self.points))
        return payload


def _value(candle: dict, key: str) -> float:
    try:
        return float(candle.get(key) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def turnover_ratio(
    candles: list[dict],
    *,
    short: int = 5,
    long: int = 60,
    min_baseline_amount: float = 100_000_000,
) -> Optional[float]:
    """최근 5거래일 거래대금 ÷ 직전 60거래일 거래대금 (배).

    기준선이 너무 작으면(상장 직후·퇴출 직전) 배수가 수백 배로 퇴어난다. 그런
    값은 수급 신호가 아니라 데이터 결함이라 ``min_baseline_amount``(기본 1억원)
    미만이면 ``None``을 준다.
    """

    if len(candles) < long + short:
        return None
    amounts = [_value(candle, "close") * _value(candle, "volume") for candle in candles]
    recent = amounts[-(short):]
    baseline = amounts[-(long + short):-short]
    base_avg = sum(baseline) / len(baseline) if baseline else 0.0
    if base_avg <= 0:
        return None
    if min_baseline_amount and base_avg < min_baseline_amount:
        return None
    return round((sum(recent) / len(recent)) / base_avg, 2)


def price_position(candles: list[dict]) -> Optional[float]:
    """52주 범위 내 현재 위치 (0 = 최저, 1 = 최고)."""

    window = candles[-TRADING_DAYS_52W:]
    highs = [_value(candle, "high") for candle in window if _value(candle, "high") > 0]
    lows = [_value(candle, "low") for candle in window if _value(candle, "low") > 0]
    if not highs or not lows:
        return None
    high, low = max(highs), min(lows)
    if high <= low:
        return None
    close = _value(candles[-1], "close")
    if close <= 0:
        return None
    return round(max(0.0, min(1.0, (close - low) / (high - low))), 3)


def trailing_return(candles: list[dict], lookback: int = 20) -> Optional[float]:
    if len(candles) <= lookback:
        return None
    base = _value(candles[-1 - lookback], "close")
    close = _value(candles[-1], "close")
    if base <= 0 or close <= 0:
        return None
    return round((close / base - 1) * 100, 2)


def average_turnover(candles: list[dict], sessions: int = 20) -> Optional[float]:
    """최근 `sessions` 거래일 평균 거래대금 (종가×거래량)."""
    if len(candles) < sessions:
        return None
    window = candles[-sessions:]
    amounts = [_value(candle, "close") * _value(candle, "volume") for candle in window]
    amounts = [amount for amount in amounts if amount > 0]
    if not amounts:
        return None
    return round(sum(amounts) / len(amounts), 2)


def trailing_return_sessions(candles: list[dict], sessions: int = 5) -> Optional[float]:
    """최근 `sessions` 거래일 수익률 (%) — 공시 전·현재 셋업 판단용."""
    if len(candles) <= sessions:
        return None
    base = _value(candles[-1 - sessions], "close")
    close = _value(candles[-1], "close")
    if base <= 0 or close <= 0:
        return None
    return round((close / base - 1) * 100, 2)


def leading_material(
    candles: Optional[list[dict]],
    *,
    d_day: Optional[int] = None,
    recent_catalysts: Optional[list[dict]] = None,
) -> LeadingMaterial:
    """일정 행의 선행 재료 점수와 근거.

    가점 내역(최대 20점):
    * 거래대금 급증 — 5일/60일 3.0배 +10, 2.0배 +7, 1.5배 +4
    * 바닥권 수급 — 52주 하단 25% 이내이면서 거래대금 1.2배 이상 +6,
      바닥권 단독 +3
    * 촉매 임박 — D-7 이내 +6, D-30 이내 +4 (날짜 확정 일정에만)
    * 최근 30일 공시 — 수주·자사주·소각 +4~5, CB 콜옵션·실적·승인 +2~3 (최대 6)
    """

    material = LeadingMaterial(d_day=d_day, recent_catalysts=list(recent_catalysts or []))
    if candles:
        material.available = True
        ratio = turnover_ratio(candles)
        position = price_position(candles)
        material.turnover_ratio = ratio
        material.price_position = position
        material.ret20 = trailing_return(candles)
        material.ret5 = trailing_return_sessions(candles)
        material.turnover_20d = average_turnover(candles)
        material.low_liquidity = (
            material.turnover_20d is not None
            and material.turnover_20d < LOW_LIQUIDITY_TURNOVER
        )

        if ratio is not None:
            for threshold, points in TURNOVER_TIERS:
                if ratio >= threshold:
                    material.points += points
                    material.signals.append(f"거래대금 {ratio:.1f}배(5일/60일) +{points}")
                    break
        if position is not None and position <= BOTTOM_POSITION:
            if ratio is not None and ratio >= BOTTOM_SURGE_MIN:
                material.points += 6
                material.signals.append(
                    f"바닥권 수급 유입(52주 위치 {position * 100:.0f}%·거래대금 {ratio:.1f}배) +6"
                )
            else:
                material.points += 3
                material.signals.append(f"52주 하단 {position * 100:.0f}% +3")

    if d_day is not None and d_day >= 0:
        if d_day <= DDAY_NEAR:
            material.points += 6
            material.signals.append(f"촉매 임박 D-{d_day} +6")
        elif d_day <= DDAY_WINDOW:
            material.points += 4
            material.signals.append(f"D-30 이내 촉매(D-{d_day}) +4")

    disclosure_points = 0
    for catalyst in material.recent_catalysts:
        weight = RECENT_WEIGHTS.get(str(catalyst.get("event_type") or "").upper(), 0)
        if weight:
            disclosure_points += weight
    if disclosure_points:
        disclosure_points = min(6, disclosure_points)
        material.points += disclosure_points
        names = ", ".join(
            str(catalyst.get("label") or catalyst.get("event_type"))
            for catalyst in material.recent_catalysts[:3]
        )
        material.signals.append(f"최근 30일 공시 {names} +{disclosure_points}")

    material.points = max(0, min(MAX_BONUS, material.points))
    return material


def recent_disclosures(
    events: list[Any],
    today,
    *,
    window_days: int = RECENT_DISCLOSURE_DAYS,
    event_types: Optional[set[str]] = None,
) -> dict[str, list[dict]]:
    """티커 → 최근 공시 촉매 목록 (선행 재료 결합용).

    ``events``는 canonical 이벤트 목록이다. 공시 접수일(``event_date``)이
    ``window_days`` 안에 있는 것만, 가점 대상 유형만 남긴다.
    """

    allowed = event_types or set(RECENT_WEIGHTS)
    result: dict[str, list[dict]] = {}
    for event in events:
        if getattr(event, "source_name", "") != "DART":
            continue
        if getattr(event, "status", "") == "CANCELLED":
            continue
        event_type = str(getattr(event, "event_type", "") or "").upper()
        if event_type not in allowed:
            continue
        ticker = str(getattr(event, "primary_ticker", "") or "").strip()
        event_date = getattr(event, "event_date", None)
        if not ticker or event_date is None:
            continue
        try:
            age = (today - event_date).days
        except TypeError:
            continue
        if age < 0 or age > window_days:
            continue
        result.setdefault(ticker, []).append({
            "event_id": getattr(event, "event_id", ""),
            "event_type": event_type,
            "label": str(getattr(event, "event_name", "") or "")[:80],
            "date": event_date.isoformat() if hasattr(event_date, "isoformat") else str(event_date),
            "days_ago": age,
            "source_url": getattr(event, "source_url", ""),
        })
    for rows in result.values():
        rows.sort(key=lambda row: row["days_ago"])
    return result
