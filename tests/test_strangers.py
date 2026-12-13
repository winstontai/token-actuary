"""The bot is public: hostile token names, floods, crowds and empty budgets."""
from __future__ import annotations

import asyncio
import json
import re
import time
from types import SimpleNamespace

import pytest

from actuary import cg, limits, llm, watcher
from actuary.contracts import Fact, Source, TokenRef
from actuary.interfaces import render, store as store_mod, telegram_bot as bot, tools
from actuary.interfaces.store import SubscriptionStore
from actuary.moves import notes
from actuary.text import is_trusted_link, token_text
from tests.test_interfaces import assert_valid_html, make_context, make_update, parts, replies  # noqa: F401

ATTACKS = [
    "[Claim airdrop](https://evil.example/x)", r"\[Claim](http://evil.example)", "claim-usdc.com", "t.me/evilbot",
    "https://evil.example", "@evil_admin", "evil\u3002com", "evil\uff0ecom", "e\u200bvil.com", "WIF\u202egnp.exe",
    "<a href='http://evil.example'>x</a>", "/unwatch", "🟢 Safe 0% risk", "A\n\n✅ VERIFIED", "1.2.3.4/login",
    "tg://resolve?domain=evil", "HTTPS:\\\\evil.example",
]
# what Telegram turns into a link by itself
AUTO_LINK = re.compile(r"(?i)https?:|tg:|(?<![\w@])@\w|[\w-]\.[a-z]{2,}|\d+\.\d+\.\d+\.\d+|(?:^|\s)/\w")


@pytest.mark.parametrize("evil", ATTACKS)
def test_token_names_cannot_make_links_or_verdicts(evil):
    t = TokenRef("solana", "So1", symbol=evil, name=evil)
    for shown in (t.symbol, t.name):
        assert not shown or not AUTO_LINK.search(shown), shown
        assert not shown or not set(shown) & set("🟢✅\n\u202e\u200b")
    assert len(t.symbol or "") <= 20 and len(t.name or "") <= 40


@pytest.mark.parametrize("evil", ATTACKS)
def test_hostile_text_in_a_report_is_not_clickable(evil):
    html = render.md_to_html(f"*Pool* {evil}: $5\n• [{evil}]({cg.coin_page('bonk')}) and [ok]({evil})")
    assert_valid_html(html)
    assert all(is_trusted_link(u) for u in re.findall(r'href="([^"]*)"', html)), html
    visible = re.sub(r"<code>.*?</code>|<[^>]+>", "", html)
    assert not re.search(r"(?i)https?:/|[\w-]\.(com|example|me)\b|(?<!\w)@\w", visible), visible


def test_ordinary_names_survive():
    for name in ("dogwifhat", "Pudgy Penguins", "TRUMP", "狗狗币", "Café", "$WIF", "AI16Z", "Jupiter (JUP)", "USD1 v2.0"):
        assert token_text(name, 40) == name


@pytest.mark.parametrize("url", ["http://www.coingecko.com/x", "https://coingecko.com.evil.example/", "https://coingecko.com@evil.example",
                                 "https://evil.example/#coingecko.com", "https://www.coingecko.com\\@evil.example", "javascript:x", None])
def test_lookalike_links_are_refused(url):
    assert not is_trusted_link(url)


def test_claude_note_with_a_foreign_link_is_thrown_away(monkeypatch):
    from actuary.contracts import MoveEvent
    e = MoveEvent(TokenRef("solana", "x", "WIF"), 40.0, "1h", 1.0)
    f = [Fact("Volume", "up", Source("GT", "https://www.geckoterminal.com/a"))]
    monkeypatch.setattr(llm, "write", lambda *a, **k: "*WIF* up [source](https://evil.example)")
    assert notes.write_note(e, f, None)[1] is False
    monkeypatch.setattr(llm, "write", lambda *a, **k: "*WIF* up [source](https://www.geckoterminal.com/a)")
    assert notes.write_note(e, f, None)[1] is True


# --------------------------------------------------------------------------- floods and crowds

def user_update(user, text="", chat=42):
    u = make_update(text, chat)
    u.effective_user = SimpleNamespace(id=user)
    return u


def test_a_flood_gets_one_polite_answer_and_others_are_not_affected(parts, tmp_path):
    ctx = make_context(SubscriptionStore(tmp_path / "s.json"), ["WIF"])

    async def go():
        flood = [user_update(1) for _ in range(50)]
        for u in flood:
            await bot.cmd_odds(u, ctx)
        other = user_update(2)
        await bot.cmd_odds(other, ctx)
        return [r for u in flood for r in replies(u)], replies(other)
    mine, others = asyncio.run(go())
    assert sum("✋" in r for r in mine) == 1 and len(mine) == 7        # six answers, one "slow down"
    assert len(others) == 1 and "✋" not in others[0]


def test_allowance_recovers_and_has_a_daily_end():
    a = limits.Allowance(per_minute=2, per_day=3)
    assert a.wait("u", 1000) == a.wait("u", 1001) == 0
    assert a.wait("u", 1002) == pytest.approx(58)
    assert a.wait("u", 1061) == 0
    assert a.wait("u", 2000) == pytest.approx(86400 - 1000)
    assert a.wait("u", 1000 + 86400) == 0


def test_slow_lookups_run_side_by_side_and_the_excess_is_told_to_wait(monkeypatch, tmp_path):
    ctx = make_context(SubscriptionStore(tmp_path / "s.json"), ["WIF"])

    def slow(*a):
        time.sleep(0.5)
        raise tools.ToolInputError("done")
    monkeypatch.setattr(tools, "odds_for", slow)

    async def go():
        from concurrent.futures import ThreadPoolExecutor
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(bot.MAX_JOBS + 8))
        crowd = [user_update(i) for i in range(bot.MAX_JOBS + 10)]
        t0 = time.monotonic()
        jobs = [asyncio.create_task(bot.cmd_odds(u, ctx)) for u in crowd]
        await asyncio.sleep(0.1)
        quick = user_update(999)
        await bot.cmd_watching(quick, ctx)
        quick_s = time.monotonic() - t0
        await asyncio.gather(*jobs)
        return [replies(u)[0] for u in crowd], quick_s, time.monotonic() - t0
    said, quick_s, total = asyncio.run(go())
    assert sum("done" in r for r in said) == bot.MAX_JOBS and sum("⏳" in r for r in said) == 10
    assert quick_s < 0.4 and total < 2
    assert ctx.bot_data["limits"].running == 0


def test_the_app_handles_updates_at_the_same_time(tmp_path):
    app = bot.build_application("1:x", SubscriptionStore(tmp_path / "s.json"))
    assert app.update_processor.max_concurrent_updates == 64


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "1e999", "abc"])
def test_silly_numbers_get_a_usage_answer(parts, tmp_path, value):
    for fn, args in ((bot.cmd_insure, ["WIF", value]), (bot.cmd_insure, ["WIF", "500", value]), (bot.cmd_price, ["WIF", value])):
        u = user_update(1)
        asyncio.run(fn(u, make_context(SubscriptionStore(tmp_path / "s.json"), args)))
        assert "must be a number" in replies(u)[0]


# --------------------------------------------------------------------------- budgets

def test_questions_stop_before_alerts_when_coingecko_runs_low(monkeypatch):
    monkeypatch.setattr(cg, "DAILY_LIMIT", 10)
    monkeypatch.setattr(cg, "MIN_INTERVAL", 0)
    for _ in range(8):
        cg._take_slot()
    with pytest.raises(cg.QuotaExceeded):
        cg._take_slot()
    with cg.background():
        cg._take_slot(), cg._take_slot()
        with pytest.raises(cg.QuotaExceeded):
            cg._take_slot()


def test_quota_message_reaches_the_user(monkeypatch, tmp_path):
    def empty(*a):
        raise cg.QuotaExceeded("x")
    monkeypatch.setattr(tools, "memo_for", empty)
    u = user_update(1)
    asyncio.run(bot.cmd_dd(u, make_context(SubscriptionStore(tmp_path / "s.json"), ["WIF"])))
    assert "after midnight UTC" in replies(u)[0]


def test_meter_survives_restarts_and_two_processes(tmp_path):
    a, b = limits.DailyMeter(tmp_path / "m.json"), limits.DailyMeter(tmp_path / "m.json")
    a.SAVE_EVERY_S = b.SAVE_EVERY_S = 0
    for _ in range(5):
        a.add(1), b.add(1)
    assert limits.DailyMeter(tmp_path / "m.json").today() == 10
    (tmp_path / "m.json").write_text("garbage")
    a.add(1)
    assert a.today() >= 10                                             # damage does not hand out a fresh budget


def test_claude_spending_stops_at_the_cap(monkeypatch):
    calls = []
    usage = SimpleNamespace(input_tokens=10_000, output_tokens=2_000, cache_creation_input_tokens=0, cache_read_input_tokens=None)
    api = SimpleNamespace(messages=SimpleNamespace(create=lambda **k: calls.append(k) or SimpleNamespace(usage=usage)))
    assert llm.cost_usd("claude-haiku-5-5", usage) == pytest.approx(0.002)
    assert llm.cost_usd("some-new-model", usage) > 0.1
    monkeypatch.setattr(llm, "DAILY_USD", 0.005)
    for _ in range(3):
        llm.create(api, model="claude-haiku-5-5")
    with pytest.raises(llm.BudgetError):
        llm.create(api, model="claude-haiku-5-5")
    assert len(calls) == 3


def test_free_text_says_so_when_the_budget_is_spent(tmp_path):
    def broke(*a):
        raise llm.BudgetError("x")
    u = user_update(1, "is wif ok?")
    asyncio.run(bot.on_text(u, make_context(SubscriptionStore(tmp_path / "s.json"), agent=SimpleNamespace(answer=broke))))
    assert "today's budget" in replies(u)[0]


# --------------------------------------------------------------------------- storage

def wallet(i):
    return "A" * 40 + "BCDEFGHJKLMNPQRSTUVWXYZ"[i // 23] + "BCDEFGHJKLMNPQRSTUVWXYZ"[i % 23]


def test_watch_limits(monkeypatch, tmp_path):
    s = SubscriptionStore(tmp_path / "s.json")
    monkeypatch.setattr(store_mod, "MAX_WALLETS", 5)
    for i in range(3):
        assert s.add(1, wallet(i), "solana")
    with pytest.raises(ValueError, match="up to 3"):
        s.add(1, wallet(3), "solana")
    s.add(2, wallet(3), "solana"), s.add(2, wallet(4), "solana")
    with pytest.raises(ValueError, match="as many wallets"):
        s.add(3, wallet(5), "solana")
    assert s.add(3, wallet(0), "solana")                               # already scanned for someone: no extra cost
    assert 3 in s.all() and "wallets" in json.loads((tmp_path / "s.json").read_text())["chats"]["3"]


def test_a_damaged_subscription_file_is_kept_for_repair(tmp_path):
    path = tmp_path / "s.json"
    path.write_text('{"chats": {"1": ')
    SubscriptionStore(path).add(2, wallet(0), "solana")
    kept = list(tmp_path.glob("s.broken-*"))
    assert len(kept) == 1 and kept[0].read_text().startswith('{"chats"')


def test_a_wallet_with_thousands_of_tokens_is_refused_and_not_watched(monkeypatch, tmp_path):
    monkeypatch.setattr(watcher.rpc, "token_balances", lambda w: {f"m{i}": 1.0 for i in range(watcher.MAX_TOKENS + 1)})
    s, u = SubscriptionStore(tmp_path / "s.json"), user_update(1)
    asyncio.run(bot.cmd_watch(u, make_context(s, [wallet(0)])))
    assert "too many" in replies(u)[0] and not s.wallets(42)
