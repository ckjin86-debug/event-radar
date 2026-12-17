"""현재 셋업 피처 — 점수 '셋업(0~15)' 축에 실제 가격 정보를 넣는다.

왜 필요한가
-----------
2026-12-17 점검: `event_details.json` 2,004건 전부 `score_breakdown.setup = 12`.
`pipeline.py` 8단계가 `ScoreInput` 에 `recent_runup`·`volume_trend` 를 넘기지
않아(기본값 0.0 / 1.0) 과열 감점(-5)이 절대 발동하지 않고, 거래대금 보너스(+2)만
항상 붙은 **상수 12점**이었다. 100점 중 12점이 정보가 아니었던 셈이다.

같은 이유로 2026-12-16 자사주 백테스트가 권고한 두 필터가 화면·점수 어디에도
없었다:

* **공시 전 5거래일 초과수익 < 0**(눌림) — 중앙 초과수익 +1.65% → +2.34%,
  승률 56.3% → 60.8%;
* **20일 평균 거래대금 1억원 이상**(유동성) — 미달 종목은 0.4% 슬리피지 가정이
  낙관적이라 판단 근거로 표시해야 한다.

원칙
----
* 두 출처만 쓴다. ① 이미 실현된 이벤트 창(`backtest_event_returns`)은 D-1·D-6
  초과수익 차이로 **공시 전 5거래일 초과수익**(PIT)을 주고, ② 앞으로의 일정은
  시장 스냅샷의 최근 5거래일 수익과 5일/60일 거래대금 배수를 **현재 셋업**으로
  준다.
* 자료가 없으면 `None` 이다. 점수는 '정보 없음'으로 남고 추정값을 만들지 않는다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable, Optional

# 12-16 백테스트 권고: 20일 평균 거래대금 1억원 미만은 '저유동'으로 표시한다.
LOW_LIQUIDITY_TURNOVER = 100_000_000
# 공시 전 5거래일 — 표시·점수 모두 같은 창을 쓴다.
PRE_RUNUP_SESSIONS = 5
# 거래대금 배수 창 (5일 ÷ 직전 60일)
VOLUME_SHORT = 5
VOLUME_LONG = 60
# 눌림 판정 기준 (초과수익 -2% 이하)
PULLBACK_THRESHOLD = -0.02


def _as_date(value: Any) -> Optional[date]:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _sessions_before(candles: Iterable[dict], cutoff: date) -> list[dict]:
    """`cutoff` 이전(당일 제외) 일봉을 날짜 오름차순으로 돌려준다."""
    if not candles:
        return []
    rows = []
    for candle in candles:
        candle_date = _as_date(candle.get("date"))
        if candle_date is None or candle_date >= cutoff:
            continue
        rows.append({**candle, "date": candle_date})
    rows.sort(key=lambda row: row["date"])
    return rows


def _closes_by_date(candles: Iterable[dict]) -> dict[date, float]:
    closes: dict[date, float] = {}
    for candle in candles or []:
        candle_date = _as_date(candle.get("date"))
        close = _to_float(candle.get("close"))
        if candle_date is None or close is None or close <= 0:
            continue
        closes[candle_date] = close
    return closes


def _close_on_or_before(closes: dict[date, float], target: date) -> Optional[float]:
    eligible = [day for day in closes if day <= target]
    if not eligible:
        return None
    return closes[max(eligible)]


def trailing_return(
    candles: list[dict],
    sessions: int,
    cutoff: Optional[date] = None,
) -> Optional[float]:
    """`cutoff` 직전 `sessions` 거래일 수익률 (소수, 예: -0.031 = -3.1%)."""
    rows = _sessions_before(candles, cutoff) if cutoff else list(candles or [])
    if len(rows) <= sessions:
        return None
    end = _to_float(rows[-1].get("close"))
    start = _to_float(rows[-1 - sessions].get("close"))
    if not end or not start or start <= 0:
        return None
    return round(end / start - 1, 6)


def excess_return(
    stock_candles: list[dict],
    benchmark_candles: Optional[list[dict]],
    sessions: int,
    cutoff: Optional[date] = None,
) -> Optional[tuple[float, str]]:
    """(초과수익, 근거) — 벤치마크가 없으면 원수익률(RAW)을 돌려준다."""
    stock = trailing_return(stock_candles, sessions, cutoff)
    if stock is None:
        return None
    rows = _sessions_before(stock_candles, cutoff) if cutoff else list(stock_candles or [])
    if benchmark_candles:
        closes = _closes_by_date(benchmark_candles)
        start_day = _as_date(rows[-1 - sessions].get("date"))
        end_day = _as_date(rows[-1].get("date"))
        start = _close_on_or_before(closes, start_day) if start_day else None
        end = _close_on_or_before(closes, end_day) if end_day else None
        if start and end and start > 0:
            return round(stock - (end / start - 1), 6), "EXCESS"
    return round(stock, 6), "RAW"


def turnover_stats(
    candles: list[dict],
    cutoff: Optional[date] = None,
    *,
    short: int = VOLUME_SHORT,
    long: int = VOLUME_LONG,
) -> tuple[Optional[float], Optional[float]]:
    """(20일 평균 거래대금, 5일/60일 거래대금 배수) — 자료 부족이면 None."""
    rows = _sessions_before(candles, cutoff) if cutoff else list(candles or [])
    amounts = [
        (_to_float(row.get("close")) or 0.0) * (_to_float(row.get("volume")) or 0.0)
        for row in rows
    ]
    recent_20 = amounts[-20:]
    turnover_20d = round(sum(recent_20) / len(recent_20), 2) if len(recent_20) >= 20 else None
    if len(amounts) >= short + long:
        base = amounts[-(long + short):-short]
        recent = amounts[-short:]
        base_avg = sum(base) / len(base)
        if base_avg > 0:
            ratio = round((sum(recent) / len(recent)) / base_avg, 2)
        else:
            ratio = None
    else:
        ratio = None
    return turnover_20d, ratio


def median_turnover(
    candles: list[dict],
    cutoff: Optional[date] = None,
    sessions: int = 20,
) -> Optional[float]:
    """20일 **중위** 거래대금 — 자사주 트랙의 유동성 기준(3억/30억)이 쓰는 값.

    2026-12-17 백테스트 §6.1 은 평균이 아니라 중위값을 쓴다. 하루의 폭발 거래가
    평균을 끌어올려 저유동 종목을 '실전 가능'으로 보이게 하는 것을 막는다.
    """
    rows = _sessions_before(candles, cutoff) if cutoff else list(candles or [])
    amounts = sorted(
        (_to_float(row.get("close")) or 0.0) * (_to_float(row.get("volume")) or 0.0)
        for row in rows[-sessions:]
    )
    amounts = [amount for amount in amounts if amount > 0]
    if len(amounts) < sessions:
        return None
    mid = len(amounts) // 2
    if len(amounts) % 2:
        return round(amounts[mid], 2)
    return round((amounts[mid - 1] + amounts[mid]) / 2, 2)


def ma20_gap(candles: list[dict], cutoff: Optional[date] = None) -> Optional[float]:
    """(종가 / 20일선 − 1) — 음수면 20일선 아래(눌림).

    ``cutoff`` 는 당일을 포함한다(자사주 트랙은 공시일 종가와 20일선을 비교).
    """
    rows = [
        row for row in (candles or [])
        if _as_date(row.get("date")) is not None
        and (cutoff is None or _as_date(row.get("date")) <= cutoff)
    ]
    rows.sort(key=lambda row: _as_date(row.get("date")))
    closes = [_to_float(row.get("close")) for row in rows[-20:]]
    closes = [value for value in closes if value and value > 0]
    if len(closes) < 20:
        return None
    ma20 = sum(closes) / len(closes)
    if ma20 <= 0:
        return None
    return round(closes[-1] / ma20 - 1, 6)


@dataclass(frozen=True)
class SetupFeatures:
    """한 이벤트의 셋업 축 입력 + 화면 배지 근거."""

    recent_runup: Optional[float] = None
    runup_basis: Optional[str] = None  # "EXCESS" | "RAW"
    volume_trend: Optional[float] = None
    turnover_20d: Optional[float] = None
    # 자사주 트랙 지표 — 20일선 이격도(소수)와 20일 중위 거래대금(원).
    ma20_gap: Optional[float] = None
    turnover_20d_median: Optional[float] = None
    # filing         = 5% 공시 (공시 전 5거래일)
    # event_window   = 실현된 이벤트 창 (이벤트 전 5거래일)
    # candles / market_snapshot = 오늘 기준 (최근 5거래일)
    source: str = "none"

    @property
    def low_liquidity(self) -> bool:
        return self.turnover_20d is not None and self.turnover_20d < LOW_LIQUIDITY_TURNOVER

    @property
    def pulled_back(self) -> bool:
        return self.recent_runup is not None and self.recent_runup <= PULLBACK_THRESHOLD

    @property
    def overrun(self) -> bool:
        return self.recent_runup is not None and self.recent_runup > 0.20

    def badges(self) -> list[str]:
        """카드에 그대로 붙는 짧은 근거 문구."""
        badges: list[str] = []
        if self.recent_runup is not None:
            window = {
                "filing": "공시 전 5일",
                "event_window": "이벤트 전 5일",
            }.get(self.source, "최근 5일")
            suffix = " (지수 대비)" if self.runup_basis == "EXCESS" else ""
            if self.pulled_back:
                badges.append(f"눌림 {window} {self.recent_runup * 100:+.1f}%{suffix}")
            elif self.overrun:
                badges.append(f"과열 {window} {self.recent_runup * 100:+.1f}%{suffix}")
        if self.volume_trend is not None and self.volume_trend >= 1.5:
            badges.append(f"거래대금 {self.volume_trend:.1f}배(5/60)")
        if self.low_liquidity:
            badges.append(f"저유동(20일 평균 {self.turnover_20d / 1e8:.1f}억)")
        return badges

    def as_dict(self) -> dict:
        return {
            "recent_runup": self.recent_runup,
            "runup_basis": self.runup_basis,
            "volume_trend": self.volume_trend,
            "turnover_20d": self.turnover_20d,
            "ma20_gap": self.ma20_gap,
            "turnover_20d_median": self.turnover_20d_median,
            "low_liquidity": self.low_liquidity,
            "pulled_back": self.pulled_back,
            "source": self.source,
            "badges": self.badges(),
        }


EMPTY = SetupFeatures()


def from_candles(
    candles: Optional[list[dict]],
    cutoff: Optional[date],
    benchmark_candles: Optional[list[dict]] = None,
    source: str = "candles",
) -> SetupFeatures:
    """일봉 → 셋업 피처. `cutoff` 이전 구간만 본다(공시·보도일 기준)."""
    if not candles:
        return EMPTY
    runup = excess_return(candles, benchmark_candles, PRE_RUNUP_SESSIONS, cutoff)
    turnover_20d, ratio = turnover_stats(candles, cutoff)
    if runup is None and turnover_20d is None and ratio is None:
        return EMPTY
    return SetupFeatures(
        recent_runup=runup[0] if runup else None,
        runup_basis=runup[1] if runup else None,
        volume_trend=ratio,
        turnover_20d=turnover_20d,
        ma20_gap=ma20_gap(candles, cutoff),
        turnover_20d_median=median_turnover(candles, cutoff),
        source=source,
    )


def from_returns_frame(returns_frame: Any) -> dict[tuple[str, str], SetupFeatures]:
    """이미 실현된 이벤트 창 → (event_id, ticker) 별 공시 전 5거래일 초과수익.

    ``abnormal_return`` 은 D0 대비 벤치마크 초과수익이므로 D-1 과 D-6 의 차이가
    곧 공시 전 5거래일 초과수익이다(12-16 백테스트 필터와 같은 값). 이벤트일이
    지난 행에만 존재하므로 미래 정보가 섞이지 않는다.
    """
    if returns_frame is None or getattr(returns_frame, "empty", True):
        return {}
    try:
        frame = returns_frame[["event_id", "ticker", "offset", "abnormal_return"]]
    except (KeyError, TypeError):
        return {}
    result: dict[tuple[str, str], SetupFeatures] = {}
    for (event_id, ticker), rows in frame.groupby(["event_id", "ticker"], sort=False):
        by_offset = {}
        for offset, value in zip(rows["offset"], rows["abnormal_return"]):
            number = _to_float(value)
            if number is None:
                continue
            by_offset[int(offset)] = number
        end = by_offset.get(-1)
        start = by_offset.get(-1 - PRE_RUNUP_SESSIONS)
        if end is None or start is None:
            continue
        result[(str(event_id), str(ticker))] = SetupFeatures(
            recent_runup=round(end - start, 6),
            runup_basis="EXCESS",
            source="event_window",
        )
    return result


def from_market_snapshot(snapshot: Optional[dict]) -> SetupFeatures:
    """시장 스냅샷(오늘 기준 최근 창) → 현재 셋업 피처."""
    if not snapshot:
        return EMPTY
    runup = _to_float(snapshot.get("return_5d"))
    ratio = _to_float(snapshot.get("turnover_ratio_5_60"))
    turnover_20d = _to_float(snapshot.get("avg_turnover_20d"))
    if runup is None and ratio is None and turnover_20d is None:
        return EMPTY
    return SetupFeatures(
        recent_runup=runup,
        runup_basis="RAW",
        volume_trend=ratio,
        turnover_20d=turnover_20d,
        ma20_gap=_to_float(snapshot.get("ma20_gap")),
        turnover_20d_median=_to_float(snapshot.get("median_turnover_20d")),
        source="market_snapshot",
    )


def build_setup_map(
    events: Iterable[Any],
    securities_by_event: dict[str, list[Any]],
    returns_frame: Any = None,
    market_snapshots: Optional[dict[str, dict]] = None,
) -> dict[str, SetupFeatures]:
    """event_id → 셋업 피처. 실현 창이 있으면 그것이 우선(더 강한 근거)."""
    realized = from_returns_frame(returns_frame)
    snapshots = market_snapshots or {}
    result: dict[str, SetupFeatures] = {}
    for event in events:
        ticker = str(getattr(event, "primary_ticker", "") or "").strip()
        if not ticker:
            for security in securities_by_event.get(event.event_id, []) or []:
                candidate = str(getattr(security, "ticker", "") or "").strip()
                if candidate and not candidate.startswith("^"):
                    ticker = candidate
                    break
        features = realized.get((event.event_id, ticker)) if ticker else None
        if features is None and ticker:
            features = from_market_snapshot(snapshots.get(ticker))
        if features is not None and features is not EMPTY:
            result[event.event_id] = features
    return result


def summarize(setup_map: dict[str, SetupFeatures]) -> dict:
    """metadata 용 집계 — 몇 건이 실제 정보를 가졌는지."""
    total = len(setup_map)
    with_runup = sum(1 for item in setup_map.values() if item.recent_runup is not None)
    pulled_back = sum(1 for item in setup_map.values() if item.pulled_back)
    low_liquidity = sum(1 for item in setup_map.values() if item.low_liquidity)
    by_source: dict[str, int] = {}
    for item in setup_map.values():
        by_source[item.source] = by_source.get(item.source, 0) + 1
    return {
        "events_with_setup": total,
        "with_pre_runup": with_runup,
        "pulled_back": pulled_back,
        "low_liquidity": low_liquidity,
        "by_source": by_source,
    }
