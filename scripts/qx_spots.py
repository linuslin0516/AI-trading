"""
無條件相信 Q 姐的方向，只問：在她說「偏空 / 偏多 / 中性」時，所長的哪一種位置最適合進場？

偏空：實際的偏空兩週（11/13–26）。
偏多、中性：日報還沒出現過，用歷史上「兩週大漲」「兩週盤整」的時段代替（假設那時她這樣說）。
做空看壓力位、做多看支撐位；中性只做箱體上沿空、下沿多（所長：震盪只做邊界，中間不做）。
進場兩種：A 直接在位置掛單；B 碰到位置後 3 根 1H 內出現所長的反轉模型，在模型 K 的中軸掛單。
止損：位置外 1 倍 ATR（A）或模型極值外 0.5 倍 ATR（B）；目標 1R / 2R；5 分鐘 K 模擬，扣手續費 0.07%。

    python scripts/qx_spots.py
"""

import sys
from datetime import datetime, timezone

sys.path.insert(0, "scripts")
import rule_backtest as R  # noqa: E402

H = 3600
FEE = 0.0007
TOP = ("S-K1", "S-K2", "S-K3", "S-K4", "S-K5")
BOTTOM = ("L-K1", "L-K2", "L-K3", "L-K4", "L-K5")


def ema(vals, n):
    out, k, cur = [], 2 / (n + 1), None
    for v in vals:
        cur = v if cur is None else v * k + cur * (1 - k)
        out.append(cur)
    return out


def boll(closes, i):
    if i < 20:
        return None, None, None
    w = closes[i - 20:i + 1]
    m = sum(w) / 21
    sd = (sum((x - m) ** 2 for x in w) / 21) ** 0.5
    return m + 2 * sd, m, m - 2 * sd


class Market:
    def __init__(self, m5, h1=None, h4=None):
        """m5：5 分鐘 K（回測用）；實盤可直接給 h1、h4（[開盤秒, 開, 高, 低, 收, 量]，只含已收盤 K）"""
        self.m5 = m5
        self.h1 = h1 if h1 is not None else R.aggregate(m5, H)
        self.h4 = h4 if h4 is not None else R.aggregate(m5, 4 * H)
        self.atr, *_ = R.indicators(self.h1)
        self.piv1, self.piv4 = R.pivots(self.h1, 5), R.pivots(self.h4, 3)
        c1, c4 = [b[4] for b in self.h1], [b[4] for b in self.h4]
        self.c1, self.c4 = c1, c4
        self.e1 = {n: ema(c1, n) for n in (30, 144)}
        self.e4 = {n: ema(c4, n) for n in (30, 144)}
        self.m5_index = {r[0]: k for k, r in enumerate(m5)}

    def h4_index(self, t_close):
        j = None
        for k in range(len(self.h4)):
            if self.h4[k][0] + 4 * H <= t_close:
                j = k
            else:
                break
        return j

    def levels(self, i, side):
        """第 i 根 1H 收盤時已知的位置。side=S 壓力位，side=L 支撐位"""
        t_close = self.h1[i][0] + H
        j = self.h4_index(t_close)
        lv = {}
        up, mid, lo = boll(self.c1, i)
        if up:
            lv["1H 布林" + ("上軌" if side == "S" else "下軌")] = up if side == "S" else lo
            lv["1H 布林中軌"] = mid
        lv["1H 生命線 EMA30"] = self.e1[30][i]
        lv["1H 維加斯 EMA144"] = self.e1[144][i]
        if j is not None and j > 30:
            up4, mid4, lo4 = boll(self.c4, j)
            if up4:
                lv["4H 布林中軌"] = mid4
                lv["4H 布林" + ("上軌" if side == "S" else "下軌")] = up4 if side == "S" else lo4
            lv["4H 生命線 EMA30"] = self.e4[30][j]
        for name, piv, bars, idx in (("1H", self.piv1[i], self.h1, i),
                                     ("4H", self.piv4[j] if j is not None else [], self.h4, j)):
            if idx is None:
                continue
            if side == "S":
                hs = [p for p in piv if p[1] == "H"]
                if hs:
                    hp = hs[-1]
                    low = min(b[3] for b in bars[hp[0]:idx + 1])
                    if hp[2] > low:
                        for r in (0.382, 0.5, 0.618, 0.786, 0.886):
                            lv[f"{name} 反彈 {r}"] = low + r * (hp[2] - low)
                    ls = [p for p in piv if p[1] == "L" and p[0] < hp[0]]
                    if ls and bars[idx][4] < ls[-1][2]:
                        lv[f"{name} 跌破的前低（反抽）"] = ls[-1][2]
            else:
                ls = [p for p in piv if p[1] == "L"]
                if ls:
                    lp = ls[-1]
                    high = max(b[2] for b in bars[lp[0]:idx + 1])
                    if high > lp[2]:
                        for r in (0.382, 0.5, 0.618, 0.786, 0.886):
                            lv[f"{name} 回調 {r}"] = high - r * (high - lp[2])
                    hs = [p for p in piv if p[1] == "H" and p[0] < lp[0]]
                    if hs and bars[idx][4] > hs[-1][2]:
                        lv[f"{name} 突破的前高（回踩）"] = hs[-1][2]
        return lv

    def box(self, i, n=48):
        w = self.h1[i - n + 1:i + 1]
        return max(b[2] for b in w), min(b[3] for b in w)


def trade(mk, t0, side, entry, stop, tp, expiry_h=12, hold_h=24):
    m5 = mk.m5
    k = mk.m5_index.get(t0)
    if k is None:
        return None
    risk = abs(stop - entry)
    sgn = -1 if side == "S" else 1
    fill = None
    while k < len(m5) and m5[k][0] < t0 + expiry_h * H:
        o, h, l = m5[k][1], m5[k][2], m5[k][3]
        if (side == "S" and h >= entry) or (side == "L" and l <= entry):
            fill = m5[k][0]
            break
        if (side == "S" and l <= tp) or (side == "L" and h >= tp):
            return None
        k += 1
    if fill is None:
        return None
    while k < len(m5) and m5[k][0] < fill + hold_h * H:
        h, l = m5[k][2], m5[k][3]
        if (side == "S" and h >= stop) or (side == "L" and l <= stop):
            return -1 - FEE * entry / risk
        if (side == "S" and l <= tp) or (side == "L" and h >= tp):
            return abs(tp - entry) / risk - FEE * entry / risk
        k += 1
    c = m5[min(k, len(m5) - 1)][4]
    return sgn * (c - entry) / risk - FEE * entry / risk


def study(mk, windows, sides, P, box_mode=False):
    rows = {}
    for wname, a, b in windows:
        for i in range(200, len(mk.h1) - 4):
            if not (a <= mk.h1[i][0] < b):
                continue
            bar, prev = mk.h1[i], mk.h1[i - 1]
            atr = mk.atr[i - 1]
            for side in sides:
                if box_mode:
                    top, bot = mk.box(i - 1)
                    lv = {"箱體上沿（近 48 根 1H）" if side == "S" else "箱體下沿（近 48 根 1H）": top if side == "S" else bot}
                else:
                    lv = mk.levels(i - 1, side)
                for name, L in lv.items():
                    touched = (prev[4] < L <= bar[2]) if side == "S" else (prev[4] > L >= bar[3])
                    if not touched:
                        continue
                    sgn = 1 if side == "S" else -1
                    for tr in (1.0, 2.0):
                        stop = L + sgn * atr
                        r = trade(mk, bar[0], side, L, stop, L - sgn * tr * atr)
                        if r is not None:
                            rows.setdefault(("A 直接掛單", side, name, f"目標 {tr:g}R"), {}).setdefault(wname, []).append(r)
                    models = TOP if side == "S" else BOTTOM
                    for k in range(i, i + 3):
                        got = [d for d in R.detect(mk.h1, k, P, mk.atr) if d[0] == side and d[1].split()[0] in models]
                        near = mk.h1[k][2] >= L - 0.3 * atr if side == "S" else mk.h1[k][3] <= L + 0.3 * atr
                        if got and near:
                            _, mname, _, entry, _, extreme = got[0]
                            stop = extreme + sgn * 0.5 * atr
                            risk = abs(stop - entry)
                            for tr in (1.0, 2.0):
                                r = trade(mk, mk.h1[k][0] + H, side, entry, stop, entry - sgn * tr * risk)
                                if r is not None:
                                    rows.setdefault(("B 等反轉模型", side, name, f"目標 {tr:g}R"), {}).setdefault(wname, []).append(r)
                            break
    return rows


def report(title, rows, windows, baseline):
    print(f"\n========== {title} ==========")
    print("對照（每小時開盤無腦進場，止損 1ATR）：" + "；".join(baseline))
    out = []
    for key, d in rows.items():
        rs = sum(d.values(), [])
        per = [sum(d.get(w, [])) for w, *_ in windows]
        out.append((key, len(rs), sum(rs) / len(rs), sum(1 for r in rs if r > 0) / len(rs), per,
                    [len(d.get(w, [])) for w, *_ in windows]))
    good = [x for x in out if x[1] >= 6 and all(p > 0 for p in x[4])]
    good.sort(key=lambda x: -x[2])
    print(f"兩段都賺、而且至少 6 次的：{len(good)} 種（共 {len(out)} 種）")
    for key, n, avg, wr, per, ns in good[:10]:
        print(f"  {key[0]}｜{'做空' if key[1] == 'S' else '做多'}｜{key[2]:<18}｜{key[3]}：{n:2} 次 勝率 {wr * 100:3.0f}% "
              f"每筆 {avg:+.2f}R（" + "、".join(f"{w} {c} 次 {p:+.1f}R" for (w, *_), c, p in zip(windows, ns, per)) + "）")
    bad = sorted([x for x in out if x[1] >= 6], key=lambda x: x[2])[:5]
    print("  最差的幾種：" + "；".join(f"{k[0][:1]} {k[2]} {k[3]} 每筆 {a:+.2f}R" for k, n, a, *_ in bad))


def baseline(mk, windows, side):
    res = []
    sgn = 1 if side == "S" else -1
    for tr in (1.0, 2.0):
        rs = []
        for _, a, b in windows:
            for i in range(200, len(mk.h1) - 1):
                if a <= mk.h1[i][0] < b:
                    e = mk.h1[i][1]
                    r = trade(mk, mk.h1[i][0], side, e, e + sgn * mk.atr[i - 1], e - sgn * tr * mk.atr[i - 1])
                    if r is not None:
                        rs.append(r)
        res.append(f"{'空' if side == 'S' else '多'} 目標 {tr:g}R 每筆 {sum(rs) / len(rs):+.2f}R")
    return res


def pick_windows(m5, kind, n=2):
    """從 2023 起挑兩段不重疊的兩週：kind=up 漲最多；flat 漲跌最小且來回最多"""
    d = R.aggregate(m5, 86400)
    d = [x for x in d if x[0] >= R.ts("2023-01-01") and x[0] < R.ts("2026-11-01")]
    cands = []
    for k in range(0, len(d) - 14):
        ret = d[k + 13][4] / d[k][1] - 1
        path = sum(abs(d[j][4] - d[j - 1][4]) for j in range(k + 1, k + 14)) / d[k][1]
        score = ret if kind == "up" else -abs(ret) + 0.3 * path
        cands.append((score, d[k][0], ret))
    cands.sort(reverse=True)
    chosen = []
    for score, t, ret in cands:
        if all(abs(t - c[1]) > 30 * 86400 for c in chosen):
            chosen.append((score, t, ret))
        if len(chosen) == n:
            break
    out = []
    for _, t, ret in sorted(chosen, key=lambda x: x[1]):
        s = datetime.fromtimestamp(t, timezone.utc)
        e = datetime.fromtimestamp(t + 14 * 86400, timezone.utc)
        out.append((f"{s:%Y/%m/%d}–{e:%m/%d}（{ret * 100:+.0f}%）", t, t + 14 * 86400))
    return out


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    m5_all = R.load_5m()
    P = R.Params()
    bear_w = [("11/13–19", R.ts("2026-11-13") + 2 * H, R.ts("2026-11-20")), ("11/20–26", R.ts("2026-11-20"), R.ts("2026-11-27"))]
    up_w = pick_windows(m5_all, "up")
    flat_w = pick_windows(m5_all, "flat")
    for title, windows, sides, box in (("Q 姐偏空 → 只做空（實際偏空的兩週）", bear_w, ("S",), False),
                                       ("Q 姐偏多 → 只做多（代用：兩段兩週大漲）", up_w, ("L",), False),
                                       ("Q 姐中性 → 只做箱體邊界（代用：兩段兩週盤整）", flat_w, ("S", "L"), True)):
        lo = min(w[1] for w in windows) - 40 * 86400
        hi = max(w[2] for w in windows) + 3 * 86400
        rows, base = {}, []
        for w in windows:   # 每段各自建一份行情，避免整份四年太慢
            mk = Market([r for r in m5_all if w[1] - 40 * 86400 <= r[0] < w[2] + 3 * 86400])
            part = study(mk, [w], sides, P, box_mode=box)
            for k, v in part.items():
                rows.setdefault(k, {}).update(v)
        mk_all = Market([r for r in m5_all if lo <= r[0] < hi])
        for s in sides:
            base += baseline(mk_all, windows, s)
        report(title, rows, windows, base)


if __name__ == "__main__":
    main()
