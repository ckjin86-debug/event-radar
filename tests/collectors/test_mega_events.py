from datetime import date, datetime
from pathlib import Path

from event_radar.collectors.mega_events import MegaEventCollector


EVENTS = [
    {
        "slug": "ces-2027",
        "name": "CES 2027 (라스베이거스)",
        "start": date(2027, 1, 6),
        "end": date(2027, 1, 9),
        "market": "US",
        "source_url": "https://www.ces.tech/",
        "verified_at": "2026-12-13",
        "tickers": [],
    },
    {
        "slug": "gtc-2027",
        "name": "NVIDIA GTC 2027 (산호세)",
        "start": date(2027, 3, 15),
        "end": date(2027, 3, 18),
        "market": "US",
        "source_url": "https://www.nvidia.com/gtc/",
        "tickers": [{"ticker": "NVDA", "company": "엔비디아"}],
    },
]


def test_market_wide_event_has_no_ticker_but_keeps_its_name():
    events = MegaEventCollector(events=[EVENTS[0]]).collect(since=datetime(2026, 12, 13))

    assert len(events) == 1
    event = events[0]
    assert event.primary_ticker == ""
    assert event.primary_company == "CES 2027 (라스베이거스)"
    assert event.event_type == "MEGA_EVENT"
    assert event.window_end == date(2027, 1, 9)
    assert event.status == "CONFIRMED"
    assert event.source_event_uid == "ces-2027"


def test_ticker_events_are_expanded_per_ticker():
    events = MegaEventCollector(events=[EVENTS[1]]).collect(since=datetime(2026, 12, 13))

    assert len(events) == 1
    event = events[0]
    assert event.primary_ticker == "NVDA"
    assert event.primary_company == "엔비디아"
    assert event.source_event_uid == "gtc-2027-NVDA"


def test_mega_events_config_entries_carry_a_source_url():
    entries = MegaEventCollector(config_path=Path("config/mega_events.yaml"))._load()
    assert entries, "config/mega_events.yaml 가 비어 있으면 안 됩니다"
    for entry in entries:
        assert entry["source_url"].startswith("https://"), entry
        assert entry["verified_at"], entry
