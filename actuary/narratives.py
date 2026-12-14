"""What people are buying right now, as stories: Year of the Goat, quantum, Christmas, cats...

CoinGecko's own theme list is fixed and slow: a new story is not in it, and its totals are full of fake trades (one
coin showed $267M from 2 trades). So the stories are read from the hottest coins themselves:
  1. take the coins that are hot across all networks, and drop the ones without real liquidity and real traders, and
     those whose trading is acted out by bots (staged.py): nearly half of the rest;
  2. group them by what their names have in common: known stories (STORIES) and any other word that several share;
  3. compare with the names of all 20,000 coins on CoinGecko. Cats are always around. Ten quantum coins are news.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from . import cg, staged
from .contracts import Narrative, NarrativeCoin, NarrativeReport, Source, TokenRef, now_utc
from .dd import api
from .dd.fmt import num, parse_ts
from .limits import TTLCache

log = logging.getLogger(__name__)

FRESH_S = 15 * 60            # one report costs about 130 CoinGecko requests, so it is shared by everybody
STALE_S = 3600               # older than this is not "right now" any more
MIN_COINS = 3                # different names; fewer is a coin, not a story
NEWS = 4.0                   # this many times more common among hot coins than among all coins
WORD_NEWS = 10.0             # stricter for a word nobody checked
MIN_COPIES = 3

# A coin counts when people really trade it
MIN_LIQUIDITY, MIN_POOL_USD, MIN_TRADERS = 10_000, 5_000, 50
CRASHED = -90.0
# ...and is hot when it is new, or an old one that is running
NEW_DAYS, RUNNING = 14, 20.0

# (id, emoji, name, what its coins are called, why it is a story)
STORIES: list[tuple[str, str, str, str, str]] = [
    ("goat-year", "🐐", "Year of the Goat", r"羊|丁未|sheep|year of the (?:goat|ram)|\b(?:lunar|zodiac) goat|\bgoat ?(?:year|2027)", "2027 is the Chinese Year of the Goat (or Sheep)"),
    ("christmas", "🎄", "Christmas", r"xmas|christmas|santa(?!nder)|rudolph|reindeer|grinch|snowman|rizzmas|圣诞", ""),
    ("quantum", "⚛️", "Quantum", r"quantum|量子|\bqubit", "The worry that quantum computers could one day crack crypto"),
    ("reserves", "🏛️", "Official-sounding funds", r"\breserve\b|federal|trust fund|treasury|\boil (?:exchange|fund)|sovereign wealth",
     "Named like a government or a big fund. Anyone can pick such a name"),
    ("claude", "🦀", "Claude and OpenClaw", r"claud(?!i)|clawd|(?<!white )\bclaw", "Named after AI assistants"),
    ("philosophers", "🧠", "Philosopher animals", r"nietzsch|schopenhau|kierkegaard|socrat|stoic|nihilis|existential", "Animals named after philosophers"),
    ("dung-beetle", "🪲", "Dung beetle", r"屎壳郎|粪|scarab|dung beetle", "\u5c4e\u58f3\u90ce is Chinese for dung beetle"),
    ("ordinals", "📜", "Bitcoin inscriptions and runes", r"\bordi|\brunes?x?\b|inscri|\bsats|satoshi|sathood", "Bitcoin crazes of 2023 and 2024, as new coins"),
    ("movies-games", "🎬", "Movies and games", r"\bgta\b|marvel|avengers|doomsday|roblox|minecraft|pokemon|pok\u00e9mon|fortnite", ""),
    ("moon-animals", "🌙", "Moon", r"\bmoon", ""),
    ("cats", "🐱", "Cats", r"\bcat(?!al|ast|eg|ch|er|ex|fish|h|io|tle)|(?<!\bdu)(?<!\bmus)cat(?:s|coin|wif\w*)?\b|猫|喵|meow|kitt(?:y|en)|\bneko\b|lolcat|mihao", ""),
    ("dogs", "🐶", "Dogs", r"(?<!under )\bdog(?!ma)|(?<!under)(?<!under )doge?\b|\binu\b|shib|puppy|kennel|狗|\bwif\b", ""),
    ("frogs", "🐸", "Pepe and frogs", r"pepe|pepi|\bfrog|\btoad|蛙", ""),
    ("monkeys", "🐒", "Monkeys", r"monke|\bape\b|\bapes\b|chimp|gorilla|macaque|猴|パンチ", ""),
    ("birds", "🐦", "Birds and penguins", r"penguin|\bbirds?\b|\bduck|\bowl\b|pigeon|鸟|鸡", ""),
    ("ai", "🤖", "AI", r"\bai\b|\w[a-z]AI\b|\bagents?\b|\bgpt|gpt\b|\bllm\b|\bagi\b|openai|artificial|neural|prompt|agenc\b", ""),
    ("bitcoin", "🟠", "Bitcoin", r"bitcoin|比特", ""),
    ("trump", "🇺🇸", "Trump and US politics", r"trump(?!et)|\bmaga\b|\bmelania|\bbiden|\bvance\b|republican|democrat|white house", ""),
    ("elon", "🚀", "Elon Musk", r"\belon\b|\bmusk\b|elonmusk|spacex|starship|\bgrok\b", ""),
    ("wojak", "😢", "Wojak and Soyjak", r"wojak|soyjak|chad\b|\bnpc\b", ""),
]
_STORY_RE = [(s, re.compile(s[3], re.I if s[0] != "ai" else 0)) for s in STORIES]
_AI_ANY_CASE = re.compile(r"\bai\b|\bagents?\b|gpt|\bllm\b|\bagi\b|openai|artificial|neural|prompt|agenc\b", re.I)

# Shares of companies, wrapped and dollar coins: not something a story is bought with
_NOT_A_BET = re.compile(r"tokenized|robinhood token|backpack securities|prestocks|xstock|common stock|\betf\b|\binc\.|\bcorp|wrapped|"
                        r"wormhole|stablecoin|bridged|\bperps lp\b|pegged", re.I)
_PLUMBING = re.compile(r".*USD.*|W?ETH|W?BNB|W?SOL|(?:W|cb|k|t|s)BTC|BTCB|DAI|EUR[A-Z]?|cb[A-Z]{2,5}", re.I)
_DULL = set("""the of and to in on at by for a an is it my we you your our me us this that no not with from out up be so or as was do go all
 coin coins token tokens crypto official fun meme memes memecoin pad labs lab protocol network finance defi dao swap chain world first new
 real just one two big little baby super mega ultra pro max mode time day life man boy girl guy official home app bot game games money cash
 sol solana eth ethereum base bsc bnb btc pump launch fund capital global digital solutions project foundation community inc ltd io com xyz
 org net""".split())
_DULL_CJK = set("的了是我你他她们不一人大小中国币天生有在这个上下来去要吗么和与年好老新多")
_CJK = re.compile(r"[\u3400-\u9fff]+")
_WORD = re.compile(r"[a-z\u00e0-\u024f]{3,}")
_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])")
_SLUR = re.compile(r"n[i1]gg?[aer]|nigd|\bjew|kike|fagg|hitler|\bnazi|retard|rape\b|lives matter", re.I)      # never repeated

_lock = threading.Lock()
_verdicts = TTLCache(2000)                   # pool -> why its trading looks staged, "" when it looks real
STAGED_S, REAL_S = 6 * 3600, 3600            # real ones are looked at again sooner
_last: tuple[float, NarrativeReport] | None = None
_usual: tuple[int, dict[str, float]] | None = None


# --------------------------------------------------------------------------- the hot coins

def is_real(pool: dict) -> bool:
    """False for pools nobody can sell into, bots trading with each other, and one wallet moving millions."""
    traded, liquid = num((pool.get("volume_usd") or {}).get("h24")) or 0, num(pool.get("reserve_in_usd")) or 0
    traders = num(((pool.get("transactions") or {}).get("h24") or {}).get("unique_traders")) or 0
    if liquid < MIN_LIQUIDITY or traded < MIN_POOL_USD or traders < MIN_TRADERS:
        return False
    each = traded / traders
    return 10 <= each <= 10_000 and not (each > 3_000 and traded > 3 * liquid)


def _questions() -> list[dict]:
    base = {"include": "base_token", "reserve_in_usd_min": MIN_LIQUIDITY, "h24_volume_usd_min": 10_000, "tx_count_min": 200,
            "tx_count_duration": "24h"}
    new = {"pool_created_hour_max": NEW_DAYS * 24}
    plan = [("h6_trending", {}, 10), ("h24_tx_count_desc", new, 12), ("h24_volume_usd_desc", new, 10),
            ("h24_tx_count_desc", {**new, "networks": "solana"}, 8), ("h24_price_change_percentage_desc", {"pool_created_hour_max": 8760}, 5)]
    return [{**base, **extra, "sort": sort, "page": p} for sort, extra, pages in plan for p in range(1, pages + 1)]


def _ask(params: dict) -> dict | None:
    """One missing page must not cost the whole report."""
    try:
        return cg.get("/onchain/pools/megafilter", params, retries=2)
    except cg.QuotaExceeded:
        raise
    except cg.CoinGeckoError as e:
        log.warning("narratives: %s", e)
        return None


def hot_coins() -> list[tuple[NarrativeCoin, dict]]:
    """Each coin with its main pool, most traded first."""
    with ThreadPoolExecutor(8, thread_name_prefix="hot") as many:
        pages = list(many.map(_ask, _questions()))
    if sum(p is None for p in pages) > 0.25 * len(pages):
        raise cg.DataUnavailable("CoinGecko isn't answering right now.")
    pools, tokens = {}, {}
    for page in filter(None, pages):
        known = {i["id"]: i.get("attributes") or {} for i in page.get("included") or []}
        for p in page.get("data") or []:
            rel = p.get("relationships") or {}
            tid = ((rel.get("base_token") or {}).get("data") or {}).get("id")
            network = ((rel.get("network") or {}).get("data") or {}).get("id") or p["id"].removesuffix(
                "_" + str((p.get("attributes") or {}).get("address")))
            if (t := known.get(tid)) and t.get("address"):
                tokens[tid] = {**t, "network": network}
                pools[p["id"]] = (tid, p.get("attributes") or {})
    per_coin: dict[str, list[dict]] = defaultdict(list)
    for tid, a in pools.values():
        if is_real(a):
            per_coin[tid].append(a)
    coins = [c for tid, ps in per_coin.items() if (c := _coin(tokens[tid], ps))]
    return sorted(coins, key=lambda c: -c[0].volume_24h_usd)


def _coin(token: dict, pools: list[dict]) -> tuple[NarrativeCoin, dict] | None:
    """None for what is not a bet on a story: shares, dollar coins, old coins that aren't moving."""
    symbol, name = token.get("symbol") or "", token.get("name") or ""
    if _PLUMBING.fullmatch(symbol) or _NOT_A_BET.search(name) or _SLUR.search(f"{symbol} {name}"):
        return None
    main = max(pools, key=lambda p: num(p.get("reserve_in_usd")) or 0)
    change = num((main.get("price_change_percentage") or {}).get("h24"))
    born = [t for p in pools if (t := parse_ts(p.get("pool_created_at")))]
    age = (now_utc() - min(born)).total_seconds() / 86400 if born else None
    if change is None or not (change >= RUNNING or (age is not None and age <= NEW_DAYS)):
        return None
    if token.get("coingecko_coin_id") and change < RUNNING:          # an old coin with a new pool
        return None
    ref = TokenRef(token["network"], token["address"], symbol, name, token.get("coingecko_coin_id"))
    return NarrativeCoin(ref, change, round(sum(num((p.get("volume_usd") or {}).get("h24")) or 0 for p in pools))), main


def _pool_data(network: str, pool: str, what: str, params: dict | None = None):
    try:
        return (cg.get(f"/onchain/networks/{network}/pools/{pool}/{what}", params, retries=2) or {}).get("data")
    except cg.QuotaExceeded:
        raise
    except cg.CoinGeckoError as e:
        log.warning("narratives: %s", e)
        return None


def _closer(coin: NarrativeCoin, pool: dict) -> str:
    """Why the trading looks staged, "" when it looks real or cannot be checked right now."""
    key = (coin.token.network, pool.get("address"))
    if (known := _verdicts.get(key, STAGED_S)) or (known := _verdicts.get(key, REAL_S)) is not None:
        return known
    trades = _pool_data(*key, "trades")
    why = staged.by_trades([t.get("attributes") or {} for t in trades or []])
    chart = None
    if not why:
        chart = _pool_data(*key, "ohlcv/minute", {"aggregate": 15, "limit": 96})
        why = staged.by_chart(((chart or {}).get("attributes") or {}).get("ohlcv_list") or [])
    if why or (trades is not None and chart is not None):
        _verdicts.put(key, why or "")
    return why or ""


# --------------------------------------------------------------------------- the stories

def _text(symbol: str | None, name: str | None) -> str:
    s, n = symbol or "", name or ""
    return f"{s} {n} {_CAMEL.sub(' ', n)}"


def stories_in(text: str) -> set[str]:
    found = {s[0] for s, rx in _STORY_RE if rx.search(text)}
    return found | ({"ai"} if _AI_ANY_CASE.search(text) else set())


def words_in(text: str) -> set[str]:
    words = {w for w in _WORD.findall(text.lower())} - _DULL
    for run in _CJK.findall(text):
        words |= {g for n in (2, 3) for i in range(len(run) - n + 1) if not set(g := run[i:i + n]) <= _DULL_CJK}
    return words


def _usual_shares() -> dict[str, float]:
    """How common each story and word is among all coins on CoinGecko, as a share."""
    global _usual
    coins = api.coins_list()
    if _usual is None or _usual[0] != id(coins):
        counts: dict[str, int] = defaultdict(int)
        for c in coins:
            text = _text(c.get("symbol"), c.get("name"))
            for key in stories_in(text) | {"w:" + w for w in words_in(text)}:
                counts[key] += 1
        _usual = (id(coins), {k: v / max(1, len(coins)) for k, v in counts.items()})
    return _usual[1]


def _key(c: NarrativeCoin) -> str:
    return (c.token.symbol or c.token.name or c.token.address).lower().strip("$")


def _theme(tid: str, emoji: str, name: str, why: str, coins: list[NarrativeCoin], hot: int, usual: float) -> Narrative | None:
    """`coins` most traded first. Copies of one coin count once."""
    first: dict[str, NarrativeCoin] = {}
    for c in coins:
        if c.change_24h_pct > CRASHED:
            first.setdefault(_key(c), c)
    if len(first) < MIN_COINS:
        return None
    times = (len({_key(c) for c in coins}) / hot) / max(usual, 1 / 20_000)
    return Narrative(id=tid, name=name, emoji=emoji, why=why, status="new" if times >= NEWS else "always",
                     times_usual=round(times, 1), coin_count=len(first), crashed=len({_key(c) for c in coins} - set(first)),
                     coins_up=sum(c.change_24h_pct > 0 for c in first.values()),
                     volume_24h_usd=sum(c.volume_24h_usd for c in first.values()), coins=list(first.values()))


def _weight(t: Narrative) -> float:
    """Money in the story. One coin counts for at most as much as all the others together."""
    biggest = t.coins[0].volume_24h_usd
    return min(t.volume_24h_usd, 2 * (t.volume_24h_usd - biggest))


def group(coins: list[NarrativeCoin], usual: dict[str, float]) -> list[Narrative]:
    hot = max(1, len({_key(c) for c in coins}))
    members: dict[str, list[NarrativeCoin]] = defaultdict(list)
    by_word: dict[str, list[NarrativeCoin]] = defaultdict(list)
    for c in coins:
        text = _text(c.token.symbol, c.token.name)
        for s in stories_in(text):
            members[s].append(c)
        for w in words_in(text):
            by_word[w].append(c)
    found = [t for s in STORIES if (t := _theme(s[0], s[1], s[2], s[4], members[s[0]], hot, usual.get(s[0], 0)))]
    taken = [{_key(c) for c in t.coins} for t in found]
    for w, cs in sorted(by_word.items(), key=lambda x: (-len({_key(c) for c in x[1]}), -len(x[0]))):
        mine = {_key(c) for c in cs}
        if len(mine) < MIN_COINS or any(len(mine & t) >= 0.5 * len(mine) for t in taken):
            continue
        if (t := _theme("word-" + w, "🏷", f"\u201c{w}\u201d coins", "", cs, hot, usual.get("w:" + w, 0))) and t.times_usual >= WORD_NEWS:
            found.append(t)
            taken.append(mine)
    return sorted(found, key=lambda t: (t.status != "new", -_weight(t)))


def without_staged(hot: list[tuple[NarrativeCoin, dict]], usual: dict[str, float]) -> tuple[list[Narrative], int]:
    """The stories without the coins whose trading is acted out, and how many coins were left out. Only coins that would be shown are looked at
    closely; when one is out, a copy of it may take its place, so it goes round until every coin shown has been checked."""
    mine = {id(c): p for c, p in hot}
    first = [(c, why) for c, p in hot if c.change_24h_pct > CRASHED and (why := staged.by_numbers(p))]     # crashed ones are only counted
    fake = [c for c, why in first if why not in (staged.TOO_NEW, staged.STOPPED_WHY)]
    out, checked = {id(c) for c, _ in first}, set()
    with ThreadPoolExecutor(8, thread_name_prefix="staged") as many:
        while True:
            themes = group([c for c, _ in hot if id(c) not in out], usual)
            todo = list({id(c): c for t in themes for c in t.coins if id(c) not in checked}.values())
            if not todo:
                break
            checked |= {id(c) for c in todo}
            for c, why in zip(todo, many.map(lambda c: _closer(c, mine[id(c)]), todo)):
                if why:
                    fake.append(c)
                    out.add(id(c))
    names: dict[str, set[str]] = defaultdict(set)
    for c in fake:
        text = _text(c.token.symbol, c.token.name)
        for key in stories_in(text) | {"word-" + w for w in words_in(text)}:
            names[key].add(_key(c))
    for t in themes:
        t.staged = len(names[t.id] - {_key(c) for c in t.coins})
    return themes, len(out)


def copies(coins: list[NarrativeCoin]) -> dict[str, int]:
    """Names that several different coins use right now: buying the wrong one is easy."""
    seen: dict[str, set[str]] = defaultdict(set)
    shown: dict[str, str] = {}
    for c in coins:
        seen[_key(c)].add(c.token.address)
        shown.setdefault(_key(c), c.token.symbol or _key(c))
    many = sorted(((len(v), k) for k, v in seen.items() if len(v) >= MIN_COPIES), reverse=True)
    return {shown[k]: n for n, k in many}


# --------------------------------------------------------------------------- what others call

def look() -> NarrativeReport:
    """Shared for FRESH_S: one person fetches, the others wait."""
    global _last
    with _lock:
        if _last and time.time() - _last[0] < FRESH_S:
            return _last[1]
        try:
            hot = hot_coins()
            themes, left_out = without_staged(hot, _usual_shares())
            report = NarrativeReport(themes=themes, coins_looked_at=len(hot), copied=copies([c for c, _ in hot]), left_out=left_out,
                                     source=Source("GeckoTerminal", "https://www.geckoterminal.com/"))
        except (cg.DataUnavailable, cg.CoinGeckoError):
            if _last and time.time() - _last[0] < STALE_S:            # it says how old it is
                return _last[1]
            raise
        _last = (time.time(), report)
        return report


def find(report: NarrativeReport, words: str) -> Narrative | None:
    """"cats", "goat", "year of the goat", "quantum coins"."""
    norm = lambda s: {w.rstrip("s") for w in re.findall(r"\w+", s.lower())} - {"coin", "meme", "token", "the", "and", "of"}  # noqa: E731
    want = norm(words)
    if not want:
        return None
    fits = [n for n in report.themes if want <= norm(f"{n.name} {n.id.replace('-', ' ')}")]
    if fits:
        return min(fits, key=lambda n: len(n.name))
    ids = stories_in(words)
    return next((n for n in report.themes if n.id in ids), None)
