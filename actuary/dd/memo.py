"""Render the DD memo: deterministic survival header, then a body written by Claude
from the facts only (checked for invented numbers and links), with a template fallback.

Output is Telegram legacy Markdown (parse_mode="Markdown"): *bold*, _italic_, [text](url).
"""
from __future__ import annotations

import json
import os
import re

from ..contracts import InsuranceQuote, SurvivalOdds, survival_chance
from .facts import SECTIONS, Snapshot
from .fmt import age_text, esc, share, src_link

TELEGRAM_LIMIT = 4000   # Telegram caps a message at 4096 chars
MAX_BODY = 3400


def survival_block(snap: Snapshot, odds: SurvivalOdds | None, quote: InsuranceQuote | None,
                   error: str | None = None) -> str:
    sym = esc(snap.token.symbol or snap.token.name or "token")
    if odds is None:
        return f"*Survival ({sym}):* odds unavailable ({esc(error or 'model error')})."
    src = odds.sources[0].url if odds.sources else ""
    horizon = 90 if 90 in odds.alive_at else max(odds.alive_at) if odds.alive_at else None
    size, label = odds.curve_size or odds.cohort_size, odds.curve_label or odds.cohort_label
    parts = [f"*Survival ({sym}):* " + (f"of {size:,} past tokens ({esc(label)})" if size else esc(label))]
    if horizon is not None:
        parts.append(f", {share(odds.alive_at[horizon])} were alive at {horizon} days")
    if odds.median_lifespan_days is not None:
        parts.append(f"; median lifespan {age_text(odds.median_lifespan_days)}")
    parts.append(". " + src_link(src) if src else ".")
    lines = ["".join(parts)]
    if odds.conditional_alive:
        cond = ", ".join(f"{survival_chance(p, share)} to last {d} more days" for d, p in sorted(odds.conditional_alive.items()))
        basis = f" (based on {esc(odds.cohort_label)})" if odds.curve_label else ""
        lines.append(f"At {age_text(odds.age_days)} old: {cond}{basis}.")
    for h in odds.hazard_flags[:3]:
        lines.append(f"- {esc(h)}")
    if quote is not None and not quote.available:
        lines.append(f"*Insurance:* no quote. {esc(quote.refusal)}")
    elif quote is not None:
        lines.append(f"*Insurance:* covering ${quote.coverage_usd:,.0f} for {quote.days} days costs "
                     f"${quote.premium_usd:,.2f} ({share(quote.death_prob)} chance it dies in that window).")
    if odds.is_stub or (quote is not None and quote.is_stub):
        lines.append("_Survival numbers are placeholders until the model ships._")
    return "\n".join(lines)


def header(snap: Snapshot, alternatives: list[str], note: str | None) -> str:
    t = snap.token
    title = f"*{esc(t.name or t.symbol or t.address)}*" + (f" ({esc(t.symbol)})" if t.symbol else "")
    links = " | ".join(f"[{k}]({v})" for k, v in snap.links.items())
    lines = [f"{title} on {esc(t.network)}" + (f" | {links}" if links else ""), f"`{t.address}`"]
    if note:
        lines.append(f"_{esc(note)}_" + (" Others: " + esc("; ".join(alternatives)) if alternatives else ""))
    return "\n".join(lines)


def _lines(facts) -> list[str]:
    """One bullet per run of consecutive facts that share a source (max 3), link at the end."""
    out, run = [], []
    for f in list(facts) + [None]:
        if run and (f is None or f.source.url != run[-1].source.url or len(run) == 3):
            out.append("- " + "; ".join(f"{x.label}: {x.value}" for x in run) + " " + src_link(run[-1].source.url))
            run = []
        if f is not None:
            run.append(f)
    return out


def template_body(snap: Snapshot, budget: int = MAX_BODY) -> str:
    out: list[str] = []
    if snap.flags:
        out.append("*Red flags*")
        out += _lines(snap.flags)
    else:
        out.append("*Red flags:* none of our checks fired.")
    for sec in SECTIONS:
        if snap.sections[sec]:
            out.append(f"\n*{sec}*")
            out += _lines(snap.sections[sec])
    body = "\n".join(out)
    return body if len(body) <= budget else body[:budget - 4].rsplit("\n", 1)[0] + "\n..."


# ---------------- LLM body ----------------

SYSTEM = """You write short crypto due-diligence memos for a Telegram bot, in Telegram legacy Markdown \
(*bold*, _italic_, [text](url); no headings with #, no tables, no HTML).
Rules:
- Use ONLY the facts in the JSON you are given. Never invent, estimate, compute, round or convert a number: \
copy each figure exactly as written in its "value".
- Every figure you mention is followed by its source link written as [src](url) with that fact's url. \
If a url does not start with http, write it in plain parentheses instead of a link.
- Start with a one-line plain-English verdict (no numbers needed), then a *Red flags* list (every flag given, \
each with its link), then the most decision-relevant facts grouped as *Market*, *Liquidity*, *Holders*, \
*Safety*, *Comparables* (skip empty groups). Use "- " bullets.
- Do not repeat the survival odds or the insurance quote; they are printed above your text.
- At most 1800 characters. No emoji. No investment advice; describe risk, do not tell the reader to buy or sell."""

NUM = re.compile(r"\d+(?:[.,]\d+)*")
LINK = re.compile(r"\]\(([^)\s]+)\)")


def _payload(snap: Snapshot) -> dict:
    return {
        "token": {"name": snap.token.name, "symbol": snap.token.symbol, "network": snap.token.network,
                  "listed_on_coingecko": snap.listed},
        "red_flags": [{"flag": f.label, "detail": f.value, "url": f.source.url} for f in snap.flags],
        "facts": {sec: [{"label": f.label, "value": f.value, "url": f.source.url} for f in snap.sections[sec]]
                  for sec in SECTIONS if snap.sections[sec]},
    }


def _norm(n: str) -> str:
    return n.replace(",", "")


def check_body(body: str, payload_text: str) -> list[str]:
    """Problems that make an LLM body unusable: numbers or links not present in the payload."""
    problems = []
    allowed_urls = set(re.findall(r'"url": "([^"]+)"', payload_text))
    for url in LINK.findall(body):
        if url not in allowed_urls:
            problems.append(f"unknown link {url}")
    text = LINK.sub("]()", body)
    allowed_nums = {_norm(n) for n in NUM.findall(payload_text)}
    for n in NUM.findall(text):
        if _norm(n) not in allowed_nums:
            problems.append(f"number {n} not in facts")
    if len(body) > MAX_BODY:
        problems.append("too long")
    return problems


def llm_body(snap: Snapshot) -> tuple[str | None, str]:
    """(body, why) -> body is None when the LLM is unavailable or its output failed the checks."""
    if os.environ.get("DD_NO_LLM"):
        return None, "DD_NO_LLM set"
    payload_text = json.dumps(_payload(snap), ensure_ascii=False, indent=1)
    try:
        from .. import llm
        body = llm.write(SYSTEM, "Facts JSON:\n" + payload_text, max_tokens=4000, effort="low")
    except Exception as e:   # no key, network, refusal: degrade to the template
        return None, f"llm unavailable: {type(e).__name__}"
    problems = check_body(body or "", payload_text)
    if not body or problems:
        return None, "llm output rejected: " + "; ".join(problems[:3])
    return body, "llm"


def render(snap: Snapshot, odds, quote, alternatives, note, survival_error=None) -> tuple[str, str]:
    head = "\n".join([survival_block(snap, odds, quote, survival_error), "", header(snap, alternatives, note), ""])
    budget = min(MAX_BODY, TELEGRAM_LIMIT - len(head) - 1)
    body, how = llm_body(snap)
    if body is None or len(body) > budget:
        body, how = template_body(snap, budget), (how if body is None else "template (llm body too long)")
    return head + "\n" + body, how
