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
from modules.qx_rules import _P, BOTTOM, H, MODEL_SETS, SYMBOL_RULES, TOP, Market, R, find_order_rules, rules_desc

logger = logging.getLogger(__name__)

try:
    from zoneinfo import ZoneInfo
    _LA = ZoneInfo("America/Los_Angeles")
except Exception:  # Windows 沒有 tzdata 時退回固定 UTC-8
    _LA = timezone(timedelta(hours=-8))

FEE_PCT = 0.07          # 一進一出手續費估計（掛單 0.02% + 吃單 0.05%）
MAINT_MARGIN = 0.005    # 估算強平距離用的維持保證金率
HOLD_HOURS = 24
Q15 = 900
LIMIT_HOURS = 2         # （限價模式）15 分鐘確認後的限價單有效時間
ENTRY_15M = "market"    # 2026-11-29 Linus：15 分鐘確認後市價進場（"limit"＝掛 15m 模型中軸）
CONFIRM_15M = True      # 2026-11-29 Linus：1H 訊號後，價格回到中軸、再等 15 分鐘反轉模型收盤才進場（回測見 scratchpad m15_confirm）

# ── 2026-12-19 Linus：BTC 改用「4H 趨勢＋所長關鍵位雙劇本＋P3」（config symbols 的 profile: trend4h_p3）──
# 方向：4H EMA30/50/100 排列（已收盤 4H K）決定；所長關鍵位上多空兩套劇本都備好，哪邊出模型就用哪邊、但要跟 4H 同向。
# 不看 Q 姐方向（只在卡片顯示）、不用 Q 姐關鍵位擋單、預告期間不因方向改變撤單。
# 出場：到 TP 先平一半、SL 移到成本；剩下一半在 1H 收盤反向穿過 1H EMA7 時平倉（或回到成本、或進場滿 48 小時）。
# 單日停手：美西當天已實現虧損達帳戶 daily_loss_limit_pct（預設 2%）→ 當天不再開新單。
# 研究與回測：data/research/2026-12-19-optimization/（ETH、SOL 維持原規則）
P3_PROFILE = "trend4h_p3"
P3_HOLD_HOURS = 48
TP1_FRACTION = 0.5
ANNOUNCE_KEY = "2026-12-19-trend4h-p3"     # 部署後只發一次「系統已更新」


def fmt_t(ts: float) -> str:
    u = datetime.fromtimestamp(ts, timezone.utc)
    return f"美西 {u.astimezone(_LA):%m/%d %H:%M}"


def max_safe_leverage(entry: float, stop: float) -> int:
    """爆倉價要比止損再遠 0.2% 以上：1/槓桿 − 0.4% 維持保證金 ≥ 止損距離 + 0.2%（逐倉、幣安最高 125x）"""
    stop_pct = abs(entry - stop) / entry
    return max(1, min(125, int(1 / (stop_pct + 0.004 + 0.002))))


def ema_aligned(h1, i, direction) -> bool:
    """羅晟的均線組（EMA30/50/100，收盤）在第 i 根 1H 是否和方向同向排列：做空要 30<50<100，做多要 30>50>100
    （2026-11-29 Linus 決定加上；回測見 scripts/ls_system.py）"""
    c = [b[4] for b in h1[:i + 1]]
    e = {}
    for n in (30, 50, 100):
        k, v = 2 / (n + 1), None
        for x in c:
            v = x if v is None else v + k * (x - v)
        e[n] = v
    if direction == "bearish":
        return e[30] < e[50] < e[100]
    if direction == "bullish":
        return e[30] > e[50] > e[100]
    return False


def ema_last(vals, n):
    """收盤價序列的 EMA（以第一根收盤當起點），回傳最後一個值"""
    k, v = 2 / (n + 1), None
    for x in vals:
        v = x if v is None else v + k * (x - v)
    return v


def pt_day(ts: float) -> str:
    """美西日期（會跟著夏令時間調整），單日停手用"""
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(_LA).strftime("%Y-%m-%d")


def fmt_p(x: float) -> str:
    """BTC/ETH 一位小數；SOL 這種兩位數價格用兩位小數，不然 SL/TP 會被四捨五入掉"""
    return f"{x:,.1f}" if abs(x) >= 1000 else f"{x:,.2f}" if abs(x) >= 10 else f"{x:,.4f}"


class QxRuleBot:
    def __init__(self, config: dict, price_feed, telegram, clock=None, fetch_bars=None, feed=None, sym_cfg=None, bias=None):
        cfg = config.get("qx_rule_bot", {})
        sym_cfg = sym_cfg or {}
        self.symbol = sym_cfg.get("symbol", cfg.get("symbol", "BTCUSDT"))
        self.role = sym_cfg.get("role", "主做")
        self.rules = SYMBOL_RULES.get(self.symbol)
        self.profile = sym_cfg.get("profile", "q")          # "q"＝原本（Q 姐方向＋1H EMA＋到 TP 全平）；"trend4h_p3"＝BTC 新規則
        self.p3 = self.profile == P3_PROFILE
        self.hold_hours = P3_HOLD_HOURS if self.p3 else HOLD_HOURS
        self.daily_loss_limit_pct = float(sym_cfg.get("daily_loss_limit_pct", 2.0)) if self.p3 else None
        # 2026-12-27 Linus：daily_stop_mode: warn ＝ 虧到上限只提醒、訊號照發；block（預設，回測用）＝ 當天不再開新單
        self.daily_stop_blocks = cfg.get("daily_stop_mode", "block") != "warn"
        # 2026-12-19 Linus 選定：BTC 劇本方向還要和 Q 姐日報方向一致才發預告（Q 姐中性／沒有日報 → 不發）
        self.require_q_agree = bool(sym_cfg.get("require_q_agree", False)) and self.p3
        self.announced = None
        self.last_dstop_day = None
        self.risk_pct = float(sym_cfg.get("risk_pct", cfg.get("risk_pct", 1.0)))     # 可在 symbols 裡個別設定（BTC 2026-12-19 起 2%）
        self.leverage = int(cfg.get("leverage", 20))
        self.min_stop_pct = float(cfg.get("min_stop_pct", 0.3))
        self.kline_urls = cfg.get("kline_urls") or [cfg.get("kline_url", "https://fapi.binance.com/fapi/v1/klines")]
        self.state_file = sym_cfg.get("state_file", cfg.get("state_file", os.path.join("data", "qx_rule_bot.json")))
        groups = os.environ.get("TELEGRAM_GROUP_SYMBOLS", "BTCUSDT").replace(" ", "").split(",")
        self.group_chat = os.environ.get("TELEGRAM_GROUP_CHAT_ID") if self.symbol in groups else None
        self.price_feed = price_feed
        self.telegram = telegram
        self.bias = bias          # modules/manual_bias.ManualBias：你手動選的方向（有選就取代 4H 均線＋Q 姐兩道濾網）
        self.feed = feed or QxFeedClient(cfg.get("feed_repo", "qxdataminer/daily-feed"), cfg.get("github_user"))
        self.now = clock or (lambda: datetime.now(timezone.utc).timestamp())
        self._fetch_bars = fetch_bars or self._fetch_bars_http
        self.order = None
        self.history = []
        self.next_id = 1
        self.last_hour = None
        self.last_m1 = None
        self.last_tick_t = None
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
                self.announced = d.get("announced")
                self.last_dstop_day = d.get("last_dstop_day")
            except (OSError, ValueError) as e:
                logger.error("cannot read %s: %s", self.state_file, e)

    def _save(self):
        os.makedirs(os.path.dirname(self.state_file) or ".", exist_ok=True)
        tmp = self.state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"order": self.order, "history": self.history[-500:], "next_id": self.next_id,
                       "last_weekly": self.last_weekly, "announced": self.announced,
                       "last_dstop_day": self.last_dstop_day}, f, ensure_ascii=False, indent=1)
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
        """策略狀態更新：回覆在該筆訊號底下；這筆有發到群的話，群裡也回覆一則"""
        await self._send(text, reply_to=o.get("msg_id"))
        if o.get("g_msg_id"):
            await self._group(text, reply_to=o["g_msg_id"])

    @staticmethod
    def _for_group(text):
        """群組版：拿掉 Q 姐日報的內容（使用條款禁止轉發），只留我們自己算的點位"""
        lines = [ln for ln in text.split("\n") if not ln.startswith("Q 姐日報")]
        return "\n".join(lines).replace("Q 姐", "").replace("日報方向改變", "方向改變")

    async def _group(self, text, reply_to=None):
        if not self.group_chat or not self.telegram:
            return None
        try:
            return await self.telegram._safe_send(self._for_group(text), reply_to=reply_to, chat_id=self.group_chat)
        except Exception:
            logger.exception("group send failed")
            return None

    def _coin(self):
        return self.symbol.replace("USDT", "")

    def _head(self, o):
        tag = ""
        return f"{self._coin()} #{o['id']} {'做空' if o['side'] == 'S' else '做多'}{tag}"

    def _levels_line(self):
        up, lo = self._q_levels()
        if up is None and lo is None:
            return ""
        return f"｜關鍵位 上 {fmt_p(up) if up else '—'}／下 {fmt_p(lo) if lo else '—'}"

    def _q_levels(self):
        """Q 姐今天給這個幣的（上方關鍵位, 下方關鍵位）；沒有就 (None, None)"""
        f = self.feed.valid(self.now()) or {}
        lv = f.get("levels") or {}
        coin = self._coin()
        return lv.get(f"{coin}:key_level_upper"), lv.get(f"{coin}:key_level_lower")

    def _dir_short(self):
        f = self.feed.valid(self.now())
        return DIRECTION_ZH.get(f["direction"], f["direction"]) if f else "沒有日報"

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
        await self._follow(o, f"✏️ {self._head(o)} 點位更新\n"
                              f"SL {fmt_p(old_stop)} → {fmt_p(o['stop'])}\n"
                              f"TP {fmt_p(old_tp)} → {fmt_p(o['tp'])}\n"
                              f"最高槓桿 {max_safe_leverage(o['entry'], o['stop'])}x")

    # ── 資料 ──
    async def _fetch_bars_http(self, interval, limit):
        raw, last_err = None, None
        async with httpx.AsyncClient(timeout=20.0) as c:
            for url in self.kline_urls:     # 第一個連不上（例如地區限制）就換下一個
                try:
                    if "bitget" in url:     # Bitget 合約：最多 1000 根（4H 約只給 90 天、540 根），時間由舊到新
                        r = await c.get(url, params={"symbol": self.symbol, "productType": "USDT-FUTURES",
                                                     "granularity": {"1h": "1H", "4h": "4H"}.get(interval, interval),
                                                     "limit": limit})
                        r.raise_for_status()
                        raw = r.json()["data"]
                    else:
                        r = await c.get(url, params={"symbol": self.symbol, "interval": interval, "limit": limit})
                        r.raise_for_status()
                        raw = r.json()
                    if not raw:
                        raise RuntimeError("empty klines")
                    break
                except Exception as e:
                    last_err = e
        if raw is None:
            raise RuntimeError(f"klines unavailable: {last_err}")
        step = {"1h": 3600, "4h": 14400, "15m": Q15, "1m": 60}[interval]
        now = self.now()
        # 只留已收盤的 K
        bars = [[int(float(k[0])) // 1000, float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])]
                for k in raw]
        bars.sort(key=lambda b: b[0])
        return [b for b in bars if b[0] + step <= now]

    # ── 主迴圈 ──
    async def run(self):
        await self._maybe_refresh_feed(force=True)
        await self._send(f"🤖 {self._coin()} 上線｜Q 姐日報：{self._dir_short()}")
        if self.p3 and self.announced != ANNOUNCE_KEY:      # 規則更新後只通知一次（私訊＋群組），不講細節
            note = "🔧 系統已更新，重新上線"
            await self._send(note)
            await self._group(note)
            self.announced = ANNOUNCE_KEY
            self._save()
        for item in os.environ.get("QX_RECALC_IDS", "").split(","):     # 例如 BTCUSDT:1
            if ":" in item and item.split(":")[0].strip() == self.symbol:
                try:
                    await self.recalc_open_order(int(item.split(":")[1]))
                except Exception:
                    logger.exception("recalc failed")
        patch = os.environ.get("QX_PATCH_ORDER")
        if patch:
            try:
                await self._apply_patch(json.loads(patch))
            except Exception:
                logger.exception("order patch failed")
        if not self.p3:          # 舊規則的 1H EMA 補檢查；新規則用 4H，不需要
            try:
                await self._check_pending_ema()
            except Exception:
                logger.exception("pending EMA check failed")
        while True:
            try:
                await self.step()
            except Exception:
                logger.exception("QX bot step failed")
            await asyncio.sleep(15)

    async def _apply_patch(self, pt):
        """一次性改寫進行中的單（例如改照新規則的點位追蹤）。QX_PATCH_ORDER＝JSON：
        {"key": "...", "symbol": "BTCUSDT", "id": 2, "entry": .., "stop": .., "tp": .., "filled": <unix 秒>, "how": ".."}"""
        o = self.order
        if pt.get("symbol") != self.symbol or not o or o.get("id") != pt.get("id") or o.get("patch_key") == pt.get("key"):
            return
        for k in ("entry", "stop", "tp", "filled", "how"):
            if k in pt:
                o[k] = pt[k]
        o.update(status="ACTIVE", patch_key=pt.get("key"), target_r=abs(o["tp"] - o["entry"]) / abs(o["entry"] - o["stop"]),
                 **self.size(o["entry"], o["stop"]))
        self._save()
        await self._follow(o, f"✏️ {self._head(o)} 改照新規則追蹤（舊點位不記錄）\n"
                              f"進場 {fmt_p(o['entry'])}\n"
                              f"SL {fmt_p(o['stop'])}\n"
                              f"TP {fmt_p(o['tp'])}\n"
                              f"最高槓桿 {max_safe_leverage(o['entry'], o['stop'])}x\n"
                              f"最晚持有到 {fmt_t(o['filled'] + HOLD_HOURS * H)}")

    async def _check_pending_ema(self):
        """加 EMA 濾網之前就掛出去、還沒成交的單：用它的信號 K 檢查一次，不符合就作廢"""
        o = self.order
        if not o or o["status"] != "PENDING" or o.get("ema_checked"):
            return
        h1 = await self._fetch_bars("1h", 1000)
        idx = [k for k in range(len(h1)) if h1[k][0] + H <= o["placed"]]
        if not idx:
            return
        if ema_aligned(h1, idx[-1], o["direction"]):
            o["ema_checked"] = True
            self._save()
            return
        await self._close_order("未進場失效", "EMA30/50/100 排列和 Q 姐方向不一致，新加的濾網不做這筆")

    async def step(self):
        now = self.now()
        await self._maybe_refresh_feed()
        await self._tick(now)
        m = int(now // 60)
        if self.order and self.order.get("status") == "ACTIVE" and self.last_m1 != m and now - m * 60 >= 5:
            self.last_m1 = m
            try:
                await self._check_m1(now)
            except Exception:
                logger.exception("QX bot %s: 1m check failed", self.symbol)
        q = int(now // Q15)
        if getattr(self, "last_q", None) != q and now - q * Q15 >= 20:
            self.last_q = q
            await self._on_15m_close(now)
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
                await self._send(f"📰 Q 姐日報更新（{self._coin()}）：{self._dir_short()}")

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
            if o.get("tp1_done"):
                await self._check_runner(now)
            if self.order:            # 還在場內
                return
            o = None                  # 剩下一半剛在這根 1H 收盤出場 → 同一根收盤可以找下一筆（和回測一致）
        if self.p3:
            await self._on_hour_close_p3(now)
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
        if new and not ema_aligned(h1, len(h1) - 1, direction):
            logger.info("QX bot %s: model found but EMA30/50/100 not aligned with %s, skipped", self.symbol, direction)
            new = None
        if o:   # 上一小時的直接掛單沒成交
            if new and new["name"] == o["name"] and abs(new["entry"] - o["entry"]) / o["entry"] < 0.0005:
                o["expiry"] = now + H     # 同一個位置，續掛一小時
                self._save()
                await self._follow(o, f"⏳ {self._head(o)} 續掛到 {fmt_t(o['expiry'])}")
                return
            await self._close_order("未進場失效", "一小時內沒成交，位置已經變了（直接掛的單每小時重算）")
        if new:
            await self._place(new, now, direction)

    async def _on_hour_close_p3(self, now):
        """BTC 新規則：所長關鍵位多空兩套劇本，這根 1H 收出哪邊的模型就用哪邊（兩邊同時出現就不做），
        但要跟 4H EMA30/50/100 排列同向；預告期間不因方向改變撤單；單日虧損到上限就不開新單。"""
        o = self.order
        if self.daily_stop_blocks and self._daily_stop_active(now):
            if o and o["status"] == "PENDING":
                await self._close_order("未進場失效", "今天已達單日虧損上限")
            return
        if o and o["status"] == "PENDING":
            return                 # 預告還在：到期、超過取消線、先到 TP 由 _tick 處理
        h1 = await self._fetch_bars("1h", 1000)
        h4 = await self._fetch_bars("4h", 1000)
        if len(h1) < 300 or len(h4) < 200:
            logger.warning("QX bot %s: not enough bars (%d 1h, %d 4h)", self.symbol, len(h1), len(h4))
            return
        mk = Market([], h1=h1, h4=h4)
        i = len(h1) - 1
        short = find_order_rules(mk, i, "bearish", self.rules, self.min_stop_pct)
        long_ = find_order_rules(mk, i, "bullish", self.rules, self.min_stop_pct)
        if short and long_:
            logger.info("QX bot %s: both scripts formed on the same 1H bar, skipped", self.symbol)
            return
        new, direction = (short, "bearish") if short else (long_, "bullish") if long_ else (None, None)
        if not new:
            return
        mb = self.bias.get(now) if self.bias and self.p3 else None
        if mb == "none":
            logger.info("QX bot %s: %s script formed, but you chose no trading today", self.symbol, direction)
            return
        if mb:                     # 你手動選了方向：只做那一邊，不看 4H 均線和 Q 姐
            if mb != direction:
                logger.info("QX bot %s: %s script formed, but your bias is %s, skipped", self.symbol, direction, mb)
                return
            await self._place(new, now, direction, manual=True)
            return
        if not ema_aligned(h4, len(h4) - 1, direction):
            logger.info("QX bot %s: %s script formed but 4H EMA30/50/100 not aligned, skipped", self.symbol, direction)
            return
        if self.require_q_agree and self._direction(now) != direction:
            logger.info("QX bot %s: %s script + 4H aligned, but Q's direction is %s, skipped", self.symbol, direction,
                        self._direction(now))
            return
        await self._place(new, now, direction)

    def _trend_line(self, direction, manual=False):
        if manual:
            return f"方向：手動{'看空' if direction == 'bearish' else '看多'}（不看 4H 均線和日報方向）"
        return f"4H 趨勢：{'空頭排列' if direction == 'bearish' else '多頭排列'}"

    async def on_bias_change(self, mb):
        """你改了方向：掛著的預告如果跟新方向不一樣（或選了今天不做）就撤掉；已進場的單照原本 SL／TP"""
        o = self.order
        if not o or o["status"] != "PENDING":
            return
        want = {"bullish": "L", "bearish": "S"}.get(mb)
        if mb == "none" or (want and want != o["side"]):
            from modules.manual_bias import CHOICES
            await self._close_order("未進場失效", f"你改成{CHOICES[mb]}")

    async def _place(self, new, now, direction, manual=False):
        f = self.feed.valid(now) or {}
        sz = self.size(new["entry"], new["stop"])
        o = dict(new, id=self.next_id, status="PENDING", placed=now, expiry=now + new["expiry_h"] * H,
                 direction=direction, feed_date=f.get("date"), manual_bias=manual, **sz)
        if CONFIRM_15M:
            o.update(confirm="15m", stage="watch", zone=new["entry"], cancel=new["stop"])
        if self.p3:
            o.update(profile=self.profile, exit_mode="runner", hold_h=self.hold_hours)
        self.next_id += 1
        self.order = o
        self._save()
        short = o["side"] == "S"
        until = fmt_t(o["expiry"])
        valid = (f"到 {until} 為止（直接掛的單每小時重算，位置不變會通知續掛）"
                 if o["how"] == "直接掛" else f"到 {until} 為止")
        tp_pct = abs(o["tp"] - o["entry"]) / o["entry"] * 100
        if o.get("confirm") == "15m":
            model = o["how"].split("（", 1)[-1].rstrip("）").split(" ", 1)[-1]
            if o.get("exit_mode") == "runner":
                text = (f"🔔 {self._head(o)} 預告\n"
                        f"1H {model}成立（{o['name']}）\n"
                        f"等價格回到 {fmt_p(o['zone'])}，15 分鐘收出反轉模型就通知市價進場＋SL\n"
                        f"TP1 {fmt_p(o['tp'])}（到了先平一半）\n"
                        f"超過 {fmt_p(o['cancel'])} 就取消\n"
                        f"有效到 {fmt_t(o['expiry'])}\n"
                        f"{self._trend_line(direction, manual)}\n"
                        f"Q 姐日報：{self._dir_short()}" + self._levels_line() + self._dstop_note())
            else:
                text = (f"🔔 {self._head(o)} 預告\n"
                        f"1H {model}成立（{o['name']}）\n"
                        f"等價格回到 {fmt_p(o['zone'])}，15 分鐘收出反轉模型就通知市價進場＋SL\n"
                        f"TP {fmt_p(o['tp'])}\n"
                        f"超過 {fmt_p(o['cancel'])} 就取消\n"
                        f"有效到 {fmt_t(o['expiry'])}\n"
                        f"Q 姐日報：{self._dir_short()}" + self._levels_line() + self._dstop_note())
            o["msg_id"] = await self._send(text)
            o["g_msg_id"] = await self._group(text)
            self._save()
            return
        o["msg_id"] = await self._send(
            f"📡 {self._head(o)}\n"
            f"進場 {fmt_p(o['entry'])}\n"
            f"SL {fmt_p(o['stop'])}\n"
            f"TP {fmt_p(o['tp'])}\n"
            f"最高槓桿 {max_safe_leverage(o['entry'], o['stop'])}x（逐倉，超過可能在 SL 前爆倉）\n"
            f"有效到 {fmt_t(o['expiry'])}\n"
            f"Q 姐日報：{self._dir_short()}")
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
        # 上次檢查到現在的最高／最低（WebSocket 逐筆成交），快速影線也算碰到
        since = max(self.last_tick_t or now - 20, o.get("filled") or o.get("placed") or 0)
        self.last_tick_t = now
        rng = getattr(self.price_feed, "range_since", None)
        lo, hi = rng(since) if rng else (None, None)
        hi = price if hi is None else max(hi, price)
        lo = price if lo is None else min(lo, price)
        adv, fav = (hi, lo) if short else (lo, hi)       # 逆向走到哪、順向走到哪
        if o["status"] == "PENDING" and o.get("stage") in ("watch", "armed"):
            if (short and fav <= o["tp"]) or (not short and fav >= o["tp"]):
                await self._close_order("未進場失效", f"價格沒等到 15 分鐘確認就先到了止盈 {fmt_p(o['tp'])}，不追")
            elif o["stage"] == "armed" and ((short and adv >= o["cancel"]) or (not short and adv <= o["cancel"])):
                await self._close_order("未進場失效", f"超過取消線 {fmt_p(o['cancel'])}，沒等到 15 分鐘反轉")
            elif now >= o["expiry"]:
                await self._close_order("未進場失效", f"到 {fmt_t(o['expiry'])} 都沒等到 15 分鐘確認")
            elif o["stage"] == "watch" and ((short and adv >= o["zone"]) or (not short and adv <= o["zone"])):
                o["stage"], o["touched"] = "armed", now
                self._save()
                await self._follow(o, f"👀 {self._head(o)} 回到 {fmt_p(o['zone'])}，等 15 分鐘反轉模型")
            return
        if o["status"] == "PENDING":
            if (short and price >= o["entry"]) or (not short and price <= o["entry"]):
                o["status"], o["filled"] = "ACTIVE", now
                self._save()
                await self._follow(o, f"📍 {self._head(o)} 已進場 @ {fmt_p(o['entry'])}（{fmt_t(now)}）")
            elif (short and price <= o["tp"]) or (not short and price >= o["tp"]):
                await self._close_order("未進場失效", f"價格沒回到進場價就先到了止盈 {fmt_p(o['tp'])}，不追")
            elif o["how"] != "直接掛" and now >= o["expiry"]:
                await self._close_order("未進場失效", f"掛到 {fmt_t(o['expiry'])} 都沒成交")
            return
        hold = o.get("hold_h", HOLD_HOURS)
        if (short and adv >= o["stop"]) or (not short and adv <= o["stop"]):     # 同一段同時碰到 SL、TP → 保守當止損
            if o.get("tp1_done"):
                await self._close_runner("保本出場", exit_price=o["stop"])
            else:
                await self._close_order("已止損 SL", f"價格到 {fmt_p(o['stop'])}", exit_price=o["stop"])
        elif not o.get("tp1_done") and ((short and fav <= o["tp"]) or (not short and fav >= o["tp"])):
            if o.get("exit_mode") == "runner":
                await self._take_tp1(now)
                if (short and adv >= o["entry"]) or (not short and adv <= o["entry"]):   # 同一段又回到成本 → 保守當保本出場
                    await self._close_runner("保本出場", exit_price=o["entry"])
            else:
                await self._close_order("已止盈 TP", f"價格到 {fmt_p(o['tp'])}", exit_price=o["tp"])
        elif now - o["filled"] >= hold * H:
            if o.get("tp1_done"):
                await self._close_runner("到期平倉", exit_price=price)
            else:
                await self._close_order("到期平倉", f"持有滿 {hold} 小時，以現價 {fmt_p(price)} 平倉", exit_price=price)

    async def _check_m1(self, now):
        """持倉中每分鐘補查一次：進場後每根已收盤的 1 分鐘 K，最高／最低碰到 SL 或 TP 就算（WebSocket 斷線也不會漏）"""
        o = self.order
        if not o or o["status"] != "ACTIVE":
            return
        m1 = await self._fetch_bars("1m", 200)
        start = max((int(o["filled"]) // 60 + 1) * 60, o.get("m1_ck", 0))
        short = o["side"] == "S"
        for b in m1:
            if b[0] < start:
                continue
            adv, fav = (b[2], b[3]) if short else (b[3], b[2])
            when = f"（{fmt_t(b[0])} 那根 1 分鐘 K 的影線碰到）"
            if (short and adv >= o["stop"]) or (not short and adv <= o["stop"]):
                if o.get("tp1_done"):
                    await self._close_runner("保本出場", exit_price=o["stop"], note=when)
                else:
                    await self._close_order("已止損 SL", f"價格到 {fmt_p(o['stop'])}", exit_price=o["stop"], note=when)
                return
            if not o.get("tp1_done") and ((short and fav <= o["tp"]) or (not short and fav >= o["tp"])):
                if o.get("exit_mode") == "runner":
                    await self._take_tp1(b[0] + 60)
                    if (short and adv >= o["entry"]) or (not short and adv <= o["entry"]):
                        await self._close_runner("保本出場", exit_price=o["entry"], note=when)
                        return
                    continue
                await self._close_order("已止盈 TP", f"價格到 {fmt_p(o['tp'])}", exit_price=o["tp"], note=when)
                return
        if m1:
            o["m1_ck"] = max(start, m1[-1][0] + 60)
            self._save()

    async def _on_15m_close(self, now):
        """等確認的單：剛收盤的 15m K 是否收出所長的反轉模型（同一套模型清單）→ 收盤價進場、止損放 15m 模型極值外"""
        o = self.order
        if not o or o["status"] != "PENDING" or o.get("stage") != "armed":
            return
        if self.p3 and self.daily_stop_blocks and self._daily_stop_active(now):
            await self._close_order("未進場失效", "今天已達單日虧損上限")
            return
        m15 = await self._fetch_bars("15m", 300)
        if len(m15) < 50:
            return
        j = len(m15) - 1
        b = m15[j]
        if b[0] + Q15 <= o["touched"]:
            return
        atr15 = R.indicators(m15)[0]
        side = o["side"]
        models = TOP if side == "S" else BOTTOM
        allowed = MODEL_SETS[self.rules["models"]]
        got = [d for d in R.detect(m15, j, _P, atr15)
               if d[0] == side and d[1].split()[0] in models and d[1].split()[0][2:] in allowed]
        if not got or not atr15[j]:
            return
        _, mname, _, mid, _, ext = got[0]
        s = -1 if side == "S" else 1
        entry = mid if ENTRY_15M == "limit" else b[4]     # 限價：15m 模型中軸；市價：這根 15m 收盤價
        stop = ext - s * self.rules["buf"] * atr15[j]
        if abs(entry - stop) < entry * self.min_stop_pct / 100:
            stop = entry - s * entry * self.min_stop_pct / 100
        if (s == -1 and (stop <= entry or o["tp"] >= entry)) or (s == 1 and (stop >= entry or o["tp"] <= entry)):
            return
        up, lo = self._q_levels()
        if not self.p3 and ((s == -1 and up and entry > up) or (s == 1 and lo and entry < lo)):
            key = f"上方關鍵位 {fmt_p(up)}" if s == -1 else f"下方關鍵位 {fmt_p(lo)}"
            await self._close_order("未進場失效", f"價格已越過 Q 姐{key}，不逆著她的關鍵位做")
            return
        risk = abs(entry - stop)
        o.update(entry=entry, stop=stop, target_r=abs(o["tp"] - entry) / risk, model15=mname, stage="signal",
                 how=f"15m 確認（{mname}）", placed=now, **self.size(entry, stop))
        lev = max_safe_leverage(entry, stop)
        if ENTRY_15M == "limit":
            o["expiry"] = now + LIMIT_HOURS * H
            self._save()
            await self._follow(o,
                               f"📍 {self._head(o)} 15 分鐘確認（{mname.split(' ', 1)[-1]}）→ 掛限價\n"
                               f"限價 {fmt_p(entry)}\n"
                               f"SL {fmt_p(stop)}\n"
                               f"TP {fmt_p(o['tp'])}\n"
                               f"最高槓桿 {lev}x（逐倉，超過可能在 SL 前爆倉）\n"
                               f"限價單有效到 {fmt_t(o['expiry'])}")
        elif o.get("exit_mode") == "runner":
            o.update(status="ACTIVE", filled=now)
            self._save()
            cross = "站上" if s == -1 else "跌破"
            await self._follow(o,
                               f"📍 {self._head(o)} 15 分鐘確認（{mname.split(' ', 1)[-1]}）→ 現在市價進場\n"
                               f"參考價 {fmt_p(entry)}\n"
                               f"SL {fmt_p(stop)}\n"
                               f"TP1 {fmt_p(o['tp'])}（平一半，建議掛限價單）\n"
                               f"TP1 到了：SL 移到成本 {fmt_p(entry)}，剩下一半等 1H 收盤{cross} EMA7 才平\n"
                               f"倉位：打到 SL 虧帳戶 {self.risk_pct:g}%（名目約帳戶 {o['notional_pct']:.0f}%，"
                               f"{o['leverage']}x 保證金約 {o['margin_pct']:.1f}%）\n"
                               f"最高槓桿 {lev}x（逐倉，超過可能在 SL 前爆倉）\n"
                               f"最晚持有到 {fmt_t(now + o.get('hold_h', HOLD_HOURS) * H)}" + self._dstop_note())
        else:
            o.update(status="ACTIVE", filled=now)
            self._save()
            await self._follow(o,
                               f"📍 {self._head(o)} 15 分鐘確認（{mname.split(' ', 1)[-1]}）→ 現在市價進場\n"
                               f"參考價 {fmt_p(entry)}\n"
                               f"SL {fmt_p(stop)}\n"
                               f"TP {fmt_p(o['tp'])}\n"
                               f"最高槓桿 {lev}x（逐倉，超過可能在 SL 前爆倉）\n"
                               f"最晚持有到 {fmt_t(now + HOLD_HOURS * H)}")
        self._save()

    async def _close_order(self, outcome, detail, exit_price=None, note=""):
        o = self.order
        if not o:
            return
        now = self.now()
        o["outcome"], o["closed"] = outcome, now
        if o.get("stage") in ("watch", "armed"):          # 預告階段結束：還沒進場
            self.history.append(o)
            self.order = None
            self._save()
            why = {"先到了止盈": "沒進場就先到 TP", "取消線": "超過取消線", "都沒等到": "到期沒等到 15 分鐘確認",
                   "日報方向": "日報方向改變", "沒有可做的方向": "日報方向改變", "EMA": "EMA 排列不符",
                   "Q 姐上方關鍵位": "已越過 Q 姐上方關鍵位", "Q 姐下方關鍵位": "已跌破 Q 姐下方關鍵位",
                   "單日虧損上限": "今天已達單日虧損上限"}
            reason = next((v for k, v in why.items() if k in detail), detail)
            await self._follow(o, f"⚪ {self._head(o)} 預告取消（{reason}），這筆不做")
            return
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
            label = {"已止損 SL": "止損 SL", "已止盈 TP": "止盈 TP", "到期平倉": "到期平倉"}.get(outcome, outcome)
            text = (f"{icon} {self._head(o)} {label} @ {fmt_p(o['exit_price'])}\n"
                    f"{o['r']:+.2f}R（帳戶約 {o['pnl_pct']:+.2f}%）" + (f"\n{note}" if note else ""))
        else:
            why = {"沒成交前價格先到了止盈": "沒進場就先到 TP", "沒等到 15 分鐘確認就先到了止盈": "沒進場就先到 TP", "掛到": "到期沒成交", "日報方向": "日報方向改變",
                   "沒有可做的方向": "日報方向改變", "一小時內沒成交": "沒成交"}
            reason = next((v for k, v in why.items() if k in detail), detail)
            text = f"{icon} {self._head(o)} 失效（{reason}），有掛單請撤掉"
        await self._follow(o, text)
        if "r" in o:
            await self._after_leg(now)

    # ── BTC 新規則：TP1 平一半、剩下一半跟著跑、單日停手 ──
    async def _take_tp1(self, t):
        """到 TP 先平一半（記一筆已實現），SL 移到成本；剩下一半由 _check_runner / _tick 決定何時出場"""
        o = self.order
        risk = abs(o["entry"] - o["stop"])
        fee_r = FEE_PCT / 100 * o["entry"] / risk
        r1 = TP1_FRACTION * abs(o["tp"] - o["entry"]) / risk - TP1_FRACTION * fee_r
        o.update(tp1_done=True, tp1_t=t, risk0=risk, stop0=o["stop"], stop=o["entry"],
                 legs=[dict(t=t, frac=TP1_FRACTION, px=o["tp"], kind="TP1", r=r1)],
                 m1_ck=max(o.get("m1_ck", 0), int(t) // 60 * 60))   # 1 分鐘補查不再回頭看 TP1 之前的 K（SL 已移到成本）
        self._save()
        cross = "站上" if o["side"] == "S" else "跌破"
        await self._follow(o, f"🎯 {self._head(o)} TP1 @ {fmt_p(o['tp'])}：先平一半（{r1:+.2f}R）\n"
                              f"剩下一半 SL 移到成本 {fmt_p(o['entry'])}，等 1H 收盤{cross} EMA7 才平")
        await self._after_leg(t)

    async def _check_runner(self, now):
        """1H 收盤：剩下一半的單，收盤價反向穿過 1H EMA7 就平倉（空單收在 EMA7 上方、多單收在 EMA7 下方）"""
        o = self.order
        if not o or o["status"] != "ACTIVE" or not o.get("tp1_done"):
            return
        h1 = await self._fetch_bars("1h", 300)
        if len(h1) < 50:
            return
        closes = [b[4] for b in h1]
        e7, c = ema_last(closes, 7), closes[-1]
        short = o["side"] == "S"
        if (short and c > e7) or (not short and c < e7):
            await self._close_runner("EMA7 出場", exit_price=c,
                                     note=f"1H 收盤 {fmt_p(c)} {'站上' if short else '跌破'} EMA7 {fmt_p(e7)}")

    async def _close_runner(self, outcome, exit_price, note=""):
        """剩下一半出場：合計兩段的 R（手續費照整筆算一次，兩段各攤一半）"""
        o = self.order
        if not o:
            return
        now = self.now()
        sgn = -1 if o["side"] == "S" else 1
        risk = o.get("risk0") or abs(o["entry"] - o["stop"])
        fee_r = FEE_PCT / 100 * o["entry"] / risk
        legs = o.setdefault("legs", [])
        frac = 1 - sum(x["frac"] for x in legs)
        r2 = frac * sgn * (exit_price - o["entry"]) / risk - frac * fee_r
        legs.append(dict(t=now, frac=frac, px=exit_price, kind=outcome, r=r2))
        o["r"] = sum(x["r"] for x in legs)
        o["pnl_pct"] = o["r"] * self.risk_pct
        o.update(outcome=outcome, closed=now, exit_price=exit_price)
        self.history.append(o)
        self.order = None
        self._save()
        icon = {"EMA7 出場": "🏁", "保本出場": "⚪", "到期平倉": "⏱"}.get(outcome, "🏁")
        label = {"EMA7 出場": "剩下一半 1H 收破 EMA7，現價平倉", "保本出場": "剩下一半回到成本出場",
                 "到期平倉": f"持有滿 {o.get('hold_h', HOLD_HOURS)} 小時，剩下一半現價平倉"}.get(outcome, outcome)
        await self._follow(o, f"{icon} {self._head(o)} {label} @ {fmt_p(exit_price)}\n"
                              f"這筆合計 {o['r']:+.2f}R（帳戶約 {o['pnl_pct']:+.2f}%）" + (f"\n{note}" if note else ""))
        await self._after_leg(now)

    def _realized_today(self, now):
        """美西當天已實現損益（佔帳戶 %）：分段出場的每一段在它發生的時間算"""
        day, tot = pt_day(now), 0.0
        for o in self.history[-300:] + ([self.order] if self.order else []):
            if o.get("legs"):
                tot += sum(x["r"] * self.risk_pct for x in o["legs"] if pt_day(x["t"]) == day)
            elif "pnl_pct" in o and o.get("closed") and pt_day(o["closed"]) == day:
                tot += o["pnl_pct"]
        return tot

    def _daily_stop_active(self, now):
        return bool(self.daily_loss_limit_pct) and self._realized_today(now) <= -self.daily_loss_limit_pct + 1e-9

    def _dstop_note(self):
        """單日虧損到上限但設定成照發訊號時，預告／進場卡多加一行提醒"""
        if self.daily_stop_blocks or not self._daily_stop_active(self.now()):
            return ""
        return f"\n⚠️ 今天已虧 {self._realized_today(self.now()):+.2f}%（超過單日上限 {self.daily_loss_limit_pct:g}%），照原規則應停手"

    async def _after_leg(self, t):
        """有一段已實現後：當天虧損到上限 → 通知一次，當天不再開新單（在場內的單照原本 SL／TP）"""
        if not self.daily_loss_limit_pct:
            return
        now = self.now()
        day = pt_day(now)
        if self._daily_stop_active(now) and self.last_dstop_day != day:
            self.last_dstop_day = day
            self._save()
            if self.daily_stop_blocks:
                text = (f"🧯 {self._coin()} 今天已實現虧損 {self._realized_today(now):+.2f}%（美西 {day[5:].replace('-', '/')}），"
                        f"今天不再開新單；在場內的單照原本 SL／TP")
            else:
                text = (f"🧯 {self._coin()} 今天已實現虧損 {self._realized_today(now):+.2f}%（美西 {day[5:].replace('-', '/')}），"
                        f"已達單日上限 {self.daily_loss_limit_pct:g}%；訊號照發，照原規則今天應該停手，請自己斟酌")
            await self._send(text)
            await self._group(text)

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
            body = (f"{len(done)} 筆、勝率 {sum(1 for r in rs if r > 0) / len(rs) * 100:.0f}%、{sum(rs):+.2f}R"
                    f"（帳戶約 {sum(o['pnl_pct'] for o in done):+.1f}%）")
        else:
            body = "這週沒有成交"
        await self._send(f"📊 {self._coin()} 週報：{body}｜Q 姐日報：{self._dir_short()}")
