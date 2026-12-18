"""네이버 일봉 프로바이더·시장 라우팅 — 한국 종목 일봉을 네이버 수정주가로 통일.

2026-12-18 사고 회귀 테스트: 한샘(009240) 12-17 봉이 Yahoo 캐시의 장중 부분
봉(종가 28,200 · 거래량 5,398주)이면 자사주 취득 트랙이 ``BUY_READY`` 로
오판정했다. 네이버 수정주가 확정치(종가 31,550 · 거래량 80,386주 · 20일선
30,092 대비 +4.84%)로는 눌림이 아니므로 ``WATCH``(관찰)여야 한다.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from event_radar.buyback_rules import BUY_READY, WATCH, judge_buyback
from event_radar.models import Event
from event_radar.pipeline import (
    PipelineConfig,
    _resolve_plan_provider,
    _resolve_price_provider,
)
from event_radar.prices.base import CachedPriceProvider
from event_radar.prices.naver import KST, NaverPriceProvider, is_kr_ticker
from event_radar.prices.repair import RepairingPriceProvider
from event_radar.prices.routing import (
    CacheOnlyPriceProvider,
    MarketRoutedPriceProvider,
    build_market_price_provider,
    naver_cache_dir,
)
from event_radar.radar_export import build_buyback_map

FIXTURE = Path(__file__).parent / "fixtures" / "prices" / "naver_009240.xml"
FIXTURE_TEXT = FIXTURE.read_text(encoding="utf-8")


class _Resp:
    def __init__(self, content: bytes, status_code: int = 200):
        self.content = content
        self.status_code = status_code
        self.text = ""


class _FakeSession:
    """fchart 응답을 흉내 내는 세션 — 요청 URL 을 기록한다."""

    def __init__(self, content: bytes = b"", *, fail: bool = False):
        self.content = content
        self.fail = fail
        self.urls: list[str] = []
        self.headers: dict = {}

    def get(self, url, timeout=10):
        self.urls.append(url)
        if self.fail:
            raise RuntimeError("network down")
        return _Resp(self.content)


def _naver_provider(content: bytes | None = None, *, now: datetime | None = None,
                    fail: bool = False, max_retries: int = 0) -> NaverPriceProvider:
    provider = NaverPriceProvider(
        max_retries=max_retries,
        min_interval=0,
        clock=lambda: now or datetime(2026, 12, 18, 16, 30, tzinfo=KST),
    )
    body = content if content is not None else FIXTURE_TEXT.encode("euc-kr")
    provider.session = _FakeSession(body, fail=fail)  # type: ignore[assignment]
    return provider


class _RecordingProvider:
    def __init__(self, frame: pd.DataFrame | None = None, *, fail: bool = False):
        self.frame = frame
        self.fail = fail
        self.calls: list[tuple[str, date, date]] = []

    def history(self, ticker: str, start: date, end: date) -> pd.DataFrame:
        self.calls.append((ticker, start, end))
        if self.fail:
            raise RuntimeError("down")
        if self.frame is None:
            return pd.DataFrame(columns=["date", "open", "high", "low", "close", "adj_close", "volume"])
        frame = self.frame.copy()
        frame["date"] = pd.to_datetime(frame["date"]).dt.date
        return frame[(frame["date"] >= start) & (frame["date"] <= end)].reset_index(drop=True)


def _daily_frame(rows: list[tuple[date, float]], volume: float = 1_000.0) -> pd.DataFrame:
    return pd.DataFrame([
        {"date": day, "open": close, "high": close * 1.01, "low": close * 0.99,
         "close": close, "adj_close": close, "volume": volume}
        for day, close in rows
    ])


# ── 코드 판별 ─────────────────────────────────────────────────
def test_kr_ticker_detection():
    assert is_kr_ticker("009240")
    assert is_kr_ticker("0001A0")          # 신형 영숫자 코드
    assert is_kr_ticker(" 005930 ")
    assert not is_kr_ticker("NVDA")
    assert not is_kr_ticker("^KS11")
    assert not is_kr_ticker("BRK.B")
    assert not is_kr_ticker("")
    assert not is_kr_ticker(None)


# ── 파서 ──────────────────────────────────────────────────────
def test_parse_chart_builds_canonical_frame():
    frame = NaverPriceProvider.parse_chart(FIXTURE_TEXT)
    assert list(frame.columns) == ["date", "open", "high", "low", "close", "adj_close", "volume"]
    assert frame["date"].is_monotonic_increasing
    last_17 = frame[frame["date"] == date(2026, 12, 17)].iloc[0]
    assert last_17["open"] == 28_500
    assert last_17["high"] == 31_850
    assert last_17["low"] == 27_800
    assert last_17["close"] == 31_550
    assert last_17["adj_close"] == 31_550          # 수정주가 — 조정 종가 = 종가
    assert last_17["volume"] == 80_386
    assert frame[frame["date"] == date(2026, 12, 18)].iloc[0]["close"] == 34_500


def test_parse_chart_ignores_garbage_and_empty_text():
    assert NaverPriceProvider.parse_chart("").empty
    assert NaverPriceProvider.parse_chart("<protocol></protocol>").empty
    text = '<item data="20261217|28500|31850|27800|31550|80386" />' \
           '<item data="20261218|bad|..." />' \
           '<item data="20261216|28200|28500|27800|0|11914" />'   # 종가 0 → 제외
    frame = NaverPriceProvider.parse_chart(text)
    assert len(frame) == 1
    assert frame.iloc[0]["date"] == date(2026, 12, 17)


# ── 프로바이더 ────────────────────────────────────────────────
def test_history_requests_fchart_and_slices_to_requested_range():
    provider = _naver_provider()
    frame = provider.history("009240", date(2026, 12, 1), date(2026, 12, 17))
    assert len(provider.session.urls) == 1
    url = provider.session.urls[0]
    assert "fchart.stock.naver.com/sise.nhn" in url
    assert "symbol=009240" in url
    assert "timeframe=day" in url
    assert "requestType=0" in url
    assert "count=60" in url            # 17일 + 20 버퍼 → 최소 60
    assert frame["date"].min() >= date(2026, 12, 1)
    assert frame["date"].max() == date(2026, 12, 17)
    assert frame.iloc[-1]["close"] == 31_550


def test_history_returns_empty_for_non_kr_ticker_without_request():
    provider = _naver_provider()
    assert provider.history("NVDA", date(2026, 12, 1), date(2026, 12, 17)).empty
    assert provider.history("^KS11", date(2026, 12, 1), date(2026, 12, 17)).empty
    assert provider.session.urls == []


def test_today_bar_is_hidden_before_market_data_ready():
    before = _naver_provider(now=datetime(2026, 12, 18, 14, 0, tzinfo=KST))
    frame_before = before.history("009240", date(2026, 12, 1), date(2026, 12, 18))
    assert frame_before["date"].max() == date(2026, 12, 17)

    after = _naver_provider(now=datetime(2026, 12, 18, 16, 30, tzinfo=KST))
    frame_after = after.history("009240", date(2026, 12, 1), date(2026, 12, 18))
    assert frame_after["date"].max() == date(2026, 12, 18)
    assert frame_after.iloc[-1]["close"] == 34_500


def test_history_is_cached_per_instance_for_a_larger_window():
    provider = _naver_provider()
    provider.history("009240", date(2026, 12, 1), date(2026, 12, 17))
    provider.history("009240", date(2026, 12, 10), date(2026, 12, 17))   # 더 좁은 창 → 재요청 없음
    assert len(provider.session.urls) == 1
    provider.history("009240", date(2026, 9, 1), date(2026, 12, 17))     # 더 넓은 창 → count 증가
    assert len(provider.session.urls) == 2
    assert "count=128" in provider.session.urls[1]


def test_network_failure_returns_empty_frame():
    provider = _naver_provider(fail=True, max_retries=0)
    frame = provider.history("009240", date(2026, 12, 1), date(2026, 12, 17))
    assert frame.empty
    assert list(frame.columns) == ["date", "open", "high", "low", "close", "adj_close", "volume"]


# ── 시장 라우팅 ───────────────────────────────────────────────
def test_router_sends_kr_to_naver_and_us_to_yahoo():
    naver = _RecordingProvider(_daily_frame([(date(2026, 12, 17), 31_550)]))
    yahoo = _RecordingProvider(_daily_frame([(date(2026, 12, 17), 101.0)]))
    router = MarketRoutedPriceProvider(kr=naver, us=yahoo)

    kr_frame = router.history("009240", date(2026, 12, 1), date(2026, 12, 18))
    us_frame = router.history("NVDA", date(2026, 12, 1), date(2026, 12, 18))
    index_frame = router.history("^KS11", date(2026, 12, 1), date(2026, 12, 18))

    assert kr_frame.iloc[0]["close"] == 31_550
    assert us_frame.iloc[0]["close"] == 101.0
    assert index_frame.iloc[0]["close"] == 101.0
    assert naver.calls == [("009240", date(2026, 12, 1), date(2026, 12, 18))]
    assert [call[0] for call in yahoo.calls] == ["NVDA", "^KS11"]


def test_router_falls_back_to_yahoo_only_when_naver_is_empty_or_fails():
    fallback_frame = _daily_frame([(date(2026, 12, 17), 28_200.0)])
    empty_naver = _RecordingProvider(None)
    yahoo = _RecordingProvider(fallback_frame)
    router = MarketRoutedPriceProvider(kr=empty_naver, us=yahoo, kr_fallback=yahoo)

    frame = router.history("009240", date(2026, 12, 1), date(2026, 12, 18))
    assert len(frame) == 1
    assert "009240" in router.fallback_tickers
    assert router.kr_fallbacks == 1
    assert router.stats()["kr_fallbacks"] == 1

    # 네이버가 정상 응답하면 폴백하지 않는다.
    yahoo_ok = _RecordingProvider(fallback_frame)
    ok_router = MarketRoutedPriceProvider(
        kr=_RecordingProvider(_daily_frame([(date(2026, 12, 17), 31_550.0)])),
        us=yahoo_ok,
        kr_fallback=yahoo_ok,
    )
    ok_frame = ok_router.history("009240", date(2026, 12, 1), date(2026, 12, 18))
    assert ok_frame.iloc[0]["close"] == 31_550
    assert ok_router.fallback_tickers == set()
    assert yahoo_ok.calls == []


# ── 캐시 라우팅·재고정 ────────────────────────────────────────
def test_naver_cache_dir_is_sibling_of_yahoo_cache():
    assert naver_cache_dir("data/cache/prices") == Path("data/cache/prices_naver")
    assert naver_cache_dir("data/cache/prices_naver") == Path("data/cache/prices_naver")


def test_factory_writes_kr_cache_to_naver_dir_and_us_to_yahoo_dir(tmp_path: Path):
    naver_frame = _daily_frame([
        (date(2026, 12, 1) + timedelta(days=offset), 30_000.0 + offset)
        for offset in range(17)
    ])
    yahoo_frame = _daily_frame([(date(2026, 12, 17), 101.0)])
    kr_delegate = _RecordingProvider(naver_frame)
    us_delegate = _RecordingProvider(yahoo_frame)

    router = build_market_price_provider(
        tmp_path / "prices", refresh=False, naver=kr_delegate, yahoo=us_delegate
    )
    assert isinstance(router.kr, CachedPriceProvider)
    router.history("009240", date(2026, 12, 1), date(2026, 12, 17))
    router.history("NVDA", date(2026, 12, 1), date(2026, 12, 17))

    assert (tmp_path / "prices_naver" / "009240.csv").exists()
    assert (tmp_path / "prices" / "NVDA.csv").exists()
    assert not (tmp_path / "prices" / "009240.csv").exists()

    # 두 번째 호출은 캐시만으로 답한다 — 원천 재요청 없음.
    router.history("009240", date(2026, 12, 1), date(2026, 12, 17))
    assert len(kr_delegate.calls) == 1


def test_factory_refresh_seeds_full_requested_history_on_empty_naver_cache(tmp_path: Path):
    start = date(2025, 7, 1)
    rows = [(date(2026, 12, 17), 31_550.0)]
    kr_delegate = _RecordingProvider(_daily_frame(rows))
    router = build_market_price_provider(
        tmp_path / "prices", refresh=True, naver=kr_delegate,
        yahoo=_RecordingProvider(None),
    )
    assert isinstance(router.kr, RepairingPriceProvider)

    router.history("009240", start, date(2026, 12, 17))

    # 빈 캐시는 90일 꼬리가 아니라 요청 시작일부터 받아야 한다.
    assert kr_delegate.calls == [("009240", start, date(2026, 12, 17))]
    saved = pd.read_csv(tmp_path / "prices_naver" / "009240.csv")
    assert len(saved) == 1


def test_repairing_provider_fill_head_fetches_missing_earlier_range(tmp_path: Path):
    seeded = _daily_frame([(date(2026, 12, 16), 28_350.0), (date(2026, 12, 17), 31_550.0)])
    seeded.to_csv(tmp_path / "009240.csv", index=False)
    rows = [(date(2025, 1, 2), 20_000.0), (date(2025, 1, 3), 20_500.0)] + \
           [(date(2026, 12, 16), 28_350.0), (date(2026, 12, 17), 31_550.0)]
    delegate = _RecordingProvider(_daily_frame(rows))
    provider = RepairingPriceProvider(delegate, cache_dir=tmp_path, fill_head=True)

    frame = provider.history("009240", date(2025, 1, 1), date(2026, 12, 17))

    assert frame["date"].min() == date(2025, 1, 2)
    assert frame["date"].max() == date(2026, 12, 17)
    assert delegate.calls[0][1] == date(2025, 1, 1)
    assert delegate.calls[0][2] == date(2026, 12, 15)
    saved = pd.read_csv(tmp_path / "009240.csv")
    assert len(saved) == 4


def test_cache_only_provider_reads_naver_dir_for_kr_and_yahoo_dir_for_us(tmp_path: Path):
    (tmp_path / "prices_naver").mkdir()
    (tmp_path / "prices").mkdir()
    _daily_frame([(date(2026, 12, 17), 31_550.0)]).to_csv(tmp_path / "prices_naver" / "009240.csv", index=False)
    _daily_frame([(date(2026, 12, 17), 101.0)]).to_csv(tmp_path / "prices" / "NVDA.csv", index=False)
    # 예전 Yahoo 캐시의 KR 파일은 읽지 않는다(섞이지 않게).
    _daily_frame([(date(2026, 12, 17), 28_200.0)]).to_csv(tmp_path / "prices" / "009240.csv", index=False)

    only = CacheOnlyPriceProvider(tmp_path / "prices")
    kr = only.history("009240", date(2026, 12, 1), date(2026, 12, 18))
    us = only.history("NVDA", date(2026, 12, 1), date(2026, 12, 18))
    assert kr.iloc[0]["close"] == 31_550
    assert us.iloc[0]["close"] == 101.0


def test_pipeline_default_providers_route_kr_to_naver_cache(tmp_path: Path):
    config = PipelineConfig(data_dir=tmp_path)
    plan_provider = _resolve_plan_provider(config)
    price_provider = _resolve_price_provider(config)

    for provider, expected_type in ((plan_provider, RepairingPriceProvider),
                                    (price_provider, CachedPriceProvider)):
        assert isinstance(provider, MarketRoutedPriceProvider)
        assert isinstance(provider.kr, expected_type)
        assert isinstance(provider.kr.delegate, NaverPriceProvider)
        assert provider.kr.cache_dir == tmp_path / "cache" / "prices_naver"
        assert provider.us.cache_dir == tmp_path / "cache" / "prices"


# ── 한샘 009240 12-17 회귀 테스트 ─────────────────────────────
def _buyback_event() -> Event:
    now = datetime(2026, 12, 18, 8, 30)
    return Event(
        event_id="bb-009240",
        country="KR",
        event_type="SHARE_BUYBACK",
        event_name="한샘 주요사항보고서(자기주식취득결정)",
        primary_ticker="009240",
        primary_company="한샘",
        announced_at=now,
        event_date=date(2026, 12, 17),
        date_precision="EXACT_DATE",
        window_start=date(2026, 12, 17),
        window_end=date(2026, 12, 17),
        status="CONFIRMED",
        source_kind="REGULATOR",
        source_name="DART",
        source_event_uid="20261217900001",
        evidence_text="자기주식취득결정",
        ingest_mode="AUTO",
        first_seen_at=now,
        last_seen_at=now,
    )


def test_hanssem_009240_naver_daily_is_watch_not_buy_ready():
    frame = NaverPriceProvider.parse_chart(FIXTURE_TEXT)
    candles = frame[frame["date"] <= date(2026, 12, 17)].to_dict("records")

    plan = judge_buyback(candles, cutoff=date(2026, 12, 17), today=date(2026, 12, 18), market="KR")

    assert plan is not None
    assert plan.stage == WATCH
    assert plan.allowed is False
    assert plan.price == 31_550
    assert plan.ma20 == pytest.approx(30_092.5, abs=1.0)
    assert plan.ma20_gap_pct == pytest.approx(4.84, abs=0.01)
    assert plan.turnover_20d_median == pytest.approx(610_114_550, abs=1_000_000)


def test_legacy_partial_bar_would_have_been_buy_ready():
    """사고 재현 — Yahoo 캐시의 잘린 12-17 봉이면 BUY_READY 로 오판정된다."""

    frame = NaverPriceProvider.parse_chart(FIXTURE_TEXT)
    candles = frame[frame["date"] <= date(2026, 12, 17)].to_dict("records")
    buggy = [dict(candle) for candle in candles]
    buggy[-1].update(open=28_500.0, high=28_500.0, low=27_850.0, close=28_200.0, volume=5_398)

    plan = judge_buyback(buggy, cutoff=date(2026, 12, 17), today=date(2026, 12, 18), market="KR")

    assert plan.stage == BUY_READY
    assert plan.ma20_gap_pct < 0


def test_buyback_map_uses_naver_routed_provider_for_kr(tmp_path: Path):
    """사이트 데이터 경로(build_buyback_map)가 네이버 일봉으로 한샘을 WATCH 로 낸다."""

    naver = _naver_provider(now=datetime(2026, 12, 18, 16, 30, tzinfo=KST))
    yahoo = _RecordingProvider(None)
    provider = build_market_price_provider(
        tmp_path / "prices", refresh=True, naver=naver, yahoo=yahoo
    )

    mapping = build_buyback_map([_buyback_event()], date(2026, 12, 18), provider)

    assert "bb-009240" in mapping
    payload = mapping["bb-009240"]
    assert payload["stage"] == WATCH
    assert payload["allowed"] is False
    assert payload["price"] == 31_550
    assert payload["ma20"] == pytest.approx(30_092.5, abs=1.0)
    assert payload["ma20_gap_pct"] == pytest.approx(4.84, abs=0.01)
    # 네이버가 응답했으므로 Yahoo 폴백은 없었다.
    assert yahoo.calls == []
    assert provider.fallback_tickers == set()
    # 캐시는 네이버 전용 저장소에 남는다.
    assert (tmp_path / "prices_naver" / "009240.csv").exists()


def test_naver_cache_is_complete_for_the_site_plan_window(tmp_path: Path):
    """캐시가 빈 상태에서 520일 창을 요청해도 20일선을 계산할 만큼 받는다."""

    naver = _naver_provider(now=datetime(2026, 12, 18, 16, 30, tzinfo=KST))
    provider = build_market_price_provider(
        tmp_path / "prices", refresh=True, naver=naver, yahoo=_RecordingProvider(None)
    )
    frame = provider.history("009240", date(2026, 12, 17) - timedelta(days=520), date(2026, 12, 18))
    assert len(frame) == 75          # 픽스처(2026-09-01 ~ 12-18) 전체
    saved = pd.read_csv(tmp_path / "prices_naver" / "009240.csv")
    assert saved["date"].min() == "2026-09-01"
    assert saved["date"].max() == "2026-12-18"
