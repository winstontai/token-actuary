"""Gather sourced facts and deterministic red flags for one token."""
from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .. import cg
from ..contracts import Fact, Source, TokenRef
from ..text import defang, one_line, same_address, token_text
from ..survival.model import is_honeypot
from . import api
from .fmt import age_text, day, esc, intc, minute, num, parse_ts, pct, short_addr, usd

WSOL = "So11111111111111111111111111111111111111112"
SECTIONS = ("Market", "Liquidity", "Holders", "Safety", "Comparables", "Socials")
GENERIC_CATEGORY_WORDS = ("ecosystem", "index", "portfolio", "made in", "launchpad", "binance", "coinbase",
                          "alleged", "fan token", "proof of", "layer 1", "smart contract platform")


def now_utc() -> datetime:   # patched in tests to the fixture's recording time
    return datetime.now(timezone.utc)


@dataclass
class Snapshot:
    token: TokenRef
    sections: dict[str, list[Fact]] = field(default_factory=lambda: {s: [] for s in SECTIONS})
    flags: list[Fact] = field(default_factory=list)
    age_days: float | None = None
    listed: bool = False
    links: dict[str, str] = field(default_factory=dict)   # "CoinGecko" -> url

    @property
    def facts(self) -> list[Fact]:
        return [f for s in SECTIONS for f in self.sections[s]]

    def add(self, section: str, label: str, value: str, src_label: str, url: str) -> None:
        self.sections[section].append(Fact(label, value, Source(src_label, url)))

    def flag(self, label: str, text: str, src_label: str, url: str) -> None:
        self.flags.append(Fact(label, text, Source(src_label, url)))


def _pool_label(p: dict) -> str:
    a = p.get("attributes") or {}
    dex = (((p.get("relationships") or {}).get("dex") or {}).get("data") or {}).get("id", "")
    return f"{token_text(a.get('name'), 40) or '?'}" + (f" ({dex})" if dex else "")


def _sum_tx(pools: list[dict], key: str) -> int:
    return int(sum(num((((p.get("attributes") or {}).get("transactions") or {}).get("h24") or {}).get(key)) or 0
                   for p in pools))


def _choose_category(cats: list[str], network: str) -> str | None:
    specific = [c for c in cats if not any(w in c.lower() for w in GENERIC_CATEGORY_WORDS)]
    net_word = network.split("_")[0].lower()
    for c in specific:
        if net_word in c.lower():
            return c
    return specific[0] if specific else None


def gather(token: TokenRef) -> Snapshot:
    snap = Snapshot(token)
    net, addr = token.network, token.address
    tpage = cg.token_page(net, addr)
    now = now_utc()

    coin = api.coin(token.coingecko_id) if token.coingecko_id else None
    snap.listed = bool(coin)
    cpage = cg.coin_page(token.coingecko_id) if coin else None
    if cpage:
        snap.links["CoinGecko"] = cpage

    gt = ((api.onchain_token(net, addr) or {}).get("data") or {}).get("attributes") or {}
    onchain = bool(gt)
    if onchain:
        snap.links["GeckoTerminal"] = tpage
    pools = api.token_pools(net, addr) if onchain else []
    info = ((api.token_info(net, addr) or {}).get("data") or {}).get("attributes") or {} if onchain else {}

    # ---------------- Market ----------------
    md = (coin or {}).get("market_data") or {}
    fdv = mcap = None
    if coin:
        g = lambda k: (md.get(k) or {}).get("usd") if isinstance(md.get(k), dict) else md.get(k)
        mcap, fdv = num(g("market_cap")), num(g("fully_diluted_valuation"))
        snap.add("Market", "Price", usd(g("current_price")), "CoinGecko", cpage)
        ch24, ch7 = num(md.get("price_change_percentage_24h")), num(md.get("price_change_percentage_7d"))
        snap.add("Market", "24h change", pct(ch24), "CoinGecko", cpage)
        snap.add("Market", "7d change", pct(ch7), "CoinGecko", cpage)
        rank = coin.get("market_cap_rank")
        snap.add("Market", "Market cap", usd(mcap) + (f" (rank #{rank})" if rank else ""), "CoinGecko", cpage)
        if fdv:
            snap.add("Market", "FDV", usd(fdv), "CoinGecko", cpage)
        snap.add("Market", "24h volume (all venues)", usd(g("total_volume")), "CoinGecko", cpage)
        ath, ath_ch = num(g("ath")), num(g("ath_change_percentage"))
        ath_dt = parse_ts((md.get("ath_date") or {}).get("usd"))
        if ath and ath_ch is not None:
            snap.add("Market", "From all-time high", f"{pct(ath_ch)} (ATH {usd(ath)}"
                     + (f" on {day(ath_dt)})" if ath_dt else ")"), "CoinGecko", cpage)
            if ath_ch <= -90:
                snap.flag("Far below ATH", f"{pct(ath_ch)} from all-time high", "CoinGecko", cpage)
        if mcap and fdv and fdv / mcap >= 2:
            circ = mcap / fdv * 100
            snap.flag("Unlock overhang", f"market cap {usd(mcap)} is only {circ:.0f}% of FDV {usd(fdv)}",
                      "CoinGecko", cpage)
    elif onchain:
        mcap, fdv = num(gt.get("market_cap_usd")), num(gt.get("fdv_usd"))
        snap.add("Market", "Price", usd(gt.get("price_usd")), "GeckoTerminal", tpage)
        top = pools[0] if pools else None
        ch24 = ch7 = None
        if top:
            ppage = cg.pool_page(net, top["attributes"]["address"])
            ch24 = num((top["attributes"].get("price_change_percentage") or {}).get("h24"))
            snap.add("Market", "24h change (top pool)", pct(ch24), "GeckoTerminal pool", ppage)
        if mcap:
            snap.add("Market", "Market cap", usd(mcap), "GeckoTerminal", tpage)
        if fdv:
            snap.add("Market", "FDV", usd(fdv), "GeckoTerminal", tpage)
    else:
        ch24 = ch7 = None

    # ---------------- Liquidity & activity ----------------
    if pools:
        cap = 2 * (fdv or mcap) if (fdv or mcap) else None
        sane = [p for p in pools if cap is None or (num(p["attributes"].get("reserve_in_usd")) or 0) <= cap]
        dropped = len(pools) - len(sane)
        liq = sum(num(p["attributes"].get("reserve_in_usd")) or 0 for p in sane)
        vol = sum(num((p["attributes"].get("volume_usd") or {}).get("h24")) or 0 for p in sane)
        buys, sells = _sum_tx(sane, "buys"), _sum_tx(sane, "sells")
        snap.add("Liquidity", f"DEX liquidity ({len(sane)} top pools)", usd(liq)
                 + (f", ignoring {dropped} pool(s) reporting more liquidity than 2x FDV" if dropped else ""),
                 "GeckoTerminal", tpage)
        big = [p for p in sane if (num(p["attributes"].get("reserve_in_usd")) or 0) >= max(1000, 0.05 * liq)]
        for p in sorted(big, key=lambda p: num(p["attributes"].get("reserve_in_usd")) or 0, reverse=True)[:3]:
            snap.add("Liquidity", f"Pool {_pool_label(p)}", usd(p["attributes"].get("reserve_in_usd")),
                     "GeckoTerminal pool", cg.pool_page(net, p["attributes"]["address"]))
        snap.add("Liquidity", "24h DEX volume", usd(vol), "GeckoTerminal", tpage)
        snap.add("Liquidity", "24h DEX trades", f"{intc(buys)} buys / {intc(sells)} sells", "GeckoTerminal", tpage)
        if liq < 10_000:
            snap.flag("Thin liquidity", f"only {usd(liq)} of DEX liquidity", "GeckoTerminal", tpage)
        if liq > 0 and vol / liq >= 20:
            snap.flag("Possible wash trading", f"24h DEX volume {usd(vol)} vs liquidity {usd(liq)}",
                      "GeckoTerminal", tpage)
        if buys + sells >= 50 and sells >= 1.5 * max(buys, 1):
            snap.flag("Sell pressure", f"{intc(sells)} sells vs {intc(buys)} buys in 24h", "GeckoTerminal", tpage)
        if not snap.listed and mcap and liq and liq / mcap < 0.02:
            snap.flag("Liquidity vs cap", f"liquidity {usd(liq)} backs a {usd(mcap)} market cap",
                      "GeckoTerminal", tpage)

        # ---- age: earliest pool vs first CoinGecko price ----
        created = [(parse_ts(p["attributes"].get("pool_created_at")), p) for p in pools]
        created = [(t, p) for t, p in created if t]
        if created:
            t0, p0 = min(created, key=lambda x: x[0])
            snap.age_days = (now - t0).total_seconds() / 86400
            age_src = ("GeckoTerminal pool", cg.pool_page(net, p0["attributes"]["address"]))
            age_val = f"{age_text(snap.age_days)} (oldest indexed pool created {minute(t0)})"
        if not snap.listed and top and snap.age_days and snap.age_days >= 7:
            ohlcv = api.pool_ohlcv_day(net, top["attributes"]["address"], 9)
            # Newest first: [ts, o, h, l, c, v]. Days without a trade have no row, so go by date: what it cost a week
            # ago is the close of the last day it traded by then.
            then = next((c[4] for c in ohlcv if c[0] <= now.timestamp() - 7 * 86400), None)
            if then and ohlcv[0][4]:
                ch7 = (ohlcv[0][4] / then - 1) * 100
                if ch7 is not None:
                    snap.add("Market", "7d change (top pool)", pct(ch7), "GeckoTerminal pool",
                             cg.pool_page(net, top["attributes"]["address"]))
    if snap.listed:
        ts = api.first_price_ts(token.coingecko_id)
        if ts:
            first = datetime.fromtimestamp(ts, timezone.utc)
            days = (now - first).total_seconds() / 86400
            if snap.age_days is None or days > snap.age_days:
                snap.age_days = days
                age_src = ("CoinGecko", cpage)
                age_val = f"{age_text(days)} (CoinGecko price history since {day(first)})"
    if snap.age_days is not None:
        snap.add("Market", "Token age", age_val, *age_src)
        if snap.age_days < 3:
            snap.flag("Brand new", f"token is {age_text(snap.age_days)} old", *age_src)

    if ch24 is not None and ch24 <= -30:
        snap.flag("Crash", f"{pct(ch24)} in 24h", "CoinGecko" if snap.listed else "GeckoTerminal",
                  cpage or tpage)
    if ch7 is not None and ch7 <= -50:
        snap.flag("Crash", f"{pct(ch7)} in 7 days", "CoinGecko" if snap.listed else "GeckoTerminal",
                  cpage or tpage)

    # ---------------- Holders ----------------
    holders = info.get("holders") or {}
    count = num(holders.get("count"))
    top10 = num((holders.get("distribution_percentage") or {}).get("top_10"))
    if count is not None:
        snap.add("Holders", "Holders", intc(count), "GeckoTerminal", tpage)
        if count < 300:
            snap.flag("Few holders", f"only {intc(count)} holders", "GeckoTerminal", tpage)
    th = api.top_holders(net, addr) if onchain else None
    top10_ex = None
    biggest = None
    if th:
        top_rows = sorted(th, key=lambda h: h.get("rank") or 99)[:10]
        is_lp = lambda h: "lp" in (h.get("label") or "").lower().split() or "pool" in (h.get("label") or "").lower()
        top10_ex = sum(num(h.get("percentage")) or 0 for h in top_rows if not is_lp(h))
        biggest = next((h for h in top_rows if not is_lp(h)), None)
        if top10 is None:
            top10 = sum(num(h.get("percentage")) or 0 for h in top_rows)
    if top10 is not None:
        v = f"{top10:.1f}%" + (f" ({top10_ex:.1f}% excluding LP accounts)" if top10_ex is not None
                                and abs(top10_ex - top10) >= 0.1 else "")
        snap.add("Holders", "Top-10 holder share", v, "GeckoTerminal", tpage)
    if biggest:
        bp = num(biggest.get("percentage")) or 0
        who = esc(biggest.get("label") or "unlabelled wallet") + " " + short_addr(biggest.get("address", ""))
        snap.add("Holders", "Largest non-LP holder", f"{bp:.1f}% ({who})", "GeckoTerminal", tpage)
        if bp >= 10:
            snap.flag("Whale", f"one non-LP wallet holds {bp:.1f}%"
                      + (" (may be an exchange)" if snap.listed else ""), "GeckoTerminal", tpage)
    conc = top10_ex if top10_ex is not None else top10
    if conc is not None and conc >= 30:
        snap.flag("Concentrated", f"top-10 non-LP holders own {conc:.1f}%" if top10_ex is not None
                  else f"top-10 holders own {conc:.1f}%", "GeckoTerminal", tpage)
    dev = num(info.get("developer_holding_percentage"))
    if dev:
        snap.add("Holders", "Developer holding", f"{dev:.1f}%", "GeckoTerminal", tpage)
        if dev >= 5:
            snap.flag("Dev bag", f"developer wallet holds {dev:.1f}%", "GeckoTerminal", tpage)

    # ---------------- Safety ----------------
    if info:
        for key, label, risk in (("mint_authority", "Mint authority", "supply can still be inflated"),
                                 ("freeze_authority", "Freeze authority", "holders' tokens can be frozen")):
            val = info.get(key)
            if val in ("yes", "no"):
                snap.add("Safety", label, "live" if val == "yes" else "revoked", "GeckoTerminal", tpage)
                if val == "yes":
                    snap.flag(f"{label} live", risk, "GeckoTerminal", tpage)
        honeypot = is_honeypot(info)
        if honeypot is not True:
            snap.add("Safety", "Honeypot check", "passed" if honeypot is False else "not available for this token",
                     "GeckoTerminal", tpage)
        else:
            snap.add("Safety", "Honeypot check", "flagged as honeypot", "GeckoTerminal", tpage)
            snap.flag("Honeypot", "GeckoTerminal flags this token as a honeypot", "GeckoTerminal", tpage)
        score = num(info.get("gt_score"))
        if score is not None:
            snap.add("Safety", "GeckoTerminal trust score", f"{score:.0f}/100"
                     + (" (verified)" if info.get("gt_verified") else ""), "GeckoTerminal", tpage)
            if score < 30:
                snap.flag("Low trust score", f"GT score {score:.0f}/100", "GeckoTerminal", tpage)
        lp = info.get("launchpad_details") or {}
        if lp:
            done = parse_ts(lp.get("completed_at"))
            snap.add("Safety", "Launchpad", ("graduated from bonding curve " + minute(done)) if lp.get("completed")
                     and done else f"bonding curve {num(lp.get('graduation_percentage')) or 0:.0f}% complete",
                     "GeckoTerminal", tpage)

    # ---------------- Socials ----------------
    links = (coin or {}).get("links") or {}
    web = [u for u in (links.get("homepage") or []) if u] or list(info.get("websites") or [])
    tw = links.get("twitter_screen_name") or info.get("twitter_handle")
    tg = links.get("telegram_channel_identifier") or info.get("telegram_handle")
    parts = []
    if web:
        parts.append("website " + defang(one_line(web[0].split("//")[-1].rstrip("/"), 60)))
    if tw:
        parts.append(f"X {defang(one_line(tw, 30))}")
    if tg:
        parts.append(f"Telegram {defang(one_line(tg, 40))}")
    if info.get("discord_url"):
        parts.append("Discord")
    soc_src = ("CoinGecko", cpage) if coin else ("GeckoTerminal", tpage)
    snap.add("Socials", "Socials", esc(", ".join(parts)) if parts else "none listed", *soc_src)
    if not (web or tw or tg):
        snap.flag("No socials", "no website, X or Telegram listed", *soc_src)

    # ---------------- Comparables ----------------
    try:
        in_category = _listed_comparables(snap, coin, ch7) if coin else False
        if not in_category and onchain and pools and snap.age_days is not None:
            _unlisted_comparables(snap, pools, mcap)
    except Exception:   # comparables are nice-to-have
        pass
    return snap


def _listed_comparables(snap: Snapshot, coin: dict, ch7: float | None) -> bool:
    """Category stats and market-cap neighbours. True if the coin was found among category peers."""
    name = _choose_category(coin.get("categories") or [], snap.token.network)
    if not name:
        return False
    cat_id = next((c["category_id"] for c in api.categories_list() if c["name"] == name), None)
    if not cat_id:
        return False
    cat_url = f"https://www.coingecko.com/en/categories/{cat_id}"
    stats = next((c for c in api.categories_stats() if c.get("id") == cat_id), None)
    if stats:
        snap.add("Comparables", f"{esc(name)} category market cap", f"{usd(stats.get('market_cap'))} "
                 f"({pct(stats.get('market_cap_change_24h'))} 24h)", "CoinGecko category", cat_url)
    peers = api.markets(category=cat_id, per_page=250)
    if not peers:
        return False
    ch = [num(p.get("price_change_percentage_7d_in_currency")) for p in peers]
    ch = [c for c in ch if c is not None]
    if ch:
        med = statistics.median(ch)
        snap.add("Comparables", f"Median 7d change, top {len(peers)} {esc(name)} coins", pct(med),
                 "CoinGecko category", cat_url)
        if ch7 is not None:
            snap.add("Comparables", "This token's 7d change vs that median",
                     f"{pct(ch7)} vs {pct(med)}", "CoinGecko category", cat_url)
    idx = next((i for i, p in enumerate(peers) if p["id"] == coin["id"]), None)
    if idx is None:
        snap.add("Comparables", f"Rank in {esc(name)}", f"outside the top {len(peers)} by market cap",
                 "CoinGecko category", cat_url)
        return False
    snap.add("Comparables", f"Rank in {esc(name)}", f"#{idx + 1} of {len(peers)} by market cap",
             "CoinGecko category", cat_url)
    for p in peers[max(0, idx - 2): idx] + peers[idx + 1: idx + 3]:
        snap.add("Comparables", f"Peer {esc(p.get('name') or p['id'])}",
                 f"cap {usd(p.get('market_cap'))}, 7d {pct(p.get('price_change_percentage_7d_in_currency'))}",
                 "CoinGecko", cg.coin_page(p["id"]))
    return True


def _unlisted_comparables(snap: Snapshot, pools: list[dict], mcap: float | None) -> None:
    net, me = snap.token.network, snap.token.address
    age_h = snap.age_days * 24
    peers, seen = [], set()
    rel_id = lambda p, k: ((((p.get("relationships") or {}).get(k) or {}).get("data") or {}).get("id", ""))
    for p in api.similar_age_pools(net, age_h):
        base, quote = rel_id(p, "base_token"), rel_id(p, "quote_token")
        a = p.get("attributes") or {}
        fdv = num(a.get("fdv_usd")) or 0
        res = num(a.get("reserve_in_usd")) or 0
        if same_address(me, base[len(net) + 1:]) or base in seen or (fdv and res > 2 * fdv):  # self, dupes, fake liquidity
            continue
        # A new pool is not a new token (e.g. a fresh BONK/USDC pool): on Solana keep SOL-paired launches only.
        if net == "solana" and quote != "solana_" + WSOL:
            continue
        seen.add(base)
        peers.append(p)
    if len(peers) < 5:
        return
    lo, hi = max(0, int(age_h * .5)), int(age_h * 1.5) + 1
    src = cg.api_ref(f"/onchain/pools/megafilter (pools created {lo}-{hi}h ago)")
    liqs = [num(p["attributes"].get("reserve_in_usd")) or 0 for p in peers]
    vols = [num((p["attributes"].get("volume_usd") or {}).get("h24")) or 0 for p in peers]
    window = f"{len(peers)} most-traded {net} pools of similar age"
    snap.add("Comparables", f"Median liquidity, {window}", usd(statistics.median(liqs)), "CoinGecko API", src)
    snap.add("Comparables", f"Median 24h volume, {window}", usd(statistics.median(vols)), "CoinGecko API", src)
    my_liq = max((num(p["attributes"].get("reserve_in_usd")) or 0 for p in pools), default=0)
    above = sum(1 for x in liqs if my_liq > x)
    snap.add("Comparables", "This token's top pool liquidity vs those pools",
             f"{usd(my_liq)}, deeper than {above} of {len(liqs)}", "CoinGecko API", src)
    for p in peers[:3]:
        a = p["attributes"]
        snap.add("Comparables", f"Peer {esc(a.get('name', '?'))}",
                 f"liquidity {usd(a.get('reserve_in_usd'))}, 24h volume {usd((a.get('volume_usd') or {}).get('h24'))}",
                 "GeckoTerminal pool", cg.pool_page(net, a["address"]))
