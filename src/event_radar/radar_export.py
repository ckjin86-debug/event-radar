"""시장별 레이더 JSON — `site/data/radar/*.json`.

The existing site files keep their contracts (``events.json`` untouched,
``five_pct.json`` last 300). This module adds the market-split contract
from the 2026-12-09 design so the site and the Pickle mini-app can read
one source:

    radar/kr_five_pct.json   한국 5% 공시 (상한 없음, signal_class)
    radar/us_five_pct.json   미국 13D/13G
    radar/kr_schedule.json   한국 고영향 일정 (결속 규칙 통과분)
    radar/us_schedule.json   미국 고영향 일정
    radar/kr_overlap.json    5% 보유 ∩ 45일 내 촉매
    radar/us_overlap.json
    radar/meta.json          생성 시각·건수·필터 퍼널

Rows carry their evidence (``impact_breakdown``, ``date_binding``,
``subject_binding``, average-price method) and never an estimated value:
a missing price or date stays ``None``.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional

from event_radar.collectors.news_future import (
    evaluate_future_catalyst,
    is_news_digest,
    precision_policy,
)
from event_radar.five_pct_signals import classify_five_pct, sort_key
from event_radar.buyback_rules import judge_buyback, summarize as summarize_buyback
from event_radar.leading_catalyst import LeadingMaterial, leading_material, recent_disclosures
from event_radar.setup_features import SetupFeatures
from event_radar.models import Event, EventSecurity
from event_radar.price_plan import build_price_plan, load_config as load_plan_config
from event_radar.prices.sanity import sanitize_history

# 설계 §3-4(6) 촉매 가중.
CATALYST_WEIGHTS = {
    "CLINICAL_RESULT": 5.0,
    "CLINICAL_MILESTONE": 5.0,
    "APPROVAL": 5.0,
    "M_AND_A": 5.0,
    "CONTROL_DISPUTE": 5.0,
    "RIGHTS_ISSUE": 3.0,
    "CONVERTIBLE_LISTING": 3.0,
    "LOCKUP_EXPIRY": 3.0,
    "PRODUCT_LAUNCH": 3.0,
    "INDEX_INCLUSION": 3.0,
    "EARNINGS": 2.0,
    "POLICY": 2.0,
    "COURT_RULING": 2.0,
    "TENDER": 2.0,
    "ELECTION": 2.0,
    "CAPEX": 1.5,
    "CAPEX_FINANCING": 1.5,
    "CONTRACT": 1.5,
    "SHARE_BUYBACK": 4.0,
    "SHARE_CANCELLATION": 4.5,
    "CB_CALL_OPTION": 2.0,
    "PLANT_OPERATION": 1.5,
    "IPO_LISTING": 2.0,
    "BIOTECH_CONFERENCE": 3.0,
    "MEGA_EVENT": 3.0,
    "MACRO_INDICATOR": 2.0,
    "ENTERTAINMENT": 2.5,
    "GAME_RELEASE": 2.0,
}
NEGATIVE_CATALYSTS = {"RIGHTS_ISSUE", "CONVERTIBLE_LISTING", "LOCKUP_EXPIRY"}

RELATION_MULTIPLIER = {"A": 1.0, "B": 0.9, "THEME": 0.7, "PROXY": 0.7}
# 날짜 정밀도 — "연내", "내년 상반기" 같은 추정 일정은 고영향 목록에서 뒤로 밀린다
# (2026-12-14: 국내 일정 410건 중 253건이 M&A 뉴스, 그 상당수가 분기·연간 추정일).
PRECISION_MULTIPLIER = {
    "EXACT_DATE": 1.0,
    "WEEK": 1.0,
    "MONTH": 0.95,
    "QUARTER": 0.8,
    "HALF_YEAR": 0.7,
    "YEAR": 0.6,
}
# 선행 재료(수급) 조회 범위 — 네트워크/캐시 부담을 제한한다.
LEADING_DDAY_WINDOW = 45
LEADING_MAX_TICKERS = 80
OFFICIAL_SOURCES = {
    "FED_FOMC", "FDA_ADVISORY", "KIND_IPO", "DART", "GAMES_CALENDAR", "SEC_8K",
    # 2026-12-13: 개최일이 공식 페이지로 확정된 일정
    "US_MACRO", "BIOTECH_CONF", "MEGA_EVENT",
}
OVERLAP_HORIZON_DAYS = 45
# 관계등급이 없는 뉴스의 건설·수주·입찰성 일정은 일정매매 목록에서 뺀다
# (설계 §3-4(3): CONSTRUCTION_ORDER는 impact 0.3배, 목록 제외).
UNMAPPED_LOW_SIGNAL = {
    "CAPEX", "CONTRACT", "TENDER", "PLANT_OPERATION", "CAPEX_FINANCING",
}
PLAN_MARKETS = {"KR": "^KS11", "US": "^GSPC"}
PLAN_LOOKBACK_DAYS = 520
# 계산 범위 — 신호 게이트를 통과한 행만 계획을 만든다(효율 우선).
PLAN_SIGNAL_CLASSES = {"HIGH_IMPACT", "WATCH"}
# 저유동(20일 평균 거래대금 1억원 미만) 일정의 impact 상한 — 12-16 백테스트
# 유동성 필터를 화면 판단에 반영한다(추정값으로 점수를 만들지 않고 상한만 본다).
LOW_LIQUIDITY_IMPACT_CAP = 55

MAX_ACTIONABLE_ROWS = 140
MAX_MONTH_ROWS = 80
MAX_LONG_TERM_ROWS = 120

# 자사주 취득결정 트랙 — 2026-12-17 백테스트 §6.1. 최근 공시만 판정한다
# (진입 유효구간은 D+1~D+2이고, 오래된 공시에 '눌림 진입' 배지를 붙이면 오해).
BUYBACK_TRACK_EVENTS = {"SHARE_BUYBACK"}
BUYBACK_WINDOW_DAYS = 30
BUYBACK_MAX_EVENTS = 60
BUYBACK_LOOKBACK_DAYS = 520


def build_buyback_map(
    events: Iterable[Event],
    today: date,
    price_provider=None,
    *,
    window_days: int = BUYBACK_WINDOW_DAYS,
    max_events: int = BUYBACK_MAX_EVENTS,
    config: Optional[dict] = None,
) -> dict[str, dict]:
    """최근 자사주 취득결정 공시 → ``event_id: buyback plan``.

    판정은 공시일 종가 기준(``cutoff``)이고, 지표는 공시일까지만 본다(미래
    정보 누수 없음). 가격이 없으면 그 공시는 배지를 붙이지 않는다 — 추정값을
    만들지 않는다.
    """

    if price_provider is None:
        return {}
    candidates: list[tuple[str, str, date, str]] = []
    for ev in events:
        if str(getattr(ev, "event_type", "") or "").upper() not in BUYBACK_TRACK_EVENTS:
            continue
        if getattr(ev, "status", "") == "CANCELLED" or getattr(ev, "needs_review", False):
            continue
        filing = getattr(ev, "event_date", None)
        if filing is None:
            continue
        age = (today - filing).days
        if age < 0 or age > window_days:
            continue
        ticker = str(getattr(ev, "primary_ticker", "") or "").strip()
        if not ticker:
            continue
        candidates.append((ev.event_id, ticker, filing, str(getattr(ev, "country", "KR") or "KR")))
    candidates.sort(key=lambda item: item[2], reverse=True)
    result: dict[str, dict] = {}
    cache: dict[tuple[str, date, str], Optional[dict]] = {}
    for event_id, ticker, filing, market in candidates[:max_events]:
        key = (ticker, filing, market)
        if key not in cache:
            candles: list[dict] = []
            try:
                frame = price_provider.history(
                    ticker, filing - timedelta(days=BUYBACK_LOOKBACK_DAYS), today
                )
            except Exception:  # 한 종목 실패가 export 전체를 멈추지 않게
                frame = None
            if frame is not None and not getattr(frame, "empty", True):
                clean, _ = sanitize_history(frame)
                if not clean.empty:
                    candles = clean.to_dict("records")
            plan = judge_buyback(
                candles, cutoff=filing, today=today, config=config, market=market
            ) if candles else None
            cache[key] = plan.as_dict() if plan is not None else None
        payload = cache[key]
        if payload:
            result[event_id] = payload
    return result


def compact_buyback(payload: Optional[dict]) -> Optional[dict]:
    """목록·일정 행에 싣는 자사주 트랙 축약 — 목록 크기를 늘리지 않는다."""

    if not payload:
        return None
    return {
        "stage": payload.get("stage"),
        "label": payload.get("label"),
        "allowed": payload.get("allowed"),
        "ma20_gap_pct": payload.get("ma20_gap_pct"),
        "turnover_20d_median": payload.get("turnover_20d_median"),
        "liquidity": payload.get("liquidity"),
        "liquidity_label": payload.get("liquidity_label"),
        "stop": payload.get("stop"),
        "target_1": payload.get("target_1"),
        "target_2": payload.get("target_2"),
        "entry_late": payload.get("entry_late"),
        "supply": (payload.get("supply") or {}).get("role") if payload.get("supply") else None,
    }


def _num(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _compact_backtest(analysis: dict) -> Optional[dict]:
    backtest = analysis.get("backtest")
    if not isinstance(backtest, dict):
        return None
    latest = backtest.get("latest") or {}
    first = backtest.get("firstEntry") or {}
    compact = {
        "d5": first.get("d5", latest.get("d5")),
        "d20": first.get("d20", latest.get("d20")),
        "d60": first.get("d60", latest.get("d60")),
        "maxRunup": first.get("maxRunup", latest.get("maxRunup")),
        "mdd": first.get("mdd", latest.get("mdd")),
        "basis": "firstEntry" if first and not first.get("isSameAsLatest", True) else "latest",
    }
    if all(compact[key] is None for key in ("d5", "d20", "d60")):
        return None
    return compact


def _five_pct_history_key(ticker: str, reporter: str) -> tuple[str, str]:
    """(종목, 보고자) 키 — 보고자명 공백 차이만 정규화한다."""
    ticker_key = (ticker or "").strip().upper()
    reporter_key = re.sub(r"\s+", "", str(reporter or ""))
    return ticker_key, reporter_key


def build_five_pct_history(events: Iterable[Event]) -> dict[tuple[str, str], list[dict]]:
    """같은 (종목, 보고자)의 공시별 D+20 실적 인덱스 — PIT '직전 성과'용.

    Each entry is ``{rcept_dt, d20, d20_date, event_id}`` taken from that
    filing's own event study (``backtest.latest``, anchored at its receipt
    date). Whether a row may be scored for a *later* filing is decided in
    ``five_pct_signals.prior_track_record``: only outcomes realized before
    that filing date count, so no future information leaks into the grade.
    Filings without a realized D+20 simply contribute no sample.
    """
    history: dict[tuple[str, str], list[dict]] = {}
    for ev in events:
        if ev.event_type != "5PCT_OWNERSHIP" and ev.source_name not in {"DART_5PCT", "SEC_13DG"}:
            continue
        analysis = ev.five_pct_analysis or {}
        score_input = analysis.get("score_input") or {}
        backtest = analysis.get("backtest") or {}
        latest = backtest.get("latest") if isinstance(backtest, dict) else None
        if not isinstance(latest, dict):
            continue
        rcept_dt = score_input.get("rcept_dt") or latest.get("baseDate") or ev.event_date.isoformat()
        reporter = str(analysis.get("reporter") or score_input.get("rpror_nm") or "")
        ticker = (ev.primary_ticker or "").strip()
        row = {
            "event_id": ev.event_id,
            "rcept_dt": rcept_dt,
            "d20": latest.get("d20"),
            "d20_date": latest.get("d20Date"),
        }
        history.setdefault(_five_pct_history_key(ticker, reporter), []).append(row)
    return history


def build_five_pct_row(
    ev: Event,
    securities: list[EventSecurity],
    today: date,
    history: Optional[dict[tuple[str, str], list[dict]]] = None,
) -> dict:
    """One compact ``radar/*_five_pct`` row with its gate evidence."""
    analysis = ev.five_pct_analysis or {}
    score_input = analysis.get("score_input") or {}
    ticker = (ev.primary_ticker or "").strip()
    if not ticker and securities:
        ticker = (securities[0].ticker or "").strip()
    company = ev.primary_company
    reporter = str(analysis.get("reporter") or score_input.get("rpror_nm") or "")
    prior_filings = None
    if history is not None:
        prior_filings = [
            row for row in history.get(_five_pct_history_key(ticker, reporter), [])
            if row.get("event_id") != ev.event_id
        ]
    signal = classify_five_pct(
        analysis,
        country=ev.country,
        company=company,
        reporter=reporter,
        prior_filings=prior_filings,
    )

    # score_input이 채점 기준값이다. 일부 미국 행은 analysis 쪽에 0.0만 남아
    # 있어(결측) 그대로 쓰면 보유 0%로 보인다 — 결측이면 반대쪽을 본다.
    hold_rt = _num(score_input.get("hold_stock_rt"))
    if hold_rt in (None, 0.0):
        hold_rt = _num(analysis.get("hold_stock_rt")) or hold_rt
    rt_var = _num(score_input.get("stk_rt_var"))
    if rt_var is None:
        rt_var = _num(analysis.get("stk_rt_var"))
    cnt_var = score_input.get("stk_cnt_var") or analysis.get("stk_cnt_var")

    row = {
        "event_id": ev.event_id,
        "market": ev.country,
        "ticker": ticker,
        "company": company,
        "reporter": reporter,
        "investor_class": analysis.get("investor_class"),
        "signal_class": signal["signal_class"],
        "impact_score": signal["impact_score"],
        "impact_breakdown": signal["impact_breakdown"],
        "entry_type": signal["entry_type"],
        "conditions": signal["conditions"],
        "noise_reason": signal["noise_reason"],
        "gate_notes": signal["gate_notes"],
        "hold_rt": hold_rt,
        "rt_var": rt_var,
        "cnt_var": cnt_var,
        # 증감 상태 — KNOWN(실제 증감) / UNKNOWN(직전 보고 미확인·증감 미상).
        "delta_status": (
            score_input.get("delta_status") or analysis.get("delta_status")
        ),
        "prev_rcept_dt": (
            score_input.get("prev_rcept_dt") or analysis.get("prev_rcept_dt")
        ),
        "first_entry_dt": analysis.get("first_entry_dt") or score_input.get("first_entry_dt"),
        "avg_price": _num(analysis.get("est_avg_price")),
        "avg_price_method": signal["avg_price_method"],
        "avg_price_method_label": signal["avg_price_method_label"],
        "avg_price_shares": analysis.get("avg_price_shares"),
        "avg_price_window": analysis.get("avg_price_window"),
        "current_price": _num(analysis.get("current_price")),
        "price_asof": analysis.get("price_asof"),
        "price_gap_pct": _num(analysis.get("price_gap_pct")),
        # PIT(점수 기준) 가격 — 공시일 종가와 그 대비 괴리.
        "disclosure_close": _num(analysis.get("disclosure_close")),
        "disclosure_close_date": analysis.get("disclosure_close_date"),
        "price_gap_pit_pct": _num(analysis.get("price_gap_pit_pct")),
        "prior_track_record": signal.get("prior_track_record"),
        "price_source": analysis.get("price_source"),
        "price_anomaly": signal.get("price_anomaly", False),
        "net_shares": signal["buy_flow"]["net_shares"],
        "net_amount": signal["buy_flow"]["net_amount"],
        "alpha_score": analysis.get("alpha_score"),
        "categories": analysis.get("categories") or [],
        "event_date": ev.event_date.isoformat(),
        "d_day": (ev.event_date - today).days,
        "source_name": ev.source_name,
        "source_url": ev.source_url,
        "evidence": (ev.evidence_text or "")[:300],
    }
    backtest = _compact_backtest(analysis)
    if backtest:
        row["backtest"] = backtest
    # 공시 전 5거래일 눌림·저유동 배지 (파이프라인 5% enrichment 가 계산).
    if isinstance(analysis.get("setup"), dict):
        row["setup"] = analysis["setup"]
    if analysis.get("missing_fields"):
        row["missing_fields"] = analysis["missing_fields"]
    if analysis.get("sec_form"):
        row["sec_form"] = analysis["sec_form"]
    return row


_IMPLAUSIBLE_COMPANY_RE = re.compile(
    r"[\"'‘’“”·]|(?:다|했다|한다|밝혔다|나선다|찾는다|착용|베일|공개한다|선보인다)$"
    r"|(?:\d+(?:년|일|월|원|명|男|女))$|(?:요구|합의금|협회장)$"
)

# 종목이 붙지 않은 시장 전체형 일정은 증시·기업과 닿는 근거가 있을 때만 남긴다.
MARKET_WIDE_EVIDENCE_RE = re.compile(
    r"상장|주주|의결권|경영권|가처분|공정위|과징금|소송|법원|정부|규제|시행|"
    r"금융|증시|산업|입찰|공고|선정|선거|공시"
)


def _is_plausible_company(name: str) -> bool:
    """뉴스 제목이 회사명 자리에 들어온 행(상품·문장)을 걸러낸다."""
    name = (name or "").strip()
    if not name or len(name) > 25:
        return False
    if _IMPLAUSIBLE_COMPANY_RE.search(name):
        return False
    if name.count(" ") >= 3:
        return False
    return True


def _catalyst_impact(
    event_type: str,
    confidence: str,
    relation_grade: str,
    announced_at: date,
    today: date,
    precision: Optional[str] = None,
) -> tuple[int, list[dict]]:
    weight = CATALYST_WEIGHTS.get(event_type, 1.0)
    confidence_multiplier = 1.0 if confidence == "CONFIRMED" else 0.85
    relation_multiplier = RELATION_MULTIPLIER.get(relation_grade, 0.6)
    precision_multiplier = PRECISION_MULTIPLIER.get(str(precision or "").upper(), 1.0)
    age = max(0, (today - announced_at).days)
    freshness = 1.0 if age <= 3 else 0.9 if age <= 14 else 0.8 if age <= 30 else 0.7
    base = weight * 20
    score = round(
        base * confidence_multiplier * relation_multiplier * freshness * precision_multiplier
    )
    breakdown = [
        {"factor": "촉매 가중", "points": round(base, 1), "note": event_type},
        {"factor": "확정도", "points": round(base * (confidence_multiplier - 1), 1),
         "note": confidence},
        {"factor": "관계등급", "points": round(base * confidence_multiplier * (relation_multiplier - 1), 1),
         "note": relation_grade},
        {"factor": "신선도", "points": round(base * confidence_multiplier * relation_multiplier * (freshness - 1), 1),
         "note": f"발표 {age}일 전"},
    ]
    if precision_multiplier != 1.0:
        breakdown.append({
            "factor": "날짜 정밀도",
            "points": round(
                base * confidence_multiplier * relation_multiplier * freshness
                * (precision_multiplier - 1), 1
            ),
            "note": f"{precision} ×{precision_multiplier:g}",
        })
    if event_type in NEGATIVE_CATALYSTS:
        breakdown.append({"factor": "방향성", "points": -10, "note": "물량 부담(오버행)"})
        score -= 10
    return max(0, min(100, score)), breakdown


def _schedule_setup(leading: Optional[LeadingMaterial]) -> Optional[dict]:
    """일정 행의 셋업 근거 — 눌림/과열·거래대금·저유동 배지."""
    if leading is None or not leading.available:
        return None
    features = SetupFeatures(
        recent_runup=(leading.ret5 / 100 if leading.ret5 is not None else None),
        runup_basis="RAW",
        volume_trend=leading.turnover_ratio,
        turnover_20d=leading.turnover_20d,
        source="candles",
    )
    payload = features.as_dict()
    payload["low_liquidity"] = bool(leading.low_liquidity)
    return payload


def build_schedule_rows(
    events: Iterable[Event],
    securities_by_event: dict[str, list[EventSecurity]],
    today: date,
    known_companies: Optional[set[str]] = None,
    stats: Optional[dict] = None,
    leading_provider: Optional[Any] = None,
) -> list[dict]:
    """High-impact schedule rows for both markets (binding rules applied).

    ``leading_provider``(티커 → ``{"candles": [...], "recent": [...]}``)가
    있으면 수급·임박도·최근 공시 가점을 ``impact_score``에 더한다. 자료가 없는
    종목은 가점 없이 그대로 남긴다 — 추정값을 만들지 않는다.
    """
    rows: list[dict] = []
    stats = stats if stats is not None else {}
    leading_cache: dict[str, Optional[dict]] = {}

    def _leading(ticker: str, d_day: int, company: str = "") -> Optional[LeadingMaterial]:
        if not ticker or leading_provider is None:
            return None
        # 회사명↔티커 결속이 확인되지 않은 행은 수급 신호를 붙이지 않는다 —
        # 다른 종목의 거래대금을 이 종목 근거로 쓰는 것이 더 나쁘다.
        if ticker_matches_company(ticker, company) is False:
            stats["leading_skipped_ticker"] = stats.get("leading_skipped_ticker", 0) + 1
            return None
        if ticker not in leading_cache:
            try:
                leading_cache[ticker] = leading_provider(ticker)
            except Exception:  # 수급 조회 실패가 일정 목록을 멈추지 않게
                leading_cache[ticker] = None
        payload = leading_cache[ticker]
        if not payload:
            return None
        return leading_material(
            payload.get("candles"), d_day=d_day, recent_catalysts=payload.get("recent") or []
        )
    for ev in events:
        if ev.event_type == "5PCT_OWNERSHIP" or ev.source_name in {"DART_5PCT", "SEC_13DG"}:
            continue
        if ev.needs_review or ev.status == "CANCELLED":
            continue
        if ev.source_name == "NEWS_FUTURE" and is_news_digest(ev.event_name):
            continue
        secs = securities_by_event.get(ev.event_id) or []
        relation_grade = secs[0].relation_grade if secs else "UNMAPPED"
        ticker = (ev.primary_ticker or (secs[0].ticker if secs else "") or "").strip()
        if ticker.startswith("^"):
            # 지수 프록시는 종목이 아니다 (차트·찜 대상 아님).
            ticker = ""
        if ev.source_name == "NEWS_FUTURE" and ev.primary_company:
            # 뉴스 제목에서 뽑은 회사명으로 상장 티커를 다시 맞춘다
            # (예: '삼성전자' 기사가 다른 종목 코드로 붙은 경우 교정).
            mapped = load_company_ticker_map().get(ev.primary_company.strip())
            if mapped:
                ticker = mapped
        window_start = ev.window_start or ev.event_date
        window_end = ev.window_end or ev.event_date
        d_day = (window_start - today).days
        if window_end < today:
            continue
        # 시작일이 지났어도 창이 살아 있으면(예: '12월 중') 지난 일정이 아니라
        # 진행 중 일정이다. 표시 D-Day가 -14일처럼 뒤로 가면 정렬·필터가 깨진다.
        window_state = "UPCOMING"
        if d_day < 0:
            d_day = 0
            window_state = "IN_PROGRESS"

        if ev.source_name == "NEWS_FUTURE":
            if relation_grade not in {"A", "B"}:
                market_wide = ev.event_type in {"POLICY", "COURT_RULING", "TENDER", "ELECTION"}
                if market_wide and not MARKET_WIDE_EVIDENCE_RE.search(
                    f"{ev.event_name} {ev.evidence_text}"
                ):
                    market_wide = False
                if not market_wide and not re.fullmatch(r"\d{6}", ticker or ""):
                    # 종목이 붙지 않은 뉴스 일정은 매매 레이더의 대상이 아니다.
                    stats["skipped_no_ticker"] = stats.get("skipped_no_ticker", 0) + 1
                    continue
            if not _is_plausible_company(ev.primary_company):
                stats["skipped_implausible_subject"] = stats.get("skipped_implausible_subject", 0) + 1
                continue
            if relation_grade not in {"A", "B"} and ev.event_type in UNMAPPED_LOW_SIGNAL:
                stats["skipped_unmapped_low_signal"] = stats.get("skipped_unmapped_low_signal", 0) + 1
                continue
            verdict = evaluate_future_catalyst(
                ev.evidence_text or ev.event_name,
                ev.announced_at.date(),
                company=ev.primary_company,
                known_companies=known_companies,
            )
            stats["news_candidates"] = stats.get("news_candidates", 0) + 1
            if not verdict.get("ok"):
                stats["news_rejected"] = stats.get("news_rejected", 0) + 1
                reason = str(verdict.get("reason") or "결속 실패")
                stats.setdefault("reject_reasons", {})
                stats["reject_reasons"][reason] = stats["reject_reasons"].get(reason, 0) + 1
                continue
            event_type = verdict.get("event_type") or ev.event_type
            binding = verdict.get("date_binding")
            subject = verdict.get("subject_binding")
            precision = verdict.get("precision") or ev.date_precision
            confidence = verdict.get("confidence") or "EXPECTED"
        else:
            event_type = ev.event_type
            binding = {
                "predicate": "공식 일정",
                "span": window_start.isoformat(),
                "clause": (ev.evidence_text or "")[:200],
            }
            subject = {"company": ev.primary_company, "in_clause": True, "competing": []}
            precision = ev.date_precision
            confidence = "CONFIRMED" if ev.source_name in OFFICIAL_SOURCES else "EXPECTED"

        policy = precision_policy(precision)
        impact, impact_breakdown = _catalyst_impact(
            event_type, confidence, relation_grade, ev.announced_at.date(), today,
            precision=precision,
        )
        leading = _leading(ticker, d_day, ev.primary_company or "")
        if leading is not None and leading.points > 0:
            impact = max(0, min(100, impact + leading.points))
            impact_breakdown = list(impact_breakdown) + [{
                "factor": "선행 재료(수급·임박도)",
                "points": leading.points,
                "note": " · ".join(leading.signals[:3]) or "수급 신호",
            }]
            stats["leading_boosted"] = stats.get("leading_boosted", 0) + 1
        if leading is not None and leading.low_liquidity and impact > LOW_LIQUIDITY_IMPACT_CAP:
            # 저유동 종목은 체결·슬리피지가 나쁘다 — 같은 촉매라도 목록 상단을
            # 차지하지 않도록 impact 상한을 낮춘다.
            stats["low_liquidity_capped"] = stats.get("low_liquidity_capped", 0) + 1
            impact_breakdown = list(impact_breakdown) + [{
                "factor": "저유동 상한",
                "points": LOW_LIQUIDITY_IMPACT_CAP - impact,
                "note": (
                    f"20일 평균 거래대금 {(leading.turnover_20d or 0) / 1e8:.1f}억 · "
                    f"상한 {LOW_LIQUIDITY_IMPACT_CAP}"
                ),
            }]
            impact = LOW_LIQUIDITY_IMPACT_CAP
        rows.append({
            "event_id": ev.event_id,
            "market": ev.country,
            "ticker": ticker,
            "company": ev.primary_company,
            "ticker_verified": ticker_matches_company(ticker, ev.primary_company or ""),
            "catalyst_class": event_type,
            "event_name": ev.event_name[:160],
            "event_date": ev.event_date.isoformat(),
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "d_day": d_day,
            "window_state": window_state,
            "precision": precision,
            "actionable": policy["actionable"],
            "display_mode": policy["display_mode"],
            "impact_score": impact,
            "impact_breakdown": impact_breakdown,
            "confidence": confidence,
            "relation_grade": relation_grade,
            "date_binding": binding,
            "subject_binding": subject,
            "source_name": ev.source_name,
            "source_url": ev.source_url,
            "leading": leading.as_dict() if leading is not None else None,
            "setup": _schedule_setup(leading),
        })
    rows.sort(key=lambda row: (not row["actionable"], row["d_day"], -row["impact_score"]))
    rows = collapse_schedule_rows(rows, stats=stats)
    rows.sort(key=lambda row: (not row["actionable"], row["d_day"], -row["impact_score"]))
    return rows


def _schedule_group_key(row: dict) -> Optional[tuple[str, str, str]]:
    """같은 사건을 묶는 표시 계층 키 — (종목, 날짜).

    일정 탭의 중복은 같은 사건을 여러 매체가 다른 각도로 쓴 기사다
    (2026-12-17 실측: 일정 405행 중 161행이 같은 (종목, 날짜)). 제목 토큰
    유사도(news_dedupe)는 다른 각도 기사를 합치지 못하므로 표시 단계에서
    (종목, 날짜)로 붙는다. 종목이 없는 시장 전체형 일정은 회사명으로 묶고,
    둘 다 없으면 묶지 않는다(다른 사건을 합칠 수 없다).
    """
    date_key = str(row.get("window_start") or row.get("event_date") or "")
    if not date_key:
        return None
    ticker = str(row.get("ticker") or "").strip()
    if ticker:
        return "T", ticker, date_key
    company = re.sub(r"[^0-9A-Za-z가-힣]", "", str(row.get("company") or "")).lower()
    if len(company) >= 3:
        return "C", company, date_key
    return None


def collapse_schedule_rows(
    rows: list[dict],
    stats: Optional[dict] = None,
) -> list[dict]:
    """같은 (종목, 날짜) 일정을 대표 1행 + ``also_reported`` 로 접는다.

    대표는 그룹에서 ``impact_score`` 가 가장 높은 행(동률이면 근거가 많은
    ``leading``, 그다음 event_id)이다. 캐노니컬은 그대로 두고 표시 계층만
    접으므로 원문·출처은 ``also_event_ids`` 로 남는다.
    """
    groups: dict[tuple[str, str, str], list[dict]] = {}
    passthrough: list[dict] = []
    for row in rows:
        key = _schedule_group_key(row)
        if key is None:
            passthrough.append(row)
            continue
        groups.setdefault(key, []).append(row)

    collapsed: list[dict] = list(passthrough)
    merged_rows = 0
    for group in groups.values():
        representative = max(
            group,
            key=lambda item: (
                int(item.get("impact_score") or 0),
                1 if item.get("leading") else 0,
                str(item.get("event_id") or ""),
            ),
        )
        if len(group) > 1:
            merged_rows += len(group) - 1
            representative = dict(representative)
            representative["also_reported"] = len(group) - 1
            representative["also_event_ids"] = [
                item["event_id"] for item in group
                if item["event_id"] != representative["event_id"]
            ][:8]
        collapsed.append(representative)
    if stats is not None:
        stats["collapsed_rows"] = merged_rows
        stats["rows_before_collapse"] = len(rows)
    return collapsed


def build_overlap_rows(
    five_rows: list[dict],
    schedule_rows: list[dict],
    horizon_days: int = OVERLAP_HORIZON_DAYS,
) -> list[dict]:
    """5% HIGH_IMPACT/WATCH 종목 ∩ 같은 티커의 향후 촉매."""
    by_ticker: dict[str, list[dict]] = {}
    for row in schedule_rows:
        if not row.get("ticker"):
            continue
        if not (0 <= row["d_day"] <= horizon_days):
            continue
        by_ticker.setdefault(row["ticker"], []).append(row)

    overlaps: list[dict] = []
    for five in five_rows:
        if five.get("signal_class") not in {"HIGH_IMPACT", "WATCH"}:
            continue
        ticker = five.get("ticker")
        if not ticker:
            continue
        candidates = sorted(by_ticker.get(ticker, []), key=lambda row: row["d_day"])
        if not candidates:
            continue
        catalyst = candidates[0]
        five["next_catalyst"] = {
            "event_id": catalyst["event_id"],
            "event_type": catalyst["catalyst_class"],
            "d_day": catalyst["d_day"],
            "event_date": catalyst["window_start"],
            "impact_score": catalyst["impact_score"],
            "precision": catalyst.get("precision"),
            "confidence": catalyst["confidence"],
        }
        overlaps.append({
            "market": five.get("market"),
            "ticker": ticker,
            "company": five.get("company"),
            "five_event_id": five["event_id"],
            "schedule_event_id": catalyst["event_id"],
            "signal_class": five.get("signal_class"),
            "impact_score": five.get("impact_score"),
            "avg_price": five.get("avg_price"),
            "avg_price_method_label": five.get("avg_price_method_label"),
            "current_price": five.get("current_price"),
            "price_gap_pct": five.get("price_gap_pct"),
            "catalyst_class": catalyst["catalyst_class"],
            "catalyst_name": catalyst.get("event_name"),
            "catalyst_date": catalyst.get("window_start"),
            "catalyst_d_day": catalyst["d_day"],
            "catalyst_impact": catalyst["impact_score"],
            "catalyst_leading": catalyst.get("leading"),
            "catalyst_actionable": catalyst["actionable"],
            "catalyst_display_mode": catalyst["display_mode"],
            "confidence": catalyst["confidence"],
            "evidence": (catalyst.get("date_binding") or {}).get("clause") or "",
            "source_url": catalyst.get("source_url") or five.get("source_url"),
        })
        plan = _compact_plan(five.get("plan"))
        if plan:
            overlaps[-1]["plan"] = plan
    overlaps.sort(key=lambda row: (row["catalyst_d_day"], -int(row["impact_score"] or 0)))
    return overlaps


def _compact_plan(plan: Optional[dict]) -> Optional[dict]:
    """교집합 카드·상세가 쓰는 축약 계획."""

    if not plan:
        return None
    targets = {item.get("level"): item.get("price") for item in plan.get("targets") or []}
    rr = plan.get("rr") or {}
    return {
        "action": plan.get("action"),
        "setup": plan.get("setup"),
        "confidence": plan.get("confidence"),
        "entry_score": plan.get("entry_score"),
        "entries": [entry.get("price") for entry in plan.get("entries") or []],
        "avg_entry": plan.get("avg_entry"),
        "chase_limit": plan.get("chase_limit"),
        "soft_stop": plan.get("soft_stop"),
        "hard_stop": plan.get("hard_stop"),
        "t1": targets.get("T1"),
        "base": targets.get("BASE"),
        "rr_at_avg": rr.get("at_avg"),
        "rr_at_chase": rr.get("at_chase"),
        "pullback_limit": (plan.get("pullback") or {}).get("limit"),
        "pullback_gap_pct": (plan.get("pullback") or {}).get("gap_pct"),
        "pullback_rr": (plan.get("pullback") or {}).get("rr"),
        "pullback_basis": (plan.get("pullback") or {}).get("basis"),
        "hard_basis": plan.get("hard_basis"),
        "price_asof": plan.get("price_asof"),
        "holding": plan.get("holding"),
    }


def _build_leading_provider(events: list[Event], price_provider, today: date):
    """티커 → {"candles", "recent"} 조회 함수. 상한을 넘으면 조회하지 않는다.

    선행 재료(수급)는 네트워크/캐시 비용이 있으므로 가까운 일정(0~45일)이 있는
    티커만, 최대 ``LEADING_MAX_TICKERS``개까지 본다. 나머지는 가점 없음.
    """

    if price_provider is None:
        return None
    recent = recent_disclosures(events, today)
    near_tickers: list[str] = []
    seen: set[str] = set()
    for event in events:
        if event.event_type == "5PCT_OWNERSHIP" or event.source_name in {"DART_5PCT", "SEC_13DG"}:
            continue
        if event.needs_review or event.status == "CANCELLED":
            continue
        window_start = event.window_start or event.event_date
        if window_start is None:
            continue
        d_day = (window_start - today).days
        if not (0 <= d_day <= LEADING_DDAY_WINDOW):
            continue
        ticker = (event.primary_ticker or "").strip()
        if not ticker or ticker in seen or ticker.startswith("^"):
            continue
        seen.add(ticker)
        near_tickers.append(ticker)
    near_tickers = near_tickers[:LEADING_MAX_TICKERS]
    start = today - timedelta(days=420)
    cache: dict[str, Optional[dict]] = {}

    def lookup(ticker: str) -> Optional[dict]:
        if ticker not in cache:
            candles: list[dict] = []
            try:
                frame = price_provider.history(ticker, start, today)
            except Exception:
                frame = None
            if frame is not None and not getattr(frame, "empty", True):
                clean, _ = sanitize_history(frame)
                if not clean.empty:
                    candles = clean.to_dict("records")
            cache[ticker] = {"candles": candles, "recent": recent.get(ticker, [])}
        return cache[ticker]

    return lookup


def _load_benchmark(price_provider, market: str, today: date):
    ticker = PLAN_MARKETS.get(market)
    if not ticker or price_provider is None:
        return None
    try:
        frame = price_provider.history(ticker, today - timedelta(days=PLAN_LOOKBACK_DAYS), today)
    except Exception:
        return None
    if frame is None or getattr(frame, "empty", True):
        return None
    return frame


def attach_price_plans(
    rows: list[dict],
    market: str,
    *,
    price_provider=None,
    today: date,
    schedule_rows: Optional[list[dict]] = None,
    config: Optional[dict] = None,
) -> dict:
    """Attach ``plan`` to gated 5% rows; return the funnel for meta.

    Only ``HIGH_IMPACT``/``WATCH`` rows are planned — that is the whole
    efficiency point: a NOISE/EXIT filing never touches the price math.
    Missing or too-short price history is counted, never estimated.
    """

    stats: dict[str, Any] = {
        "gated_rows": len(rows),
        "tickers": 0,
        "computed": 0,
        "with_entries": 0,
        "actions": {},
        "skipped": {},
        "avg_entry_score": None,
    }
    if not rows:
        return stats
    if price_provider is None:
        stats["skipped"]["no_price_provider"] = len(rows)
        return stats

    config = config or load_plan_config()
    dday_by_ticker: dict[str, int] = {}
    for row in schedule_rows or []:
        ticker = row.get("ticker")
        d_day = row.get("d_day")
        if not ticker or d_day is None:
            continue
        if 0 <= int(d_day) <= 60:
            current = dday_by_ticker.get(ticker)
            if current is None or int(d_day) < current:
                dday_by_ticker[ticker] = int(d_day)

    benchmark = _load_benchmark(price_provider, market, today)
    start = today - timedelta(days=PLAN_LOOKBACK_DAYS)
    cache: dict[str, tuple[Optional[dict], Optional[str]]] = {}
    scores: list[int] = []

    for row in rows:
        ticker = (row.get("ticker") or "").strip()
        if not ticker:
            stats["skipped"]["no_ticker"] = stats["skipped"].get("no_ticker", 0) + 1
            continue
        if ticker not in cache:
            try:
                frame = price_provider.history(ticker, start, today)
            except Exception:
                frame = None
            if frame is None or getattr(frame, "empty", True):
                cache[ticker] = (None, "가격 데이터 없음")
            else:
                try:
                    result = build_price_plan(
                        frame,
                        ticker=ticker,
                        market=market,
                        as_of=today,
                        config=config,
                        benchmark=benchmark,
                        catalyst_d_day=dday_by_ticker.get(ticker),
                        avg_price=row.get("avg_price"),
                        avg_price_method=row.get("avg_price_method"),
                    )
                    cache[ticker] = (result.plan, result.reason)
                except Exception as exc:  # 한 종목 오류가 export 전체를 멈추지 않게
                    cache[ticker] = (None, f"계산 오류({type(exc).__name__})")
        plan, reason = cache[ticker]
        if plan:
            row["plan"] = plan
            stats["computed"] += 1
            stats["actions"][plan["action"]] = stats["actions"].get(plan["action"], 0) + 1
            if plan.get("entries"):
                stats["with_entries"] += 1
            score = plan.get("entry_score")
            if isinstance(score, (int, float)):
                scores.append(int(score))
        else:
            key = reason or "산출 불가"
            stats["skipped"][key] = stats["skipped"].get(key, 0) + 1
    stats["tickers"] = len(cache)
    stats["avg_entry_score"] = round(sum(scores) / len(scores), 1) if scores else None
    return stats


def _write(path: Path, payload: Any) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )


def export_radar_data(
    events: list[Event],
    event_securities: dict[str, list[EventSecurity]],
    output_dir: Path | str,
    now_iso: str,
    today: date,
    market_snapshots: Optional[dict] = None,
    schedule_events: Optional[list[Event]] = None,
    price_provider=None,
    plan_config: Optional[dict] = None,
    plan_policy: str = "gated",
    leading_enabled: bool = True,
    buyback_map: Optional[dict[str, dict]] = None,
) -> dict:
    """Write the market-split radar files and return their counts."""
    radar_dir = Path(output_dir) / "radar"
    radar_dir.mkdir(parents=True, exist_ok=True)

    known_companies = load_known_companies()
    if not known_companies:
        known_companies = {
            ev.primary_company for ev in events
            if ev.primary_company and len(ev.primary_company) >= 3
        }
    five_rows: list[dict] = []
    # PIT '직전 성과' 인덱스 — 모든 5% 공시를 먼저 모아야 한 공시의 이전
    # 공시 실적을 같은 실행에서 참조할 수 있다.
    five_history = build_five_pct_history(events)
    for ev in events:
        if ev.event_type != "5PCT_OWNERSHIP" and ev.source_name not in {"DART_5PCT", "SEC_13DG"}:
            continue
        five_rows.append(
            build_five_pct_row(
                ev,
                event_securities.get(ev.event_id, []),
                today,
                history=five_history,
            )
        )
    five_rows.sort(key=sort_key)

    schedule_stats: dict = {}
    leading_provider = _build_leading_provider(events, price_provider, today) if leading_enabled else None
    schedule_rows = build_schedule_rows(
        schedule_events if schedule_events is not None else events,
        event_securities, today, known_companies=known_companies,
        stats=schedule_stats,
        leading_provider=leading_provider,
    )
    # 자사주 트랙 판정 — 일정 행에도 같은 단계를 싣는다(오늘 접수된 자사주 공시는
    # 일정 탭 D-0 행으로도 나오기 때문).
    buyback_map = buyback_map or {}
    for row in schedule_rows:
        payload = compact_buyback(buyback_map.get(row.get("event_id")))
        if payload:
            row["buyback"] = payload

    meta: dict = {"generated_at": now_iso, "markets": {}}
    plan_cfg = plan_config or load_plan_config()
    for market in ("KR", "US"):
        market_five = [row for row in five_rows if row["market"] == market]
        market_schedule_all = [row for row in schedule_rows if row["market"] == market]
        market_schedule = limit_schedule_rows(market_schedule_all)
        plan_stats: dict = {}
        if plan_policy != "none":
            gated = [
                row for row in market_five
                if row["signal_class"] in PLAN_SIGNAL_CLASSES
            ]
            plan_stats = attach_price_plans(
                gated,
                market,
                price_provider=price_provider,
                today=today,
                schedule_rows=market_schedule_all,
                config=plan_cfg,
            )
        overlap = build_overlap_rows(market_five, market_schedule)
        main_rows = [row for row in market_five if row["signal_class"] in {"HIGH_IMPACT", "WATCH"}]
        exit_rows = [row for row in market_five if row["signal_class"] == "EXIT"]
        noise_rows = [
            {
                "event_id": row["event_id"],
                "ticker": row["ticker"],
                "company": row["company"],
                "reporter": row["reporter"],
                "noise_reason": row["noise_reason"],
                "event_date": row["event_date"],
            }
            for row in market_five
            if row["signal_class"] == "NOISE"
        ]
        prefix = "kr" if market == "KR" else "us"
        _write(radar_dir / f"{prefix}_five_pct.json", {
            "generated_at": now_iso,
            "market": market,
            "counts": {
                "total": len(market_five),
                "high_impact": sum(1 for row in market_five if row["signal_class"] == "HIGH_IMPACT"),
                "watch": sum(1 for row in market_five if row["signal_class"] == "WATCH"),
                "exit": len(exit_rows),
                "noise": len(noise_rows),
            },
            "rows": main_rows + exit_rows,
            "noise_summary": noise_rows[:300],
        })
        _write(radar_dir / f"{prefix}_schedule.json", {
            "generated_at": now_iso,
            "market": market,
            "counts": {
                "total": len(market_schedule),
                "candidates": len(market_schedule_all),
                "actionable": sum(1 for row in market_schedule if row["actionable"]),
                "month_window": sum(1 for row in market_schedule if row["display_mode"] == "THIS_MONTH"),
                "long_term": sum(1 for row in market_schedule if row["display_mode"] == "LONG_TERM"),
            },
            "rows": market_schedule,
        })
        _write(radar_dir / f"{prefix}_overlap.json", {
            "generated_at": now_iso,
            "market": market,
            "counts": {"total": len(overlap)},
            "rows": overlap,
        })
        meta["markets"][market] = {
            "five_pct": {                "total": len(market_five),
                "high_impact": sum(1 for row in market_five if row["signal_class"] == "HIGH_IMPACT"),
                "watch": sum(1 for row in market_five if row["signal_class"] == "WATCH"),
                "exit": len(exit_rows),
                "noise": len(noise_rows),
                "with_avg_price": sum(1 for row in market_five if row.get("avg_price")),
            },
            "schedule": {
                "total": len(market_schedule),
                "actionable": sum(1 for row in market_schedule if row["actionable"]),
                "by_catalyst": _count_by(market_schedule, "catalyst_class"),
            },
            "overlap": len(overlap),
            "plan": plan_stats,
            # 자사주 트랙 단계 분포 — 이 시장 일정 행에 붙은 판정만 센다.
            "buyback": summarize_buyback(
                row.get("buyback") for row in market_schedule_all if row.get("buyback")
            ),
        }
    meta["news_filter"] = schedule_stats
    meta["plan_policy"] = {
        "policy": plan_policy,
        "scope": sorted(PLAN_SIGNAL_CLASSES),
        "atr": f"ATR{plan_cfg['atr'].get('period')} {plan_cfg['atr'].get('method')}",
        "chase_min_rr": plan_cfg["chase_limit"].get("min_rr"),
        "holding": plan_cfg.get("holding"),
        "note": (
            "진입 2분할·Chase Limit·Soft/Hard Stop·T1/Base는 고정 수식이고, "
            "이벤트는 타이밍 근거일 뿐 가격 근거가 아닙니다. 관찰·계획 초안이며 "
            "펀덴멘털 판단은 bb-invest 단계의 몫입니다."
        ),
    }
    meta["disclaimer"] = (
        "관찰 우선순위 도구입니다. 매수·매도 추천이 아니며, 평단은 공시 원문 근거와 "
        "추정(VWAP)을 구분해 표시합니다."
    )
    _write(radar_dir / "meta.json", meta)
    return meta


def load_known_companies(path: Optional[Path | str] = None) -> set[str]:
    """상장사 명칭 사전 — 주체 결속에서 '다른 회사' 판별에 쓴다."""
    candidates = [Path(path)] if path else [
        Path("data/cache/listed_companies_kr.csv"),
        Path(__file__).resolve().parents[2] / "data/cache/listed_companies_kr.csv",
    ]
    for candidate in candidates:
        if not candidate.exists():
            continue
        names: set[str] = set()
        try:
            import csv
            with candidate.open(encoding="utf-8") as handle:
                for row in csv.DictReader(handle):
                    name = (row.get("company") or "").strip()
                    if len(name) >= 3 and " " not in name:
                        names.add(name)
        except OSError:
            continue
        if names:
            return names
    return set()


_COMPANY_TICKER_CACHE: Optional[dict[str, str]] = None


def load_company_ticker_map(path: Optional[Path | str] = None) -> dict[str, str]:
    """상장사명 → 티커. 뉴스 제목에서 뽑은 회사명의 티커 오결속을 바로잡는다."""
    global _COMPANY_TICKER_CACHE
    if _COMPANY_TICKER_CACHE is not None and path is None:
        return _COMPANY_TICKER_CACHE
    candidates = [Path(path)] if path else [
        Path("data/cache/listed_companies_kr.csv"),
        Path(__file__).resolve().parents[2] / "data/cache/listed_companies_kr.csv",
    ]
    mapping: dict[str, str] = {}
    for candidate in candidates:
        if not candidate.exists():
            continue
        try:
            import csv
            with candidate.open(encoding="utf-8") as handle:
                for row in csv.DictReader(handle):
                    name = (row.get("company") or "").strip()
                    ticker = (row.get("ticker") or "").strip()
                    if name and ticker and name not in mapping:
                        mapping[name] = ticker
        except OSError:
            continue
        if mapping:
            break
    if path is None:
        _COMPANY_TICKER_CACHE = mapping
    return mapping


def ticker_matches_company(ticker: str, company: str) -> Optional[bool]:
    """뉴스 회사명과 티커가 같은 회사를 가리키는지 확인.

    뉴스 제목에서 뽑은 주체명이 다른 종목 티커에 붙는 경우가 있다(2026-12-15
    실측: 'SK바이오팜' 일정 2건이 코오롱티슈진(950160)으로 결속되어 수급 신호가
    엉뚱한 종목 데이터를 썼다). 상장사 목록에 티커가 없으면 ``None``(판단 불가),
    있으면 이름 포함 관계로 본다.
    """

    ticker = (ticker or "").strip()
    company = (company or "").strip()
    if not ticker or not company:
        return None
    names = _company_names_by_ticker().get(ticker)
    if not names:
        return None
    return any(name in company or company in name for name in names)


_COMPANY_NAMES_CACHE: dict[str, list[str]] = {}


def _company_names_by_ticker() -> dict[str, list[str]]:
    """티커 → 상장사명 목록 (한 파일에서 한 번만 읽는다)."""

    if _COMPANY_NAMES_CACHE:
        return _COMPANY_NAMES_CACHE
    candidates = [
        Path("data/cache/listed_companies_kr.csv"),
        Path(__file__).resolve().parents[2] / "data/cache/listed_companies_kr.csv",
    ]
    mapping: dict[str, list[str]] = {}
    for candidate in candidates:
        if not candidate.exists():
            continue
        try:
            import csv
            with candidate.open(encoding="utf-8") as handle:
                for row in csv.DictReader(handle):
                    ticker = (row.get("ticker") or "").strip()
                    name = (row.get("company") or "").strip()
                    if ticker and name:
                        mapping.setdefault(ticker, []).append(name)
        except OSError:
            continue
        if mapping:
            break
    _COMPANY_NAMES_CACHE.update(mapping)
    return _COMPANY_NAMES_CACHE


def limit_schedule_rows(rows: list[dict]) -> list[dict]:
    """D-7 이내는 전부, 나머지는 점수 상위 N + 이번 달/장기 관찰 상한."""
    near = [row for row in rows if row["actionable"] and row["d_day"] <= 7]
    actionable = sorted(
        (row for row in rows if row["actionable"] and row["d_day"] > 7),
        key=lambda row: (-row["impact_score"], row["d_day"]),
    )[:MAX_ACTIONABLE_ROWS]
    month = sorted(
        (row for row in rows if row["display_mode"] == "THIS_MONTH"),
        key=lambda row: (-row["impact_score"], row["d_day"]),
    )[:MAX_MONTH_ROWS]
    long_term = sorted(
        (row for row in rows if row["display_mode"] == "LONG_TERM"),
        key=lambda row: (-row["impact_score"], row["d_day"]),
    )[:MAX_LONG_TERM_ROWS]
    seen: set[str] = set()
    kept: list[dict] = []
    for row in near + actionable + month + long_term:
        if row["event_id"] in seen:
            continue
        seen.add(row["event_id"])
        kept.append(row)
    kept.sort(key=lambda row: (not row["actionable"], row["d_day"], -row["impact_score"]))
    return kept


def _count_by(rows: list[dict], key: str) -> dict:
    counts: dict[str, int] = {}
    for row in rows:
        value = str(row.get(key) or "UNKNOWN")
        counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items(), key=lambda item: -item[1]))
