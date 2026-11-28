"""
固定規則版「所長」回測：不用 AI，只用寫死的數字判斷 K 線模型，用 5 分鐘 K 線模擬成交與出場。

依據 personas/suozhang.md：
  - 模型（§3.A / §4.A）：看漲/看跌吞沒、刺透/烏雲蓋頂、錘子線模型/上吊線模型、啟明星/黃昏之星、
    倒錘子模型/流星錘、陰線吞下影線（S-K13，只有空單版）。
  - 前提：反轉模型要在連續下跌 / 上漲之後（§2.3）；要在關鍵點上（§2.3 通則 3、§2.6）。
  - 進場：確認 K 的實體中軸掛限價（§3.A / §4.A）；掛不到不追，先到第一目標就作廢（§2.3 通則 5）。
  - 止損：各模型的失效位，以所做級別收盤確認（§6.3）。
  - 出場：盈利 1% 先平一半、剩下設成本保護（§5.1 第 1 點，第 8、16 課）；反向模型出現必須止盈（§5.3 第 10 點）。
  - 不追：超買超賣區不追（§7.2）；底部模型附近不空、頂部模型附近不多（§2.3 通則 8 及使用者裁定）。
所長沒有給數字的地方（連續幾根、錘子線比例、量要多大、離關鍵位多近算到位），都在 Params 裡用固定值，
並在報告中列出。

用法（專案根目錄）：
    python scripts/rule_backtest.py                 # 預設參數，全期 + 樣本內外 + 11/20–26 那一週
    python scripts/rule_backtest.py --grid          # 參數敏感度
    python scripts/rule_backtest.py --trades week   # 印出某段期間的每一筆
"""

import argparse
import csv
import os
import sys
from dataclasses import dataclass, replace
from datetime import datetime, timezone

KLINES = os.path.join("data", "persona", "replay", "klines", "BTCUSDT.csv")
M5 = 300
TF = {"15m": 900, "1h": 3600, "4h": 14400}


@dataclass(frozen=True)
class Params:
    tf: str = "1h"
    trend_bars: int = 4          # 連續趨勢：模型第一根往前（含）幾根
    trend_min_same: int = 3      # 其中至少幾根同向
    trend_atr: float = 1.0       # 這段淨跌 / 漲至少幾倍 ATR
    vol_ratio: float = 0.8       # 確認 K 的量 ≥ 前一根的幾倍（「至少跟前一根差不多」）
    level_tol_atr: float = 0.3   # 離關鍵位多近算到位（ATR 倍數）
    pivot_k: int = 5             # 擺動高低點：左右各幾根
    expiry_bars: int = 12        # 掛單最多掛幾根所做級別 K
    tp1_pct: float = 1.0         # 盈利多少 % 先平一半
    max_hold_bars: int = 72      # 最多持有幾根
    hard_stop: bool = False      # True = 觸價就止損（不等收盤）；所長教的是收盤確認
    fee_pct: float = 0.07        # 一進一出手續費（掛單 0.02% + 吃單 0.05%），佔名目
    no_long: bool = False        # Q 姐日報偏空：不做多
    use_k13: bool = True
    entry_mode: str = "mid"      # mid = 確認 K 中軸掛限價（所長）；close = 確認 K 收盤後直接進
    tp1_r: float = 0.0           # >0：第一目標改用 R 倍數（取代 tp1_pct）
    opp_exit: bool = True        # 反向模型出現就止盈（§5.3 第 10 點）
    oversold_filter: bool = True # 超買超賣不追（§7.2）
    bigbull_filter: bool = False # 下方有放量大陽線中軸未破時不空（§7.3 第 15 點）
    bigbull_pct: float = 3.0
    bigbull_bars: int = 24
    stop_mode: str = "model"     # model = 各模型自己的失效位；extreme = 模型的最高 / 最低點（空單前高、多單模型低點）
    htf_filter: bool = False     # 小級別服從大級別：大一級維加斯通道（EMA144/169）同方向才做
    loc_mode: str = "all"        # all = 布林 + 前高前低 + 斐波那契；fib_bb = 只用斐波那契與布林


def load_5m():
    with open(KLINES) as f:
        return [[int(float(r[0])) // 1000] + [float(x) for x in r[1:6]] for r in csv.reader(f)]


def aggregate(m5, tf_sec):
    out = []
    for t, o, h, l, c, v in m5:
        s = t // tf_sec * tf_sec
        if out and out[-1][0] == s:
            b = out[-1]
            b[2], b[3], b[4], b[5] = max(b[2], h), min(b[3], l), c, b[5] + v
        else:
            out.append([s, o, h, l, c, v])
    return out


def indicators(bars):
    n = len(bars)
    c = [b[4] for b in bars]
    atr, rsi, bu, bl = [None] * n, [None] * n, [None] * n, [None] * n
    a = None
    up = mv = None
    for i in range(n):
        h, l = bars[i][2], bars[i][3]
        tr = h - l if i == 0 else max(h - l, abs(h - c[i - 1]), abs(l - c[i - 1]))
        a = tr if a is None else (a * 13 + tr) / 14
        atr[i] = a if i >= 14 else None
        if i:
            d = c[i] - c[i - 1]
            u, m = max(d, 0), abs(d)
            up = u if up is None else (u + 5 * up) / 6
            mv = m if mv is None else (m + 5 * mv) / 6
            rsi[i] = up / mv * 100 if mv else 50
        if i >= 20:
            w = c[i - 20:i + 1]
            mu = sum(w) / 21
            sd = (sum((x - mu) ** 2 for x in w) / 21) ** 0.5
            bu[i], bl[i] = mu + 2 * sd, mu - 2 * sd
    return atr, rsi, bu, bl


def pivots(bars, k):
    """回傳每根 K 收盤時「已確認」的最近擺動點列表：conf[i] = [(idx, 'H'/'L', price), ...]（最多 8 個）"""
    n = len(bars)
    found = []
    conf = [None] * n
    last = []
    j = 0
    for i in range(n):
        p = i - k
        if p >= k:
            hs = [bars[x][2] for x in range(p - k, p + k + 1)]
            ls = [bars[x][3] for x in range(p - k, p + k + 1)]
            if bars[p][2] == max(hs):
                last.append((p, "H", bars[p][2]))
            if bars[p][3] == min(ls):
                last.append((p, "L", bars[p][3]))
            last = last[-8:]
        conf[i] = list(last)
    return conf


# ── K 線形狀 ──
def body(b):
    return abs(b[4] - b[1])


def bull(b):
    return b[4] > b[1]


def bear(b):
    return b[4] < b[1]


def mid(b):
    return (b[1] + b[4]) / 2


def rng(b):
    return b[2] - b[3]


def hammer(b):
    r = rng(b)
    lower = min(b[1], b[4]) - b[3]
    upper = b[2] - max(b[1], b[4])
    return r > 0 and body(b) <= 0.35 * r and lower >= 2 * max(body(b), 1e-9) and upper <= max(body(b), 0.15 * r)


def inv_hammer(b):
    r = rng(b)
    lower = min(b[1], b[4]) - b[3]
    upper = b[2] - max(b[1], b[4])
    return r > 0 and body(b) <= 0.35 * r and upper >= 2 * max(body(b), 1e-9) and lower <= max(body(b), 0.15 * r)


def star(b, ref):
    return body(b) <= 0.3 * body(ref)


def detect(bars, i, P: Params, atr):
    """以第 i 根收盤為確認 K，回傳 [(方向, 名稱, 模型第一根 idx, 進場價, 止損位, 模型極值)]"""
    out = []
    b2, b1 = bars[i], bars[i - 1]
    b0 = bars[i - 2] if i >= 2 else None
    # 2 根
    if bear(b1) and bull(b2):
        if body(b2) > body(b1) and b2[4] > b1[1]:
            out.append(("L", "L-K1 看漲吞沒", i - 1, mid(b2), b2[1], min(b1[3], b2[3])))
        elif b2[4] > mid(b1) and b2[4] <= b1[1]:
            out.append(("L", "L-K2 刺透", i - 1, mid(b2), b2[1], min(b1[3], b2[3])))
    if bull(b1) and bear(b2):
        if body(b2) > body(b1) and b2[4] < b1[1]:
            out.append(("S", "S-K1 看跌吞沒", i - 1, mid(b2), b2[1], max(b1[2], b2[2])))
        elif b2[4] < mid(b1) and b2[4] >= b1[1]:
            out.append(("S", "S-K2 烏雲蓋頂", i - 1, mid(b2), b2[1], max(b1[2], b2[2])))
    # 3 根
    if b0 is not None:
        if bear(b0) and bull(b2):
            if hammer(b1):
                out.append(("L", "L-K3 錘子線模型", i - 2, mid(b2), b1[3], b1[3]))
            elif star(b1, b0) and b2[4] > mid(b0):
                out.append(("L", "L-K4 啟明星", i - 2, mid(b2), min(b2[1], b2[4]), min(b0[3], b1[3], b2[3])))
            elif inv_hammer(b1):
                out.append(("L", "L-K5 倒錘子模型", i - 2, mid(b2), min(b2[1], b2[4]), min(b0[3], b1[3], b2[3])))
        if bull(b0) and bear(b2):
            if hammer(b1):
                out.append(("S", "S-K3 上吊線模型", i - 2, mid(b2), max(b2[1], b2[4]), max(b0[2], b1[2], b2[2])))
            elif star(b1, b0) and b2[4] < mid(b0):
                out.append(("S", "S-K4 黃昏之星", i - 2, mid(b2), b1[2], max(b0[2], b1[2], b2[2])))
            elif inv_hammer(b1):
                out.append(("S", "S-K5 流星錘", i - 2, mid(b2), b1[2], b1[2]))
    # 陰線吞下影線（續跌，空單）
    if P.use_k13 and i >= 4 and bear(b2) and b2[4] < min(bars[x][3] for x in range(i - 3, i)):
        out.append(("S", "S-K13 陰線吞下影線", i, mid(b2), b2[1], b2[2]))
    return out


def trend_ok(bars, start, side, P, atr):
    a = atr[start]
    if a is None or start - P.trend_bars + 1 < 0:
        return False
    w = bars[start - P.trend_bars + 1:start + 1]
    if side == "L":
        same = sum(1 for b in w if bear(b))
        move = w[0][1] - w[-1][4]
    else:
        same = sum(1 for b in w if bull(b))
        move = w[-1][4] - w[0][1]
    return same >= P.trend_min_same and move >= P.trend_atr * a


def at_key_level(bars, i, side, extreme, P, atr, bu, bl, piv):
    """位置：布林外軌、前高前低、斐波那契 0.5/0.618/0.786/0.886。回傳說明或 None"""
    a = atr[i]
    tol = P.level_tol_atr * a
    if side == "L" and bl[i] is not None and extreme <= bl[i]:
        return "布林下軌"
    if side == "S" and bu[i] is not None and extreme >= bu[i]:
        return "布林上軌"
    pts = piv[i]
    for p in ([] if P.loc_mode == "fib_bb" else pts):
        if side == "L" and p[1] == "L" and abs(extreme - p[2]) <= tol:
            return "前低"
        if side == "S" and p[1] == "H" and abs(extreme - p[2]) <= tol:
            return "前高"
    # 最近一段：做多看「起漲低點→高點」的回撤支撐；做空看「高點→低點」的反彈壓力
    hs = [p for p in pts if p[1] == "H"]
    ls = [p for p in pts if p[1] == "L"]
    if side == "L" and hs and ls:
        h = hs[-1]
        lo = [p for p in ls if p[0] < h[0]]
        if lo and h[2] > lo[-1][2]:
            H, L = h[2], lo[-1][2]
            for r in (0.5, 0.618, 0.786, 0.886):
                if abs(extreme - (H - r * (H - L))) <= tol:
                    return f"回撤 {r}"
    if side == "S" and hs and ls:
        lw = ls[-1]
        hi = [p for p in hs if p[0] < lw[0]]
        if hi and hi[-1][2] > lw[2]:
            H, L = hi[-1][2], lw[2]
            for r in (0.5, 0.618, 0.786, 0.886):
                if abs(extreme - (L + r * (H - L))) <= tol:
                    return f"反彈 {r}"
    return None


HTF_OF = {"15m": 3600, "1h": 14400, "4h": 86400}


def _ema(vals, n):
    out, k, cur = [], 2 / (n + 1), None
    for v in vals:
        cur = v if cur is None else v * k + cur * (1 - k)
        out.append(cur)
    return out


def htf_trend(bars, P):
    """每根 K 收盤當下，大一級最近一根已收盤 K 相對 EMA144/169：+1 在上（只做多）、-1 在下（只做空）、0 在通道內"""
    tf, htf = TF[P.tf], HTF_OF[P.tf]
    hb = []
    for b in bars:
        st = b[0] // htf * htf
        if hb and hb[-1][0] == st:
            hb[-1][4] = b[4]
        else:
            hb.append([st, b[1], b[2], b[3], b[4]])
    closes = [b[4] for b in hb]
    e1, e2 = _ema(closes, 144), _ema(closes, 169)
    out, j = [], -1
    for b in bars:
        t_close = b[0] + tf
        while j + 1 < len(hb) and hb[j + 1][0] + htf <= t_close:
            j += 1
        if j < 169:
            out.append(0)
            continue
        c = closes[j]
        out.append(1 if c > max(e1[j], e2[j]) else -1 if c < min(e1[j], e2[j]) else 0)
    return out


def build_signals(bars, P: Params):
    atr, rsi, bu, bl = indicators(bars)
    trend_dir = htf_trend(bars, P) if P.htf_filter else None
    piv = pivots(bars, P.pivot_k)
    sigs = []
    recent = []   # 最近的反轉模型區間：(方向, 低, 高, 確認K實體邊界, 到期 idx)
    for i in range(30, len(bars)):
        if atr[i] is None:
            continue
        # 更新：確認 K 被收盤破掉的模型失效
        c = bars[i][4]
        recent = [z for z in recent if z[4] >= i and not (z[0] == "L" and c < z[3]) and not (z[0] == "S" and c > z[3])]
        for side, name, start, entry, stop, extreme in detect(bars, i, P, atr):
            if name.startswith("S-K13"):
                loc = "跌破前幾根下影"
            else:
                if not trend_ok(bars, start, side, P, atr):
                    continue
                loc = at_key_level(bars, i, side, extreme, P, atr, bu, bl, piv)
                if loc is None:
                    continue
            if bars[i][5] < P.vol_ratio * bars[i - 1][5]:
                continue
            if side == "L" and P.no_long:
                continue
            if trend_dir is not None and trend_dir[i] != (1 if side == "L" else -1):
                continue
            if P.stop_mode == "extreme":
                stop = extreme
            if P.entry_mode == "close":
                entry = c
            # 超買超賣不追（§7.2）
            if P.oversold_filter and side == "S" and (rsi[i] < 20 or c < bl[i]):
                continue
            if P.oversold_filter and side == "L" and (rsi[i] > 80 or c > bu[i]):
                continue
            # 下方有放量大陽線、中軸還沒被收破 → 不空（§7.3 第 15 點）
            if P.bigbull_filter and side == "S":
                blocked = False
                for j in range(max(1, i - P.bigbull_bars), i):
                    bj = bars[j]
                    if bull(bj) and (bj[4] - bj[1]) / bj[1] * 100 >= P.bigbull_pct and bj[5] >= bars[j - 1][5]:
                        m = mid(bj)
                        if m < entry and all(bars[x][4] >= m for x in range(j + 1, i + 1)):
                            blocked = True
                            break
                if blocked:
                    continue
            # 底部模型附近不空、頂部模型附近不多（使用者裁定的範圍）
            if any(z[0] != side and z[1] <= entry <= z[2] for z in recent):
                continue
            risk = abs(entry - stop)
            if risk < 0.1 * atr[i]:
                continue
            if (side == "L" and stop >= entry) or (side == "S" and stop <= entry):
                continue
            sigs.append(dict(i=i, t=bars[i][0] + TF[P.tf], side=side, name=name, loc=loc,
                             entry=entry, stop=stop, risk=risk))
            if not name.startswith("S-K13"):
                lo, hi = min(bars[x][3] for x in range(start, i + 1)), max(bars[x][2] for x in range(start, i + 1))
                edge = min(bars[i][1], bars[i][4]) if side == "L" else max(bars[i][1], bars[i][4])
                recent.append((side, lo, hi, edge, i + 48))
    return sigs


def opposite_model_at(bars, i, side, P, atr):
    return any(s != side for s, *_ in detect(bars, i, P, atr))


def simulate(m5, bars, sigs, P: Params, t_from=None, t_to=None):
    tf = TF[P.tf]
    atr, *_ = indicators(bars)
    idx_of = {b[0]: k for k, b in enumerate(bars)}
    m5_i = {row[0]: k for k, row in enumerate(m5)}
    trades = []
    busy_until = 0
    for s in sigs:
        if t_from and s["t"] < t_from or t_to and s["t"] >= t_to:
            continue
        if s["t"] < busy_until:
            continue
        if P.no_long and s["side"] == "L":
            continue
        long = s["side"] == "L"
        e, stop = s["entry"], s["stop"]
        tp1 = e * (1 + P.tp1_pct / 100) if long else e * (1 - P.tp1_pct / 100)
        if P.tp1_r > 0:
            tp1 = e + P.tp1_r * s["risk"] if long else e - P.tp1_r * s["risk"]
        k = m5_i.get(s["t"])
        if k is None:
            continue
        deadline = s["t"] + P.expiry_bars * tf
        fill_t = None
        res = None
        while k < len(m5) and m5[k][0] < deadline:
            t, o, h, l, c, v = m5[k]
            if P.entry_mode == "close" or (long and l <= e) or (not long and h >= e):
                fill_t = t
                break
            if (long and h >= tp1) or (not long and l <= tp1):
                res = "先到目標作廢"
                break
            k += 1
        if fill_t is None:
            trades.append(dict(s, result=res or "掛單到期", r=None, end=m5[min(k, len(m5) - 1)][0]))
            busy_until = m5[min(k, len(m5) - 1)][0]
            continue
        # 持倉
        size, realized, be = 1.0, 0.0, False
        cur_stop = stop
        exit_note = None
        hold_deadline = fill_t + P.max_hold_bars * tf
        first = True
        while k < len(m5):
            t, o, h, l, c, v = m5[k]
            sgn = 1 if long else -1
            # 觸價類：成本保護、硬止損、第一目標
            if not first or True:
                if be and ((long and l <= e) or (not long and h >= e)):
                    exit_note, px = "成本保護出場", e
                    realized += size * 0
                    size = 0
                    break
                if P.hard_stop and not be and ((long and l <= cur_stop) or (not long and h >= cur_stop)):
                    realized += size * sgn * (cur_stop - e)
                    size = 0
                    exit_note = "觸價止損"
                    break
                if not be and ((long and h >= tp1) or (not long and l <= tp1)):
                    realized += 0.5 * sgn * (tp1 - e)
                    size = 0.5
                    be = True
            first = False
            # 所做級別收盤時：收盤止損、反向模型、持有上限
            if (t + M5) % tf == 0:
                bi = idx_of.get(t + M5 - tf)
                if bi is not None:
                    if not be and ((long and c < cur_stop) or (not long and c > cur_stop)):
                        realized += size * sgn * (c - e)
                        size = 0
                        exit_note = "收盤止損"
                        break
                    if P.opp_exit and sgn * (c - e) > 0 and opposite_model_at(bars, bi, s["side"], P, atr):
                        realized += size * sgn * (c - e)
                        size = 0
                        exit_note = "反向模型止盈"
                        break
                    if t + M5 >= hold_deadline:
                        realized += size * sgn * (c - e)
                        size = 0
                        exit_note = "持有到期"
                        break
            k += 1
        fee = P.fee_pct / 100 * e
        r = (realized - fee) / s["risk"]
        trades.append(dict(s, result=exit_note or "資料結束", r=r, gross_r=realized / s["risk"],
                           fill=fill_t, end=m5[min(k, len(m5) - 1)][0], half=be))
        busy_until = m5[min(k, len(m5) - 1)][0]
    return trades


def summarize(trades, label):
    filled = [x for x in trades if x["r"] is not None]
    n = len(filled)
    if not n:
        return f"{label}: 訊號 {len(trades)}，成交 0"
    rs = [x["r"] for x in filled]
    win = sum(1 for r in rs if r > 0)
    tot = sum(rs)
    eq, peak, dd = 1.0, 1.0, 0.0
    for r in rs:
        eq *= 1 + 0.01 * r
        peak = max(peak, eq)
        dd = max(dd, 1 - eq / peak)
    pos, neg = sum(r for r in rs if r > 0), -sum(r for r in rs if r < 0)
    return (f"{label}: 訊號 {len(trades)}，成交 {n}，勝率 {win / n * 100:.0f}%，合計 {tot:+.1f}R，"
            f"每筆 {tot / n:+.3f}R，獲利因子 {pos / neg if neg else float('inf'):.2f}，"
            f"最差 {min(rs):+.1f}R，每筆冒 1% 的帳戶 {(eq - 1) * 100:+.1f}%（最大回撤 {dd * 100:.1f}%）")


def ts(text):
    return int(datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())


PERIODS = {
    "all": (None, None),
    "in": (None, ts("2025-01-01")),
    "out": (ts("2025-01-01"), None),
    "2026": (ts("2026-01-01"), None),
    "week": (ts("2026-11-20"), ts("2026-11-27")),
    "prev": (ts("2026-11-13"), ts("2026-11-20")),
}


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--grid", action="store_true")
    ap.add_argument("--trades", choices=list(PERIODS))
    ap.add_argument("--tf", default="1h")
    args = ap.parse_args()
    m5 = load_5m()
    cache = {}

    def run(P, period):
        if P.tf not in cache:
            cache[P.tf] = aggregate(m5, TF[P.tf])
        bars = cache[P.tf]
        key = (P.tf, P.trend_bars, P.trend_min_same, P.trend_atr, P.vol_ratio, P.level_tol_atr, P.pivot_k, P.use_k13,
               P.entry_mode, P.oversold_filter, P.bigbull_filter, P.bigbull_pct, P.no_long, P.stop_mode, P.htf_filter,
               P.loc_mode)
        if key not in cache:
            cache[key] = build_signals(bars, P)
        a, b = PERIODS[period]
        return simulate(m5, bars, cache[key], P, a, b)

    base = Params(tf=args.tf)
    print(f"資料：BTCUSDT 5m {datetime.fromtimestamp(m5[0][0], timezone.utc):%Y-%m-%d} → "
          f"{datetime.fromtimestamp(m5[-1][0], timezone.utc):%Y-%m-%d}，週期 {base.tf}")
    if args.trades:
        P = replace(base, no_long=False)
        for x in run(P, args.trades):
            t = datetime.fromtimestamp(x["t"], timezone.utc).strftime("%m-%d %H:%M")
            print(f"{t} {'多' if x['side'] == 'L' else '空'} {x['name']:<10} {x['loc']:<8} 進 {x['entry']:.1f} "
                  f"損 {x['stop']:.1f} → {x['result']}" + (f" {x['r']:+.2f}R" if x["r"] is not None else ""))
        return
    if args.grid:
        for tf in ("1h", "4h"):
            for tb in (3, 4, 5):
                for vr in (0.5, 0.8, 1.0):
                    P = replace(base, tf=tf, trend_bars=tb, trend_min_same=tb - 1, vol_ratio=vr)
                    print(f"[{tf} 連續{tb}根 量≥{vr}] " + summarize(run(P, "in"), "樣本內")
                          + " ｜ " + summarize(run(P, "out"), "樣本外").split(": ", 1)[1])
        return
    for period in ("all", "in", "out", "2026", "week"):
        print(summarize(run(base, period), f"[{period}] 收盤止損"))
        print(summarize(run(replace(base, hard_stop=True), period), f"[{period}] 觸價止損"))
    print(summarize(run(replace(base, no_long=True), "week"), "[week] 收盤止損＋只做空（Q 姐偏空）"))
    for side in ("L", "S"):
        tr = [x for x in run(base, "all") if x["side"] == side]
        print(summarize(tr, f"[all] 只看{'多' if side == 'L' else '空'}單"))
    by = {}
    for x in run(base, "all"):
        if x["r"] is not None:
            by.setdefault(x["name"], []).append(x["r"])
    for name, rs in sorted(by.items(), key=lambda kv: -len(kv[1])):
        print(f"  {name:<12} 成交 {len(rs):>4}，勝率 {sum(1 for r in rs if r > 0) / len(rs) * 100:3.0f}%，"
              f"每筆 {sum(rs) / len(rs):+.3f}R，合計 {sum(rs):+.1f}R")


if __name__ == "__main__":
    main()
