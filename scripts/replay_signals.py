"""
歷史回放：用過去的 K 線一步一步重播，讓「照 playbook 看盤的模型」在每個時點做決定，
再用訊號機器人同一套驗證與追蹤規則（modules/persona_signal.py）算出每筆訊號的結果。

這支腳本只負責餵資料、驗證、推進時間、記錄；做決定的是外部的模型（每一步讀 next 的輸出、
把決定寫成 JSON 交給 submit）。模型每一步只拿得到「當時看得到」的 K 線。

用法（專案根目錄，用 data/persona/.venv 的 python）：
    python scripts/replay_signals.py fetch --days 320
    python scripts/replay_signals.py init --run btc --symbols BTCUSDT --start 2026-11-12 --end 2026-11-26 --step 60
    python scripts/replay_signals.py next --run btc            # 印出這一步的盤面與狀態
    python scripts/replay_signals.py submit --run btc --file decision.json
    python scripts/replay_signals.py report --runs btc eth paxg
"""

import argparse
import asyncio
import csv
import io
import json
import os
import sys
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import yaml  # noqa: E402

import modules.persona_signal as ps  # noqa: E402
from scripts.qx_feed import feed_at  # noqa: E402
from modules.persona_indicators import HISTORY_BARS, TIMEFRAME_PLAN, timeframe_block  # noqa: E402

BASE = os.path.join("data", "persona", "replay")
ARCHIVE = "https://data.binance.vision/data/futures/um"
M15 = 15 * 60 * 1000
M5 = 5 * 60 * 1000
TF_MS = {"5m": M5, "15m": 3 * M5, "1h": 12 * M5, "4h": 48 * M5, "1d": 288 * M5,
         "3d": 864 * M5, "1w": 2016 * M5}
WEEK_OFFSET = 4 * 288 * M5  # Binance 週線從週一 00:00 UTC 開始（epoch 是週四）


def utc(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


def parse_day(text: str) -> int:
    return int(datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)


# ── 下載 ──

def _download_rows(url: str) -> list[list[float]] | None:
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            blob = r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    rows = []
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        for line in z.read(z.namelist()[0]).decode().splitlines():
            parts = line.split(",")
            if not parts[0].isdigit():
                continue  # 表頭
            rows.append([int(parts[0])] + [float(x) for x in parts[1:6]])
    return rows


def fetch(symbols: list[str], days: int):
    os.makedirs(os.path.join(BASE, "klines"), exist_ok=True)
    today = datetime.now(timezone.utc).date()
    first = today - timedelta(days=days)
    for symbol in symbols:
        rows: dict[int, list[float]] = {}
        month = first.replace(day=1)
        while month <= today:
            tag = month.strftime("%Y-%m")
            got = _download_rows(f"{ARCHIVE}/monthly/klines/{symbol}/5m/{symbol}-5m-{tag}.zip")
            if got is None and (month.year, month.month) < (today.year, today.month)                     and (today - month).days > 45:
                pass  # 上市前的月份
            elif got is None:  # 這個月還沒有月檔，改抓日檔
                day = max(month, first)
                while day.month == month.month and day <= today:
                    d = _download_rows(f"{ARCHIVE}/daily/klines/{symbol}/5m/"
                                       f"{symbol}-5m-{day.isoformat()}.zip")
                    for r in d or []:
                        rows[int(r[0])] = r
                    day += timedelta(days=1)
            else:
                for r in got:
                    rows[int(r[0])] = r
            month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
        ordered = [rows[k] for k in sorted(rows)]
        gaps = sum(1 for a, b in zip(ordered, ordered[1:]) if b[0] - a[0] != M5)
        with open(os.path.join(BASE, "klines", f"{symbol}.csv"), "w", newline="") as f:
            csv.writer(f).writerows(ordered)
        print(f"{symbol}: {len(ordered)} candles, {utc(int(ordered[0][0])):%Y-%m-%d %H:%M} -> "
              f"{utc(int(ordered[-1][0])):%Y-%m-%d %H:%M} UTC, {gaps} gap(s)")


def load_klines(symbol: str) -> list[list[float]]:
    with open(os.path.join(BASE, "klines", f"{symbol}.csv")) as f:
        return [[int(float(r[0]))] + [float(x) for x in r[1:]] for r in csv.reader(f)]


# ── 盤面快照（格式與 PersonaTrader._symbol_snapshot 相同，只用 t 之前的資料）──

def aggregate(rows: list[list[float]], tf_ms: int) -> list[list[float]]:
    off = WEEK_OFFSET if tf_ms == TF_MS["1w"] else 0
    out = []
    for r in rows:
        start = (r[0] - off) // tf_ms * tf_ms + off
        if out and out[-1][0] == start:
            c = out[-1]
            c[2], c[3], c[4], c[5] = max(c[2], r[2]), min(c[3], r[3]), r[4], c[5] + r[5]
        else:
            out.append([start, r[1], r[2], r[3], r[4], r[5]])
    return out


def snapshot(symbol: str, rows: list[list[float]], t: int) -> dict:
    lo, hi = 0, len(rows)  # 開盤時間在 t 之前的 5m K 線都已收盤
    while lo < hi:
        mid = (lo + hi) // 2
        if rows[mid][0] < t:
            lo = mid + 1
        else:
            hi = mid
    past = rows[:lo]
    price = past[-1][4]
    digits = 1 if symbol.startswith("BTC") else 2
    tfs = {}
    for interval, n_candles, n_series in TIMEFRAME_PLAN:
        tf_ms = TF_MS[interval]
        off = WEEK_OFFSET if interval == "1w" else 0
        candles = aggregate(past[-((HISTORY_BARS + 1) * tf_ms // M5):], tf_ms)[-HISTORY_BARS:]
        if candles[-1][0] + tf_ms <= t:
            # 上一根剛好收盤：補一根剛開的未收盤 K 線，和實盤「最後一根未收盤」一致
            candles.append([(t - off) // tf_ms * tf_ms + off, price, price, price, price, 0.0])
        tfs[interval] = timeframe_block(candles, digits, n_candles, n_series)
    day = past[-288:]
    return {
        "price": price,
        "change_24h_pct": round((price - day[0][1]) / day[0][1] * 100, 2),
        "high_24h": max(r[2] for r in day),
        "low_24h": min(r[3] for r in day),
        "funding_rate_pct": None,
        "timeframes": tfs,
    }


# ── 用機器人自己的訊號邏輯，時間與價格換成回放的 ──

class Feed:
    def __init__(self):
        self.prices: dict[str, float] = {}

    def get_price(self, symbol):
        return self.prices.get(symbol)

    def get_price_age(self, symbol):
        return 0


class Outbox:
    def __init__(self):
        self.messages: list[str] = []

    async def _safe_send(self, text):
        self.messages.append(text)


class Clock(datetime):
    current = 0

    @classmethod
    def now(cls, tz=None):
        return datetime.fromtimestamp(cls.current / 1000, tz or timezone.utc)


class Run:
    def __init__(self, name: str):
        self.dir = os.path.join(BASE, "runs", name)
        self.name = name
        with open(os.path.join(self.dir, "run.json"), encoding="utf-8") as f:
            self.meta = json.load(f)
        with open("config.yaml", encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
        persona_cfg = dict(cfg.get("persona_trader", {}), symbols=self.meta["symbols"])
        self.feed, self.outbox = Feed(), Outbox()
        ps.datetime = Clock
        self.signaler = ps.PersonaSignaler(
            {"claude": {"api_key": "replay"}, "persona_trader": persona_cfg, "trading": {}},
            self.feed, self.outbox, state_file=os.path.join(self.dir, "signals.json"))
        self.rows = {s: load_klines(s) for s in self.meta["symbols"]}
        original_close = self.signaler._close

        async def close(s, outcome, detail):  # 記下結束當下的價格，給「提前離場」算結果用
            s["close_price"] = self.feed.prices.get(s["symbol"])
            await original_close(s, outcome, detail)
        self.signaler._close = close

    def save(self):
        with open(os.path.join(self.dir, "run.json"), "w", encoding="utf-8") as f:
            json.dump(self.meta, f, ensure_ascii=False, indent=1)

    def log(self, entry: dict):
        with open(os.path.join(self.dir, "log.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    @property
    def done(self) -> bool:
        return self.meta["cursor"] >= self.meta["end"]

    def set_time(self, t: int):
        Clock.current = t
        for s, rows in self.rows.items():
            i = self._index_before(s, t)
            self.feed.prices[s] = rows[i][4]

    def payload(self) -> dict:
        t = self.meta["cursor"]
        self.set_time(t)
        return {
            "now_utc": utc(t).strftime("%Y-%m-%d %H:%M"),
            "trigger": f"定時看盤（回放，每 {self.meta['step']} 分鐘）",
            **({"qx_daily_feed": feed_at(t // 1000) or "今天的日報還沒發布或已過期：當作沒有這個訊號"}
               if self.meta.get("qx") else {}),
            **self.signaler._state_payload(),
            "your_recent_notes": self.meta["notes"][-5:],
            "market": {s: snapshot(s, self.rows[s], t) for s in self.meta["symbols"]},
        }

    async def submit(self, result: dict) -> dict:
        t = self.meta["cursor"]
        self.set_time(t)
        sig = self.signaler
        if self.meta.get("qx"):
            feed = feed_at(t // 1000)
            sig.feed_direction = feed["direction_72h"] if feed else None
        entry = {"t": utc(t).strftime("%Y-%m-%d %H:%M"), "market_view": result.get("market_view", ""),
                 "decisions": [], "events": []}
        for d in result.get("decisions") or []:
            action = (d.get("action") or "HOLD").upper()
            symbol = d.get("symbol")
            rec = {"symbol": symbol, "action": action, "setup": d.get("setup"),
                   "unmet": [c.get("item") for c in d.get("checklist") or []
                             if isinstance(c, dict) and c.get("met") is not True]}
            if action in ("LONG", "SHORT") and symbol in sig.symbols:
                signal, reject = sig._validate_signal(action, symbol, d)
                if reject:
                    rec["result"] = f"未發出：{reject}"
                else:
                    signal["initial_stop_loss"] = signal["stop_loss"]
                    sig._signals.append(signal)
                    sig._next_id += 1
                    sig._save_state()
                    await sig._send(sig._format_signal(signal))
                    rec["result"] = f"發出訊號 #{signal['id']}"
            elif action in ("CANCEL", "UPDATE") and symbol in sig.symbols:
                before = len(self.outbox.messages)
                await sig._manage_signal(action, symbol, d)
                rec["result"] = "已執行" if len(self.outbox.messages) > before else "未執行（無效或沒附依據）"
            entry["decisions"].append(rec)
        note = result.get("note_to_self")
        if note:
            self.meta["notes"] = (self.meta["notes"] + [f"[{utc(t):%m-%d %H:%M} UTC] {note}"])[-5:]

        # 推進到下一個看盤時點：每根 5m K 線依「開 → 不利方向極值 → 有利方向極值 → 收」餵給追蹤邏輯
        # （同一根 K 線內同時碰到止損與目標時，算止損）
        nxt = min(t + self.meta["step"] * 60 * 1000, self.meta["end"])
        for i in range(t, nxt, M5):
            for s in self.meta["symbols"]:
                bar = self._bar(s, i)
                if bar is None:
                    continue
                live = sig._live(s)
                long = bool(live) and live[0]["direction"] == "LONG"
                path = [bar[1], bar[3], bar[2], bar[4]] if long else [bar[1], bar[2], bar[3], bar[4]]
                Clock.current = i
                for price in path:
                    self.feed.prices[s] = price
                    await sig._tick()
        # 走到下一個看盤時點：讓剛收盤的 K 線先結算「收盤確認」的止損，模型下一步看到的才是結算後的狀態
        Clock.current = nxt
        await sig._tick()
        self.meta["cursor"] = nxt
        sig._save_state()
        if self.done:
            for s in sig._live():
                price = self.feed.prices[s["symbol"]]
                s.update(status="CLOSED", outcome="回放結束時仍未結束", exit_price=price,
                         closed_utc=utc(nxt).strftime("%Y-%m-%d %H:%M"))
            sig._save_state()
        entry["events"] = self.outbox.messages
        self.log(entry)
        self.save()
        return entry

    def _index_before(self, symbol: str, t: int) -> int:
        rows = self.rows[symbol]
        lo, hi = 0, len(rows)
        while lo < hi:
            mid = (lo + hi) // 2
            if rows[mid][0] < t:
                lo = mid + 1
            else:
                hi = mid
        return lo - 1

    def _bar(self, symbol: str, open_ms: int):
        index = self.meta.setdefault("_idx", {})
        rows = self.rows[symbol]
        i = index.get(symbol, 0)
        while i < len(rows) and rows[i][0] < open_ms:
            i += 1
        index[symbol] = i
        return rows[i] if i < len(rows) and rows[i][0] == open_ms else None


NL = chr(10)


def pretty(obj, depth: int = 0) -> str:
    """和實盤送出的內容相同，只是排成一列一根 K 線，方便逐行閱讀"""
    pad = " " * depth
    if isinstance(obj, dict):
        if not obj:
            return "{}"
        items = [f'{pad} {json.dumps(k, ensure_ascii=False)}: {pretty(v, depth + 1)}'
                 for k, v in obj.items()]
        return "{" + NL + ("," + NL).join(items) + NL + pad + "}"
    if isinstance(obj, list) and any(isinstance(x, (list, dict)) for x in obj):
        return "[" + NL + ("," + NL).join(pad + " " + pretty(x, depth + 1) for x in obj) \
            + NL + pad + "]"
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


# ── 報表 ──

def exit_price(s: dict) -> float | None:
    if "exit_price" in s:
        return s["exit_price"]
    outcome = s.get("outcome", "")
    if outcome.startswith("目標"):
        return s["take_profit"][s["targets_hit"] - 1]
    if outcome in ("止損", "保本出場"):
        # 收盤確認的止損是在那根 K 線的收盤價出場，不是止損價
        return s.get("close_price") if s.get("stop_confirm_tf") else s["stop_loss"]
    if outcome == "提前離場":
        return s.get("close_price")
    return None  # 未進場失效 / 取消


def report(runs: list[str]):
    signals, steps, days = [], 0, 0.0
    rejected: dict[str, int] = {}
    for name in runs:
        d = os.path.join(BASE, "runs", name)
        with open(os.path.join(d, "run.json"), encoding="utf-8") as f:
            meta = json.load(f)
        days = max(days, (meta["cursor"] - meta["start"]) / 86400000)
        if os.path.exists(os.path.join(d, "signals.json")):
            with open(os.path.join(d, "signals.json"), encoding="utf-8") as f:
                signals += json.load(f)["signals"]
        if os.path.exists(os.path.join(d, "log.jsonl")):
            with open(os.path.join(d, "log.jsonl"), encoding="utf-8") as f:
                for line in f:
                    steps += 1
                    for dec in json.loads(line)["decisions"]:
                        r = dec.get("result", "")
                        if r.startswith("未發出"):
                            rejected[r] = rejected.get(r, 0) + 1
    signals.sort(key=lambda s: s["created_utc"])
    print(f"回放 {days:.1f} 天，{steps} 次看盤，發出 {len(signals)} 筆訊號"
          f"（平均每天 {len(signals) / days:.2f} 筆）" if days else "尚無資料")
    total_r, counted = 0.0, 0
    for s in signals:
        risk = abs(s["entry"] - s.get("initial_stop_loss", s["stop_loss"]))
        px = exit_price(s)
        r = None
        if px is not None and risk and s.get("outcome") not in ("未進場失效",) \
                and "取消" not in s.get("outcome", ""):
            r = (px - s["entry"]) / risk * (1 if s["direction"] == "LONG" else -1)
            total_r += r
            counted += 1
        print(f"#{s['id']:<3} {s['created_utc']} {s['symbol']:<9} {s['direction']:<5} "
              f"{s['setup'][:28]:<28} 進 {s['entry']:g} 損 {s.get('initial_stop_loss', s['stop_loss']):g} "
              f"標 {'/'.join(f'{t:g}' for t in s['take_profit'])} -> {s.get('outcome', s['status'])}"
              + (f" ({r:+.2f}R)" if r is not None else ""))
    if counted:
        print(f"有結果的 {counted} 筆合計 {total_r:+.2f}R（整筆在最後事件價出場的簡化算法）")
    for reason, n in sorted(rejected.items(), key=lambda kv: -kv[1]):
        print(f"  {n}x {reason}")


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("fetch")
    a.add_argument("--symbols", nargs="+", default=["BTCUSDT", "ETHUSDT", "PAXGUSDT"])
    a.add_argument("--days", type=int, default=320)
    a = sub.add_parser("init")
    a.add_argument("--run", required=True)
    a.add_argument("--symbols", nargs="+", required=True)
    a.add_argument("--start", required=True)
    a.add_argument("--end", required=True)
    a.add_argument("--step", type=int, default=60, help="每幾分鐘看盤一次（15 的倍數）")
    a.add_argument("--qx", action="store_true", help="每一步帶上 QxDATAMINER 日報並用方向層過濾")
    for name in ("next", "submit"):
        a = sub.add_parser(name)
        a.add_argument("--run", required=True)
        if name == "submit":
            a.add_argument("--file", required=True)
    a = sub.add_parser("report")
    a.add_argument("--runs", nargs="+", required=True)
    args = p.parse_args()

    if args.cmd == "fetch":
        fetch(args.symbols, args.days)
    elif args.cmd == "init":
        d = os.path.join(BASE, "runs", args.run)
        if os.path.exists(os.path.join(d, "run.json")):
            sys.exit(f"run {args.run} 已存在；要重跑請先刪掉 {d}")
        os.makedirs(d, exist_ok=True)
        start = parse_day(args.start)
        with open(os.path.join(d, "run.json"), "w", encoding="utf-8") as f:
            json.dump({"symbols": args.symbols, "start": start, "end": parse_day(args.end),
                       "step": args.step, "cursor": start, "notes": [], "qx": args.qx}, f)
        print(f"run {args.run}: {args.symbols} {args.start} -> {args.end}, every {args.step} min")
    elif args.cmd == "next":
        run = Run(args.run)
        if run.done:
            print("DONE")
            return
        path = os.path.join(run.dir, "current.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write(pretty(run.payload()))
        print(f"step {utc(run.meta['cursor']):%Y-%m-%d %H:%M} UTC -> {path}")
    elif args.cmd == "submit":
        run = Run(args.run)
        if run.done:
            print("DONE")
            return
        with open(args.file, encoding="utf-8") as f:
            result = json.load(f)
        expected = utc(run.meta["cursor"]).strftime("%Y-%m-%d %H:%M")
        if result.get("step") != expected:
            sys.exit(f"REFUSED: 這份決定的 step 是 {result.get('step')!r}，但 run {args.run} 現在在 "
                     f"{expected}。先跑 next、讀 current.json、針對這一步重新判斷，"
                     f"並在 JSON 最上層加上 \"step\": \"{expected}\"。")
        entry = asyncio.run(run.submit(result))
        for d in entry["decisions"]:
            if d["action"] != "HOLD":
                print(f"{d['symbol']} {d['action']}: {d.get('result', '')}")
        for m in entry["events"]:
            print("--- 訊息 ---\n" + m[:600])
        print("DONE" if run.done else f"next step: {utc(run.meta['cursor']):%Y-%m-%d %H:%M} UTC")
    elif args.cmd == "report":
        report(args.runs)


if __name__ == "__main__":
    main()
