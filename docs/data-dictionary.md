# Event Radar Data Dictionary (데이터 명세서)

본 문서는 Event Radar 시스템에서 관리하는 모든 표준 저장소 및 배포 파일의 스키마와 필드 정의를 기술합니다.

---

## 1. Canonical Datasets (`data/canonical/`)

### 1.1 `events.csv` (표준 이벤트 마스터)
날짜가 바뀌어도 불변하는 고유 식별자 `event_id`를 기준으로 정규화된 확정형 이벤트 테이블입니다.

| 필드명 | 타입 | 필수 | 설명 | 예시 |
|---|---|---|---|---|
| `event_id` | String | Y | 이벤트 불변 고유 ID | `KR_DART_20261102000543` |
| `country` | String | Y | 대상 국가 (`KR`, `US`) | `KR` |
| `event_type` | String | Y | 표준 이벤트 코드 | `BONUS_ISSUE`, `EARNINGS` |
| `event_name` | String | Y | 사람이 읽는 이벤트 명칭 | `삼성전자 무상증자 신주배정` |
| `primary_ticker` | String | Y | 직접 당사자 종목 티커 | `005930`, `AAPL` |
| `primary_company` | String | Y | 직접 당사자 법인명 | `삼성전자` |
| `announced_at` | DateTime | Y | 시장에 최초로 알려진 시각 (ISO) | `2026-11-02T09:00:00` |
| `event_date` | Date | Y | 현재 예정된 이벤트 날짜 (YYYY-MM-DD) | `2026-11-20` |
| `event_time_context` | String | Y | `PREMARKET`, `INTRADAY`, `AFTERHOURS`, `DATE_ONLY` | `DATE_ONLY` |
| `status` | String | Y | `CONFIRMED`, `EXPECTED`, `RUMORED`, `CANCELLED` | `CONFIRMED` |
| `source_kind` | String | Y | `REGULATOR`, `EXCHANGE`, `COMPANY`, `ORGANIZER`, `SECONDARY` | `REGULATOR` |
| `source_name` | String | Y | 소스 명칭 (`DART`, `SEC`, `FDA_PDUFA` 등) | `DART` |
| `source_url` | String | N | 근거 원문 URL | `https://dart.fss.or.kr/...` |
| `source_event_uid` | String | N | 원천 제공 고유 접수/문서 번호 | `20261102000543` |
| `evidence_text` | String | N | 핵심 근거 문장 | `1주당 신주 0.5주 배정` |
| `ingest_mode` | String | Y | `AUTO`, `MANUAL`, `AUTO+MANUAL` | `AUTO` |
| `first_seen_at` | DateTime | Y | 최초 파이프라인 수집 시각 | `2026-11-02T10:00:00` |
| `last_seen_at` | DateTime | Y | 최근 정상 수집 확인 시각 | `2026-11-02T10:00:00` |
| `needs_review` | Boolean | Y | 수동 데이터와 공식 공시간 불일치 여부 | `False` |

### 1.2 `event_revisions.csv` (일정 변경 및 수정 이력)
이벤트 날짜, 상태 등이 변경될 때 누적 기록되는 revision 로그입니다.

| 필드명 | 타입 | 설명 |
|---|---|---|
| `event_id` | String | 대상 이벤트 ID |
| `revision_no` | Integer | 변경 회차 (1부터 증가) |
| `changed_at` | DateTime | 변경 감지 시각 |
| `field_name` | String | 변경된 필드 (`event_date`, `status` 등) |
| `old_value` | String | 이전 값 |
| `new_value` | String | 변경된 값 |
| `source_url` | String | 변경 근거 URL |
| `change_reason` | String | 변경 사유 |

### 1.3 `relations.csv` (경제적 연관관계 마스터)
당사자와 관련주 간의 공식적 경제 관계 테이블입니다.

| 필드명 | 타입 | 설명 |
|---|---|---|
| `relation_id` | String | 관계 고유 ID (`REL_...`) |
| `from_entity` | String | 주체 엔터티 (티커, 법인명, 아티스트명 등) |
| `to_ticker` | String | 연결되는 상장 종목 티커 |
| `relation_type` | String | 관계 성격 (`DIRECT`, `SUPPLIER`, `AGENCY`, `PUBLISHER` 등) |
| `relation_grade` | String | 등급 (`A`: 직접 당사자, `B`: 공식 경제관계 60점이상, `C`: 제외) |
| `relation_score` | Integer | 0 ~ 100점 관계 직접성 점수 |
| `relation_known_date` | Date | 시장에 관계가 공표된 날짜 (Look-ahead bias 방지) |
| `relation_start_date` | Date | 관계 유효 시작일 |
| `relation_end_date` | Date | 관계 만료일 (없으면 빈값) |
| `evidence_source` | String | 관계 증빙 출처 |
| `source_url` | String | 증빙 공시/보도 URL |
| `ingest_mode` | String | `AUTO` 또는 `MANUAL` |

---

## 2. Derived Datasets (`data/derived/`)

### 2.1 `backtest_event_returns.csv`
각 이벤트 발생 시점 전후 거래일 기준 수익률 및 초과수익률 프로파일입니다.
- `offset`: `-60` (D-60) ~ `+20` (D+20) 거래일 오프셋
- `return_from_d0`: D0 가격 대비 누적 수익률
- `benchmark_return`: 벤치마크(KOSPI / S&P500) 동기간 누적 수익률
- `abnormal_return`: `return_from_d0 - benchmark_return` (시장 초과수익률)
- `volume_ratio_20d`: 이전 20거래일 평균 거래량 대비 당일 거래량 비율

### 2.2 `strategy_summary.csv`
9대 사전 정의 진입/청산 전략 평가 결과:
- `entry_offset`, `exit_offset`, `sample_n`, `mean_return`, `median_return`, `win_rate`, `mean_abnormal_return`, `median_abnormal_return`, `stdev`, `max_loss`, `max_drawdown`, `robustness_score`.

### 2.3 `event_scores.csv`
100점 만점 Event Score 및 5대 기둥 분해 점수:
- `schedule_points` (20점), `relation_points` (20점), `edge_points` (30점), `robustness_points` (15점), `setup_points` (15점).

---

## 3. Public Web Contracts (`site/data/`)

### 3.1 `events.json`
메인 화면 목록 렌더링용 경량 JSON 배열입니다.
```json
[
  {
    "event_id": "KR_DART_20261102000543",
    "d_day": 18,
    "country": "KR",
    "ticker": "005930",
    "company": "삼성전자",
    "event_type": "BONUS_ISSUE",
    "event_name": "삼성전자 무상증자 신주배정",
    "event_date": "2026-11-20",
    "relation_grade": "A",
    "relation_score": 100,
    "event_score": 85,
    "status": "CONFIRMED",
    "source_name": "DART",
    "source_url": "https://dart.fss.or.kr/..."
  }
]
```

### 3.2 `event_details.json`
상세 분석 모달 및 페이지 렌더링용 JSON 객체입니다.
- Key: `event_id`
- Values: `revisions`, `related_securities`, `backtest_summary`, `strategy_summary`, `event_curve` (D-60~D+20 배열), `score_breakdown`, `setup`(현재 셋업 근거).

`score_breakdown.setup`은 2026-12-17부터 상수가 아니라 실제 가격 근거로 계산합니다
(`recent_runup` 공시 전 5거래일 초과수익, `volume_trend` 5/60일 거래대금, 저유동 감점). 같은 근거가
`setup` 블록(`badges`: `눌림`·`과열`·`저유동`)으로 상세 화면·레이더 카드에 그대로 실립니다.

**저장 방식(2026-12-17 변경)**: 이 파일은 89MB까지 커져 GitHub 100MB 푸시 하드리밋에 걸릴 상태라
**git 추적에서 빠졌습니다**(`.gitignore`). 저장소에는 `event_details.json.gz`(1/8 크기)만 커밋하고,
GitHub Pages 배포 워크플로가 배포 직전에 `scripts/materialize_site_data.py`로 평문을 풀어 올립니다.
따라서 배포된 사이트의 경로(`data/event_details.json`)와 프론트엔드 계약은 그대로입니다.

### 3.3 `metadata.json`
```json
{
  "generated_at": "2026-11-03T00:00:00",
  "total_events": 5,
  "kr_events": 4,
  "us_events": 1,
  "version": "1.0.0",
  "collector_status": {
    "DART": "SUCCESS",
    "SEC": "SUCCESS"
  }
}
```

### 3.4 일정 행의 선행 재료 (`leading`) — 2026-12-15

`radar/{kr,us}_schedule.json`의 각 행에는 수급·임박도 근거가 붙습니다
(`src/event_radar/leading_catalyst.py`). 자료가 없으면 `null`/`points: 0`이고
추정값을 만들지 않습니다.

```json
"leading": {
  "points": 17,
  "signals": ["거래대금 2.5배(5일/60일) +7", "52주 하단 18% +3", "D-30 이내 촉매(D-17) +4"],
  "turnover_ratio": 2.5,
  "price_position": 0.18,
  "ret20": 6.4,
  "available": true
}
```

| 가점 | 조건 |
|---|---|
| 거래대금 급증 | 5일 평균 ÷ 직전 60일 평균 3.0배 +10 / 2.0배 +7 / 1.5배 +4 (기준선 1억원 미만은 신호 없음) |
| 바닥권 수급 | 52주 범위 위치 25% 이내 + 거래대금 1.2배 +6 (단독 +3) |
| 촉매 임박 | D-7 이내 +6, D-30 이내 +4 |
| 최근 30일 공시 | 수주·자사주 소각 +4~5, 취득·CB 콜옵션·실적·승인 +2~3 (최대 6) |

합계 상한 +20이며 `impact_score`에 더해지고 `impact_breakdown`에 근거가 남습니다.
부가 필드: `window_state`(`UPCOMING`/`IN_PROGRESS` — 시작일이 지난 '12월 중' 일정의
D-Day를 0으로 두기 위해), `ticker_verified`(회사명↔티커 확인 결과, `false`면
수급 신호를 붙이지 않음).

날짜 정밀도 배수(`PRECISION_MULTIPLIER`): EXACT/WEEK 1.0, MONTH 0.95, QUARTER 0.8,
HALF_YEAR 0.7, YEAR 0.6 — '연내·내년 상반기' 추정 일정을 고영향 목록 뒤로 보냅니다.

### 3.5 5% 공시 등급의 PIT 계약 — 2026-12-15

`radar/{kr,us}_five_pct.json`의 `impact_score`·`signal_class`는 **공시일 시점에
알 수 있던 값만** 씁니다(`src/event_radar/five_pct_pricing.py`,
`src/event_radar/five_pct_signals.py`). 2026-12-15 조합 백테스트가 찾은 미래 누수
두 가지를 없앤 결과입니다.

| 필드 | 의미 | 점수 사용 |
|---|---|---|
| `disclosure_close` / `disclosure_close_date` | 공시일 종가(휴장이면 직전 가용 종가)와 그 날짜 | O (평단 괴리 기준가) |
| `price_gap_pit_pct` | 원문·추정 평단 대비 공시일 종가 괴리(%) | O (`평단 괴리` 항목) |
| `current_price` / `price_gap_pct` | 파이프라인 실행일 최신 종가와 그 대비 괴리(%) | X (화면 표시 전용) |
| `prior_track_record` | 같은 (종목, 보고자)의 **공시일 이전에 D+20이 실현된** 직전 공시 성과 `{n, avg_d20}` | O (`과거 성과` 항목) |
| `backtest` | 이 공시 자신의 D+20/D+60 사후 성과 | X (표시 전용) |

- 직전 공시의 D+20 실현일은 `five_pct_backtest`의 `latest.d20Date`(거래일)입니다.
  이 날짜가 현재 공시 접수일보다 앞서야만 그 성과를 쓸 수 있습니다.
- 이력이 없으면 `과거 성과`는 0점(`직전 공시 실적 없음`)입니다. 이 공시 자신의
  사후 수익(예: D+20 +40%)은 절대 점수에 들어가지 않습니다.
- 공시일 종가를 못 구하면(가격 프레임 없음) 가격 항목은 0점이고 등급은
  `WATCH`로 제한됩니다(추정값으로 채우지 않음).
- 매집기간 VWAP으로 평단을 추정한 행은 구조상 공시일 종가와 괴리가 0%에
  가까우므로, "평단 대비 할인" 가점은 원문 단가가 있을 때만 실질적으로 붙습니다.
