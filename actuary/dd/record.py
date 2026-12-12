"""Dev tool: build a memo live and record every CoinGecko response as a test fixture.

    python -m actuary.dd.record BONK [network] [--name bonk]

Writes tests/fixtures/dd/<name>.json ({"<path>?<sorted params>": response}) and prints
the memo. Big reference lists are trimmed to the entries the memo touched.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from urllib.parse import urlencode

from .. import cg
from ..config import REPO_ROOT

FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "dd"


def key(path: str, params: dict | None) -> str:
    return path + ("?" + urlencode(sorted((k, str(v)) for k, v in params.items())) if params else "")


def _trim(path: str, data, touched_ids: set[str], query: str):
    if path == "/coins/list":
        q = query.lower()
        return [c for c in data if c["id"] in touched_ids or (c.get("symbol") or "").lower() == q
                or c["id"] == q or any(q == (a or "") for a in (c.get("platforms") or {}).values())]
    if path == "/coins/categories":
        return [c for c in data if c.get("id") in touched_ids]
    if path == "/coins/categories/list":
        return [c for c in data if c.get("category_id") in touched_ids]
    if path == "/coins/markets":
        keep = ("id", "symbol", "name", "market_cap", "total_volume", "price_change_percentage_7d_in_currency")
        return [{k: c.get(k) for k in keep} for c in data]
    if path.endswith("/market_chart"):
        return {"prices": data.get("prices", [])[:3]}
    if path.endswith("/info"):
        data["data"]["attributes"]["description"] = (data["data"]["attributes"].get("description") or "")[:200]
    return data


def main(argv: list[str]) -> None:
    args = [a for a in argv if not a.startswith("--")]
    name = argv[argv.index("--name") + 1] if "--name" in argv else args[0].lower()[:24]
    if "--name" in argv:
        args.remove(name)
    query, network = args[0], (args[1] if len(args) > 1 else None)

    from . import api
    import shutil
    shutil.rmtree(api.CACHE_DIR, ignore_errors=True)   # so cached lists get recorded too

    calls: dict[str, object] = {}
    real_get = cg.get

    def recording_get(path, params=None, retries=4):
        try:
            data = real_get(path, params, retries)
        except cg.CoinGeckoError as e:
            calls[key(path, params)] = {"__error__": e.status}
            raise
        calls[key(path, params)] = data
        return data

    cg.get = recording_get
    try:
        from . import build_memo
        memo = build_memo(query, network)
    finally:
        cg.get = real_get

    touched = {memo.token.coingecko_id or ""}
    for k, v in calls.items():
        if k.startswith("/coins/markets") and isinstance(v, list):
            touched |= {c["id"] for c in v}
        if k.startswith("/coins/") and isinstance(v, dict) and "categories" in v:
            cl = next((v2 for k2, v2 in calls.items() if k2.startswith("/coins/categories/list")), [])
            touched |= {c["category_id"] for c in cl if c["name"] in v["categories"]}
    out = {k: _trim(k.split("?")[0], v, touched, query) for k, v in calls.items()}
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    from .facts import now_utc
    (FIXTURE_DIR / f"{name}.json").write_text(json.dumps({"query": query, "network": network,
                                                          "recorded_at": now_utc().isoformat(), "calls": out},
                                                         ensure_ascii=False), encoding="utf-8")
    print(f"recorded {len(calls)} calls -> {FIXTURE_DIR / (name + '.json')}", file=sys.stderr)
    sys.stdout.reconfigure(encoding="utf-8")
    print(memo.markdown)


if __name__ == "__main__":
    main(sys.argv[1:])
