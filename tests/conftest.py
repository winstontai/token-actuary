"""No test may touch the real usage counters or the bot's saved state."""
import pytest

from actuary import cg, llm
from actuary.dd import api
from actuary.limits import DailyMeter


@pytest.fixture(autouse=True)
def _private_state(monkeypatch, tmp_path):
    monkeypatch.setattr(cg, "METER", DailyMeter(tmp_path / "cg.json"))
    monkeypatch.setattr(llm, "SPENT", DailyMeter(tmp_path / "usd.json"))
    from actuary import watcher
    for cache in (api._live, watcher._prices, watcher._meta, watcher._balances):
        cache.clear()
