"""Is somebody acting out the trading of a coin? Bots can fake volume, holders and a nice chart for a few hundred dollars.

Checked by eye against the charts of 279 hot coins on 2026-12-14; nearly half were staged, most of them on Solana. They give
themselves away: thousands of wallets buy and almost none sell, the same wallets buy and sell the same amount within
seconds, most trades are worth $1, or the price climbs like a staircase. Each limit is set well past the real coins seen.
`by_numbers` is free (the pool is already at hand); `by_trades` and `by_chart` cost a request each.
"""
from __future__ import annotations

import math
from collections import defaultdict

from .contracts import now_utc
from .dd.fmt import num, parse_ts

TOO_NEW, STOPPED_WHY = "too new to tell", "trading has stopped"       # left out, but nobody is accused of faking
TOO_NEW_H = 1.0              # nothing can be told from a coin's first hour
BUYERS_PER_SELLER = 3.0      # real coins: 0.8 to 2.5
STOPPED = 0.02               # last hour's trading as a share of the usual hour
FAKE_LIQUIDITY, NEW_H = 1_000_000, 14 * 24
MIN_TRADES = 50
SAME_WALLET, ONE_WALLET = 0.7, 0.5      # shares of the money traded
TINY_USD, TINY = 2.0, 0.6
MIN_CANDLES = 8
ALWAYS_UP, NO_WAY_BACK = 0.75, 0.25
WIPED_OUT = 0.15             # price left after one 15-minute candle


def by_numbers(pool: dict) -> str | None:
    """Why this pool's trading looks staged (or is over), None when nothing is wrong. `pool`: GeckoTerminal's attributes."""
    day = (pool.get("transactions") or {}).get("h24") or {}
    volume = pool.get("volume_usd") or {}
    traded, last_hour, liquid = num(volume.get("h24")) or 0, num(volume.get("h1")), num(pool.get("reserve_in_usd")) or 0
    born = parse_ts(pool.get("pool_created_at"))
    hours = (now_utc() - born).total_seconds() / 3600 if born else None
    if hours is not None and hours < TOO_NEW_H:
        return TOO_NEW
    buyers, sellers = num(day.get("buyers")), num(day.get("sellers"))
    if buyers is not None and sellers is not None and buyers >= BUYERS_PER_SELLER * max(1, sellers):
        return "many buy, almost nobody sells"
    if last_hour is not None and last_hour < STOPPED * traded / min(24, hours or 24):
        return STOPPED_WHY
    if hours is not None and hours < NEW_H and liquid > max(FAKE_LIQUIDITY, traded):
        return "liquidity too big for its trading"
    return None


def by_trades(trades: list[dict]) -> str | None:
    """`trades`: attributes of the latest trades (GeckoTerminal gives up to 300)."""
    if len(trades) < MIN_TRADES:
        return None
    sizes = [num(t.get("volume_in_usd")) or 0 for t in trades]
    money = sum(sizes)
    wallets: dict[str, dict[str, float]] = defaultdict(lambda: {"buy": 0.0, "sell": 0.0})
    for t, usd in zip(trades, sizes):
        if t.get("kind") in ("buy", "sell") and t.get("tx_from_address"):
            wallets[t["tx_from_address"]][t["kind"]] += usd
    if money <= 0 or not wallets:
        return None
    if sum(2 * min(w.values()) for w in wallets.values()) >= SAME_WALLET * money:
        return "the same wallets buy and sell the same amount"
    if max(sum(w.values()) for w in wallets.values()) >= ONE_WALLET * money:
        return "one wallet does most of the trading"
    if sum(s < TINY_USD for s in sizes) >= TINY * len(sizes):
        return "mostly $1 trades"
    return None


def by_chart(candles: list[list[float]]) -> str | None:
    """`candles`: [time, open, high, low, close, volume] per 15 minutes, any order."""
    moves = [math.log(c[4] / c[1]) for c in sorted(candles)[1:] if (c[1] or 0) > 0 and (c[4] or 0) > 0]     # the first is the launch
    if len(moves) < MIN_CANDLES:
        return None
    if min(moves) < math.log(WIPED_OUT):
        return "wiped out in minutes"
    up, down = sum(m for m in moves if m > 0), -sum(m for m in moves if m < 0)
    if sum(m > 0 for m in moves) >= ALWAYS_UP * len(moves) or (up > 0 and down < NO_WAY_BACK * up):
        return "the price only goes up"
    return None
