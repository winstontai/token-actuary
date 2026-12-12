"""Why-did-it-move notes (owned by the `moves` session).

Public API (signatures are a contract; keep them):
    detect_moves(tokens: list[TokenRef] | None = None, threshold_pct: float = 20.0) -> list[MoveEvent]
        tokens=None -> scan market-wide (top gainers/losers, trending pools)
    explain_move(event: MoveEvent) -> MoveNote
"""
from __future__ import annotations

from ..contracts import Fact, MoveEvent, MoveNote, Source, TokenRef


def detect_moves(tokens: list[TokenRef] | None = None, threshold_pct: float = 20.0) -> list[MoveEvent]:
    t = TokenRef(network="solana", address="STUB", symbol="STUB")
    return [MoveEvent(token=t, pct_change=42.0, window="1h", price_usd=0.0123)]


def explain_move(event: MoveEvent) -> MoveNote:
    driver = Fact("New pool opened", "Raydium SOL pair, $80k liquidity",
                  Source("STUB pool", "coingecko-api:/onchain/networks/solana/new_pools"))
    return MoveNote(
        event=event,
        markdown=f"*{event.token.symbol}* {event.pct_change:+.0f}% in {event.window} (STUB note)",
        drivers=[driver],
        survival_context="STUB: pumps like this at day 5 were followed by death within 14 days in 68% of cases.",
        is_stub=True,
    )
