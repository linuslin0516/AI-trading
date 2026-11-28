"""
BTC / ETH / SOL：無條件相信 Q 姐方向，每個幣各自找最好的進場方式（固定規則、不用 AI）。

時段（三個幣共用，因為 Q 姐的方向是整個大盤）：
  實際：Q 姐真的偏空的 11/13–26（用她當時的日報）
  代用：2023 年起 BTC 兩週跌最兇的 4 段（當作她說偏空）、漲最兇的 4 段（當作她說偏多）
挑選：代用時段依時間交錯分成「挑選組」與「驗證組」；只用挑選組選每個幣的設定，驗證組（含 Q 姐實際那兩週）不參與挑選。

    python scripts/qx_multi.py BTCUSDT     # 每個幣各跑一次（可以同時開三個）
    python scripts/qx_multi.py --report    # 三個都跑完後彙整
"""

import csv
import itertools
import json
import os
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import rule_backtest as R  # noqa: E402
import qx_strategy as Q  # noqa: E402
from qx_feed import feed_at  # noqa: E402
from qx_spots import BOTTOM, TOP, Market  # noqa: E402

H = 3600
OUT = os.path.join(ROOT, "data", "persona", "replay")
_P = R.Params()

# 第 12 節原本的完整清單（含直接掛）
PLAN12 = {
    "bearish": [(1, "4H 跌破的前低（反抽）", "model", 2.0), (1, "4H 跌破的前低（反抽）", "direct", 2.0),
                (2, "1H 反彈 0.618", "model", 1.0), (2, "4H 反彈 0.618", "model", 1.0),
                (3, "1H 生命線 EMA30", "direct", 2.0), (3, "1H 生命線 EMA30", "model", 1.0),
                (3, "4H 布林中軌", "direct", 2.0), (4, "4H 反彈 0.5", "model", 1.0)],
    "bullish": [(1, "1H 回調 0.5", "model", 2.0), (1, "1H 回調 0.618", "model", 2.0),
                (1, "4H 回調 0.5", "model", 2.0), (1, "4H 回調 0.618", "model", 2.0),
                (2, "1H 布林下軌", "model", 2.0), (2, "4H 布林下軌", "model", 2.0),
                (3, "4H 生命線 EMA30", "direct", 2.0), (3, "4H 回調 0.886", "direct", 2.0)],
}
MODELS = {"全部 5 種": ("K1", "K2", "K3", "K4", "K5"), "吞沒＋烏雲／刺透": ("K1", "K2"), "只做吞沒": ("K1",)}


def load(sym):
    with open(os.path.join(OUT, "klines", f"{sym}.csv")) as f:
        return [[int(float(r[0])) // 1000] + [float(x) for x in r[1:6]] for r in csv.reader(f)]


class CachedMarket(Market):
    def __init__(self, m5):
        super().__init__(m5)
        self._lv = {}

    def levels(self, i, side):
        k = (i, side)
        if k not in self._lv:
            self._lv[k] = super().levels(i, side)
        return self._lv[k]


def find_order_v(mk, i, direction, cfg):
    side = "S" if direction == "bearish" else "L"
    sgn = 1 if side == "S" else -1
    atr = mk.atr[i]
    if atr is None:
        return None
    if cfg["plan"] == "第12節位置":
        plan = PLAN12[direction]
    else:   # 所有關鍵位都算
        names = set(mk.levels(i, side)) | set(mk.levels(i - 1, side))
        plan = [(1, n, m, 2.0) for n in sorted(names) for m in ("model", "direct")]
    plan = [p for p in plan if p[2] in cfg["modes"]]
    allowed = MODELS[cfg["models"]]
    cand = []
    models = TOP if side == "S" else BOTTOM
    got = [d for d in R.detect(mk.h1, i, _P, mk.atr)
           if d[0] == side and d[1].split()[0] in models and d[1].split()[0][2:] in allowed]
    if got:
        _, mname, _, entry, _, extreme = got[0]
        for k in range(i - 2, i + 1):
            lv = mk.levels(k - 1, side)
            bar, prev = mk.h1[k], mk.h1[k - 1]
            for prio, name, mode, tr in plan:
                if mode != "model" or name not in lv:
                    continue
                L = lv[name]
                touched = (prev[4] < L <= bar[2] + 0.3 * atr) if side == "S" else (prev[4] > L >= bar[3] - 0.3 * atr)
                if touched:
                    cand.append((prio, 0, name, "等模型", entry, extreme + sgn * cfg["buf"] * atr, tr, 12))
    if not cand and "direct" in cfg["modes"]:
        lv = mk.levels(i, side)
        c = mk.h1[i][4]
        for prio, name, mode, tr in plan:
            if mode == "direct" and name in lv and ((side == "S" and lv[name] > c) or (side == "L" and lv[name] < c)):
                cand.append((prio, 1, name, "直接掛", lv[name], lv[name] + sgn * atr, tr, 1))
    if not cand:
        return None
    cand.sort(key=lambda x: (x[0], x[1], abs(x[4] - mk.h1[i][4])))
    prio, _, name, how, entry, stop, tr, expiry_h = cand[0]
    if abs(stop - entry) < entry * 0.003:
        stop = entry + sgn * entry * 0.003
    if cfg["target"] != "照第12節":
        tr = cfg["target"]
    risk = abs(stop - entry)
    return dict(side=side, prio=prio, name=name, how=how, entry=entry, stop=stop, tp=entry - sgn * tr * risk,
                expiry_h=expiry_h)


def run_window(mk, a, b, direction_of, cfg):
    trades, busy = [], 0
    for i in range(200, len(mk.h1) - 1):
        t = mk.h1[i][0] + H
        if not (a <= t < b) or t < busy:
            continue
        d = direction_of(t)
        if d not in ("bearish", "bullish"):
            continue
        o = find_order_v(mk, i, d, cfg)
        if not o:
            continue
        res = Q.simulate(mk, t, o["side"], o["entry"], o["stop"], o["tp"], o["expiry_h"])
        if res is None:
            continue
        status, r, tf, te = res
        busy = te
        if status == "filled":
            trades.append(r)
    return trades


def windows():
    btc = R.aggregate(load("BTCUSDT"), 86400)
    d = [x for x in btc if R.ts("2023-01-01") <= x[0] < R.ts("2026-10-15")]
    rets = [(d[k + 13][4] / d[k][1] - 1, d[k][0]) for k in range(len(d) - 14)]

    def pick(rev):
        out = []
        for r, t in sorted(rets, reverse=rev):
            if all(abs(t - u) > 30 * 86400 for _, u in out):
                out.append((r, t))
            if len(out) == 4:
                break
        return sorted(out, key=lambda x: x[1])
    ws = []
    for kind, lst in (("bullish", pick(True)), ("bearish", pick(False))):
        for n, (r, t) in enumerate(lst):
            name = f"{'偏多' if kind == 'bullish' else '偏空'}代用 {datetime.fromtimestamp(t, timezone.utc):%Y/%m/%d}（BTC {r * 100:+.0f}%）"
            ws.append(dict(name=name, a=t, b=t + 14 * 86400, kind=kind, group="挑選" if n % 2 == 0 else "驗證"))
    ws.append(dict(name="偏空 Q 姐實際 11/13–26", a=R.ts("2026-11-13"), b=R.ts("2026-11-27"), kind="qx", group="驗證"))
    return ws


def configs():
    for plan, models, modes, buf, target in itertools.product(
            ("第12節位置", "所有關鍵位"), tuple(MODELS), (("model",), ("model", "direct")), (0.5, 1.0),
            ("照第12節", 1.0, 2.0)):
        if plan == "所有關鍵位" and target == "照第12節":
            continue
        yield dict(plan=plan, models=models, modes=modes, buf=buf, target=target)


def run_symbol(sym):
    m5 = load(sym)
    ws = windows()
    mks = {}
    for w in ws:
        mks[w["name"]] = CachedMarket([r for r in m5 if w["a"] - 40 * 86400 <= r[0] < w["b"] + 2 * 86400])
    res = []
    for cfg in configs():
        row = dict(cfg=cfg, windows={})
        for w in ws:
            fn = (lambda t: (feed_at(t) or {}).get("direction_72h")) if w["kind"] == "qx" else (lambda t, k=w["kind"]: k)
            row["windows"][w["name"]] = run_window(mks[w["name"]], w["a"], w["b"], fn, cfg)
        res.append(row)
        print(sym, cfg, {k: round(sum(v), 1) for k, v in row["windows"].items()}, flush=True)
    with open(os.path.join(OUT, f"multi_{sym}.json"), "w", encoding="utf-8") as f:
        json.dump(dict(windows=ws, results=res), f, ensure_ascii=False)


def desc(c):
    return (f"{c['plan']}｜{c['models']}｜{'只等模型' if c['modes'] == ['model'] else '等模型＋直接掛'}｜"
            f"止損緩衝 {c['buf']}ATR｜止盈 {c['target'] if c['target'] == '照第12節' else str(c['target']) + 'R'}")


def report():
    sys.stdout.reconfigure(encoding="utf-8")
    base = dict(plan="第12節位置", models="全部 5 種", modes=["model"], buf=0.5, target="照第12節")
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        p = os.path.join(OUT, f"multi_{sym}.json")
        if not os.path.exists(p):
            print(sym, "還沒跑完")
            continue
        d = json.load(open(p, encoding="utf-8"))
        ws = d["windows"]
        tune = [w["name"] for w in ws if w["group"] == "挑選"]
        check = [w["name"] for w in ws if w["group"] == "驗證"]

        def s(row, names):
            rs = sum((row["windows"][n] for n in names), [])
            return len(rs), sum(rs), (sum(1 for r in rs if r > 0) / len(rs) if rs else 0)
        rows = sorted(d["results"], key=lambda r: -s(r, tune)[1])
        b = next(r for r in d["results"] if r["cfg"] == base)
        print(f"\n===== {sym} =====")
        n, tot, wr = s(b, tune)
        n2, tot2, wr2 = s(b, check)
        print(f"現行機器人（第12節、只等模型）：挑選組 {n} 筆 {tot:+.1f}R ｜ 驗證組 {n2} 筆 {tot2:+.1f}R 勝率 {wr2 * 100:.0f}%")
        print("挑選組最好的 5 組 → 驗證組：")
        for r in rows[:5]:
            n, tot, wr = s(r, tune)
            n2, tot2, wr2 = s(r, check)
            qn, qt, _ = s(r, ["偏空 Q 姐實際 11/13–26"])
            print(f"  {desc(r['cfg'])}\n     挑選組 {n} 筆 {tot:+.1f}R ｜ 驗證組 {n2} 筆 {tot2:+.1f}R 勝率 {wr2 * 100:.0f}%"
                  f"（其中 Q 姐實際兩週 {qn} 筆 {qt:+.1f}R）")
        rank = sorted(d["results"], key=lambda r: -s(r, check)[1])
        pos = sum(1 for r in d["results"] if s(r, tune)[1] > 0 and s(r, check)[1] > 0)
        print(f"  {len(d['results'])} 組裡，挑選組和驗證組都賺的有 {pos} 組；挑選組第一名在驗證組排第 "
              f"{rank.index(rows[0]) + 1} 名")
        for w in ws:
            print(f"     各時段（現行）{w['name']}［{w['group']}］：{len(b['windows'][w['name']])} 筆 {sum(b['windows'][w['name']]):+.1f}R")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if sys.argv[1:] == ["--report"]:
        report()
    else:
        run_symbol(sys.argv[1])
