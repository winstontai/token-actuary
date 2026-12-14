"""Mistakes found in review, each with the input that used to trigger it."""
from __future__ import annotations

import asyncio
import math
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from actuary import cg, narratives, survival
from actuary.contracts import MoveEvent, NarrativeCoin, TokenRef
from actuary.dd import api, facts
from actuary.interfaces import agent as agent_mod, render, store as store_mod, telegram_bot as bot, tools
from actuary.interfaces.store import SubscriptionStore
from actuary.limits import write_whole
from actuary.moves import explain
from tests.test_interfaces import FakeClaude, WALLET, _holdings, assert_valid_html, block, make_context, parts, replies  # noqa: F401
from tests.test_strangers import user_update, wallet
from tests.test_survival import _chart, _fake_fetch

DAY = 86400


# ---------------- messages that don't fit in one piece

@pytest.mark.parametrize("extra", [0, 40, 200, 4000, 9000])
def test_a_long_quote_is_closed_and_reopened_at_every_cut(extra):
    body = render.with_details(["<b>Wallet</b>"], [f"• <b>T{i}</b> at risk &amp; falling" for i in range(400)])
    html = body + "\nPowered by CoinGecko API" + f"\n\nTo get alerts, send:\n<code>/watch {WALLET}</code>" + "x" * extra
    parts_ = render.chunk(html)
    assert render.visible_len(html) <= render.MAX_VISIBLE or len(parts_) > 1
    for p in parts_:
        assert_valid_html(p)
        assert render.visible_len(p) <= render.TELEGRAM_LIMIT
    joined = "".join(render._TAG.sub("", p) for p in parts_).replace("\n", "")
    assert joined == render._TAG.sub("", html).replace("\n", "")              # nothing lost, nothing twice


def test_one_endless_line_is_not_cut_inside_a_tag_or_an_entity():
    html = "<i>" + '<a href="https://www.coingecko.com/x">a&amp;b</a>' * 2000 + "</i>"
    pieces = render.chunk(html)
    assert len(pieces) > 1
    for p in pieces:
        assert_valid_html(p)
        assert render.visible_len(p) <= render.MAX_VISIBLE and p.count("&") == p.count("&amp;")


# ---------------- price check

@pytest.mark.parametrize("quoted, warn, stop", [(math.nan, 2, 8), (math.inf, 2, 8), (-math.inf, 2, 8), (0, 2, 8), (2.0, math.nan, 8),
                                                (2.0, 2, math.nan), (2.0, 2, math.inf)])
def test_a_price_that_is_not_a_number_gets_no_verdict(parts, quoted, warn, stop):
    with pytest.raises(tools.ToolInputError):
        tools.price_check("WIF", quoted, warn_pct=warn, block_pct=stop)


@pytest.mark.parametrize("error, seen", [(cg.CoinGeckoError(503, "/x", "down"), cg.DataUnavailable), (cg.CoinGeckoError(429, "/x", "slow"), cg.DataUnavailable),
                                         (cg.QuotaExceeded("used up"), cg.QuotaExceeded)])
def test_an_outage_is_not_a_verdict_on_a_quote(parts, monkeypatch, error, seen):
    def down(*a, **k):
        raise error
    monkeypatch.setattr(tools.cg, "get", down)
    with pytest.raises(seen):
        tools.price_check("WIF", 2.0)


def test_the_second_price_source_is_named_and_covers_an_outage_of_the_first(monkeypatch):
    def get(path, params=None):
        if path.startswith("/onchain"):
            raise cg.CoinGeckoError(503, path, "down")
        return {"dogwifcoin": {"usd": 2.0}}
    monkeypatch.setattr(tools.cg, "get", get)
    monkeypatch.setattr(tools, "resolve", lambda q, n=None: TokenRef("solana", "WIFaddr", "WIF", coingecko_id="dogwifcoin"))
    out = tools.price_check("WIF", 2.0)
    assert out["verdict"] == "allow" and "the CoinGecko price $2.00" in out["reason"]


# ---------------- /watch and free questions

def watch(store, user=42, chat=42, address=WALLET, ctx=None):
    u = user_update(user, chat=chat)
    asyncio.run(bot.cmd_watch(u, ctx or make_context(store, [address])))
    return replies(u)


def test_an_empty_wallet_takes_no_place(parts, tmp_path, monkeypatch):
    s = SubscriptionStore(tmp_path / "s.json")
    monkeypatch.setattr(tools.watcher, "get_holdings", lambda *a: [])
    assert "nothing worth $10" in watch(s)[0] and not s.all()


def test_a_wallet_full_of_spam_is_not_watched(parts, tmp_path, monkeypatch):
    s = SubscriptionStore(tmp_path / "s.json")
    monkeypatch.setattr(bot, "WATCH_TOKENS", 1)
    monkeypatch.setattr(tools.watcher, "get_holdings", lambda *a: _holdings(WALLET) * 2)
    assert "too many for me to watch" in watch(s)[0] and not s.all()


def test_out_of_lookups_means_one_reply_and_nothing_watched(parts, tmp_path):
    s = SubscriptionStore(tmp_path / "s.json")
    ctx = make_context(s, [WALLET])
    while not bot._limits(ctx).lookup.wait(42):
        pass
    said = watch(s, ctx=ctx)
    assert len(said) == 1 and "a lot of lookups" in said[0] and not s.all()


def test_an_outage_says_whether_the_wallet_is_watched(parts, tmp_path, monkeypatch):
    s = SubscriptionStore(tmp_path / "s.json")

    def down(*a):
        raise cg.DataUnavailable("down")
    good = tools.watcher.get_holdings
    monkeypatch.setattr(tools.watcher, "get_holdings", down)
    assert "not watching it yet" in watch(s)[0] and not s.all()
    monkeypatch.setattr(tools.watcher, "get_holdings", good)
    assert "Watching" in watch(s)[0]
    monkeypatch.setattr(tools.watcher, "get_holdings", down)
    assert "still watching" in watch(s)[0] and s.all()


def test_more_groups_do_not_mean_more_wallets(parts, tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "_token_at", lambda address: None)
    s = SubscriptionStore(tmp_path / "s.json")
    for i in range(store_mod.MAX_WALLETS_PER_CHAT):
        assert "Watching" in watch(s, user=7, chat=-100 - i, address=wallet(i))[0]
    assert "up to 3 wallets" in watch(s, user=7, chat=-900, address=wallet(9))[0]
    assert "up to 3 wallets" in watch(s, user=7, chat=7, address=wallet(9))[0]
    assert "Watching" in watch(s, user=8, chat=-900, address=wallet(9))[0]
    assert s.wallets(-100) == [{"wallet": wallet(0), "network": "solana"}]


def test_a_free_question_spends_the_same_lookups(parts, tmp_path):
    ask = SimpleNamespace(stop_reason="tool_use", content=[block("tool_use", id=f"t{i}", name="get_survival_odds", input={"query": "WIF"}) for i in range(4)])
    claude = FakeClaude([ask, ask, SimpleNamespace(stop_reason="end_turn", content=[block("text", text="That's all I could check.")])])
    ctx = make_context(SubscriptionStore(tmp_path / "s.json"), agent=agent_mod.Agent(client=claude, model="m"))
    asyncio.run(bot.on_text(user_update(5, "compare these tokens for me please and say which is best"), ctx))
    results = [r for m in claude.requests[-1]["messages"] if isinstance(m["content"], list) for r in m["content"] if isinstance(r, dict)]
    refused = [r for r in results if "used up their lookups" in r["content"]]
    assert len(results) == 8 and len(refused) == 2                              # 6 a minute, like everybody
    assert bot._limits(ctx).lookup.wait(5) > 0


# ---------------- what the odds are read from

def test_a_coin_that_only_trades_on_exchanges_is_unknown_not_dead(monkeypatch):
    d = _fake_fetch(20, [])
    d.update(pools=[], main_pool=None, chart=_chart(20, 3e6, 5e7), coingecko_id="newcex")
    monkeypatch.setattr(survival, "_fetch", lambda token: d)
    o = survival.get_survival_odds(TokenRef("solana", "CEX"))
    assert o.status == "unknown" and not o.conditional_alive and not any("DEAD" in f for f in o.hazard_flags)


def test_days_before_the_main_pool_opened_are_not_dead_days(monkeypatch):
    d = _fake_fetch(40, [0] * 41)
    young = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    d["pools"].insert(0, {"type": "pool", "attributes": {"address": "NEW", "pool_created_at": young}, "relationships": {}})
    monkeypatch.setattr(survival, "_fetch", lambda token: d)
    assert survival.get_survival_odds(TokenRef("solana", "MOVED")).status != "dead"


def test_the_weekly_change_goes_by_date_not_by_row(monkeypatch):
    """A quiet token traded on 9 days in two months: row 8 is weeks old."""
    now = facts.now_utc()
    today = int(now.timestamp() // DAY * DAY)
    rows = [[today - d * DAY, 1, 1, 1, close, 100.0] for d, close in ((0, 2.0), (1, 2.0), (9, 1.0), (20, 8.0), (30, 8.0), (40, 8.0), (50, 8.0), (55, 8.0))]
    p = {"id": "solana_P", "attributes": {"address": "P", "name": "Q / SOL", "pool_created_at": (now - timedelta(days=60)).isoformat(), "reserve_in_usd": "50000"},
         "relationships": {}}
    for name, value in {"coin": None, "onchain_token": {"data": {"attributes": {"price_usd": "2", "fdv_usd": "1000000"}}}, "token_pools": [p], "token_info": None,
                        "top_holders": None, "pool_ohlcv_day": rows, "similar_age_pools": []}.items():
        monkeypatch.setattr(api, name, lambda *a, _v=value, **k: _v)
    snap = facts.gather(TokenRef("solana", "QUIET", "Q"))
    assert next(f.value for f in snap.facts if f.label.startswith("7d change")).startswith("+100")


def _context(address, pools, network="eth"):
    ctx = explain.Context.__new__(explain.Context)
    ctx.event = MoveEvent(TokenRef(network, address, "T"), 50.0, "1h", 1.0)
    ctx.token, ctx.hours, ctx.pools, ctx.errors, ctx.info, ctx.dex_names, ctx.top, ctx.coingecko_id = ctx.event.token, 1, [], [], {}, {}, None, None
    return ctx


def test_usual_volume_counts_the_hours_without_trades(monkeypatch):
    now = datetime.now(timezone.utc)
    ctx = _context("0xabc", [])
    ctx.top = {"attributes": {"address": "P", "name": "T / WETH", "pool_created_at": (now - timedelta(days=90)).isoformat(), "volume_usd": {"h1": "1000"}}}
    hour = int(now.timestamp() // 3600 * 3600)
    rows = [[hour - h * 3600, 1, 1, 1, 1, 1670.0] for h in range(20, 120, 10)]        # 10 busy hours in a week
    monkeypatch.setattr(explain, "cget", lambda *a, **k: {"data": {"attributes": {"ohlcv_list": rows}}})
    said = explain.volume_facts(ctx)[0]
    assert "spike" in said.label and "$100 average per 1h over prior 7 days (10.0x)" in said.value


def test_a_mixed_case_address_finds_its_pools(monkeypatch):
    mixed = "0xAbCdEf0000000000000000000000000000000001"
    p = {"id": "eth_P", "attributes": {"address": "P", "reserve_in_usd": "5"}, "relationships": {"base_token": {"data": {"id": f"eth_{mixed.lower()}"}}}}
    monkeypatch.setattr(explain, "cget", lambda path, *a, **k: {"data": [p]} if path.endswith("/pools") else {})
    assert explain.Context(MoveEvent(TokenRef("eth", mixed, "T"), 50.0, "1h", 1.0)).top is p


# ---------------- small ones

def test_copies_of_one_coin_count_once_in_money_and_crashes():
    coin = lambda sym, addr, change, usd: NarrativeCoin(TokenRef("solana", addr, sym, sym), change, usd)  # noqa: E731
    coins = [coin("XMAS", "a", 50, 1000), coin("XMAS", "b", 40, 900), coin("SANTA", "c", 5, 100), coin("GRINCH", "d", 5, 100),
             coin("XMAS", "e", -95, 50), coin("SNOWMAN", "f", -95, 50), coin("SNOWMAN", "g", -99, 50)]
    t = narratives._theme("christmas", "", "Christmas", "", coins, 10, 0.001)
    assert (t.coin_count, t.volume_24h_usd, t.crashed) == (3, 1200, 1)


def test_a_file_shared_by_two_programs_is_replaced_whole(tmp_path):
    path = tmp_path / "new" / "list.json"
    write_whole(path, "[1]")
    write_whole(path, "[2]")
    assert path.read_text() == "[2]" and [p.name for p in path.parent.iterdir()] == ["list.json"]
