"""Calls every part's public API once. Stubs print [STUB]."""
import sys
sys.stdout.reconfigure(encoding="utf-8")
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from actuary import dd, moves, survival, watcher, cg
from actuary.contracts import TokenRef

def tag(x): return "[STUB]" if getattr(x, "is_stub", False) else "[REAL]"

print("coingecko ping:", cg.get("/ping"))
t = TokenRef(network="solana", address="DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263", symbol="BONK")
o = survival.get_survival_odds(t); print(tag(o), "survival", o.alive_at, o.cohort_label)
q = survival.quote_insurance(t, 1000); print(tag(q), "quote $", q.premium_usd)
m = dd.build_memo("BONK"); print(tag(m), "memo:\n", m.markdown)
for e in moves.detect_moves()[:1]:
    n = moves.explain_move(e); print(tag(n), "move:", n.markdown)
for w in watcher.check_wallet("11111111111111111111111111111111")[:1]:
    print(tag(w), "warning:", w.severity, w.reason)
