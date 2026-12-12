"""ClinicalTrials.gov scheduled primary-completion milestones.

임상은 "결과가 나온 뉴스"로만 잡히면 늦습니다. 임상시험 등록(ClinicalTrials.gov)
문서에는 후원사가 직접 기재한 **1차 완료 예정일(primary completion date)** 이
있으므로, 그 날짜를 확정된 일정으로 미리 올립니다.

- 원천: ClinicalTrials.gov API v2 (`/api/v2/studies`, 공개·키 불필요)
- 날짜: 등록 문서의 `primaryCompletionDateStruct.date` (대부분 `ESTIMATED`,
  후원사가 기재한 값 그대로). 날짜를 만들거나 보정하지 않습니다.
- 범위: `config/clinical_sponsors.yaml` 의 후원사·허용 단계·기간(기본 180일)
- 상태: 후원사 추정일이므로 `EXPECTED` (확정 공고가 아니라 예정일)

`YYYY-MM`, `YYYY` 처럼 일 단위가 없는 값은 그 달·해 창(window)으로 저장하고
`date_precision` 을 MONTH/YEAR 로 남깁니다.
"""

from __future__ import annotations

import calendar
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional

import requests
import yaml

from event_radar.collectors.base import CollectorRunLog, log_collector_run
from event_radar.models import RawEvent

CT_API_URL = "https://clinicaltrials.gov/api/v2/studies"
CT_STUDY_URL = "https://clinicaltrials.gov/study/{nct}"
CT_FIELDS = (
    "NCTId,BriefTitle,Phase,OverallStatus,PrimaryCompletionDate,"
    "PrimaryCompletionDateType,LeadSponsorName,Condition,EnrollmentCount"
)
ACTIVE_STATUSES = (
    "RECRUITING",
    "ACTIVE_NOT_RECRUITING",
    "NOT_YET_RECRUITING",
    "ENROLLING_BY_INVITATION",
)
PHASE_ORDER = {
    "PHASE1": 1,
    "EARLY_PHASE1": 1,
    "PHASE2": 2,
    "PHASE2_PHASE3": 2.5,
    "PHASE3": 3,
    "PHASE4": 4,
}
DEFAULT_PHASES = ("PHASE3",)

# 상용화 후 접근·연장·관찰 연구는 새 결과가 나오는 일정이 아니므로 뺀다.
# (예: Continued Access, Roll Over, Long-term Extension, Registry, BE/PK 유사성)
NON_CATALYST_TITLE = re.compile(
    r"continued access|expanded access|compassionate use|roll[\s-]?over|"
    r"open[\s-]?label|long[\s-]?term (?:safety|efficacy|extension|follow|treatment)|"
    r"extension study|registry|observational|real[\s-]?world|"
    r"bioequivalence|bio-equivalence|pharmacokinetic similarity|"
    r"drug[\s-]drug interaction|food[\s-]effect|first[\s-]in[\s-]human|"
    r"\bBA/BE\b",
    re.IGNORECASE,
)


def is_catalyst_study(title: str) -> bool:
    """결과(readout)가 새로 나올 수 있는 임상인지 — 연장·접근·관찰 연구는 제외."""
    return not NON_CATALYST_TITLE.search(title or "")


def parse_precision_window(text: str) -> Optional[tuple[date, date, date, str]]:
    """`2027-06-19` / `2027-06` / `2027` → (event_date, window_start, window_end, precision).

    값이 없거나 형식이 다르면 None — 날짜를 추정하지 않습니다.
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    parts = raw.split("-")
    try:
        if len(parts) == 3:
            day = date(int(parts[0]), int(parts[1]), int(parts[2]))
            return day, day, day, "EXACT_DATE"
        if len(parts) == 2:
            year, month = int(parts[0]), int(parts[1])
            start = date(year, month, 1)
            end = date(year, month, calendar.monthrange(year, month)[1])
            return start, start, end, "MONTH"
        if len(parts) == 1 and len(raw) == 4:
            year = int(raw)
            return date(year, 1, 1), date(year, 1, 1), date(year, 12, 31), "YEAR"
    except ValueError:
        return None
    return None


def _phases_of(protocol: dict) -> list[str]:
    design = protocol.get("designModule") or {}
    phases = design.get("phases") or []
    return [str(p).upper() for p in phases if p]


def _phase_allowed(phases: Iterable[str], allowed: Iterable[str]) -> bool:
    allowed_set = {str(p).upper() for p in allowed}
    return any(p in allowed_set for p in phases)


def _phase_label(phases: Iterable[str]) -> str:
    labels = [p.replace("PHASE", "Phase ").replace("_", "/") for p in phases]
    return ", ".join(labels) if labels else "단계 미기재"


class ClinicalTrialsCollector:
    """Collect scheduled primary-completion dates for chosen sponsors."""

    source_name = "CT_GOV"

    def __init__(
        self,
        config_path: Path | str = "config/clinical_sponsors.yaml",
        *,
        sponsors: Optional[list[dict]] = None,
        horizon_days: int = 180,
        max_total: int = 70,
        page_size: int = 40,
        timeout: int = 20,
        session: Any = None,
    ) -> None:
        self.config_path = Path(config_path)
        self.sponsors = sponsors
        self.horizon_days = horizon_days
        self.max_total = max_total
        self.page_size = page_size
        self.timeout = timeout
        self.session = session or requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (compatible; EventRadar/1.0; +https://github.com/ckjin86-debug/event-radar)",
            "Accept": "application/json",
        })

    # ── config ────────────────────────────────────────────────
    def _load_sponsors(self) -> list[dict]:
        if self.sponsors is not None:
            return list(self.sponsors)
        cfg: dict = {}
        if self.config_path.exists():
            with open(self.config_path, mode="r", encoding="utf-8") as handle:
                all_cfg = yaml.safe_load(handle) or {}
            cfg = (all_cfg.get("sources") or {}).get("clinical_trials") or {}
            self.horizon_days = int(cfg.get("horizon_days", self.horizon_days))
            self.max_total = int(cfg.get("max_total", self.max_total))
            self.page_size = int(cfg.get("page_size", self.page_size))
        return list(cfg.get("sponsors") or [])

    # ── query ─────────────────────────────────────────────────
    def _query(self, sponsor: dict, start: date, end: date) -> list[dict]:
        status_expr = " OR ".join(ACTIVE_STATUSES)
        advanced = (
            f"AREA[LeadSponsorName]{sponsor['query']} AND "
            f"AREA[PrimaryCompletionDate]RANGE[{start.isoformat()},{end.isoformat()}] AND "
            f"AREA[OverallStatus]({status_expr})"
        )
        response = self.session.get(
            CT_API_URL,
            params={
                "filter.advanced": advanced,
                "pageSize": self.page_size,
                "fields": CT_FIELDS,
            },
            timeout=self.timeout,
        )
        if response.status_code != 200:
            raise ConnectionError(
                f"ClinicalTrials.gov returned HTTP {response.status_code} for {sponsor['query']}"
            )
        payload = response.json()
        return payload.get("studies") or []

    # ── event ─────────────────────────────────────────────────
    def _event(self, sponsor: dict, study: dict, announced_at: datetime) -> Optional[RawEvent]:
        protocol = study.get("protocolSection") or {}
        nct = str((protocol.get("identificationModule") or {}).get("nctId") or "").strip()
        if not nct:
            return None
        status_module = protocol.get("statusModule") or {}
        completion = status_module.get("primaryCompletionDateStruct") or {}
        parsed = parse_precision_window(completion.get("date"))
        if parsed is None:
            return None
        event_date, window_start, window_end, precision = parsed
        if window_end < announced_at.date():
            return None

        phases = _phases_of(protocol)
        title = str((protocol.get("identificationModule") or {}).get("briefTitle") or "").strip()
        if not is_catalyst_study(title):
            return None
        lead = str((protocol.get("sponsorCollaboratorsModule") or {}).get("leadSponsor", {}).get("name") or sponsor.get("query"))
        conditions = (protocol.get("conditionsModule") or {}).get("conditions") or []
        condition = str(conditions[0]) if conditions else ""
        completion_type = str(completion.get("type") or "").strip()
        evidence = (
            f"Primary completion date {completion.get('date')}"
            f"{' (' + completion_type + ')' if completion_type else ''} · "
            f"{_phase_label(phases)} · {status_module.get('overallStatus') or 'status n/a'} · "
            f"lead sponsor {lead}"
            + (f" · {condition}" if condition else "")
        )
        return RawEvent(
            source_name=self.source_name,
            source_kind="REGULATOR",
            source_event_uid=nct,
            source_url=CT_STUDY_URL.format(nct=nct),
            country=str(sponsor.get("market") or "US").upper(),
            primary_ticker=str(sponsor.get("ticker") or "").strip().upper(),
            primary_company=str(sponsor.get("company") or lead).strip(),
            event_type="CLINICAL_MILESTONE",
            event_name=f"{nct} {title}"[:180],
            announced_at=announced_at,
            event_date=event_date,
            date_precision=precision,
            window_start=window_start,
            window_end=window_end,
            event_time_context="DATE_ONLY",
            status="EXPECTED",
            evidence_text=evidence,
            ingest_mode="AUTO",
        )

    # ── run ───────────────────────────────────────────────────
    def collect(self, since: datetime) -> list[RawEvent]:
        started = time.time()
        events: list[RawEvent] = []
        errors: list[str] = []
        attempted = 0
        start = since.date()
        end = start + timedelta(days=self.horizon_days)
        sponsors = self._load_sponsors()

        for sponsor in sponsors:
            if not sponsor.get("query"):
                continue
            allowed = sponsor.get("phases") or list(DEFAULT_PHASES)
            limit = int(sponsor.get("max_items", 4))
            attempted += 1
            try:
                studies = self._query(sponsor, start, end)
            except Exception as exc:  # 후원사 하나가 실패해도 나머지는 계속
                errors.append(f"{sponsor['query']}: {type(exc).__name__}")
                continue

            picked: list[tuple[date, RawEvent]] = []
            for study in studies:
                protocol = study.get("protocolSection") or {}
                if not _phase_allowed(_phases_of(protocol), allowed):
                    continue
                event = self._event(sponsor, study, since)
                if event is None:
                    continue
                picked.append((event.event_date, event))
            picked.sort(key=lambda item: item[0])
            events.extend(event for _, event in picked[:limit])
            if len(events) >= self.max_total:
                break

        events.sort(key=lambda event: (event.event_date, event.event_name))
        events = events[: self.max_total]

        if events or (attempted and len(errors) < attempted):
            log_collector_run(CollectorRunLog(
                source_name=self.source_name,
                status="SUCCESS",
                items_count=len(events),
                duration_sec=time.time() - started,
                error_message="; ".join(errors)[:300],
            ))
        else:
            log_collector_run(CollectorRunLog(
                source_name=self.source_name,
                status="FAILED",
                items_count=0,
                duration_sec=time.time() - started,
                error_message="; ".join(errors)[:300] or "no sponsors configured",
            ))
        return events
