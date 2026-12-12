"""미국 실적발표 일정 — Nasdaq 공개 캘린더.

미국은 시총 상위 기업의 실적발표일이 분기마다 정해져 있고, 그 하루에 지수·동종
업종이 함께 움직입니다. Nasdaq의 공개 캘린더 API(`api.nasdaq.com/api/calendar/
earnings?date=YYYY-MM-DD`)는 날짜별 발표 예정 기업과 시가총액·예상 EPS를
돌려주므로, 시총 기준으로 걸러 **예정일만** 일정으로 저장합니다.

- 키 불필요(공개 JSON). 응답에 없는 날짜는 `data: null` ← 그 날짜는 발표 일정 없음.
- 시총 하한(기본 500억 달러) 미만은 버립니다. 시총 값이 없으면 버립니다.
- 발표 시각(`time-pre-market`/`time-after-hours`)은 event_time_context 로 남깁니다.
- 기업이 날짜를 확정하기 전 일정이므로 status 는 `EXPECTED`.
"""

from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from typing import Any, Optional

import requests

from event_radar.collectors.base import CollectorRunLog, log_collector_run
from event_radar.models import RawEvent

NASDAQ_EARNINGS_URL = "https://api.nasdaq.com/api/calendar/earnings"
NASDAQ_COMPANY_URL = "https://www.nasdaq.com/market-activity/stocks/{slug}/earnings"
_MARKET_CAP_RE = re.compile(r"[\d,]+")
_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,6}$")
_TIME_CONTEXT = {
    "time-pre-market": "PREMARKET",
    "time-after-hours": "AFTERHOURS",
    "time-not-supplied": "DATE_ONLY",
}


def parse_market_cap(text: Any) -> Optional[float]:
    """`$310,041,739,000` → 310041739000.0. 값이 없으면 None."""
    match = _MARKET_CAP_RE.search(str(text or ""))
    if not match:
        return None
    try:
        return float(match.group(0).replace(",", ""))
    except ValueError:
        return None


class NasdaqEarningsCollector:
    """Collect scheduled US earnings dates for large caps."""

    source_name = "NASDAQ_EARNINGS"

    def __init__(
        self,
        *,
        horizon_days: int = 45,
        min_market_cap: float = 50_000_000_000,
        max_per_day: int = 10,
        max_total: int = 90,
        timeout: int = 15,
        session: Any = None,
        sleep_seconds: float = 0.0,
        max_workers: int = 5,
    ) -> None:
        self.horizon_days = horizon_days
        self.min_market_cap = min_market_cap
        self.max_per_day = max_per_day
        self.max_total = max_total
        self.timeout = timeout
        self.sleep_seconds = sleep_seconds
        self.max_workers = max_workers
        self.session = session or requests.Session()
        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Origin": "https://www.nasdaq.com",
            "Referer": "https://www.nasdaq.com/market-activity/earnings",
        })

    def _rows_for(self, day: date) -> list[dict]:
        response = self.session.get(
            NASDAQ_EARNINGS_URL,
            params={"date": day.isoformat()},
            timeout=self.timeout,
        )
        if response.status_code != 200:
            raise ConnectionError(f"Nasdaq earnings calendar returned HTTP {response.status_code}")
        payload = response.json() or {}
        data = payload.get("data") or {}
        return data.get("rows") or []

    def _event(self, row: dict, day: date, announced_at: datetime) -> Optional[RawEvent]:
        symbol = str(row.get("symbol") or "").strip().upper()
        if not _SYMBOL_RE.match(symbol):
            return None
        market_cap = parse_market_cap(row.get("marketCap"))
        if market_cap is None or market_cap < self.min_market_cap:
            return None
        name = str(row.get("name") or symbol).strip()
        quarter = str(row.get("fiscalQuarterEnding") or "").strip()
        eps = str(row.get("epsForecast") or "").strip()
        report_time = str(row.get("time") or "").strip()
        evidence = f"Nasdaq earnings calendar {day.isoformat()}"
        if quarter:
            evidence += f" · fiscal quarter ending {quarter}"
        if eps:
            evidence += f" · EPS consensus {eps}"
        evidence += f" · market cap ${market_cap:,.0f}"
        if report_time:
            evidence += f" · {report_time}"
        return RawEvent(
            source_name=self.source_name,
            source_kind="SECONDARY",
            source_event_uid=f"{symbol}-{day.isoformat()}",
            source_url=NASDAQ_COMPANY_URL.format(slug=symbol.lower()),
            country="US",
            primary_ticker=symbol,
            primary_company=name,
            event_type="EARNINGS",
            event_name=f"{name} ({symbol}) 실적발표"[:180],
            announced_at=announced_at,
            event_date=day,
            date_precision="EXACT_DATE",
            window_start=day,
            window_end=day,
            event_time_context=_TIME_CONTEXT.get(report_time, "DATE_ONLY"),
            status="EXPECTED",
            evidence_text=evidence,
            ingest_mode="AUTO",
        )

    def collect(self, since: datetime) -> list[RawEvent]:
        started = time.time()
        events: list[RawEvent] = []
        days_ok = 0
        days_failed = 0
        first_day = since.date()
        last_day = first_day + timedelta(days=self.horizon_days)

        # 평일만 조회하고, Nasdaq 응답이 느리므로(건당 1~9초) 병렬로 당긴다.
        days: list[date] = []
        day = first_day
        while day <= last_day:
            if day.weekday() < 5:
                days.append(day)
            day += timedelta(days=1)

        def fetch(day: date) -> tuple[date, Optional[list[dict]]]:
            try:
                return day, self._rows_for(day)
            except Exception:
                return day, None

        if len(days) > 1:
            with ThreadPoolExecutor(max_workers=min(self.max_workers, len(days))) as pool:
                results = list(pool.map(fetch, days))
        else:
            results = [fetch(d) for d in days]

        for day, rows in results:
            if rows is None:
                days_failed += 1
                continue
            days_ok += 1
            picked: list[tuple[float, RawEvent]] = []
            for row in rows:
                event = self._event(row, day, since)
                if event is None:
                    continue
                picked.append((parse_market_cap(row.get("marketCap")) or 0.0, event))
            picked.sort(key=lambda item: item[0], reverse=True)
            events.extend(event for _, event in picked[: self.max_per_day])
            if self.sleep_seconds:
                time.sleep(self.sleep_seconds)

        events = events[: self.max_total]
        events.sort(key=lambda event: (event.event_date, event.primary_ticker))
        duration = time.time() - started
        if days_ok == 0 and days_failed:
            log_collector_run(CollectorRunLog(
                source_name=self.source_name,
                status="FAILED",
                items_count=0,
                duration_sec=duration,
                error_message=f"all {days_failed} Nasdaq requests failed",
            ))
        else:
            log_collector_run(CollectorRunLog(
                source_name=self.source_name,
                status="SUCCESS",
                items_count=len(events),
                duration_sec=duration,
                error_message=f"{days_failed} day(s) failed" if days_failed else "",
            ))
        return events
