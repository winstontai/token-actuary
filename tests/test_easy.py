"""People paste links, type "WIF" and press /unwatch by mistake."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from actuary.dd import api, resolve as res
from actuary.dd.links import find_url, read_link
from actuary.interfaces import plain, telegram_bot as bot, tools
from actuary.interfaces.store import SubscriptionStore
from tests.test_interfaces import WALLET, _token, make_context, make_update, parts, replies  # noqa: F401

MINT = "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"
POOL = "EP2ib6dYdEeqD8MfE2ezHCxX3kP3K2eLKkirfPm5eyMx"
SOL = "So11111111111111111111111111111111111111112"
SUI = "0xdeeb7a4662eec9f2f3def03fb937a663dddaa2e215b8078a284d026b7946c270::deep::DEEP"


# --------------------------------------------------------------------------- links

@pytest.mark.parametrize("url,expected", [
    ("https://www.coingecko.com/en/coins/dogwifhat?utm=1#x", ("coin", "dogwifhat", None)),
    ("coingecko.com/coins/bonk", ("coin", "bonk", None)),
    (f"https://www.geckoterminal.com/es/solana/pools/{POOL}", ("pool", POOL, "solana")),
    (f"https://www.geckoterminal.com/sui-network/tokens/{SUI}", ("address", SUI, "sui-network")),
    (f"https://dexscreener.com/solana/{POOL.lower()}", ("pool", POOL.lower(), "solana")),
    (f"https://pump.fun/coin/{MINT}", ("address", MINT, "solana")),
    (f"https://birdeye.so/token/{MINT}?chain=base", ("address", MINT, "base")),
    (f"https://jup.ag/swap/{MINT}-{SOL}", ("address", MINT, "solana")),
    (f"https://jup.ag/?sell={SOL}&buy={MINT}", ("address", MINT, "solana")),
    (f"https://solscan.io/account/{WALLET}", ("address", WALLET, "solana")),
])
def test_links_people_paste(url, expected):
    assert find_url(f"look ({url}), ok?") == url
    link = read_link(url)
    assert (link.kind, link.value, link.network) == expected


@pytest.mark.parametrize("url", ["https://x.com/a/status/123", "https://www.coingecko.com/en/coins", "https://[bad/x/y",
                                 "https://dexscreener.com/solana/../../coins/list?x=12345678901234567890", "https://coingecko.com/en/coins/a%2Fb"])
def test_links_without_a_token(url):
    assert read_link(url) is None


def _coin(i, sym, name, **platforms):
    return {"id": i, "symbol": sym, "name": name, "platforms": platforms}


@pytest.fixture
def gecko(monkeypatch):
    coins = [_coin("dogwifcoin", "wif", "dogwifhat", solana=MINT), _coin("solana", "sol", "Solana", solana=SOL),
             _coin("pudgy-penguins", "pengu", "Pudgy Penguins", solana="P" * 40), _coin("wrappedm", "wm", "WrappedM", solana="M" * 40)]
    pool = {"id": f"solana_{POOL}", "relationships": {"base_token": {"data": {"id": f"solana_{SOL}"}},
                                                      "quote_token": {"data": {"id": f"solana_{MINT}"}}}}
    monkeypatch.setattr(api, "coins_list", lambda: coins)
    monkeypatch.setattr(api, "networks", lambda: {"solana": "solana", "eth": "ethereum", "polygon_pos": "polygon-pos"})
    monkeypatch.setattr(api, "coin", lambda i: {"web_slug": "dogwifhat" if i == "dogwifcoin" else i})
    monkeypatch.setattr(api, "search", lambda q: {"coins": [c for c in coins if q in c["name"].lower()]})
    monkeypatch.setattr(api, "search_pools", lambda q, n=None: [pool] if q.lower() in (POOL.lower(), MINT.lower()) else [])
    monkeypatch.setattr(api, "onchain_token", lambda n, a: {"data": {"attributes": {"address": a, "symbol": "$WIF"}}} if a == MINT else None)
    monkeypatch.setattr(api, "markets", lambda **k: [])


@pytest.mark.parametrize("query", [
    "WIF", "$wif", "wif solana", "WIF on sol", "dogwifhat", MINT, POOL, "https://www.coingecko.com/en/coins/dogwifhat",
    f"https://dexscreener.com/solana/{POOL.lower()}", f"https://dexscreener.com/solana/{MINT.lower()}",
    f"https://www.geckoterminal.com/solana/pools/{POOL}", f"https://pump.fun/coin/{MINT}"])
def test_every_way_to_name_a_token_finds_the_same_one(gecko, query):
    t = res.resolve(query).token
    assert (t.network, t.address, t.symbol, t.coingecko_id) == ("solana", MINT, "WIF", "dogwifcoin")


def test_names_with_spaces_and_no_wild_guesses(gecko):
    assert res.resolve("pudgy penguins").token.coingecko_id == "pudgy-penguins"
    for q in ("wrapped solana", "https://www.coingecko.com/en/coins/nope", "https://x.com/a/b", WALLET):
        with pytest.raises(res.TokenNotFound):
            res.resolve(q)


# --------------------------------------------------------------------------- plain messages

@pytest.mark.parametrize("text,token", [
    ("WIF", "WIF"), ("wif?", "wif"), ("$WIF", "$WIF"), ("is wif safe?", "wif"), ("should I buy WIF now", "WIF"),
    ("pudgy penguins", "pudgy penguins"), ("my friend told me that BONK will moon", "BONK"), (f"thoughts on {MINT}?", MINT),
    (f"check this https://pump.fun/coin/{MINT}", f"https://pump.fun/coin/{MINT}"), ("dd wif", "wif"),
    ("WIF or BONK?", None), ("is it safe to buy?", None), ("tell me a story about dragons and knights", None)])
def test_token_in_a_plain_message(text, token):
    assert plain.token_in(text) == token


def test_longer_questions_are_left_for_claude():
    assert plain.token_in("WIF", only=True) == "WIF" and plain.token_in("odds wif", only=True) == "wif"
    assert plain.token_in("is wif safe?", only=True) is None
    assert plain.token_in(f"is https://pump.fun/coin/{MINT} a rug", only=True) is None


def send(text, store, agent=None, ctx=None):
    u = make_update(text)
    asyncio.run(bot.on_text(u, ctx or make_context(store, agent=agent)))
    return replies(u)


@pytest.fixture
def store(tmp_path):
    return SubscriptionStore(tmp_path / "s.json")


def test_plain_ticker_gets_the_check_without_claude(parts, store):
    agent = MagicMock()
    ctx = make_context(store, agent=agent)
    assert "62.4%" in send("WIF", store, ctx=ctx)[0]
    assert not agent.answer.called and ctx.chat_data["history"][0]["content"] == "WIF"


@pytest.mark.parametrize("text", ["hi", "Hello!", "thank you", "gm", "??"])
def test_greetings_get_the_guide_not_a_token(parts, store, text):
    assert "Just send me a token" in send(text, store)[0]


def test_unknown_name_says_what_to_do_next(parts, store, monkeypatch):
    def nope(q, n=None):
        raise tools.dd.TokenNotFound('No token matches "zzz".')
    monkeypatch.setattr(tools.dd, "build_memo", nope)
    assert "paste its contract address" in send("zzz", store)[0]


def test_pasted_wallet_gets_a_wallet_report(parts, store, monkeypatch):
    def nope(q, n=None):
        raise tools.dd.TokenNotFound("No token at that address.")
    monkeypatch.setattr(tools.dd, "build_memo", nope)
    for text in (WALLET, f"https://solscan.io/account/{WALLET}"):
        said = send(text, store)[0]
        assert "$512" in said and f"/watch {WALLET}" in said and not store.all()
    monkeypatch.setattr(tools.dd, "resolve_token", nope)
    monkeypatch.setattr(tools.watcher, "get_holdings", lambda *a: [])
    assert "no token at that address" in send(WALLET, store)[0]


def test_watching_a_token_by_mistake_is_explained(parts, store, monkeypatch):
    monkeypatch.setattr(tools.dd, "resolve_token", _token)                 # the fake "wallet" holds coins, as real ones do
    u = make_update()
    asyncio.run(bot.cmd_watch(u, make_context(store, [MINT])))
    assert "That's a token (WIF)" in replies(u)[0] and not store.all()


# --------------------------------------------------------------------------- /unwatch

def press(store, data, chat=42):
    q = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock())
    u = SimpleNamespace(callback_query=q, effective_chat=SimpleNamespace(id=chat))
    asyncio.run(bot.on_unwatch_button(u, make_context(store)))
    q.answer.assert_awaited_once()
    return q.edit_message_text.call_args.args[0]


def unwatch(store, *args):
    u = make_update()
    asyncio.run(bot.cmd_unwatch(u, make_context(store, args)))
    call = u.effective_message.reply_text.call_args
    buttons = call.kwargs["reply_markup"]
    return call.args[0], [b.callback_data for row in buttons.inline_keyboard for b in row] if buttons else []


def test_unwatch_asks_first(store):
    assert "aren't watching" in unwatch(store)[0]
    store.add(42, WALLET), store.add(42, MINT), store.add(7, WALLET)
    for args in ((), ("all",)):
        _, data = unwatch(store, *args)
        assert data == [f"unwatch:{WALLET}", f"unwatch:{MINT}", "unwatch:all", "unwatch:none"]
        assert all(len(d.encode()) <= 64 for d in data) and len(store.wallets(42)) == 2
    assert "nothing changed" in press(store, "unwatch:none") and len(store.wallets(42)) == 2
    assert "Still watching 1" in press(store, f"unwatch:{WALLET}")
    assert "weren't watching" in press(store, f"unwatch:{WALLET}")
    assert unwatch(store)[1] == [f"unwatch:{MINT}", "unwatch:none"]
    assert "Stopped" in press(store, "unwatch:all")
    assert store.all() == {7: [{"wallet": WALLET, "network": "solana"}]}            # nobody else is touched


def test_unwatch_one_by_address_or_link(store):
    store.add(42, WALLET), store.add(42, MINT)
    assert "aren't watching that" in unwatch(store, POOL)[0] and len(store.wallets(42)) == 2
    assert "Stopped" in unwatch(store, f"https://solscan.io/account/{WALLET}")[0]
    assert [w["wallet"] for w in store.wallets(42)] == [MINT]
