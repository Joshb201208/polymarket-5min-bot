"""IBKR options orders from the desk's Alpaca-shaped bodies, with the live-money
pre-send guard (INTERFACES §7, §10).

Sign convention (same as Alpaca mleg): we always BUY the BAG; a positive lmtPrice
is a debit paid, a negative one a credit received.
https://ibkrguides.com/traderworkstation/transmit-a-combo-order.htm
Guaranteed (default) combos only; no NonGuaranteed routing tag is ever set.
https://www.interactivebrokers.com/docs/tws-api/doc/orders/place-order
Exercise / lapse: https://www.interactivebrokers.com/docs/tws-api/doc/orders/exercise-options

The guard (`check_option_body`) is independent of the desk's credit-sign probe
latch: it refuses before anything is sent when
- the order is a market order (no IBKR option order is ever unbounded, ruling (a));
- the limit's sign disagrees with the structure: a combo whose expiry payoff is
  never negative must be a debit, one never positive must be a credit; mixed or
  multi-expiry structures are checked against the net at the leg mids;
- |limit| exceeds the structure's maximum expiry value (paying more than it can
  ever be worth, or receiving more than its maximum loss);
- neither check can be made (no quotes for a structure the payoff cannot sign).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from stock_agent.broker import BrokerError, uncovered_option_open
from stock_agent.ibkr.contracts import ConIdCache, ContractError, bag_contract, is_cash_settled, option_contract, parse_occ
from stock_agent.ibkr.ib_types import Order

Quote = tuple[float | None, float | None]  # (bid, ask)
_EPS = 1e-9
MIN_MID_EDGE = 0.05  # a mid net closer to zero than this cannot sign the order


def _guard(msg: str, method: str = "submit_raw_order") -> BrokerError:
    return BrokerError("guard", f"refused: {msg}", method=method, path="ibkr")


@dataclass(frozen=True)
class _Leg:
    symbol: str
    sign: int  # +1 buy, -1 sell
    ratio: int


def _legs(body: Mapping[str, Any]) -> list[_Leg]:
    if body.get("order_class") == "mleg":
        raw = body.get("legs") or []
        out = [_Leg(str(lg.get("symbol") or ""), 1 if lg.get("side") == "buy" else -1,
                    int(str(lg.get("ratio_qty", "1")))) for lg in raw]
    else:
        out = [_Leg(str(body.get("symbol") or ""), 1 if body.get("side") == "buy" else -1, 1)]
    if not out or any(lg.ratio <= 0 for lg in out):
        raise _guard("bad legs")
    return out


def expiry_payoff_range(legs: list[_Leg]) -> tuple[float, float] | None:
    """(min, max) of the per-unit expiry payoff over all underlying prices, with
    +inf when unbounded above. None when the legs do not share one expiry."""
    parts = [parse_occ(lg.symbol) for lg in legs]
    if len({p.expiry for p in parts}) != 1 or len({p.root for p in parts}) != 1:
        return None
    strikes = sorted({float(p.strike) for p in parts})

    def value(s: float) -> float:
        v = 0.0
        for lg, p in zip(legs, parts, strict=True):
            k = float(p.strike)
            v += lg.sign * lg.ratio * (max(s - k, 0.0) if p.right == "C" else max(k - s, 0.0))
        return v

    pts = [0.0, *strikes]
    vals = [value(s) for s in pts]
    slope_up = sum(lg.sign * lg.ratio for lg, p in zip(legs, parts, strict=True) if p.right == "C")
    lo, hi = min(vals), max(vals)
    if slope_up > 0:
        hi = math.inf
    elif slope_up < 0:
        lo = -math.inf
    return lo, hi


def mid_net(legs: list[_Leg], quotes: Mapping[str, Quote] | None) -> float | None:
    if not quotes:
        return None
    net = 0.0
    for lg in legs:
        bid, ask = quotes.get(lg.symbol, (None, None))
        if bid is None or ask is None or bid < 0 or ask <= 0 or ask < bid:
            return None
        net += lg.sign * lg.ratio * (bid + ask) / 2
    return net


def check_option_body(body: Mapping[str, Any], *, quotes: Mapping[str, Quote] | None = None) -> float:
    """Return the signed per-unit limit (Alpaca/IBKR BAG convention) or raise guard."""
    if body.get("type") != "limit":
        raise _guard("IBKR option orders must be limit orders (no market orders)")
    try:
        limit = float(str(body.get("limit_price")))
    except ValueError as e:
        raise _guard("limit_price is not a number") from e
    if not math.isfinite(limit) or abs(limit) < _EPS:
        raise _guard("limit_price must be finite and non-zero")
    why = uncovered_option_open(dict(body))
    if why:
        raise _guard(why)
    legs = _legs(body)
    try:
        for lg in legs:
            parse_occ(lg.symbol)
    except ContractError as e:
        raise _guard(str(e)) from e
    if body.get("order_class") != "mleg":
        # single leg: Alpaca carries an unsigned price; sign it by side
        if limit < 0:
            raise _guard("single-leg limit must be positive")
        return limit if legs[0].sign > 0 else -limit
    rng = expiry_payoff_range(legs)
    signed_by_payoff = False
    if rng is not None:
        lo, hi = rng
        if lo >= -_EPS:  # never worth less than zero: only ever a debit
            if limit < 0:
                raise _guard(f"credit limit {limit} on a structure that can only be bought for a debit")
            signed_by_payoff = True
        elif hi <= _EPS:  # never worth more than zero: only ever a credit
            if limit > 0:
                raise _guard(f"debit limit {limit} on a structure that can only be sold for a credit")
            signed_by_payoff = True
        cap = hi if limit > 0 else -lo
        if math.isfinite(cap) and abs(limit) > cap + 0.005:
            raise _guard(f"|limit| {abs(limit)} exceeds the structure's maximum value {round(cap, 2)}")
    if not signed_by_payoff:
        m = mid_net(legs, quotes)
        if m is None:
            raise _guard("no two-sided quotes on every leg to check the combo's sign")
        if abs(m) < MIN_MID_EDGE:
            raise _guard(f"mid net {round(m, 3)} too close to zero to sign the combo")
        if (m > 0) != (limit > 0):
            raise _guard(f"limit {limit} has the opposite sign of the mid net {round(m, 2)}")
    return limit


async def build_option_order(ib: Any, cache: ConIdCache, body: Mapping[str, Any], *, account: str,
                             quotes: Mapping[str, Quote] | None = None) -> tuple[Any, Any]:
    """Alpaca-shaped option body -> (Contract, Order) ready for placeOrder. Raises guard."""
    if not account:
        raise _guard("no pinned IBKR account")
    cid = str(body.get("client_order_id") or "")
    if not cid:
        raise ValueError("client_order_id is required")
    tif = str(body.get("time_in_force") or "day").upper()
    if tif != "DAY":
        raise _guard(f"time_in_force {tif} is not supported for options")
    limit = check_option_body(body, quotes=quotes)
    legs = _legs(body)
    try:
        con = await cache.resolve(ib, [lg.symbol for lg in legs])
    except ContractError as e:
        raise _guard(str(e)) from e
    qty = float(str(body.get("qty")))
    if qty <= 0 or qty != int(qty):
        raise _guard("quantity must be a whole number of units")
    if body.get("order_class") == "mleg":
        roots = {parse_occ(lg.symbol).root for lg in legs}
        if len(roots) != 1:
            raise _guard("combo legs must share one underlying")
        contract = bag_contract(roots.pop(), [(con[lg.symbol], lg.ratio, "BUY" if lg.sign > 0 else "SELL")
                                              for lg in legs])
        action, price = "BUY", limit
    else:
        contract = option_contract(legs[0].symbol)
        contract.conId = con[legs[0].symbol]
        action, price = ("BUY" if legs[0].sign > 0 else "SELL"), abs(limit)
    order = Order(action=action, totalQuantity=qty, orderType="LMT", lmtPrice=round(price, 2), tif="DAY",
                  orderRef=cid, account=account, transmit=True)
    return contract, order


EXERCISE, LAPSE = 1, 2


def exercise_args(symbol: str, qty: int, *, account: str, exercise: bool) -> tuple[Any, int, int, str, int]:
    """Arguments for ib.exerciseOptions(contract, action, qty, account, override).
    Never for cash-settled index options (no delivery; settled by the exchange)."""
    if is_cash_settled(symbol):
        raise _guard(f"{symbol} is cash-settled; no exercise instruction is sent", "exercise")
    if not account:
        raise _guard("no pinned IBKR account", "exercise")
    if qty <= 0:
        raise _guard("exercise quantity must be positive", "exercise")
    contract = option_contract(symbol)
    return (contract, EXERCISE, int(qty), account, 0) if exercise else (contract, LAPSE, int(qty), account, 1)


__all__ = ["EXERCISE", "LAPSE", "MIN_MID_EDGE", "build_option_order", "check_option_body", "exercise_args",
           "expiry_payoff_range", "mid_net"]
