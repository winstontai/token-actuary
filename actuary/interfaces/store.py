"""Tiny JSON store for Telegram wallet subscriptions and alerts waiting to be delivered.

File: data/telegram_subscriptions.json (data/ is gitignored).
{"chats": {"<chat_id>": {"wallets": [{"wallet": "...", "network": "solana", "by": <person, in groups>}],
                         "outbox": [{"html": "...", "at": <unix ts>}]}}}
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

from ..config import DATA_DIR

log = logging.getLogger(__name__)
DEFAULT_PATH = DATA_DIR / "telegram_subscriptions.json"
MAX_WALLETS_PER_CHAT = int(os.environ.get("ACTUARY_WALLETS_PER_CHAT", "3"))
MAX_WALLETS = int(os.environ.get("ACTUARY_MAX_WALLETS", "50"))     # all chats together: each one costs requests all day


def _public(w: dict) -> dict:
    return {"wallet": w["wallet"], "network": w["network"]}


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
        except FileNotFoundError:
            return {"chats": {}}
        except (OSError, ValueError):
            pass
        # Unreadable: keep the file for repair instead of overwriting everyone's wallets with nothing.
        os.replace(self.path, self.path.with_suffix(f".broken-{int(time.time())}"))
        log.error("%s could not be read and was set aside", self.path.name)
        return {"chats": {}}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def _room(self, chat_id: int, wallet: str, network: str, by: int | None) -> bool:
        chats = self._data["chats"]
        mine = chats.get(str(chat_id), {}).get("wallets", [])
        if any(w["wallet"] == wallet and w["network"] == network for w in mine):
            return False
        # A private chat has its owner's id. `by` is kept for groups, so that nobody can open many groups to get more.
        person = chat_id if by is None else by
        theirs = sum(w.get("by", int(c)) == person for c, d in chats.items() for w in d["wallets"])
        if max(len(mine), theirs) >= MAX_WALLETS_PER_CHAT:
            raise ValueError(f"You can watch up to {MAX_WALLETS_PER_CHAT} wallets. /unwatch one first.")
        watched = {(w["wallet"], w["network"]) for d in chats.values() for w in d["wallets"]}
        if (wallet, network) not in watched and len(watched) >= MAX_WALLETS:
            raise ValueError("I'm watching as many wallets as I can right now. /dd still works.")
        return True

    def room(self, chat_id: int, wallet: str, network: str = "solana", by: int | None = None) -> bool:
        """False when it is watched already. Raises ValueError when this chat, this person or the bot is at its limit."""
        with self._lock:
            return self._room(chat_id, wallet, network, by)

    def add(self, chat_id: int, wallet: str, network: str = "solana", by: int | None = None) -> bool:
        """True if newly added. Raises like room()."""
        with self._lock:
            if not self._room(chat_id, wallet, network, by):
                return False
            chat = self._data["chats"].setdefault(str(chat_id), {"wallets": []})
            chat["wallets"].append({"wallet": wallet, "network": network} | ({} if by in (None, chat_id) else {"by": by}))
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
            return [_public(w) for w in chat["wallets"]] if chat else []

    def all(self) -> dict[int, list[dict]]:
        with self._lock:
            return {int(cid): [_public(w) for w in c["wallets"]]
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
