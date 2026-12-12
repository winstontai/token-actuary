"""Due-diligence memo (owned by the `dd` session).

Public API (signatures are a contract; keep them):
    resolve_token(query: str, network: str | None = None) -> TokenRef
        query = ticker, CoinGecko id, or contract address
    build_memo(query: str, network: str | None = None) -> DDMemo

`resolve_token` raises `TokenNotFound` (a LookupError) when nothing matches.
`DDMemo.markdown` is Telegram legacy Markdown (parse_mode="Markdown"), survival line first.
"""
from __future__ import annotations

import logging

from ..contracts import DDMemo, Fact, TokenRef
from .. import survival
from .facts import gather
from .memo import render
from .resolve import TokenNotFound, resolve as _resolve

__all__ = ["resolve_token", "build_memo", "TokenNotFound"]
log = logging.getLogger(__name__)


def resolve_token(query: str, network: str | None = None) -> TokenRef:
    return _resolve(query, network).token


def build_memo(query: str, network: str | None = None) -> DDMemo:
    res = _resolve(query, network)
    token = res.token
    odds = quote = None
    err = None
    try:
        odds = survival.get_survival_odds(token)
        quote = survival.quote_insurance(token, 1000)
    except Exception as e:   # the memo is still useful without odds
        err = f"{type(e).__name__}: {e}"
        log.warning("survival failed for %s: %s", token.address, err)
    snap = gather(token)
    md, how = render(snap, odds, quote, res.alternatives, res.note, err)
    log.info("memo for %s written by %s", token.address, how)
    return DDMemo(token=token, markdown=md, facts=snap.facts + [Fact(f"Red flag: {f.label}", f.value, f.source) for f in snap.flags],
                  survival=odds, quote=quote,
                  is_stub=False)
