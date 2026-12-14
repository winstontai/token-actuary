"""No test may touch the network, the real usage counters or the bot's saved state."""
import pytest

from actuary import cg, llm
from actuary.dd import api
from actuary.limits import DailyMeter


@pytest.fixture(autouse=True)
def _private_state(monkeypatch, tmp_path):
    monkeypatch.setattr(cg, "METER", DailyMeter(tmp_path / "cg.json"))
    monkeypatch.setattr(api, "CACHE_DIR", tmp_path / "lists")
    monkeypatch.setenv("COINGECKO_API_KEY", "test")

    def offline(url, **k):
        raise cg.CoinGeckoError(0, url, "tests run offline")
    monkeypatch.setattr(cg._session, "get", offline)
    monkeypatch.setattr(llm, "SPENT", DailyMeter(tmp_path / "usd.json"))
    from actuary import narratives, watcher
    monkeypatch.setattr(narratives, "_last", None)
    from actuary.dd import story
    monkeypatch.setattr(story._x, "get", lambda url, **k: offline(url))
    monkeypatch.setattr(story, "AI_DIR", tmp_path / "lore")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    story._plain.clear()
    monkeypatch.setattr(watcher.rpc._session, "post", offline)
    for cache in (api._live, watcher._prices, watcher._meta, watcher._balances):
        cache.clear()
