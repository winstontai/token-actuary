"""Polling loop: `python -m actuary.moves.loop [--interval 300] [--threshold 20] [--once]
[--max-notes 3] [--token solana:<mint> ...] [--wallet <address> ...]`.

Prints move notes (and wallet warnings whose severity changed) to stdout. The bot
can reuse `poll_once()` with its own sender instead of `print`.
Cost per poll: ~4 requests for the scan + ~6 per note + ~2 per checked holding.
"""
from __future__ import annotations

import argparse
import sys
import time
from typing import Callable

from ..contracts import ExitWarning, MoveNote, TokenRef
from . import detect_moves, explain_move

_last_severity: dict[tuple[str, str], str] = {}


def parse_token(spec: str) -> TokenRef:
    """"solana:<mint>" or "coingecko:<coin id>"."""
    net, _, addr = spec.partition(":")
    if not addr:
        net, addr = "solana", spec
    if net == "coingecko":
        return TokenRef(network="coingecko", address=addr, coingecko_id=addr)
    return TokenRef(network=net, address=addr)


def poll_once(tokens: list[TokenRef] | None = None, threshold: float = 20.0, max_notes: int = 3,
              wallets: list[str] | None = None,
              on_note: Callable[[MoveNote], None] | None = None,
              on_warning: Callable[[ExitWarning], None] | None = None) -> tuple[list[MoveNote], list[ExitWarning]]:
    notes: list[MoveNote] = []
    for ev in detect_moves(tokens, threshold)[:max_notes]:
        try:
            n = explain_move(ev)
        except Exception as e:
            print(f"[moves] explain failed for {ev.token.symbol}: {e}", file=sys.stderr)
            continue
        notes.append(n)
        if on_note:
            on_note(n)
    changed: list[ExitWarning] = []
    if wallets:
        from .. import watcher
        for w in wallets:
            try:
                for x in watcher.check_wallet(w):
                    k = (w, x.token.address)
                    if _last_severity.get(k) != x.severity:
                        _last_severity[k] = x.severity
                        changed.append(x)
                        if on_warning:
                            on_warning(x)
            except Exception as e:
                print(f"[watcher] {w}: {e}", file=sys.stderr)
    return notes, changed


def _print_note(n: MoveNote) -> None:
    print("=" * 60)
    print(n.markdown)
    sys.stdout.flush()


def _print_warning(w: ExitWarning) -> None:
    dead = ", ".join(f"{d}d {p * 100:.0f}%" for d, p in w.prob_dead_within.items())
    print(f"[{w.severity.upper()}] {w.token.symbol or w.token.address} in {w.wallet[:6]}…: {w.reason} "
          f"(P dead: {dead})")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m actuary.moves.loop", description=__doc__.splitlines()[0])
    ap.add_argument("--interval", type=float, default=300, help="seconds between polls (default 300)")
    ap.add_argument("--threshold", type=float, default=20.0, help="move threshold in percent (default 20)")
    ap.add_argument("--max-notes", type=int, default=3, help="notes written per poll (default 3)")
    ap.add_argument("--token", action="append", default=[], help="watch only these, e.g. solana:<mint>")
    ap.add_argument("--wallet", action="append", default=[], help="Solana wallet to check each poll")
    ap.add_argument("--once", action="store_true", help="poll once and exit")
    a = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    tokens = [parse_token(s) for s in a.token] or None
    while True:
        started = time.time()
        notes, warns = poll_once(tokens, a.threshold, a.max_notes, a.wallet, _print_note, _print_warning)
        print(f"-- poll done: {len(notes)} notes, {len(warns)} warning changes, {time.time() - started:.0f}s",
              file=sys.stderr)
        if a.once:
            return 0
        time.sleep(max(30.0, a.interval - (time.time() - started)))


if __name__ == "__main__":
    raise SystemExit(main())
