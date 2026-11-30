"""
只跑「Q 姐日報 × 所長位置」固定規則訊號機器人（不連 Discord、不用 Claude API）。

Railway：設環境變數 BOT_MODE=qx_only，main.py 會改跑這裡；或直接 `python run_qx_bot.py`。
需要的環境變數：TELEGRAM_BOT_TOKEN、TELEGRAM_CHAT_ID、QX_FEED_TOKEN（只讀 qxdataminer/daily-feed 的 PAT）。
"""

import asyncio
import logging
import os
import sys
import time

import httpx
from dotenv import load_dotenv

from modules.qx_rule_bot import QxRuleBot

logger = logging.getLogger("qx_only")

# 價格與 K 線來源：用 Bitget USDT 合約（Linus 在 Bitget 下單）；連不上才退到幣安合約、幣安公開現貨
PRICE_URLS = ["https://api.bitget.com/api/v2/mix/market/ticker",
              "https://fapi.binance.com/fapi/v1/ticker/price",
              "https://data-api.binance.vision/api/v3/ticker/price"]
KLINE_URLS = ["https://api.bitget.com/api/v2/mix/market/candles",
              "https://fapi.binance.com/fapi/v1/klines",
              "https://data-api.binance.vision/api/v3/klines"]


class PollingPriceFeed:
    """每 5 秒用 REST 抓一次最新價（只需要一個標的，比 WebSocket 簡單、也不受地區 WS 限制）"""

    def __init__(self, symbol):
        self.symbol = symbol
        self.price, self.at, self.source = None, 0.0, None

    def get_price(self, symbol):
        return self.price

    def get_price_age(self, symbol):
        return time.time() - self.at if self.at else 1e9

    async def run(self):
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
                        self.price, self.at = px, time.time()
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
    bots = []
    for sc in syms:
        price = PollingPriceFeed(sc["symbol"])
        asyncio.create_task(price.run())
        for _ in range(30):            # 等第一筆價格
            if price.price is not None:
                break
            await asyncio.sleep(1)
        logger.info("starting QX rule bot %s, price %s from %s", sc["symbol"], price.price, price.source)
        bots.append(QxRuleBot(config, price, sender, sym_cfg=sc))
    await asyncio.gather(*(b.run() for b in bots))


def main():
    asyncio.run(run())


if __name__ == "__main__":
    main()
