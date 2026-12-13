"""Moves tests: replay real CoinGecko responses recorded 2026-12-12 (no live calls).

Fixture: actuary/moves/testdata/moves.json, keys "path?params". Timestamps in it are
shifted so the recording looks fresh ("2 min ago" stays "2 min ago").
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from actuary import cg, llm, moves, survival
from actuary.contracts import MoveEvent, Source, SurvivalOdds, TokenRef
from actuary.moves import _common, detect, explain, notes

FIXTURE = Path(__file__).resolve().parent.parent / "actuary" / "moves" / "testdata" / "moves.json"
RAGE = "AShuGx4XeDNja4hKx3emdQoXD2PfrzPiMbhFHnmWpump"   # pump.fun graduate, onchain only
XHYPE = "7ga6rtE9qSb3wdEiDCpTu2kHqoGVfT52jD8ign1rYTvx"  # listed on CoinGecko (xhype-3)
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")


def _shift(obj, delta: timedelta):
    if isinstance(obj, dict):
        return {k: _shift(v, delta) for k, v in obj.items()}
    if isinstance(obj, list):
        if len(obj) == 6 and isinstance(obj[0], int) and obj[0] > 1_600_000_000:   # OHLCV candle
            return [obj[0] + int(delta.total_seconds())] + obj[1:]
        return [_shift(v, delta) for v in obj]
    if isinstance(obj, str) and _ISO.match(obj):
        dt = _common.parse_ts(obj)
        if dt:
            return (dt + delta).isoformat().replace("+00:00", "Z")
    return obj


@pytest.fixture
def replay(monkeypatch, tmp_path):
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    delta = datetime.now(timezone.utc) - datetime.fromisoformat(raw["recorded_at"])
    data = _shift(raw["cg"], delta)
    calls: list[str] = []

    def fake_get(path, params=None, retries=4):
        key = path + "?" + json.dumps(params or {}, sort_keys=True)
        calls.append(key)
        if key not in data:
            raise cg.CoinGeckoError(404, path, "not in fixture")
        return json.loads(json.dumps(data[key]))

    monkeypatch.setattr(cg, "get", fake_get)
    monkeypatch.setattr(_common, "MOVES_DIR", tmp_path)
    monkeypatch.setattr(detect, "STATE_PATH", tmp_path / "seen.json")
    monkeypatch.setattr(detect, "TOP_POOL_PATH", tmp_path / "top_pools.json")
    _common.clear_cache()

    def no_llm(*a, **k):
        raise RuntimeError("ANTHROPIC_API_KEY is not set")

    monkeypatch.setattr(llm, "write", no_llm)
    monkeypatch.setattr(survival, "get_survival_odds", lambda t: SurvivalOdds(
        token=t, cohort_label="Solana pump.fun graduates", cohort_size=1000, alive_at={30: 0.2},
        median_lifespan_days=5.0, age_days=1.0, conditional_alive={7: 0.6, 30: 0.3},
        sources=[Source("cohort table", "coingecko-api:/onchain/pools/megafilter")]))
    yield calls
    _common.clear_cache()


def _event(addr: str, symbol: str, pct: float, window: str = "1h", cgid: str | None = None) -> MoveEvent:
    return MoveEvent(token=TokenRef("solana", addr, symbol=symbol, coingecko_id=cgid), pct_change=pct,
                     window=window, price_usd=0.0002)


# ---------------------------------------------------------------- detection

def test_detect_market_wide(replay):
    events = moves.detect_moves(threshold_pct=20.0)
    assert events, "recorded gainers/trending pools contain moves past 20%"
    assert all(abs(e.pct_change) >= 20 for e in events)
    by_addr = {e.token.address: e for e in events}
    assert RAGE in by_addr and by_addr[RAGE].window == "1h" and by_addr[RAGE].token.symbol == "RAGEPROMPT"
    xh = by_addr[XHYPE]           # came from /coins/top_gainers_losers, mapped to its Solana mint
    assert xh.token.coingecko_id == "xhype-3" and xh.token.network == "solana"
    assert len(by_addr) == len(events), "one event per token"
    order = {"1h": 0, "6h": 1, "24h": 2}
    assert [order[e.window] for e in events] == sorted(order[e.window] for e in events)
    assert not any(e.token.address in detect.SKIP_ADDRESSES for e in events)


def test_detect_dedupes_across_polls(replay):
    first = moves.detect_moves()
    assert first
    assert moves.detect_moves() == []                      # same moves are not reported twice
    assert moves.detect_moves(dedupe=False)                # on-demand check bypasses state
    state = json.loads(detect.STATE_PATH.read_text())
    old = (datetime.now(timezone.utc) - timedelta(hours=detect.COOLDOWN_H + 1)).isoformat()
    detect.STATE_PATH.write_text(json.dumps({k: {**v, "at": old} for k, v in state.items()}))
    assert len(moves.detect_moves()) == len(first)         # cooldown over -> reported again


def test_dedupe_growth_rule(tmp_path, monkeypatch):
    monkeypatch.setattr(detect, "STATE_PATH", tmp_path / "seen.json")
    t = TokenRef("solana", "MINT", symbol="X")
    now = datetime.now(timezone.utc)
    assert len(detect.emit([detect._Cand(t, 1.0, {"1h": 25.0})], 20, now=now)) == 1
    assert detect.emit([detect._Cand(t, 1.0, {"1h": 30.0})], 20, now=now + timedelta(minutes=5)) == []
    grown = detect.emit([detect._Cand(t, 1.0, {"1h": 25.0, "6h": 60.0})], 20, now=now + timedelta(minutes=10))
    assert len(grown) == 1 and grown[0].window == "1h"     # 60 >= 1.5*25 and >= 25+20
    flipped = detect.emit([detect._Cand(t, 1.0, {"1h": -35.0})], 20, now=now + timedelta(minutes=15))
    assert len(flipped) == 1 and flipped[0].pct_change == -35.0


def test_detect_token_list(replay):
    toks = [TokenRef("solana", RAGE), TokenRef("solana", XHYPE)]
    events = moves.detect_moves(toks, threshold_pct=20.0, dedupe=False)
    got = {e.token.address: e for e in events}
    assert set(got) == {RAGE, XHYPE}
    assert got[XHYPE].token.coingecko_id == "xhype-3"
    assert all(e.price_usd > 0 for e in events)
    assert any("/tokens/multi/" in c for c in replay)      # top pools found in one batched call
    assert any("/pools/multi/" in c for c in replay)       # prices read in one batched call
    assert not any(c.endswith('/pools?{"page": 1}') for c in replay)


def test_on_demand_threshold_zero(replay):
    toks = [TokenRef("solana", RAGE), TokenRef("solana", XHYPE)]
    a = [e for e in moves.detect_moves(toks, threshold_pct=0) if e.token.address == RAGE]
    b = [e for e in moves.detect_moves(toks, threshold_pct=0) if e.token.address == RAGE]  # asking twice answers
    assert [(e.window, e.pct_change) for e in a] == [(e.window, e.pct_change) for e in b]
    assert {e.window for e in a} == {"1h", "6h", "24h"}
    assert not detect.STATE_PATH.exists()
    biggest = max(a, key=lambda e: abs(e.pct_change))   # what interfaces.tools.move_for does
    assert abs(biggest.pct_change) >= abs(next(e for e in a if e.window == "1h").pct_change)


# ---------------------------------------------------------------- explanation

def test_explain_onchain_token(replay):
    note = moves.explain_move(_event(RAGE, "RAGEPROMPT", 240.23))
    assert note.is_stub is False
    labels = [f.label for f in note.drivers]
    assert any(l.startswith("Sector: Pump Fun") for l in labels)
    assert "Launchpad graduation" in labels
    assert any(l.startswith("Buys vs sells (1h") for l in labels)
    assert any(l.startswith("Volume") for l in labels)
    assert all(f.source.url.startswith("https://") for f in note.drivers)
    assert note.survival_context and "dies 40% within 7 days" in note.survival_context
    assert note.markdown.startswith("*RAGEPROMPT*") and "+240.2% in 1h" in note.markdown
    assert "](https://www.geckoterminal.com/" in note.markdown
    assert len(note.sources) == len({s.url for s in note.sources})


def test_explain_listed_token_uses_coingecko_category(replay):
    note = moves.explain_move(_event(XHYPE, "xHYPE", 40.36, cgid="xhype-3"))
    sector = [f for f in note.drivers if f.label.startswith("Sector:")]
    assert sector and sector[0].source.url.startswith("https://www.coingecko.com/en/categories/")
    assert "vs xHYPE" in sector[0].value


def test_large_trades_driver(replay, monkeypatch):
    monkeypatch.setattr(explain, "LARGE_TRADE_MIN_USD", 50)
    monkeypatch.setattr(explain, "LARGE_TRADE_RESERVE_SHARE", 0.0)
    ctx = explain.Context(_event(XHYPE, "xHYPE", 40.36, window="24h", cgid="xhype-3"))
    facts = explain.trade_facts(ctx)
    big = [f for f in facts if f.label.startswith("Large trades")]
    assert big and "largest" in big[0].value and big[0].source.url.startswith("https://solscan.io/tx/")
    assert any(f.label.startswith("Buy vs sell volume") for f in facts)


def test_coin_insights_driver(replay):
    ev = MoveEvent(token=TokenRef("coingecko", "solana", symbol="SOL", coingecko_id="solana"),
                   pct_change=21.0, window="24h", price_usd=57.6)
    facts = explain.insight_facts(explain.Context(ev))
    assert facts and facts[0].label.startswith("CoinGecko AI insight")
    assert facts[0].source.url == "https://www.coingecko.com/en/coins/solana"


def test_driver_failure_degrades(replay):
    note = moves.explain_move(_event("UnknownMint1111111111111111111111111111111", "NOPE", 30.0))
    assert note.is_stub is False and note.markdown.startswith("*NOPE*")


# ---------------------------------------------------------------- note writing

def test_number_guard():
    src = '{"value": "$185.3k vs $40.2k (4.6x)", "change": "+12.3%"}'
    assert notes.numbers_ok("*X* +12.3%: volume $185.3k, 4.6x [src](https://x.io/a/999)", src)
    assert notes.numbers_ok("volume $185k", src)                 # shortened input number
    assert not notes.numbers_ok("volume $185.3k, holders 7,777", src)


def test_llm_output_used_only_when_grounded(monkeypatch):
    ev = _event(RAGE, "RAGE_X", 50.0)
    f = explain.Fact("Volume spike (1h)", "$10.0k vs $2.0k average (5.0x)",
                     explain.Source("pool", "https://www.geckoterminal.com/solana/pools/P"))
    good = "*RAGE\\_X* +50.0% in 1h\n• Volume $10.0k, 5.0x its average [pool](https://www.geckoterminal.com/solana/pools/P)"
    monkeypatch.setattr(llm, "write", lambda *a, **k: good)
    assert notes.write_note(ev, [f], None) == (good, True)
    monkeypatch.setattr(llm, "write", lambda *a, **k: good + "\n• 93% of holders are bots")
    text, used = notes.write_note(ev, [f], None)
    assert not used and text.startswith("*RAGE\\_X*")             # template, symbol escaped for Telegram


def test_format_helpers():
    assert _common.fmt_pct(6868.8) == "+6,869%" and _common.fmt_pct(-12.34) == "-12.3%"
    assert _common.fmt_usd(185311.4) == "$185.3k" and _common.fmt_usd(2.3e6) == "$2.30M"
    assert _common.fmt_price(0.00017852) == "$0.0001785"
    assert _common.md("a_b*c") == "a\\_b\\*c"
