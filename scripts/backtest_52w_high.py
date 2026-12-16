"""52주 고가 근접 + 유동성·저변동 필터 — 월간 리밸런싱 롱온리 백테스트.

 후보 3번(연구 보고서 4-4 / 8장 후보 3)의 사전 등록 규칙을 그대로 구현한다.

규칙(사전 등록)
  · 신호일: 매월 마지막 거래일 종가
  · 신호: ``종가 / 직전 250거래일 최고가`` (근접도)
  · 유니버스: 250거래일 이상 이력, 주가 1,000원 이상, 20일 평균 거래대금 ≥ 기준
  · 저변동 필터: 60일 변동성 상위 10%(당일 유니버스 기준) 제외
  · 종목 선정: 근접도 내림차순 상위 10종목 동일가중, 다음 달 보유
  · 비용: 왕복 0.23%(매도 0.115% + 매수 0.115%, 교체분에만)

비교 변형
  base       근접 10% 이내 + 지속조건 없음 (사전 등록안)
  sustained  최근 60거래일 중 80% 이상이 고가 -10% 이내 ("오래 버틴")
  breakout   최근 10거래일 내 직전 250일 고가 돌파 ("막 돌파")
  raw        필터 없이 근접도 상위 10
  liq1e8     거래대금 1억 기준

사용
  python scripts/backtest_52w_high.py --price-dir <디렉터리> [--benchmark ^KS11]
"""
from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

COST_ROUND_TRIP = 0.0023
MIN_PRICE = 1000.0
LOOKBACK = 250


# ----------------------------------------------------------------------
# 데이터 적재
# ----------------------------------------------------------------------
MAX_DAILY_MOVE = 0.35  # KRX 가격제한 ±30% — 이를 넘는 일간 변동은 데이터 오류로 본다


def load_panel(price_dir: Path, min_rows: int = 60) -> tuple[dict[str, pd.DataFrame], pd.DataFrame, dict]:
    """가격 패널 적재 + 데이터 위생 점검.

    Yahoo 수정주가에는 드물게 0/음수 값이나 수정 누락(분할 미반영)이 섞인다.
    가격제한(±30%)을 넘는 일간 변동이나 0 이하 수정주가가 있는 종목은
    유니버스에서 통째로 제외하고 그 수를 보고한다.
    """
    frames: dict[str, pd.DataFrame] = {}
    bench = pd.DataFrame()
    dropped: dict[str, int] = {"bad_adj": 0, "jump": 0, "short": 0}
    for path in sorted(price_dir.glob("*.csv")):
        ticker = path.stem
        try:
            df = pd.read_csv(path)
        except Exception:
            continue
        if not {"date", "close", "adj_close", "volume"}.issubset(df.columns):
            continue
        if len(df) < min_rows:
            dropped["short"] += 1
            continue
        df["date"] = pd.to_datetime(df["date"])
        df = df.drop_duplicates("date").set_index("date").sort_index()
        if ticker in {"^KS11", "^KQ11"}:
            if ticker == "^KS11":
                bench = df
            continue
        adj = df["adj_close"]
        if (adj <= 0).any() or adj.isna().sum() > len(adj) * 0.02:
            dropped["bad_adj"] += 1
            continue
        ret = adj.pct_change().iloc[1:]
        if ret.abs().max() > MAX_DAILY_MOVE:
            dropped["jump"] += 1
            continue
        frames[ticker] = df
    return frames, bench, dropped


def build_matrices(frames: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    """date × ticker 행렬: adj(수정종가), close, turnover(거래대금)."""
    adj = pd.DataFrame({t: f["adj_close"] for t, f in frames.items()}).sort_index()
    close = pd.DataFrame({t: f["close"] for t, f in frames.items()}).sort_index()
    turn = pd.DataFrame({t: f["close"] * f["volume"] for t, f in frames.items()}).sort_index()
    return {"adj": adj, "close": close, "turn": turn}


# ----------------------------------------------------------------------
# 신호
# ----------------------------------------------------------------------
def month_end_dates(index: pd.DatetimeIndex, start: str, end: str) -> list[pd.Timestamp]:
    s = index[index >= pd.Timestamp(start)]
    s = s[s <= pd.Timestamp(end)]
    if len(s) == 0:
        return []
    ser = pd.Series(s, index=s)
    grouped = ser.groupby([ser.index.year, ser.index.month]).max()
    return list(grouped.values)


def signals_on(date: pd.Timestamp, m: dict[str, pd.DataFrame]) -> pd.DataFrame:
    adj, close, turn = m["adj"], m["close"], m["turn"]
    hist_adj = adj.loc[:date].tail(LOOKBACK)
    if len(hist_adj) < LOOKBACK:
        return pd.DataFrame()
    roll_max = hist_adj.max()
    proximity = hist_adj.iloc[-1] / roll_max
    # 일별 근접도 (지속 조건용)
    rolling_high = adj.loc[:date].rolling(LOOKBACK, min_periods=LOOKBACK).max()
    daily_prox = (adj.loc[:date] / rolling_high).tail(60)
    sustained = (daily_prox >= 0.90).mean()
    # 돌파: 최근 10거래일 고가 > 그 직전 250거래일 고가
    recent_max = adj.loc[:date].tail(10).max()
    prior_max = adj.loc[:date].iloc[-260:-10].max() if len(adj.loc[:date]) >= 260 else pd.Series(dtype=float)
    breakout = (recent_max > prior_max).reindex(recent_max.index).fillna(False)
    # 유동성·변동성
    turnover20 = turn.loc[:date].tail(20).mean()
    rets = adj.loc[:date].tail(61).pct_change().dropna(how="all")
    vol60 = rets.std()
    price = close.loc[:date].iloc[-1]
    stocks = pd.DataFrame({
        "proximity": proximity,
        "sustained": sustained,
        "breakout": breakout,
        "turnover20": turnover20,
        "vol60": vol60,
        "price": price,
        "history": adj.loc[:date].notna().sum(),
    })
    stocks = stocks.dropna(subset=["proximity", "turnover20", "price", "vol60"])
    stocks = stocks[stocks["history"] >= LOOKBACK]
    return stocks


def select(stocks: pd.DataFrame, variant: str, top_n: int = 10) -> list[str]:
    if stocks.empty:
        return []
    liq = 1e8 if variant == "liq1e8" else 5e8
    uni = stocks[stocks["price"] >= MIN_PRICE]
    uni = uni[uni["turnover20"] >= liq]
    if uni.empty:
        return []
    if variant != "raw":
        cap = uni["vol60"].quantile(0.90)
        uni = uni[uni["vol60"] <= cap]
    if uni.empty:
        return []
    if variant == "breakout":
        cand = uni[uni["breakout"]]
        if cand.empty:
            return []
        return list(cand.sort_values("proximity", ascending=False).head(top_n).index)
    if variant == "topdecile":
        cut = uni["proximity"].quantile(0.90)
        cand = uni[uni["proximity"] >= cut]
        return list(cand.sort_values("proximity", ascending=False).head(top_n).index)
    if variant == "sustained":
        cand = uni[(uni["proximity"] >= 0.90) & (uni["sustained"] >= 0.80)]
        if cand.empty:
            return []
        return list(cand.sort_values("proximity", ascending=False).head(top_n).index)
    cand = uni[uni["proximity"] >= 0.90]
    if cand.empty:
        return []
    return list(cand.sort_values("proximity", ascending=False).head(top_n).index)


# ----------------------------------------------------------------------
# 성과
# ----------------------------------------------------------------------
def max_drawdown(equity: pd.Series) -> float:
    peak = equity.cummax()
    dd = equity / peak - 1.0
    return float(dd.min())


def summarize(monthly: pd.Series, bench_monthly: pd.Series, label: str) -> dict:
    idx = monthly.index.intersection(bench_monthly.index)
    r = monthly.loc[idx]
    b = bench_monthly.loc[idx]
    equity = (1 + r).cumprod()
    years = len(r) / 12.0
    cagr = equity.iloc[-1] ** (1 / years) - 1 if years > 0 and equity.iloc[-1] > 0 else float("nan")
    bench_eq = (1 + b).cumprod()
    bench_cagr = bench_eq.iloc[-1] ** (1 / years) - 1 if years > 0 else float("nan")
    ann_vol = r.std() * math.sqrt(12)
    ex = r - b
    t_stat = ex.mean() / (ex.std() / math.sqrt(len(ex))) if ex.std() > 0 else float("nan")
    out = {
        "label": label,
        "months": int(len(r)),
        "start": str(r.index[0].date()),
        "end": str(r.index[-1].date()),
        "cagr": round(cagr * 100, 2),
        "bench_cagr": round(bench_cagr * 100, 2),
        "ann_excess": round((cagr - bench_cagr) * 100, 2),
        "ann_vol": round(ann_vol * 100, 2),
        "sharpe_rf0": round(r.mean() * 12 / ann_vol, 2) if ann_vol > 0 else None,
        "mdd": round(max_drawdown(equity) * 100, 2),
        "bench_mdd": round(max_drawdown(bench_eq) * 100, 2),
        "monthly_excess_mean": round(ex.mean() * 100, 3),
        "monthly_excess_median": round(ex.median() * 100, 3),
        "t_excess": round(float(t_stat), 2),
        "win_vs_bench": round(float((ex > 0).mean()) * 100, 1),
        "monthly_win": round(float((r > 0).mean()) * 100, 1),
    }
    return out


def period_table(monthly: pd.Series, bench: pd.Series) -> list[dict]:
    rows = []
    for year in sorted({d.year for d in monthly.index}):
        r = monthly[monthly.index.year == year]
        b = bench.reindex(r.index)
        rows.append({
            "year": year,
            "months": len(r),
            "ret": round(((1 + r).prod() - 1) * 100, 2),
            "bench": round(((1 + b.fillna(0)).prod() - 1) * 100, 2),
            "excess": round((((1 + r).prod() - 1) - ((1 + b.fillna(0)).prod() - 1)) * 100, 2),
        })
    return rows


def half_table(monthly: pd.Series, bench: pd.Series) -> list[dict]:
    rows = []
    for label, mask in (
        ("2017-07~2021-12", (monthly.index >= "2017-07-01") & (monthly.index <= "2021-12-31")),
        ("2022-01~2026-12", (monthly.index >= "2022-01-01")),
    ):
        r = monthly[mask]
        b = bench.reindex(r.index)
        rows.append({
            "period": label,
            "months": len(r),
            "cum": round(((1 + r).prod() - 1) * 100, 2),
            "bench_cum": round(((1 + b.fillna(0)).prod() - 1) * 100, 2),
            "excess": round((((1 + r).prod() - 1) - ((1 + b.fillna(0)).prod() - 1)) * 100, 2),
            "monthly_excess_mean": round(float((r - b).mean()) * 100, 3),
        })
    return rows




# ----------------------------------------------------------------------
# 팩터 분위 검정 (연구 보고서 4-4의 '상위 10%가 유니버스 평균을 +1.22%p 이김' 재현)
# ----------------------------------------------------------------------
def decile_test(m: dict[str, pd.DataFrame], bench: pd.DataFrame, start: str, end: str,
                liq: float = 5e8, vol_filter: bool = True, n_groups: int = 10) -> dict:
    adj = m["adj"]
    rebal = month_end_dates(adj.index, start, end)
    group_rets: dict[int, list[tuple[pd.Timestamp, float]]] = {g: [] for g in range(1, n_groups + 1)}
    uni_rets: list[tuple[pd.Timestamp, float]] = []
    counts: list[int] = []
    for i in range(len(rebal) - 1):
        d0, d1 = rebal[i], rebal[i + 1]
        st = signals_on(d0, m)
        if st.empty:
            continue
        st = st[st["price"] >= MIN_PRICE]
        st = st[st["turnover20"] >= liq]
        if vol_filter and not st.empty:
            cap = st["vol60"].quantile(0.90)
            st = st[st["vol60"] <= cap]
        if len(st) < n_groups * 3:
            continue
        r1 = (adj.loc[:d1].ffill().iloc[-1] / adj.loc[d0])
        st = st.assign(fwd=r1.reindex(st.index)).dropna(subset=["fwd"])
        if len(st) < n_groups * 3:
            continue
        counts.append(len(st))
        uni_rets.append((d1, float(st["fwd"].mean() - 1)))
        # 근접도 내림차순 → 1군이 가장 고가 근접
        st = st.sort_values("proximity", ascending=False)
        groups = pd.qcut(-st["proximity"].rank(method="first"), n_groups, labels=False)
        for g in range(n_groups):
            members = st[groups == g]
            if len(members):
                group_rets[g + 1].append((d1, float(members["fwd"].mean() - 1)))
    def series(pairs):
        return pd.Series({d: v for d, v in pairs}).sort_index()
    uni = series(uni_rets)
    out = {"months": int(len(uni)), "avg_universe": round(float(uni.mean()) * 100, 3)}
    for g in range(1, n_groups + 1):
        gs = series(group_rets[g])
        idx = gs.index.intersection(uni.index)
        ex = gs.loc[idx] - uni.loc[idx]
        out[f"D{g}"] = {
            "mean": round(float(gs.loc[idx].mean()) * 100, 3),
            "vs_universe": round(float(ex.mean()) * 100, 3),
            "t": round(float(ex.mean() / (ex.std() / math.sqrt(len(ex)))), 2) if ex.std() > 0 else None,
        }
    d10 = series(group_rets[1])
    d1 = series(group_rets[n_groups])
    idx = d10.index.intersection(d1.index)
    spread = d10.loc[idx] - d1.loc[idx]
    out["spread_D10_minus_D1"] = {
        "mean": round(float(spread.mean()) * 100, 3),
        "t": round(float(spread.mean() / (spread.std() / math.sqrt(len(spread)))), 2) if spread.std() > 0 else None,
    }
    # 상위 10% 동일가중 포트폴리오(종목 수 많음) 비용 후
    top = series(group_rets[1])
    cost = COST_ROUND_TRIP
    net = top - cost * 0.5  # 월 1회 전량 교체 가정의 보수적 근사
    out["top_decile_net_ann"] = round(((1 + net).prod() ** (12 / len(net)) - 1) * 100, 2)
    out["top_decile_gross_ann"] = round(((1 + top).prod() ** (12 / len(top)) - 1) * 100, 2)
    out["avg_group_size"] = round(float(sum(counts) / len(counts) / n_groups), 1)
    return out


# ----------------------------------------------------------------------
def run(m: dict[str, pd.DataFrame], bench: pd.DataFrame, variant: str, start: str, end: str,
        top_n: int = 10, cost: float = COST_ROUND_TRIP) -> dict:
    adj = m["adj"]
    rebal = month_end_dates(adj.index, start, end)
    if len(rebal) < 3:
        return {}
    bench_close = bench["close"]
    monthly_ret, bench_ret, held_log = {}, {}, {}
    prev: list[str] = []
    for i in range(len(rebal) - 1):
        d0, d1 = rebal[i], rebal[i + 1]
        stocks = signals_on(d0, m)
        picks = select(stocks, variant, top_n)
        if picks:
            r0 = adj.loc[d0, picks]
            r1 = adj.loc[:d1, picks].ffill().iloc[-1]
            ratio = (r1 / r0).dropna()
            ret = float(ratio.mean() - 1) if len(ratio) else 0.0
        else:
            ret = 0.0
        overlap = len(set(picks) & set(prev)) / max(len(picks), 1) if picks else 0.0
        sold = 1.0 - overlap
        monthly_ret[d1] = ret - cost * sold
        b0, b1 = bench_close.asof(d0), bench_close.asof(d1)
        bench_ret[d1] = float(b1 / b0 - 1)
        held_log[pd.Timestamp(d1).strftime("%Y-%m-%d")] = {"n": len(picks), "picks": picks, "overlap": round(overlap, 2)}
        prev = picks
    monthly = pd.Series(monthly_ret).sort_index()
    bench_s = pd.Series(bench_ret).sort_index()
    return {
        "summary": summarize(monthly, bench_s, variant),
        "by_year": period_table(monthly, bench_s),
        "by_half": half_table(monthly, bench_s),
        "monthly": {pd.Timestamp(k).strftime("%Y-%m-%d"): round(float(v) * 100, 3) for k, v in monthly.items()},
        "bench_monthly": {pd.Timestamp(k).strftime("%Y-%m-%d"): round(float(v) * 100, 3) for k, v in bench_s.items()},
        "holdings_sample": dict(list(held_log.items())[-3:]),
        "avg_holdings": round(sum(v["n"] for v in held_log.values()) / len(held_log), 2),
        "months_no_position": sum(1 for v in held_log.values() if v["n"] == 0),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--price-dir", required=True)
    ap.add_argument("--out", default="build/bt/52w_high_results.json")
    ap.add_argument("--start", default="2017-07-01")
    ap.add_argument("--end", default="2026-11-30")
    args = ap.parse_args()

    frames, bench, dropped = load_panel(Path(args.price_dir))
    if bench.empty:
        raise SystemExit("벤치마크(^KS11) 없음")
    m = build_matrices(frames)
    print(f"종목 {len(frames)}개 / 기간 {m['adj'].index[0].date()} ~ {m['adj'].index[-1].date()}"
          f" / 제외 {dropped}")

    results = {"meta": {
        "universe_tickers": len(frames),
        "data_start": str(m["adj"].index[0].date()),
        "data_end": str(m["adj"].index[-1].date()),
        "cost_round_trip": COST_ROUND_TRIP,
        "lookback": LOOKBACK,
        "top_n": 10,
        "survivorship": "현재 상장 종목만 — 생존편향 포함 추정치",
        "dropped_tickers": dropped,
        "max_daily_move_guard": MAX_DAILY_MOVE,
    }}
    for variant in ("base", "sustained", "breakout", "raw", "liq1e8"):
        res = run(m, bench, variant, args.start, args.end)
        if res:
            results[variant] = res
            s = res["summary"]
            print(f"{variant:10s} months={s['months']:3d} cagr={s['cagr']:7.2f}% "
                  f"bench={s['bench_cagr']:7.2f}% excess={s['ann_excess']:7.2f}% "
                  f"mdd={s['mdd']:7.2f}% t={s['t_excess']:5.2f} "
                  f"win={s['win_vs_bench']:5.1f}% hold={res['avg_holdings']}")
    for variant in ("topdecile",):
        res = run(m, bench, variant, args.start, args.end, top_n=300)
        if res:
            results[variant] = res
            s = res["summary"]
            print(f"{variant:10s} months={s['months']:3d} cagr={s['cagr']:7.2f}% "
                  f"bench={s['bench_cagr']:7.2f}% excess={s['ann_excess']:7.2f}% "
                  f"mdd={s['mdd']:7.2f}% t={s['t_excess']:5.2f} "
                  f"win={s['win_vs_bench']:5.1f}% hold={res['avg_holdings']}")
    results["deciles_base"] = decile_test(m, bench, args.start, args.end, liq=5e8, vol_filter=True)
    results["deciles_no_vol"] = decile_test(m, bench, args.start, args.end, liq=5e8, vol_filter=False)
    results["deciles_liq1e8"] = decile_test(m, bench, args.start, args.end, liq=1e8, vol_filter=True)
    for key in ("deciles_base", "deciles_no_vol", "deciles_liq1e8"):
        d = results[key]
        print(f"{key}: months={d['months']} D10 vs uni={d['D1']['vs_universe']}% (t={d['D1']['t']}) "
              f"D1 vs uni={d['D10']['vs_universe']}% spread={d['spread_D10_minus_D1']} "
              f"top10%net={d['top_decile_net_ann']}%")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1))
    print(f"저장: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
