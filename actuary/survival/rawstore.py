"""Raw JSON cache for bulk pulls (gitignored).

Lives in the MAIN checkout's data/survival_raw/ when run from a git worktree, so
the expensive pull survives the worktree being removed.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Callable

from ..config import DATA_DIR, REPO_ROOT


def _raw_dir() -> Path:
    if os.environ.get("ACTUARY_RAW_DIR"):
        return Path(os.environ["ACTUARY_RAW_DIR"])
    try:
        common = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=REPO_ROOT, capture_output=True, text=True, check=True).stdout.strip()
        return Path(common).parent / "data" / "survival_raw"
    except Exception:
        return DATA_DIR / "survival_raw"


RAW_DIR = _raw_dir()


def cached(rel: str, fetch: Callable[[], Any]) -> Any:
    """Return the cached JSON at RAW_DIR/rel, or call `fetch`, store and return it."""
    path = RAW_DIR / rel
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    data = fetch()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    tmp.replace(path)
    return data
