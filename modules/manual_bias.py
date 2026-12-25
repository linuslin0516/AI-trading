"""
你每天手動選的方向（看多／看空／今天不做），BTC、ETH、SOL 共用。2026-12-25 Linus 定：

- 有選而且還沒過期（選完 24 小時內）→ 取代「Q 姐方向」和「4H 均線」兩道濾網：
  雙劇本只做你選的那一邊；選「今天不做」就不開新單。
- 沒選或已過期 → 照原本規則（4H 均線同向＋Q 姐同向）。
- 存在 data/manual_bias.json（Railway volume），重啟後還在。
"""

import json
import os
import time

VALID_HOURS = 24
CHOICES = {"bullish": "看多", "bearish": "看空", "none": "今天不做"}


class ManualBias:
    def __init__(self, path=os.path.join("data", "manual_bias.json"), clock=None):
        self.path = path
        self.now = clock or time.time
        self.d = self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def get(self, now=None):
        """有效的選擇：bullish／bearish／none；沒選或過期回 None（照原本規則）"""
        now = self.now() if now is None else now
        d = self.d.get("direction")
        if d in CHOICES and now < self.d.get("expires", 0):
            return d
        return None

    @property
    def expires(self):
        return self.d.get("expires")

    def set(self, direction, now=None):
        if direction not in CHOICES:
            raise ValueError(direction)
        now = self.now() if now is None else now
        self.d.update(direction=direction, set_at=now, expires=now + VALID_HOURS * 3600)
        self._save()

    def clear(self):
        self.d.update(direction=None, expires=0)
        self._save()

    def asked_on(self, day):
        return self.d.get("asked_day") == day

    def mark_asked(self, day):
        self.d["asked_day"] = day
        self._save()
