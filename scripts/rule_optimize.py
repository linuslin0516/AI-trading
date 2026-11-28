"""
只用 11/20–26 這一週（Q 姐偏空 → 只做空）挑固定規則的參數，再拿沒參與挑選的 11/13–19 與四年歷史驗證。

    python scripts/rule_optimize.py
"""

import itertools
import sys
import time
from dataclasses import replace

sys.path.insert(0, "scripts")
import rule_backtest as R  # noqa: E402

_memo = {}
_orig = R.indicators


def _ind(bars):
    k = (id(bars), len(bars))
    if k not in _memo:
        _memo[k] = _orig(bars)
    return _memo[k]


R.indicators = _ind


def stats(trades):
    f = [x["r"] for x in trades if x["r"] is not None]
    return len(trades), len(f), sum(f), (sum(1 for r in f if r > 0) / len(f) if f else 0), (min(f) if f else 0)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    m5_all = R.load_5m()
    start = R.ts("2026-07-01")
    m5 = [r for r in m5_all if r[0] >= start]
    bars_by_tf = {tf: R.aggregate(m5, R.TF[tf]) for tf in R.TF}
    sig_cache = {}
    W, PV = R.PERIODS["week"], R.PERIODS["prev"]

    def run(P, period, m5=m5, bars_by_tf=bars_by_tf, cache=sig_cache):
        bars = bars_by_tf[P.tf]
        key = (P.tf, P.trend_bars, P.vol_ratio, P.level_tol_atr, P.use_k13, P.entry_mode, P.oversold_filter,
               P.bigbull_filter, P.no_long)
        if key not in cache:
            cache[key] = R.build_signals(bars, P)
        return R.simulate(m5, bars, cache[key], P, *period)

    grid = itertools.product(("15m", "1h", "4h"), (3, 4, 5), (0.5, 0.8, 1.0), (0.3, 0.6), ("mid", "close"),
                             (("pct", 1.0), ("r", 1.0), ("r", 1.5), ("r", 2.0), ("r", 3.0)),
                             (True, False), (False, True), (True, False), (False, True), (True, False))
    rows = []
    t0 = time.time()
    for tf, tb, vr, tol, em, tp, opp, hard, osf, bbf, k13 in grid:
        P = R.Params(tf=tf, trend_bars=tb, trend_min_same=tb - 1, vol_ratio=vr, level_tol_atr=tol, entry_mode=em,
                     tp1_pct=tp[1] if tp[0] == "pct" else 1.0, tp1_r=tp[1] if tp[0] == "r" else 0.0,
                     opp_exit=opp, hard_stop=hard, oversold_filter=osf, bigbull_filter=bbf, use_k13=k13,
                     no_long=True)
        w = stats(run(P, W))
        rows.append((P, w))
    print(f"試了 {len(rows)} 組，{time.time() - t0:.0f} 秒")

    base = R.Params(no_long=True)
    print("預設（所長＋Q 姐，只做空）：這週 %s ｜ 上週 %s" % (fmt(stats(run(base, W))), fmt(stats(run(base, PV)))))
    ok = [r for r in rows if r[1][1] >= 3]
    ok.sort(key=lambda r: -r[1][2])
    print(f"\n成交 ≥3 筆的有 {len(ok)} 組；這週合計 R 的分布："
          f"最好 {ok[0][1][2]:+.1f}，中位數 {ok[len(ok) // 2][1][2]:+.1f}，最差 {ok[-1][1][2]:+.1f}；"
          f"賺錢的組數 {sum(1 for r in ok if r[1][2] > 0)}")
    print("\n這週最好的 10 組 → 拿去上週（沒參與挑選）驗證：")
    pv_pos = 0
    for P, w in ok[:10]:
        pv = stats(run(P, PV))
        pv_pos += pv[2] > 0
        print(f"  {desc(P)}\n     這週 {fmt(w)} ｜ 上週 {fmt(pv)}")
    print(f"  前 10 組在上週賺錢的：{pv_pos} 組")
    # 前 50 組在上週的整體
    top50 = [stats(run(P, PV)) for P, _ in ok[:50]]
    print(f"前 50 組在上週：平均 {sum(x[2] for x in top50) / 50:+.2f}R，賺錢的 {sum(1 for x in top50 if x[2] > 0)} 組")
    # 四年歷史（只做空）
    print("\n這週前 5 組放到四年歷史（2022/10–2026/11，只做空、無 Q 姐日報）：")
    full_bars = {tf: R.aggregate(m5_all, R.TF[tf]) for tf in R.TF}
    full_cache = {}
    for P, w in ok[:5]:
        f = stats(run(P, (None, None), m5=m5_all, bars_by_tf=full_bars, cache=full_cache))
        print(f"  {desc(P)}\n     四年 {fmt(f)}")


def fmt(s):
    n, f, tot, wr, worst = s
    return f"訊號 {n}、成交 {f}、勝率 {wr * 100:.0f}%、合計 {tot:+.1f}R、最差 {worst:+.1f}R"


def desc(P):
    tp = f"目標 {P.tp1_r}R" if P.tp1_r else f"目標 {P.tp1_pct}%"
    return (f"[{P.tf} 連續{P.trend_bars}根 量≥{P.vol_ratio} 容差{P.level_tol_atr}ATR "
            f"{'中軸掛單' if P.entry_mode == 'mid' else '收盤直接進'} {tp} "
            f"{'反向模型出場' if P.opp_exit else '不用反向模型出場'} {'觸價止損' if P.hard_stop else '收盤止損'} "
            f"{'超賣不追' if P.oversold_filter else '超賣也追'} {'大陽中軸不空' if P.bigbull_filter else '不管大陽中軸'} "
            f"{'含' if P.use_k13 else '不含'}陰線吞下影線]")


if __name__ == "__main__":
    main()
