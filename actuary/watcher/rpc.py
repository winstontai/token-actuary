"""Minimal Solana JSON-RPC client (SOLANA_RPC_URL or the public mainnet RPC)."""
from __future__ import annotations

import os
import time

import requests

from .. import config  # noqa: F401  (loads .env)

PUBLIC_RPC = "https://api.mainnet-beta.solana.com"
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
WSOL_MINT = "So11111111111111111111111111111111111111112"

_session = requests.Session()


class RpcError(RuntimeError):
    pass


def rpc_url() -> str:
    return os.environ.get("SOLANA_RPC_URL", "").strip() or PUBLIC_RPC


def call(method: str, params: list, retries: int = 3):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    for attempt in range(retries + 1):
        try:
            r = _session.post(rpc_url(), json=body, timeout=40)
        except requests.RequestException as e:
            if attempt < retries:
                time.sleep(2 ** attempt)
                continue
            raise RpcError(f"Solana RPC {method}: no answer ({type(e).__name__})") from None
        if r.status_code == 429 or r.status_code >= 500:
            if attempt < retries:
                time.sleep(2 ** attempt)
                continue
        if r.status_code != 200:
            raise RpcError(f"Solana RPC {method}: HTTP {r.status_code}")
        d = r.json()
        if "error" in d:
            raise RpcError(f"Solana RPC {method}: {d['error'].get('message', d['error'])}")
        return d["result"]
    raise RpcError(f"Solana RPC {method}: retries exhausted")


def token_balances(wallet: str) -> dict[str, float]:
    """mint -> ui amount summed over the wallet's token accounts (Token + Token-2022), zero balances dropped."""
    out: dict[str, float] = {}
    for program in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
        res = call("getTokenAccountsByOwner", [wallet, {"programId": program}, {"encoding": "jsonParsed"}])
        for acc in res.get("value") or []:
            info = (((acc.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info") or {}
            amt = info.get("tokenAmount") or {}
            try:
                ui = float(amt.get("uiAmountString") or amt.get("uiAmount") or 0)
            except (TypeError, ValueError):
                ui = 0.0
            if ui > 0 and info.get("mint"):
                out[info["mint"]] = out.get(info["mint"], 0.0) + ui
    return out


def sol_balance(wallet: str) -> float:
    return float(call("getBalance", [wallet])["value"]) / 1e9
