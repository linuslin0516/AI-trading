"""
固定規則版所長策略：用四年 BTC 資料找「穩定」的設定，防過擬合。

資料切三段（時間順序，不重疊）：
  挑選期 2022/10–2024/12：只用這段挑設定
  確認期 2025/01–2025/06：挑完後確認一次
  考試期 2025/07–2026/11：最後只看一次
挑選條件（全部只看挑選期）：
  成交 ≥ 80 筆、扣手續費後合計 > 0、獲利因子 ≥ 1.1、挑選期 5 個半年裡至少 4 個賺錢；
  而且把「連續根數、量能門檻、到位容差」各往兩邊動一格，挑選期仍然賺錢（參數是平台，不是尖點）。

    python scripts/rule_research.py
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

SEGS = [("2022H2", "2022-10-01", "2023-01-01"), ("2023H1", "2023-01-01", "2023-07-01"),
        ("2023H2", "2023-07-01", "2024-01-01"), ("2024H1", "2024-01-01", "2024-07-01"),
        ("2024H2", "2024-07-01", "2025-01-01")]
VALID = ("2025-01-01", "2025-07-01")
TEST = ("2025-07-01", "2026-12-01")


def seg_r(trades, a, b):
    a, b = R.ts(a), R.ts(b)
    rs = [x["r"] for x in trades if x["r"] is not None and a <= x["fill"] < b]
    return rs


def summary(rs):
    if not rs:
        return dict(n=0, tot=0.0, pf=0.0, wr=0.0, worst=0.0, dd=0.0)
    pos, neg = sum(r for r in rs if r > 0), -sum(r for r in rs if r < 0)
    eq = peak = 1.0
    dd = 0.0
    for r in rs:
        eq *= 1 + 0.01 * r
        peak = max(peak, eq)
        dd = max(dd, 1 - eq / peak)
    return dict(n=len(rs), tot=sum(rs), pf=pos / neg if neg else 9.9, wr=sum(1 for r in rs if r > 0) / len(rs),
                worst=min(rs), dd=dd, acct=(eq - 1))


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    m5 = R.load_5m()
    bars = {tf: R.aggregate(m5, R.TF[tf]) for tf in ("1h", "4h")}
    cache = {}

    def trades_of(P):
        key = (P.tf, P.trend_bars, P.vol_ratio, P.level_tol_atr, P.use_k13, P.entry_mode, P.stop_mode,
               P.htf_filter, P.loc_mode)
        if key not in cache:
            cache[key] = R.build_signals(bars[P.tf], P)
        return R.simulate(m5, bars[P.tf], cache[key], P)

    def train_ok(tr):
        segs = [summary(seg_r(tr, a, b)) for _, a, b in SEGS]
        allr = sum((seg_r(tr, a, b) for _, a, b in SEGS), [])
        s = summary(allr)
        good = s["n"] >= 80 and s["tot"] > 0 and s["pf"] >= 1.1 and sum(1 for x in segs if x["tot"] > 0) >= 4
        return good, s, segs

    grid = list(itertools.product(("1h", "4h"), ("model", "extreme"), (False, True), ("all", "fib_bb"),
                                  ("mid", "close"), (("pct", 1.0), ("r", 1.0), ("r", 2.0), ("r", 3.0)),
                                  (True, False), (False, True), (True, False)))
    t0 = time.time()
    results = []
    for tf, stop, htf, loc, em, tp, opp, hard, k13 in grid:
        P = R.Params(tf=tf, stop_mode=stop, htf_filter=htf, loc_mode=loc, entry_mode=em,
                     tp1_pct=tp[1] if tp[0] == "pct" else 1.0, tp1_r=tp[1] if tp[0] == "r" else 0.0,
                     opp_exit=opp, hard_stop=hard, use_k13=k13)
        tr = trades_of(P)
        ok, s, segs = train_ok(tr)
        results.append((P, tr, ok, s, segs))
    print(f"第一關：{len(grid)} 組設定，{time.time() - t0:.0f} 秒")
    tots = sorted(r[3]["tot"] for r in results)
    print(f"  挑選期合計 R：最好 {tots[-1]:+.1f}、中位數 {tots[len(tots) // 2]:+.1f}、最差 {tots[0]:+.1f}；"
          f"挑選期賺錢的 {sum(1 for t in tots if t > 0)} 組")
    passed = [r for r in results if r[2]]
    print(f"  通過挑選條件的：{len(passed)} 組")

    # 第二關：參數鄰居也要賺
    robust = []
    for P, tr, ok, s, segs in passed:
        neighbors = [replace(P, trend_bars=3, trend_min_same=2), replace(P, trend_bars=5, trend_min_same=4),
                     replace(P, vol_ratio=0.5), replace(P, vol_ratio=1.0), replace(P, level_tol_atr=0.6)]
        nb = [summary(sum((seg_r(trades_of(Q), a, b) for _, a, b in SEGS), []))["tot"] for Q in neighbors]
        if all(x > 0 for x in nb):
            robust.append((P, tr, s, segs, nb))
    print(f"第二關（參數往兩邊動一格仍賺錢）：{len(robust)} 組")

    def show(P, tr, s, segs, extra=""):
        v = summary(seg_r(tr, *VALID))
        print(f"  {desc(P)}{extra}")
        print(f"    挑選期 成交 {s['n']} 勝率 {s['wr'] * 100:.0f}% 合計 {s['tot']:+.1f}R PF {s['pf']:.2f} "
              f"最差 {s['worst']:+.1f}R ｜ 各半年 " + " ".join(f"{x['tot']:+.0f}" for x in segs))
        print(f"    確認期 成交 {v['n']} 合計 {v['tot']:+.1f}R PF {v['pf']:.2f}")
        return v

    robust.sort(key=lambda r: -r[2]["tot"] / max(1, r[2]["n"]) * r[2]["pf"])
    valid_ok = []
    for P, tr, s, segs, nb in robust[:15]:
        v = show(P, tr, s, segs)
        if v["n"] >= 10 and v["tot"] > 0:
            valid_ok.append((P, tr, s, segs))
    print(f"第三關（確認期也賺錢）：{len(valid_ok)} 組（從第二關前 15 組中）")

    print("\n考試期（2025/07–2026/11，只看這一次）：")
    for P, tr, s, segs in valid_ok[:5]:
        t = summary(seg_r(tr, *TEST))
        print(f"  {desc(P)}\n    考試期 成交 {t['n']} 勝率 {t['wr'] * 100:.0f}% 合計 {t['tot']:+.1f}R PF {t['pf']:.2f} "
              f"最差 {t['worst']:+.1f}R 每筆冒 1% 帳戶 {t.get('acct', 0) * 100:+.1f}%（最大回撤 {t['dd'] * 100:.0f}%）")
        wk = summary(seg_r(tr, "2026-11-20", "2026-11-27"))
        print(f"    11/20–26 這週 成交 {wk['n']} 合計 {wk['tot']:+.1f}R")

    print("\n對照：所長預設規則（1h、各模型失效位、不分大級別）")
    base = R.Params()
    tr = trades_of(base)
    ok, s, segs = train_ok(tr)
    show(base, tr, s, segs)
    t = summary(seg_r(tr, *TEST))
    print(f"    考試期 成交 {t['n']} 合計 {t['tot']:+.1f}R PF {t['pf']:.2f}")


def desc(P):
    tp = f"目標{P.tp1_r}R" if P.tp1_r else f"目標{P.tp1_pct}%"
    return (f"[{P.tf} 止損{'前高前低' if P.stop_mode == 'extreme' else '模型失效位'} "
            f"{'大級別同向' if P.htf_filter else '不分大級別'} 位置{'斐波+布林' if P.loc_mode == 'fib_bb' else '全部'} "
            f"{'中軸掛單' if P.entry_mode == 'mid' else '收盤進'} {tp} {'反向模型出場' if P.opp_exit else '不用反向出場'} "
            f"{'觸價止損' if P.hard_stop else '收盤止損'} {'含' if P.use_k13 else '不含'}吞下影線]")


if __name__ == "__main__":
    main()
