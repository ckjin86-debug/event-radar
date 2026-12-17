"""자사주 취득결정 × 20일선 눌림 — 2026-12-17 백테스트의 유일 통과 트랙.

근거 문서는 ``documents/2026-12-17_chart_supply_backtest.md`` 이고, 그중
**§6.1 「이벤트 레이더」 자사주 취득 트랙**과 **§6.3 수급의 올바른 용도**가
정본이다. 요약하면:

* 트리거: DART ``SHARE_BUYBACK`` (자기주식취득결정·자기주식취득신탁계약체결결정,
  정정·결과보고서·해지결정 제외).
* **진입 필터(핵심)**: 공시일 종가 < 20일 이동평균(이격도 < 0). COVID 제외
  표본 3,054건에서 코스피 대비 +2.35%(t=8.5), 종목 내 대조 +1.92%(t=6.8).
* 금지: 20일선 × 1.05 이상에서의 추격(+0.19%, 사실상 무알파), 공시 후 눌림을
  기다렸다가 진입(선택편향 — 초과 −0.20%).
* 유동성: 20일 **중위** 거래대금 3억 원 이상이면 실전 가능(초과 +1.67%), 3억
  미만은 체결·슬리피지 위험, 10억 이상은 비중 축소, **30억 이상 대형주는 무알파**
  (100억 이상 표본 −0.94%) → 매매 대상 아님.
* 손절 ``min(직전 10일 스윙저점, 진입가 − 2.5×ATR14)``, 하한 −15%.
* 목표 1차 ``직전 60일 고점``(진입가 +3% 이내면 ``+12%``로 대체), 2차 ``+10%``
  분할. 보유 20거래일, 최대 40거래일.

수급(외국인·기관)은 진입 신호가 아니다(전략 B 8개 변형 전부 탈락). 그래서 이
모듈에서 수급은 두 용도로만 쓰인다 — ① 회피 필터(동반 순매도 + 20일선 아래),
② 이미 통과한 자사주 이벤트의 '수급 동반' 보조 배지. 수급 숫자가 입력에 없으면
역할을 만들지 않고 ``None`` 으로 둔다(추정값 금지).

판정은 4단계다: ``BUY_READY``(눌림 진입) / ``WATCH``(관찰) /
``CHASE_BAN``(추격 금지) / ``NA``(대상 아님 — 30억↑ 대형주).

이 모듈은 **가격 계산기(``price_plan``)를 대체하지 않는다**. 진입가·분할 구조는
기존 ATR 기반 계획을 그대로 두고, 자사주 이벤트에서 '허용/금지' 상태만 덮어쓴다
(§6.2 마지막 줄).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable, Optional

from event_radar.indicators import atr as atr14

# ── 판정 4단계 ────────────────────────────────────────────────
BUY_READY = "BUY_READY"    # 눌림 진입 — 20일선 아래 + 거래대금 3억↑
WATCH = "WATCH"            # 관찰 — 조건 미충족(유동성 부족·20일선 위 0~5%·자료 없음)
CHASE_BAN = "CHASE_BAN"    # 추격 금지 — 20일선 × 1.05 이상
NA = "NA"                  # 대상 아님 — 30억↑ 대형주(무알파)

STAGE_LABELS = {
    BUY_READY: "눌림 진입",
    WATCH: "관찰",
    CHASE_BAN: "추격 금지",
    NA: "대상 아님",
}

# ── §6.1 기본값 (config/price_plan.yaml 의 buyback 절이 있으면 그 값) ──
DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    # 진입 필터: 이격도 < ma20_gap_max (0.0 = 종가 < MA20)
    "ma20_gap_max_pct": 0.0,
    # 여기서부터는 '추격' — 20일선 × 1.05
    "chase_gap_pct": 5.0,
    # 20일 중위 거래대금 기준선 (원)
    "turnover_min": 300_000_000,
    "turnover_caution": 1_000_000_000,
    "turnover_large": 3_000_000_000,
    "atr_mult": 2.5,
    "stop_floor_pct": -15.0,
    "target_high_window": 60,
    "target_default_pct": 12.0,
    "target_split_pct": 10.0,
    "holding": 20,
    "holding_max": 40,
    # 진입 유효 구간(달력일 근사) — D+1 시가 진입, 늦어도 D+2
    "entry_late_days": 4,
}

TURNOVER_SESSIONS = 20
SWING_LOW_SESSIONS = 10


def load_config(config: Optional[dict] = None) -> dict[str, Any]:
    """기본값 위에 덮어쓴 설정 — ``price_plan`` 설정의 ``buyback`` 절을 그대로 받는다."""

    merged = dict(DEFAULT_CONFIG)
    override = (config or {}).get("buyback") if isinstance(config, dict) and "buyback" in config else config
    for key, value in (override or {}).items():
        if value is not None:
            merged[key] = value
    return merged


# ── 값 헬퍼 ───────────────────────────────────────────────────
def _number(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _candle_date(candle: dict) -> Optional[date]:
    value = candle.get("date")
    if isinstance(value, date):
        return value if not hasattr(value, "date") else value.date() if hasattr(value, "hour") else value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _rows_until(candles: Optional[Iterable[dict]], cutoff: Optional[date]) -> list[dict]:
    """``cutoff`` **당일 포함** 일봉 (공시일 종가가 판정 대상이므로 제외하지 않는다)."""

    rows: list[dict] = []
    for candle in candles or []:
        day = _candle_date(candle)
        if day is None:
            continue
        if cutoff is not None and day > cutoff:
            continue
        if (_number(candle.get("close")) or 0) <= 0:
            continue
        rows.append({**candle, "date": day})
    rows.sort(key=lambda row: row["date"])
    return rows


def _turnover(candle: dict) -> float:
    close = _number(candle.get("close")) or 0.0
    volume = _number(candle.get("volume")) or 0.0
    return close * volume


def median_turnover(candles: list[dict], sessions: int = TURNOVER_SESSIONS) -> Optional[float]:
    """최근 ``sessions`` 거래일 거래대금의 **중위값**.

    §6.1 은 평균이 아니라 중위 거래대금을 쓴다 — 하루의 폭발 거래가 평균을
    끌어올려 저유동 종목을 실전 가능으로 보이게 하는 것을 막는다.
    """

    if len(candles) < sessions:
        return None
    amounts = sorted(_turnover(candle) for candle in candles[-sessions:])
    amounts = [amount for amount in amounts if amount > 0]
    if not amounts:
        return None
    mid = len(amounts) // 2
    if len(amounts) % 2:
        return round(amounts[mid], 2)
    return round((amounts[mid - 1] + amounts[mid]) / 2, 2)


def _liquidity(amount: Optional[float], config: dict) -> tuple[Optional[str], Optional[str]]:
    if amount is None:
        return None, None
    if amount >= float(config["turnover_large"]):
        return "LARGE", "대형주(무알파)"
    if amount >= float(config["turnover_caution"]):
        return "CAUTION", "중형주(비중 축소)"
    if amount >= float(config["turnover_min"]):
        return "OK", "실전 구간"
    return "RISK", "체결 위험"


def _swing_low(candles: list[dict], sessions: int = SWING_LOW_SESSIONS) -> Optional[float]:
    lows = [
        _number(candle.get("low")) or _number(candle.get("close")) or 0.0
        for candle in candles[-min(sessions, len(candles)):]
    ]
    lows = [low for low in lows if low > 0]
    return min(lows) if lows else None


def _price_rounder(market: str, price: float):
    """호가 단위로 반올림하는 함수 — 국내는 KRX 호가, 미국은 0.01달러.

    ``price_plan`` 과 같은 단위를 쓰되, 모듈 적재 순서 순환을 피해 지연 import 한다.
    """

    def fallback(value: float) -> float:
        return round(value, 2)

    try:
        from event_radar.price_plan import level_step, _round_step

        step = level_step({}, market, price)
        return lambda value: _round_step(value, step)
    except Exception:  # 단위 계산을 못 하면 소수 둘째 자리까지만
        return fallback


# ── 수급(전략 B)의 올바른 용도 — §6.3 ─────────────────────────
def supply_role(
    foreign_net: Optional[float],
    institution_net: Optional[float],
    *,
    below_ma20: bool,
) -> Optional[dict]:
    """수급은 진입 신호가 아니다 — 회피 필터와 동반 배지로만 쓴다.

    ``foreign_net``·``institution_net`` 은 순매수 수량(또는 금액)으로, 부호만
    쓴다. 두 값 중 하나라도 없으면 ``None`` — 추정하지 않는다.
    """

    foreign = _number(foreign_net)
    institution = _number(institution_net)
    if foreign is None or institution is None:
        return None
    if foreign < 0 and institution < 0 and below_ma20:
        return {
            "role": "AVOID",
            "label": "수급 동반 순매도 — 회피",
            "basis": "외국인·기관 동반 순매도 + 20일선 아래 (§6.3 회피 필터)",
        }
    if foreign > 0 and institution > 0:
        return {
            "role": "COMPANION",
            "label": "수급 동반",
            "basis": "외국인·기관 동반 순매수 — 진입 신호가 아니라 보조 배지",
        }
    return {"role": "NEUTRAL", "label": "수급 중립", "basis": "동반 순매수·순매도 아님"}


# ── 판정 결과 ─────────────────────────────────────────────────
@dataclass(frozen=True)
class BuybackPlan:
    """자사주 취득 트랙의 4단계 판정 + 실행 참고값."""

    stage: str
    label: str
    price: Optional[float] = None
    price_asof: Optional[str] = None
    ma20: Optional[float] = None
    ma20_gap_pct: Optional[float] = None
    turnover_20d_median: Optional[float] = None
    liquidity: Optional[str] = None
    liquidity_label: Optional[str] = None
    entry: Optional[float] = None
    entry_basis: Optional[str] = None
    atr14: Optional[float] = None
    swing_low_10: Optional[float] = None
    stop: Optional[float] = None
    stop_basis: Optional[str] = None
    target_1: Optional[float] = None
    target_1_basis: Optional[str] = None
    target_2: Optional[float] = None
    rr: Optional[float] = None
    holding: int = 20
    holding_max: int = 40
    days_since_filing: Optional[int] = None
    entry_late: bool = False
    supply: Optional[dict] = None
    reasons: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def allowed(self) -> bool:
        """이 트랙의 신규 진입이 허용되는가 (눌림 진입만 허용)."""

        return self.stage == BUY_READY

    def as_dict(self) -> dict:
        return {
            "stage": self.stage,
            "label": self.label,
            "allowed": self.allowed,
            "price": self.price,
            "price_asof": self.price_asof,
            "ma20": self.ma20,
            "ma20_gap_pct": self.ma20_gap_pct,
            "turnover_20d_median": self.turnover_20d_median,
            "liquidity": self.liquidity,
            "liquidity_label": self.liquidity_label,
            "entry": self.entry,
            "entry_basis": self.entry_basis,
            "atr14": self.atr14,
            "swing_low_10": self.swing_low_10,
            "stop": self.stop,
            "stop_basis": self.stop_basis,
            "target_1": self.target_1,
            "target_1_basis": self.target_1_basis,
            "target_2": self.target_2,
            "rr": self.rr,
            "holding": self.holding,
            "holding_max": self.holding_max,
            "days_since_filing": self.days_since_filing,
            "entry_late": self.entry_late,
            "supply": self.supply,
            "reasons": list(self.reasons),
            "warnings": list(self.warnings),
            "rule": "2026-12-17 백테스트 §6.1 — 자사주 취득결정 × 20일선 아래 눌림",
        }

    def compact(self) -> dict:
        """목록·카드용 축약 — 배지와 두 숫자, 실행 참고가만."""

        return {
            "stage": self.stage,
            "label": self.label,
            "allowed": self.allowed,
            "ma20_gap_pct": self.ma20_gap_pct,
            "turnover_20d_median": self.turnover_20d_median,
            "liquidity": self.liquidity,
            "liquidity_label": self.liquidity_label,
            "stop": self.stop,
            "target_1": self.target_1,
            "target_2": self.target_2,
            "entry_late": self.entry_late,
            "supply": (self.supply or {}).get("role") if self.supply else None,
        }


# ── 본 판정 ───────────────────────────────────────────────────
def judge_buyback(
    candles: Optional[Iterable[dict]],
    *,
    cutoff: Optional[date] = None,
    today: Optional[date] = None,
    config: Optional[dict] = None,
    market: str = "KR",
    foreign_net: Optional[float] = None,
    institution_net: Optional[float] = None,
) -> Optional[BuybackPlan]:
    """일봉 → 자사주 취득 트랙 판정. 20일선을 만들 수 없으면 ``None``.

    ``cutoff`` 는 공시일이다(당일 포함). 과거 공시를 재현할 때는 그 날짜를,
    오늘 화면에서는 마지막 봉 날짜를 넘긴다 — 미래 봉은 보지 않는다.
    """

    settings = load_config(config)
    rows = _rows_until(candles, cutoff)
    if len(rows) < 20:
        return None

    closes = [float(candle["close"]) for candle in rows]
    price = closes[-1]
    round_price = _price_rounder(market, price)
    ma20 = sum(closes[-20:]) / 20
    if ma20 <= 0:
        return None
    gap_pct = round((price / ma20 - 1) * 100, 2)
    asof = rows[-1]["date"].isoformat()

    turnover = median_turnover(rows, TURNOVER_SESSIONS)
    liquidity, liquidity_label = _liquidity(turnover, settings)

    entry = round_price(price)
    atr_value = atr14(rows, 14)
    swing_low = _swing_low(rows, SWING_LOW_SESSIONS)
    stop, stop_basis = _stop_price(entry, atr_value, swing_low, settings, round_price)
    target_1, target_1_basis = _target_price(rows, entry, settings, round_price)
    target_2 = round_price(entry * (1 + float(settings["target_split_pct"]) / 100))
    risk = entry - stop if stop is not None else None
    rr = round((target_1 - entry) / risk, 2) if risk and risk > 0 and target_1 else None

    days_since = None
    if cutoff is not None and today is not None:
        days_since = (today - cutoff).days
    entry_late = bool(
        days_since is not None and days_since > int(settings["entry_late_days"])
    )

    stage, reasons, warnings = _stage(
        gap_pct=gap_pct,
        turnover=turnover,
        liquidity=liquidity,
        config=settings,
    )

    supply = supply_role(foreign_net, institution_net, below_ma20=gap_pct < 0)
    if supply and supply["role"] == "AVOID":
        if stage == BUY_READY:
            stage = WATCH
            reasons = reasons + [supply["basis"]]
            warnings = warnings + ["수급 동반 순매도 — 눌림 진입 보류(회피 필터)"]
        else:
            warnings = warnings + [supply["basis"]]
    elif supply and supply["role"] == "COMPANION":
        warnings = warnings + [supply["basis"]]

    warnings = list(warnings)
    if entry_late and stage == BUY_READY:
        warnings.append(
            f"공시 후 {days_since}일 경과 — 진입 유효 구간(D+1~D+2) 지남, 알파 소멸 구간"
        )
    if liquidity == "CAUTION" and stage == BUY_READY:
        warnings.append("20일 중위 거래대금 10~30억 — 비중 축소(종목당 자본 10% 이내)")
    if liquidity == "RISK":
        warnings.append("0.5%p 슬리피지만으로도 기대값이 사라진다 — 지정가 중심")
    if atr_value is None:
        warnings.append("ATR14 산출 불가 — 손절은 10일 스윙저점만 사용")

    return BuybackPlan(
        stage=stage,
        label=STAGE_LABELS.get(stage, stage),
        price=round_price(price),
        price_asof=asof,
        ma20=round(ma20, 2),
        ma20_gap_pct=gap_pct,
        turnover_20d_median=turnover,
        liquidity=liquidity,
        liquidity_label=liquidity_label,
        entry=entry,
        entry_basis="공시일 종가 기준 · 다음 거래일 시가 진입(D+2까지 유효)",
        atr14=round(atr_value, 2) if atr_value is not None else None,
        swing_low_10=round(swing_low, 2) if swing_low is not None else None,
        stop=stop,
        stop_basis=stop_basis,
        target_1=target_1,
        target_1_basis=target_1_basis,
        target_2=target_2,
        rr=rr,
        holding=int(settings["holding"]),
        holding_max=int(settings["holding_max"]),
        days_since_filing=days_since,
        entry_late=entry_late,
        supply=supply,
        reasons=tuple(reasons),
        warnings=tuple(dict.fromkeys(warnings)),
    )


def _stop_price(
    entry: float,
    atr_value: Optional[float],
    swing_low: Optional[float],
    config: dict,
    round_price=None,
) -> tuple[Optional[float], str]:
    """``min(직전 10일 스윙저점, 진입가 − 2.5×ATR14)``, 하한 −15%."""

    round_price = round_price or (lambda value: round(value, 2))
    atr_mult = float(config["atr_mult"])
    candidates: list[tuple[float, str]] = []
    if swing_low is not None and 0 < swing_low < entry:
        candidates.append((swing_low, f"10일 스윙저점 {int(round(swing_low)):,}"))
    if atr_value:
        candidates.append((
            entry - atr_mult * atr_value,
            f"진입가 − {atr_mult:g}×ATR14({int(round(atr_value)):,})",
        ))
    if not candidates:
        return None, "손절 근거 없음(저점·ATR 모두 없음)"
    level, basis = min(candidates, key=lambda item: item[0])
    floor = entry * (1 + float(config["stop_floor_pct"]) / 100)
    if level < floor:
        return round_price(floor), f"하한 {config['stop_floor_pct']:g}% 적용({basis}는 더 아래)"
    return round_price(level), basis


def _target_price(rows: list[dict], entry: float, config: dict, round_price=None) -> tuple[float, str]:
    """1차 목표 = 직전 60일 고점(진입가 +3% 이내면 +12%로 대체)."""

    round_price = round_price or (lambda value: round(value, 2))
    window = int(config["target_high_window"])
    highs = [
        _number(candle.get("high")) or 0.0
        for candle in rows[-min(window, len(rows)):]
    ]
    highs = [high for high in highs if high > 0]
    default = round_price(entry * (1 + float(config["target_default_pct"]) / 100))
    if not highs:
        return default, f"60일 고점 없음 — +{config['target_default_pct']:g}% 대체"
    high = max(highs)
    if high <= entry * 1.03:
        return default, (
            f"60일 고점 {int(round(high)):,}가 진입가 +3% 이내 — "
            f"+{config['target_default_pct']:g}% 대체"
        )
    return round_price(high), f"직전 {window}일 고점 {int(round(high)):,}"


def _stage(
    *,
    gap_pct: float,
    turnover: Optional[float],
    liquidity: Optional[str],
    config: dict,
) -> tuple[str, list[str], list[str]]:
    """4단계 판정 — 순서가 곧 우선순위다(대형주 → 추격 → 눌림 → 관찰)."""

    reasons: list[str] = []
    warnings: list[str] = []
    gap_text = f"20일선 {gap_pct:+.1f}%"
    turnover_text = (
        f"20일 중위 거래대금 {turnover / 1e8:.1f}억" if turnover is not None else "거래대금 미확인"
    )

    if liquidity == "LARGE":
        return NA, [
            f"{turnover_text} — 30억 이상 대형주 자사주는 가격에 이미 반영(무알파)",
            f"{gap_text}",
        ], warnings

    if gap_pct >= float(config["chase_gap_pct"]):
        return CHASE_BAN, [
            f"{gap_text} — 20일선 × 1.05 이상 추격 구간(무알파)",
            "20일선 아래로 눌린 뒤에만 이 트랙의 진입이 성립한다",
        ], warnings

    if gap_pct < float(config["ma20_gap_max_pct"]):
        if turnover is None:
            return WATCH, [
                f"{gap_text} (눌림) — 유동성 조건(20일 중위 3억↑) 미확인",
                turnover_text,
            ], warnings
        if liquidity == "RISK":
            return WATCH, [
                f"{gap_text} (눌림) — 다만 {turnover_text} < 3억: 체결 위험",
                "거래대금이 붙기 전에는 관찰만",
            ], warnings
        return BUY_READY, [
            f"{gap_text} (눌림) · {turnover_text} ≥ 3억 — 통과 조합",
            "다음 거래일 시가 진입, 20거래일 보유(최대 40)",
        ], warnings

    reasons = [
        f"{gap_text} — 20일선 아래가 아니라 눌림 진입 조건 미충족",
        "추격 금지 구간(20일선 × 1.05)은 아니지만 이 트랙은 눌림에서만 산다",
    ]
    return WATCH, reasons, warnings


def summarize(payloads: Iterable[dict]) -> dict:
    """metadata 용 집계 — 몇 건이 어느 단계인지."""

    counts: dict[str, int] = {}
    total = 0
    for payload in payloads:
        if not payload:
            continue
        total += 1
        stage = str(payload.get("stage") or "UNKNOWN")
        counts[stage] = counts.get(stage, 0) + 1
    return {"events": total, "by_stage": counts}
