"""Pure translation between ib_async objects and the bot's Alpaca-shaped models.

No I/O. Objects are read duck-typed by their ib_async 2.1.0 attribute names.
Sources (each behaviour relied on):
- Order fields: https://www.interactivebrokers.com/docs/tws-api/ref/order
- Order statuses: https://www.interactivebrokers.com/docs/tws-api/doc/order-management/order-status
  and https://interactivebrokers.github.io/tws-api/order_submission.html (PreSubmitted =
  simulated order accepted by the IB system, not yet elected; Submitted = working at
  the destination)
- Unset numeric values are DBL_MAX: https://www.interactivebrokers.com/docs/tws-api/doc/unset-values
- Executions / corrections / orderRef: https://www.interactivebrokers.com/docs/tws-api/doc/order-management/execution-details
- Manual (TWS) orders carry API order id 0 or negative:
  https://www.interactivebrokers.com/docs/tws-api/doc/orders/modify-order
- Error codes: https://www.interactivebrokers.com/docs/tws-api/doc/error/codes
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from stock_agent.broker import BrokerError, BrokerOrder, BrokerPosition, OrderRequest, round_price

UNSET_ABOVE = 1e300  # ib_async uses UNSET_DOUBLE = sys.float_info.max; mirrors may use None


def unset(x: Any) -> bool:
    if x is None:
        return True
    try:
        f = float(x)
    except (TypeError, ValueError):
        return True
    return not math.isfinite(f) or abs(f) >= UNSET_ABOVE


def num(x: Any) -> float | None:
    return None if unset(x) else float(x)


# ----------------------------------------------------------------- statuses

WORKING_AT_IBKR = frozenset({"PreSubmitted", "Submitted"})
_STATUS = {
    "PendingSubmit": "pending_new",
    "ApiPending": "pending_new",
    "PreSubmitted": "accepted",
    "Submitted": "new",
    "PendingCancel": "pending_cancel",
    "PreCancelled": "pending_cancel",
    "Cancelled": "canceled",
    "ApiCancelled": "canceled",
    "Filled": "filled",
    "Inactive": "rejected",
}
# ib_async writes these locally; they are not server states (ib_async wrapper.error).
_SYNTHETIC = frozenset({"ValidationError", "ApiUpdate", ""})


def server_status(trade: Any) -> str:
    """The last status the server sent. ib_async overwrites orderStatus.status with
    'ValidationError' on warnings and with 'Cancelled' on any order error, even for a
    rejected modify of a live order; such log entries carry a non-zero errorCode."""
    status = getattr(trade.orderStatus, "status", "") or ""
    log = list(getattr(trade, "log", []) or [])
    if log and getattr(log[-1], "errorCode", 0) and log[-1].status == status:
        for entry in reversed(log):
            if not getattr(entry, "errorCode", 0) and entry.status not in _SYNTHETIC:
                return entry.status
        return "PendingSubmit"
    if status in _SYNTHETIC:
        for entry in reversed(log):
            if not getattr(entry, "errorCode", 0) and entry.status not in _SYNTHETIC:
                return entry.status
        return "PendingSubmit"
    return status


def last_error(trade: Any) -> tuple[int, str] | None:
    for entry in reversed(list(getattr(trade, "log", []) or [])):
        if getattr(entry, "errorCode", 0):
            return int(entry.errorCode), str(entry.message)
    return None


def locally_cancelled_after_error(trade: Any) -> bool:
    """True when ib_async marked the order Cancelled because of an error message, i.e.
    the server has not itself said Cancelled. The caller must re-read the server."""
    status = getattr(trade.orderStatus, "status", "")
    log = list(getattr(trade, "log", []) or [])
    return status == "Cancelled" and bool(log) and bool(getattr(log[-1], "errorCode", 0))


def alpaca_status(ib_status: str, filled: float, total: float) -> str:
    st = _STATUS.get(ib_status, "accepted")
    if st in ("new", "accepted") and filled > 0:
        return "partially_filled" if filled < total else "filled"
    return st


# ----------------------------------------------------------------- symbols


def stock_symbol(contract: Any) -> str:
    """IB writes share classes with a space ('BRK B'); the bot uses 'BRK.B'."""
    return (getattr(contract, "localSymbol", "") or getattr(contract, "symbol", "")).strip().replace(" ", ".")


def option_symbol(contract: Any) -> str:
    """OCC without padding, from localSymbol (INTERFACES v1.1 §7)."""
    return (getattr(contract, "localSymbol", "") or "").replace(" ", "")


def bot_symbol(contract: Any) -> str:
    sec = getattr(contract, "secType", "")
    if sec == "OPT":
        return option_symbol(contract)
    if sec == "STK":
        return stock_symbol(contract)
    return getattr(contract, "localSymbol", "") or getattr(contract, "symbol", "")


def asset_class(contract: Any) -> str:
    return {"STK": "us_equity", "OPT": "us_option"}.get(getattr(contract, "secType", ""), "other")


def multiplier(contract: Any) -> float:
    try:
        m = float(getattr(contract, "multiplier", "") or 1)
    except ValueError:
        return 1.0
    return m if m > 0 else 1.0


def ib_symbol(symbol: str) -> str:
    """Bot stock symbol -> IB symbol ('BRK.B' -> 'BRK B')."""
    return symbol.upper().replace(".", " ")


# ----------------------------------------------------------------- origin

OWN = "own"
FOREIGN_MANUAL = "ibkr::external_manual"
FOREIGN_API = "ibkr::external_api"
FOREIGN_UNMAPPED = "ibkr::external_unmapped"
LIQUIDATION = "ibkr::liquidation"


def order_origin(order: Any, *, our_client_id: int, known_ref: bool) -> str:
    """'own' only for our clientId AND an orderRef present in the persisted id map.
    Manual TWS / mobile / web orders have clientId 0 or an API order id <= 0."""
    client_id = int(getattr(order, "clientId", 0) or 0)
    order_id = int(getattr(order, "orderId", 0) or 0)
    if client_id == 0 or order_id <= 0:
        return FOREIGN_MANUAL
    if client_id != our_client_id:
        return FOREIGN_API
    return OWN if known_ref else FOREIGN_UNMAPPED


# ----------------------------------------------------------------- ids


def order_id_of(order: Any, status: Any | None = None) -> str:
    perm = int(getattr(order, "permId", 0) or 0) or int(getattr(status, "permId", 0) or 0)
    if perm > 0:
        return str(perm)
    return f"pending:{int(getattr(order, 'clientId', 0) or 0)}:{int(getattr(order, 'orderId', 0) or 0)}"


def parse_pending(order_id: str) -> tuple[int, int] | None:
    if not order_id.startswith("pending:"):
        return None
    try:
        _, c, o = order_id.split(":")
        return int(c), int(o)
    except ValueError:
        return None


def correction_key(exec_id: str) -> str:
    """Corrections share the execId up to its final '.'."""
    return exec_id.rsplit(".", 1)[0] if "." in exec_id else exec_id


# ----------------------------------------------------------------- orders out

_TYPES = {"market": "MKT", "limit": "LMT", "stop": "STP", "stop_limit": "STP LMT"}
_TIFS = {"day": "DAY", "gtc": "GTC", "opg": "OPG", "ioc": "IOC", "fok": "FOK"}


def guard(msg: str) -> BrokerError:
    return BrokerError("guard", f"refused: {msg}", method="POST", path="ibkr:placeOrder")


def whole_shares(qty: float) -> int:
    """I15: stocks are whole shares only. The TWS API cannot send fractional share
    orders (error 10243): https://www.interactivebrokers.com/support/faq/content/fractional-share-trading-1163260722"""
    if not math.isfinite(qty) or qty <= 0 or Decimal(str(qty)) != Decimal(str(qty)).to_integral_value():
        raise guard(f"fractional quantity {qty!r}: IBKR API trades whole shares only")
    return int(qty)


def stock_order_fields(req: OrderRequest, *, account: str) -> dict[str, Any]:
    """OrderRequest -> keyword fields for ib_types.Order (no I/O)."""
    if req.type not in _TYPES:
        raise guard(f"order type {req.type} is not supported on IBKR stocks")
    if req.time_in_force not in _TIFS:
        raise guard(f"time in force {req.time_in_force} is not supported on IBKR stocks")
    qty = whole_shares(req.qty)
    order_type = _TYPES[req.type]
    if req.extended_hours and order_type != "LMT":
        # Stock MKT/STP orders are active only in regular hours:
        # https://www.interactivebrokers.com/support/faq/content/trade-stocks-during-pre-market-1163236986
        raise guard(f"extended hours needs a limit order ({req.type} given)")
    fields: dict[str, Any] = {
        "action": "BUY" if req.side == "buy" else "SELL",
        "totalQuantity": qty,
        "orderType": order_type,
        "tif": _TIFS[req.time_in_force],
        "orderRef": req.client_order_id,
        "account": account,
        "transmit": True,
        "outsideRth": bool(req.extended_hours),
    }
    if order_type in ("LMT", "STP LMT"):
        if req.limit_price is None or not req.limit_price > 0:
            raise guard("limit order without a positive limit price")
        fields["lmtPrice"] = round_price(req.limit_price)
    if order_type in ("STP", "STP LMT"):
        if req.stop_price is None or not req.stop_price > 0:
            raise guard("stop order without a positive stop price")
        fields["auxPrice"] = round_price(req.stop_price)
    return fields


# ----------------------------------------------------------------- orders in

_TYPES_IN = {v: k for k, v in _TYPES.items()} | {"TRAIL": "trailing_stop"}
_TIFS_IN = {v: k for k, v in _TIFS.items()}


def _when(x: Any) -> datetime | None:
    if isinstance(x, datetime):
        return x if x.tzinfo else x.replace(tzinfo=timezone.utc)
    return None


def to_broker_order(trade: Any, *, origin: str, client_order_id: str | None = None,
                    status: str | None = None) -> BrokerOrder:
    order, st, contract = trade.order, trade.orderStatus, trade.contract
    status_ib = server_status(trade)
    filled = float(getattr(st, "filled", 0) or 0)
    total = float(getattr(order, "totalQuantity", 0) or 0)
    fills = list(getattr(trade, "fills", []) or [])
    if fills and contract.secType != "BAG":  # executions count even when a status message is missing
        filled = max(filled, sum(float(f.execution.shares) for f in fills))
    status = status or alpaca_status(status_ib, filled, total)
    ref = getattr(order, "orderRef", "") or ""
    cid = client_order_id if client_order_id is not None else ref
    if origin != OWN and cid.startswith("sa-"):
        cid = f"foreign:{cid}"  # never let a foreign order look like ours by prefix
    times = [_when(getattr(e, "time", None)) for e in getattr(trade, "log", []) or []]
    times = [t for t in times if t]
    fill_times = [_when(getattr(f, "time", None)) for f in fills]
    fill_times = [t for t in fill_times if t]
    avg = num(getattr(st, "avgFillPrice", None))
    return BrokerOrder(
        id=order_id_of(order, st),
        client_order_id=cid,
        symbol=bot_symbol(contract),
        asset_class=asset_class(contract),
        side="buy" if getattr(order, "action", "") == "BUY" else "sell",
        type=_TYPES_IN.get(getattr(order, "orderType", ""), str(getattr(order, "orderType", "")).lower()),
        order_class="mleg" if contract.secType == "BAG" else "simple",
        status=status,
        qty=total,
        filled_qty=filled,
        filled_avg_price=avg if avg and filled > 0 else None,
        limit_price=num(getattr(order, "lmtPrice", None)),
        stop_price=num(getattr(order, "auxPrice", None)) if order.orderType in ("STP", "STP LMT") else None,
        time_in_force=_TIFS_IN.get(getattr(order, "tif", ""), str(getattr(order, "tif", "")).lower()),
        extended_hours=bool(getattr(order, "outsideRth", False)),
        submitted_at=times[0] if times else None,
        created_at=times[0] if times else None,
        updated_at=times[-1] if times else None,
        filled_at=max(fill_times) if status == "filled" and fill_times else None,
        canceled_at=times[-1] if status == "canceled" and times else None,
        failed_at=times[-1] if status == "rejected" and times else None,
        source=None if origin == OWN else origin,
        legs=_combo_legs(trade, status, total) if contract.secType == "BAG" else [],
    )


def _combo_legs(trade: Any, status: str, units: float) -> list[BrokerOrder]:
    """Per-leg views of a BAG order from its leg executions. ib_async matches every leg
    execution to the combo's Trade by orderId, so trade.fills holds the BAG summary rows
    plus one row per leg fill (leg contract):
    https://github.com/ib-api-reloaded/ib_async/blob/main/ib_async/wrapper.py (execDetails).
    Leg ratio comes from contract.comboLegs. Legs that have not filled yet are listed only
    when an execution named them (comboLegs carry a conId, not the OCC symbol)."""
    ratios = {int(getattr(cl, "conId", 0) or 0): float(getattr(cl, "ratio", 1) or 1)
              for cl in getattr(trade.contract, "comboLegs", None) or []}
    by_leg: dict[int, list[Any]] = {}
    for f in getattr(trade, "fills", []) or []:
        if getattr(f.contract, "secType", "") == "BAG":
            continue
        by_leg.setdefault(int(getattr(f.contract, "conId", 0) or 0), []).append(f)
    out = []
    for con_id, fills in by_leg.items():
        shares = sum(float(f.execution.shares) for f in fills)
        px = sum(float(f.execution.shares) * float(f.execution.price) for f in fills) / shares if shares else None
        ratio = ratios.get(con_id, 1.0)
        out.append(BrokerOrder(
            id=f"{order_id_of(trade.order, trade.orderStatus)}:{con_id}", symbol=bot_symbol(fills[0].contract),
            asset_class=asset_class(fills[0].contract), side="buy" if fills[0].execution.side == "BOT" else "sell",
            type="limit", order_class="mleg", status=status, qty=ratio * units, filled_qty=shares,
            filled_avg_price=px, ratio_qty=ratio))
    return out


# ----------------------------------------------------------------- positions


def to_position(pos: Any, *, portfolio_item: Any | None, reserved: float) -> BrokerPosition:
    """`reserved` = unfilled qty of open closing-side orders on this symbol (any origin)."""
    contract = pos.contract
    qty = float(pos.position)
    mult = multiplier(contract) if contract.secType == "OPT" else 1.0
    avg = float(num(pos.avgCost) or 0.0) / mult
    sign = 1 if qty >= 0 else -1
    avail = sign * max(abs(qty) - reserved, 0.0)
    price = mv = upl = None
    if portfolio_item is not None:
        price = num(portfolio_item.marketPrice)
        mv = num(portfolio_item.marketValue)
        upl = num(portfolio_item.unrealizedPNL)
    cost = avg * qty * mult
    return BrokerPosition(
        symbol=bot_symbol(contract), asset_class=asset_class(contract),
        side="long" if qty >= 0 else "short", qty=qty, qty_available=avail,
        avg_entry_price=avg, current_price=price, market_value=mv, cost_basis=cost,
        unrealized_pl=upl, unrealized_plpc=(upl / abs(cost)) if upl is not None and cost else None,
    )


# ----------------------------------------------------------------- stop proof


@dataclass(frozen=True)
class StopExpectation:
    symbol: str
    qty: float
    stop_price: float
    client_order_id: str


@dataclass(frozen=True)
class StopProof:
    client_order_id: str
    protecting: bool
    reason: str
    order_id: str | None = None
    status: str | None = None


def stop_proof(trade: Any | None, exp: StopExpectation, *, account: str, origin: str,
               seen_in_generation: bool) -> StopProof:
    """'protecting' only on proof that IBKR holds a working sell stop for us (lead (a))."""
    if trade is None:
        return StopProof(exp.client_order_id, False, "missing: not among the account's open orders")
    o, st = trade.order, trade.orderStatus
    oid = order_id_of(o, st)
    status = server_status(trade)

    def no(reason: str) -> StopProof:
        return StopProof(exp.client_order_id, False, reason, oid, status)

    if origin != OWN:
        return no(f"not our order ({origin})")
    if not seen_in_generation:
        return no("not re-read from IBKR in the current connection generation")
    if (getattr(o, "account", "") or account) != account:
        return no("order is in a different account")
    if status not in WORKING_AT_IBKR:
        return no(f"status {status} is not working at IBKR")
    if int(getattr(o, "permId", 0) or getattr(st, "permId", 0) or 0) <= 0:
        return no("no permId yet")
    if getattr(st, "whyHeld", ""):
        return no(f"held: {st.whyHeld}")
    if not getattr(o, "transmit", True):
        return no("not transmitted")
    if o.orderType != "STP" or o.action != "SELL":
        return no(f"not a sell stop ({o.action} {o.orderType})")
    if o.tif != "GTC":
        return no(f"tif {o.tif} is not GTC")
    if bot_symbol(trade.contract) != exp.symbol:
        return no("symbol differs")
    remaining = float(getattr(st, "remaining", 0) or 0) or float(o.totalQuantity)
    if abs(remaining - float(exp.qty)) > 1e-9:
        return no(f"quantity {remaining:g} differs from {exp.qty:g}")
    aux = num(o.auxPrice)
    if aux is None or abs(aux - round_price(exp.stop_price)) > 1e-9:
        return no(f"stop price {aux} differs from {exp.stop_price}")
    return StopProof(exp.client_order_id, True, "working at IBKR", oid, status)


# ----------------------------------------------------------------- fills


def fill_activity(fill: Any, *, origin: str) -> dict[str, Any]:
    """One execution -> Alpaca-shaped FILL dict (INTERFACES v1.1 §7)."""
    ex, contract = fill.execution, fill.contract
    rep = getattr(fill, "commissionReport", None)
    commission = None
    if rep is not None and getattr(rep, "execId", "") and not unset(getattr(rep, "commission", None)):
        commission = float(rep.commission)
    t = _when(getattr(ex, "time", None)) or _when(getattr(fill, "time", None))
    perm = int(getattr(ex, "permId", 0) or 0)
    return {
        "id": ex.execId,
        "activity_type": "FILL",
        "transaction_time": t.astimezone(timezone.utc).isoformat() if t else None,
        "symbol": bot_symbol(contract),
        "side": "buy" if ex.side == "BOT" else "sell",
        "qty": float(ex.shares),
        "price": float(ex.price),
        "cum_qty": float(getattr(ex, "cumQty", 0) or 0),
        "order_id": str(perm) if perm > 0 else None,
        "client_order_id": getattr(ex, "orderRef", "") or "",
        "exec_id": ex.execId,
        "correction_key": correction_key(ex.execId),
        "commission": commission,
        "commission_currency": (getattr(rep, "currency", "") or None) if commission is not None else None,
        "source": "ibkr_execution",
        "foreign": perm == 0 or origin != OWN,
        "origin": LIQUIDATION if int(getattr(ex, "liquidation", 0) or 0) else origin,
        "sec_type": contract.secType,
    }


# ----------------------------------------------------------------- error codes

CONNECTIVITY_LOST = frozenset({1100, 2110})
CONNECTIVITY_RESTORED = frozenset({1101, 1102})
INFO_CODES = frozenset({2104, 2106, 2107, 2108, 2119, 2158, 2100, 2150})
ORDER_REJECT_CODES = frozenset({103, 104, 105, 110, 135, 161, 200, 201, 202, 203, 382, 383, 387, 404, 434,
                                10147, 10148, 10243, 10311})


def error_kind(code: int) -> str:
    if code in (100,):
        return "rate_limited"
    if code in (502, 504, 1100, 2110, 10197, 326, 1300, 507):
        return "network"
    if code in (135, 10147):
        return "not_found"
    if code in (104, 161, 10148):
        return "conflict"
    return "rejected"


__all__ = [
    "FOREIGN_API", "FOREIGN_MANUAL", "FOREIGN_UNMAPPED", "LIQUIDATION", "OWN", "StopExpectation", "StopProof",
    "WORKING_AT_IBKR", "alpaca_status", "bot_symbol", "correction_key", "error_kind", "fill_activity",
    "ib_symbol", "last_error", "locally_cancelled_after_error", "num", "order_id_of", "order_origin",
    "parse_pending", "server_status", "stock_order_fields", "stop_proof", "to_broker_order", "to_position",
    "unset", "whole_shares",
]
