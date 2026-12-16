"""DART 임원·주요주주 소유보고(장내매수) + 자기주식 취득·소각 공시 수집기.

The 2026-12-15 combo backtest had to leave two leading materials at 0
samples: insider buying (``elestock``) and treasury-share buyback /
cancellation filings. This collector fills both gaps from the same DART
OpenAPI key the pipeline already uses (``DART_API_KEY`` in CI).

Two feeds, one collector:

1. **임원·주요주주 소유보고** (``pblntf_ty=D`` / ``pblntf_detail_ty=D002``)
   Discovery comes from ``list.json`` — ``elestock.json`` only accepts a
   ``corp_code``, so it cannot be searched by date on its own. For each
   discovered corp, ``elestock.json`` returns that company's reports
   (OpenDART keeps roughly two years of them) with 소유 수/증감 수 and
   비율/증감 비율. Rows with a **positive** share change become
   ``INSIDER_BUY`` events; decreases and unchanged rows stay in the
   accumulated CSV only.
2. **자기주식 취득·처분·소각** (``E001`` 자기주식취득/처분 + ``B001``
   주요사항보고서 filtered to 자기주식) — accumulated with the filing's
   action (취득 / 신탁계약체결 / 신탁계약해지 / 소각 / 처분). The event
   stream for these already exists in ``collectors/dart.py``
   (``SHARE_BUYBACK`` / ``SHARE_CANCELLATION``, same ``rcept_no``), so this
   collector never emits a second event for the same filing — it only
   builds the dataset the backtest needs.

Accumulation format matches the pipeline's other derived files
(``data/derived/*.csv``), upserted by ``rcept_no`` so re-runs never
duplicate rows:

    data/derived/dart_insider_trades.csv   임원·주요주주 소유 변동
    data/derived/dart_treasury.csv         자기주식 취득·소각·처분

Safety: every network leg is individually guarded (missing key, HTTP
error, DART ``status`` 013 = no data, timeout, empty list) and the whole
``collect()`` degrades to ``[]`` with a FAILED run log — the 5% feed,
schedule collection and the page build must never break because this
collector had a bad day. Nothing is estimated: an unknown share change
stays blank, never 0.
"""

from __future__ import annotations

import csv
import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from event_radar.collectors.base import CollectorRunLog, log_collector_run
from event_radar.collectors.insider_detail import fetch_insider_detail
from event_radar.models import RawEvent


DART_LIST_URL = "https://opendart.fss.or.kr/api/list.json"
DART_ELESTOCK_URL = "https://opendart.fss.or.kr/api/elestock.json"
DART_DISCLOSURE_URL = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}"

# 공시 상세유형 (OpenDART 개발가이드)
INSIDER_FEED = ("D", "D002")          # 임원ㆍ주요주주특정증권등소유상황보고서
TREASURY_FEEDS = (("E", "E001"),      # 자기주식취득/처분
                  ("B", "B001"))      # 주요사항보고서(자기주식취득·소각 결정)

PAGE_COUNT = 100
MAX_PAGES = 10
# 한 실행에서 elestock 상세를 조회할 회사 수 상한 (OpenDART 요청 한도 보호).
MAX_CORPS_PER_RUN = 60
# 발견(list) 창 — 파이프라인 since(7일)보다 넓게 잡아 밀린 공시를 따라잡는다.
INSIDER_DISCOVERY_DAYS = 30
TREASURY_LOOKBACK_DAYS = 30
# elestock 이 돌려주는 회사별 이력 중 저장·이벤트로 만들 범위.
INSIDER_HISTORY_DAYS = 180
INSIDER_EVENT_DAYS = 30
# 요청 사이 간격 — OpenDART 초당 호출 보호.
REQUEST_PAUSE_SEC = 0.12
# 한 실행에서 원문(세부변동내역)을 파싱할 증가 보고 수 상한.
MAX_DOC_DETAILS_PER_RUN = 120

DEFAULT_DERIVED_DIR = Path("data/derived")
INSIDER_CSV_NAME = "dart_insider_trades.csv"
TREASURY_CSV_NAME = "dart_treasury.csv"

INSIDER_FIELDS = [
    "rcept_no", "rcept_dt", "corp_code", "corp_name", "stock_code", "reporter",
    "position", "registered", "main_shareholder",
    "shares_after", "shares_delta", "rate_after", "rate_delta",
    "direction", "acq_type", "acq_reason", "detail_status",
    "report_nm", "source_url",
]
TREASURY_FIELDS = [
    "rcept_no", "rcept_dt", "corp_code", "corp_name", "stock_code",
    "action", "report_nm", "filer", "source_url",
]


def _text(value: Any) -> str:
    text = str(value or "").strip()
    return "" if text in {"-", "--", "해당없음"} else text


def _number(value: Any) -> Optional[float]:
    """'1,234' / '+12,345' / '-' → float or None (never a guessed 0)."""
    text = str(value or "").strip().replace(",", "").replace(" ", "")
    if not text or text in {"-", "--"}:
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _parse_rcept_dt(value: Any, fallback: datetime) -> datetime:
    text = str(value or "").replace("-", "").replace(".", "")[:8]
    if len(text) != 8:
        return fallback
    try:
        return datetime.strptime(text, "%Y%m%d")
    except ValueError:
        return fallback


def _iso_date(value: Any) -> str:
    """접수일자를 ``YYYY-MM-DD`` 로 통일 (elestock 은 ISO, list 는 YYYYMMDD)."""
    parsed = _parse_rcept_dt(value, datetime.min)
    if parsed == datetime.min:
        return _text(value)
    return parsed.date().isoformat()


def classify_treasury_action(report_nm: str) -> str:
    """자기주식 공시 제목 → 취득/신탁/소각/처분 구분 (추정 없이 제목만 본다)."""
    title = str(report_nm or "").replace(" ", "")
    if "소각" in title:
        return "CANCELLATION"
    if "처분" in title or "매도" in title:
        return "DISPOSAL"
    if "신탁계약해지" in title or "신탁해지" in title:
        return "TRUST_TERMINATION"
    if "신탁계약체결" in title:
        return "TRUST_ACQUISITION"
    if "취득" in title:
        return "ACQUISITION"
    return "UNKNOWN"


def _is_treasury_row(report_nm: str) -> bool:
    return "자기주식" in str(report_nm or "") or "자사주" in str(report_nm or "")


class DartInsiderCollector:
    """임원 소유보고 + 자기주식 공시 수집·누적 (source ``DART_INSIDER``)."""

    source_name: str = "DART_INSIDER"

    def __init__(
        self,
        api_key: Optional[str] = None,
        fixture_path: Optional[Path | str] = None,
        timeout: int = 10,
        session: Optional[Any] = None,
        derived_dir: Optional[Path | str] = None,
        insider_discovery_days: int = INSIDER_DISCOVERY_DAYS,
        insider_history_days: int = INSIDER_HISTORY_DAYS,
        insider_event_days: int = INSIDER_EVENT_DAYS,
        treasury_lookback_days: int = TREASURY_LOOKBACK_DAYS,
        max_corps: int = MAX_CORPS_PER_RUN,
        max_pages: int = MAX_PAGES,
        request_pause: float = REQUEST_PAUSE_SEC,
        sleep: Callable[[float], None] = time.sleep,
        detail_fetcher: Optional[Callable[[str], dict]] = None,
        max_doc_details: int = MAX_DOC_DETAILS_PER_RUN,
        enrich_docs: Optional[bool] = None,
    ):
        self.api_key = api_key if api_key is not None else os.getenv("DART_API_KEY", "")
        self.fixture_path = Path(fixture_path) if fixture_path else None
        self.timeout = timeout
        self.derived_dir = Path(derived_dir) if derived_dir is not None else DEFAULT_DERIVED_DIR
        self.insider_discovery_days = max(1, int(insider_discovery_days))
        self.insider_history_days = max(1, int(insider_history_days))
        self.insider_event_days = max(0, int(insider_event_days))
        self.treasury_lookback_days = max(1, int(treasury_lookback_days))
        self.max_corps = max(0, int(max_corps))
        self.max_pages = max(1, int(max_pages))
        self.request_pause = max(0.0, float(request_pause))
        self.sleep = sleep
        # 원문 상세(취득·처분 구분) 파서. 테스트에서는 가짜 함수를 주입한다.
        # None 이면 enrich_docs 기본값이 False (파이프라인 기본 동작 보존).
        self.detail_fetcher = detail_fetcher
        self.enrich_docs = bool(enrich_docs) if enrich_docs is not None else (detail_fetcher is not None)
        self.max_doc_details = max(0, int(max_doc_details))
        # 원문 파싱이 '장내매수'가 아니라고 확인해 준 보고는 이벤트로 올리지 않는다
        # (스톡옵션 행사·증여·담보 제공이 섞이던 문제). 파싱을 못 한 보고는
        # 예전처럼 증가 보고만으로 올린다 — '모른다'를 '아니다'로 바꾸지 않는다.
        # 페이지 상한에 걸려 잘린 조회 수 (백필 커버리지 보고용).
        self.truncated_queries = 0
        self.session = session or requests.Session()
        if session is None:
            self.session.headers.update({
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) EventRadar/1.0"
            })

    # ------------------------------------------------------------------
    # HTTP (fixture mode never touches the network)
    # ------------------------------------------------------------------
    def _pause(self) -> None:
        if self.request_pause:
            self.sleep(self.request_pause)

    def _fixture(self) -> Optional[dict]:
        if not (self.fixture_path and self.fixture_path.exists()):
            return None
        try:
            data = json.loads(self.fixture_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _list_rows(
        self, feed: tuple[str, str], start: datetime, end: datetime
    ) -> list[dict]:
        """``list.json`` 한 피드의 전 페이지 — 실패는 빈 목록(부분 수집 유지)."""
        pblntf_ty, detail_ty = feed
        fixture = self._fixture()
        if fixture is not None:
            rows = (fixture.get("list") or {}).get(detail_ty, [])
            return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
        if not self.api_key:
            return []

        items: list[dict] = []
        total_page = 1
        page_no = 1
        while page_no <= min(total_page, self.max_pages):
            params = {
                "crtfc_key": self.api_key,
                "bgn_de": start.strftime("%Y%m%d"),
                "end_de": end.strftime("%Y%m%d"),
                "pblntf_ty": pblntf_ty,
                "pblntf_detail_ty": detail_ty,
                "page_no": page_no,
                "page_count": PAGE_COUNT,
                "sort": "date",
                "sort_mth": "desc",
            }
            try:
                resp = self.session.get(DART_LIST_URL, params=params, timeout=self.timeout)
                if getattr(resp, "status_code", 0) != 200:
                    break
                payload = resp.json()
            except Exception:
                # 피드 하나가 죽어도 다른 피드·기존 데이터는 그대로 둔다.
                break
            status = str((payload or {}).get("status", "000"))
            if status == "013":
                break  # 조회 결과 없음 = 정상적인 빈 응답
            if status != "000":
                break
            rows = payload.get("list") or []
            items.extend(row for row in rows if isinstance(row, dict))
            try:
                total_page = int(payload.get("total_page") or 1)
            except (TypeError, ValueError):
                total_page = 1
            if total_page > self.max_pages:
                self.truncated_queries += 1
            page_no += 1
            self._pause()
        return items

    def _elestock_rows(self, corp_code: str) -> list[dict]:
        fixture = self._fixture()
        if fixture is not None:
            payload = (fixture.get("elestock") or {}).get(corp_code)
            rows = payload.get("list") if isinstance(payload, dict) else payload
            return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
        if not self.api_key or not corp_code:
            return []
        self._pause()
        try:
            resp = self.session.get(
                DART_ELESTOCK_URL,
                params={"crtfc_key": self.api_key, "corp_code": corp_code},
                timeout=self.timeout,
            )
            if getattr(resp, "status_code", 0) != 200:
                return []
            payload = resp.json() or {}
        except Exception:
            return []
        if str(payload.get("status", "")) != "000":
            return []
        rows = payload.get("list") or []
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    # ------------------------------------------------------------------
    # Records
    # ------------------------------------------------------------------
    @staticmethod
    def _insider_record(list_row: dict, detail: dict) -> dict:
        delta = _number(detail.get("sp_stock_lmp_irds_cnt"))
        if delta is None:
            direction = "UNKNOWN"
        elif delta > 0:
            direction = "INCREASE"
        elif delta < 0:
            direction = "DECREASE"
        else:
            direction = "UNCHANGED"
        rcept_no = _text(list_row.get("rcept_no")) or _text(detail.get("rcept_no"))
        return {
            "rcept_no": rcept_no,
            # elestock 상세의 접수일자가 그 보고서의 사실값이다(발견 행의 날짜는
            # 그 회사의 최근 공시일 수 있다). 형식은 YYYY-MM-DD 로 통일.
            "rcept_dt": _iso_date(_text(detail.get("rcept_dt")) or _text(list_row.get("rcept_dt"))),
            "corp_code": _text(list_row.get("corp_code")) or _text(detail.get("corp_code")),
            "corp_name": _text(list_row.get("corp_name")) or _text(detail.get("corp_name")),
            "stock_code": _text(list_row.get("stock_code")),
            "reporter": _text(detail.get("repror")) or _text(list_row.get("flr_nm")),
            "position": _text(detail.get("isu_exctv_ofcps")),
            "registered": _text(detail.get("isu_exctv_rgist_at")),
            "main_shareholder": _text(detail.get("isu_main_shrholdr")),
            "shares_after": _text(detail.get("sp_stock_lmp_cnt")),
            "shares_delta": "" if delta is None else int(delta),
            "rate_after": _text(detail.get("sp_stock_lmp_rate")),
            "rate_delta": _text(detail.get("sp_stock_lmp_irds_rate")),
            "direction": direction,
            # 취득·처분 구분은 원문 세부변동내역에서만 알 수 있다 —
            # _enrich_details() 가 채우고, 파싱 전에는 빈 값(추정하지 않는다).
            "acq_type": "",
            "acq_reason": "",
            "detail_status": "",
            "report_nm": _text(list_row.get("report_nm")),
            "source_url": DART_DISCLOSURE_URL.format(rcept_no=rcept_no) if rcept_no else "",
        }

    @staticmethod
    def _treasury_record(list_row: dict) -> dict:
        report_nm = _text(list_row.get("report_nm"))
        rcept_no = _text(list_row.get("rcept_no"))
        return {
            "rcept_no": rcept_no,
            "rcept_dt": _iso_date(_text(list_row.get("rcept_dt"))),
            "corp_code": _text(list_row.get("corp_code")),
            "corp_name": _text(list_row.get("corp_name")),
            "stock_code": _text(list_row.get("stock_code")),
            "action": classify_treasury_action(report_nm),
            "report_nm": report_nm,
            "filer": _text(list_row.get("flr_nm")),
            "source_url": DART_DISCLOSURE_URL.format(rcept_no=rcept_no) if rcept_no else "",
        }

    # ------------------------------------------------------------------
    # Accumulation
    # ------------------------------------------------------------------
    def _upsert_csv(self, name: str, rows: list[dict], fields: list[str]) -> int:
        """rcept_no 기준 upsert → rcept_dt 내림차순. 반환: 파일 전체 행 수."""
        if not rows:
            target = self.derived_dir / name
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("w", encoding="utf-8", newline="") as handle:
                    csv.DictWriter(handle, fieldnames=fields).writeheader()
            return 0

        target = self.derived_dir / name
        existing: dict[str, dict] = {}
        if target.exists():
            try:
                with target.open("r", encoding="utf-8", newline="") as handle:
                    for row in csv.DictReader(handle):
                        key = _text(row.get("rcept_no"))
                        if key:
                            existing[key] = {field: row.get(field, "") for field in fields}
            except (OSError, csv.Error):
                existing = {}
        for row in rows:
            key = _text(row.get("rcept_no"))
            if not key:
                continue
            merged = dict(existing.get(key) or {})
            merged.update({field: row.get(field, "") for field in fields})
            if "rcept_dt" in fields:
                merged["rcept_dt"] = _iso_date(merged.get("rcept_dt"))
            existing[key] = merged

        # 파일 전체의 접수일자 형식을 통일 (이전 실행이 YYYYMMDD 로 남겼어도).
        if "rcept_dt" in fields:
            for row in existing.values():
                row["rcept_dt"] = _iso_date(row.get("rcept_dt"))

        ordered = sorted(
            existing.values(),
            key=lambda row: (str(row.get("rcept_dt") or ""), str(row.get("rcept_no") or "")),
            reverse=True,
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows(ordered)
        return len(ordered)

    # ------------------------------------------------------------------
    # Collection
    # ------------------------------------------------------------------
    def _insider_rows(
        self, start: datetime, end: datetime
    ) -> tuple[list[dict], dict]:
        """발견 → 회사별 elestock 상세 → 누적 레코드."""
        notes: dict[str, Any] = {}
        discovered = self._list_rows(INSIDER_FEED, start, end)
        notes["insider_discovered"] = len(discovered)

        by_corp: dict[str, list[dict]] = {}
        for row in discovered:
            corp_code = _text(row.get("corp_code"))
            if corp_code:
                by_corp.setdefault(corp_code, []).append(row)
        notes["insider_corps_discovered"] = len(by_corp)

        # 이미 누적된 회사는 뒤로 — 한 실행이 새 회사를 우선 채우게 한다.
        seen_corps = self._known_corp_codes(INSIDER_CSV_NAME)
        ordered_corps = sorted(
            by_corp.items(),
            key=lambda item: (
                item[0] in seen_corps,
                -int(max(_text(row.get("rcept_no")) or "0" for row in item[1]) or 0),
            ),
        )
        notes["insider_corps_seen_before"] = sum(1 for corp, _ in ordered_corps if corp in seen_corps)

        history_start = end - timedelta(days=self.insider_history_days)
        records: list[dict] = []
        used = 0
        for corp_code, corp_rows in ordered_corps[: self.max_corps]:
            meta = max(corp_rows, key=lambda row: _text(row.get("rcept_no")))
            details = {
                _text(row.get("rcept_no")): row
                for row in self._elestock_rows(corp_code)
                if _text(row.get("rcept_no"))
            }
            used += 1

            # (list 행, elestock 상세) 쌍 — 상세가 있으면 그 이력 전체(회사별
            # 최대 INSIDER_HISTORY_DAYS)를, 없으면 발견 행만 증감 미확인으로.
            pairs: list[tuple[dict, dict]] = []
            if details:
                notes["insider_with_detail"] = notes.get("insider_with_detail", 0) + 1
                for rcept_no, detail in details.items():
                    list_row = next(
                        (row for row in corp_rows if _text(row.get("rcept_no")) == rcept_no),
                        {},
                    )
                    base = {
                        **meta,
                        **{key: value for key, value in list_row.items() if value},
                        "rcept_no": rcept_no,
                    }
                    if _text(detail.get("rcept_dt")):
                        base["rcept_dt"] = _text(detail.get("rcept_dt"))
                    elif not _text(base.get("rcept_dt")):
                        base["rcept_dt"] = _text(detail.get("rcept_dt"))
                    pairs.append((base, detail))
                for row in corp_rows:
                    if _text(row.get("rcept_no")) not in details:
                        pairs.append((row, {}))
            else:
                notes["insider_without_detail"] = notes.get("insider_without_detail", 0) + 1
                pairs = [(row, {}) for row in corp_rows]

            for list_row, detail in pairs:
                record = self._insider_record(list_row, detail)
                if not record["rcept_no"]:
                    continue
                record_dt = _parse_rcept_dt(record["rcept_dt"], end)
                if record_dt < history_start:
                    continue
                records.append(record)
        notes["insider_corps_fetched"] = used
        notes["insider_corps_deferred"] = max(0, len(ordered_corps) - used)
        return records, notes

    def _known_corp_codes(self, name: str) -> set[str]:
        target = self.derived_dir / name
        if not target.exists():
            return set()
        try:
            with target.open("r", encoding="utf-8", newline="") as handle:
                return {_text(row.get("corp_code")) for row in csv.DictReader(handle)} - {""}
        except (OSError, csv.Error):
            return set()

    def _treasury_rows(self, start: datetime, end: datetime) -> tuple[list[dict], dict]:
        notes: dict[str, Any] = {}
        rows: list[dict] = []
        for feed in TREASURY_FEEDS:
            feed_rows = self._list_rows(feed, start, end)
            notes[f"treasury_{feed[1]}_rows"] = len(feed_rows)
            for row in feed_rows:
                if not _is_treasury_row(row.get("report_nm", "")):
                    continue
                record = self._treasury_record(row)
                if record["rcept_no"]:
                    rows.append(record)
        return rows, notes

    def _enrich_details(self, records: list[dict], budget: int) -> dict:
        """증가 보고의 원문을 읽어 취득·처분 구분(``acq_type``)을 채운다.

        최근 접수분부터 채운다(이벤트로 올릴 후보가 먼저). 예산을 넘으면 남은
        보고는 빈 값으로 두고, 다음 실행·백필이 이어서 채운다.
        """
        notes: dict[str, Any] = {"doc_attempted": 0, "doc_parsed": 0, "doc_no_table": 0,
                                 "doc_failed": 0, "doc_deferred": 0}
        if not self.enrich_docs or budget <= 0:
            return notes
        fetcher = self.detail_fetcher or (lambda rcept_no: fetch_insider_detail(rcept_no))
        targets = [
            row for row in records
            if row.get("direction") == "INCREASE" and _text(row.get("stock_code"))
            and not row.get("detail_status")
        ]
        targets.sort(key=lambda row: str(row.get("rcept_dt") or ""), reverse=True)
        notes["doc_deferred"] = max(0, len(targets) - budget)
        for row in targets[:budget]:
            notes["doc_attempted"] += 1
            try:
                detail = fetcher(row["rcept_no"]) or {}
            except Exception:
                detail = {}
            row["acq_type"] = _text(detail.get("acq_type"))
            row["acq_reason"] = _text(detail.get("acq_reasons"))
            status = _text(detail.get("doc_status")) or "FETCH_FAILED"
            row["detail_status"] = status
            if status == "PARSED":
                notes["doc_parsed"] += 1
            elif status == "NO_TABLE":
                notes["doc_no_table"] += 1
            else:
                notes["doc_failed"] += 1
            self._pause()
        return notes

    def _insider_event(self, record: dict, since: datetime, now: datetime) -> Optional[RawEvent]:
        """증가 보고만 이벤트로 — 감소·미확인은 누적 CSV에만 남긴다."""
        if record.get("direction") != "INCREASE":
            return None
        # 원문에서 취득·처분 구분을 확인했는데 장내매수가 아니면 이벤트가 아니다.
        if record.get("detail_status") == "PARSED" and record.get("acq_type") != "MARKET_BUY":
            return None
        ann_date = _parse_rcept_dt(record.get("rcept_dt"), now)
        if self.insider_event_days and ann_date < now - timedelta(days=self.insider_event_days):
            return None
        ticker = _text(record.get("stock_code"))
        if not ticker:
            return None

        reporter = _text(record.get("reporter"))
        delta = record.get("shares_delta")
        facts = [record.get("report_nm") or "임원ㆍ주요주주특정증권등소유상황보고서"]
        if reporter:
            role = " ".join(
                part for part in (record.get("registered"), record.get("position")) if part
            )
            facts.append(f"보고자 {reporter}" + (f"({role})" if role else ""))
        if delta not in ("", None):
            facts.append(f"소유주식수 증감 {int(delta):+,}주")
        if record.get("rate_after"):
            facts.append(f"보유비율 {record['rate_after']}%")
        if record.get("rate_delta"):
            facts.append(f"보유비율 증감 {record['rate_delta']}%p")
        if record.get("acq_type"):
            facts.append(f"취득·처분 구분 {record['acq_type']}({record.get('acq_reason') or ''})".strip())
        else:
            facts.append("장내매수 여부는 원문 거래내역 확인 필요")
        corp_name = _text(record.get("corp_name"))
        event_name = f"{corp_name} {reporter} 주식 소유 증가 보고".strip()

        return RawEvent(
            source_name="DART_INSIDER",
            source_kind="REGULATOR",
            source_event_uid=record["rcept_no"],
            source_url=record.get("source_url") or "",
            country="KR",
            primary_ticker=ticker,
            primary_company=corp_name,
            event_type="INSIDER_BUY",
            event_name=event_name,
            announced_at=ann_date,
            event_date=ann_date.date(),
            event_time_context="DATE_ONLY",
            status="CONFIRMED",
            evidence_text=" · ".join(facts),
            ingest_mode="AUTO",
            raw_payload=dict(record),
        )

    def collect(self, since: datetime) -> list[RawEvent]:
        """Collect insider/treasury filings and accumulate them under data/.

        Never raises: any failure is logged as FAILED and returns ``[]`` so
        the rest of the pipeline keeps running on its existing data.
        """
        start_time = time.time()
        now = datetime.now()
        events: list[RawEvent] = []

        try:
            insider_start = min(since, now - timedelta(days=self.insider_discovery_days))
            treasury_start = min(since, now - timedelta(days=self.treasury_lookback_days))

            insider_records, notes = self._insider_rows(insider_start, now)
            treasury_records, treasury_notes = self._treasury_rows(treasury_start, now)
            notes.update(treasury_notes)

            notes.update(self._enrich_details(insider_records, self.max_doc_details))
            notes["insider_rows"] = len(insider_records)
            notes["treasury_rows"] = len(treasury_records)
            notes["insider_buy_rows"] = sum(
                1 for row in insider_records if row.get("direction") == "INCREASE"
            )
            notes["insider_market_buy_rows"] = sum(
                1 for row in insider_records
                if row.get("direction") == "INCREASE" and row.get("acq_type") == "MARKET_BUY"
            )
            notes["insider_total_rows"] = self._upsert_csv(
                INSIDER_CSV_NAME, insider_records, INSIDER_FIELDS
            )
            notes["treasury_total_rows"] = self._upsert_csv(
                TREASURY_CSV_NAME, treasury_records, TREASURY_FIELDS
            )

            for record in insider_records:
                event = self._insider_event(record, since, now)
                if event is not None:
                    events.append(event)

            duration = time.time() - start_time
            log_collector_run(
                CollectorRunLog(
                    source_name=self.source_name,
                    status="SUCCESS",
                    items_count=len(events),
                    duration_sec=duration,
                    error_message=json.dumps(notes, ensure_ascii=False)[:900],
                )
            )
            return events

        except Exception as e:  # noqa: BLE001 — 수집 실패가 파이프라인을 멈추면 안 된다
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
