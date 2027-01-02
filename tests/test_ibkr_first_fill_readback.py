"""30 Dec 2026 first real-money fill: the stop child came back with a broker-assigned OCA
echo (ocaGroup set, ocaType 3) that the bot never sent. ib_async 2.1.0 folds only some
fields of a repeat openOrder onto a Trade it already holds (not ocaGroup / ocaType), so
the old check compared the raw row with a stale cached copy and froze entries.

Risk ruling A (30 Dec): bind the OCA echo to the first authoritative raw row of the exact
submitted child, account and physical connection; check every other protective field
independently; a changed echo, or a cached value that is neither the default nor the
echo, is UNKNOWN. Synthetic fixtures only (no real ids, accounts or prices)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from decimal import Decimal

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import bracket
from stock_agent.ibkr import write_interlock as wil
from stock_agent.ibkr.bracket import Protection
from tests.test_ibkr_real_store_writes import Crash
from tests.test_ibkr_equity import _gateway_marker  # noqa: F401 - autouse fixture
from tests.test_ibkr_stage2_bracket import _fill_parent, _leg, _s2_client, _sdk_group, _sdk_read, _sdk_taps, _send, run, s2  # noqa: F401,E501

OK = (Protection.PROTECTED, "one working GTC stop for exactly the position, no other SELL")


def _setup():
    """The bot's own Trade for the stop (sent without OCA), then the broker's first echo."""
    ib_async, ib, me = _sdk_taps()
    from ib_async import Contract, Order, OrderState
    w = ib.wrapper
    c = Contract(conId=99, secType="STK", symbol="MOCK")
    po = Order(orderId=10, clientId=4, permId=100, account="MOCK", orderRef="ref", action="BUY", orderType="LMT",
               totalQuantity=1, transmit=False)
    sent = Order(orderId=11, clientId=4, permId=101, account="MOCK", orderRef="ref-sl", action="SELL",
                 orderType="STP", parentId=10, totalQuantity=1, transmit=True, tif="GTC", auxPrice=9.0)
    w.openOrder(10, c, po, OrderState(status="PreSubmitted"))
    w.orderStatus(10, "Filled", 1, 0, 50.0, 100, 0, 50.0, 4, "")
    w.openOrder(11, c, sent, OrderState(status="PreSubmitted"))
    w.orderStatus(11, "PreSubmitted", 0, 1, 0, 101, 10, 0, 4, "trigger")
    parent = next(t for t in w.trades.values() if t.order.orderId == 10)
    echo = replace(sent, ocaGroup="g-synthetic", ocaType=3)    # what the broker sent back
    return OrderState, c, echo, parent, ib, me


def _prot(parent, fresh, wire, me, group=None):
    return bracket.protection(group or _sdk_group(), [parent, *fresh], 1, account="MOCK", client_id=4,
                              parent_proof=None, fresh_open=fresh, cached=(), wire=wire, status_rx=me._raw_stop)


def test_the_sdk_keeps_the_stale_oca_on_a_known_trade():
    """The fidelity fact behind tonight's freeze, on the pinned real wrapper."""
    OrderState, c, echo, parent, ib, me = _setup()
    fresh, wire = _sdk_read(ib, me, [(11, c, echo, OrderState(status="PreSubmitted"))])
    assert fresh[0].order.ocaGroup == "" and fresh[0].order.ocaType == 0          # not folded
    assert wire[0]["oca_group"] == "g-synthetic" and wire[0]["oca_type"] == 3      # the raw echo


def test_a_broker_assigned_oca_echo_is_protected_and_pins_from_the_raw_row():
    OrderState, c, echo, parent, ib, me = _setup()
    fresh, wire = _sdk_read(ib, me, [(11, c, echo, OrderState(status="PreSubmitted"))])
    assert _prot(parent, fresh, wire, me) == OK
    dig = bracket.pin_oca(fresh[0], _sdk_group(), 4, "MOCK", wire, 1, perm=101)
    assert dig == bracket.oca_digest(3, "g-synthetic") and "g-synthetic" not in dig
    # the pinned first echo, read again: still protected
    fresh, wire = _sdk_read(ib, me, [(11, c, echo, OrderState(status="PreSubmitted"))])
    assert _prot(parent, fresh, wire, me, replace(_sdk_group(), oca_seen=dig)) == OK


def test_a_changed_echo_after_the_pin_is_unknown():
    OrderState, c, echo, parent, ib, me = _setup()
    pinned = replace(_sdk_group(), oca_seen=bracket.oca_digest(3, "g-synthetic"))
    for drift in (replace(echo, ocaGroup="g-other"), replace(echo, ocaType=1), replace(echo, ocaGroup="", ocaType=0)):
        fresh, wire = _sdk_read(ib, me, [(11, c, drift, OrderState(status="PreSubmitted"))])
        assert _prot(parent, fresh, wire, me, pinned) == (
            Protection.UNKNOWN, "the stop's OCA echo changed since it was first seen")


def test_a_cached_oca_that_is_neither_default_nor_the_echo_is_unknown():
    OrderState, c, echo, parent, ib, me = _setup()
    fresh, wire = _sdk_read(ib, me, [(11, c, echo, OrderState(status="PreSubmitted"))])
    fresh[0].order.ocaGroup, fresh[0].order.ocaType = "g-other", 3
    assert _prot(parent, fresh, wire, me) == (
        Protection.UNKNOWN, "the stop's cached OCA fields disagree with its raw open-order row")


def test_every_other_protective_field_is_still_checked_with_an_oca_echo():
    OrderState, c, echo, parent, ib, me = _setup()
    fresh, wire = _sdk_read(ib, me, [(11, c, echo, OrderState(status="PreSubmitted"))])
    for key, value in (("parent_id", 9), ("action", "BUY"), ("type", "LMT"), ("qty", 2), ("aux", 8.5),
                       ("tif", "DAY"), ("outside_rth", True), ("account", "OTHER"), ("perm", 0)):
        assert _prot(parent, fresh, ({**wire[0], key: value},), me)[0] == Protection.UNKNOWN, key
    assert _prot(parent, fresh, ({**wire[0], "status": "Inactive"},), me) == (
        Protection.UNKNOWN, "the stop's raw open-order status is not working")
    assert _prot(parent, fresh, None, me)[0] == Protection.UNKNOWN          # no raw proof: never PROTECTED


@pytest.mark.parametrize("why", ["gen", "account", "perm", "order_id", "no_wire", "conflict", "durable_perm",
                                 "no_durable_perm", "stop_price"])
def test_the_pin_binds_to_the_exact_child_account_and_connection(why):
    OrderState, c, echo, parent, ib, me = _setup()
    fresh, wire = _sdk_read(ib, me, [(11, c, echo, OrderState(status="PreSubmitted"))])
    stop, gen, acct, perm, group = fresh[0], 1, "MOCK", 101, _sdk_group()
    assert bracket.pin_oca(stop, group, 4, acct, wire, gen, perm=perm) is not None      # the control
    if why == "gen":
        gen = 2                                            # a row from another physical connection
    elif why == "account":
        acct = "OTHER"
    elif why == "perm":
        wire = ({**wire[0], "perm": 0},)
    elif why == "order_id":
        wire = ({**wire[0], "order_id": 0, "client_id": 0},)       # a peer found by permId only
    elif why == "no_wire":
        wire = None
    elif why == "conflict":
        wire = (wire[0], {**wire[0], "oca_type": 1})
    elif why == "durable_perm":
        perm = 102                                         # the orders DB knows another permId
    elif why == "no_durable_perm":
        perm = 0
    else:
        group = replace(group, stop_price=Decimal("8.5"))   # not the stop price the DB expects
    assert bracket.pin_oca(stop, group, 4, acct, wire, gen, perm=perm) is None


def test_a_raw_peer_row_in_the_stop_oca_group_is_unknown():
    """Risk on 259f76c (2): the SDK omits a peer's broker OCA as it omits the stop's."""
    OrderState, c, echo, parent, ib, me = _setup()
    fresh, wire = _sdk_read(ib, me, [(11, c, echo, OrderState(status="PreSubmitted"))])
    peer = {**wire[0], "order_id": 0, "client_id": 0, "perm": 555, "ref": "", "status": "Submitted"}
    assert _prot(parent, fresh, (*wire, peer), me) == (
        Protection.UNKNOWN, "another unresolved order shares the stop's OCA group (raw open-order row)")
    assert _prot(parent, fresh, (*wire, {**peer, "status": "Cancelled"}), me) == OK      # terminal: inert
    assert _prot(parent, fresh, (*wire, {**peer, "oca_group": "g-else"}), me) == OK


def test_the_store_pins_once_over_an_empty_column(tmp_path):
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    st = SqliteOrderStore(tmp_path / "orders.db")
    st._db.execute("INSERT INTO bracket_groups (ref, symbol, con_id, qty, stop_price, tp_price, created_at, oca_seen)"
                   " VALUES ('ref', 'MOCK', 99, '1', '9', '0', '2026-12-30T14:36:39+00:00', '')")   # tonight's shape
    st.bracket_set_oca("ref", bracket.oca_digest(3, "g-synthetic"))
    st.bracket_set_oca("ref", bracket.oca_digest(1, "g-other"))                 # never re-anchored
    (g,) = [x for x in st.bracket_groups() if x["ref"] == "ref"]
    assert g["oca_seen"] == bracket.oca_digest(3, "g-synthetic")


# --- Risk ruling D (30 Dec 2026): the reviewed clear of the durable bracket freeze ---------


FREEZE = "the SPYX bracket is unknown: the stop's raw open-order row does not match the record read"


async def _frozen(tmp_path, monkeypatch, *, held=True):
    ib, c = await _s2_client(tmp_path, monkeypatch)
    await _send(c)
    _fill_parent(ib, c)
    assert (await c._group_protection(c.bracket_group("SPYX")))[0] == Protection.PROTECTED
    c.freeze_entries("bracket_unprotected", FREEZE)
    if held:                                   # the emergency stop left every write HELD, durably
        wil.hold_all_writes(wil.interlock_path(c.orders), by="test", reason="emergency stop (test)")
    return ib, c, hashlib.sha256(FREEZE.encode()).hexdigest()


def _clear(c, sha, **kw):
    args = dict(by="operator", proof="independent readback (test)", freeze_sha256=sha, symbol="SPYX", qty=1,
                stop_price="40.0")
    args.update(kw)
    return c.clear_bracket_freeze(**args)


def _audit(c):
    import json
    return json.loads((wil.freeze_path(c.orders).parent / (wil.freeze_path(c.orders).name + "-audit")).read_text())


def test_the_reviewed_clear_removes_this_freeze_alone_and_keeps_admission_held(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, sha = await _frozen(tmp_path, monkeypatch)
        c.freeze_entries("bracket_echo", "another freeze (test)")
        n = len(ib.placed)
        got = await _clear(c, sha)
        assert got["cleared"] == ["bracket_unprotected"] and got["admission"] == "held"
        assert set(wil.read_freezes(wil.freeze_path(c.orders))) == {"bracket_echo"}     # this freeze alone
        assert [r["state"] for r in _audit(c)] == ["cleared"]
        assert "bracket_freeze_cleared" in c.session.entry_blocks                       # never releases entries
        assert c.bracket_group("SPYX")["oca_seen"].startswith("oca:")                   # bound to the first echo
        assert len(ib.placed) == n                                                      # nothing sent
        await c.aclose()
    run(go())


@pytest.mark.parametrize("case", ["sha", "qty", "stop", "symbol", "clean", "unprotected", "intent", "no_proof"])
def test_the_clear_refuses_on_any_gap_and_changes_nothing(tmp_path, monkeypatch, s2, case):
    async def go():
        ib, c, sha = await _frozen(tmp_path, monkeypatch, held=case != "clean")
        kw = {}
        if case == "sha":
            kw["freeze_sha256"] = hashlib.sha256(b"other").hexdigest()
        elif case == "qty":
            kw["qty"] = 2
        elif case == "stop":
            kw["stop_price"] = "39.5"
        elif case == "symbol":
            kw["symbol"] = "QQQX"
        elif case == "no_proof":
            kw["proof"] = "  "
        elif case == "unprotected":
            real = ib._listed
            ib._listed = lambda: [t for t in real() if not t.order.orderRef.endswith("-sl")]
        elif case == "intent":
            c.orders.open_intents = lambda: {"sa-b-9": (Decimal(1), Decimal(1))}
        with pytest.raises(BrokerError, match="clear-bracket-freeze"):
            await _clear(c, sha, **kw)
        assert "bracket_unprotected" in wil.read_freezes(wil.freeze_path(c.orders))
        await c.aclose()
    run(go())


def test_a_crash_mid_clear_holds_entries_on_restart_and_a_full_retry_resolves_it(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, sha = await _frozen(tmp_path, monkeypatch)
        real_write = wil.write_freezes

        def crash(path, freezes):      # lead LR4: a process death (an OSError is STOP / E_REQUIRED now)
            raise Crash("crash between the audit and the freeze rewrite (test)")
        monkeypatch.setattr(wil, "write_freezes", crash)
        with pytest.raises(Crash):
            await _clear(c, sha)
        monkeypatch.setattr(wil, "write_freezes", real_write)
        assert [r["state"] for r in _audit(c)] == ["clearing"]
        assert "bracket_unprotected" in wil.read_freezes(wil.freeze_path(c.orders))
        c.session.entry_blocks.clear()
        c._load_entry_freezes()                           # what the next start loads
        assert {"bracket_unprotected", "entry_freeze_clear_unfinished"} <= set(c.session.entry_blocks)
        await _clear(c, sha)                              # a full re-proof resolves the unfinished record
        assert [r["state"] for r in _audit(c)] == ["resolved", "cleared"]
        c.session.entry_blocks.clear()
        c._load_entry_freezes()
        assert "entry_freeze_clear_unfinished" not in c.session.entry_blocks
        assert "bracket_unprotected" not in c.session.entry_blocks
        await c.aclose()
    run(go())


def test_a_crash_after_the_freeze_rewrite_is_finished_only_by_a_full_retry(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, sha = await _frozen(tmp_path, monkeypatch)
        real = wil._write
        calls = []

        def crash_on_mark(path, body):
            calls.append(path)
            if str(path).endswith("-audit") and len([p for p in calls if str(p).endswith("-audit")]) == 2:
                raise Crash("crash before the audit is marked cleared (test)")    # lead LR4: a process death
            return real(path, body)
        monkeypatch.setattr(wil, "_write", crash_on_mark)
        with pytest.raises(Crash):
            await _clear(c, sha)
        monkeypatch.setattr(wil, "_write", real)
        assert "bracket_unprotected" not in wil.read_freezes(wil.freeze_path(c.orders))
        c.session.entry_blocks.clear()
        c._load_entry_freezes()
        assert "entry_freeze_clear_unfinished" in c.session.entry_blocks             # still held
        with pytest.raises(BrokerError):
            await _clear(c, hashlib.sha256(b"other").hexdigest())                    # not another text
        await _clear(c, sha)
        assert [r["state"] for r in _audit(c)] == ["resolved", "cleared"]
        await c.aclose()
    run(go())


# --- Risk on 259f76c (3): the clear's stricter proof ----------------------------------------


@pytest.mark.parametrize("case", ["missing", "corrupt", "fault", "bootstrap", "running", "not_all_writes"])
def test_the_clear_needs_a_verified_durable_all_writes_hold(tmp_path, monkeypatch, s2, case):
    async def go():
        ib, c, sha = await _frozen(tmp_path, monkeypatch)
        ipath = wil.interlock_path(c.orders)
        real = wil.read_record
        if case == "missing":
            monkeypatch.setattr(wil, "read_record", lambda p: (None, "the write interlock file is missing")
                                if p == ipath else real(p))
        elif case == "corrupt":
            monkeypatch.setattr(wil, "read_record", lambda p: (None, "the write interlock file is unreadable")
                                if p == ipath else real(p))
        else:
            state = {"fault": wil.FAULT, "bootstrap": wil.BOOTSTRAP, "running": wil.RUNNING}.get(case)

            def read(p):
                rec, why = real(p)
                if p != ipath or rec is None:
                    return rec, why
                if state:
                    return {**rec, "state": state}, why
                return {k: v for k, v in rec.items() if k not in ("all_writes", "post_probe")}, why
            monkeypatch.setattr(wil, "read_record", read)
        with pytest.raises(BrokerError, match="not a verified durable all-writes HELD"):
            await _clear(c, sha)
        assert "bracket_unprotected" in wil.read_freezes(wil.freeze_path(c.orders))
        await c.aclose()
    run(go())


@pytest.mark.parametrize("case", ["sig", "interlock", "intent", "generation", "latch", "freeze"])
def test_a_change_during_the_read_refuses_at_the_commit(tmp_path, monkeypatch, s2, case):
    """Risk on 259f76c (3): what the awaits could move is re-checked at the commit."""
    async def go():
        ib, c, sha = await _frozen(tmp_path, monkeypatch)
        ipath = wil.interlock_path(c.orders)
        real_prot, real_read = c._group_protection, wil.read_record

        async def moved(g, **kw):
            got = await real_prot(g, **kw)
            if case == "sig":
                c._sig += 1                                   # an order / position event meanwhile
            elif case == "interlock":
                def read(p):
                    rec, why = real_read(p)
                    return ({**rec, "nonce": "0" * 16} if p == ipath and rec else rec), why
                monkeypatch.setattr(wil, "read_record", read)
            elif case == "intent":
                c.orders.open_intents = lambda: {"sa-b-9": (Decimal(1), Decimal(1))}
            elif case == "latch":
                c.orders.foreign_open = lambda: True          # the read itself saw foreign activity
            elif case == "freeze":
                # Security on 259f76c (4): no "clearing" record is written for a changed freeze
                fp = wil.freeze_path(c.orders)
                wil.write_freezes(fp, {**wil.read_freezes(fp), "bracket_unprotected": "a newer freeze text"})
            else:
                c.session.connection_generation += 1
            return got
        c._group_protection = moved
        with pytest.raises(BrokerError, match="clear-bracket-freeze refused"):
            await _clear(c, sha)
        assert "bracket_unprotected" in wil.read_freezes(wil.freeze_path(c.orders))
        assert not wil.freeze_path(c.orders).with_name(wil.freeze_path(c.orders).name + "-audit").exists()
        await c.aclose()
    run(go())


@pytest.mark.parametrize("case", ["other_position", "exec_ref", "exec_order_id", "exec_liquidation", "fill_record"])
def test_the_clear_needs_whole_account_inventory_and_exact_fill_attribution(tmp_path, monkeypatch, s2, case):
    async def go():
        from stock_agent.ibkr.ib_types import Position
        from tests.test_ibkr_equity import LIVE, stock
        ib, c, sha = await _frozen(tmp_path, monkeypatch)
        if case == "other_position":
            ib.positions = [*ib.positions, Position(LIVE, stock("QQQX", 1341), 3.0, 10.0)]
        elif case == "fill_record":
            g = c.bracket_group("SPYX")
            c.orders.bracket_groups = lambda open_only=True: [{**g, "parent_fill": {**g["parent_fill"],
                                                                                    "order_id": 999}}]
        else:
            col, val = {"exec_ref": ("order_ref", "'sa-b-other'"), "exec_order_id": ("api_order_id", "999"),
                        "exec_liquidation": ("liquidation", "1")}[case]
            c.fills._db.execute(f"UPDATE execs SET {col}={val}")
            c.fills._db.commit()
        with pytest.raises(BrokerError, match="clear-bracket-freeze refused"):
            await _clear(c, sha)
        assert "bracket_unprotected" in wil.read_freezes(wil.freeze_path(c.orders))
        await c.aclose()
    run(go())


def test_after_a_restart_the_first_pin_needs_the_operator_readback(tmp_path, monkeypatch, s2):
    """Risk on 259f76c (2): no silent first pin off the connection the bracket was sent on
    (the first live stop: never pinned, then a restart). The operator's independent readback
    (the stop's permId and the oca_digest of its ocaType / ocaGroup) pins it, never a guess."""
    async def go():
        ib, c, sha = await _frozen(tmp_path, monkeypatch)
        c.orders._db.execute("UPDATE bracket_groups SET oca_seen=''")         # tonight's shape
        c.orders._db.commit()
        c._bracket_sent_on.clear()                                            # a new process
        g = c.bracket_group("SPYX")
        p, why = await c._group_protection(g)
        assert p == Protection.UNKNOWN and "never pinned on the connection it was sent on" in why
        assert c.bracket_group("SPYX")["oca_seen"] == ""
        w = ib.wire_order(_leg(ib, "-sl"))
        right = bracket.oca_digest(w.ocaType, w.ocaGroup)
        with pytest.raises(BrokerError, match="never pinned"):
            await _clear(c, sha)
        with pytest.raises(BrokerError, match="differs from the operator's independent readback"):
            await _clear(c, sha, stop_perm=g["stop_perm"], oca_digest=bracket.oca_digest(1, "g-guess"))
        with pytest.raises(BrokerError, match="stop permId differs"):
            await _clear(c, sha, stop_perm=g["stop_perm"] + 1, oca_digest=right)
        assert c.bracket_group("SPYX")["oca_seen"] == ""                      # nothing pinned by a refusal
        got = await _clear(c, sha, stop_perm=g["stop_perm"], oca_digest=right)
        assert got["cleared"] == ["bracket_unprotected"]
        assert c.bracket_group("SPYX")["oca_seen"] == right
        assert _audit(c)[-1]["operator_pin"] is True
        await c.aclose()
    run(go())


def test_a_modify_is_refused_while_the_cached_oca_differs_from_the_raw_echo(tmp_path, monkeypatch, s2):
    """Risk on 259f76c (2): placeOrder would re-send the cached order without the broker's
    OCA; no modify (or resize) until a broker-safe encoding is verified."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        _fill_parent(ib, c)
        assert await c.bracket_protection("SPYX") == Protection.PROTECTED
        n = len(ib.placed)
        with pytest.raises(BrokerError, match="cached OCA fields differ from the broker's echo"):
            await c.bracket_modify("SPYX", leg="stop", price=44.55, last_price=45.0)
        assert len(ib.placed) == n
        await c.aclose()
    run(go())


# --- Risk on 259f76c (1): after an open-order timeout, no read on that socket counts ---------


def test_after_a_timeout_every_open_order_read_on_the_socket_is_refused(tmp_path, monkeypatch, s2):
    """A matched count with every own order listed can still omit a foreign order (the late
    End cut it short): degraded rows are never inventory. Refused: the read, the bracket
    proof, the clear; entries blocked. A new physical socket that reconciles clears it; a
    1100/1102 generation bump on the same socket does not."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        ib.bracket_oca_group = ""
        await _send(c)
        _fill_parent(ib, c)
        assert await c.bracket_protection("SPYX") == Protection.PROTECTED
        ib.all_open_drop_ends = 1
        with pytest.raises(BrokerError):
            await c._refresh_open()
        assert "open_orders_timeout" in c.session.entry_blocks
        reads = ib.order_requests.count("reqAllOpenOrders")
        with pytest.raises(BrokerError, match="never proves complete inventory"):
            await c._refresh_open()                         # every own row would be there: still refused
        assert ib.order_requests.count("reqAllOpenOrders") == reads     # nothing even asked on this socket
        assert c._open_orders_cut is None
        with pytest.raises(BrokerError, match="never proves complete inventory"):
            await c.bracket_protection("SPYX")
        c.session.connection_generation += 1                # 1101 on the same socket
        c._open_taint_reconciled(c.session.connection_generation)
        assert c._open_tainted() is not None and "open_orders_timeout" in c.session.entry_blocks
        c.session.transport_seq += 1                        # a new physical socket, reconciled
        c._open_taint_reconciled(c.session.connection_generation)
        assert c._open_tainted() is None and "open_orders_timeout" not in c.session.entry_blocks
        await c._refresh_open()
        await c.aclose()
    run(go())


def test_after_a_timeout_the_bracket_freeze_clear_is_refused(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, sha = await _frozen(tmp_path, monkeypatch)
        ib.all_open_drop_ends = 1
        with pytest.raises(BrokerError):
            await c._refresh_open()
        with pytest.raises(BrokerError, match="clear-bracket-freeze refused: an earlier read timed out"):
            await _clear(c, sha)
        await c.aclose()
    run(go())


# --- Security on 259f76c (2, 4): paged text, audit file hygiene ---------------------------------


def test_the_paged_clear_summary_carries_only_the_scrubbed_proof():
    from types import SimpleNamespace as NS
    from stock_agent import ibkr_operator as op
    proof = "perm 1234567 order 7654321 at /srv/bot/ibkr_orders.sqlite3 balance 98765.43 USD"
    for action in ("clear-bracket-freeze", "clear-entry-freeze"):
        line = op._summary(action, NS(proof=proof), {"symbol": "SPYX", "cleared": ["k"]})
        assert "1234567" not in line and "7654321" not in line and "/srv/bot" not in line and "98765" not in line


def test_the_freeze_audit_is_read_as_a_capped_regular_file_and_init_refuses_it(tmp_path):
    import os
    from stock_agent import ibkr_operator as op
    from stock_agent.ibkr import write_interlock as wil
    assert op.ORDER_DB + ".entry-freeze-audit" in op.INIT_REFUSES
    fpath = tmp_path / "ibkr_orders.sqlite3.entry-freeze"
    assert wil.read_freeze_audit(fpath) == ([], None)                    # missing = no record
    real = tmp_path / "elsewhere.json"
    real.write_text("[]", encoding="utf-8")
    os.symlink(real, str(fpath) + "-audit")
    assert wil.read_freeze_audit(fpath)[1] is not None                   # a symlink is never followed
    os.unlink(str(fpath) + "-audit")
    os.mkfifo(str(fpath) + "-audit")
    assert wil.read_freeze_audit(fpath)[1] == "the freeze audit is not a regular file"
    os.unlink(str(fpath) + "-audit")
    (tmp_path / "ibkr_orders.sqlite3.entry-freeze-audit").write_bytes(b"[" + b" " * wil.FREEZE_AUDIT_MAX_BYTES + b"]")
    os.chmod(str(fpath) + "-audit", 0o600)          # the bot writes 0600 (setup, Security on b3ed837 (5))
    assert "exceeds" in wil.read_freeze_audit(fpath)[1]
    (tmp_path / "ibkr_orders.sqlite3.entry-freeze-audit").write_text('{"state": "cleared"}', encoding="utf-8")
    os.chmod(str(fpath) + "-audit", 0o600)
    assert wil.read_freeze_audit(fpath)[1] == "the freeze audit has an unexpected shape"
    rec = [{"key": "bracket_unprotected", "state": "clearing", "freeze_sha256": "ab", "proof": "x"}]
    (tmp_path / "ibkr_orders.sqlite3.entry-freeze-audit").write_text(json.dumps(rec), encoding="utf-8")
    os.chmod(str(fpath) + "-audit", 0o600)
    assert wil.read_freeze_audit(fpath) == (rec, None)
    # Security on b3ed837 (5): group / other bits and a repeated key are refused
    os.chmod(str(fpath) + "-audit", 0o644)
    assert "group or others" in wil.read_freeze_audit(fpath)[1]
    (tmp_path / "ibkr_orders.sqlite3.entry-freeze-audit").write_text('[{"state": "cleared", "state": "x"}]')
    os.chmod(str(fpath) + "-audit", 0o600)
    assert "not valid JSON" in wil.read_freeze_audit(fpath)[1]


# --- Lead 30 Dec: one bounded close of the tainted socket; recovery only on a new socket ---------


def test_a_timeout_closes_the_tainted_socket_once_and_a_new_socket_must_reconcile(tmp_path, monkeypatch, s2):
    import asyncio
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        ib.bracket_oca_group = ""
        await _send(c)
        _fill_parent(ib, c)
        seq = c.session.transport_seq
        ib.all_open_drop_ends = 1
        with pytest.raises(BrokerError):
            await c._refresh_open()
        with pytest.raises(BrokerError, match="never proves complete inventory"):
            await c._refresh_open()                         # a second refusal schedules no second close
        for _ in range(5):
            await asyncio.sleep(0)
        assert c._taint_closes == 1                         # the old socket was closed, once
        assert not ib.isConnected() or c.session.transport_seq > seq   # (the supervisor may be quicker)
        await c.session.connect()                           # the supervisor's new socket, resynced
        assert c.session.transport_seq > seq and c.session.ready and c._taint_closes == 1
        assert c._open_tainted() is None and "open_orders_timeout" not in c.session.entry_blocks
        await c._refresh_open()
        assert await c.bracket_protection("SPYX") == Protection.PROTECTED
        await c.aclose()
    run(go())


def test_past_the_reconnect_limit_the_socket_stays_tainted_and_pages(tmp_path, monkeypatch, s2):
    import asyncio
    from stock_agent.ibkr import client as cl
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        c._taint_closes = cl.OPEN_TAINT_CLOSES_MAX
        ib.all_open_drop_ends = 1
        with pytest.raises(BrokerError):
            await c._refresh_open()
        for _ in range(5):
            await asyncio.sleep(0)
        assert ib.isConnected() and c._open_tainted() is not None
        assert "open_orders_close_limit" in c.session.entry_blocks
        with pytest.raises(BrokerError, match="never proves complete inventory"):
            await c._refresh_open()
        await c.aclose()
    run(go())


def test_a_second_forced_close_within_300_s_is_held_and_paged(tmp_path, monkeypatch, s2):
    import asyncio
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        c._taint_closes, c._taint_close_at = 1, float(c.session._mono())     # a close just now
        ib.all_open_drop_ends = 1
        with pytest.raises(BrokerError):
            await c._refresh_open()
        for _ in range(5):
            await asyncio.sleep(0)
        assert ib.isConnected() and c._open_tainted() is not None and c._taint_closes == 1
        assert "open_orders_close_spacing" in c.session.entry_blocks
        c._open_taint, c._taint_close_at = None, float(c.session._mono()) - 301.0
        ib.all_open_drop_ends = 1
        with pytest.raises(BrokerError):
            await c._refresh_open()
        for _ in range(5):
            await asyncio.sleep(0)
        assert c._taint_closes == 2                         # 300 s later: one more close is allowed
        await c.aclose()
    run(go())


# --- Risk / lead on b3ed837: dispatch-bound taint, close reason, start-up path ---------------------


def test_a_timeout_after_the_socket_turned_over_taints_nothing_current(tmp_path, monkeypatch, s2):
    import asyncio
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        real = c._req

        async def turned_over(fn, what, **kw):
            if what == "reqAllOpenOrders":
                c.session.transport_seq += 1         # a new socket between dispatch and timeout
                raise BrokerError("timeout", "IBKR reqAllOpenOrders timed out", path="ibkr:reqAllOpenOrders")
            return await real(fn, what, **kw)
        monkeypatch.setattr(c, "_req", turned_over)
        with pytest.raises(BrokerError):
            await c._refresh_open()
        for _ in range(5):
            await asyncio.sleep(0)
        assert c._open_tainted() is None and c._open_taint is None
        assert "open_orders_timeout" not in c.session.entry_blocks
        assert c._taint_closes == 0 and ib.isConnected()          # the current socket is not closed
        monkeypatch.setattr(c, "_req", real)
        ib.all_open_drop_ends = 1                                  # control: same socket = tainted
        with pytest.raises(BrokerError):
            await c._refresh_open()
        assert c._open_tainted() is not None
        await c.aclose()
    run(go())


@pytest.mark.parametrize("before", ["resync failed (BrokerError timeout ibkr:reqAllOpenOrders)", "ready"])
def test_the_forced_close_keeps_the_reason_naming_the_open_order_read(tmp_path, monkeypatch, s2, before):
    import asyncio
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        c.session.status_reason = before
        bumps = []
        c.session.on_bump.append(lambda: bumps.append(c.session.status_reason))
        ib.all_open_drop_ends = 1
        with pytest.raises(BrokerError, match="reqAllOpenOrders"):
            await c._refresh_open()
        for _ in range(5):
            await asyncio.sleep(0)
        assert c._taint_closes == 1 and bumps                     # closed once (the supervisor may reconnect)
        reason = bumps[0]                                          # the close's own reason
        assert not any("API socket closed" in b for b in bumps) and "reqAllOpenOrders" in reason
        if "reqAllOpenOrders" in before:
            assert reason == before                                # exactly, as the launch package greps
        await c.aclose()
    run(go())


def test_a_gateway_that_never_answers_open_orders_at_connect_ends_held_within_the_budget(
        tmp_path, monkeypatch, s2):
    """Lead on da939f3: start-up against a Gateway that never answers reqAllOpenOrders.
    Every reconnect's resync times out again: at most 3 forced closes, 300 s apart; past
    that the socket stays tainted and held. Never ready, never an open-order read accepted."""
    import asyncio
    from stock_agent.ibkr import client as cl
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        clock = [float(c.session._mono())]
        monkeypatch.setattr(c.session, "_mono", lambda: clock[0])
        ib.all_open_drop_ends = 10 ** 6                            # it never answers
        ib.disconnect()
        seen = []
        for step in range(8):
            await c.session.connect()
            for _ in range(10):
                await asyncio.sleep(0)
            seen.append((c.session.ready, c._taint_closes, sorted(k for k in c.session.entry_blocks
                                                                   if k.startswith("open_orders"))))
            assert not c.session.ready and "reqAllOpenOrders" in str(c.session.status_reason)
            assert c._taint_closes <= cl.OPEN_TAINT_CLOSES_MAX
            if not ib.isConnected():
                continue
            if step in (2, 5):                                     # the operator waits 301 s
                clock[0] += 301.0
                ib.disconnect()
        assert c._taint_closes == cl.OPEN_TAINT_CLOSES_MAX
        assert any("open_orders_close_spacing" in b for _r, _n, b in seen)
        assert not any(r for r, _n, _b in seen)
        assert c.session.entry_blocks                              # it ends held
        await c.aclose()
    run(go())


def test_the_freeze_clear_takes_its_coherence_before_the_first_read(tmp_path, monkeypatch, s2):
    """Risk on b3ed837 (2): an event that lands DURING the clear's first read refuses it."""
    async def go():
        ib, c, sha = await _frozen(tmp_path, monkeypatch)
        real = type(c)._bracket_read

        async def moved(self):
            got = await real(self)
            self._sig += 1                         # an order / position event under the read
            return got
        monkeypatch.setattr(type(c), "_bracket_read", moved)
        with pytest.raises(BrokerError, match="clear-bracket-freeze refused"):
            await _clear(c, sha)
        assert "bracket_unprotected" in wil.read_freezes(wil.freeze_path(c.orders))
        await c.aclose()
    run(go())


@pytest.mark.parametrize("bad", ["unscoped", "not_finite"])
def test_the_bracket_read_rejects_unscoped_or_malformed_positions(tmp_path, monkeypatch, s2, bad):
    async def go():
        from types import SimpleNamespace
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        _fill_parent(ib, c)
        row = SimpleNamespace(account="" if bad == "unscoped" else c.account, contract=SimpleNamespace(conId=1340),
                              position=float("nan") if bad == "not_finite" else 1.0)

        async def positions(*a, **k):
            return [row]
        monkeypatch.setattr(c, "_positions", positions)
        with pytest.raises(BrokerError, match="bracket read"):
            await c._bracket_read()
        await c.aclose()
    run(go())


def test_an_assigned_oca_after_an_unset_ack_is_unknown_and_never_re_anchors(tmp_path, monkeypatch, s2):
    """Risk on b3ed837 (2): unset at ack, assigned later: fail closed, the pin stays."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        ib.bracket_oca_group = ""
        await _send(c)
        _fill_parent(ib, c)
        assert await c.bracket_protection("SPYX") == Protection.PROTECTED
        pinned = c.bracket_group("SPYX")["oca_seen"]
        assert pinned == bracket.oca_digest(0, "")
        w = ib.wire_order(_leg(ib, "-sl"))
        w.ocaGroup, w.ocaType = "g-synthetic-later", 3
        assert await c.bracket_protection("SPYX") == Protection.UNKNOWN
        assert c.bracket_group("SPYX")["oca_seen"] == pinned          # never re-anchored
        await c.aclose()
    run(go())
