"""Tool layer shared by the MCP server and the Telegram bot's Claude loop.

Each tool exists twice:
  * a "core" function returning contract dataclasses (used by the Telegram commands
    so they can render rich HTML), and
  * a tool handler returning a JSON-friendly dict (`contracts.to_dict`) for MCP
    clients and for Claude's tool-use loop.

Only the public part APIs are called here: dd.resolve_token, dd.build_memo,
survival.get_survival_odds, survival.quote_insurance, moves.detect_moves,
moves.explain_move, watcher.get_holdings, watcher.check_wallet, narratives.look. The one extra
data call is CoinGecko's onchain token price for `price_check`, made through the
shared `cg.get` client.
"""
from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from .. import cg, dd, moves, narratives, survival, watcher
from ..contracts import (DDMemo, ExitWarning, Holding, InsuranceQuote, MoveNote, Narrative, NarrativeReport,
                         Source, SurvivalOdds, TokenRef, chance, survival_chance, to_dict)

log = logging.getLogger(__name__)


class ToolInputError(ValueError):
    """Bad arguments from a caller (shown to the caller as-is)."""


# --------------------------------------------------------------------------- helpers

def pct(p: float | None) -> str:
    """0.093 -> '9.3%', 0.21 -> '21%', 0.004 -> '0.4%'."""
    if p is None:
        return "n/a"
    v = p * 100
    if v == 0 or abs(v) >= 10:
        return f"{v:.0f}%"
    return f"{v:.1f}%"


def usd(x: float | None) -> str:
    if x is None:
        return "n/a"
    if abs(x) >= 1:
        return f"${x:,.2f}"
    return f"${x:.6g}"


def _clean_query(query: str) -> str:
    q = (query or "").strip()
    if not q:
        raise ToolInputError("query is empty: pass a ticker, CoinGecko id, contract address or link.")
    if len(q) > (500 if "/" in q else 120):            # links can be long
        raise ToolInputError("query is too long.")
    return q


def _clean_network(network: str | None) -> str | None:
    n = (network or "").strip().lower()
    if not n:
        return None
    if not re.fullmatch(r"[a-z0-9_-]{2,40}", n):
        raise ToolInputError(f"network {network!r} is not a GeckoTerminal network id (e.g. 'solana', 'eth', 'base').")
    return n


_WALLET_RE = re.compile(r"^(0x[0-9a-fA-F]{40}|[1-9A-HJ-NP-Za-km-z]{32,44})$")


def clean_wallet(wallet: str) -> str:
    w = (wallet or "").strip()
    if not _WALLET_RE.match(w):
        raise ToolInputError("wallet must be a Solana address (base58, 32-44 chars) or an EVM 0x address.")
    return w


def _not_found(query: str, exc: Exception) -> str:
    return str(exc) if dd.find_url(query) else f"{exc} Check the spelling, or paste its contract address or a link to it."


def resolve(query: str, network: str | None = None) -> TokenRef:
    try:
        return dd.resolve_token(_clean_query(query), _clean_network(network))
    except dd.TokenNotFound as exc:
        raise ToolInputError(_not_found(query, exc)) from exc


_SOLANA_RE = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")


def wallet_in(text: str) -> str:
    """The address in "solscan.io/account/<wallet>", or the text itself."""
    url = dd.find_url(text)
    link = dd.read_link(url) if url else None
    return link.value if link and link.kind == "address" else text


# --------------------------------------------------------------------------- core (dataclasses)

def odds_for(query: str, network: str | None = None) -> SurvivalOdds:
    return survival.get_survival_odds(resolve(query, network))


def memo_for(query: str, network: str | None = None) -> DDMemo:
    try:
        return dd.build_memo(_clean_query(query), _clean_network(network))
    except dd.TokenNotFound as exc:
        raise ToolInputError(_not_found(query, exc)) from exc


def look_up(query: str) -> DDMemo | WalletReport:
    """For a message that is only a name, an address or a link: the token, or else the wallet."""
    try:
        return memo_for(query)
    except ToolInputError as exc:
        if not isinstance(exc.__cause__, dd.TokenNotFound):
            raise
        address = wallet_in(query.strip())
        if not _SOLANA_RE.fullmatch(address):
            raise
    report = wallet_report(address, maybe_token=False)
    if not report.holdings and not report.hidden:
        raise ToolInputError("I found no token at that address, and no tokens in it if it's a wallet.")
    return report


def quote_for(query: str, coverage_usd: float, days: int = 30, network: str | None = None) -> InsuranceQuote:
    try:
        coverage = float(coverage_usd)
        d = int(days)
    except (TypeError, ValueError, OverflowError):
        raise ToolInputError("coverage_usd must be a number and days a whole number.") from None
    if not 0 < coverage <= 10_000_000:
        raise ToolInputError("coverage_usd must be between 0 and 10,000,000.")
    if not 1 <= d <= 365:
        raise ToolInputError("days must be between 1 and 365.")
    return survival.quote_insurance(resolve(query, network), coverage, d)


def move_for(query: str, network: str | None = None, threshold_pct: float = 0.0) -> tuple[TokenRef, MoveNote | None]:
    """Biggest recent move for one token, explained. (token, None) when nothing moved."""
    token = resolve(query, network)
    events = moves.detect_moves([token], threshold_pct=float(threshold_pct), dedupe=False)
    if not events:
        return token, None
    event = max(events, key=lambda e: abs(e.pct_change))
    return token, moves.explain_move(event)


@dataclass
class WalletReport:
    wallet: str
    network: str
    holdings: list[Holding]
    warnings: list[ExitWarning]
    hidden: int = 0                   # holdings left out because they are under watcher.MIN_VALUE_USD

    @property
    def is_stub(self) -> bool:
        return any(w.is_stub for w in self.warnings)


def _token_at(address: str) -> TokenRef | None:
    try:
        return dd.resolve_token(address)
    except (dd.TokenNotFound, cg.DataUnavailable, cg.CoinGeckoError):      # not known: treat it as a wallet
        return None


def wallet_report(wallet: str, network: str = "solana", maybe_token: bool = True) -> WalletReport:
    w = clean_wallet(wallet)
    n = _clean_network(network) or "solana"
    if n != "solana":
        raise ToolInputError("only Solana wallets can be checked for now.")
    # Asked every time: people send coins to a token's own address by mistake, so it can look like a wallet.
    if maybe_token and (token := _token_at(w)):
        raise ToolInputError(f"That's a token ({token.symbol or 'no name'}), not a wallet. Use /dd for a token.")
    try:
        everything = watcher.get_holdings(w, n)
    except watcher.WalletTooBig as exc:
        raise ToolInputError(str(exc)) from exc
    kept = [h for h in everything if not watcher.is_dust(h)]
    return WalletReport(w, n, kept, watcher.check_wallet(w, n, everything), hidden=len(everything) - len(kept))


def narratives_now() -> NarrativeReport:
    return narratives.look()


def narrative_for(words: str) -> Narrative:
    report = narratives.look()
    if found := next((n for n in report.themes if n.id == words), None) or narratives.find(report, words[:60]):
        return found
    raise ToolInputError("I don't see that story among today's hot coins. Right now there is: "
                         + (", ".join(n.name for n in report.themes[:8]) or "nothing that stands out") + ".")


@dataclass
class PriceVerdict:
    token: TokenRef
    quoted_price_usd: float
    market_price_usd: float | None
    deviation_pct: float | None        # +3.2 means the quote is 3.2% above market
    verdict: str                       # "allow" | "warn" | "block"
    reason: str
    warn_pct: float
    block_pct: float
    sources: list[Source] = field(default_factory=list)
    is_stub: bool = False


def onchain_price(token: TokenRef) -> tuple[float | None, Source | None]:
    """CoinGecko onchain (GeckoTerminal) USD price, falling back to /simple/price for listed coins.
    (None, None) = CoinGecko answered and has no price. No answer raises: an outage is not a verdict on the quote."""
    outage: cg.CoinGeckoError | None = None

    def ask(path: str, params: dict | None = None) -> dict:
        nonlocal outage
        try:
            return cg.get(path, params) or {}
        except cg.CoinGeckoError as exc:
            log.info("price lookup failed for %s/%s: %s", token.network, token.address, exc)
            outage = outage if exc.not_found else exc
            return {}

    data = ask(f"/onchain/simple/networks/{token.network}/token_price/{token.address}")
    prices = ((data.get("data") or {}).get("attributes") or {}).get("token_prices") or {}
    for addr, value in prices.items():
        if addr.lower() == token.address.lower() and value not in (None, ""):
            return float(value), Source("CoinGecko onchain price", cg.token_page(token.network, token.address))
    if token.coingecko_id:
        data = ask("/simple/price", {"ids": token.coingecko_id, "vs_currencies": "usd"})
        if (value := (data.get(token.coingecko_id) or {}).get("usd")) is not None:
            return float(value), Source("CoinGecko price", cg.coin_page(token.coingecko_id))
    if outage:
        raise cg.DataUnavailable("CoinGecko isn't answering right now, so the quote could not be checked.") from outage
    return None, None


def price_verdict(query: str, quoted_price_usd: float, network: str | None = None,
                  warn_pct: float = 2.0, block_pct: float = 8.0) -> PriceVerdict:
    try:
        quoted = float(quoted_price_usd)
    except (TypeError, ValueError):
        raise ToolInputError("quoted_price_usd must be a number.") from None
    if not (math.isfinite(quoted) and quoted > 0):      # every comparison with NaN is False: it must not get a verdict
        raise ToolInputError("quoted_price_usd must be a positive number.")
    if not (0 < warn_pct < block_pct and math.isfinite(block_pct)):
        raise ToolInputError("need 0 < warn_pct < block_pct.")
    token = resolve(query, network)
    market, source = onchain_price(token)
    if market is None or market <= 0:
        return PriceVerdict(token, quoted, None, None, "warn",
                            "CoinGecko has no price for this token, so the quote cannot be checked. "
                            "Treat it as unverified.", warn_pct, block_pct)
    dev = (quoted - market) / market * 100
    side = "above" if dev > 0 else "below"
    base = f"Quote {usd(quoted)} is {abs(dev):.1f}% {side} the {source.label} {usd(market)}"
    if abs(dev) <= warn_pct:
        verdict, reason = "allow", f"{base}: within {warn_pct:g}%."
    elif abs(dev) <= block_pct:
        verdict, reason = "warn", (f"{base}: more than {warn_pct:g}%. "
                                   + ("Expect slippage or a thin pool." if dev > 0 else "The quote may be stale."))
    else:
        verdict, reason = "block", (f"{base}: more than {block_pct:g}%. "
                                    + ("You would overpay badly; check the pool and route."
                                       if dev > 0 else "Far below market: likely a stale, spoofed or wrong-token quote."))
    return PriceVerdict(token, quoted, market, round(dev, 2), verdict, reason, warn_pct, block_pct,
                        sources=[source] if source else [])


# --------------------------------------------------------------------------- tool handlers (dicts)

def _with_stub(d: dict, is_stub: bool) -> dict:
    d.setdefault("is_stub", bool(is_stub))
    return d


def get_survival_odds(query: str, network: str | None = None) -> dict:
    o = odds_for(query, network)
    d = to_dict(o)
    d["display"] = {
        "alive_at": {f"day {k}": pct(v) for k, v in sorted(o.alive_at.items())},
        "what_100_usd_became": {f"after {k} days": f"${100 * v['typical']:,.0f}" for k, v in sorted(o.money.items())},
        "doubled_on_the_way": {f"within {k} days": chance(v["doubled"], pct) for k, v in sorted(o.money.items())},
        "still_up": {f"after {k} days": chance(v["up"], pct) for k, v in sorted(o.money.items())},
        "drop_half": {f"next {k} days": chance(v, pct) for k, v in sorted(o.drop_half.items())},
        "conditional_alive": {f"next {k} days": survival_chance(v, pct) for k, v in sorted(o.conditional_alive.items())},
    }
    return d


def due_diligence(query: str, network: str | None = None) -> dict:
    return to_dict(memo_for(query, network))


def explain_move(query: str, network: str | None = None, threshold_pct: float = 0.0) -> dict:
    token, note = move_for(query, network, threshold_pct)
    if note is None:
        return {"token": to_dict(token), "moved": False, "is_stub": False,
                "message": f"No move of at least {threshold_pct:g}% in the 1h/6h/24h windows."}
    d = to_dict(note)
    d["moved"] = True
    return d


def insurance_quote(query: str, coverage_usd: float, days: int = 30, network: str | None = None) -> dict:
    q = quote_for(query, coverage_usd, days, network)
    d = to_dict(q)
    d["display"] = {"death_prob": chance(q.death_prob, pct), **({} if q.drop_half_prob is None else
                    {"drop_half_prob": chance(q.drop_half_prob, pct)}), "premium": usd(q.premium_usd),
                    "coverage": usd(q.coverage_usd)}
    d["available"] = q.available
    if not q.available:   # placeholders must not reach an agent looking like "0% risk, free"
        d.update(death_prob=None, premium_usd=None, display={})
    return d


def check_wallet(wallet: str, network: str = "solana") -> dict:
    r = wallet_report(wallet, network)
    return {"wallet": r.wallet, "network": r.network,
            "holdings": [to_dict(h) for h in r.holdings],
            "hidden_small_holdings": r.hidden, "min_value_usd": watcher.MIN_VALUE_USD,
            "warnings": [to_dict(w) for w in r.warnings],
            "is_stub": r.is_stub}


def price_check(query: str, quoted_price_usd: float, network: str | None = None,
                warn_pct: float = 2.0, block_pct: float = 8.0) -> dict:
    return to_dict(price_verdict(query, quoted_price_usd, network, warn_pct, block_pct))


def _theme_dict(n: Narrative, coins: int) -> dict:
    d = to_dict(n)
    d["coins"] = d["coins"][:coins]
    d["display"] = {"volume_24h": f"${n.volume_24h_usd:,.0f}", "coins_up": f"{n.coins_up} of {n.coin_count}",
                    "coins": {c.token.symbol or c.token.address: f"{c.change_24h_pct:+,.0f}%" for c in n.coins[:coins]}}
    return d


def hot_narratives(theme: str | None = None) -> dict:
    themes = [narrative_for(theme)] if theme and theme.strip() else None
    report = narratives_now()
    return {"themes": [_theme_dict(n, 12 if themes else 4) for n in themes or report.themes],
            "same_name_different_coins": report.copied, "coins_looked_at": report.coins_looked_at, "left_out": report.left_out,
            "source": to_dict(report.source), "generated_at": report.generated_at.isoformat(), "is_stub": False}


# --------------------------------------------------------------------------- registry

_Q = ("Token: ticker (e.g. 'WIF'), CoinGecko id (e.g. 'dogwifcoin'), contract/mint address, or a "
      "CoinGecko, GeckoTerminal, DEX Screener or pump.fun link.")
_N = "GeckoTerminal network id such as 'solana', 'eth', 'base', 'bsc'. Optional; omit to auto-detect."

DESCRIPTIONS: dict[str, str] = {
    "get_survival_odds": (
        "What happened to past tokens that looked like this one does today (same size, trading volume and "
        "fall from peak; or same age and volume for new launches), in money and in odds. Check `status` first: only 'alive' comes "
        "with odds; 'dead' = almost no trading for 7+ days, 'collapsed' = already down 99%+, 'pegged' = "
        "stablecoin-like, 'unknown' = nothing comparable. money = what $1 in those past tokens was worth "
        "N days later: typical (the middle result), best_quarter, up (share still above the start) and doubled (share that "
        "reached 2x on the way). Lead with it. drop_half = chance the price halves or the token "
        "dies within 7/30/90 days (fractions 0-1); conditional_alive = chance it is still trading then. A "
        "token can survive and still lose most of its value, so quote drop_half, not only survival. "
        "cohort_label/cohort_size say which past tokens both come from. alive_at and the median describe a "
        "different, broader group (curve_label): never mix the two. hazard_flags list warnings such as a live "
        "mint authority. `display` holds the same odds pre-formatted. Use it "
        "whenever someone asks if a long-tail token is safe, will last, or is worth buying or holding."),
    "due_diligence": (
        "Full due-diligence memo for a token: holder concentration, authorities, liquidity, socials and "
        "other facts (each with a source link), plus its survival odds and a default insurance quote. "
        "`lore` says why the token was made (by = who says so: 'maker' and 'post' are unchecked claims by strangers, "
        "'none' = no story published, null = could not be looked up). `trend` says whether it is on CoinGecko's trending "
        "lists or traded far more in the last hour than usual; that is attention, not safety. "
        "`markdown` is a ready-to-show memo. Use for 'should I buy X?', 'is X a rug?', 'tell me about X', 'what is X "
        "about?', 'is X trending?'."),
    "explain_move": (
        "Explains a token's most recent big price move (1h/6h/24h window): percent change, price, the "
        "drivers found (category moves, new pools, large trades, news) with sources, and what the "
        "survival model says after a move like this. Returns moved=false if nothing moved at least "
        "threshold_pct. Use for 'why did X pump/dump?'."),
    "insurance_quote": (
        "Prices hypothetical insurance against a token dying: the probability it dies within `days` "
        "(death_prob, 0-1) from the survival model and the premium in USD to cover `coverage_usd`. Dying means "
        "no trading or a 99% loss; drop_half_prob is the far likelier chance of losing half. available=false "
        "means there is no quote, never that the risk is zero. "
        "Use it to express risk in dollars ('what would it cost to insure $500 of X for 30 days?')."),
    "check_wallet": (
        "Checks a wallet's token holdings and returns exit warnings (severity watch/warn/exit, reason, "
        "probability each token dies within N days) for the biggest holdings. A holding without an entry was "
        "not checked, which is not an all-clear. Solana wallets only. Use when "
        "someone shares a wallet address or asks what they should sell."),
    "hot_narratives": (
        "The stories people are buying right now (Year of the Goat, quantum, Christmas, cats...), found by grouping a few "
        "hundred hot coins across networks by what their names share. status 'new' = far more common than usual among coins "
        "(times_usual), 'always' = always around. coin_count and coins_up are over 24 hours; `crashed` = more coins of the story "
        "already down 90%+ today: always mention it. `staged` = more coins of the story, left out because bots seem to act out their trading. same_name_different_coins lists symbols several coins use, so a symbol is "
        "not enough to buy one. Coins without real liquidity or with fake-looking trades are left out. Attention, never safety: "
        "use get_survival_odds or due_diligence with a coin's address and network before talking about any one coin. Use for "
        "'what's hot?', 'what's the meta?', 'which narrative is trending?', 'which quantum coins are there?'."),
    "price_check": (
        "Pre-trade sanity check for a swap quote. Compares the quoted USD price per token with CoinGecko's "
        "onchain price and returns verdict allow (within warn_pct, default 2%), warn (within block_pct, "
        "default 8%) or block (beyond it, or quote far below market), with deviation_pct and a reason. "
        "Agents should call this before executing a swap and refuse on 'block'."),
}

PARAM_DOCS: dict[str, str] = {
    "query": _Q,
    "network": _N,
    "threshold_pct": "Minimum absolute move in percent to count (default 0 = biggest move whatever its size).",
    "coverage_usd": "Amount to insure in USD, e.g. 1000.",
    "days": "Coverage period in days, 1-365 (default 30).",
    "wallet": "Wallet address: Solana base58 or EVM 0x address.",
    "wallet_network": "Network of the wallet (default 'solana').",
    "theme": "One story, such as 'cats', 'quantum' or 'trump'. Optional; omit for all of them.",
    "quoted_price_usd": "The swap quote's effective USD price per token (amount paid in USD / tokens received).",
    "warn_pct": "Deviation in percent above which the verdict is 'warn' (default 2).",
    "block_pct": "Deviation in percent above which the verdict is 'block' (default 8).",
}


def _s(t: str, key: str | None = None, **kw) -> dict:
    return {"type": t, "description": PARAM_DOCS[key], **kw}


INPUT_SCHEMAS: dict[str, dict] = {
    "get_survival_odds": {"type": "object", "properties": {"query": _s("string", "query"), "network": _s("string", "network")},
                          "required": ["query"]},
    "due_diligence": {"type": "object", "properties": {"query": _s("string", "query"), "network": _s("string", "network")},
                      "required": ["query"]},
    "explain_move": {"type": "object", "properties": {"query": _s("string", "query"), "network": _s("string", "network"),
                                                      "threshold_pct": _s("number", "threshold_pct")},
                     "required": ["query"]},
    "insurance_quote": {"type": "object", "properties": {"query": _s("string", "query"), "coverage_usd": _s("number", "coverage_usd"),
                                                         "days": _s("integer", "days"), "network": _s("string", "network")},
                        "required": ["query", "coverage_usd"]},
    "check_wallet": {"type": "object", "properties": {"wallet": _s("string", "wallet"), "network": _s("string", "wallet_network")},
                     "required": ["wallet"]},
    "hot_narratives": {"type": "object", "properties": {"theme": _s("string", "theme")}, "required": []},
    "price_check": {"type": "object", "properties": {"query": _s("string", "query"), "quoted_price_usd": _s("number", "quoted_price_usd"),
                                                     "network": _s("string", "network"), "warn_pct": _s("number", "warn_pct"),
                                                     "block_pct": _s("number", "block_pct")},
                    "required": ["query", "quoted_price_usd"]},
}

HANDLERS: dict[str, Callable[..., dict]] = {
    "get_survival_odds": get_survival_odds,
    "due_diligence": due_diligence,
    "explain_move": explain_move,
    "insurance_quote": insurance_quote,
    "check_wallet": check_wallet,
    "hot_narratives": hot_narratives,
    "price_check": price_check,
}


def anthropic_tools() -> list[dict]:
    """Tool definitions in Claude Messages API format (same tools as the MCP server)."""
    return [{"name": n, "description": DESCRIPTIONS[n], "input_schema": INPUT_SCHEMAS[n]} for n in HANDLERS]


def run_tool(name: str, args: dict[str, Any] | None) -> dict:
    """Dispatch a tool call by name. Unknown argument names are dropped."""
    if name not in HANDLERS:
        raise ToolInputError(f"unknown tool {name!r}")
    allowed = INPUT_SCHEMAS[name]["properties"].keys()
    kwargs = {k: v for k, v in (args or {}).items() if k in allowed and v is not None}
    missing = [k for k in INPUT_SCHEMAS[name]["required"] if k not in kwargs]
    if missing:
        raise ToolInputError(f"missing argument(s): {', '.join(missing)}")
    return HANDLERS[name](**kwargs)
