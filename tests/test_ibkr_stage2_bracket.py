"""Stage 2 fast path, item 2: the native single-stop bracket (lead ruling after Risk's HOLD on
d940dcef, 28 Dec 2026).

Synthetic fixtures only. The Stage 2 risk module (item 4) and the reconcile accessors
(item 5) are stubbed here; their own tests live with them."""

from __future__ import annotations

import sys
import types
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from stock_agent.broker import BrokerError
from stock_agent import stage2_pause
from stock_agent.ibkr import bracket
from stock_agent.ibkr.bracket import BracketGroup, Protection
from tests.test_ibkr_entry_fence import _client
from tests.test_ibkr_equity import _gateway_marker, req, run  # noqa: F401 - autouse fixture

D = Decimal


# ------------------------------------------------------------------ pure

ACCT, CID = "DUX0000", 7          # synthetic account / client id for the pure predicate


def _t(oid, *, action="SELL", otype="STP", status="PreSubmitted", parent=1, qty=10, filled=0, remaining=None,
       aux=40.0, lmt=None, tif="GTC", ref=None, account=ACCT, client=CID, con=1340):
    if ref is None:
        ref = {1: "sa-b-1", 3: "sa-b-1-sl"}.get(oid, f"other-{oid}")
    order = SimpleNamespace(orderId=oid, action=action, orderType=otype, parentId=parent, totalQuantity=qty,
                            auxPrice=aux, lmtPrice=lmt, tif=tif, orderRef=ref, account=account, clientId=client,
                            permId=5000 + oid, transmit=True)
    st = SimpleNamespace(status=status, filled=filled, remaining=qty - filled if remaining is None else remaining,
                         whyHeld="")
    return SimpleNamespace(order=order, orderStatus=st, contract=SimpleNamespace(conId=con, symbol="SPYX"))


G = BracketGroup(ref="sa-b-1", symbol="SPYX", con_id=1340, qty=D(10), parent_id=1, tp_id=0, stop_id=3,
                 stop_price=D(40), tp_price=D(0), stop_transmit=True)


def _legs(*, pstat="Submitted", pfill=0, sstat="PreSubmitted", srem=None, **stop):
    return [_t(1, action="BUY", otype="LMT", status=pstat, parent=0, filled=pfill, tif="DAY", lmt=50.0),
            _t(3, status=sstat, remaining=srem, **stop)]


def _prot(legs, own, **kw):
    kw.setdefault("parent_proof", None)            # the client's provenance proof, passed (see _parent_proof)
    return bracket.protection(G, legs, own, account=ACCT, client_id=CID, **kw)


def test_the_legs_are_one_parent_and_one_stop_with_no_oca():
    p, s = bracket.legs(ref="sa-b-1", qty=1, limit=D(50), stop_price=D(40), account="A", aon=True)
    assert (p["action"], p["orderType"], p["tif"], p["transmit"], p["allOrNone"]) == ("BUY", "LMT", "DAY", False, True)
    assert (s["action"], s["orderType"], s["tif"], s["transmit"], s["orderRef"]) == ("SELL", "STP", "GTC", True,
                                                                                     "sa-b-1-sl")
    assert not any("oca" in k.lower() for leg in (p, s) for k in leg)        # no OCA group at all
    assert all(leg["outsideRth"] is False and leg["totalQuantity"] == 1 for leg in (p, s))
    for bad in (dict(stop_price=D(50)), dict(stop_price=D(0)), dict(qty=0), dict(qty=True)):
        with pytest.raises(ValueError):
            bracket.legs(**{**dict(ref="r", qty=1, limit=D(50), stop_price=D(40), account="A", aon=True), **bad})


FILLED = dict(pstat="Filled", pfill=10, sstat="Submitted")


@pytest.mark.parametrize("own,kw,want", [
    (0, {}, Protection.PENDING),
    (10, FILLED, Protection.PROTECTED),
    (10, dict(FILLED, sstat="PreSubmitted"), Protection.PROTECTED),              # an untriggered STP
    (10, dict(FILLED, sstat="Cancelled"), Protection.UNPROTECTED),               # terminal stop
    (10, dict(FILLED, sstat="Inactive"), Protection.UNPROTECTED),                # rejected child
    (10, dict(FILLED, srem=12), Protection.UNPROTECTED),                         # excess stop
    (10, dict(FILLED, srem=6), Protection.UNPROTECTED),                          # deficient stop
    (10, dict(FILLED, tif="DAY"), Protection.UNPROTECTED),                       # a DAY stop, on any read
    (11, FILLED, Protection.UNKNOWN),                                            # more than ours
    (10, dict(FILLED, account="DUX0001"), Protection.UNKNOWN),
    (10, dict(FILLED, client=8), Protection.UNKNOWN),
    (10, dict(FILLED, con=99), Protection.UNKNOWN),
    (10, dict(FILLED, ref="sa-b-9-sl"), Protection.UNKNOWN),
    (10, dict(FILLED, parent=9), Protection.UNKNOWN),                            # not linked
    (10, dict(FILLED, otype="LMT"), Protection.UNKNOWN),
    (0, dict(pstat="Cancelled", sstat="Cancelled"), Protection.CLOSED),
    (0, dict(pstat="Filled", pfill=10, sstat="Filled", srem=0), Protection.CLOSED),
    (0, dict(pstat="Cancelled", sstat="Submitted"), Protection.UNKNOWN),         # surviving child: not closed
    (0, dict(pstat="Filled", pfill=10, sstat="Submitted"), Protection.UNKNOWN),
])
def test_protection_from_one_broker_read(own, kw, want):
    assert _prot(_legs(**kw), own)[0] == want


@pytest.mark.parametrize("status,why,want", [
    ("PreSubmitted", "", Protection.PROTECTED),            # a resting simulated stop
    ("Submitted", "", Protection.PROTECTED),
    ("PreSubmitted", "trigger", Protection.PROTECTED),     # a resting simulated stop (observed value)
    ("PreSubmitted", "locate", Protection.UNKNOWN),
    ("PreSubmitted", "child,trigger", Protection.UNKNOWN),  # activation not settled
    ("Submitted", "child", Protection.UNKNOWN), ("PreSubmitted", "other", Protection.UNKNOWN),
    ("PreSubmitted", None, Protection.UNKNOWN),             # absent
    ("PreSubmitted", "trigger,child", Protection.UNKNOWN), ("PreSubmitted", " trigger ", Protection.PROTECTED),
    ("PreSubmitted", "trigger,", Protection.UNKNOWN), ("PreSubmitted", ",trigger", Protection.UNKNOWN),  # malformed
    ("PreSubmitted", "child,,trigger", Protection.UNKNOWN), ("PreSubmitted", "   ", Protection.PROTECTED),
    ("PreSubmitted", "Trigger", Protection.UNKNOWN),
    ("PreSubmitted", "trigger,locate", Protection.UNKNOWN),
    ("PendingSubmit", "", Protection.UNPROTECTED), ("ApiPending", "", Protection.UNPROTECTED),
    ("PendingCancel", "", Protection.UNPROTECTED), ("", "", Protection.UNPROTECTED),
])
def test_a_working_stop_is_presubmitted_or_submitted_resting_or_unheld(status, why, want):
    legs = _legs(**dict(FILLED, sstat=status))
    legs[1].orderStatus.whyHeld = why
    assert _prot(legs, 10)[0] == want
    legs[1].orderStatus.remaining = None                   # remaining must be explicit
    assert _prot(legs, 10)[0] != Protection.PROTECTED


@pytest.mark.parametrize("kw,own,intent", [
    (dict(FILLED, pstat="Submitted"), 10, False),          # parent filled but not terminal
    (dict(FILLED, pfill=6), 6, False),                     # partial parent: never protected
    (FILLED, 10, True),                                    # unresolved activation
])
def test_protected_needs_the_full_terminal_parent_fill_and_no_open_intent(kw, own, intent):
    assert _prot(_legs(**kw), own, open_intent=intent)[0] == Protection.UNKNOWN
    legs = _legs(**FILLED)
    assert _prot(legs, 10)[0] == Protection.PROTECTED
    got = _prot(legs, 10, parent_proof="synthetic: the fill is not proven")   # the client's provenance gap
    assert got[0] == Protection.UNKNOWN and "synthetic" in got[1]


def test_hold_tokens_and_paper_parent_held_evidence():
    assert bracket.hold_tokens("") == frozenset() and bracket.hold_tokens(None) is None
    assert bracket.hold_tokens(" child , trigger ") == {"child", "trigger"}
    assert bracket.hold_tokens("child,") is None and bracket.hold_tokens(3) is None
    assert [bracket.parent_held(x) for x in ("child", "child,trigger", "trigger,child")] == [True] * 3
    assert not any(bracket.parent_held(x) for x in ("", "trigger", "child,locate", "Child", "child,,trigger", None))


# ------------------------------------- item 4: the account-wide read and the OCA echo


def test_another_clients_record_with_our_stop_id_is_kept_and_competes():
    legs = _legs(**FILLED)
    other = _t(3, client=8, ref="manual-3", parent=0)               # same order id, another client
    assert _prot(legs + [other], 10)[0] == Protection.UNPROTECTED
    assert _prot([other] + legs, 10)[0] == Protection.UNPROTECTED     # order in the read does not matter


def test_order_id_zero_and_unattributed_sells_compete():
    legs = _legs(**FILLED)
    assert _prot(legs + [_t(0, ref="", parent=0, client=0)], 10)[0] == Protection.UNPROTECTED   # a manual order
    assert _prot(legs + [_t(0, ref="", parent=0, client=0, con=0)], 10)[0] == Protection.UNPROTECTED
    assert _prot(legs + [_t(0, ref="", parent=0, client=0, status="Cancelled")], 10)[0] == Protection.PROTECTED


def test_two_of_our_records_for_one_leg_are_never_merged():
    legs = _legs(**FILLED)
    assert _prot(legs + [legs[1]], 10)[0] == Protection.PROTECTED      # the same record twice is one
    assert _prot(legs + [_t(3)], 10)[0] == Protection.UNKNOWN          # two distinct records
    assert _prot(legs + [_t(1, action="BUY", otype="LMT", parent=0)], 10)[0] == Protection.UNKNOWN
    assert not bracket.partial_parent(G, legs + [_t(1, action="BUY", parent=0, filled=4)], CID)


def _oca(legs, group, otype=1):
    legs[1].order.ocaGroup, legs[1].order.ocaType = group, otype
    return legs


def test_a_lone_stops_oca_echo_is_inert_only_unshared_and_unchanged():
    legs = _oca(_legs(**FILLED), "g-synthetic")
    assert _prot(legs, 10)[0] == Protection.PROTECTED
    buddy = _t(7, action="BUY", otype="LMT", parent=0, con=99, client=8, ref="x")
    buddy.order.ocaGroup = "g-synthetic"
    assert _prot(legs + [buddy], 10)[0] == Protection.UNKNOWN              # shared, any client, any contract
    buddy.orderStatus.status = "Inactive"
    assert _prot(legs + [buddy], 10)[0] == Protection.UNKNOWN              # an unresolved member
    buddy.orderStatus.status = "Cancelled"
    assert _prot(legs + [buddy], 10)[0] == Protection.PROTECTED
    dig = bracket.oca_digest(1, "g-synthetic")
    assert dig.startswith("oca:") and "g-synthetic" not in dig and bracket.oca_digest(0, "") == "oca:none"
    from dataclasses import replace
    assert bracket.protection(replace(G, oca_seen=dig), legs, 10, account=ACCT, client_id=CID,
                               parent_proof=None)[0] == \
        Protection.PROTECTED
    for seen in ("oca:none", bracket.oca_digest(2, "g-synthetic")):         # appeared, or type changed
        assert bracket.protection(replace(G, oca_seen=seen), legs, 10, account=ACCT, client_id=CID,
                               parent_proof=None)[0] == \
            Protection.UNKNOWN


def test_security_stop_checks_perm_transmit_record_other_buy_and_account_in_oca():
    from dataclasses import replace
    legs = _legs(**FILLED)
    assert _prot(legs, 10)[0] == Protection.PROTECTED
    legs[1].order.permId = 0
    assert _prot(legs, 10)[0] == Protection.UNKNOWN
    legs = _legs(**FILLED)
    legs[1].order.transmit = False
    assert _prot(legs, 10)[0] == Protection.UNKNOWN
    for rec in (None, False):                                # the SDK default alone is not evidence
        assert bracket.protection(replace(G, stop_transmit=rec), _legs(**FILLED), 10, account=ACCT,
                                  client_id=CID, parent_proof=None)[0] == Protection.UNKNOWN
    buy = _t(9, action="BUY", otype="LMT", parent=0, client=0, ref="", status="Submitted")
    assert _prot(_legs(**FILLED) + [buy], 10)[0] == Protection.UNKNOWN
    assert _prot(_oca(_legs(**FILLED), "g-" + ACCT + "-1"), 10)[0] == Protection.UNKNOWN


def test_the_send_record_needs_an_explicit_stop_transmit(tmp_path):
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    st = SqliteOrderStore(tmp_path / "o.sqlite3")
    kw = dict(client_id=CID, submitted_at=datetime(2026, 12, 28, 15, tzinfo=timezone.utc), qty=1, symbol="SPYX",
              con_id=1340, stop_price=40, tp_price=0)
    for bad in (None, False, 1):
        with pytest.raises(ValueError):
            st.record_bracket_send("sa-b-7", **kw, stop_transmit=bad)
    st.record_bracket_send("sa-b-7", **kw, stop_transmit=True)
    assert st.bracket_groups()[0]["stop_transmit"] is True
    st.close()


def test_a_completed_parent_counts_its_order_filled_quantity():
    legs = _legs(pstat="Filled", pfill=0, sstat="Submitted")     # ib_async: completed OrderStatus.filled is 0
    assert _prot(legs, 10)[0] == Protection.UNKNOWN
    legs[0].order.filledQuantity = 10.0
    assert _prot(legs, 10)[0] == Protection.PROTECTED
    legs[0].order.filledQuantity = 1.7976931348623157e308          # UNSET proves nothing
    assert _prot(legs, 10)[0] == Protection.UNKNOWN


def test_no_total_size_fallback_and_no_identity_no_protection():
    legs = _legs(**FILLED)
    legs[1].orderStatus.remaining = None
    assert _prot(legs, 10) == (Protection.UNPROTECTED, "the stop's remaining quantity is unknown")
    assert bracket.protection(G, _legs(**FILLED), 10)[0] == Protection.UNKNOWN          # no account/client id
    assert _prot(_legs(**FILLED)[:1], 10)[0] == Protection.UNPROTECTED                  # no stop in the read
    assert _prot(_legs(**FILLED), None)[0] == Protection.UNKNOWN


@pytest.mark.parametrize("client,status,want", [
    (CID, "Submitted", Protection.UNPROTECTED), (99, "PreSubmitted", Protection.UNPROTECTED),   # any client
    (99, "Cancelled", Protection.PROTECTED),
])
def test_any_other_working_sell_on_the_contract_is_not_protected(client, status, want):
    other = _t(5, otype="LMT", parent=0, status=status, client=client, ref="manual", lmt=60.0)
    assert _prot(_legs(**FILLED) + [other], 10)[0] == want
    assert _prot(_legs() + [other], 0)[0] == (Protection.UNKNOWN if want != Protection.PROTECTED
                                              else Protection.PENDING)


def test_partial_parent_and_an_oversell_are_detected():
    assert bracket.partial_parent(G, _legs(pstat="Submitted", pfill=4))
    assert not bracket.partial_parent(G, _legs(pstat="Filled", pfill=10))
    assert bracket.sell_overfill(G, [(3, "SLD", 10)]) is None
    assert "sold 11" in bracket.sell_overfill(G, [(3, "SLD", 6), (3, "SLD", 5)])
    assert bracket.sell_overfill(G, [(7, "SLD", 99), (3, "BOT", 50)]) is None


def test_the_exit_is_a_stop_raise_below_the_bid_by_the_margin():
    assert bracket.exit_stop(45.0, 40, "0.01") == D("44.55")
    assert bracket.exit_stop(40.40, 40, "0.01") is None            # 39.99 is not upward
    assert bracket.exit_stop(None, 40, "0.01") is None and bracket.exit_stop(45, 40, "1") is None
    assert bracket.stop_raise_ok(44.55, 40, 45, "0.01") and not bracket.stop_raise_ok(44.56, 40, 45, "0.01")
    assert not bracket.stop_raise_ok(39, 40, 45, "0.01") and not bracket.stop_raise_ok(41, 40, None, "0.01")


# ------------------------------------------------------------------ the client


@pytest.fixture
def s2(monkeypatch):
    """Stubs for items 4 and 5: everything clear unless a test says otherwise."""
    calls: dict[str, list] = {"reserve": []}
    mod = types.ModuleType("stock_agent.ibkr.stage2_risk")
    mod.state = {"latch": None, "first": None}

    def check_and_reserve(db, order, snap, env):
        calls["reserve"].append((order.ref, order.cost, snap, env.step))
    mod.check_and_reserve = check_and_reserve
    mod.snapshot = lambda client: "snap"
    mod.loss_latch_reason = lambda client: mod.state["latch"]
    mod.first_entry_block = lambda client: mod.state["first"]
    async def observe(client, summary, at):
        return None
    mod.observe = observe
    import stock_agent.ibkr as pkg
    monkeypatch.setitem(sys.modules, "stock_agent.ibkr.stage2_risk", mod)
    monkeypatch.setattr(pkg, "stage2_risk", mod, raising=False)
    mod.calls = calls
    return mod


async def _s2_client(tmp_path, monkeypatch, *, ok=True):
    from stock_agent.ibkr import entry_fence
    monkeypatch.setattr(entry_fence, "STAGE_CAP", 2)
    epoch = tmp_path / "data-ibkr-stage2-2027-01-04"
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(stage2_pause, "ROOT", tmp_path)
    monkeypatch.setattr(stage2_pause, "ORDER_DB", "orders.sqlite3")
    monkeypatch.setattr(stage2_pause, "_stopped", lambda: None)
    ib, c = await _client(epoch, stage=2, lot=0)
    ib.status_on_listing = True        # as the Gateway: each open-order row followed by its orderStatus
    assert _pause_action(epoch, "install-hold", "--install-id", "test-install") == 0
    end = (stage2_pause._now() + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert _pause_action(epoch, "release", "--expires", end) == 0
    pdt_ready(c, ib, epoch, monkeypatch)
    if ok:
        c.reconcile_freeze_reason = lambda: None
        c.order_state_unknown_reason = lambda: None
        c.reconcile_symbol_block = lambda symbol, con_id=0: None
    else:                                    # item 5 absent (shadows the real accessors)
        c.reconcile_freeze_reason = c.order_state_unknown_reason = c.reconcile_symbol_block = None
    return ib, c


def pdt_ready(c, ib, data, monkeypatch):
    """Lead PDT rulings: a durable fill journal (so the day-trade count is known) and a
    synthetic owner waiver reconfirmed one minute before the fake clock, which covers every
    earlier session of the window. The client here has no config object (None keeps the
    paper/live config checks as they are), so the waiver values are served in place of
    pdt_waiver.from_config; test_ibkr_pdt_wiring tests from_config on the real Settings."""
    from stock_agent.ibkr import pdt_waiver
    from stock_agent.ibkr.fills import FillJournal

    c.fills = FillJournal(data / "ibkr_fills.sqlite3")
    c.fills.our_client_id = c.settings.client_id
    stamp = "no." + (ib.now - timedelta(minutes=1)).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    values = {pdt_waiver.ANSWER_KEY: stamp, pdt_waiver.RECONFIRM_KEY: stamp, pdt_waiver.EVIDENCE_KEY: "ab" * 32}
    monkeypatch.setattr(pdt_waiver, "from_config", lambda config: dict(values))


def _pause_action(epoch, verb, *args):
    cfg = SimpleNamespace(BROKER="ibkr", DATA_DIR=epoch, IBKR_ENTRY_STAGE="2")
    return stage2_pause.main(["--epoch", str(epoch), "--by", "operator", verb, *args], config=cfg)


def _send(c, ref="sa-b-1", **kw):
    args = dict(symbol="SPYX", qty=1, limit=50.0, stop_price=40.0, client_order_id=ref)
    args.update(kw)
    return c.submit_bracket(**args)


def _leg(ib, suffix):
    return next(t for t in ib.trades() if t.order.orderRef == "sa-b-1" + suffix)


def _position(ib, qty):
    from stock_agent.ibkr.ib_types import Position
    from tests.test_ibkr_equity import LIVE, stock
    ib.positions = [Position(LIVE, stock("SPYX", 1340), float(qty), 50.0)] if qty else []


def _fill_parent(ib, c, qty=1, exec_id="0000fp.01"):
    if exec_id:
        ib.fill(_leg(ib, ""), qty, 50.0, exec_id)     # the journalled execution of the parent
    ib.status(_leg(ib, ""), "Filled", filled=qty)
    ib.status(_leg(ib, "-sl"), "Submitted")
    _position(ib, qty)
    for leg in ("", "-sl"):                       # the real wrapper's status events settle the intents
        ib.orderStatusEvent.emit(_leg(ib, leg))


def _nothing_sent(ib, c, s2):
    return ib.placed == [] and c.orders.bracket_groups() == [] and s2.calls["reserve"] == []


def test_a_bracket_is_two_exact_frames_parent_first_stop_transmits(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        legs = [o for _c, o in ib.placed]
        assert [(o.action, o.orderType, o.tif, o.transmit, o.totalQuantity) for o in legs] == [
            ("BUY", "LMT", "DAY", False, 1), ("SELL", "STP", "GTC", True, 1)]
        assert legs[0].allOrNone is True and legs[1].parentId == legs[0].orderId != 0
        assert [o.orderRef for o in legs] == ["sa-b-1", "sa-b-1-sl"]
        (g,) = c.orders.bracket_groups()
        assert (g["parent_id"], g["tp_id"], g["stop_id"], g["tp_perm"]) == (legs[0].orderId, 0, legs[1].orderId, 0)
        assert g["stop_price"] == D(40) and g["qty"] == D(1)
        assert [r[0] for r in s2.calls["reserve"]] == ["sa-b-1"] and s2.calls["reserve"][0][2] == "snap"
        assert "bracket_echo" not in c.session.entry_blocks
        sends = c.orders._db.execute("SELECT client_order_id FROM send_log WHERE kind='send'").fetchall()
        assert [r[0] for r in sends] == ["sa-b-1", "sa-b-1-sl"]
        with pytest.raises(BrokerError, match="one per symbol"):
            await _send(c, ref="sa-b-2")
        await c.aclose()
    run(go())


@pytest.mark.parametrize("bad", ["qty2", "expected_regime", "stream_regime", "stale_permit", "permit_regime",
                                 "pre_session", "post_session", "closed_day"])
def test_the_bracket_admission_refuses_before_any_write(tmp_path, monkeypatch, s2, bad):
    """Risk blocker 1 and the quantity addendum: one share, a cash account proven now, inside
    the NY regular session (a direct pre- or post-session call is refused)."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        kw = {}
        if bad == "qty2":
            kw = dict(qty=2)
        elif bad == "expected_regime":
            c.settings = replace(c.settings, expected_regime="regt")
        elif bad == "stream_regime":
            monkeypatch.setattr(c.stream, "regime", lambda: None)
        elif bad == "stale_permit":
            monkeypatch.setattr(c.session, "account_proof_reason", lambda: "account proof older than 60 s")
        elif bad == "permit_regime":
            await c._renew_permit()
            monkeypatch.setattr(c.session, "permit", replace(c.session.permit, regime="regt"))
        else:
            at = {"pre_session": datetime(2026, 11, 24, 14, 0, tzinfo=timezone.utc),      # 09:00 New York
                  "post_session": datetime(2026, 11, 24, 21, 5, tzinfo=timezone.utc),     # 16:05 New York
                  "closed_day": datetime(2026, 11, 26, 15, 0, tzinfo=timezone.utc)}[bad]  # Thanksgiving
            c._clock = lambda: at
        with pytest.raises(BrokerError, match="stage 2 entry refused"):
            await _send(c, **kw)
        assert _nothing_sent(ib, c, s2)
        await c.aclose()
    run(go())


def test_the_admission_is_rerun_right_before_the_first_frame(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        orig, n = c._bracket_admission, []

        def second_call_fails(*a):
            n.append(1)
            return orig(*a) if len(n) == 1 else "outside the NY regular session"
        c._bracket_admission = second_call_fails
        with pytest.raises(BrokerError, match="outside the NY regular session"):
            await _send(c)
        assert ib.placed == [] and len(n) == 2
        await c.aclose()
    run(go())


@pytest.mark.parametrize("after_gate", [False, True])
def test_hold_at_the_bracket_socket_gate_boundary(tmp_path, monkeypatch, s2, after_gate):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        epoch = c.orders._hw.parent
        gate = c._socket_gate
        if after_gate:
            def gate_then_hold(*args, **kwargs):
                gate(*args, **kwargs)
                if len(ib.placed) == 1:  # last (transmitting) leg just passed its gate
                    assert _pause_action(epoch, "hold") == 0

            c._socket_gate = gate_then_hold
            await _send(c)
            assert len(ib.placed) == 2 and ib.placed[-1][1].transmit
            _fill_parent(ib, c)
            assert await c.bracket_protection("SPYX") == Protection.PROTECTED
        else:
            assert _pause_action(epoch, "hold") == 0
            with pytest.raises(BrokerError, match="Stage 2 entries held.*not sent") as exc:
                await _send(c)
            assert not exc.value.uncertain and not ib.placed
        assert c._all_writes_latch is None
        await c.aclose()

    run(go())


@pytest.mark.parametrize("block", ["reconcile_freeze_reason", "order_state_unknown_reason",
                                   "reconcile_symbol_block", "latch", "first", "no_item5", "no_item4"])
def test_any_stage_2_entry_condition_refuses_before_any_write(tmp_path, monkeypatch, s2, block):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch, ok=block != "no_item5")
        if block in ("reconcile_freeze_reason", "order_state_unknown_reason"):
            setattr(c, block, lambda: "synthetic hold")
        elif block == "reconcile_symbol_block":
            c.reconcile_symbol_block = lambda symbol, con_id=0: "synthetic symbol block"
        elif block in ("latch", "first"):
            s2.state[block] = "synthetic risk hold"
        elif block == "no_item4":
            import stock_agent.ibkr as pkg
            monkeypatch.setitem(sys.modules, "stock_agent.ibkr.stage2_risk", None)
            monkeypatch.delattr(pkg, "stage2_risk", raising=False)
        before = c.orders.fence_state()["day_usd"]
        with pytest.raises(BrokerError, match="stage 2 entry refused"):
            await _send(c)
        assert _nothing_sent(ib, c, s2)
        assert c.orders.fence_state()["day_usd"] == before
        await c.aclose()
    run(go())


def test_a_plain_buy_is_refused_at_stage_2(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        with pytest.raises(BrokerError, match="plain BUY is refused"):
            await c.submit_order(req(qty=1, limit_price=30.0, client_order_id="sa-buy-1"))
        assert ib.placed == []
        await c.aclose()
    run(go())


@pytest.mark.parametrize("how", ["gate", "disconnect"])
def test_a_stop_proven_never_issued_discards_the_held_parent_and_latches(tmp_path, monkeypatch, s2, how):
    """Risk blocker 4: the failure came strictly before the transmit=True call was issued."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        gate, n = c._socket_gate, []

        def fail_second(*a, **k):
            n.append(1)
            if len(n) == 2:
                if how == "gate":
                    raise BrokerError("guard", "synthetic refusal at the stop's gate; not sent")
                c.session.connection_generation += 1           # a disconnect between the frames
            return gate(*a, **k)
        c._socket_gate = fail_second
        with pytest.raises(BrokerError):
            await _send(c)
        assert len(ib.placed) == 1 and ib.placed[0][1].orderType == "LMT"      # the stop never went
        assert "bracket_incomplete" in c.session.entry_blocks
        if how == "gate":
            assert ib.cancelled == [ib.placed[0][1].orderId]          # the held parent is discarded
        await c.aclose()
    run(go())


def test_an_ambiguous_final_transmit_cancels_nothing_keeps_the_reservation_and_latches(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        orig = ib.placeOrder

        def place(contract, order):
            if order.orderType == "STP":
                raise ConnectionError("synthetic")
            return orig(contract, order)
        ib.placeOrder = place
        with pytest.raises(Exception):
            await _send(c)
        assert ib.cancelled == []                                         # no inferred safe cancel
        assert "bracket_handoff_unknown" in c.session.entry_blocks
        assert [r[0] for r in s2.calls["reserve"]] == ["sa-b-1"] and len(c.orders.bracket_groups()) == 1
        await c.aclose()
    run(go())


def test_a_bad_echo_latches_and_cancels_nothing(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        orig = ib.placeOrder

        def place(contract, order):
            t = orig(contract, order)
            if order.orderType == "STP":
                order.tif = "DAY"                  # the broker echoes a DAY stop (on its own rows too)
                ib.wire_order(t).tif = "DAY"
            return t
        ib.placeOrder = place
        await _send(c)
        assert "bracket_echo" in c.session.entry_blocks and ib.cancelled == []
        _fill_parent(ib, c)                          # and it fails on every later read too
        p, why, latched = await c.bracket_check("SPYX")
        assert p == Protection.UNPROTECTED and "GTC" in why and latched
        await c.aclose()
    run(go())


@pytest.mark.parametrize("filled", [False, True])
def test_a_rejected_child_is_an_incident_never_closed(tmp_path, monkeypatch, s2, filled):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        if filled:
            _fill_parent(ib, c)
        ib.status(_leg(ib, "-sl"), "Inactive")            # IBKR rejected the stop child
        p, _why, latched = await c.bracket_check("SPYX")
        assert p == (Protection.UNPROTECTED if filled else Protection.UNKNOWN) and latched
        assert "bracket_unprotected" in c.session.entry_blocks and ib.cancelled == []
        assert len(c.orders.bracket_groups()) == 1
        await c.aclose()
    run(go())


def test_the_exit_is_a_price_only_raise_of_the_same_stop(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        ib.bracket_oca_group = ""      # no broker OCA echo: with one, no modify (Risk on 259f76c (2))
        await _send(c)
        _fill_parent(ib, c)
        assert await c.bracket_protection("SPYX") == Protection.PROTECTED
        stop = next(o for _c, o in ib.placed if o.orderRef == "sa-b-1-sl")
        n = len(ib.placed)
        with pytest.raises(BrokerError, match="only the stop"):
            await c.bracket_modify("SPYX", leg="tp", price=44.0, last_price=45.0)
        for bad in (39.0, 44.6, 45.5):               # down, inside the 1% margin of the bid, above the bid
            with pytest.raises(BrokerError, match="upward and at most the bid"):
                await c.bracket_modify("SPYX", leg="stop", price=bad, last_price=45.0)
        with pytest.raises(BrokerError, match="upward and at most the bid"):
            await c.bracket_modify("SPYX", leg="stop", price=42.0, last_price=None)
        assert len(ib.placed) == n
        await c.bracket_modify("SPYX", leg="stop", price=44.55, last_price=45.0)
        assert len(ib.placed) == n + 1 and ib.placed[-1][1] is stop
        assert (stop.auxPrice, stop.orderType, stop.totalQuantity, stop.tif) == (44.55, "STP", 1, "GTC")
        assert c.orders.bracket_groups()[0]["stop_price"] == D("44.55")
        assert not any(o.action == "SELL" and o is not stop for _c, o in ib.placed)       # never a second SELL
        await c.aclose()
    run(go())


def test_the_read_keeps_every_record_and_the_oca_echo_is_pinned_and_rechecked(tmp_path, monkeypatch, s2):
    async def go():
        from types import SimpleNamespace as NS
        ib, c = await _s2_client(tmp_path, monkeypatch)
        # the broker's echo: on its raw rows only (real SDK); pinned at the send's ack
        ib.bracket_oca_group, ib.bracket_oca_type = "g-synthetic", 3
        await _send(c)
        stop = _leg(ib, "-sl")
        _fill_parent(ib, c)
        assert await c.bracket_protection("SPYX") == Protection.PROTECTED
        assert c.orders.bracket_groups()[0]["oca_seen"] == bracket.oca_digest(3, "g-synthetic")
        # Risk on 259f76c (2): placeOrder would re-send the cached order without the echo, so
        # no modify while the cached OCA differs from the raw echo; the echo stays as it was
        n = len(ib.placed)
        with pytest.raises(BrokerError, match="cached OCA fields differ from the broker's echo"):
            await c.bracket_modify("SPYX", leg="stop", price=44.55, last_price=45.0)
        assert len(ib.placed) == n
        assert (ib.wire_order(stop).ocaGroup, ib.wire_order(stop).ocaType) == ("g-synthetic", 3)
        assert "bracket_unprotected" not in c.session.entry_blocks
        # a manual order with id 0 and another client's order with our stop's id are both kept
        real = c._refresh_open
        extra = [NS(order=NS(orderId=0, clientId=0, permId=0, action="SELL", orderType="LMT", orderRef="",
                             account="", ocaGroup="", ocaType=0, parentId=0, totalQuantity=1, tif="DAY"),
                    orderStatus=NS(status="Submitted", filled=0, remaining=1, permId=0, whyHeld=""),
                    contract=stop.contract, log=[])]
        async def more():
            from stock_agent.ibkr.client import _OpenRows
            rows = await real()                  # the same read, its raw wire rows kept
            return _OpenRows(list(rows) + extra, wire=rows.wire, gen=rows.gen)
        monkeypatch.setattr(c, "_refresh_open", more)
        read = await c._bracket_read()
        assert any(t is extra[0] for t in read[0])
        p, why, latched = await c.bracket_check("SPYX")
        assert p == Protection.UNPROTECTED and latched and "another SELL" in why
        extra[0] = NS(order=NS(**{**vars(extra[0].order), "orderId": stop.order.orderId, "clientId": 8,
                                  "permId": 999}), orderStatus=extra[0].orderStatus, contract=stop.contract, log=[])
        read = await c._bracket_read()
        assert any(t is extra[0] for t in read[0]) and any(t is stop for t in read[0])
        extra.clear()
        ib.wire_order(stop).ocaGroup = "g-changed"            # the broker echo changed
        p, why, latched = await c.bracket_check("SPYX")
        assert p == Protection.UNKNOWN and latched and "OCA echo changed" in why
        await c.aclose()
    run(go())


def test_reconnect_with_pre_fill_then_post_fill_hold_evidence(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        stop = _leg(ib, "-sl")
        stop.orderStatus.whyHeld = "child,trigger"            # held as a child before the parent fills
        gen = c.session.connection_generation
        ib.disconnect()
        assert await c.connect() and c.session.connection_generation > gen
        assert bracket.parent_held(stop.orderStatus.whyHeld)
        p, why, latched = await c.bracket_check("SPYX")
        assert p == Protection.PENDING and not latched, why
        _fill_parent(ib, c)
        p, why, latched = await c.bracket_check("SPYX")       # filled, but the child is still held
        assert p == Protection.UNKNOWN and latched and "child" in why
        c.session.entry_blocks.pop("bracket_unprotected", None)
        stop.orderStatus.whyHeld = "trigger"                   # activated: a resting simulated stop
        ib.disconnect()
        assert await c.connect()
        p, why, latched = await c.bracket_check("SPYX")
        assert p == Protection.PROTECTED and not latched, why
        for bad in ("", None, "trigger,"):
            stop.orderStatus.whyHeld = bad
            p, _w, _l = await c.bracket_check("SPYX")
            assert p == (Protection.PROTECTED if bad == "" else Protection.UNKNOWN), bad
        assert not [o for _c, o in ib.placed if o.action == "SELL" and o is not stop.order] and ib.cancelled == []
        await c.aclose()
    run(go())


def _reconnected_filled(ib, c):
    async def go():
        await _send(c)
        _fill_parent(ib, c)
        ib.disconnect()
        assert await c.connect()
        p, why, _l = await c.bracket_check("SPYX")
        assert p == Protection.PROTECTED, why              # rule (b): the reconnect equivalent holds
        c.session.entry_blocks.pop("bracket_unprotected", None)
    return go()


def _rec_sql(c, rec):
    import json as _json
    c.orders._db.execute("UPDATE bracket_groups SET parent_fill=?", (None if rec is None else _json.dumps(rec),))


@pytest.mark.parametrize("gap", ["absent", "rolled_back", "qty", "perm", "con", "account", "this_gen",
                                 "malformed", "witness", "dup_exec", "short_exec", "foreign_exec", "no_exec",
                                 "completed_qty", "completed_dup", "stale_completed", "received_working"])
def test_a_reconnected_parent_fill_needs_every_piece_of_provenance(tmp_path, monkeypatch, s2, gap):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _reconnected_filled(ib, c)
        g = c.orders.bracket_groups()[0]
        rec, perm = dict(g["parent_fill"]), g["parent_fill"]["perm"]
        rows = c.fills.exec_rows(perm)
        if gap == "absent":
            _rec_sql(c, None)
        elif gap == "rolled_back":
            c.orders.fence_rollback = lambda: "synthetic rollback"
        elif gap == "witness":
            c.orders.s2_rollback_witness_intact = lambda: "synthetic witness gap"
        elif gap in ("qty", "perm", "con", "account"):
            rec.update({"qty": "2"} if gap == "qty" else {"perm": perm + 1} if gap == "perm"
                       else {"con_id": 1} if gap == "con" else {"account_fp": "0" * 16})
            _rec_sql(c, rec)
        elif gap == "this_gen":                         # a record from this connection is not "before"
            rec["gen"] = c.session.connection_generation
            _rec_sql(c, rec)
        elif gap == "malformed":
            c.orders._db.execute("UPDATE bracket_groups SET parent_fill='{not json'")
        elif gap in ("dup_exec", "short_exec", "foreign_exec", "no_exec"):
            r = rows[0]
            got = {"dup_exec": [r, dict(r, exec_id=r["exec_id"] + "x")],
                   "short_exec": [dict(r, shares=0.5)], "foreign_exec": [dict(r, client_id=99)],
                   "no_exec": []}[gap]
            c.fills.exec_rows = lambda _p: got
        elif gap == "completed_qty":
            c._completed_rows[perm]["filled"] = Decimal(2)
        elif gap == "completed_dup":
            c._completed = list(c._completed) * 2       # two completed records: never merged
        elif gap == "stale_completed":
            c._completed_rows[perm]["gen"] -= 1
        elif gap == "received_working":                # this connection disagrees with the record
            c._status_rx[(c.settings.client_id, g["parent_id"])] = (c.session.connection_generation, "", "Submitted", Decimal(0))
        p, why, latched = await c.bracket_check("SPYX")
        assert p == Protection.UNKNOWN and latched, (gap, why)
        assert not [o for _c, o in ib.placed if o.action == "SELL" and not o.orderRef.endswith("-sl")]
        await c.aclose()
    run(go())


@pytest.mark.parametrize("why", [None, "child", " ", "trigger"])
def test_a_completed_row_or_sdk_default_never_proves_the_parent_filled(tmp_path, monkeypatch, s2, why):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        parent = _leg(ib, "")
        ib.fill(parent, 1, 50.0, "0000fd.01")
        ib.status(parent, "Filled", filled=1)
        ib.status(_leg(ib, "-sl"), "Submitted")
        _position(ib, 1)
        parent.orderStatus.whyHeld = why
        ib.orderStatusEvent.emit(parent)                 # received, but not an explicit empty hold value
        assert c.orders.bracket_groups()[0]["parent_fill"] is None
        p, w, latched = await c.bracket_check("SPYX")
        assert p == Protection.UNKNOWN and latched, w
        parent.orderStatus.whyHeld = ""                   # the SDK default after a reconnect
        ib.disconnect()
        assert await c.connect()
        p, w, latched = await c.bracket_check("SPYX")
        assert p == Protection.UNKNOWN and latched and "durable record" in w, w
        assert c.orders.bracket_groups()[0]["parent_fill"] is None   # the read path never writes one
        await c.aclose()
    run(go())


def test_the_fill_record_is_written_once_and_a_replay_does_not_rewrite_it(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        _fill_parent(ib, c)
        first = c.orders.bracket_groups()[0]["parent_fill"]
        assert first and first["side"] == "BUY" and first["qty"] == "1" and "account" not in first
        ib.disconnect()
        assert await c.connect()
        ib.orderStatusEvent.emit(_leg(ib, ""))         # a replayed Filled callback on the new connection
        assert c.orders.bracket_groups()[0]["parent_fill"] == first
        p, why, _l = await c.bracket_check("SPYX")
        assert p == Protection.PROTECTED, why             # rule (a) on this connection
        with pytest.raises(ValueError):
            c.orders.bracket_set_parent_fill("sa-b-1", {"side": "BUY"})
        await c.aclose()
    run(go())


def test_no_modify_unless_the_group_is_protected(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        _fill_parent(ib, c)
        _position(ib, 2)                            # more than the bracket: not ours alone
        n = len(ib.placed)
        with pytest.raises(BrokerError, match="unknown"):
            await c.bracket_modify("SPYX", leg="stop", price=44.0, last_price=45.0)
        _position(ib, 1)
        c.order_state_unknown_reason = lambda: "synthetic unknown"
        with pytest.raises(BrokerError, match="synthetic unknown"):
            await c.bracket_modify("SPYX", leg="stop", price=44.0, last_price=45.0)
        assert len(ib.placed) == n
        await c.aclose()
    run(go())


def test_cancel_working_entries_cancels_only_unfilled_parents(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        parent = ib.placed[0][1]
        ib.status(_leg(ib, ""), "Submitted")
        assert await c.cancel_working_entries("synthetic latch") == ["sa-b-1"]
        assert ib.cancelled == [parent.orderId]
        await c.aclose()
    run(go())


def test_an_oversell_by_the_stop_latches_and_pages(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        ib.fill(_leg(ib, ""), 1, 50.0, "0001.b1")
        _fill_parent(ib, c)
        p, _why, latched = await c.bracket_check("SPYX")
        assert p == Protection.PROTECTED and not latched
        ib.fill(_leg(ib, "-sl"), 1, 45.0, "0002.b1")
        ib.fill(_leg(ib, "-sl"), 1, 45.0, "0003.b1")
        _position(ib, 0)
        _p, why, latched = await c.bracket_check("SPYX")
        assert latched and "sold 2" in why and "bracket_second_sell" in c.session.entry_blocks
        await c.aclose()
    run(go())


@pytest.mark.parametrize("oca", ["", None])
def test_a_partial_parent_fill_is_an_incident_cancel_resize_same_stop_latch(tmp_path, monkeypatch, s2, oca):
    """Lead E5 with a synthetic 10-share bracket (the launch admission is one share). With a
    broker-assigned OCA echo (oca None) the resize is refused (Risk on 259f76c (2): the cached
    order would be re-sent without the echo); the remainder cancel and the latch still happen."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        ib.bracket_oca_group = oca
        monkeypatch.setattr(c, "_bracket_admission", lambda *a: None)
        await _send(c, qty=10)
        stop = _leg(ib, "-sl")
        ib.fill(_leg(ib, ""), 4, 50.0, "0001.b1")
        _position(ib, 4)
        n_sells = sum(o.action == "SELL" for _c, o in ib.placed)
        _p, why, latched = await c.bracket_check("SPYX")
        assert latched and "in part" in why and "bracket_partial_parent" in c.session.entry_blocks
        assert ib.cancelled == [_leg(ib, "").order.orderId]                  # the parent's remainder only
        assert stop.order.orderId not in ib.cancelled
        if oca == "":
            assert ib.placed[-1][1] is stop.order and stop.order.totalQuantity == 4 and "4" in why
            assert sum(o.action == "SELL" for _c, o in ib.placed) == n_sells + 1    # the same stop, re-sent once
        else:
            assert "stop quantity change not sent" in why and stop.order.totalQuantity == 10
            assert sum(o.action == "SELL" for _c, o in ib.placed) == n_sells        # nothing re-sent
        await c.aclose()
    run(go())


@pytest.mark.parametrize("case", ["stop_missing", "stop_ambiguous", "partial_parent", "working_parent"])
def test_under_the_all_writes_latch_the_stop_check_stays_read_only_and_escalates(tmp_path, monkeypatch, s2, case):
    """Risk on the live regime latch (28 Dec) items 3-4: while every write is held the
    read-only stop check still runs; a missing or ambiguous stop pages at once and nothing
    is sent or cancelled; a working parent is not presumed cancelled or released."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        released = []
        monkeypatch.setattr(c.orders, "s2_release", lambda ref, d: released.append((ref, d)) or True, raising=False)
        if case == "partial_parent":
            monkeypatch.setattr(c, "_bracket_admission", lambda *a: None)
            await _send(c, qty=10)
        else:
            await _send(c)
        pages = []
        real_say = c.session._say
        monkeypatch.setattr(c.session, "_say", lambda lvl, t, b, k=None, *a, **kw: pages.append((lvl, k)) or
                            real_say(lvl, t, b, k, *a, **kw))
        if case != "working_parent" and case != "partial_parent":
            _fill_parent(ib, c)
        c._latch_all_writes("synthetic live regime latch")
        n_placed, n_cancelled = len(ib.placed), list(ib.cancelled)
        if case == "stop_missing":
            ib.status(_leg(ib, "-sl"), "Cancelled")
        elif case == "stop_ambiguous":
            stop = _leg(ib, "-sl")
            ib._trades.append(_t_clone(stop, perm=stop.order.permId + 1))
        elif case == "partial_parent":
            ib.fill(_leg(ib, ""), 4, 50.0, "0001.l1")
            _position(ib, 4)
        else:
            ib.status(_leg(ib, ""), "Submitted")
        p, why, latched = await c.bracket_check("SPYX")
        assert len(ib.placed) == n_placed and ib.cancelled == n_cancelled, why   # nothing sent while held
        assert c._all_writes_latch is not None
        if case == "working_parent":
            assert p == Protection.PENDING and released == [], why            # not presumed cancelled
        else:
            assert latched and p != Protection.PROTECTED, why
            assert any(lvl == "critical" for lvl, _k in pages), pages
        await c.aclose()
    run(go())


def _t_clone(trade, perm):
    """A second record of the same (clientId, orderId) with another permId: ambiguous."""
    import copy
    t = copy.copy(trade)
    t.order = copy.copy(trade.order)
    t.order.permId = perm
    t.orderStatus = copy.copy(trade.orderStatus)
    return t


def test_a_terminal_parent_hands_its_disposition_to_the_reservation(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        got = []
        monkeypatch.setattr(c.orders, "s2_release", lambda ref, d: got.append((ref, d)) or True, raising=False)
        await _send(c)
        await c.bracket_check("SPYX")
        assert got == []                                    # working: nothing released
        ib.fill(_leg(ib, ""), 1, 50.0, "0001.b1")
        _position(ib, 1)
        await c.bracket_check("SPYX")
        ref, d = got[-1]
        assert ref == "sa-b-1" and d["status"] == "Filled" and d["filled_qty"] == D(1)
        assert d["executions_reconciled"] is True and d["perm"] == _leg(ib, "").order.permId
        assert d["filled_all_in"] is None                   # no commission report yet: kept
        c.fills.record_commission(SimpleNamespace(execId="0001.b1", commission=1.25, currency="USD"))
        await c.bracket_check("SPYX")
        assert got[-1][1]["filled_all_in"] == D("51.25") and got[-1][1]["source"] == "journal"
        await c.aclose()
    run(go())


def test_an_unfilled_parent_ending_closes_the_group(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        for t in ib.trades():
            ib.status(t, "Cancelled")
            ib.orderStatusEvent.emit(t)             # as ib_async does (the mini fake's wrapper does not)
        p, _why, latched = await c.bracket_check("SPYX")
        assert p == Protection.CLOSED and not latched and c.orders.bracket_groups() == []
        assert c.bracket_symbols() == [] and await c.bracket_check("SPYX") is None
        await c.aclose()
    run(go())


def test_a_terminal_unfilled_parent_with_an_unresolved_intent_is_not_closed(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        for t in ib.trades():
            ib.status(t, "Cancelled")               # no status event: the entry intent stays open
        p, _why, latched = await c.bracket_check("SPYX")
        assert p == Protection.UNKNOWN and latched and len(c.orders.bracket_groups()) == 1
        await c.aclose()
    run(go())


def test_bracket_evidence_is_one_read_for_the_first_entry_confirm(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        assert await c.bracket_evidence("sa-b-1") is None
        await _send(c)
        _fill_parent(ib, c)
        ev = await c.bracket_evidence("sa-b-1")
        assert ev["state"] == Protection.PROTECTED, ev["why"]
        assert ev["stop_remaining"] == D(1) == ev["position"]
        assert (ev["parent_id"], ev["stop_id"]) == (_leg(ib, "").order.orderId, _leg(ib, "-sl").order.orderId)
        assert ev["generation"] == ev["generation_after"] == c.session.connection_generation
        await c.aclose()
    run(go())


# ------------------------------------------------- the nightly restart (lead ruling, 28 Dec)


@pytest.mark.parametrize("own,kw,open_intent,want", [
    (10, dict(sstat="Submitted"), False, Protection.PROTECTED),
    (10, dict(sstat="Submitted", tif="DAY"), False, Protection.UNKNOWN),            # not proven filled
    (9, dict(sstat="Submitted"), False, Protection.UNKNOWN),                        # manual trade
    (11, dict(sstat="Submitted"), False, Protection.UNKNOWN),
    (10, dict(sstat="Submitted", qty=12, srem=10), False, Protection.UNKNOWN),      # not exactly qty
    (0, dict(sstat="Cancelled"), False, Protection.CLOSED),
    (0, dict(sstat="Cancelled"), True, Protection.UNKNOWN),                         # open intent
    (0, dict(sstat="PreSubmitted"), False, Protection.UNKNOWN),                     # a leg working
])
def test_a_parent_missing_after_a_restart(own, kw, open_intent, want):
    got = _prot(_legs(**kw)[1:], own, open_intent=open_intent)[0]
    assert got == want or (want == Protection.UNKNOWN and got == Protection.UNPROTECTED and kw.get("tif"))


def test_nothing_in_the_read_and_nothing_owned_is_closed():
    assert _prot([], 0)[0] == Protection.CLOSED
    assert _prot([], 10)[0] == Protection.UNKNOWN


async def _filled_then_restarted(tmp_path, monkeypatch, *, fee=True, qty=1, real=False):
    ib, c = await _s2_client(tmp_path, monkeypatch)
    if real:
        await c.get_account()                        # envelope + reconciled: the session baseline
    await _send(c, qty=qty)
    ib.fill(_leg(ib, ""), qty, 50.0, "0001.b1")
    if fee:
        c.fills.record_commission(SimpleNamespace(execId="0001.b1", commission=1.0, currency="USD"))
    ib.status(_leg(ib, "-sl"), "Submitted")
    parent = _leg(ib, "")
    ib._trades.remove(parent)                        # an earlier session's parent: not re-served
    ib.executions.clear()                            # nor its fills (the journal keeps them)
    from stock_agent.ibkr.ib_types import Position
    from tests.test_ibkr_equity import LIVE, stock
    ib.positions = [Position(LIVE, stock("SPYX", 1340), float(qty), 50.1)]
    return ib, c


@pytest.mark.parametrize("fee", [True, False])
def test_next_session_with_the_parent_gone_is_protected_and_releases_once(tmp_path, monkeypatch, s2, fee):
    async def go():
        ib, c = await _filled_then_restarted(tmp_path, monkeypatch, fee=fee)
        rel, conv = [], []
        monkeypatch.setattr(c.orders, "s2_release", lambda ref, d: rel.append((ref, d)) or True, raising=False)
        monkeypatch.setattr(c.orders, "s2_convert", lambda ref, **kw: conv.append((ref, kw)) or True, raising=False)
        p, why, latched = await c.bracket_check("SPYX")
        assert p == Protection.PROTECTED and not latched, why
        if fee:                                   # the journal holds the whole fill and its fee
            assert conv == [] and rel[-1][1]["source"] == "journal"
            assert rel[-1][1]["filled_all_in"] == D("51") and rel[-1][1]["filled_qty"] == D(1)
        else:                                     # fee unknown: convert against the broker read
            assert rel == [] and conv == [("sa-b-1", dict(broker_qty=D(1), avg_cost=D("50.1"), protected=True,
                                                          nothing_working=False))]
        assert c.session.entry_blocks.keys().isdisjoint({"bracket_unprotected", "bracket_partial_parent"})
        await c.aclose()
    run(go())


def test_a_day_parent_that_expired_while_down_closes_and_releases(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        conv = []
        monkeypatch.setattr(c.orders, "s2_convert", lambda ref, **kw: conv.append((ref, kw)) or True, raising=False)
        await _send(c)
        for t in ib.trades():
            ib.status(t, "Cancelled")
        c.orders.resolve_intent("sa-b-1", why="synthetic expiry", at=datetime(2026, 11, 24, 21, tzinfo=timezone.utc))
        ib._trades.clear()                        # nothing re-served after the restart
        p, why, latched = await c.bracket_check("SPYX")
        assert p == Protection.CLOSED and not latched, why
        assert conv == [("sa-b-1", dict(broker_qty=D(0), avg_cost=None, protected=False, nothing_working=True))]
        assert c.orders.bracket_groups() == []
        await c.aclose()
    run(go())


@pytest.mark.parametrize("change", ["qty", "child"])
def test_a_restart_mismatch_stays_frozen(tmp_path, monkeypatch, s2, change):
    async def go():
        ib, c = await _filled_then_restarted(tmp_path, monkeypatch, fee=False)
        conv = []
        monkeypatch.setattr(c.orders, "s2_convert", lambda ref, **kw: conv.append((ref, kw)) or True, raising=False)
        if change == "qty":
            _position(ib, 3)                         # a manual buy
        else:
            ib._trades.remove(_leg(ib, "-sl"))
        p, _why, latched = await c.bracket_check("SPYX")
        assert p == Protection.UNKNOWN and latched and "bracket_unprotected" in c.session.entry_blocks
        assert conv == [] and len(c.orders.bracket_groups()) == 1
        await c.aclose()
    run(go())


def test_the_real_reservation_converts_once_after_a_restart(tmp_path, monkeypatch):
    """Item 4's real module (no stub): one conversion, never twice. The operator discharge
    (confirm_first_entry) is item 4's own test."""
    import tests.ibkr_mini_fake as f
    from stock_agent.ibkr import stage2_risk

    monkeypatch.setattr(f, "NOW", datetime(2026, 11, 24, 14, 35, tzinfo=timezone.utc))   # 09:35 New York

    async def go():
        ib, c = await _filled_then_restarted(tmp_path, monkeypatch, fee=False, real=True)
        (res,) = c.orders.s2_reservations()
        assert res["ref"] == "sa-b-1"
        p, why, latched = await c.bracket_check("SPYX")
        assert p == Protection.PROTECTED and not latched, why
        assert c.orders.s2_reservations() == []
        done = c.orders.s2_reservation("sa-b-1")["released_at"]
        await c.bracket_check("SPYX")
        assert c.orders.s2_reservation("sa-b-1")["released_at"] == done          # once
        await stage2_risk.settle_first_entry(c)          # as the entry gate does: never voids a filled entry
        assert c.orders.s2_reservations() == [] and c.orders.s2_reservation("sa-b-1")["released_at"] == done
        await c.aclose()
    run(go())


# ---- Risk stop-ship (c) on 4b76a4b: only THIS read's fresh open snapshot proves a working stop

def test_risk_fixture_a_cache_only_working_stop_is_never_protected():
    """Risk's zero-write fixture, verbatim in substance: the fresh all-client open read is
    empty, the SDK cache holds a Filled parent and a PreSubmitted GTC stop for the one
    owned share. Before the fix this was PROTECTED; now UNKNOWN with the fixed reason."""
    from types import SimpleNamespace as NS

    from stock_agent.ibkr.client import IbkrClient

    contract = NS(conId=99)
    parent = NS(contract=contract, order=NS(orderId=10, clientId=4, permId=100, account="MOCK", orderRef="ref",
                                            action="BUY"),
                orderStatus=NS(status="Filled", filled=1))
    stop = NS(contract=contract, order=NS(orderId=11, clientId=4, permId=101, account="MOCK", orderRef="ref-sl",
                                          action="SELL", orderType="STP", parentId=10, totalQuantity=1, transmit=True,
                                          tif="GTC", outsideRth=False),
              orderStatus=NS(status="PreSubmitted", filled=0, remaining=1, whyHeld="trigger"))

    from stock_agent.ibkr.client import _OpenRows

    def fake(opens):
        async def _opens():          # the raw wire copies of the rows as delivered in this read
            return _OpenRows(opens, gen=1, wire=tuple(bracket.raw_open_row(t.order.orderId, t.contract, t.order,
                                                                           t.orderStatus, seq=i + 1, gen=1)
                                                      for i, t in enumerate(opens)))

        async def positions():
            return [NS(account="MOCK", contract=contract, position=1, avgCost=10)]
        rx = {(4, 11): {"status": "PreSubmitted", "remaining": 1, "perm": 101, "parent_id": 10,
                        "why_held": "trigger", "gen": 1}}         # the stop's orderStatus, received on gen 1
        return NS(account="MOCK", _refresh_open=_opens, _positions=positions, ib=NS(trades=lambda: [parent, stop]),
                  session=NS(connection_generation=1), _status_rx_now=lambda: rx)

    group = bracket.BracketGroup("ref", "MOCK", 99, Decimal(1), 10, 0, 11, Decimal(9), Decimal(0), stop_transmit=True)

    def prot(rows, own):
        return bracket.protection(group, rows, own, account="MOCK", client_id=4, parent_proof=None,
                                  fresh_open=rows.fresh_open, cached=rows.cached, wire=rows.wire,
                                  status_rx=rows.status_rx)
    rows, pos = run(IbkrClient._bracket_read(fake([])))
    assert prot(rows, pos[99]) == (Protection.UNKNOWN, "the stop is not in the fresh open-order read")
    # the old call (no fresh snapshot given) was PROTECTED: the gap Risk reproduced
    assert bracket.protection(group, rows, pos[99], account="MOCK", client_id=4,
                              parent_proof=None)[0] == Protection.PROTECTED
    rows, pos = run(IbkrClient._bracket_read(fake([stop])))     # listed fresh: the same record
    assert prot(rows, pos[99]) == (Protection.PROTECTED, "one working GTC stop for exactly the position, no other SELL")


def test_a_cache_only_working_stop_latches_pages_and_the_entry_gate_refuses(tmp_path, monkeypatch, s2):
    """On the client: the parent filled (actual status received), the stop working in the
    SDK cache but absent from the fresh all-client open read -> UNKNOWN, latched and paged,
    the next entry refused, and nothing sent or cancelled (never a replacement)."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        _fill_parent(ib, c)
        p, _why, latched = await c.bracket_check("SPYX")
        assert p == Protection.PROTECTED and not latched               # the normal first-fill path
        stop = _leg(ib, "-sl")
        real = ib._listed
        ib._listed = lambda: [t for t in real() if t is not stop]     # the fresh read no longer lists it
        n, cancelled = len(ib.placed), list(ib.cancelled)
        seen = []
        orig = c.session._say
        c.session._say = lambda lvl, title, body, key: (seen.append((lvl, title, body)), orig(lvl, title, body, key))
        p, why, latched = await c.bracket_check("SPYX")
        assert p == Protection.UNKNOWN and latched and "the stop is not in the fresh open-order read" in why
        assert "bracket_unprotected" in c.session.entry_blocks
        assert any(lvl == "critical" and title == "IBKR bracket check" for lvl, title, _b in seen)
        c.session.entry_blocks.pop("bracket_unprotected")              # the gate itself, not the latch
        c.skip += 120                                                  # past the post-fill settle window
        await c.get_account()                                          # a current permit for the gate
        with pytest.raises(BrokerError, match=r"the SPYX bracket is unknown \(the stop is not in the fresh open-order read\)"):
            await c._stage2_entry_gate("QQQX", 1000 + sum(map(ord, "QQQX")), qty=1)
        assert len(ib.placed) == n and ib.cancelled == cancelled         # no replacement, no cancel
        ib._listed = real                                              # listed again: protected again
        assert (await c._group_protection(c.bracket_group("SPYX")))[0] == Protection.PROTECTED
        await c.aclose()
    run(go())


def test_a_cached_copy_disagreeing_with_the_fresh_stop_row_is_unknown(tmp_path, monkeypatch, s2):
    """The fresh read lists the exact stop, but the SDK cache holds another record of it
    (same client, id and permId) with a different status: not proven working."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        _fill_parent(ib, c)
        stop = _leg(ib, "-sl")
        stale = _t_clone(stop, stop.order.permId)
        stale.orderStatus.status = "Cancelled"
        real = ib._listed
        ib._listed = lambda: [stale if t is stop else t for t in real()]
        ib.status_on_listing = False          # no status callback re-syncs the cache to the row
        ib._trades[ib._trades.index(stop)] = stop                      # the cache keeps the callback record
        stop.orderStatus.status = "PreSubmitted"
        stale.orderStatus.status = "Submitted"                         # fresh row: Submitted; cache: PreSubmitted
        p, why = await c._group_protection(c.bracket_group("SPYX"))
        assert (p, why) == (Protection.UNKNOWN, "the stop's cached record disagrees with the fresh open-order read")
        await c.aclose()
    run(go())


def test_a_flat_working_parent_with_a_cache_only_stop_is_not_pending(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        ib.status(_leg(ib, ""), "Submitted")
        assert (await c._group_protection(c.bracket_group("SPYX")))[0] == Protection.PENDING
        stop = _leg(ib, "-sl")
        real = ib._listed
        ib._listed = lambda: [t for t in real() if t is not stop]
        assert await c._group_protection(c.bracket_group("SPYX")) == (
            Protection.UNKNOWN, "the stop is not in the fresh open-order read")
        await c.aclose()
    run(go())


# --- Risk stop-ship (c), second part: the raw wire row and this connection's orderStatus ---

def _sdk_taps():
    """The client's two raw taps installed on a real ib_async 2.1.0 wrapper (no network):
    the same methods the client installs, on a minimal holder of their state."""
    ib_async = pytest.importorskip("ib_async")
    from stock_agent.ibkr.client import IbkrClient

    ib = ib_async.IB()
    me = SimpleNamespace(session=SimpleNamespace(connection_generation=1), _raw={}, _raw_stop={}, _raw_epoch=0,
                         _inv_epoch=0, _raw_open_log=[], _raw_open_seq=0, _latch=lambda **k: None)
    IbkrClient._install_raw_status(me, ib.wrapper)
    IbkrClient._install_raw_open(me, ib.wrapper)
    return ib_async, ib, me


def _sdk_read(ib, me, opens):
    """One reqAllOpenOrders reply on the real wrapper: the SDK rows and the raw rows."""
    w, seq0 = ib.wrapper, me._raw_open_seq
    w._results["openOrders"] = []
    for args in opens:
        w.openOrder(*args)
    fresh = w._results.pop("openOrders")
    return fresh, tuple(dict(r) for r in me._raw_open_log if r["seq"] > seq0)


def _sdk_group():
    return bracket.BracketGroup("ref", "MOCK", 99, Decimal(1), 10, 0, 11, Decimal(9), Decimal(0), stop_transmit=True)


def _sdk_setup(with_status=True):
    ib_async, ib, me = _sdk_taps()
    from ib_async import Contract, Order, OrderState
    w = ib.wrapper
    c = Contract(conId=99, secType="STK", symbol="MOCK")
    po = Order(orderId=10, clientId=4, permId=100, account="MOCK", orderRef="ref", action="BUY", orderType="LMT",
               totalQuantity=1, transmit=False)
    o = Order(orderId=11, clientId=4, permId=101, account="MOCK", orderRef="ref-sl", action="SELL", orderType="STP",
              parentId=10, totalQuantity=1, transmit=True, tif="GTC")
    w.openOrder(10, c, po, OrderState(status="PreSubmitted"))
    w.orderStatus(10, "Filled", 1, 0, 50.0, 100, 0, 50.0, 4, "")
    w.openOrder(11, c, o, OrderState(status="PreSubmitted"))
    if with_status:
        w.orderStatus(11, "PreSubmitted", 0, 1, 0, 101, 10, 0, 4, "trigger")
    parent = next(t for t in w.trades.values() if t.order.orderId == 10)
    return OrderState, c, o, parent, ib, me


def _sdk_prot(parent, fresh, wire, me):
    return bracket.protection(_sdk_group(), [parent, *fresh], 1, account="MOCK", client_id=4, parent_proof=None,
                              fresh_open=fresh, cached=(), wire=wire, status_rx=me._raw_stop)


def test_risk_fixture_b_a_wire_inactive_stop_folded_onto_the_cached_trade_is_unknown():
    """Risk's second fixture on the real pinned ib_async wrapper: a fresh openOrder for the
    stop carries OrderState(status='Inactive') with no new orderStatus; the SDK folds it
    onto the cached PreSubmitted Trade (so fresh membership proves nothing). 0b10e56 alone
    returned PROTECTED; the raw wire row now makes it UNKNOWN."""
    OrderState, c, o, parent, ib, me = _sdk_setup()
    cached = next(t for t in ib.wrapper.trades.values() if t.order.orderId == 11)
    fresh, wire = _sdk_read(ib, me, [(11, c, o, OrderState(status="Inactive"))])
    assert fresh[0] is cached and fresh[0].orderStatus.status == "PreSubmitted"       # the SDK fold
    assert [r["status"] for r in wire] == ["Inactive"]                                 # the raw copy
    healthy = ({**wire[0], "status": "PreSubmitted"},)          # only the wire status differs
    assert _sdk_prot(parent, fresh, healthy, me)[0] == Protection.PROTECTED              # the 0b10e56 gap
    assert _sdk_prot(parent, fresh, wire, me) == (Protection.UNKNOWN, "the stop's raw open-order status is not working")


def test_a_healthy_repeat_open_row_without_a_new_status_stays_protected_on_the_real_wrapper():
    """Not a false latch: a repeated raw PreSubmitted row with no new orderStatus is
    corroborated by the earlier status received on this connection, read after read."""
    OrderState, c, o, parent, ib, me = _sdk_setup()
    for _ in range(3):
        fresh, wire = _sdk_read(ib, me, [(11, c, o, OrderState(status="PreSubmitted"))])
        assert _sdk_prot(parent, fresh, wire, me) == (
            Protection.PROTECTED, "one working GTC stop for exactly the position, no other SELL")


def test_a_raw_working_row_without_any_status_on_this_connection_is_unknown():
    OrderState, c, o, parent, ib, me = _sdk_setup(with_status=False)
    fresh, wire = _sdk_read(ib, me, [(11, c, o, OrderState(status="PreSubmitted"))])
    fresh[0].orderStatus.whyHeld, fresh[0].orderStatus.remaining = "trigger", 1
    assert _sdk_prot(parent, fresh, wire, me) == (
        Protection.UNKNOWN, "no orderStatus for the stop was received on this connection")
    # a status from an earlier connection is not this connection's
    ib.wrapper.orderStatus(11, "PreSubmitted", 0, 1, 0, 101, 10, 0, 4, "trigger")
    me.session.connection_generation = 2
    fresh, wire = _sdk_read(ib, me, [(11, c, o, OrderState(status="PreSubmitted"))])
    rx = {k: v for k, v in me._raw_stop.items() if v["gen"] == 2}
    assert bracket.protection(_sdk_group(), [parent, *fresh], 1, account="MOCK", client_id=4, parent_proof=None,
                              fresh_open=fresh, cached=(), wire=wire, status_rx=rx) == (
        Protection.UNKNOWN, "no orderStatus for the stop was received on this connection")


def test_raw_rows_are_kept_per_call_conflicts_and_shape_drift_are_unknown():
    """Multiplicity is kept: two raw rows for the stop in one read that disagree (status,
    or a zero-id peer with its permId) are never collapsed; each protective field of the
    raw row, OCA type included, must equal the record read; the received status must agree."""
    from dataclasses import replace as dc_replace
    OrderState, c, o, parent, ib, me = _sdk_setup()
    fresh, wire = _sdk_read(ib, me, [(11, c, o, OrderState(status="PreSubmitted")),
                                     (11, c, o, OrderState(status="Inactive"))])
    assert len(wire) == 2 and len(fresh) == 2 and fresh[0] is fresh[1]                 # the SDK aliases them
    assert _sdk_prot(parent, fresh[:1], wire, me) == (
        Protection.UNKNOWN, "the stop's raw open-order rows conflict within this read")
    peer = dc_replace(o, orderId=0, clientId=0)
    fresh, wire = _sdk_read(ib, me, [(11, c, o, OrderState(status="PreSubmitted")),
                                     (0, c, peer, OrderState(status="PreSubmitted"))])
    assert _sdk_prot(parent, fresh[:1], wire, me) == (
        Protection.UNKNOWN, "the stop's raw open-order rows conflict within this read")
    fresh, wire = _sdk_read(ib, me, [(11, c, o, OrderState(status="PreSubmitted"))])
    assert _sdk_prot(parent, fresh, wire, me)[0] == Protection.PROTECTED
    for key, value in (("outside_rth", True), ("outside_rth", None), ("aux", 1.5), ("tif", "DAY"), ("qty", 2),
                       ("account", "OTHER"), ("parent_id", 9), ("con_id", 98), ("ref", "ref-tp"), ("type", "LMT"),
                       ("action", "BUY"), ("perm", 102), ("client_id", 5)):
        drift = ({**wire[0], key: value},)       # the raw row drifts from the record read (the SDK
        assert _sdk_prot(parent, fresh, drift, me)[0] == Protection.UNKNOWN, key   # folds only some fields)
    # 30 Dec (Risk ruling A): a broker-assigned OCA echo on the raw row is not drift from the
    # SDK record (ib_async never folds it onto a known Trade); a change from the pinned first
    # echo is UNKNOWN
    echo = ({**wire[0], "oca_type": 3, "oca_group": "g-synthetic"},)
    assert _sdk_prot(parent, fresh, echo, me)[0] == Protection.PROTECTED
    fresh, wire = _sdk_read(ib, me, [(11, c, o, OrderState(status="Submitted"))])
    ib.wrapper.trades[next(k for k, t in ib.wrapper.trades.items() if t.order.orderId == 11)].orderStatus.status = \
        "Submitted"                                     # the record and row agree; the received status does not
    assert _sdk_prot(parent, fresh, wire, me) == (
        Protection.UNKNOWN, "the stop's received orderStatus disagrees with the open-order read")
    assert _sdk_prot(parent, fresh, None, me) == (
        Protection.UNKNOWN, "the stop has no raw open-order proof from this read (connection changed or not captured)")


def test_on_the_fake_gateway_a_wire_inactive_stop_latches_pages_and_the_gate_refuses(tmp_path, monkeypatch, s2):
    """On the client: the parent filled (statuses received), then the Gateway lists the stop
    with a wire Inactive OrderState and sends no new status; the cached Trade still says
    working. UNKNOWN, latched, paged, the next entry refused; nothing sent or cancelled."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        _fill_parent(ib, c)
        stop = _leg(ib, "-sl")
        assert await c.bracket_protection("SPYX") == Protection.PROTECTED
        n, cancelled = len(ib.placed), list(ib.cancelled)
        ib.status_on_listing = False
        ib.wire_status[stop.order.orderId] = "Inactive"
        seen = []
        orig = c.session._say
        c.session._say = lambda lvl, title, body, key: (seen.append((lvl, title, body)), orig(lvl, title, body, key))
        p, why, latched = await c.bracket_check("SPYX")
        assert stop.orderStatus.status == "Submitted"                  # the cache still says working
        assert p == Protection.UNKNOWN and latched and "the stop's raw open-order status is not working" in why
        assert "bracket_unprotected" in c.session.entry_blocks
        assert any(lvl == "critical" and title == "IBKR bracket check" for lvl, title, _b in seen)
        c.session.entry_blocks.pop("bracket_unprotected")
        c.skip += 120
        await c.get_account()
        with pytest.raises(BrokerError, match=r"the SPYX bracket is unknown \(the stop's raw open-order status"):
            await c._stage2_entry_gate("QQQX", 1000 + sum(map(ord, "QQQX")), qty=1)
        assert len(ib.placed) == n and ib.cancelled == cancelled
        await c.aclose()
    run(go())


def test_on_the_fake_gateway_the_normal_first_fill_stays_protected_read_after_read(tmp_path, monkeypatch, s2):
    """Not a false latch on the first real trade: send, parent fill, stop activated by real
    status callbacks; repeated reads stay PROTECTED whether or not the Gateway follows each
    open row with a fresh orderStatus. PENDING before the fill needs the same proof."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        ib.status(_leg(ib, ""), "Submitted")
        assert (await c._group_protection(c.bracket_group("SPYX")))[0] == Protection.PENDING
        ib.wire_status[_leg(ib, "-sl").order.orderId] = "Inactive"
        assert (await c._group_protection(c.bracket_group("SPYX"))) == (
            Protection.UNKNOWN, "the stop's raw open-order status is not working")
        ib.wire_status.clear()
        _fill_parent(ib, c)
        for on in (True, False, False):
            ib.status_on_listing = on
            p, why, latched = await c.bracket_check("SPYX")
            assert p == Protection.PROTECTED and not latched, why
        assert "bracket_unprotected" not in c.session.entry_blocks
        await c.aclose()
    run(go())


def test_after_a_reconnect_the_stop_needs_a_status_from_the_new_connection(tmp_path, monkeypatch, s2):
    """The reconnect caller is not exempt: with no orderStatus on the new connection the
    stop is UNKNOWN; once the Gateway sends one (as it does with its open-order reply) it
    is PROTECTED again."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        _fill_parent(ib, c)
        assert await c.bracket_protection("SPYX") == Protection.PROTECTED
        ib.disconnect()
        ib.status_on_listing = False
        await c.connect()
        p, why, latched = await c.bracket_check("SPYX")
        assert p == Protection.UNKNOWN and latched and "no orderStatus for the stop was received" in why
        c.session.entry_blocks.pop("bracket_unprotected", None)
        ib.status_on_listing = True
        p, why, latched = await c.bracket_check("SPYX")
        assert p == Protection.PROTECTED and not latched, why
        await c.aclose()
    run(go())


# --- Lead (28 Dec, availability): an UNKNOWN check is confirmed by fresh re-reads ---

def _durable_freezes(c):
    from stock_agent.ibkr import write_interlock as wil
    path = wil.freeze_path(c.orders)
    return wil.read_freezes(path) if path is not None else {}


def _watch(c):
    """Count the client's complete bracket reads and its pages (real reads, real check)."""
    reads, pages = [], []
    real_read, real_say = c._bracket_read, c.session._say

    async def read(*a, **k):
        reads.append(c.session.connection_generation)
        for hook in list(_watch.hooks.get(id(c), ())):
            await hook(len(reads))
        return await real_read(*a, **k)
    c._bracket_read = read
    c.session._say = lambda lvl, title, body, key: (pages.append((lvl, title, key)), real_say(lvl, title, body, key))
    return reads, pages


_watch.hooks = {}


def _hook(c, fn):
    _watch.hooks.setdefault(id(c), []).append(fn)


def _bracket_pages(pages):
    return [p for p in pages if p[1] == "IBKR bracket check"]


def test_a_transient_disagreement_clears_on_the_next_fresh_read_without_a_freeze(tmp_path, monkeypatch, s2, caplog):
    """The stop moved PreSubmitted -> Submitted between the reply's open row and the status
    copy (the row still says PreSubmitted, the received status Submitted): UNKNOWN on that
    read; the next complete read agrees -> PROTECTED, no durable freeze, no page, entries
    allowed again, a WARNING with the fixed reason."""
    import logging

    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        _fill_parent(ib, c)
        stop = _leg(ib, "-sl")
        ib.status_on_listing = False
        reads, pages = _watch(c)

        async def race(n):
            if n == 1:
                ib.wire_status[stop.order.orderId] = "PreSubmitted"      # the row sent before the change
            else:
                ib.wire_status.clear()
        _hook(c, race)
        with caplog.at_level(logging.WARNING, logger="stock_agent.ibkr.client"):
            p, why, latched = await c.bracket_check("SPYX")
        assert p == Protection.PROTECTED and not latched, why
        assert len(reads) == 2 and _bracket_pages(pages) == []
        assert "bracket_unprotected" not in c.session.entry_blocks and "bracket_unprotected" not in _durable_freezes(c)
        assert not [k for k in c.session.entry_blocks if k.startswith("bracket_confirm")]
        assert any("transient unknown cleared on a fresh re-read" in r.getMessage()
                   and "the stop's received orderStatus disagrees with the open-order read" in r.getMessage()
                   for r in caplog.records if r.levelno == logging.WARNING)
        await c.aclose()
    run(go())


def test_a_persistent_wire_inactive_stop_freezes_and_pages_once_after_three_reads(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        _fill_parent(ib, c)
        ib.status_on_listing = False
        ib.wire_status[_leg(ib, "-sl").order.orderId] = "Inactive"
        n, cancelled = len(ib.placed), list(ib.cancelled)
        reads, pages = _watch(c)
        p, why, latched = await c.bracket_check("SPYX")
        assert p == Protection.UNKNOWN and latched and "the stop's raw open-order status is not working" in why
        assert len(reads) == 3 and len(_bracket_pages(pages)) == 1
        assert "bracket_unprotected" in c.session.entry_blocks and "bracket_unprotected" in _durable_freezes(c)
        assert not [k for k in c.session.entry_blocks if k.startswith("bracket_confirm")]
        assert len(ib.placed) == n and ib.cancelled == cancelled          # nothing sent during the window
        await c.aclose()
    run(go())


def test_entries_are_refused_in_process_during_the_confirmation_window(tmp_path, monkeypatch, s2):
    from stock_agent.broker import BrokerError as BE

    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        _fill_parent(ib, c)
        stop = _leg(ib, "-sl")
        ib.status_on_listing = False
        reads, _pages = _watch(c)
        refused = []

        async def between(n):
            if n == 1:
                ib.wire_status[stop.order.orderId] = "PreSubmitted"
                return
            ib.wire_status.clear()
            with pytest.raises(BE, match="a bracket check is being confirmed"):   # an entry between reads
                c.session.require_write("submit")
            refused.append(n)
        _hook(c, between)
        p, _why, latched = await c.bracket_check("SPYX")
        assert p == Protection.PROTECTED and not latched and refused == [2]
        assert not [k for k in c.session.entry_blocks if k.startswith("bracket_confirm")]   # lifted on the clean read
        await c.aclose()
    run(go())


def test_unprotected_freezes_at_once_without_a_re_read(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        _fill_parent(ib, c)
        ib.status(_leg(ib, "-sl"), "Inactive")              # IBKR rejected the stop: wire and status agree
        reads, pages = _watch(c)
        p, _why, latched = await c.bracket_check("SPYX")
        assert p == Protection.UNPROTECTED and latched
        assert len(reads) == 1 and len(_bracket_pages(pages)) == 1 and "bracket_unprotected" in _durable_freezes(c)
        await c.aclose()
    run(go())


def test_a_connection_change_during_the_window_freezes(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        _fill_parent(ib, c)
        stop = _leg(ib, "-sl")
        ib.status_on_listing = False
        reads, pages = _watch(c)

        async def bump(n):
            if n == 1:
                ib.wire_status[stop.order.orderId] = "PreSubmitted"
            elif n == 2:
                ib.wire_status.clear()
                ib.status_on_listing = True          # the next read would agree on any connection
                gen = c.session.connection_generation
                c.session.connection_generation = gen + 1     # the connection changed mid-window
        _hook(c, bump)
        p, why, latched = await c.bracket_check("SPYX")
        assert p == Protection.UNKNOWN and latched and "the stop's received orderStatus disagrees" in why
        assert len(_bracket_pages(pages)) == 1 and "bracket_unprotected" in _durable_freezes(c)
        await c.aclose()
    run(go())


def test_an_owned_group_never_recovers_to_pending_or_closed_in_the_window(tmp_path, monkeypatch, s2):
    """Risk: no regression of positive evidence. A first read with shares owned that is
    UNKNOWN does not clear on a PENDING or CLOSED re-read (conservatively kept UNKNOWN)."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        _fill_parent(ib, c)
        reads, pages = _watch(c)
        real = c._group_protection
        seq = iter([(Protection.UNKNOWN, "the stop's received orderStatus disagrees with the open-order read"),
                    (Protection.PENDING, "parent working, nothing filled"),
                    (Protection.CLOSED, "nothing owned, no leg working, no open intent")])

        async def scripted(g, *, read=None, **k):
            await real(g, read=read, **k)                   # the real check still runs on each read
            return next(seq)
        c._group_protection = scripted
        p, _why, latched = await c.bracket_check("SPYX")
        assert p == Protection.UNKNOWN and latched and len(reads) == 3 and len(_bracket_pages(pages)) == 1
        assert c.orders.bracket_groups()                    # never closed on a re-read
        await c.aclose()
    run(go())


def test_the_confirmation_budget_is_two_reads_about_one_second_apart():
    from stock_agent.ibkr import client as cl
    from tests.ibkr_mini_fake import MiniIB
    from tests.test_ibkr_equity import PersistentStore
    assert (cl.BRACKET_CONFIRM_READS, cl.BRACKET_CONFIRM_S) == (2, 1.0)
    c = cl.IbkrClient(ib=MiniIB(), settings=cl.IbkrSettings(account="U0000001"), order_store=PersistentStore())
    assert c._bracket_confirm_s == 1.0            # production default (the test helpers set 0)


def _scripted(c, results):
    """The real check runs on every read; its verdicts are replaced in order (only to
    reach states the fake cannot stage in one step)."""
    real, seq = c._group_protection, iter(results)

    async def scripted(g, *, read=None, **k):
        await real(g, read=read, **k)
        return next(seq)
    c._group_protection = scripted


def test_a_flat_first_read_with_a_filled_parent_never_clears_on_a_pending_re_read(tmp_path, monkeypatch, s2):
    """Risk: positive fill evidence is pinned even while positions lag. The first read is
    flat but shows the parent Filled; later PENDING re-reads never clear the veto."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        ib.status(_leg(ib, ""), "Filled", filled=1)              # filled; the position not yet reported
        reads, pages = _watch(c)
        _scripted(c, [(Protection.UNKNOWN, "the stop's received orderStatus disagrees with the open-order read"),
                      (Protection.PENDING, "parent working, nothing filled"),
                      (Protection.PENDING, "parent working, nothing filled")])
        p, _why, latched = await c.bracket_check("SPYX")
        assert p == Protection.UNKNOWN and latched and len(reads) == 3 and len(_bracket_pages(pages)) == 1
        assert "bracket_unprotected" in _durable_freezes(c)
        await c.aclose()
    run(go())


def test_a_flat_unfilled_first_read_may_clear_on_a_pending_re_read(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        reads, pages = _watch(c)
        _scripted(c, [(Protection.UNKNOWN, "the stop's received orderStatus disagrees with the open-order read"),
                      (Protection.PENDING, "parent working, nothing filled")])
        p, _why, latched = await c.bracket_check("SPYX")
        assert p == Protection.PENDING and not latched and len(reads) == 2 and _bracket_pages(pages) == []
        await c.aclose()
    run(go())


def test_a_partial_fill_seen_only_on_a_confirmation_read_latches_and_sends_nothing(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        monkeypatch.setattr(c, "_bracket_admission", lambda *a: None)     # a synthetic 2-share bracket
        await _send(c, qty=2)
        n, cancelled = len(ib.placed), list(ib.cancelled)
        reads, pages = _watch(c)

        async def part(k):
            if k == 2:
                ib.status(_leg(ib, ""), "Submitted", filled=1)      # AON did not hold
        _hook(c, part)
        _scripted(c, [(Protection.UNKNOWN, "the stop's received orderStatus disagrees with the open-order read"),
                      (Protection.UNPROTECTED, "the stop has 2 remaining for 1 owned")])
        p, why, latched = await c.bracket_check("SPYX")
        assert p == Protection.UNPROTECTED and latched and len(reads) == 2
        assert "seen on a confirmation read, nothing sent" in why
        assert {"bracket_partial_parent", "bracket_unprotected"} <= set(_durable_freezes(c))
        assert len(ib.placed) == n and ib.cancelled == cancelled          # no cancel, no resize from there
        await c.aclose()
    run(go())


def test_a_partial_on_a_confirmation_read_ends_the_window_before_a_healthy_read(tmp_path, monkeypatch, s2):
    """Risk on 8ae1cbb: re-read 1 shows a fractional parent fill (the real check: UNKNOWN),
    re-read 2 would be healthy. The window ends at the partial: UNKNOWN, the partial latched
    and paged from that read, nothing sent, and no third read."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        await _send(c)
        stop = _leg(ib, "-sl")
        n, cancelled = len(ib.placed), list(ib.cancelled)
        ib.status_on_listing = False
        reads, pages = _watch(c)

        async def steps(k):
            if k == 1:
                ib.wire_status[stop.order.orderId] = "Inactive"          # the first read: UNKNOWN, flat
            elif k == 2:
                ib.wire_status.clear()
                ib.status(_leg(ib, ""), "Submitted", filled=0.5)          # a verified fraction of the one share
            else:                                                         # would be full and protected
                _fill_parent(ib, c)
                ib.status_on_listing = True
        _hook(c, steps)
        p, why, latched = await c.bracket_check("SPYX")
        assert len(reads) == 2                                            # never reached the healthy read
        assert p == Protection.UNKNOWN and latched and "seen on a confirmation read, nothing sent" in why
        assert {"bracket_partial_parent", "bracket_unprotected"} <= set(_durable_freezes(c))
        assert len(_bracket_pages(pages)) == 2                            # the partial and the unknown, once each
        assert len(ib.placed) == n and ib.cancelled == cancelled
        assert not [k for k in c.session.entry_blocks if k.startswith("bracket_confirm")]
        await c.aclose()
    run(go())
