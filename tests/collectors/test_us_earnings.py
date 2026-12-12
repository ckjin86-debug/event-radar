from datetime import date, datetime

from event_radar.collectors.us_earnings import NasdaqEarningsCollector, parse_market_cap


class FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class FakeSession:
    """날짜별 응답을 돌려주는 가짜 세션."""

    def __init__(self, by_date, status_code=200):
        self.by_date = by_date
        self.status_code = status_code
        self.headers = {}
        self.requested = []

    def get(self, url, params=None, timeout=None):
        day = (params or {}).get("date")
        self.requested.append(day)
        if self.status_code != 200:
            return FakeResponse(self.status_code, None)
        rows = self.by_date.get(day)
        return FakeResponse(200, {"data": {"rows": rows} if rows is not None else None})


def row(symbol, name, market_cap, time_="time-not-supplied", quarter="Dec/2026"):
    return {
        "symbol": symbol,
        "name": name,
        "marketCap": market_cap,
        "time": time_,
        "fiscalQuarterEnding": quarter,
        "epsForecast": "$1.00",
    }


def test_parse_market_cap_reads_dollar_strings():
    assert parse_market_cap("$310,041,739,000") == 310_041_739_000.0
    assert parse_market_cap("N/A") is None
    assert parse_market_cap("") is None


def test_collector_keeps_large_caps_on_the_calendar_date():
    session = FakeSession({
        "2026-12-14": [
            row("MU", "Micron Technology, Inc.", "$250,000,000,000", "time-after-hours"),
            row("TINY", "Tiny Corp", "$1,000,000,000"),
        ]
    })
    collector = NasdaqEarningsCollector(horizon_days=1, session=session, sleep_seconds=0)
    events = collector.collect(since=datetime(2026, 12, 13))

    assert len(events) == 1
    event = events[0]
    assert event.primary_ticker == "MU"
    assert event.event_date == date(2026, 12, 14)
    assert event.event_type == "EARNINGS"
    assert event.status == "EXPECTED"
    assert event.event_time_context == "AFTERHOURS"
    assert event.source_event_uid == "MU-2026-12-14"
    assert "fiscal quarter ending Dec/2026" in event.evidence_text


def test_collector_caps_rows_per_day_by_market_cap():
    session = FakeSession({
        "2026-12-14": [
            row("AAA", "A", "$60,000,000,000"),
            row("BBB", "B", "$300,000,000,000"),
            row("CCC", "C", "$120,000,000,000"),
        ]
    })
    collector = NasdaqEarningsCollector(
        horizon_days=1, max_per_day=2, session=session, sleep_seconds=0
    )
    events = collector.collect(since=datetime(2026, 12, 13))
    assert [event.primary_ticker for event in events] == ["BBB", "CCC"]


def test_collector_skips_weekends_and_survives_empty_days():
    session = FakeSession({})
    collector = NasdaqEarningsCollector(horizon_days=4, session=session, sleep_seconds=0)
    events = collector.collect(since=datetime(2026, 12, 13))  # 일요일

    assert events == []
    # 12/13(일)~12/17(목) 중 평일만 요청(병렬 조회라 순서는 무관)
    assert sorted(session.requested) == [
        "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17"
    ]
