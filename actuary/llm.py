"""Shared Claude wrapper. Owned by the main session: do not edit from a part's session.

Rule for every caller: Claude only phrases and explains. Every number in its output
must come from the data you pass in; never ask it to estimate odds or prices.
"""
from __future__ import annotations

import anthropic

from . import config  # noqa: F401  (loads .env so ANTHROPIC_API_KEY is visible)

MODEL = "claude-opus-5-5"
_client: anthropic.Anthropic | None = None


class RefusalError(RuntimeError):
    pass


def client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic()
    return _client


def write(system: str, user: str, max_tokens: int = 4000, effort: str = "low") -> str:
    """One-shot text generation. `effort` low|medium|high (Opus 5.5 thinking is always on)."""
    response = client().beta.messages.create(
        model=MODEL,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": effort},
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if response.stop_reason == "refusal":
        raise RefusalError(str(getattr(response, "stop_details", "")))
    return "".join(b.text for b in response.content if b.type == "text").strip()
