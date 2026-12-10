# 진입가·손절가·목표가 계산기 (`price_plan`)

`radar/*_five_pct.json` 의 각 신호 행에 붙는 `plan` 객체를 만드는 계산기입니다.
bb-invest(MASTER v2.0 §48~§72)의 **절차와 안전장치**를 그대로 채택하고, 원문이
"미정의"로 남긴 항목만 결정론적 수식으로 확정합니다. 같은 입력이면 항상 같은
가격이 나오며, LLM 호출·토큰은 쓰지 않습니다.

- 코드: `src/event_radar/price_plan.py`, `src/event_radar/indicators.py`
- 설정: `config/price_plan.yaml`
- 온디맨드 CLI: `python -m event_radar.price_plan_cli --ticker 001450` (이름·코드 모두)
- 파이프라인 연결: `export_radar_data(..., price_provider=...)` — `HIGH_IMPACT`/`WATCH` 행만 계산

## 고정 수식 (요약)

| 항목 | 규칙 |
|---|---|
| ATR | 최근 14봉 True Range **단순평균**(SMA). Wilder 아님 |
| 지지 후보 | 최근 60봉 일봉 저점 클러스터(1%), 저항 전환(2회 이상 닿은 고점), MA20·60·120·240 |
| 1차/2차 진입 | 1차 = 현재가 아래 최근접 **저점 지지**, 2차 = 1차 0.3 ATR 아래 다음 레벨. 50:50 |
| Chase Limit | `(Base + k×Hard)/(1+k)`, k = 최소 R/R 2.0, 호가 단위 **내림** |
| Soft Stop | 최근 10봉 상승 전환봉(종가 +3% 이상)의 저점. 없으면 10봉 최저가 |
| Hard Stop | 최근 20봉 **가장 최근 피벗 저점** − 0.1×ATR14 |
| 1차 목표 | 최근 8봉 고가 |
| 기준 목표 | 이동평균과 가격 고점(120일 전고점·52주·피벗 고점)이 1% 이내로 **2종 이상 겹치는** 가장 강한 구간, 내림 |
| R/R | (Base − 진입)/(진입 − Hard) |
| 보유 | 기본 10 / 최대 20거래일 |
| 판정 | Hard 아래 `PASS` → 지지 1개 `WAIT` → Chase 초과 `WAIT` → R/R<1 `PASS` → `BUY_*` |

## 안전장치

- **2근거 중첩**: 기준 목표는 서로 다른 종류의 저항 근거가 겹치지 않으면 아예 만들지
  않고 `plan`을 비웁니다(사유는 `meta.json`의 `markets.*.plan.skipped`에 집계).
- **이벤트는 타이밍 근거일 뿐**: 촉매 D-Day는 Entry Score 10점 항목에만 쓰이고 가격을
  만들지 않습니다(`tests/test_price_plan.py::test_event_day_only_touches_score`).
- **가짜 확률 금지**: 성공확률 대신 점수·신뢰도 등급만 냅니다.
- **현재가는 종가**: 장중 시세가 아닙니다. 계획은 관찰 초안이며 투자 추천이 아닙니다.
- **펀더멘털 손절**은 범위 밖으로 두고 `fundamental_stop: null`로 남깁니다(bb-invest 몫).

## 가격 캐시 위생

지표는 캐시의 0원 행·장중 캡처 값에 민감합니다(001450 ATR 3,711 vs 실제 1,514).

- `src/event_radar/prices/sanity.py` — 로드 시 0/결측 OHLC 보정·제외, 변경 내역 보고
- `src/event_radar/prices/repair.py` — `RepairingPriceProvider`: 최근 구간을 원천에서
  다시 받아 병합(과거 행은 보존), 실행당 종목별 1회
- `scripts/refresh_price_cache.py` — 캐시 일괄 정리(`--dirty`, `--all`, `--dry-run`)

## 검증 (2026-12-10, 001450 현대해상)

| 항목 | event-radar | bb-invest |
|---|---|---|
| 진입 | 37,100 / 36,500 (평단 36,800) | 37,100 / 36,500 (36,800) |
| Chase | 37,300 | 37,300 |
| Soft / Hard | 36,000 / 35,000 | 36,000 / 35,000 |
| T1 / Base | 39,600 / 42,000 | 39,600 / 42,000 |
| R/R | 0.63 / 2.04 / 2.89 | 0.63 / 2.04 / 2.89 |
| 판정 / 점수 | WAIT / 51 | WAIT / 48 |
