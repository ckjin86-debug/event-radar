"""파이프라인 5.7 단계 — 미국 5% 정정 보고의 캐노니컬 시계열 매칭 배선 검증."""

from __future__ import annotations

from datetime import date, datetime

from event_radar.models import Event, RawEvent
from event_radar.pipeline import (
    PipelineConfig,
    load_canonical_events,
    run_pipeline,
    save_canonical_events,
)

PRIOR_ADSH = "0001493152-26-050478"
AMEND_ADSH = "0001493152-26-050999"


def _five_analysis(adsh: str, rcept_dt: str, hold_rt: float, hold_cnt: str,
                   *, amend: bool, delta_status: str) -> dict:
    report_nm = "SCHEDULE 13D/A (Active Ownership)" if amend else "SCHEDULE 13D (Active Ownership)"
    return {
        "score_input": {
            "market": "US",
            "rcept_no": adsh,
            "rcept_dt": rcept_dt,
            "prev_rcept_dt": None,
            "first_entry_dt": rcept_dt,
            "corp_code": "0001111111",
            "corp_name": "ACME CORP",
            "stock_code": "ACME",
            "rpror_nm": "ALPHA FUND LP",
            "hold_stock_cnt": hold_cnt,
            "stk_cnt_var": "-" if amend else hold_rt,
            "hold_stock_rt": hold_rt,
            "stk_rt_var": None if amend else hold_rt,
            "curr_purpose": "경영권 영향",
            "prev_purpose": "경영권 영향",
            "report_resn": "SCHEDULE 13D (amendment) — open market purchase",
            "report_nm": report_nm,
            "is_new_entry": False,
            "accum_count": 0,
            "est_avg_price": None,
            "price_source": None,
            "current_price": None,
            "ownership_freshness": "CURRENT",
            "delta_status": delta_status,
        },
        "alpha_score": 3,
        "score_breakdown": [],
        "factor_scores": {},
        "investor_class": "일반법인/기타",
        "investor_type": "GENERAL",
        "purpose_prev": "경영권 영향",
        "purpose_current": "경영권 영향",
        "purpose_current_normalized": "경영권 영향 (13D)",
        "accumulation_count": 0,
        "freshness": "CURRENT",
        "category": "PURPOSE",
        "categories": ["PURPOSE"],
        "first_entry_dt": rcept_dt,
        "hold_stock_rt": hold_rt,
        "stk_rt_var": None if amend else hold_rt,
        "stk_cnt_var": "-",
        "reporter": "ALPHA FUND LP",
        "delta_status": delta_status,
        "history_basis": "NO_PRIOR" if amend else "FIRST_FILING",
        "sec_form": {
            "efst_form": report_nm.split(" (")[0],
            "document_type": report_nm.split(" (")[0],
            "amendment_no": 1 if amend else 0,
            "date_of_event": rcept_dt,
        },
    }


class _MockSecCollector:
    source_name = "SEC_13DG"

    def collect(self, since: datetime) -> list[RawEvent]:
        return [
            RawEvent(
                source_name="SEC_13DG",
                source_kind="REGULATOR",
                source_event_uid=AMEND_ADSH,
                source_url=f"https://www.sec.gov/{AMEND_ADSH}",
                country="US",
                primary_ticker="ACME",
                primary_company="ACME CORP",
                event_type="5PCT_OWNERSHIP",
                event_name="ACME CORP SCHEDULE 13D/A (Active Ownership)",
                announced_at=datetime(2026, 12, 1),
                event_date=date(2026, 12, 1),
                evidence_text="SCHEDULE 13D/A (Active Ownership) · 직전 보고 미확인(증감 미상)",
                raw_payload={
                    "five_pct_analysis": _five_analysis(
                        AMEND_ADSH, "2026-12-01", 7.5, "1,150,000",
                        amend=True, delta_status="UNKNOWN",
                    )
                },
            )
        ]


def test_pipeline_restores_sec_delta_from_canonical_series(tmp_path):
    data_dir = tmp_path / "data"
    site_dir = tmp_path / "site"
    config_dir = tmp_path / "config"
    (data_dir / "canonical").mkdir(parents=True)
    (data_dir / "derived").mkdir(parents=True)
    (site_dir / "data").mkdir(parents=True)
    config_dir.mkdir(parents=True)

    prior = Event(
        event_id=f"US_SEC_13DG_{PRIOR_ADSH}",
        country="US",
        event_type="5PCT_OWNERSHIP",
        event_name="ACME CORP SCHEDULE 13D (Active Ownership)",
        primary_ticker="ACME",
        primary_company="ACME CORP",
        announced_at=datetime(2026, 10, 20),
        event_date=date(2026, 10, 20),
        source_kind="REGULATOR",
        source_name="SEC_13DG",
        source_url=f"https://www.sec.gov/{PRIOR_ADSH}",
        source_event_uid=PRIOR_ADSH,
        evidence_text="SCHEDULE 13D (Active Ownership)",
        ingest_mode="AUTO",
        first_seen_at=datetime(2026, 10, 21),
        last_seen_at=datetime(2026, 10, 21),
        five_pct_analysis=_five_analysis(
            PRIOR_ADSH, "2026-10-20", 5.6, "1,000,000",
            amend=False, delta_status="KNOWN",
        ),
    )
    save_canonical_events([prior], data_dir / "canonical" / "events.csv")

    cfg = PipelineConfig(data_dir=data_dir, site_dir=site_dir, config_dir=config_dir)
    report = run_pipeline(
        collectors=[_MockSecCollector()],
        config=cfg,
        now=datetime(2026, 12, 2, 10, 0),
        skip_price_fetch=True,
    )
    assert report.success is True

    saved = load_canonical_events(data_dir / "canonical" / "events.csv")
    by_uid = {ev.source_event_uid: ev for ev in saved}
    analysis = by_uid[AMEND_ADSH].five_pct_analysis
    score_input = analysis["score_input"]

    assert analysis["delta_status"] == "KNOWN"
    assert analysis["history_basis"] == "CANONICAL_SERIES"
    assert score_input["prev_rcept_dt"] == "2026-10-20"
    assert score_input["stk_rt_var"] == 1.9        # 7.5 - 5.6
    assert score_input["stk_cnt_var"] == "+150,000"
    assert score_input["first_entry_dt"] == "2026-10-20"
