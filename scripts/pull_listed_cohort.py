"""Second cohort: coins ever listed on CoinGecko (all chains), for tokens older
than the 1-year Solana launch window (e.g. BONK).

Samples inactive and active coins at their population ratio (so the sample
represents "a coin that got a CoinGecko listing"), then pulls
`/coins/{id}/market_chart?vs_currency=usd&days=max&interval=daily`.
Cached under data/survival_raw/listed/. ~1.5k calls at the shared 4 req/s.

    python scripts/pull_listed_cohort.py [--n 1500]
    python scripts/pull_listed_cohort.py --more 6000   # extra coins, one compact file

Only about 3% of listed coins ever reach $100M, so the first 1,500 gave 39 of them.
--more draws further coins from the same population (same odds for every coin, no
picking of survivors) and appends them to listed/extra.jsonl as rounded daily rows
[day, price, volume, market cap].
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from actuary import cg  # noqa: E402
from actuary.survival.rawstore import RAW_DIR, cached  # noqa: E402


def compact(chart: dict) -> list[list]:
    """market_chart -> [[utc_day, price, volume, mcap], ...], last point of each day, 5 digits."""
    def by_day(key):
        return {int(t // 86400000): v for t, v in chart.get(key) or [] if v is not None}
    vol, cap = by_day("total_volumes"), by_day("market_caps")
    r = lambda x: float(f"{x:.5g}") if x else 0  # noqa: E731
    return [[d, r(p), r(vol.get(d)), r(cap.get(d))] for d, p in by_day("prices").items()]


def pull_more(n: int, workers: int = 8) -> None:
    pop = [(c["id"], s) for s in ("inactive", "active")
           for c in json.loads((RAW_DIR / "listed" / f"list_{s}.json").read_text(encoding="utf-8"))]
    out = RAW_DIR / "listed" / "extra.jsonl"
    done = {json.loads(x)["id"] for x in (RAW_DIR / "listed" / "manifest.jsonl").read_text(encoding="utf-8").splitlines()}
    have = {json.loads(x)["id"] for x in out.read_text(encoding="utf-8").splitlines()} if out.exists() else set()
    pool = [c for c in pop if c[0] not in done]
    todo = [c for c in random.Random(11).sample(pool, min(n, len(pool))) if c[0] not in have]
    today = datetime.now(timezone.utc).date().isoformat()

    def one(c):
        try:
            return {"id": c[0], "status": c[1], "fetched": today, "rows": compact(cg.get(
                f"/coins/{c[0]}/market_chart", {"vs_currency": "usd", "days": "max", "interval": "daily"}))}
        except cg.CoinGeckoError as e:
            if e.status != 404:
                raise
            return {"id": c[0], "status": c[1], "fetched": today, "rows": [], "err": e.status}

    with open(out, "a", encoding="utf-8") as f, ThreadPoolExecutor(workers) as ex:
        for i, r in enumerate(ex.map(one, todo)):
            f.write(json.dumps(r, separators=(",", ":")) + "\n")
            if i % 250 == 0:
                f.flush()
                print(f"{i}/{len(todo)}", flush=True)
    print("done")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=1500)
    ap.add_argument("--more", type=int, default=0)
    args = ap.parse_args()
    if args.more:
        return pull_more(args.more)
    inactive = cached("listed/list_inactive.json", lambda: cg.get("/coins/list", {"status": "inactive"}))
    active = cached("listed/list_active.json", lambda: cg.get("/coins/list"))
    total = len(inactive) + len(active)
    n_in = round(args.n * len(inactive) / total)
    rng = random.Random(7)
    sample = [(c["id"], "inactive") for c in rng.sample(inactive, n_in)] + \
             [(c["id"], "active") for c in rng.sample(active, args.n - n_in)]
    man = RAW_DIR / "listed" / "manifest.jsonl"
    done = set()
    if man.exists():
        done = {json.loads(line)["id"] for line in man.read_text(encoding="utf-8").splitlines()}
    print(f"population: {len(inactive)} inactive, {len(active)} active; sampling {n_in}+{args.n - n_in}")
    with open(man, "a", encoding="utf-8") as f:
        for i, (cid, status) in enumerate(sample):
            if cid in done:
                continue
            ok, err = True, None
            try:
                cached(f"listed/chart/{cid}.json", lambda: cg.get(
                    f"/coins/{cid}/market_chart", {"vs_currency": "usd", "days": "max", "interval": "daily"}))
            except cg.CoinGeckoError as e:
                ok, err = False, e.status
            f.write(json.dumps({"id": cid, "status": status, "ok": ok, "err": err}) + "\n")
            f.flush()
            if i % 100 == 0:
                print(f"{i}/{len(sample)}", flush=True)
    print("done")


if __name__ == "__main__":
    main()
