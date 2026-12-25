"""Hyperliquid 高手錢包回測 第 2 步：選人期挑錢包 → 驗證期每天 00:00（台北）多空站邊／24h 動向 vs 當天漲跌，
和「每天猜跌／猜漲／昨天延續」比。輸出 HL_BT_DIR 底下的 summary.txt、daily.csv。
"""
import json, os, math, bisect, csv, sys, time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import requests

D = os.environ.get("HL_BT_DIR", "/tmp/hlbt")   # 中間資料放這裡（不進 git）
TPE = timezone(timedelta(hours=8))
TODAY = datetime.now(TPE).replace(hour=0, minute=0, second=0, microsecond=0)   # 以今天台北 00:00 為基準
DAY = 86400000
ms = lambda dt: int(dt.timestamp() * 1000)
SEL = (ms(TODAY - timedelta(days=120)), ms(TODAY - timedelta(days=60)))
TEST = (ms(TODAY - timedelta(days=60)), ms(TODAY))  # test days today-60 .. today-1
COINS = ("BTC", "ETH", "SOL")
MIN_CLOSES, MIN_PF, MIN_SIDE = 6, 1.3, 0.15


def score(fs, lo, hi):
    days = (hi - lo) / DAY
    closes = defaultdict(float); ol = os_ = 0.0
    for f in fs:
        if f["coin"] not in COINS or not (lo <= f["time"] < hi):
            continue
        d = f.get("dir") or ""; ntl = float(f["px"]) * float(f["sz"])
        if d in ("Open Long", "Short > Long"): ol += ntl
        elif d in ("Open Short", "Long > Short"): os_ += ntl
        cp = float(f.get("closedPnl") or 0)
        if cp: closes[f["oid"]] += cp - float(f.get("fee") or 0)
    v = list(closes.values()); win = sum(x for x in v if x > 0); loss = -sum(x for x in v if x < 0)
    tot = ol + os_
    return dict(n=len(v), pf=win / loss if loss > 0 else (99 if win > 0 else 0), net=win - loss,
                side=min(ol, os_) / tot if tot else 0, cpd=len(v) / days)


def why_not(s):
    if s["n"] < MIN_CLOSES: return "平倉單太少"
    if s["cpd"] > 150: return "做市商式高頻"
    if s["net"] <= 0 or s["pf"] < MIN_PF: return "沒賺/PF不夠"
    if s["side"] < MIN_SIDE: return "單邊"
    return None


class Pos:
    def __init__(self, fs, cur):
        self.t = {c: [] for c in COINS}; self.a = {c: [] for c in COINS}; self.b = {c: [] for c in COINS}
        for f in sorted((f for f in fs if f["coin"] in COINS), key=lambda f: f["time"]):
            c = f["coin"]; sp = float(f["startPosition"]); sz = float(f["sz"])
            self.t[c].append(f["time"]); self.b[c].append(sp)
            self.a[c].append(round(sp + sz if f["side"] == "B" else sp - sz, 10))
        self.cur = cur

    def at(self, c, t):
        ts = self.t[c]
        if not ts: return self.cur.get(c, 0.0)
        i = bisect.bisect_left(ts, t)  # fills strictly before t: ts[:i]
        if i > 0: return self.a[c][i - 1]
        return self.b[c][0]


def sgn(x, eps=1e-9):
    return 1 if x > eps else (-1 if x < -eps else 0)


def current_pos(addr):
    p = os.path.join(D, f"ch_{addr}.json")
    if not os.path.exists(p):
        for i in range(8):
            r = requests.post("https://api.hyperliquid.xyz/info", json={"type": "clearinghouseState", "user": addr}, timeout=30)
            if r.status_code == 429: time.sleep(5 + 5 * i); continue
            r.raise_for_status(); json.dump(r.json(), open(p, "w")); break
        time.sleep(0.3)
    j = json.load(open(p))
    return {x["position"]["coin"]: float(x["position"]["szi"]) for x in j.get("assetPositions", []) if x["position"]["coin"] in COINS}


def select(cands, win):
    lo, hi = win; cnt = defaultdict(int); keep = []
    for _, a, av in cands:
        p = os.path.join(D, f"fills_{a}.json")
        if not os.path.exists(p): cnt["未抓到"] += 1; continue
        d = json.load(open(p)); fs = d["fills"]
        cnt["候選"] += 1
        if not fs: cnt["期間零成交"] += 1; continue
        if d["n"] >= 2000 and fs[0]["time"] > SEL[0] + DAY:
            cnt["歷史被筆數上限截斷(起點晚於選拔期)"] += 1; continue
        if d["n"] % 2000 == 0 and d["n"] >= 24000 and fs[-1]["time"] < TEST[1] - DAY:
            cnt["成交過多抓不完"] += 1; continue
        w = why_not(score(fs, lo, hi))
        if w: cnt[w] += 1; continue
        cnt["合格"] += 1; keep.append((a, fs))
    return keep, cnt


def binom_p_ge(k, n, p):  # one-sided P(X>=k)
    return sum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(k, n + 1))


def wilson(k, n, z=1.96):
    if n == 0: return (0, 0)
    ph = k / n; den = 1 + z * z / n; c = (ph + z * z / (2 * n)) / den
    h = z * math.sqrt(ph * (1 - ph) / n + z * z / (4 * n * n)) / den
    return (c - h, c + h)


def main():
    cands = json.load(open(os.path.join(D, os.environ.get("CANDS", "cands.json"))))
    cd = json.load(open(os.path.join(D, "candles.json")))
    bars = {c: {b["t"]: b for b in cd[c]} for c in COINS}
    days = [TEST[0] + i * DAY for i in range(60)]

    def ret(c, t0):
        o = bars[c].get(t0); cl = bars[c].get(t0 + 23 * 3600000)
        return float(cl["c"]) / float(o["o"]) - 1

    results = {}; rows = defaultdict(dict)
    for tag, win in (("OOS", SEL), ("IS", TEST)):
        keep, cnt = select(cands, win)
        print(tag, dict(cnt))
        pos = [Pos(fs, current_pos(a)) for a, fs in keep]
        for c in COINS:
            for t in days:
                r = ret(c, t); rp = ret(c, t - DAY)
                now = [sgn(p.at(c, t)) for p in pos]; prev = [sgn(p.at(c, t - DAY)) for p in pos]
                L = now.count(1); Sh = now.count(-1)
                dl = [p.at(c, t) - p.at(c, t - DAY) for p in pos]
                fl = sum(1 for x in dl if x > 1e-9); fs_ = sum(1 for x in dl if x < -1e-9)
                lp = L / (L + Sh) if L + Sh else None
                s1 = 0 if lp is None or lp == 0.5 else (1 if lp > 0.5 else -1)
                s1s = 0 if lp is None else (1 if lp >= 0.6 else (-1 if lp <= 0.4 else 0))
                s2 = 0 if fl == fs_ else (1 if fl > fs_ else -1)
                key = (datetime.fromtimestamp(t / 1000, TPE).strftime("%Y-%m-%d"), c)
                rw = rows[key]; rw.update(date=key[0], coin=c, ret_pct=round(r * 100, 3), up=int(r > 0), prev_up=int(rp > 0))
                rw.update({f"{tag}_long": L, f"{tag}_short": Sh, f"{tag}_longpct": None if lp is None else round(lp, 3),
                           f"{tag}_S1": s1, f"{tag}_S1strict": s1s, f"{tag}_flowL": fl, f"{tag}_flowS": fs_, f"{tag}_S2": s2})
        results[tag] = (len(keep), cnt)

    # summary
    out = []
    for c in COINS:
        R = [rows[k] for k in sorted(rows) if k[1] == c]
        upd = sum(r["up"] for r in R)
        base = {"全猜跌": sum(1 - r["up"] for r in R), "全猜漲": upd, "昨日延續": sum(r["up"] == r["prev_up"] for r in R)}
        out.append(f"{c}: 60天 漲{upd}跌{60-upd} | 基準 全猜跌{base['全猜跌']}/60 全猜漲{base['全猜漲']}/60 昨日延續{base['昨日延續']}/60")
        for tag in ("OOS", "IS"):
            nv = sum(r[f"{tag}_long"] + r[f"{tag}_short"] for r in R) / len(R)
            for sig in ("S1", "S1strict", "S2"):
                called = [r for r in R if r[f"{tag}_{sig}"] != 0]
                n = len(called)
                if n == 0: out.append(f"  {tag} {sig}: 無訊號"); continue
                k = sum((r[f"{tag}_{sig}"] == 1) == (r["up"] == 1) for r in called)
                b = {"跌": sum(1 - r["up"] for r in called), "漲": sum(r["up"] for r in called),
                     "昨": sum(r["up"] == r["prev_up"] for r in called)}
                bn, bk = max(b.items(), key=lambda x: x[1])
                upr = [r["ret_pct"] for r in called if r[f"{tag}_{sig}"] == 1]
                dnr = [r["ret_pct"] for r in called if r[f"{tag}_{sig}"] == -1]
                avg = lambda x: f"{sum(x)/len(x):+.2f}%({len(x)})" if x else "—"
                lo, hi = wilson(k, n)
                out.append(f"  {tag} {sig}: {n}天 命中{k}/{n}={k/n:.0%} CI[{lo:.0%},{hi:.0%}] p(vs50%)={binom_p_ge(k,n,0.5):.2f}"
                           f" | 同日基準最佳 猜{bn} {bk}/{n}={bk/n:.0%} p(vs基準)={binom_p_ge(k,n,max(bk/n,1e-9)):.2f}"
                           f" | 喊漲日均報酬{avg(upr)} 喊跌日{avg(dnr)} | 平均投票錢包{nv:.1f}")
    for tag, (n, cnt) in results.items():
        out.append(f"{tag} 錢包: " + ", ".join(f"{k}{v}" for k, v in cnt.items()))
    print("\n".join(out))
    open(os.path.join(D, "summary.txt"), "w").write("\n".join(out))
    keys = sorted(rows)
    cols = list(rows[keys[0]].keys())
    with open(os.path.join(D, "daily.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols); w.writeheader()
        for k in keys: w.writerow(rows[k])


if __name__ == "__main__":
    main()
