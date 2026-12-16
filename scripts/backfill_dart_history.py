"""DART 장기 백필 — 자사주 취득(E001·B001) · 임원 소유보고(D002) + 취득구분 파싱.

왜 필요한가
    ``DartInsiderCollector`` 는 정기 실행에서 최근 30~180일만 본다(설계상).
    그래서 ``dart_treasury.csv`` 는 1개월, ``dart_insider_trades.csv`` 는 6개월치뿐이고,
    그 표본은 2026년 하반기 급락장 한 국면에 갇혀 있다. 이 스크립트가 과거를 채운다.

단계 (모두 재실행 안전 — rcept_no upsert)
    1) ``list``   : 3개월 창으로 나눠 ``list.json`` 을 훑어 공시 목록을 누적한다.
    2) ``corps``  : OpenDART ``corpCode.xml`` 의 상장사 전체에 ``elestock.json`` 을 걸어
                    회사별 최근 2년 소유 변동(주식수·증감)을 누적한다.
    3) ``docs``   : 원문 세부변동내역에서 **취득·처분 구분**(장내매수/스톡옵션/증여…)을
                    파싱해 채운다. 예산(건수·초) 안에서만 돌고, 남은 건 다음 실행이 잇는다.
                    정렬은 rcept_no 해시 — 어디서 끊겨도 연도가 골고루 찬다.

상태
    ``data/derived/.backfill_state.json`` 에 단계별 진행·소요를 남긴다. 파일이 곧 재개 지점이다.
    하나의 단계가 실패해도 다음 단계·다음 실행에 영향을 주지 않는다.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import sys
import time
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from event_radar.collectors.dart_insider import (  # noqa: E402
    DartInsiderCollector,
    INSIDER_CSV_NAME,
    INSIDER_FIELDS,
    TREASURY_CSV_NAME,
    TREASURY_FIELDS,
    INSIDER_FEED,
    TREASURY_FEEDS,
    _is_treasury_row,
    _text,
)
from event_radar.collectors.insider_detail import fetch_insider_detail  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DART_CORP_URL = "https://opendart.fss.or.kr/api/corpCode.xml"
STATE_NAME = ".backfill_state.json"


def _log(msg: str) -> None:
    print(f"[backfill {datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def _load_state(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
    return {}


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def _read_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _windows(start: datetime, end: datetime, days: int) -> list[tuple[datetime, datetime]]:
    out = []
    cursor = start
    while cursor < end:
        stop = min(cursor + timedelta(days=days), end)
        out.append((cursor, stop))
        cursor = stop
    return out


# ----------------------------------------------------------------------
# 단계 1 — 목록 백필
# ----------------------------------------------------------------------
def stage_list(collector: DartInsiderCollector, treasury_start: datetime,
               insider_start: datetime, end: datetime,
               window_days: int, max_pages: int, include_treasury: bool,
               include_insider: bool, state: dict) -> dict:
    collector.max_pages = max(max_pages, collector.max_pages)
    origins = [d for d, on in ((treasury_start, include_treasury), (insider_start, include_insider)) if on]
    if not origins:
        return {}
    start = min(origins)
    windows = _windows(start, end, window_days)
    stats = {"windows": len(windows), "treasury_rows": 0, "insider_rows": 0,
             "list_calls_failed": 0, "truncated_queries": 0}
    _log(f"list 백필: {start.date()} ~ {end.date()} / {len(windows)}창 / max_pages={max_pages}")

    treasury_buffer: list[dict] = []
    insider_buffer: list[dict] = []
    for i, (w_start, w_end) in enumerate(windows, 1):
        if include_treasury and w_start >= treasury_start:
            for feed in TREASURY_FEEDS:
                rows = collector._list_rows(feed, w_start, w_end)
                if not rows:
                    stats["list_calls_failed"] += 1
                for row in rows:
                    if not _is_treasury_row(row.get("report_nm", "")):
                        continue
                    rec = collector._treasury_record(row)
                    if rec["rcept_no"]:
                        treasury_buffer.append(rec)
        if include_insider and w_start >= insider_start:
            rows = collector._list_rows(INSIDER_FEED, w_start, w_end)
            if not rows:
                stats["list_calls_failed"] += 1
            for row in rows:
                rec = collector._insider_record(row, {})
                if rec["rcept_no"]:
                    # 상세를 못 붙인 행: 증감 미확인(추정하지 않는다).
                    rec["direction"] = rec.get("direction") or "UNKNOWN"
                    insider_buffer.append(rec)
        if i % 4 == 0 or i == len(windows):
            stats["treasury_rows"] += collector._upsert_csv(
                TREASURY_CSV_NAME, treasury_buffer, TREASURY_FIELDS)
            stats["insider_rows"] += collector._upsert_csv(
                INSIDER_CSV_NAME, insider_buffer, INSIDER_FIELDS)
            treasury_buffer, insider_buffer = [], []
            _log(f"  {i}/{len(windows)} 창 — treasury={stats['treasury_rows']} insider={stats['insider_rows']}")
        stats["truncated_queries"] = collector.truncated_queries
        state["list"] = {"last_window_end": w_end.date().isoformat(), **stats}
        _save_state(collector.derived_dir / STATE_NAME, state)
    return stats


# ----------------------------------------------------------------------
# 단계 2 — 회사별 elestock 훑기 (최근 2년)
# ----------------------------------------------------------------------
def _listed_corp_codes(api_key: str, session, timeout: int) -> list[str]:
    """corpCode.xml(ZIP) → 상장사 corp_code 목록. 실패하면 빈 목록."""
    try:
        resp = session.get(DART_CORP_URL, params={"crtfc_key": api_key}, timeout=timeout)
        if getattr(resp, "status_code", 0) != 200:
            return []
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            name = next((n for n in zf.namelist() if n.upper().endswith(".XML")), None)
            if name is None:
                return []
            raw = zf.read(name).decode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        _log(f"corpCode 실패: {exc}")
        return []
    codes = []
    for chunk in raw.split("<list>"):
        if "<corp_code>" not in chunk:
            continue
        code = chunk.split("<corp_code>")[1].split("</corp_code>")[0].strip()
        stock = ""
        if "<stock_code>" in chunk:
            stock = chunk.split("<stock_code>")[1].split("</stock_code>")[0].strip()
        if code and stock:
            codes.append(code)
    return codes


def stage_corps(collector: DartInsiderCollector, api_key: str, state: dict,
                budget_corps: int) -> dict:
    codes = _listed_corp_codes(api_key, collector.session, collector.timeout)
    done = set(state.get("corps", {}).get("done", []))
    todo = [c for c in codes if c not in done][:budget_corps]
    stats = {"corps_total": len(codes), "corps_done_before": len(done),
             "corps_processed": 0, "rows": 0}
    _log(f"corps 훑기: 상장사 {len(codes)}곳 / 남은 {len(todo)}곳")
    buffer: list[dict] = []
    for i, corp_code in enumerate(todo, 1):
        details = collector._elestock_rows(corp_code)
        for detail in details:
            rec = collector._insider_record({"corp_code": corp_code}, detail)
            if rec["rcept_no"]:
                buffer.append(rec)
        done.add(corp_code)
        stats["corps_processed"] += 1
        if i % 100 == 0 or i == len(todo):
            stats["rows"] = collector._upsert_csv(INSIDER_CSV_NAME, buffer, INSIDER_FIELDS)
            buffer = []
            state["corps"] = {"done": sorted(done)[:20000], **stats}
            _save_state(collector.derived_dir / STATE_NAME, state)
            _log(f"  {i}/{len(todo)} — 누적 {stats['rows']}행")
    return stats


# ----------------------------------------------------------------------
# 단계 3 — 원문 취득구분 파싱 (예산제)
# ----------------------------------------------------------------------
def _spread_key(rcept_no: str) -> str:
    return hashlib.md5(str(rcept_no).encode()).hexdigest()


def stage_docs(collector: DartInsiderCollector, state: dict, max_docs: int,
               max_seconds: float) -> dict:
    path = collector.derived_dir / INSIDER_CSV_NAME
    rows = _read_rows(path)
    pending = [r for r in rows
               if _text(r.get("stock_code")) and not _text(r.get("detail_status"))]
    # 장내매수 후보(증가) 를 먼저, 그 다음은 해시 순서로 연도를 고루.
    pending.sort(key=lambda r: (r.get("direction") != "INCREASE", _spread_key(r.get("rcept_no"))))
    stats = {"pending_before": len(pending), "parsed": 0, "no_table": 0, "failed": 0,
             "skipped_budget": 0, "market_buy": 0}
    started = time.time()
    batch: list[dict] = []
    by_no = {r["rcept_no"]: r for r in rows}
    for row in pending:
        if stats["parsed"] + stats["no_table"] + stats["failed"] >= max_docs:
            stats["skipped_budget"] = len(pending) - (stats["parsed"] + stats["no_table"] + stats["failed"])
            break
        if time.time() - started > max_seconds:
            stats["skipped_budget"] = len(pending) - (stats["parsed"] + stats["no_table"] + stats["failed"])
            break
        detail = fetch_insider_detail(row["rcept_no"], timeout=collector.timeout)
        status = detail.get("doc_status", "FETCH_FAILED")
        target = by_no[row["rcept_no"]]
        target["acq_type"] = _text(detail.get("acq_type"))
        target["acq_reason"] = _text(detail.get("acq_reasons"))
        target["detail_status"] = status
        total_delta = sum(int(r["delta"]) for r in detail.get("rows", []))
        if detail.get("rows"):
            target["shares_delta"] = total_delta
            target["direction"] = "INCREASE" if total_delta > 0 else (
                "DECREASE" if total_delta < 0 else "UNCHANGED")
        if status == "PARSED":
            stats["parsed"] += 1
            if detail.get("acq_type") == "MARKET_BUY":
                stats["market_buy"] += 1
        elif status == "NO_TABLE":
            stats["no_table"] += 1
        else:
            stats["failed"] += 1
        batch.append(target)
        if len(batch) >= 100:
            collector._upsert_csv(INSIDER_CSV_NAME, batch, INSIDER_FIELDS)
            batch = []
            state["docs"] = dict(stats)
            _save_state(collector.derived_dir / STATE_NAME, state)
            _log(f"  docs {stats['parsed']}파싱/{stats['no_table']}표없음/{stats['failed']}실패 "
                 f"({time.time() - started:.0f}s)")
        collector._pause()
    if batch:
        collector._upsert_csv(INSIDER_CSV_NAME, batch, INSIDER_FIELDS)
    state["docs"] = dict(stats)
    _save_state(collector.derived_dir / STATE_NAME, state)
    _log(f"docs 완료: {stats}")
    return stats


# ----------------------------------------------------------------------
def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="DART 장기 백필 (자사주·임원)")
    ap.add_argument("--stages", default="list,corps,docs")
    ap.add_argument("--treasury-start", default="2015-01-01")
    ap.add_argument("--insider-start", default="2019-01-01")
    ap.add_argument("--end", default=None)
    ap.add_argument("--window-days", type=int, default=90)
    ap.add_argument("--max-pages", type=int, default=60)
    ap.add_argument("--pause", type=float, default=None)
    ap.add_argument("--enrich-docs", type=int, default=0)
    ap.add_argument("--enrich-seconds", type=float, default=0.0)
    ap.add_argument("--corps-budget", type=int, default=100000)
    ap.add_argument("--derived-dir", default=str(ROOT / "data" / "derived"))
    ap.add_argument("--skip-treasury", action="store_true")
    ap.add_argument("--skip-insider", action="store_true")
    args = ap.parse_args(argv)

    api_key = os.getenv("DART_API_KEY", "").strip()
    if not api_key:
        _log("DART_API_KEY 없음 — 백필 생략")
        return 0

    end = datetime.strptime(args.end, "%Y-%m-%d") if args.end else datetime.now()
    derived = Path(args.derived_dir)
    derived.mkdir(parents=True, exist_ok=True)
    state_path = derived / STATE_NAME
    state = _load_state(state_path)

    collector = DartInsiderCollector(
        api_key=api_key,
        derived_dir=derived,
        max_pages=args.max_pages,
        request_pause=args.pause if args.pause is not None else 0.12,
    )
    stages = [s.strip() for s in args.stages.split(",") if s.strip()]
    started = time.time()

    fail_safe = (lambda fn, *a, **k: _safe(fn, *a, **k))
    if "list" in stages:
        fail_safe(
            stage_list, collector,
            datetime.strptime(args.treasury_start, "%Y-%m-%d"),
            datetime.strptime(args.insider_start, "%Y-%m-%d"), end,
            args.window_days, args.max_pages,
            not args.skip_treasury, not args.skip_insider, state,
        )
    if "corps" in stages and not args.skip_insider:
        fail_safe(stage_corps, collector, api_key, state, args.corps_budget)
    if "docs" in stages and not args.skip_insider and args.enrich_docs > 0:
        fail_safe(stage_docs, collector, state, args.enrich_docs, args.enrich_seconds)

    state["last_run"] = {
        "at": datetime.now().isoformat(timespec="seconds"),
        "stages": stages,
        "elapsed_sec": round(time.time() - started, 1),
    }
    _save_state(state_path, state)
    _log(f"완료 {state['last_run']}")
    return 0


def _safe(fn, *args, **kwargs) -> dict:
    try:
        return fn(*args, **kwargs) or {}
    except Exception as exc:  # noqa: BLE001 — 백필 실패가 수집 파이프라인을 멈추면 안 된다
        _log(f"{fn.__name__} 실패: {exc!r}")
        return {"error": repr(exc)}


if __name__ == "__main__":
    raise SystemExit(main())
