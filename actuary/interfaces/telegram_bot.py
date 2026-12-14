"""Token Actuary Telegram bot (python-telegram-bot v21, async). Entry: `python run_bot.py`.

Commands: /start /help /dd /narratives /insure /price /watch /unwatch /watching. /odds is the old name of /dd. A message that is just a
token name, an address or a link gets the /dd answer. Other questions are answered by Claude with the
same tools as the MCP server.
A JobQueue job scans watched wallets for exit warnings and big moves.

All part APIs are synchronous and do network I/O, so every call goes through `_work`, which runs
it in a thread: many people are answered at the same time. Anyone can find this bot, so each person
has an allowance (`Limits`), the number of lookups running at once is capped, and a slow one gives up.
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import logging
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Awaitable, Callable

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, Forbidden, InvalidToken
from telegram.ext import (Application, ApplicationBuilder, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

from .. import cg, llm, moves, watcher
from ..contracts import Narrative, NarrativeReport, TokenRef
from ..limits import Allowance, TTLCache
from . import plain, render, tools
from .agent import Agent
from .store import SubscriptionStore

log = logging.getLogger(__name__)

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
SCAN_SECONDS = int(os.environ.get("ACTUARY_SCAN_SECONDS", "600"))
MOVE_THRESHOLD_PCT = float(os.environ.get("ACTUARY_MOVE_THRESHOLD_PCT", "30"))
BLIND_AFTER_S = 1800       # tell people when their wallet could not be read for this long
HISTORY_TURNS = 3
WATCH_TOKENS = 500         # every one of them is priced every 10 minutes
MAX_JOBS = 24              # lookups running at once, for everybody together
ANSWER_TIMEOUT_S = 75

HELP = (
    "<b>Token Actuary</b>\nWhat $100 became in past tokens that looked like yours.\n\n"
    "<b>Just send me a token</b>: its name (WIF), contract address, or a link from CoinGecko, DEX Screener or pump.fun.\n\n"
    "/dd WIF \u2013 full check: what $100 became, the risk, red flags, its lore and if it's trending\n"
    "/narratives \u2013 what people are buying today, and the story behind it\n"
    "/insure WIF 500 30 \u2013 risk as a pretend insurance fee\n"
    "/price WIF 0.12 \u2013 is this swap price fair?\n"
    "/watch <code>wallet</code> \u2013 tells you when a token you hold doubles or crashes\n"
    "/watching, /unwatch \u2013 manage wallets\n\n"
    "Chance to halve or die in 30 days:\n🟢 under 10% 🟡 under 30% 🔴 more, or already crashed ⚪ unknown\n"
    "🟢 also turns 🟡 when a few wallets own most of it, or more can be minted.\n"
    "<i>Not financial advice.</i>"
)

COMMANDS = [
    BotCommand("dd", "Full check of a token: /dd <token>"),
    BotCommand("narratives", "What people are buying today, and why"),
    BotCommand("insure", "Risk as a pretend fee: /insure <token> <usd> [days]"),
    BotCommand("price", "Check a swap quote: /price <token> <usd>"),
    BotCommand("watch", "Watch a wallet: /watch <wallet>"),
    BotCommand("unwatch", "Stop watching a wallet"),
    BotCommand("watching", "List watched wallets"),
    BotCommand("help", "How to use the bot"),
]


# --------------------------------------------------------------------------- plumbing

async def send_html(update: Update, html: str, buttons: InlineKeyboardMarkup | None = None) -> None:
    for part in render.chunk(html):
        await update.effective_message.reply_text(part, parse_mode=ParseMode.HTML,
                                                  link_preview_options=NO_PREVIEW, reply_markup=buttons)


async def _typing(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await context.bot.send_chat_action(update.effective_chat.id, ChatAction.TYPING)
    except Exception:  # cosmetic only
        pass


class Busy(RuntimeError):
    pass


class Limits:
    """What one person may use. `message` counts everything, `lookup` what costs CoinGecko requests,
    `question` what costs Claude money as well."""

    def __init__(self) -> None:
        self.message = Allowance(per_minute=20, per_day=600)
        self.lookup = Allowance(per_minute=6, per_day=int(os.environ.get("ACTUARY_LOOKUPS_PER_DAY", "60")))
        self.question = Allowance(per_minute=4, per_day=int(os.environ.get("ACTUARY_QUESTIONS_PER_DAY", "15")))
        self.slow_down = Allowance(per_minute=1, per_day=100)      # a flood must not get a flood back
        self.running = 0
        self.lock = threading.Lock()


def _limits(context) -> Limits:
    return context.bot_data.setdefault("limits", Limits())


def _person(update: Update) -> int:
    return getattr(getattr(update, "effective_user", None), "id", None) or update.effective_chat.id


async def _allowed(update: Update, context, allowance: Allowance, what: str) -> bool:
    who = _person(update)
    wait = allowance.wait(who)
    if not wait:
        return True
    if not _limits(context).slow_down.wait(who):
        when = f"{int(wait) + 1} seconds" if wait < 120 else f"{int(wait // 60) + 1} minutes" if wait < 7200 \
            else f"{int(wait // 3600) + 1} hours"
        await send_html(update, f"✋ That's a lot of {what}. Please try again in {when}.")
    return False


async def _work(context, fn: Callable[..., Any], *args) -> Any:
    """Run a blocking lookup in a thread, unless too many are running already."""
    lim = _limits(context)
    with lim.lock:
        if lim.running >= MAX_JOBS:
            raise Busy
        lim.running += 1

    def job():
        try:
            return fn(*args)
        finally:                                      # counted until it really ends, also after a timeout
            with lim.lock:
                lim.running -= 1
    return await asyncio.wait_for(asyncio.to_thread(job), ANSWER_TIMEOUT_S)


Handler = Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[None]]


def guarded(fn: Handler) -> Handler:
    """Apply the per-person limit, turn input errors into a usage reply and crashes into a short apology."""
    @functools.wraps(fn)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_message is None or update.effective_chat is None:
            return
        if not await _allowed(update, context, _limits(context).message, "messages"):
            return
        try:
            await fn(update, context)
        except (Busy, asyncio.TimeoutError):
            await send_html(update, "⏳ A lot of people are asking right now. Please try again in a minute.")
        except llm.BudgetError:
            await send_html(update, "💤 I've used up today's budget for free questions. /dd still works.")
        except cg.QuotaExceeded:
            log.warning("handler %s: daily CoinGecko allowance used up", fn.__name__)
            await send_html(update, "💤 I've used up today's CoinGecko data. Questions work again after midnight UTC. "
                                    "Wallet alerts keep running.")
        except tools.ToolInputError as exc:
            await send_html(update, f"⚠️ {render.esc(exc)}")
        except (cg.DataUnavailable, cg.CoinGeckoError) as exc:
            log.warning("handler %s: %s", fn.__name__, exc)
            await send_html(update, "📡 CoinGecko isn't answering right now, so I can't check that. "
                                    "It says nothing about the token. Try again in a few minutes.")
        except Exception:
            log.exception("handler %s failed", fn.__name__)
            await send_html(update, "😵 Something went wrong fetching that. Please try again in a minute.")
    return wrapper


def _args(context) -> list[str]:
    return list(getattr(context, "args", None) or [])


def _store(context) -> SubscriptionStore:
    return context.bot_data["store"]


# --------------------------------------------------------------------------- commands

async def _lookup(update: Update, context, fn: Callable[..., Any], *args) -> Any | None:
    """One lookup from this person's allowance; None when it is used up (they have been told)."""
    if not await _allowed(update, context, _limits(context).lookup, "lookups"):
        return None
    await _typing(update, context)
    return await _work(context, fn, *args)


@guarded
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_html(update, HELP)


@guarded
async def cmd_dd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = _args(context)
    if not args:
        return await send_html(update, "Usage: /dd <code>&lt;token&gt; [network]</code>, e.g. /dd WIF")
    await _look_up(update, context, " ".join(args))


async def _look_up(update: Update, context, query: str) -> None:
    found = await _lookup(update, context, tools.look_up, query)
    if isinstance(found, tools.WalletReport):
        await send_html(update, render.render_wallet(found)
                        + f"\n\nTo get alerts for this wallet, send:\n<code>/watch {render.esc(found.wallet)}</code>")
    elif found:
        await send_html(update, render.render_memo(found))
        _remember(context, query, f"I showed the full check of {found.token.symbol or 'the token'} "
                                  f"({found.token.network}, {found.token.address}).")


_long_data = TTLCache(5000)                           # what a button stands for when that is over Telegram's 64 bytes (Sui addresses)


def _button(label: str, data: str) -> InlineKeyboardButton:
    if len(data.encode()) > 64:
        kind, _, rest = data.partition(":")
        data = f"{kind}:#{hashlib.sha256(rest.encode()).hexdigest()[:16]}"
        _long_data.put(data, rest)
    return InlineKeyboardButton(label, callback_data=data)


def _rows(buttons: list[tuple[str, str]], per_row: int) -> InlineKeyboardMarkup | None:
    made = [_button(label, data) for label, data in buttons]
    return InlineKeyboardMarkup([made[i:i + per_row] for i in range(0, len(made), per_row)]) if made else None


def _theme_buttons(r: NarrativeReport) -> InlineKeyboardMarkup | None:
    always = [n for n in r.themes if n.status == "always"][:4]
    return _rows([(f"{n.emoji} {n.name}", f"theme:{n.id}") for n in render.new_stories(r) + always], 2)


def _coin_buttons(n: Narrative) -> InlineKeyboardMarkup | None:
    return _rows([(f"🔍 {c.token.symbol or _short(c.token.address)}", f"dd:{c.token.network}:{c.token.address}")
                  for c in n.coins[:render.LISTED_COINS]], 3)


async def _narratives(update: Update, context, theme: str = "") -> None:
    if theme:
        if found := await _lookup(update, context, tools.narrative_for, theme):
            await send_html(update, render.render_narrative(found), _coin_buttons(found))
    elif report := await _lookup(update, context, tools.narratives_now):
        await send_html(update, render.render_narratives(report), _theme_buttons(report))


@guarded
async def cmd_narratives(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _narratives(update, context, " ".join(_args(context)))


async def _answer_tap(update: Update) -> str:
    """Stops the button's spinner. Returns what the button stands for."""
    try:
        await update.callback_query.answer()
    except BadRequest:                                # pressed long ago: the reply still comes
        pass
    data = update.callback_query.data or ""
    rest = data.partition(":")[2]
    if rest.startswith("#") and (rest := _long_data.get(data, 7 * 86400)) is None:
        raise tools.ToolInputError("that button is too old. Send /narratives for a new list.")
    return rest


@guarded
async def on_theme_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _narratives(update, context, await _answer_tap(update))


@guarded
async def on_coin_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    network, _, address = (await _answer_tap(update)).partition(":")
    await _look_up(update, context, f"{address} {network}")


def _number(text: str, what: str) -> float:
    try:
        value = float(text.replace(",", "").lstrip("$"))
        if math.isfinite(value):
            return value
    except ValueError:
        pass
    raise tools.ToolInputError(f"{what} must be a number, got {text[:40]!r}")


@guarded
async def cmd_insure(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = _args(context)
    if len(args) < 2:
        return await send_html(update, "Usage: /insure <code>&lt;token&gt; &lt;usd&gt; [days]</code>, e.g. /insure WIF 500 30")
    coverage = _number(args[1], "usd")
    days = int(_number(args[2], "days")) if len(args) > 2 else 30
    if quote := await _lookup(update, context, tools.quote_for, args[0], coverage, days):
        await send_html(update, render.render_quote(quote))


@guarded
async def cmd_price(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = _args(context)
    if len(args) < 2:
        return await send_html(update, "Usage: /price <code>&lt;token&gt; &lt;quoted_usd_per_token&gt; [network]</code>")
    quoted = _number(args[1], "quoted price")
    if verdict := await _lookup(update, context, tools.price_verdict, args[0], quoted, args[2] if len(args) > 2 else None):
        await send_html(update, render.render_price(verdict))


@guarded
async def cmd_watch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = _args(context)
    if not args:
        return await send_html(update, "Usage: /watch <code>&lt;wallet&gt; [network]</code> (default network: solana)")
    wallet = tools.clean_wallet(tools.wallet_in(args[0]))
    network = (args[1] if len(args) > 1 else "solana").lower()
    if wallet.startswith("0x") or network not in ("solana", "sol"):
        return await send_html(update, "I can only watch Solana wallets for now.")
    store, chat, who = _store(context), update.effective_chat.id, _person(update)
    try:                                              # look first, keep it after: a place is only for a wallet worth watching
        new = store.room(chat, wallet, by=who)
        report = await _lookup(update, context, tools.wallet_report, wallet)
        if report is None:
            return
        if new and not report.holdings:
            raise tools.ToolInputError(f"I found nothing worth ${watcher.MIN_VALUE_USD:.0f} or more in that wallet, so there is "
                                       "nothing to watch yet.")
        if new and len(report.holdings) + report.hidden > WATCH_TOKENS:
            raise tools.ToolInputError(f"That wallet holds over {WATCH_TOKENS} different tokens, too many for me to watch. "
                                       "Send me its address for a one-time check.")
        added = store.add(chat, wallet, by=who)
    except tools.ToolInputError:
        raise
    except ValueError as exc:
        return await send_html(update, f"⚠️ {render.esc(exc)}")
    except (Busy, asyncio.TimeoutError, cg.DataUnavailable, cg.CoinGeckoError) as exc:
        log.warning("first report for a watched wallet failed: %s", type(exc).__name__)
        return await send_html(update, "📡 I couldn't check that wallet just now" + (", so I'm not watching it yet" if new else
                                       ". I'm still watching it") + ". Send the same /watch again in a few minutes.")
    head = (f"👀 {'Watching' if added else 'Already watching'}. I look every {max(1, SCAN_SECONDS // 60)} min and "
            "message you when something doubles, crashes, loses its liquidity or gets riskier.\n\n")
    await send_html(update, head + render.render_wallet(report))


@guarded
async def cmd_unwatch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args, store, chat = _args(context), _store(context), update.effective_chat.id
    mine = [w["wallet"] for w in store.wallets(chat)]
    if not mine:
        return await send_html(update, "You aren't watching any wallets.")
    if not args or args[0].lower() == "all":          # never remove several wallets without asking
        rows = [[InlineKeyboardButton(f"Stop {_short(w)}", callback_data=f"unwatch:{w}")] for w in mine]
        if len(mine) > 1:
            rows.append([InlineKeyboardButton(f"Stop all {len(mine)}", callback_data="unwatch:all")])
        rows.append([InlineKeyboardButton("Keep watching", callback_data="unwatch:none")])
        return await send_html(update, "Which wallet should I stop watching?" if len(mine) > 1 else
                               f"Stop watching <code>{render.esc(mine[0])}</code>?", InlineKeyboardMarkup(rows))
    wallet = tools.wallet_in(args[0])
    if not store.remove(chat, wallet):
        return await send_html(update, "You aren't watching that wallet. /unwatch on its own lets you pick one.")
    await send_html(update, f"Stopped watching <code>{render.esc(wallet)}</code>")


def _short(wallet: str) -> str:
    return f"{wallet[:4]}\u2026{wallet[-4:]}"


async def on_unwatch_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query, chat = update.callback_query, update.effective_chat
    choice = (query.data or "").partition(":")[2]
    store = _store(context)
    if choice == "none" or chat is None:
        text = "OK, nothing changed."
    elif removed := store.remove(chat.id, None if choice == "all" else choice):
        text = "Stopped watching " + ", ".join(f"<code>{render.esc(w)}</code>" for w in removed)
    else:                                             # pressed twice, or an old message
        text = "You weren't watching that any more."
    if chat is not None and choice != "none" and (left := len(store.wallets(chat.id))):
        text += f"\nStill watching {left}. /watching lists {'it' if left == 1 else 'them'}."
    try:
        await query.answer()
        await query.edit_message_text(text, parse_mode=ParseMode.HTML)     # this also takes the buttons away
    except (BadRequest, TypeError):                   # too old to edit, or pressed twice
        log.info("could not update the unwatch message")


@guarded
async def cmd_watching(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ws = _store(context).wallets(update.effective_chat.id)
    if not ws:
        return await send_html(update, "No wallets watched. Add one with /watch <code>&lt;wallet&gt;</code>.")
    await send_html(update, "<b>Watching</b>\n" + "\n".join(
        f"• <code>{render.esc(w['wallet'])}</code> ({render.esc(w['network'])})" for w in ws))


# --------------------------------------------------------------------------- free text

def _remember(context, question: str, answer: str) -> None:
    """So that "is it safe?" after "WIF" is understood."""
    history: list[dict] = context.chat_data.setdefault("history", [])
    history += [{"role": "user", "content": question[:1000]}, {"role": "assistant", "content": answer}]
    del history[:-2 * HISTORY_TURNS]


@guarded
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    question = (update.effective_message.text or "").strip()
    if not question:
        return
    if plain.wants_help(question):
        return await send_html(update, HELP)
    if plain.wants_narratives(question):
        return await _narratives(update, context)
    agent: Agent | None = context.bot_data.get("agent")
    if token := plain.token_in(question, only=agent is not None):
        return await _look_up(update, context, token)
    if agent is None:
        return await send_html(update, "I didn't catch which token you mean. Send me just its name, like <code>WIF</code>, "
                                       "its contract address or a link to it. /help shows what else I can do.")
    if not await _allowed(update, context, _limits(context).question, "questions"):
        return
    await _typing(update, context)
    history: list[dict] = context.chat_data.setdefault("history", [])
    reply = await _work(context, agent.answer, question[:1000], list(history),
                        lambda: not _limits(context).lookup.wait(_person(update)))
    _remember(context, question, reply.text)
    html = (render.STUB_BADGE + "\n" if reply.is_stub else "") + render.md_to_html(reply.text)
    if reply.unverified:
        html += ("\n\n<i>⚠️ Could not trace these figures to tool data, treat them as unverified: "
                 + render.esc(", ".join(reply.unverified)) + "</i>")
    if reply.tool_calls:                              # otherwise no market data was used
        html += "\n\n" + render.CREDIT
    await send_html(update, html)


# --------------------------------------------------------------------------- background scan

def _key(t: TokenRef) -> tuple[str, str]:
    return (t.network, t.address.lower())


def scan_once(subs: dict[int, list[dict]], memory: dict) -> tuple[list[tuple[int, str]], list[tuple[str, str]]]:
    """Synchronous scan of every watched wallet: (messages as (chat_id, html), wallets that could not be
    read). Each wallet and token is looked up once, however many chats watch it. Updates `memory`."""
    wallets = sorted({(w["wallet"], w["network"]) for ws in subs.values() for w in ws})
    scans, failed, tokens = {}, [], {}
    watcher.prefetch(wallets)
    for wn in wallets:
        try:
            scans[wn] = watcher.scan_wallet(*wn, memory)
        except Exception as exc:
            log.warning("wallet scan failed: %s: %s", type(exc).__name__, exc)
            failed.append(wn)
            continue
        for h in scans[wn].holdings:
            if not watcher.is_dust(h):
                tokens.setdefault(_key(h.token), (h.token, set()))[1].add(wn)
    for key in [k for k in memory if k.startswith("solana:") and tuple(k.split(":", 1)[::-1]) not in wallets]:
        del memory[key]                               # nobody watches it any more
    events, notes = [], []
    if tokens:
        try:
            events = moves.detect_moves([t for t, _ in tokens.values()], threshold_pct=MOVE_THRESHOLD_PCT, dedupe=False)
        except Exception as exc:
            log.warning("move scan failed: %s: %s", type(exc).__name__, exc)
    for e in watcher.big_moves(memory, wallets, events):
        try:
            notes.append(moves.explain_move(e))
        except Exception as exc:
            log.warning("move note failed: %s: %s", type(exc).__name__, exc)
    out = []
    for chat_id, ws in subs.items():
        mine = [(w["wallet"], w["network"]) for w in ws]
        alerts = [a for wn in mine if wn in scans for a in scans[wn].alerts]
        out += [(chat_id, render.render_doubled(a) if a.kind == "doubled" else render.render_crash(a))
                for a in alerts if a.kind != "riskier"]
        if riskier := [a for a in alerts if a.kind == "riskier"]:
            out.append((chat_id, render.render_riskier(riskier)))
        out += [(chat_id, render.render_move(n)) for n in notes if tokens[_key(n.event.token)][1] & set(mine)]
    return out, failed


def blind_notices(subs: dict[int, list[dict]], failed: list[tuple[str, str]], memory: dict,
                  now: float) -> list[tuple[int, str]]:
    """One message when a wallet could not be read for BLIND_AFTER_S, one when it works again."""
    blind = memory.setdefault("blind", {})
    out = []
    for chat_id, ws in subs.items():
        for w in ws:
            k = f"{chat_id}:{w['network']}:{w['wallet']}"
            if (w["wallet"], w["network"]) in failed:
                rec = blind.setdefault(k, {"since": now})
                if now - rec["since"] >= BLIND_AFTER_S and not rec.get("told"):
                    rec["told"] = True
                    out.append((chat_id, render.render_blind(w["wallet"], int((now - rec["since"]) // 60))))
            elif blind.pop(k, {}).get("told"):
                out.append((chat_id, render.render_blind(w["wallet"], None)))
    return out


def _scan_in_background(subs: dict[int, list[dict]], memory: dict):
    with cg.background():                             # alerts may use the allowance questions can't
        return scan_once(subs, memory)


async def scan_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    store: SubscriptionStore = context.bot_data["store"]
    if subs := store.all():
        memory = await asyncio.to_thread(watcher.load_memory)
        messages, failed = await asyncio.to_thread(_scan_in_background, subs, memory)
        store.queue(messages + blind_notices(subs, failed, memory, time.time()))   # written down first...
        await asyncio.to_thread(watcher.save_memory, memory)                       # ...then marked as said
    await deliver(context.bot, store)


async def deliver(bot, store: SubscriptionStore) -> None:
    """Send everything waiting. What Telegram does not take stays queued for the next scan, up to a day."""
    for chat_id, html, queued_at in store.outbox():
        late = time.time() - queued_at
        text = html + (f"\n<i>Sent {int(late // 60)} min late</i>" if late > 1800 else "")
        try:
            for part in render.chunk(text):
                await bot.send_message(chat_id, part, parse_mode=ParseMode.HTML, link_preview_options=NO_PREVIEW)
        except Forbidden:                             # the user blocked the bot or deleted the chat
            log.info("chat %s is gone, no longer watching for it", chat_id)
            store.remove(chat_id)
            continue
        except BadRequest:
            log.exception("Telegram refused an alert for chat %s, dropping it", chat_id)
        except Exception as exc:
            log.warning("could not deliver to chat %s, will retry: %s", chat_id, exc)
            continue
        store.sent(chat_id, html)


# --------------------------------------------------------------------------- app

async def _post_init(app: Application) -> None:
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(MAX_JOBS + 8, thread_name_prefix="lookup"))
    try:
        await app.bot.set_my_commands(COMMANDS)
    except Exception:
        log.warning("could not set bot command menu", exc_info=True)


async def _on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("unhandled telegram error", exc_info=context.error)


def register(app: Application, store: SubscriptionStore, agent: Agent | None) -> None:
    app.bot_data["store"] = store
    app.bot_data["agent"] = agent
    for name, fn in [("start", cmd_start), ("help", cmd_start), ("dd", cmd_dd), ("odds", cmd_dd),
                     ("narratives", cmd_narratives), ("narrative", cmd_narratives), ("insure", cmd_insure), ("price", cmd_price), ("watch", cmd_watch),
                     ("unwatch", cmd_unwatch), ("watching", cmd_watching)]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(on_unwatch_button, pattern="^unwatch:"))
    app.add_handler(CallbackQueryHandler(on_coin_button, pattern="^dd:"))
    app.add_handler(CallbackQueryHandler(on_theme_button, pattern="^theme:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, on_text))
    app.add_error_handler(_on_error)
    if app.job_queue is not None:
        app.job_queue.run_repeating(scan_job, interval=SCAN_SECONDS, first=30, name="wallet-scan")
    else:
        log.warning("JobQueue unavailable (pip install 'python-telegram-bot[job-queue]'): "
                    "wallet alerts are off")


def build_application(token: str, store: SubscriptionStore | None = None,
                      agent: Agent | None = None) -> Application:
    app = (ApplicationBuilder().token(token).post_init(_post_init)
           .concurrent_updates(64).connection_pool_size(64).build())     # don't make people wait for each other
    if agent is None and os.environ.get("ANTHROPIC_API_KEY", "").strip():
        agent = Agent()
    register(app, store or SubscriptionStore(), agent)
    return app


def main(token: str) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)   # httpx INFO lines contain the bot token URL
    app = build_application(token)
    log.info("Token Actuary bot starting (free text: %s, scan every %ss)",
             "on" if app.bot_data.get("agent") else "off (no ANTHROPIC_API_KEY)", SCAN_SECONDS)
    try:
        app.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY])
    except InvalidToken:
        # PTB's own message repeats the token: print our own instead.
        raise SystemExit("Telegram rejected TELEGRAM_BOT_TOKEN. Check the value from @BotFather in .env.") from None
