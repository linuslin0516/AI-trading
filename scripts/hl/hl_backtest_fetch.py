"""Hyperliquid 高手錢包回測 第 1 步：抓候選錢包 120 天成交（台北時間）。
先跑一次 scripts/hl/hl_smart_money.py 產生 /tmp/hl_cache/leaderboard.json。
用法：python3 scripts/hl/hl_backtest_fetch.py   （中間資料放 HL_BT_DIR，預設 /tmp/hlbt）
2026-12-24 結果：選人期 8/26–10/24、驗證期 10/25–12/23，多空站邊／24h 動向都猜不中當天漲跌（贏不了每天猜跌）。
"""
import json, os, time, sys
from datetime import datetime, timedelta, timezone
import requests

INFO = "https://api.hyperliquid.xyz/info"
D = os.environ.get("HL_BT_DIR", "/tmp/hlbt")   # 中間資料放這裡（不進 git）
TPE = timezone(timedelta(hours=8))
TODAY = datetime.now(TPE).replace(hour=0, minute=0, second=0, microsecond=0)   # 以今天台北 00:00 為基準
SEL_START = TODAY - timedelta(days=120)
FETCH_START = int(SEL_START.timestamp() * 1000)
S = requests.Session()
os.makedirs(D, exist_ok=True)
LOG = open(os.path.join(D, "fetch.log"), "a")


def post(body, tries=10):
    for i in range(tries):
        try:
            r = S.post(INFO, json=body, timeout=30)
        except Exception as e:
            time.sleep(3 + i * 3); continue
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(5 + i * 5); continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError("rate limited")


def prefilter(pool=int(os.environ.get("POOL", "600"))):
    rows = json.load(open("/tmp/hl_cache/leaderboard.json"))["leaderboardRows"]
    out = []
    for x in rows:
        w = dict(x["windowPerformances"]); av = float(x["accountValue"]); at = w["allTime"]
        pnl, vlm = float(at["pnl"]), float(at["vlm"])
        if av < 50_000 or pnl < 200_000 or vlm / max(av, 1) > 3000:
            continue
        out.append((pnl, x["ethAddress"].lower(), av))
    out.sort(reverse=True)
    return out[:pool]


def fills(addr):
    path = os.path.join(D, f"fills_{addr}.json")
    if os.path.exists(path):
        return json.load(open(path))
    start = FETCH_START; allf = []
    for _ in range(12):
        b = post({"type": "userFillsByTime", "user": addr, "startTime": start})
        if not b:
            break
        allf.extend(b)
        time.sleep(0.4 + len(b) / 2000 * 5)  # heavier pages cost more weight
        if len(b) < 2000:
            break
        if allf[0]["time"] > FETCH_START + 86400000:
            break  # full page but history starts after window start: capped (or new) -> excluded, stop early
        start = b[-1]["time"] + 1
    # keep only fields we need to save disk
    keep = ("coin", "side", "sz", "px", "startPosition", "time", "dir", "closedPnl", "fee", "oid")
    slim = [{k: f.get(k) for k in keep} for f in allf]
    json.dump({"n": len(allf), "fills": slim}, open(path, "w"))
    return {"n": len(allf), "fills": slim}


if __name__ == "__main__":
    cands = prefilter()
    json.dump(cands, open(os.path.join(D, "cands.json"), "w"))
    t0 = time.time()
    for i, (_, a, av) in enumerate(cands, 1):
        try:
            r = fills(a)
            print(i, a, r["n"], file=LOG, flush=True)
        except Exception as e:
            print(i, a, "ERR", e, file=LOG, flush=True)
        if i % 25 == 0:
            print(f"{i}/{len(cands)} {time.time()-t0:.0f}s", file=LOG, flush=True)
    print("DONE", file=LOG, flush=True)
