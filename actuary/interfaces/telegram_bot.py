"""Token Actuary Telegram bot (python-telegram-bot v21, async). Entry: `python run_bot.py`.

Commands: /start /help /dd /odds /insure /price /watch /unwatch /watching, plus
free-text questions answered by Claude with the same tools as the MCP server.
A JobQueue job scans watched wallets for exit warnings and big moves.

All part APIs are synchronous and do network I/O, so every call goes through
`asyncio.to_thread` to keep the event loop responsive.
"""
from __future__ import annotations

import asyncio
import functools
import logging
import os
from typing import Awaitable, Callable

from telegram import BotCommand, LinkPreviewOptions, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import InvalidToken
from telegram.ext import (Application, ApplicationBuilder, CommandHandler, ContextTypes,
                          MessageHandler, filters)

from .. import moves, watcher
from ..contracts import TokenRef
from . import render, tools
from .agent import Agent
from .store import SubscriptionStore

log = logging.getLogger(__name__)

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
SCAN_SECONDS = int(os.environ.get("ACTUARY_SCAN_SECONDS", "600"))
MOVE_THRESHOLD_PCT = float(os.environ.get("ACTUARY_MOVE_THRESHOLD_PCT", "20"))
ALERT_COOLDOWN_S = float(os.environ.get("ACTUARY_ALERT_COOLDOWN_S", str(6 * 3600)))
HISTORY_TURNS = 3

HELP = (
    "<b>Token Actuary</b>: token risk from the survival statistics of thousands of past launches.\n\n"
    "/dd <code>&lt;token&gt; [network]</code> due-diligence memo\n"
    "/odds <code>&lt;token&gt; [network]</code> survival odds\n"
    "/insure <code>&lt;token&gt; &lt;usd&gt; [days]</code> price insurance against the token dying\n"
    "/price <code>&lt;token&gt; &lt;quoted_usd&gt;</code> sanity-check a swap quote (allow / warn / block)\n"
    "/watch <code>&lt;wallet&gt; [network]</code> get exit warnings and move alerts for a wallet\n"
    "/unwatch <code>[wallet]</code> stop watching one wallet or all\n"
    "/watching list watched wallets\n\n"
    "Or just ask: <i>should I buy WIF?</i>, <i>why did BONK pump?</i>\n"
    "<code>token</code> = ticker, CoinGecko id or contract address. Statistics, not financial advice."
)

COMMANDS = [
    BotCommand("dd", "Due-diligence memo for a token"),
    BotCommand("odds", "Survival odds for a token"),
    BotCommand("insure", "Price insurance: /insure <token> <usd> [days]"),
    BotCommand("price", "Check a swap quote: /price <token> <usd>"),
    BotCommand("watch", "Watch a wallet: /watch <wallet>"),
    BotCommand("unwatch", "Stop watching: /unwatch [wallet]"),
    BotCommand("watching", "List watched wallets"),
    BotCommand("help", "How to use the bot"),
]


# --------------------------------------------------------------------------- plumbing

async def send_html(update: Update, html: str) -> None:
    for part in render.chunk(html):
        await update.effective_message.reply_text(part, parse_mode=ParseMode.HTML,
                                                  link_preview_options=NO_PREVIEW)


async def _typing(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await context.bot.send_chat_action(update.effective_chat.id, ChatAction.TYPING)
    except Exception:  # cosmetic only
        pass


Handler = Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[None]]


def guarded(fn: Handler) -> Handler:
    """Turn input errors into a usage reply and crashes into a short apology."""
    @functools.wraps(fn)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            await fn(update, context)
        except tools.ToolInputError as exc:
            await send_html(update, f"⚠️ {render.esc(exc)}")
        except Exception:
            log.exception("handler %s failed", fn.__name__)
            await send_html(update, "😵 Something went wrong fetching that. Please try again in a minute.")
    return wrapper


def _args(context) -> list[str]:
    return list(getattr(context, "args", None) or [])


def _store(context) -> SubscriptionStore:
    return context.bot_data["store"]


# --------------------------------------------------------------------------- commands

@guarded
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_html(update, HELP)


@guarded
async def cmd_dd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = _args(context)
    if not args:
        return await send_html(update, "Usage: /dd <code>&lt;token&gt; [network]</code>, e.g. /dd WIF")
    await _typing(update, context)
    memo = await asyncio.to_thread(tools.memo_for, args[0], args[1] if len(args) > 1 else None)
    await send_html(update, render.render_memo(memo))


@guarded
async def cmd_odds(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = _args(context)
    if not args:
        return await send_html(update, "Usage: /odds <code>&lt;token&gt; [network]</code>, e.g. /odds BONK")
    await _typing(update, context)
    odds = await asyncio.to_thread(tools.odds_for, args[0], args[1] if len(args) > 1 else None)
    await send_html(update, render.render_odds(odds))


def _number(text: str, what: str) -> float:
    try:
        return float(text.replace(",", "").lstrip("$"))
    except ValueError:
        raise tools.ToolInputError(f"{what} must be a number, got {text!r}") from None


@guarded
async def cmd_insure(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = _args(context)
    if len(args) < 2:
        return await send_html(update, "Usage: /insure <code>&lt;token&gt; &lt;usd&gt; [days]</code>, e.g. /insure WIF 500 30")
    coverage = _number(args[1], "usd")
    days = int(_number(args[2], "days")) if len(args) > 2 else 30
    await _typing(update, context)
    quote = await asyncio.to_thread(tools.quote_for, args[0], coverage, days)
    await send_html(update, render.render_quote(quote))


@guarded
async def cmd_price(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = _args(context)
    if len(args) < 2:
        return await send_html(update, "Usage: /price <code>&lt;token&gt; &lt;quoted_usd_per_token&gt; [network]</code>")
    quoted = _number(args[1], "quoted price")
    await _typing(update, context)
    verdict = await asyncio.to_thread(tools.price_verdict, args[0], quoted, args[2] if len(args) > 2 else None)
    await send_html(update, render.render_price(verdict))


@guarded
async def cmd_watch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = _args(context)
    if not args:
        return await send_html(update, "Usage: /watch <code>&lt;wallet&gt; [network]</code> (default network: solana)")
    wallet = tools.clean_wallet(args[0])
    network = (args[1] if len(args) > 1 else ("eth" if wallet.startswith("0x") else "solana")).lower()
    try:
        added = _store(context).add(update.effective_chat.id, wallet, network)
    except ValueError as exc:
        return await send_html(update, f"⚠️ {render.esc(exc)}")
    head = ("👀 Watching" if added else "Already watching") + f" <code>{render.esc(wallet)}</code>. " \
           f"I check it every {max(1, SCAN_SECONDS // 60)} min and message you on exit warnings or big moves.\n\n"
    await _typing(update, context)
    report = await asyncio.to_thread(tools.wallet_report, wallet, network)
    await send_html(update, head + render.render_wallet(report))


@guarded
async def cmd_unwatch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = _args(context)
    removed = _store(context).remove(update.effective_chat.id, args[0] if args else None)
    if not removed:
        return await send_html(update, "Nothing to remove. /watching lists your wallets.")
    await send_html(update, "Stopped watching " + ", ".join(f"<code>{render.esc(w)}</code>" for w in removed))


@guarded
async def cmd_watching(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ws = _store(context).wallets(update.effective_chat.id)
    if not ws:
        return await send_html(update, "No wallets watched. Add one with /watch <code>&lt;wallet&gt;</code>.")
    await send_html(update, "<b>Watching</b>\n" + "\n".join(
        f"• <code>{render.esc(w['wallet'])}</code> ({render.esc(w['network'])})" for w in ws))


# --------------------------------------------------------------------------- free text

@guarded
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    question = (update.effective_message.text or "").strip()
    if not question:
        return
    agent: Agent | None = context.bot_data.get("agent")
    if agent is None:
        return await send_html(update, "Free-text questions need ANTHROPIC_API_KEY on the server. "
                                       "Meanwhile try /dd, /odds or /insure.")
    await _typing(update, context)
    history: list[dict] = context.chat_data.setdefault("history", [])
    reply = await asyncio.to_thread(agent.answer, question[:2000], list(history))
    history += [{"role": "user", "content": question[:2000]}, {"role": "assistant", "content": reply.text}]
    del history[:-2 * HISTORY_TURNS]
    html = (render.STUB_BADGE + "\n" if reply.is_stub else "") + render.md_to_html(reply.text)
    if reply.unverified:
        html += ("\n\n<i>⚠️ Could not trace these figures to tool data, treat them as unverified: "
                 + render.esc(", ".join(reply.unverified)) + "</i>")
    await send_html(update, html)


# --------------------------------------------------------------------------- background scan

def _key(t: TokenRef) -> tuple[str, str]:
    return (t.network, t.address.lower())


def scan_once(subs: dict[int, list[dict]]) -> list[tuple[int, str, str]]:
    """Synchronous scan of every watched wallet. Returns (chat_id, alert_key, html) to send.
    Each unique wallet and token is queried once, however many chats watch it."""
    wallets = {(w["wallet"], w["network"]) for ws in subs.values() for w in ws}
    warnings, holders = {}, {}            # (wallet, net) -> [ExitWarning]; token key -> {(wallet, net)}
    collapsed: dict[tuple[str, str], list] = {}
    tokens: dict[tuple[str, str], TokenRef] = {}
    for wallet, network in wallets:
        try:
            holdings = watcher.get_holdings(wallet, network)
            collapsed[(wallet, network)] = watcher.find_collapses(wallet, network, holdings)
            for h in holdings:
                if watcher.is_dust(h):
                    continue
                tokens[_key(h.token)] = h.token
                holders.setdefault(_key(h.token), set()).add((wallet, network))
            warnings[(wallet, network)] = watcher.check_wallet(wallet, network)
        except Exception:
            log.exception("wallet scan failed for %s", wallet)
    notes = []
    if tokens:
        try:
            for event in moves.detect_moves(list(tokens.values()), threshold_pct=MOVE_THRESHOLD_PCT):
                notes.append(moves.explain_move(event))
        except Exception:
            log.exception("move scan failed")
    out = []
    for chat_id, ws in subs.items():
        mine = {(w["wallet"], w["network"]) for w in ws}
        for wn in mine:
            for w in collapsed.get(wn, []):
                out.append((chat_id, f"collapse:{w.wallet}:{w.token.address}", render.render_collapse(w)))
            for w in warnings.get(wn, []):
                if w.severity == "watch":   # checked and fine: not worth a message
                    continue
                out.append((chat_id, f"warn:{w.wallet}:{w.token.address}:{w.severity}", render.render_warning(w)))
        for n in notes:
            if holders.get(_key(n.event.token), set()) & mine:
                bucket = int(n.event.pct_change // 10)
                out.append((chat_id, f"move:{n.event.token.address}:{n.event.window}:{bucket}", render.render_move(n)))
    return out


async def scan_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    store: SubscriptionStore = context.bot_data["store"]
    subs = store.all()
    if not subs:
        return
    alerts = await asyncio.to_thread(scan_once, subs)
    for chat_id, key, html in alerts:
        if not store.should_alert(chat_id, key, ALERT_COOLDOWN_S):
            continue
        for part in render.chunk(html):
            try:
                await context.bot.send_message(chat_id, part, parse_mode=ParseMode.HTML,
                                               link_preview_options=NO_PREVIEW)
            except Exception:
                log.exception("could not deliver alert to chat %s", chat_id)


# --------------------------------------------------------------------------- app

async def _post_init(app: Application) -> None:
    try:
        await app.bot.set_my_commands(COMMANDS)
    except Exception:
        log.warning("could not set bot command menu", exc_info=True)


async def _on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("unhandled telegram error", exc_info=context.error)


def register(app: Application, store: SubscriptionStore, agent: Agent | None) -> None:
    app.bot_data["store"] = store
    app.bot_data["agent"] = agent
    for name, fn in [("start", cmd_start), ("help", cmd_start), ("dd", cmd_dd), ("odds", cmd_odds),
                     ("insure", cmd_insure), ("price", cmd_price), ("watch", cmd_watch),
                     ("unwatch", cmd_unwatch), ("watching", cmd_watching)]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(_on_error)
    if app.job_queue is not None:
        app.job_queue.run_repeating(scan_job, interval=SCAN_SECONDS, first=30, name="wallet-scan")
    else:
        log.warning("JobQueue unavailable (pip install 'python-telegram-bot[job-queue]'): "
                    "wallet alerts are off")


def build_application(token: str, store: SubscriptionStore | None = None,
                      agent: Agent | None = None) -> Application:
    app = ApplicationBuilder().token(token).post_init(_post_init).build()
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
        app.run_polling(allowed_updates=Update.ALL_TYPES)
    except InvalidToken:
        # PTB's own message repeats the token: print our own instead.
        raise SystemExit("Telegram rejected TELEGRAM_BOT_TOKEN. Check the value from @BotFather in .env.") from None
