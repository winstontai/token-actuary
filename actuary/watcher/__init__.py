"""Wallet watcher and exit warnings (owned by the `moves` session).

Public API (signatures are a contract; keep them):
    get_holdings(wallet: str, network: str = "solana") -> list[Holding]
    check_wallet(wallet: str, network: str = "solana") -> list[ExitWarning]
"""
from __future__ import annotations

from ..contracts import ExitWarning, Holding, TokenRef


def get_holdings(wallet: str, network: str = "solana") -> list[Holding]:
    return [Holding(token=TokenRef(network=network, address="STUB", symbol="STUB"), amount=1e6, value_usd=512.0)]


def check_wallet(wallet: str, network: str = "solana") -> list[ExitWarning]:
    h = get_holdings(wallet, network)[0]
    return [ExitWarning(token=h.token, wallet=wallet, severity="warn",
                        reason="STUB: day 12, volume down 70% from peak",
                        prob_dead_within={7: 0.81}, is_stub=True)]
