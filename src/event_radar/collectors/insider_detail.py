"""임원·주요주주 소유상황보고서 원문에서 **취득·처분 구분**을 뽑는다.

왜 필요한가
    ``elestock.json`` 은 회사별 소유 수·증감 수만 준다. ``dart_insider_trades.csv``
    의 ``direction`` (증가/감소)만으로는 **장내매수**와 **스톡옵션 행사·유상증자·
    증여·환매조건부 담보 제공**을 구분할 수 없다. 2026-12-16 백테스트 준비 중
    확인한 표본에서는 증가 보고의 상당수가 시장 매수가 아니었다(예: 롯데관광개발
    2026-12-16 보고는 보고사유가 ``기타(-)`` 인 환매조건부 담보 제공).

어디에 있나
    DART 원문의 ``3. 특정증권등의 소유상황 → 다. 세부변동내역`` 표의 **첫 열이
    '보고사유'** 이고, 그 값이 ``장내매수(+)`` / ``장내매도(-)`` / ``기타(-)`` /
    ``증여(+)`` / ``스톡옵션행사(+)`` 처럼 취득·처분 구분을 담는다.
    (표 구조는 DART 뷰어 HTML 로 확인: 열 순서 보고사유·변동일·종류·변동전·증감·
     변동후·단가·비고·거래계획보고일자)

읽는 방식
    ``dart_document`` 의 main.do → viewer.do 결합 절차를 그대로 쓰고, 표의 각
    행을 보고사유 기준으로 분류한다. 판정은 **문자열 규칙만** 쓴다(추정 없음):
    어떤 규칙에도 걸리지 않으면 ``UNKNOWN`` 으로 남기고, 표를 못 찾으면
    ``NO_TABLE``, 원문을 못 받으면 ``FETCH_FAILED`` 로 구분해 커버리지를 셀 수
    있게 한다.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Optional

import requests

from event_radar.dart_document import (
    DART_MAIN_URL,
    DART_VIEWER_URL,
    _DATE_CELL_RE,
    _TD_RE,
    _TR_RE,
    _cell_text,
    _default_fetch_text,
    _extract_viewer_params,
    _js_int_from_digits,
)

# 보고사유 문자열 → 취득·처분 구분. 위에서부터 먼저 맞는 것을 쓴다.
ACQ_TYPE_RULES: tuple[tuple[str, str], ...] = (
    ("장내매수", "MARKET_BUY"),
    ("장내매도", "MARKET_SELL"),
    ("시간외매수", "AFTER_HOURS_BUY"),
    ("시간외매도", "AFTER_HOURS_SELL"),
    ("장외매수", "OFF_MARKET_BUY"),
    ("장외매도", "OFF_MARKET_SELL"),
    ("스톡옵션", "OPTION_EXERCISE"),
    ("신주인수권", "RIGHTS_EXERCISE"),
    ("유상증자", "RIGHTS_ISSUE"),
    ("무상증자", "BONUS_ISSUE"),
    ("주식배당", "BONUS_ISSUE"),
    ("증여", "GIFT"),
    ("상속", "INHERITANCE"),
    ("전환사채", "CONVERTIBLE"),
    ("교환사채", "EXCHANGEABLE"),
    ("신탁", "TRUST"),
    ("매수", "OTHER_BUY"),
    ("매도", "OTHER_SELL"),
    ("기타", "OTHER"),
)

# 세부변동내역이 아닌 요약표 행의 첫 열 (오탐 방지)
_SUMMARY_LABELS = {"직전보고서", "이번보고서", "증감", "증 감", "합계", "합 계", "구분"}
_NUM_RE = re.compile(r"^[+-]?[\d,]+$")
_KIND_HINTS = ("주", "권", "채", "증권", "보통주", "우선주")


def classify_acq_reason(text: Any) -> str:
    """보고사유 문자열 → 취득·처분 구분 코드 (규칙에 없으면 UNKNOWN)."""
    compact = re.sub(r"\s+", "", str(text or ""))
    if not compact:
        return "UNKNOWN"
    for needle, code in ACQ_TYPE_RULES:
        if needle in compact:
            return code
    return "UNKNOWN"


def _is_number(text: Any) -> bool:
    return bool(_NUM_RE.match(str(text or "").strip()))


def parse_insider_detail_html(html: str) -> dict:
    """결합된 보고서 HTML → 세부변동내역 행과 취득·처분 구분 요약.

    반환: {rows, type_shares, acq_type, acq_reasons, market_buy_shares,
           buy_shares, doc_status}
    ``acq_type`` 은 **매수 방향 행 중 |증감| 이 가장 큰 구분**이다.
    """
    rows: list[dict] = []
    for tr in _TR_RE.finditer(html or ""):
        cells = [_cell_text(m) for m in _TD_RE.findall(tr.group(1))]
        if len(cells) < 6:
            continue
        reason = cells[0].strip()
        if reason.replace(" ", "") in {label.replace(" ", "") for label in _SUMMARY_LABELS}:
            continue
        # 변동일 위치: 임원형은 1열, 5% 보고서형은 2열.
        date_idx = None
        for idx in (1, 2):
            if idx < len(cells) and _DATE_CELL_RE.match(cells[idx].strip()):
                date_idx = idx
                break
        if date_idx is None:
            continue
        kind_idx = date_idx + 1
        if kind_idx >= len(cells) or _is_number(cells[kind_idx]):
            # 날짜 바로 뒤가 숫자면 요약표(직전/이번 보고서) 행이다 — 세부변동내역이 아니다.
            continue
        if date_idx == 2 and len(cells) >= 10:
            # 5% 보고서형: [성명, 생년월일, 변동일, 취득·처분방법, 종류, 변동전, 증감, 변동후, 단가, 비고]
            reason = cells[3].strip()
        delta_idx = date_idx + 3 if date_idx == 1 else date_idx + 4
        if delta_idx >= len(cells) or not _is_number(cells[delta_idx]):
            # 열 수가 다른 예외 형식: 날짜 뒤 첫 부호 있는 숫자를 증감으로 본다.
            delta_idx = next(
                (i for i in range(date_idx + 1, len(cells))
                 if _is_number(cells[i]) and ("+" in cells[i] or "-" in cells[i])),
                None,
            )
        if delta_idx is None:
            continue
        delta = _js_int_from_digits(cells[delta_idx].lstrip("+"))
        if delta is None:
            continue
        signed = -delta if "-" in cells[delta_idx] else delta
        price = ""
        if delta_idx + 1 < len(cells):
            price = cells[delta_idx + 1]
        rows.append({
            "reason": reason,
            "acq_type": classify_acq_reason(reason),
            "date": cells[date_idx].strip(),
            "kind": cells[kind_idx].strip() if kind_idx < len(cells) else "",
            "delta": signed,
            "price": price,
        })

    if not rows:
        return {
            "rows": [], "type_shares": {}, "acq_type": "UNKNOWN", "acq_reasons": "",
            "market_buy_shares": 0, "buy_shares": 0, "doc_status": "NO_TABLE",
        }

    type_shares: dict[str, int] = {}
    reasons: list[str] = []
    for row in rows:
        type_shares[row["acq_type"]] = type_shares.get(row["acq_type"], 0) + abs(row["delta"])
        if row["reason"] and row["reason"] not in reasons:
            reasons.append(row["reason"])

    buy_types = {k: v for k, v in type_shares.items()
                 if k in {"MARKET_BUY", "AFTER_HOURS_BUY", "OFF_MARKET_BUY", "OTHER_BUY"}}
    acq_type = max(buy_types, key=buy_types.get) if buy_types else (
        max(type_shares, key=type_shares.get) if type_shares else "UNKNOWN"
    )
    return {
        "rows": rows,
        "type_shares": type_shares,
        "acq_type": acq_type,
        "acq_reasons": "|".join(reasons)[:300],
        "market_buy_shares": int(sum(r["delta"] for r in rows
                                     if r["acq_type"] == "MARKET_BUY" and r["delta"] > 0)),
        "buy_shares": int(sum(v for k, v in buy_types.items())),
        "doc_status": "PARSED",
    }


def fetch_insider_detail(
    rcept_no: Any,
    fetch_text: Optional[Callable[[str], Optional[str]]] = None,
    *,
    session: Optional[requests.Session] = None,
    timeout: int = 10,
) -> dict:
    """접수번호 → 취득·처분 구분 요약. 실패해도 예외를 던지지 않는다."""
    rcept_no = str(rcept_no or "").strip()
    empty = {
        "rows": [], "type_shares": {}, "acq_type": "UNKNOWN", "acq_reasons": "",
        "market_buy_shares": 0, "buy_shares": 0, "doc_status": "FETCH_FAILED",
    }
    if not rcept_no:
        return empty
    if fetch_text is None:
        fetch_text = _default_fetch_text(session=session, timeout=timeout)
    try:
        main_html = fetch_text(DART_MAIN_URL.format(rcept_no=rcept_no))
    except Exception:
        main_html = None
    if not main_html:
        return empty

    combined = ""
    params = _extract_viewer_params(main_html)
    for rcp, dcm, ele, offset, length, dtd in params:
        url = DART_VIEWER_URL.format(rcp=rcp, dcm=dcm, ele=ele, offset=offset,
                                     length=length, dtd=dtd)
        try:
            part = fetch_text(url)
        except Exception:
            part = None
        if part:
            combined += "\n" + part
    if not combined:
        return empty
    result = parse_insider_detail_html(combined)
    if result["doc_status"] == "NO_TABLE":
        return result
    result["doc_status"] = "PARSED"
    return result
