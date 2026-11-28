"""
playbook §12（Q 姐方向 × 所長位置）的找單規則：回測（scripts/qx_strategy.py）與實盤（modules/qx_rule_bot.py）共用。
固定規則、不用 AI。
"""

import os
import sys

_SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import rule_backtest as R  # noqa: E402
from qx_spots import BOTTOM, TOP, Market  # noqa: E402,F401

H = 3600
MIN_STOP_PCT = 0.3   # 止損距離至少是價格的 0.3%（太近的話手續費會吃掉大半個 R）

# (優先順序, 位置名稱, 進場方式, 目標 R)；model = 等所長的反轉模型收盤、在模型 K 中軸掛單；direct = 直接在位置掛限價
PLAN = {
    "bearish": [
        (1, "4H 跌破的前低（反抽）", "model", 2.0),
        (1, "4H 跌破的前低（反抽）", "direct", 2.0),
        (2, "1H 反彈 0.618", "model", 1.0),
        (2, "4H 反彈 0.618", "model", 1.0),
        (3, "1H 生命線 EMA30", "direct", 2.0),
        (3, "1H 生命線 EMA30", "model", 1.0),
        (3, "4H 布林中軌", "direct", 2.0),
        (4, "4H 反彈 0.5", "model", 1.0),
    ],
    "bullish": [
        (1, "1H 回調 0.5", "model", 2.0),
        (1, "1H 回調 0.618", "model", 2.0),
        (1, "4H 回調 0.5", "model", 2.0),
        (1, "4H 回調 0.618", "model", 2.0),
        (2, "1H 布林下軌", "model", 2.0),
        (2, "4H 布林下軌", "model", 2.0),
        (3, "4H 生命線 EMA30", "direct", 2.0),
        (3, "4H 回調 0.886", "direct", 2.0),
    ],
}
_P = R.Params()


def find_order(mk, i, direction, min_stop_pct=MIN_STOP_PCT):
    """第 i 根 1H 剛收盤、手上沒單時，照 §12 找一筆單；沒有就回 None。
    direction：bearish / bullish（neutral 或沒有日報 → 不開單）"""
    if direction not in PLAN:
        return None
    h1 = mk.h1
    side = "S" if direction == "bearish" else "L"
    sgn = 1 if side == "S" else -1
    atr = mk.atr[i]
    if atr is None:
        return None
    plan = PLAN[direction]
    cand = []
    models = TOP if side == "S" else BOTTOM
    got = [d for d in R.detect(h1, i, _P, mk.atr) if d[0] == side and d[1].split()[0] in models]
    if got:
        _, mname, _, entry, _, extreme = got[0]
        for k in range(i - 2, i + 1):
            lv = mk.levels(k - 1, side)
            bar, prev = h1[k], h1[k - 1]
            for prio, name, mode, tr in plan:
                if mode != "model" or name not in lv:
                    continue
                L = lv[name]
                touched = (prev[4] < L <= bar[2] + 0.3 * atr) if side == "S" else (prev[4] > L >= bar[3] - 0.3 * atr)
                if touched:
                    cand.append((prio, 0, name, f"等模型（{mname}）", entry, extreme + sgn * 0.5 * atr, tr, 12))
    if not cand:
        lv = mk.levels(i, side)
        c = h1[i][4]
        for prio, name, mode, tr in plan:
            if mode != "direct" or name not in lv:
                continue
            L = lv[name]
            if (side == "S" and L > c) or (side == "L" and L < c):
                cand.append((prio, 1, name, "直接掛", L, L + sgn * atr, tr, 1))
    if not cand:
        return None
    cand.sort(key=lambda x: (x[0], x[1], abs(x[4] - h1[i][4])))
    prio, _, name, how, entry, stop, tr, expiry_h = cand[0]
    if min_stop_pct and abs(stop - entry) < entry * min_stop_pct / 100:
        stop = entry + sgn * entry * min_stop_pct / 100
    risk = abs(stop - entry)
    if risk <= 0:
        return None
    return dict(side=side, prio=prio, name=name, how=how, entry=entry, stop=stop,
                tp=entry - sgn * tr * risk, target_r=tr, expiry_h=expiry_h)
