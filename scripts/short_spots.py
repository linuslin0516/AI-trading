"""
前提：相信 Q 姐日報偏空。在偏空期間，所長教的哪一種壓力位最適合做空？

每當 1 小時 K 線從下方碰到某個壓力位（上一根收盤在它下面），就當作一次做空機會，比較：
  A. 直接在壓力位掛空（所長：0.886 直勾勾可直接空；壓力位小級別可反覆空吃小段）
  B. 等頂部模型：碰到壓力位後 3 根 1H 內收出看跌吞沒 / 烏雲蓋頂 / 上吊線 / 黃昏之星 / 流星錘，
     在模型陰線中軸掛空（所長的標準做法）
止損放壓力位（或模型高點）上方，用 5 分鐘 K 線模擬；扣手續費 0.07%。

    python scripts/short_spots.py
"""

import sys
from datetime import datetime, timezone

sys.path.insert(0, "scripts")
import rule_backtest as R  # noqa: E402
from qx_feed import feed_at  # noqa: E402

H = 3600
START, END = R.ts("2026-11-13") + 2 * H, R.ts("2026-11-27")
WEEKS = [("11/13–19", R.ts("2026-11-13"), R.ts("2026-11-20")), ("11/20–26", R.ts("2026-11-20"), R.ts("2026-11-27"))]


def ema(vals, n):
    out, k, cur = [], 2 / (n + 1), None
    for v in vals:
        cur = v if cur is None else v * k + cur * (1 - k)
        out.append(cur)
    return out


def boll(closes, i):
    if i < 20:
        return None, None
    w = closes[i - 20:i + 1]
    m = sum(w) / 21
    sd = (sum((x - m) ** 2 for x in w) / 21) ** 0.5
    return m + 2 * sd, m


def levels_at(h1, h4, i, piv1, piv4, e1, e4):
    """第 i 根 1H 收盤時已知的各種壓力位 {名稱: 價位}"""
    c1 = [b[4] for b in h1]
    t_close = h1[i][0] + H
    j = max(k for k in range(len(h4)) if h4[k][0] + 4 * H <= t_close) if h4[0][0] + 4 * H <= t_close else None
    lv = {}
    up, mid = boll(c1, i)
    if up:
        lv["1H 布林上軌"], lv["1H 布林中軌"] = up, mid
    lv["1H 生命線 EMA30"] = e1[30][i]
    lv["1H 維加斯 EMA144"] = e1[144][i]
    if j is not None:
        c4 = [b[4] for b in h4[:j + 1]]
        up4, mid4 = boll(c4, j)
        if up4:
            lv["4H 布林中軌"] = mid4
            lv["4H 布林上軌"] = up4
        lv["4H 生命線 EMA30"] = e4[30][j]
        lv["4H 維加斯 EMA144"] = e4[144][j]
    # 斐波那契：最近一段下跌（已確認的擺動高點 → 其後最低點）
    for name, piv, bars, idx in (("1H", piv1[i], h1, i), ("4H", piv4[j] if j is not None else [], h4, j)):
        hs = [p for p in piv if p[1] == "H"]
        if not hs or idx is None:
            continue
        hp = hs[-1]
        low = min(b[3] for b in bars[hp[0]:idx + 1])
        if hp[2] > low:
            for r in (0.382, 0.5, 0.618, 0.786, 0.886):
                lv[f"{name} 反彈 {r}"] = low + r * (hp[2] - low)
        ls = [p for p in piv if p[1] == "L" and p[0] < hp[0]]
        if ls:
            lv[f"{name} 跌破的前低（反抽）"] = ls[-1][2]
    f = feed_at(t_close)
    if f and f.get("btc_key_level_upper"):
        lv["Q 姐上方關鍵位"] = f["btc_key_level_upper"]
    return lv


TOP = ("S-K1", "S-K2", "S-K3", "S-K4", "S-K5")


def run_trade(m5, t0, entry, stop, tp, expiry_h=12, hold_h=24, close_stop=None):
    """回傳 (成交與否, R)。close_stop=(秒數) 表示止損以該級別收盤確認"""
    risk = stop - entry
    k = next((n for n, r in enumerate(m5) if r[0] >= t0), None)
    if k is None:
        return False, None
    fill = None
    while k < len(m5) and m5[k][0] < t0 + expiry_h * H:
        if m5[k][2] >= entry:
            fill = m5[k][0]
            break
        if m5[k][3] <= tp:
            return False, None
        k += 1
    if fill is None:
        return False, None
    while k < len(m5) and m5[k][0] < fill + hold_h * H:
        t, o, h, l, c, v = m5[k]
        if close_stop is None and h >= stop:
            return True, (entry - stop) / risk - 0.0007 * entry / risk
        if l <= tp:
            return True, (entry - tp) / risk - 0.0007 * entry / risk
        if close_stop and (t + 300) % close_stop == 0 and c > stop:
            return True, (entry - c) / risk - 0.0007 * entry / risk
        k += 1
    c = m5[min(k, len(m5) - 1)][4]
    return True, (entry - c) / risk - 0.0007 * entry / risk


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    m5_all = R.load_5m()
    m5 = [r for r in m5_all if r[0] >= R.ts("2026-09-01")]
    h1, h4 = R.aggregate(m5, H), R.aggregate(m5, 4 * H)
    P = R.Params()
    atr1, *_ = R.indicators(h1)
    piv1, piv4 = R.pivots(h1, 5), R.pivots(h4, 3)
    e1 = {n: ema([b[4] for b in h1], n) for n in (30, 144)}
    e4 = {n: ema([b[4] for b in h4], n) for n in (30, 144)}
    rows = {}
    for i in range(200, len(h1) - 1):
        t = h1[i][0] + H
        if not (START <= t < END):
            continue
        lv = levels_at(h1, h4, i - 1, piv1, piv4, e1, e4)   # 用上一根收盤時已知的位置
        b, prev = h1[i], h1[i - 1]
        a = atr1[i]
        for name, L in lv.items():
            if not (prev[4] < L <= b[2]):
                continue
            week = next(w for w, s, e in WEEKS if s <= h1[i][0] < e)
            # A：直接在壓力位掛空（這根 K 內就碰到 → 用這根開盤時間起算）
            for sname, stop_mult in (("止損 +0.5ATR", 0.5), ("止損 +1ATR", 1.0)):
                for tname, tr in (("目標 1R", 1.0), ("目標 2R", 2.0)):
                    stop = L + stop_mult * a
                    ok, r = run_trade(m5, h1[i][0], L, stop, L - tr * (stop - L))
                    if ok:
                        rows.setdefault(("A 直接掛空", name, sname, tname), {}).setdefault(week, []).append(r)
            # B：等頂部模型（碰到後 3 根內）
            for k in range(i, min(i + 3, len(h1) - 1)):
                got = [d for d in R.detect(h1, k, P, atr1) if d[0] == "S" and d[1].split()[0] in TOP]
                if got and h1[k][2] >= L - 0.3 * a:
                    side, mname, st, entry, stop_m, extreme = got[0]
                    for sname, stop in (("止損 模型高點", extreme), ("止損 模型高點+0.5ATR", extreme + 0.5 * a)):
                        for tname, tr in (("目標 1R", 1.0), ("目標 2R", 2.0)):
                            if stop <= entry:
                                continue
                            ok, r = run_trade(m5, h1[k][0] + H, entry, stop, entry - tr * (stop - entry))
                            if ok:
                                rows.setdefault(("B 等頂部模型", name, sname, tname), {}).setdefault(week, []).append(r)
                    break

    def agg(d):
        rs = d.get("11/13–19", []) + d.get("11/20–26", [])
        return rs

    print("偏空兩週（11/13–26）各壓力位做空的結果（同一位置多次碰到各算一次；R 已扣手續費）\n")
    out = []
    for key, d in rows.items():
        rs = agg(d)
        w1, w2 = sum(d.get("11/13–19", [])), sum(d.get("11/20–26", []))
        out.append((key, len(rs), sum(rs), sum(1 for r in rs if r > 0) / len(rs), w1, w2,
                    len(d.get("11/13–19", [])), len(d.get("11/20–26", []))))
    out.sort(key=lambda x: -x[2])
    good = [x for x in out if x[1] >= 6 and x[4] > 0 and x[5] > 0]
    print(f"共 {len(out)} 種組合；成交 ≥6 次而且兩週都賺的：{len(good)} 種\n")
    for key, n, tot, wr, w1, w2, n1, n2 in good[:20]:
        print(f"  {key[0]}｜{key[1]:<16}｜{key[2]}｜{key[3]}：{n:2} 次 勝率 {wr * 100:3.0f}% 合計 {tot:+5.1f}R"
              f"（第一週 {n1} 次 {w1:+.1f}R、第二週 {n2} 次 {w2:+.1f}R）")
    print("\n各壓力位整體（所有止損/目標設定平均）：")
    by = {}
    for key, n, tot, wr, w1, w2, n1, n2 in out:
        by.setdefault((key[0], key[1]), []).append((n, tot, w1, w2))
    lst = []
    for (mode, name), v in by.items():
        n = sum(x[0] for x in v) / len(v)
        lst.append((mode, name, n, sum(x[1] for x in v) / len(v), sum(x[2] for x in v) / len(v), sum(x[3] for x in v) / len(v)))
    for mode, name, n, tot, w1, w2 in sorted(lst, key=lambda x: -x[3]):
        print(f"  {mode}｜{name:<16} 平均 {n:4.1f} 次 {tot:+5.1f}R（第一週 {w1:+.1f}、第二週 {w2:+.1f}）")


if __name__ == "__main__":
    main()
