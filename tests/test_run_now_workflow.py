from pathlib import Path


def _workflow(name: str) -> str:
    root = Path(__file__).resolve().parents[1]
    return (root / ".github" / "workflows" / name).read_text(encoding="utf-8")


def test_run_now_workflow_only_auto_triggers_from_sentinel_path():
    workflow = _workflow("run-now.yml")

    assert 'paths:' in workflow
    assert 'ops/run-now.txt' in workflow
    assert 'data/' not in workflow.split('workflow_dispatch:')[0]
    assert 'python scripts/collect.py' in workflow
    assert '[skip ci]' not in workflow.lower()


def test_run_now_uses_fast_refresh_without_price_refetch():
    workflow = _workflow("run-now.yml")
    assert "python scripts/collect.py --skip-price-fetch" in workflow


def test_collection_workflows_deploy_pages_in_same_run():
    for name in ("run-now.yml", "collect.yml"):
        workflow = _workflow(name)
        assert "actions/configure-pages@v5" in workflow
        assert "actions/upload-pages-artifact@v3" in workflow
        assert "actions/deploy-pages@v4" in workflow
        assert 'path: "site/"' in workflow


def test_collection_job_does_not_hold_pages_environment_while_collecting():
    for name in ("run-now.yml", "collect.yml"):
        workflow = _workflow(name)
        assert "collect-and-update:" in workflow
        assert "deploy-pages:" in workflow
        collect_block = workflow.split("collect-and-update:", 1)[1].split("deploy-pages:", 1)[0]
        deploy_block = workflow.split("deploy-pages:", 1)[1]
        assert "environment:" not in collect_block
        assert "needs: collect-and-update" in deploy_block
        assert "environment:" in deploy_block
        assert "name: github-pages" in deploy_block
        assert "actions/deploy-pages@v4" in deploy_block


def test_fast_refresh_has_independent_concurrency_from_full_collection():
    """2026-12-17: 진행 중인 실행을 죽이지 않는다(취소 → 대기).

    취소된 실행은 커밋·배포 단계에 도달하지 못해 그 실행의 수집분이 사라진다
    (실행 49881878650). 그룹은 여전히 분리해 수동 실행과 정기 실행이 서로의
    큐를 막지 않게 한다.
    """
    run_now = _workflow("run-now.yml")
    scheduled = _workflow("collect.yml")

    assert "concurrency:" in run_now
    assert "group: event-radar-targeted-refresh-v3" in run_now
    assert "cancel-in-progress:" in run_now

    assert "concurrency:" in scheduled
    assert "group: event-radar-collection" in scheduled
    assert "cancel-in-progress:" in scheduled

    # 취소 대신 대기(cancel-in-progress: false)로 바꾸는 워크플로 패치는
    # docs/ops/2026-12-17_workflow-6h-limit.patch 로 적용한다(GitHub App 은
    # .github/workflows 를 푸시할 권한이 없다). 적용되면 값이 false 여야 한다.
    hardened = "python scripts/collect.py --stage collect" in scheduled
    if hardened:
        assert "cancel-in-progress: false" in run_now
        assert "cancel-in-progress: false" in scheduled
