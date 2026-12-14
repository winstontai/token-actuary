"""Shared Claude wrapper.

Rule for every caller: Claude only phrases and explains. Every number in its output
must come from the data you pass in; never ask it to estimate odds or prices.
"""
from __future__ import annotations

import os

import anthropic

from .config import DATA_DIR   # importing config also loads .env, so ANTHROPIC_API_KEY is visible
from .limits import DailyMeter

MODEL = "claude-haiku-5-5"
BadRequest = anthropic.BadRequestError
_client: anthropic.Anthropic | None = None


# US dollars per million tokens (input, output), checked 2026-11. Prompts over 100k tokens cost 5x on Haiku 5.5.
PRICES = {"claude-haiku-5-5": (0.10, 0.50)}
SEARCH_USD = 0.01                  # one web search
UNKNOWN_PRICE = (10.0, 50.0)       # a model missing above counts as expensive, so the cap still holds
DAILY_USD = float(os.environ.get("CLAUDE_DAILY_USD", "1"))
SPENT = DailyMeter(DATA_DIR / "usage" / "claude_usd.json")


class BudgetError(RuntimeError):
    """Today's Claude budget is spent; callers fall back to their template."""


def cost_usd(model: str, usage) -> float:
    n = lambda k: getattr(usage, k, None) or 0  # noqa: E731
    price_in, price_out = PRICES.get(model, UNKNOWN_PRICE)
    written, read = n("cache_creation_input_tokens"), n("cache_read_input_tokens")
    factor = 5 if model in PRICES and n("input_tokens") + written + read > 100_000 else 1
    searches = getattr(getattr(usage, "server_tool_use", None), "web_search_requests", None) or 0
    return searches * SEARCH_USD + factor * (price_in * (n("input_tokens") + 1.25 * written + 0.1 * read) + price_out * n("output_tokens")) / 1e6


def create(api=None, **request):
    """messages.create that counts what it costs and refuses once today's budget is spent."""
    if SPENT.today() >= DAILY_USD:
        raise BudgetError(f"today's Claude budget of ${DAILY_USD:g} is spent")
    response = (api or client()).messages.create(**request)
    if (usage := getattr(response, "usage", None)) is not None:
        SPENT.add(cost_usd(request["model"], usage))
    return response


class RefusalError(RuntimeError):
    pass


class TruncatedError(RuntimeError):
    """Output hit max_tokens; callers fall back to their template."""


def client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic(timeout=45, max_retries=1)      # someone is waiting in a chat
    return _client


def ask(system: str, user: str, max_tokens: int = 4000, effort: str = "low", **more):
    """One question, the whole response. `effort` low|medium|high. Thinking is on by default and counts toward max_tokens."""
    response = create(
        model=MODEL,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": effort},
        **more,
    )
    if response.stop_reason == "refusal":
        raise RefusalError(str(getattr(response, "stop_details", "")))
    if response.stop_reason == "max_tokens":
        raise TruncatedError(f"output cut off at {max_tokens} tokens")
    return response


def write(system: str, user: str, max_tokens: int = 4000, effort: str = "low") -> str:
    """One-shot text generation."""
    return "".join(b.text for b in ask(system, user, max_tokens, effort).content if b.type == "text").strip()
