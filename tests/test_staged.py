"""Coins whose trading is acted out by bots must not appear in a story. BCHAN and BCAT are real ones a user was shown."""
from __future__ import annotations

from datetime import timedelta

import pytest

from actuary import cg, narratives, staged
from actuary.contracts import now_utc
from actuary.interfaces import render, tools
from tests.test_interfaces import assert_valid_html
from tests.test_narratives import REAL_CHART, REAL_TRADES, by_id, chart, gecko, pool  # noqa: F401


def live(*, hours=14.0, day=925_000, h1=56_000, buyers=22_620, sellers=20_136, liquid=62_000):
    return {"pool_created_at": (now_utc() - timedelta(hours=hours)).isoformat(), "reserve_in_usd": str(liquid),
            "volume_usd": {"h24": str(day), "h1": str(h1)}, "transactions": {"h24": {"buyers": buyers, "sellers": sellers}}}


def trade(wallet, kind, usd):
    return {"tx_from_address": wallet, "kind": kind, "volume_in_usd": str(usd)}


BCHAN = [t for i in range(60) for t in (trade(f"b{i % 20}", "buy", 100 + i), trade(f"b{i % 20}", "sell", 100 + i))]
BCAT = [trade(f"c{i // 2}", "buy", 0.8) if i % 6 else trade(f"big{i}", "sell" if i % 4 else "buy", 45) for i in range(300)]


@pytest.mark.parametrize("seen, why", [
    (live(buyers=1_657, sellers=153, day=731_133, h1=0), "almost nobody sells"),          # BCHAN
    (live(buyers=1_657, sellers=0), "almost nobody sells"),
    (live(buyers=900, sellers=800, h1=0), "stopped"),
    (live(hours=0.5), "too new"),
    (live(liquid=32_000_000), "liquidity too big"),
])
def test_staged_by_the_pool_alone(seen, why):
    assert why in staged.by_numbers(seen)


@pytest.mark.parametrize("seen", [
    live(),                                                          # what is wrong with BCAT shows only in its trades
    live(buyers=2_700, sellers=1_100, hours=3),                      # a fresh launch has more buyers
    live(hours=24 * 400, liquid=4_200_000, day=2_300_000),           # an old coin with deep pools
    live(h1=3_000), {}, {"volume_usd": None, "transactions": {"h24": None}},
])
def test_real_pools_pass(seen):
    assert staged.by_numbers(seen) is None


def test_staged_by_its_trades():
    assert "same wallets" in staged.by_trades(BCHAN)
    assert "$1 trades" in staged.by_trades(BCAT)
    assert "one wallet" in staged.by_trades([trade("whale", "buy", 90)] * 60 + [trade(f"x{i}", "buy", 40) for i in range(60)])
    assert staged.by_trades(REAL_TRADES) is None and staged.by_trades(BCHAN[:20]) is None and staged.by_trades([]) is None
    assert staged.by_trades([{}] * 100) is None


def test_staged_by_its_chart():
    assert "only goes up" in staged.by_chart(chart(*[1.06] * 20))
    assert "only goes up" in staged.by_chart(chart(*[1.2, 1.2, 0.97] * 6))
    assert "wiped out" in staged.by_chart(chart(*[1.1, 0.9] * 5, 0.05, *[1.01, 0.995] * 5))
    for real in (REAL_CHART, chart(*[1.6, 0.8, 1.3] * 4), chart(*[0.9, 1.02] * 10), chart(1.5, 1.5), [], [[0, 0, 0, 0, 0, 0]] * 20):
        assert staged.by_chart(real) is None


def test_left_out_of_the_story_and_said_so(gecko):  # noqa: F811
    gecko.pools = gecko.pools + [pool("QSAME", "Quantum Same", 990_000), pool("QSTAIR", "Quantum Stair", 980_000)]
    gecko.trades["QSAMEMintpool"], gecko.charts["QSTAIRMintpool"] = BCHAN, chart(*[1.06] * 20)
    q = by_id()["quantum"]
    assert [c.token.symbol for c in q.coins] == ["QOGE", "QEPE", "QTAI"] and q.staged == 2
    everything = render.render_narratives(narratives.look())
    assert_valid_html(everything)
    assert "2 more with staged trading" in everything and "2 left out" in everything
    assert "2 more with staged trading" in render.render_narrative(q) and "QSAME" not in render.render_narrative(q)
    assert tools.run_tool("hot_narratives", {})["left_out"] == 2


def test_the_copy_that_takes_its_place_is_checked_too(gecko):  # noqa: F811
    gecko.pools = gecko.pools + [pool("QOGE", "Quantum Doge", day, addr=a) for day, a in ((990_000, "fakeA"), (980_000, "fakeB"))]
    gecko.trades["fakeApool"] = gecko.trades["fakeBpool"] = BCHAN
    q = by_id()["quantum"]
    assert q.coins[0].token.address == "QOGEMint" and q.staged == 0          # its name is in the list already


def test_a_story_of_only_staged_coins_is_no_story(gecko):  # noqa: F811
    for s in ("QOGE", "QEPE", "QTAI"):
        gecko.trades[f"{s}Mintpool"] = BCHAN
    assert "quantum" not in by_id()


def test_only_shown_coins_are_looked_at_closely_and_not_again(gecko, monkeypatch):  # noqa: F811
    asked, real = [], cg.get
    monkeypatch.setattr(cg, "get", lambda path, params=None, retries=4: (asked.append(path), real(path, params, retries))[1])
    by_id()
    close = [p for p in asked if "/pools/" in p and not p.endswith("megafilter")]
    assert len(close) == 2 * 6                                               # 3 quantum, 3 cats; none of the 60 others
    by_id()
    assert len([p for p in asked if "/pools/" in p and not p.endswith("megafilter")]) == len(close)


def test_a_coin_that_cannot_be_checked_stays_and_is_checked_next_time(gecko, monkeypatch):  # noqa: F811
    real, down = cg.get, [True]

    def get(path, params=None, retries=4):
        if down[0] and path.endswith(("/trades", "/minute")):
            raise cg.CoinGeckoError(503, path, "down")
        return real(path, params, retries)
    monkeypatch.setattr(cg, "get", get)
    gecko.trades["QOGEMintpool"] = BCHAN
    assert by_id()["quantum"].coin_count == 3
    down[0] = False
    assert "quantum" not in by_id()


def test_too_new_is_left_out_but_not_called_staged(gecko):  # noqa: F811
    gecko.pools = gecko.pools + [pool("QBABY", "Quantum Baby", 990_000, age_days=0.01)]
    q = by_id()["quantum"]
    assert (q.coin_count, q.staged, narratives.look().left_out) == (3, 0, 1)
