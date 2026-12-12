"""Second cohort: coins ever listed on CoinGecko (all chains), for tokens older
than the 1-year Solana launch window (e.g. BONK).

Samples inactive and active coins at their population ratio (so the sample
represents "a coin that got a CoinGecko listing"), then pulls
`/coins/{id}/market_chart?vs_currency=usd&days=max&interval=daily`.
Cached under data/survival_raw/listed/. ~1.5k calls at the shared 4 req/s.

    python scripts/pull_listed_cohort.py [--n 1500]
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from actuary import cg  # noqa: E402
from actuary.survival.rawstore import RAW_DIR, cached  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=1500)
    args = ap.parse_args()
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
