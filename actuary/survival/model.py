"""Pure functions shared by the fit script and the live classifier.

Words used everywhere:
  dead day   a UTC day with traded volume < DEAD_VOLUME_USD, or whose close is
             <= (1 - RUG_DRAWDOWN) of the peak close (peak only counts days with real
             volume, so dust trades can't fake it). On-chain, a missing candle means no
             trades. In CoinGecko charts a missing day *between* two known days is a data
             gap, not a death.
  dead now   the last DEAD_RUN_DAYS complete days are all dead days. Only the recent past
             counts: a coin that was quiet years ago and trades today is alive.
  check-in   a past token looked at on one day when it was not dead, described by what
             could be seen that day (size, volume, fall from peak; age for launches).
  dies in N  a run of DEAD_RUN_DAYS+ dead days begins within N days (or is already under
             way that day). Coins that come back later still count: the holder was stuck.
  halves in N  some daily close within N days is <= half the check-in price, or it dies.

  worth after N  what $1 at the check-in price had become N days later. A token whose liquidity is gone
               and that nobody really trades any more is worth 0 from its last real trade on: pulled pools
               keep printing dust trades at absurd prices.
  doubled in N  some day within N days closed at 2x the check-in price or more, on real volume.

Live odds = how often past check-ins in the same cell died or halved, and their median worth.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timezone

DEAD_VOLUME_USD = 1000.0
RUG_DRAWDOWN = 0.99
DEAD_RUN_DAYS = 7
REAL_TRADE_USD = 50.0      # a day with less traded is dust: its price means nothing
EMPTY_POOL_USD = 1000.0
MONEY_DAYS = {"solana": (1, 7, 30), "listed": (7, 30, 90)}



def parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


@dataclass
class Daily:
    start: date                     # launch day (UTC)
    vol: list[float]                # one entry per day from launch to `last`
    close: list[float | None]       # None when no candle


def daily_series(ohlcv_list: list, born: datetime, today: date | None = None) -> Daily:
    """GeckoTerminal `ohlcv_list` rows are [ts, o, h, l, c, v] newest first, days
    without trades are omitted."""
    today = today or datetime.now(timezone.utc).date()
    start = born.date()
    n = (today - start).days + 1
    vol = [0.0] * max(n, 1)
    close: list[float | None] = [None] * max(n, 1)
    for row in ohlcv_list or []:
        d = datetime.fromtimestamp(row[0], timezone.utc).date()
        i = (d - start).days
        if 0 <= i < len(vol):
            vol[i] += float(row[5] or 0)
            close[i] = float(row[4]) if row[4] is not None else close[i]
    return Daily(start, vol, close)


def dead_days(s: Daily, alive_until: int = -1, dead_volume: float = DEAD_VOLUME_USD,
              drawdown: float = RUG_DRAWDOWN, gaps_unknown: bool = False) -> list[bool]:
    """Per-day dead flag. Days < `alive_until` are forced alive (e.g. pump.fun
    bonding-curve phase before graduation, whose volume is in another pool).
    `gaps_unknown`: a day without a price before the last priced day is missing data, not dead."""
    peak = 0.0
    out = []
    last_priced = max((i for i, c in enumerate(s.close) if c is not None), default=-1)
    for i, (v, c) in enumerate(zip(s.vol, s.close)):
        if i < alive_until or (gaps_unknown and c is None and i < last_priced):
            out.append(False)
            continue
        if v >= dead_volume and c:
            peak = max(peak, c)
        rugged = bool(peak and c is not None and c <= (1 - drawdown) * peak)
        out.append(v < dead_volume or rugged)
    return out


def dead_now(dead: list[bool], complete_days: int, run_days: int = DEAD_RUN_DAYS) -> bool:
    """True when the last `run_days` complete days are all dead. Today's partial day
    (index >= complete_days) can prove life but not death."""
    n = min(complete_days, len(dead))
    return n >= run_days and all(dead[n - run_days:n]) and all(dead[n:])


def run_starts(dead: list[bool], complete_days: int, run_days: int = DEAD_RUN_DAYS) -> list[bool]:
    """starts[i]: days i .. i+run_days-1 are all complete and dead."""
    n, streak = min(complete_days, len(dead)), 0
    out = [False] * n
    for i in range(n - 1, -1, -1):
        streak = streak + 1 if dead[i] else 0
        out[i] = streak >= run_days
    return out


def outcome(close: list[float | None], starts: list[bool], day: int, horizon: int,
            price: float) -> tuple[bool, bool] | None:
    """(died, halved_or_died) within `horizon` days of a check-in on `day`, or None when the
    data does not reach far enough to know. Unfinished windows are dropped whatever happened
    in them so far: keeping only the ones that already died would overstate death."""
    if day + horizon + DEAD_RUN_DAYS > len(starts):
        return None
    died = any(starts[max(0, day - DEAD_RUN_DAYS + 2):day + horizon + 1])
    low = min((c for c in close[day + 1:day + horizon + 1] if c), default=price)
    return died, died or low <= 0.5 * price


@dataclass
class Worth:
    """What a series was really worth: priced days with real trading, and whether it could still be sold."""
    days: list[int]
    last_sale: int | None = None        # no buyer left after this day; None = it can still be sold

    @classmethod
    def of(cls, s: Daily, gone: bool) -> "Worth":
        days = [i for i, (c, v) in enumerate(zip(s.close, s.vol)) if c and v >= REAL_TRADE_USD]
        return cls(days, (days[-1] if days else 0) if gone else None)

    def after(self, s: Daily, day: int, horizon: int, price: float) -> tuple[float, bool]:
        """(worth of $1, doubled on the way) `horizon` days after paying `price` on `day`."""
        seen = [i for i in self.days if day < i <= day + horizon]
        doubled = any(s.close[i] >= 2 * price and s.vol[i] >= DEAD_VOLUME_USD for i in seen)
        if self.last_sale is not None and self.last_sale <= day + horizon:
            return 0.0, doubled
        return (s.close[seen[-1]] / price if seen else 1.0), doubled


def is_pegged(closes: list[float | None], min_days: int = 14) -> bool:
    """Price moved less than 10% over the last 90 days: a stablecoin, a fund share, or a
    pool nobody trades. Survival odds learned from free-floating tokens don't apply."""
    xs = [c for c in closes[-90:] if c]
    return len(xs) >= min_days and max(xs) / min(xs) < 1.10


def collapse(s: Daily, complete_days: int) -> tuple[float, float] | None:
    """(drawdown from peak, median daily volume of the last DEAD_RUN_DAYS complete days) when a
    token is down RUG_DRAWDOWN+ but still trades on most of those days; else None."""
    vols = sorted(s.vol[max(0, complete_days - DEAD_RUN_DAYS):complete_days])
    priced = [c for c in s.close if c]
    peak = max((c for c, v in zip(s.close, s.vol) if c and v >= DEAD_VOLUME_USD), default=0.0)
    if not vols or not priced or not peak:
        return None
    drawdown, median_vol = 1 - priced[-1] / peak, vols[len(vols) // 2]
    return (drawdown, median_vol) if drawdown >= RUG_DRAWDOWN and median_vol >= DEAD_VOLUME_USD else None


# ---------------- cells ----------------
# A cell is a group of check-ins that looked alike. Keys go from most to least specific;
# the live lookup takes the first one with enough past tokens.

HORIZONS = (7, 30, 90, 180, 365)
LAUNCH_AGES = (1, 2, 3, 5, 7, 10, 14, 21, 30, 45, 60, 75, 90, 120, 150, 200)


def _bucket(x: float, edges: list[tuple[float, str]]) -> str:
    return next(label for edge, label in edges if x < edge)


INF = float("inf")
VOL_BUCKETS = [(1e3, "<$1k"), (1e4, "$1k-10k"), (1e5, "$10k-100k"), (1e6, "$100k-1M"), (INF, "$1M+")]
LAUNCH_VOL_BUCKETS = VOL_BUCKETS[:3] + [(INF, "$100k+")]
CAP_BUCKETS = [(1e6, "<$1M"), (1e7, "$1M-10M"), (1e8, "$10M-100M"), (1e9, "$100M-1B"), (INF, "$1B+")]
FALL_BUCKETS = [(0.95, "<95%"), (0.98, "95-98%"), (INF, "98%+")]
AGE_BANDS = [(3, "1-2 days"), (7, "3-6 days"), (14, "7-13 days"), (30, "14-29 days"),
             (60, "30-59 days"), (INF, "60+ days")]


def listed_keys(mcap: float | None, volume: float, fall: float) -> list[str]:
    """mcap in USD (None/0 = unknown), median daily volume of the last 7 days, fall from peak 0-1."""
    m = _bucket(mcap, CAP_BUCKETS) if mcap and mcap > 0 else "unknown"
    v, f = _bucket(volume, VOL_BUCKETS), _bucket(fall, FALL_BUCKETS)
    by_cap, by_fall = f"cap={m}|vol={v}", f"vol={v}|fall={f}"
    # this close to the 99% rule, how far it has fallen says more than how big it still is
    middle = [by_fall, by_cap] if f == "98%+" else [by_cap, by_fall]
    return [f"cap={m}|vol={v}|fall={f}", *middle, f"vol={v}"]


def launch_keys(age_days: int, volume: float) -> list[str]:
    """Age in days and one day's volume: the check-in day itself, the last 24 hours for a live token.
    (The best of the last few days would mix in tokens that were already abandoned.)"""
    a, v = _bucket(age_days, AGE_BANDS), _bucket(volume, LAUNCH_VOL_BUCKETS)
    return [f"age={a}|vol={v}"]


def cell_label(key: str, launch: bool) -> str:
    """Plain words for a cell key."""
    d = dict(x.split("=", 1) for x in key.split("|"))
    v = d["vol"].replace("<$1k", "under $1k").replace("+", " or more")
    if launch:
        return f"Solana launches aged {d['age']} with {v} of daily volume"
    out = "CoinGecko-listed coins"
    if d.get("cap") and d["cap"] != "unknown":
        out += f" worth {d['cap'].replace('<', 'under ').replace('+', ' or more')}"
    out += f" trading {v} a day"
    if d.get("fall"):
        out += {"<95%": ", less than 95% below their peak", "95-98%": ", 95-98% below their peak",
                "98%+": ", 98%+ below their peak"}[d["fall"]]
    return out


MIN_TOKENS = 30        # different past tokens a cell needs before we quote odds from it


def pick_cell(cells: dict[str, dict], keys: list[str]) -> str | None:
    """First key whose 30-day figures rest on enough different tokens."""
    return next((k for k in keys if k in cells and cells[k]["tokens"].get("30", 0) >= MIN_TOKENS), None)


def cell_odds(cell: dict, what: str) -> dict[int, float]:
    """{7: p, 30: p, ...} for what = "died" or "halved", only horizons with enough tokens.
    One extra event and one extra non-event are added to every count, so a cell that has
    never seen a death still says "rare", not "impossible"."""
    out, floor = {}, 0.0
    for h in HORIZONS:
        if cell["tokens"].get(str(h), 0) >= MIN_TOKENS:
            floor = max(floor, (cell[what][str(h)] + 1) / (cell["n"][str(h)] + 2))
            out[h] = round(floor, 4)         # never lower than at a shorter horizon
    return out


def cell_money(cell: dict) -> dict[int, dict[str, float]]:
    """{7: {"typical": .59, "best_quarter": .9, "up": .17, "doubled": .13}, ...} per $1, horizons with enough tokens."""
    out, floor = {}, 0.0
    for h, m in sorted((cell.get("money") or {}).items(), key=lambda x: int(x[0])):
        if m["tokens"] >= MIN_TOKENS:
            floor = max(floor, (m["doubled"] + 1) / (m["n"] + 2))
            out[int(h)] = {"typical": m["median"], "best_quarter": m["q3"], "up": round((m["up"] + 1) / (m["n"] + 2), 4),
                           "doubled": round(floor, 4)}
    return out


def at_horizon(odds: dict[int, float], days: int) -> tuple[float, bool] | None:
    """(probability within `days`, extrapolated?) assuming a steady rate between the measured
    horizons and, past the last one, the rate of its final stretch."""
    pts = [(0, 0.0)] + [(h, -math.log(max(1e-9, 1 - p))) for h, p in sorted(odds.items())]
    if len(pts) < 2:
        return None
    i = next((j for j in range(1, len(pts)) if days <= pts[j][0]), len(pts) - 1)
    (x0, y0), (x1, y1) = pts[i - 1], pts[i]
    return round(1 - math.exp(-(y0 + (y1 - y0) * (days - x0) / (x1 - x0))), 4), days > pts[-1][0]


def is_honeypot(info_attrs: dict | None) -> bool | None:
    """True / False, or None when GeckoTerminal could not check ("unknown"). The API sends a
    JSON boolean; older responses used "yes"/"no"."""
    v = str((info_attrs or {}).get("is_honeypot")).lower()
    return {"true": True, "yes": True, "false": False, "no": False}.get(v)


def snapshot_flags(info_attrs: dict | None) -> dict:
    """Current-state flags from /tokens/{addr}/info. SNAPSHOTS: measured today,
    not at launch, so for dead tokens they describe the corpse."""
    a = info_attrs or {}
    top10 = None
    try:
        top10 = float(((a.get("holders") or {}).get("distribution_percentage") or {}).get("top_10"))
    except (TypeError, ValueError):
        pass
    socials = any([a.get("websites"), a.get("twitter_handle"), a.get("telegram_handle"),
                   a.get("discord_url")])
    return {
        "mint_live": a.get("mint_authority") == "yes",
        "freeze_live": a.get("freeze_authority") == "yes",
        "top10_pct": top10,
        "has_socials": bool(socials),
        "honeypot": is_honeypot(a),
        "gt_score": a.get("gt_score"),
    }
