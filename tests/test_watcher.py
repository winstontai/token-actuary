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
from actuary.contracts import AfterDoubling, Holding, Source, SurvivalOdds, TokenRef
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


def _odds(p7_alive=0.8, p30_alive=0.6, stub=False, half30=0.5):
    return lambda t: SurvivalOdds(token=t, cohort_label="test cohort", cohort_size=500, alive_at={30: 0.3},
                                  median_lifespan_days=9.0, age_days=10.0,
                                  conditional_alive={7: p7_alive, 30: p30_alive}, drop_half={7: 0.3, 30: half30},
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
    assert by[GODS].severity == "watch"
    assert any("geckoterminal.com/solana/pools/" in s.url for s in by[GODS].sources)
    assert "halved or died within 30 days" in by[GODS].reason
    order = {"exit": 0, "warn": 1, "watch": 2}
    assert [order[w.severity] for w in ws] == sorted(order[w.severity] for w in ws)


def test_check_wallet_high_hazard_marks_exit(wallet, monkeypatch):
    monkeypatch.setattr(survival, "get_survival_odds", _odds(p7_alive=0.3, p30_alive=0.1, stub=True))
    gods = next(w for w in watcher.check_wallet(wallet) if w.token.address == GODS)
    assert gods.severity == "exit" and gods.prob_dead_within[7] == 0.7 and "70% chance it dies" in gods.short
    assert "[preliminary survival model]" in gods.reason


def test_a_token_that_could_not_be_checked_is_left_out_not_called_fine(wallet, monkeypatch):
    ok = _odds()

    def flaky(t):
        if t.address == GODS:
            raise cg.DataUnavailable("down")
        return ok(t)
    monkeypatch.setattr(survival, "get_survival_odds", flaky)
    assert GODS not in [w.token.address for w in watcher.check_wallet(wallet)]

    def down(t):
        raise cg.DataUnavailable("down")
    monkeypatch.setattr(survival, "get_survival_odds", down)
    with pytest.raises(cg.DataUnavailable):
        watcher.check_wallet(wallet)


def test_assess_thresholds():
    a = watcher.assess
    assert a(0.1, 0.2, {}) == ("watch", [])
    assert a(0.1, 0.2, {"liquidity_usd": 500.0})[0] == "exit"
    assert a(0.1, 0.2, {"liquidity_usd": 5_000.0})[0] == "warn"
    assert a(0.65, None, {})[0] == "exit" and a(0.4, None, {})[0] == "warn"
    assert a(None, 0.65, {}) == ("warn", ["half30"])
    assert a(0.1, 0.2, {"liquidity_usd": 60_000.0, "liq_trend": -0.6})[0] == "exit"
    # an old token with millions in its pools is not excused from a drained pool
    assert a(0.01, 0.1, {"liquidity_usd": 2.1e6, "age_days": 900.0, "liq_trend": -0.79})[0] == "exit"
    assert a(None, None, {}, "dead") == ("exit", ["dead"]) and a(None, None, {}, "collapsed")[0] == "warn"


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
        o.conditional_alive, o.drop_half, o.status, o.cohort_label = {}, {}, "collapsed", "no comparison: 99.6% below its peak"
        return o
    monkeypatch.setattr(survival, "get_survival_odds", fallen)
    by = {w.token.address: w for w in watcher.check_wallet(wallet)}
    assert by[GODS].severity == "warn" and by[GODS].prob_dead_within == {}
    assert "99.6% below its peak" in by[GODS].reason and "past tokens like it" not in by[GODS].reason


def test_check_wallet_skips_holdings_under_ten_dollars(wallet, monkeypatch):
    monkeypatch.setattr(watcher, "MIN_VALUE_USD", 10.0)
    value = {h.token.address: h.value_usd for h in watcher.get_holdings(wallet)}
    checked = [w.token.address for w in watcher.check_wallet(wallet)]
    assert GODS in checked and SPCX not in checked
    assert all(value[a] >= 10 for a in checked)


# ---------------------------------------------------------------- background scan

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


class Market:
    """A one-token wallet whose price, pools and odds the test controls."""

    def __init__(self, monkeypatch):
        self.memory, self.checks = {}, 0
        self.price, self.liquidity, self.amount, self.level = 50.0, 400_000.0, 100.0, "watch"
        self.pool_price = None                     # None: the pools agree with the price feed
        self.pools_down = False
        self.pool_liquidity = None
        monkeypatch.setattr(watcher, "get_holdings", self._holdings)
        monkeypatch.setattr(watcher, "_reserves", lambda mints, net: {m: self.liquidity for m in mints})
        monkeypatch.setattr(watcher, "_pools", self._pools)
        monkeypatch.setattr(watcher, "check_holding", self._check)
        monkeypatch.setattr(survival, "after_doubling", lambda t: AfterDoubling({7: 0.99, 30: 0.42}, 0.79, 101))

    def _holdings(self, wallet, network, ttl=60):
        value = None if self.price is None else self.price * self.amount
        symbol = "RUG" if value and value >= 10 else None       # dust carries no metadata
        return [Holding(TokenRef("solana", "RUGmint", symbol=symbol), self.amount, value)] if self.amount else []

    def _pools(self, token, ttl):
        if self.pools_down:
            raise cg.CoinGeckoError(500, "/pools", "down")
        price = self.price if self.pool_price is None else self.pool_price
        liq = self.liquidity if self.pool_liquidity is None else self.pool_liquidity
        return [{"attributes": {"reserve_in_usd": str(liq), "base_token_price_usd": price and str(price)}}]

    def _check(self, wallet, h):
        self.checks += 1
        return watcher.ExitWarning(token=h.token, wallet=wallet, severity=self.level, reason="r", prob_dead_within={},
                                   sources=[], is_stub=False, short="s")

    def scan(self, minutes, **now):
        self.__dict__.update(now)
        return [(a.kind, a.warning) for a in
                watcher.scan_wallet("W", "solana", self.memory, T0 + timedelta(minutes=minutes)).alerts]


@pytest.fixture
def market(monkeypatch):
    return Market(monkeypatch)


def test_big_holding_crash_is_reported_once(market):
    """$5,000 -> $50 used to stay silent because $50 is not dust."""
    assert market.scan(0) == [] and market.scan(10) == []
    ((kind, w),) = market.scan(20, price=0.5, liquidity=200.0)
    assert kind == "crash" and w.severity == "exit" and w.token.symbol == "RUG"
    assert "$5,000 is now $50.00" in w.reason and "-99.0%" in w.reason and "may not be able to sell" in w.reason
    assert all(market.scan(20 + 10 * i) == [] for i in range(1, 200))              # a day and a half of silence


def test_crash_to_dust_keeps_its_name(market):
    market.scan(0)
    ((_, w),) = market.scan(10, price=0.0001, liquidity=0.0)
    assert w.token.symbol == "RUG" and "now $0.01" in w.reason


def test_slow_bleed_is_measured_from_the_days_high(market):
    out = [market.scan(i * 60, price=50 * 0.9 ** i) for i in range(12)]
    hit = [i for i, x in enumerate(out) if x]
    assert hit == [7]                                                              # 0.9^7 = 48%: one alert


def test_a_second_halving_is_news_again(market):
    market.scan(0)
    assert market.scan(10, price=20.0) and market.scan(20) == []
    assert market.scan(30, price=9.0)[0][0] == "crash"


def test_price_gone_and_pool_empty_is_reported_at_once(market):
    market.scan(0)
    ((_, w),) = market.scan(10, price=None, liquidity=0.0)
    assert "no market price any more" in w.reason
    assert market.scan(20) == []


def test_price_gaps_and_bad_ticks_stay_silent(market):
    market.scan(0)
    assert market.scan(10, price=None, pool_price=50.0) == []                      # feed gap, pools are fine
    assert market.scan(20, price=0.01, pool_price=50.0) == []                      # bad tick
    assert market.scan(30, price=50.0, pool_price=None) == []
    assert market.scan(40, price=5000.0, pool_price=50.0) == []                    # tick up...
    assert market.scan(50, price=50.0) == []                                       # ...is not a crash back down


def test_a_gap_in_a_token_whose_pool_was_always_tiny_is_not_a_crash(market):
    market.scan(0, liquidity=600.0), market.scan(10)
    assert market.scan(20, price=None, pool_price=50.0) == []


def test_crash_during_an_outage_is_reported_afterwards(market):
    market.scan(0)
    assert market.scan(10, price=0.5, pools_down=True) == []
    assert market.scan(20, pools_down=False)[0][0] == "crash"


def test_selling_is_not_a_crash(market):
    market.scan(0)
    assert market.scan(10, amount=0.01) == [] and market.scan(20, amount=0) == []


def test_drained_liquidity_is_reported_once(market):
    market.scan(0, liquidity=10e6), market.scan(10)
    ((kind, w),) = market.scan(20, liquidity=2.1e6)
    assert kind == "drained" and "$10.00M to $2.10M" in w.reason
    assert market.scan(30) == []


def test_liquidity_the_pools_disagree_with_is_not_an_alert(market):
    market.scan(0)
    assert market.scan(10, liquidity=1_000.0, pool_liquidity=400_000.0) == []


def test_unchanged_warnings_are_never_repeated(market):
    market.level = "exit"
    assert [x for i in range(6 * 24 * 3) if (x := market.scan(i * 10))] == []      # /watch already showed it
    assert market.checks <= 14                                                     # and 3 days cost ~12 checks, not 432


def test_getting_worse_is_reported_once_per_level(market):
    said = []
    for i, level in enumerate(["watch", "warn", "warn", "watch", "warn", "exit", "warn", "exit", "exit"]):
        said += [w.severity for _, w in market.scan(i * 400, level=level)]
    assert said == ["warn", "exit"]                                                # flapping is not news


def test_a_fall_triggers_a_fresh_check_before_the_six_hours(market):
    market.scan(0), market.scan(10)
    assert market.checks == 1
    market.scan(20, price=35.0)
    assert market.checks == 2


def test_doubling_is_said_once_after_two_readings(market):
    market.scan(0), market.scan(60)
    assert market.scan(120, price=100.0) == []                                     # one reading proves nothing
    ((kind, w),) = market.scan(130)
    assert kind == "doubled" and w.short == "doubled"
    assert "$5,000 when I first saw it 2h" in w.reason and "now $10,000" in w.reason
    assert "101 past tokens that doubled, 79% had lost all" in w.reason and "worth $42" in w.reason
    assert market.scan(140) == [] and market.scan(150, price=90.0) == [] and market.scan(160, price=110.0) == []
    assert market.scan(170) == []                                                  # back over 2x is not news
    market.scan(180, price=210.0)
    assert market.scan(190)[0][1].short == "is up 4x"


def test_slow_doubling_over_weeks_counts(market):
    out = [x for i in range(20) if (x := market.scan(i * 1440, price=50 * 1.05 ** i))]
    assert [k for ((k, _),) in out] == ["doubled"]


def test_a_doubling_the_pools_do_not_back_is_not_reported(market):
    market.scan(0), market.scan(10, price=500.0, pool_price=50.0)
    assert market.scan(20) == []                                                   # the price feed is wrong
    market.scan(30, pool_price=None, pool_liquidity=100.0)
    assert market.scan(40) == []                                                   # nothing left in the pool to sell into


def test_buying_more_is_not_a_doubling_and_an_outage_only_delays_it(market, monkeypatch):
    market.scan(0), market.scan(10, amount=900.0)
    assert market.scan(20) == []
    market.scan(30, price=120.0, pools_down=True)
    assert market.scan(40) == []
    assert market.scan(50, pools_down=False)[0][0] == "doubled"


def test_a_doubling_silences_the_big_move_message(market):
    from actuary.contracts import MoveEvent
    market.scan(0), market.scan(10, price=110.0)
    assert market.scan(20)[0][0] == "doubled"
    ev = MoveEvent(token=TokenRef("solana", "RUGmint"), pct_change=120.0, window="1h", price_usd=1.0)
    assert not watcher.big_moves(market.memory, [("W", "solana")], [ev], T0 + timedelta(minutes=20))


def test_big_moves_are_said_once_a_day_and_not_after_a_crash(market):
    from actuary.contracts import MoveEvent
    ev = lambda pct: MoveEvent(token=TokenRef("solana", "RUGmint"), pct_change=pct, window="1h", price_usd=1.0)  # noqa: E731
    go = lambda minutes, pct: watcher.big_moves(market.memory, [("W", "solana")], [ev(pct)], T0 + timedelta(minutes=minutes))  # noqa: E731
    assert go(0, 40.0) and not go(10, 41.0) and not go(60, 55.0)
    assert go(70, 61.0)                                                            # grown by half again
    assert go(60 * 30, 40.0)                                                       # the next day
    market.scan(0), market.scan(10, price=0.5)
    assert not go(20, -99.0)


def test_real_usdc_address():
    from actuary.moves import detect
    usdc = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
    assert usdc in watcher.EXCLUDED and usdc in Path(detect.__file__).read_text(encoding="utf-8")
