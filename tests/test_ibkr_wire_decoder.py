"""Wire types: synthetic TWS field lists through the REAL ib_async Decoder -> Wrapper.

For every message the stock adapter reads on Friday's path (openOrder, orderStatus,
completedOrder, execDetails, position, accountSummary / accountValue, contractDetails,
tick price/size, error) the fields arrive as strings and the Decoder casts them by each
dataclass field's default type. These tests push wire strings through the real Decoder at
server versions 176 and 178 and assert (1) the decoded type of every scalar field equals
the SDK default type (nothing on the stock path stays a raw str), (2) the adapter's own
comparisons hold on those objects (W9b stop proof, raw orderStatus hook, account capture,
stream proof, upstream error codes, mapping), and (3) a pinned list of the fields where the
mirror (no-ib_async) types differ from what the wire produces. Real-SDK venvs only.
Synthetic data only: U0000001, round numbers, 0000-style ids.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import logging
import sys
from datetime import datetime
from decimal import Decimal

import pytest

from stock_agent.ibkr import ib_types
from tests.test_ibkr_equity import _gateway_marker  # noqa: F401 - autouse marker fixture

pytestmark = pytest.mark.skipif(not ib_types.REAL_IB_ASYNC, reason="needs the real ib_async SDK")

if ib_types.REAL_IB_ASYNC:
    import ib_async
    from ib_async.decoder import Decoder

SVS = (176, 178)
UNSET_WIRE = "1.7976931348623157E308"
ACCT = "U0000001"
CON = 100000
SCALARS = (int, float, str, bool)


# ------------------------------------------------------------------ wire plumbing

class _Errors(logging.Handler):
    """The Decoder swallows every handler exception into its logger: collect them."""

    def __init__(self):
        super().__init__(logging.ERROR)
        self.seen: list[str] = []

    def emit(self, record):
        self.seen.append(record.getMessage()[:300])


@pytest.fixture
def decoder_errors():
    h = _Errors()
    lg = logging.getLogger("ib_async.Decoder")
    lg.addHandler(h)
    yield h.seen
    lg.removeHandler(h)


def _ib():
    ib = ib_async.IB()
    ib.wrapper._results["completedOrders"] = []
    return ib


def _scalars(objs):
    out = {}
    for name, o in objs.items():
        for f in dataclasses.fields(o):
            v = getattr(o, f.name)
            if isinstance(v, SCALARS):
                out[(name, f.name)] = v
    return out


def _last_open(ib):
    t = list(ib.wrapper.trades.values())
    return {"order": t[-1].order, "contract": t[-1].contract, "orderStatus": t[-1].orderStatus} if t else {}


def _last_completed(ib):
    t = ib.wrapper._results["completedOrders"]
    return {"order": t[-1].order, "contract": t[-1].contract, "orderStatus": t[-1].orderStatus} if t else {}


def _last_details(ib):
    r = ib.wrapper._results.get(0) or []
    return {"details": r[-1], "contract": r[-1].contract} if r else {}


def _base(mid, n):
    f = [str(mid)] + ["0"] * n
    if mid == 11:
        f[15] = "20261204 14:35:30 US/Eastern"     # execDetails time string
    return f


def _last_fill(ib):
    f = list(ib.wrapper.fills.values())
    return {"execution": f[-1].execution, "contract": f[-1].contract} if f else {}


_LAYOUTS: dict = {}
_SPECS = {5: _last_open, 101: _last_completed, 10: _last_details, 11: _last_fill}


def _layout(mid, sv, n=420):
    """(object, attr) -> wire index, found by moving one field at a time through the real
    Decoder (no hand-copied field order to drift from the SDK)."""
    key = (mid, sv)
    if key in _LAYOUTS:
        return _LAYOUTS[key]
    extract = _SPECS[mid]

    def run(fields):
        ib = _ib()
        ib.wrapper._results[0] = []
        Decoder(ib.wrapper, sv).interpret(fields)
        return _scalars(extract(ib))

    lg = logging.getLogger("ib_async.Decoder")
    was, lg.disabled = lg.disabled, True        # probes that hit a count field fail by design
    try:
        return _probe(mid, n, run, key)
    finally:
        lg.disabled = was


def _probe(mid, n, run, key):
    b = run(_base(mid, n))
    assert b, f"msg {mid}: the all-zero base did not decode"
    m = {}
    for i in range(1, n):
        f = _base(mid, n)
        if f[i] != "0":
            continue
        f[i] = "7"
        for k, v in run(f).items():
            if k in b and v != b[k] and k not in m:
                m[k] = i
    _LAYOUTS[key] = m
    return m


def _fields(mid, sv, values, n=420):
    lay = _layout(mid, sv, n)
    f = _base(mid, n)
    for k, v in values.items():
        f[lay[k]] = v
    return f


def _open_order_wire(sv, over=None):
    v = {("order", "orderId"): "950", ("contract", "conId"): str(CON), ("contract", "symbol"): "SPYX",
         ("contract", "secType"): "STK", ("contract", "exchange"): "SMART", ("contract", "currency"): "USD",
         ("contract", "localSymbol"): "SPYX", ("contract", "multiplier"): "",
         ("contract", "lastTradeDateOrContractMonth"): "", ("contract", "right"): "",
         ("contract", "tradingClass"): "SPYX", ("contract", "strike"): "0",
         ("order", "action"): "SELL", ("order", "totalQuantity"): "29", ("order", "orderType"): "STP",
         ("order", "lmtPrice"): UNSET_WIRE, ("order", "auxPrice"): "35", ("order", "tif"): "GTC",
         ("order", "account"): ACCT, ("order", "orderRef"): "sa-stop-0002", ("order", "clientId"): "7",
         ("order", "permId"): "1000050", ("orderStatus", "status"): "Submitted"}
    v.update(over or {})
    return _fields(5, sv, v)


def _status_wire(oid="950", status="Submitted", filled="0", remaining="29", perm="1000050", cid="7"):
    # msg 3 (skip=1): orderId status filled remaining avgFillPrice permId parentId lastFillPrice
    # clientId whyHeld mktCapPrice
    return ["3", oid, status, filled, remaining, "0", perm, "0", "0", cid, "", "0"]


# ------------------------------------------------------------------ (1) decoded types

def _sdk_default_type(obj, name):
    f = {x.name: x for x in dataclasses.fields(obj)}[name]
    if f.default is not dataclasses.MISSING:
        return type(f.default)
    return type(f.default_factory()) if f.default_factory is not dataclasses.MISSING else None


def _decoded_messages(sv):
    """One realistic synthetic instance of each stock-path message, decoded for real."""
    ib = _ib()
    ib.wrapper._results[0] = []
    d = Decoder(ib.wrapper, sv)
    d.interpret(_open_order_wire(sv))
    d.interpret(_status_wire())
    d.interpret(_fields(101, sv, {("contract", "conId"): str(CON), ("contract", "symbol"): "SPYX",
                                  ("contract", "secType"): "STK", ("order", "action"): "SELL",
                                  ("order", "totalQuantity"): "29", ("order", "permId"): "1000050",
                                  ("order", "filledQuantity"): "29", ("order", "account"): ACCT,
                                  ("order", "orderRef"): "sa-exit-29",
                                  ("orderStatus", "status"): "Filled"}))
    d.interpret(_fields(11, sv, {("execution", "orderId"): "950", ("contract", "conId"): str(CON),
                                 ("contract", "symbol"): "SPYX", ("contract", "secType"): "STK",
                                 ("execution", "execId"): "0000e1.01.01", ("execution", "acctNumber"): ACCT,
                                 ("execution", "side"): "SLD", ("execution", "shares"): "29",
                                 ("execution", "price"): "35.5", ("execution", "permId"): "1000050",
                                 ("execution", "clientId"): "7", ("execution", "cumQty"): "29",
                                 ("execution", "avgPrice"): "35.5", ("execution", "orderRef"): "sa-exit-29"}))
    d.interpret(_fields(10, sv, {("contract", "conId"): str(CON), ("contract", "symbol"): "SPYX",
                                 ("contract", "secType"): "STK", ("contract", "currency"): "USD",
                                 ("details", "minTick"): "0.01", ("details", "priceMagnifier"): "1",
                                 ("details", "minSize"): "1", ("details", "sizeIncrement"): "1",
                                 ("details", "underConId"): "0", ("details", "validExchanges"): "SMART,ARCA"}))
    d.interpret(["61", "3", ACCT, str(CON), "SPYX", "STK", "", "0", "", "", "ARCA", "USD", "SPYX", "SPYX",
                 "29", "30.25"])
    return ib


@pytest.mark.parametrize("sv", SVS)
def test_every_stock_path_scalar_decodes_to_its_sdk_default_type(sv, decoder_errors):
    ib = _decoded_messages(sv)
    assert decoder_errors == []
    objs = {"open." + k: v for k, v in _last_open(ib).items()}
    objs.update({"completed." + k: v for k, v in _last_completed(ib).items()})
    objs.update({"exec." + k: v for k, v in _last_fill(ib).items()})
    objs.update({"details." + k: v for k, v in _last_details(ib).items()})
    [pos] = ib.positions(ACCT)
    objs["position.contract"] = pos.contract
    bad = []
    for name, o in objs.items():
        for f in dataclasses.fields(o):
            v, want = getattr(o, f.name), _sdk_default_type(o, f.name)
            if want in SCALARS and type(v) is not want:
                bad.append(f"{name}.{f.name}: {type(v).__name__} {v!r} (default {want.__name__})")
    assert bad == []
    assert isinstance(_last_fill(ib)["execution"].time, datetime)
    assert type(pos.position) is float and type(pos.avgCost) is float and pos.account == ACCT


def test_option_chain_parameters_stay_raw_strings_on_the_wire():
    """The live bug class (options path, documented): securityDefinitionOptionParameter is
    not cast, so underlyingConId and multiplier arrive as str."""
    got = []

    class W:
        def securityDefinitionOptionParameter(self, *a):
            got.append(a)
    Decoder(W(), 178).interpret(["75", "1", "SPYX", "100000", "SPYX", "100", "1", "20261218", "1", "50"])
    [(_req, _exch, under, _tc, mult, _exp, _strikes)] = got
    assert type(under) is str and type(mult) is str


# ------------------------------------------------------------------ (2) adapter comparisons

@pytest.mark.parametrize("sv", SVS)
def test_w9b_working_stop_proof_holds_on_decoded_objects(sv, decoder_errors):
    """The client's raw orderStatus hook and _working_stop on a stop decoded from the wire."""
    from tests.test_ibkr_entry_fence import SPYX_CON, _sell_29
    from tests.test_ibkr_equity import LIVE, run
    from tests.test_ibkr_w9_shapes import _reserve

    async def go():
        _fake, c, _t = await _sell_29()
        try:
            real = _ib()
            c._install_raw_status(real.wrapper)
            d = Decoder(real.wrapper, sv)
            d.interpret(_open_order_wire(sv, {
                ("contract", "conId"): str(SPYX_CON), ("order", "account"): LIVE,
                ("order", "clientId"): str(c.settings.client_id)}))
            d.interpret(_status_wire(cid=str(c.settings.client_id)))
            [t] = list(real.wrapper.trades.values())
            assert type(t.order.permId) is int and type(t.order.clientId) is int
            assert type(t.order.totalQuantity) is float and type(t.contract.conId) is int
            raw = c._raw_of(t.order.permId, t.order.clientId, t.order.orderId)
            assert raw is not None and type(raw["filled"]) is float and type(raw["remaining"]) is float
            _reserve(c, t)
            assert c._working_stop(t, SPYX_CON, c.orders.open_sell_intents()) == Decimal(29)
            # the same stop with another permId on the wire: no proof
            d.interpret(_status_wire(perm="1000051", cid=str(c.settings.client_id)))
            assert c._working_stop(t, SPYX_CON, c.orders.open_sell_intents()) is None
        finally:
            await c.aclose()
    run(go())
    assert decoder_errors == []


@pytest.mark.parametrize("sv", SVS)
@pytest.mark.parametrize("aux", [UNSET_WIRE, "", "0", "-35", "1e10", "nan", "inf"])
def test_w9b_a_decoded_stop_without_a_bounded_stop_price_is_never_cover(sv, aux, decoder_errors):
    """The probe's stop proof reads auxPrice exactly: on the wire an unset stop price is
    UNSET_DOUBLE (the mirror says None). No such stop may count as cover, and the generic
    view must not offer a stop price for it."""
    from stock_agent.ibkr import mapping
    from stock_agent.ibkr.client import _price
    from tests.test_ibkr_entry_fence import SPYX_CON, _sell_29
    from tests.test_ibkr_equity import LIVE, run
    from tests.test_ibkr_w9_shapes import _reserve

    async def go():
        _fake, c, _t = await _sell_29()
        try:
            real = _ib()
            c._install_raw_status(real.wrapper)
            d = Decoder(real.wrapper, sv)
            d.interpret(_open_order_wire(sv, {
                ("contract", "conId"): str(SPYX_CON), ("order", "account"): LIVE, ("order", "auxPrice"): aux,
                ("order", "clientId"): str(c.settings.client_id)}))
            d.interpret(_status_wire(cid=str(c.settings.client_id)))
            [t] = list(real.wrapper.trades.values())
            assert type(t.order.auxPrice) is float
            if aux == UNSET_WIRE:
                assert t.order.auxPrice == ib_types.UNSET_DOUBLE
            assert _price(t.order.auxPrice) is None
            _reserve(c, t)
            assert c._working_stop(t, SPYX_CON, c.orders.open_sell_intents()) is None
            bo = mapping.to_broker_order(t, origin="bot")
            if aux in (UNSET_WIRE, ""):
                # the generic view the engine's _verify_probe_stop reads: still a sell stop, no price
                assert bo.is_sell_stop and bo.stop_price is None
        finally:
            await c.aclose()
    run(go())
    assert decoder_errors == []


@pytest.mark.parametrize("sv", SVS)
def test_a_decoded_limit_buy_with_an_unset_limit_has_no_price(sv, decoder_errors):
    from stock_agent.ibkr import mapping
    from stock_agent.ibkr.client import IbkrClient, _price

    real = _ib()
    Decoder(real.wrapper, sv).interpret(_open_order_wire(sv, {
        ("order", "action"): "BUY", ("order", "orderType"): "LMT", ("order", "tif"): "DAY",
        ("order", "totalQuantity"): "1", ("order", "lmtPrice"): UNSET_WIRE, ("order", "auxPrice"): UNSET_WIRE}))
    [t] = list(real.wrapper.trades.values())
    assert t.order.lmtPrice == ib_types.UNSET_DOUBLE and _price(t.order.lmtPrice) is None
    assert mapping.to_broker_order(t, origin="bot").limit_price is None
    assert IbkrClient._order_cost(t.order) is None
    assert decoder_errors == []


@pytest.mark.parametrize("sv", SVS)
def test_mapping_on_decoded_open_order_execution_and_position(sv, decoder_errors):
    from stock_agent.ibkr import mapping
    from stock_agent.ibkr.client import _dec, _price

    ib = _decoded_messages(sv)
    t = list(ib.wrapper.trades.values())[0]
    assert mapping.order_id_of(t.order, t.orderStatus) == "1000050"
    bo = mapping.to_broker_order(t, origin="bot")
    assert bo.qty == 29 and bo.stop_price == 35 and bo.limit_price is None and bo.side == "sell"
    assert _price(t.order.lmtPrice) is None and _price(t.order.auxPrice) == Decimal(35)
    assert mapping.server_status(t) == "Submitted"
    ex = _last_fill(ib)["execution"]
    assert _dec(ex.shares) == 29 and ex.permId == 1000050 and ex.clientId == 7 and ex.acctNumber == ACCT
    [pos] = ib.positions(ACCT)
    bp = mapping.to_position(pos, portfolio_item=None, reserved=0.0)
    assert bp.qty == 29 and bp.symbol == "SPYX" and int(pos.contract.conId) == CON == pos.contract.conId
    cd = _last_details(ib)["details"]
    assert cd.contract.conId == CON and cd.minTick == 0.01 and cd.minSize == 1
    co = _last_completed(ib)["order"]
    assert co.filledQuantity == 29 and co.permId == 1000050 and _dec(co.filledQuantity) == 29
    assert decoder_errors == []


@pytest.mark.parametrize("sv", SVS)
def test_account_summary_capture_and_stream_on_decoded_rows(sv, decoder_errors):
    from stock_agent.ibkr.account_proof import RequestRows, StreamProof, _num
    from tests.test_ibkr_equity import run

    async def go():
        real = _ib()
        rows = RequestRows(lambda: ACCT)
        rows.install(real.wrapper)
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        stream = StreamProof(lambda: ACCT, lambda: 0.0, 60.0, lambda *a: None,   # rule 4: 14:35 New York
                             proven_now=lambda: datetime(2026, 12, 29, 19, 35, 20, tzinfo=timezone.utc),
                             beat_tz=ZoneInfo("America/New_York"))
        stream.install(real.wrapper)
        cap = rows.open(7, 1)
        d = Decoder(real.wrapper, sv)
        d.interpret(["63", "1", "7", ACCT, "NetLiquidation", "100000.00", "USD"])
        d.interpret(["63", "1", "7", "U0000002", "NetLiquidation", "1.00", "USD"])     # foreign account
        d.interpret(["63", "1", "8", ACCT, "NetLiquidation", "2.00", "USD"])           # unknown reqId
        d.interpret(["64", "1", "7"])
        d.interpret(["6", "2", "AccountReady", "true", "", ACCT])
        d.interpret(["8", "1", "14:35"])
        d.interpret(["54", "1", ACCT])
        assert cap.ended and list(cap.rows) == [("NetLiquidation", "USD")]
        r = cap.rows[("NetLiquidation", "USD")]
        assert type(r.value) is str and _num(r.value) == Decimal("100000.00") and r.account == ACCT
        assert rows.discarded == 2
        assert stream.heartbeat_age() is not None
        assert stream._pinned().rows[("AccountReady", "")].value == "true"
    run(go())
    assert decoder_errors == []


@pytest.mark.parametrize("sv", SVS)
@pytest.mark.parametrize("code,lost", [("1100", True), ("1102", False), ("322", None), ("10197", None)])
def test_error_codes_arrive_as_int_and_reach_the_session_handler(sv, code, lost, decoder_errors):
    from stock_agent.ibkr.session import CONNECTIVITY_LOST, CONNECTIVITY_RESTORED

    real = _ib()
    seen = []
    real.errorEvent += lambda req_id, c, msg, contract=None: seen.append((req_id, c, msg))
    Decoder(real.wrapper, sv).interpret(["4", "2", "-1", code, "synthetic", ""])
    [(req_id, c, _msg)] = seen
    assert type(req_id) is int and type(c) is int and c == int(code)
    if lost is True:
        assert c in CONNECTIVITY_LOST
    elif lost is False:
        assert c in CONNECTIVITY_RESTORED
    assert decoder_errors == []


@pytest.mark.parametrize("sv", SVS)
def test_tick_price_and_size_decode_to_floats(sv, decoder_errors):
    real = _ib()
    c = ib_async.Stock("SPYX", "SMART", "USD")
    c.conId = CON
    tk = real.wrapper.startTicker(5, c, "mktData")
    d = Decoder(real.wrapper, sv)
    d.interpret(["1", "6", "5", "1", "35.25", "100", "0"])     # bid
    d.interpret(["1", "6", "5", "2", "35.5", "200", "0"])      # ask
    d.interpret(["2", "6", "5", "0", "300"])                   # bid size
    assert type(tk.bid) is float and tk.bid == 35.25 and tk.ask == 35.5
    assert type(tk.bidSize) is float and tk.bidSize == 300
    assert decoder_errors == []


# ------------------------------------------------------------------ (3) mirror fidelity

def _mirror():
    """stock_agent.ibkr.ib_types as it loads where ib_async is absent (CI's mirror leg)."""
    saved = {k: sys.modules[k] for k in list(sys.modules) if k == "ib_async" or k.startswith("ib_async.")}
    try:
        for k in saved:
            sys.modules[k] = None  # type: ignore[assignment]
        sys.modules["ib_async"] = None  # type: ignore[assignment]
        spec = importlib.util.spec_from_file_location("_ib_types_mirror", ib_types.__file__)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["_ib_types_mirror"] = mod
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop("ib_async", None)
        sys.modules.update(saved)
    assert mod.REAL_IB_ASYNC is False
    return mod


def _spec(cls):
    """name -> default for a dataclass or a NamedTuple (MISSING when there is none)."""
    if dataclasses.is_dataclass(cls):
        return {f.name: _default(f) for f in dataclasses.fields(cls)}
    d = getattr(cls, "_field_defaults", {})
    return {n: d.get(n, dataclasses.MISSING) for n in cls._fields}


def _default(f):
    if f.default is not dataclasses.MISSING:
        return f.default
    if f.default_factory is not dataclasses.MISSING:
        return f.default_factory()
    return dataclasses.MISSING


# Fields where the mirror's default type or value differs from what real ib_async builds or
# the Decoder delivers. Pinned: a new entry (or a fix) must update this list deliberately.
KNOWN_MIRROR_DIFFS = {
    "BarData.date: mirror NoneType, real datetime",
    "BarData.volume: mirror float, real int",
    "ContractDetails.priceMagnifier: mirror 1, real 0",
    "Execution.time: mirror NoneType, real datetime",
    "OptionChain.underlyingConId: mirror int, real str (wire)",
    "Order.lmtPrice: mirror NoneType, real float",
    "Order.auxPrice: mirror NoneType, real float",
}


def test_mirror_is_never_friendlier_than_the_wire():
    mirror = _mirror()
    diffs = set()
    wire_raw = {("OptionChain", "underlyingConId"): str, ("OptionChain", "multiplier"): str}
    for name in ("Contract", "Order", "OrderStatus", "Execution", "CommissionReport", "OrderState",
                 "AccountValue", "Position", "PortfolioItem", "ContractDetails", "OptionChain",
                 "Ticker", "BarData", "TradeLogEntry", "ComboLeg", "TagValue"):
        m_cls, r_cls = getattr(mirror, name), getattr(ib_async, name)
        r_spec = _spec(r_cls)
        for fname, md in _spec(m_cls).items():
            if fname not in r_spec:
                diffs.add(f"{name}.{fname}: mirror-only field")
                continue
            rd = r_spec[fname]
            if (name, fname) in wire_raw:
                rt = wire_raw[(name, fname)]
                ann = str(m_cls.__dataclass_fields__[fname].type)
                if ann != rt.__name__:
                    diffs.add(f"{name}.{fname}: mirror {ann}, real {rt.__name__} (wire)")
                continue
            if md is dataclasses.MISSING or rd is dataclasses.MISSING:
                continue
            if type(md) is not type(rd):
                diffs.add(f"{name}.{fname}: mirror {type(md).__name__}, real {type(rd).__name__}")
            elif isinstance(md, (int, float)) and not isinstance(md, bool) and md != rd \
                    and not (md != md and rd != rd):
                diffs.add(f"{name}.{fname}: mirror {md!r}, real {rd!r}")
    print("\n".join(sorted(diffs)))
    assert diffs == KNOWN_MIRROR_DIFFS
