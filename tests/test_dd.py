"""dd tests: replay recorded CoinGecko responses (tests/fixtures/dd/*.json, made with
`python -m actuary.dd.record`). No live API or LLM calls."""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

import pytest

from actuary import cg, dd, llm
from actuary.contracts import InsuranceQuote, Source, SurvivalOdds, TokenRef
from actuary.dd import api, facts, memo, resolve
from actuary.dd.record import key

FIXTURES = Path(__file__).parent / "fixtures" / "dd"
BONK = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
TIMMY = "TiMSdJrkVwUpeEWJpuqRvHt4wVS7uH77LbNPGGVJXNw"
TENEO = "9TgEPgYkzwYHfm4fE7wuuYCqg5pAtKnb1dpq9pLgPCZZ"


def fake_odds(token: TokenRef) -> SurvivalOdds:
    return SurvivalOdds(token=token, cohort_label="test cohort", cohort_size=1234, alive_at={30: 0.3, 90: 0.12},
                        median_lifespan_days=8.0, age_days=2.0, conditional_alive={7: 0.6, 30: 0.33}, drop_half={7: 0.5, 30: 0.8},
                        hazard_flags=["mint live"], sources=[Source("cohort", "https://www.geckoterminal.com/solana/pools")])


def fake_quote(token: TokenRef, coverage_usd: float, days: int = 30) -> InsuranceQuote:
    return InsuranceQuote(token=token, coverage_usd=coverage_usd, days=days, death_prob=0.4,
                          premium_usd=400.0, explanation="test")


@pytest.fixture
def replay(monkeypatch, tmp_path):
    """Load a fixture and route cg.get to it. Returns a list that collects unmatched calls."""
    misses: list[str] = []

    def load(name: str) -> dict:
        fx = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
        calls = fx["calls"]

        def fake_get(path, params=None, retries=4):
            k = key(path, params)
            if "trending" in path:                    # changes by the minute, tested in test_story.py
                raise cg.CoinGeckoError(0, path, "not recorded")
            if k not in calls:
                misses.append(k)
                raise cg.CoinGeckoError(404, path, "not in fixture")
            v = calls[k]
            if isinstance(v, dict) and "__error__" in v:
                raise cg.CoinGeckoError(v["__error__"], path, "recorded error")
            return v

        monkeypatch.setattr(cg, "get", fake_get)
        monkeypatch.setattr(facts, "now_utc", lambda: datetime.fromisoformat(fx["recorded_at"]))
        return fx

    monkeypatch.setattr(api, "CACHE_DIR", tmp_path / "dd_cache")
    monkeypatch.setattr(dd.survival, "get_survival_odds", fake_odds)
    monkeypatch.setattr(dd.survival, "quote_insurance", fake_quote)
    monkeypatch.setenv("DD_NO_LLM", "1")
    load.misses = misses
    return load


def _fact(m, label_start):
    return next(f for f in m.facts if f.label.startswith(label_start))


# ---------------- resolve ----------------

def test_resolve_ticker_picks_most_liquid_and_notes_alternatives(replay):
    replay("bonk")
    res = resolve.resolve("BONK")
    assert res.token.address == BONK and res.token.coingecko_id == "bonk" and res.token.network == "solana"
    assert res.alternatives and "most liquid" in res.note
    assert dd.resolve_token("$bonk").address == BONK
    assert not replay.misses


def test_resolve_mint_address_unlisted(replay):
    replay("fresh_unlisted")
    t = dd.resolve_token(TENEO)
    assert t.address == TENEO and t.network == "solana" and t.coingecko_id is None and t.symbol == "TENEO"


def test_resolve_by_pools_when_not_listed(monkeypatch):
    pool = lambda base, liq: {"attributes": {"name": "ZZZ / SOL", "reserve_in_usd": str(liq)},
                              "relationships": {"base_token": {"data": {"id": f"solana_{base}"}}}}
    monkeypatch.setattr(api, "coins_list", lambda: [])
    monkeypatch.setattr(api, "search", lambda q: {"coins": []})
    monkeypatch.setattr(api, "search_pools", lambda q, n=None: [pool("A" * 44, 500), pool("B" * 44, 9000),
                                                                pool("B" * 44, 1000)])
    monkeypatch.setattr(api, "onchain_token", lambda n, a: None)
    res = resolve.resolve("zzz")
    assert res.token.address == "B" * 44 and res.alternatives and "2 unlisted tokens" in res.note


def test_resolve_unknown_raises(monkeypatch):
    monkeypatch.setattr(api, "coins_list", lambda: [])
    monkeypatch.setattr(api, "search", lambda q: {"coins": []})
    monkeypatch.setattr(api, "search_pools", lambda q, n=None: [])
    with pytest.raises(dd.TokenNotFound):
        dd.resolve_token("nosuchtokenxyz")


# ---------------- memos from fixtures ----------------

@pytest.mark.parametrize("name,address", [("bonk", BONK), ("small_listed", TIMMY), ("fresh_unlisted", TENEO)])
def test_memo_shape(replay, name, address):
    fx = replay(name)
    m = dd.build_memo(fx["query"], fx["network"])
    assert not m.is_stub and m.token.address == address
    assert m.markdown.startswith("*Odds (")                 # survival line first
    assert "1,234 past tokens" in m.markdown.split("\n")[0]
    assert "nsurance" not in m.markdown and m.quote.premium_usd == 400.0
    assert len(m.markdown) < 4096                              # one Telegram message
    for f in m.facts:                                          # every figure has a source
        assert f.source.url.startswith(("https://www.coingecko.com", "https://www.geckoterminal.com", "coingecko-api:"))
    # every bullet in the body ends with a source
    body = m.markdown.split("*Red flags", 1)[1]
    for line in body.splitlines():
        if line.startswith("- "):
            assert re.search(r"(\[src\]\(https://[^)]+\)|\(coingecko-api:.+\))$", line), line
    assert not replay.misses


def test_bonk_facts(replay):
    replay("bonk")
    m = dd.build_memo("BONK")
    assert re.fullmatch(r"\$0\.0000018\d", _fact(m, "Price").value)
    assert re.fullmatch(r"\$16\d\.\d\dM \(rank #158\)", _fact(m, "Market cap").value)
    assert _fact(m, "Mint authority").value == "revoked"
    assert _fact(m, "Holders").value == "1,015,316"
    assert _fact(m, "Rank in Solana Meme").value.startswith("#3 ")
    assert _fact(m, "Token age").value.startswith("1,445 days")
    assert any(f.label == "Red flag: Far below ATH" for f in m.facts)


def test_fresh_unlisted_flags(replay):
    replay("fresh_unlisted")
    m = dd.build_memo(TENEO)
    labels = {f.label for f in m.facts}
    assert {"Red flag: Brand new", "Red flag: Whale", "Red flag: Possible wash trading"} <= labels
    assert "61.7% excluding LP" in _fact(m, "Top-10 holder share").value
    assert any(f.label.startswith("Median liquidity") for f in m.facts)       # similar-age comparables
    assert "CoinGecko](" not in m.markdown                                    # not listed: no CG link


def test_small_listed_gets_onchain_comparables(replay):
    replay("small_listed")
    m = dd.build_memo("timmy")
    assert _fact(m, "Rank in Solana Meme").value.startswith("outside")
    assert any(f.label.startswith("Median liquidity") for f in m.facts)
    assert any(f.label == "Red flag: Low trust score" for f in m.facts)


def test_survival_failure_still_builds_memo(replay, monkeypatch):
    replay("bonk")
    def boom(token):
        raise RuntimeError("model not loaded")
    monkeypatch.setattr(dd.survival, "get_survival_odds", boom)
    m = dd.build_memo("BONK")
    assert m.survival is None and m.markdown.startswith("*Odds (BONK):* unavailable")


def test_memo_leads_with_halving(replay):
    replay("bonk")
    first = dd.build_memo("BONK").markdown.split("\n")
    assert "halves" in first[1] and "80% within 30 days" in first[1] and "67% within 30 days" in first[2]


@pytest.mark.parametrize("value, found", [(True, True), ("yes", True), (False, False), ("no", False), ("unknown", None)])
def test_honeypot_values_the_api_sends(value, found):
    from actuary.survival import model
    assert model.is_honeypot({"is_honeypot": value}) is found


def test_wrapped_sol_is_solana():
    from actuary.survival import WSOL, COIN_OF
    assert COIN_OF[WSOL] == "solana"


def test_stub_survival_is_labelled(replay, monkeypatch):
    replay("bonk")
    monkeypatch.setattr(dd.survival, "get_survival_odds",
                        lambda t: SurvivalOdds(**{**fake_odds(t).__dict__, "is_stub": True}))
    assert "placeholders" in dd.build_memo("BONK").markdown


# ---------------- LLM path ----------------

def _bonk_snapshot(replay):
    replay("bonk")
    return facts.gather(dd.resolve_token("BONK"))


def test_llm_body_used_when_it_only_uses_given_facts(replay, monkeypatch):
    snap = _bonk_snapshot(replay)
    price = next(f for f in snap.facts if f.label == "Price")
    good = f"Large, liquid meme coin.\n*Market*\n- Price {price.value} [src]({price.source.url})"
    monkeypatch.delenv("DD_NO_LLM")
    seen = {}
    def fake_write(system, user, max_tokens=4000, effort="low"):
        seen.update(effort=effort, user=user)
        return good
    monkeypatch.setattr(llm, "write", fake_write)
    md, how = memo.render(snap, fake_odds(snap.token), [], None)
    assert how == "llm" and md.endswith(good) and md.startswith("*Odds")
    assert seen["effort"] == "low" and price.value in seen["user"]


@pytest.mark.parametrize("bad", [
    "- Price $0.00000999 [src](https://www.coingecko.com/en/coins/bonk)",      # invented number
    "- Price $0.00000188 [src](https://evil.example.com/x)",                   # unknown link
])
def test_llm_body_rejected_falls_back_to_template(replay, monkeypatch, bad):
    snap = _bonk_snapshot(replay)
    monkeypatch.delenv("DD_NO_LLM")
    monkeypatch.setattr(llm, "write", lambda *a, **k: bad)
    md, how = memo.render(snap, fake_odds(snap.token), [], None)
    assert how.startswith("llm output rejected") and bad not in md and "*Red flags" in md


def test_llm_unavailable_falls_back(replay, monkeypatch):
    snap = _bonk_snapshot(replay)
    monkeypatch.delenv("DD_NO_LLM")
    def no_key(*a, **k):
        raise TypeError("Could not resolve authentication method")
    monkeypatch.setattr(llm, "write", no_key)
    md, how = memo.render(snap, fake_odds(snap.token), [], None)
    assert how == "llm unavailable: TypeError" and "*Market*" in md


# ---------------- formatting ----------------

def test_formatting():
    from actuary.dd.fmt import esc, pct, share, usd
    assert [usd(x) for x in (1.88e-06, 0.5, 1234, 165_420_000, 2.1e9)] == \
        ["$0.00000188", "$0.500", "$1.2K", "$165.42M", "$2.10B"]
    assert pct(10.36) == "+10.4%" and pct(None) == "n/a" and share(0.093) == "9%" and share(0.004) == "0.4%"
    assert esc("bonk_inu *x*") == "bonk\\_inu \\*x\\*"
