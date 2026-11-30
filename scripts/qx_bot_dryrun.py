"""
離線演練 QxRuleBot：用歷史 5 分鐘 K 線當即時價格、用 Q 姐當時第一次發布的日報，讓時間往前走，
跑實盤的同一份程式（modules/qx_rule_bot.py），不連網、不發 Telegram。

    python scripts/qx_bot_dryrun.py [--start 2026-11-13] [--end 2026-11-27] [--show 40]
"""

import argparse
import asyncio
import csv
import json
import os
import sys
import tempfile
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import rule_backtest as R  # noqa: E402
from modules.qx_feed_client import MAX_AGE_HOURS, btc_levels, parse_layers  # noqa: E402
from modules.qx_rule_bot import QxRuleBot  # noqa: E402

BASE = os.path.join(ROOT, "data", "qx_feed")


class Clock:
    t = 0

    def __call__(self):
        return self.t


class FakeFeed:
    """當下看得到的那一期（第一次發布的版本、用 commit 時間判斷）"""

    def __init__(self, clock):
        self.clock = clock
        self.issues = []
        with open(os.path.join(BASE, "first_versions.tsv")) as f:
            for row in csv.reader(f, delimiter="\t"):
                pub = int(datetime.strptime(row[3], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())
                with open(os.path.join(BASE, "raw", f"{row[0]}.json"), encoding="utf-8") as g:
                    d = json.load(g)
                s = d.get("summary") or {}
                lv = btc_levels(d)
                self.issues.append(dict(date=d.get("date"), sha=row[2], published=pub,
                                        direction=parse_layers(s.get("outlook"))[0], light=s.get("overall_light"),
                                        bias=s.get("bias"), upper=lv.get("key_level_upper"),
                                        lower=lv.get("key_level_lower")))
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
    p = None

    def get_price(self, symbol):
        return self.p

    def get_price_age(self, symbol):
        return 0


class Outbox:
    def __init__(self):
        self.msgs = []

    async def _safe_send(self, text, reply_to=None):
        self.msgs.append(("↳ 回覆 " + str(reply_to) + "\n" if reply_to else "") + text)
        return len(self.msgs)


async def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-11-13")
    ap.add_argument("--end", default="2026-11-27")
    ap.add_argument("--show", type=int, default=0, help="印出前幾則訊息")
    args = ap.parse_args()
    m5 = R.load_5m()
    h1, h4, m15 = R.aggregate(m5, 3600), R.aggregate(m5, 14400), R.aggregate(m5, 900)
    clock, price, out = Clock(), FakePrice(), Outbox()

    async def fetch_bars(interval, limit):
        bars, step = {"1h": (h1, 3600), "4h": (h4, 14400), "15m": (m15, 900)}[interval]
        lo, hi = 0, len(bars)
        while lo < hi:
            mid = (lo + hi) // 2
            if bars[mid][0] + step <= clock.t:
                lo = mid + 1
            else:
                hi = mid
        return [list(b) for b in bars[max(0, lo - limit):lo]]

    state = os.path.join(tempfile.mkdtemp(), "qx_rule_bot.json")
    cfg = {"qx_rule_bot": {"risk_pct": 1.0, "leverage": 20, "min_stop_pct": 0.3,
                           "state_file": state}}
    bot = QxRuleBot(cfg, price, out, clock=clock, fetch_bars=fetch_bars, feed=FakeFeed(clock))
    a, b = R.ts(args.start), R.ts(args.end)
    for t, o, h, l, c, v in m5:
        if t < a - 300 or t >= b:
            continue
        clock.t, price.p = t + 30, o
        await bot.step()
        path = [o, l, h, c] if c >= o else [o, h, l, c]
        for k, p in enumerate(path[1:], 1):
            clock.t, price.p = t + 30 + k * 60, p
            await bot._tick(clock.t)
    done = [x for x in bot.history if "r" in x]
    rs = [x["r"] for x in done]
    print(f"演練 {args.start} → {args.end}：發出訊號 {len(bot.history) + (1 if bot.order else 0)} 筆，成交後結束 {len(done)} 筆，"
          f"Telegram 訊息 {len(out.msgs)} 則")
    if rs:
        print(f"勝率 {sum(1 for r in rs if r > 0) / len(rs) * 100:.0f}%，合計 {sum(rs):+.1f}R，"
              f"約帳戶 {sum(x['pnl_pct'] for x in done):+.1f}%（每筆風險 1%）")
    for x in done:
        print(f"  #{x['id']:<3} {datetime.fromtimestamp(x['filled'], timezone.utc):%m/%d %H:%M} UTC "
              f"{'空' if x['side'] == 'S' else '多'} {x['name']}｜{x['how']} 進 {x['entry']:.0f} 損 {x['stop']:.0f} "
              f"→ {x['outcome']} {x['r']:+.2f}R（帳戶 {x['pnl_pct']:+.2f}%，保證金 {x['margin_pct']:.1f}%）")
    others = {}
    for x in bot.history:
        if "r" not in x:
            others[x["outcome"]] = others.get(x["outcome"], 0) + 1
    print("沒成交的：", others)
    for m in out.msgs[:args.show]:
        print("-----\n" + m)


if __name__ == "__main__":
    asyncio.run(main())
