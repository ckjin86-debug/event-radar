"""DART 이벤트 백테스트 — 자사주 취득 공시(후보 1) · 임원 장내매수(후보 2).

사전 등록 규칙 (연구 보고서 8장 후보 1·2)
  · 진입: 공시 접수일 **다음 거래일 시가** (접수일 종가에 이미 반영된 갭을 먹지 않는다)
  · 청산: D+5 / D+10 / D+20 종가
  · 비용: 왕복 0.23% (수수료 0.015%×2 + 거래세 0.20%)
  · 지표: 평균·중앙값·승률·코스피 대비 초과(중앙값) — 전부 비용 후

자사주 (dart_treasury.csv)
  · 대상 action: ACQUISITION, TRUST_ACQUISITION (취득 '결정'만)
  · 제외: DISPOSAL, CANCELLATION, TRUST_TERMINATION (처분·소각·신탁해지는 매수 신호가 아니다)
  · 필터: ①공시 전 5거래일 초과수익 < 0 (저평가 국면) ②회사당 30일 내 중복 공시는 첫 건만

임원 (dart_insider_trades.csv)
  · 대상: 취득·처분 구분이 MARKET_BUY (원문 파싱 성공분만 — 미분류는 표본에서 뺀다)
  · 필터: '조용했음' = 공시 전 10거래일 초과수익이 하위 50% **그리고** 거래량 20일 평균 대비 < 1.0
  · 동일 보고자·회사 30일 내 반복 보고는 첫 건만 (분할 매수 과대표집 방지)

사용
  python scripts/backtest_dart_events.py --price-dir <디렉터리> [--out build/bt/dart_events.json]
"""
from __future__ import annotations

import argparse
import csv
import json
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

COST_ROUND_TRIP = 0.0023
HORIZONS = (5, 10, 20)


# ----------------------------------------------------------------------
def load_prices(price_dir: Path) -> tuple[dict[str, pd.DataFrame], pd.Series, dict]:
    frames: dict[str, pd.DataFrame] = {}
    bench: pd.Series = pd.Series(dtype=float)
    dropped = {"bad": 0, "short": 0}
    for path in sorted(price_dir.glob("*.csv")):
        ticker = path.stem
        try:
            df = pd.read_csv(path)
        except Exception:
            continue
        if not {"date", "open", "close", "adj_close", "volume"}.issubset(df.columns):
            continue
        if len(df) < 60:
            dropped["short"] += 1
            continue
        df["date"] = pd.to_datetime(df["date"])
        df = df.drop_duplicates("date").set_index("date").sort_index()
        if ticker == "^KS11":
            bench = df["close"].astype(float)
            continue
        if ticker.startswith("^"):
            continue
        adj = df["adj_close"].astype(float)
        if (adj <= 0).any():
            dropped["bad"] += 1
            continue
        df["adj_factor"] = adj / df["close"].replace(0, float("nan"))
        frames[ticker] = df
    return frames, bench, dropped


def _adj_open(row: pd.Series) -> float:
    return float(row["open"] * row["adj_factor"])


@dataclass
class Event:
    rcept_no: str
    ticker: str
    dt: date
    kind: str
    action: str
    who: str = ""  # 임원 보고자 (같은 사람의 분할 보고를 하나로 묶는 키)


def _read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


# ----------------------------------------------------------------------
def compute_event_return(frame: pd.DataFrame, bench: pd.Series, event_date: pd.Timestamp,
                         horizon: int) -> dict | None:
    """공시일 다음 거래일 시가 진입 → D+horizon 종가 청산 (수정주가 기준)."""
    after = frame[frame.index > event_date]
    if len(after) < horizon + 1:
        return None
    entry_row = after.iloc[0]
    exit_row = after.iloc[horizon]
    entry = _adj_open(entry_row)
    exit_price = float(exit_row["adj_close"])
    if not entry or entry <= 0 or not exit_price:
        return None
    gross = exit_price / entry - 1
    net = gross - COST_ROUND_TRIP
    b0 = bench.asof(after.index[0])
    b1 = bench.asof(after.index[horizon])
    bench_ret = float(b1 / b0 - 1) if b0 and b1 else float("nan")
    pre_window = frame[frame.index <= event_date].tail(6)
    pre_ret = float(pre_window.iloc[-1]["adj_close"] / pre_window.iloc[0]["adj_close"] - 1) \
        if len(pre_window) == 6 else float("nan")
    pre_b0 = bench.asof(pre_window.index[0]) if len(pre_window) == 6 else float("nan")
    pre_b1 = bench.asof(event_date) if len(pre_window) == 6 else float("nan")
    pre_abn = float(pre_ret - (pre_b1 / pre_b0 - 1)) if len(pre_window) == 6 else float("nan")
    vol_window = frame[frame.index <= event_date].tail(20)
    vol_ratio = float(vol_window.iloc[-1]["volume"] / vol_window["volume"].mean()) \
        if len(vol_window) == 20 and vol_window["volume"].mean() else float("nan")
    return {
        "gross": gross, "net": net, "bench": bench_ret,
        "abnormal": net - bench_ret if bench_ret == bench_ret else float("nan"),
        "pre_abnormal": pre_abn, "vol_ratio": vol_ratio,
        "entry_date": str(after.index[0].date()), "exit_date": str(after.index[horizon].date()),
    }


def summarize(records: list[dict], key: str = "net") -> dict:
    vals = [r[key] for r in records if r.get(key) is not None and r[key] == r[key]]
    abn = [r["abnormal"] for r in records if r.get("abnormal") == r["abnormal"]]
    if not vals:
        return {"n": 0}
    s = pd.Series(vals)
    out = {
        "n": len(s),
        "mean": round(float(s.mean()) * 100, 2),
        "median": round(float(s.median()) * 100, 2),
        "win": round(float((s > 0).mean()) * 100, 1),
        "p10": round(float(s.quantile(0.10)) * 100, 2),
        "p90": round(float(s.quantile(0.90)) * 100, 2),
        "mean_ex_top10pct": None,
    }
    if len(s) >= 10:
        trimmed = s[s <= s.quantile(0.90)]
        out["mean_ex_top10pct"] = round(float(trimmed.mean()) * 100, 2)
    if abn:
        a = pd.Series(abn)
        out["abnormal_median"] = round(float(a.median()) * 100, 2)
        out["abnormal_win"] = round(float((a > 0).mean()) * 100, 1)
        out["t_abnormal"] = round(float(a.mean() / (a.std() / math.sqrt(len(a)))), 2) if a.std() else None
    return out


# ----------------------------------------------------------------------
def dedupe(events: list[Event], days: int = 30, by: str = "ticker") -> list[Event]:
    seen: dict[str, date] = {}
    out = []
    for ev in sorted(events, key=lambda e: e.dt):
        key = f"{ev.ticker}|{ev.who}" if by == "ticker_who" else getattr(ev, by)
        last = seen.get(key)
        if last is not None and (ev.dt - last).days < days:
            continue
        seen[key] = ev.dt
        out.append(ev)
    return out


def _subtype(report_nm: str, action: str) -> str:
    """제목으로 '결정'과 '결과' 보고를 가른다.

    연구 보고서 4-1: 취득 '결정'과 '결과' 보고가 섞이면 노이즈가 커진다.
    결정 = 주요사항보고서(자기주식취득결정 / 신탁계약체결결정),
    결과 = 자기주식취득결과보고서(집행이 끝난 뒤의 사후 보고).
    """
    title = str(report_nm or "").replace(" ", "")
    if "결과" in title:
        return "RESULT"
    if "신탁계약체결" in title:
        return "TRUST_DECISION"
    if "결정" in title:
        return "DECISION"
    return action or "OTHER"


def treasury_events(path: Path, subtypes: set[str] | None = None) -> list[Event]:
    rows = _read_csv(path)
    evs = []
    for r in rows:
        if r.get("action") not in {"ACQUISITION", "TRUST_ACQUISITION"} or not r.get("stock_code"):
            continue
        sub = _subtype(r.get("report_nm", ""), r.get("action", ""))
        if subtypes is not None and sub not in subtypes:
            continue
        evs.append(Event(r["rcept_no"], r["stock_code"].zfill(6),
                         datetime.strptime(r["rcept_dt"][:10], "%Y-%m-%d").date(),
                         "TREASURY", sub))
    return dedupe(evs, 30, by="ticker")


def insider_events(path: Path) -> list[Event]:
    rows = _read_csv(path)
    evs = [Event(r["rcept_no"], r["stock_code"].zfill(6), datetime.strptime(r["rcept_dt"][:10], "%Y-%m-%d").date(),
                 "INSIDER", r.get("acq_type", ""), r.get("reporter", ""))
           for r in rows
           if r.get("acq_type") == "MARKET_BUY" and r.get("stock_code")]
    # 같은 임원이 30일 안에 반복 보고하면 첫 건만 (분할 매수 과대표집 방지)
    return dedupe(evs, 30, by="ticker_who")


def run_backtest(events: list[Event], frames: dict[str, pd.DataFrame], bench: pd.Series,
                 start: date, end: date, name: str) -> dict:
    results: dict[str, list[dict]] = {str(h): [] for h in HORIZONS}
    missing = 0
    used = 0
    for ev in events:
        if ev.dt < start or ev.dt > end:
            continue
        frame = frames.get(ev.ticker)
        if frame is None:
            missing += 1
            continue
        used += 1
        ts = pd.Timestamp(ev.dt)
        for h in HORIZONS:
            r = compute_event_return(frame, bench, ts, h)
            if r is not None:
                results[str(h)].append({**r, "rcept_no": ev.rcept_no, "ticker": ev.ticker,
                                        "date": str(ev.dt)})
    out = {"name": name, "events_in_range": used, "no_price_data": missing,
           "by_horizon": {h: summarize(results[h]) for h in results}}
    # 필터 적용 (자사주: 공시 전 5일 초과수익 < 0 / 임원: '조용했음')
    for h in HORIZONS:
        rows = results[str(h)]
        if name.startswith("TREASURY"):
            keep = [r for r in rows if r["pre_abnormal"] == r["pre_abnormal"] and r["pre_abnormal"] < 0]
        else:
            keep = [r for r in rows if r["vol_ratio"] == r["vol_ratio"] and r["vol_ratio"] < 1.0
                    and r["pre_abnormal"] == r["pre_abnormal"] and r["pre_abnormal"] <= 0]
        out.setdefault("filtered", {})[str(h)] = summarize(keep)
    if name == "INSIDER":
        out["buckets"] = {}
        for h in HORIZONS:
            rows = [r for r in results[str(h)] if r["pre_abnormal"] == r["pre_abnormal"]]
            if len(rows) < 10:
                out["buckets"][str(h)] = {}
                continue
            df = pd.DataFrame(rows)
            abn_rank = df["pre_abnormal"].rank(pct=True)
            bucket = []
            for i, row in df.iterrows():
                if abn_rank[i] <= 0.5 and row["vol_ratio"] < 1.0:
                    bucket.append("QUIET")
                elif abn_rank[i] >= 0.75 or row["vol_ratio"] > 1.5:
                    bucket.append("MOVED")
                else:
                    bucket.append("NORMAL")
            df["bucket"] = bucket
            out["buckets"][str(h)] = {
                b: summarize(df[df["bucket"] == b].to_dict("records")) for b in ("QUIET", "NORMAL", "MOVED")
            }
    out["car"] = car_profile(events, frames, bench, start, end)
    # 기간 분할 (D+20) — 부호 일관성 판정용
    periods = {"2017-2021": ("2017-01-01", "2021-12-31"), "2022-2026": ("2022-01-01", "2026-12-31")}
    out["by_period_d20"] = {}
    for label, (p0, p1) in periods.items():
        rows = [r for r in results["20"] if p0 <= r["date"] <= p1]
        if name.startswith("TREASURY"):
            keep = [r for r in rows if r["pre_abnormal"] == r["pre_abnormal"] and r["pre_abnormal"] < 0]
        elif name == "INSIDER":
            keep = [r for r in rows if r["vol_ratio"] == r["vol_ratio"] and r["vol_ratio"] < 1.0
                    and r["pre_abnormal"] == r["pre_abnormal"] and r["pre_abnormal"] <= 0]
        else:
            keep = rows
        out["by_period_d20"][label] = {"all": summarize(rows), "filtered": summarize(keep)}
    # 연도별 (D+20, 필터 없음)
    yearly = {}
    for r in results["20"]:
        yearly.setdefault(r["date"][:4], []).append(r)
    out["by_year_d20"] = {y: summarize(v) for y, v in sorted(yearly.items())}
    return out


def car_profile(events: list[Event], frames: dict[str, pd.DataFrame], bench: pd.Series,
                start: date, end: date, lo: int = -10, hi: int = 20) -> dict:
    """사건시점 초과수익 경로 (t=0 은 접수일 종가).

    연구 보고서 4-1(박정지·신정순)의 CAR(-5,-1) −2.1% → CAR(0,+5) +3.8% 를
    같은 방식으로 재현하기 위한 것. 일별 초과수익의 횡단면 평균·중앙값을 누적한다.
    """
    per_event: dict[int, list[float]] = {k: [] for k in range(lo, hi + 1)}
    for ev in events:
        if ev.dt < start or ev.dt > end:
            continue
        frame = frames.get(ev.ticker)
        if frame is None:
            continue
        ts = pd.Timestamp(ev.dt)
        pos = int(frame.index.searchsorted(ts))
        if pos + lo <= 0 or pos + hi >= len(frame):
            continue
        window = frame.iloc[pos + lo: pos + hi + 1]
        if len(window) < hi - lo + 1:
            continue
        rets = window["adj_close"].pct_change()
        b_rets = bench.reindex(window.index).pct_change().fillna(0.0)
        abn = (rets - b_rets).iloc[1:]
        cumulative = 0.0
        for i, (_d, val) in enumerate(abn.items()):
            if val == val:
                cumulative += float(val)
            per_event[lo + i + 1].append(cumulative)

    curve: dict[str, dict] = {}
    for offset in range(lo, hi + 1):
        vals = per_event.get(offset, [])
        if vals:
            ser = pd.Series(vals)
            curve[str(offset)] = {
                "car_mean": round(float(ser.mean()) * 100, 2),
                "car_median": round(float(ser.median()) * 100, 2),
                "n": len(vals),
            }
        else:
            curve[str(offset)] = {"car_mean": 0.0, "car_median": 0.0, "n": 0}
    return curve


def coverage(derived: Path) -> dict:
    """표본 커버리지 — 원자료가 얼마나 찼고, 취득구분이 얼마나 파싱됐는지."""
    out: dict[str, dict] = {}
    treasury = _read_csv(derived / "dart_treasury.csv")
    if treasury:
        years = sorted({r["rcept_dt"][:4] for r in treasury if r.get("rcept_dt")})
        out["treasury"] = {
            "rows": len(treasury),
            "first": min(r["rcept_dt"] for r in treasury),
            "last": max(r["rcept_dt"] for r in treasury),
            "by_year": {y: sum(1 for r in treasury if r["rcept_dt"][:4] == y) for y in years},
            "by_action": {a: sum(1 for r in treasury if r.get("action") == a)
                          for a in sorted({r.get("action", "") for r in treasury})},
        }
    insider = _read_csv(derived / "dart_insider_trades.csv")
    if insider:
        years = sorted({r["rcept_dt"][:4] for r in insider if r.get("rcept_dt")})
        parsed = [r for r in insider if r.get("detail_status") == "PARSED"]
        increases = [r for r in insider if r.get("direction") == "INCREASE"]
        inc_parsed = [r for r in increases if r.get("detail_status") == "PARSED"]
        out["insider"] = {
            "rows": len(insider),
            "first": min(r["rcept_dt"] for r in insider),
            "last": max(r["rcept_dt"] for r in insider),
            "by_year": {y: sum(1 for r in insider if r["rcept_dt"][:4] == y) for y in years},
            "direction": {d: sum(1 for r in insider if r.get("direction") == d)
                          for d in sorted({r.get("direction", "") for r in insider})},
            "detail_status": {d: sum(1 for r in insider if r.get("detail_status") == d)
                              for d in sorted({r.get("detail_status", "") for r in insider})},
            "parsed_rows": len(parsed),
            "increase_rows": len(increases),
            "increase_parsed": len(inc_parsed),
            "increase_parsed_by_type": {
                t: sum(1 for r in inc_parsed if r.get("acq_type") == t)
                for t in sorted({r.get("acq_type", "") for r in inc_parsed})
            },
        }
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--price-dir", required=True)
    ap.add_argument("--derived-dir", default="data/derived")
    ap.add_argument("--out", default="build/bt/dart_events.json")
    ap.add_argument("--start", default="2017-01-01")
    ap.add_argument("--end", default="2026-11-30")
    args = ap.parse_args()

    frames, bench, dropped = load_prices(Path(args.price_dir))
    print(f"가격 {len(frames)}종목 / 제외 {dropped} / 벤치 {len(bench)}일")
    derived = Path(args.derived_dir)
    start = datetime.strptime(args.start, "%Y-%m-%d").date()
    end = datetime.strptime(args.end, "%Y-%m-%d").date()

    results = {"meta": {"price_dir": args.price_dir, "tickers": len(frames), "dropped": dropped,
                        "cost_round_trip": COST_ROUND_TRIP, "entry": "공시 다음 거래일 시가",
                        "start": args.start, "end": args.end}}
    results["coverage"] = coverage(derived)
    groups = (
        ("TREASURY_DECISION", lambda: treasury_events(derived / "dart_treasury.csv",
                                                      {"DECISION", "TRUST_DECISION"})),
        ("TREASURY_RESULT", lambda: treasury_events(derived / "dart_treasury.csv", {"RESULT"})),
        ("TREASURY_ALL", lambda: treasury_events(derived / "dart_treasury.csv")),
        ("INSIDER", lambda: insider_events(derived / "dart_insider_trades.csv")),
    )
    for name, builder in groups:
        try:
            evs = builder()
        except Exception as exc:  # noqa: BLE001
            print(f"{name} 이벤트 생성 실패: {exc!r}")
            continue
        res = run_backtest(evs, frames, bench, start, end, name)
        results[name] = res
        print(f"\n== {name}: 총 {len(evs)}건 / 가격 있음 {res['events_in_range']} / 가격 없음 {res['no_price_data']}")
        for h, s in res["by_horizon"].items():
            f = res["filtered"][h]
            print(f"  D+{h:>2} 전체 n={s.get('n',0):4d} 중앙={s.get('median')}% 승률={s.get('win')}% "
                  f"초과중앙={s.get('abnormal_median')}% | 필터 n={f.get('n',0):4d} 중앙={f.get('median')}% "
                  f"승률={f.get('win')}% 초과중앙={f.get('abnormal_median')}%")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1))
    print(f"\n저장: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
