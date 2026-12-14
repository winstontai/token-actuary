"""Shared data contracts between the parts of Token Actuary.

Every part (survival, dd, moves, watcher, interfaces) exchanges ONLY these types.
Changing a field here affects every other part: add optional fields with defaults,
never rename or remove one without coordinating.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Literal

from .text import one_line, token_text


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Source:
    """Where a number came from. `url` should be a public page a judge can click
    (coingecko.com / geckoterminal.com), or the API path if no page exists."""
    label: str
    url: str


@dataclass
class Fact:
    label: str          # "Top-10 holder share"
    value: str          # "62.4%"
    source: Source

    def __post_init__(self) -> None:      # pool names, websites and peers are written by strangers
        self.label, self.value = one_line(self.label, 200), one_line(self.value, 1000)


@dataclass
class TokenRef:
    network: str                      # GeckoTerminal network id, e.g. "solana"
    address: str                      # token contract / mint address
    symbol: str | None = None
    name: str | None = None
    coingecko_id: str | None = None   # set when the token is listed on CoinGecko

    def __post_init__(self) -> None:      # whoever made the token chose these words
        self.symbol, self.name = token_text(self.symbol, 20), token_text(self.name, 40)


@dataclass
class SurvivalOdds:
    token: TokenRef
    cohort_label: str                 # human description of the matched cohort
    cohort_size: int                  # how many historical tokens are in it
    alive_at: dict[int, float]        # {30: 0.21, 90: 0.09, 180: 0.04}  P(alive at day N from launch)
    median_lifespan_days: float | None
    age_days: float                   # this token's current age
    conditional_alive: dict[int, float]  # P(still alive N more days | alive today), e.g. {7: .8, 30: .4}
    hazard_flags: list[str] = field(default_factory=list)  # "mint authority live (halves odds)"
    sources: list[Source] = field(default_factory=list)
    is_stub: bool = False
    # Set when alive_at / median come from a different (broader) cohort than
    # cohort_label, which then only describes conditional_alive and the quote.
    curve_label: str | None = None
    curve_size: int | None = None
    # P(price halves, or the token dies, within N days), same cohort and horizons as
    # conditional_alive. This is the risk most holders care about: a coin can lose 90%
    # and still count as alive.
    drop_half: dict[int, float] = field(default_factory=dict)
    # What $1 in those past tokens was worth N days later, {7: {"typical": .32, "best_quarter": .8, "up": .13,
    # "doubled": .13}}: the middle result, what the best quarter kept at least, the share still above the
    # starting price then, and the share that closed a day at 2x or more on the way.
    money: dict[int, dict[str, float]] = field(default_factory=dict)
    # "alive"      odds are given
    # "dead"       under $1,000 a day for 7+ straight days, right now
    # "collapsed"  99%+ below its peak but still trading (a past loss, not a forecast)
    # "pegged"     price barely moves (stablecoin or similar): odds would not apply
    # "unknown"    nothing comparable to judge it by
    # Only "alive" has conditional_alive, drop_half and an insurance quote.
    status: str = "alive"

    @property
    def collapsed(self) -> bool:
        return self.status == "collapsed"


@dataclass
class AfterDoubling:
    """What past tokens did after they doubled, per $1 put in before (so $2 at that moment)."""
    typical: dict[int, float]         # {7: .99, 30: .42}  median worth N days later
    lost_profit: float                # share worth no more than at the start 30 days later
    tokens: int                       # how many different past tokens that rests on


@dataclass
class InsuranceQuote:
    token: TokenRef
    coverage_usd: float
    days: int
    death_prob: float                 # P(token dies within `days`)
    premium_usd: float
    explanation: str
    is_stub: bool = False
    drop_half_prob: float | None = None   # P(price halves, or the token dies, within `days`)

    @property
    def available(self) -> bool:
        """False when the model refused to price it: death_prob/premium are then placeholders."""
        return not self.explanation.startswith("NO QUOTE")

    @property
    def refusal(self) -> str:
        """Why there is no quote (only meaningful when not available)."""
        return self.explanation.removeprefix("NO QUOTE: ")


@dataclass
class Lore:
    """Why a token was made. Written by strangers or summed up by Claude, so never a fact about its risk."""
    text: str                         # a sentence or two
    full: str                         # the longer original, "" when `text` is all of it
    by: Literal["AI", "CoinGecko", "maker", "post", "none"]
    sources: list[Source] = field(default_factory=list)


@dataclass
class Trend:
    status: Literal["trending", "heating_up", "no"]
    text: str                         # "Trending: #6 on Solana this hour"
    detail: str
    sources: list[Source] = field(default_factory=list)


@dataclass
class DDMemo:
    token: TokenRef
    markdown: str                     # Telegram-ready memo; every figure links to a Source
    facts: list[Fact]
    survival: SurvivalOdds | None
    quote: InsuranceQuote | None
    generated_at: datetime = field(default_factory=now_utc)
    is_stub: bool = False
    incomplete: bool = False          # some data could not be loaded: "no red flags" is not an all-clear
    lore: Lore | None = None          # None: could not be looked up
    trend: Trend | None = None        # None: could not be looked up


@dataclass
class NarrativeCoin:
    token: TokenRef
    change_24h_pct: float
    volume_24h_usd: float             # only pools with real liquidity and traders


@dataclass
class Narrative:
    """A story several hot coins share. Coins with the same symbol count once."""
    id: str
    name: str                         # "Year of the Goat"
    emoji: str
    why: str                          # one line of background, "" when there is nothing to explain
    status: Literal["new", "always"]  # "always": as common as ever among coins (cats, dogs, AI)
    times_usual: float                # how much more common among hot coins than among all coins on CoinGecko
    coin_count: int
    coins_up: int                     # of coin_count, price up over 24 hours
    crashed: int                      # more of them, already down 90% or more in 24 hours
    volume_24h_usd: float
    coins: list[NarrativeCoin]        # most traded first
    staged: int = 0                   # more of them, left out because their trading looks acted out by bots

    def __post_init__(self) -> None:
        self.name = token_text(self.name, 40) or self.id


@dataclass
class NarrativeReport:
    themes: list[Narrative]           # new stories first, the one with most money on top
    coins_looked_at: int
    copied: dict[str, int]            # symbols used by several different hot coins -> how many
    source: Source
    generated_at: datetime = field(default_factory=now_utc)
    left_out: int = 0                 # of coins_looked_at, not in any story: too new, stopped or staged (staged.py)


@dataclass
class MoveEvent:
    token: TokenRef
    pct_change: float                 # +42.0 means +42%
    window: Literal["1h", "6h", "24h"]
    price_usd: float
    detected_at: datetime = field(default_factory=now_utc)


@dataclass
class MoveNote:
    event: MoveEvent
    markdown: str                     # Telegram-ready "why did it move" note
    drivers: list[Fact]               # category move, new pools, big trades, Coin Insights...
    survival_context: str | None      # what the survival model says after this move
    sources: list[Source] = field(default_factory=list)
    is_stub: bool = False


@dataclass
class Holding:
    token: TokenRef
    amount: float
    value_usd: float | None


@dataclass
class ExitWarning:
    """`reason` is the full explanation; `short` is the few words shown first."""
    token: TokenRef
    wallet: str
    severity: Literal["watch", "warn", "exit"]
    reason: str
    prob_dead_within: dict[int, float]   # {7: 0.81}
    sources: list[Source] = field(default_factory=list)
    is_stub: bool = False
    short: str = ""


def chance(p: float, fmt) -> str:
    """Format any probability without ever claiming certainty: "<1%" ... ">99%"."""
    return ">99%" if p >= 0.995 else "<1%" if p < 0.005 else fmt(p)


def survival_chance(p: float, fmt) -> str:
    """Format a survival probability; a finite cohort never justifies printing 100% or 0%."""
    return chance(p, fmt)


def to_dict(obj) -> dict:
    """JSON-friendly dict for MCP tool results and logs."""
    def conv(v):
        if isinstance(v, datetime):
            return v.isoformat()
        if isinstance(v, dict):
            return {str(k): conv(x) for k, x in v.items()}
        if isinstance(v, list):
            return [conv(x) for x in v]
        return v
    return conv(asdict(obj))
