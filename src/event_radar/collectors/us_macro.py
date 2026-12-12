"""미국 주요 거시지표 발표 일정 — BLS 공식 발표 일정표.

CPI·고용보고서·PPI는 **발표 날짜가 미리 공표**되어 있습니다. 그런데 BLS
(bls.gov)는 자동 수집 프로그램의 접근을 차단(HTTP 403)하므로, 수집기가 매번
페이지를 긁는 대신 공식 일정표에서 확인한 값을 표로 두고 읽습니다.

- 원천 표: `config/us_macro_calendar.csv`
- 각 행은 BLS 공식 일정 페이지(`source_url`)에서 확인한 날짜·시각이며
  `verified_at` 에 확인일이 남아 있습니다.
- `source_url` 이 없거나 날짜가 해석되지 않는 행은 **버립니다**(추정 금지).
- FOMC 는 `FOMC` 수집기가 실시간으로 가져오므로 여기서 다루지 않습니다.

표가 비거나 남은 일정이 30일 미만이 되면 실행 로그에 갱신 필요를 남깁니다.
"""

from __future__ import annotations

import csv
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from event_radar.collectors.base import CollectorRunLog, log_collector_run
from event_radar.models import RawEvent

SERIES_LABELS = {
    "CPI": "미국 CPI",
    "EMP": "미국 고용보고서",
    "PPI": "미국 PPI",
}
STALE_WARNING_DAYS = 30


def _parse_date(text: str) -> Optional[date]:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


class UsMacroCalendarCollector:
    """Collect officially scheduled US macro releases from the verified table."""

    source_name = "US_MACRO"

    def __init__(
        self,
        calendar_path: Path | str = "config/us_macro_calendar.csv",
        *,
        horizon_days: int = 400,
        records: Optional[list[dict]] = None,
    ) -> None:
        self.calendar_path = Path(calendar_path)
        self.horizon_days = horizon_days
        self.records = records

    def _load_rows(self) -> list[dict]:
        if self.records is not None:
            return list(self.records)
        if not self.calendar_path.exists():
            return []
        with open(self.calendar_path, mode="r", encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))

    def _event(self, row: dict, announced_at: datetime) -> Optional[RawEvent]:
        release_day = _parse_date(row.get("release_date", ""))
        source_url = str(row.get("source_url") or "").strip()
        series = str(row.get("series") or "").strip().upper()
        if release_day is None or not source_url:
            return None
        label = SERIES_LABELS.get(series) or str(row.get("event_name") or "").strip() or series
        reference = str(row.get("reference_period") or "").strip()
        release_time = str(row.get("release_time_et") or "").strip()
        evidence = f"BLS release schedule: {row.get('event_name') or label}"
        if reference:
            evidence += f" ({reference}분)"
        evidence += f" · {release_day.isoformat()}"
        if release_time:
            evidence += f" {release_time} ET"
        if row.get("verified_at"):
            evidence += f" · verified {row.get('verified_at')}"
        return RawEvent(
            source_name=self.source_name,
            source_kind="REGULATOR",
            source_event_uid=f"{series or 'MACRO'}-{release_day.isoformat()}",
            source_url=source_url,
            country="US",
            primary_ticker="^GSPC",
            primary_company=label,
            event_type="MACRO_INDICATOR",
            event_name=f"{label} 발표" + (f" ({reference}분)" if reference else ""),
            announced_at=announced_at,
            event_date=release_day,
            date_precision="EXACT_DATE",
            window_start=release_day,
            window_end=release_day,
            event_time_context="INTRADAY" if release_time else "DATE_ONLY",
            status="CONFIRMED",
            evidence_text=evidence,
            ingest_mode="AUTO",
        )

    def collect(self, since: datetime) -> list[RawEvent]:
        started = time.time()
        events: list[RawEvent] = []
        skipped = 0
        first_day = since.date()
        last_day = first_day + timedelta(days=self.horizon_days)
        future_days: list[date] = []

        for row in self._load_rows():
            event = self._event(row, since)
            if event is None:
                skipped += 1
                continue
            if event.event_date < first_day:
                continue
            future_days.append(event.event_date)
            if event.event_date <= last_day:
                events.append(event)

        events.sort(key=lambda event: (event.event_date, event.primary_company))
        note = f"skipped {skipped} invalid row(s)" if skipped else ""
        if future_days:
            remaining = (max(future_days) - first_day).days
            if remaining < STALE_WARNING_DAYS:
                note = (note + " · " if note else "") + (
                    f"US macro table expires in {remaining} day(s) — refresh config/us_macro_calendar.csv"
                )
        elif not note:
            note = "no future macro rows — refresh config/us_macro_calendar.csv"

        log_collector_run(CollectorRunLog(
            source_name=self.source_name,
            status="SUCCESS" if events else "FAILED",
            items_count=len(events),
            duration_sec=time.time() - started,
            error_message=note[:300],
        ))
        return events
