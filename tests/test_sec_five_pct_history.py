"""미국 13D/13G: 문서 기준 정정 판정 + 보고자 이력 증감 (설계 §2-3, §3-3 ②)."""

import json
import re
from datetime import datetime
from pathlib import Path

from event_radar.collectors.sec_five_pct import SecFivePctCollector

FIXTURE_PATH = (
    Path(__file__).resolve().parent / "fixtures" / "sec" / "sample_five_pct.json"
)
SINCE = datetime(2026, 11, 1)
SVIA_ORIGINAL = "0001493152-26-050478"


def _fixture():
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def _collect(fixture, tmp_path):
    path = tmp_path / "sec_five_pct_history.json"
    path.write_text(json.dumps(fixture), encoding="utf-8")
    return SecFivePctCollector(fixture_path=path, request_interval=0).collect(SINCE)


def test_document_amendment_no_is_read():
    fixture = _fixture()
    collector = SecFivePctCollector(request_interval=0)
    xml = fixture["primary_docs"]["0001753926-26-002072"]
    detail = collector._parse_primary_doc(xml, form="SCHEDULE 13D/A")
    assert detail["amendment_no"] == 11
    assert detail["date_of_event"] == "2026-04-13"
    assert detail["submission_type"] == "SCHEDULE 13D/A"


def test_amendment_without_prior_filing_marks_delta_unknown():
    """7일 수집창에 직전 보고가 없으면 0주가 아니라 '증감 미상'으로 둔다."""
    fixture = _fixture()
    events = _collect(fixture, Path(__import__("tempfile").mkdtemp()))
    by_uid = {event.source_event_uid: event for event in events}
    analysis = by_uid["0001753926-26-002072"].raw_payload["five_pct_analysis"]
    assert analysis["history_basis"] == "NO_PRIOR"
    assert analysis["delta_status"] == "UNKNOWN"
    assert analysis["score_input"]["delta_status"] == "UNKNOWN"
    assert analysis["score_input"]["stk_rt_var"] is None  # 0.0으로 단정하지 않는다
    assert analysis["score_input"]["stk_cnt_var"] == "-"
    assert "증감 미상" in by_uid["0001753926-26-002072"].evidence_text


def test_second_filing_for_same_reporter_gets_real_delta(tmp_path):
    """같은 (발행사, 보고자)의 두 번째 보고 → 직전 대비 증감을 실제로 계산."""
    fixture = _fixture()
    original = fixture["primary_docs"][SVIA_ORIGINAL]
    amended = original.replace(
        "<percentOfClass>5.6</percentOfClass>", "<percentOfClass>7.5</percentOfClass>"
    ).replace(
        "<aggregateAmountOwned>4233069.00</aggregateAmountOwned>",
        "<aggregateAmountOwned>4633069.00</aggregateAmountOwned>",
    )
    amended = re.sub(
        r"(<submissionType>)[^<]*(</submissionType>)",
        r"\1SCHEDULE 13D/A\2",
        amended,
        count=1,
    )
    if "<amendmentNo>" not in amended:
        amended = amended.replace(
            "<submissionType>SCHEDULE 13D/A</submissionType>",
            "<submissionType>SCHEDULE 13D/A</submissionType><amendmentNo>1</amendmentNo>",
            1,
        )
    new_adsh = "0001493152-26-050999"
    fixture["primary_docs"][new_adsh] = amended
    new_hit = json.loads(json.dumps(next(
        hit for hit in fixture["efts"]["hits"]["hits"]
        if hit["_source"]["adsh"] == SVIA_ORIGINAL
    )))
    new_hit["_source"]["adsh"] = new_adsh
    new_hit["_source"]["file_date"] = "2026-11-30"
    new_hit["_source"]["form"] = "SCHEDULE 13D/A"
    fixture["efts"]["hits"]["hits"].append(new_hit)

    events = _collect(fixture, tmp_path)
    by_uid = {event.source_event_uid: event for event in events}
    analysis = by_uid[new_adsh].raw_payload["five_pct_analysis"]
    score_input = analysis["score_input"]

    assert analysis["history_basis"] == "REPORTER_WINDOW"
    assert score_input["prev_rcept_dt"] == "2026-11-06"
    assert score_input["stk_rt_var"] == 1.9  # 7.5 - 5.6
    assert score_input["stk_cnt_var"] == "+400,000"
    assert analysis["alpha_score"] != 0  # 순매수 신호가 실제로 살아난다
    assert analysis["factor_scores"]["s2_accumulation"] > 0


def test_efst_slash_a_is_not_trusted_without_document_support(tmp_path):
    """EFTS가 /A라고 해도 원문이 원보고면 신규 진입으로 채점한다."""
    fixture = _fixture()
    original = fixture["primary_docs"][SVIA_ORIGINAL]
    new_adsh = "0001493152-26-051111"
    fixture["primary_docs"][new_adsh] = original
    new_hit = json.loads(json.dumps(next(
        hit for hit in fixture["efts"]["hits"]["hits"]
        if hit["_source"]["adsh"] == SVIA_ORIGINAL
    )))
    new_hit["_source"]["adsh"] = new_adsh
    new_hit["_source"]["form"] = "SCHEDULE 13D/A"
    new_hit["_source"]["file_date"] = "2026-11-25"
    new_hit["_source"]["display_names"] = [
        "OTHERCO INC  (OTHR)  (CIK 0001111111)",
        "Noor Shain  (CIK 0002117818)",
    ]
    fixture["efts"]["hits"]["hits"].append(new_hit)

    events = _collect(fixture, tmp_path)
    by_uid = {event.source_event_uid: event for event in events}
    analysis = by_uid[new_adsh].raw_payload["five_pct_analysis"]
    assert analysis["score_input"]["is_new_entry"] is True
    assert analysis["sec_form"]["efst_form"] == "SCHEDULE 13D/A"
    assert analysis["sec_form"]["amendment_no"] == 0
