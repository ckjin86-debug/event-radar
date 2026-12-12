from datetime import date, datetime
from pathlib import Path

from event_radar.collectors.biotech_conferences import BiotechConferenceCollector


CONFERENCES = [
    {
        "slug": "jpm-2027",
        "name": "J.P. Morgan Healthcare Conference 2027 (45th)",
        "start": date(2027, 1, 11),
        "end": date(2027, 1, 14),
        "city": "San Francisco",
        "source_url": "https://www.jpmorgan.com/about-us/events-conferences/health-care-conference",
        "verified_at": "2026-12-13",
    },
    {
        "slug": "broken",
        "name": "출처 없는 학회",
        "start": date(2027, 5, 1),
        "end": date(2027, 5, 2),
        "source_url": "",
    },
    {
        "slug": "past",
        "name": "지난 학회",
        "start": date(2026, 10, 23),
        "end": date(2026, 10, 27),
        "source_url": "https://www.esmo.org/",
    },
]


def test_conference_collector_emits_confirmed_window_on_sector_proxy():
    events = BiotechConferenceCollector(conferences=CONFERENCES).collect(
        since=datetime(2026, 12, 13)
    )

    assert len(events) == 1
    event = events[0]
    assert event.event_type == "BIOTECH_CONFERENCE"
    assert event.primary_ticker == "XBI"
    assert event.event_date == date(2027, 1, 11)
    assert event.window_end == date(2027, 1, 14)
    assert event.status == "CONFIRMED"
    assert event.source_event_uid == "jpm-2027"
    assert "San Francisco" in event.event_name


def test_conference_config_entries_carry_a_source_url():
    collector = BiotechConferenceCollector(
        config_path=Path("config/biotech_conferences.yaml")
    )
    entries = collector._load()
    assert entries, "config/biotech_conferences.yaml 가 비어 있으면 안 됩니다"
    for entry in entries:
        assert entry["source_url"].startswith("https://"), entry
        assert entry["verified_at"], entry
        assert entry["start"] <= entry["end"], entry
