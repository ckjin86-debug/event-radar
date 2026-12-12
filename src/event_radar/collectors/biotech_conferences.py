"""주요 바이오·의학 학회 확정 일정 (JPM·AACR·ASCO·ESMO 등).

임상 결과 발표는 학회 일정에 몰립니다. 학회 날짜는 주최 측이 1~2년 전에
공지하므로, `config/biotech_conferences.yaml` 에 **공식 페이지에서 확인한
날짜와 출처 URL**(`source_url`, `verified_at`)만 적고 일정으로 내보냅니다.

- 단일 종목 이벤트가 아니므로 바이오 섹터 프록시 `XBI` 에 연결합니다
  (FDA 자문위 수집기와 같은 기준).
- 날짜·출처가 없는 항목은 버립니다(추정 금지).
"""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import yaml

from event_radar.collectors.base import CollectorRunLog, log_collector_run
from event_radar.models import RawEvent


def _as_date(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


class BiotechConferenceCollector:
    """Collect confirmed biotech/medical conference dates."""

    source_name = "BIOTECH_CONF"

    def __init__(
        self,
        config_path: Path | str = "config/biotech_conferences.yaml",
        *,
        horizon_days: int = 540,
        conferences: Optional[list[dict]] = None,
        ticker: str = "XBI",
        company: str = "바이오 섹터(XBI)",
    ) -> None:
        self.config_path = Path(config_path)
        self.horizon_days = horizon_days
        self.conferences = conferences
        self.ticker = ticker
        self.company = company

    def _load(self) -> list[dict]:
        if self.conferences is not None:
            return list(self.conferences)
        if not self.config_path.exists():
            return []
        with open(self.config_path, mode="r", encoding="utf-8") as handle:
            all_cfg = yaml.safe_load(handle) or {}
        cfg = (all_cfg.get("sources") or {}).get("biotech_conferences") or {}
        self.ticker = str(cfg.get("ticker") or self.ticker).upper()
        self.company = str(cfg.get("company") or self.company)
        self.horizon_days = int(cfg.get("horizon_days", self.horizon_days))
        return list(cfg.get("conferences") or [])

    def _event(self, entry: dict, announced_at: datetime) -> Optional[RawEvent]:
        start = _as_date(entry.get("start"))
        end = _as_date(entry.get("end")) or start
        source_url = str(entry.get("source_url") or "").strip()
        name = str(entry.get("name") or "").strip()
        slug = str(entry.get("slug") or "").strip()
        if start is None or end is None or not source_url or not name:
            return None
        if end < start:
            start, end = end, start
        city = str(entry.get("city") or "").strip()
        title = f"{name}" + (f" · {city}" if city else "")
        evidence = f"{name} {start.isoformat()}~{end.isoformat()}"
        if entry.get("verified_at"):
            evidence += f" · confirmed on official page {entry.get('verified_at')}"
        return RawEvent(
            source_name=self.source_name,
            source_kind="ORGANIZER",
            source_event_uid=slug or f"{name}-{start.isoformat()}",
            source_url=source_url,
            country="US",
            primary_ticker=self.ticker,
            primary_company=self.company,
            event_type="BIOTECH_CONFERENCE",
            event_name=title[:180],
            announced_at=announced_at,
            event_date=start,
            date_precision="EXACT_DATE",
            window_start=start,
            window_end=end,
            event_time_context="DATE_ONLY",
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
        for entry in self._load():
            event = self._event(entry, since)
            if event is None:
                skipped += 1
                continue
            if (event.window_end or event.event_date) < first_day:
                continue
            if event.event_date > last_day:
                continue
            events.append(event)
        events.sort(key=lambda event: event.event_date)
        log_collector_run(CollectorRunLog(
            source_name=self.source_name,
            status="SUCCESS" if events else "FAILED",
            items_count=len(events),
            duration_sec=time.time() - started,
            error_message=f"skipped {skipped} invalid entry(ies)" if skipped else "",
        ))
        return events
