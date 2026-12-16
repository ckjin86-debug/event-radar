"""임원 소유보고 원문 세부변동내역 파서 — 취득·처분 구분.

실물 표(롯데관광개발 2026-12-16, 보고사유 "기타(-)")와 같은 구조의 합성 표로
장내매수/스톡옵션/증여 구분과 요약표 오탐 방지를 검증한다.
"""

from pathlib import Path

from event_radar.collectors.insider_detail import (
    classify_acq_reason,
    parse_insider_detail_html,
)

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "dart_insider_detail_lotte_20261216000466.html"


def _insider_table(rows: str) -> str:
    """임원 보고서 세부변동내역 표 (9열) 합성."""
    return f"""
    <table border="1">
    <thead>
      <tr><th rowspan="2">보고사유</th><th rowspan="2">변동일*</th><th rowspan="2">특정증권등의<br>종류</th>
          <th colspan="3">소 유 주 식 수 (주)</th><th rowspan="2">취득/처분<br>단가(원)**</th>
          <th rowspan="2">비 고</th><th rowspan="2">거래계획<br>보고일자</th></tr>
      <tr><th>변동전</th><th>증감</th><th>변동후</th></tr>
    </thead>
    <tbody>{rows}</tbody>
    </table>
    """


def _row(reason, date, kind, before, delta, after, price="-", note="-"):
    return (
        f"<tr><td>{reason}</td><td>{date}</td><td>{kind}</td>"
        f"<td>{before}</td><td>{delta}</td><td>{after}</td>"
        f"<td>{price}</td><td>{note}</td><td>-</td></tr>"
    )


def _summary_table() -> str:
    """가. 소유 특정증권등의 수 및 소유비율 요약표 — 세부변동내역이 아니다."""
    return """
    <table border="1">
    <tr><th></th><th>보고서 작성 기준일</th><th>특정증권등</th><th>주권</th></tr>
    <tr><td>직전보고서</td><td>2026년 12월 04일</td><td>10,453,393</td><td>13.11</td><td>10,453,393</td><td>13.11</td></tr>
    <tr><td>이번보고서</td><td>2026년 12월 16일</td><td>10,323,965</td><td>12.95</td><td>10,323,965</td><td>12.95</td></tr>
    </table>
    """


def test_classify_acq_reason_rules():
    assert classify_acq_reason("장내매수(+)") == "MARKET_BUY"
    assert classify_acq_reason("장내 매수 (+)") == "MARKET_BUY"
    assert classify_acq_reason("장내매도(-)") == "MARKET_SELL"
    assert classify_acq_reason("스톡옵션행사(+)") == "OPTION_EXERCISE"
    assert classify_acq_reason("유상증자(+)") == "RIGHTS_ISSUE"
    assert classify_acq_reason("무상증자(+)") == "BONUS_ISSUE"
    assert classify_acq_reason("증여(+)") == "GIFT"
    assert classify_acq_reason("장외매수(+)") == "OFF_MARKET_BUY"
    assert classify_acq_reason("기타(-)") == "OTHER"
    assert classify_acq_reason("") == "UNKNOWN"


def test_real_filing_is_not_market_buy():
    """실물 표: 보고사유 '기타(-)' → 시장 매수가 아니다 (환매조건부 담보 제공)."""
    result = parse_insider_detail_html(FIXTURE.read_text(encoding="utf-8"))
    assert result["doc_status"] == "PARSED"
    assert len(result["rows"]) == 1
    assert result["rows"][0]["acq_type"] == "OTHER"
    assert result["rows"][0]["delta"] == -129428
    assert result["acq_type"] == "OTHER"
    assert result["market_buy_shares"] == 0


def test_market_buy_row_is_classified_and_summed():
    html = _insider_table(
        _row("장내매수(+)", "2026년 12월 09일", "보통주", "100,000", "12,000", "112,000", "9,800")
        + _row("장내매수(+)", "2026년 12월 10일", "보통주", "112,000", "3,000", "115,000", "10,100")
        + _row("합 계", "", "", "100,000", "15,000", "115,000")
    )
    result = parse_insider_detail_html(html)
    assert result["doc_status"] == "PARSED"
    assert len(result["rows"]) == 2
    assert result["acq_type"] == "MARKET_BUY"
    assert result["market_buy_shares"] == 15000
    assert result["type_shares"] == {"MARKET_BUY": 15000}


def test_option_exercise_does_not_become_market_buy():
    html = _insider_table(
        _row("스톡옵션행사(+)", "2026년 11월 02일", "보통주", "50,000", "20,000", "70,000", "1,000")
        + _row("장내매도(-)", "2026년 11월 10일", "보통주", "70,000", "-5,000", "65,000", "12,000")
    )
    result = parse_insider_detail_html(html)
    assert result["acq_type"] == "OPTION_EXERCISE"
    assert result["market_buy_shares"] == 0
    assert result["type_shares"]["OPTION_EXERCISE"] == 20000
    assert result["type_shares"]["MARKET_SELL"] == 5000


def test_summary_table_rows_are_ignored():
    html = _summary_table() + _insider_table(
        _row("장내매수(+)", "2026년 12월 09일", "보통주", "1,000", "100", "1,100", "5,000")
    )
    result = parse_insider_detail_html(html)
    assert len(result["rows"]) == 1
    assert result["rows"][0]["reason"] == "장내매수(+)"


def test_no_table_returns_no_table_status():
    result = parse_insider_detail_html("<table><tr><td>아무 표</td></tr></table>")
    assert result["doc_status"] == "NO_TABLE"
    assert result["rows"] == []
