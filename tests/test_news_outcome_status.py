"""2026-12-17 P1-2 — 부정·종결 결과 뉴스는 예정 촉매가 아니다 (status=CANCELLED)."""

from datetime import date, datetime

from event_radar.collectors.news_future import (
    classify_news_status,
    negative_outcome_verdict,
)
from event_radar.export import export_site_data
from event_radar.models import Event, EventSecurity

NOW = datetime(2026, 12, 17, 9, 0, 0)


def _news_event(event_id: str, name: str, status: str = "CANCELLED", **overrides) -> Event:
    # 촉매 추출·날짜 결속을 통과하는 기사 본문 — 제목만 부정 결과로 바뀐 경우를 본다.
    evidence = (
        "태광산업은 2026년 12월 24일 케이조선 인수 절차를 마무리할 예정이다."
    )
    payload = dict(
        event_id=event_id,
        country="KR",
        event_type="M_AND_A",
        event_name=name,
        primary_ticker="011200",
        primary_company="태광산업",
        announced_at=NOW,
        event_date=date(2026, 12, 24),
        date_precision="EXACT_DATE",
        window_start=date(2026, 12, 24),
        window_end=date(2026, 12, 24),
        status=status,
        source_kind="SECONDARY",
        source_name="NEWS_FUTURE",
        source_url="https://example.com/news",
        source_event_uid=event_id,
        evidence_text=evidence,
        ingest_mode="AUTO",
        first_seen_at=NOW,
        last_seen_at=NOW,
    )
    payload.update(overrides)
    return Event(**payload)


def _sec(event_id: str, ticker: str = "011200", company: str = "태광산업") -> EventSecurity:
    return EventSecurity(
        event_id=event_id,
        ticker=ticker,
        relation_grade="A",
        relation_score=90,
        relation_type="DIRECT_MENTION",
        evidence_text="기사 본문 직접 언급",
        company_name=company,
    )


def test_terminated_deals_are_cancelled():
    assert classify_news_status("태광산업, 케이조선 인수 철회…새 주인 찾는다") == "CANCELLED"
    assert classify_news_status("코오롱티슈진, 임상 3상 실패에 하한가") == "CANCELLED"
    assert classify_news_status("A사, 3월 주총서 합병 안건 부결") == "CANCELLED"
    assert classify_news_status("B사, 내달 유상증자 철회 결정") == "CANCELLED"
    assert negative_outcome_verdict("태광산업, 케이조선 인수 철회") == "인수 철회"


def test_conditional_and_future_news_stay_expected():
    # "~가능성"/"~우려" 는 아직 일어나지 않은 일이다 — 촉매로 남긴다.
    assert classify_news_status("샘표, 합병 무산 가능성에 주가 출렁") == "EXPECTED"
    assert classify_news_status("J사, 임상 중단 위기") == "EXPECTED"
    assert classify_news_status("C사, 인수 철회하지 않기로") == "EXPECTED"
    assert classify_news_status("A사, 내달 신제품 출시 예정") == "EXPECTED"
    assert classify_news_status("E사, 1조원 수주 계약 체결") == "EXPECTED"


def test_export_drops_cancelled_news_from_public_lists(tmp_path):
    cancelled = _news_event("news-cancelled", "태광산업 케이조선 인수 철회")
    expected = _news_event(
        "news-expected", "태광산업 케이조선 인수 마무리", status="EXPECTED",
    )
    export_site_data(
        events=[cancelled, expected],
        revisions=[],
        event_securities={
            "news-cancelled": [_sec("news-cancelled")],
            "news-expected": [_sec("news-expected")],
        },
        event_scores={},
        event_returns_df=None,
        strategy_results={},
        backtest_summaries={},
        output_dir=tmp_path,
        collector_status={},
        now=NOW,
    )
    import json

    events = json.loads((tmp_path / "events.json").read_text(encoding="utf-8"))
    ids = {row["event_id"] for row in events}
    assert "news-expected" in ids
    assert "news-cancelled" not in ids

    schedule = json.loads((tmp_path / "radar" / "kr_schedule.json").read_text(encoding="utf-8"))
    schedule_ids = {row["event_id"] for row in schedule["rows"]}
    assert "news-cancelled" not in schedule_ids
