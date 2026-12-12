from datetime import date, datetime

from event_radar.collectors.entertainment_news import (
    EntertainmentNewsCollector,
    extract_schedule,
    _matches_artist,
)


ARTISTS = [
    {"names": ["아이브", "IVE"], "ticker": "035720", "company": "카카오"},
    {"names": ["슈퍼주니어", "SUPER JUNIOR"], "ticker": "041510", "company": "에스엠"},
]

FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <item>
    <title>슈퍼주니어, 내년 1월 4일 컴백 확정 - JTBC</title>
    <link>https://news.google.com/rss/articles/aaa</link>
    <pubDate>Wed, 09 Dec 2026 08:33:00 GMT</pubDate>
    <source url="https://www.jtbc.co.kr">JTBC</source>
  </item>
  <item>
    <title>슈퍼주니어, 2027년 1월 4일 컴백 확정…정규 2집 스케줄러 오픈 - 뉴스인</title>
    <link>https://news.google.com/rss/articles/bbb</link>
    <pubDate>Thu, 10 Dec 2026 07:11:17 GMT</pubDate>
    <source url="https://www.newsian.co.kr">뉴스인</source>
  </item>
  <item>
    <title>아이브, 12월 20일 컴백 확정 - 스포츠</title>
    <link>https://news.google.com/rss/articles/ccc</link>
    <pubDate>Fri, 11 Dec 2026 01:00:00 GMT</pubDate>
    <source url="https://sports.example">스포츠</source>
  </item>
  <item>
    <title>아이브, LIVE 공연 영상 공개 - 스포츠</title>
    <link>https://news.google.com/rss/articles/ddd</link>
    <pubDate>Sat, 12 Dec 2026 01:00:00 GMT</pubDate>
    <source url="https://sports.example">스포츠</source>
  </item>
  <item>
    <title>누구, 컴백 확정 - 스포츠</title>
    <link>https://news.google.com/rss/articles/eee</link>
    <pubDate>Sat, 12 Dec 2026 01:00:00 GMT</pubDate>
    <source url="https://sports.example">스포츠</source>
  </item>
</channel></rss>
"""


def test_extract_schedule_understands_korean_date_phrases():
    published = date(2026, 12, 9)

    assert extract_schedule("내년 1월 4일 컴백 확정", published) == (
        date(2027, 1, 4), date(2027, 1, 4), date(2027, 1, 4), "EXACT_DATE"
    )
    assert extract_schedule("2027년 1월 4일 컴백", published) == (
        date(2027, 1, 4), date(2027, 1, 4), date(2027, 1, 4), "EXACT_DATE"
    )
    month_window = extract_schedule("1월 컴백 확정", published)
    assert month_window == (date(2027, 1, 1), date(2027, 1, 1), date(2027, 1, 31), "MONTH")
    half_window = extract_schedule("뉴진스, 2027년 상반기 컴백 확정", published)
    assert half_window == (date(2027, 1, 1), date(2027, 1, 1), date(2027, 6, 30), "HALF_YEAR")


def test_extract_schedule_rolls_past_month_to_next_year():
    # 12월 기사에서 "1월"은 내년 1월 일정
    assert extract_schedule("1월 컴백", date(2026, 12, 9)) == (
        date(2027, 1, 1), date(2027, 1, 1), date(2027, 1, 31), "MONTH"
    )
    # 10월 기사에서 "10월 27일"은 과거(같은 해) — 다음 해로 밀지 않는다
    assert extract_schedule("10월 27일 컴백", date(2026, 10, 6)) == (
        date(2026, 10, 27), date(2026, 10, 27), date(2026, 10, 27), "EXACT_DATE"
    )


def test_extract_schedule_returns_none_without_a_date():
    assert extract_schedule("아이브 컴백 확정", date(2026, 12, 9)) is None


def test_latin_artist_names_match_whole_words_only():
    assert _matches_artist("IVE, 12월 20일 컴백 확정", ["아이브", "IVE"]) == "IVE"
    assert _matches_artist("IVE LIVE 무대 공개", ["IVE"]) == "IVE"
    assert _matches_artist("LIVE 컴백 무대 공개", ["IVE"]) is None


def test_collector_merges_duplicate_outlets_and_keeps_confirmed_comeback():
    collector = EntertainmentNewsCollector(
        queries=["컴백 확정"], artists=ARTISTS, mock_xml=FEED
    )
    events = collector.collect(since=datetime(2026, 12, 13))

    suju = [event for event in events if event.primary_company == "에스엠"]
    assert len(suju) == 1  # 같은 컴백을 다룬 기사 2건 → 1건
    assert suju[0].event_date == date(2027, 1, 4)
    assert suju[0].event_type == "ENTERTAINMENT"
    assert suju[0].primary_ticker == "041510"
    assert suju[0].status == "CONFIRMED"
    assert suju[0].source_url.startswith("https://news.google.com/rss/articles/")

    ive = [event for event in events if event.primary_company == "카카오"]
    assert len(ive) == 1
    assert ive[0].event_date == date(2026, 12, 20)


def test_collector_drops_past_and_unknown_artists():
    collector = EntertainmentNewsCollector(
        queries=["컴백 확정"], artists=ARTISTS, mock_xml=FEED
    )
    events = collector.collect(since=datetime(2027, 1, 5))
    # 12월 20일 컴백과 1월 4일 컴백 모두 이미 지난 일정은 제외
    assert events == []
