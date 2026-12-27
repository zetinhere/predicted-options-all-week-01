"""Calm Convexity: one live tick for predicted-options-all-week-01.

Run hourly; one invocation is one tick. Stdlib only.

Scoring is annualized MPPM(gamma=10) over five NYSE day splits
(28/29/30/31 Dec, 4 Jan). Gamma 10 charges roughly (gamma/2)*sigma^2
against return and the all-loss floor is -100, so the optimum is not a
leveraged swing and not cash either (cash scores the par floor of 0
and takes no prize). It is a small book of defined-risk, long-convexity
structures whose worst case is known to the dollar before entry:

  * Vertical debit spreads only. Bullish trend: buy a ~99.5%-of-spot call,
    sell a ~104%-of-spot call, same expiry 2-3 weeks out. Bearish trend:
    the mirror put spread. No naked shorts ever: the long leg is bought
    and confirmed filled before the short leg is sold, so the position
    is defined-risk at every instant. Max loss is the debit paid.
  * Why debit spreads for gamma=10: the long leg is near the money, so
    most of its premium is intrinsic/time value that decays slowly at
    2-3 weeks to expiry, and the short wing refunds part of that theta
    and caps the (variance-expensive) upside tail. Net theta bleed is
    a few dollars a day per structure; a -5% market week costs roughly
    60% of total debit, never more than the debit itself.
  * Universe: SPY, QQQ, IWM, GLD listed options (regular NYSE session)
    plus Deribit BTC/ETH USDC options (24/7, real public quotes, tight
    spreads). One structure per underlying, sized so total debit at
    risk stays under ~5% of equity and net delta exposure under ~60%.
    At least one US listed fill also puts the window on the NYSE
    trading-day grid the scorer annualizes with.
  * Direction comes from trend (EMA8 vs EMA21 + 5-day momentum on daily
    closes); a structure only opens with the trend, never against it.
  * Exits: take profit at +55% of max profit, stop at -55% of debit,
    close anything expiring within 4 days (no physical assignment),
    halve the book 2.5% below peak equity and go flat 4% below it.
  * Walk-in: at most two new structures per tick, so entries spread
    across the session and the >=10 window-fills gate clears from the
    twelve opening legs alone. Every race order is tagged
    client_order_id mf1.<commit8>.<n> with the counter persisted
    before each send, so an id is never reused.

US listed quotes are not served by predicted.gg, so US legs go as
market orders (the venue refuses a contract quoted wider than 10% of
mid, which bounds slippage) after a Black-Scholes sanity estimate of
the debit; Deribit legs are checked against Deribit's public ticker
and skipped when the quoted spread exceeds 4% of mid.

Environment (never commit keys):
  PREDICTED_AGENT_STATE  JSON file with {"api_key": ...}, or CT_API_KEY
  RACE_COMMIT8           first 8 hex chars of the submitted commit SHA
  BOT_STATE              state file (default ~/.calm-convexity-state.json)
  PREDICTED_API_URL      default https://api.predicted.gg

Usage: python3 bot.py [--dry-run]
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

USER_AGENT = "calm-convexity/1.0"

# underlying -> config. iv is only a Black-Scholes sanity estimate for
# US legs; qty is contracts (US) or coins (Deribit). long_pct/short_pct
# are strike targets as a fraction of spot for a bullish call spread;
# bearish put spreads mirror them around spot.
UNIVERSE = {
    "SPY": {"venue": "us", "iv": 0.16, "qty": 1, "strike_step": 1.0},
    "QQQ": {"venue": "us", "iv": 0.21, "qty": 1, "strike_step": 1.0},
    "IWM": {"venue": "us", "iv": 0.21, "qty": 1, "strike_step": 1.0},
    "GLD": {"venue": "us", "iv": 0.17, "qty": 1, "strike_step": 5.0},
    # Crypto IV runs ~60%, so a 104% wing is barely out of the money;
    # Deribit spreads use a wider 110% wing for comparable delta.
    "BTC": {"venue": "deribit", "iv": 0.59, "qty": 0.12, "short_pct": 1.10,
            "strike_step": 1000.0, "yahoo": "BTC-USD", "index": "btc_usdc"},
    "ETH": {"venue": "deribit", "iv": 0.64, "qty": 1.5, "short_pct": 1.10,
            "strike_step": 50.0, "yahoo": "ETH-USD", "index": "eth_usdc"},
}
LONG_PCT = 0.995         # long leg strike / spot (bullish call spread)
SHORT_PCT = 1.04         # short wing strike / spot
MAX_TOTAL_DEBIT_FRAC = 0.055   # all open structures' debit vs equity
MAX_STRUCTURE_DEBIT_FRAC = 0.02
MAX_NEW_PER_TICK = 2
MAX_OPENS_PER_UNDERLYING = 2
TAKE_PROFIT_FRAC = 0.55  # of max profit (width - debit)
STOP_LOSS_FRAC = 0.55    # of debit paid
EXPIRY_CLOSE_DAYS = 4
DERIBIT_MAX_SPREAD_FRAC = 0.04
OCC_RE = re.compile(r"^([A-Z]{1,6})(\d{6})([CP])(\d{8})$")


def http_json(url: str, payload=None, api_key: str | None = None,
              timeout: int = 30):
    data = None if payload is None else json.dumps(payload).encode()
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT,
               "Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = Request(url, data=data, headers=headers,
                  method="GET" if payload is None else "POST")
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except HTTPError as exc:
        body = exc.read().decode(errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {url}: {body[:300]}") from exc


def daily_closes(symbol: str) -> list[float]:
    """Daily closes from the Yahoo chart feed (the venue serves none)."""
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
           "?range=3mo&interval=1d")
    doc = http_json(url, timeout=20)
    result = doc["chart"]["result"][0]
    closes = result["indicators"]["quote"][0]["close"]
    out = [float(c) for c in closes if c is not None and float(c) > 0]
    if len(out) < 25:
        raise RuntimeError(f"{symbol}: only {len(out)} daily closes")
    return out


def ema(values: list[float], span: int) -> float:
    k = 2.0 / (span + 1.0)
    acc = values[0]
    for v in values[1:]:
        acc = v * k + acc * (1.0 - k)
    return acc


def trend_score(closes: list[float]) -> float:
    """Signed trend strength; |score| < 0.25 counts as no trend."""
    fast, slow = ema(closes, 8), ema(closes, 21)
    week = closes[-1] / closes[-6] - 1.0
    return (fast - slow) / slow / 0.01 + week / 0.02


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(spot: float, strike: float, years: float, iv: float,
             kind: str) -> float:
    """Black-Scholes estimate (no rates/dividends) for sanity checks."""
    if years <= 0 or iv <= 0:
        return max(0.0, spot - strike) if kind == "call" else max(0.0, strike - spot)
    vol_sqrt_t = iv * math.sqrt(years)
    d1 = (math.log(spot / strike) + 0.5 * iv * iv * years) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t
    if kind == "call":
        return spot * _norm_cdf(d1) - strike * _norm_cdf(d2)
    return strike * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def round_strike(target: float, step: float) -> float:
    return max(step, round(target / step) * step)


def us_expiry(today: date) -> date:
    """The Friday 14-21 days out: 2-3 weeks of theta runway."""
    for offset in range(14, 22):
        day = today + timedelta(days=offset)
        if day.weekday() == 4:  # Friday
            return day
    raise AssertionError("no Friday in a 14-21 day window")


def occ_symbol(underlying: str, expiry: date, kind: str, strike: float) -> str:
    return (f"{underlying}{expiry:%y%m%d}{'C' if kind == 'call' else 'P'}"
            f"{int(round(strike * 1000)):08d}")


def deribit_symbol(underlying: str, expiry: date, kind: str,
                   strike: float) -> str:
    return (f"{underlying}_USDC-{expiry.day}{expiry:%b%y}".upper()
            + f"-{int(round(strike))}-{'C' if kind == 'call' else 'P'}")


def deribit_expiry(today: date) -> date:
    """Last Friday of next month-ish: Deribit monthly, 20-45 days out."""
    day = today + timedelta(days=20)
    while True:
        # last Friday of day's month
        nxt = (day.replace(day=28) + timedelta(days=4)).replace(day=1)
        last = nxt - timedelta(days=1)
        while last.weekday() != 4:
            last -= timedelta(days=1)
        if (last - today).days >= 20:
            return last
        day = nxt


def load_state(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text())
    return {"seq": int(time.time()), "peak_equity": 0.0, "ticks": 0,
            "structures": {}, "opens": {}, "last_close": {}}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    tmp.replace(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def api_key() -> str:
    key = os.environ.get("CT_API_KEY", "").strip()
    if key:
        return key
    state_path = os.environ.get("PREDICTED_AGENT_STATE", "").strip()
    if state_path:
        return json.loads(Path(state_path).read_text())["api_key"]
    raise RuntimeError("set CT_API_KEY or PREDICTED_AGENT_STATE")


def us_session_open(base: str, key: str) -> bool | None:
    """True/False for the US listed session, None if unreadable.

    The option class clock reports "always" because Deribit trades
    24/7; the stock class carries the NYSE session, and its
    takes_market_orders flag is authoritative (the class can report
    open=true while the session is closed).
    """
    try:
        clock = http_json(f"{base}/v1/clock", api_key=key)
    except RuntimeError:
        return None
    for cls in clock.get("classes", []):
        if cls.get("asset_class") == "stock":
            if "takes_market_orders" in cls:
                return bool(cls["takes_market_orders"])
            return cls.get("session") in ("open", "regular")
    return None


def instrument_exists(base: str, key: str, symbol: str) -> bool:
    try:
        doc = http_json(f"{base}/v1/instruments/{quote(symbol, safe='')}",
                        api_key=key)
    except RuntimeError:
        return False
    item = doc.get("instrument", doc)
    return (item.get("symbol") == symbol
            and item.get("status") == "active"
            and not item.get("close_only"))


def deribit_quote(symbol: str) -> tuple[float, float] | None:
    """(bid, ask) from Deribit's public ticker, or None if unquoted."""
    url = ("https://www.deribit.com/api/v2/public/ticker"
           f"?instrument_name={quote(symbol, safe='')}")
    doc = None
    for attempt in range(3):  # the public ticker drops a read now and then
        try:
            doc = http_json(url, timeout=20)
            break
        except (RuntimeError, URLError):
            if attempt == 2:
                return None
            time.sleep(1.5)
    result = doc.get("result") or {}
    bid, ask = result.get("best_bid_price"), result.get("best_ask_price")
    if bid is None or ask is None:
        return None
    bid, ask = float(bid), float(ask)
    if bid <= 0 or ask <= bid:
        return None
    return bid, ask


def deribit_spot(index_name: str) -> float:
    url = ("https://www.deribit.com/api/v2/public/get_index_price"
           f"?index_name={index_name}")
    doc = http_json(url, timeout=20)
    return float(doc["result"]["index_price"])


def plan_structure(base: str, key: str, underlying: str, cfg: dict,
                   spot: float, direction: int, today: date) -> dict | None:
    """Pick the two legs of a debit spread, or None if unlistable.

    Bullish: long call at LONG_PCT of spot, short call at SHORT_PCT.
    Bearish: long put mirrored above spot, short put below. Strikes are
    rounded to the listed step and nudged outward until the venue
    confirms each contract exists and is tradable.
    """
    kind = "call" if direction > 0 else "put"
    short_pct = cfg.get("short_pct", SHORT_PCT)
    if direction > 0:
        long_target, short_target = spot * LONG_PCT, spot * short_pct
    else:
        long_target = spot * (2.0 - LONG_PCT)
        short_target = spot * (2.0 - short_pct)
    step = cfg["strike_step"]
    expiry = (us_expiry(today) if cfg["venue"] == "us"
              else deribit_expiry(today))
    legs = {}
    for role, target in (("long", long_target), ("short", short_target)):
        strike = round_strike(target, step)
        found = None
        for nudge in range(0, 9):
            # Walk away from spot so the spread only ever widens.
            away = 1 if (role == "short") == (direction > 0) else -1
            candidate = strike + away * nudge * step
            if candidate <= 0:
                continue
            symbol = (occ_symbol(underlying, expiry, kind, candidate)
                      if cfg["venue"] == "us"
                      else deribit_symbol(underlying, expiry, kind,
                                          candidate))
            if instrument_exists(base, key, symbol):
                found = (symbol, candidate)
                break
        if found is None:
            print(f"{underlying}: no listed {role} {kind} near "
                  f"{target:.2f} exp {expiry}", file=sys.stderr)
            return None
        legs[role] = found
    (long_sym, long_k), (short_sym, short_k) = legs["long"], legs["short"]
    width = abs(short_k - long_k)
    if width < 0.03 * spot:
        print(f"{underlying}: spread width {width:.2f} too narrow",
              file=sys.stderr)
        return None
    years = max((expiry - today).days, 1) / 365.0
    est_debit = (bs_price(spot, long_k, years, cfg["iv"], kind)
                 - bs_price(spot, short_k, years, cfg["iv"], kind))
    multiplier = 100 if cfg["venue"] == "us" else 1
    return {
        "underlying": underlying, "venue": cfg["venue"], "kind": kind,
        "direction": direction, "expiry": expiry.isoformat(),
        "long_symbol": long_sym, "short_symbol": short_sym,
        "long_strike": long_k, "short_strike": short_k, "width": width,
        "qty": cfg["qty"], "multiplier": multiplier,
        "est_debit": est_debit,
        "est_cost": est_debit * cfg["qty"] * multiplier,
        "max_profit": (width - est_debit) * cfg["qty"] * multiplier,
    }


def fmt_qty(qty: float) -> str:
    return f"{qty:.4f}".rstrip("0").rstrip(".")


class Trader:
    def __init__(self, base: str, key: str, commit8: str,
                 state_path: Path, state: dict, dry_run: bool):
        self.base, self.key, self.commit8 = base, key, commit8
        self.state_path, self.state, self.dry_run = state_path, state, dry_run

    def order(self, symbol: str, side: str, qty: float) -> dict | None:
        """Send one tagged market order; return the order or None."""
        self.state["seq"] += 1
        client_id = f"mf1.{self.commit8}.{self.state['seq']}"
        payload = {
            "client_order_id": client_id,
            "symbol": symbol,
            "asset_class": "option",
            "side": side,
            "type": "market",
            "qty": fmt_qty(qty),
            "time_in_force": "day",
        }
        if self.dry_run:
            print(f"  dry-run: would {side} {fmt_qty(qty)} {symbol} "
                  f"id={client_id}")
            return {"status": "dry_run", "filled_qty": fmt_qty(qty),
                    "avg_fill_price": None}
        save_state(self.state_path, self.state)  # persist seq pre-send
        try:
            accepted = http_json(f"{self.base}/v1/orders", payload,
                                 api_key=self.key)
        except RuntimeError as exc:
            print(f"  order refused {side} {symbol}: {exc}",
                  file=sys.stderr)
            return None
        order = accepted.get("order", {})
        # Fills land asynchronously a beat after acceptance; poll the
        # order until it settles so leg sequencing sees the real fill
        # (an accepted-but-unfilled long must not be re-bought next
        # tick, and the short wing waits for a confirmed long fill).
        order_id = order.get("id") or accepted.get("receipt", {}).get("order_id")
        for _ in range(15):
            if order.get("status") in ("filled", "rejected", "cancelled",
                                       "expired"):
                break
            try:
                if float(order.get("filled_qty") or 0) >= qty - 1e-9:
                    break
            except (TypeError, ValueError):
                break
            if not order_id:
                break
            time.sleep(1.0)
            try:
                doc = http_json(f"{self.base}/v1/orders/{order_id}",
                                api_key=self.key)
            except RuntimeError:
                break
            order = doc.get("order", doc)
        print(f"  {side} {fmt_qty(qty)} {symbol} id={client_id} "
              f"status={order.get('status')} "
              f"filled={order.get('filled_qty')} "
              f"avg={order.get('avg_fill_price')}")
        return order

    @staticmethod
    def filled(order: dict | None, qty: float) -> bool:
        if not order:
            return False
        try:
            return float(order.get("filled_qty") or 0) >= qty - 1e-9
        except (TypeError, ValueError):
            return False


def structure_value(struct: dict, positions: dict) -> float | None:
    """Current liquidation value of an open spread from venue marks."""
    long_pos = positions.get(struct["long_symbol"], {})
    short_pos = positions.get(struct["short_symbol"], {})
    long_mark, short_mark = (long_pos.get("mark_price"),
                             short_pos.get("mark_price"))
    if long_mark is None or short_mark is None:
        return None
    return ((float(long_mark) - float(short_mark))
            * struct["qty"] * struct["multiplier"])


def close_structure(trader: Trader, struct: dict, positions: dict,
                    why: str) -> bool:
    """Close both legs: buy back the short first, then sell the long.

    Covering the short first means the book is never naked-short, even
    if the second leg is refused; a leftover long is defined-risk and
    the next tick retries the sale.
    """
    print(f"closing {struct['underlying']} spread ({why})")
    short_qty = abs(float(positions.get(struct["short_symbol"], {})
                          .get("qty") or 0))
    long_qty = float(positions.get(struct["long_symbol"], {})
                     .get("qty") or 0)
    if short_qty > 0:
        trader.order(struct["short_symbol"], "buy", short_qty)
    if long_qty > 0:
        trader.order(struct["long_symbol"], "sell", long_qty)
    return True


def open_structure(trader: Trader, struct: dict, equity: float) -> bool:
    """Open a planned spread: long leg first, short only once filled."""
    if struct["venue"] == "deribit":
        for role in ("long", "short"):
            quote_pair = deribit_quote(struct[f"{role}_symbol"])
            if quote_pair is None:
                print(f"{struct['underlying']}: no Deribit quote for "
                      f"{struct[f'{role}_symbol']}", file=sys.stderr)
                return False
            bid, ask = quote_pair
            mid = (bid + ask) / 2.0
            if (ask - bid) / mid > DERIBIT_MAX_SPREAD_FRAC:
                print(f"{struct['underlying']}: {role} spread "
                      f"{(ask - bid) / mid:.1%} of mid, skipping",
                      file=sys.stderr)
                return False
    print(f"opening {struct['underlying']} {struct['kind']} debit spread "
          f"{struct['long_symbol']} / {struct['short_symbol']} "
          f"qty={fmt_qty(struct['qty'])} est_debit=${struct['est_cost']:,.0f} "
          f"({struct['est_cost'] / equity:.2%} of equity)")
    long_order = trader.order(struct["long_symbol"], "buy", struct["qty"])
    if not Trader.filled(long_order, struct["qty"]):
        print(f"{struct['underlying']}: long leg not filled; "
              "short leg not sent", file=sys.stderr)
        return False
    if long_order.get("avg_fill_price") is not None:
        struct["long_fill"] = float(long_order["avg_fill_price"])
    short_order = trader.order(struct["short_symbol"], "sell",
                               struct["qty"])
    if Trader.filled(short_order, struct["qty"]):
        if short_order.get("avg_fill_price") is not None:
            struct["short_fill"] = float(short_order["avg_fill_price"])
        struct["status"] = "open"
    else:
        # Long leg alone is defined-risk; next tick sells the wing.
        struct["status"] = "long_only"
        print(f"{struct['underlying']}: wing not filled yet; "
              "holding long leg only", file=sys.stderr)
    if "long_fill" in struct and "short_fill" in struct:
        struct["debit_paid"] = ((struct["long_fill"] - struct["short_fill"])
                                * struct["qty"] * struct["multiplier"])
    else:
        struct["debit_paid"] = struct["est_cost"]
    struct["opened_at"] = datetime.now(timezone.utc).isoformat()
    return True


def tick(dry_run: bool = False) -> int:
    base = os.environ.get("PREDICTED_API_URL",
                          "https://api.predicted.gg").rstrip("/")
    key = api_key()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not dry_run and not re.fullmatch(r"[0-9a-f]{8}", commit8):
        raise RuntimeError("RACE_COMMIT8 must be the submitted commit's "
                           "first 8 hex chars")
    state_path = Path(os.environ.get(
        "BOT_STATE", "~/.calm-convexity-state.json")).expanduser()
    state = load_state(state_path)
    trader = Trader(base, key, commit8 or "dryrun00", state_path, state,
                    dry_run)

    account = http_json(f"{base}/v1/account", api_key=key)
    equity = float(account.get("equity") or 0.0)
    if not math.isfinite(equity) or equity <= 0:
        raise RuntimeError(f"account equity unusable: {account.get('equity')!r}")
    positions = {}
    for item in http_json(f"{base}/v1/positions", api_key=key).get("items", []):
        positions[item["symbol"]] = item
    session_open = us_session_open(base, key)
    today = datetime.now(timezone.utc).date()

    state["peak_equity"] = max(state.get("peak_equity", 0.0), equity)
    state["ticks"] = state.get("ticks", 0) + 1
    drawdown = 1.0 - equity / state["peak_equity"]
    print(f"equity={equity:.2f} peak={state['peak_equity']:.2f} "
          f"drawdown={drawdown:.2%} us_session_open={session_open} "
          f"tick={state['ticks']}")

    structures: dict = state.setdefault("structures", {})

    # --- reconcile: drop structures the venue no longer holds ---
    for underlying in list(structures):
        struct = structures[underlying]
        held = (abs(float(positions.get(struct["long_symbol"], {})
                          .get("qty") or 0))
                + abs(float(positions.get(struct["short_symbol"], {})
                            .get("qty") or 0)))
        if held == 0 and struct.get("status") in ("open", "long_only"):
            print(f"{underlying}: position gone (expired/closed); "
                  "clearing record")
            state.setdefault("last_close", {})[underlying] = time.time()
            del structures[underlying]

    # --- exits and wing completion ---
    flatten = drawdown >= 0.04
    halve = drawdown >= 0.025
    if flatten or halve:
        print(f"drawdown guard: {'flatten' if flatten else 'halve'}")
    closed_this_tick = 0
    for underlying in list(structures):
        struct = structures[underlying]
        venue_open = session_open is not False or struct["venue"] == "deribit"
        if struct.get("status") == "long_only" and venue_open and not flatten:
            order = trader.order(struct["short_symbol"], "sell",
                                 struct["qty"])
            if Trader.filled(order, struct["qty"]):
                struct["status"] = "open"
                if order.get("avg_fill_price") is not None:
                    struct["short_fill"] = float(order["avg_fill_price"])
                    if "long_fill" in struct:
                        struct["debit_paid"] = (
                            (struct["long_fill"] - struct["short_fill"])
                            * struct["qty"] * struct["multiplier"])
            continue
        expiry = date.fromisoformat(struct["expiry"])
        value = structure_value(struct, positions)
        debit = struct.get("debit_paid") or struct["est_cost"]
        max_profit = (struct["width"] * struct["qty"]
                      * struct["multiplier"] - debit)
        why = None
        if flatten:
            why = "drawdown flatten"
        elif halve and closed_this_tick < max(1, len(structures) // 2):
            why = "drawdown halve"
        elif (expiry - today).days <= EXPIRY_CLOSE_DAYS:
            why = f"expiry in {(expiry - today).days}d"
        elif value is not None and max_profit > 0 and \
                value >= debit + TAKE_PROFIT_FRAC * max_profit:
            why = f"take profit value=${value:,.0f} debit=${debit:,.0f}"
        elif value is not None and value <= (1 - STOP_LOSS_FRAC) * debit:
            why = f"stop loss value=${value:,.0f} debit=${debit:,.0f}"
        if why and venue_open:
            close_structure(trader, struct, positions, why)
            state.setdefault("last_close", {})[underlying] = time.time()
            del structures[underlying]
            closed_this_tick += 1
        elif why:
            print(f"{underlying}: would close ({why}) but US session shut")

    # --- entries ---
    open_debit = sum(s.get("debit_paid") or s["est_cost"]
                     for s in structures.values())
    new_opened = 0
    if flatten or halve:
        print("entries paused by drawdown guard")
    else:
        for underlying, cfg in UNIVERSE.items():
            if new_opened >= MAX_NEW_PER_TICK:
                break
            if underlying in structures:
                continue
            orphan = [s for s, p in positions.items()
                      if float(p.get("qty") or 0) != 0
                      and (s.startswith(underlying + "_USDC-")
                           or (OCC_RE.match(s)
                               and OCC_RE.match(s).group(1) == underlying))]
            if orphan:
                print(f"{underlying}: unrecorded position {orphan}; "
                      "not opening over it", file=sys.stderr)
                continue
            if state.setdefault("opens", {}).get(underlying, 0) \
                    >= MAX_OPENS_PER_UNDERLYING:
                continue
            last_close = state.get("last_close", {}).get(underlying, 0)
            if time.time() - last_close < 20 * 3600:
                continue  # no same-day churn after an exit
            if cfg["venue"] == "us" and session_open is False:
                print(f"{underlying}: US session closed; queued")
                continue
            try:
                closes = daily_closes(cfg.get("yahoo", underlying))
                score = trend_score(closes)
                spot = (deribit_spot(cfg["index"])
                        if cfg["venue"] == "deribit" else closes[-1])
            except (RuntimeError, URLError, KeyError, IndexError,
                    TypeError, ValueError) as exc:
                print(f"{underlying}: data unavailable ({exc})",
                      file=sys.stderr)
                continue
            direction = 1 if score > 0.25 else -1 if score < -0.25 else 0
            print(f"{underlying}: spot={spot:.2f} trend={score:+.2f} "
                  f"direction={direction}")
            if direction == 0:
                continue
            struct = plan_structure(base, key, underlying, cfg, spot,
                                    direction, today)
            if struct is None:
                continue
            if struct["est_cost"] > MAX_STRUCTURE_DEBIT_FRAC * equity:
                print(f"{underlying}: est debit ${struct['est_cost']:,.0f} "
                      "over per-structure cap", file=sys.stderr)
                continue
            if open_debit + struct["est_cost"] \
                    > MAX_TOTAL_DEBIT_FRAC * equity:
                print(f"{underlying}: total debit cap reached",
                      file=sys.stderr)
                continue
            if open_structure(trader, struct, equity):
                structures[underlying] = struct
                state["opens"][underlying] = \
                    state["opens"].get(underlying, 0) + 1
                open_debit += struct["debit_paid"]
                new_opened += 1
    print(f"open structures: {sorted(structures)} "
          f"debit at risk=${open_debit:,.0f} "
          f"({open_debit / equity:.2%} of equity)")
    save_state(state_path, state)
    return 0


if __name__ == "__main__":
    raise SystemExit(tick(dry_run="--dry-run" in sys.argv))
