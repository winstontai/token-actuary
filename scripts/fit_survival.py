"""Count how past tokens fared and write the tables the live model reads.

    python scripts/fit_survival.py

Inputs (from scripts/pull_*.py, cached under data/survival_raw/):
  manifest.jsonl + ohlcv/                  Solana launches (main pool, daily candles)
  listed/manifest.jsonl + listed/chart/    random CoinGecko-listed coins, full history
  listed/extra.jsonl                       more of the same, compact

Every past token is looked at on several days of its life ("check-ins", see model.py).
Each check-in lands in a cell by what was visible that day, and we record whether the
token died or halved within 7/30/90/180/365 days. Also runs the backtests in FINDINGS.md.
"""
from __future__ import annotations

import json
import sys
import zlib
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Callable, Iterator

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from actuary.survival import model as M  # noqa: E402
from actuary.survival.rawstore import RAW_DIR  # noqa: E402

OUT = Path(__file__).resolve().parent.parent / "actuary" / "survival"
RECENT_DAYS = 120          # launches older than this come from a thin, differently mixed sample
EPOCH = date(1970, 1, 1)


@dataclass
class Past:
    """One past token: its daily series and where its death runs start."""
    id: str
    s: M.Daily
    dead: list[bool]
    starts: list[bool]
    first: int = 0                     # first day with a usable price in this series
    caps: dict[int, float] | None = None
    worth: M.Worth | None = None

    @property
    def observed(self) -> int:
        return len(self.starts)        # complete days


def file_date(p: Path) -> date:
    return datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).date()


def lines(p: Path) -> Iterator[dict]:
    if p.exists():
        with open(p, encoding="utf-8") as f:
            for line in f:
                yield json.loads(line)


# ---------------- loading ----------------

def pool_reserves() -> dict[str, float]:
    """What was left in each pool when the launches were pulled. A token that moved to a new pool (a graduation) left an
    empty one behind, and the manifest used to hold the reserve of that old pool."""
    out = {}
    for p in (RAW_DIR / "multi").glob("*.json"):
        for x in json.loads(p.read_text(encoding="utf-8")).get("included", []):
            if x.get("type") == "pool":
                out[x["attributes"]["address"]] = float(x["attributes"].get("reserve_in_usd") or 0)
    return out


def load_launches() -> tuple[list[Past], dict[str, int]]:
    out, seen, reserves = [], set(), pool_reserves()
    dropped = {"older than its pool": 0, "no candles": 0, "flat price": 0}
    for r in lines(RAW_DIR / "manifest.jsonl"):
        p = RAW_DIR / "ohlcv" / f"{r.get('main_pool')}.json"
        if not r.get("ohlcv_ok") or not p.exists() or r["token"] in seen:
            continue
        seen.add(r["token"])
        if r.get("coingecko_coin_id"):
            lb = RAW_DIR / "listed_before" / f"{r['coingecko_coin_id']}.json"
            if lb.exists() and json.loads(lb.read_text(encoding="utf-8")).get("prices"):
                dropped["older than its pool"] += 1     # priced before this pool existed: not a launch
                continue
        fetched = file_date(p)
        s = M.daily_series(json.loads(p.read_text(encoding="utf-8"))["data"]["attributes"]["ohlcv_list"],
                           M.parse_ts(r["pool_created_at"]), today=fetched)
        traded = [c for c, v in zip(s.close, s.vol) if c and v >= M.DEAD_VOLUME_USD]
        if not any(s.close):
            dropped["no candles"] += 1
            continue
        if len(traded) >= 7 and max(traded) / min(traded) < 1.10:
            dropped["flat price"] += 1                  # fake "XMR"/"DOGE" pools pegged to USDC
            continue
        lp = r.get("launchpad") or {}
        grad = M.parse_ts(lp.get("completed_at")) if lp.get("completed") else None
        first = max(0, (grad.date() - s.start).days) if grad and r["main_pool"] != r["pool"] else 0
        dead = M.dead_days(s, first or -1)              # curve phase traded in the other pool
        gone = reserves.get(r["main_pool"], float(r.get("reserve_usd_now") or 0)) < M.EMPTY_POOL_USD
        out.append(Past(r["token"], s, dead, M.run_starts(dead, (fetched - s.start).days), first, worth=M.Worth.of(s, gone)))
    return out, dropped


def _listed(cid: str, rows: list[list], fetched: date) -> Past | None:
    """rows = [utc_day, price, volume, mcap]"""
    rows = sorted(r for r in rows if r[1])
    if not rows:
        return None
    born = datetime.combine(EPOCH + timedelta(days=rows[0][0]), datetime.min.time(), timezone.utc)
    s = M.daily_series([[r[0] * 86400, None, None, None, r[1], r[2]] for r in rows], born, today=fetched)
    dead = M.dead_days(s, gaps_unknown=True)
    return Past(cid, s, dead, M.run_starts(dead, (fetched - s.start).days),
                caps={r[0] - rows[0][0]: r[3] for r in rows if r[3] and r[3] > 0},
                worth=M.Worth.of(s, gone=not any(s.close[-M.DEAD_RUN_DAYS:])))       # CoinGecko stopped pricing it


def load_listed() -> list[Past]:
    out = {}
    for r in lines(RAW_DIR / "listed" / "manifest.jsonl"):
        p = RAW_DIR / "listed" / "chart" / f"{r['id']}.json"
        if p.exists():
            ch = json.loads(p.read_text(encoding="utf-8"))
            by = {k: {int(t // 86400000): v for t, v in ch.get(k) or []} for k in ("prices", "total_volumes", "market_caps")}
            out[r["id"]] = _listed(r["id"], [[d, px, by["total_volumes"].get(d) or 0, by["market_caps"].get(d)]
                                             for d, px in by["prices"].items()], file_date(p))
    for r in lines(RAW_DIR / "listed" / "extra.jsonl"):
        out[r["id"]] = _listed(r["id"], r["rows"], date.fromisoformat(r["fetched"]))
    return [x for x in out.values() if x]


# ---------------- check-ins ----------------

@dataclass
class Checkin:
    id: str
    when: date
    keys: list[str]
    results: dict[int, tuple[bool, bool]]      # horizon -> (died, halved or died)
    money: dict[int, tuple[float, bool]]       # horizon -> (worth of $1, doubled on the way)
    after: list[tuple[int, str, dict[int, float]]]  # once doubled: (day, group, horizon -> worth of the first $1)


def _results(t: Past, day: int, price: float) -> dict[int, tuple[bool, bool]]:
    return {h: r for h in M.HORIZONS if (r := M.outcome(t.s.close, t.starts, day, h, price))}


def _money(t: Past, day: int, price: float, days: tuple[int, ...]) -> dict[int, tuple[float, bool]]:
    return {h: t.worth.after(t.s, day, h, price) for h in days if day + h + M.DEAD_RUN_DAYS <= t.observed}


def _after_doubling(t: Past, day: int, price: float, group: Callable[[int], str]) -> list[tuple[int, str, dict[int, float]]]:
    """The first time it closed at 2x within 30 days, and what the original $1 was worth 7 and 30 days later."""
    i = next((i for i in range(day + 1, min(day + 31, t.observed)) if t.s.close[i] and t.s.close[i] >= 2 * price
              and t.s.vol[i] >= M.DEAD_VOLUME_USD), None)
    if i is None:
        return []
    top = t.s.close[i] / price
    return [(i, group(i), {h: t.worth.after(t.s, i, h, t.s.close[i])[0] * top for h in (7, 30)
                           if i + h + M.DEAD_RUN_DAYS <= t.observed})]


def _dead_on(t: Past, day: int) -> bool:
    return day >= M.DEAD_RUN_DAYS - 1 and all(t.dead[day - M.DEAD_RUN_DAYS + 1:day + 1])


def launch_checkins(t: Past) -> Iterator[Checkin]:
    for day in M.LAUNCH_AGES:
        if day >= t.observed or day < t.first or _dead_on(t, day) or all(t.dead[:day + 1]):
            continue
        price, volume = t.s.close[day], t.s.vol[day]
        if price and volume >= M.REAL_TRADE_USD:          # somebody could have bought it that day
            yield Checkin(t.id, t.s.start + timedelta(days=day), M.launch_keys(day, volume), _results(t, day, price),
                          _money(t, day, price, M.MONEY_DAYS["solana"]),
                          _after_doubling(t, day, price, lambda i: M.launch_keys(i, 0)[0].split("|")[0]))


def listed_checkins(t: Past) -> Iterator[Checkin]:
    peak, upto = 0.0, 0
    offset = 7 + zlib.crc32(t.id.encode()) % 30       # spread check-in days over the month
    for day in range(offset, t.observed, 30):
        for i in range(upto, day + 1):
            if t.s.close[i] and t.s.vol[i] >= M.DEAD_VOLUME_USD:
                peak = max(peak, t.s.close[i])
        upto = day + 1
        price = t.s.close[day]
        if not price or not peak or _dead_on(t, day) or M.is_pegged(t.s.close[:day + 1]):
            continue
        yield Checkin(t.id, t.s.start + timedelta(days=day),
                      M.listed_keys(t.caps.get(day), median(t.s.vol[day - 6:day + 1]), max(0.0, 1 - price / peak)),
                      _results(t, day, price), _money(t, day, price, M.MONEY_DAYS["listed"]),
                      _after_doubling(t, day, price, lambda i: M.listed_keys(t.caps.get(i), 0, 0)[0].split("|")[0]))


def count_after_doubling(checkins: list[Checkin]) -> dict[str, dict]:
    """Per group and for "all": what happened after a token doubled. Each token counts once, with its first doubling there."""
    seen: dict[tuple[str, int], tuple[str, dict[int, float]]] = {}
    for c in checkins:
        for day, group, worth in c.after:
            seen.setdefault((c.id, day), (group, worth))
    out = {}
    for g in ["all"] + sorted({g for g, _ in seen.values()}):
        rows = [(cid, w) for (cid, _), (grp, w) in sorted(seen.items()) if g in ("all", grp)]
        out[g] = {}
        for h in (7, 30):
            first: dict[str, float] = {}
            for cid, w in rows:
                if h in w:
                    first.setdefault(cid, w[h])
            xs = list(first.items())
            if xs:
                out[g][str(h)] = {"tokens": len({cid for cid, _ in xs}), "n": len(xs), "median": round(median(x for _, x in xs), 4),
                                  "lost_it_all": sum(x <= 1 for _, x in xs), "higher": sum(x > 2 for _, x in xs)}
    return out


def count_cells(checkins: list[Checkin], launch: bool) -> dict[str, dict]:
    cells: dict[str, dict] = {}
    ids: dict[tuple[str, int], set] = defaultdict(set)
    worth: dict[tuple[str, int], list[tuple[str, float, bool]]] = defaultdict(list)
    for c in checkins:
        for key in c.keys:
            for h, (value, doubled) in c.money.items():
                worth[(key, h)].append((c.id, value, doubled))
            cell = cells.setdefault(key, {"label": M.cell_label(key, launch), "tokens": {}, "n": {}, "died": {}, "halved": {}})
            for h, (died, halved) in c.results.items():
                ids[(key, h)].add(c.id)
                for name, add in (("n", 1), ("died", died), ("halved", halved)):
                    cell[name][str(h)] = cell[name].get(str(h), 0) + int(add)
    for (key, h), s in ids.items():
        cells[key]["tokens"][str(h)] = len(s)
    for (key, h), rows in worth.items():
        v = sorted(x[1] for x in rows)
        cells[key].setdefault("money", {})[str(h)] = {
            "tokens": len({x[0] for x in rows}), "n": len(v), "median": round(median(v), 4), "q3": round(v[int(0.75 * (len(v) - 1))], 4),
            "up": sum(x > 1 for x in v), "doubled": sum(x[2] for x in rows)}
    return cells


def curve(tokens: list[Past], label: str, days: list[int], until: int) -> dict:
    """Share of tokens alive (trading, not in a dead run) N days after launch, among those we
    could watch that long. Coins that went quiet and came back count as alive again."""
    def alive(day: int) -> tuple[float, int] | None:
        seen = [t for t in tokens if day + M.DEAD_RUN_DAYS <= t.observed]
        up = sum(not any(t.starts[max(0, day - M.DEAD_RUN_DAYS + 1):day + 1]) for t in seen)
        return (up / len(seen), len(seen)) if len(seen) >= 200 else None
    at = {d: a for d in days if (a := alive(d))}
    half = next((d for d in range(until) if (a := alive(d)) and a[0] < 0.5), None)
    return {"label": f"{label} (n={len(tokens):,})", "n": len(tokens), "median_days": half,
            "alive_at": {str(d): round(a[0], 4) for d, a in at.items()}, "n_at": {str(d): a[1] for d, a in at.items()}}


# ---------------- backtests ----------------

def backtest(checkins: list[Checkin], launch: bool, split: Callable[[Checkin], int | None], folds: int,
             horizon: int = 30) -> dict:
    """Predict check-ins from cells counted without their fold. split() gives the fold a
    check-in is tested in (None = only ever used for training)."""
    rows = []
    for f in range(folds):
        cells = count_cells([c for c in checkins if split(c) != f], launch)
        for c in checkins:
            if split(c) == f and horizon in c.results and (k := M.pick_cell(cells, c.keys)):
                rows.append((M.cell_odds(cells[k], "died")[horizon], M.cell_odds(cells[k], "halved")[horizon],
                             *c.results[horizon], c.id))
    def summary(sel: list) -> dict:
        n = len(sel)
        return {"n": n, "tokens": len({r[4] for r in sel}), "died_pred": round(sum(r[0] for r in sel) / n, 4),
                "died_seen": round(sum(r[2] for r in sel) / n, 4), "halved_pred": round(sum(r[1] for r in sel) / n, 4),
                "halved_seen": round(sum(r[3] for r in sel) / n, 4)}
    bands = [(0, .02), (.02, .05), (.05, .1), (.1, .2), (.2, .4), (.4, .6), (.6, .8), (.8, 1.01)]
    return {"all": summary(rows),
            "by_death": {f"{a:.0%}-{min(b, 1):.0%}": summary(s) for a, b in bands if len(s := [r for r in rows if a <= r[0] < b]) >= 50},
            "by_halving": {f"{a:.0%}-{min(b, 1):.0%}": summary(s) for a, b in bands if len(s := [r for r in rows if a <= r[1] < b]) >= 50}}


def backtest_money(checkins: list[Checkin], launch: bool, split: Callable[[Checkin], int | None], folds: int) -> dict:
    """The same test for the money lines. If "typical" is right, half of the unseen tokens end below it."""
    days = M.MONEY_DAYS["solana" if launch else "listed"]
    rows: dict[int, list] = defaultdict(list)
    for f in range(folds):
        cells = count_cells([c for c in checkins if split(c) != f], launch)
        for c in checkins:
            if split(c) == f and (k := M.pick_cell(cells, c.keys)):
                told = M.cell_money(cells[k])
                for h in days:
                    if h in c.money and h in told:
                        rows[h].append((told[h]["typical"], c.money[h][0], told[h]["doubled"], c.money[h][1], told[h]["up"]))
    return {str(h): {"n": len(r), "typical_pred": round(median(x[0] for x in r), 4), "typical_seen": round(median(x[1] for x in r), 4),
                     "below": round(sum(x[1] < x[0] for x in r) / len(r), 4), "above": round(sum(x[1] > x[0] for x in r) / len(r), 4),
                     "doubled_pred": round(sum(x[2] for x in r) / len(r), 4), "doubled_seen": round(sum(x[3] for x in r) / len(r), 4),
                     "up_pred": round(sum(x[4] for x in r) / len(r), 4), "up_seen": round(sum(x[1] > 1 for x in r) / len(r), 4)}
            for h, r in rows.items()}


def main() -> None:
    rule = (f"dead = {M.DEAD_RUN_DAYS}+ days in a row with under ${M.DEAD_VOLUME_USD:,.0f} of trading, "
            f"or the price {M.RUG_DRAWDOWN:.0%}+ below its peak")
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")

    launches, dropped = load_launches()
    newest = max(t.s.start for t in launches)
    recent = [t for t in launches if (newest - t.s.start).days <= RECENT_DAYS]
    checks = [c for t in launches for c in launch_checkins(t)]
    fold = lambda c: zlib.crc32(c.id.encode()) % 5  # noqa: E731
    launched = {t.id: t.s.start for t in launches}
    recent_from = newest - timedelta(days=RECENT_DAYS)
    sol = {"meta": {"generated_at": stamp, "rule": rule, "n_tokens": len(launches), "dropped": dropped,
                    "launch_range": [min(t.s.start for t in launches).isoformat(), newest.isoformat()],
                    "api_source": "coingecko-api:/onchain/pools/megafilter?networks=solana"},
           "curve": curve(recent, f"Solana launches of the last {RECENT_DAYS} days", [1, 3, 7, 14, 30, 60], 60),
           "cells": count_cells(checks, True), "after_doubling": count_after_doubling(checks),
           "backtest_money": {"new tokens": backtest_money(checks, True, fold, 5),
                              "newer launches": backtest_money(checks, True, lambda c: 0 if launched[c.id] >= recent_from else None, 1)},
           "backtest": {"new tokens": backtest(checks, True, fold, 5),
                        "newer launches": backtest(checks, True, lambda c: 0 if launched[c.id] >= recent_from else None, 1)}}

    coins = load_listed()
    checks = [c for t in coins for c in listed_checkins(t)]
    last = max(c.when for c in checks)
    cut = last - timedelta(days=365)
    # time split: train only on check-ins whose 30 days were over before the test year began
    old = [c for c in checks if c.when < cut - timedelta(days=37) or c.when >= cut]
    listed = {"meta": {"generated_at": stamp, "rule": rule, "n_tokens": len(coins), "n_checkins": len(checks),
                       "api_source": "coingecko-api:/coins/{id}/market_chart?days=max"},
              "curve": curve(coins, "random coins ever listed on CoinGecko", [7, 30, 90, 180, 365, 730, 1825], 1825),
              "cells": count_cells(checks, False), "after_doubling": count_after_doubling(checks),
              "backtest_money": {"new tokens": backtest_money(checks, False, fold, 5),
                                 "the last 12 months": backtest_money(old, False, lambda c: 0 if c.when >= cut else None, 1)},
              "backtest": {"new tokens": backtest(checks, False, fold, 5),
                           "the last 12 months": backtest(old, False, lambda c: 0 if c.when >= cut else None, 1)}}
    for name, t in (("solana", sol), ("listed", listed)):
        (OUT / "tables" / f"{name}.json").write_text(json.dumps(t, separators=(",", ":")), encoding="utf-8")
    write_findings(sol, listed)
    print((OUT / "FINDINGS.md").read_text(encoding="utf-8"))


# ---------------- report ----------------

def write_findings(sol: dict, listed: dict) -> None:
    L: list[str] = []
    w = L.append
    pc = lambda x: f"{x:.1%}"  # noqa: E731
    sc, lc = sol["curve"], listed["curve"]
    w("# Survival findings (generated by scripts/fit_survival.py)\n")
    w(f"Counted {sol['meta']['generated_at'][:10]} on **{sol['meta']['n_tokens']:,} Solana launches** and "
      f"**{listed['meta']['n_tokens']:,} randomly drawn CoinGecko-listed coins** (active and delisted).\n")
    w("## Headline\n")
    w(f"- Solana launches of the last {RECENT_DAYS} days: " + ", ".join(f"{pc(v)} still trading on day {d}" for d, v in sc["alive_at"].items()) + ".")
    w("- Coins listed on CoinGecko: " + ", ".join(f"{pc(v)} trading {d} days after listing" for d, v in lc["alive_at"].items()) + ".")
    w(f"\nRule: {listed['meta']['rule']}. Definitions are at the top of `model.py`.\n")
    for title, t in (("Solana launches", sol), ("Listed coins", listed)):
        w(f"## {title}: what happened next\n")
        w(f"Cells with fewer than {M.MIN_TOKENS} different tokens are not used live. \"Halved\" includes died.\n")
        w("| past tokens that looked like this | tokens | check-ins | died 7d | died 30d | died 90d | halved 7d | halved 30d | halved 90d |")
        w("|---|---|---|---|---|---|---|---|---|")
        for k, c in sorted(t["cells"].items()):
            if M.pick_cell(t["cells"], [k]):
                d, h = M.cell_odds(c, "died"), M.cell_odds(c, "halved")
                w(f"| {c['label']}{' (any or unknown size)' if 'cap=' not in k and t is listed else ' (size unknown)' if 'cap=unknown' in k else ''} "
                  f"| {c['tokens']['30']:,} | {c['n']['30']:,} | "
                  + " | ".join(pc(x[n]) if n in x else "n/a" for x in (d, h) for n in (7, 30, 90)) + " |")
        w("")
    usd = lambda x: "under $1" if 100 * x < 1 else f"${100 * x:,.0f}"  # noqa: E731
    for title, t, days in (("Solana launches", sol, M.MONEY_DAYS["solana"]), ("Listed coins", listed, M.MONEY_DAYS["listed"])):
        w(f"## {title}: what $100 became\n")
        w("Typical = the middle result (median). Doubled = closed a day at 2x or more on the way. Before fees and slippage.\n")
        w("| past tokens that looked like this | " + " | ".join(f"after {d}d" for d in days) + f" | still up after {days[-1]}d | doubled within {days[-1]}d |")
        w("|---|" + "---|" * (len(days) + 2))
        for k, c in sorted(t["cells"].items()):
            if M.pick_cell(t["cells"], [k]) and (m := M.cell_money(c)):
                end = m.get(days[-1])
                w(f"| {c['label']}{' (any or unknown size)' if 'cap=' not in k and t is listed else ' (size unknown)' if 'cap=unknown' in k else ''} | "
                  + " | ".join(usd(m[d]["typical"]) if d in m else "n/a" for d in days)
                  + (f" | {pc(end['up'])} | {pc(end['doubled'])} |" if end else " | n/a | n/a |"))
        if t is sol:
            w("\nWhy a row can say both \"99% died\" above and \"$90\" here: died means nearly nobody trades it any more. If its "
              f"pool still holds money (${M.EMPTY_POOL_USD:,.0f} or more), the price stays where the last trade left it and a small "
              "sale still goes through, so it isn't counted as $0. The bot adds a warning to such answers.")
        w(f"\nAfter doubling, what the first $100 (now $200 or more) became:\n")
        w("| group | tokens | 7 days later | 30 days later | all the profit gone after 30 days |\n|---|---|---|---|---|")
        for g, a in t["after_doubling"].items():
            if "30" in a and a["30"]["tokens"] >= M.MIN_TOKENS:
                w(f"| {g} | {a['30']['tokens']:,} | {usd(a['7']['median'])} | {usd(a['30']['median'])} | {pc(a['30']['lost_it_all'] / a['30']['n'])} |")
        w("")
    w("## Backtest: what $100 became, predicted against what happened\n")
    w("For tokens the tables had not seen. \"Ended lower\" should be near half: that is what typical means.\n")
    w("| test | days | check-ins | typical, predicted | typical, seen | ended lower than predicted | doubled, predicted | doubled, seen |")
    w("|---|---|---|---|---|---|---|---|")
    for title, t in (("Solana launches", sol), ("Listed coins", listed)):
        for name, b in t["backtest_money"].items():
            for d, a in b.items():
                w(f"| {title}: {name} | {d} | {a['n']:,} | {usd(a['typical_pred'])} | {usd(a['typical_seen'])} | {pc(a['below'])} | {pc(a['doubled_pred'])} | {pc(a['doubled_seen'])} |")
    w("")
    w("## Backtest: predicted against what happened\n")
    w("30-day odds for tokens the model had not seen. \"New tokens\": tested on a fifth of the tokens at a time, "
      "learning from the rest. The second test learns only from the past and is judged on later data.\n")
    w("| test | check-ins | tokens | died, predicted | died, seen | halved, predicted | halved, seen |")
    w("|---|---|---|---|---|---|---|")
    for title, t in (("Solana launches", sol), ("Listed coins", listed)):
        for name, b in t["backtest"].items():
            a = b["all"]
            w(f"| {title}: {name} | {a['n']:,} | {a['tokens']:,} | {pc(a['died_pred'])} | {pc(a['died_seen'])} | {pc(a['halved_pred'])} | {pc(a['halved_seen'])} |")
    for what, name in (("by_death", "died"), ("by_halving", "halved")):
        w(f"\nBy predicted 30-day chance ({name}), second test of each kind:\n")
        w("| group | predicted band | check-ins | predicted | seen |\n|---|---|---|---|---|")
        for title, t in (("Solana launches", sol), ("Listed coins", listed)):
            for band, a in list(t["backtest"].values())[1][what].items():
                w(f"| {title} | {band} | {a['n']:,} | {pc(a[name + '_pred'])} | {pc(a[name + '_seen'])} |")
    w("\n## Limits\n")
    w("- Check-ins of one coin overlap, so counts overstate precision. The number of different tokens is the honest size.")
    w(f"- Launch data before the last {RECENT_DAYS} days comes from a thinner sample with a different mix of venues "
      "(few unfinished pump.fun curves, many one-day PumpSwap pools). Cells compare tokens of the same age and volume, "
      "which removes most of that difference; the curve uses recent launches only.")
    w("- Launch volume is the main pool's, not every venue's. Wash trading looks like real volume.")
    w(f"- Dropped launches: " + ", ".join(f"{v} {k}" for k, v in sol["meta"]["dropped"].items())
      + ". Stablecoins and other pegged prices are left out of the listed check-ins.")
    w(f"- Launches are compared on one day's volume, and only on days with at least ${M.REAL_TRADE_USD:,.0f} of trading. A launch whose "
      f"pool is nearly empty today (under ${M.EMPTY_POOL_USD:,.0f}) counts as worth nothing after its last real trade; we can't see "
      "the exact day the pool was emptied. A small sale into a thin pool would get less than the price shown.")
    w("- \"Halved\" uses daily closes, so a dip that recovers within the day is not counted.")
    (OUT / "FINDINGS.md").write_text("\n".join(L) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
