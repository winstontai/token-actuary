"""Tiny JSON store for Telegram wallet subscriptions and alert de-duplication.

File: data/telegram_subscriptions.json (data/ is gitignored).
{"chats": {"<chat_id>": {"wallets": [{"wallet": "...", "network": "solana"}],
                         "alerts": {"<key>": <unix ts>}}}}
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from ..config import DATA_DIR

DEFAULT_PATH = DATA_DIR / "telegram_subscriptions.json"
MAX_WALLETS_PER_CHAT = 10


class SubscriptionStore:
    def __init__(self, path: Path | str = DEFAULT_PATH):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._data = self._load()

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("chats"), dict):
                return data
        except (OSError, ValueError):
            pass
        return {"chats": {}}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def _chat(self, chat_id: int) -> dict:
        return self._data["chats"].setdefault(str(chat_id), {"wallets": [], "alerts": {}})

    def add(self, chat_id: int, wallet: str, network: str = "solana") -> bool:
        """True if newly added. Raises ValueError when the chat is at its limit."""
        with self._lock:
            chat = self._chat(chat_id)
            if any(w["wallet"] == wallet and w["network"] == network for w in chat["wallets"]):
                return False
            if len(chat["wallets"]) >= MAX_WALLETS_PER_CHAT:
                raise ValueError(f"at most {MAX_WALLETS_PER_CHAT} wallets per chat")
            chat["wallets"].append({"wallet": wallet, "network": network})
            self._save()
            return True

    def remove(self, chat_id: int, wallet: str | None = None) -> list[str]:
        """Remove one wallet, or all of them when wallet is None. Returns removed addresses."""
        with self._lock:
            chat = self._data["chats"].get(str(chat_id))
            if not chat:
                return []
            removed = [w["wallet"] for w in chat["wallets"] if wallet is None or w["wallet"] == wallet]
            chat["wallets"] = [w for w in chat["wallets"] if w["wallet"] not in removed]
            if not chat["wallets"]:
                self._data["chats"].pop(str(chat_id), None)
            self._save()
            return removed

    def wallets(self, chat_id: int) -> list[dict]:
        with self._lock:
            chat = self._data["chats"].get(str(chat_id))
            return [dict(w) for w in chat["wallets"]] if chat else []

    def all(self) -> dict[int, list[dict]]:
        with self._lock:
            return {int(cid): [dict(w) for w in c["wallets"]]
                    for cid, c in self._data["chats"].items() if c["wallets"]}

    def should_alert(self, chat_id: int, key: str, cooldown_s: float, now: float | None = None) -> bool:
        """True (and records it) unless the same alert went to this chat within cooldown_s."""
        now = time.time() if now is None else now
        with self._lock:
            chat = self._data["chats"].get(str(chat_id))
            if chat is None:
                return False
            alerts = chat.setdefault("alerts", {})
            for k, ts in list(alerts.items()):          # prune old keys
                if now - ts > max(cooldown_s, 86400):
                    del alerts[k]
            if now - alerts.get(key, -1e18) < cooldown_s:
                return False
            alerts[key] = now
            self._save()
            return True
