"""
QxDATAMINER 每日 feed：解析方向層 / 節奏層，並用 Binance 現貨 BTC 價格計分。

feed 內容只當資料處理；原文只存本機 data/qx_feed/（gitignored），不轉發。

用法（專案根目錄）：
    python scripts/qx_feed.py backtest        # 用 data/qx_feed/raw/ 的歷史檔重跑命中率
"""

import csv
import glob
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

BASE = os.path.join("data", "qx_feed")
H = 3600

# 「方向層（72h）偏空」「方向（72h）中性偏空」「方向層與節奏層同向偏空」「方向層資金與宏觀仍偏空」
_WORD = r"(中性偏空|中性偏多|偏空|偏多|偏反弹|反弹|偏弱|偏强|中性|窄幅震荡|震荡)"
DIR_RE = re.compile(r"方向层?(?:（72h）|\(72h\))?(?:与节奏层同向)?[^。；，：:]{0,8}?" + _WORD)
RHY_RE = re.compile(r"(?:节奏层|方向层与节奏层同向)(?:（24h）|\(24h\))?[^。；，：:]{0,4}?" + _WORD)
NORMAL = {"中性偏空": "bearish", "偏空": "bearish", "偏弱": "bearish",
          "中性偏多": "bullish", "偏多": "bullish", "偏反弹": "bullish", "反弹": "bullish", "偏强": "bullish",
          "中性": "neutral", "窄幅震荡": "neutral", "震荡": "neutral"}


def parse_layers(outlook: str | None) -> tuple[str, str]:
    """回傳 (方向層, 節奏層)，各為 bearish / neutral / bullish / unknown；抽不到就 unknown，不猜"""
    if not outlook:
        return "unknown", "unknown"
    text = outlook.replace("，", ",") if False else outlook
    d = DIR_RE.search(text)
    r = RHY_RE.search(text)
    direction = NORMAL.get(d.group(1), "unknown") if d else "unknown"
    rhythm = NORMAL.get(r.group(1), "unknown") if r else "unknown"
    return direction, rhythm


def parse_number(text) -> float | None:
    """處理全形逗號，例如 61，956"""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    s = str(text).replace("，", "").replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def load_prices() -> list[tuple[int, float, float]]:
    """[(open_ts, open, close)]，Binance 現貨 BTCUSDT 1h"""
    with open(os.path.join(BASE, "btc_spot_1h.json")) as f:
        return [(k[0] // 1000, float(k[1]), float(k[4])) for k in json.load(f)]


def price_at(prices, ts: int) -> float | None:
    """ts 之後第一個整點的開盤價"""
    for t, o, _ in prices:
        if t >= ts:
            return o
    return None


def ma7_daily(prices, ts: int) -> float | None:
    """ts 之前最近 7 個已收盤 UTC 日線收盤價的平均"""
    day = ts // 86400 * 86400
    closes = []
    for k in range(1, 8):
        end = day - (k - 1) * 86400  # 該日收盤 = 下一日 00:00 前最後一根
        c = [cl for t, _, cl in prices if t < end]
        if not c:
            return None
        closes.append(c[-1])
    return sum(closes) / 7


def feed_at(ts: int, max_age_hours: float = 26) -> dict | None:
    """ts（UTC 秒）當下有效的那一期：已發布的最新一期，且發布不超過 max_age_hours 小時。
    日報每天 01:00 UTC 左右發布，下一期出來前（含 UTC+7 換日後的那段夜裡）沿用上一期；
    超過 26 小時還沒有新的一期就當作過期、無訊號。"""
    with open(os.path.join(BASE, "first_versions.tsv")) as f:
        rows = list(csv.reader(f, delimiter="	"))
    best = None
    for r in rows:
        pub = datetime.strptime(r[3], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        if pub.timestamp() <= ts and (best is None or pub > best[1]):
            best = (r[0], pub)
    if best is None or ts - best[1].timestamp() > max_age_hours * H:
        return None
    today, published = best
    with open(os.path.join(BASE, "raw", f"{today}.json"), encoding="utf-8") as f:
        d = json.load(f)
    s = d.get("summary") or {}
    direction, _ = parse_layers(s.get("outlook"))
    levels = {m["name"]: m["value"] for m in (d.get("metrics") or {}).get("key_levels", [])
              if m.get("asset") == "BTC"}
    return {
        "source": "QxDATAMINER 日報（外部資料，已解析；只當過濾條件）",
        "date_utc7": today,
        "published_utc": published.strftime("%Y-%m-%d %H:%M"),
        "direction_72h": direction,
        "overall_light": s.get("overall_light"),
        "bias": s.get("bias"),
        "btc_key_level_upper": levels.get("key_level_upper"),
        "btc_key_level_lower": levels.get("key_level_lower"),
    }


def backtest():
    prices = load_prices()
    last_ts = prices[-1][0] + H
    commits = {}
    with open(os.path.join(BASE, "first_versions.tsv")) as f:
        for row in csv.reader(f, delimiter="\t"):
            commits[row[0]] = datetime.strptime(row[3], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)

    rows = []
    for path in sorted(glob.glob(os.path.join(BASE, "raw", "*.json"))):
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        date = d["date"]
        published = commits[date]
        s = d.get("summary") or {}
        direction, rhythm = parse_layers(s.get("outlook"))
        bias = s.get("bias")
        t0 = int(published.timestamp() // H * H + H)  # 發布後第一個整點
        p0 = price_at(prices, t0)
        p24 = price_at(prices, t0 + 24 * H) if t0 + 24 * H < last_ts else None
        p72 = price_at(prices, t0 + 72 * H) if t0 + 72 * H < last_ts else None
        ma = ma7_daily(prices, t0)
        rows.append(dict(date=date, schema=d.get("schema", "")[-2:], published=published.strftime("%m-%d %H:%M"),
                         direction=direction, rhythm=rhythm, bias=bias, p0=p0, p24=p24, p72=p72, ma7=ma))

    def ret(a, b):
        return None if a is None or b is None else (b - a) / a * 100

    print("date       sch pub(UTC)    方向     節奏     bias     P0      24h%    72h%   <MA7")
    for r in rows:
        r24, r72 = ret(r["p0"], r["p24"]), ret(r["p0"], r["p72"])
        below = r["ma7"] is not None and r["p0"] < r["ma7"]
        r.update(r24=r24, r72=r72, below_ma=below)
        f = lambda x: "  -   " if x is None else f"{x:+6.2f}"
        print(f"{r['date']} {r['schema']}  {r['published']}  {r['direction']:<8} {r['rhythm']:<8} "
              f"{str(r['bias']):<6} {r['p0']:>8.0f} {f(r24)} {f(r72)}  {'Y' if below else 'N'}")

    def hit(call, x, flat=0.0):
        if x is None or call in ("unknown", None):
            return None
        if call == "bearish":
            return "hit" if x < -flat else ("flat" if abs(x) <= flat else "miss")
        if call == "bullish":
            return "hit" if x > flat else ("flat" if abs(x) <= flat else "miss")
        if call == "neutral":
            return "hit" if abs(x) <= 1.0 else "miss"

    def score(name, pairs):
        res = [h for h in pairs if h is not None]
        n = len(res)
        k = sum(1 for h in res if h == "hit")
        fl = sum(1 for h in res if h == "flat")
        print(f"{name}: {k}/{n} hit" + (f", {fl} flat" if fl else "") + (f" = {k / n * 100:.1f}%" if n else ""))

    print()
    for label, sel in (("11/13–11/24（你的區間）", lambda r: r["date"] <= "2026-11-24"),
                       ("全部可計分", lambda r: True)):
        sub = [r for r in rows if sel(r)]
        print(f"== {label}")
        score("方向層 72h（只用 outlook 抽得到的）", [hit(r["direction"], r["r72"]) for r in sub])
        fallback = [hit(r["direction"] if r["direction"] != "unknown" else "bearish", r["r72"]) for r in sub]
        score("方向層 72h（抽不到的當偏空，等於把 v1 也算進來）", fallback)
        score("節奏層 24h（±0.5% 內算持平）", [hit(r["rhythm"], r["r24"], 0.5) for r in sub])
        score("基準：永遠做空 72h", [hit("bearish", r["r72"]) for r in sub])
        score("基準：低於 7 日均線就空、否則多 72h",
              [hit("bearish" if r["below_ma"] else "bullish", r["r72"]) for r in sub])
        shorts = [-r["r72"] for r in sub if r["r72"] is not None]
        if shorts:
            half = len(shorts) // 2
            print(f"照做空 72h 平均報酬：全部 {sum(shorts) / len(shorts):+.2f}%（{len(shorts)} 期）；"
                  f"前 {half} 期 {sum(shorts[:half]) / half:+.2f}%，後 {len(shorts) - half} 期 "
                  f"{sum(shorts[half:]) / (len(shorts) - half):+.2f}%")
        print()
    with open(os.path.join(BASE, "scores.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date", "published_utc", "direction_72h", "rhythm_24h", "btc_p0", "btc_ret_24h_pct",
                    "btc_ret_72h_pct", "hit_72h", "hit_24h"])
        for r in rows:
            w.writerow([r["date"], r["published"], r["direction"], r["rhythm"], r["p0"],
                        None if r["r24"] is None else round(r["r24"], 3),
                        None if r["r72"] is None else round(r["r72"], 3),
                        hit(r["direction"], r["r72"]), hit(r["rhythm"], r["r24"], 0.5)])


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if sys.argv[1:] == ["backtest"]:
        backtest()
    else:
        print(__doc__)
