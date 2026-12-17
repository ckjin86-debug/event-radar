"""미국 5% 지분공시(13D/13G) 캐노니컬 시계열 매칭.

``SecFivePctCollector``는 SEC EDGAR 전체검색(EFTS)으로 최근 수집창(7일)
안의 보고만 본다. 정정 보고(13D/A·13G/A)의 직전 보고가 그 창보다 오래되면
비교 대상이 없어 증감이 결측(``'-'``, 0.0%p)으로 남았고,
``five_pct_signals``의 '순매수 없음' 게이트가 이를 '0주 변동'으로 단정해
미국 신호가 전부 NOISE로 떨어졌다.

이 모듈은 캐노니컬에 누적된 5% 보고(``events.csv``) 전체를 같은
(발행사, 보고자)의 시계열로 다시 엮어, 직전 접수 보고의 보유주식수·지분율과
비교해 실제 증감을 복원한다.

- 직전 보고를 찾으면: ``stk_rt_var``(지분율 %p) · ``stk_cnt_var``(주식수) ·
  ``prev_rcept_dt`` · ``first_entry_dt`` · ``accum_count`` · ``is_new_entry``
  · ``prev_purpose`` 를 다시 채우고 S1~S7 점수를 다시 매긴다.
  ``history_basis`` = ``CANONICAL_SERIES``, ``delta_status`` = ``KNOWN``.
- 직전 보고가 캐노니컬에도 전혀 없는 최초 관측 정정 보고: 0주 변동이라고
  단정하지 않는다. ``stk_rt_var`` = None, ``stk_cnt_var`` = ``'-'``,
  ``history_basis`` = ``NO_PRIOR``, ``delta_status`` = ``UNKNOWN``.
  (``five_pct_signals`` 는 이 상태를 '직전 보고 미확인(증감 미상)'으로
  분리 표기한다.)

같은 (발행사, 보고자)라도 같은 접수일에 여러 보고가 있으면 서로 다른
펀드·시리즈일 수 있다(iShares·BlackRock 사례). 그래서 직전 보고는 반드시
접수일이 **엄격히 이전**인 보고만 쓴다. 키는 티커(없으면 발행사 CIK)와
보고자명 정규화 키다.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from event_radar.five_pct_rules import (
    evaluate_signal_score,
    parse_numeric_share_count,
)
from event_radar.models import Event

DELTA_KNOWN = "KNOWN"
DELTA_UNKNOWN = "UNKNOWN"
HISTORY_CANONICAL_SERIES = "CANONICAL_SERIES"
HISTORY_NO_PRIOR = "NO_PRIOR"

_REPORTER_STRIP_RE = re.compile(r"[^0-9A-Za-z가-힣]")


def reporter_key(name: Any) -> str:
    """보고자명 정규화 키 — 공백·문장부호·대소문자 차이만 흡수한다."""
    return _REPORTER_STRIP_RE.sub("", str(name or "")).lower()


def _num(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return None if value != value else float(value)
    return parse_numeric_share_count(value)


def _normalized_cik(value: Any) -> str:
    text = str(value or "").strip()
    if text.isdigit():
        return str(int(text))
    return text


def _ticker_of(score_input: dict, event: Event) -> str:
    raw = score_input.get("stock_code") or event.primary_ticker or ""
    ticker = str(raw).strip().upper()
    if not ticker or ticker.startswith("CIK"):
        # 'CIK930667' 같은 자리표시자는 티커가 아니다 — CIK 키로 대체.
        return ""
    return ticker


def _is_amendment(analysis: dict, score_input: dict) -> bool:
    form = analysis.get("sec_form") or {}
    try:
        if int(form.get("amendment_no") or 0) > 0:
            return True
    except (TypeError, ValueError):
        pass
    document_type = str(form.get("document_type") or form.get("efst_form") or "")
    report_nm = str(score_input.get("report_nm") or "")
    return "/A" in document_type.upper() or "/A" in report_nm.upper()


def _formatted_count(delta: Optional[int]) -> str:
    if delta is None:
        return "-"
    return f"{delta:,}" if delta < 0 else f"+{delta:,}"


def _apply_evaluation(analysis: dict, result: dict) -> None:
    """`evaluate_signal_score` 결과를 analysis에 다시 반영한다."""
    investor = result.get("investor") or {}
    analysis["alpha_score"] = result.get("score")
    analysis["score_breakdown"] = result.get("breakdown") or []
    analysis["factor_scores"] = result.get("factor_scores") or {}
    analysis["investor_class"] = investor.get("label")
    analysis["investor_type"] = investor.get("type")
    analysis["purpose_current_normalized"] = result.get("curr_purpose_normalized")
    analysis["freshness"] = result.get("ownership_freshness")
    analysis["category"] = result.get("category")
    analysis["categories"] = result.get("categories") or []
    analysis["recent_accumulation_signal_active"] = result.get(
        "recent_accumulation_signal_active"
    )


def _prior_index(entries: list[dict], pos: int) -> Optional[int]:
    """`entries[pos]` 의 직전 접수 보고 — 접수일이 엄격히 이전인 것만."""
    current = entries[pos]
    for j in range(pos - 1, -1, -1):
        candidate = entries[j]
        if candidate["date"] >= current["date"]:
            continue
        current_cik = current["cik"]
        candidate_cik = candidate["cik"]
        if current_cik and candidate_cik and current_cik != candidate_cik:
            # 같은 티커라도 발행사 CIK가 다르면 다른 회사다.
            continue
        return j
    return None


def apply_sec_series(events: list[Event]) -> list[Event]:
    """미국 SEC 13D/13G 5% 보고를 캐노니컬 시계열로 다시 엮어 증감을 채운다.

    반환값은 입력 순서를 유지한 새 리스트다. ``SEC_13DG`` 가 아닌 이벤트와
    ``five_pct_analysis.score_input`` 이 없는 이벤트는 그대로 둔다.
    여러 번 실행해도 결과가 같다(멱등).
    """
    result = list(events)

    entries: list[dict] = []
    for index, ev in enumerate(result):
        if ev.source_name != "SEC_13DG":
            continue
        analysis = ev.five_pct_analysis or {}
        score_input = analysis.get("score_input")
        if not isinstance(score_input, dict) or not score_input:
            continue
        reporter = (
            score_input.get("rpror_nm")
            or analysis.get("reporter")
            or ""
        )
        rep_key = reporter_key(reporter)
        if not rep_key:
            continue
        ticker = _ticker_of(score_input, ev)
        cik = _normalized_cik(score_input.get("corp_code"))
        issuer_key = ticker or f"CIK:{cik}"
        date_value = str(
            score_input.get("rcept_dt") or ev.event_date.isoformat()
        )[:10]
        entries.append(
            {
                "index": index,
                "key": (issuer_key, rep_key),
                "date": date_value,
                "rcept_no": str(
                    score_input.get("rcept_no") or ev.source_event_uid or ""
                ),
                "cik": cik,
            }
        )

    groups: dict[tuple[str, str], list[dict]] = {}
    for entry in entries:
        groups.setdefault(entry["key"], []).append(entry)

    for rows in groups.values():
        rows.sort(key=lambda item: (item["date"], item["rcept_no"]))
        first_entry: Optional[str] = None
        streak = 0
        for pos, row in enumerate(rows):
            ev = result[row["index"]]
            analysis = dict(ev.five_pct_analysis)
            score_input = dict(analysis.get("score_input") or {})
            hold = _num(score_input.get("hold_stock_rt"))
            if hold is None:
                hold = _num(analysis.get("hold_stock_rt")) or 0.0
            is_amend = _is_amendment(analysis, score_input)
            if hold >= 5.0 and first_entry is None:
                first_entry = row["date"]

            prior_pos = _prior_index(rows, pos)
            if prior_pos is not None:
                prior = rows[prior_pos]
                prior_ev = result[prior["index"]]
                prior_analysis = prior_ev.five_pct_analysis or {}
                prior_input = prior_analysis.get("score_input") or {}
                prior_hold = _num(prior_input.get("hold_stock_rt"))
                if prior_hold is None:
                    prior_hold = _num(prior_analysis.get("hold_stock_rt")) or 0.0

                delta_rt = round(hold - prior_hold, 2)
                cur_cnt = _num(score_input.get("hold_stock_cnt"))
                prev_cnt = _num(prior_input.get("hold_stock_cnt"))
                if cur_cnt is not None and prev_cnt is not None and cur_cnt > 0 and prev_cnt > 0:
                    delta_cnt: Optional[int] = int(round(cur_cnt - prev_cnt))
                else:
                    delta_cnt = None

                grew = bool(
                    (delta_cnt is not None and delta_cnt > 0)
                    or (delta_cnt is None and delta_rt > 0)
                )
                streak = (
                    streak + 1
                    if grew
                    else (1 if hold >= 5.0 and delta_rt > 0 else 0)
                )
                accum_count = max(1, streak) if (grew or not is_amend) else 0
                is_new_entry = bool(
                    (not is_amend and hold >= 5.0)
                    or (prior_hold < 5.0 <= hold)
                )

                prev_rcept_dt = str(
                    prior_input.get("rcept_dt") or prior["date"]
                )[:10]
                prev_rcept_no = str(
                    prior_input.get("rcept_no") or prior["rcept_no"] or ""
                ) or None
                prev_purpose = (
                    prior_input.get("curr_purpose")
                    or prior_analysis.get("purpose_current")
                    or score_input.get("prev_purpose")
                )

                stk_cnt_var = _formatted_count(delta_cnt)
                score_input.update(
                    {
                        "prev_rcept_dt": prev_rcept_dt,
                        "prev_rcept_no": prev_rcept_no,
                        "stk_rt_var": delta_rt,
                        "stk_cnt_var": stk_cnt_var,
                        "delta_status": DELTA_KNOWN,
                        "first_entry_dt": first_entry or row["date"],
                        "is_new_entry": is_new_entry,
                        "accum_count": accum_count,
                        "prev_purpose": prev_purpose,
                    }
                )
                analysis.update(
                    {
                        "score_input": score_input,
                        "stk_rt_var": delta_rt,
                        "stk_cnt_var": stk_cnt_var,
                        "delta_status": DELTA_KNOWN,
                        "prev_rcept_dt": prev_rcept_dt,
                        "first_entry_dt": first_entry or row["date"],
                        "accumulation_count": accum_count,
                        "prev_purpose": prev_purpose,
                        "history_basis": HISTORY_CANONICAL_SERIES,
                    }
                )
                _apply_evaluation(analysis, evaluate_signal_score(score_input))
                result[row["index"]] = ev.model_copy(
                    update={"five_pct_analysis": analysis}
                )
                continue

            # 직전 보고 없음 — 원보고(신규)와 정정을 구분한다.
            if is_amend:
                streak = 0
                score_input.update(
                    {
                        "prev_rcept_dt": None,
                        "prev_rcept_no": None,
                        "stk_rt_var": None,
                        "stk_cnt_var": "-",
                        "delta_status": DELTA_UNKNOWN,
                    }
                )
                analysis.update(
                    {
                        "score_input": score_input,
                        "stk_rt_var": None,
                        "stk_cnt_var": "-",
                        "delta_status": DELTA_UNKNOWN,
                        "prev_rcept_dt": None,
                        "history_basis": HISTORY_NO_PRIOR,
                        "first_entry_dt": first_entry or row["date"],
                    }
                )
            else:
                # 원보고(최초 보고) — 현재 보유분 자체가 신규 진입 증감이다.
                delta_rt = hold
                grew = delta_rt > 0
                streak = streak + 1 if grew else 0
                accum_count = max(1, streak) if grew else 0
                is_new_entry = hold >= 5.0
                score_input.update(
                    {
                        "prev_rcept_dt": None,
                        "prev_rcept_no": None,
                        "stk_rt_var": delta_rt,
                        "delta_status": DELTA_KNOWN,
                        "first_entry_dt": first_entry or row["date"],
                        "is_new_entry": is_new_entry,
                        "accum_count": accum_count,
                    }
                )
                analysis.update(
                    {
                        "score_input": score_input,
                        "stk_rt_var": delta_rt,
                        "delta_status": DELTA_KNOWN,
                        "first_entry_dt": first_entry or row["date"],
                        "accumulation_count": accum_count,
                        "history_basis": analysis.get("history_basis") or "FIRST_FILING",
                    }
                )
                _apply_evaluation(analysis, evaluate_signal_score(score_input))
            result[row["index"]] = ev.model_copy(
                update={"five_pct_analysis": analysis}
            )

    return result
