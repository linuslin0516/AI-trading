"""
固定規則訊號機器人：Q 姐日報方向 × 所長位置（playbook §12 ＋最小止損 0.3%）。不用 AI、不呼叫 Claude API。

每根 1H K 收盤後找單（規則在 modules/qx_rules.py，和回測 scripts/qx_strategy.py 同一份），
用即時價格追蹤掛單 → 成交 → 止損／目標，全部用 Telegram 通知；一次只有一筆。
倉位：每筆最多虧帳戶 risk_pct%；保證金佔帳戶 ＝ risk_pct ÷ 止損距離% ÷ 槓桿。只給比例，不需要知道帳戶金額。
"""

import asyncio
import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone

import httpx

from modules.qx_feed_client import DIRECTION_ZH, QxFeedClient
from modules.qx_rules import H, SYMBOL_RULES, Market, find_order_rules, rules_desc

logger = logging.getLogger(__name__)

try:
    from zoneinfo import ZoneInfo
    _LA = ZoneInfo("America/Los_Angeles")
except Exception:  # Windows 沒有 tzdata 時退回固定 UTC-8
    _LA = timezone(timedelta(hours=-8))

FEE_PCT = 0.07          # 一進一出手續費估計（掛單 0.02% + 吃單 0.05%）
MAINT_MARGIN = 0.005    # 估算強平距離用的維持保證金率
HOLD_HOURS = 24


def fmt_t(ts: float) -> str:
    u = datetime.fromtimestamp(ts, timezone.utc)
    return f"美西 {u.astimezone(_LA):%m/%d %H:%M}（UTC {u:%m/%d %H:%M}）"


def fmt_p(x: float) -> str:
    return f"{x:,.1f}"


class QxRuleBot:
    def __init__(self, config: dict, price_feed, telegram, clock=None, fetch_bars=None, feed=None, sym_cfg=None):
        cfg = config.get("qx_rule_bot", {})
        sym_cfg = sym_cfg or {}
        self.symbol = sym_cfg.get("symbol", cfg.get("symbol", "BTCUSDT"))
        self.role = sym_cfg.get("role", "主做")
        self.rules = SYMBOL_RULES.get(self.symbol)
        self.risk_pct = float(cfg.get("risk_pct", 1.0))
        self.leverage = int(cfg.get("leverage", 20))
        self.min_stop_pct = float(cfg.get("min_stop_pct", 0.3))
        self.kline_urls = cfg.get("kline_urls") or [cfg.get("kline_url", "https://fapi.binance.com/fapi/v1/klines")]
        self.state_file = sym_cfg.get("state_file", cfg.get("state_file", os.path.join("data", "qx_rule_bot.json")))
        self.price_feed = price_feed
        self.telegram = telegram
        self.feed = feed or QxFeedClient(cfg.get("feed_repo", "qxdataminer/daily-feed"), cfg.get("github_user"))
        self.now = clock or (lambda: datetime.now(timezone.utc).timestamp())
        self._fetch_bars = fetch_bars or self._fetch_bars_http
        self.order = None
        self.history = []
        self.next_id = 1
        self.last_hour = None
        self.last_feed_try = 0
        self.last_weekly = None
        self._load()

    # ── 狀態 ──
    def _load(self):
        seed = os.environ.get("QX_SEED_STATE")
        if not os.path.exists(self.state_file) and seed:
            try:
                d = json.loads(seed)
                self.order, self.history, self.next_id = d.get("order"), d.get("history", []), d.get("next_id", 1)
                self._save()
                logger.info("state restored from QX_SEED_STATE")
                return
            except ValueError as e:
                logger.error("bad QX_SEED_STATE: %s", e)
        if os.path.exists(self.state_file):
            try:
                with open(self.state_file, encoding="utf-8") as f:
                    d = json.load(f)
                self.order, self.history, self.next_id = d.get("order"), d.get("history", []), d.get("next_id", 1)
                self.last_weekly = d.get("last_weekly")
            except (OSError, ValueError) as e:
                logger.error("cannot read %s: %s", self.state_file, e)

    def _save(self):
        os.makedirs(os.path.dirname(self.state_file) or ".", exist_ok=True)
        tmp = self.state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"order": self.order, "history": self.history[-500:], "next_id": self.next_id,
                       "last_weekly": self.last_weekly}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.state_file)

    async def _send(self, text, reply_to=None):
        logger.info("QX bot message:\n%s", text)
        if not self.telegram:
            return None
        try:
            return await self.telegram._safe_send(text, reply_to=reply_to)
        except TypeError:          # 舊的 TelegramNotifier 不支援回覆
            await self.telegram._safe_send(text)
            return None

    async def _follow(self, o, text):
        """策略狀態更新：回覆在該筆訊號底下"""
        await self._send(text, reply_to=o.get("msg_id"))

    def _head(self, o):
        return f"【{self.role}】{self.symbol} #{o['id']} {'做空' if o['side'] == 'S' else '做多'}"

    async def recalc_open_order(self, order_id):
        """把進行中的單改用目前的規則重算止損、止盈（例如規則調整後），並發一則點位更新"""
        o = self.order
        if not o or o.get("id") != order_id or o.get("recalc_done"):
            return
        h1 = await self._fetch_bars("1h", 1000)
        h4 = await self._fetch_bars("4h", 1000)
        mk = Market([], h1=h1, h4=h4)
        idx = next((k for k in range(len(h1)) if h1[k][0] + H > o["placed"]), len(h1)) - 1   # 下單當時最後一根已收盤 1H
        new = find_order_rules(mk, idx, o["direction"], self.rules, self.min_stop_pct)
        if not new or abs(new["entry"] - o["entry"]) / o["entry"] > 0.001:
            logger.warning("recalc #%s: model not reproduced (got %s)", order_id, new)
            return
        old_stop, old_tp = o["stop"], o["tp"]
        o.update(stop=new["stop"], tp=new["tp"], target_r=new["target_r"], recalc_done=True,
                 **self.size(o["entry"], new["stop"]))
        self._save()
        await self._follow(o, f"✏️ 點位更新｜{self._head(o)}（改用新規則：{rules_desc(self.rules)}）\n"
                              f"止損 SL：{fmt_p(old_stop)} → {fmt_p(o['stop'])}（{o['stop_pct']:.2f}%）\n"
                              f"止盈 TP：{fmt_p(old_tp)} → {fmt_p(o['tp'])}（{o['target_r']:g}R）\n"
                              f"倉位：照新止損，保證金應放帳戶的 {o['margin_pct']:.1f}%（{o['leverage']}x）才是每筆虧 "
                              f"{self.risk_pct:g}%；倉位不變的話，打到止損約虧帳戶 "
                              f"{self.risk_pct * o['stop_pct'] / (abs(o['entry'] - old_stop) / o['entry'] * 100):.2f}%")

    # ── 資料 ──
    async def _fetch_bars_http(self, interval, limit):
        raw, last_err = None, None
        async with httpx.AsyncClient(timeout=20.0) as c:
            for url in self.kline_urls:     # 第一個連不上（例如地區限制）就換下一個
                try:
                    r = await c.get(url, params={"symbol": self.symbol, "interval": interval, "limit": limit})
                    r.raise_for_status()
                    raw = r.json()
                    break
                except Exception as e:
                    last_err = e
        if raw is None:
            raise RuntimeError(f"klines unavailable: {last_err}")
        step = 3600 if interval == "1h" else 14400
        now = self.now()
        # 只留已收盤的 K
        return [[k[0] // 1000, float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])]
                for k in raw if k[0] // 1000 + step <= now]

    # ── 主迴圈 ──
    async def run(self):
        await self._maybe_refresh_feed(force=True)
        await self._send(f"🤖 【{self.role}】{self.symbol} 機器人啟動｜規則：{rules_desc(self.rules)}｜"
                         f"建議每筆最多虧帳戶 {self.risk_pct:g}%、{self.leverage}x 逐倉\n" + self._feed_line())
        for item in os.environ.get("QX_RECALC_IDS", "").split(","):     # 例如 BTCUSDT:1
            if ":" in item and item.split(":")[0].strip() == self.symbol:
                try:
                    await self.recalc_open_order(int(item.split(":")[1]))
                except Exception:
                    logger.exception("recalc failed")
        while True:
            try:
                await self.step()
            except Exception:
                logger.exception("QX bot step failed")
            await asyncio.sleep(15)

    async def step(self):
        now = self.now()
        await self._maybe_refresh_feed()
        await self._tick(now)
        hour = int(now // H)
        if self.last_hour != hour and now - hour * H >= 20:
            self.last_hour = hour
            await self._on_hour_close(now)
        await self._maybe_weekly(now)

    async def _maybe_refresh_feed(self, force=False):
        now = self.now()
        today = datetime.fromtimestamp(now + 7 * H, timezone.utc).strftime("%Y-%m-%d")
        have = self.feed.current and self.feed.current.get("date") == today
        # 01:30 UTC 之後還沒有今天（UTC+7）的那一期 → 每 30 分鐘抓一次
        if force or (not have and now - self.last_feed_try >= 1800 and (now % 86400) >= 1.5 * H):
            self.last_feed_try = now
            old = (self.feed.current or {}).get("sha")
            await self.feed.refresh()
            cur = self.feed.current
            if cur and cur.get("sha") != old and not force:
                await self._send("📰 Q 姐日報更新\n" + self._feed_line())

    def _direction(self, now):
        f = self.feed.valid(now)
        return f["direction"] if f else None

    def _feed_line(self):
        f = self.feed.valid(self.now())
        if not f:
            return "日報：今天還沒有（或已超過 26 小時）→ 不開新單"
        d = DIRECTION_ZH.get(f["direction"], f["direction"])
        action = {"bearish": "只找所長的壓力位做空", "bullish": "只找所長的支撐位做多"}.get(f["direction"], "不開新單")
        return (f"日報 {f['date']}｜方向層 {d}（燈號 {f.get('light')}，{f.get('bias')}）→ {action}；"
                f"發布 {fmt_t(f['published'])}")

    # ── 倉位 ──
    def size(self, entry, stop):
        """只算比例：保證金要放帳戶的幾 %，打到止損剛好虧帳戶 risk_pct%"""
        stop_pct = abs(entry - stop) / entry * 100
        lev = self.leverage
        liq_pct = (1 / lev - MAINT_MARGIN) * 100
        warn = ""
        if stop_pct > 0.8 * liq_pct:
            lev = max(1, int(80 / (stop_pct + MAINT_MARGIN * 100)))
            warn = f"\n⚠️ 止損 {stop_pct:.2f}% 太接近 {self.leverage}x 的強平距離（約 {liq_pct:.1f}%），這筆改用 {lev}x"
        notional_pct = self.risk_pct / stop_pct * 100      # 名目佔帳戶 %
        return dict(stop_pct=stop_pct, leverage=lev, notional_pct=notional_pct, margin_pct=notional_pct / lev,
                    fee_pct_acct=notional_pct * FEE_PCT / 100, warn=warn)

    # ── 每根 1H 收盤 ──
    async def _on_hour_close(self, now):
        o = self.order
        if o and o["status"] == "ACTIVE":
            return
        direction = self._direction(now)
        if o and o["status"] == "PENDING":
            want = "S" if direction == "bearish" else "L" if direction == "bullish" else None
            if want != o["side"]:
                await self._close_order("撤單", f"日報方向已變成「{DIRECTION_ZH.get(direction, '無日報')}」")
                o = None
            elif o["how"] != "直接掛" and now < o["expiry"]:
                return   # 等模型的掛單還在有效期內
        if direction not in ("bearish", "bullish"):
            if o:
                await self._close_order("撤單", "沒有可做的方向")
            return
        h1 = await self._fetch_bars("1h", 1000)
        h4 = await self._fetch_bars("4h", 1000)
        if len(h1) < 300 or len(h4) < 200:
            logger.warning("QX bot: not enough bars (%d 1h, %d 4h)", len(h1), len(h4))
            return
        mk = Market([], h1=h1, h4=h4)
        new = find_order_rules(mk, len(h1) - 1, direction, self.rules, self.min_stop_pct)
        if o:   # 上一小時的直接掛單沒成交
            if new and new["name"] == o["name"] and abs(new["entry"] - o["entry"]) / o["entry"] < 0.0005:
                o["expiry"] = now + H     # 同一個位置，續掛一小時
                self._save()
                await self._follow(o, f"⏳ 策略仍有效｜{self._head(o)}\n位置沒變，掛單 {fmt_p(o['entry'])} 續掛到 {fmt_t(o['expiry'])}")
                return
            await self._close_order("未進場失效", "一小時內沒成交，位置已經變了（直接掛的單每小時重算）")
        if new:
            await self._place(new, now, direction)

    async def _place(self, new, now, direction):
        f = self.feed.valid(now) or {}
        sz = self.size(new["entry"], new["stop"])
        o = dict(new, id=self.next_id, status="PENDING", placed=now, expiry=now + new["expiry_h"] * H,
                 direction=direction, feed_date=f.get("date"), **sz)
        self.next_id += 1
        self.order = o
        self._save()
        short = o["side"] == "S"
        until = fmt_t(o["expiry"])
        valid = (f"到 {until} 為止（直接掛的單每小時重算，位置不變會通知續掛）"
                 if o["how"] == "直接掛" else f"到 {until} 為止")
        tp_pct = abs(o["tp"] - o["entry"]) / o["entry"] * 100
        o["msg_id"] = await self._send(
            f"📡 【{self.role}】{self.symbol} 訊號 #{o['id']}｜{'🔴 做空' if short else '🟢 做多'}"
            f"{'（參考用，可以只看不做）' if self.role != '主做' else ''}\n"
            f"進場：{fmt_p(o['entry'])}（限價掛單）\n"
            f"止損 SL：{fmt_p(o['stop'])}（{'+' if short else '-'}{o['stop_pct']:.2f}%，碰到就全部出場）\n"
            f"止盈 TP：{fmt_p(o['tp'])}（{'-' if short else '+'}{tp_pct:.2f}%，{o['target_r']:g}R）"
            f"→ 平 100% 倉位（一次全出，不分段）\n"
            f"倉位建議：{o['leverage']}x 逐倉，保證金放帳戶的 {o['margin_pct']:.1f}%\n"
            f"　→ 打到止損約虧帳戶 {self.risk_pct:g}%，打到止盈約賺 {self.risk_pct * o['target_r']:g}%"
            f"（手續費另計，約帳戶 {o['fee_pct_acct']:.2f}%）{o['warn']}\n"
            f"有效：{valid}\n"
            f"所長位置：{o['name']}｜{o['how']}\n"
            f"規則：沒成交前價格先到止盈就作廢；成交後最多持有 {HOLD_HOURS} 小時，到期以市價平倉\n"
            f"之後的進場、止盈、止損、失效都會回覆在這則訊息底下\n"
            + self._feed_line())
        self._save()

    # ── 即時追蹤 ──
    async def _tick(self, now):
        o = self.order
        if not o:
            return
        price = self.price_feed.get_price(self.symbol)
        if price is None or self.price_feed.get_price_age(self.symbol) > 60:
            return
        short = o["side"] == "S"
        if o["status"] == "PENDING":
            if (short and price >= o["entry"]) or (not short and price <= o["entry"]):
                o["status"], o["filled"] = "ACTIVE", now
                self._save()
                await self._follow(o, f"📍 策略已進場｜{self._head(o)} @ {fmt_p(o['entry'])}\n"
                                      f"時間：{fmt_t(now)}\n"
                                      f"接下來：止損 SL {fmt_p(o['stop'])}／止盈 TP {fmt_p(o['tp'])}，"
                                      f"最晚 {fmt_t(now + HOLD_HOURS * H)} 到期平倉")
            elif (short and price <= o["tp"]) or (not short and price >= o["tp"]):
                await self._close_order("未進場失效", f"價格沒回到進場價就先到了止盈 {fmt_p(o['tp'])}，不追")
            elif o["how"] != "直接掛" and now >= o["expiry"]:
                await self._close_order("未進場失效", f"掛到 {fmt_t(o['expiry'])} 都沒成交")
            return
        if (short and price >= o["stop"]) or (not short and price <= o["stop"]):
            await self._close_order("已止損 SL", f"價格到 {fmt_p(o['stop'])}", exit_price=o["stop"])
        elif (short and price <= o["tp"]) or (not short and price >= o["tp"]):
            await self._close_order("已止盈 TP", f"價格到 {fmt_p(o['tp'])}", exit_price=o["tp"])
        elif now - o["filled"] >= HOLD_HOURS * H:
            await self._close_order("到期平倉", f"持有滿 {HOLD_HOURS} 小時，以現價 {fmt_p(price)} 平倉", exit_price=price)

    async def _close_order(self, outcome, detail, exit_price=None):
        o = self.order
        if not o:
            return
        now = self.now()
        o["outcome"], o["closed"] = outcome, now
        if exit_price is not None:
            sgn = -1 if o["side"] == "S" else 1
            o["exit_price"] = exit_price
            o["r"] = sgn * (exit_price - o["entry"]) / abs(o["entry"] - o["stop"]) \
                - FEE_PCT / 100 * o["entry"] / abs(o["entry"] - o["stop"])
            o["pnl_pct"] = o["r"] * self.risk_pct      # 佔帳戶 %
        self.history.append(o)
        self.order = None
        self._save()
        icon = {"已止損 SL": "🛑", "已止盈 TP": "🎯", "到期平倉": "⏱"}.get(outcome, "⚪")
        if "r" in o:
            held = (now - o["filled"]) / H
            text = (f"{icon} 策略{outcome}｜{self._head(o)}\n"
                    f"{fmt_p(o['entry'])} → {fmt_p(o['exit_price'])}（{detail}）\n"
                    f"結果：{o['r']:+.2f}R，約帳戶 {o['pnl_pct']:+.2f}%（已扣手續費）｜持有 {held:.1f} 小時\n"
                    f"策略結束，等下一個訊號")
        else:
            text = (f"{icon} 策略{outcome}｜{self._head(o)}\n原因：{detail}\n"
                    f"沒有進場、沒有損益；如果你有掛單，請撤掉")
        await self._follow(o, text)

    # ── 每週摘要（週一 01:00 UTC）──
    async def _maybe_weekly(self, now):
        u = datetime.fromtimestamp(now, timezone.utc)
        key = u.strftime("%G-W%V")
        if u.weekday() != 0 or u.hour < 1 or self.last_weekly == key:
            return
        self.last_weekly = key
        self._save()
        week = [o for o in self.history if o.get("closed", 0) >= now - 7 * 86400]
        done = [o for o in week if "r" in o]
        if done:
            rs = [o["r"] for o in done]
            body = (f"成交 {len(done)} 筆、勝率 {sum(1 for r in rs if r > 0) / len(rs) * 100:.0f}%、合計 {sum(rs):+.2f}R"
                    f"（約帳戶 {sum(o['pnl_pct'] for o in done):+.1f}%）")
        else:
            body = "這週沒有成交"
        await self._send(f"📊 【{self.role}】{self.symbol} 週報（{key}）：發出訊號 {len(week)} 筆，{body}\n" + self._feed_line())
