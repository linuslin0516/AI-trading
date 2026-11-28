"""
分身交易員（Persona Trader）

把分析師學習資料蒸餾成的 playbook（personas/<name>.md）當作交易員的「腦」，
根據 BTC / ETH 的即時價格與多週期 K 線自主決策，走既有的 Paper Trader 執行。

觸發時機（任一成立就讓分身看一次盤）：
  1. 固定間隔（預設 15 分鐘）
  2. 即時價格自上次看盤後波動超過門檻（預設 0.6%）
  3. 即時價格穿越分身上次自己標記的關注價位（watch_levels）

LLM 只負責「判斷」，倉位 / 槓桿 / 風報比 / 每日風控等硬限制由程式把關。
"""

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone

import aiohttp
import anthropic
from modules.persona_indicators import HISTORY_BARS, TIMEFRAME_PLAN, timeframe_block

logger = logging.getLogger(__name__)

FUTURES_URL = "https://fapi.binance.com"

# (interval, 根數)：日線看大方向，4h/1h 看結構，15m 找進場
TIMEFRAMES = [("1d", 30), ("4h", 42), ("1h", 48), ("15m", 32)]

SYSTEM_WRAPPER = """你是一位加密貨幣合約交易員，你的交易方法完全來自下面這份 playbook。
這份 playbook 是從分析師「{persona_name}」的學習資料蒸餾而來，是你唯一的方法論來源。

工作方式：
- 你只交易 BTCUSDT 與 ETHUSDT 永續合約，目前是模擬盤（paper trading）。
- 每次會收到即時價格、多週期 K 線與指標、目前持倉與掛單、帳戶狀態，以及你前幾次看盤留下的筆記。
- 嚴格按 playbook 的進場條件、止損邏輯、倉位與槓桿習慣來判斷。playbook 沒有涵蓋的情境就不做（HOLD），不要自創方法。
- 沒有符合 playbook 的機會時，HOLD 是正確答案。大多數看盤的結果都應該是 HOLD。
- 每個開倉決策都要在 playbook_rules 指出依據的是 playbook 的哪幾條規則。
- K 線資料中最後一根是尚未收盤的 K 線，判斷型態時以已收盤的為準。

只輸出一個 JSON 物件，不要有任何其他文字，格式如下：
{{
  "market_view": "用這位分析師的視角，兩三句話描述目前 BTC / ETH 的位置與你在等什麼",
  "decisions": [
    {{
      "symbol": "BTCUSDT" | "ETHUSDT",
      "action": "LONG" | "SHORT" | "CLOSE" | "ADJUST" | "CANCEL_PENDING" | "HOLD",
      "trade_id": 針對既有持倉或掛單操作時填它的 id（CLOSE / ADJUST / CANCEL_PENDING 必填）,
      "entry": {{"price": 進場價, "strategy": "LIMIT" | "MARKET"}},
      "stop_loss": 止損價,
      "take_profit": [目標一, 目標二],
      "leverage": 槓桿倍數,
      "position_size": 佔帳戶的保證金百分比,
      "confidence": 0-100,
      "reasoning": "為什麼現在做這個動作",
      "playbook_rules": ["依據的 playbook 規則"]
    }}
  ],
  "watch_levels": {{"BTCUSDT": [你想在價格到達時再被叫醒看盤的價位], "ETHUSDT": []}},
  "note_to_self": "留給下一次看盤的自己：目前的劇本、在等的條件、已失效的想法"
}}

欄位規則：
- LONG / SHORT 需要 entry、stop_loss、take_profit、leverage、position_size。
- ADJUST 只填要改的 stop_loss 和（或）take_profit。
- HOLD 的幣種可以省略不列。
- 同一幣種已有持倉或掛單時不能再開新倉；想換方向要先 CLOSE 或 CANCEL_PENDING，下次看盤再開。

=== PLAYBOOK 開始 ===
{playbook}
=== PLAYBOOK 結束 ==="""


def _ema(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    k = 2 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = v * k + ema * (1 - k)
    return ema


def _rsi(closes: list[float], period: int = 14) -> float | None:
    if len(closes) <= period:
        return None
    gains, losses = [], []
    for prev, cur in zip(closes, closes[1:]):
        diff = cur - prev
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for g, l in zip(gains[period:], losses[period:]):
        avg_gain = (avg_gain * (period - 1) + g) / period
        avg_loss = (avg_loss * (period - 1) + l) / period
    if avg_loss == 0:
        return 100.0
    return 100 - 100 / (1 + avg_gain / avg_loss)


def _atr(rows: list[list[float]], period: int = 14) -> float | None:
    """rows: [open, high, low, close, volume]"""
    if len(rows) <= period:
        return None
    trs = []
    for prev, cur in zip(rows, rows[1:]):
        trs.append(max(cur[1] - cur[2], abs(cur[1] - prev[3]), abs(cur[2] - prev[3])))
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr


def _round(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits)


def _extract_json(text: str) -> dict:
    """從模型輸出取出 JSON 物件（容忍 ```json 包裹與前後雜訊）"""
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object in model output")
    return json.loads(text[start:end + 1])


class PersonaTrader:
    SYSTEM_TEMPLATE = SYSTEM_WRAPPER

    def __init__(self, config: dict, db, trader, price_feed, telegram, execute_trade):
        """
        execute_trade: async (decision, analyst_names, messages) -> None
                       （main.TradingBot._execute_trade，沿用既有下單 + 通知流程）
        """
        self.config = config
        self.cfg = config.get("persona_trader", {})
        self.trading_cfg = config.get("trading", {})
        self.db = db
        self.trader = trader
        self.price_feed = price_feed
        self.telegram = telegram
        self._execute_trade = execute_trade

        self.persona_name = self.cfg.get("name", "所長")
        self.persona_file = self.cfg.get("persona_file", "personas/suozhang.md")
        self.symbols = self._pick_symbols(self.cfg.get("symbols", ["BTCUSDT", "ETHUSDT"]))

        self.interval = self.cfg.get("interval_seconds", 900)
        self.min_gap = self.cfg.get("min_gap_seconds", 180)
        self.move_trigger_pct = self.cfg.get("move_trigger_pct", 0.6)

        self.max_leverage = self.cfg.get("max_leverage", 25)
        self.max_position_size = self.cfg.get("max_position_size", 10.0)
        self.min_confidence = self.cfg.get("min_confidence", 65)
        self.min_rr = self.cfg.get("min_risk_reward", 1.5)
        self.max_limit_distance_pct = self.cfg.get("max_limit_distance_pct", 5.0)

        self.model = self.cfg.get("model", "claude-opus-5-5")
        self.max_tokens = self.cfg.get("max_tokens", 8000)
        self.client = anthropic.Anthropic(
            api_key=config["claude"]["api_key"], timeout=300.0, max_retries=2,
        )

        self._system_prompt: str | None = None
        self._last_eval_at = 0.0
        self._last_eval_price: dict[str, float] = {}
        self._prev_price: dict[str, float] = {}
        self._watch_levels: dict[str, list[float]] = {}
        self._notes: list[str] = []

    def _pick_symbols(self, symbols: list[str]) -> list[str]:
        """會實際下單，所以只留交易設定允許的幣種"""
        allowed = self.trading_cfg.get("allowed_symbols", ["BTCUSDT", "ETHUSDT"])
        return [s for s in symbols if s in allowed]

    async def _tick(self):
        """每輪迴圈都會呼叫（約 2 秒一次），給子類別追蹤即時價格用"""

    def _state_payload(self) -> dict:
        return {"account": self._account_state()}

    # ── 啟動 ──

    def load_persona(self) -> bool:
        if not os.path.exists(self.persona_file):
            logger.warning(
                "Persona trader disabled: %s not found — run scripts/distill_persona.py first",
                self.persona_file,
            )
            return False
        with open(self.persona_file, "r", encoding="utf-8") as f:
            playbook = f.read().strip()
        if len(playbook) < 500:
            logger.warning("Persona trader disabled: %s is too short to be a playbook",
                           self.persona_file)
            return False
        self._system_prompt = self.SYSTEM_TEMPLATE.format(
            persona_name=self.persona_name, playbook=playbook,
            symbols="、".join(self.symbols),
        )
        logger.info("Persona '%s' loaded from %s (%d chars)",
                    self.persona_name, self.persona_file, len(playbook))
        return True

    async def run(self):
        if not self.load_persona():
            return
        logger.info(
            "Persona trader started (%s, model=%s, interval=%ds, move_trigger=%.2f%%)",
            self.persona_name, self.model, self.interval, self.move_trigger_pct,
        )
        await asyncio.sleep(10)  # 等 WebSocket 收到第一筆價格

        while True:
            try:
                await self._tick()
                reason = self._check_trigger()
                if reason:
                    await self._evaluate(reason)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Persona trader loop error")
                self._last_eval_at = time.time()  # 出錯也要等 min_gap，避免連續重試燒 API
            await asyncio.sleep(2)

    # ── 觸發判斷（純即時價格，不呼叫 API） ──

    def _check_trigger(self) -> str | None:
        now = time.time()
        prices = {}
        for symbol in self.symbols:
            price = self.price_feed.get_price(symbol)
            if price is None or self.price_feed.get_price_age(symbol) > 30:
                continue  # 這個標的沒有新鮮價格（或交易所沒有這個合約）就先跳過
            prices[symbol] = price
        if not prices:
            return None

        reason = None
        since = now - self._last_eval_at
        if since >= self.interval:
            reason = "定時看盤"
        elif since >= self.min_gap:
            for symbol, price in prices.items():
                base = self._last_eval_price.get(symbol)
                if base and abs(price - base) / base * 100 >= self.move_trigger_pct:
                    reason = f"{symbol} 自上次看盤波動 {(price - base) / base * 100:+.2f}%"
                    break
                prev = self._prev_price.get(symbol)
                for level in self._watch_levels.get(symbol, []):
                    if prev and (prev - level) * (price - level) <= 0 and prev != price:
                        reason = f"{symbol} 觸及關注價位 {level}"
                        break
                if reason:
                    break

        self._prev_price = prices
        return reason

    # ── 市場快照 ──

    async def _fetch_json(self, session: aiohttp.ClientSession, path: str, params: dict):
        async with session.get(f"{FUTURES_URL}{path}", params=params,
                               timeout=aiohttp.ClientTimeout(total=15)) as r:
            r.raise_for_status()
            return await r.json()

    async def _build_snapshot(self) -> dict:
        snapshot = {}
        async with aiohttp.ClientSession() as session:
            for symbol in self.symbols:
                price = self.price_feed.get_price(symbol)
                if price is None or self.price_feed.get_price_age(symbol) > 30:
                    continue
                try:
                    snapshot[symbol] = await self._symbol_snapshot(session, symbol, price)
                except Exception as e:
                    logger.warning("Persona snapshot failed for %s: %s", symbol, e)
        return snapshot

    async def _symbol_snapshot(self, session: aiohttp.ClientSession, symbol: str,
                               price: float) -> dict:
        if True:
            if True:
                digits = 1 if symbol.startswith("BTC") else 2
                tfs = {}
                for interval, n_candles, n_series in TIMEFRAME_PLAN:
                    raw = await self._fetch_json(
                        session, "/fapi/v1/klines",
                        {"symbol": symbol, "interval": interval, "limit": HISTORY_BARS},
                    )
                    candles = [[k[0], float(k[1]), float(k[2]), float(k[3]), float(k[4]),
                                float(k[5])] for k in raw]
                    tfs[interval] = timeframe_block(candles, digits, n_candles, n_series)
                premium = await self._fetch_json(
                    session, "/fapi/v1/premiumIndex", {"symbol": symbol})
                ticker = await self._fetch_json(
                    session, "/fapi/v1/ticker/24hr", {"symbol": symbol})
                return {
                    "price": price,
                    "change_24h_pct": float(ticker["priceChangePercent"]),
                    "high_24h": float(ticker["highPrice"]),
                    "low_24h": float(ticker["lowPrice"]),
                    "funding_rate_pct": round(float(premium["lastFundingRate"]) * 100, 4),
                    "timeframes": tfs,
                }

    def _account_state(self) -> dict:
        def brief(t):
            tp = t.take_profit
            if isinstance(tp, str):
                try:
                    tp = json.loads(tp)
                except ValueError:
                    pass
            price = self.price_feed.get_price(t.symbol)
            pnl = None
            if price and t.entry_price and t.status != "PENDING":
                sign = 1 if t.direction == "LONG" else -1
                pnl = round((price - t.entry_price) / t.entry_price * 100
                            * sign * (t.leverage or 1), 2)
            return {
                "trade_id": t.id, "symbol": t.symbol, "direction": t.direction,
                "status": t.status, "entry_price": t.entry_price,
                "stop_loss": t.stop_loss, "take_profit": tp,
                "leverage": t.leverage, "position_size_pct": t.position_size,
                "unrealized_pnl_pct_on_margin": pnl,
                "opened_at_utc": t.timestamp.strftime("%m-%d %H:%M") if t.timestamp else None,
            }

        return {
            "balance_usdt": round(self.trader._get_virtual_balance(), 2),
            "open_positions": [brief(t) for t in self.db.get_open_trades()],
            "pending_limit_orders": [brief(t) for t in self.db.get_pending_trades()],
            "today_realized_pnl_pct": round(self.db.get_today_pnl(), 2),
            "today_consecutive_losses": self.db.get_today_consecutive_losses(),
            "limits": {
                "max_leverage": self.max_leverage,
                "max_position_size_pct": self.max_position_size,
                "min_risk_reward": self.min_rr,
                "min_confidence": self.min_confidence,
            },
        }

    # ── 看盤 ──

    async def _evaluate(self, reason: str):
        self._last_eval_at = time.time()
        logger.info("Persona eval triggered: %s", reason)

        snapshot = await self._build_snapshot()
        if not snapshot:
            logger.warning("Persona eval skipped: no market data")
            return
        self._last_eval_price = {s: snapshot[s]["price"] for s in snapshot}

        payload = {
            "now_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
            "trigger": reason,
            **self._state_payload(),
            "your_recent_notes": self._notes[-5:],
            "market": snapshot,
        }
        user_text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)

        result = await asyncio.to_thread(self._call_model, user_text)
        if result is None:
            return

        logger.info("Persona view: %s", result.get("market_view", ""))

        levels = result.get("watch_levels") or {}
        self._watch_levels = {
            s: [float(x) for x in (levels.get(s) or [])[:6]
                if isinstance(x, (int, float))]
            for s in self.symbols
        }
        note = result.get("note_to_self")
        if note:
            stamp = datetime.now(timezone.utc).strftime("%m-%d %H:%M")
            self._notes = (self._notes + [f"[{stamp} UTC] {note}"])[-5:]

        for d in result.get("decisions") or []:
            try:
                await self._handle_decision(d)
            except Exception:
                logger.exception("Persona decision handling error: %s", d)

    def _call_model(self, user_text: str) -> dict | None:
        try:
            # 串流避免長回應撞 HTTP timeout；playbook 放 system 並快取（每次看盤內容不變）
            with self.client.messages.stream(
                model=self.model,
                max_tokens=self.max_tokens,
                system=[{
                    "type": "text",
                    "text": self._system_prompt,
                    "cache_control": {"type": "ephemeral", "ttl": "1h"},
                }],
                messages=[{"role": "user", "content": user_text}],
            ) as stream:
                response = stream.get_final_message()
        except anthropic.RateLimitError as e:
            logger.warning("Persona model rate limited: %s", e)
            return None
        except anthropic.APIStatusError as e:
            logger.error("Persona model API error %s: %s", e.status_code, e.message)
            return None
        except anthropic.APIConnectionError as e:
            logger.error("Persona model connection error: %s", e)
            return None

        if response.stop_reason in ("refusal", "max_tokens"):
            logger.error("Persona model stopped early: %s", response.stop_reason)
            return None

        text = "".join(b.text for b in response.content if b.type == "text")
        try:
            return _extract_json(text)
        except ValueError as e:
            logger.error("Persona model output not JSON (%s): %s", e, text[:300])
            return None

    # ── 決策處理 ──

    async def _handle_decision(self, d: dict):
        action = (d.get("action") or "HOLD").upper()
        symbol = d.get("symbol")
        if action == "HOLD" or symbol not in self.symbols:
            return

        if action in ("CLOSE", "ADJUST", "CANCEL_PENDING"):
            await self._manage_existing(action, symbol, d)
            return

        if action not in ("LONG", "SHORT"):
            return

        decision, reject = self._validate_entry(action, symbol, d)
        if reject:
            logger.info("Persona %s %s rejected: %s", action, symbol, reject)
            d["reasoning"] = {"analyst_consensus": str(d.get("reasoning", ""))}
            self.db.save_ai_decision(d, outcome="REJECTED",
                                     analyst_names=[self._tag], cancel_reason=reject)
            return

        countdown = self.trading_cfg.get("confirmation_delay", 15)
        result = await self.telegram.send_signal(decision, countdown=countdown)
        if result.get("cancelled"):
            logger.info("Persona trade cancelled by user")
            self.db.save_ai_decision(decision, outcome="CANCELLED",
                                     analyst_names=[self._tag], cancel_reason="user")
            return

        await self._execute_trade(decision, analyst_names=[self._tag], messages=[])

    @property
    def _tag(self) -> str:
        return f"{self.persona_name}分身"

    def _validate_entry(self, action: str, symbol: str, d: dict) -> tuple[dict | None, str]:
        """硬風控：任何一條不過就不下單。回傳 (decision, reject_reason)"""
        try:
            entry = d.get("entry") or {}
            strategy = "MARKET" if entry.get("strategy") == "MARKET" else "LIMIT"
            stop_loss = float(d["stop_loss"])
            take_profit = [float(x) for x in (d.get("take_profit") or [])][:3]
            leverage = int(d.get("leverage") or 0)
            position_size = float(d.get("position_size") or 0)
            confidence = float(d.get("confidence") or 0)
            entry_price = None if strategy == "MARKET" else float(entry["price"])
        except (KeyError, TypeError, ValueError) as e:
            return None, f"欄位不完整或格式錯誤: {e}"

        current = self.price_feed.get_price(symbol)
        if current is None:
            return None, "沒有即時價格"
        if entry_price is None:
            entry_price = current

        if not take_profit:
            return None, "沒有止盈目標"
        if confidence < self.min_confidence:
            return None, f"信心 {confidence:.0f} 低於門檻 {self.min_confidence}"

        # 帳戶級風控（沿用 trading 設定）
        if self.db.get_today_pnl() <= -abs(self.trading_cfg.get("max_daily_loss", 20.0)):
            return None, "已達每日最大虧損"
        if (self.db.get_today_consecutive_losses()
                >= self.trading_cfg.get("max_consecutive_losses", 3)):
            return None, "今日連續虧損次數已達上限"
        today = [t for t in self.db.get_today_trades() if t.outcome != "CANCELLED"]
        if len(today) >= self.trading_cfg.get("max_daily_trades", 20):
            return None, "今日交易次數已達上限"

        active = self.db.get_open_trades() + self.db.get_pending_trades()
        if any(t.symbol == symbol for t in active):
            return None, f"{symbol} 已有持倉或掛單"
        if len(active) >= self.trading_cfg.get("max_positions", 4):
            return None, "持倉數已達上限"

        # 價位方向
        sign = 1 if action == "LONG" else -1
        if (entry_price - stop_loss) * sign <= 0:
            return None, "止損在進場價的錯誤一側"
        if any((tp - entry_price) * sign <= 0 for tp in take_profit):
            return None, "止盈在進場價的錯誤一側"
        if strategy == "LIMIT":
            if (current - entry_price) * sign < 0:
                # 掛單價比現價差（多單掛在現價上方）會立刻成交，等同市價單
                strategy, entry_price = "MARKET", current
                if (entry_price - stop_loss) * sign <= 0:
                    return None, "現價已穿過止損"
            elif abs(current - entry_price) / current * 100 > self.max_limit_distance_pct:
                return None, f"掛單價離現價超過 {self.max_limit_distance_pct}%"

        risk = abs(entry_price - stop_loss)
        rr = abs(take_profit[0] - entry_price) / risk
        if rr < self.min_rr:
            return None, f"風報比 {rr:.2f} 低於 {self.min_rr}"

        # 槓桿 / 倉位：超過上限就壓到上限，而不是拒絕
        leverage = max(1, min(leverage or self.max_leverage, self.max_leverage))
        position_size = min(position_size, self.max_position_size)
        if position_size <= 0:
            return None, "倉位為 0"
        # 止損必須在強平之前（保留 20% 緩衝）
        sl_pct = risk / entry_price * 100
        if sl_pct * leverage >= 80:
            leverage = max(1, int(80 / sl_pct))

        rules = d.get("playbook_rules") or []
        decision = {
            "action": action,
            "symbol": symbol,
            "confidence": int(confidence),
            "leverage": leverage,
            "entry": {"price": entry_price, "strategy": strategy},
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "position_size": round(position_size, 1),
            "risk_reward": round(rr, 2),
            "reasoning": {
                "analyst_consensus": f"{self._tag}: {d.get('reasoning', '')}",
                "technical": "；".join(str(r) for r in rules) or "N/A",
                "sentiment": "N/A",
                "scanner_trigger": f"{self._tag}依即時行情自主判斷",
            },
            "risk_assessment": {
                "max_loss_pct": round(sl_pct * leverage * position_size / 100, 2),
            },
            "_scanner_triggered": True,
            "_persona": self.persona_name,
        }
        return decision, ""

    async def _manage_existing(self, action: str, symbol: str, d: dict):
        try:
            trade_id = int(d.get("trade_id"))
        except (TypeError, ValueError):
            logger.info("Persona %s %s ignored: missing trade_id", action, symbol)
            return
        trade = self.db.get_trade(trade_id)
        if not trade or trade.symbol != symbol or trade.status == "CLOSED":
            logger.info("Persona %s ignored: trade #%s not active on %s",
                        action, trade_id, symbol)
            return
        why = d.get("reasoning", "")

        if action == "CANCEL_PENDING":
            if trade.status == "PENDING" and self.trader.cancel_pending_order(trade_id):
                await self.telegram._safe_send(
                    f"🗑️ {self._tag} 撤掉掛單 #{trade_id} {trade.direction} {symbol} "
                    f"@ {trade.entry_price}\n理由: {why}")
            return

        if trade.status == "PENDING":
            return  # 尚未成交的掛單只能撤，不能平或調

        if action == "CLOSE":
            result = self.trader.close_trade(trade_id)
            if result.get("success"):
                await self.telegram._safe_send(f"🧠 {self._tag} 主動平倉 #{trade_id}\n理由: {why}")
                await self.telegram.send_exit_notification(trade, result, review=None)
            else:
                logger.error("Persona close failed #%d: %s", trade_id, result.get("error"))
            return

        # ADJUST：止損只能往有利方向移，不讓虧損擴大
        sign = 1 if trade.direction == "LONG" else -1
        new_sl = d.get("stop_loss")
        new_tp = d.get("take_profit") or None
        current = self.price_feed.get_price(symbol)
        if new_sl is not None:
            new_sl = float(new_sl)
            if (new_sl - trade.stop_loss) * sign <= 0:
                new_sl = None  # 放寬止損一律忽略
            elif current and (current - new_sl) * sign <= 0:
                new_sl = None  # 新止損已被現價穿過
        if new_tp:
            new_tp = [float(x) for x in new_tp][:3]
            if any((tp - trade.entry_price) * sign <= 0 for tp in new_tp):
                new_tp = None
        if new_sl is None and not new_tp:
            return
        result = self.trader.adjust_trade(trade_id, new_stop_loss=new_sl,
                                          new_take_profit=new_tp)
        if result.get("success") and result.get("changes"):
            await self.telegram._safe_send(
                f"🔧 {self._tag} 調整 #{trade_id} {trade.direction} {symbol}\n"
                + "\n".join(result["changes"]) + f"\n理由: {why}")
