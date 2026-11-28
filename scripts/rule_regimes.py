"""
所長固定規則版：在什麼行情下做得比較好？每筆單用「進場當下已知」的資料分類，
並要求前半段（2022/10–2024）和後半段（2025–2026）都成立才算數。

    python scripts/rule_regimes.py [--tf 1h]
"""

import argparse
import math
import sys
from datetime import datetime, timezone

sys.path.insert(0, "scripts")
import rule_backtest as R  # noqa: E402

SPLIT = R.ts("2025-01-01")
DAY = 86400


def daily_features(m5):
    d = R.aggregate(m5, DAY)
    closes = [b[4] for b in d]
    e144, e169 = [], []
    k1, k2 = 2 / 145, 2 / 170
    a = b = None
    for c in closes:
        a = c if a is None else c * k1 + a * (1 - k1)
        b = c if b is None else c * k2 + b * (1 - k2)
        e144.append(a)
        e169.append(b)
    starts = [x[0] for x in d]
    return d, closes, e144, e169, starts


def last_closed_day(starts, t):
    """t 之前最後一根已收盤日線的 index"""
    lo, hi = 0, len(starts)
    while lo < hi:
        m = (lo + hi) // 2
        if starts[m] + DAY <= t:
            lo = m + 1
        else:
            hi = m
    return lo - 1


def features(x, daily, atr_pct):
    d, closes, e144, e169, starts = daily
    j = last_closed_day(starts, x["t"])
    f = {}
    if j >= 169:
        c = closes[j]
        f["日線大趨勢"] = "通道上（多頭）" if c > max(e144[j], e169[j]) else "通道下（空頭）" if c < min(e144[j], e169[j]) else "通道內"
        trend = 1 if c > max(e144[j], e169[j]) else -1 if c < min(e144[j], e169[j]) else 0
        side = 1 if x["side"] == "L" else -1
        f["順勢或逆勢"] = "順大趨勢" if trend == side else "逆大趨勢" if trend == -side else "大趨勢不明"
    if j >= 30:
        r30 = (closes[j] / closes[j - 30] - 1) * 100
        f["近30天漲跌"] = "大漲 >+15%" if r30 > 15 else "漲 +5~15%" if r30 > 5 else "大跌 <-15%" if r30 < -15 else "跌 -5~-15%" if r30 < -5 else "持平 ±5%"
    if j >= 14:
        net = abs(closes[j] - closes[j - 14])
        path = sum(abs(closes[k] - closes[k - 1]) for k in range(j - 13, j + 1))
        er = net / path if path else 0
        f["趨勢或盤整（14天走勢效率）"] = "盤整 <0.2" if er < 0.2 else "趨勢 >0.4" if er > 0.4 else "中間 0.2–0.4"
    f["波動（1h ATR 佔價格）"] = atr_pct
    hour = datetime.fromtimestamp(x["t"], timezone.utc).hour
    f["時段（UTC）"] = "亞洲 00–08" if hour < 8 else "歐洲 08–13" if hour < 13 else "美國 13–21" if hour < 21 else "深夜 21–24"
    f["北京時間"] = "北京白天 08–20" if hour < 12 else "北京晚上 20–08"
    wd = datetime.fromtimestamp(x["t"], timezone.utc).weekday()
    f["週末或平日"] = "週末" if wd >= 5 else "平日"
    f["方向"] = "做多" if x["side"] == "L" else "做空"
    return f


def tstat(rs):
    n = len(rs)
    if n < 3:
        return 0.0
    m = sum(rs) / n
    sd = math.sqrt(sum((r - m) ** 2 for r in rs) / (n - 1))
    return m / (sd / math.sqrt(n)) if sd else 0.0


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--tf", default="1h")
    args = ap.parse_args()
    m5 = R.load_5m()
    bars = R.aggregate(m5, R.TF[args.tf])
    P = R.Params(tf=args.tf)
    atr, *_ = R.indicators(bars)
    sigs = R.build_signals(bars, P)
    trades = [x for x in R.simulate(m5, bars, sigs, P) if x["r"] is not None]
    daily = daily_features(m5)
    # 波動分三等份：門檻只用前半段算
    first = sorted(atr[x["i"]] / x["entry"] * 100 for x in trades if x["fill"] < SPLIT)
    q1, q2 = first[len(first) // 3], first[2 * len(first) // 3]
    for x in trades:
        a = atr[x["i"]] / x["entry"] * 100
        x["feat"] = features(x, daily, "低波動" if a < q1 else "高波動" if a > q2 else "中波動")

    def line(name, rs_all):
        a = [x for x in rs_all if x["fill"] < SPLIT]
        b = [x for x in rs_all if x["fill"] >= SPLIT]

        def st(xs, key="r"):
            rs = [x[key] for x in xs]
            if not rs:
                return "   -   "
            return f"{len(rs):4} 筆 勝率{sum(1 for r in rs if r > 0) / len(rs) * 100:3.0f}% 每筆{sum(rs) / len(rs):+.2f}R"
        both_pos = a and b and sum(x["r"] for x in a) > 0 and sum(x["r"] for x in b) > 0
        g = [x["gross_r"] for x in rs_all]
        mark = "  ← 前後半段都賺" if both_pos else ""
        print(f"  {name:<16} 全部 {st(rs_all)}（未扣費 {sum(g) / len(g):+.2f}R，t={tstat([x['r'] for x in rs_all]):+.1f}）"
              f" ｜ 前半 {st(a)} ｜ 後半 {st(b)}{mark}")

    print(f"{args.tf} 所長預設規則，成交 {len(trades)} 筆（扣手續費 0.07%）")
    line("全部", trades)
    for feat in ["方向", "日線大趨勢", "順勢或逆勢", "趨勢或盤整（14天走勢效率）", "近30天漲跌", "波動（1h ATR 佔價格）",
                 "時段（UTC）", "北京時間", "週末或平日"]:
        print(f"\n{feat}")
        vals = sorted({x["feat"].get(feat) for x in trades if x["feat"].get(feat)})
        for v in vals:
            line(v, [x for x in trades if x["feat"].get(feat) == v])
    # 模型名稱
    print("\n模型")
    for name in sorted({x["name"] for x in trades}):
        sub = [x for x in trades if x["name"] == name]
        if len(sub) >= 20:
            line(name, sub)
    # 「模型成功率下降要收手」：最近 N 筆（含沒做的）合計 > 0 才做
    print("\n「最近做得順才做」：只在最近 N 筆的結果合計 > 0 時才做下一筆")
    for N in (5, 10, 20, 30):
        taken = [x for k, x in enumerate(trades) if k >= N and sum(t["r"] for t in trades[k - N:k]) > 0]
        line(f"最近 {N} 筆 > 0", taken)
    # 月份：好月份會不會延續到下個月
    months = {}
    for x in trades:
        k = datetime.fromtimestamp(x["fill"], timezone.utc).strftime("%Y-%m")
        months.setdefault(k, []).append(x["r"])
    ks = sorted(months)
    mr = [sum(months[k]) for k in ks]
    pos = [k for k, v in zip(ks, mr) if v > 0]
    print(f"\n月份：{len(ks)} 個月，賺錢的 {len(pos)} 個月：{', '.join(pos)}")
    pairs = list(zip(mr, mr[1:]))
    mx, my = sum(a for a, _ in pairs) / len(pairs), sum(b for _, b in pairs) / len(pairs)
    cov = sum((a - mx) * (b - my) for a, b in pairs)
    corr = cov / math.sqrt(sum((a - mx) ** 2 for a, _ in pairs) * sum((b - my) ** 2 for _, b in pairs))
    print(f"這個月賺不賺，和下個月賺不賺的相關係數：{corr:+.2f}")
    after_good = [b for a, b in pairs if a > 0]
    print(f"賺錢月份的下一個月：{len(after_good)} 次，平均 {sum(after_good) / len(after_good):+.1f}R，"
          f"其中賺錢 {sum(1 for b in after_good if b > 0)} 次")


if __name__ == "__main__":
    main()
