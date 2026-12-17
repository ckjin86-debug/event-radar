"""SEC EDGAR Schedule 13D/13G 5% ownership filing collector (US).

The US counterpart of DartFivePctCollector: the original "DART & SEC 5%
Super Radar" treated Korean 대량보유상황보고서 and US Schedule 13D/13G as
one signal family scored by the same 7-strategy engine
(event_radar.five_pct_rules). This collector reproduces the original's
SEC pipeline (background.js `fetchSecEdgarPipeline` /
`parseSecPrimaryDocXml`):

1. Discovery: the EDGAR full-text search index
   (efts.sec.gov/LATEST/search-index) for SCHEDULE 13D/13G and SC 13D/13G,
   including /A amendments, over the requested date range. Subject
   company and filer come from the hit's display_names (in that order),
   the ticker from the subject's "(TICKER)" suffix.
2. Verification: each filing's official primary_doc.xml is parsed with
   edgartools (``Schedule13D`` / ``Schedule13G``) for the first reporting
   person's percentOfClass, aggregateAmountOwned and name, plus the
   Item 3 source of funds. A filing whose percentOfClass cannot be read
   is skipped — the original never substituted a placeholder value, and
   neither do we (in particular there is no sample-data fallback here).

   Semantics pinned by the 2026-11-07 edgartools pilot: for multi-person
   filings the values come from ``reporting_persons[0]`` (document
   order), NOT from the schedule totals — edgartools' ``total_percent`` /
   ``total_shares`` aggregate over the control person and differ (a real
   CDT filing: first person 16.8% / 1,565,080 shares vs totals 22.1% /
   2,064,698). edgartools also reports a missing percentOfClass as 0.0
   with the field listed in the person's ``unreported_fields``; that is
   treated as unreadable, exactly like the original's missing tag.
3. Scoring: the extracted item is scored by the same
   five_pct_rules.evaluate_signal_score used for KR filings, and the
   analysis rides on the event in raw_payload["five_pct_analysis"] with
   the same structure as the KR collector's payload.

Fields the XML does not yield are left empty and recorded in
analysis["missing_fields"] instead of being estimated.
"""

from __future__ import annotations

import json
import math
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

import requests

try:
    import edgar as _edgar
    from edgar.beneficial_ownership.schedule13 import Schedule13D, Schedule13G
except ImportError:  # pragma: no cover - edgartools is a hard dependency
    _edgar = None
    Schedule13D = Schedule13G = None  # type: ignore[assignment]

from event_radar.collectors.base import CollectorRunLog, log_collector_run
from event_radar.collectors.dart_five_pct import DartFivePctCollector
from event_radar.collectors.sec import SEC_COMPANY_TICKERS_URL, SEC_DEFAULT_USER_AGENT
from event_radar.five_pct_rules import compute_ownership_freshness, evaluate_signal_score
from event_radar.models import RawEvent


SEC_EFTS_SEARCH_URL = "https://efts.sec.gov/LATEST/search-index"
SEC_PRIMARY_DOC_URL = (
    "https://www.sec.gov/Archives/edgar/data/{cik}/{adsh}/primary_doc.xml"
)
SEC_FILING_INDEX_URL = (
    "https://www.sec.gov/Archives/edgar/data/{cik}/{adsh}/{accession}-index.html"
)
SEC_13DG_FORMS = (
    "SCHEDULE 13D,SCHEDULE 13D/A,SC 13D,SC 13D/A,"
    "SCHEDULE 13G,SCHEDULE 13G/A,SC 13G,SC 13G/A"
)
# The original extension scanned at most 20 filings per run.
MAX_FILINGS = 20

_TICKER_RE = re.compile(r"\(([A-Z]{1,5})\)")
_CIK_SUFFIX_RE = re.compile(r"\s*\(CIK[^)]+\)", re.IGNORECASE)
_MONEY_RE = re.compile(r"\$\s*([0-9][0-9,]*(?:\.[0-9]+)?)")
# Item 3 서술의 총취득금액 표현 (설계 §3-3 ②: 패턴 확대)
_CONSIDERATION_RE = re.compile(
    r"(?:aggregate\s+(?:purchase\s+)?(?:price|consideration)|total\s+consideration|"
    r"aggregate\s+amount\s+of\s+funds|purchase\s+price\s+of)\s*"
    r"(?:of|was|is|:)?\s*\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)",
    re.IGNORECASE,
)
# Item 5(c) 서술/표: "12,000 shares at $12.50"
_SHARES_AT_PRICE_RE = re.compile(
    r"([0-9][0-9,]*)\s+shares?\s*(?:at|@)\s*\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)",
    re.IGNORECASE,
)
_AMENDMENT_NO_RE = re.compile(r"<amendmentNo>\s*([0-9]+)", re.IGNORECASE)
_PREVIOUSLY_FILED_RE = re.compile(
    r"<previouslyFiledFlag>\s*([^<]+)", re.IGNORECASE
)
_DATE_OF_EVENT_RE = re.compile(r"<dateOfEvent>\s*([^<]+)", re.IGNORECASE)
_ISSUER_CIK_RE = re.compile(r"<issuerCik>\s*([0-9]+)", re.IGNORECASE)
_SUBMISSION_TYPE_RE = re.compile(r"<submissionType>\s*([^<]+)", re.IGNORECASE)


class SecFivePctCollector:
    """Collector for US 5% ownership filings (Schedule 13D/13G) from SEC EDGAR."""

    source_name: str = "SEC_13DG"

    def __init__(
        self,
        fixture_path: Optional[Path | str] = None,
        user_agent: str = SEC_DEFAULT_USER_AGENT,
        timeout: int = 10,
        request_interval: float = 0.12,
    ):
        self.fixture_path = Path(fixture_path) if fixture_path else None
        self.timeout = timeout
        self.request_interval = max(0.0, request_interval)
        self._last_request_at = 0.0
        self._ticker_map_cache: Optional[dict[str, tuple[str, str]]] = None

        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": user_agent,
                "Accept-Encoding": "gzip, deflate",
            }
        )

    # ------------------------------------------------------------------
    # HTTP (SEC fair-access rate limiting, same pattern as SecCollector)
    # ------------------------------------------------------------------
    def _get(self, url: str, params: Optional[dict] = None, headers: Optional[dict] = None):
        if self.request_interval > 0 and self._last_request_at:
            elapsed = time.monotonic() - self._last_request_at
            remaining = self.request_interval - elapsed
            if remaining > 0:
                time.sleep(remaining)
        response = self.session.get(
            url, params=params, headers=headers, timeout=self.timeout
        )
        self._last_request_at = time.monotonic()
        return response

    # ------------------------------------------------------------------
    # Fixture loading: {"efts": {...search-index payload...},
    #                   "primary_docs": {adsh: xml_text},
    #                   "company_tickers": {...company_tickers.json payload...}}
    # ------------------------------------------------------------------
    def _load_fixture(self) -> Optional[dict]:
        if self.fixture_path and self.fixture_path.exists():
            with open(self.fixture_path, mode="r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        return None

    # ------------------------------------------------------------------
    # CIK -> (ticker, company) mapping (SEC company_tickers.json)
    # ------------------------------------------------------------------
    @staticmethod
    def _ticker_map_from_payload(payload: object) -> dict[str, tuple[str, str]]:
        mapping: dict[str, tuple[str, str]] = {}
        if isinstance(payload, dict):
            records = payload.values()
        elif isinstance(payload, list):
            records = payload
        else:
            return mapping
        for record in records:
            if not isinstance(record, dict):
                continue
            cik = str(record.get("cik_str", "")).strip()
            ticker = str(record.get("ticker", "")).strip().upper()
            title = str(record.get("title", "")).strip()
            if not cik or not ticker:
                continue
            mapping.setdefault(cik.zfill(10), (ticker, title))
        return mapping

    def _load_company_tickers(
        self, fixture: Optional[dict]
    ) -> dict[str, tuple[str, str]]:
        """Load the CIK -> (ticker, company) map once per run; failure degrades to {}."""
        if self._ticker_map_cache is not None:
            return self._ticker_map_cache

        mapping: dict[str, tuple[str, str]] = {}
        if fixture is not None:
            mapping = self._ticker_map_from_payload(fixture.get("company_tickers"))
        else:
            try:
                response = self._get(SEC_COMPANY_TICKERS_URL)
                if response.status_code == 200:
                    mapping = self._ticker_map_from_payload(response.json())
            except Exception:
                # The display names usually carry the ticker already; the
                # map is only a fallback, exactly as in SecCollector.
                mapping = {}

        self._ticker_map_cache = mapping
        return mapping

    # ------------------------------------------------------------------
    # Stage 1: EDGAR full-text search discovery (original parameters)
    # ------------------------------------------------------------------
    def _discover_hits(
        self, since: datetime, fixture: Optional[dict]
    ) -> list[dict]:
        if fixture is not None:
            payload = fixture.get("efts")
            hits = ((payload or {}).get("hits") or {}).get("hits") or []
            return [hit for hit in hits if isinstance(hit, dict)]

        params = {
            "forms": SEC_13DG_FORMS,
            "dateRange": "custom",
            "startdt": since.date().isoformat(),
            "enddt": datetime.now().date().isoformat(),
        }
        resp = self._get(
            SEC_EFTS_SEARCH_URL,
            params=params,
            headers={"Accept": "application/json"},
        )
        if resp.status_code != 200:
            raise ConnectionError(f"SEC EDGAR search HTTP {resp.status_code}")
        payload = resp.json()
        hits = ((payload or {}).get("hits") or {}).get("hits") or []
        return [hit for hit in hits if isinstance(hit, dict)]

    # ------------------------------------------------------------------
    # Stage 2: primary_doc.xml parsing (original parseSecPrimaryDocXml)
    # ------------------------------------------------------------------
    @staticmethod
    def _extract_tag(xml: str, tag: str) -> Optional[str]:
        match = re.search(rf"<{tag}[^>]*>([\s\S]*?)</{tag}>", xml, re.IGNORECASE)
        if not match:
            return None
        return re.sub(r"<[^>]+>", "", match.group(1)).strip()

    def _load_primary_doc_xml(
        self, cik: str, adsh: str, fixture: Optional[dict]
    ) -> Optional[str]:
        if fixture is not None:
            docs = fixture.get("primary_docs")
            if isinstance(docs, dict):
                text = docs.get(adsh)
                return text if isinstance(text, str) else None
            return None

        try:
            cik_num = str(int(str(cik).replace(",", "").strip() or "0"))
        except (TypeError, ValueError):
            return None
        if cik_num == "0":
            return None
        try:
            resp = self._get(
                SEC_PRIMARY_DOC_URL.format(cik=cik_num, adsh=adsh.replace("-", ""))
            )
        except Exception:
            return None
        if resp.status_code != 200:
            return None
        return resp.text

    def _parse_primary_doc(
        self, xml: Optional[str], form: str = ""
    ) -> Optional[dict]:
        """Extract the ownership facts from a 13D/13G primary_doc.xml.

        The document is parsed with edgartools and the facts come from
        ``reporting_persons[0]`` (see the module docstring for why not
        the schedule totals). Returns None when percentOfClass is
        unreadable — the original dropped such filings rather than
        guessing a stake.
        """
        if not xml:
            return None
        if Schedule13D is None or Schedule13G is None:
            raise RuntimeError("edgartools is not installed")

        is_13g = "13G" in (form or "").upper()
        if not form:
            # Dispatch fallback for direct calls without a form hint.
            type_match = re.search(
                r"<submissionType>\s*([^<]+)", xml[:4000], re.IGNORECASE
            )
            is_13g = bool(type_match and "13G" in type_match.group(1).upper())

        schedule_cls = Schedule13G if is_13g else Schedule13D
        try:
            parsed_doc = schedule_cls.parse_xml(xml)
        except Exception:
            return None

        persons = parsed_doc.get("reporting_persons") or []
        if not persons:
            return None
        person = persons[0]
        unreported = getattr(person, "unreported_fields", frozenset()) or frozenset()

        pct_raw = getattr(person, "percent_of_class", None)
        if pct_raw is None or "percent_of_class" in unreported:
            return None
        try:
            parsed_pct = float(pct_raw)
        except (TypeError, ValueError):
            return None
        if math.isnan(parsed_pct):
            return None
        percent = round(parsed_pct, 2)

        numeric_shares = 0
        aggregate = "-"
        shares_raw = getattr(person, "aggregate_amount", None)
        if shares_raw is not None and "aggregate_amount" not in unreported:
            try:
                numeric_shares = int(round(float(str(shares_raw).replace(",", ""))))
            except (TypeError, ValueError):
                numeric_shares = 0
            if numeric_shares > 0:
                aggregate = f"{numeric_shares:,}"

        items = parsed_doc.get("items")
        funds_source = None
        purpose_text = None
        if items is not None:
            raw_funds = getattr(items, "item3_source_of_funds", None)
            if isinstance(raw_funds, str) and raw_funds.strip():
                funds_source = raw_funds.strip()
            raw_purpose = getattr(items, "item4_purpose_of_transaction", None)
            if isinstance(raw_purpose, str) and raw_purpose.strip():
                purpose_text = raw_purpose.strip()

        # Priority 2 (DERIVED): Item 3 fundsSource total amount / shares.
        est_avg_price = None
        price_source = None
        price_basis = None
        if funds_source and numeric_shares > 0:
            money = _MONEY_RE.search(funds_source)
            if money:
                try:
                    raw_dollar = float(money.group(1).replace(",", ""))
                except (TypeError, ValueError):
                    raw_dollar = 0.0
                if raw_dollar > 1000:
                    derived = raw_dollar / numeric_shares
                    if 0.5 <= derived <= 5000:
                        est_avg_price = round(derived, 2)
                        price_source = (
                            f"DERIVED: SEC 13D Item 3 총취득금액(${money.group(1)})"
                            f"/취득주식수({numeric_shares:,}주)"
                        )
                        price_basis = "ITEM3_FUNDS"

        # Item 3의 총취득금액 표현이 다르면 한 번 더, 그래도 없으면 Item 5(c)
        # 의 "N shares at $X" 서술로 단가를 얻는다 (설계 §3-3 ②).
        if est_avg_price is None and funds_source and numeric_shares > 0:
            consideration = _CONSIDERATION_RE.search(funds_source)
            if consideration:
                try:
                    raw_dollar = float(consideration.group(1).replace(",", ""))
                except (TypeError, ValueError):
                    raw_dollar = 0.0
                if raw_dollar > 1000:
                    derived = raw_dollar / numeric_shares
                    if 0.5 <= derived <= 5000:
                        est_avg_price = round(derived, 2)
                        price_source = (
                            f"DERIVED: SEC 13D Item 3 총취득금액(${consideration.group(1)})"
                            f"/취득주식수({numeric_shares:,}주)"
                        )
                        price_basis = "ITEM3_CONSIDERATION"
        if est_avg_price is None and purpose_text:
            trade = _SHARES_AT_PRICE_RE.search(purpose_text)
            if trade:
                try:
                    trade_price = float(trade.group(2).replace(",", ""))
                except (TypeError, ValueError):
                    trade_price = 0.0
                if 0.5 <= trade_price <= 5000:
                    est_avg_price = round(trade_price, 2)
                    price_source = (
                        f"DERIVED: SEC 13D Item 5(c) 거래단가(${trade.group(2)}"
                        f", {trade.group(1)}주)"
                    )
                    price_basis = "ITEM5C_TRADE"

        if purpose_text:
            snippet_source = purpose_text
        else:
            # Snippet-only fallback: in some amendments edgartools leaves
            # Item 4 empty while the narrative sits in the raw
            # transactionPurpose/transactionDesc tags. This text feeds
            # only the display snippet — never a scored fact.
            snippet_source = (
                self._extract_tag(xml, "transactionPurpose")
                or self._extract_tag(xml, "transactionDesc")
                or funds_source
                or ""
            )
        snippet = re.sub(r"\s+", " ", snippet_source)[:140]

        return {
            "percent_of_class": percent,
            "aggregate_amount_owned": aggregate,
            "numeric_shares": numeric_shares,
            "reporting_person_name": getattr(person, "name", None) or None,
            "funds_source": funds_source,
            "est_avg_price": est_avg_price,
            "price_source": price_source,
            "price_basis": price_basis,
            "summary_snippet": snippet,
            # 문서 자체가 말하는 정정 여부 — EFTS의 form 문자열보다 신뢰한다.
            "amendment_no": self._document_amendment_no(xml),
            "previously_filed": self._document_flag(xml, _PREVIOUSLY_FILED_RE),
            "date_of_event": self._document_date_of_event(xml),
            "issuer_cik": self._document_issuer_cik(xml),
            "submission_type": self._document_flag(xml, _SUBMISSION_TYPE_RE),
        }

    # ------------------------------------------------------------------
    # Document-level facts (not part of the person record)
    # ------------------------------------------------------------------
    @staticmethod
    def _document_amendment_no(xml: str) -> int:
        match = _AMENDMENT_NO_RE.search(xml or "")
        if not match:
            return 0
        try:
            return max(0, int(match.group(1)))
        except ValueError:
            return 0

    @staticmethod
    def _document_flag(xml: str, pattern) -> Optional[str]:
        match = pattern.search(xml or "")
        return match.group(1).strip() if match else None

    @staticmethod
    def _document_date_of_event(xml: str) -> Optional[str]:
        raw = SecFivePctCollector._document_flag(xml, _DATE_OF_EVENT_RE)
        if not raw:
            return None
        raw = raw.strip()
        for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y"):
            try:
                return datetime.strptime(raw, fmt).date().isoformat()
            except ValueError:
                continue
        return None

    @staticmethod
    def _document_issuer_cik(xml: str) -> Optional[str]:
        match = _ISSUER_CIK_RE.search(xml or "")
        return str(int(match.group(1))) if match else None

    # ------------------------------------------------------------------
    # Name helpers (original display_names handling)
    # ------------------------------------------------------------------
    @staticmethod
    def _clean_display_name(raw: str) -> str:
        return _CIK_SUFFIX_RE.sub("", str(raw or "")).strip()

    # ------------------------------------------------------------------
    def _candidate_from_hit(
        self,
        hit: dict,
        fixture: Optional[dict],
        ticker_map: dict[str, tuple[str, str]],
        since: datetime,
    ) -> Optional[dict]:
        """Parse one EFTS hit into the facts a filing row needs.

        The EFTS ``form`` string is not trusted on its own: the document
        carries ``amendmentNo``/``submissionType``, and a filing whose
        document says it is an original report must be scored as one even
        when search labelled it ``/A`` (design §2-3: all 97 US hits came
        back as ``/A``, so ``is_new_entry`` could never be true).
        """
        src = hit.get("_source") or {}
        form_label = str(
            src.get("form") or src.get("root_form") or "SCHEDULE 13D"
        ).strip()
        display_names = src.get("display_names") or []
        if not isinstance(display_names, list) or not display_names:
            return None
        subject_raw = str(display_names[0] or "")
        filer_raw = str(
            display_names[1] if len(display_names) > 1 else display_names[0] or ""
        )
        if not subject_raw:
            return None

        adsh = str(src.get("adsh") or "").strip()
        if not adsh:
            adsh = str(hit.get("_id") or "").split(":")[0].strip()
        ciks = src.get("ciks") or []
        cik = str(ciks[0]).strip() if isinstance(ciks, list) and ciks else ""
        if not adsh or not cik:
            return None

        file_date = str(src.get("file_date") or since.date().isoformat())[:10]
        detail = self._parse_primary_doc(
            self._load_primary_doc_xml(cik, adsh, fixture), form=form_label
        )
        if detail is None:
            # percentOfClass unreadable: the original skipped the filing.
            return None

        document_type = str(detail.get("submission_type") or form_label)
        amendment_no = int(detail.get("amendment_no") or 0)
        is_amend = amendment_no > 0 or (
            amendment_no == 0 and "/A" in document_type.upper()
        )
        is_13d = "13D" in (document_type or form_label).upper()

        ticker_match = _TICKER_RE.search(subject_raw)
        ticker = ticker_match.group(1) if ticker_match else ""
        mapped_ticker, mapped_title = ticker_map.get(cik.zfill(10), ("", ""))
        missing_fields: list[str] = []
        if not ticker:
            ticker = mapped_ticker
        if not ticker:
            missing_fields.append("ticker")

        corp_name = self._clean_display_name(subject_raw)
        if ticker and f"({ticker})" in corp_name:
            corp_name = re.sub(r"\s+", " ", corp_name.replace(f"({ticker})", "")).strip()
        if mapped_title:
            corp_name = mapped_title
        filer_name = self._clean_display_name(filer_raw)

        reporter = detail["reporting_person_name"] or filer_name
        if not detail["reporting_person_name"]:
            missing_fields.append("reportingPersonName")
        if detail["numeric_shares"] <= 0:
            missing_fields.append("aggregateAmountOwned")
        if detail["est_avg_price"] is None:
            missing_fields.append("fundsSource")

        return {
            "hit": hit,
            "adsh": adsh,
            "cik": str(detail.get("issuer_cik") or cik),
            "filing_cik": cik,
            "form_label": form_label,
            "document_type": document_type,
            "is_13d": is_13d,
            "is_amend": is_amend,
            "amendment_no": amendment_no,
            "file_date": file_date,
            "date_of_event": detail.get("date_of_event"),
            "hold_rt": detail["percent_of_class"],
            "hold_cnt": detail["aggregate_amount_owned"],
            "numeric_shares": int(detail.get("numeric_shares") or 0),
            "reporter": reporter,
            "corp_name": corp_name,
            "ticker": ticker,
            "est_avg_price": detail["est_avg_price"],
            "price_source": detail["price_source"],
            "price_basis": detail.get("price_basis"),
            "summary_snippet": detail.get("summary_snippet") or "",
            "missing_fields": missing_fields,
        }

    @staticmethod
    def _reporter_key(name: str) -> str:
        return re.sub(r"[^0-9A-Za-z가-힣]", "", str(name or "")).lower()

    def _apply_reporter_history(self, candidates: list[dict]) -> None:
        """Same (issuer, reporter) filings in the discovery window form a series.

        An amendment's real change is the difference from that reporter's
        previous filing for the same issuer — the EFTS hit alone carries
        no history, which is why every US row used to report ``-``.
        """
        groups: dict[tuple[str, str], list[dict]] = {}
        for cand in candidates:
            key = (cand["cik"], self._reporter_key(cand["reporter"]))
            groups.setdefault(key, []).append(cand)

        for rows in groups.values():
            rows.sort(key=lambda item: (item["file_date"], item["adsh"]))
            first_entry = None
            streak = 0
            previous: Optional[dict] = None
            for cand in rows:
                hold = float(cand["hold_rt"] or 0.0)
                if hold >= 5.0 and first_entry is None:
                    first_entry = cand["file_date"]
                if previous is None:
                    if cand["is_amend"]:
                        # 수집창(7일) 안에 직전 보고가 없다 — 0주 변동이 아니라
                        # '직전 보고 미확인(증감 미상)'이다. 파이프라인의
                        # five_pct_series 가 캐노니컬 시계열에서 직전 보고를 찾아
                        # 실제 증감을 채운다.
                        delta_rt = None
                        delta_cnt = None
                        delta_known = False
                    else:
                        delta_rt = hold
                        delta_cnt = None
                        delta_known = True
                else:
                    delta_rt = round(hold - float(previous["hold_rt"] or 0.0), 2)
                    if cand["numeric_shares"] > 0 and previous["numeric_shares"] > 0:
                        delta_cnt = cand["numeric_shares"] - previous["numeric_shares"]
                    else:
                        delta_cnt = None
                    delta_known = True
                grew = bool(
                    (delta_cnt is not None and delta_cnt > 0)
                    or (delta_cnt is None and (delta_rt or 0) > 0)
                )
                streak = streak + 1 if grew else (1 if hold >= 5.0 and (delta_rt or 0) > 0 else 0)
                cand["prev"] = previous
                cand["prev_rcept_dt"] = previous["file_date"] if previous else None
                cand["first_entry_dt"] = first_entry or cand["file_date"]
                cand["stk_rt_var"] = delta_rt
                cand["stk_cnt_var"] = delta_cnt
                cand["delta_known"] = delta_known
                cand["accum_count"] = max(1, streak) if (grew or not cand["is_amend"]) else 0
                cand["purpose"] = "경영권 영향" if cand["is_13d"] else "단순투자"
                cand["history"] = [
                    {
                        "rcept_no": row["adsh"],
                        "rcept_dt": row["file_date"],
                        "hold_stock_rt": row["hold_rt"],
                        "hold_stock_cnt": row["hold_cnt"],
                    }
                    for row in rows
                ]
                previous = cand

    def _event_from_candidate(
        self, cand: dict, since: datetime
    ) -> RawEvent:
        """Build one RawEvent from a parsed filing + its reporter history."""
        adsh = cand["adsh"]
        file_date = cand["file_date"]
        hold_rt = cand["hold_rt"]
        hold_cnt = cand["hold_cnt"]
        reporter = cand["reporter"]
        is_13d = cand["is_13d"]
        is_amend = cand["is_amend"]
        prev = cand.get("prev")
        stk_rt_var = cand.get("stk_rt_var", None if is_amend else hold_rt)
        delta_cnt = cand.get("stk_cnt_var")
        if isinstance(prev, dict) and prev.get("purpose"):
            prev_purpose = prev["purpose"]
        else:
            # 정정 13D의 직전 목적은 경영참여, 신규 보고는 단순투자에서 상향.
            prev_purpose = "경영권 영향" if (is_13d and is_amend) else "단순투자"
        curr_purpose = "경영권 영향" if is_13d else "단순투자"
        prev_hold = float(prev["hold_rt"]) if prev else None
        is_new_entry = (not is_amend and hold_rt >= 5.0) or (
            prev_hold is not None and prev_hold < 5.0 <= hold_rt
        )
        if is_new_entry and prev is None:
            stk_rt_var = hold_rt

        if delta_cnt is None:
            stk_cnt_var = "-"
        else:
            stk_cnt_var = f"{delta_cnt:,}" if delta_cnt < 0 else f"+{delta_cnt:,}"

        report_nm = (
            f"{cand['form_label']} ({'Active Ownership' if is_13d else 'Passive Ownership'})"
        )
        report_resn = (
            f"SCHEDULE {'13D' if is_13d else '13G'} ({adsh}): "
            f"{cand['summary_snippet'] or 'Official SEC Ownership Filing'}"
        )
        # 교차 확인: 같은 (발행사, 보고자)의 직전 보고가 있으면 그 변화가
        # 진짜 증감이다. 수집창에 없으면 0주로 단정하지 않고 증감 미상
        # (delta_status=UNKNOWN)으로 둔 뒤, 파이프라인이 캐노니컬 시계열에서
        # 직전 보고를 찾아 채운다.
        item = {
            "market": "US",
            "rcept_no": adsh,
            "rcept_dt": file_date,
            "date_of_event": cand.get("date_of_event"),
            "prev_rcept_dt": cand.get("prev_rcept_dt"),
            "first_entry_dt": cand.get("first_entry_dt") or file_date,
            "corp_code": cand["cik"],
            "corp_name": cand["corp_name"],
            "stock_code": cand["ticker"],
            "rpror_nm": reporter,
            "hold_stock_cnt": hold_cnt,
            "stk_cnt_var": stk_cnt_var,
            "hold_stock_rt": hold_rt,
            "stk_rt_var": stk_rt_var,
            "prev_rcept_no": prev["adsh"] if isinstance(prev, dict) else None,
            "delta_status": "KNOWN" if cand.get("delta_known", True) else "UNKNOWN",
            "curr_purpose": curr_purpose,
            "prev_purpose": prev_purpose,
            "report_resn": report_resn,
            "report_nm": report_nm,
            "is_new_entry": is_new_entry,
            "accum_count": cand.get("accum_count") or (1 if is_new_entry else 0),
            "est_avg_price": cand["est_avg_price"],
            "price_source": cand["price_source"],
            "avg_price_method": "ITEM3_DERIVED" if cand["est_avg_price"] else None,
            "current_price": None,
            "ownership_freshness": compute_ownership_freshness(file_date),
        }
        evaluation = evaluate_signal_score(item)

        history_entries = [
            {
                "rcept_dt": row.get("rcept_dt"),
                "rcept_no": row.get("rcept_no"),
                "hold_stock_rt": row.get("hold_stock_rt"),
                "stk_rt_var": stk_rt_var if row.get("rcept_no") == adsh else None,
                "hold_stock_cnt": row.get("hold_stock_cnt"),
                "stk_cnt_var": stk_cnt_var if row.get("rcept_no") == adsh else "-",
                "curr_purpose": curr_purpose,
                "report_resn": "",
            }
            for row in (cand.get("history") or [{"rcept_no": adsh}])
        ]
        processed = {**item, "eval": evaluation, "history": history_entries}
        analysis = DartFivePctCollector._analysis_payload(processed)
        if cand["missing_fields"]:
            analysis["missing_fields"] = cand["missing_fields"]
        analysis["history_basis"] = (
            "REPORTER_WINDOW" if prev else ("NO_PRIOR" if cand["is_amend"] else "FIRST_FILING")
        )
        analysis["delta_status"] = "KNOWN" if cand.get("delta_known", True) else "UNKNOWN"
        analysis["sec_form"] = {
            "efst_form": cand["form_label"],
            "document_type": cand["document_type"],
            "amendment_no": cand["amendment_no"],
            "date_of_event": cand.get("date_of_event"),
            "price_basis": cand.get("price_basis"),
        }

        try:
            ann_date = datetime.strptime(file_date, "%Y-%m-%d")
        except ValueError:
            ann_date = since

        facts = [report_nm]
        if reporter:
            facts.append(f"대표보고자 {reporter}")
        if hold_rt:
            facts.append(f"보유비율 {hold_rt}%")
        if isinstance(stk_rt_var, (int, float)) and stk_rt_var:
            facts.append(f"보유비율 증감 {stk_rt_var}%p")
        elif stk_rt_var is None and is_amend:
            facts.append("직전 보고 미확인(증감 미상)")
        if hold_cnt and hold_cnt != "-":
            facts.append(f"보유주식수 {hold_cnt}주")
        evidence_text = " · ".join(facts)

        event_name = f"{cand['corp_name']} {report_nm}".strip()
        if reporter:
            event_name = f"{event_name} (대표보고자: {reporter})"

        try:
            cik_int = str(int(cand["filing_cik"]))
            source_url = SEC_FILING_INDEX_URL.format(
                cik=cik_int, adsh=adsh.replace("-", ""), accession=adsh
            )
        except (TypeError, ValueError):
            source_url = ""

        if cand["ticker"]:
            primary_ticker = cand["ticker"]
        elif cand["filing_cik"].isdigit():
            primary_ticker = f"CIK{int(cand['filing_cik'])}"
        else:
            primary_ticker = cand["filing_cik"]

        raw_payload = {
            "sec_filing": {
                key: value for key, value in processed.items() if key not in {"eval", "history"}
            },
            "history": history_entries,
            "five_pct_analysis": analysis,
        }

        return RawEvent(
            source_name="SEC_13DG",
            source_kind="REGULATOR",
            source_event_uid=adsh,
            source_url=source_url,
            country="US",
            primary_ticker=primary_ticker,
            primary_company=cand["corp_name"],
            event_type="5PCT_OWNERSHIP",
            event_name=event_name,
            announced_at=ann_date,
            event_date=ann_date.date(),
            event_time_context="DATE_ONLY",
            status="CONFIRMED",
            evidence_text=evidence_text,
            ingest_mode="AUTO",
            raw_payload=raw_payload,
        )

    def _event_from_hit(
        self,
        hit: dict,
        fixture: Optional[dict],
        ticker_map: dict[str, tuple[str, str]],
        since: datetime,
    ) -> Optional[RawEvent]:
        """Single-filing helper (no reporter history) — kept for callers."""
        cand = self._candidate_from_hit(hit, fixture, ticker_map, since)
        if cand is None:
            return None
        self._apply_reporter_history([cand])
        return self._event_from_candidate(cand, since)

    # ------------------------------------------------------------------
    def collect(self, since: datetime) -> list[RawEvent]:
        """Collect recent Schedule 13D/13G filings received since `since`."""
        start_time = time.time()
        events: list[RawEvent] = []

        try:
            fixture = self._load_fixture()
            hits = self._discover_hits(since, fixture)
            ticker_map = self._load_company_tickers(fixture)

            candidates: list[dict] = []
            for hit in hits[:MAX_FILINGS]:
                cand = self._candidate_from_hit(hit, fixture, ticker_map, since)
                if cand is not None:
                    candidates.append(cand)
            self._apply_reporter_history(candidates)
            for cand in candidates:
                events.append(self._event_from_candidate(cand, since))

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
