from datetime import datetime, date
from pathlib import Path
import pytest
from event_radar.collectors.dart import DartCollector


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


def test_dart_collector_parses_fixtures():
    fixture_path = Path(__file__).parent.parent / "fixtures" / "dart" / "sample_disclosures.json"
    collector = DartCollector(fixture_path=fixture_path)

    events = collector.collect(since=datetime(2026, 11, 1))

    assert len(events) == 3

    # 1. 무상증자
    evt1 = [e for e in events if e.primary_ticker == "005930"][0]
    assert evt1.event_type == "BONUS_ISSUE"
    assert evt1.source_event_uid == "20261102000543"
    assert evt1.country == "KR"
    assert evt1.event_date == date(2026, 11, 20)
    assert evt1.status == "CONFIRMED"

    # 2. CB 전환청구로 실제 신주상장
    evt2 = [e for e in events if e.primary_ticker == "000660"][0]
    assert evt2.event_type == "CONVERTIBLE_LISTING"
    assert evt2.event_date == date(2026, 11, 18)

    # 3. 주식분할
    evt3 = [e for e in events if e.primary_ticker == "259960"][0]
    assert evt3.event_type == "STOCK_SPLIT"
    assert evt3.event_date == date(2026, 12, 5)


def test_dart_collector_excludes_generic_convertible_financing_disclosures(tmp_path):
    fixture = tmp_path / "convertibles.json"
    fixture.write_text(
        '''{
          "status": "000",
          "list": [
            {"corp_code":"00000001","corp_name":"A사","stock_code":"111111","report_nm":"전환사채권발행결정","rcept_no":"1","rcept_dt":"20261103","details":"운영자금 조달"},
            {"corp_code":"00000002","corp_name":"B사","stock_code":"222222","report_nm":"전환가액의조정","rcept_no":"2","rcept_dt":"20261103","details":"전환가액 조정"},
            {"corp_code":"00000003","corp_name":"C사","stock_code":"333333","report_nm":"자기전환사채만기전취득결정","rcept_no":"3","rcept_dt":"20261103","details":"만기 전 취득"},
            {"corp_code":"00000004","corp_name":"D사","stock_code":"444444","report_nm":"자기전환사채매도결정","rcept_no":"4","rcept_dt":"20261103","details":"매도 결정"},
            {"corp_code":"00000005","corp_name":"E사","stock_code":"555555","report_nm":"신주인수권부사채권발행결정","rcept_no":"5","rcept_dt":"20261103","details":"운영자금 조달"}
          ]
        }''',
        encoding="utf-8",
    )

    events = DartCollector(fixture_path=fixture).collect(since=datetime(2026, 11, 1))

    assert events == []


def test_dart_collector_keeps_explicit_convertible_new_share_listing(tmp_path):
    fixture = tmp_path / "convertible_listing.json"
    fixture.write_text(
        '''{
          "status": "000",
          "list": [
            {
              "corp_code":"00000001",
              "corp_name":"A사",
              "stock_code":"111111",
              "report_nm":"전환사채(CB)전환청구권행사(신주상장)",
              "rcept_no":"20261103000011",
              "rcept_dt":"20261103",
              "event_date":"2026-11-18",
              "details":"전환청구권 행사, 신주상장예정일: 2026-11-18"
            }
          ]
        }''',
        encoding="utf-8",
    )

    events = DartCollector(fixture_path=fixture).collect(since=datetime(2026, 11, 1))

    assert len(events) == 1
    assert events[0].event_type == "CONVERTIBLE_LISTING"
    assert events[0].event_date == date(2026, 11, 18)


def test_dart_collector_excludes_generic_rights_issue(monkeypatch):
    collector = DartCollector(api_key="TEST_KEY")

    list_payload = {
        "status": "000",
        "list": [
            {
                "corp_code": "00126380",
                "corp_name": "테스트기업",
                "stock_code": "123456",
                "report_nm": "주요사항보고서(유상증자결정)",
                "rcept_no": "20261103000001",
                "rcept_dt": "20261103",
            }
        ],
    }
    detail_payload = {
        "status": "000",
        "list": [
            {
                "rcept_no": "20261103000001",
                "corp_code": "00126380",
                "fdpp_fclt": "0",
                "fdpp_op": "10,000,000,000",
            }
        ],
    }

    def mock_get(url, *args, **kwargs):
        if "piicDecsn.json" in url:
            return FakeResponse(detail_payload)
        return FakeResponse(list_payload)

    monkeypatch.setattr(collector.session, "get", mock_get)

    events = collector.collect(since=datetime(2026, 11, 1))

    assert events == []


def test_dart_collector_keeps_facility_financing_rights_issue(monkeypatch):
    collector = DartCollector(api_key="TEST_KEY")

    list_payload = {
        "status": "000",
        "list": [
            {
                "corp_code": "00126380",
                "corp_name": "테스트기업",
                "stock_code": "123456",
                "report_nm": "주요사항보고서(유상증자결정)",
                "rcept_no": "20261103000002",
                "rcept_dt": "20261103",
            }
        ],
    }
    detail_payload = {
        "status": "000",
        "list": [
            {
                "rcept_no": "20261103000002",
                "corp_code": "00126380",
                "fdpp_fclt": "5,000,000,000",
                "fdpp_op": "0",
            }
        ],
    }

    def mock_get(url, *args, **kwargs):
        if "piicDecsn.json" in url:
            return FakeResponse(detail_payload)
        return FakeResponse(list_payload)

    monkeypatch.setattr(collector.session, "get", mock_get)

    events = collector.collect(since=datetime(2026, 11, 1))

    assert len(events) == 1
    assert events[0].event_type == "CAPEX_FINANCING"
    assert "시설자금" in events[0].evidence_text
    assert "5,000,000,000" in events[0].evidence_text


def test_dart_collector_graceful_on_api_error(monkeypatch):
    collector = DartCollector(api_key="INVALID_KEY")

    # Force network failure
    def mock_get(*args, **kwargs):
        raise ConnectionError("DART API unreachable")

    monkeypatch.setattr("requests.Session.get", mock_get)

    # Should not raise exception, return empty list gracefully and log failure
    events = collector.collect(since=datetime(2026, 11, 1))
    assert events == []


def test_dart_collector_maps_leading_material_disclosures(tmp_path):
    """수주·자사주 취득/소각·CB 콜옵션을 선행 재료 유형으로 잡는다."""

    fixture = tmp_path / "leading.json"
    fixture.write_text(
        '''{
          "status": "000",
          "list": [
            {"corp_code":"00000001","corp_name":"가사","stock_code":"111111","report_nm":"[기재정정]주요사항보고서(단일판매ㆍ공급계약체결)","rcept_no":"11","rcept_dt":"20261215","details":"계약금액 500억"},
            {"corp_code":"00000002","corp_name":"나사","stock_code":"222222","report_nm":"주요사항보고서(자기주식취득결정)","rcept_no":"12","rcept_dt":"20261215","details":""},
            {"corp_code":"00000003","corp_name":"다사","stock_code":"333333","report_nm":"주요사항보고서(자기주식소각결정)","rcept_no":"13","rcept_dt":"20261215","details":""},
            {"corp_code":"00000004","corp_name":"라사","stock_code":"444444","report_nm":"주요사항보고서(전환사채콜옵션행사)","rcept_no":"14","rcept_dt":"20261215","details":""},
            {"corp_code":"00000005","corp_name":"마사","stock_code":"555555","report_nm":"주요사항보고서(자기주식처분결정)","rcept_no":"15","rcept_dt":"20261215","details":""}
          ]
        }''',
        encoding="utf-8",
    )

    events = DartCollector(fixture_path=fixture).collect(since=datetime(2026, 12, 1))
    kinds = {event.primary_ticker: event.event_type for event in events}

    assert kinds["111111"] == "CONTRACT"
    assert kinds["222222"] == "SHARE_BUYBACK"
    assert kinds["333333"] == "SHARE_CANCELLATION"
    assert kinds["444444"] == "CB_CALL_OPTION"
    # 자기주식 처분은 물량 부담이라 선행 재료로 쓰지 않는다.
    assert "555555" not in kinds


def test_dart_collector_separates_treasury_result_reports(tmp_path):
    """자사주는 '취득결정'만 신호로 — 집행 후 '취득결과보고서'는 분리한다.

    2026-12-16 백테스트: 취득결정 D+20 중앙 +1.65% vs 취득결과보고 -0.89%.
    결과보고를 SHARE_BUYBACK 에 섞으면 신호가 희석되므로 이벤트로 올리지 않는다.
    """

    fixture = tmp_path / "treasury.json"
    fixture.write_text(
        '''{
          "status": "000",
          "list": [
            {"corp_code":"00000001","corp_name":"결정사","stock_code":"111111","report_nm":"주요사항보고서(자기주식취득결정)","rcept_no":"101","rcept_dt":"20261216","details":""},
            {"corp_code":"00000002","corp_name":"신탁결정사","stock_code":"222222","report_nm":"주요사항보고서(자기주식취득신탁계약체결결정)","rcept_no":"102","rcept_dt":"20261216","details":""},
            {"corp_code":"00000003","corp_name":"결과사","stock_code":"333333","report_nm":"자기주식취득결과보고서","rcept_no":"103","rcept_dt":"20261216","details":""},
            {"corp_code":"00000004","corp_name":"정정결과사","stock_code":"444444","report_nm":"[기재정정]자기주식취득결과보고서","rcept_no":"104","rcept_dt":"20261216","details":""},
            {"corp_code":"00000005","corp_name":"처분결과사","stock_code":"555555","report_nm":"자기주식처분결과보고서","rcept_no":"105","rcept_dt":"20261216","details":""},
            {"corp_code":"00000006","corp_name":"소각결정사","stock_code":"666666","report_nm":"주요사항보고서(자기주식소각결정)","rcept_no":"106","rcept_dt":"20261216","details":""}
          ]
        }''',
        encoding="utf-8",
    )

    events = DartCollector(fixture_path=fixture).collect(since=datetime(2026, 12, 1))
    kinds = {event.primary_ticker: event.event_type for event in events}

    # 취득결정·신탁계약체결결정·소각결정은 선행 재료로 남는다.
    assert kinds["111111"] == "SHARE_BUYBACK"
    assert kinds["222222"] == "SHARE_BUYBACK"
    assert kinds["666666"] == "SHARE_CANCELLATION"
    # 결과보고서(정정 포함)·처분결과보고서는 시그널에서 분리된다.
    assert "333333" not in kinds
    assert "444444" not in kinds
    assert "555555" not in kinds


def test_dart_collector_classifies_treasury_titles():
    """제목만으로 취득결정(신호)과 결과보고(비신호)를 가른다."""

    from event_radar.collectors.dart import is_treasury_result_report

    collector = DartCollector()

    assert collector._classify_event_type("주요사항보고서(자기주식취득결정)") == "SHARE_BUYBACK"
    assert collector._classify_event_type("자기주식취득신탁계약체결결정") == "SHARE_BUYBACK"
    assert collector._classify_event_type("자기주식취득결과보고서") is None
    assert collector._classify_event_type("[기재정정]자기주식취득결과보고서") is None
    assert collector._classify_event_type("자기주식취득신탁계약해지결과보고서") is None

    assert is_treasury_result_report("자기주식취득결과보고서") is True
    assert is_treasury_result_report("주요사항보고서(자기주식취득결정)") is False
    assert is_treasury_result_report("단일판매ㆍ공급계약체결") is False


def test_dart_collector_excludes_treasury_trust_terminations(tmp_path):
    """자사주 취득 신탁계약 '해지결정'은 매입 중단 — SHARE_BUYBACK 에서 제외한다.

    신탁계약체결결정·연장결정은 취득이 이어지므로 계속 SHARE_BUYBACK 이다.
    """

    fixture = tmp_path / "treasury_termination.json"
    fixture.write_text(
        '''{
          "status": "000",
          "list": [
            {"corp_code":"00000001","corp_name":"취득사","stock_code":"111111","report_nm":"주요사항보고서(자기주식취득결정)","rcept_no":"201","rcept_dt":"20261217","details":""},
            {"corp_code":"00000002","corp_name":"체결사","stock_code":"222222","report_nm":"주요사항보고서(자기주식취득신탁계약체결결정)","rcept_no":"202","rcept_dt":"20261217","details":""},
            {"corp_code":"00000003","corp_name":"해지사","stock_code":"333333","report_nm":"주요사항보고서(자기주식취득신탁계약해지결정)","rcept_no":"203","rcept_dt":"20261217","details":""},
            {"corp_code":"00000004","corp_name":"정정해지사","stock_code":"444444","report_nm":"[기재정정]주요사항보고서(자기주식취득신탁계약해지결정)","rcept_no":"204","rcept_dt":"20261217","details":""},
            {"corp_code":"00000005","corp_name":"연장사","stock_code":"555555","report_nm":"주요사항보고서(자기주식취득신탁계약연장결정)","rcept_no":"205","rcept_dt":"20261217","details":""},
            {"corp_code":"00000006","corp_name":"소각사","stock_code":"666666","report_nm":"주요사항보고서(자기주식소각결정)","rcept_no":"206","rcept_dt":"20261217","details":""}
          ]
        }''',
        encoding="utf-8",
    )

    events = DartCollector(fixture_path=fixture).collect(since=datetime(2026, 12, 1))
    kinds = {event.primary_ticker: event.event_type for event in events}

    # 취득결정·신탁계약체결결정·연장결정·소각결정은 그대로 남는다.
    assert kinds["111111"] == "SHARE_BUYBACK"
    assert kinds["222222"] == "SHARE_BUYBACK"
    assert kinds["555555"] == "SHARE_BUYBACK"
    assert kinds["666666"] == "SHARE_CANCELLATION"
    # 신탁계약 해지결정(정정 포함)은 매수 신호가 아니다.
    assert "333333" not in kinds
    assert "444444" not in kinds


def test_dart_collector_classifies_treasury_termination_titles():
    """제목만으로 신탁계약 해지(비신호)와 체결·연장(신호)을 가른다."""

    from event_radar.collectors.dart import (
        is_treasury_result_report,
        is_treasury_trust_termination,
    )

    collector = DartCollector()

    assert collector._classify_event_type("주요사항보고서(자기주식취득신탁계약해지결정)") is None
    assert collector._classify_event_type("[기재정정] 주요사항보고서(자기주식취득신탁계약해지결정)") is None
    assert collector._classify_event_type("자기주식취득신탁계약해지결정") is None
    assert collector._classify_event_type("주요사항보고서(자기주식취득신탁계약체결결정)") == "SHARE_BUYBACK"
    assert collector._classify_event_type("주요사항보고서(자기주식취득신탁계약연장결정)") == "SHARE_BUYBACK"
    assert collector._classify_event_type("주요사항보고서(자기주식취득결정)") == "SHARE_BUYBACK"

    assert is_treasury_trust_termination("주요사항보고서(자기주식취득신탁계약해지결정)") is True
    assert is_treasury_trust_termination("[기재정정]주요사항보고서(자기주식취득신탁계약해지결정)") is True
    assert is_treasury_trust_termination("주요사항보고서(자기주식취득신탁계약체결결정)") is False
    assert is_treasury_trust_termination("주요사항보고서(자기주식취득결정)") is False
    # 자사주 제목이 아니면 해지 단어가 있어도 자사주 신호 판정과 무관하다.
    assert is_treasury_trust_termination("임대차계약해지결정") is False
    # 결과보고 판정과는 별개 규칙이다.
    assert is_treasury_result_report("주요사항보고서(자기주식취득신탁계약해지결정)") is False
