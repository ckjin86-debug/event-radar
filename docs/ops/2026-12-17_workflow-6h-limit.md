# 6시간 잡 한도 대응 — 워크플로 패치 안내 (2026-12-17, P0-3)

## 지금 상태

- **코드 측 보호는 이미 적용됐습니다** (`main`): 파이프라인이 자체 시간 예산
  (`EVENT_RADAR_TIME_BUDGET_SEC`, 기본 9,000초 = 2시간 30분)을 갖고, 넘기면 남은
  수집기·백테스트·5% 가격 보강을 건너뛰되 **캐노니컬 저장과 사이트 익스포트는 반드시
  수행**합니다. 예산 초과 시 기존 `data/derived/backtest_event_returns.csv` 는 덮어쓰지
  않습니다. `ops/backfill.json` 예산도 1,200초(20분)로 줄였습니다.
  → 워크플로를 고치지 않아도, 6시간에 닿기 전에 파이프라인이 스스로 끝나 커밋 단계까지
  갑니다(수집분 유실 방지).
- **워크플로 변경 3건은 아직 적용되지 않았습니다.** Pickle 의 GitHub App 에
  `.github/workflows/` 쓰기 권한이 없어 푸시가 거부됩니다:

  ```
  ! [remote rejected] HEAD -> main (refusing to allow a GitHub App to create or
    update workflow `.github/workflows/collect.yml` without `workflows` permission)
  ```

## 적용할 패치

`docs/ops/2026-12-17_workflow-6h-limit.patch` — 세 파일입니다.

1. `collect.yml`
   - `concurrency.cancel-in-progress: true` → `false` (진행 중인 실행을 죽이지 않음)
   - 잡 `timeout-minutes: 345`, 수집 140분 / 백필 30분 / 분석 130분 단계별 타임아웃
   - **수집(`--stage collect`) → 체크포인트 커밋 → 백필 → 분석(`--stage analyze`)**
     순서로 분리 (수집분을 먼저 커밋해 두고 분석을 이어감)
   - Pages 아티팩트 전 `python scripts/materialize_site_data.py`
2. `run-now.yml`
   - `cancel-in-progress: false`, 잡 150분, 파이프라인 120분, 내부 예산 6,000초
   - Pages 아티팩트 전 `materialize_site_data.py`
3. `deploy-pages.yml`
   - 체크아웃에는 `event_details.json.gz` 만 있으므로 배포 전
     `python scripts/materialize_site_data.py --check`

## 적용 방법

GitHub 웹에서 각 파일을 열어 아래 명령의 패치 내용대로 수정한 뒤 커밋하거나, 로컬에서:

```bash
cd event-radar
git apply docs/ops/2026-12-17_workflow-6h-limit.patch
git add .github/workflows
git commit -m "ci(workflows): 6시간 한도 대응 — 취소 금지·단계 분리·단계별 타임아웃"
git push origin main
```

적용 후에는 건너뛰어 두었던 워크플로 단언 테스트 3개가 자동으로 켜집니다
(`tests/test_pipeline_time_budget.py`, `tests/test_run_now_workflow.py` 의
`WORKFLOWS_HARDENED` 분기).

> 참고: `deploy-pages.yml` 의 평문 준비 단계가 없어도 상세 페이지는 열립니다 —
> `site/js/event-detail.js` 가 평문 fetch 실패 시 `event_details.json.gz` 를
> 브라우저에서 풀어 읽는 대체 경로를 갖고 있습니다. 워크플로 단계는 배포 크기와
> 속도를 위한 최적화입니다.
