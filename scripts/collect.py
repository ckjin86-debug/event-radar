"""Main scheduled collection script for Event Radar."""

import argparse
import os
import sys
from datetime import date
from pathlib import Path

# Add src to pythonpath
src_dir = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(src_dir))

from event_radar.pipeline import run_pipeline, PipelineConfig
from event_radar.collectors.dart import DartCollector
from event_radar.collectors.dart_five_pct import DartFivePctCollector
from event_radar.collectors.dart_insider import DartInsiderCollector
from event_radar.collectors.sec_edgartools import SecEdgartoolsCollector
from event_radar.collectors.sec_five_pct import SecFivePctCollector
from event_radar.collectors.news_future import DEFAULT_QUERIES, NewsFutureCollector
from event_radar.collectors.fda import FdaCollector
from event_radar.collectors.kind_ipo import KindIpoCollector
from event_radar.collectors.fomc import FomcCollector
from event_radar.collectors.clinical_trials import ClinicalTrialsCollector
from event_radar.collectors.entertainment_news import EntertainmentNewsCollector
from event_radar.collectors.games_scrapling import GamesScraplingCollector
from event_radar.collectors.us_earnings import NasdaqEarningsCollector
from event_radar.collectors.us_macro import UsMacroCalendarCollector
from event_radar.collectors.biotech_conferences import BiotechConferenceCollector
from event_radar.collectors.mega_events import MegaEventCollector
from event_radar.collectors.index_changes import IndexChangesCollector
from event_radar.collectors.historical_seed import HistoricalSeedCollector


# Naver headlines frequently omit words like "예정" even when the article contains
# a clear future date. Broaden retrieval vocabulary while keeping the collector's
# strict future-date/catalyst/temporal-link filters unchanged.
EXTRA_NEWS_QUERIES = [
    "신작 출시",
    "신제품 출시",
    "내달 출시",
    "다음달 출시",
    "연내 출시",
    "내년 출시",
    "수주 계약",
    "내달 수주",
    "연내 수주",
    "내년 수주",
    "공급 계약",
    "내달 공급 계약",
    "연내 공급 계약",
    "내년 공급 계약",
    "연내 인수",
    "내달 인수",
    "내년 인수",
    "인수 합병",
    "경영권 분쟁",
    "임시주총",
    "주총 표대결",
    "임상 결과",
    "임상 발표",
    "내달 임상",
    "내년 임상",
    "원전 수주",
    "원전 입찰",
    "판결 선고",
]


def _news_collector() -> NewsFutureCollector:
    news_queries = list(dict.fromkeys([*DEFAULT_QUERIES, *EXTRA_NEWS_QUERIES]))
    return NewsFutureCollector(queries=news_queries)


def build_collectors(root: Path, fast_refresh: bool = False):
    """Build production collectors without test fixtures.

    Fast refresh only re-queries future news. Existing canonical events from
    regulators/calendars remain in the database and are re-exported, while
    manual relations are merged on every pipeline run.
    """
    if fast_refresh:
        return [_news_collector()]

    return [
        HistoricalSeedCollector(config_path=root / "config" / "historical_events.csv"),
        DartCollector(),
        DartFivePctCollector(),
        # 임원·주요주주 소유보고(장내매수) + 자기주식 취득·소각 누적
        # (2026-12-15): 5% 공시만으로는 임원 매수·자사주 수급 표본이 없어
        # 백테스트가 검증하지 못했다. data/derived 에 누적하고, 증가 보고만
        # INSIDER_BUY 이벤트로 올린다(자사주 이벤트는 DartCollector가 담당).
        DartInsiderCollector(derived_dir=root / "data" / "derived"),
        # SEC 8-K runs on the edgartools collector (adopted 2026-11-07):
        # daily form-index discovery + large-cap universe filter, with the
        # legacy SecCollector kept in collectors/sec.py as fallback and as
        # the shared source of classification/universe helpers.
        SecEdgartoolsCollector(
            universe_path=root / "config" / "sec_large_cap_universe.json"
        ),
        SecFivePctCollector(),
        _news_collector(),
        FdaCollector(config_path=root / "config" / "site_registry.yaml"),
        KindIpoCollector(),
        FomcCollector(history_start=date(2021, 1, 1)),
        # ── 2026-12-13 일정 보강 ──────────────────────────────────────────
        # 임상: 결과 뉴스가 아니라 등록된 '1차 완료 예정일'(ClinicalTrials.gov v2).
        ClinicalTrialsCollector(
            config_path=root / "config" / "clinical_sponsors.yaml"
        ),
        # 미국: 실적발표(Nasdaq 공개 캘린더)·거시지표(BLS 공식 일정표)·
        # 바이오 학회·글로벌 대형 행사(CES/MWC/GTC 등).
        NasdaqEarningsCollector(),
        UsMacroCalendarCollector(
            calendar_path=root / "config" / "us_macro_calendar.csv"
        ),
        BiotechConferenceCollector(
            config_path=root / "config" / "biotech_conferences.yaml"
        ),
        MegaEventCollector(
            config_path=root / "config" / "mega_events.yaml"
        ),
        # 엔터: Weverse 공지가 SPA 가 되면서 멈춘 ENTER_KR 을 공개 뉴스 RSS
        # 기반 ENTER_NEWS 로 교체(컴백·앨범·투어 '확정' 보도의 실제 날짜만).
        EntertainmentNewsCollector(
            config_path=root / "config" / "artist_agencies.yaml"
        ),
        # GAMES_RELEASE runs on the Scrapling collector (adopted 2026-11-07):
        # adaptive relocation survives Inven markup changes, with element
        # fingerprints persisted under data/fingerprints/ (committed by the
        # collection workflow) and recoveries flagged in the run log. The
        # legacy BeautifulSoup GamesCollector remains in collectors/games.py
        # as fallback/comparison.
        GamesScraplingCollector(
            config_path=root / "config" / "site_registry.yaml",
            storage_file=str(root / "data" / "fingerprints" / "games_scrapling.db"),
        ),
        # Deregistered 2026-11-07 after live diagnosis (classes kept in
        # src/event_radar/collectors/ so they can be revived). ENTER_KR was
        # replaced on 2026-12-13 by ENTER_NEWS (Google News RSS), registered
        # above:
        # - ENTER_KR (EntertainmentCollector): weverse.io/notice is now a
        #   JavaScript SPA shell; the static page carries no notice items,
        #   so every run parsed 0 events. Revive only against a stable
        #   Weverse API, not the HTML page.
        # - INDEX_KR (IndexChangesCollector): it scraped the KRX global
        #   portal root with board selectors that do not exist anywhere on
        #   that portal; every run parsed 0 events. Revive only with a
        #   real KRX board/API source for index-change notices.
    ]


def prepare_fast_refresh_collectors(root: Path):
    """Capture Naver credentials in NEWS_FUTURE but keep DART for name resolution.

    The NewsFutureCollector stores Naver credentials on construction. Clearing
    only the Naver environment afterwards prevents IPO relation enrichment from
    performing a second news-search pass, while DART remains available so the
    listed-company registry can resolve company names into real stock tickers.
    """
    collectors = build_collectors(root, fast_refresh=True)
    for key in ("NAVER_API_HUB_KEY_ID", "NAVER_API_HUB_KEY"):
        os.environ.pop(key, None)
    return collectors


def main():
    parser = argparse.ArgumentParser(description="Collect and export Event Radar data")
    parser.add_argument(
        "--skip-price-fetch",
        action="store_true",
        help="Fast refresh: collect future news, merge relations, and preserve existing backtest returns.",
    )
    args = parser.parse_args()

    root = Path(__file__).resolve().parent.parent
    config = PipelineConfig(
        data_dir=root / "data",
        site_dir=root / "site",
        config_dir=root / "config",
        refresh_market_prices=not args.skip_price_fetch,
        refresh_public_registry=not args.skip_price_fetch,
    )

    collectors = (
        prepare_fast_refresh_collectors(root)
        if args.skip_price_fetch
        else build_collectors(root)
    )

    print("=== Starting Event Radar Collection Pipeline ===")
    report = run_pipeline(
        collectors=collectors,
        config=config,
        skip_price_fetch=args.skip_price_fetch,
    )

    print(f"Pipeline Completed in {report.duration_sec:.2f}s")
    print(
        "Phase timings: "
        f"collect={report.collection_duration_sec:.2f}s, "
        f"map={report.mapping_duration_sec:.2f}s, "
        f"backtest={report.backtest_duration_sec:.2f}s"
    )
    print(f"Total events collected: {report.total_events_collected}")
    print(f"Successful sources: {', '.join(report.successful_sources)}")
    if report.failed_sources:
        print(f"Failed sources (graceful): {', '.join(report.failed_sources)}")
    print(f"New revisions recorded: {report.new_revisions_count}")


if __name__ == "__main__":
    main()
