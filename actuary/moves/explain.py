"""Drivers for "why did it move": each returns Facts with Source links, never raises.

Request cost per note (onchain token): token info, token pools, pool trades, pool
hourly OHLCV, category pools or coin+categories, insights: 5-7 requests, cached.
"""
from __future__ import annotations

import statistics
from datetime import datetime, timedelta, timezone

from .. import cg, survival
from ..contracts import Fact, MoveEvent, Source, TokenRef, chance
from ..text import same_address, token_text
from ._common import (category_page, cget, fmt_age, fmt_pct, fmt_pct_prob, fmt_price, fmt_usd, gt_category_page,
                      hours_since, num, parse_ts, short_addr, tx_page)

WINDOW_H = {"1h": 1, "6h": 6, "24h": 24}
NEW_POOL_LOOKBACK_H = 48          # pools / launchpad graduations newer than this count as "new"
LARGE_TRADE_MIN_USD = 5_000       # a trade is "large" if >= max(this, LARGE_TRADE_RESERVE_SHARE * pool liquidity)
LARGE_TRADE_RESERVE_SHARE = 0.01
INSIGHT_LOOKBACK_H = 72
WEEK_H = 168                      # the move is compared with the rest of its week
GENERIC_CATEGORY_WORDS = ("Ecosystem", "Portfolio", "Alpha", "Spotlight", "TGE", "Launchpad", "Binance", "Coinbase",
                          "Made in", "Proof of", "Governance")


def token_source(t: TokenRef) -> Source:
    if t.network == "coingecko":
        return Source(f"{t.symbol or t.address} on CoinGecko", cg.coin_page(t.coingecko_id or t.address))
    return Source(f"{t.symbol or short_addr(t.address)} on GeckoTerminal", cg.token_page(t.network, t.address))


def _rel_id(obj: dict, rel: str) -> str:
    return (((obj.get("relationships") or {}).get(rel) or {}).get("data") or {}).get("id", "")


class Context:
    """Everything fetched once per note and shared by the drivers."""

    def __init__(self, event: MoveEvent):
        self.event = event
        self.token = event.token
        self.hours = WINDOW_H[event.window]
        self.onchain = self.token.network != "coingecko" and bool(self.token.address)
        self.info: dict = {}
        self.pools: list[dict] = []
        self.dex_names: dict[str, str] = {}
        self.top: dict | None = None
        self.coingecko_id = self.token.coingecko_id
        self.errors: list[str] = []
        if self.onchain:
            self._load_onchain()

    def _load_onchain(self) -> None:
        t = self.token
        try:
            self.info = (cget(f"/onchain/networks/{t.network}/tokens/{t.address}/info", ttl=600)
                         .get("data") or {}).get("attributes") or {}
            self.coingecko_id = self.coingecko_id or self.info.get("coingecko_coin_id")
        except Exception as e:
            self.errors.append(f"token info: {e}")
        try:
            d = cget(f"/onchain/networks/{t.network}/tokens/{t.address}/pools", {"include": "dex", "page": 1}, ttl=120)
            self.dex_names = {x["id"]: (x.get("attributes") or {}).get("name", x["id"])
                              for x in d.get("included") or [] if x.get("type") == "dex"}
            self.pools = d.get("data") or []
            based = [p for p in self.pools if same_address(t.address, _rel_id(p, "base_token")[len(t.network) + 1:])]
            if based:
                self.top = max(based, key=lambda p: num(p["attributes"].get("reserve_in_usd")) or 0)
        except Exception as e:
            self.errors.append(f"token pools: {e}")

    @property
    def top_attrs(self) -> dict:
        return (self.top or {}).get("attributes") or {}

    @property
    def top_source(self) -> Source:
        a = self.top_attrs
        return Source(f"{token_text(a.get('name'), 40) or 'top'} pool", cg.pool_page(self.token.network, a["address"]))

    def dex_of(self, pool: dict) -> str:
        did = _rel_id(pool, "dex")
        return self.dex_names.get(did, did or "a DEX")


# ---------------------------------------------------------------- drivers

def category_facts(ctx: Context) -> list[Fact]:
    ev = ctx.event
    if ctx.coingecko_id:
        coin = cget(f"/coins/{ctx.coingecko_id}", {"localization": "false", "tickers": "false",
                                                   "community_data": "false", "developer_data": "false",
                                                   "market_data": "true"}, ttl=300)
        coin_24h = num((coin.get("market_data") or {}).get("price_change_percentage_24h"))
        names = coin.get("categories") or []
        if not names or coin_24h is None:
            return []
        cats = {c.get("name"): c for c in cget("/coins/categories", ttl=900)}
        rows = [cats[n] for n in names if n in cats and num(cats[n].get("market_cap_change_24h")) is not None]
        specific = [c for c in rows if not any(w in c["name"] for w in GENERIC_CATEGORY_WORDS)] or rows
        specific.sort(key=lambda c: num(c.get("market_cap")) or 0)
        facts = []
        for c in specific[:2]:
            chg = num(c["market_cap_change_24h"])
            facts.append(Fact(f"Sector: {c['name']} (24h market cap)",
                              f"sector {fmt_pct(chg)} vs {ctx.token.symbol or 'token'} {fmt_pct(coin_24h)}",
                              Source(f"CoinGecko {c['name']} category", category_page(c["id"]))))
        return facts
    cat_ids = ctx.info.get("gt_category_ids") or []
    cat_names = ctx.info.get("categories") or cat_ids
    if not cat_ids:
        return []
    cid, cname = cat_ids[0], cat_names[0] if cat_names else cat_ids[0]
    d = cget(f"/onchain/categories/{cid}/pools", {"sort": "h24_volume_usd_desc", "page": 1}, ttl=600)
    key = "h" + ev.window[:-1]
    own = {p["attributes"]["address"] for p in ctx.pools}
    vals = [v for p in d.get("data") or [] if p["attributes"]["address"] not in own
            and (v := num((p["attributes"].get("price_change_percentage") or {}).get(key))) is not None]
    if len(vals) < 5:
        return []
    med = statistics.median(vals)
    return [Fact(f"Sector: {cname} (median of top {len(vals)} pools by volume, {ev.window})",
                 f"sector {fmt_pct(med)} vs {ctx.token.symbol or 'token'} {fmt_pct(ev.pct_change)}",
                 Source(f"GeckoTerminal {cname} category", gt_category_page(cid)))]


def new_pool_facts(ctx: Context) -> list[Fact]:
    facts = []
    now = datetime.now(timezone.utc)
    lp = ctx.info.get("launchpad_details") or {}
    grad = parse_ts(lp.get("completed_at"))
    if lp.get("completed") and grad and (h := hours_since(grad, now)) is not None and h <= NEW_POOL_LOOKBACK_H:
        dest = lp.get("migrated_destination_pool_address")
        src = Source("graduation pool", cg.pool_page(ctx.token.network, dest)) if dest else token_source(ctx.token)
        cats = ", ".join(ctx.info.get("categories") or []) or "launchpad"
        facts.append(Fact("Launchpad graduation", f"graduated from {cats} {fmt_age(h)} ago", src))
    fresh = []
    for p in ctx.pools:
        created = parse_ts(p["attributes"].get("pool_created_at"))
        h = hours_since(created, now)
        if h is not None and h <= NEW_POOL_LOOKBACK_H:
            fresh.append((h, p))
    fresh.sort(key=lambda x: x[0])
    for h, p in fresh[:2]:
        a = p["attributes"]
        facts.append(Fact("New pool",
                          f"{token_text(a.get('name'), 40)} on {ctx.dex_of(p)}, opened {fmt_age(h)} ago, "
                          f"liquidity {fmt_usd(num(a.get('reserve_in_usd')))}",
                          Source(f"{token_text(a.get('name'), 40)} pool", cg.pool_page(ctx.token.network, a["address"]))))
    if fresh:
        facts.append(Fact("Pools opened in last 48h", f"{len(fresh)} of {len(ctx.pools)} listed pools",
                          token_source(ctx.token)))
    return facts


def trade_facts(ctx: Context) -> list[Fact]:
    """Large trades and buy/sell imbalance."""
    if not ctx.top:
        return []
    a = ctx.top_attrs
    facts = []
    tx = (a.get("transactions") or {}).get("h" + ctx.event.window[:-1]) or {}
    if tx.get("buys") is not None and tx.get("sells") is not None:
        buys, sells = int(tx["buys"]), int(tx["sells"])
        share = buys / (buys + sells) if buys + sells else 0.5
        facts.append(Fact(f"Buys vs sells ({ctx.event.window}, top pool)",
                          f"{buys:,} buys / {sells:,} sells ({fmt_pct_prob(share)} buys); "
                          f"{int(tx.get('buyers') or 0):,} buyers / {int(tx.get('sellers') or 0):,} sellers",
                          ctx.top_source))
    d = cget(f"/onchain/networks/{ctx.token.network}/pools/{a['address']}/trades", ttl=60)
    trades = [t["attributes"] for t in d.get("data") or [] if not t["attributes"].get("is_anomalous")]
    since = datetime.now(timezone.utc) - timedelta(hours=ctx.hours)
    trades = [t for t in trades if (ts := parse_ts(t.get("block_timestamp"))) and ts >= since]
    if not trades:
        return facts
    times = [parse_ts(t["block_timestamp"]) for t in trades]
    span = fmt_age((max(times) - min(times)).total_seconds() / 3600)
    vol = {"buy": 0.0, "sell": 0.0}
    for t in trades:
        vol[t.get("kind", "buy")] = vol.get(t.get("kind", "buy"), 0.0) + (num(t.get("volume_in_usd")) or 0)
    total = vol["buy"] + vol["sell"]
    if total > 0:
        facts.append(Fact(f"Buy vs sell volume (last {len(trades)} trades, {span})",
                          f"{fmt_usd(vol['buy'])} bought vs {fmt_usd(vol['sell'])} sold "
                          f"({fmt_pct_prob(vol['buy'] / total)} buys)", ctx.top_source))
    cut = max(LARGE_TRADE_MIN_USD, LARGE_TRADE_RESERVE_SHARE * (num(a.get("reserve_in_usd")) or 0))
    big = sorted((t for t in trades if (num(t.get("volume_in_usd")) or 0) >= cut),
                 key=lambda t: -(num(t.get("volume_in_usd")) or 0))
    if big:
        nb = sum(1 for t in big if t.get("kind") == "buy")
        top = big[0]
        facts.append(Fact(f"Large trades (>= {fmt_usd(cut)}, last {span})",
                          f"{len(big)} large trades ({nb} buys, {len(big) - nb} sells); largest "
                          f"{top.get('kind')} {fmt_usd(num(top.get('volume_in_usd')))} by "
                          f"{short_addr(top.get('tx_from_address') or '?')}",
                          Source("largest trade tx", tx_page(ctx.token.network, top.get("tx_hash", "")))))
    return facts


def volume_facts(ctx: Context) -> list[Fact]:
    """Volume in the move window vs the pool's own hourly average over the prior week."""
    if not ctx.top:
        return []
    a, h = ctx.top_attrs, ctx.hours
    recent = num((a.get("volume_usd") or {}).get("h" + ctx.event.window[:-1]))
    if recent is None:
        return []
    d = cget(f"/onchain/networks/{ctx.token.network}/pools/{a['address']}/ohlcv/hour", {"limit": WEEK_H + 1}, ttl=300)
    candles = sorted(((d.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or [], key=lambda c: -c[0])
    # Hours without a trade have no candle, so the baseline is counted in hours, not in candles.
    age, now = hours_since(parse_ts(a.get("pool_created_at"))), datetime.now(timezone.utc).timestamp()
    start, end = now - WEEK_H * 3600, now - h * 3600
    prior = [c[5] for c in candles if start <= c[0] < end]
    if age is not None:
        hours = min(WEEK_H, age) - h
    else:
        hours = (end - max(start, min((c[0] for c in candles), default=end))) / 3600
    if hours < max(6, h):
        return [Fact(f"Volume ({ctx.event.window})", f"{fmt_usd(recent)}; pool is only {fmt_age(age)} old, "
                     "no baseline yet", ctx.top_source)]
    base = sum(prior) / hours * h
    if base <= 0:
        return []
    ratio = recent / base
    return [Fact(f"Volume{" spike" if ratio >= 1.5 else ""} ({ctx.event.window})",
                 f"{fmt_usd(recent)} vs {fmt_usd(base)} average per {ctx.event.window} over prior "
                 f"{fmt_age(hours)} ({ratio:.1f}x)", ctx.top_source)]


def holder_facts(ctx: Context) -> list[Fact]:
    hold = ctx.info.get("holders") or {}
    top10 = num((hold.get("distribution_percentage") or {}).get("top_10"))
    if not hold.get("count") or top10 is None:
        return []
    return [Fact("Holders", f"{int(hold['count']):,} holders; top 10 hold {top10:.1f}%",
                 token_source(ctx.token))]


def insight_facts(ctx: Context) -> list[Fact]:
    """CoinGecko AI Coin Insights (/insights?coin_id=...), Analyst+ plan; verified working 2026-12-13."""
    if not ctx.coingecko_id:
        return []
    rows = cget("/insights", {"coin_id": ctx.coingecko_id, "per_page": 5}, ttl=600) or []
    facts = []
    for r in rows:
        h = hours_since(parse_ts(r.get("posted_at")))
        if h is None or h > INSIGHT_LOOKBACK_H:
            continue
        facts.append(Fact(f"CoinGecko AI insight ({fmt_age(h)} ago)",
                          f"{r.get('title', '').strip()}: {r.get('description', '').strip()}",
                          Source("CoinGecko AI Coin Insights", cg.coin_page(ctx.coingecko_id))))
        if len(facts) == 2:
            break
    return facts


DRIVERS = (insight_facts, category_facts, new_pool_facts, trade_facts, volume_facts, holder_facts)


def gather(ctx: Context) -> list[Fact]:
    """All driver facts, ordered round-robin across drivers so a short note covers each kind."""
    groups: list[list[Fact]] = []
    for fn in DRIVERS:
        try:
            if facts := fn(ctx):
                groups.append(facts)
        except Exception as e:
            ctx.errors.append(f"{fn.__name__}: {e}")
    ordered: list[Fact] = []
    for i in range(max((len(g) for g in groups), default=0)):
        ordered += [g[i] for g in groups if i < len(g)]
    return ordered


# ---------------------------------------------------------------- survival

def survival_context(token: TokenRef) -> tuple[str | None, list[Source]]:
    try:
        o = survival.get_survival_odds(token)
    except Exception:
        return None, []
    if o.conditional_alive:
        halves = ", ".join(f"{chance(p, fmt_pct_prob)} within {d} days" for d, p in sorted(o.drop_half.items()))
        dies = ", ".join(f"{chance(1 - p, fmt_pct_prob)} within {d} days" for d, p in sorted(o.conditional_alive.items()))
        text = (f"compared with {o.cohort_size:,} past tokens that looked like it ({o.cohort_label}): "
                + (f"chance it halves or dies {halves}; " if halves else "") + f"chance it dies {dies}")
    else:
        text = o.cohort_label
    if o.hazard_flags:
        text += ". Flags: " + "; ".join(o.hazard_flags)
    if o.is_stub:
        text += " [preliminary survival model]"
    return text, list(o.sources)


def headline_fact(ev: MoveEvent) -> Fact:
    return Fact(f"Price change ({ev.window})", f"{fmt_pct(ev.pct_change)} to {fmt_price(ev.price_usd)}",
                token_source(ev.token))
