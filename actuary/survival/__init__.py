"""Survival model (owned by the `survival` session).

Public API (signatures are a contract; keep them):
    get_survival_odds(token: TokenRef) -> SurvivalOdds
    quote_insurance(token: TokenRef, coverage_usd: float, days: int = 30) -> InsuranceQuote

Kaplan-Meier tables fitted by scripts/fit_survival.py live in tables/*.json.
A live token is classified by traits known by day 3 (launch venue, first-3-day
volume and price action) into the most specific cohort with enough tokens,
falling back to broader cohorts. Tokens older than the 1-year launch window
that are listed on CoinGecko use the "coins ever listed on CoinGecko" cohort.
Death rule: see model.py / FINDINGS.md. Costs 3-4 API calls per token (cached
in-process for 10 minutes, so get_survival_odds + quote_insurance cost the same).
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

from .. import cg
from ..contracts import InsuranceQuote, Source, SurvivalOdds, TokenRef
from . import model as M

TABLES_DIR = Path(__file__).resolve().parent / "tables"
LOADING = 1.25            # insurer's margin on top of the actuarially fair premium
MIN_AT_RISK = 30          # survivors needed at the token's age to trust a conditional
CACHE_TTL = 600
ESTABLISHED_MCAP = 10e6      # CoinGecko market cap above which a token is "established"
ESTABLISHED_RESERVE = 1e6    # or total pool liquidity (GeckoTerminal) above this
_cache: dict[tuple[str, str], tuple[float, dict]] = {}


@lru_cache(maxsize=None)
def load_table(name: str) -> dict | None:
    p = TABLES_DIR / f"{name}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


# ---------------- table math ----------------

def S_at(c: dict, t: float) -> float:
    S = c["S"]
    return S[min(int(max(0, t)), len(S) - 1)]


def at_risk(c: dict, a: int) -> float:
    """Approximate number of cohort tokens observed alive at age a."""
    if a > c.get("max_followup_days", len(c["S"]) - 1):
        return 0.0
    return c["n"] * S_at(c, a)


def conditional(c: dict, age: int, n_more: int) -> float | None:
    """P(alive at age+n_more | alive at age), None if the table can't say."""
    if age + n_more > len(c["S"]) - 1 or at_risk(c, age) < MIN_AT_RISK:
        return None
    s_a = S_at(c, age)
    return None if s_a <= 0 else round(min(1.0, S_at(c, age + n_more) / s_a), 4)


def cohort_chain(f: dict) -> list[str]:
    v, vb, pb = f.get("venue"), f.get("vol_bucket"), f.get("price_bucket")
    chain = []
    if vb:
        chain += [f"venue={v}|vol_bucket={vb}", f"vol_bucket={vb}|price_bucket={pb}", f"vol_bucket={vb}"]
    return chain + [f"venue={v}", "all"]


MIN_HZ_COINS = 20        # coins needed in a pooled hazard cell


def hazard_alive(t: dict, key: str, n_more: int) -> float | None:
    """P(alive n_more more days) from a pooled coin-month hazard cell of the listed table."""
    h = (t.get("hazards") or {}).get(key)
    if not h or h["n"] < MIN_HZ_COINS:
        return None
    stored = sorted(int(k) for k in h["alive_next"])
    if n_more in stored:
        return h["alive_next"][str(n_more)]
    up = [x for x in stored if x >= n_more]
    if not up:
        return None
    return round(h["alive_next"][str(up[0])] ** (n_more / up[0]), 4)  # constant-hazard scaling


def oldest_trusted_age(c: dict, n_more: int) -> int | None:
    """Largest age a with enough survivors and room for n_more days in the table."""
    for a in range(min(len(c["S"]) - 1 - n_more, c.get("max_followup_days", 0)), -1, -1):
        if at_risk(c, a) >= MIN_AT_RISK and S_at(c, a) > 0:
            return a
    return None


def _conditional_chain(table_name: str, chain: list[str], age: int, n_more: int
                       ) -> tuple[float | None, str | None, int | None]:
    """(P(alive n_more more days | alive at age), cohort label, age actually used).
    Exact match in the most specific cohort first; if no table has enough
    survivors at this age, assume the hazard stays at the oldest trusted age of
    the broadest cohort (pessimistic: hazard falls with age)."""
    cands = [(table_name, k) for k in chain]   # never mix launch and listed cohorts
    for tname, k in cands:
        t = load_table(tname)
        if t and k.startswith("hz:"):
            v = hazard_alive(t, k, n_more)
            if v is not None:
                return v, t["hazards"][k]["label"], None   # pooled over ages: no single age used
            continue
        if t and k in t["cohorts"]:
            v = conditional(t["cohorts"][k], age, n_more)
            if v is not None:
                return v, t["cohorts"][k]["label"], age
    for tname, k in reversed(cands):  # broadest cohort has the longest trusted tail
        t = load_table(tname)
        if t and k in t["cohorts"]:
            a = oldest_trusted_age(t["cohorts"][k], n_more)
            if a is not None and a < age:
                return conditional(t["cohorts"][k], a, n_more), t["cohorts"][k]["label"], a
    return None, None, None


def _float(x) -> float | None:
    try:
        return float(str(x)[:40]) if x not in (None, "") else None
    except ValueError:
        return None


def _last(rows: list | None) -> float | None:
    for r in reversed(rows or []):
        if r and r[1]:
            return float(r[1])
    return None


# ---------------- live data ----------------

def _fetch(token: TokenRef) -> dict:
    key = (token.network, token.address)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]
    net, addr = token.network, token.address
    d: dict = {"errors": [], "token": {}, "pools": [], "info": None, "chart": None, "ohlcv": []}
    try:
        t = cg.get(f"/onchain/networks/{net}/tokens/{addr}", {"include": "top_pools"})
        d["token"] = t["data"]["attributes"]
        d["pools"] = [p for p in t.get("included", []) if p.get("type") == "pool"]
    except Exception as e:
        d["errors"].append(f"token lookup failed ({e.__class__.__name__})")
    try:
        d["info"] = cg.get(f"/onchain/networks/{net}/tokens/{addr}/info")["data"]["attributes"]
    except Exception:
        pass
    cgid = token.coingecko_id or d["token"].get("coingecko_coin_id") or (d["info"] or {}).get("coingecko_coin_id")
    d["coingecko_id"] = cgid
    if cgid:
        try:
            d["chart"] = cg.get(f"/coins/{cgid}/market_chart",
                                {"vs_currency": "usd", "days": "max", "interval": "daily"})
        except Exception:
            pass
    if d["pools"]:
        d["main_pool"] = d["pools"][0]["attributes"]["address"]
        try:
            d["ohlcv"] = cg.get(f"/onchain/networks/{net}/pools/{d['main_pool']}/ohlcv/day",
                                {"limit": 1000})["data"]["attributes"]["ohlcv_list"]
        except Exception:
            pass
    _cache[key] = (time.time(), d)
    return d


def chart_series(chart: dict | None) -> M.Daily | None:
    """CoinGecko market_chart -> Daily (one row per UTC day)."""
    prices = (chart or {}).get("prices") or []
    if not prices:
        return None
    vol_by = {int(t // 86400000): v for t, v in chart.get("total_volumes") or []}
    px_by = {int(t // 86400000): p for t, p in prices}
    rows = [[day * 86400, None, None, None, px, vol_by.get(day, 0) or 0] for day, px in px_by.items()]
    born = datetime.fromtimestamp(prices[0][0] / 1000, timezone.utc)
    return M.daily_series(rows, born)


def _classify(token: TokenRef, d: dict) -> dict:
    """Cohort keys, age, features and flags for a fetched token."""
    now = datetime.now(timezone.utc)
    out: dict = {"flags": [f"data gap: {e}; using the broadest cohort" for e in d["errors"]],
                 "sources": [Source("GeckoTerminal token page", cg.token_page(token.network, token.address))]}
    pools = d["pools"]
    pool_born = min((M.parse_ts(p["attributes"].get("pool_created_at")) for p in pools
                     if p["attributes"].get("pool_created_at")), default=None)
    born = pool_born
    first = min(pools, key=lambda p: p["attributes"].get("pool_created_at") or "9") if pools else None
    cs = chart_series(d.get("chart"))
    if cs:
        cg_born = datetime(cs.start.year, cs.start.month, cs.start.day, tzinfo=timezone.utc)
        if born is None or cg_born < born:   # top_pools miss long-gone early pools (e.g. BONK)
            born = cg_born
        out["sources"].append(Source("CoinGecko coin page (price/volume history)", cg.coin_page(d["coingecko_id"])))
    age = (now - born).total_seconds() / 86400 if born else 0.0
    out["age"] = age
    mcap = _last((d.get("chart") or {}).get("market_caps"))
    reserve = _float(d["token"].get("total_reserve_in_usd"))
    out["established"] = established = bool(
        age > 365 or (mcap or 0) >= ESTABLISHED_MCAP or (reserve or 0) >= ESTABLISHED_RESERVE)
    out["mcap"], out["reserve"] = mcap, reserve
    alive_until = -1
    out["low_confidence"] = False

    if established:
        # never price an established token off the pump-launch cohort
        why = (f"{age:.0f} days old" if age > 365 else
               f"${(mcap or 0) / 1e6:,.0f}M market cap" if (mcap or 0) >= ESTABLISHED_MCAP else
               f"${(reserve or 0) / 1e6:,.1f}M pool liquidity")
        out["features"] = {}
        if load_table("listed") and cs:
            out["table"] = "listed"
            out["chain"] = (M.hazard_keys(age, mcap) + M.mcap_keys(age, d.get("chart")) + ["all"])
            series = cs
        else:
            out["table"] = None
            out["low_confidence"] = True
            out["chain"] = []
            series = cs or M.daily_series(d.get("ohlcv") or [], pool_born or now)
            out["flags"].append(
                f"LOW CONFIDENCE: established token ({why}) but no CoinGecko history"
                f"{'' if load_table('listed') else ' table'} to compare it with; "
                "launch-cohort odds would not apply, so no survival odds are given")
    else:
        out["table"] = "solana"
        # launch traits from the main pool, aligned to the token's first pool; aggregated
        # CoinGecko volume (all venues) is the better input for the death check when listed
        pool_series = M.daily_series(d.get("ohlcv") or [], pool_born or now)
        series = cs or pool_series
        dex = first["relationships"]["dex"]["data"]["id"] if first else None
        lp = d["token"].get("launchpad_details") or {}
        # main pool is the graduation destination and the token is older than it: the
        # series misses the bonding-curve phase (traded alive, in another pool)
        main_born = M.parse_ts(d["pools"][0]["attributes"].get("pool_created_at")) if pools else None
        grad_at = M.parse_ts(lp.get("completed_at")) if lp.get("completed") else None
        post_mig = bool(grad_at and main_born and pool_born and main_born > pool_born
                        and d.get("main_pool") == lp.get("migrated_destination_pool_address"))
        f = M.early_features(pool_series, dex, lp or None, pool_born or now, post_mig)
        if post_mig and series is pool_series:
            alive_until = (grad_at.date() - pool_series.start).days
        out["features"] = f
        pool_traits_valid = bool(pools) and not (pool_born and born and born < pool_born - timedelta(days=M.EARLY_DAYS))
        out["chain"] = cohort_chain(f) if pool_traits_valid else ["all"]
        if pools and not pool_traits_valid:
            out["features"] = {}
            out["flags"].append("token is older than its current pools, so launch traits are unknown; "
                                "using the all-launch cohort")
        if d.get("main_pool"):
            out["sources"].append(Source("Main pool daily OHLCV (GeckoTerminal)",
                                         cg.pool_page(token.network, d["main_pool"])))
        if pools and age < M.EARLY_DAYS and f["vol_bucket"]:
            out["flags"].append(f"only {age:.1f} days old: first-3-day volume ({f['vol_bucket']}) "
                                "is still accumulating, so the cohort may be too pessimistic")
        if token.network != "solana":
            out["flags"].append(f"cohort is Solana launches; {token.network} is not modelled separately")

    dead = M.dead_days(series, alive_until)
    complete = max(0, (now.date() - series.start).days)
    dur, died = M.lifetime(dead, complete_days=complete)
    out["dead_now"] = bool(died and (d.get("ohlcv") or cs))
    fall = M.collapse(series, complete) if out["dead_now"] else None
    out["collapsed"] = bool(fall)
    if fall:
        out["flags"].append(f"ALREADY COLLAPSED: price is {int(fall[0] * 1000) / 10:.1f}% below its peak, which our rule counts "
                            f"as dead, but it still trades (about ${fall[1]:,.0f} a day). That is a past loss, "
                            "not a forecast, so no forward odds are given")
    elif out["dead_now"]:
        out["flags"].append(f"ALREADY DEAD by our rule since day {dur}: {M.DEAD_RUN_DAYS}+ straight days with "
                            f"< ${M.DEAD_VOLUME_USD:,.0f} volume or -99% from peak")

    snap = M.snapshot_flags(d.get("info"))
    hz = (load_table("solana") or {}).get("hazard_flags", {})

    def rel(flag: str) -> str:
        h = hz.get(flag) or {}
        if h.get("ratio_90") is None:
            return "too few cohort tokens with this flag to measure its effect"
        r = h["ratio_90"]
        if r >= 1:
            return (f"in our cohort it did NOT predict earlier death (tokens with it had {r:.2f}x the "
                    f"90-day survival, n={h['n_with']} vs {h['n_without']}; likely a snapshot artefact)")
        return (f"cohort tokens with it had {r:.2f}x the 90-day survival of those "
                f"without (n={h['n_with']} vs {h['n_without']})")

    if snap["mint_live"]:
        out["flags"].append(f"mint authority still live (snapshot): {rel('mint_live')}")
    if snap["freeze_live"]:
        out["flags"].append(f"freeze authority still live (snapshot): {rel('freeze_live')}")
    if snap["top10_pct"] is not None and snap["top10_pct"] > 50:
        out["flags"].append(f"top-10 holders own {snap['top10_pct']:.0f}% (snapshot): {rel('top10_over50')}")
    if d.get("info") is not None and not snap["has_socials"]:
        h = hz.get("has_socials") or {}
        msg = "no website or socials listed (snapshot)"
        if h.get("alive90_with"):
            r = h["alive90_without"] / h["alive90_with"]
            msg += (f": cohort tokens without socials had {r:.2f}x the 90-day survival of those with "
                    f"(n={h['n_without']} vs {h['n_with']})"
                    + ("; did NOT predict earlier death, likely a snapshot artefact" if r >= 1 else ""))
        out["flags"].append(msg)
    if snap["honeypot"]:
        out["flags"].append("GeckoTerminal flags this token as a honeypot")
    return out


def _odds(token: TokenRef) -> tuple[SurvivalOdds, dict]:
    c = _classify(token, _fetch(token))
    if c["low_confidence"]:
        c["cohort"] = None
        return SurvivalOdds(
            token=token, cohort_label="LOW CONFIDENCE: no comparable historical cohort",
            cohort_size=0, alive_at={}, median_lifespan_days=None, age_days=round(c["age"], 1),
            conditional_alive={}, hazard_flags=c["flags"], sources=c["sources"], is_stub=False), c
    table = load_table(c["table"])
    if table is None:
        raise RuntimeError("survival tables missing: run scripts/fit_survival.py")
    coh = next((table["cohorts"][k] for k in c["chain"] if k in table["cohorts"]), table["cohorts"]["all"])
    # for listed coins the headline cohort is the pooled hazard cell that drives the odds
    hz = next((table["hazards"][k] for k in c["chain"] if k.startswith("hz:") and k in table.get("hazards", {})
               and table["hazards"][k]["n"] >= MIN_HZ_COINS), None)
    age = int(c["age"])
    cond: dict[int, float] = {}
    flags = list(c["flags"])
    srcs: set[str] = set()
    extrap: set[int] = set()
    for n_more in () if c["collapsed"] else (7, 30, 90):
        v, src, used = (0.0, None, age) if c["dead_now"] else _conditional_chain(c["table"], c["chain"], age, n_more)
        if v is not None:
            cond[n_more] = v
            if src and src != coh["label"]:
                srcs.add(src)
            if used is not None and used < age:
                extrap.add(used)
    for s in sorted(srcs):
        if not s.startswith("CoinGecko-listed coins with") and not s.startswith("CoinGecko-listed coins aged"):
            flags.append(f"conditional odds at age {age}d come from a broader cohort: {s}")
    if extrap:
        flags.append(f"no cohort has enough survivors aged {age}d; conditional odds assume the hazard "
                     f"seen at age {max(extrap)}d (pessimistic, hazard falls with age)")
    meta = table["meta"]
    sources = c["sources"] + [Source(
        f"Survival table: {coh['label']} (Kaplan-Meier, fitted {meta['generated_at'][:10]}; "
        f"{meta['death_rule']['text']})", meta["api_source"])]
    horizons = (30, 90, 180, 365, 730, 1825) if c["table"] == "listed" else (7, 30, 90, 180, 365)
    odds = SurvivalOdds(
        token=token,
        cohort_label=hz["label"] if hz else coh["label"],
        cohort_size=hz["n"] if hz else coh["n"],
        alive_at={h: S_at(coh, h) for h in horizons if h < len(coh["S"])},
        median_lifespan_days=coh["median_days"],
        age_days=round(c["age"], 1),
        conditional_alive=cond,
        hazard_flags=flags,
        sources=sources,
        is_stub=False,
        curve_label=coh["label"] if hz else None,
        curve_size=coh["n"] if hz else None,
        collapsed=c["collapsed"],
    )
    c["cohort"] = coh
    return odds, c


def get_survival_odds(token: TokenRef) -> SurvivalOdds:
    return _odds(token)[0]


def quote_insurance(token: TokenRef, coverage_usd: float, days: int = 30) -> InsuranceQuote:
    odds, c = _odds(token)
    age = int(odds.age_days)
    name = token.symbol or "this token"
    if c["low_confidence"]:
        return InsuranceQuote(token=token, coverage_usd=coverage_usd, days=days, death_prob=0.0,
                              premium_usd=0.0, is_stub=False, explanation=(
                                  f"NO QUOTE: {name} is an established token and we have no comparable "
                                  "historical cohort to price it from."))
    if c["collapsed"]:
        return InsuranceQuote(token=token, coverage_usd=coverage_usd, days=days, death_prob=0.0,
                              premium_usd=0.0, is_stub=False, explanation=(
                                  f"NO QUOTE: {name} has already fallen 99%+ from its peak, which our model counts "
                                  "as dead. It still trades, but there is nothing left to insure against."))
    if c["dead_now"]:
        p_alive, basis = 0.0, None
    else:
        p_alive, basis, used = _conditional_chain(c["table"], c["chain"], age, days)
        if p_alive is None:  # horizon longer than any table: use from-launch odds
            p_alive, basis, used = S_at(c["cohort"], days), c["cohort"]["label"], 0
    p = round(1 - p_alive, 4)
    premium = round(min(coverage_usd, coverage_usd * p * LOADING), 2)
    if c["dead_now"]:
        expl = (f"Uninsurable: {name} already meets our death rule, so the premium is the full "
                f"${coverage_usd:,.0f} of cover.")
    else:
        who = (f"monthly check-ins of {basis}" if used is None else
               f"{basis} that were still alive at age {used} days")
        expl = (f"Among {who}, {p:.2%} died within the next {days} days, so ${coverage_usd:,.0f} of "
                f"cover costs ${coverage_usd:,.0f} x {p:.2%} x {LOADING} loading = ${premium:,.2f}.")
    return InsuranceQuote(token=token, coverage_usd=coverage_usd, days=days, death_prob=p,
                          premium_usd=premium, explanation=expl, is_stub=False)
