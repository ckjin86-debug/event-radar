"""네이버 금융 일봉(수정주가) 프로바이더 — 한국 종목(KR 6자리 코드)의 1차 가격 기준.

2026-12-18 사고: 한국 종목 일봉을 Yahoo 캐시에서 읽던 파이프라인이 한샘
(009240)의 12-17 봉을 장중 부분 봉(종가 28,200 · 거래량 5,398주)으로 갖고 있었고,
자사주 취득 트랙(``buyback_rules``)이 이를 20일선 아래 눌림으로 오판정해
``BUY_READY`` 배지를 붙였다. 네이버 수정주가 확정치는 12-17 종가 31,550 ·
거래량 80,386주 · 20일선 30,092 대비 +4.84% 로 눌림이 아니었다(관찰).

전략 백테스트(``work/chart-supply-backtest``)도 네이버 수정주가 일봉으로
만들어졌으므로, 한국 종목 일봉을 네이버 fchart 기준으로 통일한다.

* 미국 종목·지수(``^KS11`` 등)는 기존 Yahoo 프로바이더를 그대로 쓴다
  (``prices.routing.MarketRoutedPriceProvider``).
* fchart 는 "가장 최근 ``count`` 봉"만 주므로, 요청 시작일까지 닿도록
  ``count`` 를 달력일 수로 계산해 넉넉히 받은 뒤 ``[start, end]`` 로 잘라 쓴다.
* fchart 일봉은 이미 수정주가이므로 ``adj_close = close`` 로 둔다.
* 장 마감 후 확정 시각(16:00 KST) 전에는 오늘 봉을 돌려주지 않는다 — 장중
  부분 봉이 캐시·지표에 남지 않게 한다(사고의 직접 원인).
"""

from __future__ import annotations

import re
import time
from datetime import date, datetime, time as clock_time, timedelta
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import pandas as pd
import requests

EMPTY_COLUMNS = ["date", "open", "high", "low", "close", "adj_close", "volume"]

NAVER_CHART_URL = (
    "https://fchart.stock.naver.com/sise.nhn"
    "?symbol={symbol}&timeframe=day&count={count}&requestType=0"
)
# fchart 가 한 번에 돌려주는 최대 봉 수(약 12년).
MAX_COUNT = 3000
# 오늘 봉을 "확정"으로 인정하는 시각(KST). 장 마감 15:30 이후 정산·발표 여유.
MARKET_DATA_READY = clock_time(16, 0)
KST = ZoneInfo("Asia/Seoul")

# 한국 종목 코드 — 숫자로 시작하는 6자리 영숫자(예: 009240, 0001A0).
KR_TICKER_RE = re.compile(r"^\d[0-9A-Z]{5}$")
_ITEM_RE = re.compile(
    r'data="(\d{8})\|([\d.+-]+)\|([\d.+-]+)\|([\d.+-]+)\|([\d.+-]+)\|([\d.+-]+)"'
)


def is_kr_ticker(ticker: object) -> bool:
    """6자리 한국 종목 코드인가 — 지수(^KS11)·미국 심볼(NVDA)은 아니다."""

    return bool(KR_TICKER_RE.fullmatch(str(ticker or "").strip().upper()))


def empty_frame() -> pd.DataFrame:
    return pd.DataFrame(columns=EMPTY_COLUMNS)


class NaverPriceProvider:
    """네이버 금융 fchart 일봉(수정주가)을 표준 일봉 프레임으로 돌려준다."""

    def __init__(
        self,
        timeout: int = 10,
        max_retries: int = 2,
        *,
        clock: Optional[Callable[[], datetime]] = None,
        min_interval: float = 0.05,
    ):
        self.timeout = timeout
        self.max_retries = max_retries
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            "Referer": "https://stock.naver.com/",
        })
        self._clock = clock or (lambda: datetime.now(KST))
        self._min_interval = max(0.0, float(min_interval))
        self._last_request_at = 0.0
        # 기호별로 받아 둔 전체 시리즈 — 한 실행에서 같은 종목을 여러 창으로
        # 물어도 fchart 요청은 더 큰 count 가 필요할 때만 한 번 더 나간다.
        self._series: dict[str, tuple[int, pd.DataFrame]] = {}

    # ── 파싱 ────────────────────────────────────────────────────
    @staticmethod
    def parse_chart(text: str) -> pd.DataFrame:
        """fchart XML 텍스트(EUC-KR 디코딩 후) → 표준 일봉 프레임."""

        rows: list[dict] = []
        for match in _ITEM_RE.finditer(text or ""):
            stamp, op, hi, lo, cl, vol = match.groups()
            try:
                close = float(cl)
                if close <= 0:
                    continue
                day = date(int(stamp[:4]), int(stamp[4:6]), int(stamp[6:8]))
                open_ = float(op) if float(op) > 0 else close
                high = float(hi) if float(hi) > 0 else close
                low = float(lo) if float(lo) > 0 else close
                volume = int(float(vol)) if float(vol) > 0 else 0
            except (TypeError, ValueError):
                continue
            rows.append({
                "date": day,
                "open": open_,
                "high": max(high, open_, close),
                "low": min(low, open_, close),
                "close": close,
                "adj_close": close,   # fchart 는 수정주가 — 조정 종가 = 종가
                "volume": volume,
            })
        if not rows:
            return empty_frame()
        frame = pd.DataFrame(rows, columns=EMPTY_COLUMNS)
        frame = frame.drop_duplicates(subset=["date"], keep="last")
        return frame.sort_values("date").reset_index(drop=True)

    # ── 요청 ────────────────────────────────────────────────────
    def _count_for(self, start: date) -> int:
        """``start`` 까지 닿는 fchart 봉 수 — 달력일 수를 상한으로 잡는다."""

        today = self._now_kst().date()
        days = (today - start).days
        return max(60, min(MAX_COUNT, days + 20))

    def _now_kst(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            return now.replace(tzinfo=KST)
        return now.astimezone(KST)

    def _request(self, symbol: str, count: int) -> pd.DataFrame:
        url = NAVER_CHART_URL.format(symbol=symbol, count=int(count))
        for attempt in range(self.max_retries + 1):
            try:
                if self._min_interval:
                    wait = self._min_interval - (time.monotonic() - self._last_request_at)
                    if wait > 0:
                        time.sleep(wait)
                resp = self.session.get(url, timeout=self.timeout)
                self._last_request_at = time.monotonic()
                if resp.status_code == 200:
                    content = getattr(resp, "content", b"")
                    if isinstance(content, bytes) and content:
                        text = content.decode("euc-kr", errors="ignore")
                    else:
                        text = str(getattr(resp, "text", "") or "")
                    frame = self.parse_chart(text)
                    if not frame.empty:
                        return frame
            except Exception:
                pass
            if attempt < self.max_retries:
                time.sleep(0.4 * (attempt + 1))
        return empty_frame()

    def _series_for(self, symbol: str, count: int) -> pd.DataFrame:
        cached = self._series.get(symbol)
        if cached is not None and cached[0] >= count:
            return cached[1]
        frame = self._request(symbol, count)
        if frame.empty:
            return empty_frame()
        self._series[symbol] = (count, frame)
        return frame

    def _drop_incomplete_today(self, frame: pd.DataFrame) -> pd.DataFrame:
        """장 마감 확정 전이면 오늘 봉을 뺀다 — 장중 부분 봉 차단."""

        if frame.empty:
            return frame
        now = self._now_kst()
        if now.time() >= MARKET_DATA_READY:
            return frame
        today = now.date()
        if not (frame["date"] == today).any():
            return frame
        return frame[frame["date"] < today].reset_index(drop=True)

    # ── PriceProvider ───────────────────────────────────────────
    def history(self, ticker: str, start: date, end: date) -> pd.DataFrame:
        symbol = str(ticker or "").strip().upper()
        if not is_kr_ticker(symbol):
            return empty_frame()
        frame = self._series_for(symbol, self._count_for(start))
        if frame.empty:
            return empty_frame()
        frame = self._drop_incomplete_today(frame)
        if frame.empty:
            return empty_frame()
        mask = (frame["date"] >= start) & (frame["date"] <= end)
        return frame[mask].sort_values("date").reset_index(drop=True)
