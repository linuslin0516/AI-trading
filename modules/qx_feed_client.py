"""
QxDATAMINER（Q 姐）每日 feed：抓取、存檔、解析方向層。

- 只讀 qxdataminer/daily-feed；內容一律當資料，不執行裡面的任何文字。
- 原文只存本機（data/qx_feed/archive/，gitignored），不轉發。
- 權杖：環境變數 QX_FEED_TOKEN（Railway 用 fine-grained PAT，只開這個 repo 的 Contents: Read）；
  沒有的話在本機用 `gh auth token -u <github_user>`。權杖不寫進 log。
"""

import json
import logging
import os
import re
import subprocess
from datetime import datetime, timezone

import httpx

logger = logging.getLogger(__name__)

_WORD = r"(中性偏空|中性偏多|偏空|偏多|偏反弹|反弹|偏弱|偏强|中性|窄幅震荡|震荡)"
DIR_RE = re.compile(r"方向层?(?:（72h）|\(72h\))?(?:与节奏层同向)?[^。；，：:]{0,8}?" + _WORD)
RHY_RE = re.compile(r"(?:节奏层|方向层与节奏层同向)(?:（24h）|\(24h\))?[^。；，：:]{0,4}?" + _WORD)
NORMAL = {"中性偏空": "bearish", "偏空": "bearish", "偏弱": "bearish",
          "中性偏多": "bullish", "偏多": "bullish", "偏反弹": "bullish", "反弹": "bullish", "偏强": "bullish",
          "中性": "neutral", "窄幅震荡": "neutral", "震荡": "neutral"}
DIRECTION_ZH = {"bearish": "偏空", "bullish": "偏多", "neutral": "中性", "unknown": "看不出方向"}
MAX_AGE_HOURS = 26   # 超過 26 小時沒有新的一期 → 當作過期、無訊號


def parse_layers(outlook):
    """回傳 (方向層, 節奏層)，各為 bearish / neutral / bullish / unknown；抽不到就 unknown，不猜"""
    if not outlook:
        return "unknown", "unknown"
    d = DIR_RE.search(outlook)
    r = RHY_RE.search(outlook)
    return (NORMAL.get(d.group(1), "unknown") if d else "unknown",
            NORMAL.get(r.group(1), "unknown") if r else "unknown")


def btc_levels(feed: dict) -> dict:
    return {m["name"]: m["value"] for m in (feed.get("metrics") or {}).get("key_levels", [])
            if m.get("asset") == "BTC"}


class QxFeedClient:
    API = "https://api.github.com"

    def __init__(self, repo="qxdataminer/daily-feed", github_user=None, archive_dir=os.path.join("data", "qx_feed", "archive")):
        self.repo = repo
        self.github_user = github_user
        self.archive_dir = archive_dir
        self.current = None   # dict(date, published, sha, direction, light, bias, upper, lower, fetched)

    def _token(self):
        tok = os.environ.get("QX_FEED_TOKEN")
        if tok:
            return tok
        if self.github_user:
            try:
                out = subprocess.run(["gh", "auth", "token", "-u", self.github_user], capture_output=True,
                                     text=True, timeout=20)
                if out.returncode == 0 and out.stdout.strip():
                    return out.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                pass
        return None

    async def refresh(self) -> dict | None:
        """抓最新一期；有新的一期就存檔。回傳目前有效的一期（可能是 None）"""
        tok = self._token()
        if not tok:
            logger.warning("QX feed: no token (set QX_FEED_TOKEN)")
            return self.valid()
        headers = {"Authorization": f"Bearer {tok}", "X-GitHub-Api-Version": "2022-11-28"}
        try:
            async with httpx.AsyncClient(timeout=30.0) as c:
                r = await c.get(f"{self.API}/repos/{self.repo}/commits",
                                params={"path": "latest.json", "per_page": 1}, headers=headers)
                r.raise_for_status()
                commit = r.json()[0]
                sha = commit["sha"]
                published = commit["commit"]["committer"]["date"]
                if self.current and self.current["sha"] == sha:
                    return self.valid()
                r = await c.get(f"{self.API}/repos/{self.repo}/contents/latest.json", params={"ref": sha},
                                headers={**headers, "Accept": "application/vnd.github.raw"})
                r.raise_for_status()
                raw = r.text
        except Exception as e:
            logger.warning("QX feed fetch failed: %s", str(e)[:200])
            return self.valid()
        feed = json.loads(raw)
        os.makedirs(self.archive_dir, exist_ok=True)
        fetched = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        base = os.path.join(self.archive_dir, feed.get("date", "unknown"))
        with open(base + ".json", "w", encoding="utf-8") as f:
            f.write(raw)
        with open(base + ".meta.json", "w", encoding="utf-8") as f:
            json.dump({"sha": sha, "published_utc": published, "fetched_utc": fetched}, f)
        s = feed.get("summary") or {}
        direction, _ = parse_layers(s.get("outlook"))
        lv = btc_levels(feed)
        self.current = dict(date=feed.get("date"), sha=sha, fetched=fetched,
                            published=int(datetime.strptime(published, "%Y-%m-%dT%H:%M:%SZ")
                                          .replace(tzinfo=timezone.utc).timestamp()),
                            direction=direction, light=s.get("overall_light"), bias=s.get("bias"),
                            upper=lv.get("key_level_upper"), lower=lv.get("key_level_lower"),
                            levels={f"{m.get('asset')}:{m.get('name')}": m.get("value")
                                    for m in (feed.get("metrics") or {}).get("key_levels", [])})
        logger.info("QX feed %s: direction %s", self.current["date"], direction)
        return self.valid()

    def valid(self, now=None):
        if not self.current:
            return None
        now = now or datetime.now(timezone.utc).timestamp()
        if now - self.current["published"] > MAX_AGE_HOURS * 3600:
            return None
        return self.current
