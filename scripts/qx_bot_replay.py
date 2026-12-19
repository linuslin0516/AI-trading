"""
離線回放 QxRuleBot（實盤同一份程式 modules/qx_rule_bot.py）：用歷史 5 分鐘 K 線當即時價格、Q 姐第一次發布的日報當日報，
讓時間往前走；不連網、不發 Telegram。用來確認改規則後機器人的行為跟回測一致。

    python scripts/qx_bot_replay.py --px <SYM 5m json> --start 2026-11-17 --end 2026-12-19 \
        [--symbol BTCUSDT] [--profile trend4h_p3] [--qdir <額外日報資料夾>] [--out trades.json] [--show 20]

--px   ：[[開盤秒, 開, 高, 低, 收, 量], ...] 的 5 分鐘 K（Bitget 合約）
--qdir ：放 2026-12-DD.json＋meta_DD.json（第一次發布版本與 commit 時間），補 data/qx_feed/raw 之後的日報
每根 5 分鐘 K（t 開盤）分兩步：t+20 秒先跑整點／15 分鐘收盤的處理（價格＝上一根收盤），
t+30 秒再用這根 K 的最高／最低跑即時追蹤（等於實盤 WebSocket 看到這根 K 的影線）。
「1 分鐘 K」補查用 5 分鐘 K 代替（最高最低一樣、先檢查止損）。
"""

import argparse
import asyncio
import csv
import glob
import json
import os
import sys
import tempfile
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import rule_backtest as R  # noqa: E402
from modules.qx_feed_client import MAX_AGE_HOURS, parse_layers  # noqa: E402
from modules.qx_rule_bot import QxRuleBot  # noqa: E402

BASE = os.path.join(ROOT, "data", "qx_feed")


class Clock:
    t = 0

    def __call__(self):
        return self.t


def _issue(d, sha, pub):
    s = d.get("summary") or {}
    lv = {f"{m.get('asset')}:{m.get('name')}": m.get("value") for m in (d.get("metrics") or {}).get("key_levels", [])}
    return dict(date=d.get("date"), sha=sha, published=pub, direction=parse_layers(s.get("outlook"))[0],
                light=s.get("overall_light"), bias=s.get("bias"), levels=lv,
                upper=lv.get("BTC:key_level_upper"), lower=lv.get("BTC:key_level_lower"))


class FakeFeed:
    """當下看得到的那一期（第一次發布的版本；用 commit 時間判斷）"""

    def __init__(self, clock, qdir=None):
        self.clock = clock
        self.issues = []
        with open(os.path.join(BASE, "first_versions.tsv")) as f:
            for row in csv.reader(f, delimiter="\t"):
                p = os.path.join(BASE, "raw", f"{row[0]}.json")
                if not os.path.exists(p):
                    continue
                pub = int(datetime.strptime(row[3], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())
                with open(p, encoding="utf-8") as g:
                    self.issues.append(_issue(json.load(g), row[2], pub))
        if qdir:
            have = {x["date"] for x in self.issues}
            for mp in sorted(glob.glob(os.path.join(qdir, "meta_*.json"))):
                meta = json.load(open(mp))[0]
                dd = os.path.basename(mp)[5:7]
                cand = glob.glob(os.path.join(qdir, f"*-{dd}.json"))
                if not cand:
                    continue
                with open(cand[0], encoding="utf-8") as g:
                    d = json.load(g)
                if d.get("date") in have:
                    continue
                pub = int(datetime.strptime(meta["t"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())
                self.issues.append(_issue(d, meta["sha"], pub))
        self.issues.sort(key=lambda x: x["published"])

    @property
    def current(self):
        seen = [x for x in self.issues if x["published"] <= self.clock()]
        return seen[-1] if seen else None

    def valid(self, now=None):
        cur = self.current
        now = now or self.clock()
        if not cur or now - cur["published"] > MAX_AGE_HOURS * 3600:
            return None
        return cur

    async def refresh(self):
        return self.valid()


class FakePrice:
    """最新價＋這一步看到的最高／最低（等於實盤 range_since）"""
    p, lo, hi = None, None, None

    def get_price(self, symbol):
        return self.p

    def get_price_age(self, symbol):
        return 0

    def range_since(self, t0):
        return (self.lo, self.hi) if self.lo is not None else (None, None)


class Outbox:
    def __init__(self):
        self.msgs = []

    async def _safe_send(self, text, reply_to=None, chat_id=None):
        self.msgs.append(("↳ 回覆 " + str(reply_to) + "\n" if reply_to else "") + text)
        return len(self.msgs)


def load_5m(path):
    with open(path) as f:
        raw = json.load(f)
    m5 = []
    for r in raw:                      # 缺的 5 分鐘 K 用平盤補（和回測一樣）
        while m5 and r[0] - m5[-1][0] > 300:
            c = m5[-1][4]
            m5.append([m5[-1][0] + 300, c, c, c, c, 0.0])
        m5.append([int(r[0])] + [float(x) for x in r[1:6]])
    return m5


async def replay(px, start, end, symbol="BTCUSDT", profile="q", qdir=None, daily_loss_limit_pct=2.0, **extra):
    """extra：其他 symbols 設定（例如 require_q_agree=True, risk_pct=2.0），和 config.yaml 的 symbols 一樣"""
    m5 = load_5m(px)
    h1, h4, m15 = R.aggregate(m5, 3600), R.aggregate(m5, 14400), R.aggregate(m5, 900)
    series = {"1h": (h1, 3600), "4h": (h4, 14400), "15m": (m15, 900), "1m": (m5, 300)}
    clock, price, out = Clock(), FakePrice(), Outbox()

    async def fetch_bars(interval, limit):
        bars, step = series[interval]
        lo, hi = 0, len(bars)
        while lo < hi:                 # 只給已收盤的 K
            mid = (lo + hi) // 2
            if bars[mid][0] + step <= clock.t:
                lo = mid + 1
            else:
                hi = mid
        return [list(b) for b in bars[max(0, lo - limit):lo]]

    state = os.path.join(tempfile.mkdtemp(), "replay_state.json")
    cfg = {"qx_rule_bot": {"risk_pct": 1.0, "leverage": 20, "min_stop_pct": 0.3}}
    sym_cfg = {"symbol": symbol, "state_file": state, "profile": profile, "daily_loss_limit_pct": daily_loss_limit_pct, **extra}
    bot = QxRuleBot(cfg, price, out, clock=clock, fetch_bars=fetch_bars, feed=FakeFeed(clock, qdir), sym_cfg=sym_cfg)
    prev_close = None
    for t, o, h, l, c, v in m5:
        if t < start or t >= end:
            prev_close = c
            continue
        clock.t, price.p, price.lo, price.hi = t + 20, (prev_close if prev_close is not None else o), None, None
        await bot.step()
        clock.t, price.p, price.lo, price.hi = t + 30, o, l, h
        await bot._tick(clock.t)
        prev_close = c
    return bot, out


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--px", required=True)
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--profile", default="q")
    ap.add_argument("--qdir")
    ap.add_argument("--out")
    ap.add_argument("--show", type=int, default=0)
    args = ap.parse_args()
    bot, out = asyncio.run(replay(args.px, R.ts(args.start), R.ts(args.end), args.symbol, args.profile, args.qdir))
    done = [x for x in bot.history if "r" in x]
    rs = [x["r"] for x in done]
    print(f"回放 {args.symbol} {args.start} → {args.end}（{args.profile}）：預告 {len(bot.history) + (1 if bot.order else 0)} 筆，"
          f"成交後結束 {len(done)} 筆，Telegram 訊息 {len(out.msgs)} 則")
    if rs:
        print(f"勝率 {sum(1 for r in rs if r > 0) / len(rs) * 100:.0f}%，合計 {sum(rs):+.2f}R（0.07% 手續費）")
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(dict(done=done, open=bot.order), f, ensure_ascii=False, indent=1)
    for m in out.msgs[:args.show]:
        print("-----\n" + m)


if __name__ == "__main__":
    main()
