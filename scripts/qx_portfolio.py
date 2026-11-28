"""
三個幣一起看：每個幣用各自的最佳進場方式，比較不同的開倉規則（同時最多幾筆、每筆冒多少）。

    python scripts/qx_portfolio.py
"""

import os
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import qx_multi as M  # noqa: E402
import qx_strategy as Q  # noqa: E402
from qx_feed import feed_at  # noqa: E402

H = 3600
BEST = {
    "BTCUSDT": dict(plan="第12節位置", models="全部 5 種", modes=("model",), buf=1.0, target=2.0),
    "ETHUSDT": dict(plan="所有關鍵位", models="全部 5 種", modes=("model",), buf=0.5, target=2.0),
    "SOLUSDT": dict(plan="第12節位置", models="全部 5 種", modes=("model",), buf=0.5, target="照第12節"),
}
BTC_NOW = dict(plan="第12節位置", models="全部 5 種", modes=("model",), buf=0.5, target="照第12節")


def trades_of(mk, a, b, fn, cfg):
    out, busy = [], 0
    for i in range(200, len(mk.h1) - 1):
        t = mk.h1[i][0] + H
        if not (a <= t < b) or t < busy:
            continue
        d = fn(t)
        if d not in ("bearish", "bullish"):
            continue
        o = M.find_order_v(mk, i, d, cfg)
        if not o:
            continue
        res = Q.simulate(mk, t, o["side"], o["entry"], o["stop"], o["tp"], o["expiry_h"])
        if res is None:
            continue
        status, r, tf, te = res
        busy = te
        if status == "filled":
            out.append(dict(fill=tf, exit=te, r=r))
    return out


def portfolio(per_coin, max_open, risk_pct):
    """per_coin: {sym: [trades]}；照成交時間依序，同時持倉超過 max_open 的就跳過"""
    allt = sorted(((t["fill"], t["exit"], t["r"], s) for s, ts in per_coin.items() for t in ts))
    open_ = []
    taken = []
    for fill, ex, r, s in allt:
        open_ = [x for x in open_ if x[1] > fill]
        if len(open_) >= max_open:
            continue
        open_.append((fill, ex))
        taken.append((ex, r, s, fill))
    # 依出場時間結算帳戶
    eq = peak = 1.0
    dd = 0.0
    for ex, r, s, fill in sorted(taken):
        eq *= 1 + risk_pct / 100 * r
        peak = max(peak, eq)
        dd = max(dd, 1 - eq / peak)
    days = {datetime.fromtimestamp(f, timezone.utc).date() for _, _, _, f in taken}
    worst_day = {}
    for ex, r, s, f in taken:
        k = datetime.fromtimestamp(ex, timezone.utc).date()
        worst_day[k] = worst_day.get(k, 0) + r * risk_pct
    return dict(n=len(taken), ret=(eq - 1) * 100, dd=dd * 100, days=len(days),
                wr=sum(1 for _, r, _, _ in taken if r > 0) / max(1, len(taken)),
                worst_day=min(worst_day.values()) if worst_day else 0)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ws = M.windows()
    data = {s: M.load(s) for s in BEST}
    per_window = {}
    for w in ws:
        fn = (lambda t: (feed_at(t) or {}).get("direction_72h")) if w["kind"] == "qx" else (lambda t, k=w["kind"]: k)
        d = {}
        for s, cfg in BEST.items():
            mk = M.CachedMarket([r for r in data[s] if w["a"] - 40 * 86400 <= r[0] < w["b"] + 2 * 86400])
            d[s] = trades_of(mk, w["a"], w["b"], fn, cfg)
            if s == "BTCUSDT":
                d["BTC_NOW"] = trades_of(mk, w["a"], w["b"], fn, BTC_NOW)
        per_window[w["name"]] = d
        print("done", w["name"], {k: len(v) for k, v in d.items()}, flush=True)

    rules = [
        ("A 只做 BTC（現行設定），每筆 1%", ["BTC_NOW"], 1, 1.0),
        ("B 只做 BTC（調整後：止損 1ATR、止盈 2R），每筆 1%", ["BTCUSDT"], 1, 1.0),
        ("C 三個幣都看，同時只拿 1 筆，每筆 1%", ["BTCUSDT", "ETHUSDT", "SOLUSDT"], 1, 1.0),
        ("D 三個幣都看，同時最多 2 筆，每筆 1%", ["BTCUSDT", "ETHUSDT", "SOLUSDT"], 2, 1.0),
        ("E 三個幣各自做（最多 3 筆），每筆 1%", ["BTCUSDT", "ETHUSDT", "SOLUSDT"], 3, 1.0),
        ("F 三個幣各自做（最多 3 筆），每筆 0.5%", ["BTCUSDT", "ETHUSDT", "SOLUSDT"], 3, 0.5),
    ]
    print()
    for label, syms, mo, rp in rules:
        rows = []
        for w in ws:
            res = portfolio({s: per_window[w["name"]][s] for s in syms}, mo, rp)
            rows.append((w, res))
        tot_ret = 1.0
        for _, r in rows:
            tot_ret *= 1 + r["ret"] / 100
        n = sum(r["n"] for _, r in rows)
        days = sum(r["days"] for _, r in rows)
        mdd = max(r["dd"] for _, r in rows)
        wd = min(r["worst_day"] for _, r in rows)
        bad = sum(1 for _, r in rows if r["ret"] < 0)
        q = next(r for w, r in rows if w["kind"] == "qx")
        print(f"{label}\n   9 段（126 天）合計：成交 {n} 筆，有開單的天數 {days} 天，每段報酬相乘 {(tot_ret - 1) * 100:+.1f}%，"
              f"單段最大回撤 {mdd:.1f}%，單日最多虧 {wd:.1f}%，虧錢的時段 {bad}/9 段")
        print("   各段：" + "；".join(f"{w['name'][:14]} {r['ret']:+.1f}%" for w, r in rows))
        print(f"   其中 Q 姐實際兩週：{q['n']} 筆，{q['ret']:+.1f}%，回撤 {q['dd']:.1f}%")


if __name__ == "__main__":
    main()
