"""2026-12-17 P0-3 — 6시간 잡 한도 대응: 시간 예산·체크포인트·동시성.

실행 49881878650(2026-12-16 19:14Z → 2026-12-17 01:14Z)이 정확히 6시간에서
cancelled 되며 `Commit and push`·`Upload Pages artifact` 가 skipped 되어 그
실행의 수집분이 통째로 사라졌다. 워크플로는 ① 취소 대신 대기, ② 수집 후
체크포인트 커밋, ③ 단계별 타임아웃 + 내부 시간 예산을 갖는다.
"""

import json
from datetime import date, datetime
from pathlib import Path

import pytest

from event_radar.models import RawEvent
from event_radar.pipeline import PipelineConfig, run_pipeline

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 17, 9, 0, 0)

# GitHub App 에게는 workflows 쓰기 권한이 없어(.github/workflows 커밋 거부)
# 워크플로 하드닝은 `docs/ops/2026-12-17_workflow-6h-limit.patch` 로 전달하고
# 사용자가 적용한다. 적용 전에는 이 단언을 건너뛰고, 파이프라인 측 보호
# (시간 예산·체크포인트·백필 예산)는 항상 검사한다.
WORKFLOWS_HARDENED = "python scripts/collect.py --stage collect" in (
    ROOT / ".github" / "workflows" / "collect.yml"
).read_text(encoding="utf-8")


def _workflow(name: str) -> str:
    return (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")


class _SlowCollector:
    source_name = "SLOW"

    def collect(self, since):
        import time

        time.sleep(0.05)
        return [_raw("SLOW_1")]


class _SecondCollector:
    source_name = "SECOND"

    def collect(self, since):
        return [_raw("SECOND_1")]


def _raw(uid: str) -> RawEvent:
    return RawEvent(
        source_name="SLOW",
        source_kind="COMPANY",
        source_event_uid=uid,
        source_url=f"https://example.com/{uid}",
        country="KR",
        primary_ticker="005930",
        primary_company="삼성전자",
        event_type="BONUS_ISSUE",
        event_name="삼성전자 무상증자 공시",
        announced_at=datetime(2026, 12, 15),
        event_date=date(2026, 12, 24),
        status="CONFIRMED",
    )


def _dirs(tmp_path):
    data_dir = tmp_path / "data"
    site_dir = tmp_path / "site"
    config_dir = tmp_path / "config"
    (data_dir / "canonical").mkdir(parents=True)
    (data_dir / "derived").mkdir(parents=True)
    (site_dir / "data").mkdir(parents=True)
    config_dir.mkdir(parents=True)
    return data_dir, site_dir, config_dir


def test_stop_after_collect_saves_canonical_and_skips_site_export(tmp_path):
    data_dir, site_dir, config_dir = _dirs(tmp_path)
    config = PipelineConfig(
        data_dir=data_dir, site_dir=site_dir, config_dir=config_dir,
        stop_after_collect=True,
    )
    report = run_pipeline(
        collectors=[_SecondCollector()], config=config,
        now=NOW, skip_price_fetch=True,
    )
    assert report.stopped_after_collect is True
    canonical = data_dir / "canonical" / "events.csv"
    assert canonical.exists()
    assert "SECOND_1" in canonical.read_text(encoding="utf-8")
    # 체크포인트 단계는 사이트 JSON 을 만들지 않는다(다음 단계가 한다).
    assert not (site_dir / "data" / "events.json").exists()


def test_time_budget_skips_remaining_collectors_and_reports_it(tmp_path):
    data_dir, site_dir, config_dir = _dirs(tmp_path)
    config = PipelineConfig(
        data_dir=data_dir, site_dir=site_dir, config_dir=config_dir,
        time_budget_sec=0.02,
    )
    report = run_pipeline(
        collectors=[_SlowCollector(), _SecondCollector()], config=config,
        now=NOW, skip_price_fetch=True,
    )
    # 첫 수집기는 예산 안에서 돌고, 두 번째는 건너뛰며 기록이 남는다.
    assert "SLOW" in report.successful_sources
    assert report.skipped_budget_sources == ["SECOND"]
    assert report.budget_exhausted is True
    # 그래도 캐노니컬·사이트 익스포트는 끝까지 간다(수집분 보존).
    assert (data_dir / "canonical" / "events.csv").exists()
    assert (site_dir / "data" / "events.json").exists()


def test_budget_env_var_is_honoured(tmp_path, monkeypatch):
    data_dir, site_dir1 = tmp_path / "a", tmp_path / "b"
    site_dir, config_dir = tmp_path / "site", tmp_path / "config"
    (data_dir / "canonical").mkdir(parents=True)
    (data_dir / "derived").mkdir(parents=True)
    (site_dir / "data").mkdir(parents=True)
    config_dir.mkdir(parents=True)
    monkeypatch.setenv("EVENT_RADAR_TIME_BUDGET_SEC", "0.02")
    config = PipelineConfig(data_dir=data_dir, site_dir=site_dir, config_dir=config_dir)
    report = run_pipeline(
        collectors=[_SlowCollector(), _SecondCollector()], config=config,
        now=NOW, skip_price_fetch=True,
    )
    assert report.skipped_budget_sources == ["SECOND"]


@pytest.mark.skipif(
    not WORKFLOWS_HARDENED,
    reason="워크플로 하드닝 패치 미적용(App 권한 없음) — docs/ops/2026-12-17_workflow-6h-limit.patch",
)
def test_collect_workflow_has_timeout_checkpoint_and_no_cancel():
    collect = _workflow("collect.yml")
    assert "timeout-minutes: 345" in collect or "timeout-minutes:" in collect
    assert "cancel-in-progress: false" in collect
    # 1단계 수집 → 체크포인트 커밋 → 2단계 분석·익스포트
    assert "python scripts/collect.py --stage collect" in collect
    assert "collection checkpoint" in collect
    assert "python scripts/collect.py --stage analyze" in collect
    assert collect.index("--stage collect") < collect.index("collection checkpoint") < collect.index("--stage analyze")
    # 단계별 타임아웃 + 내부 예산
    assert "EVENT_RADAR_TIME_BUDGET_SEC" in collect
    assert collect.count("timeout-minutes:") >= 4
    # Pages 아티팩트 전에 평문 상세 JSON 준비
    assert "materialize_site_data.py" in collect


@pytest.mark.skipif(
    not WORKFLOWS_HARDENED,
    reason="워크플로 하드닝 패치 미적용(App 권한 없음) — docs/ops/2026-12-17_workflow-6h-limit.patch",
)
def test_run_now_workflow_does_not_cancel_and_has_budget():
    run_now = _workflow("run-now.yml")
    assert "cancel-in-progress: false" in run_now
    assert "EVENT_RADAR_TIME_BUDGET_SEC" in run_now
    assert "timeout-minutes:" in run_now
    assert "materialize_site_data.py" in run_now


@pytest.mark.skipif(
    not WORKFLOWS_HARDENED,
    reason="워크플로 하드닝 패치 미적용(App 권한 없음) — docs/ops/2026-12-17_workflow-6h-limit.patch",
)
def test_deploy_pages_workflow_materializes_details():
    deploy = _workflow("deploy-pages.yml")
    assert "materialize_site_data.py --check" in deploy


def test_backfill_budget_fits_inside_the_job_limit():
    ops = json.loads((ROOT / "ops" / "backfill.json").read_text(encoding="utf-8"))
    # 백필은 파이프라인 뒤에 붙으므로 자체 예산(초)이 작아야 6시간 한도를 넘지 않는다.
    assert ops["enrich_seconds"] <= 1500
    assert ops["enrich_docs"] <= 2000
    collect = _workflow("collect.yml")
    if WORKFLOWS_HARDENED:
        assert "timeout-minutes: 30" in collect  # 백필 단계 상한


def test_workflow_hardening_patch_is_available_when_not_applied():
    """워크플로 변경을 App 이 푸시할 수 없으므로 적용용 패치를 저장소에 둔다."""
    patch = ROOT / "docs" / "ops" / "2026-12-17_workflow-6h-limit.patch"
    if WORKFLOWS_HARDENED:
        return
    text = patch.read_text(encoding="utf-8")
    assert "cancel-in-progress: false" in text
    assert "--stage collect" in text
    assert "EVENT_RADAR_TIME_BUDGET_SEC" in text
    assert "materialize_site_data.py" in text
