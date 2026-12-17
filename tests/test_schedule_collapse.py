"""2026-12-17 P1-1 — 일정 탭 같은 (종목, 날짜) 중복 접기."""

from datetime import date, datetime

from event_radar.models import Event, EventSecurity
from event_radar.radar_export import build_schedule_rows, collapse_schedule_rows

NOW = datetime(2026, 12, 17, 9, 0, 0)
TODAY = date(2026, 12, 17)


def _news(event_id: str, name: str, *, ticker: str, company: str,
          event_date: date) -> Event:
    return Event(
        event_id=event_id,
        country="KR",
        event_type="CONTRACT",
        event_name=name,
        primary_ticker=ticker,
        primary_company=company,
        announced_at=NOW,
        event_date=event_date,
        date_precision="EXACT_DATE",
        window_start=event_date,
        window_end=event_date,
        status="EXPECTED",
        source_kind="SECONDARY",
        source_name="NEWS_FUTURE",
        source_url=f"https://example.com/{event_id}",
        source_event_uid=event_id,
        evidence_text=(
            f"{company}, {event_date.year}년 {event_date.month}월 {event_date.day}일 "
            f"대규모 공급 계약 수주 예정이다."
        ),
        ingest_mode="AUTO",
        first_seen_at=NOW,
        last_seen_at=NOW,
    )


def _secs(events: list[Event]) -> dict[str, list[EventSecurity]]:
    return {
        ev.event_id: [EventSecurity(
            event_id=ev.event_id, ticker=ev.primary_ticker, relation_grade="A",
            relation_score=90, relation_type="DIRECT_MENTION",
            evidence_text="기사 본문 직접 언급",
        )]
        for ev in events
    }


def test_same_ticker_and_date_news_collapse_into_one_row():
    day = date(2026, 12, 17)
    events = [
        _news("a1", "대한항공 통합 출범 14행 1", ticker="003490", company="대한항공", event_date=day),
        _news("a2", "델타항공, 통합 대한항공 출범 축하", ticker="003490", company="대한항공", event_date=day),
        _news("a3", "[영상] 두 날개에서 하나로", ticker="003490", company="대한항공", event_date=day),
    ]
    rows = build_schedule_rows(events, _secs(events), TODAY, stats={})
    assert len(rows) == 1
    assert rows[0]["also_reported"] == 2
    assert rows[0]["event_id"] == "a3"  # 동률 impact → event_id 정렬로 대표 결정
    assert set(rows[0]["also_event_ids"]) == {"a1", "a2"}


def test_same_ticker_different_dates_stay_separate():
    events = [
        _news("b1", "대한항공 통합 출범", ticker="003490", company="대한항공",
              event_date=date(2026, 12, 17)),
        _news("b2", "대한항공 인사 발표", ticker="003490", company="대한항공",
              event_date=date(2027, 3, 17)),
    ]
    rows = build_schedule_rows(events, _secs(events), TODAY, stats={})
    assert len(rows) == 2
    assert all("also_reported" not in row for row in rows)


def test_different_companies_on_same_date_are_not_merged():
    rows = collapse_schedule_rows([
        {"event_id": "c1", "ticker": "", "company": "삼성전자", "window_start": "2026-12-24",
         "impact_score": 60, "actionable": True, "d_day": 7, "display_mode": "THIS_MONTH",
         "event_date": "2026-12-24"},
        {"event_id": "c2", "ticker": "", "company": "SK하이닉스", "window_start": "2026-12-24",
         "impact_score": 55, "actionable": True, "d_day": 7, "display_mode": "THIS_MONTH",
         "event_date": "2026-12-24"},
    ])
    assert len(rows) == 2


def test_rows_without_ticker_or_company_are_never_merged():
    rows = collapse_schedule_rows([
        {"event_id": "d1", "ticker": "", "company": "", "window_start": "2026-12-24",
         "impact_score": 40, "event_date": "2026-12-24"},
        {"event_id": "d2", "ticker": "", "company": "", "window_start": "2026-12-24",
         "impact_score": 30, "event_date": "2026-12-24"},
    ])
    assert len(rows) == 2


def test_collapse_keeps_highest_impact_as_representative_and_counts_stats():
    stats: dict = {}
    rows = collapse_schedule_rows([
        {"event_id": "e1", "ticker": "003490", "company": "대한항공", "window_start": "2026-12-17",
         "impact_score": 65, "event_date": "2026-12-17"},
        {"event_id": "e2", "ticker": "003490", "company": "대한항공", "window_start": "2026-12-17",
         "impact_score": 91, "event_date": "2026-12-17"},
    ], stats=stats)
    assert len(rows) == 1 and rows[0]["event_id"] == "e2"
    assert stats["collapsed_rows"] == 1
    assert stats["rows_before_collapse"] == 2
