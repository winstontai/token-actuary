"""Wallet watcher: what a wallet holds, how risky it looks, and what just went wrong.

    get_holdings(wallet, network="solana") -> list[Holding]
    check_wallet(wallet, network="solana") -> list[ExitWarning]     the /watch summary
    scan_wallet(wallet, network, memory, now) -> Scan               the background alerts

Holdings: SPL balances via Solana JSON-RPC (Token and Token-2022) plus native SOL, on
SOLANA_RPC_URL or the public RPC. Prices: CoinGecko onchain (100 mints per request), then
CoinGecko listed prices. Symbols and total liquidity: tokens/multi (30 per request).

Level of one holding (any one trigger sets it):
  exit   60%+ chance it dies within 7 days | almost no trading for a week
         | liquidity under $1k | liquidity down 50%+ against the last week
  warn   35%+ chance it dies within 7 days | 60%+ chance it halves within 30 days
         | liquidity under $10k | liquidity down 25%+ | already 99%+ below its peak
  watch  none of these

Background scan, per wallet and token (state in data/watcher/memory.json):
  - every scan reads only prices and liquidity, in batches (about 3 requests a wallet)
  - CRASH alert when the price is half or less of its high of the last 24 hours, or the price
    is gone and so is the liquidity. Checked against the token's pools first, so a gap or a
    bad tick in the price feed stays silent. Says so again only if it halves once more.
  - DRAINED alert when liquidity halves within a day
  - DOUBLED alert when the price is 2x what it was at the first scan (again at 4x, 8x...), seen twice
    in a row and confirmed by the pools. Says what past tokens did after doubling.
  - RISKIER alert when a holding's level gets worse than anything already reported. The full
    check costs about 5 requests, so it runs every RECHECK hours, or at once after a fall of
    25%+ in price or liquidity. What /watch already showed is not repeated.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .. import cg, survival
from ..config import DATA_DIR
from ..contracts import ExitWarning, Holding, Source, TokenRef, chance
from ..limits import TTLCache
from ..moves._common import cget, fmt_age, fmt_pct, fmt_pct_prob, fmt_usd, hours_since, num, parse_ts, read_json, write_json
from . import rpc

log = logging.getLogger(__name__)

MIN_VALUE_USD = 10.0      # smaller (or unpriced) holdings are dust: not shown, checked or alerted on
MAX_CHECKED = 15
MAX_LISTED_LOOKUPS = 300  # unpriced mints tried on the second price source (50 per request)

EXIT_P7, WARN_P7, WARN_HALF30 = 0.60, 0.35, 0.60
EXIT_LIQ_USD, WARN_LIQ_USD = 1_000.0, 10_000.0
EXIT_LIQ_TREND, WARN_LIQ_TREND = -0.50, -0.25
LIQ_TREND_LOOKBACK = timedelta(days=7)

KNOWN = {
    rpc.WSOL_MINT: ("SOL", "Solana", "solana"),
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v": ("USDC", "USDC", "usd-coin"),
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB": ("USDT", "Tether", "tether"),
}
EXCLUDED = set(KNOWN) | {
    "USD1ttGY1N17NEEHLmELoaybftRBUSErhqYiQzvEmuB",   # USD1
    "2b1kV6DkPAnxd5ixfnxCpjxmKwqjjaYmCZfHsFu24GXo",  # PYUSD
}
LIQ_PATH = DATA_DIR / "watcher" / "liquidity.json"
MEMORY_PATH = DATA_DIR / "watcher" / "memory.json"

HALVED = 0.50                           # price (or liquidity) against its 24h high that counts as a crash
HIGH_WINDOW = timedelta(hours=24)
RECHECK = timedelta(hours=6)            # full risk check of an unchanged holding
RECHECK_MOVE = 0.75                     # price or liquidity at this share of the last check: check again now
CALM = timedelta(days=3)                # a level must stay better this long before getting worse is news again
FORGET = timedelta(days=7)              # holdings not seen for this long
SEVERITY_ORDER = {"exit": 0, "warn": 1, "watch": 2}


# ---------------------------------------------------------------- holdings

_ever_priced: set[str] = set()
_no_price: dict[str, float] = {}        # mint -> when we last found no price anywhere
NO_PRICE_RETRY_S = 6 * 3600


_prices, _meta, _balances = TTLCache(20_000), TTLCache(5_000), TTLCache(500)
PREFETCH_TTL = 180                      # how long one scan's shared answers are reused by its wallets
MAX_TOKENS = 1500                       # exchanges and spam traps hold more: too costly to watch
_liq_lock = threading.Lock()


class WalletTooBig(ValueError):
    pass


def _cached_batches(cache: TTLCache, mints: list[str], ttl: float, fetch) -> dict:
    """fetch(mints) for the ones not looked up within ttl. A mint without an answer is remembered as None."""
    ask = [m for m in mints if cache.get(m, ttl) is None]
    found = fetch(ask) if ask else {}
    for m in ask:
        cache.put(m, (found.get(m),))
    return {m: v[0] for m in mints if (v := cache.get(m, ttl)) and v[0] is not None}


def prefetch(wallets: list[tuple[str, str]]) -> None:
    """Look up every watched wallet's tokens together: 100 per request instead of one wallet per request.
    Only a saving, so a failure is left for the wallet's own scan to meet again."""
    mints: set[str] = set()
    for wallet, network in wallets:
        try:
            if network == "solana":
                mints |= set(_token_amounts(wallet, PREFETCH_TTL))
        except Exception as e:
            log.info("prefetch: %s: %s", type(e).__name__, e)
    ask = sorted(m for m in mints if m in _ever_priced or time.time() - _no_price.get(m, 0) > NO_PRICE_RETRY_S)
    try:
        prices = _price_onchain(ask, PREFETCH_TTL)
        worth = {m for wallet, _ in wallets for m, n in (_balances.get(wallet, PREFETCH_TTL) or {}).items()
                 if m not in KNOWN and n * prices.get(m, 0) >= MIN_VALUE_USD}
        _metadata(sorted(worth), PREFETCH_TTL)
    except (cg.DataUnavailable, cg.CoinGeckoError) as e:
        log.info("prefetch: %s", e)


def _token_amounts(wallet: str, ttl: float = 20) -> dict[str, float]:
    if (hit := _balances.get(wallet, ttl)) is None:
        hit = rpc.token_balances(wallet)
        if len(hit) > MAX_TOKENS:
            raise WalletTooBig(f"That wallet holds {len(hit):,} different tokens, too many for me to check.")
        _balances.put(wallet, hit)
    return dict(hit)


def _price_onchain(mints: list[str], ttl: float = 60) -> dict[str, float]:
    return _cached_batches(_prices, mints, ttl, _fetch_prices)


def _fetch_prices(mints: list[str]) -> dict[str, float]:
    out: dict[str, float] = {}
    for i in range(0, len(mints), 100):
        d = cget(f"/onchain/simple/networks/solana/token_price/{','.join(mints[i:i + 100])}", ttl=0)
        for m, p in (((d.get("data") or {}).get("attributes") or {}).get("token_prices") or {}).items():
            if (v := num(p)) is not None:
                out[m] = v
    return out


def _price_listed(mints: list[str]) -> dict[str, float]:
    out: dict[str, float] = {}
    for i in range(0, len(mints), 50):
        d = cget("/simple/token_price/solana", {"contract_addresses": ",".join(mints[i:i + 50]),
                                                "vs_currencies": "usd"}, ttl=60)
        lower = {m.lower(): m for m in mints[i:i + 50]}
        for k, v in (d or {}).items():
            if (p := num((v or {}).get("usd"))) is not None:
                out[lower.get(k.lower(), k)] = p
    return out


def _metadata(mints: list[str], ttl: float = 600) -> dict[str, dict]:
    return _cached_batches(_meta, mints, ttl, _fetch_metadata)


def _fetch_metadata(mints: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for i in range(0, len(mints), 30):
        d = cget(f"/onchain/networks/solana/tokens/multi/{','.join(mints[i:i + 30])}", ttl=0)
        for x in d.get("data") or []:
            a = x.get("attributes") or {}
            out[a.get("address")] = a
    return out


def get_holdings(wallet: str, network: str = "solana", ttl: float = 60) -> list[Holding]:
    """ttl: how old (seconds) balances and prices may be."""
    if network != "solana":
        raise ValueError("wallet holdings are only supported on solana")
    balances = _token_amounts(wallet, ttl)
    sol = rpc.sol_balance(wallet)
    if sol > 0:
        balances[rpc.WSOL_MINT] = balances.get(rpc.WSOL_MINT, 0.0) + sol
    mints = sorted(balances, key=lambda m: (m not in KNOWN, m))
    ask = [m for m in mints if m in _ever_priced or time.time() - _no_price.get(m, 0) > NO_PRICE_RETRY_S]
    prices = _price_onchain(ask, ttl) if ask else {}
    missing = [m for m in ask if m not in prices][:MAX_LISTED_LOOKUPS]
    if missing:
        try:
            prices.update(_price_listed(missing))
            _no_price.update({m: time.time() for m in missing if m not in prices})
        except cg.CoinGeckoError:
            pass
    _ever_priced.update(prices)
    valued = [m for m in mints if m in prices and balances[m] * prices[m] >= MIN_VALUE_USD and m not in KNOWN]
    meta = _metadata(valued) if valued else {}
    holdings = []
    for m in mints:
        price = prices.get(m)
        if m in KNOWN:
            sym, name, cgid = KNOWN[m]
        else:
            a = meta.get(m) or {}
            sym, name, cgid = a.get("symbol"), a.get("name"), a.get("coingecko_coin_id")
        holdings.append(Holding(token=TokenRef(network="solana", address=m, symbol=sym, name=name, coingecko_id=cgid),
                                amount=balances[m], value_usd=None if price is None else balances[m] * price))
    holdings.sort(key=lambda h: -(h.value_usd if h.value_usd is not None else -1.0))
    return holdings


def is_dust(h: Holding) -> bool:
    return h.value_usd is None or h.value_usd < MIN_VALUE_USD


# ---------------------------------------------------------------- one token

def _liq_trend(address: str, liquidity: float | None, now: datetime) -> tuple[float | None, datetime | None]:
    """Store a snapshot and return (change vs oldest snapshot within the lookback, its time)."""
    if liquidity is None:
        return None, None
    with _liq_lock:                                   # /watch and the background scan share this file
        return _snapshot_liquidity(address, liquidity, now)


def _snapshot_liquidity(address: str, liquidity: float, now: datetime) -> tuple[float | None, datetime | None]:
    snaps = read_json(LIQ_PATH, {})
    for a in [a for a, r in snaps.items() if not r or now - datetime.fromisoformat(r[-1][0]) > LIQ_TREND_LOOKBACK]:
        del snaps[a]
    rows = [r for r in snaps.get(address, []) if now - datetime.fromisoformat(r[0]) <= LIQ_TREND_LOOKBACK]
    trend = base_at = None
    old = [r for r in rows if now - datetime.fromisoformat(r[0]) >= timedelta(hours=1)]
    if old and old[0][1] > 0:
        trend, base_at = liquidity / old[0][1] - 1, datetime.fromisoformat(old[0][0])
    if not rows or now - datetime.fromisoformat(rows[-1][0]) >= timedelta(minutes=30):
        rows.append([now.isoformat(), liquidity])
    snaps[address] = rows
    try:
        write_json(LIQ_PATH, snaps)
    except OSError:          # a locked file must not hide a drained pool
        pass
    return trend, base_at


def _pools(token: TokenRef, ttl: float) -> list[dict]:
    """Pools where the token is the base; [] when CoinGecko knows none. Raises on an outage."""
    try:
        d = cget(f"/onchain/networks/{token.network}/tokens/{token.address}/pools", {"page": 1}, ttl=ttl)
    except cg.CoinGeckoError as e:
        if e.not_found:
            return []
        raise
    return [p for p in d.get("data") or [] if ((((p.get("relationships") or {}).get("base_token") or {}).get("data") or {})
                                               .get("id", "")).split("_", 1)[-1] == token.address]   # Solana only, so case matters


def _reserve(pool: dict) -> float:
    return num(pool["attributes"].get("reserve_in_usd")) or 0.0


def token_pattern(token: TokenRef, now: datetime | None = None) -> dict:
    """age_days, liquidity_usd, liq_trend, pool (address of the biggest one)."""
    now = now or datetime.now(timezone.utc)
    pools = _pools(token, ttl=600)
    ages = [h for p in pools if (h := hours_since(parse_ts(p["attributes"].get("pool_created_at")), now)) is not None]
    out = {"age_days": max(ages) / 24 if ages else None, "liquidity_usd": None, "liq_trend": None,
           "liq_trend_since": None, "pool": None}
    if pools:
        out["liquidity_usd"] = sum(map(_reserve, pools))
        out["pool"] = max(pools, key=_reserve)["attributes"]["address"]
        out["liq_trend"], out["liq_trend_since"] = _liq_trend(token.address, out["liquidity_usd"], now)
    return out


def assess(p7: float | None, half30: float | None, pat: dict, status: str = "alive") -> tuple[str, list[str]]:
    """Severity and the triggers that set it. Pure function (thresholds in the module doc)."""
    liq, trend = pat.get("liquidity_usd"), pat.get("liq_trend")
    exit_t, warn_t = ["dead"] if status == "dead" else [], ["collapsed"] if status == "collapsed" else []
    if p7 is not None and p7 >= WARN_P7:
        (exit_t if p7 >= EXIT_P7 else warn_t).append("p7")
    elif half30 is not None and half30 >= WARN_HALF30:
        warn_t.append("half30")
    if liq is not None and liq < WARN_LIQ_USD:
        (exit_t if liq < EXIT_LIQ_USD else warn_t).append("liquidity")
    if trend is not None and trend <= WARN_LIQ_TREND:
        (exit_t if trend <= EXIT_LIQ_TREND else warn_t).append("liq_trend")
    return "exit" if exit_t else "warn" if warn_t else "watch", exit_t + warn_t


def _reason(pat: dict, odds) -> str:
    parts = []
    if pat.get("age_days") is not None:
        parts.append(f"{fmt_age(pat['age_days'] * 24)} old")
    if pat.get("liquidity_usd") is not None:
        liq = f"liquidity {fmt_usd(pat['liquidity_usd'])}"
        if pat.get("liq_trend") is not None:
            liq += f" ({fmt_pct(pat['liq_trend'] * 100)} since {fmt_age(hours_since(pat['liq_trend_since']))} ago)"
        parts.append(liq)
    if odds.conditional_alive:
        for what, d in (("halved or died", odds.drop_half), ("died", {k: 1 - v for k, v in odds.conditional_alive.items()})):
            if d:
                parts.append(f"of {odds.cohort_size:,} past tokens like it, "
                             + ", ".join(f"{chance(v, fmt_pct_prob)} {what} within {k} days" for k, v in sorted(d.items())))
    else:
        parts.append(odds.cohort_label)
    if odds.is_stub:
        parts.append("[preliminary survival model]")
    return "; ".join(parts)


def _short(triggers: list[str], pat: dict, p7: float | None, half30: float | None) -> str:
    """The two strongest triggers in a few words ("" when nothing fired)."""
    text = {
        "dead": lambda: "almost no trading for a week",
        "p7": lambda: f"{chance(p7, fmt_pct_prob)} chance it dies in 7 days",
        "liquidity": lambda: f"only {fmt_usd(pat['liquidity_usd'])} liquidity",
        "liq_trend": lambda: f"liquidity down {-pat['liq_trend'] * 100:.0f}% this week",
        "collapsed": lambda: "99%+ below its all-time high",
        "half30": lambda: f"{chance(half30, fmt_pct_prob)} chance it halves in 30 days",
    }
    return ", ".join(text[k]() for k in [k for k in text if k in triggers][:2])


def check_holding(wallet: str, h: Holding) -> ExitWarning:
    """Full check of one holding. Raises when CoinGecko can't be reached: "could not check" is
    neither a warning nor an all-clear."""
    t = h.token
    odds = survival.get_survival_odds(t)
    pat = token_pattern(t)
    dead = {int(d): round(1 - float(p), 4) for d, p in sorted(odds.conditional_alive.items())}
    p7, half30 = dead.get(7), odds.drop_half.get(30)
    sev, triggers = assess(p7, half30, pat, odds.status)
    sources = [Source(f"{t.symbol or t.address} on GeckoTerminal", cg.token_page(t.network, t.address))]
    if pat.get("pool"):
        sources.append(Source("biggest pool", cg.pool_page(t.network, pat["pool"])))
    return ExitWarning(token=t, wallet=wallet, severity=sev, reason=_reason(pat, odds), prob_dead_within=dead,
                       sources=sources + list(odds.sources), is_stub=odds.is_stub, short=_short(triggers, pat, p7, half30))


def _outage(e: Exception) -> bool:
    return isinstance(e, (cg.DataUnavailable, cg.CoinGeckoError))


def _worth_checking(holdings: list[Holding]) -> list[Holding]:
    return [h for h in holdings if not is_dust(h) and h.token.address not in EXCLUDED][:MAX_CHECKED]


def check_wallet(wallet: str, network: str = "solana", holdings: list[Holding] | None = None) -> list[ExitWarning]:
    """One ExitWarning per holding that could be checked, riskiest first. Holdings missing from the
    result were not checked. Raises only when none could be."""
    todo = _worth_checking(get_holdings(wallet, network) if holdings is None else holdings)
    out, failed = [], None
    for h in todo:
        try:
            out.append(check_holding(wallet, h))
        except Exception as e:
            if not _outage(e):
                raise
            failed = e
    if failed and not out:
        raise failed
    return sorted(out, key=lambda w: SEVERITY_ORDER[w.severity])


# ---------------------------------------------------------------- background scan

@dataclass
class Alert:
    kind: str                 # "crash" | "drained" | "doubled" | "riskier"
    warning: ExitWarning      # reason/short already say what happened
    value_usd: float | None = None


@dataclass
class Scan:
    holdings: list[Holding] = field(default_factory=list)
    alerts: list[Alert] = field(default_factory=list)


def load_memory() -> dict:
    return read_json(MEMORY_PATH, {})


def save_memory(memory: dict) -> None:
    write_json(MEMORY_PATH, memory)


def _t(x: str) -> datetime:
    return datetime.fromisoformat(x)


def _note(rec: dict, name: str, value: float, now: datetime) -> None:
    """Remember a price or liquidity reading as [time, value] points, about one an hour for a day.
    A rise only counts once two readings in a row show it, so one bad tick can't fake a crash later."""
    rows = rec.setdefault(name, [])
    steady = min(rec.get(name + "_last", value), value)
    rec[name + "_last"] = value
    if rows and steady >= rows[-1][1]:
        rows[-1] = [now.isoformat(), steady]          # still at (or above) this point: move it forward
    elif not rows or now - _t(rows[-1][0]) >= timedelta(hours=1):
        rows.append([now.isoformat(), steady])
    rec[name] = [r for r in rows if now - _t(r[0]) <= HIGH_WINDOW] or rows[-1:]


def _high(rec: dict, name: str, now: datetime) -> tuple[float, str] | None:
    """(highest value, how long ago) over the last day, or the last reading if that is older."""
    rows = rec.get(name) or []
    recent = [r for r in rows if now - _t(r[0]) <= HIGH_WINDOW] or rows[-1:]
    if not recent:
        return None
    at, value = max(recent, key=lambda r: r[1])
    return value, fmt_age(max(hours_since(_t(at), now), 1 / 60))


def _restart(rec: dict, name: str, value: float, now: datetime) -> None:
    rec.update({name: [[now.isoformat(), value]], name + "_last": value})


def _money(x: float) -> str:
    return "under $0.01" if x < 0.01 else f"${x:,.2f}" if x < 1000 else f"${x:,.0f}"


def scan_wallet(wallet: str, network: str, memory: dict, now: datetime | None = None) -> Scan:
    """Compare the wallet with what `memory` remembers and return what just went wrong. Updates
    `memory` in place: the caller saves it after the alerts are safely queued."""
    now = now or datetime.now(timezone.utc)
    key = f"{network}:{wallet}"
    scan = Scan(get_holdings(wallet, network, PREFETCH_TTL))        # may raise: then nothing is remembered or lost
    first_scan = key not in memory
    known: dict[str, dict] = memory.setdefault(key, {})
    live = {h.token.address: h for h in scan.holdings if h.token.address not in EXCLUDED}
    reserves = _reserves([a for a, h in live.items() if not is_dust(h)], network)
    checkable = {h.token.address for h in _worth_checking(scan.holdings)}

    for a, h in live.items():
        if a not in known and is_dust(h):
            continue
        rec = known.setdefault(a, {"seen": now.isoformat(), "new": True})
        t = h.token = TokenRef(network, a, h.token.symbol or rec.get("symbol"), h.token.name or rec.get("name"),
                               h.token.coingecko_id or rec.get("coingecko_id"))
        if now - _t(rec["seen"]) > FORGET:
            rec.clear()
            rec["new"] = True
        rec.update(symbol=t.symbol, name=t.name, coingecko_id=t.coingecko_id, seen=now.isoformat())
        try:
            alert = (_crash(wallet, h, rec, now) or _drained(wallet, h, rec, reserves.get(a), now)
                     or _doubled(wallet, h, rec, now))
            if not alert and a in checkable:
                alert = _riskier(wallet, h, rec, now, first_scan)
        except Exception as e:
            if not _outage(e):                        # one odd token must not cost the others their alerts
                log.exception("scan of %s failed", a)
            continue                                  # look again next scan, nothing was forgotten
        if alert:
            scan.alerts.append(alert)
    for a in [a for a, r in known.items() if now - _t(r["seen"]) > FORGET]:
        del known[a]
    return scan


def _reserves(mints: list[str], network: str) -> dict[str, float]:
    """Total liquidity per token, 30 per request."""
    out = {}
    for m, a in _metadata(mints, PREFETCH_TTL).items():      # a fall is confirmed with fresh pools
        if (v := num(a.get("total_reserve_in_usd"))) is not None:
            out[m] = v
    return out


def _warn(wallet: str, t: TokenRef, reason: str, short: str) -> ExitWarning:
    return ExitWarning(token=t, wallet=wallet, severity="exit", reason=reason, prob_dead_within={}, is_stub=False, short=short,
                       sources=[Source(f"{t.symbol or t.address} on GeckoTerminal", cg.token_page(t.network, t.address))])


def _crash(wallet: str, h: Holding, rec: dict, now: datetime) -> Alert | None:
    price = h.value_usd / h.amount if h.value_usd is not None else None
    seen = _high(rec, "price", now)
    if seen is None or seen[0] * h.amount < MIN_VALUE_USD or (price is not None and price > HALVED * seen[0]):
        if price is not None:
            _note(rec, "price", price, now)
        return None
    high, ago = seen
    # Looks like a crash. Ask the pools before saying so.
    pools = _pools(h.token, ttl=0)
    liquidity = sum(map(_reserve, pools))
    pool_price = num(max(pools, key=_reserve)["attributes"].get("base_token_price_usd")) if pools else None
    before = _high(rec, "liq", now)                   # a pool that was always tiny has not "gone"
    gone = liquidity < EXIT_LIQ_USD and (before is None or liquidity <= HALVED * before[0])
    if not gone and (pool_price is None or pool_price > HALVED * high * 1.1):
        return None                                   # a gap or a bad tick: the pools say it is fine
    if price is None and not gone:
        price = pool_price
    gone = liquidity < EXIT_LIQ_USD
    was = _money(high * h.amount)
    if price is None:
        short = f"your {was} has no market price any more"
    else:
        short = f"your {was} is now {_money(price * h.amount)} ({fmt_pct((price / high - 1) * 100)} in {ago})"
    left = (f"only {fmt_usd(liquidity)} of liquidity left, so you may not be able to sell" if gone
            else f"{fmt_usd(liquidity)} of liquidity left")
    # Start again from here: the next alert needs another halving. Nothing left, nothing more to say.
    _restart(rec, "price", price or 0.0, now)
    _restart(rec, "liq", liquidity, now)
    rec.update(level="exit", level_at=now.isoformat(), crashed_at=now.isoformat())
    return Alert("crash", _warn(wallet, h.token, f"{short}; {left}", short), h.value_usd)


def _drained(wallet: str, h: Holding, rec: dict, liquidity: float | None, now: datetime) -> Alert | None:
    if liquidity is None:
        return None
    seen = _high(rec, "liq", now)
    if seen is None or seen[0] < EXIT_LIQ_USD or liquidity > HALVED * seen[0]:
        _note(rec, "liq", liquidity, now)
        return None
    high, ago = seen
    liquidity = max(liquidity, sum(map(_reserve, _pools(h.token, ttl=0))))
    if liquidity > HALVED * high * 1.1:
        return None                                   # the pools disagree: a bad reading
    reason = f"liquidity fell from {fmt_usd(high)} to {fmt_usd(liquidity)} in {ago}, so selling may get hard"
    _restart(rec, "liq", liquidity, now)
    rec.update(level="exit", level_at=now.isoformat())
    return Alert("drained", _warn(wallet, h.token, reason, reason), h.value_usd)


def _doubled(wallet: str, h: Holding, rec: dict, now: datetime) -> Alert | None:
    if h.value_usd is None or not h.amount:
        return None
    price = h.value_usd / h.amount
    base = rec.setdefault("base", {"price": price, "at": now.isoformat()})      # what it cost when watching began
    steady, rec["base_last"] = min(rec.get("base_last", 0.0), price), price     # one odd reading is not a doubling
    if not base["price"] or is_dust(h):
        return None
    times = int(math.log2(max(steady / base["price"], 1.0)) + 1e-9)
    if times <= rec.get("doublings", 0):
        return None
    pools = _pools(h.token, ttl=0)                    # an emptied pool can show any price at all
    pool_price = num(max(pools, key=_reserve)["attributes"].get("base_token_price_usd")) if pools else None
    if sum(map(_reserve, pools)) < EXIT_LIQ_USD or pool_price is None or pool_price < 0.8 * price:
        return None
    then = survival.after_doubling(h.token)
    rec.update(doublings=times, doubled_at=now.isoformat())
    ratio = price / base["price"]
    short = "doubled" if times == 1 else f"is up {ratio:.0f}x"
    reason = (f"what you hold was worth {_money(base['price'] * h.amount)} when I first saw it "
              f"{fmt_age(max(hours_since(_t(base['at']), now), 1 / 60))} ago, and is now {_money(h.value_usd)}")
    if then and 30 in then.typical:
        reason += (f"; of {then.tokens:,} past tokens that doubled, {chance(then.lost_profit, fmt_pct_prob)} had lost all of "
                   f"that profit 30 days later. Typically $100 that had become $200 was worth ${100 * then.typical[30]:,.0f} by then")
    return Alert("doubled", _warn(wallet, h.token, reason, short), h.value_usd)


def _riskier(wallet: str, h: Holding, rec: dict, now: datetime, first_scan: bool) -> Alert | None:
    price = h.value_usd / h.amount
    checked = rec.get("checked")
    fell = checked and (price <= RECHECK_MOVE * checked["price"]
                        or (rec.get("liq_last") or 0) < RECHECK_MOVE * (checked["liq"] or 0))
    if checked and not fell and now - _t(checked["at"]) < RECHECK:
        return None
    w = check_holding(wallet, h)
    rec["checked"] = {"at": now.isoformat(), "price": price, "liq": rec.get("liq_last")}
    new, before = rec.pop("new", False), rec.get("level", "watch")
    worse = SEVERITY_ORDER[w.severity] < SEVERITY_ORDER[before]
    if not worse:
        if w.severity == before:
            rec["level_at"] = now.isoformat()         # still as bad: keep remembering that we said so
        elif now - _t(rec.get("level_at", now.isoformat())) > CALM:
            rec.update(level=w.severity, level_at=now.isoformat())
        return None
    rec.update(level=w.severity, level_at=now.isoformat())
    if first_scan or (new and w.severity != "exit"):
        return None                                   # /watch just showed it; a new buy is only news if it looks bad
    return Alert("riskier", w, h.value_usd)


def big_moves(memory: dict, wallets: list[tuple[str, str]], events: list, now: datetime | None = None) -> list:
    """The detected moves worth a message: one per token and direction a day, unless it has since
    grown by half again, and none right after a crash or doubled alert (which already said it)."""
    now = now or datetime.now(timezone.utc)
    said: dict = memory.setdefault("moves", {})
    for k in [k for k, r in said.items() if now - _t(r["at"]) > HIGH_WINDOW]:
        del said[k]
    out = []
    for e in events:
        a, up = e.token.address, e.pct_change > 0
        recs = [memory.get(f"{n}:{w}", {}).get(a, {}) for w, n in wallets]
        told = "doubled_at" if up else "crashed_at"
        if any(told in r and now - _t(r[told]) <= HIGH_WINDOW for r in recs):
            continue
        prev = said.get(f"{a}:{'up' if up else 'down'}")
        if prev and abs(e.pct_change) < 1.5 * prev["size"]:
            continue
        said[f"{a}:{'up' if up else 'down'}"] = {"at": now.isoformat(), "size": abs(e.pct_change)}
        out.append(e)
    return out


__all__ = ["get_holdings", "check_wallet", "scan_wallet", "big_moves", "prefetch", "WalletTooBig", "load_memory", "save_memory", "is_dust", "MIN_VALUE_USD"]
