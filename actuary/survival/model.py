"""Pure functions shared by the fit script and the live classifier:
daily series from GeckoTerminal OHLCV, the death rule, and launch-trait buckets.

Death rule (tuned on the 2026 Solana cohort, see FINDINGS.md):
  A "dead day" is a UTC day with traded volume < DEAD_VOLUME_USD (missing
  candles count as $0), or whose close is <= (1 - RUG_DRAWDOWN) of the peak
  close (peak taken only over days with real volume, so dust trades can't fake
  a peak). A token DIES on the first day of a run of >= DEAD_RUN_DAYS
  consecutive dead days. A token that never had a single live day dies on its
  launch day (lifespan 0). A token whose dead run is still shorter than
  DEAD_RUN_DAYS at the end of the data, or that is alive on the last observed
  day, is right-censored at its last live day.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

DEAD_VOLUME_USD = 1000.0
RUG_DRAWDOWN = 0.99
DEAD_RUN_DAYS = 7
EARLY_DAYS = 3          # launch traits use the launch day + the next 2 UTC days

VOL_EDGES = [(1e3, "<$1k"), (1e4, "$1k-10k"), (1e5, "$10k-100k"), (1e6, "$100k-1M"), (float("inf"), ">$1M")]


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
              drawdown: float = RUG_DRAWDOWN) -> list[bool]:
    """Per-day dead flag. Days < `alive_until` are forced alive (e.g. pump.fun
    bonding-curve phase before graduation, whose volume is in another pool)."""
    peak = 0.0
    out = []
    for i, (v, c) in enumerate(zip(s.vol, s.close)):
        if i < alive_until:
            out.append(False)
            continue
        if v >= dead_volume and c:
            peak = max(peak, c)
        rugged = bool(peak and c is not None and c <= (1 - drawdown) * peak)
        out.append(v < dead_volume or rugged)
    return out


def lifetime(dead: list[bool], run_days: int = DEAD_RUN_DAYS, complete_days: int | None = None
             ) -> tuple[int, bool]:
    """(duration_days, died). `complete_days` = number of fully observed days
    (today's partial candle can prove life but not death)."""
    n = len(dead) if complete_days is None else complete_days
    if not any(not d for d in dead):
        # never had a live day: dead at launch if we've watched long enough
        return (0, True) if n >= run_days else (0, False)
    run = 0
    last_alive = 0
    for i, d in enumerate(dead[:n]):
        if d:
            run += 1
            if run >= run_days:
                return i - run_days + 1, True
        else:
            run = 0
            last_alive = i
    for i in range(n, len(dead)):
        if not dead[i]:
            last_alive = i
    return last_alive, False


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


def revived_after_death(dead: list[bool], death_day: int, run_days: int = DEAD_RUN_DAYS) -> bool:
    """True if the token had another run of >= 3 live days after its death."""
    live = 0
    for d in dead[death_day + run_days:]:
        live = 0 if d else live + 1
        if live >= 3:
            return True
    return False


# ---------------- launch traits ----------------

def vol_bucket(v: float) -> str:
    for edge, label in VOL_EDGES:
        if v < edge:
            return label
    return VOL_EDGES[-1][1]


def price_bucket(s: Daily, days: int = EARLY_DAYS) -> str:
    closes = [c for c, v in zip(s.close[:days], s.vol[:days]) if c and v > 0]
    if len(closes) < 2:
        return "one-day"
    r = closes[-1] / closes[0]
    if r >= 2:
        return "pumped 2x+"
    if r <= 0.5:
        return "halved"
    return "flat"


def venue(dex: str | None, has_launchpad: bool = False, graduated_early: bool = False) -> str:
    """Launch venue known by day 3: launchpad (bonding-curve) launches split by
    whether they graduated within 3 days, else the DEX of the first pool."""
    if has_launchpad:
        return "launchpad, graduated in 3d" if graduated_early else "launchpad, not graduated in 3d"
    d = (dex or "").lower()
    if d.startswith("pump"):
        return "PumpSwap pool"
    if d.startswith("raydium"):
        return "Raydium pool"
    if d.startswith("meteora"):
        return "Meteora pool"
    return "other DEX pool"


def early_features(s: Daily, dex: str | None, launchpad: dict | None, born: datetime,
                   series_is_post_migration: bool = False) -> dict:
    """`series_is_post_migration`: `s` is the graduated token's destination pool, so the
    bonding-curve days are missing from it. If graduation came after day 3 the
    first-3-day volume/price are unknown (None) and the token skips those buckets."""
    lp = launchpad or {}
    graduated_at = parse_ts(lp.get("completed_at")) if lp.get("completed") else None
    grad_early = bool(graduated_at and graduated_at - born <= timedelta(days=EARLY_DAYS))
    unknown = series_is_post_migration and graduated_at is not None and not grad_early
    v3 = None if unknown else sum(s.vol[:EARLY_DAYS])
    return {
        "vol3": v3,
        "vol_bucket": None if unknown else vol_bucket(v3),
        "price_bucket": None if unknown else price_bucket(s),
        "venue": venue(dex, bool(launchpad), grad_early),
        "graduated_early": grad_early,
    }


# ---------------- listed-coin landmarks ----------------

LANDMARKS = (90, 365, 730)


def mcap_at(chart: dict | None, age_days: int) -> float | None:
    """CoinGecko market cap on the day the coin was `age_days` old (from its first
    market_chart point); None if unknown (0 = no circulating supply data)."""
    caps = (chart or {}).get("market_caps") or []
    prices = (chart or {}).get("prices") or []
    if not caps or not prices:
        return None
    target = prices[0][0] + age_days * 86400000
    best = min(caps, key=lambda r: abs(r[0] - target))
    if abs(best[0] - target) > 3 * 86400000 or not best[1]:
        return None
    return float(best[1])


HZ_HORIZONS = (7, 14, 30, 60, 90, 180, 365)


def mcap_bucket(m: float | None) -> str | None:
    if not m:
        return None
    return "<$1M" if m < 1e6 else "$1M-10M" if m < 1e7 else "$10M-100M" if m < 1e8 else "$100M+"


def age_band(age_days: float) -> str:
    return "<1y" if age_days < 365 else "1-2y" if age_days < 730 else "2y+"


def hazard_keys(age_days: float, mcap: float | None) -> list[str]:
    """Pooled coin-month hazard cells for a listed coin, most specific first."""
    b, a = mcap_bucket(mcap), age_band(age_days)
    keys = [f"hz:mcap={b}|age={a}", f"hz:mcap={b}"] if b else []
    return keys + [f"hz:age={a}"]


def mcap_keys(age_days: float, chart: dict | None) -> list[str]:
    """Landmark cohort keys for a listed coin alive at `age_days`, most specific first:
    the latest landmark it has passed, bucketed by its market cap on that day."""
    keys = []
    for L in sorted((x for x in LANDMARKS if x <= age_days), reverse=True):
        m = mcap_at(chart, L)
        if m is None:
            continue
        if m >= 1e8:
            keys.append(f"mcap@{L}d>=100M")
        keys.append(f"mcap@{L}d>=10M" if m >= 1e7 else f"mcap@{L}d<10M")
    return keys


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
        "top10_bucket": None if top10 is None else ("top-10 hold >50%" if top10 > 50 else "top-10 hold <=50%"),
        "has_socials": bool(socials),
        "honeypot": a.get("is_honeypot") == "yes",
        "gt_score": a.get("gt_score"),
    }
