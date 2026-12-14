"""Pull a historical cohort of Solana token launches for the survival model.

Sampling (unbiased w.r.t. survival): for every launch day going back DAYS days,
pick HOURS_PER_DAY random hours and fetch page 1 of
`/onchain/pools/megafilter?networks=solana&sort=pool_created_at_desc` for that
1-hour pool-age slice. Pools are taken in creation order, so the sample does not
favour liquid or surviving pools (megafilter has no liquidity floor, dead pools
with cents of liquidity come back too).

Per launch day:
  * group pools by base token, one `/tokens/multi/...?include=top_pools` call
    (30 tokens per call) to screen out tokens that existed before the pool
    (any top pool created > 2 days earlier, e.g. BONK/SOL pairs) and to read
    launchpad (pump.fun graduation) details;
  * keep up to TOKENS_PER_DAY tokens; for each pull daily OHLCV of its main pool
    (`/pools/{addr}/ohlcv/day?limit=1000`) and `/tokens/{addr}/info`.

Every raw response is cached as JSON under data/survival_raw/ (the main
checkout's data/ dir when run from a worktree), so reruns are free and resumable.
Budget: ~(2 + 1 + 2*24) * 365 ≈ 18.6k calls at the shared 4 req/s throttle.

    python scripts/pull_solana_cohort.py [--days 365] [--tokens-per-day 24]
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from actuary import cg  # noqa: E402
from actuary.survival import model as M  # noqa: E402
from actuary.survival.rawstore import RAW_DIR, cached  # noqa: E402

NET = "solana"
MAJORS = {
    "So11111111111111111111111111111111111111112",   # wSOL
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
}
_log_lock = threading.Lock()


def log(msg: str) -> None:
    line = f"{datetime.now().strftime('%H:%M:%S')} {msg}"
    with _log_lock:
        print(line, flush=True)
        with open(RAW_DIR / "pull.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")


def parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def megafilter_slice(age_hour: int) -> dict:
    return cached(f"megafilter/h{age_hour}.json", lambda: cg.get(
        "/onchain/pools/megafilter",
        {"networks": NET, "pool_created_hour_min": age_hour,
         "pool_created_hour_max": age_hour + 1, "page": 1,
         "sort": "pool_created_at_desc"}))


def tokens_multi(day: int, addrs: list[str], tag: str = "") -> dict:
    return cached(f"multi/d{day}{tag}.json", lambda: cg.get(
        f"/onchain/networks/{NET}/tokens/multi/{','.join(addrs)}",
        {"include": "top_pools"}))


def ohlcv(pool: str) -> dict:
    return cached(f"ohlcv/{pool}.json", lambda: cg.get(
        f"/onchain/networks/{NET}/pools/{pool}/ohlcv/day", {"limit": 1000}))


def info(token: str) -> dict:
    return cached(f"info/{token}.json", lambda: cg.get(
        f"/onchain/networks/{NET}/tokens/{token}/info"))


def addr(rel_id: str) -> str:
    return rel_id.split("_", 1)[1]


def day_hours(day: int, hours_per_day: int) -> list[int]:
    """The day's first `hours_per_day` sampled hours, then the rest in random order (top-up)."""
    rng = random.Random(day * 7919)
    first = sorted(rng.sample(range(24 * day, 24 * day + 24), hours_per_day))
    rest = [h for h in range(24 * day, 24 * day + 24) if h not in first]
    random.Random(day * 7919 + 1).shuffle(rest)
    return first + rest


def process_day(day: int, hours: list[int], tokens_per_day: int, seen: set[str], tag: str = "") -> list[dict]:
    pools: dict[str, dict] = {}  # base token -> first sampled pool
    for h in hours:
        for p in megafilter_slice(h).get("data", []):
            base = addr(p["relationships"]["base_token"]["data"]["id"])
            quote = addr(p["relationships"]["quote_token"]["data"]["id"])
            if base in MAJORS or base in seen:
                continue
            a = p["attributes"]
            cur = pools.get(base)
            if cur is None or a["pool_created_at"] < cur["pool_created_at"]:
                pools[base] = {
                    "pool": a["address"], "pool_created_at": a["pool_created_at"],
                    "dex": p["relationships"]["dex"]["data"]["id"], "quote": quote,
                    "name": a["name"], "reserve_usd_now": a.get("reserve_in_usd"),
                    "sample_hour": h,
                }
    if not pools:
        return []
    cands = list(pools)[:30]
    multi = tokens_multi(day, cands, tag)
    inc = {x["id"]: x["attributes"] for x in multi.get("included", []) if x.get("type") == "pool"}
    out = []
    for t in multi.get("data", []):
        base = t["attributes"]["address"]
        if base not in pools:
            continue
        rec = pools[base]
        born = parse_ts(rec["pool_created_at"])
        top = [inc[r["id"]] for r in t["relationships"].get("top_pools", {}).get("data", []) if r["id"] in inc]
        earliest = min((parse_ts(x.get("pool_created_at")) for x in top if x.get("pool_created_at")), default=None)
        if earliest and born and earliest < born - timedelta(days=2):
            continue  # token existed before this pool (old token, new pair)
        if earliest and born and earliest < born:
            rec["pool_created_at"] = earliest.isoformat().replace("+00:00", "Z")
        lp = t["attributes"].get("launchpad_details") or {}
        main = rec["pool"]
        if lp.get("completed") and lp.get("migrated_destination_pool_address") and rec["dex"] == "pump-fun":
            main = lp["migrated_destination_pool_address"]
        elif top:
            # largest-liquidity pool, if it is not a different-quote dust pool
            main = top[0]["address"]
        if main != rec["pool"]:                # judge the pool we follow, not the one it left behind
            rec["reserve_usd_now"] = next((x.get("reserve_in_usd") for x in top if x["address"] == main), rec["reserve_usd_now"])
        rec.update({
            "token": base, "day": day, "main_pool": main, "symbol": t["attributes"].get("symbol"),
            "token_name": t["attributes"].get("name"), "n_top_pools": len(top),
            "launchpad": lp or None, "coingecko_coin_id": t["attributes"].get("coingecko_coin_id"),
        })
        out.append(rec)
        if len(out) >= tokens_per_day:
            break
    return out


def listed_before(cgid: str, pool_created_at: str) -> dict:
    """CoinGecko prices for `cgid` from 2013 up to 2 days before the pool: non-empty means
    the token existed before this launch (bridged/old token such as WBTC)."""
    to = int(M.parse_ts(pool_created_at).timestamp()) - 2 * 86400
    return cached(f"listed_before/{cgid}.json", lambda: cg.get(
        f"/coins/{cgid}/market_chart/range", {"vs_currency": "usd", "from": 1356998400, "to": to}))


def check_listed(manifest_path: Path) -> None:
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        if r.get("coingecko_coin_id"):
            try:
                listed_before(r["coingecko_coin_id"], r["pool_created_at"])
            except cg.CoinGeckoError as e:
                log(f"listed_before {r['coingecko_coin_id']}: {e.status}")
    log("check-listed done")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--min-day", type=int, default=1)
    ap.add_argument("--hours-per-day", type=int, default=2)
    ap.add_argument("--tokens-per-day", type=int, default=24)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--info-min-vol3", type=float, default=0,
                    help="only fetch /info for tokens with at least this first-3-day volume (USD)")
    ap.add_argument("--topup-hours", type=int, default=0,
                    help="re-visit days with < tokens-per-day tokens using up to this many hours in total")
    ap.add_argument("--check-listed", action="store_true",
                    help="only flag cohort tokens whose CoinGecko history predates their pool")
    args = ap.parse_args()

    manifest_path = RAW_DIR / "manifest.jsonl"
    if args.check_listed:
        check_listed(manifest_path)
        return
    done_days: set[int] = set()
    seen: set[str] = set()
    per_day: dict[int, int] = {}
    if manifest_path.exists():
        for line in manifest_path.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            seen.add(r["token"])
            done_days.add(r["day"])
            per_day[r["day"]] = per_day.get(r["day"], 0) + 1
    days = list(range(args.min_day, args.days + 1))
    random.Random(42).shuffle(days)  # interleave so a partial run covers the whole year
    t0 = time.time()
    pool = ThreadPoolExecutor(args.workers)
    for i, day in enumerate(days):
        hours = day_hours(day, args.hours_per_day)
        if args.topup_hours:
            quota = args.tokens_per_day - per_day.get(day, 0)
            if day not in done_days or quota <= 0:
                continue
            hours, tag = hours[args.hours_per_day:args.topup_hours], "_topup"
        else:
            if day in done_days:
                continue
            hours, quota, tag = hours[:args.hours_per_day], args.tokens_per_day, ""
        try:
            recs = process_day(day, hours, quota, seen, tag)
        except Exception as e:  # keep going; the day is retried on the next run
            log(f"day {day}: megafilter/multi failed: {e}")
            continue

        def fetch(rec: dict) -> dict:
            for name, fn, key in (("ohlcv", ohlcv, rec["main_pool"]), ("info", info, rec["token"])):
                if name == "info" and args.info_min_vol3 and rec.get("ohlcv_ok"):
                    o = ohlcv(rec["main_pool"])["data"]["attributes"]["ohlcv_list"]
                    s = M.daily_series(o, M.parse_ts(rec["pool_created_at"]))
                    if sum(s.vol[:M.EARLY_DAYS]) < args.info_min_vol3:
                        rec["info_ok"] = None  # skipped to save calls
                        continue
                try:
                    fn(key)
                    rec[f"{name}_ok"] = True
                except cg.CoinGeckoError as e:
                    rec[f"{name}_ok"] = False
                    rec[f"{name}_err"] = e.status
                except Exception as e:
                    rec[f"{name}_ok"] = False
                    rec[f"{name}_err"] = str(e)[:80]
            return rec

        recs = list(pool.map(fetch, recs))
        with open(manifest_path, "a", encoding="utf-8") as f:
            for r in recs:
                seen.add(r["token"])
                f.write(json.dumps(r) + "\n")
        log(f"[{i + 1}/{len(days)}] day {day}: {len(recs)} tokens, "
            f"{sum(r['ohlcv_ok'] for r in recs)} ohlcv ok, elapsed {time.time() - t0:.0f}s")
    log("done")


if __name__ == "__main__":
    main()
