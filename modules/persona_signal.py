"""
分身訊號員（Persona Signaler）

和 PersonaTrader 用同一份 playbook、同一套看盤觸發與行情快照，但只發訊號到 Telegram，不下單。
重點不是勝率，而是每一個訊號都要能對回分析師的教學：

  - 模型每次看盤都要對每個標的逐項走完 playbook 的開單檢查表，全部成立才出訊號
  - 訊號訊息附上「教學依據」（playbook 的哪一節哪一條 + 目前盤面上對應的證據）
  - 沒有附教學依據、或檢查表有未成立項目的訊號，程式直接丟掉

訊號發出後用即時價格追蹤：掛單觸發、到達各目標、止損，都會再發一則通知。
同一標的同時間只會有一個有效訊號。狀態存在 data/persona_signals.json，重啟不會遺失。
"""

import json
import logging
import os
from datetime import datetime, timezone

from modules.persona_trader import PersonaTrader
from utils.helpers import format_price

logger = logging.getLogger(__name__)

SIGNAL_WRAPPER = """你是一位交易訊號分析員，你的分析方法完全來自下面這份 playbook。
這份 playbook 是從分析師「{persona_name}」的全部教學影片蒸餾而來，是你唯一的方法論來源。

你的工作是替這些標的發出交易訊號：{symbols}（都是 Binance USDT 永續合約；PAXGUSDT 是黃金）。
你只發訊號，不下單、不管帳戶。訊號的勝率不是評分標準，評分標準只有一個：
訊號是否完整、忠實地套用了 {persona_name} 的教學。

工作方式：
- 每次會收到各標的的即時價格、1w / 3d / 1d / 4h / 1h / 15m / 5m 的 K 線、目前仍有效的訊號，以及你前幾次看盤留下的筆記。
  你看不到圖，只有數字。每個週期附有照課程參數算好的指標：indicators_on_closed 是最新一根已收盤 K 線的值
  （EMA 7/12/14/30/60/144/169/576/676、MA 5/10/30/60、BOLL(21,2)、鱷魚、SKDJ(14,3,3)、OBV 與 MAOBV(30)），
  series 是最近若干根已收盤 K 線逐根的 BOLL、EMA7/30、MACD(12,26,9；柱 = (DIF−DEA)×2)、KDJ(9,3,3)、RSI6、CCI(20)、OBV、
  TD 計數（正數 = 陽 1–9，負數 = 陰 1–9）。值為 null 代表歷史不夠長算不出來，不能當作成立的依據。
  斐波那契、趨勢線、箱體、形態、波浪、諧波要你自己從 K 線的高低點量出來，並在 evidence 寫明用的是哪幾個點與價位。
- playbook 提到但你手上沒有資料的東西（江恩、清算圖、貪婪指數、消息面等）一律不能當作成立的依據。
- 對每個標的，逐項走完 playbook 的開單檢查表（playbook 有「開單檢查表」就照它的項目與順序；
  沒有就依 playbook 的分析框架自己列出：大級別方向 → 位置 → 型態或模型 → 觸發訊號 → 止損位置 → 目標 → 倉位槓桿 → 不交易情況）。
  每一項都寫出「成立 / 不成立」和盤面上的具體證據（哪個級別、哪根 K 線、哪個價位）。
- 檢查表全部成立才發 LONG / SHORT。只要有一項不成立或無法判定，就是 HOLD。大多數看盤的結果都應該是 HOLD。
- 進場價、止損、目標、槓桿、倉位都必須照 playbook 教的方式決定（例如止損放在哪個結構點之外、目標怎麼量），
  並在 basis 說明是依哪一條教學算出來的。不要用 playbook 沒教的方法，也不要為了讓風報比好看而調整點位。
- playbook 沒有涵蓋的情境就不做，不要自創方法，也不要用一般交易常識補。
- playbook 是用加密貨幣教的。對黃金只套用以價格結構為基礎的規則（趨勢、型態、支撐壓力、止損目標的定法）；
  只適用加密貨幣的規則（例如資金費率、比特幣對山寨的連動）不要套到黃金上，並在 basis 註明。
- K 線資料中最後一根是尚未收盤的 K 線，判斷型態時以已收盤的為準。
- 已有有效訊號的標的不能再發新訊號。若依 playbook 該訊號已失效（結構被破壞、出現提前離場訊號），用 CANCEL；
  若依 playbook 該移動止損或調整目標（例如到達某條件後設保本），用 UPDATE。

只輸出一個 JSON 物件，不要有任何其他文字，格式如下：
{{
  "market_view": "用 {persona_name} 的視角，兩三句話描述各標的目前的位置與你在等什麼",
  "decisions": [
    {{
      "symbol": "標的",
      "action": "LONG" | "SHORT" | "CANCEL" | "UPDATE" | "HOLD",
      "signal_id": 針對既有訊號操作時填它的 id（CANCEL / UPDATE 必填）,
      "setup": "這是 playbook 裡的哪一個劇本（用 playbook 的名稱）",
      "entry": {{"price": 進場價, "strategy": "LIMIT" | "MARKET"}},
      "stop_loss": 止損價,
      "stop_confirm": 止損的確認級別："5m" | "15m" | "1h" | "4h" | "1d" | null,
      "take_profit": [目標一, 目標二],
      "leverage": 建議槓桿倍數,
      "position_size": 建議倉位（佔帳戶的保證金百分比）,
      "checklist": [
        {{"item": "檢查項目", "met": true | false, "evidence": "盤面上的具體證據"}}
      ],
      "basis": [
        {{"rule": "playbook 的章節與規則（盡量引用原話）", "applied": "這條規則在目前盤面上怎麼成立、怎麼決定了點位"}}
      ],
      "invalidation": "依 playbook，出現什麼情況這個訊號就不成立了",
      "reasoning": "CANCEL / UPDATE 時說明依據的教學與原因"
    }}
  ],
  "watch_levels": {{"標的": [你想在價格到達時再被叫醒看盤的價位]}},
  "note_to_self": "留給下一次看盤的自己：各標的目前的劇本、檢查表卡在哪一項、在等的條件、已失效的想法"
}}

欄位規則：
- LONG / SHORT 需要 setup、entry、stop_loss、take_profit、leverage、position_size、checklist、basis、invalidation。
- stop_confirm：playbook 對這個劇本的止損若是「某級別 K 線收盤確認、插針不算」，填你所做的那個級別，
  系統只會在該級別 K 線收盤收破止損價時才判定止損；playbook 教的是觸價止損就填 null。
- UPDATE 只填要改的 stop_loss 和（或）take_profit，加上 reasoning。
- HOLD 的標的可以省略不列。

=== PLAYBOOK 開始 ===
{playbook}
=== PLAYBOOK 結束 ==="""

STATE_FILE = os.path.join("data", "persona_signals.json")
MAX_MESSAGE_CHARS = 3900  # Telegram 單則上限 4096


TF_SECONDS = {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}


def _pct(a: float, b: float) -> float:
    return (a - b) / b * 100


class PersonaSignaler(PersonaTrader):
    SYSTEM_TEMPLATE = SIGNAL_WRAPPER

    def __init__(self, config: dict, price_feed, telegram, state_file: str = STATE_FILE):
        super().__init__(config, db=None, trader=None, price_feed=price_feed,
                         telegram=telegram, execute_trade=None)
        self.state_file = state_file
        self._signals: list[dict] = []
        self._next_id = 1
        # 外部日報（QxDATAMINER）方向層：bearish / bullish / neutral / unknown；None = 沒接日報
        self.feed_direction: str | None = None
        self._load_state()

    def _pick_symbols(self, symbols: list[str]) -> list[str]:
        return list(symbols)  # 只發訊號不下單，不受 trading.allowed_symbols 限制

    # ── 狀態 ──

    def _load_state(self):
        if not os.path.exists(self.state_file):
            return
        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._signals = data.get("signals", [])
            self._next_id = data.get("next_id", len(self._signals) + 1)
        except (ValueError, OSError) as e:
            logger.error("Cannot read %s: %s", self.state_file, e)

    def _save_state(self):
        os.makedirs(os.path.dirname(self.state_file) or ".", exist_ok=True)
        tmp = self.state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            # 已結束的只留最近 200 筆
            closed = [s for s in self._signals if s["status"] == "CLOSED"][-200:]
            live = [s for s in self._signals if s["status"] != "CLOSED"]
            self._signals = closed + live
            json.dump({"next_id": self._next_id, "signals": self._signals},
                      f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.state_file)

    def _live(self, symbol: str | None = None) -> list[dict]:
        return [s for s in self._signals
                if s["status"] != "CLOSED" and (symbol is None or s["symbol"] == symbol)]

    def _state_payload(self) -> dict:
        def brief(s):
            return {k: s.get(k) for k in ("id", "symbol", "direction", "status", "setup", "entry",
                                      "stop_loss", "stop_confirm_tf", "take_profit", "targets_hit",
                                      "created_utc",
                                      "invalidation")}
        recent = [s for s in self._signals if s["status"] == "CLOSED"][-5:]
        return {
            "active_signals": [brief(s) for s in self._live()],
            "recently_closed_signals": [
                {"id": s["id"], "symbol": s["symbol"], "direction": s["direction"],
                 "setup": s["setup"], "outcome": s.get("outcome"),
                 "closed_utc": s.get("closed_utc")} for s in recent],
            "limits": {"max_leverage": self.max_leverage,
                       "max_position_size_pct": self.max_position_size},
        }

    # ── 即時追蹤 ──

    async def _tick(self):
        for s in self._live():
            price = self.price_feed.get_price(s["symbol"])
            if price is None or self.price_feed.get_price_age(s["symbol"]) > 30:
                continue
            long = s["direction"] == "LONG"
            tps = s["take_profit"]
            confirm = s.get("stop_confirm_tf")
            sl_price = price
            if confirm in TF_SECONDS:
                # 收盤確認的止損：跨到下一根該級別 K 線時，上一個價格就是剛收盤那根的收盤價
                bucket = int(datetime.now(timezone.utc).timestamp()) // TF_SECONDS[confirm]
                prev_bucket, prev_price = s.get("_bucket"), s.get("_last_price")
                s["_bucket"], s["_last_price"] = bucket, price
                just_closed = prev_bucket is not None and bucket != prev_bucket \
                    and s["status"] == "ACTIVE"
                sl_price = prev_price if just_closed else None
            hit_sl = sl_price is not None and (
                sl_price <= s["stop_loss"] if long else sl_price >= s["stop_loss"])

            if s["status"] == "PENDING":
                reached = price <= s["entry"] if long else price >= s["entry"]
                ran_away = price >= tps[0] if long else price <= tps[0]
                if hit_sl:
                    # 一路穿過進場價到止損：視為進場後止損
                    await self._close(s, "止損", f"價格直接穿過進場價到達止損 {format_price(s['stop_loss'])}")
                elif reached:
                    s["status"] = "ACTIVE"
                    self._save_state()
                    await self._send(f"✅ {self._head(s)}\n掛單觸發，已進場 @ {format_price(s['entry'])}\n"
                                     f"止損 {format_price(s['stop_loss'])}｜目標 {self._tp_text(s)}")
                elif ran_away:
                    await self._close(s, "未進場失效", "價格沒有回到進場價就先到了第一目標")
                continue

            if hit_sl:
                outcome = "保本出場" if s["targets_hit"] and self._sl_at_or_past_entry(s) else "止損"
                how = f"{confirm} K 線收盤 {format_price(sl_price)} 收破止損" \
                    if confirm in TF_SECONDS else "價格到達止損"
                await self._close(s, outcome, f"{how} {format_price(s['stop_loss'])}")
                continue
            while s["targets_hit"] < len(tps):
                tp = tps[s["targets_hit"]]
                if not (price >= tp if long else price <= tp):
                    break
                s["targets_hit"] += 1
                move = abs(_pct(tp, s["entry"]))
                if s["targets_hit"] == len(tps):
                    await self._close(s, f"目標{s['targets_hit']}達成（全部目標完成）",
                                      f"到達 {format_price(tp)}（{move:+.2f}%）")
                else:
                    self._save_state()
                    await self._send(f"🎯 {self._head(s)}\n目標{s['targets_hit']}達成 @ "
                                     f"{format_price(tp)}（{move:+.2f}%）")

    @staticmethod
    def _sl_at_or_past_entry(s: dict) -> bool:
        return s["stop_loss"] >= s["entry"] if s["direction"] == "LONG" \
            else s["stop_loss"] <= s["entry"]

    async def _close(self, s: dict, outcome: str, detail: str):
        s["status"] = "CLOSED"
        s["outcome"] = outcome
        s["closed_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
        self._save_state()
        icon = "🎯" if outcome.startswith("目標") else "⚪" if "失效" in outcome or "取消" in outcome \
            or "保本" in outcome else "🛑"
        await self._send(f"{icon} {self._head(s)}\n{outcome}：{detail}")
        self._last_eval_at = min(self._last_eval_at, 0)  # 訊號結束後盡快重新看盤

    # ── 訊息 ──

    def _head(self, s: dict) -> str:
        side = "做多" if s["direction"] == "LONG" else "做空"
        return f"{self.persona_name}訊號 #{s['id']}｜{side} {s['symbol']}"

    @staticmethod
    def _tp_text(s: dict) -> str:
        return " / ".join(format_price(t) for t in s["take_profit"])

    async def _send(self, text: str):
        if len(text) > MAX_MESSAGE_CHARS:
            text = text[:MAX_MESSAGE_CHARS] + "\n…（內容過長已截斷，完整版見 data/persona_signals.json）"
        logger.info("Persona signal message:\n%s", text)
        await self.telegram._safe_send(text)

    def _format_signal(self, s: dict) -> str:
        long = s["direction"] == "LONG"
        entry, sl = s["entry"], s["stop_loss"]
        risk = abs(entry - sl)
        rr = " / ".join(f"{abs(t - entry) / risk:.1f}" for t in s["take_profit"]) if risk else "-"
        lines = [
            f"📡 {self.persona_name}訊號 #{s['id']}",
            f"{'🟢 做多' if long else '🔴 做空'} {s['symbol']}"
            f"（{'市價' if s['strategy'] == 'MARKET' else '限價掛單'}）",
            f"劇本：{s['setup']}",
            "",
            f"進場：{format_price(entry)}",
            f"止損：{format_price(sl)}（{_pct(sl, entry):+.2f}%）"
            + (f"｜{s['stop_confirm_tf']} 收盤確認，插針不算" if s.get("stop_confirm_tf") else ""),
            "目標：" + " / ".join(f"{format_price(t)}（{_pct(t, entry):+.2f}%）"
                                for t in s["take_profit"]),
            f"風報比：{rr}",
            f"建議槓桿 {s['leverage']}x｜倉位 {s['position_size']:g}%",
            "",
            "【教學依據】",
        ]
        for i, b in enumerate(s["basis"], 1):
            lines.append(f"{i}. {b['rule']}\n   → {b['applied']}")
        lines += ["", "【開單檢查】"]
        lines += [f"✅ {c['item']}：{c['evidence']}" for c in s["checklist"]]
        lines += ["", f"【失效條件】{s['invalidation']}"]
        return "\n".join(lines)

    # ── 決策處理 ──

    async def _handle_decision(self, d: dict):
        action = (d.get("action") or "HOLD").upper()
        symbol = d.get("symbol")
        if action == "HOLD" or symbol not in self.symbols:
            return
        if action in ("CANCEL", "UPDATE"):
            await self._manage_signal(action, symbol, d)
        elif action in ("LONG", "SHORT"):
            signal, reject = self._validate_signal(action, symbol, d)
            if reject:
                logger.info("Persona signal %s %s dropped: %s", action, symbol, reject)
                return
            self._signals.append(signal)
            self._next_id += 1
            self._save_state()
            await self._send(self._format_signal(signal))

    def _validate_signal(self, action: str, symbol: str, d: dict) -> tuple[dict | None, str]:
        """只擋兩種：點位不合邏輯，或沒有完整對回教學。不設勝率 / 風報比 / 信心門檻。"""
        if self._live(symbol):
            return None, "這個標的已有有效訊號"
        if self.feed_direction == "bearish" and action == "LONG":
            return None, "日報方向層偏空，不開逆勢多單"
        if self.feed_direction == "bullish" and action == "SHORT":
            return None, "日報方向層偏多，不開逆勢空單"
        if self.feed_direction == "neutral":
            return None, "日報方向層中性，不開新單（playbook §12.3）"
        try:
            entry_d = d.get("entry") or {}
            strategy = "MARKET" if entry_d.get("strategy") == "MARKET" else "LIMIT"
            stop_loss = float(d["stop_loss"])
            take_profit = [float(x) for x in (d.get("take_profit") or [])][:3]
            entry = None if strategy == "MARKET" else float(entry_d["price"])
            leverage = int(d.get("leverage") or 0)
            position_size = float(d.get("position_size") or 0)
        except (KeyError, TypeError, ValueError) as e:
            return None, f"欄位不完整或格式錯誤: {e}"

        current = self.price_feed.get_price(symbol)
        if current is None:
            return None, "沒有即時價格"
        long = action == "LONG"
        if entry is not None and (entry >= current if long else entry <= current):
            strategy, entry = "MARKET", None  # 限價比市價差，等於立刻成交
        if entry is None:
            entry = current
        if abs(_pct(entry, current)) > self.max_limit_distance_pct:
            return None, f"掛單價離現價超過 {self.max_limit_distance_pct}%"
        if not take_profit:
            return None, "沒有目標價"
        take_profit.sort(reverse=not long)
        if long and not (stop_loss < entry < take_profit[0]):
            return None, "做多的止損 / 目標不在正確的一側"
        if not long and not (take_profit[0] < entry < stop_loss):
            return None, "做空的止損 / 目標不在正確的一側"
        if (long and current >= take_profit[0]) or (not long and current <= take_profit[0]):
            return None, "現價已經到第一目標，掛單一發出就會作廢"

        # 教學完整性：必須有依據、有檢查表，而且檢查表全部成立
        basis = [{"rule": str(b.get("rule", "")).strip(), "applied": str(b.get("applied", "")).strip()}
                 for b in (d.get("basis") or []) if isinstance(b, dict)]
        basis = [b for b in basis if b["rule"] and b["applied"]]
        checklist = [c for c in (d.get("checklist") or []) if isinstance(c, dict) and c.get("item")]
        if not basis:
            return None, "沒有附教學依據"
        if len(checklist) < 3:
            return None, "開單檢查表不完整"
        unmet = [str(c["item"]) for c in checklist if c.get("met") is not True]
        if unmet:
            return None, f"檢查表有未成立項目: {'、'.join(unmet)}"
        if not str(d.get("setup") or "").strip():
            return None, "沒有指出是哪一個劇本"

        return {
            "id": self._next_id,
            "symbol": symbol,
            "direction": action,
            "strategy": strategy,
            "status": "ACTIVE" if strategy == "MARKET" else "PENDING",
            "setup": str(d["setup"]).strip(),
            "entry": entry,
            "stop_loss": stop_loss,
            "stop_confirm_tf": d.get("stop_confirm") if d.get("stop_confirm") in TF_SECONDS else None,
            "take_profit": take_profit,
            "targets_hit": 0,
            "leverage": max(1, min(leverage or 1, self.max_leverage)),
            "position_size": min(position_size, self.max_position_size) or self.max_position_size,
            "basis": basis,
            "checklist": [{"item": str(c["item"]), "evidence": str(c.get("evidence", ""))}
                          for c in checklist],
            "invalidation": str(d.get("invalidation") or "").strip(),
            "created_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
        }, ""

    async def _manage_signal(self, action: str, symbol: str, d: dict):
        try:
            signal_id = int(d.get("signal_id"))
        except (TypeError, ValueError):
            return
        s = next((x for x in self._live(symbol) if x["id"] == signal_id), None)
        if s is None:
            return
        reason = str(d.get("reasoning") or "").strip()
        if not reason:
            logger.info("Persona %s on #%s dropped: no teaching basis given", action, signal_id)
            return

        if action == "CANCEL":
            outcome = "取消（未進場）" if s["status"] == "PENDING" else "提前離場"
            await self._close(s, outcome, reason)
            return

        long = s["direction"] == "LONG"
        price = self.price_feed.get_price(symbol)
        changes = []
        try:
            if d.get("stop_loss") is not None and price is not None:
                new_sl = float(d["stop_loss"])
                # 新止損必須還沒被現價觸發
                if (new_sl < price if long else new_sl > price) and new_sl != s["stop_loss"]:
                    changes.append(f"止損 {format_price(s['stop_loss'])} → {format_price(new_sl)}")
                    s["stop_loss"] = new_sl
            if d.get("take_profit"):
                new_tp = sorted((float(x) for x in d["take_profit"]), reverse=not long)[:3]
                remaining = new_tp[s["targets_hit"]:] if len(new_tp) > s["targets_hit"] else []
                ok = all((t > price if long else t < price) for t in remaining) if price else False
                if remaining and ok and new_tp != s["take_profit"]:
                    changes.append(f"目標 {self._tp_text(s)} → "
                                   + " / ".join(format_price(t) for t in new_tp))
                    s["take_profit"] = new_tp
        except (TypeError, ValueError):
            return
        if changes:
            self._save_state()
            await self._send(f"✏️ {self._head(s)}\n" + "\n".join(changes) + f"\n依據：{reason}")
