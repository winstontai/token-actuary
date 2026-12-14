"""Try Token Actuary in a terminal. Needs only COINGECKO_API_KEY: no Telegram, no Claude.

    python ask.py WIF                        full check
    python ask.py https://dexscreener.com/solana/<pair>
    python ask.py odds BONK                  chance it halves or dies
    python ask.py price WIF 0.12             is this swap price fair? (a network can follow: ... 0.12 eth)
    python ask.py insure WIF 500 30          risk as a pretend insurance fee
    python ask.py why WIF                    why did it move?
    python ask.py narratives                 what people are buying today
    python ask.py <solana wallet>            what in this wallet is at risk
"""
import os
import re
import sys
from html import unescape

os.environ.setdefault("DD_NO_LLM", "1")

from actuary import cg, config  # noqa: E402,F401  (config loads .env)
from actuary.interfaces import render, tools  # noqa: E402


def answer(words: list[str]) -> str:
    cmd, rest = words[0].lower(), words[1:]
    if cmd == "odds" and rest:
        return render.render_odds(tools.odds_for(" ".join(rest)))
    if cmd == "price" and len(rest) in (2, 3):
        return render.render_price(tools.price_verdict(rest[0], float(rest[1]), *rest[2:]))
    if cmd == "insure" and len(rest) >= 2:
        return render.render_quote(tools.quote_for(rest[0], float(rest[1]), int(rest[2]) if len(rest) > 2 else 30))
    if cmd == "why" and rest:
        token, note = tools.move_for(" ".join(rest))
        return render.render_move(note) if note else f"{token.symbol} has not moved."
    if cmd in ("narratives", "narrative"):
        return render.render_narrative(tools.narrative_for(" ".join(rest))) if rest else \
            render.render_narratives(tools.narratives_now())
    found = tools.look_up(" ".join(words))
    return render.render_wallet(found) if isinstance(found, tools.WalletReport) else render.render_memo(found)


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
        print(__doc__)
        return 0
    try:
        html = answer(sys.argv[1:])
    except (ValueError, cg.DataUnavailable, cg.CoinGeckoError, RuntimeError) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(unescape(re.sub(r"<[^>]+>", "", html.replace("<blockquote expandable>", "\n").replace("</blockquote>", "\n\n"))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
