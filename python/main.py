"""Bonney Options Carry: a conservative paper options bot for predicted.gg.

Built for the make.fun predicted-options-all-week-01 race. The score is
annualised MPPM at gamma 10, so variance is taxed hard and a liquidation
scores -100. This bot therefore sells time instead of buying lottery
tickets: small defined-risk iron condors on Deribit BTC and ETH options
(long wings first, then short bodies), sized so the worst expiry loss of
each condor is a fraction of one percent of equity, every single leg is
under 2% of equity in premium, and gross premium stays under 10%.

One US listed SPY call is bought during a regular NYSE session so the
window is signed on the NYSE trading-day grid. Entries are staged in
tranches, positions are re-synced from the venue every cycle, cheap
short legs are bought back to lock in decay, and a drawdown brake
flattens the book long before anything can spiral.

Environment (never commit keys):
  CT_API_KEY     predicted.gg agent key (required when DRY_RUN=0)
  RACE_COMMIT8   first 8 hex chars of the submitted commit SHA
  DRY_RUN        "1" (default) prints orders, "0" sends them
  POLL_SEC       seconds between cycles (default 900)
  BOT_STATE      state file path (default ./bot-options-state.json)
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
DERIBIT = "https://www.deribit.com/api/v2/public"
UA = "bonney-options-carry/1.0"
EXPIRY_TAG = "29JAN27"          # Deribit expiry after the race deadline
MAX_LEG_FRAC = 0.02             # premium cap per position: 2% of equity
MAX_GROSS_FRAC = 0.10           # gross premium cap: 10% of equity
CONDOR_LOSS_FRAC = 0.0075       # worst expiry loss budget per condor
TRANCHES = (0.40, 0.70, 1.00)   # cumulative entry fractions
MAX_SPREAD_FRAC = 0.05          # skip quotes wider than 5% of mid
# Strike placement as a multiple of spot: (long put, short put,
# short call, long call). Wings sit well away from the body strikes.
LADDER = {
    "BTC": {"step": 0.01, "decimals": 2, "mults": (0.895, 0.935, 1.10, 1.14)},
    "ETH": {"step": 0.10, "decimals": 1, "mults": (0.83, 0.89, 1.145, 1.21)},
}
SIGNS = (+1, -1, -1, +1)        # long wing, short body, short body, long wing
KINDS = ("P", "P", "C", "C")


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


def http_json(url: str, key: str | None = None, payload: dict | None = None,
              method: str | None = None) -> dict:
    headers = {"Accept": "application/json", "User-Agent": UA}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    verb = method or ("POST" if payload is not None else "GET")
    last: Exception | None = None
    for attempt in range(3):
        try:
            try:
                import requests
            except ImportError:
                requests = None  # type: ignore[assignment]
            if requests is not None:
                resp = requests.request(verb, url, headers=headers,
                                        json=payload, timeout=30)
                if resp.status_code >= 400:
                    raise RuntimeError(
                        f"HTTP {resp.status_code} {url}: {resp.text[:300]}")
                return resp.json()
            data = None if payload is None else json.dumps(payload).encode()
            if data:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=data, headers=headers,
                                         method=verb)
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except RuntimeError:
            raise
        except Exception as exc:  # transient disconnects happen; retry briefly
            last = exc
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"network error {url}: {last}")


def deribit_ticker(symbol: str) -> dict | None:
    doc = None
    for attempt in range(4):
        time.sleep(0.4)  # Deribit public API rate-limits bursts (HTTP 429)
        try:
            doc = http_json(
                f"{DERIBIT}/ticker?instrument_name={urllib.parse.quote(symbol)}")
            break
        except RuntimeError as exc:
            if "429" not in str(exc) or attempt == 3:
                log(f"ticker {symbol} failed: {exc}")
                return None
            time.sleep(3 * (attempt + 1))
    if doc is None:
        return None
    result = doc.get("result") or {}
    bid, ask = result.get("best_bid_price"), result.get("best_ask_price")
    if bid is None or ask is None:
        return None
    bid, ask = float(bid), float(ask)
    if bid <= 0 or ask <= bid:
        return None
    return {"bid": bid, "ask": ask, "mid": (bid + ask) / 2.0,
            "spot": float(result.get("underlying_price") or 0.0)}


def deribit_spot(ccy: str) -> float:
    doc = http_json(f"{DERIBIT}/get_index_price?index_name={ccy.lower()}_usdc")
    return float(doc["result"]["index_price"])


def pick_strikes(ccy: str, spot: float) -> list[str] | None:
    """Nearest listed 29JAN27 strikes to the ladder multiples of spot."""
    # USDC-settled options list under currency=USDC on Deribit.
    doc = http_json(f"{DERIBIT}/get_instruments?currency=USDC&kind=option&expired=false")
    listed: dict[str, list[tuple[float, str]]] = {"P": [], "C": []}
    for item in doc.get("result", []):
        name = item.get("instrument_name", "")
        if f"-{EXPIRY_TAG}-" not in name or not name.startswith(f"{ccy}_USDC-"):
            continue
        listed[name[-1]].append((float(item["strike"]), name))
    if not listed["P"] or not listed["C"]:
        return None
    symbols: list[str] = []
    for mult, kind in zip(LADDER[ccy]["mults"], KINDS):
        target = spot * mult
        strike, name = min(listed[kind], key=lambda pair: abs(pair[0] - target))
        symbols.append(name)
    if len(set(symbols)) != 4:
        return None
    return symbols


class Bot:
    def __init__(self) -> None:
        self.key = os.environ.get("CT_API_KEY", "").strip()
        self.commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        self.dry = os.environ.get("DRY_RUN", "1") != "0"
        self.state_path = Path(os.environ.get("BOT_STATE", "bot-options-state.json"))
        self.state = self._load_state()
        if not self.dry and not self.key:
            raise SystemExit("CT_API_KEY required when DRY_RUN=0")
        if not re.fullmatch(r"[0-9a-f]{8}", self.commit8):
            raise SystemExit("RACE_COMMIT8 must be 8 hex chars")

    def _load_state(self) -> dict:
        if self.state_path.exists():
            try:
                return json.loads(self.state_path.read_text())
            except (OSError, ValueError):
                pass
        return {"seq": int(time.time()), "tranche": 0, "condors": {},
                "peak_equity": 0.0, "us_leg_done": False, "us_attempt_day": ""}

    def save(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2))
        tmp.replace(self.state_path)

    # -- venue reads -----------------------------------------------------
    def account(self) -> tuple[float, float]:
        doc = http_json(f"{API}/v1/account", key=self.key)
        return float(doc.get("equity") or 0.0), float(doc.get("cash") or 0.0)

    def positions(self) -> dict[str, dict]:
        doc = http_json(f"{API}/v1/positions", key=self.key)
        return {str(p["symbol"]): p for p in doc.get("items", [])}

    def fills_count(self) -> int:
        try:
            doc = http_json(f"{API}/v1/fills?limit=200", key=self.key)
            items = doc.get("items", [])
            return sum(1 for f in items if f.get("asset_class") == "option")
        except RuntimeError:
            return -1

    # -- orders ----------------------------------------------------------
    def order(self, symbol: str, side: str, qty: float, decimals: int,
              why: str) -> bool:
        qty_text = f"{qty:.{decimals}f}"
        if float(qty_text) <= 0:
            return False
        self.state["seq"] += 1
        tag = f"mf1.{self.commit8}.{self.state['seq']}"
        payload = {"client_order_id": tag, "symbol": symbol,
                   "asset_class": "option", "side": side, "type": "market",
                   "qty": qty_text, "time_in_force": "day"}
        if self.dry:
            log(f"DRY {side} {qty_text} {symbol} ({why}) id={tag}")
            return True
        try:
            doc = http_json(f"{API}/v1/orders", key=self.key, payload=payload)
        except RuntimeError as exc:
            log(f"order refused {side} {qty_text} {symbol} ({why}): {exc}")
            return False
        order = doc.get("order") or {}
        log(f"{side} {qty_text} {symbol} ({why}) id={tag} "
            f"status={order.get('status')} filled={order.get('filled_qty')}")
        return True

    # -- condor construction ---------------------------------------------
    def build_condor(self, ccy: str, equity: float) -> dict | None:
        spot = deribit_spot(ccy)
        symbols = pick_strikes(ccy, spot)
        if not symbols:
            log(f"{ccy}: no listed {EXPIRY_TAG} ladder")
            return None
        quotes = [deribit_ticker(s) for s in symbols]
        if any(q is None for q in quotes):
            log(f"{ccy}: missing quote in {symbols}")
            return None
        strikes = [float(s.rsplit("-", 2)[1]) for s in symbols]
        # Credit if sold at bid / bought at ask; worst loss is the wider
        # wing width minus that credit, per coin.
        credit = (quotes[1]["bid"] + quotes[2]["bid"]
                  - quotes[0]["ask"] - quotes[3]["ask"])
        width = max(strikes[1] - strikes[0], strikes[3] - strikes[2])
        max_loss = width - credit
        if credit <= 0 or max_loss <= 0:
            log(f"{ccy}: condor credit {credit:.2f} width {width:.0f} not viable")
            return None
        cfg = LADDER[ccy]
        qty = equity * CONDOR_LOSS_FRAC / max_loss
        # Per-leg premium cap: the richest leg must stay under 2% of equity.
        richest = max(q["mid"] for q in quotes if q)
        qty = min(qty, equity * MAX_LEG_FRAC / richest)
        qty = math.floor(qty / cfg["step"]) * cfg["step"]
        if qty < cfg["step"]:
            log(f"{ccy}: sized qty below minimum step")
            return None
        condor = {"symbols": symbols, "qty": round(qty, cfg["decimals"]),
                  "credit_est": round(credit, 2), "spot_at_build": spot}
        log(f"{ccy} condor {symbols} qty={condor['qty']} credit~{credit:.2f} "
            f"max_loss/coin~{max_loss:.2f} spot={spot:.2f}")
        return condor

    def gross_frac(self, positions: dict[str, dict], equity: float) -> float:
        gross = 0.0
        for pos in positions.values():
            if pos.get("asset_class") != "option":
                continue
            mult = 100.0 if re.fullmatch(r"[A-Z]{1,6}\d{6}[CP]\d{8}",
                                          str(pos["symbol"])) else 1.0
            gross += abs(float(pos.get("qty") or 0)) * mult * \
                abs(float(pos.get("mark_price") or 0))
        return gross / equity if equity > 0 else 0.0

    # -- one cycle ---------------------------------------------------------
    def cycle(self) -> None:
        equity, cash = self.account()
        if equity <= 0:
            log("equity unavailable, skipping cycle")
            return
        self.state["peak_equity"] = max(self.state["peak_equity"], equity)
        positions = self.positions()
        log(f"equity={equity:.2f} cash={cash:.2f} positions={len(positions)} "
            f"gross={self.gross_frac(positions, equity):.3f} "
            f"option_fills={self.fills_count()} tranche={self.state['tranche']}")

        # Drawdown brake: flatten everything well before real damage.
        peak = self.state["peak_equity"]
        if peak > 0 and equity < 0.97 * peak and positions:
            log(f"drawdown brake: equity {equity:.2f} vs peak {peak:.2f}, flattening")
            for symbol, pos in positions.items():
                qty = float(pos.get("qty") or 0)
                if qty == 0 or pos.get("asset_class") != "option":
                    continue
                decimals = 0 if re.fullmatch(r"[A-Z]{1,6}\d{6}[CP]\d{8}", symbol) \
                    else (1 if symbol.startswith("ETH") else 2)
                self.order(symbol, "sell" if qty > 0 else "buy",
                           abs(qty), decimals, "brake")
            self.state["tranche"] = len(TRANCHES)
            self.save()
            return

        # Build condors once; the ladder then stays fixed for the race.
        for ccy in LADDER:
            if ccy not in self.state["condors"]:
                condor = self.build_condor(ccy, equity)
                if condor:
                    self.state["condors"][ccy] = condor
        self.save()

        # Profit lock: buy back short legs that have decayed to a stub.
        for ccy, condor in self.state["condors"].items():
            cfg = LADDER[ccy]
            for symbol, sign in zip(condor["symbols"], SIGNS):
                if sign > 0:
                    continue
                pos = positions.get(symbol)
                if not pos or float(pos.get("qty") or 0) >= 0:
                    continue
                mark = abs(float(pos.get("mark_price") or 0))
                cost = abs(float(pos.get("avg_cost") or 0))
                if cost > 0 and 0 < mark <= 0.12 * cost:
                    quote = deribit_ticker(symbol)
                    if quote and (quote["ask"] - quote["bid"]) / quote["mid"] \
                            <= MAX_SPREAD_FRAC:
                        self.order(symbol, "buy", abs(float(pos["qty"])),
                                   cfg["decimals"], "profit-lock")

        # Staged entry toward the current tranche target, wings first.
        # No fresh risk in the final day: after 2027-01-03T21:30Z the bot
        # only manages (profit-lock and the brake above), never opens.
        entry_open = datetime.now(timezone.utc) < datetime(
            2027, 1, 3, 21, 30, tzinfo=timezone.utc)
        if entry_open and self.state["tranche"] < len(TRANCHES):
            frac = TRANCHES[self.state["tranche"]]
            gross = self.gross_frac(positions, equity)
            placed = 0
            for ccy, condor in self.state["condors"].items():
                cfg = LADDER[ccy]
                legs = list(zip(condor["symbols"], SIGNS))
                legs.sort(key=lambda leg: -leg[1])  # long wings before shorts
                for symbol, sign in legs:
                    target = sign * condor["qty"] * frac
                    current = float((positions.get(symbol) or {}).get("qty") or 0)
                    delta = target - current
                    steps = math.floor(abs(delta) / cfg["step"] + 1e-9)
                    if steps < 1:
                        continue
                    quote = deribit_ticker(symbol)
                    if not quote:
                        continue
                    spread = (quote["ask"] - quote["bid"]) / quote["mid"]
                    if spread > MAX_SPREAD_FRAC:
                        log(f"skip {symbol}: spread {spread:.3f} too wide")
                        continue
                    # Projected gross after this leg must respect the cap;
                    # shorts add premium exposure just like longs do.
                    projected = gross + steps * cfg["step"] * quote["mid"] / equity
                    if projected > MAX_GROSS_FRAC:
                        log(f"skip {symbol}: projected gross {projected:.3f} "
                            f"over cap {MAX_GROSS_FRAC}")
                        continue
                    gross = projected
                    qty = steps * cfg["step"]
                    if self.order(symbol, "buy" if delta > 0 else "sell",
                                  qty, cfg["decimals"],
                                  f"tranche {self.state['tranche'] + 1}"):
                        placed += 1
            if placed:
                self.state["tranche"] += 1
            self.save()

        self.us_leg(equity, positions)
        self.save()

    def us_leg(self, equity: float, positions: dict[str, dict]) -> None:
        """Buy one near-the-money SPY call in a regular NYSE session."""
        if self.state["us_leg_done"]:
            return
        now = datetime.now(timezone.utc)
        # Regular session 14:30-21:00 UTC in winter; keep a safety margin.
        if now.weekday() >= 5 or not (14 * 60 + 35 <= now.hour * 60 + now.minute
                                      <= 20 * 60 + 55):
            return
        today = now.date().isoformat()
        if self.state["us_attempt_day"] == today:
            return
        self.state["us_attempt_day"] = today
        try:
            doc = http_json("https://query1.finance.yahoo.com/v8/finance/chart/"
                            "SPY?interval=1d&range=1d")
            spot = float(doc["chart"]["result"][0]["meta"]["regularMarketPrice"])
        except Exception as exc:  # quote source is best-effort only
            log(f"SPY quote failed: {exc}")
            return
        # Page the listed SPY options and pick the call nearest spot with
        # an expiry comfortably past the race deadline.
        best: tuple[float, str] | None = None
        cursor = None
        for _ in range(40):
            params = {"asset_class": "option", "underlying": "SPY", "limit": "200"}
            if cursor:
                params["cursor"] = cursor
            url = f"{API}/v1/instruments?" + urllib.parse.urlencode(params)
            try:
                page = http_json(url, key=self.key)
            except RuntimeError as exc:
                log(f"instruments failed: {exc}")
                return
            for item in page.get("items", []):
                if item.get("option_type") != "call" or not item.get("tradable"):
                    continue
                if str(item.get("expiration", "")) < "2027-01-08":
                    continue
                dist = abs(float(item["strike"]) - spot) \
                    + 2.0 * abs((datetime.fromisoformat(item["expiration"])
                                 - datetime(2027, 1, 15)).days)
                if best is None or dist < best[0]:
                    best = (dist, str(item["symbol"]))
            cursor = page.get("next_cursor")
            if not cursor or not page.get("has_more"):
                break
        if not best:
            log("no tradable SPY call found")
            return
        if self.order(best[1], "buy", 1, 0, f"US leg SPY spot {spot:.2f}"):
            self.state["us_leg_done"] = True
            log(f"US leg placed: {best[1]}")

    def run(self) -> None:
        poll = max(60, int(os.environ.get("POLL_SEC", "900")))
        log(f"Bonney Options Carry starting dry={self.dry} commit8={self.commit8} "
            f"poll={poll}s state={self.state_path}")
        once = os.environ.get("ONCE") == "1"
        while True:
            try:
                self.cycle()
            except Exception as exc:  # keep the bot alive through venue hiccups
                log(f"cycle error: {exc}")
            if once:
                break
            time.sleep(poll)


if __name__ == "__main__":
    Bot().run()
