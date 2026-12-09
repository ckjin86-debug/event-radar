"""누적(이동평균) 평단 — 설계 프로토타입과 같은 검산."""

from datetime import date

from event_radar.dart_document import parse_dart_document_html
from event_radar.five_pct_chain import chain_position, chained_price_source


REPORT_1 = """
<table>
 <tr><td>홍길동</td><td>1970.01.01</td><td>2026.09.02</td><td>장내매수</td>
     <td>보통주</td><td>0</td><td>300,000</td><td>300,000</td><td>10,000</td><td>-</td></tr>
 <tr><td>홍길동</td><td>1970.01.01</td><td>2026.09.20</td><td>장내매수</td>
     <td>보통주</td><td>300,000</td><td>200,000</td><td>500,000</td><td>12,000</td><td>-</td></tr>
</table>
"""
REPORT_2 = """
<table>
 <tr><td>홍길동</td><td>1970.01.01</td><td>2026.11.10</td><td>장내매수</td>
     <td>보통주</td><td>500,000</td><td>100,000</td><td>600,000</td><td>9,000</td><td>-</td></tr>
 <tr><td>홍길동</td><td>1970.01.01</td><td>2026.11.25</td><td>장내매도</td>
     <td>보통주</td><td>600,000</td><td>-50,000</td><td>550,000</td><td>14,000</td><td>-</td></tr>
</table>
"""


def _rows(html):
    return parse_dart_document_html(html)["position_rows"]


def test_chained_average_matches_design_prototype():
    report_1 = _rows(REPORT_1)
    report_2 = _rows(REPORT_2)
    assert [(row["delta"], row["price"]) for row in report_1] == [
        (300_000, 10_000), (200_000, 12_000),
    ]
    assert [(row["delta"], row["price"]) for row in report_2] == [
        (100_000, 9_000), (-50_000, 14_000),
    ]

    chained = chain_position([report_1, report_2])
    assert chained["shares"] == 550_000
    assert chained["avg_price"] == 10_500
    assert chained["cost"] == 5_775_000_000
    assert (chained["buys"], chained["sells"]) == (3, 1)
    assert chained["window_start"] == "2026-09-02"
    assert chained["window_end"] == "2026-11-25"

    # 검산: 매도 전 600,000주 가중평균과 같다 (매도는 이동평균 단가로 차감).
    expected = (300_000 * 10_000 + 200_000 * 12_000 + 100_000 * 9_000) / 600_000
    assert chained["avg_price"] == round(expected)


def test_single_report_average_matches_disclosed_period():
    detail = parse_dart_document_html(REPORT_1)
    chained = chain_position([detail["position_rows"]])
    assert chained["avg_price"] == detail["weighted_avg_price"] == 10_800
    assert chained["shares"] == detail["total_shares"] == 500_000


def test_entry_date_drops_pre_5pct_trades():
    rows = _rows(REPORT_1) + _rows(REPORT_2)
    chained = chain_position([rows], entry_date=date(2026, 11, 1))
    assert chained["shares"] == 50_000  # 100,000 매수 - 50,000 매도
    assert chained["avg_price"] == 9_000


def test_sale_larger_than_position_never_goes_negative():
    rows = [
        {"date": "2026-01-02", "delta": 1_000, "price": 5_000},
        {"date": "2026-01-03", "delta": -3_000, "price": 6_000},
    ]
    chained = chain_position([rows])
    assert chained is None  # 잔여 0 → 평단 없음


def test_unpriced_buy_is_excluded_and_counted():
    rows = [
        {"date": "2026-01-02", "delta": 1_000, "price": 5_000},
        {"date": "2026-01-03", "delta": 1_000, "price": None},
    ]
    chained = chain_position([rows])
    assert chained["avg_price"] == 5_000
    assert chained["unpriced_buys"] == 1


def test_price_source_labels_chained_method():
    chained = chain_position([_rows(REPORT_1), _rows(REPORT_2)])
    label = chained_price_source(chained, 2)
    assert label.startswith("DISCLOSED_CHAINED")
    assert "550,000주" in label
    assert "보고서 2건" in label
