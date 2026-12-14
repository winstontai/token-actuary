"""Understand a message without a command: "WIF", "$wif?", a link, an address, "is WIF safe?".

Costs nothing (no Claude). What it can't read goes to Claude when that is switched on.
"""
from __future__ import annotations

import re

from .. import dd

_GREETINGS = set("hi hello hey yo sup gm gn start help menu thanks thx ty ok okay yes no cool nice lol test".split())
_FILLER = set("""a about am an and any at be been buy buying bought by can check chance chances coin crypto did die dead do does dump
 dumped dumping for from get give go going good bad hold holding how i if in into invest investing is it its last look market me meme
 memecoin my now odds of ok on or over please price project pump pumped pumping risk risky rug rugpull safe scam sell selling should show
 so some tell than that the there think this to today token token's up down was we what whats what's when where which who why will with
 worth would you your still alive legit analyse analyze analysis opinion thoughts dd u ur r vs versus""".split())
_EDGES = "?!.,;:()[]{}<>\"'`*_~\u201c\u201d\u2018\u2019\u2026"
_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}|[1-9A-HJ-NP-Za-km-z]{32,44}")


def wants_help(text: str) -> bool:
    words = [w.strip(_EDGES).lower() for w in text.split()]
    words = [w for w in words if w]
    return not words or all(w in _GREETINGS or w in ("thank", "you", "there") for w in words)


_THEMES = {"narrative", "narratives", "theme", "themes", "trending"}
_ASKS = {"what", "whats", "what's", "what\u2019s", "which"}
_NOW = _FILLER | _ASKS | {"are", "right", "currently", "hottest", "best", "top", "new", "list", "coins"}


def wants_narratives(text: str) -> bool:
    """"narratives", "what's hot?", "what's trending right now". Never when a coin is named: "is WIF trending?"."""
    words = [w for w in (w.strip(_EDGES).lower() for w in text.split()) if w]
    hot = _THEMES | ({"hot", "meta", "metas", "trends"} if _ASKS & set(words) else set())
    return bool(set(words) & hot) and all(w in hot or w in _NOW for w in words)


def token_in(text: str, only: bool = False) -> str | None:
    """The one token a message is about, or None when that isn't clear.
    `only`: the message must be nothing but the token (longer questions are for Claude)."""
    words = [w for w in (w.strip(_EDGES) for w in text.split()) if w]
    if only:
        if url := dd.find_url(text):
            return url if len(words) == 1 else None
        if len(words) == 2 and words[0].lower() in ("dd", "odds", "check"):
            words = words[1:]
        return words[0] if len(words) == 1 else None
    if url := dd.find_url(text):
        return url
    for clear in ([w for w in words if _ADDRESS.fullmatch(w)], [w for w in words if re.fullmatch(r"\$[A-Za-z]\w*", w)]):
        if len({w.lower() for w in clear}) == 1:
            return clear[0]
    rest = [w for w in words if w.lower() not in _FILLER]
    if len({w.lower() for w in rest}) == 1:
        return rest[0]
    if 1 < len(rest) <= 3 and len(rest) == len(words):          # "pudgy penguins"
        return " ".join(rest)
    loud = {w for w in rest if re.fullmatch(r"[A-Z][A-Z0-9]{1,9}", w)}
    return loud.pop() if len(loud) == 1 else None
