"""Yahoo 일봉 장기 수집기 (52주 고가 백테스트용) — 종목당 작업 1개.

- 대상: event-radar 가격 캐시의 한국 종목 코드 + 지수/ETF 벤치마크
- 기간: 2016-06-01 ~ 2026-12-16
- 저장: work/bt_kr/prices/{ticker}.csv  (date,open,high,low,close,adj_close,volume)
- .KS → .KQ 순서로 시도하고 먼저 성공한 시리즈 하나만 저장한다(파일 경합 없음).
- 이미 받은 파일은 건너뛴다(재실행 안전).
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import Lock

import pandas as pd
import requests

ROOT = Path(__file__).resolve().parents[1]
OUT = Path("data/cache/prices_long")  # .gitignore — 1,300종목 × 10년은 저장소에 올리지 않는다
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
START = date(2016, 6, 1)
END = date(2026, 12, 16)
PRINT_LOCK = Lock()


def kr_tickers() -> list[str]:
    codes = set()
    for path in (ROOT / "data" / "cache" / "prices").glob("*.csv"):
        stem = path.stem
        if re.fullmatch(r"[0-9][0-9A-Z]{5}", stem):
            codes.add(stem)
    return sorted(codes)


def _parse(payload: dict) -> pd.DataFrame | None:
    chart = payload.get("chart") or {}
    results = chart.get("result") or []
    if not results:
        return None
    res = results[0] or {}
    ts = res.get("timestamp") or []
    ind = res.get("indicators") or {}
    q = (ind.get("quote") or [{}])[0]
    adj = (ind.get("adjclose") or [{}])[0].get("adjclose") or []
    closes = q.get("close") or []
    rows = []
    for i, t in enumerate(ts):
        c = closes[i] if i < len(closes) else None
        if c is None:
            continue

        def g(key, fb):
            arr = q.get(key) or []
            v = arr[i] if i < len(arr) else None
            return fb if v is None else v

        ac = adj[i] if i < len(adj) and adj[i] is not None else c
        rows.append({
            "date": datetime.fromtimestamp(int(t), tz=timezone.utc).date().isoformat(),
            "open": float(g("open", c)),
            "high": float(g("high", c)),
            "low": float(g("low", c)),
            "close": float(c),
            "adj_close": float(ac),
            "volume": int(g("volume", 0) or 0),
        })
    if not rows:
        return None
    return pd.DataFrame(rows).sort_values("date").reset_index(drop=True)


def fetch(session: requests.Session, symbol: str, start=START, end=END) -> pd.DataFrame | None:
    p1 = int(datetime.combine(start, datetime.min.time(), tzinfo=timezone.utc).timestamp())
    p2 = int(datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc).timestamp())
    for attempt in range(5):
        host = "query2" if attempt % 2 == 0 else "query1"
        url = (f"https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}"
               f"?period1={p1}&period2={p2}&interval=1d&events=history&includeAdjustedClose=true")
        try:
            r = session.get(url, timeout=20, headers={"User-Agent": UA})
            if r.status_code == 200:
                df = _parse(r.json())
                if df is not None and len(df) > 30:
                    return df
                return None
            if r.status_code == 429:
                time.sleep(2.0 + attempt * 3 + random.random())
                continue
        except Exception:
            pass
        time.sleep(1.0 + random.random())
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers", default=None)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--sleep", type=float, default=0.05)
    ap.add_argument("--out-dir", default=None)
    args = ap.parse_args()

    global OUT
    if args.out_dir:
        OUT = Path(args.out_dir)
    OUT.mkdir(parents=True, exist_ok=True)
    tickers = args.tickers.split(",") if args.tickers else kr_tickers()
    extra = ["^KS11", "^KQ11", "069500", "122630", "102110", "229200", "233740"]
    jobs = [(t, [f"{t}.KS", f"{t}.KQ"]) for t in tickers] + [(e, [e]) for e in extra]
    ok, fail = [], []
    session = requests.Session()

    def job(item):
        name, symbols = item
        path = OUT / f"{name}.csv"
        if path.exists() and not args.force:
            try:
                if len(pd.read_csv(path)) > 30:
                    return (name, "skip")
            except Exception:
                pass
        for sym in symbols:
            df = fetch(session, sym)
            if df is not None:
                df.to_csv(path, index=False)
                return (name, "ok")
        return (name, "fail")

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(job, it): it for it in jobs}
        for i, fut in enumerate(as_completed(futs), 1):
            name, status = fut.result()
            (ok if status in ("ok", "skip") else fail).append(name)
            time.sleep(args.sleep)
            if i % 200 == 0:
                with PRINT_LOCK:
                    print(f"{i}/{len(jobs)} ok={len(ok)} fail={len(fail)}", flush=True)
    print(f"done ok/skip={len(ok)} fail={len(fail)}")
    (OUT.parent / "fetch_failed.json").write_text(
        json.dumps(sorted(set(fail)), ensure_ascii=False)
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
