"""CoinGecko must be credited wherever its data is shown."""
from __future__ import annotations

import asyncio

from actuary.interfaces import mcp_server, render, tools
from actuary.watcher import Alert
from tests.test_interfaces import (WALLET, _explain, _detect, _holdings, _memo, _odds, _quote, _token, _warnings,
                                   assert_valid_html, parts)  # noqa: F401


def test_every_answer_with_market_data_credits_coingecko(parts):
    t, w = _token(), _warnings(WALLET)[0]
    shown = [render.render_memo(_memo("WIF")), render.render_odds(_odds(t)), render.render_quote(_quote(t, 500)),
             render.render_price(tools.price_verdict("WIF", 2.0)), render.render_move(_explain(_detect()[0])),
             render.render_crash(Alert("crash", w, 5.0)), render.render_riskier([Alert("riskier", w, 5.0)]),
             render.render_wallet(tools.WalletReport(WALLET, "solana", _holdings(WALLET), [w]))]
    for html in shown:
        assert_valid_html(html)
        assert html.count("CoinGecko API</a>") == 1 and "https://www.coingecko.com/en/api/" in html.splitlines()[-1] + html[-200:]


def test_mcp_results_carry_the_credit(parts):
    assert "CoinGecko API" in asyncio.run(mcp_server.get_survival_odds("WIF"))["attribution"]
