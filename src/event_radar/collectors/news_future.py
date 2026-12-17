"""Future-oriented Korean market event discovery from NAVER API HUB news search."""

from __future__ import annotations

import calendar
import hashlib
import html
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from typing import Iterable, Optional

import requests

from event_radar.collectors.base import CollectorRunLog, log_collector_run
from event_radar.models import RawEvent


NAVER_NEWS_URL = "https://naverapihub.apigw.ntruss.com/search/v1/news"
DEFAULT_QUERIES = [
    "내달 가동",
    "다음달 가동",
    "내년 가동",
    "내달 착공",
    "다음달 착공",
    "내년 착공",
    "연내 승인",
    "다음달 승인",
    "내년 승인",
    "FDA 승인 예정",
    "임상 결과 예정",
    "임상 발표 예정",
    "정책 시행 예정",
    "정책 발표 예정",
    "규제 시행 예정",
    "수주 발표 예정",
    "공급 계약 예정",
    "입찰 예정",
    "우선협상 예정",
    "원전 입찰 예정",
    "원전 수주 예정",
    "경영권 분쟁 예정",
    "임시주총 예정",
    "주총 표대결 예정",
    "선고 예정",
    "판결 예정",
    "인수 예정",
    "합병 예정",
    "대선 경선 예정",
    "총선 일정",
    "지방선거 예정",
    "후보 확정 예정",
    "신제품 출시 예정",
    "신작 출시 예정",
    "시설투자 예정",
    "증설 예정",
]

BROAD_WINDOW_EVENT_TYPES = {
    "PLANT_OPERATION",
    "APPROVAL",
    "CLINICAL_RESULT",
    "M_AND_A",
    "CAPEX",
    "CAPEX_FINANCING",
    "POLICY",
    "COURT_RULING",
    "TENDER",
    "CONTROL_DISPUTE",
    "ELECTION",
}

MARKET_WIDE_EVENT_TYPES = {"POLICY", "COURT_RULING", "TENDER", "ELECTION"}

EVENT_PATTERNS: dict[str, str] = {
    "PLANT_OPERATION": r"(?:상업\s*가동|공장.{0,12}가동|라인.{0,12}가동|생산.{0,8}가동)(?!\s*(?:률|율|물량))",
    "APPROVAL": r"FDA.{0,12}(?:승인|허가)|승인\s*(?:예정|결정|심사)|허가\s*(?:예정|결정|심사)",
    "PRODUCT_LAUNCH": (
        r"(?:신제품|신작|신규\s*(?:제품|서비스|플랫폼)).{0,40}(?:출시|공개)"
        r"|(?:정식|글로벌)\s*(?:정식\s*)?출시"
        r"|(?:제품|서비스|플랫폼).{0,24}(?:출시|공개)"
    ),
    "CONTRACT": r"수주|공급\s*계약|대형\s*계약",
    "TENDER": r"입찰|우선협상|시공사\s*선정",
    "COURT_RULING": r"판결|선고",
    "CLINICAL_RESULT": r"임상.{0,16}(?:결과|데이터|발표)",
    "M_AND_A": r"합병|인수(?!권)|M&A|거래\s*종결|주식교환|영업양수도",
    "CAPEX": r"착공|시설투자|설비투자|증설",
    "POLICY": r"(?:정책|규제).{0,16}(?:시행|발표|결정)",
    "CONTROL_DISPUTE": r"경영권.{0,16}(?:분쟁|갈등|표대결|주총)|(?:임시)?주총.{0,16}(?:경영권|표대결)|가처분.{0,16}(?:경영권|의결권)",
    "ELECTION": r"대선|총선|지방선거|경선|후보\s*(?:등록|확정|선출)",
    "CAPEX_FINANCING": r"유상증자|시설투자|설비투자|시설자금|공장|증설|CAPEX",
}

LOW_QUALITY_COMPANY_MARKERS = (
    "뉴스브리핑",
    "신상브리핑",
    "유통레이더",
    "똑똑한",
    "현장르포",
    "굿모닝",
    "아시아라운드업",
    "게임 게시판",
)

# Headlines whose subject is a completed evaluation, award, casting, or a
# price-move roundup are not scheduled catalysts — even when the article body
# incidentally mentions another company's clinical trial, contract, or plan.
# The headline is the article's subject, so a non-event headline vetoes the
# whole item (collector, pipeline repair, and export all share this check).
NON_EVENT_HEADLINE_PATTERNS = (
    r"ESG[^.]{0,24}(?:평가|등급|지수)",  # ESG 평가/등급 결과 기사
    r"평가서",  # 평가서·등급 획득 류
    r"(?:수상|어워즈|브랜드\s*대상)",  # 수상/선정 홍보 기사
    r"(?:모델\s*(?:발탁|선정)|홍보대사|앰버서더)",  # 모델 발탁 홍보 기사
    r"등\s*\d+\s*개\s*종목",  # "N개 종목 급등" 시황 라운드업
)

_NON_EVENT_HEADLINE_RE = re.compile("|".join(NON_EVENT_HEADLINE_PATTERNS))


def _headline_of(text: str) -> str:
    """Return the headline segment of a combined title+description text."""
    cleaned = _clean_text(text)
    head = re.split(r"\.\s", cleaned, maxsplit=1)[0]
    return head[:160]


# ----------------------------------------------------------------------
# 부정·종결 결과 판정 (status=CANCELLED)
# ----------------------------------------------------------------------
# 이미 무산·철회·실패한 사건을 '앞으로 올 촉매'로 남기면 부호가 뒤집힌 매수
# 후보가 된다(2026-12-16 백테스트: 이탈 공시 D+60 -14.1%). 제목이 **사건 자체를
# 부정**할 때만 CANCELLED 로 내린다 — "~우려", "~가능성", "~전망" 같은 조건문은
# 아직 일어나지 않은 일이므로 그대로 EXPECTED 로 둔다.
_EVENT_NOUN = (
    r"인수|매수|매각|합병|분할|합작|제휴|계약|협상|담판|임상|시험|상장|출시|가동|착공|"
    r"승인|허가|인가|수주|공급|투자|유치|증자|감자|결합|거래|청약|공개매수|주총|소송|항소|영업양수도"
)
_TERMINATION = r"철회|무산|결렬|중단|포기|부결|취소|실패|불발|반려|파기|해지|유찰"
# 사건 명사 ↔ 종결 동사가 한 절 안에서 가까이 붙은 경우만 본다.
# (f-string 안의 수량자 `{0,6}` 은 중괄호를 두 번 써야 리터럴로 남는다.)
_NEGATIVE_OUTCOME_RE = re.compile(
    rf"(?:{_EVENT_NOUN})\s*(?:기\s*)?(?:[가-힣0-9]{{0,6}}\s*)?(?:{_TERMINATION})"
    rf"|(?:{_TERMINATION})\s*(?:된\s*)?(?:{_EVENT_NOUN})",
)
# 조건·전망·우려 표현 — 아직 결과가 아니다(제목에 함께 있으면 CANCELLED 로 보지 않음).
_CONDITIONAL_RE = re.compile(
    r"가능성|우려|전망|관측|예상|검토|논의|미지수|불확실|리스크|차질|위기|만큼|여부"
)
# 부정어 자체가 부정된 경우("철회하지 않기로").
_NEGATED_TERMINATION_RE = re.compile(
    rf"(?:{_TERMINATION})\s*(?:하지|되지|치\s*않|지\s*않|\S{{0,2}}\s*없이)"
)


def negative_outcome_verdict(text: str) -> Optional[str]:
    """Return the matched termination phrase when the headline negates the event.

    ``None`` means "not a concluded negative outcome" — either the headline has
    no termination word, the word is conditional ("무산 가능성"), or it is
    negated itself ("철회하지 않기로"). Only the headline (first clause) is
    judged: the body of an article about a future schedule routinely mentions
    other companies' cancelled deals.
    """
    headline = _headline_of(text)
    if not headline or _CONDITIONAL_RE.search(headline):
        return None
    if _NEGATED_TERMINATION_RE.search(headline):
        return None
    match = _NEGATIVE_OUTCOME_RE.search(headline)
    if not match:
        return None
    return match.group(0).strip()


def classify_news_status(text: str) -> str:
    """``CANCELLED`` for a concluded negative outcome, else ``EXPECTED``."""
    return "CANCELLED" if negative_outcome_verdict(text) else "EXPECTED"


def is_non_event_headline(text: str) -> bool:
    """True when the headline subject is an evaluation/award/promo story."""
    headline = _headline_of(text)
    if _NON_EVENT_HEADLINE_RE.search(headline):
        return True
    # Multi-company price-move roundups ("A·B 등 급등") are market recaps,
    # not scheduled events for any single company in the headline.
    if "·" in headline and re.search(r"급등|급락|상한가|하한가", headline):
        return True
    return False


@dataclass(frozen=True)
class FutureWindow:
    precision: str
    start: date
    end: date
    matched_text: str = ""


def _month_bounds(year: int, month: int) -> tuple[date, date]:
    last = calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last)


def _next_month(ref: date) -> tuple[int, int]:
    if ref.month == 12:
        return ref.year + 1, 1
    return ref.year, ref.month + 1


def parse_future_window(text: str, reference_date: date) -> Optional[FutureWindow]:
    """Parse a Korean future-time expression into a bounded date window."""
    normalized = html.unescape(re.sub(r"<[^>]+>", " ", text))

    # Match the complete expression, including its year/relative context. A past
    # month is historical evidence, never an implicit appointment for next year.
    pattern = re.compile(
        r"(?P<context>20\d{2}\s*년|내년|올해|금년|작년|지난해|지난|오는)?\s*"
        r"(?:(?P<month>1[0-2]|0?[1-9])\s*월(?:\s*(?P<day>3[01]|[12]?\d)\s*일)?"
        r"|(?P<relative>내달|다음달|이달|이번\s*달)(?:\s*(?P<rday>3[01]|[12]?\d)\s*일)?"
        r"|(?P<quarter>[1-4])\s*분기|(?P<half>상반기|하반기)"
        r"|(?P<cday>3[01]|[12]?\d)\s*일)"
    )
    for m in pattern.finditer(normalized):
        if m.start() > 0 and normalized[m.start()].isdigit() and normalized[m.start() - 1].isdigit():
            continue
        context = (m.group("context") or "").strip()
        if context in {"작년", "지난해", "지난"}:
            continue
        year = reference_date.year
        if context == "내년":
            year += 1
        elif context.startswith("20"):
            year = int(context[:4])
        # Do not interpret a bare day (clinical phase counts etc.) as a date.
        if m.group("cday") and context != "오는":
            continue
        try:
            if m.group("month"):
                month = int(m.group("month"))
                if m.group("day"):
                    start = end = date(year, month, int(m.group("day")))
                    precision = "EXACT_DATE"
                else:
                    start, end = _month_bounds(year, month)
                    precision = "MONTH"
            elif m.group("relative"):
                relative = m.group("relative").replace(" ", "")
                year, month = _next_month(reference_date) if relative in {"내달", "다음달"} else (year, reference_date.month)
                if m.group("rday"):
                    start = end = date(year, month, int(m.group("rday")))
                    precision = "EXACT_DATE"
                else:
                    start, end = _month_bounds(year, month)
                    start = max(start, reference_date)
                    precision = "MONTH"
            elif m.group("quarter"):
                month = (int(m.group("quarter")) - 1) * 3 + 1
                start = date(year, month, 1)
                end = _month_bounds(year, month + 2)[1]
                precision = "QUARTER"
            elif m.group("half"):
                month = 1 if m.group("half") == "상반기" else 7
                start = date(year, month, 1)
                end = _month_bounds(year, month + 5)[1]
                precision = "HALF_YEAR"
            else:
                day = int(m.group("cday"))
                year, month = reference_date.year, reference_date.month
                start = date(year, month, day)
                if start < reference_date:
                    year, month = _next_month(reference_date)
                    start = date(year, month, day)
                end = start
                precision = "EXACT_DATE"
        except ValueError:
            continue
        if end >= reference_date:
            return FutureWindow(precision, start, end, m.group(0).strip())

    # A year-only expression must not override a more specific historical date.
    if re.search(r"\d\s*월|분기|상반기|하반기", normalized):
        return None
    m = re.search(r"내년|연내|20\d{2}\s*년", normalized)
    if m:
        year = reference_date.year + 1 if m.group(0) == "내년" else reference_date.year
        if m.group(0).startswith("20"):
            year = int(m.group(0)[:4])
        if year >= reference_date.year:
            return FutureWindow("YEAR", max(date(year, 1, 1), reference_date), date(year, 12, 31), m.group(0))
    return None


def classify_catalyst(text: str) -> Optional[str]:
    """Return a market-relevant event type or None for low-signal text."""
    normalized = html.unescape(re.sub(r"<[^>]+>", " ", text))

    if "유상증자" in normalized:
        if re.search(r"시설투자|설비투자|시설자금|공장|증설|CAPEX", normalized, re.IGNORECASE):
            return "CAPEX_FINANCING"
        return None

    if re.search(r"상장|IPO", normalized, re.IGNORECASE):
        return None

    for event_type, pattern in EVENT_PATTERNS.items():
        if event_type == "CAPEX_FINANCING":
            continue
        if re.search(pattern, normalized, re.IGNORECASE):
            return event_type
    return None


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", value or ""))).strip()


def _extract_ticker(text: str) -> str:
    match = re.search(r"\((\d{6})\)", text) or re.search(r"(?<!\d)(\d{6})(?!\d)", text)
    return match.group(1) if match else ""


def _extract_company(title: str, ticker: str) -> str:
    clean = _clean_text(title)
    clean = re.sub(r"^\[[^\]]+\]\s*", "", clean)
    if ticker:
        marker = clean.find(f"({ticker})")
        if marker > 0:
            return clean[:marker].strip(" ,:-")
    first = re.split(r"[,|:·…]", clean, maxsplit=1)[0].strip(" ,:-'\"“”‘’")
    return first[:80] or "Korea Market"


def _parse_pubdate(value: str, fallback: datetime) -> datetime:
    try:
        dt = parsedate_to_datetime(value)
        return dt.replace(tzinfo=None) if dt.tzinfo else dt
    except Exception:
        return fallback


def _is_actionable_window(window: FutureWindow, event_type: str) -> bool:
    if event_type == "PRODUCT_LAUNCH":
        return window.precision == "EXACT_DATE"
    if window.precision in {"YEAR", "HALF_YEAR", "QUARTER"}:
        return event_type in BROAD_WINDOW_EVENT_TYPES
    return True


def _is_temporally_linked(text: str, window: FutureWindow, event_type: str) -> bool:
    pattern = EVENT_PATTERNS.get(event_type)
    if not pattern or not window.matched_text:
        return False

    normalized = _clean_text(text)
    clauses = [part.strip() for part in re.split(r"[.!?。！？]+", normalized) if part.strip()]
    matched = _clean_text(window.matched_text)
    for clause in clauses:
        if matched in clause and re.search(pattern, clause, re.IGNORECASE):
            return True
    return False


def extract_future_catalyst(text: str, reference_date: date) -> tuple[FutureWindow, str] | None:
    """Select a dated catalyst in the same clause, ignoring historical background."""
    if is_non_event_headline(text):
        return None
    clauses = re.split(r"(?<!\d)[.!?。！？]+(?!\d)", _clean_text(text))
    for clause in clauses:
        if re.search(r"일정\s*미정|날짜\s*미정|시기\s*미정", clause):
            continue
        # Retrospective reports and conditional commentary are not future schedules.
        if re.search(r"(?:체결|선고|출시|가동|발표|시행|착공|완료|개최|공개|인수)(?:했|했다|됐다|한 바|한 것으로|한 뒤|한 데)|이미.{0,12}(?:가동|출시)|가능성|검토 중|계획\s*없", clause):
            continue
        if classify_catalyst(clause) is None:
            continue
        # Enumerate every future expression rather than assigning the first date
        # to an unrelated action later in the sentence.
        remaining = clause
        windows = []
        while True:
            window = parse_future_window(remaining, reference_date)
            if window is None:
                break
            start = remaining.find(window.matched_text)
            if start < 0:
                break
            end = start + len(window.matched_text)
            # A date that merely ends a stated period ("계약 기간은 2031년
            # 12월 31일까지") is a maturity/expiry bound, not the date of a
            # future catalyst, so it can never anchor an event window.
            preceding = clause[max(0, start - 16):start]
            if not re.search(r"(?:기간|만기|종료일)\s*(?:은|는)?\s*$", preceding):
                windows.append((start, end, window))
            remaining = remaining[:start] + " " * (end - start) + remaining[end:]
        candidates = []
        for kind, pattern in EVENT_PATTERNS.items():
            if kind == "CAPEX_FINANCING" and "유상증자" not in clause:
                continue
            for catalyst in re.finditer(pattern, clause, re.IGNORECASE):
                for start, end, window in windows:
                    if not _is_actionable_window(window, kind):
                        continue
                    gap = max(0, catalyst.start() - end, start - catalyst.end())
                    if gap > 48:
                        continue
                    left, right = sorted((end, catalyst.start()))
                    if any(left <= other_start < right for other_start, _, other_window in windows if other_window is not window):
                        continue
                    candidates.append((gap, start, kind, window))
        if candidates:
            _, _, kind, window = min(candidates, key=lambda item: (item[0], item[1]))
            return window, kind
    return None


def is_news_digest(title: str) -> bool:
    return bool(re.search(r"사설|칼럼|기고|브리프|브리핑|알공|인물탐구|Who Is|바이오스냅", title, re.IGNORECASE))


# ----------------------------------------------------------------------
# 일정 정밀도: 날짜-촉매 결속 + 주체 결속 (설계 §3-4)
# ----------------------------------------------------------------------
# 날짜 술어 사전. 날짜 앞뒤 28자 문맥에서 촉매 유형별 인정/배제 술어를
# 본다. 금액·기간의 끝(만기·종료일)과 홍보·행사 종료는 촉매 일정이
# 아니므로 유형과 무관하게 배제한다.
GLOBAL_DATE_REJECT_RE = re.compile(
    r"계약\s*(?:종료일|만기일|기간)|만기일|종료일|까지|부터|법\s*시행일|"
    r"시행되는|발행일|홍보관|견본주택|프로모션|이벤트|개봉\s*영화|공고일"
)

DATE_BINDING_RULES: dict[str, dict[str, re.Pattern]] = {
    "CLINICAL_RESULT": {
        "accept": re.compile(r"임상|톱라인|탑라인|결과|발표|PDUFA|허가|결정|데이터"),
    },
    "APPROVAL": {
        "accept": re.compile(r"승인|허가|FDA|품목허가|결정"),
    },
    "M_AND_A": {
        "accept": re.compile(r"합병|인수|거래\s*종결|주주총회|승인|주식교환|영업양수도"),
        "reject": re.compile(r"인수\s*(?:검토|전망|설)|지분\s*매입|행보|관심"),
    },
    "PRODUCT_LAUNCH": {
        "accept": re.compile(r"출시|론칭|공개|발매"),
        "reject": re.compile(r"프로모션|이벤트|굿즈|협업|개봉"),
    },
    "CAPEX": {
        "accept": re.compile(r"착공|준공|상업\s*가동|가동|증설|시설투자"),
        "reject": re.compile(r"홍보관|견본주택|공사비|재건축\s*조합"),
    },
    "PLANT_OPERATION": {
        "accept": re.compile(r"상업\s*가동|가동|준공|완공"),
    },
    "CONTRACT": {
        "accept": re.compile(r"수주|공급\s*계약|계약\s*체결|납품"),
        "reject": re.compile(r"계약\s*(?:종료|만기|기간|연장)"),
    },
    "TENDER": {
        "accept": re.compile(r"입찰|우선협상|선정|낙찰|PQ"),
    },
    "COURT_RULING": {
        "accept": re.compile(r"선고|판결|판정|결정"),
    },
    "CONTROL_DISPUTE": {
        "accept": re.compile(r"주주총회|주총|표대결|가처분|소집|의결권"),
    },
    "CAPEX_FINANCING": {
        "accept": re.compile(r"납입일|신주\s*상장|전환가액|유상증자|조정"),
    },
    "POLICY": {
        "accept": re.compile(r"시행|발표|결정|개정|공포"),
    },
    "ELECTION": {
        "accept": re.compile(r"선거|경선|후보|투표"),
    },
}

# 광범위 창은 D-Day 목록이 아니라 별도 구역으로 보낸다 (설계 §3-4(4)).
PRECISION_DISPLAY = {
    "EXACT_DATE": {"actionable": True, "display_mode": "D_DAY"},
    "WEEK": {"actionable": True, "display_mode": "D_DAY"},
    "MONTH": {"actionable": False, "display_mode": "THIS_MONTH"},
    "QUARTER": {"actionable": False, "display_mode": "LONG_TERM"},
    "HALF_YEAR": {"actionable": False, "display_mode": "LONG_TERM"},
    "YEAR": {"actionable": False, "display_mode": "LONG_TERM"},
}

_SUBJECT_SUFFIXES = (
    "전자", "화학", "바이오", "제약", "건설", "중공업", "항공", "해운",
    "식품", "통신", "금융", "증권", "은행", "에너지", "소재", "시스템",
    "홀딩스", "그룹", "리츠", "산업", "테크", "텍", "모비스", "물산",
)


def precision_policy(precision: str) -> dict:
    """EXACT/WEEK → D-Day, MONTH → 이번 달 창, 분기·반기·연간 → 장기 관찰."""
    return dict(PRECISION_DISPLAY.get(str(precision or "").upper(),
                                      {"actionable": False, "display_mode": "LONG_TERM"}))


def _clause_around(text: str, start: int, end: int) -> str:
    """Return the sentence that contains the date span."""
    boundaries = [0]
    boundaries += [m.end() for m in re.finditer(r"(?<!\d)[.!?。！？]+(?!\d)", text)]
    boundaries.append(len(text))
    for left, right in zip(boundaries, boundaries[1:]):
        if left <= start < right:
            return text[left:right].strip()
    return text[max(0, start - 60): end + 60].strip()


def _date_predicate(text: str, start: int, end: int, event_type: str, radius: int = 28) -> dict:
    """Check the words around the date span: accepted predicate or rejection."""
    context = text[max(0, start - radius): min(len(text), end + radius)]
    if GLOBAL_DATE_REJECT_RE.search(context):
        return {"ok": False, "reason": "날짜 술어가 촉매가 아님(만기·종료·행사)",
                "predicate": context.strip()}
    rules = DATE_BINDING_RULES.get(event_type) or {}
    reject = rules.get("reject")
    if reject is not None and reject.search(context):
        return {"ok": False, "reason": "촉매 유형과 날짜 술어 불일치", "predicate": context.strip()}
    accept = rules.get("accept")
    if accept is not None and not accept.search(context):
        return {"ok": False, "reason": "인정 술어 없음", "predicate": context.strip()}
    return {"ok": True, "predicate": context.strip()}


def _subject_binding(
    clause: str,
    company: str,
    known_companies: Optional[set[str]] = None,
) -> dict:
    """Clause subject must belong to the headline company, not another firm."""
    company_key = re.sub(r"[^0-9A-Za-z가-힣]", "", company or "").lower()
    compact = re.sub(r"[^0-9A-Za-z가-힣]", "", clause or "").lower()
    in_clause = bool(company_key) and company_key in compact
    competing: list[str] = []
    if known_companies:
        for name in known_companies:
            key = re.sub(r"[^0-9A-Za-z가-힣]", "", name or "").lower()
            if len(key) < 3 or key == company_key or key not in compact:
                continue
            competing.append(name)
    return {
        "company": company or None,
        "in_clause": in_clause,
        "competing": competing[:3],
    }


def evaluate_future_catalyst(
    text: str,
    reference_date: date,
    company: str = "",
    known_companies: Optional[set[str]] = None,
) -> dict:
    """`extract_future_catalyst` + date-binding and subject-binding rules.

    Returns ``{"ok": bool, "reason": str|None, ...}`` so callers can keep
    an audit trail (the radar exports the binding evidence with the row).
    """
    candidate = extract_future_catalyst(text, reference_date)
    if candidate is None:
        return {"ok": False, "reason": "촉매·날짜 미검출", "window": None, "event_type": None}
    window, event_type = candidate

    normalized = _clean_text(text)
    start = normalized.find(_clean_text(window.matched_text)) if window.matched_text else -1
    if start < 0 and window.matched_text:
        start = text.find(window.matched_text)
    span_len = len(_clean_text(window.matched_text)) if window.matched_text else 0
    clause = _clause_around(normalized, max(0, start), max(0, start) + span_len)

    binding = _date_predicate(
        normalized, max(0, start), max(0, start) + span_len, event_type
    )
    subject = _subject_binding(clause, company, known_companies)
    result = {
        "ok": bool(binding.get("ok")),
        "reason": binding.get("reason"),
        "window": window,
        "event_type": event_type,
        "date_binding": {
            "predicate": binding.get("predicate"),
            "span": window.matched_text,
            "clause": clause[:200],
        },
        "subject_binding": subject,
        "precision": window.precision,
        "confidence": "EXPECTED",
    }
    if not result["ok"]:
        return result
    # 주체 결속: 절에 다른 상장사명이 있고 제목 회사가 절에 없으면 오결속.
    if company and not subject["in_clause"] and subject["competing"]:
        result["ok"] = False
        result["reason"] = f"주체 불일치({subject['competing'][0]})"
    return result


def bind_future_catalyst(
    text: str,
    reference_date: date,
    company: str = "",
    known_companies: Optional[set[str]] = None,
) -> Optional[dict]:
    """Strict variant of `extract_future_catalyst`; None when binding fails."""
    result = evaluate_future_catalyst(text, reference_date, company, known_companies)
    return result if result.get("ok") else None


def is_news_digest_title(title: str) -> bool:
    return is_news_digest(title)


def _is_low_quality_company(company: str, event_type: str) -> bool:
    if event_type in MARKET_WIDE_EVENT_TYPES:
        return False
    if any(marker in company for marker in LOW_QUALITY_COMPANY_MARKERS):
        return True
    if len(company) > 60:
        return True
    return False


def _cluster_company_key(company: str) -> str:
    return re.sub(r"[^0-9A-Za-z가-힣]", "", company).lower()


class NewsFutureCollector:
    source_name = "NEWS_FUTURE"

    def __init__(
        self,
        api_key_id: Optional[str] = None,
        api_key: Optional[str] = None,
        queries: Optional[Iterable[str]] = None,
        mock_payloads: Optional[list[dict]] = None,
        timeout: int = 10,
        max_workers: int = 8,
    ) -> None:
        self.api_key_id = api_key_id or os.getenv("NAVER_API_HUB_KEY_ID", "")
        self.api_key = api_key or os.getenv("NAVER_API_HUB_KEY", "")
        self.queries = list(queries or DEFAULT_QUERIES)
        self.mock_payloads = mock_payloads
        self.timeout = timeout
        self.max_workers = max(1, min(12, int(max_workers)))

    def _fetch_one(self, query: str, headers: dict[str, str]) -> dict | None:
        try:
            response = requests.get(
                NAVER_NEWS_URL,
                headers=headers,
                params={"query": query, "display": 100, "sort": "date"},
                timeout=self.timeout,
            )
            if response.status_code != 200:
                return None
            return response.json()
        except Exception:
            return None

    def _fetch_payloads(self) -> list[dict]:
        if self.mock_payloads is not None:
            return self.mock_payloads
        if not self.queries:
            return []

        headers = {
            "X-NCP-APIGW-API-KEY-ID": self.api_key_id,
            "X-NCP-APIGW-API-KEY": self.api_key,
        }
        results: list[dict | None] = [None] * len(self.queries)
        workers = min(self.max_workers, len(self.queries))
        with ThreadPoolExecutor(max_workers=workers) as executor:
            future_map = {
                executor.submit(self._fetch_one, query, headers): index
                for index, query in enumerate(self.queries)
            }
            for future in as_completed(future_map):
                index = future_map[future]
                try:
                    results[index] = future.result()
                except Exception:
                    results[index] = None

        payloads = [payload for payload in results if payload is not None]
        if not payloads and self.queries:
            raise ConnectionError("NAVER API HUB queries all failed")
        return payloads

    def collect(self, since: datetime) -> list[RawEvent]:
        started = time.time()
        if self.mock_payloads is None and (not self.api_key_id or not self.api_key):
            log_collector_run(
                CollectorRunLog(
                    self.source_name,
                    "SUCCESS",
                    0,
                    time.time() - started,
                    "missing optional NAVER API HUB credentials",
                )
            )
            return []

        try:
            clusters: dict[str, dict] = {}
            for payload in self._fetch_payloads():
                for item in payload.get("items", []):
                    title = _clean_text(item.get("title", ""))
                    description = _clean_text(item.get("description", ""))
                    combined = f"{title}. {description}".strip()
                    if not title:
                        continue
                    if is_news_digest(title):
                        continue

                    published = _parse_pubdate(item.get("pubDate", ""), fallback=since)
                    if published < since:
                        continue
                    candidate = extract_future_catalyst(combined, published.date())
                    if candidate is None:
                        continue
                    window, event_type = candidate

                    ticker = _extract_ticker(combined)
                    company = _extract_company(title, ticker)
                    if _is_low_quality_company(company, event_type):
                        continue

                    source_url = item.get("originallink") or item.get("link") or ""
                    cluster_key = "|".join(
                        [
                            _cluster_company_key(company),
                            event_type,
                            window.start.isoformat(),
                            window.end.isoformat(),
                        ]
                    )
                    existing = clusters.get(cluster_key)
                    if existing is None:
                        clusters[cluster_key] = {
                            "title": title,
                            "combined": combined,
                            "published": published,
                            "window": window,
                            "event_type": event_type,
                            "ticker": ticker,
                            "company": company,
                            "source_url": source_url,
                            "item": item,
                            "source_urls": [source_url] if source_url else [],
                            "article_count": 1,
                        }
                        continue

                    existing["article_count"] += 1
                    if source_url and source_url not in existing["source_urls"]:
                        existing["source_urls"].append(source_url)
                    if ticker and not existing["ticker"]:
                        existing.update(
                            {
                                "title": title,
                                "combined": combined,
                                "published": published,
                                "ticker": ticker,
                                "company": company,
                                "source_url": source_url,
                                "item": item,
                            }
                        )

            events: list[RawEvent] = []
            for cluster_key, cluster in clusters.items():
                uid = hashlib.sha1(cluster_key.encode("utf-8")).hexdigest()
                raw_payload = dict(cluster["item"])
                raw_payload["cluster_article_count"] = cluster["article_count"]
                raw_payload["cluster_source_urls"] = cluster["source_urls"][:20]
                window = cluster["window"]
                events.append(
                    RawEvent(
                        source_name=self.source_name,
                        source_kind="SECONDARY",
                        source_event_uid=uid,
                        source_url=cluster["source_url"],
                        country="KR",
                        primary_ticker=cluster["ticker"],
                        primary_company=cluster["company"],
                        event_type=cluster["event_type"],
                        event_name=cluster["title"] or cluster["combined"][:120],
                        announced_at=cluster["published"],
                        event_date=window.start,
                        date_precision=window.precision,
                        window_start=window.start,
                        window_end=window.end,
                        event_time_context="DATE_ONLY",
                        # 제목이 사건 자체를 부정하면(철회·무산·실패) 예정 촉매가
                        # 아니라 종결된 사건이다.
                        status=classify_news_status(
                            cluster["title"] or cluster["combined"][:120]
                        ),
                        evidence_text=cluster["combined"],
                        ingest_mode="AUTO",
                        raw_payload=raw_payload,
                    )
                )

            events.sort(key=lambda event: (event.event_date, event.primary_company, event.event_type))
            log_collector_run(CollectorRunLog(self.source_name, "SUCCESS", len(events), time.time() - started))
            return events
        except Exception as exc:
            log_collector_run(CollectorRunLog(self.source_name, "FAILED", 0, time.time() - started, str(exc)))
            return []
