"""Wallet watcher and exit warnings (owned by the `moves` session).

Public API (signatures are a contract; keep them):
    get_holdings(wallet: str, network: str = "solana") -> list[Holding]
    check_wallet(wallet: str, network: str = "solana") -> list[ExitWarning]

Holdings: SPL balances via Solana JSON-RPC `getTokenAccountsByOwner` (Token and
Token-2022 programs) plus native SOL, on SOLANA_RPC_URL or the public mainnet RPC.
Prices: /onchain/simple/networks/solana/token_price (100 mints per request), then
/simple/token_price/solana for mints GeckoTerminal does not price (e.g. USDC).
Symbols: /onchain/networks/solana/tokens/multi (30 per request) for priced holdings.

check_wallet: one ExitWarning per checked holding (value >= MIN_VALUE_USD, not SOL
or a stablecoin, largest MAX_CHECKED by value), sorted exit > warn > watch.
Inputs per holding:
  p7, p30   P(dead within 7 / 30 days | alive today) = 1 - survival conditional_alive
  age       days since the token's oldest pool opened
  vol/peak  yesterday's volume / peak daily volume (top pool, last 90 days)
  drawdown  1 - price / highest price (top pool, last 90 days)
  liquidity summed reserve of pools where the token is base; trend = change vs the
            oldest snapshot we stored in the last 7 days (data/watcher/liquidity.json)

Thresholds (any one trigger sets the level):
  exit   p7 >= 0.60 | liquidity < $1k | liquidity trend <= -50%
         | (age >= 3d and vol/peak <= 0.05 and drawdown >= 0.90)
  warn   p7 >= 0.35 | p30 >= 0.60 | liquidity < $10k | liquidity trend <= -25%
         | (age >= 3d and vol/peak <= 0.20) | drawdown >= 0.70
         | already 99%+ below its all-time peak but still trading (no p7/p30 then)
  watch  everything else that was checked
Volume-vs-peak is ignored before day 3 (launch-day peaks always fade).
Volume-vs-peak alone never warns when P(dead within 30 days) < 5%: it only sees the top
pool, while the survival odds of listed coins already use volume from every venue.
Established tokens (liquidity >= $2M and age >= 180d) are capped at "watch".
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .. import cg, survival
from ..config import DATA_DIR
from ..contracts import ExitWarning, Holding, Source, TokenRef
from ..moves._common import (cget, fmt_age, fmt_pct, fmt_pct_prob, fmt_usd, hours_since, num, parse_ts, read_json,
                             write_json)
from . import rpc

MIN_VALUE_USD = 10.0      # smaller (or unpriced) holdings are dust: not shown, checked or alerted on
MAX_CHECKED = 15
MAX_PRICED_MINTS = 300

EXIT_P7, WARN_P7, WARN_P30 = 0.60, 0.35, 0.60
EXIT_LIQ_USD, WARN_LIQ_USD = 1_000.0, 10_000.0
EXIT_LIQ_TREND, WARN_LIQ_TREND = -0.50, -0.25
EXIT_VOL_VS_PEAK, WARN_VOL_VS_PEAK = 0.05, 0.20
EXIT_DRAWDOWN, WARN_DRAWDOWN = 0.90, 0.70
SAFE_P30 = 0.05
MIN_AGE_FOR_VOLUME_DAYS = 3.0
ESTABLISHED_LIQ_USD, ESTABLISHED_AGE_DAYS = 2_000_000.0, 180.0
LIQ_TREND_LOOKBACK = timedelta(days=7)

KNOWN = {
    rpc.WSOL_MINT: ("SOL", "Solana", "solana"),
    "EPjFWdd5AufqSSqeM2qN1xDKfzNfY4tT6D2AaMwh9i3K": ("USDC", "USD Coin", "usd-coin"),
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB": ("USDT", "Tether", "tether"),
}
EXCLUDED = set(KNOWN) | {
    "USD1ttGY1N17NEEHLmELoaybftRBUSErhqYiQzvEmuB",   # USD1
    "2b1kV6DkPAnxd5ixfnxCpjxmKwqjjaYmCZfHsFu24GXo",  # PYUSD
}
LIQ_PATH = DATA_DIR / "watcher" / "liquidity.json"
SEEN_PATH = DATA_DIR / "watcher" / "seen.json"     # holdings worth watching at the last scan

COLLAPSE_DROP = 0.50                    # price fall from the remembered high that counts as a collapse
COLLAPSE_HIGH_WINDOW = timedelta(hours=24)
SEEN_TTL = timedelta(days=7)            # forget holdings not seen for this long
NO_PRICE_SCANS = 3                      # scans in a row without a price before we call it dead (API gaps)
SEVERITY_ORDER = {"exit": 0, "warn": 1, "watch": 2}


# ---------------------------------------------------------------- holdings

def _price_onchain(mints: list[str]) -> dict[str, float]:
    out: dict[str, float] = {}
    for i in range(0, len(mints), 100):
        d = cget(f"/onchain/simple/networks/solana/token_price/{','.join(mints[i:i + 100])}", ttl=60)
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


def _metadata(mints: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for i in range(0, len(mints), 30):
        d = cget(f"/onchain/networks/solana/tokens/multi/{','.join(mints[i:i + 30])}", ttl=600)
        for x in d.get("data") or []:
            a = x.get("attributes") or {}
            out[a.get("address")] = a
    return out


def get_holdings(wallet: str, network: str = "solana") -> list[Holding]:
    if network != "solana":
        raise ValueError("wallet holdings are only supported on solana")
    balances = rpc.token_balances(wallet)
    sol = rpc.sol_balance(wallet)
    if sol > 0:
        balances[rpc.WSOL_MINT] = balances.get(rpc.WSOL_MINT, 0.0) + sol
    mints = sorted(balances, key=lambda m: (m not in KNOWN, m))[:MAX_PRICED_MINTS]
    prices = _price_onchain(mints) if mints else {}
    missing = [m for m in mints if m not in prices]
    if missing:
        try:
            prices.update(_price_listed(missing))
        except Exception:
            pass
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


# ---------------------------------------------------------------- pattern

def _liq_trend(address: str, liquidity: float | None, now: datetime) -> tuple[float | None, datetime | None]:
    """Store a snapshot and return (change vs oldest snapshot within the lookback, its time)."""
    if liquidity is None:
        return None, None
    snaps = read_json(LIQ_PATH, {})
    rows = [r for r in snaps.get(address, []) if now - datetime.fromisoformat(r[0]) <= LIQ_TREND_LOOKBACK]
    trend = base_at = None
    old = [r for r in rows if now - datetime.fromisoformat(r[0]) >= timedelta(hours=1)]
    if old and old[0][1] > 0:
        trend, base_at = liquidity / old[0][1] - 1, datetime.fromisoformat(old[0][0])
    if not rows or now - datetime.fromisoformat(rows[-1][0]) >= timedelta(minutes=30):
        rows.append([now.isoformat(), liquidity])
    snaps[address] = rows
    write_json(LIQ_PATH, snaps)
    return trend, base_at


def token_pattern(token: TokenRef, now: datetime | None = None) -> dict:
    """age_days, liquidity_usd, liq_trend, vol_vs_peak, drawdown, pool (address) for a Solana token."""
    now = now or datetime.now(timezone.utc)
    d = cget(f"/onchain/networks/{token.network}/tokens/{token.address}/pools", {"page": 1}, ttl=600)
    pools = d.get("data") or []
    based = [p for p in pools if ((((p.get("relationships") or {}).get("base_token") or {}).get("data") or {})
                                  .get("id", "")).split("_", 1)[-1] == token.address]
    ages = [h for p in pools if (h := hours_since(parse_ts(p["attributes"].get("pool_created_at")), now)) is not None]
    out = {"age_days": max(ages) / 24 if ages else None, "liquidity_usd": None, "liq_trend": None,
           "liq_trend_since": None, "vol_vs_peak": None, "peak_volume": None, "last_volume": None,
           "drawdown": None, "pool": None}
    if not based:
        return out
    out["liquidity_usd"] = sum(num(p["attributes"].get("reserve_in_usd")) or 0 for p in based)
    top = max(based, key=lambda p: num(p["attributes"].get("reserve_in_usd")) or 0)
    out["pool"] = top["attributes"]["address"]
    out["liq_trend"], out["liq_trend_since"] = _liq_trend(token.address, out["liquidity_usd"], now)
    o = cget(f"/onchain/networks/{token.network}/pools/{out['pool']}/ohlcv/day", {"limit": 90}, ttl=1800)
    candles = sorted(((o.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or [], key=lambda c: -c[0])
    if len(candles) >= 2:
        full = candles[1:]
        peak = max(c[5] for c in full)
        out["peak_volume"], out["last_volume"] = peak, full[0][5]
        out["vol_vs_peak"] = full[0][5] / peak if peak > 0 else None
    if candles:
        high = max(c[2] for c in candles)
        price = num(top["attributes"].get("base_token_price_usd")) or candles[0][4]
        out["drawdown"] = max(0.0, 1 - price / high) if high > 0 else None
    return out


# ---------------------------------------------------------------- assessment

def assess(p7: float | None, p30: float | None, pat: dict, collapsed: bool = False) -> tuple[str, list[str]]:
    """Severity and the triggers that set it. Pure function (see thresholds in the module doc)."""
    age, liq, trend = pat.get("age_days"), pat.get("liquidity_usd"), pat.get("liq_trend")
    vvp, dd = pat.get("vol_vs_peak"), pat.get("drawdown")
    vol_ok = vvp is not None and age is not None and age >= MIN_AGE_FOR_VOLUME_DAYS
    exit_t, warn_t = [], ["collapsed"] if collapsed else []
    if p7 is not None and p7 >= EXIT_P7:
        exit_t.append("p7")
    elif p7 is not None and p7 >= WARN_P7:
        warn_t.append("p7")
    if p30 is not None and p30 >= WARN_P30:
        warn_t.append("p30")
    if liq is not None and liq < EXIT_LIQ_USD:
        exit_t.append("liquidity")
    elif liq is not None and liq < WARN_LIQ_USD:
        warn_t.append("liquidity")
    if trend is not None and trend <= EXIT_LIQ_TREND:
        exit_t.append("liq_trend")
    elif trend is not None and trend <= WARN_LIQ_TREND:
        warn_t.append("liq_trend")
    if vol_ok and vvp <= EXIT_VOL_VS_PEAK and dd is not None and dd >= EXIT_DRAWDOWN:
        exit_t.append("volume+drawdown")
    elif vol_ok and vvp <= WARN_VOL_VS_PEAK:
        warn_t.append("volume")
    if dd is not None and dd >= WARN_DRAWDOWN and "volume+drawdown" not in exit_t:
        warn_t.append("drawdown")
    if warn_t == ["volume"] and p30 is not None and p30 < SAFE_P30:
        warn_t = []
    sev = "exit" if exit_t else "warn" if warn_t else "watch"
    established = liq is not None and liq >= ESTABLISHED_LIQ_USD and age is not None and age >= ESTABLISHED_AGE_DAYS
    if established and sev != "watch":
        return "watch", ["established"] + exit_t + warn_t
    return sev, exit_t + warn_t


def _dead_pct(p: float) -> str:
    return "<1%" if 0 < p < 0.005 else fmt_pct_prob(p)


def _reason(token: TokenRef, sev: str, triggers: list[str], pat: dict, p7: float | None, p30: float | None,
            odds) -> str:
    parts = []
    if pat.get("age_days") is not None:
        parts.append(f"day {pat['age_days']:.0f}")
    if pat.get("vol_vs_peak") is not None:
        parts.append(f"top-pool volume yesterday {fmt_usd(pat['last_volume'])} = {fmt_pct_prob(pat['vol_vs_peak'])} "
                     f"of peak day {fmt_usd(pat['peak_volume'])}")
    if pat.get("liquidity_usd") is not None:
        liq = f"liquidity {fmt_usd(pat['liquidity_usd'])}"
        if pat.get("liq_trend") is not None:
            liq += f" ({fmt_pct(pat['liq_trend'] * 100)} since {fmt_age(hours_since(pat['liq_trend_since']))} ago)"
        parts.append(liq)
    if pat.get("drawdown") is not None:
        parts.append(f"price {fmt_pct(-pat['drawdown'] * 100)} from 90-day high")
    if p7 is not None:
        surv = f"similar tokens: {_dead_pct(p7)} dead within 7 days"
        if p30 is not None:
            surv += f", {_dead_pct(p30)} within 30"
        if odds is not None and odds.is_stub:
            surv += " [preliminary survival model]"
        parts.append(surv)
    if "collapsed" in triggers:
        parts.append("already 99%+ below its all-time peak but still trading: a past loss, not a forecast")
    if "established" in triggers:
        parts.append("established token, capped at watch")
    return "; ".join(parts) or "no pattern data"


def _short(triggers: list[str], pat: dict, p30: float | None, p7: float | None) -> str:
    """The two strongest triggers in a few words ("" when nothing fired)."""
    def down(x: float) -> str:
        return f"{x * 100:.0f}%"
    text = {
        "p7": lambda: f"{_dead_pct(p7)} chance it dies in 7 days",
        "p30": lambda: f"{_dead_pct(p30)} chance it dies in 30 days",
        "liquidity": lambda: f"only {fmt_usd(pat['liquidity_usd'])} liquidity",
        "liq_trend": lambda: f"liquidity down {down(-pat['liq_trend'])} this week",
        "volume+drawdown": lambda: f"main pool volume gone, price down {down(pat['drawdown'])}",
        "collapsed": lambda: "99%+ below its all-time high",
        "drawdown": lambda: f"price down {down(pat['drawdown'])} in 90 days",
        "volume": lambda: f"main pool volume down {down(1 - pat['vol_vs_peak'])}",
    }
    picked = [k for k in text if k in triggers]
    if "p7" in picked and "p30" in picked:
        picked.remove("p30")
    return ", ".join(text[k]() for k in picked[:2])


def check_holding(wallet: str, h: Holding) -> ExitWarning:
    t = h.token
    odds = None
    try:
        odds = survival.get_survival_odds(t)
    except Exception:
        pass
    cond = (odds.conditional_alive if odds else {}) or {}
    dead = {int(d): round(1 - float(p), 4) for d, p in sorted(cond.items())}
    p7, p30 = dead.get(7), dead.get(30)
    try:
        pat = token_pattern(t)
    except Exception:
        pat = {}
    sev, triggers = assess(p7, p30, pat, bool(odds and odds.collapsed))
    sources = [Source(f"{t.symbol or t.address} on GeckoTerminal", cg.token_page(t.network, t.address))]
    if pat.get("pool"):
        sources.append(Source("top pool (volume, price history)", cg.pool_page(t.network, pat["pool"])))
    if odds:
        sources += list(odds.sources)
    return ExitWarning(token=t, wallet=wallet, severity=sev, reason=_reason(t, sev, triggers, pat, p7, p30, odds),
                       prob_dead_within=dead, sources=sources, is_stub=False,
                       short="" if sev == "watch" else _short(triggers, pat, p30, p7))


def check_wallet(wallet: str, network: str = "solana") -> list[ExitWarning]:
    holdings = get_holdings(wallet, network)
    todo = [h for h in holdings if not is_dust(h)
            and h.token.address not in EXCLUDED][:MAX_CHECKED]
    warnings = [check_holding(wallet, h) for h in todo]
    warnings.sort(key=lambda w: SEVERITY_ORDER[w.severity])
    return warnings


# ---------------------------------------------------------------- collapses

def _dollars(x: float) -> str:
    return "under $0.01" if x < 0.01 else f"${x:,.2f}"


def find_collapses(wallet: str, network: str, holdings: list[Holding],
                   now: datetime | None = None) -> list[ExitWarning]:
    """Holdings that were worth watching at an earlier scan and have since crashed into dust.

    Dust is skipped everywhere else, so without this a token that rugs between two scans
    would go silent. Reports each crash once. Not reported: tokens sold or moved out (balance
    down by more than half), holdings that merely drifted under the limit, and short price gaps.
    Call once per scan: it updates SEEN_PATH."""
    now = now or datetime.now(timezone.utc)
    state = read_json(SEEN_PATH, {})
    key = f"{network}:{wallet}"
    before, after, out = state.get(key, {}), {}, []
    for h in holdings:
        t = h.token
        if t.address in EXCLUDED:
            continue
        prev = before.get(t.address)
        if prev and now - datetime.fromisoformat(prev["seen"]) > SEEN_TTL:
            prev = None
        if not is_dust(h):
            price = h.value_usd / h.amount
            high, high_at = price, now.isoformat()
            if prev and prev["high"] > price and now - datetime.fromisoformat(prev["high_at"]) <= COLLAPSE_HIGH_WINDOW:
                high, high_at = prev["high"], prev["high_at"]
            after[t.address] = {"symbol": t.symbol, "name": t.name, "coingecko_id": t.coingecko_id,
                                "amount": h.amount, "high": high, "high_at": high_at,
                                "seen": now.isoformat(), "no_price": 0}
            continue
        if not prev or h.amount < prev["amount"] * 0.5:
            continue
        was = prev["high"] * h.amount
        ago = fmt_age(hours_since(datetime.fromisoformat(prev["high_at"]), now))
        if h.value_usd is None:
            if prev["no_price"] + 1 < NO_PRICE_SCANS:
                after[t.address] = {**prev, "no_price": prev["no_price"] + 1}
                continue
            reason = f"this holding was worth {_dollars(was)} {ago} ago and no longer has a market price"
        else:
            drop = 1 - h.value_usd / was
            if drop < COLLAPSE_DROP:
                continue
            reason = f"this holding went from {_dollars(was)} to {_dollars(h.value_usd)} in {ago} ({fmt_pct(-drop * 100)})"
        token = TokenRef(network=network, address=t.address, symbol=t.symbol or prev["symbol"],
                         name=t.name or prev["name"], coingecko_id=t.coingecko_id or prev["coingecko_id"])
        out.append(ExitWarning(token=token, wallet=wallet, severity="exit", reason=reason, prob_dead_within={},
                               sources=[Source(f"{token.symbol or token.address} on GeckoTerminal",
                                               cg.token_page(network, t.address))], is_stub=False))
    state[key] = after
    write_json(SEEN_PATH, {k: v for k, v in state.items() if k == key or any(
        now - datetime.fromisoformat(r["seen"]) <= SEEN_TTL for r in v.values())})
    return out


__all__ = ["get_holdings", "check_wallet", "find_collapses", "is_dust", "MIN_VALUE_USD"]
