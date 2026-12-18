"""가격 캐시 꼬리 복구 — 지표 계산 전에 최근 구간을 원천에서 다시 받는다.

The incremental cache only ever *appends*: a day first seen intraday keeps
that intraday high/low, and a day the source answered with nulls stays as
``open=high=low=0`` forever. 2026-12-10 실측 — 001450 캐시는 12-07 종가를
37,300으로, 11-09 OHLC를 0으로 갖고 있었지만 원천에는 38,450·(41,750/42,100/
40,600)이 있었다. 그 상태의 ATR14는 1,417.9원, 원천 값은 1,514.29원이다.

``RepairingPriceProvider`` wraps a live provider (Yahoo by default) and,
per ticker:

1. reads the cache CSV, runs :func:`sanitize_history` on it;
2. decides whether the tail is trustworthy — a repaired row, a zero-volume
   last row, or a last date older than the requested end all say no;
3. on "no", re-fetches only the last ``window_days`` of daily candles,
   lets the fresh rows win on overlapping dates, and writes the merged,
   sanitized frame back to the cache (``write_back`` can be turned off);
4. returns the requested slice.

The whole file is kept - only the tail is replaced - so history beyond the
window keeps its untouched rows, and a provider/network failure leaves the
old cache serving exactly as before (no exceptions escape).
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Optional

import pandas as pd

from event_radar.prices.base import REQUIRED_COLUMNS
from event_radar.prices.sanity import frame_health, sanitize_history

EMPTY_COLUMNS = list(REQUIRED_COLUMNS)


class RepairingPriceProvider:
    """Cache-first daily prices with a sanitized, self-healing tail."""

    def __init__(
        self,
        delegate,
        cache_dir: Path | str = "data/cache/prices",
        *,
        window_days: int = 90,
        write_back: bool = True,
        max_fetches: Optional[int] = None,
        fill_head: bool = False,
    ):
        self.delegate = delegate
        self.cache_dir = Path(cache_dir)
        self.window_days = int(window_days)
        self.write_back = write_back
        self.max_fetches = max_fetches
        # 새 캐시 저장소(네이버 일봉)용: 빈 캐시면 요청 구간 전체를 받고,
        # 요청 시작일이 캐시 시작보다 앞서면 앞 구간을 채운다. 기존 Yahoo
        # 캐시는 과거 이력이 이미 차 있어 기본값(False) 동작이 바뀌지 않는다.
        self.fill_head = bool(fill_head)
        self.fetches = 0
        self.repaired: list[str] = []
        self._no_new: set[tuple[str, date]] = set()
        # 한 실행 안에서 같은 종목을 두 번 받지 않는다(장 마감 전이면
        # 마지막 봉이 end보다 하루 전이라 매번 다시 받게 되므로).
        self._attempted: set[tuple[str, date]] = set()

    # ── cache file helpers ────────────────────────────────────────
    def _cache_path(self, ticker: str) -> Path:
        clean = ticker.replace("^", "_").replace(".", "_").replace("/", "_").upper()
        return self.cache_dir / f"{clean}.csv"

    def _read(self, path: Path) -> Optional[pd.DataFrame]:
        if not path.exists():
            return None
        try:
            frame = pd.read_csv(path)
            frame["date"] = pd.to_datetime(frame["date"]).dt.date
            return frame
        except Exception:
            return None

    def _write(self, path: Path, frame: pd.DataFrame) -> None:
        if not self.write_back:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            out = frame.copy()
            out["date"] = [value.isoformat() if hasattr(value, "isoformat") else str(value)
                           for value in out["date"]]
            out.to_csv(path, index=False)
        except OSError:
            pass

    # ── repair decision ───────────────────────────────────────────
    def _needs_repair(self, frame: Optional[pd.DataFrame], end: date) -> bool:
        if frame is None or frame.empty:
            return True
        health = frame_health(frame)
        if health["bad_ohlc"] or health["bad_close"]:
            return True
        last_date = health["last_date"]
        if last_date is None:
            return True
        if last_date < end:
            return True
        tail = frame.tail(1)
        if not tail.empty:
            try:
                if int(float(tail["volume"].iloc[0] or 0)) == 0:
                    return True
            except (TypeError, ValueError):
                return True
        return False

    def _limit_reached(self) -> bool:
        return self.max_fetches is not None and self.fetches >= self.max_fetches

    def _fetch_range(self, ticker: str, start: date, end: date) -> Optional[pd.DataFrame]:
        if self._limit_reached():
            return None
        self.fetches += 1
        try:
            fresh = self.delegate.history(ticker, start, end)
        except Exception:
            return None
        if fresh is None or getattr(fresh, "empty", True):
            return None
        return fresh

    def _fetch_tail(self, ticker: str, start: date, end: date) -> Optional[pd.DataFrame]:
        if self._limit_reached():
            return None
        if (ticker, end) in self._no_new:
            return None
        return self._fetch_range(ticker, start, end)

    # ── protocol ──────────────────────────────────────────────────
    def history(self, ticker: str, start: date, end: date) -> pd.DataFrame:
        path = self._cache_path(ticker)
        cached = self._read(path)
        window_start = max(start, end - timedelta(days=self.window_days))
        attempt_key = (ticker, end)

        if self.fill_head:
            cached, attempted_full = self._fill_missing_history(
                ticker, path, cached, start, end
            )
            if attempted_full:
                # 전체 구간을 이미 받았으면 같은 실행에서 꼬리 복구를 또 묻지 않는다.
                self._attempted.add(attempt_key)

        if attempt_key not in self._attempted and self._needs_repair(cached, end):
            self._attempted.add(attempt_key)
            fresh = self._fetch_tail(ticker, window_start, end)
            if fresh is not None:
                fresh_clean, _ = sanitize_history(fresh)
                if not fresh_clean.empty:
                    first_fresh = fresh_clean["date"].iloc[0]
                    base = cached
                    if base is not None and not base.empty:
                        base = base[pd.to_datetime(base["date"]).dt.date < first_fresh]
                    merged_raw = pd.concat([base, fresh_clean], ignore_index=True) if base is not None and not base.empty else fresh_clean
                    merged, _ = sanitize_history(merged_raw)
                    if not merged.empty:
                        self._write(path, merged)
                        self.repaired.append(ticker)
                        return self._slice(merged, start, end)
                    return fresh_clean
            else:
                self._no_new.add((ticker, end))

        if cached is None:
            return pd.DataFrame(columns=EMPTY_COLUMNS)
        clean, _ = sanitize_history(cached)
        if clean.empty:
            return pd.DataFrame(columns=EMPTY_COLUMNS)
        return self._slice(clean, start, end)

    def _fill_missing_history(
        self,
        ticker: str,
        path: Path,
        cached: Optional[pd.DataFrame],
        start: date,
        end: date,
    ) -> tuple[Optional[pd.DataFrame], bool]:
        """``fill_head`` 모드 — 빈 캐시는 요청 구간 전체, 앞 구간은 head fetch.

        반환: (사용할 캐시 프레임, 전체 구간 fetch 를 시도했는지).
        """

        clean_cached: Optional[pd.DataFrame] = None
        if cached is not None and not cached.empty:
            clean, _ = sanitize_history(cached)
            if not clean.empty:
                clean_cached = clean
        if clean_cached is None:
            full_key = ("full", ticker, start, end)
            if full_key not in self._attempted and not self._limit_reached():
                self._attempted.add(full_key)
                fresh = self._fetch_range(ticker, start, end)
                if fresh is not None:
                    merged, _ = sanitize_history(fresh)
                    if not merged.empty:
                        self._write(path, merged)
                        self.repaired.append(ticker)
                        return merged, True
                return (cached if cached is not None and not cached.empty else clean_cached), True
            return clean_cached, False

        cached_first = min(clean_cached["date"])
        if start < cached_first:
            head_key = ("head", ticker, start, cached_first)
            if head_key not in self._attempted and not self._limit_reached():
                self._attempted.add(head_key)
                fresh = self._fetch_range(ticker, start, cached_first - timedelta(days=1))
                if fresh is not None:
                    merged, _ = sanitize_history(
                        pd.concat([fresh, clean_cached], ignore_index=True)
                    )
                    if not merged.empty:
                        self._write(path, merged)
                        self.repaired.append(ticker)
                        return merged, False
        return clean_cached, False

    @staticmethod
    def _slice(frame: pd.DataFrame, start: date, end: date) -> pd.DataFrame:
        if frame is None or frame.empty:
            return pd.DataFrame(columns=EMPTY_COLUMNS)
        dates = pd.to_datetime(frame["date"]).dt.date
        mask = (dates >= start) & (dates <= end)
        return frame[mask].sort_values("date").reset_index(drop=True)

    # ── stats ─────────────────────────────────────────────────────
    def stats(self) -> dict:
        return {
            "fetches": self.fetches,
            "repaired_tickers": len(set(self.repaired)),
        }


def repair_price_cache(
    tickers: list[str],
    as_of: date,
    *,
    cache_dir: Path | str = "data/cache/prices",
    delegate=None,
    window_days: int = 90,
    write_back: bool = True,
    lookback_days: int = 400,
) -> dict:
    """One-shot cache cleanup used by scripts (not by the pipeline)."""

    if delegate is None:
        from event_radar.prices.yahoo import YahooPriceProvider

        delegate = YahooPriceProvider()
    provider = RepairingPriceProvider(
        delegate, cache_dir=cache_dir, window_days=window_days, write_back=write_back
    )
    start = as_of - timedelta(days=lookback_days)
    seen = set()
    rows = 0
    for ticker in tickers:
        ticker = (ticker or "").strip()
        if not ticker or ticker in seen:
            continue
        seen.add(ticker)
        frame = provider.history(ticker, start, as_of)
        rows += 0 if frame is None else len(frame)
    stats = provider.stats()
    stats.update({"tickers": len(seen), "rows": rows})
    return stats
