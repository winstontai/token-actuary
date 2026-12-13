"""Shared Claude wrapper. Owned by the main session: do not edit from a part's session.

Rule for every caller: Claude only phrases and explains. Every number in its output
must come from the data you pass in; never ask it to estimate odds or prices.
"""
from __future__ import annotations

import anthropic

from . import config  # noqa: F401  (loads .env so ANTHROPIC_API_KEY is visible)

MODEL = "claude-haiku-5-5"
_client: anthropic.Anthropic | None = None


class RefusalError(RuntimeError):
    pass


class TruncatedError(RuntimeError):
    """Output hit max_tokens; callers fall back to their template."""


def client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic()
    return _client


def write(system: str, user: str, max_tokens: int = 4000, effort: str = "low") -> str:
    """One-shot text generation. `effort` low|medium|high. Thinking is on by default and counts toward max_tokens."""
    response = client().messages.create(
        model=MODEL,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": effort},
    )
    if response.stop_reason == "refusal":
        raise RefusalError(str(getattr(response, "stop_details", "")))
    if response.stop_reason == "max_tokens":
        raise TruncatedError(f"output cut off at {max_tokens} tokens")
    return "".join(b.text for b in response.content if b.type == "text").strip()
