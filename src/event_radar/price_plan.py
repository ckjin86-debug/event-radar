"""진입가·손절가·목표가 계산기 — bb-invest 절차의 결정론적 구현.

bb-invest MASTER(§49 SWING STRUCTURE ORDER, §43 가격구간 2근거 중첩,
§53 Final Entry Score, §59~72 Chase/Stop/Target/RR/보유, §84~85 과잉 정밀
금지)는 "무엇을 근거로 삼고 무엇을 하면 안 되는가"는 정하지만, 동일 입력에
동일 가격이 나오는 수식은 정하지 않는다. 이 모듈이 그 미정의 항목을
``config/price_plan.yaml``의 고정 수식으로 확정한다(설계 2026-12-10 §7-2).

지켜지는 안전장치
----------------
* 가격 근거 최소 2개 중첩: 목표가는 60/120일선(또는 120일 전고점) 중첩이
  없으면 숫자를 만들지 않는다(``plan=None`` + 사유).
* 이벤트는 타이밍 근거일 뿐 가격 근거가 아니다: 촉매 D-Day는 점수 10점
  항목에만 쓰이고 어떤 가격도 만들지 않는다.
* 근거 부족 시 ``WAIT``/``PASS``, 가짜 확률 없음 — 점수·신뢰도 등급만 낸다.
* 모든 실행가격에 Chase Limit을 둔다.

검증(2026-12-10, 001450 현대해상)
--------------------------------
bb-invest 산출과 같은 값이 나온다 — 1차 37,100 / 2차 36,500 / 평단 36,800 /
Chase 37,300 / Soft 36,000 / Hard 35,000 / T1 39,600 / Base 42,000 /
R/R 2.89:1 / Entry Score 48점 부근 / 판정 WAIT.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Optional

import yaml

from event_radar.indicators import Indicators, compute_indicators
from event_radar.buyback_rules import BuybackPlan, judge_buyback
from event_radar.leading_catalyst import trailing_return, turnover_ratio
from event_radar.prices.sanity import sanitize_history

DEFAULT_CONFIG: dict[str, Any] = {
    "data_clean": {"patch_ohlc": True},
    "atr": {"period": 14, "method": "SMA"},
    "support": {
        "lookback": 60,
        "exclude_recent": 3,
        "cluster_tol_pct": 1.0,
        "ma": [20, 60, 120, 240],
        "min_gap_atr": 0.3,
        "level_step_kr": 100,      # 국내 호가 단위(원)
        "level_step_us": 0.01,     # 미국 달러
    },
    "entry": {"split": [0.5, 0.5], "max_gap_pct": 20.0},
    "chase_limit": {"min_rr": 2.0, "round_mode": "floor"},
    "stop": {
        "soft_window": 10,
        "soft_up_bar_pct": 3.0,
        "hard_window": 20,
        "hard_atr_mult": 0.1,
        "pivot_confirm": 1,
        "pivot_min_atr": 1.0,
        # 2026-12-14 백테스트: 구조 손절(피벗 − 0.1 ATR)은 한국 중소형주
        # 일봉 변동성(ATR 5~9%)에서 하루 꼬리에 닿아 8건 중 7건 조기 청산.
        # 평단 대비 최소 여유를 두고, 상한으로 폭락을 막는다(scripts/backtest_price_plan.py).
        "hard_min_atr_mult": 2.0,
        "hard_min_pct": 6.0,
        "hard_max_pct": 15.0,
        # 손절 판정 — 2026-12-15 백테스트: 장중 저가 터치로 자르면 승률 48.8%,
        # 종가 확인으로 바꾸면 53.6%·중간값 +0.53%이고 꼬리는 그대로다.
        "judge": "close",
        "close_tail_atr": 1.0,
    },
    "chase_guard": {
        # 추격 차단 — 2026-12-15 백테스트(계획 84건). '지금 매수' 11건은 D+20
        # 승률 36.4%·평균 -5.29%였고, 공시 전에 이미 오른 구간이 특히 나빴다.
        "enabled": True,
        "runup_5d_pct": 5.0,
        "runup_20d_pct": 0.0,
        "ma20_gap_pct": 5.0,
        # 예외 1: 수급+일정 교집합(catalyst_d_day 존재)
        # 예외 2: 수급(거래대금 5/60) 동반 + 10일 고점 대비 2~6% 눌림
        "exempt_with_catalyst": True,
        "exempt_turnover_min": 1.2,
        "exempt_pullback_min_pct": 2.0,
        "exempt_pullback_max_pct": 6.0,
        "demote_actions": ["BUY_NOW", "BUY_ON_BREAKOUT"],
    },
    "pullback": {
        "max_gap_pct": 7.0,
        "min_rr": 2.0,
        "require_above_ma20": True,
        "price_tolerance_pct": 0.5,
    },
    "target": {"t1_window": 8, "base_cluster_tol_pct": 1.0},
    "holding": {"base": 10, "max": 20},
    "score": {
        "price_position": 25,
        "support_distance": 15,
        "chase_risk": 15,
        "risk_reward": 20,
        "split_structure": 10,
        "market_regime": 5,
        "catalyst_time": 10,
    },
}

CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "price_plan.yaml"


# ──────────────────────────────────────────────────────────────
# 설정
# ──────────────────────────────────────────────────────────────
def _merge(base: dict, override: dict) -> dict:
    result = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        elif value is not None:
            result[key] = value
    return result


def load_config(path: Path | str | None = None) -> dict:
    """기본값 위에 YAML을 덮어쓴 설정. 파일이 없으면 기본값."""

    config = {key: dict(value) if isinstance(value, dict) else value
              for key, value in DEFAULT_CONFIG.items()}
    candidate = Path(path) if path else CONFIG_PATH
    if candidate.exists():
        try:
            loaded = yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}
            if isinstance(loaded, dict):
                config = _merge(config, loaded)
        except (OSError, yaml.YAMLError):
            pass
    return config


# ──────────────────────────────────────────────────────────────
# 결과 컨테이너
# ──────────────────────────────────────────────────────────────
@dataclass
class PlanResult:
    plan: Optional[dict] = None
    reason: Optional[str] = None
    indicators: Optional[Indicators] = None
    data_notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.plan is not None


# ──────────────────────────────────────────────────────────────
# 레벨 탐색
# ──────────────────────────────────────────────────────────────
# KRX 호가 단위(2026 기준). 가격대별로 다르다 — 소형주에 100원 단위를
# 적용하면 750원짜리 종목의 진입가가 800원이 되는 식으로 왜곡된다.
_KR_TICKS = (
    (2_000, 1),
    (5_000, 5),
    (20_000, 10),
    (50_000, 50),
    (200_000, 100),
    (500_000, 500),
    (float("inf"), 1_000),
)


def kr_tick_size(price: Optional[float]) -> float:
    if not price or price <= 0:
        return 100.0
    for upper, tick in _KR_TICKS:
        if price < upper:
            return float(tick)
    return 1_000.0


def target_step(config: dict, market: str = "KR") -> float:
    """목표가 반올림 단위 — 주문가가 아니라 참조 레벨이라 100원 단위로 내린다."""

    support_cfg = config.get("support") or {}
    if str(market or "KR").upper() == "US":
        return float(support_cfg.get("level_step_us") or 0.01)
    return float(support_cfg.get("level_step_kr") or 100)


def level_step(config: dict, market: str = "KR", price: Optional[float] = None) -> float:
    """시장별 호가 단위 — 국내는 가격대별 KRX 호가, 미국은 0.01달러."""

    support_cfg = config.get("support") or {}
    if str(market or "KR").upper() == "US":
        return float(support_cfg.get("level_step_us") or 0.01)
    return kr_tick_size(price)


def _round_step(value: float, step: float, mode: str = "nearest") -> float:
    if step <= 0:
        return round(value, 2)
    units = value / step
    if mode == "floor":
        rounded = math.floor(units + 1e-9)
    elif mode == "ceil":
        rounded = math.ceil(units - 1e-9)
    else:
        rounded = round(units)
    return round(rounded * step, 2)


def _cluster(points: list[tuple[Any, float]], tol_pct: float) -> list[dict]:
    """Group nearby prices; each group keeps its members for the basis text."""

    if not points:
        return []
    ordered = sorted(points, key=lambda item: item[1])
    groups: list[dict] = []
    for when, level in ordered:
        if groups and groups[-1]["level"] > 0 and abs(level - groups[-1]["level"]) / groups[-1]["level"] * 100 <= tol_pct:
            groups[-1]["points"].append((when, level))
            values = [value for _, value in groups[-1]["points"]]
            groups[-1]["level"] = sum(values) / len(values)
        else:
            groups.append({"level": level, "points": [(when, level)]})
    return groups


def _fmt_date(value: Any) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _support_levels(
    candles: list[dict],
    indicators: Indicators,
    config: dict,
    market: str = "KR",
) -> list[dict]:
    """Support candidates below the current price, strongest-nearest order."""

    support_cfg = config["support"]
    price = indicators.price
    step = level_step(config, market, price)
    tol = float(support_cfg.get("cluster_tol_pct") or 1.0)
    lookback = int(support_cfg.get("lookback") or 60)
    exclude = int(support_cfg.get("exclude_recent") or 0)

    pool = candles[-(lookback + exclude): len(candles) - exclude] if exclude else candles[-lookback:]
    if not pool:
        pool = candles[-lookback:]

    levels: list[dict] = []

    # 1) 일봉 저점 레벨 — 실제로 지지가 확인된 가격대
    low_groups = _cluster([(c["date"], float(c["low"])) for c in pool], tol)
    for group in low_groups:
        level = group["level"]
        if level <= 0 or level >= price:
            continue
        members = sorted(group["points"], key=lambda item: item[1])
        first_date = _fmt_date(members[0][0])
        basis = (
            f"저점 {first_date}"
            if len(members) == 1
            else f"저점 {len(members)}회({_fmt_date(members[-1][0])} 등)"
        )
        levels.append({
            "price": _round_step(level, step),
            "raw": round(level, 2),
            "kind": "low",
            "touches": len(members),
            "basis": basis,
        })

    # 2) 저항 전환(브레이크아웃 후 지지) — 깨진 저항의 상단에서 진입
    high_groups = _cluster([(c["date"], float(c["high"])) for c in pool], tol)
    for group in high_groups:
        if len(group["points"]) < 2:
            # 한 번만 닿은 고점은 지지로 보지 않는다(근거 중첩 원칙).
            continue
        top = max(value for _, value in group["points"])
        if top <= 0 or top >= price:
            continue
        when = _fmt_date(max(group["points"], key=lambda item: item[0])[0])
        # 저항을 되돌려 지지로 확인하는 자리 — 저항 바로 '아래'에서 진입한다.
        levels.append({
            "price": _round_step(top, step, "floor") - step,
            "raw": round(top, 2),
            "kind": "flip",
            "touches": len(group["points"]),
            "basis": f"저항전환 {int(round(top)):,}({when})",
        })

    # 3) 이동평균 지지
    for window in support_cfg.get("ma") or []:
        value = indicators.ma.get(str(window))
        if value is None or value <= 0 or value >= price:
            continue
        levels.append({
            "price": _round_step(value, step),
            "raw": round(value, 2),
            "kind": "ma",
            "touches": 1,
            "basis": f"MA{window} {int(round(value)):,}",
        })

    # 같은 가격대의 서로 다른 근거는 하나로 합친다.
    merged: list[dict] = []
    for level in sorted(levels, key=lambda item: -item["price"]):
        if merged and merged[-1]["raw"] and abs(level["raw"] - merged[-1]["raw"]) / merged[-1]["raw"] * 100 <= tol:
            merged[-1]["touches"] += level["touches"]
            if level["basis"] not in merged[-1]["basis"]:
                merged[-1]["basis"] = f"{merged[-1]['basis']} + {level['basis']}"
        else:
            merged.append(level)
    return merged


def _soft_stop(candles: list[dict], price: float, config: dict, market: str = "KR") -> tuple[Optional[float], str]:
    stop_cfg = config["stop"]
    window = int(stop_cfg.get("soft_window") or 10)
    threshold = float(stop_cfg.get("soft_up_bar_pct") or 3.0)
    step = level_step(config, market, price)
    recent = candles[-window:] if len(candles) > window else candles
    for index in range(len(recent) - 1, 0, -1):
        prev_close = float(recent[index - 1]["close"])
        close = float(recent[index]["close"])
        if prev_close <= 0:
            continue
        if (close / prev_close - 1) * 100 >= threshold:
            low = float(recent[index]["low"])
            if 0 < low < price:
                return _round_step(low, step), f"상승 전환봉 {_fmt_date(recent[index]['date'])} 저점"
            break
    lows = [float(candle["low"]) for candle in recent if float(candle["low"]) > 0]
    if not lows:
        return None, "10일 저점 없음"
    return _round_step(min(lows), step), f"최근 {window}거래일 최저가"


def _hard_stop(
    candles: list[dict],
    price: float,
    atr_value: float,
    config: dict,
    market: str = "KR",
    reference: Optional[float] = None,
) -> tuple[Optional[float], str]:
    """구조 손절 + 변동성 하한/상한.

    구조 손절은 그대로 "최근 피벗 저점 − 0.1×ATR"이다(bb-invest §59~72). 다만
    한국 중소형주 일봉은 ATR이 5~9%라 피벗 바로 아래 손절선이 하루 꼬리에 닿는다
    (2026-12-14 실측: 계획 8건 중 7건 손절 터치, 승률 12.5%). 그래서 평단
    기준으로 ① 최소 여유(2×ATR 또는 6% 중 큰 값)를 확보하고 ② 최대 15%까지만
    허용한다 — 얇은 노이즈에는 안 털리고 -30%대 폭락은 진입 전에 잘라낸다.
    두 값은 `scripts/backtest_price_plan.py`의 손절 폭 스윕으로 정했다.
    """

    stop_cfg = config["stop"]
    window = int(stop_cfg.get("hard_window") or 20)
    mult = float(stop_cfg.get("hard_atr_mult") or 0.1)
    step = level_step(config, market, price)
    window = min(window, len(candles))
    start = len(candles) - window
    # 피벗 저점 후보를 최근 순으로 모은 뒤, 현재가에서 노이즈(1 ATR) 안쪽에
    # 붙은 피벗은 건너뛴다. 1봉 확인만 쓰면 상승 3일째의 되돌림 저점이
    # '최근 스윙 저점'으로 잡혀 손절선이 진입가 위로 올라간다
    # (2026-12-10 장중 봉: 12-09 38,100 → Hard 37,950 > 1차 진입 37,100).
    confirm = max(1, int(config["stop"].get("pivot_confirm") or 1))
    min_distance = float(config["stop"].get("pivot_min_atr") or 1.0) * atr_value
    pivots: list[tuple[Any, float]] = []
    for index in range(len(candles) - 1 - confirm, start + confirm, -1):
        low = float(candles[index]["low"])
        if low <= 0:
            continue
        before = [float(candles[index - offset]["low"]) for offset in range(1, confirm + 1)]
        after = [float(candles[index + offset]["low"]) for offset in range(1, confirm + 1)]
        if low < min(before) and low < min(after):
            pivots.append((candles[index]["date"], low))

    pivot = next((item for item in pivots if price - item[1] >= min_distance), None)
    skipped = len(pivots) - 1 if pivot is not None else 0
    if pivot is None and pivots:
        pivot = pivots[0]
        skipped = 0
    if pivot is not None:
        level = pivot[1] - mult * atr_value
        note = f"피벗 저점 {_fmt_date(pivot[0])} {int(round(pivot[1])):,} − {mult:g}×ATR"
        if skipped > 0:
            note += f" (1 ATR 안쪽 피벗 {skipped}개 제외)"
        level, note = _clamp_stop(level, note, price, atr_value, reference, config)
        return _round_step(level, step), note
    lows = [float(candle["low"]) for candle in candles[start:] if float(candle["low"]) > 0]
    if not lows:
        return None, "20일 저점 없음"
    level = min(lows) - mult * atr_value
    level, note = _clamp_stop(
        level, f"최근 {window}거래일 최저가 − {mult:g}×ATR (피벗 미확인)",
        price, atr_value, reference, config,
    )
    return _round_step(level, step), note


def _clamp_stop(
    level: float,
    note: str,
    price: float,
    atr_value: float,
    reference: Optional[float],
    config: dict,
) -> tuple[float, str]:
    """구조 손절을 평단 기준 하한/상한 안으로 당긴다.

    * 하한: ``max(hard_min_atr_mult × ATR, 평단 × hard_min_pct%)`` — 노이즈에
      닿지 않을 만큼 떨어뜨린다.
    * 상한: ``평단 × hard_max_pct%`` — -30%대 손실을 구조적으로 막는다.

    두 값이 0이면(테스트·패리티 모드) 구조 손절을 그대로 둔다.
    """

    stop_cfg = config.get("stop") or {}
    ref = float(reference or price or 0)
    if ref <= 0:
        return level, note
    min_atr = float(stop_cfg.get("hard_min_atr_mult") or 0)
    min_pct = float(stop_cfg.get("hard_min_pct") or 0)
    max_pct = float(stop_cfg.get("hard_max_pct") or 0)
    floor_gap = 0.0
    if min_atr > 0 and atr_value:
        floor_gap = min_atr * atr_value
    floor_gap = max(floor_gap, ref * min_pct / 100)
    cap_gap = ref * max_pct / 100 if max_pct > 0 else None

    distance = ref - level
    if distance <= 0:
        distance = 0.0
    adjusted = distance
    reasons: list[str] = []
    if floor_gap > 0 and adjusted < floor_gap:
        adjusted = floor_gap
        reasons.append(f"최소 여유 {min_atr:g}×ATR·{min_pct:g}% 적용")
    if cap_gap is not None and adjusted > cap_gap:
        adjusted = cap_gap
        reasons.append(f"최대 -{max_pct:g}% 상한 적용")
    if not reasons:
        return level, note
    new_level = ref - adjusted
    suffix = " · ".join(reasons)
    return new_level, f"{note} → 평단 {int(round(ref)):,} 기준 {suffix}"


def _resistance_candidates(
    candles: list[dict],
    indicators: Indicators,
) -> list[tuple[str, str, float]]:
    """기준 목표 후보 — (kind, label, price). kind는 'ma' / 'high'."""

    price = indicators.price
    candidates: list[tuple[str, str, float]] = []
    for window in (20, 50, 60, 120, 200, 240):
        value = indicators.ma.get(str(window))
        if value and value > price:
            candidates.append(("ma", f"MA{window} {int(round(value)):,}", float(value)))

    for label, value in (
        ("120일 전고점", indicators.swing.get("high120")),
        ("52주 고가", indicators.high52w),
    ):
        if value and value > price:
            candidates.append(("high", f"{label} {int(round(value)):,}", float(value)))

    # 최근 120봉 피벗 고점(좌우 1봉보다 높은 봉) — 저항이 여러 번 확인된 가격대
    start = max(1, len(candles) - 120)
    for index in range(start, len(candles) - 1):
        high = float(candles[index]["high"])
        if high <= price:
            continue
        if high > float(candles[index - 1]["high"]) and high > float(candles[index + 1]["high"]):
            when = _fmt_date(candles[index]["date"])
            candidates.append(("high", f"피벗 고점 {int(round(high)):,}({when})", high))
    return candidates


def _base_target(
    candles: list[dict],
    indicators: Indicators,
    config: dict,
    market: str = "KR",
) -> tuple[Optional[dict], list[str]]:
    """기준 목표 — 저항 근거 2개 이상이 1% 이내로 겹치는 가장 가까운 구간."""

    target_cfg = config["target"]
    tol = float(target_cfg.get("base_cluster_tol_pct") or 1.0)
    price = indicators.price
    step = target_step(config, market)
    warnings: list[str] = []

    candidates = _resistance_candidates(candles, indicators)
    if not candidates:
        return None, ["현재가 위 저항 근거 없음 — 목표 산출 불가"]

    groups: list[dict] = []
    for kind, label, value in sorted(candidates, key=lambda item: item[2]):
        for group in groups:
            if group["mean"] > 0 and abs(value - group["mean"]) / group["mean"] * 100 <= tol:
                group["items"].append((kind, label, value))
                group["mean"] = sum(item[2] for item in group["items"]) / len(group["items"])
                break
        else:
            groups.append({"items": [(kind, label, value)], "mean": value})

    ranked: list[tuple[int, int, float, dict]] = []
    for group in groups:
        kinds = {kind for kind, _, _ in group["items"]}
        # 2근거 중첩: 이동평균과 가격 고점처럼 **서로 다른 종류**의 근거가 같은
        # 가격대(1% 이내)에서 겹쳐야 한다. 같은 가격대의 고점이 여러 번 반복된
        # 것은 하나의 근거로 센다(설계 §7-2 · MASTER §43).
        if len(kinds) < 2:
            continue
        # 목표가는 보수적으로 내림(호가 단위) — 상승 여력을 부풀리지 않는다.
        level = _round_step(group["mean"], step, "floor")
        if level <= price:
            continue
        ranked.append((len(kinds), len(group["items"]), -level, group))
    if ranked:
        ranked.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        _, _, neg_level, group = ranked[0]
        labels = [label for _, label, _ in group["items"]][:4]
        return {
            "level": "BASE",
            "price": -neg_level,
            "basis": " + ".join(labels),
            "bases": len(group["items"]),
        }, warnings
    warnings.append("기준 목표 2근거 중첩 실패 — 저항 근거가 1개뿐")
    return None, warnings


def _targets(
    candles: list[dict],
    indicators: Indicators,
    config: dict,
    market: str = "KR",
) -> tuple[Optional[dict], Optional[dict], list[str]]:
    """T1(최근 8일 고가)과 Base(2근거 중첩) 목표."""

    target_cfg = config["target"]
    price = indicators.price
    step = target_step(config, market)
    warnings: list[str] = []

    window = int(target_cfg.get("t1_window") or 8)
    t1_level = None
    highs = [(c["date"], float(c["high"])) for c in candles[-window:] if float(c["high"]) > 0]
    if highs:
        when, top = max(highs, key=lambda item: item[1])
        if top > price:
            t1_level = {
                "level": "T1",
                "price": _round_step(top, step),
                "basis": f"최근 {window}거래일 고가({_fmt_date(when)})",
            }
    if t1_level is None:
        warnings.append("1차 목표(최근 8일 고가)가 현재가 이하 — T1 미설정")

    base_level, base_warnings = _base_target(candles, indicators, config, market)
    warnings.extend(base_warnings)
    if base_level and t1_level and base_level["price"] <= t1_level["price"]:
        warnings.append("기준 목표가 1차 목표보다 낮아 T1 미설정")
        t1_level = None

    bull_level = None
    high52w = indicators.high52w
    if base_level and high52w and high52w > base_level["price"] and price >= base_level["price"]:
        bull_level = {
            "level": "BULL",
            "price": _round_step(high52w, step),
            "basis": "52주 고가(기준 목표 돌파 확인)",
        }
    return t1_level, base_level, warnings


def _score(
    indicators: Indicators,
    *,
    chase_limit: float,
    rr_at_avg: Optional[float],
    support_count: int,
    nearest_distance: Optional[float],
    catalyst_d_day: Optional[int],
    config: dict,
) -> tuple[int, list[dict]]:
    weights = config["score"]
    price = indicators.price
    atr_value = indicators.atr14 or 0
    breakdown: list[dict] = []

    # 1) 현재 가격 위치 (20일선 대비)
    ma20 = indicators.ma.get("20")
    points = 12
    note = "MA20 없음"
    if ma20:
        gap = (price / ma20 - 1) * 100
        if gap <= -5:
            points, note = 25, f"MA20 {gap:+.1f}%"
        elif gap <= 5:
            points, note = 20, f"MA20 {gap:+.1f}%"
        elif gap <= 10:
            points, note = 10, f"MA20 {gap:+.1f}%"
        else:
            points, note = 3, f"MA20 {gap:+.1f}%"
    breakdown.append({"factor": "현재 가격 위치", "points": points,
                      "max": weights["price_position"], "note": note})

    # 2) 핵심 지지선과 거리
    points, note = 3, "지지 미확인"
    if nearest_distance is not None and atr_value:
        atr_gap = nearest_distance / atr_value
        if atr_gap <= 1:
            points = 15
        elif atr_gap <= 2:
            points = 9
        else:
            points = 3
        note = f"최근접 지지 {atr_gap:.1f} ATR"
    breakdown.append({"factor": "핵심 지지선과 거리", "points": points,
                      "max": weights["support_distance"], "note": note})

    # 3) Chase Risk
    if price <= chase_limit:
        points, note = 15, "추격 한도 이내"
    elif price <= chase_limit * 1.01:
        points, note = 8, "추격 한도 +1% 이내"
    else:
        points = 0
        note = f"추격 한도 +{(price / chase_limit - 1) * 100:.1f}% 초과"
    breakdown.append({"factor": "Chase Risk", "points": points,
                      "max": weights["chase_risk"], "note": note})

    # 4) Risk-Reward
    rr = rr_at_avg
    if rr is None:
        points, note = 0, "R/R 미산출"
    elif rr >= 3:
        points, note = 20, f"R/R {rr:.2f}"
    elif rr >= 2:
        points, note = 15, f"R/R {rr:.2f}"
    elif rr >= 1.5:
        points, note = 10, f"R/R {rr:.2f}"
    elif rr >= 1:
        points, note = 5, f"R/R {rr:.2f}"
    else:
        points, note = 0, f"R/R {rr:.2f}"
    breakdown.append({"factor": "Risk-Reward", "points": points,
                      "max": weights["risk_reward"], "note": note})

    # 5) 분할매수 구조
    if support_count >= 2:
        points, note = 10, f"지지 근거 {support_count}개"
    elif support_count == 1:
        points, note = 5, "지지 근거 1개"
    else:
        points, note = 0, "지지 근거 없음"
    breakdown.append({"factor": "분할매수 구조", "points": points,
                      "max": weights["split_structure"], "note": note})

    # 6) 시장환경
    if indicators.market_above_ma20 is None:
        points, note = 3, "지수 데이터 없음(중립)"
    elif indicators.market_above_ma20:
        points, note = 5, "지수 MA20 위"
    else:
        points, note = 2, "지수 MA20 아래"
    breakdown.append({"factor": "시장환경", "points": points,
                      "max": weights["market_regime"], "note": note})

    # 7) Catalyst까지 시간 — 타이밍 근거일 뿐 가격 근거가 아니다
    if catalyst_d_day is None:
        points, note = 3, "확정 촉매 없음"
    elif catalyst_d_day <= 20:
        points, note = 10, f"D-{catalyst_d_day}"
    elif catalyst_d_day <= 60:
        points, note = 7, f"D-{catalyst_d_day}"
    else:
        points, note = 3, f"D-{catalyst_d_day}"
    breakdown.append({"factor": "Catalyst까지 시간", "points": points,
                      "max": weights["catalyst_time"], "note": note})

    total = sum(item["points"] for item in breakdown)
    return max(0, min(100, total)), breakdown


def _rr(base: Optional[float], level: Optional[float], stop: Optional[float]) -> Optional[float]:
    if base is None or level is None or stop is None:
        return None
    risk = level - stop
    if risk <= 0:
        return None
    return round((base - level) / risk, 2)


# 자사주 트랙이 내리는 판정 — 이 트랙의 진입은 '눌림 진입(BUY_READY)'에서만 성립한다.
_BUY_TRACK_ACTIONS = {"BUY_NOW", "BUY_ON_BREAKOUT", "BUY_ON_PULLBACK"}


def _apply_buyback_track(
    action: str,
    action_basis: str,
    buyback: Optional[BuybackPlan],
) -> tuple[str, str, Optional[str]]:
    """자사주 트랙의 허용/금지를 행동 판정에 덮어쓴다(§6.2).

    * ``BUY_READY`` (눌림 진입) — 기존 게이트가 낸 행동을 그대로 둔다.
    * ``CHASE_BAN`` / ``NA`` / ``WATCH`` — 매수 계열 행동은 ``WATCH`` 로 내리고,
      왜 이 트랙에서 살 수 없는지를 근거 문장으로 남긴다.
    """

    if buyback is None:
        return action, action_basis, None
    stage_text = f"자사주 트랙 {buyback.label}"
    if buyback.allowed:
        note = (
            f"{stage_text} — 20일선 {buyback.ma20_gap_pct:+.1f}% · "
            f"20일 중위 거래대금 {(buyback.turnover_20d_median or 0) / 1e8:.1f}억 · "
            f"보유 {buyback.holding}일(최대 {buyback.holding_max}일)"
        )
        return action, action_basis, note
    reason = buyback.reasons[0] if buyback.reasons else buyback.label
    if action in _BUY_TRACK_ACTIONS:
        return (
            "WATCH",
            f"{stage_text} — {reason}",
            f"{stage_text}: 원 계획 {action} → 관찰(눌림 진입 조건 미충족)",
        )
    return action, action_basis, f"{stage_text} — {reason}"


def _pullback_plan(
    *,
    price: float,
    chase_limit: float,
    hard_stop: float,
    base_price: float,
    first_entry: float,
    atr_value: Optional[float],
    ma20: Optional[float],
    config: dict,
) -> Optional[dict]:
    """눌림 지정가 후보 — "지금 살 수 없다면 어느 가격까지 기다릴 것인가".

    지지 기반 1차 진입가가 현재가와 사실상 같으면(0.3 ATR 이내라 1차 분할을
    생략한 경우) 되돌림 목표가 없다. 그때는 **추격 상한**(R/R = k가 되는 최고
    가격)을 눌림 지정가로 준다 — 지금 사면 R/R이 무너지는 자리에서도 "이 가격
    까지 오면 사라"가 성립한다. 지정가 매수는 실행가가 추격 상한 이하이므로
    bb-invest의 Chase Limit 원칙과 충돌하지 않는다.
    """

    cfg = config.get("pullback") or {}
    tol = float(cfg.get("price_tolerance_pct") or 0.5)
    require_trend = bool(cfg.get("require_above_ma20", True))
    # 실행가는 R/R = k 이상이되는 가장 높은 가격(추격 상한)을 넘지 못한다.
    # 지지 기반 1차 진입가가 그보다 위라면(손익비 미달) 지정가는 추격 상한로 내린다.
    if chase_limit <= first_entry:
        limit, kind = chase_limit, "chase"
    else:
        limit, kind = first_entry, "entry"
    if limit < price * (1 - tol / 100):
        pass
    else:
        # 현재가가 이미 지정가 수준이다 → 지금 매수 게이트가 맡는다.
        return None
    if limit <= 0 or limit >= price:
        return None
    gap_pct = round((price / limit - 1) * 100, 2)
    rr_limit = _rr(base_price, limit, hard_stop)
    above_ma20 = (ma20 is None) or (price >= ma20)
    # 추세 조건은 설정이 켤 때만 행동을 막는다. `require_above_ma20: false`면
    # MA20 아래 눌림도 지정가 대기로 인정한다(2026-12-15 백테스트: MA20 아래
    # 지정가 성과가 더 좋았다). 설정을 껐는데 게이트가 계속 막던 버그를 고쳤다.
    if ma20 is not None and require_trend and not above_ma20:
        trend_note = "MA20 아래 — 하락 추세에선 눌림 대기 보류"
    else:
        trend_note = None
    trend_ok = above_ma20 or not require_trend
    atr_gap = (
        round((price - limit) / atr_value, 2)
        if atr_value and atr_value > 0 else None
    )
    where = "1차 진입가" if kind == "entry" else "추격 상한"
    return {
        "limit": limit,
        "kind": kind,
        "gap_pct": gap_pct,
        "atr_gap": atr_gap,
        "rr": rr_limit,
        "basis": f"{where} {limit:,.0f}까지 {gap_pct:.1f}% 눌림 지정가",
        "max_gap_pct": float(cfg.get("max_gap_pct") or 7.0),
        "min_rr": float(cfg.get("min_rr") or 2.0),
        "trend_ok": trend_ok,
        "trend_note": trend_note,
    }


# ──────────────────────────────────────────────────────────────
# 추격 차단
# ──────────────────────────────────────────────────────────────
def _chase_guard(
    candles: list[dict],
    indicators: Indicators,
    config: dict,
    *,
    catalyst_d_day: Optional[int] = None,
) -> dict:
    """이미 오른 종목의 '지금 매수'를 막는 게이트.

    5% 지분 공시는 대개 바닥권에서 나온다. 그런데 공시 전에 이미 5일 +5%
    또는 20일 양수 수익률로 올라 있으면 재료가 가격에 미리 반영된 자리이고,
    D+20 성과가 나빴다(2026-12-15 백테스트 계획 84건: 공시 전 20일 수익률
    0~10% 구간 D+20 평균 -6.83%·+10% 이상 -9.89%(승률 0%), 반면 -20~-10%
    구간 +3.04%·승률 61.8%). 그래서 이런 자리의 `지금 매수`를 `WAIT`으로 내린다.

    예외 두 가지 — 이때는 추격으로 보지 않는다:
    * 수급+일정 교집합: 45~60일 안에 일정 촉매가 있는 종목(``catalyst_d_day``).
    * 선행 수급 동반 눌림: 거래대금 5/60 배수가 기준 이상이면서 10일 고점
      대비 2~6% 눌린 자리(고점 바로 아래·과도한 낙폭은 제외).

    모든 값은 당일까지의 일봉에서만 계산한다(미래 데이터 누출 없음).
    """

    cfg = config.get("chase_guard") or {}
    price = indicators.price
    runup_5d = trailing_return(candles, 5)
    runup_20d = trailing_return(candles, 20)
    ma20 = indicators.ma.get("20")
    ma20_gap = round((price / ma20 - 1) * 100, 2) if ma20 else None
    highs = [float(c["high"]) for c in candles[-10:] if float(c["high"]) > 0]
    off_high = round((price / max(highs) - 1) * 100, 2) if highs else None
    turnover = turnover_ratio(candles)

    profile = {
        "runup_5d_pct": runup_5d,
        "runup_20d_pct": runup_20d,
        "ma20_gap_pct": ma20_gap,
        "off_high10_pct": off_high,
        "turnover_ratio": turnover,
        "catalyst_d_day": catalyst_d_day,
    }

    limits = []
    if runup_5d is not None and runup_5d >= float(cfg.get("runup_5d_pct") or 5.0):
        limits.append(f"5일 {runup_5d:+.1f}%")
    if runup_20d is not None and runup_20d >= float(cfg.get("runup_20d_pct") or 0.0):
        limits.append(f"20일 {runup_20d:+.1f}%")
    ma20_limit = cfg.get("ma20_gap_pct")
    if ma20_limit is not None and ma20_gap is not None and ma20_gap >= float(ma20_limit):
        limits.append(f"MA20 {ma20_gap:+.1f}%")

    exempt: Optional[str] = None
    if bool(cfg.get("exempt_with_catalyst", True)) and catalyst_d_day is not None:
        exempt = f"일정 촉매 D-{catalyst_d_day} 동반"
    elif (
        turnover is not None and turnover >= float(cfg.get("exempt_turnover_min") or 1.2)
        and off_high is not None
        and -float(cfg.get("exempt_pullback_max_pct") or 6.0)
        <= off_high
        <= -float(cfg.get("exempt_pullback_min_pct") or 2.0)
    ):
        exempt = f"수급 {turnover:.1f}배 + 고점 대비 {off_high:.1f}% 눌림"

    hot = bool(limits)
    blocked = hot and exempt is None and bool(cfg.get("enabled", True))
    basis = None
    if blocked:
        basis = (
            f"단기 과열({', '.join(limits)}) — 추격 금지. "
            f"눌림/교집합 확인 후 재검토"
        )
    return {
        **profile,
        "hot": hot,
        "blocked": blocked,
        "exempt": exempt,
        "limits": limits,
        "basis": basis,
    }


# ──────────────────────────────────────────────────────────────
# 메인
# ──────────────────────────────────────────────────────────────
def decide_action(
    *,
    price: float,
    chase_limit: float,
    hard_stop: float,
    rr_at_avg: Optional[float],
    support_count: int,
    first_entry: float,
    t1: Optional[float] = None,
    pullback: Optional[dict] = None,
) -> tuple[str, str]:
    """행동 판정 게이트(설계 §7-2 gate) — 순서가 곧 우선순위다.

    ``pullback``은 ``build_price_plan``이 넘기는 눌림 지정가 정보
    (``limit``·``gap_pct``·``rr``·``max_gap_pct``·``min_rr``·``kind``)다.
    현재가가 추격 상한을 넘어 R/R이 무너지는 자리에서는 "지금 매수" 대신
    **눌림 지정가 대기**를 고른다 — 상한까지 되돌림이 현실적(기본 7%)이고 그
    가격의 R/R이 2 이상일 때만 행동으로 인정한다(2026-12-15 백테스트: 계획 81건
    중 지정가 체결 78건, 되돌림 폭 7% 이내에서 기대값이 가장 좋았다).
    """

    if price < hard_stop:
        return "PASS", "현재가가 Hard Stop 아래 — 구조 붕괴"
    if support_count < 2:
        return "WAIT", "지지 근거 1개뿐 — 2근거 중첩 원칙"
    if price <= chase_limit:
        if rr_at_avg is not None and rr_at_avg < 1:
            return "PASS", f"R/R {rr_at_avg:.2f} < 1"
        if price <= first_entry * 1.005:
            return "BUY_NOW", "현재가가 1차 진입가 이내"
        if t1 is not None and price > t1:
            return "BUY_ON_BREAKOUT", "1차 목표 돌파 후 추격 한도 이내"
        info = pullback or {}
        max_gap = float(info.get("max_gap_pct") or 7.0)
        gap = round((price / first_entry - 1) * 100, 2) if first_entry > 0 else None
        if gap is None or gap <= max_gap:
            return "BUY_ON_PULLBACK", f"1차 진입 {first_entry:,.0f} 되돌림 대기"
        return "WAIT", (
            f"1차 진입가가 {gap:.1f}% 아래 — 눌림 대기 폭({max_gap:g}%) 초과"
        )

    info = pullback or {}
    limit = info.get("limit")
    gap_pct = info.get("gap_pct")
    rr_limit = info.get("rr")
    max_gap = float(info.get("max_gap_pct") or 7.0)
    min_rr = float(info.get("min_rr") or 2.0)
    if limit and gap_pct is not None and gap_pct <= max_gap and info.get("trend_ok", True):
        if rr_limit is not None and rr_limit >= min_rr:
            where = "추격 상한" if info.get("kind") == "chase" else "1차 진입"
            return (
                "BUY_ON_PULLBACK",
                f"현재가 {price:,.0f} > Chase {chase_limit:,.0f} — "
                f"{where} {limit:,.0f}까지 {gap_pct:.1f}% 눌림 지정가 대기(R/R {rr_limit:.2f})",
            )
        return "WAIT", (
            f"눌림가 {limit:,.0f} R/R {rr_limit:.2f} < {min_rr:g} — 손익비 부족"
            if rr_limit is not None else f"눌림가 {limit:,.0f} R/R 미산출"
        )
    if gap_pct is None:
        return "WAIT", f"현재가 {price:,.0f} > Chase {chase_limit:,.0f}"
    if info.get("trend_ok") is False:
        return "WAIT", str(info.get("trend_note") or "추세 미확인 — 눌림 대기 보류")
    return "WAIT", f"추격 상한보다 {gap_pct:.1f}% 위 — 눌림 대기 폭({max_gap:g}%) 초과"


def build_price_plan(
    frame,
    *,
    ticker: str = "",
    market: str = "KR",
    as_of: Optional[date] = None,
    config: Optional[dict] = None,
    benchmark=None,
    catalyst_d_day: Optional[int] = None,
    avg_price: Optional[float] = None,
    avg_price_method: Optional[str] = None,
    event_type: Optional[str] = None,
    buyback_cutoff: Optional[date] = None,
) -> PlanResult:
    """일봉 프레임 → 진입/손절/목표 계획(§7-5 데이터 계약).

    ``event_type`` 이 ``SHARE_BUYBACK`` 이면 2026-12-17 백테스트의 자사주
    트랙(``buyback_rules``)을 함께 계산해 ``plan["buyback"]`` 에 싣고,
    **허용/금지 상태만** 그 규칙으로 덮어쓴다. 진입가·분할·Chase Limit 은 기존
    ATR 기반 계획을 그대로 두므로 다른 소비자(5% 레이더·CLI)의 계약은 바뀌지
    않는다(문서 §6.2 마지막 줄).
    """

    config = config or load_config()
    clean, report = sanitize_history(frame, patch_ohlc=bool(config["data_clean"].get("patch_ohlc", True)))
    notes: list[str] = []
    if report:
        notes.append(report.summary())

    if clean.empty or len(clean) < 30:
        return PlanResult(
            plan=None,
            reason="가격 이력 부족(30봉 미만)" if not clean.empty else "가격 데이터 없음",
            data_notes=notes,
        )

    candles = clean.to_dict("records")
    # 장중 미완성 봉은 종가 계획의 근거가 될 수 없다 — 당일 봉의 거래량이
    # 최근 20봉 중간값의 30% 미만이면 아직 장이 끝나지 않은 것으로 본다.
    if len(candles) >= 21 and as_of is not None:
        last = candles[-1]
        last_date = last.get("date")
        if hasattr(last_date, "isoformat") and last_date == as_of:
            median_volume = sorted(
                int(candle.get("volume") or 0) for candle in candles[-21:-1]
            )[10]
            last_volume = int(last.get("volume") or 0)
            if median_volume > 0 and last_volume < median_volume * 0.3:
                candles = candles[:-1]
                notes.append("장중 미완성 봉 제외 — 직전 종가 기준")
    benchmark_candles = None
    if benchmark is not None:
        if hasattr(benchmark, "to_dict") and hasattr(benchmark, "empty"):
            bench_clean, _ = sanitize_history(benchmark)
            benchmark_candles = bench_clean.to_dict("records")
        else:
            benchmark_candles = list(benchmark)
    indicators = compute_indicators(candles, benchmark=benchmark_candles)
    if indicators is None or indicators.atr14 is None:
        return PlanResult(plan=None, reason="ATR 계산 불가(가격 이력 부족)", data_notes=notes)

    atr_value = indicators.atr14
    price = indicators.price
    step = level_step(config, market, price)
    min_gap = float(config["support"].get("min_gap_atr") or 0.3) * atr_value
    max_gap_pct = float(config["entry"].get("max_gap_pct") or 20)

    levels = _support_levels(candles, indicators, config, market)
    eligible = [
        level for level in levels
        if (price - level["price"]) >= min_gap
        and (price - level["price"]) / price * 100 <= max_gap_pct
    ]
    nearest = levels[0] if levels else None

    # 1차 진입은 '실제 지지가 확인된 저점'에서, 2차는 그 아래 다음 레벨에서.
    entries: list[dict] = []
    split = list(config["entry"].get("split") or [0.5, 0.5])
    if nearest is not None and (price - nearest["price"]) < min_gap:
        # 지지가 현재가 바로 아래 → 1차 진입 생략(설계 §7-2 gap_e1_min_atr)
        entries = [{
            "price": _round_step(price, step, "floor"),
            "weight": 1.0,
            "basis": f"현재가 바로 아래 지지({nearest['basis']}) — 1차 생략",
        }]
        notes.append("지지가 0.3 ATR 이내 — 1차 분할 생략")
    else:
        first = next((level for level in eligible if level["kind"] == "low"), None)
        if first is None and eligible:
            first = eligible[0]
        if first is not None:
            entries.append({
                "price": first["price"],
                "weight": float(split[0]) if len(split) > 1 else 1.0,
                "basis": first["basis"],
            })
            second = next(
                (level for level in eligible
                 if level["price"] <= first["price"] - min_gap and level["price"] < first["price"]),
                None,
            )
            if second is not None and len(split) > 1:
                entries.append({
                    "price": second["price"],
                    "weight": float(split[1]),
                    "basis": second["basis"],
                })

    if not entries:
        return PlanResult(
            plan=None,
            reason="진 지지 레벨 없음(현재가 아래 근거 부족)",
            indicators=indicators,
            data_notes=notes,
        )

    soft_stop, soft_basis = _soft_stop(candles, price, config, market)
    t1, base, target_warnings = _targets(candles, indicators, config, market)
    notes.extend([warning for warning in target_warnings if warning not in notes])

    # 손절선 아래에서 추가 진입하는 계획은 아니다. Hard Stop은 평단 기준으로
    # 하한/상한이 걸리므로, 평단 → 손절 → 진입 필터 → 평단 순으로 한두 번만
    # 맞춰 수렴시킨다(수렴하지 않는 입력은 없다: 필터는 '손절 위'만 남긴다).
    hard_stop: Optional[float] = None
    hard_basis: str = ""
    avg_entry = 0.0
    for _ in range(3):
        if len(entries) == 1:
            entries[0]["weight"] = 1.0
        weight_sum = sum(entry["weight"] for entry in entries) or 1.0
        avg_entry = round(
            sum(entry["price"] * entry["weight"] for entry in entries) / weight_sum, 2
        )
        hard_stop, hard_basis = _hard_stop(
            candles, price, atr_value, config, market, reference=avg_entry
        )
        if hard_stop is None:
            return PlanResult(plan=None, reason="Hard Stop 산출 불가(저점 데이터 없음)",
                              indicators=indicators, data_notes=notes)
        below_stop = [entry for entry in entries if entry["price"] <= hard_stop]
        if not below_stop:
            break
        entries = [entry for entry in entries if entry["price"] > hard_stop]
        notes.append(f"Hard Stop 아래 진입 후보 {len(below_stop)}개 제외")
        if not entries:
            return PlanResult(
                plan=None,
                reason="진입 후보가 Hard Stop 아래 — 행동가격 산출 불가",
                indicators=indicators,
                data_notes=notes,
            )
    if soft_stop is not None and soft_stop <= hard_stop:
        notes.append("Soft Stop이 Hard Stop 아래 — Soft 미설정")
        soft_stop = None

    if base is None:
        return PlanResult(
            plan=None,
            reason="기준 목표 2근거 중첩 실패 — 행동가격 산출 불가",
            indicators=indicators,
            data_notes=notes,
        )

    if base["price"] <= avg_entry * 1.01:
        return PlanResult(
            plan=None,
            reason="기준 목표가 평단 대비 여력 없음 — 행동가격 산출 불가",
            indicators=indicators,
            data_notes=notes,
        )

    k = float(config["chase_limit"].get("min_rr") or 2.0)
    chase_raw = (base["price"] + k * hard_stop) / (1 + k)
    chase_limit = _round_step(chase_raw, step, str(config["chase_limit"].get("round_mode") or "floor"))

    rr = {
        "at_price": _rr(base["price"], price, hard_stop),
        "at_chase": _rr(base["price"], chase_limit, hard_stop),
        "at_avg": _rr(base["price"], avg_entry, hard_stop),
    }

    support_count = len(levels)
    distance = (price - nearest["price"]) if nearest else None
    score, breakdown = _score(
        indicators,
        chase_limit=chase_limit,
        rr_at_avg=rr["at_avg"],
        support_count=support_count,
        nearest_distance=distance,
        catalyst_d_day=catalyst_d_day,
        config=config,
    )

    pullback = _pullback_plan(
        price=price,
        chase_limit=chase_limit,
        hard_stop=hard_stop,
        base_price=base["price"],
        first_entry=entries[0]["price"],
        atr_value=atr_value,
        ma20=indicators.ma.get("20"),
        config=config,
    )

    action, action_basis = decide_action(
        price=price,
        chase_limit=chase_limit,
        hard_stop=hard_stop,
        rr_at_avg=rr["at_avg"],
        support_count=support_count,
        first_entry=entries[0]["price"],
        t1=t1["price"] if t1 else None,
        pullback=pullback,
    )

    # 추격 차단 — 게이트를 통과한 "지금 매수"·"돌파 추격"도 이미 오른 자리면 내린다.
    # 자사주 이벤트는 2026-12-17 백테스트의 자사주 트랙(buyback_rules)이 추격을
    # 판정하므로 이 게이트를 적용하지 않는다(두 백테스트의 표본·규칙이 다르다).
    chase_guard = _chase_guard(candles, indicators, config, catalyst_d_day=catalyst_d_day)
    buyback: Optional[BuybackPlan] = None
    if str(event_type or "").upper() == "SHARE_BUYBACK":
        buyback = judge_buyback(
            candles,
            cutoff=buyback_cutoff or as_of,
            today=as_of,
            config=config,
        )
    demote = {str(action).upper() for action in (config.get("chase_guard") or {}).get("demote_actions") or []}
    demoted = chase_guard["blocked"] and action in demote and buyback is None
    if demoted:
        action, action_basis = "WAIT", chase_guard["basis"]

    # 자사주 트랙 — 허용/금지 상태만 덮어쓴다(진입가 계산은 그대로).
    action, action_basis, buyback_note = _apply_buyback_track(action, action_basis, buyback)

    if t1 and price > t1["price"]:
        setup = "BREAKOUT"
    elif catalyst_d_day is not None and catalyst_d_day <= 20:
        setup = "EVENT"
    elif price > avg_entry:
        setup = "PULLBACK"
    else:
        setup = "BASE"

    confidence = "LOW"
    if score >= 60 and len(target_base_bases(base)) >= 3:
        confidence = "HIGH"
    elif score >= 40:
        confidence = "MEDIUM"

    warnings = list(dict.fromkeys(notes))
    if as_of is not None and indicators.price_asof:
        try:
            price_day = date.fromisoformat(str(indicators.price_asof)[:10])
            lag = (as_of - price_day).days
        except ValueError:
            lag = 0
        if lag > 7:
            warnings.append(f"가격 기준일 {lag}일 지연({indicators.price_asof}) — 캐시 갱신 필요")
    warnings.append("이벤트는 타이밍 근거일 뿐 가격 근거가 아님")
    if chase_guard["hot"]:
        if demoted:
            warnings.append(f"단기 과열 추격 차단({', '.join(chase_guard['limits'])}) — 관망")
        elif chase_guard["exempt"]:
            warnings.append(f"단기 과열이나 {chase_guard['exempt']} — 매수 허용")
        elif chase_guard["blocked"]:
            warnings.append(
                f"단기 과열({', '.join(chase_guard['limits'])}) — 즉시 매수 금지, 눌림 지정가만"
            )
    warnings.append("현재가는 일봉 종가 기준(장중 시세 아님)")
    if buyback_note:
        warnings.append(buyback_note)
    if buyback is not None:
        warnings.extend(buyback.warnings)
    if avg_price and str(avg_price_method or "").upper() in {"VWAP_ESTIMATE", ""}:
        warnings.append("세력 평단은 VWAP 추정 — 지지 근거로 쓰지 않음")
    if indicators.market_above_ma20 is None:
        warnings.append("시장 지수 데이터 없음 — 시장환경 3점 중립")
    warnings.append("펀더멘털 손절은 범위 밖(bb-invest 판단 몫)")

    plan = {
        "action": action,
        "action_basis": action_basis,
        "setup": setup,
        "confidence": confidence,
        "entry_score": score,
        "score_breakdown": breakdown,
        "ticker": ticker,
        "market": market,
        "price": price,
        "price_asof": indicators.price_asof,
        "atr14": atr_value,
        "atr_method": indicators.atr_method,
        "ma": {key: value for key, value in indicators.ma.items()
               if key in {"20", "60", "120", "240"}},
        "high52w": indicators.high52w,
        "low52w": indicators.low52w,
        "entries": entries,
        "avg_entry": avg_entry,
        "chase_limit": chase_limit,
        "chase_basis": f"R/R ≥ {k:g} 해 (Base {base['price']:,.0f}, Hard {hard_stop:,.0f})",
        "pullback": pullback,
        "chase_guard": chase_guard,
        "soft_stop": soft_stop,
        "soft_basis": soft_basis,
        "hard_stop": hard_stop,
        "hard_basis": hard_basis,
        "fundamental_stop": None,
        "targets": [
            t1 or {"level": "T1", "price": None, "basis": "미설정"},
            base,
            {"level": "BULL", "price": None, "basis": "중간 저항 돌파 확인 시에만"},
        ],
        "rr": rr,
        # 자사주 취득결정 트랙 판정(2026-12-17 백테스트 §6.1) — 다른 이벤트는 None.
        "buyback": buyback.as_dict() if buyback is not None else None,
        "holding": {
            "base": buyback.holding if (buyback is not None and buyback.allowed)
                    else int(config["holding"].get("base") or 10),
            "max": buyback.holding_max if (buyback is not None and buyback.allowed)
                   else int(config["holding"].get("max") or 20),
        },
        "supports": [
            {"price": level["price"], "kind": level["kind"], "basis": level["basis"]}
            for level in levels[:6]
        ],
        "catalyst_d_day": catalyst_d_day,
        "warnings": warnings,
    }
    return PlanResult(plan=plan, indicators=indicators, data_notes=notes)


def target_base_bases(base: Optional[dict]) -> list[str]:
    if not base:
        return []
    return [part.strip() for part in str(base.get("basis") or "").split("+") if part.strip()]


def plan_summary(plan: Optional[dict]) -> str:
    """한 줄 요약 — 미니앱 카드·CLI가 같은 문구를 쓴다."""

    if not plan:
        return "계획 없음"
    entries = plan.get("entries") or []
    entry_text = " / ".join(f"{entry['price']:,.0f}" for entry in entries) or "–"
    rr = (plan.get("rr") or {}).get("at_avg")
    parts = [
        str(plan.get("action") or "–"),
        f"진입 {entry_text}",
        f"손절 {plan.get('hard_stop'):,.0f}" if plan.get("hard_stop") else "손절 –",
    ]
    if rr is not None:
        parts.append(f"R/R {rr:.2f}")
    return " · ".join(parts)
