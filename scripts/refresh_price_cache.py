"""가격 캐시 정리 스크립트 — 0원 행·장중 캡처 값을 원천 값으로 교체.

    python scripts/refresh_price_cache.py --dirty            # 0원 OHLC 행이 있는 파일
    python scripts/refresh_price_cache.py --tickers 001450,NVDA
    python scripts/refresh_price_cache.py --all --workers 8
    python scripts/refresh_price_cache.py --dirty --dry-run  # 대상만 세기

파일 단위로 마지막 ``--window-days`` 구간을 원천에서 다시 받아 병합하고,
그 앞의 과거 행은 손대지 않는다. 한국 종목(6자리 코드)은 네이버 수정주가
일봉 캐시(``prices_naver``)를, 미국 종목·지수는 기존 Yahoo 캐시를 고친다.
``--dry-run``은 아무것도 쓰지 않고 대상 수만 보고한다. 네트워크가 막혀 있으면
조용히 실패하고 기존 캐시를 그대로 둔다(데이터 손실 없음).
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from event_radar.prices.routing import (  # noqa: E402
    build_market_price_provider,
    naver_cache_dir,
)
from event_radar.prices.sanity import frame_health  # noqa: E402


def _tickers_from_files(
    cache_dir: Path, only_dirty: bool, as_of: date, naver_dir: Path | None = None
) -> list[str]:
    tickers: list[str] = []
    seen: set[str] = set()
    dirs = [cache_dir]
    if naver_dir is not None and naver_dir.exists():
        dirs.append(naver_dir)
    for directory in dirs:
        for path in sorted(directory.glob("*.csv")):
            ticker = path.stem
            if ticker in seen:
                continue
            seen.add(ticker)
            if not only_dirty:
                tickers.append(ticker)
                continue
            try:
                frame = pd.read_csv(path)
            except (OSError, pd.errors.ParserError):
                tickers.append(ticker)
                continue
            health = frame_health(frame)
            if (
                health["bad_ohlc"]
                or health["bad_close"]
                or health["last_date"] is None
                or health["last_date"] < as_of - timedelta(days=3)
            ):
                tickers.append(ticker)
    return tickers


def main() -> int:
    parser = argparse.ArgumentParser(description="가격 캐시 꼬리 복구")
    parser.add_argument("--cache-dir", default=str(ROOT / "data" / "cache" / "prices"))
    parser.add_argument("--as-of", default=None, help="기준일 YYYY-MM-DD (기본: 오늘)")
    parser.add_argument("--tickers", default=None, help="쉼표 구분 종목 코드")
    parser.add_argument("--dirty", action="store_true", help="0원 행·오래된 파일만")
    parser.add_argument("--all", action="store_true", help="캐시 전체")
    parser.add_argument("--window-days", type=int, default=120)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    as_of = (
        datetime.strptime(args.as_of, "%Y-%m-%d").date()
        if args.as_of
        else datetime.now(ZoneInfo("Asia/Seoul")).date()
    )
    cache_dir = Path(args.cache_dir)
    naver_dir = naver_cache_dir(cache_dir)

    if args.tickers:
        tickers = [item.strip() for item in args.tickers.split(",") if item.strip()]
    elif args.dirty:
        tickers = _tickers_from_files(cache_dir, only_dirty=True, as_of=as_of, naver_dir=naver_dir)
    elif args.all:
        tickers = _tickers_from_files(cache_dir, only_dirty=False, as_of=as_of, naver_dir=naver_dir)
    else:
        parser.error("--tickers / --dirty / --all 중 하나가 필요합니다")

    print(f"targets: {len(tickers)} (as_of {as_of})")
    if args.dry_run or not tickers:
        for ticker in tickers[:30]:
            print(" ", ticker)
        return 0

    start = as_of - timedelta(days=520)

    def _work(ticker: str) -> tuple[str, int, bool]:
        # 시장 라우팅 — KR 은 네이버 수정주가(prices_naver), 그 외는 Yahoo.
        provider = build_market_price_provider(
            cache_dir, refresh=True, naver_dir=naver_dir, window_days=args.window_days
        )
        frame = provider.history(ticker, start, as_of)
        repaired = any(
            getattr(part, "repaired", None)
            for part in (provider.kr, provider.us)
        )
        return ticker, 0 if frame is None else len(frame), bool(repaired)

    repaired = 0
    empty = 0
    total_rows = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(_work, ticker): ticker for ticker in tickers}
        for index, future in enumerate(as_completed(futures), start=1):
            ticker, rows, did = future.result()
            total_rows += rows
            repaired += 1 if did else 0
            empty += 1 if rows == 0 else 0
            if index % 100 == 0:
                print(f"  {index}/{len(tickers)} …", flush=True)

    print(f"done. repaired={repaired} empty={empty} rows={total_rows}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
