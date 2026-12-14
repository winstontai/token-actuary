"""Due-diligence memo.

Public API (signatures are a contract; keep them):
    resolve_token(query: str, network: str | None = None) -> TokenRef
        query = ticker, name, CoinGecko id, contract or pool address, or a pasted link
    build_memo(query: str, network: str | None = None) -> DDMemo

    find_url(text) -> str | None, read_link(url) -> Link | None   (nothing is opened)

`resolve_token` raises `TokenNotFound` (a LookupError) when nothing matches.
`DDMemo.markdown` is Telegram legacy Markdown (parse_mode="Markdown"), survival line first.
"""
from __future__ import annotations

import logging

from ..contracts import DDMemo, Fact, TokenRef
from .. import cg, survival
from . import api, story, trend
from .facts import gather
from .links import find_url, read_link
from .memo import render
from .resolve import TokenNotFound, resolve as _resolve

__all__ = ["resolve_token", "build_memo", "TokenNotFound", "find_url", "read_link"]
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
    except cg.QuotaExceeded:
        raise
    except Exception as e:   # the memo is still useful without odds
        err = "CoinGecko isn't answering" if isinstance(e, cg.DataUnavailable) else "something went wrong"
        log.warning("survival failed for %s: %s: %s", token.address, type(e).__name__, e)
    api.start_counting_failures()
    snap = gather(token)
    missing = list(api.failures())                    # a missing story or trend is not a missing check
    if not snap.facts and missing:
        raise cg.DataUnavailable("CoinGecko isn't answering right now.")
    lore = story.begin(token)
    buzz = None
    try:
        buzz = trend.look(token)
    except cg.QuotaExceeded:
        raise
    except Exception:
        log.exception("trend failed for %s", token.address)
    md, how = render(snap, odds, res.alternatives, res.note, err)
    log.info("memo for %s written by %s", token.address, how)
    return DDMemo(token=token, markdown=md, facts=snap.facts + [Fact(f"Red flag: {f.label}", f.value, f.source) for f in snap.flags],
                  survival=odds, quote=quote,
                  is_stub=False, incomplete=bool(missing), lore=lore(), trend=buzz)
