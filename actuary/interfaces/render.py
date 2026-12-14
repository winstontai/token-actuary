"""Telegram HTML rendering (parse_mode=HTML).

HTML is used instead of MarkdownV2 because escaping is three characters (& < >)
and a stray character from the data can never break the message. Every figure is
shown next to a Source link; objects with is_stub=True get a "demo data" badge.
"""
from __future__ import annotations

import functools
import re
from html import escape, unescape

from .. import cg, watcher
from ..contracts import (DDMemo, ExitWarning, Holding, InsuranceQuote, MoveNote, Narrative, NarrativeCoin,
                         NarrativeReport, Source,
                         SurvivalOdds, TokenRef, chance, now_utc)
from ..moves._common import fmt_price, fmt_usd, short_addr
from ..text import defang, is_trusted_link
from .tools import PriceVerdict, WalletReport, pct, usd

TELEGRAM_LIMIT = 4096
STUB_BADGE = "🧪 <i>demo data</i>"
CREDIT = '<i>Powered by <a href="https://www.coingecko.com/en/api/">CoinGecko API</a></i>'
CREDIT_WALLET = CREDIT.replace("</i>", " · balances from Solana</i>")


def credited(line: str = CREDIT):
    """CoinGecko asks for its name next to the data, so every answer that shows its data ends with it."""
    def wrap(fn):
        @functools.wraps(fn)
        def rendered(*args) -> str:
            html = fn(*args)
            return html + ("" if html.endswith("</blockquote>") else "\n") + line
        return rendered
    return wrap


def esc(text) -> str:
    """For every piece of text that is not written in this file: no HTML, and no "site.com" or "@name"
    that Telegram would turn into a link by itself."""
    return escape(defang(str(text)), quote=False)


def link(label: str, url: str) -> str:
    """Clickable only for the few sites we quote (text.LINK_HOSTS): a token's name or description can hold
    any link its maker likes. Other web links lose the link, API-only sources are shown as code."""
    if is_trusted_link(url):
        return f'<a href="{escape(url, quote=True)}">{esc(label)}</a>'
    if str(url).lower().startswith(("http:", "https:")):
        return esc(label)
    return f"{esc(label)} (<code>{escape(str(url), quote=False)}</code>)"     # no auto-links inside code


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


# An escaped character is hidden behind a private code point until the line has been parsed, so "\\[x](url)"
# from a token's name stays text instead of turning into a link.
_HIDE = 0xE000
_HIDDEN = re.compile("[\ue000-\ue07f]")


def _show(text: str) -> str:
    return _HIDDEN.sub(lambda m: chr(ord(m.group(0)) - _HIDE), text)


def _inline(line: str) -> str:
    out, pos = [], 0
    for m in _INLINE.finditer(line):
        out.append(esc(_show(line[pos:m.start()])))
        if m.group("ltext") is not None:
            out.append(link(_show(m.group("ltext")), _show(m.group("url"))))
        elif m.group("code") is not None:
            out.append(f"<code>{escape(_show(m.group('code')), quote=False)}</code>")
        elif m.group("b2") is not None or m.group("b1") is not None:
            out.append(f"<b>{esc(_show(m.group('b2') or m.group('b1')))}</b>")
        else:
            out.append(f"<i>{esc(_show(m.group('i')))}</i>")
        pos = m.end()
    out.append(esc(_show(line[pos:])))
    return "".join(out)


def md_to_html(md: str) -> str:
    """Convert the small Markdown subset other parts and Claude emit (Telegram Markdown,
    MarkdownV2 escapes, or CommonMark-ish) into safe Telegram HTML, line by line so tags
    never span a line (which keeps `chunk` safe)."""
    lines = []
    for raw in _HIDDEN.sub("", md or "").replace("\r\n", "\n").split("\n"):
        line = _MDV2_ESCAPE.sub(lambda m: chr(_HIDE + ord(m.group(1))), raw)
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


_ATOM = re.compile(r"<[^>]+>|&#?\w+;|.", re.S)      # what a message may not be cut inside of


def chunk(text: str, limit: int | None = None) -> list[str]:
    """Split on line boundaries so every message stays under Telegram's limit. Formatting that is open at a cut is closed
    there and opened again in the next message: Telegram refuses a message with half a tag pair."""
    limit = limit or MAX_VISIBLE
    if visible_len(text) <= limit:                     # Telegram does not count tags and link targets
        return [text]
    parts: list[str] = []
    cur, used, opened = "", 0, []

    def put(piece: str) -> None:
        nonlocal cur, used
        cur, used = cur + piece, used + visible_len(piece)
        for tag in _TAG.findall(piece):
            if not tag.startswith("</"):
                opened.append(tag)
            elif opened:
                opened.pop()

    def cut() -> None:
        nonlocal cur, used
        if _TAG.sub("", cur).strip():
            parts.append(cur + "".join(f"</{t[1:-1].split()[0]}>" for t in reversed(opened)))
        cur, used = "".join(opened), 0

    for i, line in enumerate(text.split("\n")):
        size = visible_len(line)
        if used + size + 1 > limit and used:
            cut()
        elif i:
            put("\n")
        for piece in [line] if size <= limit else _ATOM.findall(line):
            if used + visible_len(piece) > limit:      # only inside a line longer than a whole message
                cut()
            put(piece)
    cut()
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
    return head + details(more, MAX_VISIBLE - 60 - visible_len(head))          # 60: room for the credit line


def money(x: float | None) -> str:
    """Compact dollars for headlines: $512, $12.3k, $1.39M."""
    return fmt_usd(x)


def token_name(t: TokenRef) -> str:
    name = t.symbol or t.name or short_addr(t.address)
    return f"<b>{link(name, token_page_url(t))}</b>"


def token_head(t: TokenRef) -> str:
    extra = f" · {esc(t.name)}" if t.name and t.symbol and t.name.lower() != t.symbol.lower() else ""
    return token_name(t) + extra + (f" · {esc(t.network)}" if t.network != "solana" else "")


_SERIOUS = ("mint authority", "freeze authority", "top-10 holders own", "volume looks fake")


def level(p30: float) -> str:
    """Colour for the chance of losing half (or dying) in 30 days, explained in /help."""
    return "🟢" if p30 < 0.10 else "🟡" if p30 < 0.30 else "🔴"


def risk_dot(o: SurvivalOdds | None) -> str:
    if o is None or o.status in ("pegged", "unknown"):
        return "⚪"
    if o.status in ("dead", "collapsed"):
        return "🔴"
    flags = [f.lower() for f in o.hazard_flags]
    if any("honeypot" in f for f in flags):
        return "🔴"
    if not o.conditional_alive:
        return "⚪"
    dot = level(o.drop_half.get(30, 1 - o.conditional_alive.get(30, min(o.conditional_alive.values()))))
    return "🟡" if dot == "🟢" and any(f.startswith(_SERIOUS) for f in flags) else dot


# first words of a model flag -> what the headline says. Anything else is only in the details.
_SHORT_FLAGS = [
    ("already collapsed", "Down 99%+ from its peak, still trading"),
    ("dead right now", "Almost no trading for a week or more"),
    ("already 98.", "Already down 98%+: a small further fall counts as dying"),
    ("low confidence", "Nothing comparable to judge it by"),
    ("no odds: the price moved", "Looks like a stablecoin, so no odds"),
    ("no odds", "Nothing comparable to judge it by"),
    ("geckoterminal flags this token as a honeypot", "Flagged as a honeypot: you may not be able to sell"),
    ("mint authority", "More supply can still be minted"),
    ("freeze authority", "Tokens can be frozen"),
    ("volume looks fake", "Volume looks fake"),
    ("top-10 holders own", None),                       # keeps its number
    ("under a day old", "Very new, so the odds are rough"),
    ("cohort is solana launches", "Odds come from Solana launches"),
]


def short_flags(flags: list[str]) -> list[str]:
    out, left = [], list(flags)
    for prefix, text in _SHORT_FLAGS:
        for f in left:
            if f.lower().startswith(prefix):
                left.remove(f)                        # one line per flag, its most specific one
                say = text or f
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


def odds_line(d: dict[int, float]) -> str:
    return " · ".join(f"{k}d <b>{esc(chance(v, whole))}</b>" for k, v in sorted(d.items()))


def whole(p: float) -> str:
    return f"{p * 100:.0f}%"


def odds_lines(o: SurvivalOdds) -> list[str]:
    dies = {k: 1 - v for k, v in o.conditional_alive.items()}
    return ([f"📉 Halves or dies: {odds_line(o.drop_half)}"] if o.drop_half else []) + [f"💀 Dies: {odds_line(dies)}"]


def age(days: float) -> str:
    return "under 2 hours" if days * 24 < 2 else f"{days * 24:.0f} hours" if days < 2 else f"{days:.0f} days" if days < 365 else f"{days / 365.25:.1f} years"


def hundred(x: float) -> str:
    """What $100 became, from the worth of $1."""
    return "under $1" if x < 0.01 else f"${100 * x:,.0f}"


def money_lines(o: SurvivalOdds) -> list[str]:
    """The headline: money people can picture, not only chances."""
    if not o.money:
        return []
    last = max(o.money)
    end = o.money[last]
    lines = ["💵 <b>$100 in past tokens like this typically became:</b>",
             " · ".join(f"{d} day{'' if d == 1 else 's'} <b>{hundred(m['typical'])}</b>" for d, m in sorted(o.money.items())),
             f"🎯 {chance(end['doubled'], whole)} doubled on the way, {chance(end['up'], whole)} were still up after {last} days"]
    dies = 1 - o.conditional_alive.get(30, 1.0)
    if dies >= 0.5 and o.money.get(30, end)["typical"] >= 0.5:
        lines.append(f"⚠️ But {chance(dies, whole)} died within 30 days. With almost nobody trading, you may not get that price")
    return lines


# --------------------------------------------------------------------------- objects

def money_note(o: SurvivalOdds) -> str:
    if not o.money:
        return ""
    last = max(o.money)
    return (f"\"Typically\" = half did better, half worse. The best quarter still had {hundred(o.money[last]['best_quarter'])} or more "
            f"after {last} days. Before fees; a token that can't be sold any more counts as $0.")


def _odds_details(o: SurvivalOdds) -> list[str]:
    lines = []
    if o.conditional_alive:
        lines += [f"Based on {o.cohort_size:,} past tokens that looked like this: {esc(o.cohort_label)}.",
                  money_note(o),
                  "\"Dies\" = a week with almost no trading, or down 99% from its peak."]
    if o.alive_at:
        lines.append(f"For scale, {esc(o.curve_label or o.cohort_label)} still trading: "
                     + " · ".join(f"day {k} {pct(v)}" for k, v in sorted(o.alive_at.items())))
    lines += [f"• {esc(f)}" for f in o.hazard_flags]
    return lines


@credited()
def render_odds(o: SurvivalOdds) -> str:
    short = [badge(o) + f"{risk_dot(o)} {token_head(o.token)}"]
    if o.conditional_alive:
        short += [*money_lines(o), "", *odds_lines(o)]
    short.append(f"Age: {age(o.age_days)}")
    short += short_flags(o.hazard_flags)[:3]
    return with_details(short, _odds_details(o) + [sources_block(o.sources)])


def risk_level(p: float, days: int) -> str:
    """p = chance of halving (or dying) in `days`. A short window is judged by its 30-day pace,
    a long one by its own total."""
    dot = level(max(p, 1 - (1 - min(p, 1.0)) ** (30 / days)))
    return dot + {"🟢": " Low risk", "🟡": " Medium risk", "🔴": " High risk"}[dot]


def out_of(p: float) -> str:
    """A chance in plain words: 0.0056 -> "about 6 in 1,000"."""
    if p < 0.0005:
        return "less than 1 in 1,000"
    if p >= 0.995:
        return "more than 99 in 100"
    return f"about {p * 1000:.0f} in 1,000" if p < 0.02 else f"about {p * 100:.0f} in 100"


@credited()
def render_quote(q: InsuranceQuote) -> str:
    if not q.available:   # never show the placeholder $0 premium / 0% as if they were odds
        return "\n".join([badge(q) + f"🛡 {token_head(q.token)}", f"<b>No quote.</b> {esc(q.refusal)}"])
    short = [badge(q) + f"🛡 {token_head(q.token)}"]
    window = f"{q.days} day{'' if q.days == 1 else 's'}"
    halves = q.death_prob if q.drop_half_prob is None else q.drop_half_prob
    short.append(f"{risk_level(halves, q.days)}: {out_of(q.death_prob)} chance it dies within {window}")
    if q.drop_half_prob is not None:
        short.append(f"Far more likely: it loses half its value ({chance(halves, whole)})"
                     if halves > 2 * q.death_prob else f"Chance it loses half or dies: {chance(halves, whole)}")
    short.append(f"<b>Not insurable:</b> the fee would be the full {dollars(q.coverage_usd)}"
                 if q.premium_usd >= q.coverage_usd else
                 f"If insurance existed, covering {dollars(q.coverage_usd)} against dying would cost about <b>${q.premium_usd:,.2f}</b>")
    short.append("\"Dies\" = down 99% from its peak, or almost no trading for a week.")
    return with_details(short, [esc(q.explanation)])


_FLAG_ORDER = ["honeypot", "mint authority", "freeze authority", "brand new", "thin liquidity", "crash", "dev bag",
               "whale", "concentrated", "possible wash", "sell pressure", "liquidity vs cap", "low trust"]


def _flag_rank(label: str) -> int:
    return next((i for i, k in enumerate(_FLAG_ORDER) if label.lower().startswith(k)), len(_FLAG_ORDER))


_TREND_ICON = {"trending": "🔥", "heating_up": "📈"}


def story_lines(m: DDMemo) -> list[str]:
    lines = [esc(m.trend.detail)] if m.trend and m.trend.detail else []
    if m.lore and m.lore.by == "AI":
        lines.append("The lore was written by AI" + (
            " from " + ", ".join(link(s.label, s.url) for s in m.lore.sources) if m.lore.sources else " from what its maker published") + ".")
    elif m.lore and m.lore.by != "none":
        lines.append((f"Lore: {esc(m.lore.full)}" if m.lore.full else "Lore from")
                     + " " + ", ".join(link(s.label, s.url) for s in m.lore.sources))
    return lines


@credited()
def render_memo(m: DDMemo) -> str:
    def fact(*labels: str) -> str | None:
        return next((f.value for lab in labels for f in m.facts if f.label.startswith(lab)), None)

    def join(*pairs: tuple[str, str | None]) -> str:
        return " · ".join(f"{k}{esc(v)}" for k, v in pairs if v)

    o = m.survival              # the insurance quote is only shown by /insure, which explains it
    short = [badge(m, o) + f"{risk_dot(o)} {token_head(m.token)}"]
    change = fact("24h change")
    if price := fact("Price"):
        short.append(f"{esc(price)}" + (f" ({esc(change)} today)" if change else ""))
    if m.trend:
        short.append(f"{_TREND_ICON.get(m.trend.status, '💤')} {esc(m.trend.text)}")
    if o and o.conditional_alive:
        short += ["", *(money_lines(o) or odds_lines(o)[:1])]
        if o.money and (worse := o.drop_half.get(max(o.money))) is not None:
            short.append(f"📉 {chance(worse, whole)} halved or died within {max(o.money)} days")
    elif o is None:
        short.append("Odds unavailable right now")
    if m.lore:
        short += ["", f"📖 <b>Lore:</b> {esc(m.lore.text)}"]
    flags = sorted((f for f in m.facts if f.label.startswith("Red flag: ")),
                   key=lambda f: _flag_rank(f.label.removeprefix("Red flag: ")))
    short.append("")
    if o and not o.conditional_alive:
        short += [x.replace("⚠️", "🚩" if o.status in ("dead", "collapsed") else "ℹ️") for x in short_flags(o.hazard_flags)[:1]]
    if o and o.collapsed:
        flags = [f for f in flags if "Far below ATH" not in f.label]
    for f in flags[:4]:
        say = f.value.replace("non-LP ", "")
        if f.label == "Red flag: Brand new" and o:
            say = f"only {age(o.age_days)} old".replace("only under", "under")
        short.append(f"🚩 {esc(say[:1].upper() + say[1:])}")
    if len(flags) > 4:
        short.append(f"+{len(flags) - 4} more in details")
    if m.incomplete:
        short.append("ℹ️ Some checks couldn't run just now, so this is not the full picture")
    elif not flags and not (o and o.status in ("dead", "collapsed")):
        short.append("✅ No red flags found" if m.facts else "No market data found")
    stats = [x for x in (join(("Cap ", (fact("Market cap") or "").split(" (")[0]), ("Liquidity ", fact("DEX liquidity"))),
                         join(("Holders ", fact("Holders")), ("Top 10 own ", "" if any("Concentrated" in f.label for f in flags)
                               else (fact("Top-10") or "").split(" (")[0])))
             if x]
    if stats:
        short += [""] + stats
    return with_details(short, [money_note(o) if o else "", *story_lines(m), md_to_html(m.markdown)])


@credited()
def render_move(n: MoveNote) -> str:
    e = n.event
    short = [badge(n) + f"{'📈' if e.pct_change >= 0 else '📉'} {token_name(e.token)} "
             f"<b>{e.pct_change:+.1f}%</b> in {esc(e.window)} · {fmt_price(e.price_usd)}"]
    drivers = [f"• {esc(f.label)}: {esc(f.value)} ({link('source', f.source.url)})" for f in n.drivers]
    bullets = [x for x in md_to_html(n.markdown).split("\n") if x.lstrip().startswith("•")] or drivers
    short += [shorten(b) for b in bullets[:3]] or ["No clear reason found in the data."]
    more = bullets + [d for d in drivers if d.split(" (<a")[0] not in "\n".join(bullets)]
    if n.survival_context:
        more.append(f"Odds: {esc(n.survival_context)}")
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


@credited()
def render_crash(a) -> str:
    """watcher.Alert of kind "crash" or "drained"."""
    w = a.warning
    what, _, left = w.reason.partition("; ")
    icon, word = ("💥", "CRASHED") if a.kind == "crash" else ("🚱", "LIQUIDITY DRAINED")
    up = lambda x: esc(x[:1].upper() + x[1:])  # noqa: E731
    return "\n".join(x for x in [
        badge(w) + f"{icon} {token_name(w.token)} <b>{word}</b>", up(what) + ".", up(left) + "." if left else "",
        f"<i>Wallet {esc(short_addr(w.wallet))}</i>"] if x)


@credited()
def render_doubled(a) -> str:
    """watcher.Alert of kind "doubled": what it is worth now, then what past ones did next."""
    w = a.warning
    now, _, past = w.reason.partition("; ")
    return "\n".join(x for x in [
        badge(w) + f"🎯 {token_name(w.token)} <b>{esc(w.short)}</b>", esc(now[:1].upper() + now[1:]) + ".",
        ("\n" + esc(past[:1].upper() + past[1:]) + ".") if past else "",
        f"<i>Wallet {esc(short_addr(w.wallet))}</i>"] if x)


@credited()
def render_riskier(alerts: list) -> str:
    """One message for every holding that got riskier in this scan."""
    short = [badge(*(a.warning for a in alerts))
             + ("<b>A holding got riskier</b>" if len(alerts) == 1 else f"<b>{len(alerts)} holdings got riskier</b>")]
    more = []
    for a in alerts[:10]:
        w = a.warning
        short.append(f"{_SEVERITY_ICON[w.severity]} {token_name(w.token)} {money(a.value_usd)}: {_why(w)}")
        more.append(f"{token_name(w.token)}: {esc(w.reason)}")
    if len(alerts) > 10:
        short.append(f"+{len(alerts) - 10} more, see /watch")
    return with_details(short, more + [f"Wallet <code>{esc(alerts[0].warning.wallet)}</code>"])


def render_blind(wallet: str, minutes: int | None) -> str:
    w = esc(short_addr(wallet))
    if minutes is None:
        return f"📡 I can see wallet {w} again."
    return (f"📡 I haven't been able to check wallet {w} for {minutes} min, so you may miss a crash. "
            "I'll tell you when it works again.")


def _row(items: list[Holding], limit: int = 8) -> str:
    text = " · ".join(f"{token_name(h.token)} {money(h.value_usd)}" for h in items[:limit])
    return text + (f" · +{len(items) - limit} more" if len(items) > limit else "")


@credited(CREDIT_WALLET)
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
        short += ["", "✅ No warning signs: " + _row(fine)]
    if unchecked:
        short += ["", "▫️ Not checked: " + _row(unchecked, 4)]
    more = [f"{_SEVERITY_ICON[w.severity]} <b>{esc(w.severity.upper())}</b> {token_name(w.token)}: {esc(w.reason)}"
            for w in r.warnings]
    if unchecked:
        more.append("Not checked: SOL, stablecoins, anything past your "
                    f"{watcher.MAX_CHECKED} biggest tokens, and tokens CoinGecko had no answer for.")
    if r.hidden:
        more.append(f"Ignoring {r.hidden} holding{'s' if r.hidden != 1 else ''} under "
                    f"${watcher.MIN_VALUE_USD:g} or with no price.")
    return with_details(short, more) if more else "\n".join(short)


_VERDICT_ICON = {"allow": "✅", "warn": "⚠️", "block": "⛔"}


@credited()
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


# --------------------------------------------------------------------------- narratives

SHOWN_THEMES, SHOWN_COINS, LISTED_COINS = 5, 3, 9


def new_stories(r: NarrativeReport) -> list[Narrative]:
    return [n for n in r.themes if n.status == "new"][:SHOWN_THEMES]


def _change(c: NarrativeCoin) -> str:
    """+42%, \u221215%, and 12x instead of +1,100%. Past 1,000x it is measured from a first trade at almost nothing: "new"."""
    p = c.change_24h_pct
    if p >= 900:
        return "new" if p >= 99_900 else f"{p / 100 + 1:,.0f}x"
    p = round(p)
    return f"+{p}%" if p > 0 else f"\u2212{-p}%" if p < 0 else "0%"


def _coin(c: NarrativeCoin) -> str:
    return f"{link(c.token.symbol or short_addr(c.token.address), token_page_url(c.token))} {_change(c)}"


def _left_out(n: Narrative) -> list[str]:
    parts = [f"\U0001f480 {n.crashed} more already crashed 90%"] if n.crashed else []
    return [" \u00b7 ".join(parts + ([f"\U0001f3ad {n.staged} more with staged trading"] if n.staged else []))] if parts or n.staged else []


@credited()
def render_narratives(r: NarrativeReport) -> str:
    mins = int((now_utc() - r.generated_at).total_seconds() // 60)
    lines = ["🧭 <b>What people are buying today</b>"]
    for n in new_stories(r):
        lines += ["", f"{n.emoji} <b>{esc(n.name)}</b> \u00b7 {n.coin_count} coins \u00b7 {money(n.volume_24h_usd)}"]
        if n.why:
            lines.append(f"<i>{esc(n.why)}</i>")
        lines.append(" \u00b7 ".join(_coin(c) for c in n.coins[:SHOWN_COINS]))
        lines += _left_out(n)
    if len(lines) == 1:
        lines += ["", "No new story stands out right now."]
    if usual := [n for n in r.themes if n.status == "always"][:4]:
        lines += ["", "<b>Always around:</b> " + " \u00b7 ".join(f"{n.emoji} {esc(n.name)} {n.coin_count}" for n in usual)]
    if r.copied:
        lines += ["", "⚠️ <b>Same name, different coins:</b> " + ", ".join(f"{esc(k)} ({v})" for k, v in list(r.copied.items())[:4])
                  + ". Check the address."]
    when = f"Checked {mins} min ago. " if mins >= 2 else ""
    left = f", {r.left_out} left out: too new, no longer traded or fake-looking" if r.left_out else ""
    return "\n".join(lines + ["", f"<i>{when}From {r.coins_looked_at} hot coins{left}. Price change and money are for 24 hours.</i>"])


@credited()
def render_narrative(n: Narrative) -> str:
    lines = [f"{n.emoji} <b>{esc(n.name)}</b>"]
    if n.why:
        lines.append(f"<i>{esc(n.why)}</i>")
    lines += ["", f"{n.coin_count} hot coins, {n.coins_up} up today, {money(n.volume_24h_usd)} traded"]
    lines.append(f"Names like this are {n.times_usual:,.0f}x more common than usual" if n.status == "new" else
                 "Always around, about as common as ever")
    lines += _left_out(n) + [""]
    lines += [f"\u2022 {_coin(c)} \u00b7 {money(c.volume_24h_usd)}" for c in n.coins[:LISTED_COINS]]
    return "\n".join(lines + ["", "<i>Hot isn't safe. Tap a coin for its full check.</i>"])
