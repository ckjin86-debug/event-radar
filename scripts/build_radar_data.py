"""Regenerate site/data/radar/*.json from canonical data (offline-safe).

주의: 이 스크립트는 canonical CSV만 읽으므로, 수집 파이프라인이 방금 모은
이벤트(메모리 상태)로 만드는 결과와 일정 퍼널이 다를 수 있다(2026-12-10 실측
일정 348 vs 399행 — canonical에 저장되며 줄어든 본문·주체 정보 때문).
운영 경로는 파이프라인(collect.py)이고, 이 스크립트는 계산기 재검증·오프라인
재생성용이다.

Used for the 2026-12-09 radar rollout and for local verification: it
loads the canonical events, prices the 5% rows from the local price cache
(no network), writes the price cache CSV, and emits the market-split
radar files through the same `radar_export` code the pipeline uses.

    python scripts/build_radar_data.py [--as-of YYYY-MM-DD]
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from event_radar.five_pct_pricing import enrich_five_pct_prices, write_price_cache  # noqa: E402
from event_radar.models import EventSecurity  # noqa: E402
from event_radar.pipeline import load_canonical_events  # noqa: E402
from event_radar.prices.base import PriceProvider  # noqa: E402
from event_radar.prices.repair import RepairingPriceProvider  # noqa: E402
from event_radar.prices.yahoo import YahooPriceProvider  # noqa: E402
from event_radar.radar_export import export_radar_data  # noqa: E402


class CacheOnlyPriceProvider(PriceProvider):
    """Reads data/cache/prices/*.csv only — never touches the network."""

    def __init__(self, cache_dir: Path):
        self.cache_dir = Path(cache_dir)

    def _path(self, ticker: str) -> Path:
        clean = ticker.replace("^", "_").replace(".", "_").upper()
        return self.cache_dir / f"{clean}.csv"

    def history(self, ticker: str, start: date, end: date) -> pd.DataFrame:
        path = self._path(ticker)
        if not path.exists():
            return pd.DataFrame(columns=["date", "open", "high", "low", "close", "adj_close", "volume"])
        frame = pd.read_csv(path)
        frame["date"] = pd.to_datetime(frame["date"]).dt.date
        frame = frame[(frame["date"] >= start) & (frame["date"] <= end)]
        return frame.sort_values("date").reset_index(drop=True)


def _load_securities() -> dict[str, list[EventSecurity]]:
    mapping_path = ROOT / "data" / "derived" / "event_security_map.csv"
    result: dict[str, list[EventSecurity]] = {}
    if not mapping_path.exists():
        return result
    frame = pd.read_csv(mapping_path).fillna("")
    for row in frame.to_dict("records"):
        event_id = str(row.get("event_id") or "")
        ticker = str(row.get("ticker") or "")
        if not event_id or not ticker:
            continue
        result.setdefault(event_id, []).append(EventSecurity(
            event_id=event_id,
            ticker=ticker,
            relation_grade=str(row.get("relation_grade") or "B"),
            relation_score=int(float(row.get("relation_score") or 0)),
            relation_type=str(row.get("relation_type") or "DIRECT"),
            evidence_text=str(row.get("evidence_text") or ""),
        ))
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--as-of", default=None)
    parser.add_argument(
        "--no-refresh", action="store_true",
        help="가격 캐시 꼬리 복구 없이 로컬 값만 사용(네트워크 없음)",
    )
    parser.add_argument("--max-fetches", type=int, default=None,
                        help="한 실행에서 원천에 요청할 최대 종목 수")
    args = parser.parse_args()

    now = (
        datetime.fromisoformat(args.as_of).replace(tzinfo=ZoneInfo("Asia/Seoul"))
        if args.as_of
        else datetime.now(ZoneInfo("Asia/Seoul"))
    )
    today = now.date()

    events = load_canonical_events(ROOT / "data" / "canonical" / "events.csv")
    print(f"canonical events: {len(events)}")

    cache_dir = ROOT / "data" / "cache" / "prices"
    if args.no_refresh:
        provider = CacheOnlyPriceProvider(cache_dir)
    else:
        provider = RepairingPriceProvider(
            YahooPriceProvider(), cache_dir=cache_dir, max_fetches=args.max_fetches
        )
    events = enrich_five_pct_prices(events, price_provider=provider, as_of=today)
    priced = sum(1 for ev in events if (ev.five_pct_analysis or {}).get("est_avg_price"))
    print(f"5% rows with an average price: {priced}")
    rows = write_price_cache(events, ROOT / "data" / "derived" / "five_pct_prices.csv")
    print(f"wrote data/derived/five_pct_prices.csv rows={rows}")

    meta = export_radar_data(
        events=events,
        event_securities=_load_securities(),
        output_dir=ROOT / "site" / "data",
        now_iso=now.isoformat(),
        today=today,
        schedule_events=events,
        price_provider=provider,
    )
    for market, counts in meta["markets"].items():
        print(market, counts)
    if hasattr(provider, "stats"):
        print("price cache:", provider.stats())
    print("news filter:", meta.get("news_filter"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
