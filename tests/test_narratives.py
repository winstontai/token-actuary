"""What people are buying today: stories come from the hot coins' own names, and fake trading must not make one."""
from __future__ import annotations

import asyncio
import re
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from actuary import cg, narratives
from actuary.contracts import now_utc
from actuary.dd import api
from actuary.interfaces import plain, render, telegram_bot as bot, tools
from actuary.interfaces.store import SubscriptionStore
from tests.test_interfaces import _memo, assert_valid_html, make_context, make_update, replies


def pool(sym, name=None, day=300_000, *, up=50.0, liquid=200_000, traders=500, net="solana", addr=None, age_days=2, listed=None):
    addr = addr or f"{re.sub(r'[^A-Za-z0-9]', '', sym) or 'x' + str(abs(hash(sym)))}Mint"
    pid, tid = f"{net}_{addr}pool", f"{net}_{addr}"
    born = (now_utc() - timedelta(days=age_days)).isoformat().replace("+00:00", "Z")
    return ({"id": pid, "attributes": {"address": f"{addr}pool", "reserve_in_usd": str(liquid), "volume_usd": {"h24": str(day)}, "pool_created_at": born,
                                       "transactions": {"h24": {"unique_traders": traders}}, "price_change_percentage": {"h24": str(up)}},
             "relationships": {"base_token": {"data": {"id": tid}}, "network": {"data": {"id": net}}}},
            {"id": tid, "attributes": {"address": addr, "symbol": sym, "name": name or sym, "coingecko_coin_id": listed}})


QUANTUM = [pool("QOGE", "Quantum Doge", 900_000, up=139), pool("QEPE", "Quantum Pepe", 800_000, up=-20), pool("QTAI", "量子盾", 100_000, up=3_100)]
CATS = [pool("MOONCAT", day=900_000), pool("BITCAT", "Bitcat"), pool("菜猫猫")]
FILLER = [pool(f"F{i}", f"Filler{chr(97 + i // 26)}{chr(97 + i % 26)}", 20_000) for i in range(60)]


def chart(*moves):
    """15-minute candles after the launch one; 1.1 = +10%."""
    rows, price = [[0, 1, 1, 1, 1, 100]], 1.0
    for i, m in enumerate(moves, 1):
        rows.append([i * 900, price, max(price, price * m), min(price, price * m), price * m, 100])
        price *= m
    return rows[::-1]


REAL_TRADES = [{"kind": "buy" if i % 2 else "sell", "volume_in_usd": str(5 + i), "tx_from_address": f"w{i}"} for i in range(100)]
REAL_CHART = chart(*[1.3, 0.8, 1.1, 0.95] * 5)


@pytest.fixture
def gecko(monkeypatch):
    narratives._verdicts.clear()
    state = SimpleNamespace(pools=QUANTUM + CATS + FILLER, calls=[], broken=lambda p: False, trades={}, charts={})

    def get(path, params=None, retries=4):
        state.calls.append(params)
        if state.broken(params):
            raise cg.CoinGeckoError(0, path, "down")
        if path.endswith("/trades"):
            return {"data": [{"attributes": t} for t in state.trades.get(path.split("/")[5], REAL_TRADES)]}
        if path.endswith("/ohlcv/minute"):
            return {"data": {"attributes": {"ohlcv_list": state.charts.get(path.split("/")[5], REAL_CHART)}}}
        assert path == "/onchain/pools/megafilter"
        ps = state.pools if params["page"] == 1 else []
        return {"data": [p[0] for p in ps], "included": [p[1] for p in ps]}
    monkeypatch.setattr(cg, "get", get)
    # among all coins: 5% cats, 0.1% quantum
    everything = [{"id": str(i), "symbol": f"s{i}", "name": "Some Cat" if i % 20 == 0 else "Quantum Thing" if i % 1000 == 1 else f"Plain{i}"} for i in range(5000)]
    monkeypatch.setattr(api, "coins_list", lambda: everything)
    return state


def by_id():
    narratives._last = None
    return {n.id: n for n in narratives.look().themes}


def test_rare_stories_are_news_and_cats_are_always_around(gecko):
    themes = by_id()
    q, cats = themes["quantum"], themes["cats"]
    assert (q.status, q.coin_count, q.coins_up, q.volume_24h_usd) == ("new", 3, 2, 1_800_000) and q.times_usual > 10
    assert [c.token.symbol for c in q.coins] == ["QOGE", "QEPE", "QTAI"]
    assert cats.status == "always" and cats.coin_count == 3
    assert list(themes)[0] == "quantum"


@pytest.mark.parametrize("fake", [
    dict(day=267_000_000, traders=2),                                             # two trades of $133M
    dict(day=56_000_000, traders=900, liquid=935_000),                            # bots trading with each other
    dict(day=58_000, traders=42_000),                                             # $1 each from thousands of wallets
    dict(day=3_000_000, traders=7_000, liquid=0.15),                              # nobody can sell into it
])
def test_fake_trading_does_not_count(gecko, fake):
    gecko.pools = gecko.pools + [pool("QFAKE", "Quantum Fake", **fake)]
    q = by_id()["quantum"]
    assert (q.coin_count, q.volume_24h_usd) == (3, 1_800_000)


def test_a_big_real_coin_still_counts():
    assert narratives.is_real(pool("BIRB", day=2_122_000, liquid=1_550_000, traders=248)[0]["attributes"])
    assert not narratives.is_real({}) and not narratives.is_real({"volume_usd": None, "transactions": {"h24": None}})


@pytest.mark.parametrize("other", [
    pool("QNVDA", "Quantum Computing Inc. (Ondo Tokenized)"), pool("USDQ", "Quantum Dollar"),
    pool("QOLD", "Quantum Old", up=3, age_days=400), pool("QRL2", "Quantum Listed", up=1, age_days=1, listed="qrl"),
])
def test_shares_dollar_coins_and_sleeping_old_coins_are_not_hot(gecko, other):
    gecko.pools = gecko.pools + [other]
    assert by_id()["quantum"].coin_count == 3


def test_an_old_coin_that_runs_again_is_hot(gecko):
    gecko.pools = gecko.pools + [pool("QRL", "Quantum Resistant Ledger", up=80, age_days=900, listed="qrl")]
    assert by_id()["quantum"].coin_count == 4


def test_crashed_coins_are_counted_apart(gecko):
    gecko.pools = gecko.pools + [pool("QRUG", "Quantum Rug", 5_000_000, up=-99.5, traders=5_000, liquid=900_000_0)]
    q = by_id()["quantum"]
    assert (q.coin_count, q.crashed, q.volume_24h_usd) == (3, 1, 1_800_000)
    assert "1 more already crashed 90%" in render.render_narratives(narratives.look())


def test_copies_count_once_and_are_warned_about(gecko):
    gecko.pools = gecko.pools + [pool("QOGE", "Quantum Doge", 10_000, addr=f"copy{i}") for i in range(3)]
    q = by_id()["quantum"]
    assert q.coin_count == 3 and q.coins[0].token.address == "QOGEMint"
    assert narratives.look().copied == {"QOGE": 4} and "QOGE (4)" in render.render_narratives(narratives.look())


def test_pools_of_one_coin_are_added_up(gecko):
    first, token = QUANTUM[0]
    gecko.pools = gecko.pools + [({**first, "id": "solana_second"}, token)]
    assert by_id()["quantum"].coins[0].volume_24h_usd == 1_800_000


def test_a_story_nobody_listed_is_found_by_its_word(gecko):
    gecko.pools = gecko.pools + [pool("ZIB", "Zibbledorf Returns"), pool("ZOB", "King Zibbledorf"), pool("ZUB", "Zibbledorf")]
    words = [n for n in by_id().values() if n.id.startswith("word-")]
    assert [n.name for n in words] == ["\u201czibbledorf\u201d coins"] and words[0].status == "new"


def test_dull_words_are_not_stories(gecko):
    gecko.pools = gecko.pools + [pool("A1", "Alpha Protocol"), pool("B1", "Beta Protocol"), pool("C1", "Gamma Protocol")]
    assert not any(i.startswith("word-") for i in by_id())


def test_one_rich_coin_does_not_carry_its_story_to_the_top(gecko):
    gecko.pools = gecko.pools + [pool("XMAS", "Christmas Dog", 9_000_000, traders=9_000, liquid=9_000_000), pool("SANTA", "Santa", 11_000),
                                 pool("GRINCH", "Grinch", 11_000)]
    assert [i for i, n in by_id().items() if n.status == "new"] == ["quantum", "christmas"]


@pytest.mark.parametrize("text,story", [
    ("吉羊羊", "goat-year"), ("GOAT Year of the Goat", "goat-year"), ("CLAWNCH Clawnch", "claude"), ("CATANA Catana", "cats"), ("SPCX SpaceX", "elon"), ("SANTAHAT Santa Hat", "christmas"), ("UGR UNITED GOLD RESERVE", "reserves"),
    ("MOONCAT MOONCAT", "cats"), ("CATE Catecoin", "cats"), ("LOLCAT LOLCAT", "cats"), ("QOGE Quantum Doge", "dogs"), ("AgenC AgenC", "ai"),
    ("OpenGPT OpenGPT", "ai"), ("x NovaAI", "ai"), ("TRUMP OFFICIAL TRUMP", "trump"), ("CLAWDE CLAWDE", "claude")])
def test_names_belong_to_the_right_story(text, story):
    assert story in narratives.stories_in(text)


@pytest.mark.parametrize("text,story", [("CATALYST Catalyst", "cats"), ("EDU Education", "cats"), ("RAIN Rain", "ai"), ("SAN Santander", "christmas"),
                                        ("PRESERVE Preserve", "reserves"), ("HOTDOGMA Dogmatic view", "cats"),
                                        ("GOAT Goatseus Maximus", "goat-year"), ("PUNCH One Punch Man", "monkeys"), ("WCLAW White Claw", "claude"),
                                        ("CLAUDIA Claudia", "claude"), ("DUCAT Ducat", "cats"), ("X Catastrophe", "cats"),
                                        ("CTL Cattle", "cats"), ("TRUMPET Trumpet", "trump"), ("DOGMA Dogma", "dogs"), ("UD UnderDog", "dogs"),
                                        ("GAL Galaxy", "elon"), ("SPC Space Coin", "elon")])
def test_names_that_only_look_like_it(text, story):
    assert story not in narratives.stories_in(text)


def test_offensive_names_are_never_shown(gecko):
    gecko.pools = gecko.pools + [pool("QNAZI", "Quantum Nazi")]
    assert by_id()["quantum"].coin_count == 3


@pytest.mark.parametrize("words,story", [("cats", "cats"), ("quantum coins", "quantum"), ("Quantum", "quantum"), ("coins", None), ("zebra", None), ("", None)])
def test_finding_a_story(gecko, words, story):
    assert getattr(narratives.find(narratives.look(), words), "id", None) == story


def test_one_report_is_shared(gecko):
    narratives.look()
    n = len(gecko.calls)
    tools.hot_narratives("cats")
    assert len(gecko.calls) == n and n <= 65


def test_outage_says_so_instead_of_nothing_is_hot(gecko):
    gecko.broken = lambda p: True
    with pytest.raises(cg.DataUnavailable):
        narratives.look()
    gecko.broken = lambda p: (p or {}).get("page") == 9                                     # a few pages missing is fine
    assert "quantum" in by_id()


def test_outage_shows_the_last_report_for_an_hour_with_its_age(gecko):
    r = narratives.look()
    r.generated_at -= timedelta(minutes=40)
    narratives._last = (narratives._last[0] - 40 * 60, r)
    gecko.broken = lambda p: True
    assert "Checked 40 min ago" in render.render_narratives(narratives.look())
    narratives._last = (narratives._last[0] - 40 * 60, r)
    with pytest.raises(cg.DataUnavailable):
        narratives.look()


def test_what_people_read(gecko):
    html = render.render_narratives(narratives.look())
    assert_valid_html(html)
    for part in ("⚛️ <b>Quantum</b> · 3 coins · $1.80M", "+139%", "\u221220%", "32x", "quantum computers", "Always around", "🐱 Cats 3", "CoinGecko API"):
        assert part in html, part
    one = render.render_narrative(tools.narrative_for("cats"))
    assert_valid_html(one)
    assert "Always around" in one and "3 hot coins" in one
    gecko.pools = FILLER
    narratives._last = None
    assert "No new story stands out" in render.render_narratives(narratives.look())


def test_a_first_trade_at_almost_nothing_is_not_sold_as_a_gain(gecko):
    gecko.pools = gecko.pools + [pool("QNEW", "Quantum New", 950_000, up=9_607_815)]
    by_id()
    assert "QNEW</a> new" in render.render_narratives(narratives.look())


def test_names_written_by_strangers_stay_text(gecko):
    gecko.pools = gecko.pools + [pool("<b>@scam", "Quantum <i>scam.com", 950_000)]
    by_id()
    for html in (render.render_narratives(narratives.look()), render.render_narrative(tools.narrative_for("quantum"))):
        assert_valid_html(html)
        assert "@scam" not in html and "scam.com" not in html


def test_tool_for_agents(gecko):
    out = tools.run_tool("hot_narratives", {})
    q = out["themes"][0]
    assert q["id"] == "quantum" and q["display"]["coins"]["QTAI"] == "+3,100%" and q["display"]["coins_up"] == "2 of 3"
    assert out["generated_at"] and out["is_stub"] is False and out["coins_looked_at"] == 66
    with pytest.raises(tools.ToolInputError, match="Quantum"):
        tools.run_tool("hot_narratives", {"theme": "zebra"})


def _buttons(update):
    markup = update.effective_message.reply_text.call_args.kwargs["reply_markup"]
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def _tap(data):
    u = make_update()
    u.callback_query = SimpleNamespace(data=data, answer=AsyncMock())
    return u


def test_from_the_list_to_a_story_to_the_full_check(gecko, monkeypatch, tmp_path):
    ctx = make_context(SubscriptionStore(tmp_path / "s.json"))
    update = make_update()
    asyncio.run(bot.cmd_narratives(update, ctx))
    assert _buttons(update) == ["theme:quantum", "theme:cats"]
    tap = _tap("theme:quantum")
    asyncio.run(bot.on_theme_button(tap, ctx))
    assert "Quantum" in replies(tap)[0] and _buttons(tap) == ["dd:solana:QOGEMint", "dd:solana:QEPEMint", "dd:solana:QTAIMint"]
    asked = []
    monkeypatch.setattr(tools, "look_up", lambda q: asked.append(q) or _memo(q))
    tap = _tap("dd:solana:QOGEMint")
    asyncio.run(bot.on_coin_button(tap, ctx))
    assert asked == ["QOGEMint solana"] and tap.callback_query.answer.await_count == 1 and "WIF" in replies(tap)[0]


def test_a_story_that_is_gone_by_the_time_of_the_tap(gecko, tmp_path):
    tap = _tap("theme:christmas")
    asyncio.run(bot.on_theme_button(tap, make_context(SubscriptionStore(tmp_path / "s.json"))))
    assert "don't see that story" in replies(tap)[0]


def test_a_button_works_for_an_address_that_is_too_long_for_one(gecko, monkeypatch, tmp_path):
    gecko.pools = gecko.pools + [pool("SUIQ", "Quantum Sui", net="sui-network", addr="0x" + "a" * 64 + "::cat::CAT")]
    rows = bot._coin_buttons(by_id()["quantum"]).inline_keyboard
    assert all(len(b.callback_data.encode()) <= 64 for r in rows for b in r) and sum(map(len, rows)) == 4
    asked, sui = [], next(b.callback_data for r in rows for b in r if "SUIQ" in b.text)

    async def note(update, context, query):
        asked.append(query)
    monkeypatch.setattr(bot, "_look_up", note)
    ctx = make_context(SubscriptionStore(tmp_path / "s.json"))
    asyncio.run(bot.on_coin_button(_tap(sui), ctx))
    assert asked == ["0x" + "a" * 64 + "::cat::CAT sui-network"]
    bot._long_data.clear()                                             # after a restart
    asyncio.run(bot.on_coin_button(tap := _tap(sui), ctx))
    assert "too old" in replies(tap)[0]


def test_asking_in_words(gecko, tmp_path):
    for text in ("narratives", "What's hot right now?", "what\u2019s trending", "whats the meta", "which themes are hot"):
        assert plain.wants_narratives(text), text
    for text in ("is WIF trending?", "META", "hot", "WIF", "trend of BONK", "what's hot with PEPE", "hi"):
        assert not plain.wants_narratives(text), text
    update = make_update("what's hot?")
    asyncio.run(bot.on_text(update, make_context(SubscriptionStore(tmp_path / "s.json"))))
    assert "What people are buying today" in replies(update)[0]


def test_odds_is_now_the_full_check(monkeypatch, tmp_path):
    app = SimpleNamespace(bot_data={}, handlers=[], job_queue=None, add_error_handler=lambda f: None)
    app.add_handler = app.handlers.append
    bot.register(app, SubscriptionStore(tmp_path / "s.json"), None)
    by_command = {c: h.callback for h in app.handlers for c in getattr(h, "commands", ())}
    assert by_command["odds"] is bot.cmd_dd and "/odds" not in bot.HELP and "odds" not in [c.command for c in bot.COMMANDS]
