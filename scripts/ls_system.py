"""
羅晟的交易系統（personas/luosheng.md §S，第21–24課）寫成固定規則，配 Q 姐方向回測，跟所長比。

規則（〔〕＝手冊出處；【補】＝他沒給數字、我照他案例補的值）：
- 週期 1H【補：他案例有 15m–4h，選和所長機器人相同的 1H 以便比較】
- 狀態：EMA30/50/100（收盤）。空頭排列 EMA30<EMA50<EMA100 才做空，多頭排列才做多〔S.2、A2〕；
  且只做和 Q 姐方向同向的排列〔A3〕。
- 結構：從最近的趨勢極值（過去 30 根 1H 的最低/最高點【補】）起算的回調，期間最高（低）價碰到 EMA30
  〔S.3「回到中短均線附近」，B7 取最字面的「觸及 EMA30」〕，且信號 K 收盤仍在 EMA100 之下（之上）。
- 信號：二次突破（第13課數法，A9）。做空：回調中「連續創低」算一次嘗試，出現低點抬升＝失敗；
  已有一次嘗試、且目前這根沒有創低時，在這根（信號 K）低點下一點掛賣出停損單，觸發即為第二次＝L2。
  變體：也做 L3（三推）。
- 進場：只在下一根 1H 內有效；先碰到止損價就取消。
- 止損：回調高點（前小波段高點）之上 0.1 ATR【補】〔S.7 案例 1a/1b〕；超過 2 ATR 就不做〔A5、B16 取①〕；
  最小 0.3%（和所長相同，避免手續費吃光）。
- 止盈：TP1＝前波段低點（回調起點的趨勢極值）平一半，餘倉移保本〔A7〕；TP2＝3R〔A8〕。
- 最長持有 72 小時【補：他沒給時間停損】，到期以收盤價出場。
- 同一幣一次一筆。

    python scripts/ls_system.py            # 全部比較
    python scripts/ls_system.py --strict   # 停損單成交多扣 0.02% 滑價
"""

import json
import os
import sys
import urllib.request
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import qx_multi as M  # noqa: E402
import qx_strategy as Q  # noqa: E402
from qx_feed import feed_at  # noqa: E402

H = 3600
FEE = Q.FEE
STRICT = "--strict" in sys.argv
BASE = dict(look=30, buf=0.1, max_atr=2.0, tp2=3.0, hold_h=72, pushes=(1,), min_stop=0.003)


def ema(xs, n):
    out, k, e = [], 2 / (n + 1), None
    for x in xs:
        e = x if e is None else e + k * (x - e)
        out.append(e)
    return out


class LS:
    def __init__(self, mk):
        self.mk = mk
        c = [b[4] for b in mk.h1]
        self.e30, self.e50, self.e100 = ema(c, 30), ema(c, 50), ema(c, 100)

    def order(self, i, side, cfg):
        """第 i 根 1H 收盤時，是否掛二次突破單。回傳 dict 或 None"""
        h1, atr = self.mk.h1, self.mk.atr[i]
        if atr is None or i < 150:
            return None
        e30, e50, e100 = self.e30[i], self.e50[i], self.e100[i]
        bar = h1[i]
        if side == "S":
            if not (e30 < e50 < e100 and bar[4] < e100):
                return None
            seg = h1[i - cfg["look"]:i + 1]
            j = i - cfg["look"] + min(range(len(seg)), key=lambda k: seg[k][3])     # 趨勢極值（最低點）
            if i - j < 2:
                return None
            pull_hi = max(b[2] for b in h1[j + 1:i + 1])
            if not any(h1[k][2] >= self.e30[k] for k in range(j + 1, i + 1)):     # 回調沒碰到 EMA30
                return None
            runs, inrun = 0, False
            for k in range(j + 1, i + 1):
                if h1[k][3] < h1[k - 1][3]:
                    if not inrun:
                        runs += 1
                    inrun = True
                else:
                    inrun = False
            if inrun or runs not in cfg["pushes"]:
                return None
            tick = bar[4] * 0.0001
            entry = bar[3] - tick
            stop = pull_hi + cfg["buf"] * atr
            if stop - entry < entry * cfg["min_stop"]:
                stop = entry * (1 + cfg["min_stop"])
            if stop - entry > cfg["max_atr"] * atr:
                return None
            tp1 = h1[j][3]
            if tp1 >= entry:
                return None
            risk = stop - entry
            return dict(side="S", entry=entry, stop=stop, tp1=tp1, tp2=entry - cfg["tp2"] * risk, runs=runs)
        # 做多：鏡像
        if not (e30 > e50 > e100 and bar[4] > e100):
            return None
        seg = h1[i - cfg["look"]:i + 1]
        j = i - cfg["look"] + max(range(len(seg)), key=lambda k: seg[k][2])
        if i - j < 2:
            return None
        pull_lo = min(b[3] for b in h1[j + 1:i + 1])
        if not any(h1[k][3] <= self.e30[k] for k in range(j + 1, i + 1)):
            return None
        runs, inrun = 0, False
        for k in range(j + 1, i + 1):
            if h1[k][2] > h1[k - 1][2]:
                if not inrun:
                    runs += 1
                inrun = True
            else:
                inrun = False
        if inrun or runs not in cfg["pushes"]:
            return None
        tick = bar[4] * 0.0001
        entry = bar[2] + tick
        stop = pull_lo - cfg["buf"] * atr
        if entry - stop < entry * cfg["min_stop"]:
            stop = entry * (1 - cfg["min_stop"])
        if entry - stop > cfg["max_atr"] * atr:
            return None
        tp1 = h1[j][2]
        if tp1 <= entry:
            return None
        risk = entry - stop
        return dict(side="L", entry=entry, stop=stop, tp1=tp1, tp2=entry + cfg["tp2"] * risk, runs=runs)


def simulate(mk, t0, o, hold_h):
    """停損單在下一根 1H 內觸發；之後 5m 路徑：同一根先算止損，再算 TP1、TP2。回傳 (狀態, R, 出場時間)"""
    m5, k = mk.m5, mk.m5_index.get(t0)
    if k is None:
        return None
    s = 1 if o["side"] == "L" else -1
    entry, stop = o["entry"], o["stop"]
    risk = abs(entry - stop)
    fill = None
    while k < len(m5) and m5[k][0] < t0 + H:
        h, l = m5[k][2], m5[k][3]
        if (s == -1 and h >= stop) or (s == 1 and l <= stop):
            return ("cancel", None, m5[k][0] + 300)
        if (s == -1 and l <= entry) or (s == 1 and h >= entry):
            fill = m5[k][0]
            break
        k += 1
    if fill is None:
        return ("expired", None, t0 + H)
    if STRICT:
        entry = entry * (1 + s * 0.0002)        # 停損單滑價（做多買貴、做空賣便宜）
    fee = FEE * entry / risk
    half_done, cur = False, stop
    realized = 0.0
    while k < len(m5) and m5[k][0] < fill + hold_h * H:
        t, h, l = m5[k][0], m5[k][2], m5[k][3]
        if (s == -1 and h >= cur) or (s == 1 and l <= cur):
            part = s * (cur - entry) / risk
            r = realized + (0.5 if half_done else 1.0) * part
            return ("filled", r - fee, t + 300)
        if not half_done and ((s == -1 and l <= o["tp1"]) or (s == 1 and h >= o["tp1"])):
            realized += 0.5 * abs(o["tp1"] - entry) / risk
            half_done, cur = True, entry          # 餘倉移保本
        if (s == -1 and l <= o["tp2"]) or (s == 1 and h >= o["tp2"]):
            r = realized + (0.5 if half_done else 1.0) * abs(o["tp2"] - entry) / risk
            return ("filled", r - fee, t + 300)
        k += 1
    if k >= len(m5):
        return ("open", None, m5[-1][0] + 300)
    part = s * (m5[k][4] - entry) / risk
    return ("filled", realized + (0.5 if half_done else 1.0) * part - fee, m5[k][0])


def run(mk, ls, a, b, fn, cfg):
    out, busy = [], 0
    for i in range(200, len(mk.h1) - 1):
        t = mk.h1[i][0] + H
        if not (a <= t < b) or t < busy:
            continue
        d = fn(t)
        if d not in ("bearish", "bullish"):
            continue
        o = ls.order(i, "S" if d == "bearish" else "L", cfg)
        if not o:
            continue
        res = simulate(mk, t, o, cfg["hold_h"])
        if res is None:
            continue
        busy = res[2]
        if res[0] == "filled":
            out.append(res[1])
    return out


def stat(rs):
    if not rs:
        return "  0筆"
    eq = peak = dd = 0.0
    for r in rs:
        eq += r
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return (f"{len(rs):3}筆 勝率{sum(1 for r in rs if r > 0.05) / len(rs) * 100:3.0f}% 合計{sum(rs):+7.1f}R "
            f"每筆{sum(rs) / len(rs):+.2f}R")


FLIP = {"bearish": "bullish", "bullish": "bearish"}


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    variants = {
        "基本（L2/H2，止損在回調高點外，3R）": BASE,
        "也做三推（L2＋L3）": dict(BASE, pushes=(1, 2)),
        "TP2 用 4R": dict(BASE, tp2=4.0),
    }
    ws = M.windows()
    qa = int(datetime(2026, 11, 13, tzinfo=timezone.utc).timestamp())
    d28 = int(datetime(2026, 11, 28, tzinfo=timezone.utc).timestamp())
    res = {}
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        m5 = M.load(sym)
        url = f"https://data-api.binance.vision/api/v3/klines?symbol={sym}&interval=5m&startTime={d28 * 1000}&limit=1000"
        extra = [[k[0] // 1000] + [float(x) for x in k[1:6]] for k in json.load(urllib.request.urlopen(url, timeout=30))]
        m5 = [r for r in m5 if r[0] < d28] + extra[:-1]
        for w in ws:
            if w["kind"] == "qx":
                mk = M.CachedMarket([r for r in m5 if qa - 40 * 86400 <= r[0]])
                jobs = [("Q姐實際", qa, m5[-1][0] + 300, lambda t: (feed_at(t) or {}).get("direction_72h"))]
            else:
                mk = M.CachedMarket([r for r in m5 if w["a"] - 40 * 86400 <= r[0] < w["b"] + 4 * 86400])
                jobs = [("方向對", w["a"], w["b"], lambda t, k=w["kind"]: k),
                        ("方向錯", w["a"], w["b"], lambda t, k=FLIP[w["kind"]]: k)]
            ls = LS(mk)
            for g, a, b, fn in jobs:
                for name, cfg in variants.items():
                    res.setdefault((sym, g, name), []).extend(run(mk, ls, a, b, fn, cfg))
        print("done", sym, flush=True)
    for g in ("Q姐實際", "方向對", "方向錯"):
        print(f"\n##### {g}{'（嚴格：停損單滑價 0.02%）' if STRICT else ''}")
        for name, cfg in variants.items():
            print(f"  【{name}】")
            for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
                print(f"    {sym[:3]} {stat(res[(sym, g, name)])}")
            print(f"    合計 {stat(sum((res[(s, g, name)] for s in ('BTCUSDT', 'ETHUSDT', 'SOLUSDT')), []))}")


if __name__ == "__main__":
    main()
