"""시장별 가격 프로바이더 라우팅 — 한국 종목은 네이버 수정주가, 그 외는 Yahoo.

* 한국 종목(6자리 코드) → :class:`event_radar.prices.naver.NaverPriceProvider`
  (캐시 저장소 ``data/cache/prices_naver`` — 기존 Yahoo 캐시와 섞지 않는다).
* 미국 종목·지수(``^KS11``·``^GSPC`` 등) → 기존 Yahoo 프로바이더
  (캐시 저장소 ``data/cache/prices`` 그대로).
* 한국 종목인데 네이버가 빈 응답/실패면 **명시적 폴백**으로 Yahoo 캐시를
  쓴다. 폴백한 종목은 ``fallback_tickers`` 에 남고 ``stats()`` 로 드러난다 —
  조용히 Yahoo 기준으로 돌아가지 않게 한다.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import pandas as pd

from event_radar.prices.base import CachedPriceProvider, PriceProvider
from event_radar.prices.naver import EMPTY_COLUMNS, NaverPriceProvider, is_kr_ticker
from event_radar.prices.repair import RepairingPriceProvider
from event_radar.prices.yahoo import YahooPriceProvider

NAVER_CACHE_SUFFIX = "_naver"


def naver_cache_dir(cache_dir: Path | str) -> Path:
    """Yahoo 캐시 디렉토리 → 나란한 네이버 캐시 디렉토리(기본 ``prices_naver``)."""

    cache_dir = Path(cache_dir)
    if cache_dir.name.endswith(NAVER_CACHE_SUFFIX):
        return cache_dir
    return cache_dir.parent / f"{cache_dir.name}{NAVER_CACHE_SUFFIX}"


def _empty() -> pd.DataFrame:
    return pd.DataFrame(columns=EMPTY_COLUMNS)


class MarketRoutedPriceProvider:
    """한국 종목은 ``kr``, 그 외는 ``us`` 로 보낸다. 네이버 실패 시에만 폴백."""

    def __init__(
        self,
        kr: PriceProvider,
        us: PriceProvider,
        kr_fallback: Optional[PriceProvider] = None,
    ):
        self.kr = kr
        self.us = us
        self.kr_fallback = kr_fallback
        self.fallback_tickers: set[str] = set()
        self.kr_fallbacks = 0

    @staticmethod
    def _safe(provider: PriceProvider, ticker: str, start, end) -> Optional[pd.DataFrame]:
        try:
            return provider.history(ticker, start, end)
        except Exception:
            return None

    def history(self, ticker: str, start, end) -> pd.DataFrame:
        if is_kr_ticker(ticker):
            frame = self._safe(self.kr, ticker, start, end)
            if frame is not None and not frame.empty:
                return frame
            if self.kr_fallback is not None:
                fallback = self._safe(self.kr_fallback, ticker, start, end)
                if fallback is not None and not fallback.empty:
                    self.kr_fallbacks += 1
                    self.fallback_tickers.add(str(ticker).strip().upper())
                    return fallback
            return _empty()
        frame = self._safe(self.us, ticker, start, end)
        return frame if frame is not None else _empty()

    def stats(self) -> dict:
        return {
            "kr_source": "naver",
            "us_source": "yahoo",
            "kr_fallbacks": self.kr_fallbacks,
            "fallback_tickers": sorted(self.fallback_tickers)[:20],
        }


class CacheOnlyPriceProvider:
    """디스크 캐시만 읽는다(네트워크 없음) — KR 은 네이버 캐시, 그 외는 Yahoo 캐시."""

    def __init__(self, cache_dir: Path | str, naver_dir: Optional[Path | str] = None):
        self.cache_dir = Path(cache_dir)
        self.naver_dir = Path(naver_dir) if naver_dir else naver_cache_dir(self.cache_dir)

    @staticmethod
    def _path(directory: Path, ticker: str) -> Path:
        clean = str(ticker).replace("^", "_").replace(".", "_").replace("/", "_").upper()
        return directory / f"{clean}.csv"

    def history(self, ticker: str, start, end) -> pd.DataFrame:
        directory = self.naver_dir if is_kr_ticker(ticker) else self.cache_dir
        path = self._path(directory, ticker)
        if not path.exists():
            return _empty()
        frame = pd.read_csv(path)
        frame["date"] = pd.to_datetime(frame["date"]).dt.date
        frame = frame[(frame["date"] >= start) & (frame["date"] <= end)]
        return frame.sort_values("date").reset_index(drop=True)


def build_market_price_provider(
    cache_dir: Path | str = "data/cache/prices",
    *,
    refresh: bool = False,
    naver_dir: Optional[Path | str] = None,
    window_days: int = 90,
    write_back: bool = True,
    max_fetches: Optional[int] = None,
    kr_fallback: bool = True,
    naver: Optional[PriceProvider] = None,
    yahoo: Optional[PriceProvider] = None,
) -> MarketRoutedPriceProvider:
    """파이프라인·CLI 가 함께 쓰는 시장 라우팅 프로바이더.

    ``refresh=False`` — 증분 캐시(``CachedPriceProvider``): 과거 백테스트·스냅샷용.
    ``refresh=True``  — 꼬리 복구 캐시(``RepairingPriceProvider``): 지표·계획용.
      네이버 쪽은 빈 캐시일 때 요청 구간 전체를 받고(``fill_head``), 요청 시작이
      캐시 시작보다 앞서면 앞 구간을 채운다.
    """

    cache_dir = Path(cache_dir)
    naver_cache = Path(naver_dir) if naver_dir else naver_cache_dir(cache_dir)
    naver_provider = naver or NaverPriceProvider()
    yahoo_provider = yahoo or YahooPriceProvider()

    if refresh:
        kr_cached: PriceProvider = RepairingPriceProvider(
            naver_provider,
            cache_dir=naver_cache,
            window_days=window_days,
            write_back=write_back,
            max_fetches=max_fetches,
            fill_head=True,
        )
        us_cached: PriceProvider = RepairingPriceProvider(
            yahoo_provider,
            cache_dir=cache_dir,
            window_days=window_days,
            write_back=write_back,
            max_fetches=max_fetches,
        )
    else:
        kr_cached = CachedPriceProvider(naver_provider, cache_dir=naver_cache)
        us_cached = CachedPriceProvider(yahoo_provider, cache_dir=cache_dir)

    return MarketRoutedPriceProvider(
        kr=kr_cached,
        us=us_cached,
        kr_fallback=us_cached if kr_fallback else None,
    )
