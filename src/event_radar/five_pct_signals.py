"""5% 공시 신호 등급 — `signal_class` 하드게이트 + `impact_score`.

The S1~S7 alpha score answers "how strong is this filing on the original
extension's scale". The radar needs a second, coarser answer: *is this
row worth showing at all*, and if so how high on the list. This module
implements the design's §3-2 contract:

- hard gates G1~G6 (passive/ETF filers, fund-issued 13Gs, CB/mechanical
  reasons, exits, no accumulation, missing prices) demote a row to
  ``EXIT`` or ``NOISE`` with an explicit ``noise_reason``;
- ``HIGH_IMPACT`` requires two or more independent strength conditions;
- ``impact_score`` (0~100) with a per-factor breakdown the app can show.

Pure and price-agnostic beyond the fields the analysis already carries —
it never fetches anything and never estimates a missing value.

Point-in-time (PIT) contract — every scored input must be knowable on the
disclosure date:

- the 평단 괴리 factor reads ``price_gap_pit_pct`` (average price vs the
  *filing-day* close, built by ``five_pct_pricing``). The display-only
  ``price_gap_pct`` (average vs the run-day close) is **never** scored:
  using it let a stock that fell after the filing earn a higher grade
  after the fact (2026-12-15 combo backtest: the leak flipped the
  HIGH_IMPACT/WATCH rank).
- the 과거 성과 factor reads ``prior_filings`` — the same reporter's
  (or same ticker+reporter's) *earlier* filings whose D+20 outcome was
  already realized **before** this filing date. The filing's own
  post-hoc ``backtest`` is never scored (it is still exported for
  display). No prior history → 0 points.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Optional

from event_radar.five_pct_rules import (
    analyze_report_reason,
    normalize_purpose,
    parse_numeric_share_count,
)

SIGNAL_CLASSES = ("HIGH_IMPACT", "WATCH", "EXIT", "NOISE")
ENTRY_TYPES = ("NEW_5PCT", "ADD", "HOLD", "REDUCE", "EXIT")

_PASSIVE_REPORTER_RE = re.compile(
    r"국민연금|공무원연금|사학연금|우정사업|예금보험|산업은행|중소기업은행|"
    r"BLACKROCK|VANGUARD|STATE\s*STREET|NORGES|GEODE|DIMENSIONAL|"
    r"EXCHANGE[- ]TRADED|INDEX\s*FUND|ETF|시장조성|마켓메이킹|MARKET\s*MAKER|"
    r"트레이딩\s*데스크",
    re.IGNORECASE,
)
_FUND_SUBJECT_RE = re.compile(
    r"(?<![A-Z])(ETF|FUND|TRUST|SPAC|REIT)(?![A-Z])|리츠|인덱스|펀드",
    re.IGNORECASE,
)

# 순매수 금액 하한: 설계 §3-2 G5의 대용치(시총·거래대금 데이터가 없는
# 행에서는 금액만 본다). 기준 미달이면 점수만 낮추고 탈락시키지 않는다.
_AMOUNT_TIERS = {
    "KR": (1_000_000_000, 500_000_000, 100_000_000),
    "US": (5_000_000, 1_000_000, 200_000),
}

_METHOD_LABELS = {
    "DISCLOSED_CHAINED": "누적 평단(5% 진입 이후)",
    "DISCLOSED_PERIOD": "이번 보고서 평단",
    "ITEM3_DERIVED": "13D Item 3 파생",
    "VWAP_ESTIMATE": "추정 VWAP",
}


def _num(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return None if value != value else float(value)
    return parse_numeric_share_count(value)


def _date(value: Any) -> Optional[date]:
    """Parse ``YYYY-MM-DD`` / ``YYYYMMDD`` / date / datetime; else None."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = re.sub(r"[^0-9]", "", str(value or ""))
    if len(text) != 8:
        return None
    try:
        return datetime.strptime(text, "%Y%m%d").date()
    except ValueError:
        return None


def prior_track_record(
    prior_filings: Optional[list[dict]],
    filing_date: Optional[date],
) -> dict:
    """직전 공시들의 D+20 성과 — 이 공시일 이전에 *실현된* 것만 (PIT).

    ``prior_filings`` rows carry ``rcept_dt`` (그 공시 접수일), ``d20`` (그
    공시 기준 D+20 수익) and ``d20_date`` (D+20이 실현된 거래일). A row is
    usable only when its own filing is earlier than ``filing_date`` **and**
    its D+20 outcome was already known by then; otherwise scoring it would
    be the same look-ahead leak this module forbids. Returns
    ``{"n": 0, "avg_d20": None}`` when no history qualifies.
    """
    if not prior_filings or filing_date is None:
        return {"n": 0, "avg_d20": None}
    samples: list[float] = []
    for row in prior_filings:
        if not isinstance(row, dict):
            continue
        prior_date = _date(row.get("rcept_dt"))
        realized = _date(row.get("d20_date"))
        d20 = _num(row.get("d20"))
        if d20 is None or prior_date is None or realized is None:
            continue
        if prior_date >= filing_date or realized >= filing_date:
            continue
        samples.append(d20)
    if not samples:
        return {"n": 0, "avg_d20": None}
    return {"n": len(samples), "avg_d20": round(sum(samples) / len(samples), 1)}


def avg_price_method(analysis: dict) -> Optional[str]:
    """Normalized average-price method of an analysis payload."""
    method = str(analysis.get("avg_price_method") or "").upper()
    if method in _METHOD_LABELS:
        return method
    source = str(analysis.get("price_source") or "").upper()
    if source.startswith("DISCLOSED_CHAINED"):
        return "DISCLOSED_CHAINED"
    if source.startswith("DISCLOSED"):
        return "DISCLOSED_PERIOD"
    if source.startswith("DERIVED") or "ITEM3" in source:
        return "ITEM3_DERIVED"
    if source.startswith("VWAP"):
        return "VWAP_ESTIMATE"
    if analysis.get("est_avg_price") is not None:
        return "VWAP_ESTIMATE"
    return None


def method_label(method: Optional[str]) -> Optional[str]:
    return _METHOD_LABELS.get(str(method or "").upper())


def _investor_points(investor_type: str) -> tuple[int, str]:
    return {
        "ACTIVIST": (15, "행동주의"),
        "VALUE": (12, "가치투자/구루"),
        "SUPER_ANT": (12, "슈퍼개미"),
        "PEF_SI": (8, "PEF/투자조합"),
    }.get(str(investor_type or "").upper(), (3, "일반법인"))


def _freshness_points(freshness: str) -> tuple[int, str]:
    return {
        "CURRENT": (10, "30일 이내"),
        "RECENT": (6, "90일 이내"),
        "AGING": (3, "180일 이내"),
    }.get(str(freshness or "").upper(), (0, "오래됨"))


def _gap_points(gap: Optional[float]) -> tuple[int, str]:
    if gap is None:
        return 0, "가격 없음"
    if gap <= -80 or gap >= 200:
        # 10배 이상 괴리는 매집 평단이 아니라 단위·권리변동(감자·분할) 신호다.
        return 5, f"평단 대비 {gap:+.1f}% (단위·권리변동 의심)"
    if gap <= -10:
        return 15, f"평단 대비 {gap:.1f}%"
    if gap <= -5:
        return 10, f"평단 대비 {gap:.1f}%"
    if gap < 0:
        return 5, f"평단 대비 {gap:.1f}%"
    if gap >= 10:
        return 0, f"평단 대비 +{gap:.1f}%"
    return 2, f"평단 대비 +{gap:.1f}%"


def _method_points(method: Optional[str]) -> tuple[int, str]:
    return {
        "DISCLOSED_CHAINED": (15, "원문 누적 단가"),
        "DISCLOSED_PERIOD": (12, "원문 이번 보고 단가"),
        "ITEM3_DERIVED": (10, "13D Item 3 파생"),
        "VWAP_ESTIMATE": (5, "VWAP 추정"),
    }.get(str(method or "").upper(), (0, "평단 없음"))


def _amount_points(net_amount: Optional[float], country: str) -> tuple[int, str]:
    if not net_amount or net_amount <= 0:
        return 0, "금액 미산출"
    tiers = _AMOUNT_TIERS.get(str(country or "KR").upper(), _AMOUNT_TIERS["KR"])
    if net_amount >= tiers[0]:
        return 8, f"순매수 약 {net_amount:,.0f}"
    if net_amount >= tiers[1]:
        return 5, f"순매수 약 {net_amount:,.0f}"
    if net_amount >= tiers[2]:
        return 3, f"순매수 약 {net_amount:,.0f}"
    return 1, f"순매수 약 {net_amount:,.0f}"


def classify_five_pct(
    analysis: dict,
    *,
    country: str = "KR",
    company: str = "",
    reporter: str = "",
    prior_filings: Optional[list[dict]] = None,
) -> dict:
    """Return ``signal_class``, ``impact_score`` and the gate evidence.

    ``prior_filings`` are the same reporter's earlier filings with their
    realized D+20 outcome (see ``prior_track_record``); they replace the
    filing's own post-hoc return as the 과거 성과 input.
    """
    analysis = analysis or {}
    score_input = analysis.get("score_input") or {}
    reporter = reporter or str(analysis.get("reporter") or score_input.get("rpror_nm") or "")
    company = company or str(score_input.get("corp_name") or "")

    hold_rt = _num(score_input.get("hold_stock_rt"))
    if hold_rt in (None, 0.0):
        hold_rt = _num(analysis.get("hold_stock_rt")) or hold_rt or 0.0
    diff = _num(score_input.get("stk_rt_var"))
    if diff is None:
        diff = _num(analysis.get("stk_rt_var"))
    cnt_delta = _num(score_input.get("stk_cnt_var"))
    if cnt_delta is None:
        cnt_delta = _num(analysis.get("stk_cnt_var"))
    net_shares = cnt_delta if cnt_delta is not None else None
    if net_shares is None and diff is not None and diff > 0 and hold_rt > 0:
        net_shares = None  # %p만으로 주식수를 만들지 않는다

    # 직전 보고 미확인(증감 미상) — 0주 변동과 엄밀히 구분한다.
    # 캐노니컬 시계열에서도 직전 보고를 못 찾은 정정 보고는 "변동 없음"이
    # 아니라 "변동을 모른다"이다. 이 상태를 0주로 단정하면 게이트가
    # '순매수 없음'으로 떨어뜨린다.
    delta_status = str(
        score_input.get("delta_status") or analysis.get("delta_status") or ""
    ).strip().upper()
    delta_unknown = delta_status == "UNKNOWN"
    if not delta_status and cnt_delta is None and (diff is None or diff == 0):
        # 2026-12-17 이전 캐노니컬 행(플래그 없음)도 같은 의미로 읽는다.
        basis = str(analysis.get("history_basis") or "").strip().upper()
        form_text = str(
            score_input.get("report_nm") or analysis.get("report_nm") or ""
        ).upper()
        if basis in {"NO_PRIOR", "DOCUMENT_ONLY"} or "/A" in form_text:
            delta_unknown = True

    investor_type = str(analysis.get("investor_type") or "").upper()
    investor_label = str(analysis.get("investor_class") or "")
    freshness = str(analysis.get("freshness") or "").upper()
    avg = _num(analysis.get("est_avg_price"))
    # PIT 기준가 — 공시일 종가. 없으면 가격 항목은 채점하지 않는다.
    disclosure_price = _num(analysis.get("disclosure_close"))
    if disclosure_price == 0.0:
        disclosure_price = None
    gap = _num(analysis.get("price_gap_pit_pct"))
    method = avg_price_method(analysis)

    net_amount = None
    if net_shares and net_shares > 0 and avg:
        net_amount = net_shares * avg

    # ---- purpose / accumulation facts ----------------------------------
    curr_purpose = normalize_purpose(
        analysis.get("purpose_current"), analysis.get("report_nm")
    )
    prev_raw = analysis.get("purpose_prev")
    prev_purpose = (
        normalize_purpose(prev_raw) if prev_raw and prev_raw != "-" else None
    )
    purpose_upgraded = bool(
        (prev_purpose is not None and curr_purpose["level"] > prev_purpose["level"])
        or (prev_purpose is None and curr_purpose["level"] >= 2
            and analysis.get("purpose_source") == "DOCUMENT")
    )
    try:
        accum_count = int(analysis.get("accumulation_count") or 0)
    except (TypeError, ValueError):
        accum_count = 0
    is_new_entry = bool(score_input.get("is_new_entry"))

    reason = analyze_report_reason(
        score_input.get("report_resn") or analysis.get("report_resn"),
        cnt_delta,
        diff,
    )

    no_buy = (not delta_unknown) and (
        (net_shares is not None and net_shares <= 0)
        or (net_shares is None and (diff is None or diff <= 0))
    )

    # ---- entry type ----------------------------------------------------
    if delta_unknown:
        # 증감 미상 — 매수·매도 어느 쪽으로도 단정하지 않는다(5% 미만은 이탈).
        entry_type = "EXIT" if hold_rt < 5.0 else "HOLD"
    elif hold_rt < 5.0 and (no_buy or (diff is not None and diff < 0)):
        entry_type = "EXIT"
    elif no_buy and diff is not None and diff < -0.3:
        entry_type = "EXIT"
    elif is_new_entry:
        entry_type = "NEW_5PCT"
    elif diff is not None and diff > 0:
        entry_type = "ADD"
    else:
        entry_type = "HOLD"

    # ---- hard gates ----------------------------------------------------
    signal_class = None
    noise_reason = None

    # 탈락 게이트 순서: 결측 → 패시브/ETF → CB·기계적 → 이탈 → 순매수 없음.
    # ETF·패시브가 5%를 이탈한 경우는 '경보'가 아니라 노이즈다.
    if hold_rt <= 0:
        # 보유비율을 원문에서 못 읽은 행(미국 13D/A 일부)은 이탈이 아니라 결측.
        signal_class, noise_reason = "NOISE", "보유비율 결측(원문 판독 실패)"
    elif investor_type == "PASSIVE" or _PASSIVE_REPORTER_RE.search(reporter):
        signal_class, noise_reason = "NOISE", "패시브/ETF·인덱스 운용사"
    elif _FUND_SUBJECT_RE.search(company):
        signal_class, noise_reason = "NOISE", "ETF/펀드 자체가 피보고 대상"
    elif (
        reason["is_mezzanine_or_cb"]
        or reason["is_mechanical_or_share_count_change_only"]
        or reason["is_internal_or_contract_only"]
    ):
        signal_class, noise_reason = "NOISE", (
            "CB/메자닌" if reason["is_mezzanine_or_cb"] else "기계적 변동·내부이체"
        )
    elif entry_type == "EXIT":
        signal_class = "EXIT"
        noise_reason = "5% 미만 이탈" if hold_rt < 5.0 else "순매도"
    elif delta_unknown:
        # 직전 보고를 찾지 못한 정정 보고 — '0주 변동'이 아니라 '증감 미상'이다.
        signal_class, noise_reason = "NOISE", "직전 보고 미확인(증감 미상)"
    elif no_buy:
        if hold_rt < 5.0:
            signal_class, noise_reason = "EXIT", "5% 미만"
        else:
            signal_class, noise_reason = "NOISE", "순매수 없음(0주 변동)"
    elif avg is None or disclosure_price is None:
        # G6 — price-less rows can never be HIGH_IMPACT.
        signal_class, noise_reason = "WATCH", "가격 데이터 없음(공시일 종가)"

    # 점수는 게이트와 독립으로 먼저 계산해 두고(등급 판정에 사용), 아래에서
    # 근거 breakdown과 함께 확정한다.
    _pre_investor, _ = _investor_points(investor_type)
    _pre_gap, _ = _gap_points(gap)
    _pre_method, _ = _method_points(method)
    _pre_fresh, _ = _freshness_points(freshness)
    _pre_entry = 15 if (is_new_entry or purpose_upgraded) else 12 if accum_count >= 2 else 8 if (diff or 0) > 0 else 0
    impact_score_raw = min(100, _pre_investor + _pre_entry + _pre_gap + _pre_method + _pre_fresh)

    # ---- strength conditions -------------------------------------------
    conditions: list[str] = []
    if is_new_entry:
        conditions.append("신규 5% 진입")
    if purpose_upgraded:
        conditions.append("목적 상향")
    if accum_count >= 2:
        conditions.append(f"{accum_count}연속 매집")
    tiers = _AMOUNT_TIERS.get(str(country or "KR").upper(), _AMOUNT_TIERS["KR"])
    # 설계 기준: 순매수 금액 ≥ 10억원 / $5M (시총 대비 0.5%의 대용치).
    if net_amount and net_amount >= tiers[0]:
        conditions.append("순매수 금액 기준 충족")
    if investor_type in {"ACTIVIST", "VALUE", "SUPER_ANT"}:
        conditions.append("검증된 주체")

    if signal_class is None:
        signal_class = (
            "HIGH_IMPACT" if len(conditions) >= 2 and impact_score_raw >= 50 else "WATCH"
        )

    # ---- impact score --------------------------------------------------
    investor_pts, investor_note = _investor_points(investor_type)
    if is_new_entry:
        entry_pts, entry_note = 15, "신규 5% 진입"
    elif purpose_upgraded:
        entry_pts, entry_note = 15, "목적 상향"
    elif accum_count >= 2:
        entry_pts, entry_note = 12, f"{accum_count}연속 매집"
    elif delta_unknown:
        entry_pts, entry_note = 0, "증감 미상(직전 보고 미확인)"
    elif diff is not None and diff > 0:
        entry_pts, entry_note = 8, "지분 추가"
    else:
        entry_pts, entry_note = 0, "추가 매집 없음"

    pct_pts = 0
    if diff is not None and diff > 0:
        pct_pts = min(12, int(round(diff * 4)))
    amount_pts, amount_note = _amount_points(net_amount, country)
    gap_pts, gap_note = _gap_points(gap)
    method_pts, method_note = _method_points(method)
    fresh_pts, fresh_note = _freshness_points(freshness)

    # 과거 성과 — 이 공시 자신의 사후 D+20(analysis["backtest"])은 쓰지 않는다.
    # 같은 보고자(동일 종목+보고자)의 '이 공시일 이전에 실현된' 공시들만 본다.
    filing_date = _date(score_input.get("rcept_dt")) or _date(analysis.get("rcept_dt"))
    track = prior_track_record(prior_filings, filing_date)
    backtest_pts = 0
    if track["n"] == 0:
        backtest_note = "직전 공시 실적 없음"
    else:
        backtest_pts = 10 if (track["avg_d20"] or 0) > 0 else 0
        backtest_note = f"직전 공시 {track['n']}건 D+20 평균 {track['avg_d20']:+.1f}%"

    breakdown = [
        {"factor": "주체", "points": investor_pts, "note": investor_note},
        {"factor": "진입 유형", "points": entry_pts, "note": entry_note},
        {"factor": "순매수 강도", "points": pct_pts + amount_pts,
         "note": (
             f"{diff:+.2f}%p · {amount_note}" if diff is not None
             else ("증감 미상(직전 보고 미확인)" if delta_unknown else amount_note)
         )},
        {"factor": "평단 괴리", "points": gap_pts, "note": gap_note},
        {"factor": "평단 신뢰도", "points": method_pts, "note": method_note},
        {"factor": "신선도", "points": fresh_pts, "note": fresh_note},
        {"factor": "과거 성과", "points": backtest_pts, "note": backtest_note},
    ]
    impact_score = max(0, min(100, sum(item["points"] for item in breakdown)))
    if signal_class in {"EXIT", "NOISE"}:
        impact_score = min(impact_score, 30)

    return {
        "signal_class": signal_class,
        "noise_reason": noise_reason,
        "impact_score": impact_score,
        "impact_breakdown": breakdown,
        "prior_track_record": track,
        "entry_type": entry_type,
        "conditions": conditions,
        "avg_price_method": method,
        "avg_price_method_label": method_label(method),
        "price_anomaly": gap is not None and (gap <= -80 or gap >= 200),
        "buy_flow": {
            "net_shares": int(net_shares) if net_shares is not None else None,
            "net_amount": int(net_amount) if net_amount is not None else None,
            "pct_change": diff,
        },
        "gate_notes": [
            note for note in (
                noise_reason,
                "시총·거래대금 하한 미검증(가격 데이터 없음)" if avg is None else None,
            ) if note
        ],
    }


def sort_key(row: dict) -> tuple:
    """High-impact first, then score, then recency-ish id."""
    order = {"HIGH_IMPACT": 0, "WATCH": 1, "EXIT": 2, "NOISE": 3}
    return (
        order.get(str(row.get("signal_class")), 9),
        -int(row.get("impact_score") or 0),
        str(row.get("event_id") or ""),
    )
