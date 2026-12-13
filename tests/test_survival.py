"""Offline tests for the survival part (no API calls)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from actuary import survival
from actuary.contracts import SurvivalOdds, InsuranceQuote, TokenRef
from actuary.survival import model as M

DAY = 86400


def series(vols, closes=None, start=date(2026, 1, 1)):
    closes = closes or [1.0 if v else None for v in vols]
    return M.Daily(start, list(vols), list(closes))


# ---------------- death rule ----------------

def test_never_traded_dies_on_launch_day():
    s = series([10, 0, 0, 0, 0, 0, 0, 0, 0, 0])
    assert M.lifetime(M.dead_days(s), complete_days=10) == (0, True)


def test_never_traded_but_too_young_is_censored():
    s = series([10, 0, 0])
    assert M.lifetime(M.dead_days(s), complete_days=3) == (0, False)


def test_dies_on_first_day_of_dead_run():
    vols = [50_000, 20_000, 5_000] + [100] * 10
    dur, died = M.lifetime(M.dead_days(series(vols)), complete_days=len(vols))
    assert (dur, died) == (3, True)


def test_short_quiet_spell_is_not_death():
    vols = [5_000] * 5 + [0] * 4 + [5_000] * 5
    dur, died = M.lifetime(M.dead_days(series(vols)), complete_days=len(vols))
    assert not died and dur == 13


def test_trailing_dead_run_shorter_than_threshold_is_censored_at_last_live_day():
    vols = [5_000] * 5 + [0] * 3
    assert M.lifetime(M.dead_days(series(vols)), complete_days=8) == (4, False)


def test_rug_counts_as_dead_even_with_volume():
    vols = [100_000] * 3 + [20_000] * 10
    closes = [1.0, 2.0, 1.5] + [0.01] * 10  # -99.5% from the 2.0 peak
    dur, died = M.lifetime(M.dead_days(series(vols, closes)), complete_days=13)
    assert (dur, died) == (3, True)


def test_dust_trade_cannot_set_the_peak():
    # day 3 prints a crazy price on $1 of volume: must not count as peak
    vols = [10_000, 10_000, 10_000, 1, 10_000]
    closes = [1.0, 1.0, 1.0, 500.0, 0.9]
    assert M.dead_days(series(vols, closes)) == [False, False, False, True, False]


def test_alive_until_forces_bonding_curve_phase_alive():
    s = series([0] * 5 + [5_000] * 3)
    assert M.dead_days(s, alive_until=5)[:5] == [False] * 5


def test_revival_detection():
    dead = [False] * 3 + [True] * 7 + [False] * 4
    assert M.revived_after_death(dead, 3)
    assert not M.revived_after_death([False] * 3 + [True] * 11, 3)


def test_daily_series_places_candles_and_fills_gaps():
    born = datetime(2026, 1, 1, 15, tzinfo=timezone.utc)
    t0 = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())
    rows = [[t0 + 2 * DAY, 1, 1, 1, 0.5, 300.0], [t0, 1, 2, 1, 1.5, 9_000.0]]  # newest first
    s = M.daily_series(rows, born, today=date(2026, 1, 4))
    assert s.vol == [9_000.0, 0.0, 300.0, 0.0]
    assert s.close[:3] == [1.5, None, 0.5]


# ---------------- traits ----------------

def test_buckets():
    assert M.vol_bucket(999) == "<$1k"
    assert M.vol_bucket(50_000) == "$10k-100k"
    assert M.vol_bucket(5e6) == ">$1M"
    assert M.price_bucket(series([1, 1, 1], [1.0, 1.5, 3.0])) == "pumped 2x+"
    assert M.price_bucket(series([1, 1, 1], [1.0, 0.6, 0.4])) == "halved"
    assert M.price_bucket(series([1, 0, 0], [1.0, None, None])) == "one-day"


def test_venue():
    assert M.venue("pumpswap") == "PumpSwap pool"
    assert M.venue("raydium-clmm") == "Raydium pool"
    assert M.venue("pump-fun", True, True) == "launchpad, graduated in 3d"
    assert M.venue("pump-fun", True, False) == "launchpad, not graduated in 3d"


def test_snapshot_flags():
    f = M.snapshot_flags({"mint_authority": "yes", "freeze_authority": "no",
                          "holders": {"distribution_percentage": {"top_10": "72.5"}},
                          "websites": [], "twitter_handle": "x"})
    assert f["mint_live"] and not f["freeze_live"] and f["top10_pct"] == 72.5 and f["has_socials"]
    assert M.snapshot_flags(None)["top10_pct"] is None


# ---------------- table math ----------------

COH = {"label": "test", "n": 1000, "max_followup_days": 100,
       "S": [1.0, 0.5, 0.4, 0.3, 0.2] + [0.1] * 96}


def test_conditional_survival():
    assert survival.conditional(COH, 1, 2) == pytest.approx(0.6)   # 0.3 / 0.5
    assert survival.conditional(COH, 4, 10) == pytest.approx(0.5)  # 0.1 / 0.2
    assert survival.conditional(COH, 99, 5) is None                # beyond the table
    assert survival.conditional({**COH, "n": 100}, 10, 5) is None  # 10 at risk < MIN_AT_RISK


def test_committed_tables_are_sane():
    t = survival.load_table("solana")
    assert t is not None, "run scripts/fit_survival.py"
    assert t["meta"]["n_tokens"] >= 1000
    for key, c in t["cohorts"].items():
        S = c["S"]
        assert all(a >= b - 1e-9 for a, b in zip(S, S[1:])), key  # non-increasing
        assert 0 <= S[-1] <= S[0] <= 1
        assert key == "all" or c["n"] >= t["meta"]["min_cohort"]


# ---------------- end to end with a fake fetch ----------------

def _fake_fetch(age_days: int, vols: list[float], info=None):
    now = datetime.now(timezone.utc)
    born = (now - timedelta(days=age_days)).replace(hour=0, minute=30)
    t0 = int(datetime(born.year, born.month, born.day, tzinfo=timezone.utc).timestamp())
    ohlcv = [[t0 + i * DAY, 1, 1, 1, 1.0, v] for i, v in enumerate(vols) if v][::-1]
    pool = {"type": "pool", "attributes": {"address": "POOL", "pool_created_at": born.isoformat()},
            "relationships": {"dex": {"data": {"id": "pumpswap"}}}}
    return {"errors": [], "token": {"launchpad_details": None}, "pools": [pool], "info": info,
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
    assert isinstance(o, SurvivalOdds) and not o.is_stub
    assert o.cohort_size >= 150 and 0 <= o.alive_at[30] <= 1
    assert 19 <= o.age_days <= 21
    assert any("mint authority" in f for f in o.hazard_flags)
    assert o.sources and all(s.url for s in o.sources)
    q = survival.quote_insurance(t, 1000, days=30)
    assert isinstance(q, InsuranceQuote) and not q.is_stub
    assert 0 <= q.death_prob <= 1
    assert q.premium_usd == pytest.approx(min(1000, 1000 * q.death_prob * survival.LOADING), abs=0.01)
    assert "loading" in q.explanation


def test_dead_token_is_uninsurable(fake):
    fake(_fake_fetch(40, [50_000] * 5 + [0] * 36))
    t = TokenRef("solana", "DEAD", symbol="RIP")
    o = survival.get_survival_odds(t)
    assert any("ALREADY DEAD" in f for f in o.hazard_flags)
    assert o.conditional_alive[30] == 0.0
    q = survival.quote_insurance(t, 500)
    assert q.death_prob == 1.0 and q.premium_usd == 500


def test_fetch_failure_degrades_to_broad_cohort(fake):
    fake({"errors": ["token lookup failed (CoinGeckoError)"], "token": {}, "pools": [], "info": None,
          "chart": None, "ohlcv": [], "coingecko_id": None})
    o = survival.get_survival_odds(TokenRef("solana", "NOPE"))
    assert not o.is_stub and o.cohort_size == survival.load_table("solana")["cohorts"]["all"]["n"]
    assert any("data gap" in f for f in o.hazard_flags)


def test_established_token_never_uses_launch_cohort(fake, monkeypatch):
    # 2-year-old token with deep liquidity but no CoinGecko history: low confidence, no pump odds
    d = _fake_fetch(800, [5e6] * 801)
    d["token"]["total_reserve_in_usd"] = "25000000.123"
    fake(d)
    t = TokenRef("solana", "OLD", symbol="OLD")
    o = survival.get_survival_odds(t)
    assert o.cohort_size == 0 and o.alive_at == {} and "LOW CONFIDENCE" in o.cohort_label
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
    return {"prices": [[t, 1.0] for t in pts], "total_volumes": [[t, vol] for t in pts],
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
    # the from-listing curve belongs to a different group than the odds, and the memo says so
    assert o.curve_label and o.curve_label != o.cohort_label and o.curve_size > o.cohort_size
    from types import SimpleNamespace
    from actuary.dd.memo import survival_block
    first, second = survival_block(SimpleNamespace(token=t), o, None).split("\n")[:2]
    assert f"{o.curve_size:,} past tokens" in first and o.cohort_label not in first
    assert o.cohort_label in second and "100%" not in second
    q = survival.quote_insurance(t, 1000)
    assert q.premium_usd < 300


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
    assert not any("ALREADY DEAD" in f for f in o.hazard_flags)
    q = survival.quote_insurance(t, 500)
    assert not q.available and "99%+" in q.refusal
