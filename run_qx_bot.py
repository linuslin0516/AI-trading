"""
只跑「Q 姐日報 × 所長位置」固定規則訊號機器人（不連 Discord、不用 Claude API）。

Railway：設環境變數 BOT_MODE=qx_only，main.py 會改跑這裡；或直接 `python run_qx_bot.py`。
需要的環境變數：TELEGRAM_BOT_TOKEN、TELEGRAM_CHAT_ID、QX_FEED_TOKEN（只讀 qxdataminer/daily-feed 的 PAT）。
2026-12-25 起：每天台北 09:35 私訊問方向（按鈕），也收 /long /short /notrade /auto /bias 指令（BiasControl）。
"""

import asyncio
import json
import logging
import os
import sys
import time
from collections import deque
from datetime import datetime, timedelta, timezone

import aiohttp
import httpx
from dotenv import load_dotenv

from modules.manual_bias import CHOICES, ManualBias
from modules.qx_rule_bot import QxRuleBot, ema_aligned

logger = logging.getLogger("qx_only")

# 價格與 K 線來源：用 Bitget USDT 合約（Linus 在 Bitget 下單）；連不上才退到幣安合約、幣安公開現貨
PRICE_URLS = ["https://api.bitget.com/api/v2/mix/market/ticker",
              "https://fapi.binance.com/fapi/v1/ticker/price",
              "https://data-api.binance.vision/api/v3/ticker/price"]
KLINE_URLS = ["https://api.bitget.com/api/v2/mix/market/candles",
              "https://fapi.binance.com/fapi/v1/klines",
              "https://data-api.binance.vision/api/v3/klines"]


BITGET_WS = "wss://ws.bitget.com/v2/ws/public"


class PollingPriceFeed:
    """最新價：Bitget 合約 WebSocket 逐筆成交（每一筆成交都收，毫秒級），加上每 5 秒 REST 補底。
    每個價格都記時間戳，機器人用 range_since() 拿某個時間點之後的最高／最低，快速影線也不會漏。"""

    KEEP_SEC = 900      # 價格歷史保留 15 分鐘

    def __init__(self, symbol):
        self.symbol = symbol
        self.price, self.at, self.source = None, 0.0, None
        self.hist = deque()     # (時間, 價格)
        self.ws_at = 0.0

    def get_price(self, symbol):
        return self.price

    def get_price_age(self, symbol):
        return time.time() - self.at if self.at else 1e9

    def _add(self, ts, px):
        self.hist.append((ts, px))
        while self.hist and self.hist[0][0] < time.time() - self.KEEP_SEC:
            self.hist.popleft()

    def range_since(self, t0):
        """t0（秒）之後所有成交的（最低, 最高）；沒有資料回 (None, None)"""
        ps = [p for t, p in self.hist if t >= t0]
        return (min(ps), max(ps)) if ps else (None, None)

    async def run_ws(self):
        """Bitget 公開 WebSocket 逐筆成交；斷線自動重連"""
        delay = 1
        while True:
            try:
                async with aiohttp.ClientSession() as s:
                    async with s.ws_connect(BITGET_WS, heartbeat=None, timeout=20) as ws:
                        await ws.send_str(json.dumps({"op": "subscribe", "args": [
                            {"instType": "USDT-FUTURES", "channel": "trade", "instId": self.symbol}]}))
                        logger.info("price ws connected: %s", self.symbol)
                        delay, last_ping = 1, time.time()
                        while True:
                            if time.time() - last_ping >= 25:
                                await ws.send_str("ping")
                                last_ping = time.time()
                            msg = await ws.receive(timeout=40)
                            if msg.type != aiohttp.WSMsgType.TEXT:
                                raise RuntimeError(f"ws closed: {msg.type}")
                            self.ws_at = time.time()
                            if msg.data == "pong":
                                continue
                            d = json.loads(msg.data)
                            if d.get("action") != "update":      # snapshot 是訂閱前的舊成交，不用
                                continue
                            for tr in d.get("data") or []:
                                ts, px = int(tr["ts"]) / 1000, float(tr["price"])
                                self._add(ts, px)
                                if ts >= self.at:
                                    self.price, self.at = px, ts
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("price ws %s error: %s, reconnect in %ds", self.symbol, e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    async def run(self):
        asyncio.create_task(self.run_ws())
        last_primary_try = 0.0
        async with httpx.AsyncClient(timeout=10.0) as c:
            while True:
                urls = PRICE_URLS
                if self.source and self.source != PRICE_URLS[0] and time.time() - last_primary_try < 3600:
                    urls = [self.source]          # 主來源連不上時，一小時才重試一次
                elif self.source != PRICE_URLS[0]:
                    last_primary_try = time.time()
                for url in urls:
                    try:
                        if "bitget" in url:
                            r = await c.get(url, params={"symbol": self.symbol, "productType": "USDT-FUTURES"})
                            r.raise_for_status()
                            px = float(r.json()["data"][0]["lastPr"])
                        else:
                            r = await c.get(url, params={"symbol": self.symbol})
                            r.raise_for_status()
                            px = float(r.json()["price"])
                        now = time.time()
                        self._add(now, px)
                        if time.time() - self.ws_at > 30:   # WebSocket 沒在動時才用 REST 當最新價
                            self.price, self.at = px, now
                        if self.source != url:
                            self.source = url
                            logger.info("price source: %s", url)
                        break
                    except Exception as e:
                        logger.debug("price %s failed: %s", url, e)
                await asyncio.sleep(5)


class TelegramSender:
    """只負責發訊息（不 polling），不會跟其他用同一個 bot 的程式搶更新"""

    def __init__(self):
        self.token = os.getenv("TELEGRAM_BOT_TOKEN", "")
        self.chat_id = os.getenv("TELEGRAM_CHAT_ID", "")

    async def _safe_send(self, text, reply_to=None, chat_id=None):
        chat_id = chat_id or self.chat_id
        if not self.token or not chat_id:
            logger.warning("Telegram not configured; message not sent")
            return None
        body = {"chat_id": chat_id, "text": text[:4000]}
        if reply_to:
            body["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        try:
            async with httpx.AsyncClient(timeout=15.0) as c:
                r = await c.post(f"https://api.telegram.org/bot{self.token}/sendMessage", json=body)
                if r.status_code != 200:
                    logger.error("Telegram send failed: HTTP %s %s", r.status_code, r.text[:200])
                    return None
                return r.json().get("result", {}).get("message_id")
        except Exception as e:
            logger.error("Telegram send error: %s", e)
            return None

    async def api(self, method, body, timeout=15.0):
        """呼叫 Telegram Bot API，回 (HTTP 狀態碼, JSON)；沒設定權杖回 (None, None)"""
        if not self.token:
            return None, None
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.post(f"https://api.telegram.org/bot{self.token}/{method}", json=body)
            try:
                return r.status_code, r.json()
            except Exception:
                return r.status_code, None


TPE = timezone(timedelta(hours=8))
ASK_AT = (9, 35)       # 台北時間每天 09:35 問（Q 姐日報大約 09:00 發、機器人 09:30 抓到）


def tpe(ts):
    return datetime.fromtimestamp(ts, TPE).strftime("%m/%d %H:%M")


class BiasControl:
    """每天在私訊問你「看多／看空／今天不做」（按鈕），三個幣共用；也可以隨時打指令：
    /long 看多　/short 看空　/notrade 今天不做　/auto 取消手動、照原本規則　/bias 看現在的設定
    只收 TELEGRAM_CHAT_ID 這個聊天室的按鈕和指令。
    同一個 Telegram bot 只能有一支程式收訊息：如果偵測到別的程式也在收（HTTP 409），就停止收、私訊通知一次。"""

    def __init__(self, sender, bots, bias):
        self.sender, self.bots, self.bias = sender, bots, bias
        self.chat_id = str(sender.chat_id)
        self.offset = None

    def _status(self):
        d = self.bias.get()
        if d:
            return f"目前：{CHOICES[d]}（有效到台北 {tpe(self.bias.expires)}）"
        return "目前：沒有手動方向 → 照原本規則（4H 均線＋日報方向）"

    async def _market_lines(self):
        out = []
        for b in self.bots:
            try:
                h4 = await b._fetch_bars("4h", 1000)
                j = len(h4) - 1
                st = "空頭排列" if ema_aligned(h4, j, "bearish") else "多頭排列" if ema_aligned(h4, j, "bullish") else "糾結"
                out.append(f"{b._coin()}：4H {st}｜Q 姐 {b._dir_short()}")
            except Exception:
                out.append(f"{b._coin()}：（K 線暫時抓不到）")
        return out

    async def ask(self):
        text = (f"🧭 今天（台北 {datetime.now(TPE).strftime('%m/%d')}）看多還是看空？\n"
                + "\n".join(await self._market_lines()) + "\n"
                f"{self._status()}\n"
                "選了之後 24 小時內有效，三個幣一起套用：只做你選的方向，不看 4H 均線和日報方向。"
                "沒選就照原本規則。")
        kb = {"inline_keyboard": [[{"text": "📈 看多", "callback_data": "bias:bullish"},
                                   {"text": "📉 看空", "callback_data": "bias:bearish"},
                                   {"text": "⏸ 今天不做", "callback_data": "bias:none"}]]}
        await self.sender.api("sendMessage", {"chat_id": self.chat_id, "text": text, "reply_markup": kb})

    async def ask_loop(self):
        while True:
            try:
                now = datetime.now(TPE)
                day = now.strftime("%Y-%m-%d")
                if (now.hour, now.minute) >= ASK_AT and not self.bias.asked_on(day):
                    self.bias.mark_asked(day)
                    await self.ask()
            except Exception:
                logger.exception("bias ask failed")
            await asyncio.sleep(30)

    async def _apply(self, choice):
        if choice == "auto":
            self.bias.clear()
            msg = "🔄 已取消手動方向，照原本規則（4H 均線＋日報方向）"
        else:
            self.bias.set(choice)
            msg = f"✅ 已設定：{CHOICES[choice]}（三個幣，有效到台北 {tpe(self.bias.expires)}）"
            for b in self.bots:
                try:
                    await b.on_bias_change(choice)
                except Exception:
                    logger.exception("on_bias_change failed")
        logger.info("manual bias -> %s", choice)
        return msg

    async def _handle(self, u):
        cq = u.get("callback_query")
        if cq:
            chat = str(((cq.get("message") or {}).get("chat") or {}).get("id"))
            data = cq.get("data") or ""
            if chat != self.chat_id or not data.startswith("bias:"):
                await self.sender.api("answerCallbackQuery", {"callback_query_id": cq["id"], "text": "沒有權限"})
                return
            choice = data.split(":", 1)[1]
            if choice not in CHOICES:
                return
            msg = await self._apply(choice)
            await self.sender.api("answerCallbackQuery", {"callback_query_id": cq["id"], "text": msg[:190]})
            m = cq["message"]
            await self.sender.api("editMessageText", {"chat_id": self.chat_id, "message_id": m["message_id"],
                                                      "text": (m.get("text") or "") + f"\n\n{msg}"})
            return
        m = u.get("message") or {}
        if str((m.get("chat") or {}).get("id")) != self.chat_id:
            return
        cmd = (m.get("text") or "").strip().split("@")[0].lower()
        choice = {"/long": "bullish", "/short": "bearish", "/notrade": "none", "/auto": "auto"}.get(cmd)
        if choice:
            await self.sender._safe_send(await self._apply(choice))
        elif cmd == "/bias":
            await self.ask()

    async def poll_loop(self):
        conflicts = deque()
        while True:
            try:
                body = {"timeout": 50, "allowed_updates": ["callback_query", "message"]}
                if self.offset is not None:
                    body["offset"] = self.offset
                code, js = await self.sender.api("getUpdates", body, timeout=65.0)
                if code is None:
                    return                      # 沒設定 Telegram
                if code == 409:                 # 有別的程式也在收這個 bot 的訊息（或設了 webhook）
                    now = time.time()
                    conflicts.append(now)
                    while conflicts and now - conflicts[0] > 600:
                        conflicts.popleft()
                    if len(conflicts) >= 3:
                        logger.error("Telegram getUpdates conflict: another poller/webhook uses this bot; stop polling")
                        await self.sender._safe_send(
                            "⚠️ 收不到按鈕：有另一支程式也在收這個 Telegram bot 的訊息（可能是舊的 Discord／AI 跟單服務）。\n"
                            "把那個服務關掉後，重新部署這支就能用按鈕選方向。在那之前照原本規則跑。")
                        return
                    await asyncio.sleep(5)
                    continue
                for u in (js or {}).get("result", []):
                    self.offset = u["update_id"] + 1
                    try:
                        await self._handle(u)
                    except Exception:
                        logger.exception("handle update failed")
            except Exception as e:
                logger.warning("getUpdates error: %s", e)
                await asyncio.sleep(5)


async def run():
    import yaml
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        stream=sys.stdout)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    with open("config.yaml", encoding="utf-8") as f:
        config = yaml.safe_load(f)
    cfg = config.setdefault("qx_rule_bot", {})
    cfg["kline_urls"] = KLINE_URLS
    syms = cfg.get("symbols") or [{"symbol": cfg.get("symbol", "BTCUSDT"), "role": "主做"}]
    sender = TelegramSender()
    bias = ManualBias()
    bots = []
    for sc in syms:
        price = PollingPriceFeed(sc["symbol"])
        asyncio.create_task(price.run())
        for _ in range(30):            # 等第一筆價格
            if price.price is not None:
                break
            await asyncio.sleep(1)
        logger.info("starting QX rule bot %s, price %s from %s", sc["symbol"], price.price, price.source)
        bots.append(QxRuleBot(config, price, sender, sym_cfg=sc, bias=bias))
    ctl = BiasControl(sender, bots, bias)
    await asyncio.gather(*(b.run() for b in bots), ctl.ask_loop(), ctl.poll_loop())


def main():
    asyncio.run(run())


if __name__ == "__main__":
    main()
