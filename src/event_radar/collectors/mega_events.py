"""글로벌 대형 행사 일정 — 테크 컨퍼런스·스포츠 (CES·MWC·GTC·올림픽 등).

증시 전체의 관심이 한 곳에 쏠리는 행사(개막식·키노트)는 특정 종목이 아니라
시장 전체의 일정입니다. 날짜는 주최 측 공식 페이지에서 확인한 값만
`config/mega_events.yaml` 에 적고(`source_url`, `verified_at`), 수집기는
그 표를 일정으로 옮깁니다.

- `tickers` 가 비어 있으면 종목 없이 '시장 전체 일정' 한 줄로 나갑니다.
- `tickers` 가 있으면 종목별로 한 줄씩(예: GTC → NVDA) 나갑니다.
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


class MegaEventCollector:
    """Collect confirmed dates for market-moving global events."""

    source_name = "MEGA_EVENT"

    def __init__(
        self,
        config_path: Path | str = "config/mega_events.yaml",
        *,
        horizon_days: int = 1100,
        events: Optional[list[dict]] = None,
    ) -> None:
        self.config_path = Path(config_path)
        self.horizon_days = horizon_days
        self.events = events

    def _load(self) -> list[dict]:
        if self.events is not None:
            return list(self.events)
        if not self.config_path.exists():
            return []
        with open(self.config_path, mode="r", encoding="utf-8") as handle:
            all_cfg = yaml.safe_load(handle) or {}
        cfg = (all_cfg.get("sources") or {}).get("mega_events") or {}
        self.horizon_days = int(cfg.get("horizon_days", self.horizon_days))
        return list(cfg.get("events") or [])

    def _rows_for(self, entry: dict, announced_at: datetime) -> list[RawEvent]:
        start = _as_date(entry.get("start"))
        end = _as_date(entry.get("end")) or start
        source_url = str(entry.get("source_url") or "").strip()
        name = str(entry.get("name") or "").strip()
        slug = str(entry.get("slug") or "").strip()
        if start is None or end is None or not source_url or not name:
            return []
        if end < start:
            start, end = end, start
        market = str(entry.get("market") or "US").strip().upper()
        evidence = f"{name} {start.isoformat()}~{end.isoformat()}"
        if entry.get("verified_at"):
            evidence += f" · confirmed on official page {entry.get('verified_at')}"
        tickers = [t for t in (entry.get("tickers") or []) if isinstance(t, dict)]
        targets: list[dict] = tickers or [{"ticker": "", "company": name}]
        rows: list[RawEvent] = []
        for target in targets:
            ticker = str(target.get("ticker") or "").strip().upper()
            company = str(target.get("company") or name).strip()
            uid = slug or f"{name}-{start.isoformat()}"
            if ticker:
                uid = f"{uid}-{ticker}"
            rows.append(RawEvent(
                source_name=self.source_name,
                source_kind="ORGANIZER",
                source_event_uid=uid,
                source_url=source_url,
                country=market if market in {"KR", "US"} else "US",
                primary_ticker=ticker,
                primary_company=company if ticker else name,
                event_type="MEGA_EVENT",
                event_name=name[:180],
                announced_at=announced_at,
                event_date=start,
                date_precision="EXACT_DATE",
                window_start=start,
                window_end=end,
                event_time_context="DATE_ONLY",
                status="CONFIRMED",
                evidence_text=evidence,
                ingest_mode="AUTO",
            ))
        return rows

    def collect(self, since: datetime) -> list[RawEvent]:
        started = time.time()
        events: list[RawEvent] = []
        skipped = 0
        first_day = since.date()
        last_day = first_day + timedelta(days=self.horizon_days)
        for entry in self._load():
            rows = self._rows_for(entry, since)
            if not rows:
                skipped += 1
                continue
            for event in rows:
                if (event.window_end or event.event_date) < first_day:
                    continue
                if event.event_date > last_day:
                    continue
                events.append(event)
        events.sort(key=lambda event: (event.event_date, event.primary_ticker))
        log_collector_run(CollectorRunLog(
            source_name=self.source_name,
            status="SUCCESS" if events else "FAILED",
            items_count=len(events),
            duration_sec=time.time() - started,
            error_message=f"skipped {skipped} invalid entry(ies)" if skipped else "",
        ))
        return events
