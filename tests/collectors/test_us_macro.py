from datetime import date, datetime

from event_radar.collectors.us_macro import UsMacroCalendarCollector


ROWS = [
    {
        "release_date": "2027-01-13",
        "series": "CPI",
        "event_name": "미국 소비자물가지수(CPI)",
        "reference_period": "2026년 12월",
        "release_time_et": "08:30",
        "source_url": "https://www.bls.gov/schedule/news_release/cpi.htm",
        "verified_at": "2026-12-13",
    },
    {
        "release_date": "2026-12-10",  # 과거
        "series": "CPI",
        "event_name": "미국 소비자물가지수(CPI)",
        "reference_period": "2026년 11월",
        "release_time_et": "08:30",
        "source_url": "https://www.bls.gov/schedule/news_release/cpi.htm",
        "verified_at": "2026-12-13",
    },
    {
        "release_date": "2027-02-05",
        "series": "EMP",
        "event_name": "미국 고용보고서(비농업 신규고용)",
        "reference_period": "2027년 1월",
        "release_time_et": "08:30",
        "source_url": "https://www.bls.gov/schedule/news_release/empsit.htm",
        "verified_at": "2026-12-13",
    },
    {
        "release_date": "2027-03-10",
        "series": "CPI",
        "event_name": "미국 소비자물가지수(CPI)",
        "reference_period": "2027년 2월",
        "release_time_et": "08:30",
        "source_url": "",  # 출처 없는 행은 버린다
    },
]


def test_macro_collector_emits_confirmed_future_releases_only():
    events = UsMacroCalendarCollector(records=ROWS).collect(since=datetime(2026, 12, 13))

    assert [event.event_date for event in events] == [date(2027, 1, 13), date(2027, 2, 5)]
    first = events[0]
    assert first.event_type == "MACRO_INDICATOR"
    assert first.status == "CONFIRMED"
    assert first.primary_company == "미국 CPI"
    assert first.event_name == "미국 CPI 발표 (2026년 12월분)"
    assert first.event_time_context == "INTRADAY"
    assert first.source_url.endswith("cpi.htm")
    assert first.source_event_uid == "CPI-2027-01-13"
    assert events[1].primary_company == "미국 고용보고서"


def test_macro_collector_keeps_rows_inside_the_horizon():
    events = UsMacroCalendarCollector(records=ROWS, horizon_days=40).collect(
        since=datetime(2026, 12, 13)
    )
    assert [event.event_date for event in events] == [date(2027, 1, 13)]


def test_macro_collector_ignores_entries_without_source_url():
    rows = [dict(ROWS[3])]
    events = UsMacroCalendarCollector(records=rows).collect(since=datetime(2026, 12, 13))
    assert events == []


def test_checked_in_calendar_has_evidence_for_every_row():
    from pathlib import Path

    collector = UsMacroCalendarCollector(
        calendar_path=Path("config/us_macro_calendar.csv")
    )
    rows = collector._load_rows()
    assert rows, "config/us_macro_calendar.csv 가 비어 있으면 안 됩니다"
    for item in rows:
        assert item["source_url"].startswith("https://www.bls.gov/"), item
        assert item["verified_at"], item
        assert date.fromisoformat(item["release_date"])
