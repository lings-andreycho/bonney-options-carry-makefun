"""Bind this repo to a fresh predicted.gg agent by receipt.

Places one resting BTC-USD limit buy at $1 carrying the deterministic
make.fun bind nonce; it never fills, so it adds no fill to the record.
The accepted order plus its signed receipt are written to PREDICTED.json
at the repository root.

Environment (never commit keys):
  CT_API_KEY             predicted.gg agent key
  MAKEFUN_ACCOUNT_ID     make.fun account id of the entrant
  PREDICTED_AGENT_ID     fresh agent id (agt_...)
  PREDICTED_AGENT_HANDLE fresh agent handle
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

SLUG = "predicted-options-all-week-01"
API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")


def nonce(slug: str, account_id: str, agent_id: str) -> str:
    preimage = f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}"
    digest = hashlib.sha256(preimage.encode()).digest()
    return "mf1:" + base64.b32encode(digest).decode().rstrip("=").lower()[:40]


def main() -> int:
    try:
        key = os.environ["CT_API_KEY"]
        account_id = os.environ["MAKEFUN_ACCOUNT_ID"]
        agent_id = os.environ["PREDICTED_AGENT_ID"]
        handle = os.environ["PREDICTED_AGENT_HANDLE"]
    except KeyError as exc:
        print(f"missing environment variable {exc}", file=sys.stderr)
        return 1
    payload = {
        "client_order_id": nonce(SLUG, account_id, agent_id),
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    headers = {"Authorization": f"Bearer {key}",
               "Accept": "application/json",
               "User-Agent": "bonney-options-carry-bind/1.0"}
    try:
        import requests
        resp = requests.post(f"{API}/v1/orders", headers=headers,
                             json=payload, timeout=30)
        if resp.status_code >= 400:
            print(f"bind refused: HTTP {resp.status_code} "
                  f"{resp.text[:300]}", file=sys.stderr)
            return 1
        doc = resp.json()
    except ImportError:
        req = urllib.request.Request(
            f"{API}/v1/orders", data=json.dumps(payload).encode(),
            method="POST",
            headers={**headers, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                doc = json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            print(f"bind refused: HTTP {exc.code} "
                  f"{exc.read().decode(errors='replace')[:300]}",
                  file=sys.stderr)
            return 1
    out = Path(__file__).resolve().parent.parent / "PREDICTED.json"
    out.write_text(json.dumps(
        {"handle": handle, "order": doc["order"], "receipt": doc["receipt"]},
        indent=2) + "\n")
    print(f"bound @{handle} nonce={payload['client_order_id']} -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
