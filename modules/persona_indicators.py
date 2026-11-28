"""
所長教學裡實際用到的指標（參數照課程畫面與講解），純 Python 計算。

輸入一律是「已收盤」的 K 線列：[open_ms, open, high, low, close, volume]，由舊到新。
live 看盤（PersonaTrader._symbol_snapshot）與歷史回放（scripts/replay_signals.py）共用，
確保兩邊餵給模型的資料完全一致。
"""

from datetime import datetime, timezone

# (週期, 送出的 K 線根數, 附逐根指標序列的根數)
TIMEFRAME_PLAN = [
    ("1w", 30, 16), ("3d", 30, 16), ("1d", 60, 30), ("4h", 60, 30),
    ("1h", 72, 30), ("15m", 48, 24), ("5m", 36, 16),
]
HISTORY_BARS = 1000  # 每個週期抓多少根來算指標（EMA676 需要夠長的歷史）

EMA_PERIODS = (7, 12, 14, 30, 60, 144, 169, 576, 676)
MA_PERIODS = (5, 10, 30, 60)


def _r(x, digits):
    return None if x is None else round(x, digits)


def _i(x):
    return None if x is None else int(round(x))


def ema_series(values, period):
    out, k, cur = [], 2 / (period + 1), None
    for i, v in enumerate(values):
        cur = v if cur is None else v * k + cur * (1 - k)
        out.append(cur if i >= period - 1 else None)
    return out


def sma_series(values, period):
    out, total = [], 0.0
    for i, v in enumerate(values):
        total += v
        if i >= period:
            total -= values[i - period]
        out.append(total / period if i >= period - 1 else None)
    return out


def smma_series(values, period):
    out, cur = [], None
    for i, v in enumerate(values):
        if i < period - 1:
            out.append(None)
        elif cur is None:
            cur = sum(values[:period]) / period
            out.append(cur)
        else:
            cur = (cur * (period - 1) + v) / period
            out.append(cur)
    return out


def _wilder(values, period):
    """通達信 SMA(X, N, 1)"""
    out, cur = [], None
    for v in values:
        cur = v if cur is None else (v + (period - 1) * cur) / period
        out.append(cur)
    return out


def _hhv_llv(highs, lows, period, i):
    lo = max(0, i - period + 1)
    return max(highs[lo:i + 1]), min(lows[lo:i + 1])


def indicators(rows: list[list[float]], digits: int, series: int) -> dict:
    """回傳 {'latest': {...}, 'series_columns': [...], 'series': [[...] 最近 series 根]}"""
    n = len(rows)
    if n < 30:
        return {"latest": {}, "series_columns": [], "series": []}
    o = [r[1] for r in rows]
    h = [r[2] for r in rows]
    lo = [r[3] for r in rows]
    c = [r[4] for r in rows]
    v = [r[5] for r in rows]

    latest = {}
    for p in EMA_PERIODS:
        latest[f"ema{p}"] = _r(ema_series(c, p)[-1], digits)
    for p in MA_PERIODS:
        latest[f"ma{p}"] = _r(sma_series(c, p)[-1], digits)

    # BOLL(21,2)
    mid = sma_series(c, 21)
    boll = []
    for i in range(n):
        if mid[i] is None:
            boll.append((None, None, None))
            continue
        window = c[i - 20:i + 1]
        sd = (sum((x - mid[i]) ** 2 for x in window) / 21) ** 0.5
        boll.append((mid[i] + 2 * sd, mid[i], mid[i] - 2 * sd))
    latest["boll21_2"] = {"upper": _r(boll[-1][0], digits), "mid": _r(boll[-1][1], digits),
                          "lower": _r(boll[-1][2], digits)}

    # MACD(12,26,9)：柱 = (DIF - DEA) * 2
    e12, e26 = ema_series(c, 12), ema_series(c, 26)
    dif = [(a - b) if a is not None and b is not None else None for a, b in zip(e12, e26)]
    first = next((i for i, x in enumerate(dif) if x is not None), n)
    dea = [None] * first + ema_series(dif[first:], 9)
    hist = [(d - e) * 2 if d is not None and e is not None else None for d, e in zip(dif, dea)]

    # KDJ(9,3,3)
    k_line, d_line, j_line = [], [], []
    k = d = 50.0
    for i in range(n):
        hh, ll = _hhv_llv(h, lo, 9, i)
        rsv = (c[i] - ll) / (hh - ll) * 100 if hh > ll else 50.0
        k = k * 2 / 3 + rsv / 3
        d = d * 2 / 3 + k / 3
        k_line.append(k)
        d_line.append(d)
        j_line.append(3 * k - 2 * d)

    # RSI(6)
    ups = [0.0] + [max(c[i] - c[i - 1], 0) for i in range(1, n)]
    moves = [0.0] + [abs(c[i] - c[i - 1]) for i in range(1, n)]
    up_s, mv_s = _wilder(ups, 6), _wilder(moves, 6)
    rsi6 = [u / m * 100 if m else 50.0 for u, m in zip(up_s, mv_s)]

    # SKDJ(14,3,3)
    rsv14 = []
    for i in range(n):
        hh, ll = _hhv_llv(h, lo, 14, i)
        rsv14.append((c[i] - ll) / (hh - ll) * 100 if hh > ll else 50.0)
    sk = ema_series(ema_series(rsv14, 3), 3)
    sk_filled = [x if x is not None else 50.0 for x in sk]
    sd_line = sma_series(sk_filled, 3)

    # OBV + MAOBV(30)
    obv, cur = [], 0.0
    for i in range(n):
        if i and c[i] > c[i - 1]:
            cur += v[i]
        elif i and c[i] < c[i - 1]:
            cur -= v[i]
        obv.append(cur)
    maobv = sma_series(obv, 30)

    # CCI(20)
    tp = [(h[i] + lo[i] + c[i]) / 3 for i in range(n)]
    tp_ma = sma_series(tp, 20)
    cci = []
    for i in range(n):
        if tp_ma[i] is None:
            cci.append(None)
            continue
        md = sum(abs(x - tp_ma[i]) for x in tp[i - 19:i + 1]) / 20
        cci.append((tp[i] - tp_ma[i]) / (0.015 * md) if md else 0.0)

    # 鱷魚 Alligator：中價的 SMMA，顎 13 右移 8、齒 8 右移 5、唇 5 右移 3
    median = [(h[i] + lo[i]) / 2 for i in range(n)]
    jaw, teeth, lips = smma_series(median, 13), smma_series(median, 8), smma_series(median, 5)
    latest["alligator"] = {
        "jaw": _r(jaw[-9] if n > 9 else None, digits),
        "teeth": _r(teeth[-6] if n > 6 else None, digits),
        "lips": _r(lips[-4] if n > 4 else None, digits),
    }
    latest["skdj14_3_3"] = {"k": _r(sk[-1], 1), "d": _r(sd_line[-1], 1)}
    latest["obv"] = {"obv": _i(obv[-1]), "maobv30": _i(maobv[-1])}

    # TD 序列（只有 9 的計數；13 課程沒有教算法）：
    # 收盤高於 4 根前收盤連續計為正（陽 1..9），低於則為負（陰 1..9），到 9 之後重新起算
    td, run = [], 0
    for i in range(n):
        if i < 4 or c[i] == c[i - 4]:
            run = 0
        elif c[i] > c[i - 4]:
            run = run + 1 if 0 < run < 9 else 1
        else:
            run = run - 1 if -9 < run < 0 else -1
        td.append(run)

    cols = ["utc_open_time", "boll_upper", "boll_mid", "boll_lower", "ema7", "ema30",
            "macd_dif", "macd_dea", "macd_hist", "k", "d", "j", "rsi6", "cci20",
            "obv", "maobv30", "td"]
    e7, e30 = ema_series(c, 7), ema_series(c, 30)
    out = []
    for i in range(max(0, n - series), n):
        out.append([
            datetime.fromtimestamp(rows[i][0] / 1000, timezone.utc).strftime("%m-%d %H:%M"),
            _r(boll[i][0], digits), _r(boll[i][1], digits), _r(boll[i][2], digits),
            _r(e7[i], digits), _r(e30[i], digits),
            _r(dif[i], digits), _r(dea[i], digits), _r(hist[i], digits),
            _r(k_line[i], 1), _r(d_line[i], 1), _r(j_line[i], 1), _r(rsi6[i], 1),
            _i(cci[i]), _i(obv[i]), _i(maobv[i]), td[i],
        ])
    return {"latest": latest, "series_columns": cols, "series": out}


def timeframe_block(candles: list[list[float]], digits: int, n_candles: int, n_series: int) -> dict:
    """candles 的最後一根是尚未收盤的 K 線；指標只用已收盤的算。"""
    closed = candles[:-1]
    ind = indicators(closed, digits, n_series)
    return {
        "columns": "utc_open_time,open,high,low,close,volume（最後一根未收盤）",
        "candles": [[datetime.fromtimestamp(k[0] / 1000, timezone.utc).strftime("%m-%d %H:%M"),
                     k[1], k[2], k[3], k[4], round(k[5])] for k in candles[-n_candles:]],
        "indicators_on_closed": ind["latest"],
        "series_columns": ",".join(ind["series_columns"]),
        "series": ind["series"],
    }
