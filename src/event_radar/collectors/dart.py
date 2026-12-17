"""DART (Data Analysis, Retrieval and Transfer System) corporate action collector."""

from __future__ import annotations
import json
import os
import re
import time
from datetime import date, datetime
from pathlib import Path
from typing import Optional
import requests
from event_radar.models import RawEvent
from event_radar.collectors.base import CollectorRunLog, log_collector_run


DART_EVENT_MAP = [
    ("무상증자", "BONUS_ISSUE"),
    ("유상증자", "RIGHTS_ISSUE"),
    ("주식분할", "STOCK_SPLIT"),
    ("액면분할", "STOCK_SPLIT"),
    ("보호예수", "LOCKUP_EXPIRY"),
    ("의무보유", "LOCKUP_EXPIRY"),
    ("잠정실적", "EARNINGS"),
    ("영업실적", "EARNINGS"),
    # 2026-12-15: 주가를 움직이는 선행 재료로 쓰이는 주요사항보고(공시)
    # 단일판매·공급계약은 매출 대비 규모가 큰 수주를, 자기주식 취득·소각은
    # 주주환원을, 콜옵션 행사는 전환 유도를 알리는 신호다.
    ("단일판매", "CONTRACT"),
    ("공급계약", "CONTRACT"),
    ("자기주식취득", "SHARE_BUYBACK"),
    ("자사주취득", "SHARE_BUYBACK"),
    ("자기주식소각", "SHARE_CANCELLATION"),
    ("주식소각", "SHARE_CANCELLATION"),
    ("콜옵션", "CB_CALL_OPTION"),
]
# 자기주식 처분은 물량 부담(오버행)이라 선행 재료로 쓰지 않는다.
DART_NEGATIVE_KEYWORDS = ("자기주식처분", "자사주처분")

# 2026-12-16 자사주·임원 백테스트: 자사주 '취득결정'(주요사항보고서)과 집행이
# 끝난 뒤의 '취득결과보고서'는 성격이 반대다 — D+20 중앙 +1.65% vs -0.89%,
# 초과 중앙 +1.42% vs -2.19%. 둘을 한 시그널로 합치면 +1.19%로 희석된다.
# 그래서 결과·현황 보고(사후 보고)는 이벤트로 올리지 않고, 취득결정·신탁계약
# 체결결정만 SHARE_BUYBACK 으로 남긴다. 원자료 누적(data/derived/
# dart_treasury.csv)은 collectors/dart_insider.py 가 계속 전량 담당한다.
DART_TREASURY_TITLE_KEYWORDS = ("자기주식", "자사주")
DART_TREASURY_RESULT_KEYWORDS = ("결과보고", "집행결과", "현황보고", "상황보고")
# 자기주식취득신탁계약해지결정은 제목에 '자기주식취득'이 들어가 SHARE_BUYBACK 으로
# 잡히지만, 신탁 계약을 끝내는 공시라 매입은 거기서 멈춘다(주주환원 축소).
# 2026-12-16 백테스트의 취득 '결정' 그룹(ACQUISITION·TRUST_ACQUISITION)에도 없던
# 유형이라 매수 신호로 쓸 근거가 없다 — 신탁계약체결·연장결정만 남긴다.
DART_TREASURY_TERMINATION_KEYWORDS = ("신탁계약해지", "해지결정")


def is_treasury_result_report(title: str) -> bool:
    """자사주 집행 후 사후 보고(취득·처분결과보고서 등)인지 — 제목만 본다.

    '결정'을 보고하는 주요사항보고서는 False, 집행이 끝난 뒤 실제 취득·처분
    수량을 보고하는 결과·현황 보고서는 True. 정정 접두("[기재정정]")가 붙어도
    제목에 결과보고가 있으면 사후 보고로 본다.
    """
    compact = str(title or "").replace(" ", "")
    if not any(keyword in compact for keyword in DART_TREASURY_TITLE_KEYWORDS):
        return False
    return any(keyword in compact for keyword in DART_TREASURY_RESULT_KEYWORDS)


def is_treasury_trust_termination(title: str) -> bool:
    """자사주 취득 신탁계약 '해지결정'인지 — 제목만 본다.

    ``주요사항보고서(자기주식취득신탁계약해지결정)`` 은 제목에 '자기주식취득'이
    있어 취득 신호로 걸리지만, 신탁 계약을 해지해 매입을 멈추는 공시다.
    신탁계약체결결정·연장결정은 취득이 이어지므로 계속 SHARE_BUYBACK 으로 둔다.
    정정 접두("[기재정정]")가 붙어도 제목에 해지가 있으면 True.
    """
    compact = str(title or "").replace(" ", "")
    if not any(keyword in compact for keyword in DART_TREASURY_TITLE_KEYWORDS):
        return False
    return any(keyword in compact for keyword in DART_TREASURY_TERMINATION_KEYWORDS)


DART_RIGHTS_ISSUE_DETAIL_URL = "https://opendart.fss.or.kr/api/piicDecsn.json"


class DartCollector:
    """Collector for Korean official corporate disclosures from DART."""

    source_name: str = "DART"

    def __init__(
        self,
        api_key: Optional[str] = None,
        fixture_path: Optional[Path | str] = None,
        timeout: int = 10,
    ):
        self.api_key = api_key or os.getenv("DART_API_KEY", "")
        self.fixture_path = Path(fixture_path) if fixture_path else None
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) EventRadar/1.0"
        })

    @staticmethod
    def _is_convertible_listing(title: str, details: str = "") -> bool:
        """Keep convertibles only when conversion/exercise leads to an actual listing."""
        combined = f"{title} {details}".replace(" ", "")
        has_exercise = any(
            keyword in combined
            for keyword in ("전환청구권행사", "전환권행사", "신주인수권행사")
        )
        has_listing = "신주상장" in combined or "상장예정" in combined
        return has_exercise and has_listing

    def _classify_event_type(self, title: str, details: str = "") -> Optional[str]:
        if self._is_convertible_listing(title, details):
            return "CONVERTIBLE_LISTING"
        combined = f"{title} {details}"
        if any(keyword in combined for keyword in DART_NEGATIVE_KEYWORDS):
            return None
        # 자사주 취득결과보고서(사후 보고)는 선행 재료가 아니다 — 신호에서 분리.
        if is_treasury_result_report(title):
            return None
        # 자사주 취득 신탁계약 해지결정은 매입 중단이라 취득 결정과 부호가 반대다.
        if is_treasury_trust_termination(title):
            return None
        for kw, ev_type in DART_EVENT_MAP:
            if kw in title:
                return ev_type
        return None

    def _extract_date(self, text: str, default_date: date) -> date:
        # Match YYYY-MM-DD or YYYY.MM.DD or YYYY년 MM월 DD일
        m = re.search(r"(\d{4})[-./년\s]+(\d{1,2})[-./월\s]+(\d{1,2})", text)
        if m:
            try:
                return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                pass
        return default_date

    @staticmethod
    def _parse_amount(value: object) -> int:
        """Parse OpenDART monetary strings such as '5,000,000,000' safely."""
        text = str(value or "").strip().replace(",", "")
        if not text or text in {"-", "--"}:
            return 0
        try:
            return int(float(text))
        except (TypeError, ValueError):
            return 0

    def _load_rights_issue_detail(
        self,
        item: dict,
        since: datetime,
        end_at: datetime,
    ) -> Optional[dict]:
        """Return structured rights-issue detail only when facility funding is positive."""
        rcept_no = str(item.get("rcept_no", "")).strip()

        # Deterministic fixture support without network calls.
        if self.fixture_path:
            detail = item.get("rights_issue_detail")
            if isinstance(detail, dict) and self._parse_amount(detail.get("fdpp_fclt")) > 0:
                return detail
            if self._parse_amount(item.get("fdpp_fclt")) > 0:
                return item
            return None

        corp_code = str(item.get("corp_code", "")).strip()
        if not self.api_key or not corp_code or not rcept_no:
            return None

        params = {
            "crtfc_key": self.api_key,
            "corp_code": corp_code,
            "bgn_de": since.strftime("%Y%m%d"),
            "end_de": end_at.strftime("%Y%m%d"),
        }
        try:
            resp = self.session.get(
                DART_RIGHTS_ISSUE_DETAIL_URL,
                params=params,
                timeout=self.timeout,
            )
            if resp.status_code != 200:
                return None
            payload = resp.json()
            if payload.get("status") != "000":
                return None
            for detail in payload.get("list", []):
                if str(detail.get("rcept_no", "")).strip() != rcept_no:
                    continue
                if self._parse_amount(detail.get("fdpp_fclt")) > 0:
                    return detail
                return None
        except Exception:
            # A detail lookup failure must not promote a generic rights issue into the radar.
            return None
        return None

    def collect(self, since: datetime) -> list[RawEvent]:
        """Collect corporate action disclosures."""
        start_time = time.time()
        events: list[RawEvent] = []

        try:
            now = datetime.now()

            # 1. Use local fixture if provided
            if self.fixture_path and self.fixture_path.exists():
                with open(self.fixture_path, mode="r", encoding="utf-8") as f:
                    data = json.load(f)
                items = data.get("list", [])
            elif self.api_key:
                # OpenDART list API query
                bgn_de = since.strftime("%Y%m%d")
                end_de = now.strftime("%Y%m%d")
                url = f"https://opendart.fss.or.kr/api/list.json?crtfc_key={self.api_key}&bgn_de={bgn_de}&end_de={end_de}&pblntf_ty=B&page_count=100"
                resp = self.session.get(url, timeout=self.timeout)
                if resp.status_code != 200:
                    raise ConnectionError(f"DART HTTP {resp.status_code}")
                data = resp.json()
                items = data.get("list", [])
            else:
                # Neither fixture nor API key: return empty gracefully
                items = []

            for item in items:
                report_nm = item.get("report_nm", "")
                details = item.get("details", "")
                ev_type = self._classify_event_type(report_nm, details)
                if not ev_type:
                    continue

                ticker = item.get("stock_code", "").strip()
                if not ticker:
                    continue

                rcept_no = item.get("rcept_no", "").strip()
                rcept_dt_str = item.get("rcept_dt", "").strip()
                try:
                    ann_date = datetime.strptime(rcept_dt_str, "%Y%m%d") if len(rcept_dt_str) == 8 else since
                except ValueError:
                    ann_date = since

                raw_payload = dict(item)
                evidence_text = details.strip() or report_nm
                event_name = f"{item.get('corp_name', '')} {report_nm}".strip()

                # Generic rights issues are noisy. Keep only those with explicit facility/capex funding.
                if ev_type == "RIGHTS_ISSUE":
                    detail = self._load_rights_issue_detail(item, since=since, end_at=now)
                    if detail is None:
                        continue
                    facility_raw = str(detail.get("fdpp_fclt", "")).strip()
                    ev_type = "CAPEX_FINANCING"
                    event_name = f"{item.get('corp_name', '')} 시설자금 조달 유상증자".strip()
                    evidence_text = f"{report_nm}; 시설자금 {facility_raw}원"
                    raw_payload["rights_issue_detail"] = detail

                # Target event date from disclosure details or item
                if "event_date" in item:
                    ev_date = date.fromisoformat(item["event_date"].strip()[:10])
                else:
                    ev_date = self._extract_date(details, default_date=ann_date.date())

                url = f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}" if rcept_no else ""

                events.append(
                    RawEvent(
                        source_name="DART",
                        source_kind="REGULATOR",
                        source_event_uid=rcept_no or None,
                        source_url=url,
                        country="KR",
                        primary_ticker=ticker,
                        primary_company=item.get("corp_name", "").strip(),
                        event_type=ev_type,
                        event_name=event_name,
                        announced_at=ann_date,
                        event_date=ev_date,
                        event_time_context="DATE_ONLY",
                        status="CONFIRMED",
                        evidence_text=evidence_text,
                        ingest_mode="AUTO",
                        raw_payload=raw_payload,
                    )
                )

            duration = time.time() - start_time
            log_collector_run(
                CollectorRunLog(
                    source_name=self.source_name,
                    status="SUCCESS",
                    items_count=len(events),
                    duration_sec=duration,
                )
            )
            return events

        except Exception as e:
            duration = time.time() - start_time
            log_collector_run(
                CollectorRunLog(
                    source_name=self.source_name,
                    status="FAILED",
                    items_count=0,
                    duration_sec=duration,
                    error_message=str(e),
                )
            )
            return []
