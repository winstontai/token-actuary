"""Survival odds and the insurance quote.

Public API (signatures are a contract; keep them):
    get_survival_odds(token: TokenRef) -> SurvivalOdds
    quote_insurance(token: TokenRef, coverage_usd: float, days: int = 30) -> InsuranceQuote
    after_doubling(token: TokenRef) -> AfterDoubling | None

A live token is described by what it looks like today and compared with past tokens that
looked the same (cells in tables/*.json, counted by scripts/fit_survival.py):
  listed on CoinGecko for 30+ days   market cap, daily volume, fall from peak
  younger or unlisted                age and the last day's volume, against past Solana launches
The definitions of "dead" and "halves" are in model.py, the backtest is in FINDINGS.md.

Both raise cg.DataUnavailable when CoinGecko can't be reached: an outage must never look
like a bad (or good) token. 3-4 API calls per token, cached in-process for 10 minutes.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from statistics import median

from .. import cg
from ..contracts import AfterDoubling, InsuranceQuote, Source, SurvivalOdds, TokenRef
from ..limits import TTLCache
from . import model as M

TABLES_DIR = Path(__file__).resolve().parent / "tables"
LOADING = 1.25            # insurer's margin on top of the actuarially fair premium
CACHE_TTL = 600
SHOW_HORIZONS = (7, 30, 90)
LISTED_MIN_DAYS = 30         # CoinGecko history needed before a token is compared with listed coins
ESTABLISHED_DAYS = 365       # older, or bigger than these, is never compared with fresh launches
ESTABLISHED_CAP = 10e6
ESTABLISHED_RESERVE = 1e6
MAX_TURNOVER = 50            # daily volume above this many times the liquidity is not believed
WSOL = "So11111111111111111111111111111111111111112"
COIN_OF = {WSOL: "solana"}   # CoinGecko links this mint to an unrelated coin
_cache = TTLCache(200)


@lru_cache(maxsize=None)
def load_table(name: str) -> dict:
    return json.loads((TABLES_DIR / f"{name}.json").read_text(encoding="utf-8"))


def _float(x) -> float | None:
    try:
        return float(str(x)[:40]) if x not in (None, "") else None
    except ValueError:
        return None


def _last(rows: list | None) -> float | None:
    return next((float(r[1]) for r in reversed(rows or []) if r and r[1]), None)


# ---------------- live data ----------------

def _get(path: str, params: dict | None = None):
    """JSON, or None when CoinGecko does not know it. Anything else is an outage."""
    try:
        return cg.get(path, params)
    except cg.CoinGeckoError as e:
        if e.not_found:
            return None
        raise cg.DataUnavailable("CoinGecko isn't answering right now, so there are no odds to give.") from e


def _fetch(token: TokenRef) -> dict:
    key = (token.network, token.address)
    if hit := _cache.get(key, CACHE_TTL):
        return hit
    net, addr = token.network, token.address
    d: dict = {"token": {}, "pools": [], "info": None, "chart": None, "ohlcv": [], "notes": []}
    native = addr == token.coingecko_id               # bitcoin, ethereum...: no contract to look up
    if not native:
        if t := _get(f"/onchain/networks/{net}/tokens/{addr}", {"include": "top_pools"}):
            d["token"] = t["data"]["attributes"]
            d["pools"] = [p for p in t.get("included", []) if p.get("type") == "pool"]
        if i := _get(f"/onchain/networks/{net}/tokens/{addr}/info"):
            d["info"] = i["data"]["attributes"]
    cgid = (COIN_OF.get(addr) or token.coingecko_id or d["token"].get("coingecko_coin_id")
            or (d["info"] or {}).get("coingecko_coin_id"))
    if cgid:
        d["chart"] = _get(f"/coins/{cgid}/market_chart", {"vs_currency": "usd", "days": "max", "interval": "daily"})
        onchain, listed = _float(d["token"].get("price_usd")), _last((d["chart"] or {}).get("prices"))
        if onchain and listed and not 1 / 3 < onchain / listed < 3:
            d["chart"] = cgid = None
            d["notes"].append("CoinGecko links this contract to a coin with a very different price, so that coin's history was ignored")
    d["coingecko_id"] = cgid
    if d["pools"]:
        d["main_pool"] = d["pools"][0]["attributes"]["address"]
        o = _get(f"/onchain/networks/{net}/pools/{d['main_pool']}/ohlcv/day", {"limit": 1000})
        d["ohlcv"] = o["data"]["attributes"]["ohlcv_list"] if o else []
    _cache.put(key, d)
    return d


def chart_series(chart: dict | None) -> M.Daily | None:
    """CoinGecko market_chart -> Daily (one row per UTC day)."""
    prices = [p for p in (chart or {}).get("prices") or [] if p[1]]
    if not prices:
        return None
    vol_by = {int(t // 86400000): v for t, v in chart.get("total_volumes") or []}
    px_by = {int(t // 86400000): p for t, p in prices}
    rows = [[day * 86400, None, None, None, px, vol_by.get(day, 0) or 0] for day, px in px_by.items()]
    return M.daily_series(rows, datetime.fromtimestamp(prices[0][0] / 1000, timezone.utc))


def _describe(token: TokenRef, d: dict) -> dict:
    """What the token looks like today: status, age, the cells to compare it with, flags, sources."""
    now = datetime.now(timezone.utc)
    flags: list[str] = list(d["notes"])
    sources = [] if token.address == token.coingecko_id else [
        Source("GeckoTerminal token page", cg.token_page(token.network, token.address))]
    out = {"flags": flags, "sources": sources, "status": "alive", "keys": [], "table": None, "why": ""}

    listed = chart_series(d["chart"])
    pool_born = min((b for p in d["pools"] if (b := M.parse_ts(p["attributes"].get("pool_created_at")))), default=None)
    births = [b for b in (pool_born, listed and datetime(listed.start.year, listed.start.month, listed.start.day,
                                                         tzinfo=timezone.utc)) if b]
    out["age"] = age = (now - min(births)).total_seconds() / 86400 if births else 0.0
    if listed:
        sources.append(Source("CoinGecko coin page (price/volume history)", cg.coin_page(d["coingecko_id"])))
    if d.get("main_pool"):
        sources.append(Source("Main pool daily OHLCV (GeckoTerminal)", cg.pool_page(token.network, d["main_pool"])))
    if not births:
        out.update(status="unknown", why="no price history found")
        flags.append("NO ODDS: CoinGecko has no price history for this token")
        return out

    out["cap"] = cap = _last((d["chart"] or {}).get("market_caps"))
    reserve = _float(d["token"].get("total_reserve_in_usd"))
    use_listed = bool(listed and len(listed.close) > LISTED_MIN_DAYS)
    big = age > ESTABLISHED_DAYS or (cap or 0) >= ESTABLISHED_CAP or (reserve or 0) >= ESTABLISHED_RESERVE
    if listed and not use_listed and not d["ohlcv"]:
        # Trades on exchanges only, or no pool we can read: no candles says nothing about whether it trades.
        out.update(status="unknown", why=f"listed on CoinGecko for under {LISTED_MIN_DAYS} days, and no onchain trading to go by")
        flags.append(f"NO ODDS: CoinGecko has priced it for under {LISTED_MIN_DAYS} days and it has no onchain trading history")
        return out
    series = listed if use_listed else M.daily_series(d["ohlcv"], pool_born or min(births))
    complete = (now.date() - series.start).days

    alive_until = -1
    lp = d["token"].get("launchpad_details") or {}
    if not use_listed and lp.get("completed") and d.get("main_pool") == lp.get("migrated_destination_pool_address"):
        # the pool we read opened when the token left its launchpad: earlier days traded elsewhere
        if grad := M.parse_ts(lp.get("completed_at")):
            alive_until = (grad.date() - series.start).days
    if not use_listed and d["pools"] and (opened := M.parse_ts(d["pools"][0]["attributes"].get("pool_created_at"))):
        # the same when the biggest pool is younger than the token
        alive_until = max(alive_until, (opened.date() - series.start).days)
    dead = M.dead_days(series, alive_until, gaps_unknown=use_listed)
    if M.dead_now(dead, complete):
        if fall := M.collapse(series, complete):
            out.update(status="collapsed", why=f"{int(fall[0] * 1000) / 10:.1f}% below its peak")
            flags.append(f"ALREADY COLLAPSED: price is {int(fall[0] * 1000) / 10:.1f}% below its peak, but it still trades "
                         f"(about ${fall[1]:,.0f} a day). That is a past loss, not a forecast, so no forward odds are given")
        else:
            out.update(status="dead", why=f"almost no trading for {M.DEAD_RUN_DAYS}+ days")
            flags.append(f"DEAD RIGHT NOW: under ${M.DEAD_VOLUME_USD:,.0f} a day of trading for the last "
                         f"{M.DEAD_RUN_DAYS} days or more. Some coins do come back, but you may not be able to sell")
        return out
    if use_listed and M.is_pegged(series.close):
        out.update(status="pegged", why="its price barely moves")
        flags.append("NO ODDS: the price moved less than 10% in 90 days, like a stablecoin. Our odds come from coins "
                     "that float freely and would not apply")
        return out

    if use_listed:
        week = series.vol[max(0, complete - 7):complete] or series.vol[-1:]
        peak = max((c for c, v in zip(series.close, series.vol) if c and v >= M.DEAD_VOLUME_USD), default=0.0)
        price = next(c for c in reversed(series.close) if c)
        fall = max(0.0, 1 - price / peak) if peak else 0.0
        out.update(table="listed", keys=M.listed_keys(cap, median(week), fall))
        if fall >= 0.98:
            flags.append(f"already {int(fall * 1000) / 10:.1f}% below its peak: a small further fall takes it past 99%, "
                         "which we count as dying even while it still trades")
    elif big:
        why = (f"{age:.0f} days old" if age > ESTABLISHED_DAYS else f"${(cap or 0) / 1e6:,.0f}M market cap"
               if (cap or 0) >= ESTABLISHED_CAP else f"${(reserve or 0) / 1e6:,.1f}M pool liquidity")
        out.update(status="unknown", why="too established to compare with new launches, and CoinGecko has no history for it")
        flags.append(f"LOW CONFIDENCE: established token ({why}) without enough CoinGecko history to compare it "
                     "with; new-launch odds would not apply, so no odds are given")
    else:
        # the last 24 hours in the main pool, like the past launches; today's candle alone is only part of a day
        volume = _float(((d["pools"][0]["attributes"].get("volume_usd") or {}) if d["pools"] else {}).get("h24"))
        volume = max(series.vol[-2:], default=0.0) if volume is None else volume
        if reserve is not None and volume > MAX_TURNOVER * max(reserve, 1.0):
            flags.append(f"volume looks fake: ${volume:,.0f} traded in a day against only ${reserve:,.0f} of "
                         f"liquidity, so the odds assume ${MAX_TURNOVER * reserve:,.0f}")
            volume = MAX_TURNOVER * reserve
        out.update(table="solana", keys=M.launch_keys(max(1, int(age)), volume))
        if age < 1:
            flags.append("under a day old: compared with launches aged 1-2 days, so the odds are rough")
        if token.network != "solana":
            flags.append(f"cohort is Solana launches; {token.network} is not modelled separately")
    return out


def _snapshot(info: dict | None) -> list[str]:
    """Warnings read from the token's current settings. Facts only: we have no proof of how much
    each one changes the odds, because they are only known as of today."""
    s = M.snapshot_flags(info)
    out = []
    if s["honeypot"]:
        out.append("GeckoTerminal flags this token as a honeypot: you may not be able to sell")
    if s["mint_live"]:
        out.append("mint authority still live: more supply can be created")
    if s["freeze_live"]:
        out.append("freeze authority still live: holders' tokens can be frozen")
    if s["top10_pct"] is not None and s["top10_pct"] > 50:
        out.append(f"top-10 holders own {s['top10_pct']:.0f}%")
    if info is not None and not s["has_socials"]:
        out.append("no website or socials listed")
    return out


def _odds(token: TokenRef) -> tuple[SurvivalOdds, dict]:
    d = _fetch(token)
    c = _describe(token, d)
    flags = c["flags"] + ([] if token.address in COIN_OF else _snapshot(d["info"]))
    table = load_table(c["table"] or ("listed" if d["chart"] else "solana"))
    cell = None
    if c["keys"]:
        if key := M.pick_cell(table["cells"], c["keys"]):
            cell = table["cells"][key]
            c["died"], c["halved"] = M.cell_odds(cell, "died"), M.cell_odds(cell, "halved")
        else:
            c.update(status="unknown", why="too few past tokens looked like this one")
            flags.append(f"NO ODDS: fewer than {M.MIN_TOKENS} past tokens looked like this one")
    c["cell"] = cell
    curve = table["curve"]
    if cell:
        c["sources"].append(Source(f"Survival table: {cell['label']} (counted {table['meta']['generated_at'][:10]}; "
                                   f"{table['meta']['rule']})", table["meta"]["api_source"]))
    return SurvivalOdds(
        token=token,
        cohort_label=cell["label"] if cell else f"no comparison: {c['why']}",
        cohort_size=cell["tokens"]["30"] if cell else 0,
        alive_at={int(h): v for h, v in curve["alive_at"].items()},
        median_lifespan_days=curve["median_days"],
        age_days=round(c["age"], 1),
        conditional_alive={h: round(1 - p, 4) for h, p in c["died"].items() if h in SHOW_HORIZONS} if cell else {},
        drop_half={h: p for h, p in c["halved"].items() if h in SHOW_HORIZONS} if cell else {},
        money=M.cell_money(cell) if cell else {},
        hazard_flags=flags, sources=c["sources"], is_stub=False,
        curve_label=curve["label"], curve_size=curve["n"], status=c["status"]), c


def get_survival_odds(token: TokenRef) -> SurvivalOdds:
    return _odds(token)[0]


def after_doubling(token: TokenRef) -> AfterDoubling | None:
    """What happened to past tokens once they had doubled, or None when this token can't be compared."""
    odds, c = _odds(token)
    if not c["table"]:
        return None
    groups = load_table(c["table"])["after_doubling"]
    key = (M.launch_keys(max(1, int(c["age"])), 0) if c["table"] == "solana" else M.listed_keys(c["cap"], 0, 0))[0].split("|")[0]
    g = next((groups[k] for k in (key, "all") if groups.get(k, {}).get("30", {}).get("tokens", 0) >= M.MIN_TOKENS), None)
    if not g:
        return None
    return AfterDoubling({int(h): x["median"] for h, x in g.items()}, round(g["30"]["lost_it_all"] / g["30"]["n"], 4), g["30"]["tokens"])


def quote_insurance(token: TokenRef, coverage_usd: float, days: int = 30) -> InsuranceQuote:
    odds, c = _odds(token)
    name = token.symbol or "this token"
    if not c["cell"]:
        why = {"dead": f"{name} has had almost no trading for {M.DEAD_RUN_DAYS}+ days. Some coins come back, but you "
                       "may not be able to sell it now",
               "collapsed": f"{name} is already {c['why']}. It still trades, but the loss has happened",
               "pegged": f"{name} looks like a stablecoin, and our odds only fit coins whose price floats",
               }.get(odds.status, f"we can't judge {name}: {c['why']}")
        return InsuranceQuote(token=token, coverage_usd=coverage_usd, days=days, death_prob=0.0, premium_usd=0.0,
                              is_stub=False, explanation=f"NO QUOTE: {why}.")
    p, stretched = M.at_horizon(c["died"], days)
    premium = round(min(coverage_usd, coverage_usd * p * LOADING), 2)
    cell, measured = c["cell"], str(days) in c["cell"]["n"] and days in c["died"]
    basis = (f"{cell['died'][str(days)]:,} of {cell['n'][str(days)]:,} check-ins on {cell['tokens'][str(days)]:,} past "
             f"tokens like this died within {days} days" if measured else
             f"worked out from what happened to {cell['tokens']['30']:,} past tokens like this after "
             f"{' and '.join(str(h) for h in c['died'])} days" + (" and stretched further, so rough" if stretched else ""))
    return InsuranceQuote(
        token=token, coverage_usd=coverage_usd, days=days, death_prob=p, premium_usd=premium, is_stub=False,
        drop_half_prob=M.at_horizon(c["halved"], days)[0],
        explanation=(f"{basis[:1].upper() + basis[1:]}. Compared with: {cell['label']}. With a small safety margin that is "
                     f"{p:.2%}, so ${coverage_usd:,.0f} x {p:.2%} x {LOADING} (insurer's margin) = ${premium:,.2f}."))
