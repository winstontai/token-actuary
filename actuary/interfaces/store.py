"""Tiny JSON store for Telegram wallet subscriptions and alerts waiting to be delivered.

File: data/telegram_subscriptions.json (data/ is gitignored).
{"chats": {"<chat_id>": {"wallets": [{"wallet": "...", "network": "solana"}],
                         "outbox": [{"html": "...", "at": <unix ts>}]}}}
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
        return self._data["chats"].setdefault(str(chat_id), {"wallets": []})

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

    # ---- outbox: alerts are written down before they are sent and removed once Telegram took them

    def queue(self, messages: list[tuple[int, str]], now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._lock:
            for chat_id, html in messages:
                if chat := self._data["chats"].get(str(chat_id)):
                    box = chat.setdefault("outbox", [])
                    if all(m["html"] != html for m in box):
                        box.append({"html": html, "at": now})
            if messages:
                self._save()

    def outbox(self, max_age_s: float = 86400, now: float | None = None) -> list[tuple[int, str, float]]:
        """(chat_id, html, queued_at), oldest first. Messages older than max_age_s are no longer news."""
        now = time.time() if now is None else now
        with self._lock:
            return sorted(((int(c), m["html"], m["at"]) for c, d in self._data["chats"].items()
                           for m in d.get("outbox", []) if now - m["at"] <= max_age_s), key=lambda x: x[2])

    def sent(self, chat_id: int, html: str) -> None:
        with self._lock:
            if chat := self._data["chats"].get(str(chat_id)):
                chat["outbox"] = [m for m in chat.get("outbox", []) if m["html"] != html and time.time() - m["at"] <= 86400]
                self._save()
