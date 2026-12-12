"""Due-diligence memo (owned by the `dd` session).

Public API (signatures are a contract; keep them):
    resolve_token(query: str, network: str | None = None) -> TokenRef
        query = ticker, CoinGecko id, or contract address
    build_memo(query: str, network: str | None = None) -> DDMemo
"""
from __future__ import annotations

from ..contracts import DDMemo, Fact, Source, TokenRef
from .. import survival


def resolve_token(query: str, network: str | None = None) -> TokenRef:
    return TokenRef(network=network or "solana", address=query, symbol="STUB", name="Stub Token")


def build_memo(query: str, network: str | None = None) -> DDMemo:
    token = resolve_token(query, network)
    odds = survival.get_survival_odds(token)
    quote = survival.quote_insurance(token, 1000)
    fact = Fact("Top-10 holder share", "62.4%", Source("STUB holders", "coingecko-api:/onchain/.../top_holders"))
    md = (f"*{token.symbol}* (STUB memo)\n"
          f"Survival: {odds.alive_at[90]:.0%} of {odds.cohort_size} similar launches alive at 90 days.\n"
          f"Top-10 holders: {fact.value}\n"
          f"Insurance: ${quote.premium_usd:.0f} to cover $1,000 for 30 days.")
    return DDMemo(token=token, markdown=md, facts=[fact], survival=odds, quote=quote, is_stub=True)
