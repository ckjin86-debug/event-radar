"""온디맨드 진입가·손절가·목표가 — 한 종목만 계산하는 CLI.

    python -m event_radar.price_plan_cli --ticker 001450
    python -m event_radar.price_plan_cli 현대해상 --json
    python -m event_radar.price_plan_cli NVDA --no-refresh

"이 종목 진입가 뽑아줘" 요청은 이 경로로 처리한다. 파이프라인처럼 시장
전체를 훑지 않고, 이름 또는 코드 하나만 받아 가격 캐시(필요하면 최근
구간 복구)에서 일봉을 읽어 :mod:`event_radar.price_plan` 계산기만 돌린다.
LLM 호출·토큰 없음.
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CACHE = ROOT / "data" / "cache" / "prices"
LISTED_KR = ROOT / "data" / "cache" / "listed_companies_kr.csv"

BENCHMARKS = {"KR": "_KS11", "US": "_GSPC"}
KR_TICKER_RE = re.compile(r"^\d[0-9A-Z]{5}$")


def resolve_ticker(value: str) -> tuple[str, str]:
    """이름 또는 코드 → (ticker, market). 국내 사전에 없으면 미국 심볼."""

    text = (value or "").strip()
    if not text:
        return "", "KR"
    if KR_TICKER_RE.fullmatch(text.upper()):
        return text.upper(), "KR"
    if LISTED_KR.exists():
        try:
            import pandas as pd

            frame = pd.read_csv(LISTED_KR).fillna("")
            exact = frame[frame["company"].astype(str).str.strip() == text]
            if exact.empty:
                exact = frame[frame["company"].astype(str).str.contains(re.escape(text), na=False)]
            if not exact.empty:
                return str(exact.iloc[0]["ticker"]).strip().upper(), "KR"
        except Exception:
            pass
    return text.upper(), "US"


def _load_frame(provider, ticker: str, as_of: date, lookback_days: int = 520):
    start = as_of - timedelta(days=lookback_days)
    return provider.history(ticker, start, as_of)


def _fmt(value) -> str:
    if value is None:
        return "–"
    if isinstance(value, float) and abs(value) >= 100:
        return f"{value:,.0f}"
    if isinstance(value, float):
        return f"{value:,.2f}"
    return str(value)


def render(plan: dict, *, market: str) -> str:
    unit = "원" if market == "KR" else "달러"
    lines: list[str] = []
    targets = {item.get("level"): item for item in plan.get("targets") or []}
    lines.append(
        f"[{(plan.get('ticker') or '')}] {plan.get('price_asof')} 종가 기준 {_fmt(plan.get('price'))} {unit}"
    )
    lines.append(
        f"FINAL ACTION: {plan.get('action')} — {plan.get('action_basis')}  "
        f"(Setup {plan.get('setup')}, Confidence {plan.get('confidence')}, Entry Score {plan.get('entry_score')}/100)"
    )
    lines.append("")
    lines.append("[진입]")
    for index, entry in enumerate(plan.get("entries") or [], start=1):
        lines.append(
            f"  {index}차  {_fmt(entry['price'])} {unit}  {entry['weight'] * 100:.0f}%  ← {entry['basis']}"
        )
    lines.append(f"  평단  {_fmt(plan.get('avg_entry'))} {unit}")
    lines.append(f"CHASE LIMIT  {_fmt(plan.get('chase_limit'))} {unit}  ({plan.get('chase_basis')})")
    lines.append("")
    lines.append("[손절]")
    lines.append(f"  Soft  {_fmt(plan.get('soft_stop'))}  ← {plan.get('soft_basis')}")
    lines.append(f"  Hard  {_fmt(plan.get('hard_stop'))}  ← {plan.get('hard_basis')}")
    lines.append("  Fundamental  – (bb-invest 판단 몫)")
    lines.append("")
    lines.append("[목표]")
    for key in ("T1", "BASE", "BULL"):
        item = targets.get(key) or {}
        lines.append(f"  {key:<4} {_fmt(item.get('price'))}  ← {item.get('basis')}")
    rr = plan.get("rr") or {}
    lines.append("")
    lines.append(
        f"R/R  현재가 {_fmt(rr.get('at_price'))} : 1 · 추격한도 {_fmt(rr.get('at_chase'))} · 분할완료 {_fmt(rr.get('at_avg'))} : 1"
    )
    holding = plan.get("holding") or {}
    lines.append(f"보유  기본 {holding.get('base')} / 최대 {holding.get('max')}거래일")
    lines.append(f"ATR14 {_fmt(plan.get('atr14'))} ({plan.get('atr_method')})")
    lines.append("")
    lines.append("[점수]")
    for item in plan.get("score_breakdown") or []:
        lines.append(f"  {item['factor']:<16} {item['points']:>3}/{item['max']:<3} {item['note']}")
    if plan.get("warnings"):
        lines.append("")
        lines.append("[주의] " + " · ".join(plan["warnings"]))
    lines.append("")
    lines.append("관찰·계획 초안입니다. 매수·매도 추천이 아니며, 펀더멘털 판단은 bb-invest 단계의 몫입니다.")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="한 종목 진입가·손절가·목표가 계산(결정론적 고정 수식)"
    )
    parser.add_argument("ticker", nargs="?", help="종목명 또는 코드 (예: 현대해상 / 001450 / NVDA)")
    parser.add_argument("--ticker", dest="ticker_flag", help="같은 값의 플래그 형태")
    parser.add_argument("--market", choices=["KR", "US"], help="시장 강제 지정")
    parser.add_argument("--as-of", help="기준일 YYYY-MM-DD (기본: 오늘)")
    parser.add_argument("--json", action="store_true", help="계획을 JSON으로 출력")
    parser.add_argument("--cache-dir", default=str(DEFAULT_CACHE))
    parser.add_argument("--no-refresh", action="store_true", help="캐시 꼬리 복구 없이 로컬 값만 사용")
    parser.add_argument("--config", help="price_plan.yaml 경로")
    parser.add_argument(
        "--catalyst-dday", type=int, help="확정 촉매까지 남은 일수(점수 10점 항목에만 사용)"
    )
    parser.add_argument(
        "--event-type",
        help="이벤트 유형(예: SHARE_BUYBACK) — 자사주면 2026-12-17 백테스트 트랙 판정을 함께 낸다",
    )
    parser.add_argument(
        "--buyback-date",
        help="자사주 공시일 YYYY-MM-DD — 그 종가 기준으로 20일선 이격도를 판정(기본: --as-of)",
    )
    args = parser.parse_args(argv)

    raw = args.ticker_flag or args.ticker
    if not raw:
        parser.error("종목명 또는 코드가 필요합니다")
    ticker, market = resolve_ticker(raw)
    if args.market:
        market = args.market
    as_of = (
        datetime.strptime(args.as_of, "%Y-%m-%d").date()
        if args.as_of
        else datetime.now(ZoneInfo("Asia/Seoul")).date()
    )

    if args.no_refresh:
        class _LocalOnly:
            def __init__(self, cache_dir: Path):
                self.cache_dir = Path(cache_dir)

            def history(self, ticker: str, start: date, end: date):
                import pandas as pd

                path = self.cache_dir / f"{ticker.replace('^', '_').replace('.', '_').upper()}.csv"
                if not path.exists():
                    return pd.DataFrame(columns=["date", "open", "high", "low", "close", "adj_close", "volume"])
                frame = pd.read_csv(path)
                frame["date"] = pd.to_datetime(frame["date"]).dt.date
                frame = frame[(frame["date"] >= start) & (frame["date"] <= end)]
                return frame.sort_values("date").reset_index(drop=True)

        provider = _LocalOnly(args.cache_dir)
    else:
        from event_radar.prices.repair import RepairingPriceProvider
        from event_radar.prices.yahoo import YahooPriceProvider

        provider = RepairingPriceProvider(
            YahooPriceProvider(), cache_dir=args.cache_dir, write_back=True
        )

    from event_radar.price_plan import build_price_plan, load_config

    frame = _load_frame(provider, ticker, as_of)
    benchmark_frame = _load_frame(provider, BENCHMARKS.get(market, "_GSPC"), as_of)
    result = build_price_plan(
        frame,
        ticker=ticker,
        market=market,
        as_of=as_of,
        config=load_config(args.config),
        benchmark=benchmark_frame,
        catalyst_d_day=args.catalyst_dday,
        event_type=args.event_type,
        buyback_cutoff=(
            datetime.strptime(args.buyback_date, "%Y-%m-%d").date()
            if args.buyback_date
            else None
        ),
    )

    if args.json:
        payload = {
            "ticker": ticker,
            "market": market,
            "as_of": as_of.isoformat(),
            "plan": result.plan,
            "reason": result.reason,
            "data_notes": result.data_notes,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif result.plan:
        print(render(result.plan, market=market))
    else:
        print(f"[{ticker}] 행동가격 산출 불가 — {result.reason}")
        if result.data_notes:
            print("  데이터: " + " · ".join(result.data_notes))
        print("  근거가 부족하면 숫자를 만들지 않습니다(MASTER §85 · execution contract).")
    return 0 if result.plan else 1


if __name__ == "__main__":
    raise SystemExit(main())
