"""
playbook §12（Q 姐方向 × 所長位置）的完整策略模擬：固定規則、不用 AI、一次只持有一筆。

每根 1H 收盤時（手上沒有單、也沒有掛單才找新單）：
  1. 先看「等模型」的劇本：這根 1H 收出所長的反轉模型，且最近 3 根內碰過 §12 的位置 → 在模型 K 中軸掛單（掛 12 小時）。
  2. 沒有的話，看「直接掛」的劇本：在 §12 允許直接掛的位置掛限價單，只掛下一根 1H，沒成交就撤、下一根重算。
  同時有多個候選時，照 §12 的優先順序取第一個。
止損：直接掛＝位置外 1 倍 ATR；等模型＝模型極值外 0.5 倍 ATR（觸價）。掛單期間先到目標就作廢。持有最多 24 小時。
用 5 分鐘 K 線模擬，扣手續費 0.07%。

    python scripts/qx_strategy.py
"""

import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, "scripts")
import rule_backtest as R  # noqa: E402
from qx_feed import feed_at  # noqa: E402
from qx_spots import BOTTOM, TOP, Market, pick_windows  # noqa: E402

H = 3600
FEE = 0.0007

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from modules.qx_rules import PLAN, find_order  # noqa: E402

DAY_START_UTC = 1 * H      # Q 姐日報約 01:00 UTC 發布，以此當一天的開始
FALLBACK_AFTER = 12 * H    # 一天過了 12 小時還沒等到所長的位置，就照方向進一筆


def run_window(mk, a, b, direction_of, hybrid=False, min_stop_pct=0.0):
    P = R.Params()
    m5, h1 = mk.m5, mk.h1
    trades = []
    busy_until = 0
    spot_days, fallback_days = set(), set()
    for i in range(200, len(h1) - 1):
        t_close = h1[i][0] + H
        if not (a <= t_close < b) or t_close < busy_until:
            continue
        direction = direction_of(t_close)
        if direction not in PLAN:
            continue
        side = "S" if direction == "bearish" else "L"
        sgn = 1 if side == "S" else -1
        day = (t_close - DAY_START_UTC) // 86400
        o = find_order(mk, i, direction, min_stop_pct=min_stop_pct)
        if o is None and hybrid and day not in spot_days and day not in fallback_days                 and (t_close - DAY_START_UTC) % 86400 >= FALLBACK_AFTER:
            c, atr = h1[i][4], mk.atr[i]
            stop = c + sgn * max(atr, c * min_stop_pct / 100)
            o = dict(side=side, prio=9, name="照方向進場（當天沒等到所長位置）", how="收盤進", entry=c, stop=stop,
                     tp=c - sgn * 2 * abs(stop - c), expiry_h=1)
        if o is None:
            continue
        prio, name, how, entry, stop, tp, expiry_h = o["prio"], o["name"], o["how"], o["entry"], o["stop"], o["tp"], o["expiry_h"]
        t0 = t_close
        res = simulate(mk, t0, side, entry, stop, tp, expiry_h)
        if res is None:
            continue
        status, r, t_fill, t_exit = res
        busy_until = t_exit
        if status == "filled":
            (fallback_days if prio == 9 else spot_days).add(day)
            trades.append(dict(t=t0, side=side, name=name, how=how, entry=entry, stop=stop, tp=tp, r=r,
                               fill=t_fill, exit=t_exit))
    return trades


def simulate(mk, t0, side, entry, stop, tp, expiry_h, hold_h=24):
    m5 = mk.m5
    k = mk.m5_index.get(t0)
    if k is None:
        return None
    risk = abs(stop - entry)
    sgn = -1 if side == "S" else 1
    fill = None
    while k < len(m5) and m5[k][0] < t0 + expiry_h * H:
        h, l = m5[k][2], m5[k][3]
        if (side == "S" and h >= entry) or (side == "L" and l <= entry):
            fill = m5[k][0]
            break
        if (side == "S" and l <= tp) or (side == "L" and h >= tp):
            return ("void", None, None, m5[k][0])
        k += 1
    if fill is None:
        return ("expired", None, None, t0 + expiry_h * H)
    while k < len(m5) and m5[k][0] < fill + hold_h * H:
        t, h, l = m5[k][0], m5[k][2], m5[k][3]
        if (side == "S" and h >= stop) or (side == "L" and l <= stop):
            return ("filled", -1 - FEE * entry / risk, fill, t + 300)
        if (side == "S" and l <= tp) or (side == "L" and h >= tp):
            return ("filled", abs(tp - entry) / risk - FEE * entry / risk, fill, t + 300)
        k += 1
    if k >= len(m5):      # 資料用完時這筆還沒結束：還在持倉中，不算進成績
        return ("open", None, fill, m5[-1][0] + 300)
    c = m5[k][4]
    return ("filled", sgn * (c - entry) / risk - FEE * entry / risk, fill, m5[min(k, len(m5) - 1)][0])


def pst(ts):
    return (datetime.fromtimestamp(ts, timezone.utc) - timedelta(hours=8)).strftime("%m/%d %H:%M")


def show(title, trades, days):
    rs = [x["r"] for x in trades]
    print(f"\n=== {title} ===")
    if not rs:
        print("  沒有成交")
        return
    eq = peak = 1.0
    dd = 0.0
    for r in rs:
        eq *= 1 + 0.01 * r
        peak = max(peak, eq)
        dd = max(dd, 1 - eq / peak)
    print(f"  成交 {len(rs)} 筆（{days} 天，一天 {len(rs) / days:.1f} 筆），勝率 {sum(1 for r in rs if r > 0) / len(rs) * 100:.0f}%，"
          f"合計 {sum(rs):+.1f}R，每筆 {sum(rs) / len(rs):+.2f}R，最差 {min(rs):+.2f}R；"
          f"每筆冒帳戶 1% → {(eq - 1) * 100:+.1f}%（最大回撤 {dd * 100:.1f}%）")
    for x in trades:
        print(f"  美西 {pst(x['fill'])}（UTC {datetime.fromtimestamp(x['fill'], timezone.utc):%m/%d %H:%M}） "
              f"{'空' if x['side'] == 'S' else '多'} {x['name']}｜{x['how']} 進 {x['entry']:.0f} 損 {x['stop']:.0f} "
              f"標 {x['tp']:.0f} → {x['r']:+.2f}R")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    m5_all = R.load_5m()

    def market(a, b):
        return Market([r for r in m5_all if a - 40 * 86400 <= r[0] < b + 2 * 86400])

    # 偏空：實際的 Q 姐日報
    a, b = R.ts("2026-11-13"), R.ts("2026-11-27")

    def qx(t):
        f = feed_at(t)
        return f["direction_72h"] if f else None
    variants = (("第 12 節（所長位置）", dict()), ("混合＋最小止損 0.3%", dict(hybrid=True, min_stop_pct=0.3)))
    windows = [("Q 姐偏空（實際日報，11/13–26）→ 只做空", a, b, qx)]
    windows += [(f"Q 姐偏多（代用：{n}）→ 只做多", x, y, lambda t: "bullish") for n, x, y in pick_windows(m5_all, "up")]
    windows += [(f"Q 姐中性（代用：{n}）→ 不開新單", x, y, lambda t: "neutral") for n, x, y in pick_windows(m5_all, "flat")]
    for title, x, y, fn in windows:
        mk = market(x, y)
        for vname, kw in variants:
            show(f"{title}｜{vname}", run_window(mk, x, y, fn, **kw), 14)


if __name__ == "__main__":
    main()
