from datetime import date, datetime

from event_radar.collectors.clinical_trials import (
    ClinicalTrialsCollector,
    parse_precision_window,
)
from event_radar.models import RawEvent


class FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, studies, status_code=200):
        self.studies = studies
        self.status_code = status_code
        self.headers = {}
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))
        return FakeResponse(self.status_code, {"studies": self.studies})


def study(nct, phases, completion, sponsor="Eli Lilly and Company", status="RECRUITING"):
    return {
        "protocolSection": {
            "identificationModule": {"nctId": nct, "briefTitle": f"Study {nct}"},
            "statusModule": {
                "overallStatus": status,
                "primaryCompletionDateStruct": {"date": completion, "type": "ESTIMATED"},
            },
            "designModule": {"phases": phases},
            "sponsorCollaboratorsModule": {"leadSponsor": {"name": sponsor}},
            "conditionsModule": {"conditions": ["Obesity"]},
        }
    }


SPONSOR = {
    "query": "Eli Lilly",
    "ticker": "LLY",
    "company": "일라이 릴리",
    "market": "US",
    "phases": ["PHASE3"],
    "max_items": 2,
}


def test_parse_precision_window_full_date_is_exact():
    assert parse_precision_window("2027-06-19") == (
        date(2027, 6, 19), date(2027, 6, 19), date(2027, 6, 19), "EXACT_DATE"
    )


def test_parse_precision_window_month_and_year_windows():
    assert parse_precision_window("2027-02") == (
        date(2027, 2, 1), date(2027, 2, 1), date(2027, 2, 28), "MONTH"
    )
    assert parse_precision_window("2027") == (
        date(2027, 1, 1), date(2027, 1, 1), date(2027, 12, 31), "YEAR"
    )


def test_parse_precision_window_rejects_missing_or_malformed():
    assert parse_precision_window("") is None
    assert parse_precision_window("2027-13") is None
    assert parse_precision_window("soon") is None


def test_collector_maps_registered_completion_date_to_ticker():
    session = FakeSession([study("NCT00000001", ["PHASE3"], "2027-04-15")])
    collector = ClinicalTrialsCollector(sponsors=[SPONSOR], session=session)

    events = collector.collect(since=datetime(2026, 12, 13))

    assert len(events) == 1
    event = events[0]
    assert isinstance(event, RawEvent)
    assert event.event_type == "CLINICAL_MILESTONE"
    assert event.primary_ticker == "LLY"
    assert event.primary_company == "일라이 릴리"
    assert event.event_date == date(2027, 4, 15)
    assert event.date_precision == "EXACT_DATE"
    assert event.status == "EXPECTED"
    assert event.source_url == "https://clinicaltrials.gov/study/NCT00000001"
    assert event.source_event_uid == "NCT00000001"
    # 쿼리에는 기간과 활성 상태, 후원사가 들어가야 한다
    _, params = session.calls[0]
    assert "AREA[LeadSponsorName]Eli Lilly" in params["filter.advanced"]
    assert "RANGE[2026-12-13,2027-06-11]" in params["filter.advanced"]
    assert "AREA[OverallStatus](RECRUITING" in params["filter.advanced"]


def test_collector_drops_phases_outside_the_sponsor_policy():
    session = FakeSession([
        study("NCT00000002", ["PHASE1"], "2027-04-15"),
        study("NCT00000003", ["PHASE2"], "2027-05-01"),
        study("NCT00000004", ["PHASE3"], "2027-06-01"),
    ])
    events = ClinicalTrialsCollector(sponsors=[SPONSOR], session=session).collect(
        since=datetime(2026, 12, 13)
    )
    assert [event.source_event_uid for event in events] == ["NCT00000004"]


def test_collector_keeps_nearest_items_and_month_precision():
    session = FakeSession([
        study("NCT00000009", ["PHASE3"], "2027-06-01"),
        study("NCT00000008", ["PHASE3"], "2027-02"),
        study("NCT00000007", ["PHASE3"], "2027-03-01"),
    ])
    events = ClinicalTrialsCollector(sponsors=[SPONSOR], session=session).collect(
        since=datetime(2026, 12, 13)
    )
    assert [event.event_date for event in events] == [date(2027, 2, 1), date(2027, 3, 1)]
    assert events[0].date_precision == "MONTH"
    assert events[0].window_end == date(2027, 2, 28)


def test_collector_returns_empty_without_raising_on_http_error():
    session = FakeSession([], status_code=500)
    events = ClinicalTrialsCollector(sponsors=[SPONSOR], session=session).collect(
        since=datetime(2026, 12, 13)
    )
    assert events == []


def test_non_catalyst_studies_are_skipped():
    from event_radar.collectors.clinical_trials import is_catalyst_study

    assert is_catalyst_study("A Study of Orforglipron in Participants With Type 2 Diabetes")
    assert not is_catalyst_study("Continued Access Study for Participants")
    assert not is_catalyst_study("Roll Over StudY for Patients Who Have Completed")
    assert not is_catalyst_study("Long-term Safety and Efficacy of Efanesoctocog Alfa")
    assert not is_catalyst_study("Pharmacokinetic Similarity Between ABP 234 and EU-sourced")
    assert is_catalyst_study("A Study to Compare Efficacy, Pharmacokinetics, Phase 3 of CT-P51")


def test_collector_drops_extension_study_rows():
    session = FakeSession([
        study("NCT00000011", ["PHASE3"], "2027-04-15",
              sponsor="Pfizer"),
        study("NCT00000012", ["PHASE3"], "2027-04-20", sponsor="Pfizer"),
    ])
    # 제목만 바꿔서 하나는 연장 연구로 만든다
    session.studies[0]["protocolSection"]["identificationModule"]["briefTitle"] = (
        "Continued Access Study for Participants Deriving Benefit"
    )
    events = ClinicalTrialsCollector(sponsors=[SPONSOR], session=session).collect(
        since=datetime(2026, 12, 13)
    )
    assert [event.source_event_uid for event in events] == ["NCT00000012"]
