"""임원·주요주주 소유보고 + 자기주식 공시 수집기 (mock 응답 기반).

Fixtures / 가짜 세션만 쓴다 — 네트워크·DART 키 없이 돌아야 한다.
핵심 계약:

- elestock 상세는 ``corp_code`` 로만 조회되므로 발견(list) → 상세 순서,
- 증가(INCREASE) 보고만 ``INSIDER_BUY`` 이벤트, 감소·미확인은 CSV 에만,
- 자기주식은 누적 CSV 로만(이벤트는 ``DartCollector`` 가 이미 만든다),
- 재실행은 ``rcept_no`` upsert 로 중복이 쌓이지 않는다,
- 실패(키 없음·HTTP 오류·DART status 오류·타임아웃)는 빈 목록 + 파이프라인 무중단.
"""

import csv
import json
from datetime import datetime
from pathlib import Path

from event_radar.collectors.base import CollectorRunLog
from event_radar.collectors.dart_insider import (
    DartInsiderCollector,
    classify_treasury_action,
)

NOW = datetime(2026, 12, 15, 9, 0, 0)


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


class FakeSession:
    """URL·파라미터로 응답을 고르는 가짜 세션. 호출 기록을 남긴다."""

    def __init__(self, list_payloads=None, elestock_payloads=None, status_code=200, raises=False):
        self.list_payloads = list_payloads or {}
        self.elestock_payloads = elestock_payloads or {}
        self.status_code = status_code
        self.raises = raises
        self.calls: list[dict] = []

    def get(self, url, params=None, timeout=None):
        params = params or {}
        self.calls.append({"url": url, "params": dict(params)})
        if self.raises:
            raise TimeoutError("read timed out")
        if "elestock" in url:
            payload = self.elestock_payloads.get(params.get("corp_code"), {"status": "013"})
            return FakeResponse(payload, self.status_code)
        detail = params.get("pblntf_detail_ty")
        payload = self.list_payloads.get(detail, {"status": "013"})
        return FakeResponse(payload, self.status_code)


def _list_row(corp_code, report_nm, rcept_no, rcept_dt, corp_name="테스트기업", stock_code="123456"):
    return {
        "corp_code": corp_code,
        "corp_name": corp_name,
        "stock_code": stock_code,
        "report_nm": report_nm,
        "rcept_no": rcept_no,
        "rcept_dt": rcept_dt,
        "flr_nm": "홍길동",
    }


def _elestock(corp_code, rows):
    return {
        "status": "000",
        "list": [
            {
                "rcept_no": rcept_no,
                "rcept_dt": rcept_dt,
                "corp_code": corp_code,
                "corp_name": "테스트기업",
                "repror": repror,
                "isu_exctv_rgist_at": registered,
                "isu_exctv_ofcps": position,
                "isu_main_shrholdr": "-",
                "sp_stock_lmp_cnt": "1,000,000",
                "sp_stock_lmp_irds_cnt": delta,
                "sp_stock_lmp_rate": "3.10",
                "sp_stock_lmp_irds_rate": rate_delta,
            }
            for rcept_no, rcept_dt, repror, registered, position, delta, rate_delta in rows
        ],
    }


def _collector(tmp_path, session, **kwargs) -> DartInsiderCollector:
    kwargs.setdefault("api_key", "test-key")
    kwargs.setdefault("derived_dir", tmp_path / "derived")
    kwargs.setdefault("request_pause", 0)
    return DartInsiderCollector(session=session, **kwargs)


def _read_csv(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def test_insider_increase_becomes_event_and_decrease_stays_in_csv(tmp_path):
    session = FakeSession(
        list_payloads={
            "D002": {
                "status": "000",
                "total_page": 1,
                "list": [
                    _list_row("00100001", "임원ㆍ주요주주특정증권등소유상황보고서", "20261212000011", "20261212"),
                ],
            }
        },
        elestock_payloads={
            "00100001": _elestock("00100001", [
                ("20261212000011", "2026-12-12", "홍길동", "등기임원", "대표이사", "+12,000", "+0.31"),
                ("20261210000009", "2026-12-10", "김철수", "비등기임원", "상무", "-5,000", "-0.12"),
                ("20261205000003", "2026-12-05", "이영희", "등기임원", "사외이사", "0", "0.00"),
            ])
        },
    )
    collector = _collector(tmp_path, session)

    events = collector.collect(since=NOW.replace(day=8))

    assert [event.event_type for event in events] == ["INSIDER_BUY"]
    event = events[0]
    assert event.source_name == "DART_INSIDER"
    assert event.primary_ticker == "123456"
    assert event.primary_company == "테스트기업"
    assert event.event_date.isoformat() == "2026-12-12"
    assert "홍길동" in event.event_name
    # 확인된 사실만 적는다 — 장내매수 단정 금지.
    assert "증감 +12,000주" in event.evidence_text
    assert "장내매수 여부는 원문 거래내역 확인 필요" in event.evidence_text
    assert event.raw_payload["direction"] == "INCREASE"

    rows = _read_csv(tmp_path / "derived" / "dart_insider_trades.csv")
    by_no = {row["rcept_no"]: row for row in rows}
    assert set(by_no) == {"20261212000011", "20261210000009", "20261205000003"}
    assert by_no["20261212000011"]["direction"] == "INCREASE"
    assert by_no["20261210000009"]["direction"] == "DECREASE"
    assert by_no["20261205000003"]["direction"] == "UNCHANGED"
    assert by_no["20261212000011"]["reporter"] == "홍길동"
    assert by_no["20261212000011"]["position"] == "대표이사"
    assert by_no["20261212000011"]["rate_after"] == "3.10"
    # 발견 창(30일) 밖의 오래된 상세도 회사 이력(180일) 안이면 누적된다.
    assert len(rows) == 3


def test_rerun_upserts_by_rcept_no_without_duplicates(tmp_path):
    list_payload = {
        "status": "000",
        "total_page": 1,
        "list": [_list_row("00100001", "임원ㆍ주요주주특정증권등소유상황보고서", "20261212000011", "20261212")],
    }
    elestock = _elestock("00100001", [
        ("20261212000011", "2026-12-12", "홍길동", "등기임원", "대표이사", "+12,000", "+0.31"),
    ])
    session = FakeSession(
        list_payloads={"D002": list_payload},
        elestock_payloads={"00100001": elestock},
    )
    _collector(tmp_path, session).collect(since=NOW.replace(day=8))
    _collector(tmp_path, session).collect(since=NOW.replace(day=8))

    rows = _read_csv(tmp_path / "derived" / "dart_insider_trades.csv")
    assert len(rows) == 1


def test_old_insider_rows_are_accumulated_but_not_emitted_as_events(tmp_path):
    session = FakeSession(
        list_payloads={
            "D002": {
                "status": "000",
                "list": [
                    _list_row("00100001", "임원ㆍ주요주주특정증권등소유상황보고서", "20261212000011", "20261212"),
                ],
            }
        },
        elestock_payloads={
            "00100001": _elestock("00100001", [
                ("20261212000011", "2026-12-12", "홍길동", "등기임원", "대표이사", "+12,000", "+0.31"),
                # 30일 이벤트 창 이전·180일 이력 안 — CSV 에만 남는다.
                ("20260901000001", "2026-09-01", "홍길동", "등기임원", "대표이사", "+3,000", "+0.08"),
            ])
        },
    )
    collector = _collector(tmp_path, session)

    events = collector.collect(since=NOW.replace(day=8))

    assert [event.raw_payload["rcept_no"] for event in events] == ["20261212000011"]
    rows = _read_csv(tmp_path / "derived" / "dart_insider_trades.csv")
    assert {row["rcept_no"] for row in rows} == {"20261212000011", "20260901000001"}


def test_elestock_failure_keeps_discovery_rows_without_guessing(tmp_path):
    session = FakeSession(
        list_payloads={
            "D002": {
                "status": "000",
                "list": [
                    _list_row("00100001", "임원ㆍ주요주주특정증권등소유상황보고서", "20261212000011", "20261212"),
                ],
            }
        },
        elestock_payloads={"00100001": {"status": "020", "message": "요청 제한 초과"}},
    )
    collector = _collector(tmp_path, session)

    events = collector.collect(since=NOW.replace(day=8))

    # 증감을 모르므로 이벤트는 만들지 않고, 0으로 채우지도 않는다.
    assert events == []
    rows = _read_csv(tmp_path / "derived" / "dart_insider_trades.csv")
    assert len(rows) == 1
    assert rows[0]["direction"] == "UNKNOWN"
    assert rows[0]["shares_delta"] == ""


def test_treasury_filings_are_accumulated_with_action(tmp_path):
    session = FakeSession(
        list_payloads={
            "E001": {
                "status": "000",
                "list": [
                    _list_row("00100002", "자기주식취득결정", "20261211000100", "20261211", "자사주기업", "654321"),
                ],
            },
            "B001": {
                "status": "000",
                "list": [
                    _list_row("00100002", "주요사항보고서(자기주식소각결정)", "20261210000099", "20261210", "자사주기업", "654321"),
                    _list_row("00100002", "주요사항보고서(자기주식처분결정)", "20261209000088", "20261209", "자사주기업", "654321"),
                    _list_row("00100002", "주요사항보고서(유상증자결정)", "20261209000077", "20261209", "자사주기업", "654321"),
                ],
            },
            "D002": {"status": "013"},
        },
    )
    collector = _collector(tmp_path, session)

    events = collector.collect(since=NOW.replace(day=8))

    # 자기주식 이벤트는 DartCollector 담당 — 여기서는 이벤트를 만들지 않는다.
    assert events == []
    rows = _read_csv(tmp_path / "derived" / "dart_treasury.csv")
    by_no = {row["rcept_no"]: row for row in rows}
    assert set(by_no) == {"20261211000100", "20261210000099", "20261209000088"}
    assert by_no["20261211000100"]["action"] == "ACQUISITION"
    assert by_no["20261210000099"]["action"] == "CANCELLATION"
    assert by_no["20261209000088"]["action"] == "DISPOSAL"
    assert by_no["20261210000099"]["stock_code"] == "654321"


def test_treasury_action_classification():
    assert classify_treasury_action("주요사항보고서(자기주식취득신탁계약체결결정)") == "TRUST_ACQUISITION"
    assert classify_treasury_action("주요사항보고서(자기주식취득신탁계약해지결정)") == "TRUST_TERMINATION"
    assert classify_treasury_action("주요사항보고서(자기주식소각결정)") == "CANCELLATION"
    assert classify_treasury_action("자기주식처분결정") == "DISPOSAL"
    assert classify_treasury_action("주요사항보고서(자기주식취득결정)") == "ACQUISITION"


def test_paging_walks_all_pages_up_to_the_cap(tmp_path):
    pages = {
        1: {"status": "000", "total_page": 2, "list": [
            _list_row("00100001", "임원ㆍ주요주주특정증권등소유상황보고서", "20261212000011", "20261212"),
        ]},
        2: {"status": "000", "total_page": 2, "list": [
            _list_row("00100003", "임원ㆍ주요주주특정증권등소유상황보고서", "20261211000010", "20261211"),
        ]},
    }

    class PagedSession(FakeSession):
        def get(self, url, params=None, timeout=None):
            params = params or {}
            self.calls.append({"url": url, "params": dict(params)})
            if "elestock" in url:
                return FakeResponse({"status": "013"})
            return FakeResponse(pages.get(int(params.get("page_no", 1)), {"status": "013"}))

    session = PagedSession()
    collector = _collector(tmp_path, session)
    rows, notes = collector._insider_rows(NOW.replace(day=1), NOW)

    assert notes["insider_discovered"] == 2
    assert {row["corp_code"] for row in rows} == {"00100001", "00100003"}
    list_calls = [call for call in session.calls if "list" in call["url"]]
    assert [int(call["params"]["page_no"]) for call in list_calls] == [1, 2]


def test_paging_stops_at_max_pages(tmp_path):
    class EndlessSession(FakeSession):
        def get(self, url, params=None, timeout=None):
            params = params or {}
            self.calls.append({"url": url, "params": dict(params)})
            if "elestock" in url:
                return FakeResponse({"status": "013"})
            return FakeResponse({
                "status": "000",
                "total_page": 99,
                "list": [_list_row("00100001", "임원ㆍ주요주주특정증권등소유상황보고서", "20261212000011", "20261212")],
            })

    session = EndlessSession()
    collector = _collector(tmp_path, session, max_pages=3)
    collector._insider_rows(NOW.replace(day=1), NOW)

    list_calls = [call for call in session.calls if "list" in call["url"]]
    assert len(list_calls) == 3


def test_empty_and_error_responses_are_graceful(tmp_path):
    # 013 = 조회 결과 없음(정상), 020 = 요청 제한, HTTP 500, 예외 — 모두 빈 결과.
    for session in (
        FakeSession(list_payloads={"D002": {"status": "013"}, "E001": {"status": "013"}, "B001": {"status": "013"}}),
        FakeSession(list_payloads={"D002": {"status": "020"}, "E001": {"status": "020"}, "B001": {"status": "020"}}),
        FakeSession(status_code=500),
        FakeSession(raises=True),
    ):
        events = _collector(tmp_path, session).collect(since=NOW.replace(day=8))
        assert events == []


def test_missing_api_key_makes_no_requests(tmp_path):
    session = FakeSession()
    collector = DartInsiderCollector(api_key="", session=session, derived_dir=tmp_path / "derived")

    assert collector.collect(since=NOW.replace(day=8)) == []
    assert session.calls == []


def test_collect_never_raises_and_logs_failure(tmp_path, monkeypatch):
    calls: list[CollectorRunLog] = []
    monkeypatch.setattr(
        "event_radar.collectors.dart_insider.log_collector_run",
        lambda run_log, path=None: calls.append(run_log),
    )

    class ExplodingSession:
        def get(self, *args, **kwargs):
            raise RuntimeError("boom")

    collector = _collector(tmp_path, ExplodingSession())
    monkeypatch.setattr(
        collector, "_insider_rows", lambda start, end: (_ for _ in ()).throw(RuntimeError("boom"))
    )

    assert collector.collect(since=NOW.replace(day=8)) == []
    assert calls and calls[-1].status == "FAILED"
    assert "boom" in calls[-1].error_message


def test_rcept_dt_is_normalized_to_iso_including_legacy_rows(tmp_path):
    derived = tmp_path / "derived"
    derived.mkdir(parents=True)
    (derived / "dart_insider_trades.csv").write_text(
        "rcept_no,rcept_dt,corp_code,corp_name,stock_code,reporter,position,registered,"
        "main_shareholder,shares_after,shares_delta,rate_after,rate_delta,direction,"
        "report_nm,source_url\n"
        "20261101000001,20261101,00999999,옛기업,111111,김옛,,\"\",\\\\,0,0,\"\",UNKNOWN,,\n",
        encoding="utf-8",
    )
    session = FakeSession(
        list_payloads={
            "D002": {
                "status": "000",
                "list": [
                    _list_row("00100001", "임원ㆍ주요주주특정증권등소유상황보고서", "20261212000011", "20261212"),
                ],
            }
        },
        elestock_payloads={"00100001": _elestock("00100001", [
            ("20261212000011", "2026-12-12", "홍길동", "등기임원", "대표이사", "+12,000", "+0.31"),
        ])},
    )

    _collector(tmp_path, session).collect(since=NOW.replace(day=8))

    rows = _read_csv(tmp_path / "derived" / "dart_insider_trades.csv")
    assert {row["rcept_no"]: row["rcept_dt"] for row in rows} == {
        "20261212000011": "2026-12-12",
        "20261101000001": "2026-11-01",
    }


def test_fixture_mode_runs_without_network(tmp_path):
    fixture = tmp_path / "insider_fixture.json"
    fixture.write_text(
        json.dumps({
            "list": {
                "D002": [_list_row("00100001", "임원ㆍ주요주주특정증권등소유상황보고서", "20261212000011", "20261212")],
                "E001": [_list_row("00100002", "자기주식취득결정", "20261211000100", "20261211", "자사주기업", "654321")],
            },
            "elestock": {
                "00100001": _elestock("00100001", [
                    ("20261212000011", "2026-12-12", "홍길동", "등기임원", "대표이사", "+12,000", "+0.31"),
                ]),
            },
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    events = DartInsiderCollector(
        fixture_path=fixture, derived_dir=tmp_path / "derived", request_pause=0
    ).collect(since=NOW.replace(day=8))

    assert [event.event_type for event in events] == ["INSIDER_BUY"]
    assert (tmp_path / "derived" / "dart_treasury.csv").exists()
    assert _read_csv(tmp_path / "derived" / "dart_treasury.csv")[0]["action"] == "ACQUISITION"


# ---------------------------------------------------------------------------
# 취득·처분 구분(원문 상세) 연동 — 2026-12-16 파싱 보강
# ---------------------------------------------------------------------------
def _single_increase_session():
    return FakeSession(
        list_payloads={
            "D002": {
                "status": "000",
                "list": [
                    _list_row("00100001", "임원ㆍ주요주주특정증권등소유상황보고서", "20261212000011", "20261212"),
                ],
            }
        },
        elestock_payloads={
            "00100001": _elestock("00100001", [
                ("20261212000011", "2026-12-12", "홍길동", "등기임원", "대표이사", "+12,000", "+0.31"),
            ])
        },
    )


def test_market_buy_detail_keeps_event_and_records_acq_type(tmp_path):
    calls: list[str] = []

    def fetcher(rcept_no):
        calls.append(rcept_no)
        return {"acq_type": "MARKET_BUY", "acq_reasons": "장내매수(+)",
                "doc_status": "PARSED", "market_buy_shares": 12000}

    collector = _collector(tmp_path, _single_increase_session(), detail_fetcher=fetcher)

    events = collector.collect(since=NOW.replace(day=8))

    assert calls == ["20261212000011"]
    assert [event.event_type for event in events] == ["INSIDER_BUY"]
    assert "MARKET_BUY" in events[0].evidence_text
    rows = _read_csv(tmp_path / "derived" / "dart_insider_trades.csv")
    assert rows[0]["acq_type"] == "MARKET_BUY"
    assert rows[0]["detail_status"] == "PARSED"


def test_option_exercise_detail_is_stored_but_not_emitted(tmp_path):
    collector = _collector(
        tmp_path,
        _single_increase_session(),
        detail_fetcher=lambda rcept_no: {
            "acq_type": "OPTION_EXERCISE", "acq_reasons": "스톡옵션행사(+)", "doc_status": "PARSED",
        },
    )

    events = collector.collect(since=NOW.replace(day=8))

    assert events == []
    rows = _read_csv(tmp_path / "derived" / "dart_insider_trades.csv")
    assert rows[0]["acq_type"] == "OPTION_EXERCISE"
    assert rows[0]["direction"] == "INCREASE"  # 원자료에는 그대로 남는다


def test_failed_detail_keeps_legacy_increase_event(tmp_path):
    def boom(rcept_no):
        raise TimeoutError("dart viewer timeout")

    collector = _collector(tmp_path, _single_increase_session(), detail_fetcher=boom)

    events = collector.collect(since=NOW.replace(day=8))

    assert [event.event_type for event in events] == ["INSIDER_BUY"]
    rows = _read_csv(tmp_path / "derived" / "dart_insider_trades.csv")
    assert rows[0]["detail_status"] == "FETCH_FAILED"
    assert rows[0]["acq_type"] == ""


def test_enrich_docs_false_skips_detail_fetch(tmp_path):
    calls: list[str] = []

    def fetcher(rcept_no):
        calls.append(rcept_no)
        return {"acq_type": "MARKET_BUY", "doc_status": "PARSED"}

    collector = _collector(
        tmp_path, _single_increase_session(), detail_fetcher=fetcher, enrich_docs=False
    )

    events = collector.collect(since=NOW.replace(day=8))

    assert calls == []
    assert [event.event_type for event in events] == ["INSIDER_BUY"]


def test_detail_budget_defers_the_rest(tmp_path):
    def fetcher(rcept_no):
        return {"acq_type": "MARKET_BUY", "doc_status": "PARSED"}

    collector = _collector(
        tmp_path, _single_increase_session(), detail_fetcher=fetcher, max_doc_details=0
    )
    events = collector.collect(since=NOW.replace(day=8))
    assert [event.event_type for event in events] == ["INSIDER_BUY"]
    rows = _read_csv(tmp_path / "derived" / "dart_insider_trades.csv")
    assert rows[0]["detail_status"] == ""
