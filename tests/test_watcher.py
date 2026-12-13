"""Watcher tests: replay a real active Solana wallet recorded 2026-12-12 (no live calls).

Fixture: actuary/moves/testdata/watcher.json: Solana RPC answers (zero balances
dropped), the onchain prices / token metadata seen for its mints, and pool + daily
OHLCV responses for three holdings (GODS, BEATDOG, SPCX).
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from actuary import cg, survival, watcher
from actuary.contracts import Holding, Source, SurvivalOdds, TokenRef
from actuary.moves import _common
from actuary.watcher import rpc

FIXTURE = Path(__file__).resolve().parent.parent / "actuary" / "moves" / "testdata" / "watcher.json"
GODS = "8nV3xKVvhX7KVnoxVN93ahcvFSecrWovturHggMHruQn"
BEATDOG = "3hKz68dudLPWqhnW5TVuEQ2j9PgEyGnTvJJyYJxG37fq"
SPCX = "SPCXxcqXj6e5dJDVNovHN8744zkbhM2bYudU45BimGb"
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")


def _shift(obj, delta: timedelta):
    if isinstance(obj, dict):
        return {k: _shift(v, delta) for k, v in obj.items()}
    if isinstance(obj, list):
        if len(obj) == 6 and isinstance(obj[0], int) and obj[0] > 1_600_000_000:
            return [obj[0] + int(delta.total_seconds())] + obj[1:]
        return [_shift(v, delta) for v in obj]
    if isinstance(obj, str) and _ISO.match(obj):
        dt = _common.parse_ts(obj)
        if dt:
            return (dt + delta).isoformat().replace("+00:00", "Z")
    return obj


def _odds(p7_alive=0.8, p30_alive=0.6, stub=False):
    return lambda t: SurvivalOdds(token=t, cohort_label="test cohort", cohort_size=500, alive_at={30: 0.3},
                                  median_lifespan_days=9.0, age_days=10.0,
                                  conditional_alive={7: p7_alive, 30: p30_alive},
                                  sources=[Source("cohort table", "coingecko-api:/onchain/pools/megafilter")],
                                  is_stub=stub)


@pytest.fixture
def wallet(monkeypatch, tmp_path):
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    delta = datetime.now(timezone.utc) - datetime.fromisoformat(raw["recorded_at"])
    data = _shift(raw["cg"], delta)
    prices, meta = raw["token_prices"], raw["token_meta"]

    def fake_get(path, params=None, retries=4):
        if path.startswith("/onchain/simple/networks/solana/token_price/"):
            mints = path.rsplit("/", 1)[1].split(",")
            return {"data": {"attributes": {"token_prices": {m: prices[m] for m in mints if m in prices}}}}
        if path.startswith("/onchain/networks/solana/tokens/multi/"):
            mints = path.rsplit("/", 1)[1].split(",")
            return {"data": [{"attributes": meta[m]} for m in mints if m in meta]}
        if path == "/simple/token_price/solana":
            return {}
        key = path + "?" + json.dumps(params or {}, sort_keys=True)
        if key not in data:
            raise cg.CoinGeckoError(404, path, "not in fixture")
        return json.loads(json.dumps(data[key]))

    def fake_rpc(method, params, retries=3):
        return json.loads(json.dumps(raw["rpc"][method + json.dumps(params, sort_keys=True)]))

    monkeypatch.setattr(cg, "get", fake_get)
    monkeypatch.setattr(rpc, "call", fake_rpc)
    monkeypatch.setattr(watcher, "LIQ_PATH", tmp_path / "liquidity.json")
    monkeypatch.setattr(watcher, "MIN_VALUE_USD", 1.0)   # the recorded wallet's test tokens are worth a few dollars
    monkeypatch.setattr(survival, "get_survival_odds", _odds())
    _common.clear_cache()
    yield raw["wallet"]
    _common.clear_cache()


def test_get_holdings(wallet):
    hs = watcher.get_holdings(wallet)
    assert len(hs) > 100                                   # real wallet with many memecoins
    by = {h.token.address: h for h in hs}
    assert by[GODS].token.symbol == "GODS" and by[GODS].value_usd == pytest.approx(131.75, rel=0.01)
    sol = by[rpc.WSOL_MINT]
    assert sol.token.symbol == "SOL" and sol.amount == pytest.approx(0.0572, rel=0.01)
    vals = [h.value_usd for h in hs if h.value_usd is not None]
    assert vals == sorted(vals, reverse=True) and hs[0].token.address == GODS
    assert all(h.amount > 0 for h in hs)


def test_get_holdings_rejects_other_networks():
    with pytest.raises(ValueError):
        watcher.get_holdings("0xabc", network="eth")


def test_check_wallet(wallet):
    ws = watcher.check_wallet(wallet)
    by = {w.token.address: w for w in ws}
    assert rpc.WSOL_MINT not in by                         # SOL / stables are not checked
    assert all(w.is_stub is False and w.wallet == wallet for w in ws)
    assert all(w.prob_dead_within == {7: 0.2, 30: 0.4} for w in ws)
    # GODS: day ~67, yesterday's volume ~1% of its peak day, price ~-87% from high -> warn
    g = by[GODS]
    assert g.severity == "warn" and "of peak day" in g.reason and "from 90-day high" in g.reason
    assert any("geckoterminal.com/solana/pools/" in s.url for s in g.sources)
    # SPCX: deep liquidity, volume 35% of peak, -18% from high: nothing triggers
    assert by[SPCX].severity == "watch"
    # BEATDOG: day 1, $14k liquidity: volume-vs-peak is not judged yet
    assert by[BEATDOG].severity == "watch" and "day 1" in by[BEATDOG].reason
    order = {"exit": 0, "warn": 1, "watch": 2}
    assert [order[w.severity] for w in ws] == sorted(order[w.severity] for w in ws)


def test_check_wallet_high_hazard_marks_exit(wallet, monkeypatch):
    monkeypatch.setattr(survival, "get_survival_odds", _odds(p7_alive=0.3, p30_alive=0.1, stub=True))
    ws = watcher.check_wallet(wallet)
    gods = next(w for w in ws if w.token.address == GODS)
    assert gods.severity == "exit" and gods.prob_dead_within[7] == 0.7
    assert "[preliminary survival model]" in gods.reason
    spcx = next(w for w in ws if w.token.address == SPCX)   # $5M liquidity, ~183 days: established
    assert spcx.severity == "watch" and "established" in spcx.reason


def test_assess_thresholds():
    a = watcher.assess
    assert a(0.1, 0.2, {"liquidity_usd": 500.0})[0] == "exit"
    assert a(0.65, None, {})[0] == "exit"
    assert a(0.4, None, {})[0] == "warn"
    assert a(None, 0.65, {})[0] == "warn"
    young = {"age_days": 1.0, "vol_vs_peak": 0.01, "drawdown": 0.5, "liquidity_usd": 50_000.0}
    assert a(0.1, 0.2, young)[0] == "watch"                 # launch-day peak always fades
    old = {**young, "age_days": 10.0}
    assert a(0.1, 0.2, old)[0] == "warn"
    assert a(0.1, 0.2, {**old, "drawdown": 0.95})[0] == "exit"
    assert a(0.1, 0.2, {"liquidity_usd": 60_000.0, "liq_trend": -0.6})[0] == "exit"
    big = {"liquidity_usd": 5e6, "age_days": 400.0, "liq_trend": -0.3}
    assert a(0.9, 0.9, big) == ("watch", ["established", "p7", "p30", "liq_trend"])


def test_liquidity_trend_snapshots(tmp_path, monkeypatch):
    monkeypatch.setattr(watcher, "LIQ_PATH", tmp_path / "liq.json")
    t0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert watcher._liq_trend("M", 100_000.0, t0) == (None, None)
    trend, since = watcher._liq_trend("M", 40_000.0, t0 + timedelta(days=2))
    assert trend == pytest.approx(-0.6) and since == t0
    trend, _ = watcher._liq_trend("M", 40_000.0, t0 + timedelta(days=9))   # first snapshot aged out
    assert trend == pytest.approx(0.0)


def test_collapsed_token_warns_without_fake_probabilities(wallet, monkeypatch):
    def fallen(t):
        o = _odds()(t)
        o.conditional_alive, o.collapsed = {}, True
        return o
    monkeypatch.setattr(survival, "get_survival_odds", fallen)
    by = {w.token.address: w for w in watcher.check_wallet(wallet)}
    assert by[GODS].severity == "warn" and by[GODS].prob_dead_within == {}
    assert "past loss" in by[GODS].reason and "dead within" not in by[GODS].reason
    assert watcher.assess(None, None, {"liquidity_usd": 500.0}, True)[0] == "exit"   # other triggers still work


def test_check_wallet_skips_holdings_under_ten_dollars(wallet, monkeypatch):
    monkeypatch.setattr(watcher, "MIN_VALUE_USD", 10.0)
    value = {h.token.address: h.value_usd for h in watcher.get_holdings(wallet)}
    checked = [w.token.address for w in watcher.check_wallet(wallet)]
    assert GODS in checked and SPCX not in checked
    assert all(value[a] >= 10 for a in checked)


# ---------------------------------------------------------------- collapses

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


@pytest.fixture
def scan(monkeypatch, tmp_path):
    """scan(minutes, value, amount) -> collapse warnings for a one-token wallet."""
    monkeypatch.setattr(watcher, "SEEN_PATH", tmp_path / "seen.json")

    def go(minutes, value, amount=100.0, symbol="RUG"):
        held = [] if amount == 0 else [Holding(TokenRef("solana", "RUGmint", symbol=symbol), amount, value)]
        return watcher.find_collapses("W", "solana", held, T0 + timedelta(minutes=minutes))
    return go


def test_collapse_is_reported_once_with_the_remembered_name(scan):
    assert scan(0, 500.0) == []
    (w,) = scan(10, 0.5, symbol=None)                      # dust has no metadata any more
    assert w.severity == "exit" and w.token.symbol == "RUG" and w.prob_dead_within == {}
    assert "$500.00 to $0.5" in w.reason and "10 min" in w.reason and "-99.9%" in w.reason
    assert scan(20, 0.5) == []


def test_crash_over_several_scans_is_measured_from_the_high(scan):
    scan(0, 500.0), scan(10, 12.0)                         # 12 -> 9 alone would look like a small dip
    (w,) = scan(20, 9.0)
    assert "$500.00" in w.reason


def test_selling_or_drifting_is_not_a_collapse(scan):
    scan(0, 500.0)
    assert scan(10, 0.5, amount=0.1) == []                 # sold nearly all, price unchanged
    scan(20, 500.0)
    assert scan(30, None, amount=0) == []                  # sold everything
    scan(40, 10.5)
    assert scan(50, 9.5) == []                             # drifted under the limit
    assert scan(60, 0.01) == []                            # already dust: nothing to say


def test_missing_price_needs_several_scans(scan):
    scan(0, 500.0)
    assert scan(10, None) == [] and scan(20, None) == []
    assert scan(30, 500.0) == []                           # it was an API gap
    assert scan(40, None) == [] and scan(50, None) == []
    (w,) = scan(60, None)
    assert "no longer has a market price" in w.reason


def test_stale_memory_is_forgotten(scan):
    scan(0, 500.0)
    assert scan(60 * 24 * 8, 0.5) == []


def test_quiet_top_pool_alone_is_not_a_warning_when_odds_are_strong():
    quiet = {"age_days": 900.0, "vol_vs_peak": 0.01, "drawdown": 0.5, "liquidity_usd": 600_000.0}
    assert watcher.assess(0.004, 0.006, quiet)[0] == "watch"
    assert watcher.assess(None, None, quiet)[0] == "warn"                    # no odds: keep the warning
    assert watcher.assess(0.004, 0.006, {**quiet, "drawdown": 0.8})[0] == "warn"
