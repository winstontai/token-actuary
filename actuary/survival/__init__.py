"""Survival model (owned by the `survival` session).

Public API (signatures are a contract; keep them):
    get_survival_odds(token: TokenRef) -> SurvivalOdds
    quote_insurance(token: TokenRef, coverage_usd: float, days: int = 30) -> InsuranceQuote

Until the real model lands these return STUB values with is_stub=True so other
parts can build against them.
"""
from __future__ import annotations

from ..contracts import InsuranceQuote, Source, SurvivalOdds, TokenRef


def get_survival_odds(token: TokenRef) -> SurvivalOdds:
    return SurvivalOdds(
        token=token,
        cohort_label="STUB: Solana launches with < $10k day-1 volume",
        cohort_size=4212,
        alive_at={30: 0.21, 90: 0.09, 180: 0.04},
        median_lifespan_days=6.0,
        age_days=12.0,
        conditional_alive={7: 0.55, 30: 0.25},
        hazard_flags=["STUB: mint authority still live (halves 90-day odds)"],
        sources=[Source("STUB cohort table", "coingecko-api:/onchain/pools/megafilter")],
        is_stub=True,
    )


def quote_insurance(token: TokenRef, coverage_usd: float, days: int = 30) -> InsuranceQuote:
    p = 0.43
    return InsuranceQuote(
        token=token, coverage_usd=coverage_usd, days=days, death_prob=p,
        premium_usd=round(coverage_usd * p * 1.0, 2),
        explanation="STUB: 43% of similar tokens died within 30 days.", is_stub=True,
    )
