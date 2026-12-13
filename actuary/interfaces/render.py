"""Telegram HTML rendering (parse_mode=HTML).

HTML is used instead of MarkdownV2 because escaping is three characters (& < >)
and a stray character from the data can never break the message. Every figure is
shown next to a Source link; objects with is_stub=True get a "demo data" badge.
"""
from __future__ import annotations

import re
from html import escape

from .. import cg, watcher
from ..contracts import (DDMemo, ExitWarning, Holding, InsuranceQuote, MoveNote, Source,
                         SurvivalOdds, TokenRef, survival_chance)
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


# --------------------------------------------------------------------------- objects

def render_odds(o: SurvivalOdds) -> str:
    alive = " · ".join(f"day {k}: <b>{pct(v)}</b>" for k, v in sorted(o.alive_at.items()))
    cond = " · ".join(f"next {k}d: <b>{esc(survival_chance(v, pct))}</b>" for k, v in sorted(o.conditional_alive.items()))
    size, label = o.curve_size or o.cohort_size, o.curve_label or o.cohort_label
    lines = [badge(o) + token_line(o.token),
             f"Compared with: {esc(label)}" + (f" (<b>{size:,}</b> tokens)" if size and not o.curve_label else "")]
    if alive:
        lines.append(f"Alive at {alive}")
    if o.median_lifespan_days is not None:
        lines.append(f"Median lifespan: <b>{o.median_lifespan_days:g} days</b>")
    lines.append(f"This token is <b>{o.age_days:g} days</b> old." + (f" Chance it survives {cond}" if cond else ""))
    if cond and o.curve_label:
        lines.append(f"<i>Survival chances from here are based on {esc(o.cohort_label)}.</i>")
    for flag in o.hazard_flags:
        lines.append(f"⚠️ {esc(flag)}")
    return "\n".join(lines) + "\n" + sources_block(o.sources)


def render_quote(q: InsuranceQuote) -> str:
    if not q.available:   # never show the placeholder $0 premium / 0% as if they were odds
        return "\n".join([badge(q) + token_line(q.token),
                          f"🛡 <b>No quote.</b> {esc(q.refusal)}"])
    return "\n".join([
        badge(q) + token_line(q.token),
        f"🛡 Cover <b>{usd(q.coverage_usd)}</b> for <b>{q.days} days</b>: premium <b>{usd(q.premium_usd)}</b>",
        f"Chance it dies within {q.days} days: <b>{pct(q.death_prob)}</b>",
        esc(q.explanation),
        "<i>Hypothetical pricing from the survival model, not an insurance product.</i>",
    ])


def render_memo(m: DDMemo) -> str:
    srcs = [f.source for f in m.facts] + (m.survival.sources if m.survival else [])
    body = md_to_html(m.markdown)
    return badge(m, m.survival, m.quote) + body + "\n" + sources_block(srcs)


def render_move(n: MoveNote) -> str:
    e = n.event
    arrow = "📈" if e.pct_change >= 0 else "📉"
    lines = [badge(n) + f"{arrow} {token_line(e.token)} <b>{e.pct_change:+.1f}%</b> in {esc(e.window)} "
             f"(now {usd(e.price_usd)})", md_to_html(n.markdown)]
    if n.drivers:
        lines.append("<b>Drivers</b>")
        lines += [f"• {esc(f.label)}: {esc(f.value)} ({link('source', f.source.url)})" for f in n.drivers]
    if n.survival_context:
        lines.append(f"🧮 {esc(n.survival_context)}")
    return "\n".join(lines) + "\n" + sources_block(n.sources)


_SEVERITY_ICON = {"watch": "👀", "warn": "⚠️", "exit": "🚨"}


def render_warning(w: ExitWarning) -> str:
    probs = ", ".join(f"{pct(p)} within {k}d" for k, p in sorted(w.prob_dead_within.items()))
    lines = [badge(w) + f"{_SEVERITY_ICON.get(w.severity, '⚠️')} <b>{esc(w.severity.upper())}</b> {token_line(w.token)}",
             esc(w.reason)]
    if probs:
        lines.append(f"Chance it dies: <b>{probs}</b>")
    lines.append(f"Wallet <code>{esc(w.wallet)}</code>")
    return "\n".join(lines) + "\n" + sources_block(w.sources)


def render_collapse(w: ExitWarning) -> str:
    return "\n".join([
        badge(w) + f"💥 <b>COLLAPSED</b> {token_line(w.token)}",
        esc(w.reason[:1].upper() + w.reason[1:]) + ".",
        "It is now too small to watch, so this is the last alert about it.",
        f"Wallet <code>{esc(w.wallet)}</code>"]) + "\n" + sources_block(w.sources)


def render_holding(h: Holding) -> str:
    value = f" ≈ {usd(h.value_usd)}" if h.value_usd is not None else ""
    return f"• {token_line(h.token)}: {h.amount:,.4g}{value}"


def render_wallet(r: WalletReport) -> str:
    lines = [badge(r) + f"👛 <code>{esc(r.wallet)}</code> on {esc(r.network)}"]
    if r.holdings:
        lines.append("<b>Holdings</b>")
        lines += [render_holding(h) for h in r.holdings[:25]]
        if len(r.holdings) > 25:
            lines.append(f"… and {len(r.holdings) - 25} more")
    else:
        lines.append("No token holdings found." if not r.hidden else "Nothing here is worth watching.")
    if r.hidden:
        lines.append(f"<i>Ignoring {r.hidden} holding{'s' if r.hidden != 1 else ''} under "
                     f"${watcher.MIN_VALUE_USD:g} or with no price.</i>")
    if r.warnings:
        lines.append("")
        lines += [render_warning(w) for w in r.warnings]
    else:
        lines.append("✅ No exit warnings right now.")
    return "\n".join(lines)


_VERDICT_ICON = {"allow": "✅", "warn": "⚠️", "block": "⛔"}


def render_price(p: PriceVerdict) -> str:
    lines = [badge(p) + f"{_VERDICT_ICON.get(p.verdict, '⚠️')} <b>{esc(p.verdict.upper())}</b> {token_line(p.token)}",
             esc(p.reason)]
    if p.market_price_usd is not None:
        lines.append(f"Quote {usd(p.quoted_price_usd)} vs market {usd(p.market_price_usd)} "
                     f"(<b>{p.deviation_pct:+.2f}%</b>)")
    return "\n".join(lines) + "\n" + sources_block(p.sources)
