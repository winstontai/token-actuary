"""Why-did-it-move notes (owned by the `moves` session).

Public API (signatures are a contract; keep them):
    detect_moves(tokens: list[TokenRef] | None = None, threshold_pct: float = 20.0) -> list[MoveEvent]
        tokens=None -> scan market-wide (top gainers/losers, Solana trending pools)
        Optional keyword `dedupe=True`: False skips the seen-moves state (for on-demand checks).
    explain_move(event: MoveEvent) -> MoveNote

Detection is polling (see `detect.py` for sources and the de-dup rule). Drivers are in
`explain.py`, note writing (Claude with a checked fallback template) in `notes.py`.
Runnable loop: `python -m actuary.moves.loop`.
"""
from __future__ import annotations

from ..contracts import MoveEvent, MoveNote, Source, TokenRef
from . import detect as _detect
from . import explain as _explain
from . import notes as _notes


def detect_moves(tokens: list[TokenRef] | None = None, threshold_pct: float = 20.0,
                 *, dedupe: bool = True) -> list[MoveEvent]:
    return _detect.detect(tokens, threshold_pct, dedupe=dedupe)


def explain_move(event: MoveEvent) -> MoveNote:
    ctx = _explain.Context(event)
    drivers = _explain.gather(ctx)
    if ctx.coingecko_id and not event.token.coingecko_id:
        event.token.coingecko_id = ctx.coingecko_id
    surv_text, surv_sources = _explain.survival_context(event.token)
    head = _explain.headline_fact(event)
    markdown, _used_llm = _notes.write_note(event, drivers, surv_text)
    sources: list[Source] = []
    for s in [head.source] + [f.source for f in drivers] + surv_sources:
        if all(s.url != x.url for x in sources):
            sources.append(s)
    return MoveNote(event=event, markdown=markdown, drivers=drivers, survival_context=surv_text,
                    sources=sources, is_stub=False)


__all__ = ["detect_moves", "explain_move"]
