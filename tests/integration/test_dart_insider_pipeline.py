"""DART_INSIDER 수집 결과가 파이프라인을 깨지 않는지 (페이지 빌드 보존).

임원 소유보고는 '일정'이 아니라 이미 접수된 공시다. 따라서
- 원자료는 ``data/canonical/events.csv`` 에 남고,
- 공개 사이트(events.json / radar)에는 올리지 않으며,
- 그와 함께 5% 공시·일정 수집과 페이지 빌드가 그대로 끝나야 한다.
"""

import csv
import json
from datetime import date, datetime

from event_radar.models import RawEvent
from event_radar.pipeline import PipelineConfig, run_pipeline


NOW = datetime(2026, 12, 15, 10, 0, 0)


class InsiderOnlyCollector:
    source_name = "DART_INSIDER"

    def collect(self, since: datetime) -> list[RawEvent]:
        return [
            RawEvent(
                source_name="DART_INSIDER",
                source_kind="REGULATOR",
                source_event_uid="20261212000011",
                source_url="https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261212000011",
                country="KR",
                primary_ticker="123456",
                primary_company="테스트기업",
                event_type="INSIDER_BUY",
                event_name="테스트기업 홍길동 주식 소유 증가 보고",
                announced_at=datetime(2026, 12, 12),
                event_date=date(2026, 12, 12),
                status="CONFIRMED",
                evidence_text="소유주식수 증감 +12,000주 · 보유비율 3.10%",
            )
        ]


class FailingInsiderCollector:
    source_name = "DART_INSIDER"

    def collect(self, since: datetime) -> list[RawEvent]:
        raise TimeoutError("insider feed down")


def _dirs(tmp_path):
    data_dir = tmp_path / "data"
    site_dir = tmp_path / "site"
    config_dir = tmp_path / "config"
    (data_dir / "canonical").mkdir(parents=True)
    (data_dir / "derived").mkdir(parents=True)
    (site_dir / "data").mkdir(parents=True)
    config_dir.mkdir(parents=True)
    return data_dir, site_dir, config_dir


def test_insider_events_are_stored_but_not_published(tmp_path, monkeypatch):
    monkeypatch.delenv("DART_API_KEY", raising=False)
    data_dir, site_dir, config_dir = _dirs(tmp_path)
    report = run_pipeline(
        collectors=[InsiderOnlyCollector()],
        config=PipelineConfig(data_dir=data_dir, site_dir=site_dir, config_dir=config_dir),
        now=NOW,
        skip_price_fetch=True,
    )

    assert report.success is True
    assert "DART_INSIDER" in report.successful_sources

    with (data_dir / "canonical" / "events.csv").open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    insider = [row for row in rows if row["source_name"] == "DART_INSIDER"]
    assert len(insider) == 1
    assert insider[0]["event_type"] == "INSIDER_BUY"
    assert insider[0]["primary_ticker"] == "123456"

    events_json = json.loads((site_dir / "data" / "events.json").read_text(encoding="utf-8"))
    assert all(row["source_name"] != "DART_INSIDER" for row in events_json)
    # 페이지 빌드 산출물은 그대로 생성된다.
    assert (site_dir / "data" / "radar" / "kr_five_pct.json").exists()
    assert (site_dir / "data" / "radar" / "kr_schedule.json").exists()


def test_insider_collector_failure_is_graceful(tmp_path, monkeypatch):
    monkeypatch.delenv("DART_API_KEY", raising=False)
    data_dir, site_dir, config_dir = _dirs(tmp_path)

    report = run_pipeline(
        collectors=[FailingInsiderCollector()],
        config=PipelineConfig(data_dir=data_dir, site_dir=site_dir, config_dir=config_dir),
        now=NOW,
        skip_price_fetch=True,
    )

    assert report.success is True
    assert "DART_INSIDER" in report.failed_sources
    assert (site_dir / "data" / "radar" / "kr_schedule.json").exists()
