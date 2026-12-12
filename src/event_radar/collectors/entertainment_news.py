"""엔터테인먼트 일정 — 컴백·앨범·투어 확정 보도 (Google News RSS).

기존 `entertainment.py`(ENTER_KR)는 Weverse 공지를 긁었지만, weverse.io/notice
가 자바스크립트 앱으로 바뀌면서 매 실행 0건이 되어 2026-11-07 등록이 해제됐습니다.
대신 **공개 RSS 피드**(Google News)에서 컴백·앨범·투어 기사를 읽고, 제목에
적힌 실제 날짜만 일정으로 남깁니다.

- 원천: `https://news.google.com/rss/search` (키 불필요, 공개 피드)
- 날짜: 제목에 적힌 "2027년 1월 4일", "내년 1월 4일", "12월 15일",
  "2027년 상반기" 같은 표현만 사용. 날짜가 없는 기사는 버립니다.
- 종목: `config/artist_agencies.yaml` 의 아티스트 → 기획사 상장 종목
- 상태: 보도 기준이므로 `EXPECTED` ("확정" 보도는 CONFIRMED 로 표기)
- 같은 컴백을 여러 매체가 쓴 경우 아티스트+날짜로 하나만 남깁니다.
"""

from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Iterable, Optional

import requests
import yaml

from event_radar.collectors.base import CollectorRunLog, log_collector_run
from event_radar.models import RawEvent

GOOGLE_NEWS_RSS = "https://news.google.com/rss/search"
DEFAULT_QUERIES = ("컴백 확정", "앨범 발매", "월드투어 확정", "신곡 발표")
CATALYST_WORDS = ("컴백", "발매", "신곡", "투어", "앨범", "데뷔", "리패키지")

# 제목에서 날짜를 읽는 순서 (구체적인 표현부터)
_YEAR_MONTH_DAY = re.compile(r"(\d{4})\s*년\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일")
_YEAR_MONTH = re.compile(r"(\d{4})\s*년\s*(\d{1,2})\s*월")
_NEXT_YEAR_MONTH_DAY = re.compile(r"내년\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일")
_NEXT_YEAR_MONTH = re.compile(r"내년\s*(\d{1,2})\s*월")
_NEXT_YEAR_HALF = re.compile(r"내년\s*(상반기|하반기)")
_MONTH_DAY = re.compile(r"(?<!\d)(\d{1,2})\s*월\s*(\d{1,2})\s*일")
_MONTH_ONLY = re.compile(r"(?<!\d)(\d{1,2})\s*월(?!\s*\d{1,2}\s*일)")
_YEAR_HALF = re.compile(r"(\d{4})\s*년\s*(상반기|하반기)")


def _half_window(year: int, half: str) -> tuple[date, date, date, str]:
    if half.startswith("상"):
        start, end = date(year, 1, 1), date(year, 6, 30)
    else:
        start, end = date(year, 7, 1), date(year, 12, 31)
    return start, start, end, "HALF_YEAR"


def extract_schedule(title: str, published: date) -> Optional[tuple[date, date, date, str]]:
    """제목에서 일정을 읽는다: (event_date, window_start, window_end, precision).

    연도가 없는 표현은 보도일 기준으로 해석합니다(지난 달을 가리키면 다음 해).
    해석할 수 없으면 None — 날짜를 만들지 않습니다.
    """
    text = title or ""

    match = _YEAR_MONTH_DAY.search(text)
    if match:
        try:
            day = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
            return day, day, day, "EXACT_DATE"
        except ValueError:
            pass

    match = _NEXT_YEAR_MONTH_DAY.search(text)
    if match:
        try:
            day = date(published.year + 1, int(match.group(1)), int(match.group(2)))
            return day, day, day, "EXACT_DATE"
        except ValueError:
            pass

    match = _YEAR_HALF.search(text)
    if match:
        return _half_window(int(match.group(1)), match.group(2))

    match = _NEXT_YEAR_HALF.search(text)
    if match:
        return _half_window(published.year + 1, match.group(1))

    match = _MONTH_DAY.search(text)
    if match:
        month, day_of_month = int(match.group(1)), int(match.group(2))
        year = published.year
        if month < published.month - 1:  # 지난 달 표현은 내년 일정
            year += 1
        try:
            day = date(year, month, day_of_month)
            return day, day, day, "EXACT_DATE"
        except ValueError:
            pass

    match = _YEAR_MONTH.search(text)
    if match:
        year, month = int(match.group(1)), int(match.group(2))
        try:
            start = date(year, month, 1)
            end = date(year + (month == 12), (month % 12) + 1, 1) - timedelta(days=1)
            return start, start, end, "MONTH"
        except ValueError:
            pass

    match = _NEXT_YEAR_MONTH.search(text)
    if match:
        year, month = published.year + 1, int(match.group(1))
        try:
            start = date(year, month, 1)
            end = date(year + (month == 12), (month % 12) + 1, 1) - timedelta(days=1)
            return start, start, end, "MONTH"
        except ValueError:
            pass

    match = _MONTH_ONLY.search(text)
    if match:
        month = int(match.group(1))
        year = published.year + (1 if month < published.month - 1 else 0)
        try:
            start = date(year, month, 1)
            end = date(year + (month == 12), (month % 12) + 1, 1) - timedelta(days=1)
            return start, start, end, "MONTH"
        except ValueError:
            pass
    return None


def _matches_artist(title: str, names: Iterable[str]) -> Optional[str]:
    """한글 이름은 부분일치, 라틴 문자는 대소문자 구분 단어일치."""
    for name in sorted(names, key=len, reverse=True):
        if not name:
            continue
        if re.search(r"[A-Za-z]", name):
            if re.search(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", title):
                return name
        elif name in title:
            return name
    return None


def _strip_publisher(title: str) -> str:
    return re.sub(r"\s+-\s+[^-]{2,40}$", "", title or "").strip()


class EntertainmentNewsCollector:
    """Collect confirmed comeback/album/tour dates from public news RSS."""

    source_name = "ENTER_NEWS"

    def __init__(
        self,
        config_path: Path | str = "config/artist_agencies.yaml",
        *,
        queries: Optional[list[str]] = None,
        artists: Optional[list[dict]] = None,
        lookback_days: int = 45,
        max_total: int = 18,
        timeout: int = 20,
        session: Any = None,
        mock_xml: Optional[str] = None,
    ) -> None:
        self.config_path = Path(config_path)
        self.queries = queries
        self.artists = artists
        self.lookback_days = lookback_days
        self.max_total = max_total
        self.timeout = timeout
        self.mock_xml = mock_xml
        self.session = session or requests.Session()
        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.8",
        })

    # ── config ────────────────────────────────────────────────
    def _load_config(self) -> list[dict]:
        if self.artists is not None:
            return list(self.artists)
        if not self.config_path.exists():
            return []
        with open(self.config_path, mode="r", encoding="utf-8") as handle:
            all_cfg = yaml.safe_load(handle) or {}
        cfg = (all_cfg.get("sources") or {}).get("entertainment_news") or {}
        self.queries = self.queries or list(cfg.get("queries") or DEFAULT_QUERIES)
        self.lookback_days = int(cfg.get("lookback_days", self.lookback_days))
        self.max_total = int(cfg.get("max_total", self.max_total))
        return list(cfg.get("artists") or [])

    # ── feed ──────────────────────────────────────────────────
    def _feed(self, query: str) -> str:
        if self.mock_xml is not None:
            return self.mock_xml
        response = self.session.get(
            GOOGLE_NEWS_RSS,
            params={"q": query, "hl": "ko", "gl": "KR", "ceid": "KR:ko"},
            timeout=self.timeout,
        )
        if response.status_code != 200:
            raise ConnectionError(f"Google News RSS returned HTTP {response.status_code}")
        return response.text

    @staticmethod
    def _items(xml_text: str) -> list[dict]:
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return []
        items: list[dict] = []
        for node in root.iter("item"):
            title = (node.findtext("title") or "").strip()
            link = (node.findtext("link") or "").strip()
            published_text = (node.findtext("pubDate") or "").strip()
            source_node = node.find("source")
            publisher = (source_node.text or "").strip() if source_node is not None else ""
            try:
                published = parsedate_to_datetime(published_text)
            except (TypeError, ValueError):
                continue
            if published.tzinfo is not None:
                published = published.astimezone(tz=None).replace(tzinfo=None)
            items.append({
                "title": title,
                "link": link,
                "published": published,
                "publisher": publisher,
            })
        return items

    # ── run ───────────────────────────────────────────────────
    def collect(self, since: datetime) -> list[RawEvent]:
        started = time.time()
        artists = self._load_config()
        queries = self.queries or list(DEFAULT_QUERIES)
        first_day = since.date()
        oldest = since - timedelta(days=self.lookback_days)
        collected: dict[str, tuple[RawEvent, tuple[int, datetime]]] = {}
        errors: list[str] = []
        feeds_ok = 0

        for query in queries:
            try:
                xml_text = self._feed(query)
                feeds_ok += 1
            except Exception as exc:
                errors.append(f"{query}: {type(exc).__name__}")
                continue
            for item in self._items(xml_text):
                if item["published"] < oldest:
                    continue
                title = _strip_publisher(item["title"])
                if not any(word in title for word in CATALYST_WORDS):
                    continue
                for artist in artists:
                    names = artist.get("names") or []
                    matched = _matches_artist(title, names)
                    if not matched:
                        continue
                    window = extract_schedule(title, item["published"].date())
                    if window is None:
                        continue
                    event_date, window_start, window_end, precision = window
                    if window_end < first_day:
                        continue
                    ticker = str(artist.get("ticker") or "").strip().upper()
                    company = str(artist.get("company") or "").strip()
                    canonical = str(names[0]) if names else matched
                    uid = f"{ticker}-{canonical}-{window_start.isoformat()}"
                    confirmed = "확정" in title
                    event = RawEvent(
                        source_name=self.source_name,
                        source_kind="SECONDARY",
                        source_event_uid=uid,
                        source_url=item["link"],
                        country="KR",
                        primary_ticker=ticker,
                        primary_company=company,
                        event_type="ENTERTAINMENT",
                        event_name=title[:160],
                        announced_at=item["published"],
                        event_date=event_date,
                        date_precision=precision,
                        window_start=window_start,
                        window_end=window_end,
                        event_time_context="DATE_ONLY",
                        status="CONFIRMED" if confirmed else "EXPECTED",
                        evidence_text=(
                            f"{title} · {item['publisher']} · "
                            f"{item['published'].date().isoformat()}"
                        )[:400],
                        ingest_mode="AUTO",
                    )
                    rank = (0 if confirmed else 1, item["published"])
                    previous = collected.get(uid)
                    if previous is None or rank < previous[1]:
                        collected[uid] = (event, rank)

        events = [event for event, _ in collected.values()]
        events.sort(key=lambda event: (event.event_date, event.primary_ticker))
        events = events[: self.max_total]

        if events or feeds_ok:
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
                error_message="; ".join(errors)[:300] or "no feeds",
            ))
        return events
