"""Offline tests for the survival part (no API calls)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from actuary import cg, survival
from actuary.contracts import SurvivalOdds, InsuranceQuote, TokenRef
from actuary.survival import model as M

DAY = 86400


def series(vols, closes=None, start=date(2026, 1, 1)):
    closes = closes or [1.0 if v else None for v in vols]
    return M.Daily(start, list(vols), list(closes))


def dead_now(vols, closes=None, complete=None):
    return M.dead_now(M.dead_days(series(vols, closes)), len(vols) if complete is None else complete)


# ---------------- death rule ----------------

def test_dead_means_the_last_week_not_some_week_long_ago():
    assert dead_now([50_000] * 5 + [0] * 7)
    assert not dead_now([5_000] * 5 + [0] * 30 + [5_000] * 5)      # the BTC / NEAR / RIVER bug
    assert not dead_now([50_000] * 5 + [0] * 6)                    # six quiet days are not enough
    assert not dead_now([10, 0, 0])                                # too young to tell


def test_todays_partial_day_can_prove_life_but_not_death():
    assert not dead_now([50_000] * 5 + [0] * 7 + [9_000], complete=12)
    assert not dead_now([50_000] * 5 + [0] * 6 + [0], complete=11)


def test_rug_counts_as_dead_even_with_volume():
    assert dead_now([100_000] * 3 + [20_000] * 10, [1.0, 2.0, 1.5] + [0.01] * 10)


def test_gaps_in_coingecko_charts_are_unknown_not_dead():
    s = series([5_000] * 5 + [0] * 10 + [5_000], [1.0] * 5 + [None] * 10 + [1.0])
    assert not any(M.dead_days(s, gaps_unknown=True)) and any(M.dead_days(s))


def test_outcome_counts_deaths_halvings_and_drops_unfinished_windows():
    close = [1.0] * 10 + [0.4] + [1.0] * 40
    starts = [False] * len(close)
    assert M.outcome(close, starts, 5, 7, 1.0) == (False, True)    # halved for a day
    assert M.outcome(close, starts, 20, 7, 1.0) == (False, False)
    starts[25] = True
    assert M.outcome(close, starts, 20, 7, 1.0) == (True, True)    # dying counts as halving
    assert M.outcome(close, starts, 45, 7, 1.0) is None            # not over yet


def test_dust_trade_cannot_set_the_peak():
    # day 3 prints a crazy price on $1 of volume: must not count as peak
    vols = [10_000, 10_000, 10_000, 1, 10_000]
    closes = [1.0, 1.0, 1.0, 500.0, 0.9]
    assert M.dead_days(series(vols, closes)) == [False, False, False, True, False]


def test_alive_until_forces_bonding_curve_phase_alive():
    s = series([0] * 5 + [5_000] * 3)
    assert M.dead_days(s, alive_until=5)[:5] == [False] * 5


def test_daily_series_places_candles_and_fills_gaps():
    born = datetime(2026, 1, 1, 15, tzinfo=timezone.utc)
    t0 = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())
    rows = [[t0 + 2 * DAY, 1, 1, 1, 0.5, 300.0], [t0, 1, 2, 1, 1.5, 9_000.0]]  # newest first
    s = M.daily_series(rows, born, today=date(2026, 1, 4))
    assert s.vol == [9_000.0, 0.0, 300.0, 0.0]
    assert s.close[:3] == [1.5, None, 0.5]


# ---------------- traits ----------------

def test_snapshot_flags():
    f = M.snapshot_flags({"mint_authority": "yes", "freeze_authority": "no",
                          "holders": {"distribution_percentage": {"top_10": "72.5"}},
                          "websites": [], "twitter_handle": "x"})
    assert f["mint_live"] and not f["freeze_live"] and f["top10_pct"] == 72.5 and f["has_socials"]
    assert M.snapshot_flags(None)["top10_pct"] is None


# ---------------- table math ----------------

def test_cell_odds_are_never_zero_and_never_shrink_with_time():
    cell = {"tokens": {"7": 50, "30": 50, "90": 50, "180": 3}, "n": {"7": 100, "30": 100, "90": 100, "180": 9},
            "died": {"7": 0, "30": 10, "90": 8, "180": 9}}
    odds = M.cell_odds(cell, "died")
    assert 0 < odds[7] < 0.02 and odds[90] == odds[30] and 180 not in odds       # 3 tokens prove nothing


def test_worth_ignores_dust_trades_and_empty_pools():
    s = series([5000, 5000, 5000, 1, 1], [1.0, 2.5, 0.4, 900.0, 900.0])
    kept, gone = M.Worth.of(s, False), M.Worth.of(s, True)
    assert kept.after(s, 0, 1, 1.0) == (2.5, True)
    assert kept.after(s, 0, 4, 1.0) == (0.4, True)                  # the 900.0 is a $1 trade, not a price
    assert gone.after(s, 0, 1, 1.0) == (2.5, True)                  # still sellable then
    assert gone.after(s, 0, 4, 1.0) == (0.0, True)                  # the pool was pulled: worth nothing
    assert kept.after(s, 2, 2, 0.4) == (1.0, False)                 # nobody traded: no new price


def test_money_needs_enough_tokens_and_is_never_certain():
    row = lambda tokens: {"tokens": tokens, "n": 40, "median": 0.3, "q3": 0.8, "up": 0, "doubled": 4}  # noqa: E731
    m = M.cell_money({"money": {"7": row(40), "30": row(29)}})
    assert list(m) == [7] and m[7]["typical"] == 0.3 and 0 < m[7]["up"] < 0.05


@pytest.mark.parametrize("name", ["solana", "listed"])
def test_committed_money_is_sane_and_holds_up_on_unseen_tokens(name):
    t = survival.load_table(name)
    for c in t["cells"].values():
        for m in M.cell_money(c).values():
            assert 0 <= m["typical"] <= m["best_quarter"] and 0 < m["doubled"] < 1 and 0 < m["up"] < 1
    for test in t["backtest_money"].values():
        for b in test.values():
            assert 0.4 < b["below"] < 0.6 and abs(b["doubled_pred"] - b["doubled_seen"]) < 0.08
    assert t["after_doubling"]["all"]["30"]["tokens"] >= M.MIN_TOKENS


def test_at_horizon_interpolates_and_says_when_it_stretches():
    odds = {7: 0.1, 30: 0.3, 90: 0.5}
    assert M.at_horizon(odds, 30) == (0.3, False)
    assert 0.1 < M.at_horizon(odds, 14)[0] < 0.3 and 0 < M.at_horizon(odds, 1)[0] < 0.1
    p, stretched = M.at_horizon(odds, 365)
    assert stretched and 0.5 < p < 1 and M.at_horizon({}, 30) is None


@pytest.mark.parametrize("name", ["solana", "listed"])
def test_committed_tables_are_sane(name):
    t = survival.load_table(name)
    assert t["curve"]["n"] >= 1000 and len(t["cells"]) >= 10
    for key, c in t["cells"].items():
        for h, n in c["n"].items():
            assert 0 <= c["died"][h] <= c["halved"][h] <= n, (key, h)
            assert c["tokens"][h] <= n


# ---------------- end to end with a fake fetch ----------------

def _fake_fetch(age_days: int, vols: list[float], info=None):
    now = datetime.now(timezone.utc)
    born = (now - timedelta(days=age_days)).replace(hour=0, minute=30)
    t0 = int(datetime(born.year, born.month, born.day, tzinfo=timezone.utc).timestamp())
    ohlcv = [[t0 + i * DAY, 1, 1, 1, 1.0, v] for i, v in enumerate(vols) if v][::-1]
    pool = {"type": "pool", "attributes": {"address": "POOL", "pool_created_at": born.isoformat()},
            "relationships": {"dex": {"data": {"id": "pumpswap"}}}}
    return {"notes": [], "token": {"launchpad_details": None}, "pools": [pool], "info": info,
            "chart": None, "ohlcv": ohlcv, "coingecko_id": None, "main_pool": "POOL"}


@pytest.fixture
def fake(monkeypatch):
    def install(d):
        monkeypatch.setattr(survival, "_fetch", lambda token: d)
    return install


def test_live_token_gets_real_odds(fake):
    fake(_fake_fetch(20, [50_000] * 21, info={"mint_authority": "yes", "freeze_authority": "no",
                                             "websites": ["x"], "holders": {}}))
    t = TokenRef("solana", "TEST", symbol="TST")
    o = survival.get_survival_odds(t)
    assert isinstance(o, SurvivalOdds) and not o.is_stub and o.status == "alive"
    assert o.cohort_size >= M.MIN_TOKENS and "Solana launches aged" in o.cohort_label
    assert 19 <= o.age_days <= 21
    for h, alive in o.conditional_alive.items():
        assert 0 < 1 - alive <= o.drop_half[h] < 1                 # halving includes dying
    assert any("mint authority" in f for f in o.hazard_flags)
    assert o.sources and all(s.url for s in o.sources)
    q = survival.quote_insurance(t, 1000, days=30)
    assert isinstance(q, InsuranceQuote) and not q.is_stub and q.available
    assert 0 < q.death_prob <= q.drop_half_prob < 1 and q.premium_usd > 0
    assert q.premium_usd == pytest.approx(min(1000, 1000 * q.death_prob * survival.LOADING), abs=0.01)


def test_dead_token_gets_no_odds_and_no_quote(fake):
    fake(_fake_fetch(40, [50_000] * 5 + [0] * 36))
    t = TokenRef("solana", "DEAD", symbol="RIP")
    o = survival.get_survival_odds(t)
    assert o.status == "dead" and o.conditional_alive == {} and any("DEAD RIGHT NOW" in f for f in o.hazard_flags)
    assert not survival.quote_insurance(t, 500).available


@pytest.mark.parametrize("status", [0, 429, 500])
def test_an_outage_is_never_odds(monkeypatch, status):
    """The WIF bug: CoinGecko down used to read as "97% likely to die"."""
    survival._cache.clear()
    answers = []

    def down(path, params=None):
        answers.append(path)
        raise cg.CoinGeckoError(status, path, "down")
    monkeypatch.setattr(cg, "get", down)
    t = TokenRef("solana", "WIF", symbol="WIF")
    for _ in range(2):                                             # and the failure is not cached
        with pytest.raises(cg.DataUnavailable):
            survival.get_survival_odds(t)
    assert len(answers) == 2
    with pytest.raises(cg.DataUnavailable):
        survival.quote_insurance(t, 500)


def test_a_token_coingecko_does_not_know_is_unknown(monkeypatch):
    survival._cache.clear()

    def missing(path, params=None):
        raise cg.CoinGeckoError(404, path, "no")
    monkeypatch.setattr(cg, "get", missing)
    o = survival.get_survival_odds(TokenRef("solana", "NOPE"))
    assert o.status == "unknown" and o.conditional_alive == {}


def test_fake_volume_does_not_buy_better_odds(fake):
    d = _fake_fetch(5, [9e6] * 6)
    d["token"]["total_reserve_in_usd"] = "100"
    fake(d)
    o = survival.get_survival_odds(TokenRef("solana", "WASH"))
    assert any("volume looks fake" in f for f in o.hazard_flags) and "$1k-10k" in o.cohort_label


def test_established_token_never_uses_launch_cohort(fake, monkeypatch):
    # 2-year-old token with deep liquidity but no CoinGecko history: low confidence, no pump odds
    d = _fake_fetch(800, [5e6] * 801)
    d["token"]["total_reserve_in_usd"] = "25000000.123"
    fake(d)
    t = TokenRef("solana", "OLD", symbol="OLD")
    o = survival.get_survival_odds(t)
    assert o.cohort_size == 0 and o.status == "unknown" and o.conditional_alive == {}
    assert any("LOW CONFIDENCE" in f for f in o.hazard_flags)
    q = survival.quote_insurance(t, 1000)
    assert q.premium_usd == 0 and q.explanation.startswith("NO QUOTE")


def test_young_big_liquidity_token_is_established(fake):
    d = _fake_fetch(30, [5e6] * 31)
    d["token"]["total_reserve_in_usd"] = "3000000"
    fake(d)
    o = survival.get_survival_odds(TokenRef("solana", "BIG"))
    assert "Solana launches" not in o.cohort_label


def _chart(age_days: int, vol: float, mcap: float) -> dict:
    now = datetime.now(timezone.utc)
    t0 = int((now - timedelta(days=age_days)).timestamp() * 1000)
    pts = range(t0, int(now.timestamp() * 1000), DAY * 1000)
    return {"prices": [[t, 1.0 if i % 2 else 1.3] for i, t in enumerate(pts)], "total_volumes": [[t, vol] for t in pts],
            "market_caps": [[t, mcap] for t in pts]}


@pytest.mark.skipif(survival.load_table("listed") is None, reason="listed table not fitted")
def test_old_listed_token_uses_listed_cohort_with_sane_odds(fake):
    d = _fake_fetch(30, [5e6] * 31)        # current pools are young...
    d["chart"] = _chart(1400, 2e7, 1.5e8)  # ...but CoinGecko history is ~4 years
    d["coingecko_id"] = "oldcoin"
    fake(d)
    t = TokenRef("solana", "OLDCG", symbol="OC")
    o = survival.get_survival_odds(t)
    assert "CoinGecko" in o.cohort_label and 1390 <= o.age_days <= 1401
    assert o.conditional_alive[30] >= 0.8   # established coins rarely die within a month
    assert o.curve_label and o.curve_label != o.cohort_label     # a different group, never mixed in
    q = survival.quote_insurance(t, 1000)
    assert 0 < q.premium_usd < 300


@pytest.mark.skipif(survival.load_table("listed") is None, reason="listed table not fitted")
def test_collapsed_but_trading_token_gets_no_forecast(fake):
    # the HNT case: 99%+ below its peak, still trading millions a day
    d = _fake_fetch(30, [5e6] * 31)
    d["chart"] = _chart(1400, 2e6, 3e7)
    d["chart"]["prices"] = [[t, 50.0 if i < 100 else 0.2] for i, (t, _) in enumerate(d["chart"]["prices"])]
    d["coingecko_id"] = "oldcoin"
    fake(d)
    t = TokenRef("solana", "FALLEN", symbol="FLN")
    o = survival.get_survival_odds(t)
    assert o.collapsed and o.conditional_alive == {}
    assert any("99.6% below its peak" in f and "still trades" in f for f in o.hazard_flags)
    q = survival.quote_insurance(t, 500)
    assert not q.available and "99.6% below its peak" in q.refusal


def test_stablecoin_gets_no_odds(fake):
    d = _fake_fetch(30, [5e6] * 31)
    d["chart"] = _chart(1400, 2e9, 6e10)
    d["chart"]["prices"] = [[t, 1.0] for t, _ in d["chart"]["prices"]]
    d["coingecko_id"] = "usd-coin"
    fake(d)
    o = survival.get_survival_odds(TokenRef("solana", "USDC", symbol="USDC"))
    assert o.status == "pegged" and o.conditional_alive == {}


def test_a_coin_with_a_very_different_price_is_not_this_token(monkeypatch):
    survival._cache.clear()
    d = _fake_fetch(20, [50_000] * 21)

    def get(path, params=None):
        if path.endswith("/info"):
            raise cg.CoinGeckoError(404, path, "no")
        if path.startswith("/coins/"):
            return _chart(1400, 2e7, 1.5e8)                        # about $1
        if "/ohlcv/" in path:
            return {"data": {"attributes": {"ohlcv_list": d["ohlcv"]}}}
        return {"data": {"attributes": {"price_usd": "130", "coingecko_coin_id": "lookalike"}}, "included": d["pools"]}
    monkeypatch.setattr(cg, "get", get)
    o = survival.get_survival_odds(TokenRef("solana", "REAL"))
    assert "Solana launches" in o.cohort_label and any("very different price" in f for f in o.hazard_flags)
