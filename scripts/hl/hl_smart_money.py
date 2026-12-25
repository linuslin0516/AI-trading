"""
Hyperliquid 聰明錢多空統整（研究用，不下單）

流程：
1. 排行榜粗篩：帳戶夠大、歷史有賺、這個月有賺、不是做市商式高頻
2. 抓每個候選最近 N 天的成交，算 BTC/ETH/SOL 的實際交易表現
3. 只留「有方向判斷」的地址：
   - 平倉單夠多（不是偶爾一筆）
   - 獲利因子 >= 門檻、淨利 > 0
   - 多空兩邊都做過（長期只做空的避險帳戶、只做多的囤幣帳戶會被排掉）
   - 不是做市商（每天平倉單太多的排掉）
4. 看他們現在的倉位；如果現貨同幣價值 >= 合約空單的一半，視為對沖，該倉位不算票
5. 每個地址一票，統整多空比

用法：
  python scripts/hl/hl_smart_money.py               # 預設 200 個候選、30 天
  python scripts/hl/hl_smart_money.py --pool 300 --days 45
"""
import argparse
import json
import os
import time
from collections import defaultdict

import requests

INFO = "https://api.hyperliquid.xyz/info"
LEADERBOARD = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
COINS = ("BTC", "ETH", "SOL")
SPOT_ALIAS = {"BTC": ("UBTC", "BTC"), "ETH": ("UETH", "ETH"), "SOL": ("USOL", "SOL")}
CACHE = os.environ.get("HL_CACHE", "/tmp/hl_cache")

S = requests.Session()


def post(body, tries=8):
    for i in range(tries):
        r = S.post(INFO, json=body, timeout=20)
        if r.status_code == 429:
            time.sleep(2 + i * 3)
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError("rate limited")


def load_leaderboard():
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, "leaderboard.json")
    if not os.path.exists(path) or time.time() - os.path.getmtime(path) > 6 * 3600:
        r = S.get(LEADERBOARD, timeout=60)
        r.raise_for_status()
        with open(path, "wb") as f:
            f.write(r.content)
    with open(path) as f:
        return json.load(f)["leaderboardRows"]


def prefilter(rows, pool):
    out = []
    for x in rows:
        w = dict(x["windowPerformances"])
        av = float(x["accountValue"])
        at, mo = w["allTime"], w["month"]
        pnl, vlm = float(at["pnl"]), float(at["vlm"])
        if av < 50_000 or pnl < 200_000:
            continue
        if float(mo["pnl"]) <= 0 or float(mo["vlm"]) <= 0:
            continue
        if vlm / max(av, 1) > 3000:  # 做市商式周轉
            continue
        out.append((pnl, x["ethAddress"], av))
    out.sort(reverse=True)
    return out[:pool]


def fills(addr, days, max_pages=3):
    path = os.path.join(CACHE, f"fills_{addr}_{days}.json")
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < 6 * 3600:
        with open(path) as f:
            return json.load(f)
    start = int((time.time() - days * 86400) * 1000)
    allf = []
    for _ in range(max_pages):
        batch = post({"type": "userFillsByTime", "user": addr, "startTime": start})
        if not batch:
            break
        allf.extend(batch)
        if len(batch) < 2000:
            break
        start = batch[-1]["time"] + 1
        time.sleep(0.3)
    with open(path, "w") as f:
        json.dump(allf, f)
    return allf


def score(fs, days):
    """回傳這個地址在 BTC/ETH/SOL 上的交易品質"""
    closes = defaultdict(float)  # oid -> closedPnl（同一張平倉單的多筆成交合併）
    open_long = open_short = 0.0
    for f in fs:
        if f["coin"] not in COINS:
            continue
        d = f.get("dir", "")
        ntl = float(f["px"]) * float(f["sz"])
        if d == "Open Long" or d == "Short > Long":
            open_long += ntl
        elif d == "Open Short" or d == "Long > Short":
            open_short += ntl
        cp = float(f.get("closedPnl", 0) or 0)
        if cp:
            closes[f["oid"]] += cp - float(f.get("fee", 0) or 0)
    vals = list(closes.values())
    win = sum(v for v in vals if v > 0)
    loss = -sum(v for v in vals if v < 0)
    total_open = open_long + open_short
    return {
        "n_closes": len(vals),
        "win_rate": sum(1 for v in vals if v > 0) / len(vals) if vals else 0,
        "pf": win / loss if loss > 0 else (99 if win > 0 else 0),
        "net": win - loss,
        "side_balance": min(open_long, open_short) / total_open if total_open else 0,
        "closes_per_day": len(vals) / days,
    }


def qualified(s, a):
    if s["n_closes"] < a.min_closes:
        return "平倉單太少"
    if s["closes_per_day"] > 150:
        return "做市商式高頻"
    if s["net"] <= 0 or s["pf"] < a.min_pf:
        return "這段期間沒賺 / 獲利因子不夠"
    if s["side_balance"] < a.min_side:
        return "幾乎只做單邊（避險或囤幣）"
    return None


def positions(addr):
    perp = post({"type": "clearinghouseState", "user": addr})
    spot = post({"type": "spotClearinghouseState", "user": addr})
    spot_bal = defaultdict(float)
    for b in spot.get("balances", []):
        spot_bal[b["coin"]] += float(b["total"])
    out = {}
    for p in perp.get("assetPositions", []):
        p = p["position"]
        c = p["coin"]
        if c not in COINS:
            continue
        szi = float(p["szi"])
        if szi == 0:
            continue
        spot_sz = sum(spot_bal.get(k, 0) for k in SPOT_ALIAS[c])
        hedged = szi < 0 and spot_sz >= 0.5 * abs(szi)
        out[c] = {
            "side": "L" if szi > 0 else "S",
            "value": abs(float(p["positionValue"])),
            "lev": p.get("leverage", {}).get("value"),
            "entry": float(p["entryPx"]),
            "upnl": float(p["unrealizedPnl"]),
            "hedged": hedged,
        }
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pool", type=int, default=200)
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--min-closes", type=int, default=8)
    ap.add_argument("--min-pf", type=float, default=1.3)
    ap.add_argument("--min-side", type=float, default=0.15)
    ap.add_argument("--out", default=os.path.join(CACHE, "smart_money_latest.json"))
    a = ap.parse_args()

    cands = prefilter(load_leaderboard(), a.pool)
    reject = defaultdict(int)
    keep = []
    for i, (_, addr, av) in enumerate(cands, 1):
        try:
            s = score(fills(addr, a.days), a.days)
        except Exception as e:
            reject[f"抓取失敗 {type(e).__name__}"] += 1
            continue
        why = qualified(s, a)
        if why:
            reject[why] += 1
            continue
        s["addr"], s["account_value"] = addr, av
        keep.append(s)
        time.sleep(0.2)

    agg = {c: {"L": 0, "S": 0, "L$": 0.0, "S$": 0.0, "hedged": 0} for c in COINS}
    for s in keep:
        s["positions"] = positions(s["addr"])
        for c, p in s["positions"].items():
            if p["hedged"]:
                agg[c]["hedged"] += 1
                continue
            agg[c][p["side"]] += 1
            agg[c][p["side"] + "$"] += p["value"]
        time.sleep(0.2)

    with open(a.out, "w") as f:
        json.dump({"time": int(time.time()), "args": vars(a), "agg": agg,
                   "reject": reject, "wallets": keep}, f, ensure_ascii=False, indent=1)

    print(f"候選 {len(cands)} → 合格 {len(keep)}（{a.days} 天內 BTC/ETH/SOL 有方向判斷）")
    for k, v in sorted(reject.items(), key=lambda t: -t[1]):
        print(f"  排除 {v:>3}：{k}")
    if keep:
        wr = sorted(s["win_rate"] for s in keep)
        pf = sorted(min(s["pf"], 99) for s in keep)
        print(f"合格者勝率中位數 {wr[len(wr)//2]:.0%}，獲利因子中位數 {pf[len(pf)//2]:.2f}")
    for c, g in agg.items():
        n = g["L"] + g["S"]
        tot = g["L$"] + g["S$"] or 1
        ratio = f"{g['L']/n:.0%}" if n else "—"
        print(f"{c}: 多 {g['L']} 人 ${g['L$']/1e6:.1f}M | 空 {g['S']} 人 ${g['S$']/1e6:.1f}M"
              f" | 人數多方 {ratio} | 金額多方 {g['L$']/tot:.0%} | 對沖剔除 {g['hedged']}")
    print(f"明細：{a.out}")


if __name__ == "__main__":
    main()
