"""장기 백필 스크립트 — 목록 누적·문서 파싱 단계가 재실행 안전한지 (가짜 세션).

네트워크·DART 키 없이 돈다. 핵심 계약:
- 목록 백필은 rcept_no upsert 로 중복이 쌓이지 않는다,
- 문서 파싱은 증감·취득구분을 채우고 방향을 다시 계산한다,
- 원문을 못 받은 행은 detail_status='FETCH_FAILED' 로 남고 데이터는 보존된다,
- 예산(건수)을 넘으면 남은 행은 건드리지 않는다.
"""

import csv
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

import backfill_dart_history as bf  # noqa: E402
from event_radar.collectors.dart_insider import DartInsiderCollector, INSIDER_CSV_NAME  # noqa: E402


class FakeResponse:
    def __init__(self, payload, status_code=200, content: bytes = b""):
        self._payload = payload
        self.status_code = status_code
        self.content = content

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, payloads):
        self.payloads = payloads
        self.calls = []

    def get(self, url, params=None, timeout=None):
        params = params or {}
        self.calls.append({"url": url, "params": dict(params)})
        detail = params.get("pblntf_detail_ty")
        if detail:
            return FakeResponse(self.payloads.get(detail, {"status": "013", "list": [], "total_page": 1}))
        return FakeResponse({"status": "013"}, content=b"")


def _collector(tmp_path, session):
    return DartInsiderCollector(api_key="test-key", derived_dir=tmp_path / "derived",
                                session=session, request_pause=0)


def _rows(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def test_stage_list_accumulates_treasury_without_duplicates(tmp_path):
    payload = {
        "status": "000", "total_page": 1,
        "list": [
            {"rcept_no": "20250310000001", "rcept_dt": "20250310", "corp_code": "001",
             "corp_name": "테스트", "stock_code": "123456",
             "report_nm": "주요사항보고서(자기주식취득결정)", "flr_nm": "테스트"},
            {"rcept_no": "20250310000002", "rcept_dt": "20250310", "corp_code": "001",
             "corp_name": "테스트", "stock_code": "123456",
             "report_nm": "주주총회소집결의", "flr_nm": "테스트"},
        ],
    }
    session = FakeSession({"E001": payload, "B001": payload, "D002": {"status": "013", "list": []}})
    collector = _collector(tmp_path, session)
    state = {}

    bf.stage_list(collector, datetime(2025, 1, 1), datetime(2025, 7, 1), datetime(2025, 12, 31),
                  90, 5, True, False, state)
    bf.stage_list(collector, datetime(2025, 1, 1), datetime(2025, 7, 1), datetime(2025, 12, 31),
                  90, 5, True, False, state)

    rows = _rows(tmp_path / "derived" / "dart_treasury.csv")
    assert [r["rcept_no"] for r in rows] == ["20250310000001"]
    assert rows[0]["action"] == "ACQUISITION"
    assert state["list"]["windows"] == 5  # 2025-01-01~12-31 = 90일 창 5개


def test_stage_docs_fills_acq_type_and_direction(tmp_path, monkeypatch):
    derived = tmp_path / "derived"
    derived.mkdir(parents=True)
    with (derived / INSIDER_CSV_NAME).open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["rcept_no", "rcept_dt", "corp_code", "corp_name",
                                                    "stock_code", "reporter", "position", "registered",
                                                    "main_shareholder", "shares_after", "shares_delta",
                                                    "rate_after", "rate_delta", "direction", "acq_type",
                                                    "acq_reason", "detail_status", "report_nm", "source_url"])
        writer.writeheader()
        writer.writerow({"rcept_no": "20260101000001", "rcept_dt": "2026-01-01", "corp_code": "001",
                         "corp_name": "테스트", "stock_code": "123456", "reporter": "홍길동",
                         "direction": "UNKNOWN", "detail_status": ""})
        writer.writerow({"rcept_no": "20260101000002", "rcept_dt": "2026-01-01", "corp_code": "001",
                         "corp_name": "테스트", "stock_code": "123456", "reporter": "김철수",
                         "direction": "UNKNOWN", "detail_status": ""})

    def fake_detail(rcept_no, timeout=10):
        if rcept_no.endswith("1"):
            return {"doc_status": "PARSED", "acq_type": "MARKET_BUY", "acq_reasons": "장내매수(+)",
                    "rows": [{"delta": 1500}, {"delta": 500}]}
        return {"doc_status": "FETCH_FAILED", "acq_type": "", "acq_reasons": "", "rows": []}

    monkeypatch.setattr(bf, "fetch_insider_detail", fake_detail)
    collector = _collector(tmp_path, FakeSession({}))
    state = {}

    stats = bf.stage_docs(collector, state, max_docs=10, max_seconds=30)

    assert stats["parsed"] == 1 and stats["failed"] == 1
    rows = {r["rcept_no"]: r for r in _rows(derived / INSIDER_CSV_NAME)}
    assert rows["20260101000001"]["acq_type"] == "MARKET_BUY"
    assert rows["20260101000001"]["shares_delta"] == "2000"
    assert rows["20260101000001"]["direction"] == "INCREASE"
    assert rows["20260101000002"]["detail_status"] == "FETCH_FAILED"
    assert rows["20260101000002"]["direction"] == "UNKNOWN"


def test_stage_docs_respects_budget(tmp_path, monkeypatch):
    derived = tmp_path / "derived"
    derived.mkdir(parents=True)
    fields = ["rcept_no", "rcept_dt", "corp_code", "corp_name", "stock_code", "reporter",
              "position", "registered", "main_shareholder", "shares_after", "shares_delta",
              "rate_after", "rate_delta", "direction", "acq_type", "acq_reason",
              "detail_status", "report_nm", "source_url"]
    with (derived / INSIDER_CSV_NAME).open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for i in range(5):
            writer.writerow({"rcept_no": f"2026010100000{i}", "stock_code": "123456",
                             "direction": "INCREASE", "detail_status": ""})

    calls = []

    def fake_detail(rcept_no, timeout=10):
        calls.append(rcept_no)
        return {"doc_status": "PARSED", "acq_type": "MARKET_BUY", "acq_reasons": "장내매수(+)",
                "rows": [{"delta": 100}]}

    monkeypatch.setattr(bf, "fetch_insider_detail", fake_detail)
    collector = _collector(tmp_path, FakeSession({}))
    stats = bf.stage_docs(collector, {}, max_docs=2, max_seconds=30)

    assert len(calls) == 2
    assert stats["skipped_budget"] == 3
    rows = _rows(derived / INSIDER_CSV_NAME)
    assert sum(1 for r in rows if not r["detail_status"]) == 3
