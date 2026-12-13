"""Telegram HTML rendering (parse_mode=HTML).

HTML is used instead of MarkdownV2 because escaping is three characters (& < >)
and a stray character from the data can never break the message. Every figure is
shown next to a Source link; objects with is_stub=True get a "demo data" badge.
"""
from __future__ import annotations

import re
from html import escape, unescape

from .. import cg, watcher
from ..contracts import (DDMemo, ExitWarning, Holding, InsuranceQuote, MoveNote, Source,
                         SurvivalOdds, TokenRef, survival_chance)
from ..moves._common import fmt_price, fmt_usd, short_addr
from .tools import PriceVerdict, WalletReport, pct, usd

TELEGRAM_LIMIT = 4096
STUB_BADGE = "🧪 <i>demo data</i>"


def esc(text) -> str:
    return escape(str(text), quote=False)


def is_public_url(url: str) -> bool:
    return isinstance(url, str) and url.startswith(("https://", "http://"))


def link(label: str, url: str) -> str:
    """Clickable link for public pages; API-only sources are shown as code (Telegram rejects other hrefs)."""
    if is_public_url(url):
        return f'<a href="{escape(url, quote=True)}">{esc(label)}</a>'
    return f"{esc(label)} (<code>{esc(url)}</code>)"


def badge(*objs) -> str:
    return STUB_BADGE + "\n" if any(getattr(o, "is_stub", False) for o in objs) else ""


def token_page_url(t: TokenRef) -> str:
    if t.coingecko_id:
        return cg.coin_page(t.coingecko_id)
    return cg.token_page(t.network, t.address)


def token_line(t: TokenRef) -> str:
    name = t.symbol or t.name or t.address[:8]
    extra = f" · {esc(t.name)}" if t.name and t.symbol else ""
    return f"<b>{link(name, token_page_url(t))}</b>{extra} · {esc(t.network)}"


def sources_block(sources: list[Source], title: str = "Sources") -> str:
    seen, lines = set(), []
    for s in sources:
        if s is None or s.url in seen:
            continue
        seen.add(s.url)
        lines.append(f"• {link(s.label, s.url)}")
    return f"\n<b>{esc(title)}</b>\n" + "\n".join(lines) if lines else ""


# --------------------------------------------------------------------------- markdown -> HTML

_MDV2_ESCAPE = re.compile(r"\\([_*\[\]()~`>#+\-=|{}.!\\])")
_INLINE = re.compile(
    r"\[(?P<ltext>[^\]\n]+)\]\((?P<url>[^)\s]+)\)"     # [text](url)
    r"|`(?P<code>[^`\n]+)`"                            # `code`
    r"|\*\*(?P<b2>[^*\n]+)\*\*"                        # **bold**
    r"|\*(?P<b1>[^*\n]+)\*"                            # *bold* (Telegram flavour)
    r"|(?<![\w])_(?P<i>[^_\n]+)_(?![\w])"              # _italic_
)


def _inline(line: str) -> str:
    out, pos = [], 0
    for m in _INLINE.finditer(line):
        out.append(esc(line[pos:m.start()]))
        if m.group("ltext") is not None:
            out.append(link(m.group("ltext"), m.group("url")))
        elif m.group("code") is not None:
            out.append(f"<code>{esc(m.group('code'))}</code>")
        elif m.group("b2") is not None or m.group("b1") is not None:
            out.append(f"<b>{esc(m.group('b2') or m.group('b1'))}</b>")
        else:
            out.append(f"<i>{esc(m.group('i'))}</i>")
        pos = m.end()
    out.append(esc(line[pos:]))
    return "".join(out)


def md_to_html(md: str) -> str:
    """Convert the small Markdown subset other parts and Claude emit (Telegram Markdown,
    MarkdownV2 escapes, or CommonMark-ish) into safe Telegram HTML, line by line so tags
    never span a line (which keeps `chunk` safe)."""
    lines = []
    for raw in (md or "").replace("\r\n", "\n").split("\n"):
        line = _MDV2_ESCAPE.sub(r"\1", raw)
        heading = re.match(r"^\s{0,3}#{1,6}\s+(.*)$", line)
        if heading:
            lines.append(f"<b>{_inline(heading.group(1)).replace('<b>', '').replace('</b>', '')}</b>")
            continue
        bullet = re.match(r"^(\s*)[-*•]\s+(.*)$", line)
        if bullet:
            lines.append(f"{bullet.group(1)}• {_inline(bullet.group(2))}")
            continue
        lines.append(_inline(line))
    return "\n".join(lines).strip()


def chunk(text: str, limit: int = TELEGRAM_LIMIT - 96) -> list[str]:
    """Split on line boundaries so every message stays under Telegram's limit."""
    if visible_len(text) <= MAX_VISIBLE:               # Telegram does not count tags and link targets
        return [text]
    parts, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:                       # pathological single line
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(line[:limit])
            line = line[limit:]
        candidate = f"{cur}\n{line}" if cur else line
        if len(candidate) > limit:
            parts.append(cur)
            cur = line
        else:
            cur = candidate
    if cur.strip():
        parts.append(cur)
    return parts or [""]


# --------------------------------------------------------------------------- short-first layout

_TAG = re.compile(r"<[^>]+>")
MAX_VISIBLE = 3900        # Telegram counts 4096 characters after removing tags
MAX_ENTITIES = 90         # and ignores formatting past 100 entities


def visible_len(html: str) -> int:
    return len(_TAG.sub("", html))


def details(lines: list[str], room: int = MAX_VISIBLE) -> str:
    """Everything that is not the headline, in a quote Telegram keeps collapsed until tapped.
    Cut at a line boundary so the whole message always fits in one piece."""
    kept, used, ents = [], len("Details\n\u2026\n"), 2
    for line in "\n".join(x for x in lines if x).strip("\n").split("\n"):
        n, e = visible_len(line) + 1, line.count("</")
        if used + n > room or ents + e > MAX_ENTITIES:
            kept.append("\u2026")
            break
        kept.append(line)
        used, ents = used + n, ents + e
    return "\n<blockquote expandable><b>Details</b>\n" + "\n".join(kept) + "</blockquote>"


def with_details(short: list[str], more: list[str]) -> str:
    head = "\n".join(short)
    return head + details(more, MAX_VISIBLE - visible_len(head))


def money(x: float | None) -> str:
    """Compact dollars for headlines: $512, $12.3k, $1.39M."""
    return fmt_usd(x)


def token_name(t: TokenRef) -> str:
    name = t.symbol or t.name or short_addr(t.address)
    return f"<b>{link(name, token_page_url(t))}</b>"


def token_head(t: TokenRef) -> str:
    extra = f" · {esc(t.name)}" if t.name and t.symbol and t.name.lower() != t.symbol.lower() else ""
    return token_name(t) + extra + (f" · {esc(t.network)}" if t.network != "solana" else "")


def risk_dot(o: SurvivalOdds | None) -> str:
    """Colour by the chance of lasting 30 more days (explained in /help)."""
    if o is None or not o.conditional_alive:
        return "🔴" if o is not None and o.collapsed else "⚪"
    p = o.conditional_alive.get(30, min(o.conditional_alive.values()))
    return "🟢" if p >= 0.9 else "🟡" if p >= 0.6 else "🔴"


# first words of a model flag -> what the headline says. Anything else is only in the details.
_SHORT_FLAGS = [
    ("already collapsed", "Down 99%+ from its peak, still trading"),
    ("already dead", "Already dead by our rule"),
    ("low confidence", "No comparable history, so no odds"),
    ("geckoterminal flags this token as a honeypot", "Flagged as a honeypot"),
    ("mint authority", "More supply can still be minted"),
    ("freeze authority", "Tokens can be frozen"),
    ("top-10 holders own", None),                       # keeps its number
    ("only ", "Very new, so the odds are rough"),
    ("cohort is solana launches", "Odds come from Solana launches"),
    ("data gap", "Some data was missing, so the odds are rough"),
]


def short_flags(flags: list[str]) -> list[str]:
    out = []
    for prefix, text in _SHORT_FLAGS:
        for f in flags:
            if f.lower().startswith(prefix):
                say = text or f.split(" (snapshot)")[0]
                out.append("⚠️ " + esc(say[:1].upper() + say[1:]))
                break
    return out


def dollars(x: float) -> str:
    return f"${x:,.0f}" if x == int(x) else usd(x)


def shorten(bullet: str, limit: int = 110) -> str:
    """One-line bullet: plain text cut at `limit`, with its first link kept as "source"."""
    href = re.search(r'<a href="([^"]+)">', bullet)
    text = unescape(_TAG.sub("", re.sub(r"\s*\(?<a [^>]+>.*?</a>\)?", "", bullet))).strip()
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:(") + "\u2026"
    return esc(text) + (f' (<a href="{href.group(1)}">source</a>)' if href else "")


def survival_line(o: SurvivalOdds) -> str:
    return " · ".join(f"{k}d <b>{esc(survival_chance(v, pct))}</b>" for k, v in sorted(o.conditional_alive.items()))


def age(days: float) -> str:
    return "under 2 hours" if days * 24 < 2 else f"{days * 24:.0f} hours" if days < 2 else f"{days:.0f} days" if days < 365 else f"{days / 365.25:.1f} years"


# --------------------------------------------------------------------------- objects

def _odds_details(o: SurvivalOdds) -> list[str]:
    size, label = o.curve_size or o.cohort_size, o.curve_label or o.cohort_label
    lines = [f"Compared with: {esc(label)}" + (f" ({size:,} tokens)" if size and not o.curve_label else "")]
    if o.alive_at:
        lines.append("Alive at " + " · ".join(f"day {k}: {pct(v)}" for k, v in sorted(o.alive_at.items())))
    if o.median_lifespan_days is not None:
        lines.append(f"Median lifespan: {o.median_lifespan_days:g} days")
    if o.conditional_alive and o.curve_label:
        lines.append(f"This token's odds are based on {esc(o.cohort_label)}")
    lines += [f"• {esc(f)}" for f in o.hazard_flags]
    return lines


def render_odds(o: SurvivalOdds) -> str:
    short = [badge(o) + f"{risk_dot(o)} {token_head(o.token)}"]
    if o.conditional_alive:
        short += ["Chance it survives the next", survival_line(o)]
    if o.alive_at.get(90) is not None and not o.curve_label:   # the curve is about tokens like this one
        short.append(f"{'Only ' if 0.005 <= o.alive_at[90] < 0.5 else ''}{esc(survival_chance(o.alive_at[90], pct))} of similar launches last 90 days")
    short.append(f"Age: {age(o.age_days)}")
    short += short_flags(o.hazard_flags)[:3]
    return with_details(short, _odds_details(o) + [sources_block(o.sources)])


def risk_level(p: float, days: int) -> str:
    """Same colours as risk_dot. A short window is judged by its 30-day pace, a long one by its own total."""
    p = max(p, 1 - (1 - min(p, 1.0)) ** (30 / days))
    return "🟢 Low risk" if p <= 0.1 else "🟡 Medium risk" if p <= 0.4 else "🔴 High risk"


def out_of(p: float) -> str:
    """A chance in plain words: 0.0056 -> "about 6 in 1,000"."""
    if p < 0.0005:
        return "less than 1 in 1,000"
    if p >= 0.995:
        return "more than 99 in 100"
    return f"about {p * 1000:.0f} in 1,000" if p < 0.02 else f"about {p * 100:.0f} in 100"


def render_quote(q: InsuranceQuote) -> str:
    if not q.available:   # never show the placeholder $0 premium / 0% as if they were odds
        return "\n".join([badge(q) + f"🛡 {token_head(q.token)}", f"<b>No quote.</b> {esc(q.refusal)}"])
    short = [badge(q) + f"🛡 {token_head(q.token)}"]
    if q.explanation.startswith("Uninsurable"):        # dead now: death_prob is a rule, not a count of tokens
        short.append("🔴 <b>Not insurable:</b> already dead by our rule")
    else:
        short.append(f"{risk_level(q.death_prob, q.days)}: {out_of(q.death_prob)} chance it dies within "
                     f"{q.days} day{'' if q.days == 1 else 's'}")
        short.append(f"<b>Not insurable:</b> the fair price would be the full {dollars(q.coverage_usd)}"
                     if q.premium_usd >= q.coverage_usd else
                     f"Fair price to insure {dollars(q.coverage_usd)}: <b>{usd(q.premium_usd)}</b>")
    short += ["\"Died\" = down 99% from its peak, or almost no trading for a week."
              + ("" if q.premium_usd >= q.coverage_usd else " It can still drop a lot without dying."),
              "<i>Estimate only, you can't buy this.</i>"]
    return with_details(short, [esc(q.explanation)])


_FLAG_ORDER = ["honeypot", "mint authority", "freeze authority", "brand new", "thin liquidity", "crash", "dev bag",
               "whale", "concentrated", "possible wash", "sell pressure", "liquidity vs cap", "low trust"]


def _flag_rank(label: str) -> int:
    return next((i for i, k in enumerate(_FLAG_ORDER) if label.lower().startswith(k)), len(_FLAG_ORDER))


def render_memo(m: DDMemo) -> str:
    def fact(*labels: str) -> str | None:
        return next((f.value for lab in labels for f in m.facts if f.label.startswith(lab)), None)

    def join(*pairs: tuple[str, str | None]) -> str:
        return " · ".join(f"{k}{esc(v)}" for k, v in pairs if v)

    o, q = m.survival, m.quote
    short = [badge(m, o, q) + f"{risk_dot(o)} {token_head(m.token)}"]
    change = fact("24h change")
    if price := fact("Price"):
        short.append(f"{esc(price)}" + (f" ({esc(change)} today)" if change else ""))
    if o and o.conditional_alive:
        short.append("Survives: " + survival_line(o))
    if q and q.available:
        short.append("Not insurable: too likely to die" if q.premium_usd >= q.coverage_usd else
                     f"Insure {dollars(q.coverage_usd)} for {q.days}d: <b>{usd(q.premium_usd)}</b>")
    flags = sorted((f for f in m.facts if f.label.startswith("Red flag: ")),
                   key=lambda f: _flag_rank(f.label.removeprefix("Red flag: ")))
    short.append("")
    if o and o.collapsed:
        short.append("🚩 Down 99%+ from its peak")
        flags = [f for f in flags if "Far below ATH" not in f.label]
    for f in flags[:4]:
        say = f.value.replace("non-LP ", "")
        if f.label == "Red flag: Brand new" and o:
            say = f"only {age(o.age_days)} old".replace("only under", "under")
        short.append(f"🚩 {esc(say[:1].upper() + say[1:])}")
    if len(flags) > 4:
        short.append(f"+{len(flags) - 4} more in details")
    if not flags and not (o and o.collapsed):
        short.append("✅ No red flags found" if m.facts else "No market data found")
    stats = [x for x in (join(("Cap ", (fact("Market cap") or "").split(" (")[0]), ("Liquidity ", fact("DEX liquidity"))),
                         join(("Holders ", fact("Holders")), ("Top 10 own ", "" if any("Concentrated" in f.label for f in flags)
                               else (fact("Top-10") or "").split(" (")[0])))
             if x]
    if stats:
        short += [""] + stats
    return with_details(short, [md_to_html(m.markdown)])


def render_move(n: MoveNote) -> str:
    e = n.event
    short = [badge(n) + f"{'📈' if e.pct_change >= 0 else '📉'} {token_name(e.token)} "
             f"<b>{e.pct_change:+.1f}%</b> in {esc(e.window)} · {fmt_price(e.price_usd)}"]
    drivers = [f"• {esc(f.label)}: {esc(f.value)} ({link('source', f.source.url)})" for f in n.drivers]
    bullets = [x for x in md_to_html(n.markdown).split("\n") if x.lstrip().startswith("•")] or drivers
    short += [shorten(b) for b in bullets[:3]] or ["No clear reason found in the data."]
    more = bullets + [d for d in drivers if d.split(" (<a")[0] not in "\n".join(bullets)]
    if n.survival_context:
        more.append(f"Survival: {esc(n.survival_context)}")
    return with_details(short, more + [sources_block(n.sources)]) if more else "\n".join(short)


_SEVERITY_ICON = {"watch": "✅", "warn": "⚠️", "exit": "🚨"}


def _why(w: ExitWarning) -> str:
    return esc(w.short or w.reason)


def render_warning(w: ExitWarning) -> str:
    probs = ", ".join(f"{pct(p)} within {k}d" for k, p in sorted(w.prob_dead_within.items()))
    return with_details(
        [badge(w) + f"{_SEVERITY_ICON.get(w.severity, '⚠️')} <b>{esc(w.severity.upper())}</b> {token_name(w.token)}",
         _why(w)[:1].upper() + _why(w)[1:]],
        [esc(w.reason), f"Chance it dies: {probs}" if probs else "", f"Wallet <code>{esc(w.wallet)}</code>",
         sources_block(w.sources)])


def render_collapse(w: ExitWarning) -> str:
    return "\n".join([
        badge(w) + f"💥 {token_name(w.token)} <b>COLLAPSED</b>",
        esc(w.reason[:1].upper() + w.reason[1:]) + ".",
        f"<i>Last alert for this one. Wallet {esc(short_addr(w.wallet))}</i>"])


def _row(items: list[Holding], limit: int = 8) -> str:
    text = " · ".join(f"{token_name(h.token)} {money(h.value_usd)}" for h in items[:limit])
    return text + (f" · +{len(items) - limit} more" if len(items) > limit else "")


def render_wallet(r: WalletReport) -> str:
    by = {w.token.address: w for w in r.warnings}
    total = sum(h.value_usd or 0 for h in r.holdings)
    short = [badge(r) + f"👛 <code>{esc(short_addr(r.wallet))}</code> · <b>{money(total)}</b> in {len(r.holdings)} "
             f"token{'s' if len(r.holdings) != 1 else ''}"]
    if not r.holdings:
        short = [badge(r) + f"👛 <code>{esc(short_addr(r.wallet))}</code>",
                 "Nothing here is worth watching." if r.hidden else "No token holdings found."]
    risky = sorted((h for h in r.holdings if h.token.address in by and by[h.token.address].severity != "watch"),
                   key=lambda h: by[h.token.address].severity != "exit")      # exits first, then by value
    fine = [h for h in r.holdings if h.token.address in by and by[h.token.address].severity == "watch"]
    unchecked = [h for h in r.holdings if h.token.address not in by]
    if risky:
        short.append("")
        for h in risky[:8]:
            w = by[h.token.address]
            short.append(f"{_SEVERITY_ICON[w.severity]} {token_name(h.token)} {money(h.value_usd)}: {_why(w)}")
        if len(risky) > 8:
            short.append(f"+{len(risky) - 8} more in details")
    if fine:
        short += ["", "✅ Looks fine: " + _row(fine)]
    if unchecked:
        short += ["", "▫️ Not checked: " + _row(unchecked, 4)]
    more = [f"{_SEVERITY_ICON[w.severity]} <b>{esc(w.severity.upper())}</b> {token_name(w.token)}: {esc(w.reason)}"
            for w in r.warnings]
    if unchecked:
        more.append("Not checked: SOL, stablecoins, and anything past your "
                    f"{watcher.MAX_CHECKED} biggest tokens.")
    if r.hidden:
        more.append(f"Ignoring {r.hidden} holding{'s' if r.hidden != 1 else ''} under "
                    f"${watcher.MIN_VALUE_USD:g} or with no price.")
    return with_details(short, more) if more else "\n".join(short)


_VERDICT_ICON = {"allow": "✅", "warn": "⚠️", "block": "⛔"}


def render_price(p: PriceVerdict) -> str:
    short = [badge(p) + f"{_VERDICT_ICON.get(p.verdict, '⚠️')} <b>{esc(p.verdict.upper())}</b> · {token_name(p.token)}"]
    if p.market_price_usd is None:
        return "\n".join(short + ["No market price found, so this quote can't be checked."])
    over = (p.deviation_pct or 0) > 0
    short += [f"Quote {fmt_price(p.quoted_price_usd)} vs market {fmt_price(p.market_price_usd)} "
              f"(<b>{p.deviation_pct:+,.1f}%</b>)",
              "Price looks fair." if p.verdict == "allow" else "You would overpay." if over
              else "Suspiciously cheap: it may be an old quote or the wrong token."]
    return with_details(short, [esc(p.reason), sources_block(p.sources)])
