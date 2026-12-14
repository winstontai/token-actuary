"""Interfaces tests: tool handlers, rendering, MCP server, Telegram handlers, Claude loop.

No network and no tokens: every part API and cg.get is replaced with fakes, Telegram
Update/Context objects are mocks, and Claude is a scripted fake client.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from actuary.contracts import (DDMemo, ExitWarning, Fact, Holding, InsuranceQuote, MoveEvent, MoveNote,
                               Source, SurvivalOdds, TokenRef)
from actuary.interfaces import agent as agent_mod
from actuary.interfaces import render, telegram_bot as bot, tools
from actuary.interfaces.store import SubscriptionStore
from actuary.watcher import Alert, Scan

ROOT = Path(__file__).resolve().parent.parent
WALLET = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
GT = "https://www.geckoterminal.com/solana/tokens/WIFaddr"


@pytest.fixture(autouse=True)
def _private_watcher_state(monkeypatch, tmp_path):
    monkeypatch.setattr(bot.watcher, "MEMORY_PATH", tmp_path / "memory.json")   # never touch the real bot's memory


# --------------------------------------------------------------------------- fakes

def _token(query="WIF", network=None):
    return TokenRef(network=network or "solana", address="WIFaddr", symbol="WIF", name="dogwifhat <b>")


def _odds(token, stub=True):
    return SurvivalOdds(token=token, cohort_label="Solana launches, <$10k day-1 volume", cohort_size=4212,
                        alive_at={30: 0.21, 90: 0.09, 180: 0.04}, median_lifespan_days=6.0, age_days=12.0,
                        conditional_alive={7: 0.55, 30: 0.25}, drop_half={7: 0.6, 30: 0.9}, hazard_flags=["mint authority live"],
                        sources=[Source("cohort table", "coingecko-api:/onchain/pools/megafilter"),
                                 Source("WIF on GeckoTerminal", GT)], is_stub=stub)


def _quote(token, coverage, days=30):
    return InsuranceQuote(token=token, coverage_usd=coverage, days=days, death_prob=0.43,
                          premium_usd=round(coverage * 0.43, 2), explanation="43% of similar tokens died.",
                          is_stub=True)


def _memo(query, network=None):
    t = _token(query, network)
    return DDMemo(token=t, markdown="*WIF* memo\nTop\\-10 holders: [62.4%](https://www.geckoterminal.com/x) <script>",
                  facts=[Fact("Top-10 holder share", "62.4%", Source("holders", GT))],
                  survival=_odds(t), quote=_quote(t, 1000), is_stub=True)


def _holdings(wallet, network="solana"):
    return [Holding(token=_token(), amount=1e6, value_usd=512.0)]


def _warnings(wallet, network="solana", holdings=None):
    return [ExitWarning(token=_token(), wallet=wallet, severity="warn", reason="day 12, volume down 70%",
                        prob_dead_within={7: 0.81}, sources=[Source("pool", GT)], is_stub=True)]


def _detect(tokens=None, threshold_pct=20.0, dedupe=True):
    return [MoveEvent(token=(tokens or [_token()])[0], pct_change=42.0, window="1h", price_usd=0.0123)]


def _scan(*alerts, held=None):
    return lambda wallet, network, memory: Scan(_holdings(wallet) if held is None else held, list(alerts))


def _explain(event):
    return MoveNote(event=event, markdown="*WIF* +42% in 1h", drivers=[Fact("New pool", "$80k", Source("pool", GT))],
                    survival_context="68% died within 14 days after pumps like this", is_stub=True)


@pytest.fixture
def parts(monkeypatch):
    """Replace every part API (and the CoinGecko client) with offline fakes."""
    calls = {"cg": []}
    def resolve(query, network=None):
        if query == WALLET:
            raise tools.dd.TokenNotFound("No token at that address.")
        return _token(query, network)
    monkeypatch.setattr(tools.dd, "resolve_token", resolve)
    monkeypatch.setattr(tools.dd, "build_memo", _memo)
    monkeypatch.setattr(tools.survival, "get_survival_odds", _odds)
    monkeypatch.setattr(tools.survival, "quote_insurance", _quote)
    monkeypatch.setattr(tools.moves, "detect_moves", _detect)
    monkeypatch.setattr(tools.moves, "explain_move", _explain)
    monkeypatch.setattr(tools.watcher, "get_holdings", _holdings)
    monkeypatch.setattr(tools.watcher, "check_wallet", _warnings)

    def fake_get(path, params=None):
        calls["cg"].append(path)
        return {"data": {"attributes": {"token_prices": {"wifaddr": "2.00"}}}}
    monkeypatch.setattr(tools.cg, "get", fake_get)
    return calls


class TagChecker(HTMLParser):
    """Asserts Telegram-HTML validity: only supported tags, all balanced."""
    ALLOWED = {"blockquote", "b", "i", "u", "s", "code", "pre", "a"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []

    def handle_starttag(self, tag, attrs):
        assert tag in self.ALLOWED, f"unsupported tag <{tag}>"
        if tag == "a":
            href = dict(attrs).get("href", "")
            assert href.startswith(("http://", "https://")), href
        self.stack.append(tag)

    def handle_endtag(self, tag):
        assert self.stack and self.stack[-1] == tag, f"unbalanced </{tag}> in {self.stack}"
        self.stack.pop()


def assert_valid_html(html: str):
    p = TagChecker()
    p.feed(html)
    p.close()
    assert not p.stack, f"unclosed tags {p.stack}"


# --------------------------------------------------------------------------- tool handlers

def test_tool_handlers_return_json_dicts(parts):
    odds = tools.get_survival_odds("WIF")
    assert odds["cohort_size"] == 4212 and odds["is_stub"] is True
    assert odds["display"]["alive_at"]["day 90"] == "9.0%"
    assert odds["alive_at"] == {"30": 0.21, "90": 0.09, "180": 0.04}

    memo = tools.due_diligence("WIF", "solana")
    assert memo["facts"][0]["source"]["url"] == GT and isinstance(memo["generated_at"], str)

    move = tools.explain_move("WIF")
    assert move["moved"] is True and move["event"]["pct_change"] == 42.0

    quote = tools.insurance_quote("WIF", 500, 14)
    assert quote["premium_usd"] == 215.0 and quote["days"] == 14 and quote["display"]["death_prob"] == "43%"

    wallet = tools.check_wallet(WALLET)
    assert wallet["warnings"][0]["severity"] == "warn" and wallet["holdings"][0]["value_usd"] == 512.0
    assert wallet["is_stub"] is True

    for result in (odds, memo, move, quote, wallet):
        json.dumps(result)                              # JSON-serialisable for MCP / Claude


def test_explain_move_when_nothing_moved(parts, monkeypatch):
    monkeypatch.setattr(tools.moves, "detect_moves", lambda tokens=None, threshold_pct=20.0, dedupe=True: [])
    out = tools.explain_move("WIF", threshold_pct=5)
    assert out["moved"] is False and "5%" in out["message"]


@pytest.mark.parametrize("quoted, verdict", [(2.02, "allow"), (2.10, "warn"), (2.50, "block"), (1.0, "block")])
def test_price_check_verdicts(parts, quoted, verdict):
    out = tools.price_check("WIF", quoted)
    assert out["verdict"] == verdict
    assert out["market_price_usd"] == 2.0
    assert out["sources"][0]["url"] == GT
    assert parts["cg"] == ["/onchain/simple/networks/solana/token_price/WIFaddr"]


def test_price_check_without_market_price_warns(parts, monkeypatch):
    def boom(path, params=None):
        raise RuntimeError("COINGECKO_API_KEY is not set")
    monkeypatch.setattr(tools.cg, "get", boom)
    out = tools.price_check("WIF", 1.0)
    assert out["verdict"] == "warn" and out["market_price_usd"] is None


@pytest.mark.parametrize("name, args", [
    ("insurance_quote", {"query": "WIF", "coverage_usd": -5}),
    ("insurance_quote", {"query": "WIF", "coverage_usd": 10, "days": 9999}),
    ("check_wallet", {"wallet": "not-a-wallet"}),
    ("get_survival_odds", {"query": "  "}),
    ("price_check", {"query": "WIF"}),
    ("nope", {}),
])
def test_run_tool_rejects_bad_input(parts, name, args):
    with pytest.raises(tools.ToolInputError):
        tools.run_tool(name, args)


def test_anthropic_tool_specs_match_handlers():
    specs = tools.anthropic_tools()
    assert {s["name"] for s in specs} == set(tools.HANDLERS)
    for s in specs:
        assert len(s["description"]) > 80
        assert set(s["input_schema"]["required"]) <= set(s["input_schema"]["properties"])


# --------------------------------------------------------------------------- rendering

def test_renderers_produce_valid_html_with_badge_and_links(parts):
    t = _token()
    pieces = [
        render.render_odds(_odds(t)),
        render.render_quote(_quote(t, 1000)),
        render.render_memo(_memo("WIF")),
        render.render_move(_explain(_detect()[0])),
        render.render_warning(_warnings(WALLET)[0]),
        render.render_wallet(tools.wallet_report(WALLET)),
        render.render_price(tools.price_verdict("WIF", 2.5)),
    ]
    for html in pieces:
        assert_valid_html(html)
    assert all(render.STUB_BADGE in h for h in pieces[:6])
    assert render.STUB_BADGE not in pieces[6]             # live price data, no badge
    odds_html = pieces[0]
    assert f'<a href="{GT}">' in odds_html                 # inline source link
    assert "<code>coingecko-api:/onchain/pools/megafilter</code>" in odds_html   # non-URL source not a link
    assert "&lt;b&gt;" in odds_html and "&lt;$10k" in odds_html                  # data is escaped
    assert "&lt;script&gt;" in pieces[2]


def test_no_badge_for_real_data():
    assert render.badge(_odds(_token(), stub=False)) == ""


def test_md_to_html_handles_telegram_and_markdownv2():
    html = render.md_to_html("*Bold* and **also** _it_ `c<1>`\n# Head\n- item [src](https://www.coingecko.com/a?b=1&c=2)\n"
                             "Top\\-10 \\(62\\.4%\\) [bad](javascript:alert(1)) a_b_c")
    assert_valid_html(html)
    assert "<b>Bold</b>" in html and "<b>also</b>" in html and "<i>it</i>" in html
    assert "<code>c&lt;1&gt;</code>" in html and "<b>Head</b>" in html
    assert '<a href="https://www.coingecko.com/a?b=1&amp;c=2">src</a>' in html
    assert "Top-10 (62.4%)" in html and "a_b_c" in html
    assert 'href="javascript' not in html


def test_chunk_respects_telegram_limit():
    text = "\n".join(f"<b>line {i}</b> " + "x" * 90 for i in range(200))
    parts = render.chunk(text)
    assert len(parts) > 1 and all(len(p) <= render.TELEGRAM_LIMIT for p in parts)
    assert "\n".join(parts) == text
    for p in parts:
        assert_valid_html(p)


# --------------------------------------------------------------------------- MCP server

def test_mcp_server_lists_and_calls_tools(parts):
    from mcp.client.client import Client
    from actuary.interfaces.mcp_server import mcp

    async def go():
        async with Client(mcp) as client:
            listed = await client.list_tools()
            names = {t.name for t in listed.tools}
            assert names == {"get_survival_odds", "due_diligence", "explain_move", "insurance_quote",
                             "check_wallet", "price_check"}
            for t in listed.tools:
                assert t.description and len(t.description) > 80
                assert "query" in t.input_schema["properties"] or "wallet" in t.input_schema["properties"]

            ok = await client.call_tool("insurance_quote", {"query": "WIF", "coverage_usd": 500, "days": 14})
            assert not ok.is_error
            assert ok.structured_content["premium_usd"] == 215.0
            assert json.loads(ok.content[0].text)["is_stub"] is True

            pc = await client.call_tool("price_check", {"query": "WIF", "quoted_price_usd": 2.5})
            assert pc.structured_content["verdict"] == "block"

            bad = await client.call_tool("check_wallet", {"wallet": "nope"})
            assert bad.is_error and "Solana address" in bad.content[0].text
    asyncio.run(go())


# --------------------------------------------------------------------------- Telegram handlers

def make_update(text="", chat_id=42):
    message = MagicMock()
    message.text = text
    message.reply_text = AsyncMock()
    return SimpleNamespace(effective_message=message, message=message,
                           effective_chat=SimpleNamespace(id=chat_id))


def make_context(store, args=(), agent=None):
    b = MagicMock()
    b.send_chat_action = AsyncMock()
    b.send_message = AsyncMock()
    return SimpleNamespace(args=list(args), bot=b, bot_data={"store": store, "agent": agent}, chat_data={})


def replies(update) -> list[str]:
    out = []
    for call in update.effective_message.reply_text.call_args_list:
        assert call.kwargs["parse_mode"] == "HTML"
        assert_valid_html(call.args[0])
        out.append(call.args[0])
    return out


@pytest.fixture
def store(tmp_path):
    return SubscriptionStore(tmp_path / "subs.json")


def run(coro):
    return asyncio.run(coro)


def test_start_and_usage_messages(store):
    u = make_update()
    run(bot.cmd_start(u, make_context(store)))
    assert "/dd" in replies(u)[0]
    for handler in (bot.cmd_dd, bot.cmd_odds, bot.cmd_insure, bot.cmd_price, bot.cmd_watch):
        u = make_update()
        run(handler(u, make_context(store)))
        assert "Usage" in replies(u)[0]


def test_dd_odds_insure_price_commands(parts, store):
    u = make_update()
    run(bot.cmd_dd(u, make_context(store, ["WIF"])))
    assert "62.4%" in replies(u)[0] and render.STUB_BADGE in replies(u)[0]

    u = make_update()
    run(bot.cmd_odds(u, make_context(store, ["WIF", "solana"])))
    assert "4,212" in replies(u)[0] and "9.0%" in replies(u)[0]

    u = make_update()
    run(bot.cmd_insure(u, make_context(store, ["WIF", "$1,000", "14"])))
    assert "$430.00" in replies(u)[0] and "14 days" in replies(u)[0]

    u = make_update()
    run(bot.cmd_insure(u, make_context(store, ["WIF", "lots"])))
    assert "must be a number" in replies(u)[0]

    u = make_update()
    run(bot.cmd_price(u, make_context(store, ["WIF", "2.01"])))
    assert "ALLOW" in replies(u)[0]


def test_handler_crash_gives_friendly_reply(parts, store, monkeypatch):
    def boom(*a, **k):
        raise ConnectionError("CoinGecko down")
    monkeypatch.setattr(tools.dd, "build_memo", boom)
    u = make_update()
    run(bot.cmd_dd(u, make_context(store, ["WIF"])))
    assert "Something went wrong" in replies(u)[0]


def test_watch_unwatch_and_persistence(parts, store, tmp_path):
    u = make_update()
    run(bot.cmd_watch(u, make_context(store, [WALLET])))
    text = replies(u)[0]
    assert "Watching" in text and "WARN" in text and "$512" in text
    assert store.wallets(42) == [{"wallet": WALLET, "network": "solana"}]
    assert SubscriptionStore(tmp_path / "subs.json").all() == {42: [{"wallet": WALLET, "network": "solana"}]}

    u = make_update()
    run(bot.cmd_watch(u, make_context(store, ["bogus"])))
    assert "Solana address" in replies(u)[0]

    u = make_update()
    run(bot.cmd_watching(u, make_context(store)))
    assert WALLET in replies(u)[0]

    u = make_update()
    run(bot.cmd_unwatch(u, make_context(store, [WALLET])))
    assert "Stopped watching" in replies(u)[0] and store.all() == {}


def test_scan_job_bundles_warnings_and_sends_each_thing_once(parts, store, monkeypatch):
    w = _warnings(WALLET)[0]
    monkeypatch.setattr(bot.watcher, "scan_wallet", _scan(Alert("riskier", w, 512.0), Alert("riskier", w, 90.0)))
    store.add(42, WALLET)
    store.add(7, WALLET)
    ctx = make_context(store)
    run(bot.scan_job(ctx))
    sent = ctx.bot.send_message.call_args_list
    assert sorted(c.args[0] for c in sent) == [7, 7, 42, 42]    # two risky holdings = one message, plus a move note
    for c in sent:
        assert c.kwargs["parse_mode"] == "HTML"
        assert_valid_html(c.args[1])
    assert any("+42.0%" in c.args[1] for c in sent) and any("2 holdings got riskier" in c.args[1] for c in sent)
    monkeypatch.setattr(bot.watcher, "scan_wallet", _scan())
    run(bot.scan_job(ctx))                                      # the same move again: already said
    assert len(ctx.bot.send_message.call_args_list) == 4 and store.outbox() == []


def test_money_comes_first_and_chances_stay_in_the_details(parts, monkeypatch):
    o = _odds(_token(), stub=False)
    o.money = {1: {"typical": 0.82, "best_quarter": 1.1, "up": 0.3, "doubled": 0.04},
               30: {"typical": 0.10, "best_quarter": 0.27, "up": 0.07, "doubled": 0.17}}
    html = render.render_odds(o)
    assert_valid_html(html)
    top = html.split("Details")[0]
    assert top.index("<b>$82</b>") < top.index("<b>$10</b>") < top.index("17% doubled") < top.index("Halves or dies")
    assert "7% were still up after 30 days" in top and "$27 or more" in html
    monkeypatch.setattr(tools.survival, "get_survival_odds", lambda t: o)
    assert tools.get_survival_odds("WIF")["display"]["what_100_usd_became"] == {"after 1 days": "$82", "after 30 days": "$10"}


def test_paper_prices_of_tokens_that_stopped_trading_get_a_warning():
    o = _odds(_token(), stub=False)
    o.money = {30: {"typical": 0.86, "best_quarter": 1.0, "up": 0.19, "doubled": 0.06}}
    assert "75% died within 30 days" in render.render_odds(o)


def test_doubled_alert_reaches_the_chat(parts, store, monkeypatch):
    w = ExitWarning(token=_token(), wallet=WALLET, severity="exit", short="doubled", is_stub=False, prob_dead_within={},
                    reason="what you hold was worth $100.00 when I first saw it 3d ago, and is now $205.00; of 101 past tokens "
                           "that doubled, 79% had lost all of that profit 30 days later", sources=[Source("pool", GT)])
    monkeypatch.setattr(bot.watcher, "scan_wallet", _scan(Alert("doubled", w, 205.0)))
    store.add(42, WALLET)
    ctx = make_context(store)
    run(bot.scan_job(ctx))
    (msg,) = [c.args[1] for c in ctx.bot.send_message.call_args_list if "doubled" in c.args[1]]
    assert_valid_html(msg)
    assert "now $205.00." in msg and "Of 101 past tokens" in msg and "CRASHED" not in msg


def test_an_alert_telegram_did_not_take_is_sent_next_time(parts, store, monkeypatch, tmp_path):
    from telegram.error import Forbidden, NetworkError
    crash = ExitWarning(token=_token(), wallet=WALLET, severity="exit", reason="your $500.00 is now $0.40 (-99.9% in 10m); "
                        "only $12 of liquidity left", prob_dead_within={}, sources=[])
    monkeypatch.setattr(bot.watcher, "scan_wallet", _scan(Alert("crash", crash, 0.4), held=[]))
    store.add(42, WALLET)
    ctx = make_context(store)
    ctx.bot.send_message = AsyncMock(side_effect=NetworkError("no internet"))
    run(bot.scan_job(ctx))
    assert len(store.outbox()) == 1 and len(SubscriptionStore(tmp_path / "subs.json").outbox()) == 1    # survives a restart
    monkeypatch.setattr(bot.watcher, "scan_wallet", _scan(held=[]))
    ctx.bot.send_message = AsyncMock()
    run(bot.scan_job(ctx))
    (call,) = ctx.bot.send_message.call_args_list
    assert "CRASHED" in call.args[1] and "$500.00" in call.args[1] and store.outbox() == []
    store.queue([(42, "x")])
    ctx.bot.send_message = AsyncMock(side_effect=Forbidden("blocked"))
    run(bot.deliver(ctx.bot, store))
    assert store.all() == {}                                    # blocked the bot: stop watching for them


def test_one_failing_wallet_does_not_hide_the_others(parts, store, monkeypatch):
    def scan(wallet, network, memory):
        if wallet == "bad":
            raise RuntimeError("rpc down")
        return Scan([], [Alert("riskier", _warnings(wallet)[0], 5.0)])
    monkeypatch.setattr(bot.watcher, "scan_wallet", scan)
    out, failed = bot.scan_once({1: [{"wallet": "bad", "network": "solana"}, {"wallet": WALLET, "network": "solana"}]}, {})
    assert len(out) == 1 and failed == [("bad", "solana")]


def test_people_are_told_once_when_their_wallet_cannot_be_read():
    subs, memory, bad = {1: [{"wallet": WALLET, "network": "solana"}]}, {}, [(WALLET, "solana")]
    said = [bot.blind_notices(subs, bad, memory, now=600.0 * i) for i in range(8)]
    assert [len(x) for x in said] == [0, 0, 0, 1, 0, 0, 0, 0] and "30 min" in said[3][0][1]
    assert "again" in bot.blind_notices(subs, [], memory, now=9000.0)[0][1]
    assert bot.blind_notices(subs, [], memory, now=9600.0) == []


def test_outage_message_does_not_blame_the_token(parts, store, monkeypatch):
    def down(*a, **k):
        raise tools.cg.DataUnavailable("x")
    monkeypatch.setattr(tools.survival, "get_survival_odds", down)
    u = make_update()
    run(bot.cmd_odds(u, make_context(store, ["WIF"])))
    assert "isn't answering" in replies(u)[0] and "%" not in replies(u)[0]


def test_free_text_without_agent(store):
    u = make_update("tell me a story about dragons and knights")
    run(bot.on_text(u, make_context(store, agent=None)))
    assert "Send me just its name" in replies(u)[0]


def test_free_text_routes_through_agent(store):
    fake = MagicMock()
    fake.answer.return_value = agent_mod.AgentReply(
        "Of *4,212* similar launches, 9% were alive at 90 days. [source](https://www.geckoterminal.com/x)",
        tool_calls=[("get_survival_odds", {"query": "WIF"}, {"is_stub": True, "cohort_size": 4212})],
        unverified=["77"])
    u = make_update("should I buy WIF?")
    ctx = make_context(store, agent=fake)
    run(bot.on_text(u, ctx))
    text = replies(u)[0]
    assert "<b>4,212</b>" in text and render.STUB_BADGE in text and "unverified: 77" in text
    assert fake.answer.call_args.args[0] == "should I buy WIF?"
    assert len(ctx.chat_data["history"]) == 2


def test_build_application_registers_handlers_and_job(store):
    app = bot.build_application("123456:TEST-token", store=store, agent=None)
    commands = {c for group in app.handlers.values() for h in group for c in getattr(h, "commands", ())}
    assert {"start", "dd", "odds", "insure", "price", "watch", "unwatch", "watching"} <= commands
    assert app.job_queue is not None and app.job_queue.get_jobs_by_name("wallet-scan")
    assert app.bot_data["store"] is store


def test_run_bot_without_token_exits_clearly():
    env = {**os.environ, "TELEGRAM_BOT_TOKEN": ""}
    proc = subprocess.run([sys.executable, str(ROOT / "run_bot.py")], env=env, capture_output=True,
                          text=True, timeout=60)
    assert proc.returncode == 2
    assert "TELEGRAM_BOT_TOKEN is not set" in proc.stderr


# --------------------------------------------------------------------------- Claude loop

def block(type_, **kw):
    return SimpleNamespace(type=type_, **kw)


class FakeClaude:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        return self.responses.pop(0)


def test_agent_runs_tools_then_answers(parts):
    fake = FakeClaude([
        SimpleNamespace(stop_reason="tool_use", content=[
            block("text", text="Checking."),
            block("tool_use", id="t1", name="get_survival_odds", input={"query": "WIF"}),
            block("tool_use", id="t2", name="check_wallet", input={"wallet": "bad"}),
        ]),
        SimpleNamespace(stop_reason="end_turn", content=[
            block("text", text="Of 4,212 similar launches, 9% were alive at 90 days; 55% survive the next 7.")]),
    ])
    reply = agent_mod.Agent(client=fake, model="claude-haiku-5-5").answer("should I buy WIF?")
    assert reply.text.startswith("Of 4,212") and reply.unverified == [] and reply.is_stub

    first = fake.requests[0]
    assert "fallbacks" not in first and "betas" not in first          # unsupported on Haiku 5.5
    assert first["model"] == "claude-haiku-5-5" and {t["name"] for t in first["tools"]} == set(tools.HANDLERS)
    results = fake.requests[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["t1", "t2"]          # all results in one user turn
    assert json.loads(results[0]["content"])["cohort_size"] == 4212
    assert results[1]["is_error"] is True and "Invalid arguments" in results[1]["content"]


def test_agent_flags_invented_numbers(parts):
    fake = FakeClaude([
        SimpleNamespace(stop_reason="tool_use", content=[
            block("tool_use", id="t1", name="get_survival_odds", input={"query": "WIF"})]),
        SimpleNamespace(stop_reason="end_turn", content=[
            block("text", text="21% were alive at day 30, and I'd guess 37% make it to a year.")]),
    ])
    reply = agent_mod.Agent(client=fake, model="m").answer("odds for WIF?")
    assert reply.unverified == ["37"]


def test_agent_handles_refusal():
    fake = FakeClaude([SimpleNamespace(stop_reason="refusal", content=[])])
    reply = agent_mod.Agent(client=fake, model="m").answer("x")
    assert "can't help" in reply.text


def test_unverified_numbers_matching_rules():
    evidence = [{"alive_at": {"90": 0.093}, "cohort_size": 4212, "premium_usd": 215.0}, "insure $500"]
    assert agent_mod.unverified_numbers("9.3% of 4,212; premium $215 for $500; 2 tips", evidence) == []
    assert agent_mod.unverified_numbers("9% alive", evidence) == []          # rounded display of 9.3%
    assert agent_mod.unverified_numbers("12.5% alive", evidence) == ["12.5"]
    assert agent_mod.unverified_numbers("addr DezXAZ8z7Pnr", evidence) == []  # digits inside addresses ignored


# --------------------------------------------------------------------------- regressions from the first live run

def test_unknown_token_is_reported_as_unknown(monkeypatch):
    def missing(*a, **k):
        raise tools.dd.TokenNotFound('No token matches "nope".')
    monkeypatch.setattr(tools.dd, "resolve_token", missing)
    monkeypatch.setattr(tools.dd, "build_memo", missing)
    for call in (lambda: tools.odds_for("nope"), lambda: tools.memo_for("nope")):
        with pytest.raises(tools.ToolInputError, match="No token matches"):
            call()


def test_unavailable_quote_never_looks_like_zero_risk(monkeypatch):
    q = InsuranceQuote(token=_token(), coverage_usd=1000, days=30, death_prob=0.0, premium_usd=0.0,
                       explanation="NO QUOTE: no comparable cohort")
    html = render.render_quote(q)
    assert "No quote" in html and "$0" not in html and "0%" not in html
    monkeypatch.setattr(tools, "quote_for", lambda *a, **k: q)
    d = tools.insurance_quote("WIF", 1000)
    assert d["available"] is False and d["death_prob"] is None and d["premium_usd"] is None


def test_odds_attribute_the_curve_to_its_own_cohort():
    o = _odds(_token(), stub=False)
    o.cohort_label, o.cohort_size = "big coins", 39
    o.curve_label, o.curve_size = "all listed coins (n=1,334)", 1334
    chances, scale = render.render_odds(o).split("For scale")
    assert "big coins" in chances and "all listed coins" not in chances
    assert "all listed coins" in scale and "big coins" not in scale


def test_odds_lead_with_halving():
    head = _headline(render.render_odds(_odds(_token(), stub=False)))
    assert "Halves or dies: 7d 60% · 30d 90%" in head and "Dies: 7d 45% · 30d 75%" in head
    assert head.index("Halves") < head.index("Dies:")


def test_dot_follows_halving_and_is_never_green_on_a_serious_flag():
    o = _odds(_token(), stub=False)
    o.hazard_flags, o.conditional_alive = [], {30: 0.99}
    for half, dot in ((0.05, "🟢"), (0.2, "🟡"), (0.5, "🔴")):    # 99% survival can still be red
        o.drop_half = {30: half}
        assert render.risk_dot(o) == dot
    o.drop_half = {30: 0.05}
    o.hazard_flags = ["top-10 holders own 88%"]
    assert render.risk_dot(o) == "🟡"
    o.hazard_flags = ["GeckoTerminal flags this token as a honeypot: you may not be able to sell"]
    assert render.risk_dot(o) == "🔴"
    for status, dot in (("dead", "🔴"), ("collapsed", "🔴"), ("pegged", "⚪"), ("unknown", "⚪")):
        assert render.risk_dot(SurvivalOdds(token=_token(), cohort_label="x", cohort_size=0, alive_at={},
                                            median_lifespan_days=None, age_days=1.0, conditional_alive={}, status=status)) == dot


def test_odds_without_a_cohort_show_no_chances():
    o = _odds(_token(), stub=False)
    o.alive_at, o.conditional_alive, o.drop_half, o.cohort_size, o.status = {}, {}, {}, 0, "dead"
    o.hazard_flags = ["DEAD RIGHT NOW: under $1,000 a day"]
    html = render.render_odds(o)
    assert "%" not in _headline(html) and "Almost no trading" in html and "🔴" in html


def test_small_holdings_are_ignored_in_report_and_scan(monkeypatch):
    monkeypatch.setattr(tools, "_token_at", lambda address: None)
    def h(addr, value):
        return Holding(token=TokenRef(network="solana", address=addr, symbol=addr), amount=1.0, value_usd=value)
    held = [h("BIG", 10.0), h("SMALL", 9.99), h("UNPRICED", None)]
    monkeypatch.setattr(bot.watcher, "get_holdings", lambda *a: held)
    monkeypatch.setattr(bot.watcher, "check_wallet", lambda *a: [])
    html = render.render_wallet(tools.wallet_report(WALLET))
    assert "BIG" in html and "SMALL" not in html and "Ignoring 2 holdings under $10" in html
    seen = []
    monkeypatch.setattr(bot.moves, "detect_moves", lambda toks, **k: seen.extend(t.address for t in toks) or [])
    monkeypatch.setattr(bot.watcher, "scan_wallet", _scan(held=held))
    bot.scan_once({1: [{"wallet": WALLET, "network": "solana"}]}, {})
    assert seen == ["BIG"]


# --------------------------------------------------------------------------- short messages

def _headline(html: str) -> str:
    assert html.count("<blockquote expandable>") <= 1
    return render._TAG.sub("", html.split("<blockquote")[0])


def test_headlines_are_short_and_details_are_collapsed(parts):
    t = _token()
    for html in (render.render_odds(_odds(t)), render.render_quote(_quote(t, 1000)), render.render_memo(_memo("WIF")),
                 render.render_move(_explain(_detect()[0])), render.render_warning(_warnings(WALLET)[0]),
                 render.render_price(tools.price_verdict("WIF", 2.5))):
        assert len(_headline(html)) < 300 and "<blockquote expandable>" in html
    odds = render.render_odds(_odds(t))
    assert "4,212" not in _headline(odds) and "4,212" in odds


def test_huge_details_still_fit_one_telegram_message():
    html = render.with_details(["head"], [f'<b>row {i}</b> <a href="https://x.io/{i}">{"y" * 60}</a>' for i in range(500)])
    assert_valid_html(html)
    assert render.visible_len(html) <= render.TELEGRAM_LIMIT and html.count("</") <= 100
    assert render.chunk(html) == [html]


def test_large_wallet_is_one_message():
    held, warned = [], []
    for i in range(31):
        tok = TokenRef(network="solana", address=f"addr{i}", symbol=f"T{i}")
        held.append(Holding(token=tok, amount=1.0, value_usd=1000.0 - i))
        if i < 15:
            warned.append(ExitWarning(token=tok, wallet=WALLET, severity=("exit", "warn", "watch")[i % 3],
                                      reason="long reason " * 15, prob_dead_within={}, short="main pool volume down 95%"))
    html = render.render_wallet(tools.WalletReport(WALLET, "solana", held, warned, hidden=145))
    assert_valid_html(html)
    assert len(render.chunk(html)) == 1 and len(_headline(html)) < 800
    assert "No warning signs: T2 " in _headline(html) and "Not checked: T15 " in _headline(html)


def test_odds_never_print_certainty():
    o = _odds(_token(), stub=False)
    o.conditional_alive, o.drop_half = {7: 1.0, 30: 0.0}, {7: 0.0, 30: 1.0}
    assert "7d <1% · 30d >99%" in render.unescape(_headline(render.render_odds(o)))


def test_quote_that_costs_the_full_cover_says_not_insurable():
    q = _quote(_token(), 1000)
    q.premium_usd, q.death_prob = 1000.0, 1.0
    html = render.render_quote(q)
    assert "Not insurable" in html and "High risk: more than 99 in 100" in html and "would cost about" not in html


def test_memo_does_not_show_the_insurance_fee():
    assert "nsur" not in render.render_memo(_memo("WIF"))


def test_quote_reads_as_plain_risk():
    q = _quote(_token(), 500)
    q.death_prob, q.drop_half_prob, q.premium_usd = 0.0056, 0.066, 3.5
    head = _headline(render.render_quote(q))
    assert "🟢 Low risk: about 6 in 1,000 chance it dies within 30 days" in head
    assert "Far more likely: it loses half its value (7%)" in head
    assert "If insurance existed, covering $500 against dying would cost about $3.50" in head
    assert render.out_of(0.0001) == "less than 1 in 1,000" and render.out_of(0.43) == "about 43 in 100"
    assert "Low" not in render.risk_level(0.05, 1)       # 5% a day is not low risk
    assert "High" in render.risk_level(0.5, 365)         # nor is losing half of them in a year
