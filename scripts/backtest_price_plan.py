"""진입·손절 파라미터 백테스트 — 실제 일봉 캐시로 계획 전후 성과를 비교한다.

왜 필요한가
-----------
2026-12-14 실측에서 한국 고영향 5% 공시 계획 8건 중 7건이 Hard Stop 터치로
끝났다(승률 12.5%). 손절선이 피벗 저점 − 0.1 ATR 이라 한국 중소형주 일봉
변동성(ATR 5~8%)에서는 하루 꼬리만으로도 닿는 두께였다. 반대로 손절선을
무작정 넓히면 -30%대 폭락을 못 막는다. 이 스크립트가 그 사이를 실측으로
정한다.

방식
----
1. `site/data/radar/kr_five_pct.json`의 실제 게이트 결과(HIGH_IMPACT/WATCH)를
   사건 표본으로 쓴다. event_date는 공시 접수일이다.
2. 각 사건 시점까지의 일봉만으로 `build_price_plan`을 다시 돌려 **그날 화면에
   떴을 계획**을 재현한다(미래 데이터 누출 없음).
3. 두 가지 실행을 시뮬레이션한다.
   * ``hold`` — 접수일 종가에 바로 진입, D+20 종가까지 보유. 저가가 Hard Stop에
     닿으면 그 가격에 청산(갭하락이면 시가 체결).
   * ``limit`` — 1차 진입가에 지정가 주문을 최대 10거래일 걸어 두고, 닿으면
     체결 후 위와 같이 관리. 안 닿으면 미체결.
4. 손절 폭 스윕(고정 %·ATR 배수)으로 폭별 기대값을 비교해 결론을 낸 뒤,
   수정 전·후 설정을 같은 표본에 다시 돌려 최종 비교표를 만든다.

    python scripts/backtest_price_plan.py --sweep
    python scripts/backtest_price_plan.py --config config/price_plan.yaml --json out.json
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from event_radar.price_plan import build_price_plan, load_config  # noqa: E402
from event_radar.prices.sanity import sanitize_history  # noqa: E402


# ──────────────────────────────────────────────────────────────
# 표본
# ──────────────────────────────────────────────────────────────
def _cache_path(ticker: str) -> Path:
    clean = ticker.replace("^", "_").replace(".", "_").upper()
    return ROOT / "data" / "cache" / "prices" / f"{clean}.csv"


def _candles(ticker: str) -> list[dict]:
    path = _cache_path(ticker)
    if not path.exists():
        return []
    frame = pd.read_csv(path)
    frame["date"] = pd.to_datetime(frame["date"]).dt.date
    frame = frame.sort_values("date").reset_index(drop=True)
    clean, _ = sanitize_history(frame)
    if clean.empty:
        return []
    return clean.to_dict("records")


def _overlap_tickers() -> dict[str, list[str]]:
    """티커 → 촉매 일자 목록 (5%가 아닌 일정 이벤트, canonical 기준)."""

    events_path = ROOT / "data" / "canonical" / "events.csv"
    map_path = ROOT / "data" / "derived" / "event_security_map.csv"
    if not events_path.exists() or not map_path.exists():
        return {}
    events = pd.read_csv(events_path, usecols=[
        "event_id", "event_type", "window_start", "event_date", "source_name", "status",
    ])
    events = events[
        (events["event_type"] != "5PCT_OWNERSHIP")
        & (events["source_name"] != "DART_5PCT")
        & (events["status"] != "CANCELLED")
    ]
    mapping = pd.read_csv(map_path, usecols=["event_id", "ticker"])
    merged = events.merge(mapping, on="event_id", how="inner")
    merged["window_start"] = merged["window_start"].fillna(merged["event_date"])
    result: dict[str, list[str]] = {}
    for row in merged.itertuples(index=False):
        ticker = str(row.ticker or "").strip()
        when = str(row.window_start or "").strip()[:10]
        if ticker and when and when != "nan":
            result.setdefault(ticker, []).append(when)
    return result


@dataclass
class Sample:
    event_id: str
    ticker: str
    company: str
    event_date: date
    signal_class: str
    overlap: bool
    catalysts: list[str] = field(default_factory=list)


def load_samples(
    *,
    market: str = "KR",
    classes: tuple[str, ...] = ("HIGH_IMPACT", "WATCH"),
    overlap_only: bool = False,
    horizon: int = 20,
    as_of: Optional[date] = None,
) -> list[Sample]:
    path = ROOT / "site" / "data" / "radar" / f"{market.lower()}_five_pct.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    catalogs = _overlap_tickers()
    today = as_of or date.today()
    samples: list[Sample] = []
    for row in payload.get("rows", []):
        if row.get("signal_class") not in classes:
            continue
        ticker = str(row.get("ticker") or "").strip()
        if not ticker:
            continue
        try:
            event_day = date.fromisoformat(str(row.get("event_date"))[:10])
        except ValueError:
            continue
        candles = _candles(ticker)
        if not candles:
            continue
        forward = [c for c in candles if c["date"] > event_day]
        if len(forward) < horizon:
            continue
        catalysts = [d for d in catalogs.get(ticker, [])
                     if event_day < date.fromisoformat(d) <= event_day + timedelta(days=45)]
        samples.append(Sample(
            event_id=row.get("event_id", ""),
            ticker=ticker,
            company=row.get("company", ""),
            event_date=event_day,
            signal_class=row["signal_class"],
            overlap=bool(catalysts),
            catalysts=sorted(catalysts),
        ))
    if overlap_only:
        samples = [s for s in samples if s.overlap]
    return samples


# ──────────────────────────────────────────────────────────────
# 시뮬레이션
# ──────────────────────────────────────────────────────────────
def _exit_price(candle: dict, stop: float) -> float:
    """손절 체결가 — 갭하락이면 시가, 아니면 손절가."""

    open_price = float(candle.get("open") or candle["close"])
    return min(stop, open_price) if open_price > 0 else stop


def _action_trade(plan: dict, forward: list[dict], base_close: float, horizon: int, limit_days: int) -> dict:
    """계획이 권한 행동을 그대로 실행했을 때의 손익.

    BUY_NOW → 종가 진입 / BUY_ON_PULLBACK → 추천 지정가 대기 / 그 외 → 거래 없음.
    """

    action = plan.get("action")
    if action == "BUY_NOW":
        trade = _hold_trade(forward, base_close, plan.get("hard_stop"), horizon)
        trade["entry"] = base_close
        return trade
    if action == "BUY_ON_PULLBACK":
        info = plan.get("pullback") or {}
        limit = info.get("limit")
        if not limit:
            return {"return_pct": None, "exit": "NO_LIMIT", "days": 0}
        trade = _limit_trade(forward, float(limit), plan.get("hard_stop"), horizon, limit_days)
        trade["entry"] = float(limit)
        return trade
    return {"return_pct": None, "exit": "NO_TRADE", "days": 0}


def _hold_trade(
    forward: list[dict],
    entry: float,
    stop: Optional[float],
    horizon: int,
) -> dict:
    """진입가 → D+20 종가, 도중 저가가 손절가에 닿으면 청산."""

    path = forward[:horizon]
    for offset, candle in enumerate(path, start=1):
        kicker = float(candle["low"])
        if stop is not None and kicker <= stop:
            price = _exit_price(candle, stop)
            return {
                "return_pct": round((price / entry - 1) * 100, 2),
                "exit": "STOP",
                "days": offset,
            }
    if not path:
        return {"return_pct": None, "exit": "NO_DATA", "days": 0}
    close = float(path[-1]["close"])
    return {
        "return_pct": round((close / entry - 1) * 100, 2),
        "exit": "TIME",
        "days": len(path),
    }


def _limit_trade(
    forward: list[dict],
    limit_price: float,
    stop: Optional[float],
    horizon: int,
    limit_days: int,
) -> dict:
    """1차 진입가 지정가 체결 후 관리. 체결 없으면 NO_FILL."""

    fill_index = None
    fill_price = None
    for index, candle in enumerate(forward[:limit_days]):
        open_price = float(candle.get("open") or candle["close"])
        if float(candle["low"]) <= limit_price:
            # 지정가보다 시가가 낮으면 시가 체결이 현실적이다.
            fill_price = min(limit_price, open_price) if open_price > 0 else limit_price
            fill_index = index
            break
    if fill_index is None:
        return {"return_pct": None, "exit": "NO_FILL", "days": 0}

    remaining = horizon - fill_index
    if remaining <= 0:
        return {"return_pct": None, "exit": "NO_DATA", "days": 0}
    trade = _hold_trade(forward[fill_index:], fill_price, stop, remaining)
    trade["fill_day"] = fill_index
    return trade


def _metrics(returns: list[float]) -> dict:
    if not returns:
        return {"n": 0, "avg": None, "median": None, "win_rate": None,
                "worst": None, "best": None, "stdev": None}
    return {
        "n": len(returns),
        "avg": round(statistics.mean(returns), 2),
        "median": round(statistics.median(returns), 2),
        "win_rate": round(sum(1 for r in returns if r > 0) / len(returns) * 100, 1),
        "worst": round(min(returns), 2),
        "best": round(max(returns), 2),
        "stdev": round(statistics.stdev(returns), 2) if len(returns) > 1 else None,
    }


def _frame(candles: list[dict]) -> pd.DataFrame:
    frame = pd.DataFrame(candles)
    for column in ("open", "high", "low", "close"):
        if column not in frame:
            frame[column] = frame["close"]
    if "volume" not in frame:
        frame["volume"] = 0
    frame["adj_close"] = frame.get("adj_close", frame["close"])
    return frame


@dataclass
class Evaluation:
    label: str
    hold: dict
    limit: dict
    actions: dict
    no_plan: int
    action: dict = field(default_factory=dict)
    plans: list[dict] = field(default_factory=list)
    trades: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "label": self.label,
            "hold": self.hold,
            "limit": self.limit,
            "action": self.action,
            "actions": self.actions,
            "no_plan": self.no_plan,
            "n_samples": len(self.plans) + self.no_plan,
        }


def evaluate(
    samples: list[Sample],
    config: dict,
    *,
    label: str,
    horizon: int = 20,
    limit_days: int = 10,
) -> Evaluation:
    hold_returns: list[float] = []
    limit_returns: list[float] = []
    action_returns: list[float] = []
    actions: dict[str, int] = {}
    no_plan = 0
    plans: list[dict] = []
    trades: list[dict] = []

    for sample in samples:
        candles = _candles(sample.ticker)
        base_index = next(
            (i for i, c in enumerate(candles) if c["date"] >= sample.event_date), None
        )
        if base_index is None or base_index < 40:
            no_plan += 1
            continue
        window = candles[: base_index + 1]
        result = build_price_plan(
            _frame(window),
            ticker=sample.ticker,
            market="KR",
            as_of=candles[base_index]["date"],
            config=config,
        )
        if not result.ok:
            no_plan += 1
            plans.append({"ticker": sample.ticker, "date": sample.event_date.isoformat(),
                          "action": None, "reason": result.reason})
            continue
        plan = result.plan
        actions[plan["action"]] = actions.get(plan["action"], 0) + 1
        forward = candles[base_index + 1:]
        base_close = float(candles[base_index]["close"])
        stop = plan.get("hard_stop")
        first_entry = float(plan["entries"][0]["price"])

        hold = _hold_trade(forward, base_close, stop, horizon)
        limit = _limit_trade(forward, first_entry, stop, horizon, limit_days)
        acted = _action_trade(plan, forward, base_close, horizon, limit_days)
        chase_price = float(plan.get("chase_limit") or 0)
        chase_trade = (
            _limit_trade(forward, chase_price, stop, horizon, limit_days)
            if 0 < chase_price < base_close else
            {"return_pct": None, "exit": "NO_LEVEL", "days": 0}
        )
        if hold["return_pct"] is not None:
            hold_returns.append(hold["return_pct"])
        if limit["return_pct"] is not None:
            limit_returns.append(limit["return_pct"])
        if acted["return_pct"] is not None:
            action_returns.append(acted["return_pct"])
        plans.append({
            "ticker": sample.ticker,
            "company": sample.company,
            "date": sample.event_date.isoformat(),
            "signal_class": sample.signal_class,
            "overlap": sample.overlap,
            "action": plan["action"],
            "action_basis": plan.get("action_basis"),
            "supports": len(plan.get("supports") or []),
            "ma20": (plan.get("ma") or {}).get("20"),
            "above_ma20": (
                None if not (plan.get("ma") or {}).get("20")
                else plan["price"] >= plan["ma"]["20"]
            ),
            "ma20_gap_note": (plan.get("score_breakdown") or [{}])[0].get("note"),
            "price": plan["price"],
            "atr_pct": round((plan.get("atr14") or 0) / plan["price"] * 100, 2),
            "first_entry": first_entry,
            "avg_entry": plan["avg_entry"],
            "hard_stop": stop,
            "stop_pct": round((stop / plan["avg_entry"] - 1) * 100, 2),
            "chase_limit": plan["chase_limit"],
            "gap_to_entry_pct": round((plan["price"] / first_entry - 1) * 100, 2),
            "rr_at_avg": (plan.get("rr") or {}).get("at_avg"),
            "pullback_limit": (plan.get("pullback") or {}).get("limit"),
            "pullback_gap": (plan.get("pullback") or {}).get("gap_pct"),
            "pullback_kind": (plan.get("pullback") or {}).get("kind"),
            "chase_gap_pct": round((plan["price"] / chase_price - 1) * 100, 2) if chase_price else None,
            "chase_trade": chase_trade,
            "hold": hold,
            "limit": limit,
            "acted": acted,
        })
        trades.append({
            "ticker": sample.ticker,
            "date": sample.event_date.isoformat(),
            "action": plan["action"],
            "hold": hold["return_pct"],
            "limit": limit["return_pct"],
            "acted": acted["return_pct"],
            "exit": hold["exit"],
            "limit_exit": limit["exit"],
            "acted_exit": acted["exit"],
            "atr_pct": round((plan.get("atr14") or 0) / plan["price"] * 100, 2),
            "stop_pct": round((stop / plan["avg_entry"] - 1) * 100, 2),
        })

    hold_stats = _metrics(hold_returns)
    hold_stops = sum(1 for p in plans if (p.get("hold") or {}).get("exit") == "STOP")
    hold_stats["stop_hits"] = hold_stops
    limit_stats = _metrics(limit_returns)
    limit_stats["no_fill"] = sum(
        1 for p in plans if (p.get("limit") or {}).get("exit") == "NO_FILL"
    )
    action_stats = _metrics(action_returns)
    action_stats["trades"] = len(action_returns)
    action_stats["no_trade"] = len(plans) - len(action_returns)
    return Evaluation(
        label=label,
        hold=hold_stats,
        limit=limit_stats,
        actions=actions,
        no_plan=no_plan,
        plans=plans,
        trades=trades,
        action=action_stats,
    )


# ──────────────────────────────────────────────────────────────
# 손절 폭 스윕 — 진입 방식과 무관하게 '폭' 자체의 기대값
# ──────────────────────────────────────────────────────────────
def sweep(
    samples: list[Sample],
    config: dict,
    *,
    horizon: int = 20,
) -> list[dict]:
    """접수일 종가 진입 고정, 손절 폭만 바꿔가며 성과를 비교한다."""

    widths: list[tuple[str, Any]] = [
        (f"-{pct}%", ("pct", pct)) for pct in (3, 5, 6, 8, 10, 12, 15, 20)
    ] + [
        (f"{mult}×ATR", ("atr", mult)) for mult in (1.0, 1.5, 2.0, 2.5, 3.0)
    ] + [
        # max(ATR 배수, 최소 %) → 상한 % 조합 — 설계 후보
        (f"max({mult}ATR,{floor}%)≤{cap}%", ("combo", mult, floor, cap))
        for mult, floor, cap in (
            (1.5, 6, 12), (1.5, 5, 10), (2.0, 6, 12), (2.0, 6, 15),
            (2.0, 8, 12), (2.5, 6, 15),
        )
    ] + [("무손절", None)]

    rows: list[dict] = []
    prepared: list[tuple[float, list[dict], float]] = []
    for sample in samples:
        candles = _candles(sample.ticker)
        base_index = next(
            (i for i, c in enumerate(candles) if c["date"] >= sample.event_date), None
        )
        if base_index is None or base_index < 40:
            continue
        result = build_price_plan(
            _frame(candles[: base_index + 1]),
            ticker=sample.ticker,
            market="KR",
            as_of=candles[base_index]["date"],
            config=config,
        )
        if not result.ok:
            continue
        atr_value = result.plan.get("atr14") or 0
        prepared.append((
            float(candles[base_index]["close"]),
            candles[base_index + 1:],
            atr_value,
        ))

    for label, rule in widths:
        returns: list[float] = []
        stops = 0
        for entry, forward, atr_value in prepared:
            if rule is None:
                stop = None
            elif rule[0] == "pct":
                stop = entry * (1 - rule[1] / 100)
            elif rule[0] == "atr":
                if not atr_value:
                    continue
                stop = entry - rule[1] * atr_value
            else:  # combo — max(ATR 배수, 최소 %)를 상한 %로 자른다
                if not atr_value:
                    continue
                _, mult, floor_pct, cap_pct = rule
                distance = max(mult * atr_value, entry * floor_pct / 100)
                distance = min(distance, entry * cap_pct / 100)
                stop = entry - distance
            trade = _hold_trade(forward, entry, stop, horizon)
            if trade["return_pct"] is None:
                continue
            returns.append(trade["return_pct"])
            if trade["exit"] == "STOP":
                stops += 1
        stats = _metrics(returns)
        stats["label"] = label
        stats["stop_hits"] = stops
        stats["stop_rate"] = round(stops / len(returns) * 100, 1) if returns else None
        rows.append(stats)
    return rows


def _table(rows: list[dict], columns: list[str]) -> str:
    header = " | ".join(columns)
    lines = [header, "-" * len(header)]
    for row in rows:
        cells = []
        for column in columns:
            value = row.get(column)
            cells.append("–" if value is None else str(value))
        lines.append(" | ".join(cells))
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=None)
    parser.add_argument("--market", default="KR")
    parser.add_argument("--classes", default="HIGH_IMPACT,WATCH")
    parser.add_argument("--overlap-only", action="store_true")
    parser.add_argument("--horizon", type=int, default=20)
    parser.add_argument("--limit-days", type=int, default=10)
    parser.add_argument("--sweep", action="store_true")
    parser.add_argument("--label", default="current")
    parser.add_argument("--json", default=None)
    args = parser.parse_args()

    config = load_config(args.config)
    classes = tuple(part.strip() for part in args.classes.split(",") if part.strip())
    samples = load_samples(
        market=args.market, classes=classes,
        overlap_only=args.overlap_only, horizon=args.horizon,
    )
    print(f"samples: {len(samples)} "
          f"(overlap {sum(1 for s in samples if s.overlap)}) "
          f"classes={classes} horizon=D+{args.horizon}")

    payload: dict[str, Any] = {"samples": len(samples)}

    if args.sweep:
        rows = sweep(samples, config, horizon=args.horizon)
        print("\n[손절 폭 스윕 · 접수일 종가 진입]")
        print(_table(rows, ["label", "n", "avg", "median", "win_rate", "worst", "best",
                            "stop_rate", "stdev"]))
        payload["sweep"] = rows

    evaluation = evaluate(samples, config, label=args.label,
                          horizon=args.horizon, limit_days=args.limit_days)
    print(f"\n[{evaluation.label}] 계획 없음 {evaluation.no_plan} / "
          f"행동분포 {evaluation.actions}")
    print("\n[즉시 진입 · D+20]")
    print(_table([evaluation.hold],
                 ["label", "n", "avg", "median", "win_rate", "worst", "best", "stop_hits"]))
    print("\n[1차 진입가 지정가 · D+20]")
    print(_table([evaluation.limit],
                 ["label", "n", "avg", "median", "win_rate", "worst", "best", "no_fill"]))
    print("\n[계획 권고 행동 실행 · D+20]")
    print(_table([evaluation.action],
                 ["label", "n", "avg", "median", "win_rate", "worst", "best",
                  "trades", "no_trade"]))
    payload["evaluation"] = evaluation.as_dict()
    payload["plans"] = evaluation.plans

    if args.json:
        Path(args.json).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        print(f"\nwrote {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
