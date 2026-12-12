"""Fit Kaplan-Meier survival tables from the raw pulls and write compact JSON to
actuary/survival/tables/.

    python scripts/fit_survival.py              # fit + write tables
    python scripts/fit_survival.py --sensitivity  # also print death-rule sensitivity

Inputs (from scripts/pull_*.py, cached under data/survival_raw/):
  manifest.jsonl + ohlcv/ + info/      Solana launch cohort
  listed/manifest.jsonl + listed/chart/  CoinGecko-listed coins cohort (optional)
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from lifelines import KaplanMeierFitter  # noqa: E402

from actuary.survival import model as M  # noqa: E402
from actuary.survival.rawstore import RAW_DIR  # noqa: E402

TABLES = Path(__file__).resolve().parent.parent / "actuary" / "survival" / "tables"
HORIZON = 365
MIN_COHORT = 150
MIN_LISTED = 60     # landmark cohorts of listed coins (survivors only, so smaller)
REPORT_DAYS = [1, 3, 7, 14, 30, 60, 90, 180, 365]


def file_date(p: Path):
    return datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).date()


def load_solana(dead_volume=M.DEAD_VOLUME_USD, drawdown=M.RUG_DRAWDOWN, run_days=M.DEAD_RUN_DAYS,
                with_features=True) -> pd.DataFrame:
    rows = []
    old_tokens = 0
    for line in (RAW_DIR / "manifest.jsonl").read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        if not r.get("ohlcv_ok"):
            continue
        if r.get("coingecko_coin_id"):
            lb = RAW_DIR / "listed_before" / f"{r['coingecko_coin_id']}.json"
            if lb.exists() and json.loads(lb.read_text(encoding="utf-8")).get("prices"):
                old_tokens += 1
                continue  # priced on CoinGecko before this pool existed: not a new launch
        p = RAW_DIR / "ohlcv" / f"{r['main_pool']}.json"
        if not p.exists():
            continue
        born = M.parse_ts(r["pool_created_at"])
        fetched = file_date(p)
        ohlcv = json.loads(p.read_text(encoding="utf-8"))["data"]["attributes"]["ohlcv_list"]
        s = M.daily_series(ohlcv, born, today=fetched)
        lp = r.get("launchpad") or {}
        grad = M.parse_ts(lp.get("completed_at")) if lp.get("completed") else None
        alive_until = -1
        if grad and r["main_pool"] != r["pool"]:
            alive_until = (grad.date() - s.start).days  # curve phase traded in the other pool
        dead = M.dead_days(s, alive_until, dead_volume, drawdown)
        dur, died = M.lifetime(dead, run_days, complete_days=(fetched - s.start).days)
        row = {"token": r["token"], "symbol": r.get("symbol"), "born": born, "day": r["day"],
               "ever_live": not all(dead),
               "duration": dur, "died": died, "obs_days": (fetched - s.start).days,
               "revived": died and M.revived_after_death(dead, dur, run_days),
               "peak_vol": max(s.vol) if s.vol else 0.0, "pool": r["main_pool"]}
        if with_features:
            row.update(M.early_features(s, r.get("dex"), r.get("launchpad"), born,
                                        series_is_post_migration=alive_until >= 0))
            row["n_pools"] = "1 pool" if (r.get("n_top_pools") or 0) <= 1 else "2+ pools"
            row["graduated"] = bool(lp.get("completed"))
            ip = RAW_DIR / "info" / f"{r['token']}.json"
            attrs = json.loads(ip.read_text(encoding="utf-8"))["data"]["attributes"] if ip.exists() else None
            row.update(M.snapshot_flags(attrs))
        rows.append(row)
    df = pd.DataFrame(rows).drop_duplicates("token", keep="first").reset_index(drop=True)
    df.attrs["dropped_old_listed"] = old_tokens
    return df


def load_listed(dead_volume=M.DEAD_VOLUME_USD, drawdown=M.RUG_DRAWDOWN, run_days=M.DEAD_RUN_DAYS
                ) -> pd.DataFrame:
    man = RAW_DIR / "listed" / "manifest.jsonl"
    if not man.exists():
        return pd.DataFrame()
    rows = []
    for line in man.read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        p = RAW_DIR / "listed" / "chart" / f"{r['id']}.json"
        if not p.exists():
            continue
        ch = json.loads(p.read_text(encoding="utf-8"))
        prices, vols = ch.get("prices") or [], ch.get("total_volumes") or []
        if not prices:
            continue
        # market_chart rows are [ms, value] oldest first; convert to ohlcv-like rows
        # (one row per UTC day; total_volumes are rolling 24h values, keep the last per day)
        vol_by = {int(t // 86400000): v for t, v in vols}
        px_by = {int(t // 86400000): pr for t, pr in prices}
        rows_o = [[d * 86400, None, None, None, px, vol_by.get(d, 0) or 0] for d, px in px_by.items()]
        born = datetime.fromtimestamp(prices[0][0] / 1000, timezone.utc)
        fetched = file_date(p)
        s = M.daily_series(rows_o, born, today=fetched)
        dead = M.dead_days(s, -1, dead_volume, drawdown)
        dur, died = M.lifetime(dead, run_days, complete_days=(fetched - s.start).days)
        row = {"id": r["id"], "status": r["status"], "born": born, "duration": dur, "died": died,
               "obs_days": (fetched - s.start).days}
        for L in M.LANDMARKS:
            row[f"mcap{L}"] = M.mcap_at(ch, L) if dur >= L else None  # only coins alive at L
        # monthly check-ins while alive: (age, market cap that day) for the pooled hazard table
        caps = {int(t // 86400000): v for t, v in ch.get("market_caps") or []}
        d0 = int(prices[0][0] // 86400000)
        row["checkins"] = [(a, caps.get(d0 + a)) for a in range(0, (dur if died else row["obs_days"]) + 1, 30)]
        rows.append(row)
    return pd.DataFrame(rows)


def listed_hazards(ldf: pd.DataFrame, min_obs: int = 100) -> dict:
    """Pooled discrete-time hazard: every 30 days a listed coin is alive is one
    observation; it 'dies within N' if its death day falls in (age, age+N].
    Observations without N days of follow-up (and no death) are dropped.
    Overlapping windows from one coin are correlated, so n_obs overstates
    precision; n_coins is the honest count."""
    cells: dict[str, dict] = {}
    for r in ldf.itertuples():
        for age, m in r.checkins:
            for key in M.hazard_keys(age, m):
                c = cells.setdefault(key, {h: [0, 0] for h in M.HZ_HORIZONS} | {"coins": set()})
                c["coins"].add(r.id)
                for h in M.HZ_HORIZONS:
                    if r.died and r.duration <= age + h:
                        c[h][0] += 1; c[h][1] += 1   # noqa: E702
                    elif age + h <= r.obs_days:
                        c[h][1] += 1
    out = {}
    for key, c in cells.items():
        mc, ag = (dict(x.split("=") for x in key[3:].split("|")).get(k) for k in ("mcap", "age"))
        desc = "CoinGecko-listed coins" + (f" with {mc} market cap" if mc else "") +                (f" aged {ag}" if ag else "")
        alive = {str(h): round(1 - c[h][0] / c[h][1], 4) for h in M.HZ_HORIZONS if c[h][1] >= min_obs}
        if alive:
            out[key] = {"label": f"{desc} (n={len(c['coins']):,} coins, {c[30][1]:,} coin-months)",
                        "n": len(c["coins"]), "n_obs": {str(h): c[h][1] for h in M.HZ_HORIZONS},
                        "deaths": {str(h): c[h][0] for h in M.HZ_HORIZONS}, "alive_next": alive}
    return out


def km_table(df: pd.DataFrame, label: str, horizon: int = HORIZON) -> dict:
    kmf = KaplanMeierFitter().fit(df["duration"], df["died"])
    grid = np.arange(0, horizon + 1)
    S = kmf.survival_function_at_times(grid).to_numpy()
    med = kmf.median_survival_time_
    max_t = int(df["duration"].max())
    return {
        "label": label, "n": int(len(df)), "deaths": int(df["died"].sum()),
        "censored": int((~df["died"]).sum()),
        "median_days": None if not np.isfinite(med) else float(med),
        "alive_at": {str(d): round(float(S[d]), 4) for d in REPORT_DAYS + [730, 1095, 1825] if d <= horizon},
        "max_followup_days": max_t,
        "S": [round(float(x), 4) for x in S],
    }


def fit_solana(df: pd.DataFrame) -> dict:
    cohorts: dict[str, dict] = {}
    n_all = len(df)
    cohorts["all"] = km_table(df, f"Solana launches, last 365 days (n={n_all:,})")

    def add(key: str, sub: pd.DataFrame, label: str) -> None:
        if len(sub) >= MIN_COHORT:
            cohorts[key] = km_table(sub, label)

    for col, name in [("venue", "launched on"), ("vol_bucket", "first-3-day volume"),
                      ("price_bucket", "first-3-day price"), ("n_pools", "pools now")]:
        for v, sub in df.groupby(col):
            add(f"{col}={v}", sub, f"Solana launches, {name} {v}")
    for (ven, vb), sub in df.groupby(["venue", "vol_bucket"]):
        add(f"venue={ven}|vol_bucket={vb}", sub, f"Solana launches on {ven} with {vb} first-3-day volume")
    for (vb, pb), sub in df.groupby(["vol_bucket", "price_bucket"]):
        add(f"vol_bucket={vb}|price_bucket={pb}", sub,
            f"Solana launches with {vb} first-3-day volume, price {pb} over those days")

    # snapshot hazard flags: ratio of 90-day survival with vs without the flag,
    # computed within tokens that had real volume in their first 3 days
    # (so the corpse-state of never-traded tokens does not drive the comparison)
    base = df[df["vol3"] >= 10_000]
    flags = {}
    for flag, desc in [("mint_live", "mint authority still live"),
                       ("freeze_live", "freeze authority still live"),
                       ("has_socials", "has website/socials"),
                       ("top10_over50", "top-10 holders own >50%")]:
        b = base.assign(top10_over50=base["top10_pct"] > 50) if flag == "top10_over50" else base
        yes, no = b[b[flag] == True], b[b[flag] == False]  # noqa: E712
        if len(yes) < 30 or len(no) < 30:
            flags[flag] = {"desc": desc, "n_with": int(len(yes)), "n_without": int(len(no)), "ratio_90": None}
            continue
        sy, sn = km_table(yes, desc, 90)["alive_at"], km_table(no, desc, 90)["alive_at"]
        flags[flag] = {"desc": desc, "n_with": int(len(yes)), "n_without": int(len(no)),
                       "alive30_with": sy["30"], "alive30_without": sn["30"],
                       "alive90_with": sy["90"], "alive90_without": sn["90"],
                       "ratio_90": round(sy["90"] / sn["90"], 3) if sn["90"] else None}
    return {"cohorts": cohorts, "hazard_flags": flags}


def sensitivity(df_loader) -> list[dict]:
    out = []
    for dv in (100, 1000, 5000):
        for dd in (0.95, 0.99):
            for rd in (7, 14):
                d = df_loader(dv, dd, rd, with_features=False)
                t = km_table(d, "")
                out.append({"dead_volume": dv, "drawdown": dd, "run_days": rd, "median": t["median_days"],
                            **{f"S{k}": t["alive_at"][k] for k in ("7", "30", "90", "365")}})
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sensitivity", action="store_true")
    args = ap.parse_args()
    TABLES.mkdir(parents=True, exist_ok=True)

    df = load_solana()
    print(f"solana tokens: {len(df)}, died {df['died'].mean():.1%}, revived after death "
          f"{df['revived'].sum()} ({df['revived'].sum() / max(df['died'].sum(), 1):.1%} of deaths)")
    sol = fit_solana(df)
    meta = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "death_rule": {"dead_volume_usd": M.DEAD_VOLUME_USD, "rug_drawdown": M.RUG_DRAWDOWN,
                       "dead_run_days": M.DEAD_RUN_DAYS,
                       "text": (f"dead = first day of {M.DEAD_RUN_DAYS}+ consecutive days with volume "
                                f"< ${M.DEAD_VOLUME_USD:,.0f} or price down >= {M.RUG_DRAWDOWN:.0%} from peak")},
        "sample": ("Random 1-hour launch slices from GeckoTerminal megafilter (sorted by creation, "
                   "no liquidity floor), 2 per day for 365 days plus up to 4-6 per sparse older day; tokens "
                   "whose first pool predates the slice by 2+ days dropped"),
        "n_tokens": int(len(df)), "n_deaths": int(df["died"].sum()), "n_revived": int(df["revived"].sum()),
        "launch_range": [df["born"].min().isoformat(), df["born"].max().isoformat()],
        "min_cohort": MIN_COHORT,
        "n_dropped_old_listed": int(df.attrs.get("dropped_old_listed", 0)),
        "api_source": "coingecko-api:/onchain/pools/megafilter?networks=solana",
    }
    if args.sensitivity:
        meta["sensitivity"] = sensitivity(load_solana)
        for r in meta["sensitivity"]:
            print(r)
    live = df[df["ever_live"]]
    meta["ever_live_share"] = round(float(df["ever_live"].mean()), 4)
    meta["ever_live"] = km_table(live, "tokens with at least one $1k+ day")
    meta["ever_live"].pop("S")
    df["band"] = pd.cut(df["day"], [0, 29, 89, 179, 366], labels=["<30d ago", "30-89d ago", "90-179d ago", "180-365d ago"])
    meta["by_launch_band"] = {}
    for b, sub in df.groupby("band", observed=True):
        t = km_table(sub, str(b))
        meta["by_launch_band"][str(b)] = {
            "n": t["n"], "alive_at": t["alive_at"], "median_days": t["median_days"],
            "venue_share": {k: round(float(v), 3) for k, v in sub["venue"].value_counts(normalize=True).items()}}
    (TABLES / "solana.json").write_text(json.dumps({"meta": meta, **sol}, separators=(",", ":")),
                                        encoding="utf-8")
    for k, c in sol["cohorts"].items():
        print(f"{k:55s} n={c['n']:5d} median={c['median_days']} 30d={c['alive_at']['30']} "
              f"90d={c['alive_at']['90']} 180d={c['alive_at']['180']}")
    print(json.dumps(sol["hazard_flags"], indent=1))

    ldf = load_listed()
    if len(ldf):
        listed = {"meta": {"generated_at": meta["generated_at"], "death_rule": meta["death_rule"],
                           "n_tokens": int(len(ldf)),
                           "sample": "Random sample of CoinGecko coins (active and inactive, at population ratio), daily market_chart days=max",
                           "api_source": "coingecko-api:/coins/{id}/market_chart?days=max"},
                  "cohorts": {"all": km_table(ldf, f"coins ever listed on CoinGecko (n={len(ldf):,})", 3650)}}
        for L in M.LANDMARKS:
            col = pd.to_numeric(ldf[f"mcap{L}"], errors="coerce")
            for key, mask, desc in [(f"mcap@{L}d>=100M", col >= 1e8, "$100M+"),
                                    (f"mcap@{L}d>=10M", col >= 1e7, "$10M+"),
                                    (f"mcap@{L}d<10M", col < 1e7, "under $10M")]:
                sub = ldf[mask.fillna(False)]
                if len(sub) >= MIN_LISTED:
                    listed["cohorts"][key] = km_table(
                        sub, f"CoinGecko-listed coins with {desc} market cap at {L} days old (n={len(sub):,})", 3650)
        listed["hazards"] = listed_hazards(ldf)
        for k, h in sorted(listed["hazards"].items()):
            print(f"hazard {k:32s} coins={h['n']:4d} obs30={h['n_obs']['30']:5d} alive_next={h['alive_next']}")
        for k, c in listed["cohorts"].items():
            print(f"listed {k:22s} n={c['n']:5d} median={c['median_days']} {c['alive_at']}")
        (TABLES / "listed.json").write_text(json.dumps(listed, separators=(",", ":")), encoding="utf-8")
        c = listed["cohorts"]["all"]
        print("listed:", c["n"], c["median_days"], c["alive_at"])
    else:
        listed = None
    write_findings(meta, sol, listed)


def _pct(x) -> str:
    return "n/a" if x is None else f"{100 * x:.1f}%"


def write_findings(meta: dict, sol: dict, listed: dict | None) -> None:
    co = sol["cohorts"]
    a = co["all"]
    L = []
    w = L.append
    w("# Survival findings: Solana token launches (generated by scripts/fit_survival.py)\n")
    w(f"Fitted {meta['generated_at'][:10]} on **{meta['n_tokens']:,} Solana tokens** launched "
      f"{meta['launch_range'][0][:10]} to {meta['launch_range'][1][:10]}. Kaplan-Meier, right-censored.\n")
    w("## Headline\n")
    w(f"- **Median Solana launch lives {a['median_days']:.0f} day(s).** "
      f"{_pct(1 - meta['ever_live_share'])} never had a single day with $1k+ of volume.")
    w(f"- Alive at 7 days: **{_pct(a['alive_at']['7'])}**; 30 days: **{_pct(a['alive_at']['30'])}**; "
      f"90 days: **{_pct(a['alive_at']['90'])}**; 180 days: {_pct(a['alive_at']['180'])}; "
      f"365 days: {_pct(a['alive_at']['365'])}.")
    el = meta["ever_live"]
    w(f"- Among tokens that had at least one $1k+ day (n={el['n']:,}): median life "
      f"{el['median_days']} days, {_pct(el['alive_at']['30'])} alive at 30 days, "
      f"{_pct(el['alive_at']['90'])} at 90 days.")
    w(f"- Deaths observed: {meta['n_deaths']:,}; only {meta['n_revived']} of them "
      f"({_pct(meta['n_revived'] / max(meta['n_deaths'], 1))}) traded again for 3+ days after dying.")
    if listed:
        lc = listed["cohorts"]["all"]
        w(f"- Coins ever listed on CoinGecko (n={lc['n']:,}, all chains): median life "
          f"{lc['median_days']:.0f} days; alive at 1 year {_pct(lc['alive_at'].get('365'))}, "
          f"2 years {_pct(lc['alive_at'].get('730'))}, 5 years {_pct(lc['alive_at'].get('1825'))}.")
    w("\n## Death rule\n")
    w(f"{meta['death_rule']['text']}. Peak price only counts days with $1k+ volume (dust trades on "
      "dead pools print absurd prices). Missing daily candles = $0 volume. Never-live tokens die on launch "
      "day. Tokens still alive, or in a dead run shorter than 7 days at the end of the data, are "
      "right-censored at their last live day. For pump.fun graduates the bonding-curve phase counts as alive.\n")
    if meta.get("sensitivity"):
        w("Sensitivity of the all-launch curve to the rule (volume floor / drawdown / run length):\n")
        w("| $ floor | drawdown | run days | median | 7d | 30d | 90d | 365d |")
        w("|---|---|---|---|---|---|---|---|")
        for r in meta["sensitivity"]:
            w(f"| {r['dead_volume']:,} | {r['drawdown']:.0%} | {r['run_days']} | {r['median']} | "
              f"{_pct(r['S7'])} | {_pct(r['S30'])} | {_pct(r['S90'])} | {_pct(r['S365'])} |")
        w("")
    w("## Survival by launch trait (known by day 3)\n")
    w("| cohort | n | median days | 7d | 30d | 90d | 180d |")
    w("|---|---|---|---|---|---|---|")
    for k, c in sorted(co.items(), key=lambda kv: (kv[0].count("|"), kv[0])):
        if k == "all" or k.startswith("n_pools"):
            continue
        w(f"| {k.replace('|', ' & ')} | {c['n']:,} | {c['median_days']} | {_pct(c['alive_at']['7'])} | "
          f"{_pct(c['alive_at']['30'])} | {_pct(c['alive_at']['90'])} | {_pct(c['alive_at']['180'])} |")
    if listed:
        w("\n## Coins listed on CoinGecko (used for established tokens)\n")
        w("Tokens older than 365 days, or with $10M+ market cap or $1M+ pool liquidity, are never priced off "
          "the launch cohort. They use this cohort, matched by market cap at the latest age landmark they "
          "have passed (90/365/730 days). If no CoinGecko history exists the agent returns LOW CONFIDENCE "
          "and no quote. Death uses the same rule on CoinGecko's aggregated daily volume.\n")
        w("| cohort | n | median days | 90d | 1y | 2y | 3y | 5y |")
        w("|---|---|---|---|---|---|---|---|")
        for k, c in listed["cohorts"].items():
            aa = c["alive_at"]
            w(f"| {c['label']} | {c['n']:,} | {c['median_days']} | {_pct(aa.get('90'))} | {_pct(aa.get('365'))} | "
              f"{_pct(aa.get('730'))} | {_pct(aa.get('1095'))} | {_pct(aa.get('1825'))} |")
    if listed and listed.get("hazards"):
        w("\nPooled monthly check-ins (every 30 days a listed coin is alive is one observation; "
          "cells under 20 coins are not used live). P(still alive N days later):\n")
        w("| cell | coins | coin-months | 7d | 30d | 90d | 365d |")
        w("|---|---|---|---|---|---|---|")
        for k, h in sorted(listed["hazards"].items(), key=lambda kv: kv[0]):
            an = h["alive_next"]
            w(f"| {k[3:].replace('|', ' & ')} | {h['n']:,} | {h['n_obs']['30']:,} | {_pct(an.get('7'))} | "
              f"{_pct(an.get('30'))} | {_pct(an.get('90'))} | {_pct(an.get('365'))} |")
    w("\n## Snapshot flags (current state, NOT at launch)\n")
    w("Among tokens with $10k+ first-3-day volume. These flags are read today, so for dead tokens "
      "they describe the corpse (e.g. holders concentrate after everyone else sold). Treat as context, not cause.\n")
    w("| flag | n with | n without | 90d alive with | 90d alive without | ratio |")
    w("|---|---|---|---|---|---|")
    for k, h in sol["hazard_flags"].items():
        w(f"| {h['desc']} | {h['n_with']} | {h['n_without']} | {_pct(h.get('alive90_with'))} | "
          f"{_pct(h.get('alive90_without'))} | {h.get('ratio_90') or 'too few'} |")
    w("\n## Sampling and caveats\n")
    w(f"- {meta['sample']}. Also dropped: {meta.get('n_dropped_old_listed', 0)} tokens that CoinGecko "
      "priced before their sampled pool existed (bridged/old tokens such as WBTC or tokenized stocks).")
    bands = meta["by_launch_band"]
    rec = [b for b in bands if b in ("<30d ago", "30-89d ago")]
    old_ = [b for b in bands if b in ("90-179d ago", "180-365d ago")]

    def share(bs, venue):
        tot = sum(bands[b]["n"] for b in bs)
        return sum(bands[b]["n"] * bands[b]["venue_share"].get(venue, 0) for b in bs) / max(tot, 1)

    def s30(bs):
        return ", ".join(f"{_pct(bands[b]['alive_at']['30'])} ({b})" for b in bs)

    w("- **Older launch days are thin and differently mixed; this tilts long horizons DOWN, not up.** "
      "GeckoTerminal's megafilter returns thousands of Solana pools per hour for the last ~30 days but only "
      "tens per hour for older days, and a handful for launches 8+ months old. We expected the thinning to "
      "favour survivors. Instead it mostly removed never-graduated pump.fun bonding curves "
      f"({_pct(share(rec, 'launchpad, not graduated in 3d'))} of launches in the last 90 days, "
      f"{_pct(share(old_, 'launchpad, not graduated in 3d'))} of older ones), leaving older days dominated by "
      f"direct PumpSwap pools ({_pct(share(old_, 'PumpSwap pool'))} vs "
      f"{_pct(share(rec, 'PumpSwap pool'))} recently). Those are almost all one-day pools: a single day of "
      "heavy, likely wash-traded volume, then nothing. Result: 30-day survival is "
      f"{s30(rec)} for recent launches but {s30(old_)} for older ones. "
      "Since 90-365-day survival can only be measured on older launches, the all-launch long-horizon "
      "numbers are probably a **lower bound** for an ordinary launch. Per-venue cohorts (which the agent "
      "uses) are less affected by the mix. The 1-day median is unaffected. By launch-age band:\n")
    w("| launched | n | median | 7d | 30d | 90d |")
    w("|---|---|---|---|---|---|")
    for b, t in meta["by_launch_band"].items():
        w(f"| {b} | {t['n']:,} | {t['median_days']} | {_pct(t['alive_at']['7'])} | "
          f"{_pct(t['alive_at']['30'])} | {_pct(t['alive_at']['90'])} |")
    w("- One hour slice can be dominated by a single serial deployer (e.g. a batch of wash-traded rugs with "
      "$1M+ launch-day volume that die next day), which is why the >$1M volume bucket is not the safest.")
    w("- Volume is the main pool's (largest-liquidity pool), not all venues.")
    w("- `cohort_size` is the number of historical tokens in the matched bucket; buckets under "
      f"{meta['min_cohort']} tokens fall back to a broader bucket.")
    (TABLES.parent / "FINDINGS.md").write_text("\n".join(L) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
