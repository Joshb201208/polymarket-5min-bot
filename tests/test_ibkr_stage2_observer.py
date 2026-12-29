"""Synthetic verification only. No live socket, server, credentials or releases."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
import json
import hashlib
import importlib.util
import logging
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from stock_agent.ibkr import bracket, stage2_observer as obs
from tests.fakes.ibkr import FakeIbkr
from tests.test_ibkr_first_contact import ACCT, _build
from tests.test_stage2_pause import _stage2, operator  # noqa: F401 - shared pytest fixture


UNSET_DOUBLE = sys.float_info.max


@pytest.fixture
def observer_sdk_symbols(monkeypatch):
    """Only provide constants for fake-gateway paths when the SDK is absent."""
    if importlib.util.find_spec("ib_async") is None:
        class StartupFetch(int):
            ACCOUNT_UPDATES = 8

        monkeypatch.setitem(sys.modules, "ib_async.ib", SimpleNamespace(StartupFetch=StartupFetch))
        monkeypatch.setitem(sys.modules, "ib_async.util", SimpleNamespace(UNSET_DOUBLE=UNSET_DOUBLE))


def test_unset_double_matches_real_sdk():
    assert UNSET_DOUBLE == pytest.importorskip("ib_async.util").UNSET_DOUBLE


@pytest.fixture(autouse=True)
def _restore_logging_disable_level():
    previous = logging.root.manager.disable
    try:
        yield
    finally:
        logging.disable(previous)


AT = datetime(2027, 1, 4, 16, tzinfo=timezone.utc)
SCOPE = obs.Scope(Path("/test-epoch"), "1" * 40, "2" * 64, ACCT, 17, "margin_no_borrow")
GROUP = bracket.BracketGroup("entry", "XYZ", 100, D(1), 123456, 0, 123458, D(90), D(0))
PARENT = obs.Order(0, 0, 301, 100, "entry", "BUY", "LMT", 0, "", 0, "DAY", D(1), D(1), D(0),
                   "Filled", D(100), D(0))
STOP = obs.Order(17, 123458, 303, 100, "entry-sl", "SELL", "STP", 123456, "", 0, "GTC",
                 D(1), D(0), D(1), "PreSubmitted", D(0), D(90))
TARGET = replace(STOP, id=123457, perm=302, ref="entry-tp", kind="LMT", group="private-group", oca_type=2,
                 limit=D(120), stop=D(0), status="Submitted")
BOOK = obs.Book(AT, D(900), (obs.Position(100, D(1)),), (STOP,), (PARENT,),
                (obs.Execution("execution-id", 301, 100, "BOT", D(1)),))
LEDGER = obs.Ledger(((GROUP, (301, 0, 303)),),
                    ((PARENT.ref, 17, 123456, 301), (STOP.ref, 17, 123458, 303)),
                    tuple((o.ref, 17, 100, o.action.lower()) for o in (PARENT, STOP)),
                    (PARENT.ref, STOP.ref), ("entry", "450"),
                    (("entry", 100, "1", "450", 1, "Filled", "1", "105", "settled"),), False, True, D(500),
                    transmitted_stops=frozenset({GROUP.ref}), pdt_uncovered=())
FLAT = obs.Book(AT, D(900), (), (), (), ())
EMPTY = obs.Ledger((), (), (), (), None, (), True, True, D(500), pdt_uncovered=())
WRITER = {"boot_id": "12345678-4321-1234-4321-123456789abc", "pid": 85451, "start": 65432}
GATE_OWNER = {"state": "running", "owner": WRITER, "nonce": "private-nonce", "epoch_id": "epoch-id"}
GATE_STATE = {"schema": 1, "seq": 91, "updated_at": AT.isoformat(), "event": "reconciled", "writer": WRITER,
              "heartbeat_at": AT.isoformat(),
              "nonce": GATE_OWNER["nonce"], "epoch_id": GATE_OWNER["epoch_id"], "generation": 4,
              "reconciled_generation": 4, "connected": True, "upstream_lost": False, "freeze_class": "none"}
GATE_HISTORY = {"last_seq": 91, "events": [{"seq": 91, "at": AT.isoformat(), "generation": 4,
                                          "event": "reconciled", "class": "none"}]}


def _empty_gateway(gw):
    ib = FakeIbkr(gw)
    # These flat-only tests emit no order callbacks; supply the SDK callback surface.
    for callback in ("openOrder", "orderStatus", "completedOrder"):
        setattr(ib.wrapper, callback, lambda *_: pytest.fail("flat scenario must not emit orders"))
    return ib


def _real_profile(tmp_path, monkeypatch, settled="9500.00"):
    """The real Gateway's account profile (Security blocker 1): an IBSG summary with no
    SettledCash row and its $LEDGER- rows labelled "All"; SettledCash is never forced."""
    clock, gw = _build(tmp_path, monkeypatch)
    gw.behaviour.summary_ledger_all = True
    gw.behaviour.trading_type = "STKNOPT"
    gw.behaviour.settled_cash_by_date = f"{clock.now_et():%Y%m%d}:{settled}" if settled else None
    assert gw.behaviour.settled_cash_reported is None and gw.behaviour.entity == "IBSG"
    return clock, gw


def test_real_fake_gateway_readonly_cash_and_distinct_client(tmp_path, monkeypatch, observer_sdk_symbols):
    clock, gw = _real_profile(tmp_path, monkeypatch)
    ib = _empty_gateway(gw)
    real, seen = ib.accountSummaryAsync, []

    async def summary(account=""):
        seen.extend(await real(account))
        return list(seen)
    ib.accountSummaryAsync = summary
    book = asyncio.run(obs.collect(ib, SCOPE, 61, now=clock.now))
    assert seen and not any(r.tag == "SettledCash" for r in seen)                 # the real profile
    assert {r.account for r in seen if r.tag.startswith("$LEDGER-")} == {"All"}
    assert ib.readonly and not ib.isConnected()
    assert not gw.orders and not gw.what_if_requests
    # min($LEDGER-CashBalance USD 10000, settled USD 9500) from the request-scoped Multi
    assert book.settled_cash == D("9500.00") and book.open_orders == book.executions == book.completed == ()
    (req, account, model, ledger_nlv), = ib.client.multi_requests
    assert (account, model, ledger_nlv) == (ACCT, "", False) and ib.client.multi_cancels == [req]


def test_pre_release_cash_is_the_wallet_when_settled_is_higher(tmp_path, monkeypatch, observer_sdk_symbols):
    clock, gw = _real_profile(tmp_path, monkeypatch, settled="12000.00")
    book = asyncio.run(obs.collect(_empty_gateway(gw), SCOPE, 61, now=clock.now))
    assert book.settled_cash == D("10000.00")


@pytest.mark.parametrize("fault, match", [
    ("no_end", "did not end"),
    ("foreign", "incomplete, foreign or conflicting"),
    ("shape", "settled USD cash not proven"),
    ("missing", "settled USD cash not proven"),
    ("negative", "proven negative USD cash"),
])
def test_pre_release_cash_refuses_without_a_clean_spend_proof(tmp_path, monkeypatch, observer_sdk_symbols,
                                                             fault, match):
    clock, gw = _real_profile(tmp_path, monkeypatch, settled={"shape": "9500", "missing": None}.get(fault, "9500.00"))
    if fault == "no_end":
        gw.behaviour.multi_end = False
        real = obs.Settings
        monkeypatch.setattr(obs, "Settings", lambda **kw: real(**{**kw, "step_timeout": 0.3}))
    elif fault == "foreign":
        gw.behaviour.multi_foreign_account = "U0000002"
    elif fault == "negative":
        gw.cash["USD"] = -50.0
    ib = _empty_gateway(gw)
    with pytest.raises(obs.Hold, match=match):
        asyncio.run(obs.collect(ib, SCOPE, 61, now=clock.now))
    (req, *_), = ib.client.multi_requests
    assert ib.client.multi_cancels == [req] and not ib.isConnected()      # always cancelled
    assert "accountUpdateMulti" not in vars(ib.wrapper)                    # hooks removed


def _relabel(row, account):
    """The same account row under another account label. The SDK row is a
    named tuple; the SDK-free stand-in is a dataclass, so rebuild by field."""
    return type(row)(account, row.tag, row.value, row.currency, row.modelCode)


def test_a_summary_row_for_another_real_account_still_refuses(tmp_path, monkeypatch, observer_sdk_symbols):
    clock, gw = _real_profile(tmp_path, monkeypatch)
    ib = _empty_gateway(gw)
    real = ib.accountSummaryAsync

    async def summary(account=""):
        rows = await real(account)
        return rows + [_relabel(rows[0], "U0000002")]
    ib.accountSummaryAsync = summary
    with pytest.raises(obs.Hold, match="foreign account row"):
        asyncio.run(obs.collect(ib, SCOPE, 61, now=clock.now))
    assert ib.client.multi_requests == []


def test_an_all_label_on_a_non_ledger_summary_row_refuses(tmp_path, monkeypatch, observer_sdk_symbols):
    clock, gw = _real_profile(tmp_path, monkeypatch)
    ib = _empty_gateway(gw)
    real = ib.accountSummaryAsync

    async def summary(account=""):
        rows = await real(account)
        return [_relabel(r, "All") if r.tag == "NetLiquidation" else r for r in rows]
    ib.accountSummaryAsync = summary
    with pytest.raises(obs.Hold, match="foreign account row"):
        asyncio.run(obs.collect(ib, SCOPE, 61, now=clock.now))


@pytest.mark.parametrize("client", [0, 17, 90, 91])
def test_reserved_clients_never_connect(client):
    with pytest.raises(obs.Hold, match="distinct"):
        asyncio.run(obs.collect(object(), SCOPE, client))


def test_missing_settled_cash_does_not_fall_back_to_other_balances(tmp_path, monkeypatch, observer_sdk_symbols):
    """A summary SettledCash row (even forced) is never the cash: no settled schedule on the
    request-scoped Multi read = no cash, never the summary figure or another balance."""
    clock, gw = _real_profile(tmp_path, monkeypatch, settled=None)
    gw.behaviour.settled_cash_reported = True
    with pytest.raises(obs.Hold, match="settled USD cash not proven"):
        asyncio.run(obs.collect(_empty_gateway(gw), SCOPE, 61, now=clock.now))


@pytest.mark.parametrize("status_fill,order_fill", [(0, 1), (1, 0), (1, UNSET_DOUBLE), (UNSET_DOUBLE, 1)])
def test_completed_callback_reshaped_from_sdk_not_open_defaults(status_fill, order_fill, observer_sdk_symbols):
    order = SimpleNamespace(account=ACCT, orderId=0, clientId=0, permId=301, totalQuantity=1,
                            filledQuantity=order_fill, orderRef="entry", action="BUY", orderType="LMT", parentId=0,
                            ocaGroup="", ocaType=0, tif="DAY", lmtPrice=100, auxPrice=0)
    trade = SimpleNamespace(order=order, orderStatus=SimpleNamespace(status="Filled", filled=status_fill, remaining=0),
                            contract=SimpleNamespace(primaryExchange="", secType="STK", currency="USD", conId=100))
    assert obs._orders([trade], SCOPE, current=False) == (replace(PARENT, why_held=None, hold_carried=False),)


def test_missing_broker_remaining_is_not_replaced_with_total_qty(observer_sdk_symbols):
    order = SimpleNamespace(account=ACCT, clientId=17, orderId=123458, permId=303, totalQuantity=4)
    trade = SimpleNamespace(order=order, orderStatus=SimpleNamespace(status="Submitted", filled=0))
    with pytest.raises(obs.Hold, match="explicit remaining"):
        obs._orders([trade], SCOPE, current=True)


def test_fully_filled_first_entry_receipt_redacts_ids_and_never_claims_generation():
    facts, echoes = obs._evaluate("first-bracket", SCOPE, BOOK, LEDGER)
    receipt = obs._receipt("first-bracket", SCOPE, "run-20270104-first", BOOK, facts, echoes)
    assert not any(private in receipt for private in (ACCT, "123456", "private-group", "execution-id"))
    assert receipt.startswith("OBS3 ")
    row = json.loads(receipt[5:])
    assert row["facts"] == dict.fromkeys(("first_entry_reconciled", "child_echoes_read", "protection_correct",
                                         "credit_reservations_consistent"), True)
    assert "gateway_generation" not in row and row["gate_generation"] is None
    stop, = row["child_echoes"]
    assert set(stop) == {"role", "order_id_token", "parent_id_token", "remaining_quantity", "tif", "order_type"}
    assert stop["role"] == "stop" and stop["remaining_quantity"] == "1"
    assert stop["tif"] == "GTC" and stop["order_type"] == "STP"
    assert stop["parent_id_token"] != stop["order_id_token"]


@pytest.mark.parametrize("checkpoint", ["first-bracket", "night-drained"])
@pytest.mark.parametrize("change,reason", [
    ({"oca_type": 3}, "OCA echo"),
    ({"oca_type": None}, "OCA echo"),
    ({"group": " "}, "OCA echo"),
    ({"status": "Cancelled"}, "working GTC stop"),
    ({"status": "PendingCancel"}, "working GTC stop"),
    ({"tif": "DAY"}, "working GTC stop"),
    ({"kind": "LMT"}, "working GTC stop"),
    ({"why_held": "child,trigger"}, "activation or hold reason"),
    ({"why_held": "locate"}, "activation or hold reason"),
    ({"why_held": None}, "activation or hold reason"),
    ({"parent": 0}, "parent linkage"),
    ({"client": 55}, "identity"),
    ({"qty": D(2), "remaining": D(2)}, "quantity differs"),
    ({"remaining": D(0)}, "quantity differs"),
    ({"remaining": None}, "quantity differs"),
])
def test_no_pass_without_single_exact_working_gtc_stop(checkpoint, change, reason):
    with pytest.raises(obs.Hold, match=reason):
        obs._evaluate(checkpoint, SCOPE, replace(BOOK, open_orders=(replace(STOP, **change),)), replace(LEDGER, held=True))


def test_singleton_oca_echo_is_opaque_and_an_all_client_peer_blocks():
    stop = replace(STOP, group="private-group", oca_type=2, why_held="trigger")
    book = replace(BOOK, open_orders=(stop,))
    digest = "oca:" + hashlib.sha256(b"2|private-group").hexdigest()[:16]
    facts, echoes = obs._evaluate("first-bracket", SCOPE, book, replace(LEDGER, oca_seen=((GROUP.ref, digest),)))
    raw = obs._receipt("first-bracket", SCOPE, "run", book, facts, echoes)
    row, = json.loads(raw[5:])["child_echoes"]
    assert row["oca_type"] == 2 and row["oca_group_present"] and row["oca_group_len"] == len("private-group")
    assert len(row["oca_group_hmac16"]) == 16 and "private-group" not in raw
    peer = replace(stop, con=200, client=50, id=900, perm=999, action="BUY", status="PendingSubmit")
    with pytest.raises(obs.Hold, match="OCA echo or membership"):
        obs.prove_stop(replace(book, open_orders=(stop, peer)), GROUP, SCOPE, (301, 0, 303),
                       quantity=D(1), full_qty=True, sent_transmit=True)
    with pytest.raises(obs.Hold, match="OCA echo differs from durable"):
        obs._evaluate("first-bracket", SCOPE, book, replace(LEDGER, oca_seen=((GROUP.ref, "oca:none"),)))


def test_not_carried_parent_reason_equivalent_is_limited_to_first_bracket():
    complete = replace(PARENT, why_held=None, hold_carried=False)
    record = dict(perm=301, order_id=GROUP.parent_id, client_id=17, qty="1", con_id=100, side="BUY",
                  account_fp=obs.fingerprint(ACCT), gen=2, inc="c" * 16, at=AT.isoformat())
    book = replace(BOOK, completed=(complete,),
                   executions=(replace(BOOK.executions[0], client=17, order_id=GROUP.parent_id, ref=PARENT.ref),))
    ledger = replace(LEDGER, parent_fills=((GROUP.ref, record),))
    facts, stops = obs._evaluate("first-bracket", SCOPE, book, ledger)
    assert stops == (STOP,) and "parent_why_held_not_carried" in facts
    with pytest.raises(obs.Hold, match="durable received parent fill record"):
        obs._evaluate("first-bracket", SCOPE, book, LEDGER)
    with pytest.raises(obs.Hold, match="exactly attributed executions"):
        obs._evaluate("first-bracket", SCOPE, replace(book, executions=BOOK.executions), ledger)
    for bad in ({"malformed": True}, {**record, "account_fp": "a" * 12}, {**record, "client_id": 88},
                {**record, "order_id": 1}, {**record, "qty": "NaN"}, {**record, "side": "SELL"},
                {**record, "gen": True}, {**record, "inc": ""}, {**record, "at": "2027-01-05T16:00:00+00:00"}):
        with pytest.raises(obs.Hold, match="durable received parent fill record"):
            obs._evaluate("first-bracket", SCOPE, book, replace(ledger, parent_fills=((GROUP.ref, bad),)))
    with pytest.raises(obs.Hold, match="parent quantity, state, hold reason"):
        obs._evaluate("night-drained", SCOPE, book, replace(ledger, held=True))
    with pytest.raises(obs.Hold, match="terminal BUY status is not attributable"):
        obs._evaluate("first-bracket", SCOPE,
                      replace(book, completed=(replace(complete, status_identity=(99, GROUP.parent_id)),)), LEDGER)
    for reason in ("child", " ", None):
        with pytest.raises(obs.Hold, match="parent quantity, state, hold reason"):
            obs._evaluate("first-bracket", SCOPE, replace(book, completed=(
                replace(complete, hold_carried=True, why_held=reason, status_identity=(17, GROUP.parent_id)),)), ledger)


def test_fresh_working_echo_cannot_replace_durable_sent_transmit():
    with pytest.raises(obs.Hold, match="final-stop transmit provenance"):
        obs._evaluate("first-bracket", SCOPE, BOOK, replace(LEDGER, transmitted_stops=frozenset()))


@pytest.mark.parametrize("prefix", ["DU", "DF", "FA"])
def test_live_scope_refuses_non_live_u_pin_before_release_files(monkeypatch, tmp_path, prefix):
    path = tmp_path / "epoch"
    path.mkdir(mode=0o700)
    monkeypatch.setattr(obs, "ROOT", tmp_path)
    monkeypatch.setattr(obs, "EPOCH", path)
    monkeypatch.setattr(obs, "_private", lambda *_: pytest.fail("must reject non-U pin before reading release pins"))
    cfg = SimpleNamespace(DATA_DIR=path, BROKER="ibkr", IBKR_HOST="127.0.0.1", IBKR_PORT=4001, IBKR_CLIENT_ID=17,
                          IBKR_ENTRY_STAGE="2", IBKR_EXPECTED_REGIME="margin_no_borrow", MARGIN_ENABLED=False,
                          OPTIONS_ENABLED=False, OPTIONS_DESK_ENABLED=False, OPTIONS_MODE="off", MODE="LIVE",
                          IBKR_ALLOW_LIVE=True, IBKR_READ_ONLY=False, IBKR_ACCOUNT=f"{prefix}0000001")
    with pytest.raises(obs.Hold, match="pinned live account missing"):
        obs._scope(cfg)


def test_execution_dedup_never_swallows_conflicts_revision_or_correction():
    contract = SimpleNamespace(primaryExchange="", secType="STK", currency="USD", conId=100)
    fields = dict(acctNumber=ACCT, side="BOT", shares=1, execId="synthetic.slot.01.01", permId=301)
    row = SimpleNamespace(execution=SimpleNamespace(**fields), contract=contract)
    assert len(obs._executions([row, row], SCOPE)) == 1
    cases = [(dict(shares=2), "conflicting"), (dict(pendingPriceRevision=True), "revision"),
             (dict(execId="synthetic.slot.01.02"), "correction")]
    for patch, reason in cases:
        with pytest.raises(obs.Hold, match=reason):
            obs._executions([row, SimpleNamespace(execution=SimpleNamespace(**{**fields, **patch}), contract=contract)], SCOPE)


@pytest.mark.parametrize("error,previous", [(None, logging.NOTSET), (obs.Hold, logging.INFO),
                                             (RuntimeError, logging.CRITICAL + 1)])
def test_main_keeps_output_clean_and_restores_logging(monkeypatch, capsys, caplog, error, previous):
    from stock_agent import ibkr_operator

    def observe(*_args):
        assert logging.root.manager.disable == max(previous, logging.CRITICAL)
        logging.getLogger(__name__).critical("SDK diagnostic must not leak")
        if error is not None:
            raise error("checkpoint unavailable")
        return ["OBS3 {}"]

    monkeypatch.setattr(ibkr_operator, "_load_config", lambda: None)
    monkeypatch.setattr(obs, "_scope", lambda _: SCOPE)
    monkeypatch.setattr(obs, "_run_checkpoint", observe)
    logging.disable(previous)
    assert obs.main(["gateway"]) == int(error is not None)
    assert logging.root.manager.disable == previous
    out, err = capsys.readouterr()
    if error is None:
        assert out == "OBS3 {}\nSTAGE2 OBSERVER gateway PASS\n" and not err
    else:
        reason = "checkpoint unavailable" if error is obs.Hold else "required observation not verified"
        assert not out and err == f"STAGE2 OBSERVER gateway HOLD: {reason}\n"
    assert not caplog.records


def test_live_receipt_requires_zero_tp_placeholder_and_parent_id_agreement():
    with pytest.raises(obs.Hold, match="durable identity or position"):
        obs._evaluate("first-bracket", SCOPE, BOOK, replace(LEDGER, groups=((replace(GROUP, tp_price=D(120)),
                                                                            (301, 0, 303)),)))
    with pytest.raises(obs.Hold, match="identity map disagrees"):
        obs._evaluate("first-bracket", SCOPE, BOOK, replace(LEDGER, ids=((PARENT.ref, 17, 987654, PARENT.perm),
                                                                        LEDGER.ids[1])))


@pytest.mark.parametrize("checkpoint", ["first-bracket", "night-drained"])
@pytest.mark.parametrize("extra_sell", [replace(STOP, id=990, perm=991, ref="foreign-extra", client=51), TARGET])
def test_extra_working_sell_is_hold(checkpoint, extra_sell):
    with pytest.raises(obs.Hold):
        obs._evaluate(checkpoint, SCOPE, replace(BOOK, open_orders=(STOP, extra_sell)), replace(LEDGER, held=True))


def test_legacy_oca_pair_cli_returns_nonzero_hold_without_raw_ids(monkeypatch, capsys):
    from stock_agent import ibkr_operator

    book = replace(BOOK, open_orders=(TARGET, replace(STOP, group=TARGET.group, oca_type=TARGET.oca_type)))
    monkeypatch.setattr(ibkr_operator, "_load_config", lambda: None)
    monkeypatch.setattr(obs, "_scope", lambda _: SCOPE)
    monkeypatch.setattr(obs, "_run_checkpoint", lambda checkpoint, scope: obs._evaluate(checkpoint, scope, book, LEDGER))
    assert obs.main(["first-bracket"]) == 1
    out, err = capsys.readouterr()
    assert out == "" and "first-bracket HOLD" in err
    assert "private-group" not in err and ACCT not in err


def test_close1_observes_own_stop_remaining_after_partial_exit_and_never_uses_total_qty():
    stop = replace(STOP, qty=D(4), filled=D(1), remaining=D(3))
    parent = replace(PARENT, qty=D(4), filled=D(4))
    execution = obs.Execution("known-partial-exit", STOP.perm, STOP.con, "SLD", D(1))
    book = replace(BOOK, positions=(obs.Position(100, D(3)),), open_orders=(stop,),
                   completed=(parent,), executions=(replace(BOOK.executions[0], quantity=D(4)), execution))
    ledger = replace(LEDGER, held=True, groups=((replace(GROUP, qty=D(4)), (301, 0, 303)),),
                     reservations=(("entry", 100, "4", "450", 1, "Filled", "4", "405", "settled"),))
    facts, echoes = obs._evaluate("night-drained", SCOPE, book, ledger)
    row = json.loads(obs._receipt("night-drained", SCOPE, "approved-run", book, facts, echoes)[5:])
    assert "protection_overnight" in facts and row["child_echoes"][0]["remaining_quantity"] == "3"
    with pytest.raises(obs.Hold, match="not exactly one share"):
        obs._evaluate("first-bracket", SCOPE, book, ledger)


def test_unfilled_first_parent_never_passes():
    pending = replace(PARENT, client=17, id=GROUP.parent_id, status="Submitted", filled=D(0), remaining=D(1))
    book = replace(BOOK, positions=(), completed=(), executions=(), open_orders=(pending, STOP))
    for checkpoint in ("first-bracket", obs.FLAT_AFTER_FILL):
        with pytest.raises(obs.Hold, match="has not filled yet"):
            obs._evaluate(checkpoint, SCOPE, book, LEDGER)


def _flat_after_fill():
    # Real completedOrder does not decode parentId, but it does decode parentPermId.
    stop = replace(STOP, client=0, id=0, parent=0, parent_perm=PARENT.perm, status="Filled", filled=D(1),
                   remaining=D(0))
    book = replace(BOOK, positions=(), open_orders=(), completed=(PARENT, stop),
                   executions=(*BOOK.executions, obs.Execution("own-stop-execution", STOP.perm, STOP.con, "SLD", D(1))))
    ledger = replace(LEDGER, groups=(), closed_groups=((replace(GROUP, closed=True), (301, 0, 303)),))
    return book, ledger


def test_terminal_path_is_distinct_from_first_bracket_pass_and_no_trade(monkeypatch, capsys):
    from stock_agent import ibkr_operator

    book, ledger = _flat_after_fill()
    facts, echoes = obs._evaluate(obs.FLAT_AFTER_FILL, SCOPE, book, ledger)
    assert not echoes
    assert facts == {"first_entry_filled", "linked_stop_executed", "flat_after_fill", "no_working_orders",
                     "no_unresolved_handoff", "credit_reservations_consistent"}
    for checkpoint in ("first-bracket", "no-trade"):
        with pytest.raises(obs.Hold):
            obs._evaluate(checkpoint, SCOPE, book, replace(ledger, held=True))
    monkeypatch.setattr(ibkr_operator, "_load_config", lambda: None)
    monkeypatch.setattr(obs, "_scope", lambda _: SCOPE)
    monkeypatch.setattr(obs, "_run_checkpoint", lambda checkpoint, scope:
                        [obs._receipt(checkpoint, scope, "approved-run", book, facts, echoes)])
    assert obs.main([obs.FLAT_AFTER_FILL]) == 0
    out, err = capsys.readouterr()
    obs3, result = out.splitlines()
    assert not err and result == "STAGE2 OBSERVER first-entry-flat FLAT-AFTER-FILL"
    row = json.loads(obs3[5:])
    assert row["checkpoint"] == obs.FLAT_AFTER_FILL and row["child_echoes"] == []
    assert "protection_correct" not in row["facts"] and "child_echoes_read" not in row["facts"]


@pytest.mark.parametrize("case", ["missing execution", "foreign execution", "working order",
                                 "missing parent linkage", "wrong parent linkage", "cancelled parent",
                                 "unresolved handoff", "missing closed group"])
def test_unexplained_or_unreconciled_flat_is_hold(case):
    book, ledger = _flat_after_fill()
    parent, stop = book.completed
    if case == "missing execution":
        book = replace(book, executions=book.executions[:1])
    if case == "foreign execution":
        book = replace(book, executions=(book.executions[0], replace(book.executions[1], perm=800)))
    if case == "working order":
        book = replace(book, open_orders=(replace(STOP, ref="foreign-extra", id=458, client=18, perm=700),))
    if case == "missing parent linkage":
        book = replace(book, completed=(parent, replace(stop, parent_perm=0)))
    if case == "wrong parent linkage":
        book = replace(book, completed=(parent, replace(stop, parent_perm=100)))
    if case == "cancelled parent":
        book = replace(book, completed=(replace(parent, status="Cancelled"), stop))
    if case == "unresolved handoff":
        ledger = replace(ledger, handed=(*ledger.handed, "unresolved"))
    if case == "missing closed group":
        ledger = replace(ledger, closed_groups=())
    with pytest.raises(obs.Hold):
        obs._evaluate(obs.FLAT_AFTER_FILL, SCOPE, book, ledger)


def test_price_only_raised_stop_with_the_same_identity_is_independently_reconciled():
    raised = D(95)
    book = replace(BOOK, open_orders=(replace(STOP, stop=raised),))
    ledger = replace(LEDGER, held=True, groups=((replace(GROUP, stop_price=raised), (301, 0, 303)),),
                     handed=(*LEDGER.handed, STOP.ref))
    assert obs._evaluate("night-drained", SCOPE, book, ledger)[1][0].id == STOP.id
    with pytest.raises(obs.Hold, match="working GTC stop"):
        obs._evaluate("night-drained", SCOPE, BOOK, ledger)


def test_close1_does_not_accept_a_completed_legacy_limit_sell_when_flat():
    closed = replace(TARGET, filled=D(1), remaining=D(0), status="Filled")
    book = replace(BOOK, positions=(), open_orders=(), completed=(PARENT, closed),
                   executions=(*BOOK.executions, obs.Execution("legacy-exit", closed.perm, closed.con, "SLD", D(1))))
    ledger = replace(LEDGER, held=True, groups=(), ids=(LEDGER.ids[0], (closed.ref, 17, closed.id, closed.perm)),
                     sent=(LEDGER.sent[0], (closed.ref, 17, closed.con, "sell")), handed=(PARENT.ref, closed.ref))
    with pytest.raises(obs.Hold, match="completed SELL is outside"):
        obs._evaluate("night-drained", SCOPE, book, ledger)


@pytest.mark.parametrize("book,ledger", [
    (replace(BOOK, open_orders=BOOK.open_orders + (replace(STOP, perm=995, ref="foreign"),)), LEDGER),
    (replace(BOOK, positions=(obs.Position(100, D(3)),)), LEDGER),
    (replace(BOOK, executions=()), LEDGER),
    (BOOK, replace(LEDGER, loss_clear=False)),
    (BOOK, replace(LEDGER, reservations=())),
    (BOOK, replace(LEDGER, handed=("unrecorded",))),
])
def test_first_bracket_unproved_exposure_reservation_or_latch_holds(book, ledger):
    with pytest.raises(obs.Hold):
        obs._evaluate("first-bracket", SCOPE, book, ledger)


def test_paused_no_trade_and_night_drained_use_distinct_claims():
    assert "durable_hold" in obs._evaluate("paused", SCOPE, FLAT, EMPTY)[0]
    assert "no_entry_in_scope" in obs._evaluate("no-trade", SCOPE, FLAT, EMPTY)[0]
    assert "protection_overnight" in obs._evaluate("night-drained", SCOPE, BOOK, replace(LEDGER, held=True))[0]
    with pytest.raises(obs.Hold, match="durable HOLD"):
        obs._evaluate("night-drained", SCOPE, BOOK, LEDGER)
    with pytest.raises(obs.Hold, match="unused first-entry"):
        obs._evaluate("no-trade", SCOPE, FLAT, replace(EMPTY, handed=("last-socket-admission",)))


def test_pre_release_requires_actual_positive_settled_cash_and_current_reconcile():
    with pytest.raises(obs.Hold, match="positive USD SettledCash"):
        obs._evaluate("pre-release", SCOPE, replace(FLAT, settled_cash=None), EMPTY)
    with pytest.raises(obs.Hold, match="generation and reconciliation"):
        obs._evaluate("pre-release", SCOPE, FLAT, EMPTY)
    gate = obs._gate_proof(GATE_STATE, GATE_HISTORY, GATE_OWNER, AT)
    facts, echoes = obs._evaluate("pre-release", SCOPE, FLAT, replace(EMPTY, gate=gate))
    assert {"settled_cash_present", "credit_available", "loss_latch_clear"} <= facts
    receipt = obs._receipt("pre-release", SCOPE, "approved-run", FLAT, facts, echoes, gate)
    assert not any(raw in receipt for raw in (WRITER["boot_id"], str(WRITER["pid"]), GATE_OWNER["nonce"]))
    row = json.loads(receipt[5:])
    assert row["gate_generation"] == gate.token and "gateway_generation" not in row
    assert row["audit_ref"] == {"source_id": "stage2_gate_events", "first_seq": 91, "last_seq": 91,
                                "sha256": gate.event_sha}


@pytest.mark.parametrize("override", [
    {"schema": True}, {"nonce": "another"}, {"epoch_id": "another"}, {"generation": 5},
    {"reconciled_generation": None}, {"connected": False}, {"upstream_lost": True},
    {"freeze_class": "stream"}, {"freeze_class": "mismatch_hold"}, {"seq": 92}, {"event": "armed"},
    {"writer": {**WRITER, "start": WRITER["start"] + 1}}, {"updated_at": "2027-01-04T15:00:00+00:00"},
    {"heartbeat_at": None}, {"heartbeat_at": "2027-01-04T15:59:59+00:00"},
    {"heartbeat_at": "2027-01-04T16:00:01+00:00"},
])
def test_stale_mismatched_frozen_or_unreconciled_bot_gate_holds(override):
    with pytest.raises(obs.Hold):
        obs._gate_proof({**GATE_STATE, **override}, GATE_HISTORY, GATE_OWNER, AT)


def test_reconcile_event_tail_drift_holds_and_status_only_heartbeat_does_not_change_token():
    gate = obs._gate_proof(GATE_STATE, GATE_HISTORY, GATE_OWNER, AT)
    later = AT + timedelta(minutes=45)
    assert obs._gate_proof({**GATE_STATE, "heartbeat_at": later.isoformat()}, GATE_HISTORY, GATE_OWNER, later) == gate
    future = AT + timedelta(seconds=31)
    with pytest.raises(obs.Hold, match="fresh"):
        obs._gate_proof(GATE_STATE, GATE_HISTORY, GATE_OWNER, future)
    with pytest.raises(obs.Hold, match="event tail"):
        obs._gate_proof(GATE_STATE, {**GATE_HISTORY, "last_seq": 92}, GATE_OWNER, AT)
    broken = {**GATE_HISTORY, "events": [{**GATE_HISTORY["events"][0], "seq": 89}, *GATE_HISTORY["events"]]}
    with pytest.raises(obs.Hold, match="not contiguous"):
        obs._gate_proof(GATE_STATE, broken, GATE_OWNER, AT)
    other_owner = {**GATE_OWNER, "owner": {**WRITER, "start": 65433}}
    other_state = {**GATE_STATE, "writer": other_owner["owner"]}
    assert obs._gate_proof(other_state, GATE_HISTORY, other_owner, AT).token != gate.token


def test_unapproved_unit_and_later_tier_no_stdout_no_broker_or_store(monkeypatch, capsys):
    from stock_agent import ibkr_operator

    def forbidden(*_args):
        pytest.fail("unapproved CLI must not touch store or broker")

    monkeypatch.setattr(ibkr_operator, "_load_config", lambda: None)
    monkeypatch.setattr(obs, "_scope", lambda _: SCOPE)
    monkeypatch.setattr(obs, "_read_ledger", forbidden)
    monkeypatch.setenv("IBKR_STAGE2_OBSERVER_RUN_ID", "approved-run")
    assert obs.main(["paused"]) == obs.main(["warm-return"]) == obs.main(["attached-return"]) == 1
    out, err = capsys.readouterr()
    assert not out and "paused HOLD:" in err and "warm-return HOLD:" in err


def test_exact_transient_unit_scope_is_required_for_api_client_92(tmp_path, monkeypatch):
    cgroup = tmp_path / "cgroup"
    monkeypatch.setattr(obs, "SELF_CGROUP", cgroup)
    monkeypatch.setattr(obs.os, "geteuid", lambda: 0)
    monkeypatch.setattr(obs.os, "getegid", lambda: 0)
    monkeypatch.setattr(obs.os, "statvfs", lambda _: SimpleNamespace(f_flag=os.ST_RDONLY))
    monkeypatch.setenv("INVOCATION_ID", "a" * 32)
    monkeypatch.setenv("IBKR_STAGE2_OBSERVER_CLIENT_ID", "17")
    cgroup.write_text("0::/system.slice/ibkr-stage2-ops-123-observer-paused.service\n")
    assert obs._approved_client("paused", SCOPE) == 92
    with pytest.raises(obs.Hold, match="exact observer unit"):
        obs._approved_client("first-bracket", SCOPE)
    monkeypatch.setattr(obs.os, "statvfs", lambda _: SimpleNamespace(f_flag=0))
    with pytest.raises(obs.Hold, match="mounted read-only"):
        obs._approved_client("paused", SCOPE)


def test_warm_carry_reconciles_using_prior_reservation_and_fresh_children():
    next_day = datetime(2027, 1, 5, 6, tzinfo=timezone.utc)
    carry = replace(BOOK, at=next_day, completed=(), executions=())
    r = LEDGER.reservations[0][:-1] + (AT.isoformat(),)
    ledger = replace(LEDGER, held=True, reservations=(r,), interlock_state="clean")
    for checkpoint in ("warm-baseline", "warm-return", "night-current"):
        facts, echoes = obs._evaluate(checkpoint, SCOPE, carry, ledger)
        assert "broker_reconciled" in facts and echoes == (STOP,)
    singleton = replace(STOP, group="private-group", oca_type=2)
    digest = "oca:" + hashlib.sha256(b"2|private-group").hexdigest()[:16]
    assert obs._evaluate("warm-return", SCOPE, replace(carry, open_orders=(singleton,)),
                         replace(ledger, oca_seen=((GROUP.ref, digest),)))[1] == (singleton,)
    for bad_orders in ((STOP, TARGET), (replace(STOP, oca_type=2),), (replace(STOP, why_held="child"),)):
        with pytest.raises(obs.Hold):
            obs._evaluate("warm-return", SCOPE, replace(carry, open_orders=bad_orders), ledger)
    with pytest.raises(obs.Hold, match="running durable interlock"):
        obs._evaluate("night-stock-paused", SCOPE, carry, ledger)
    ledger = replace(ledger, interlock_state="running")
    assert "durable_hold" in obs._evaluate("night-stock-paused", SCOPE, carry, ledger)[0]
    with pytest.raises(obs.Hold, match="no audited discharge"):
        obs._evaluate("night-release-ready", SCOPE, carry, ledger)
    ledger = replace(ledger, first_confirmed=True)
    with pytest.raises(obs.Hold, match="generation and reconciliation"):
        obs._evaluate("night-release-ready", SCOPE, carry, ledger)
    with pytest.raises(obs.Hold, match="SettledCash"):
        obs._evaluate("night-release-now", SCOPE, replace(carry, settled_cash=None), ledger)
    gate = obs._gate_proof(GATE_STATE, GATE_HISTORY, GATE_OWNER, AT)
    facts, _ = obs._evaluate("night-release-now", SCOPE, carry, replace(ledger, gate=gate))
    assert {"credit_available", "settled_cash_present", "loss_latch_clear"} <= facts
    with pytest.raises(obs.Hold, match="prior-session durable full fill"):
        obs._evaluate("warm-baseline", SCOPE, carry, replace(ledger, reservations=(r[:-1] + (next_day.isoformat(),),)))


def test_night2_flat_carried_credit_and_unexpected_broker_change():
    assert "broker_reconciled" in obs._evaluate("warm-return", SCOPE, FLAT, EMPTY)[0]
    next_day = datetime(2027, 1, 5, 6, tzinfo=timezone.utc)
    carry = replace(BOOK, at=next_day, completed=(), executions=())
    r = LEDGER.reservations[0][:-1] + (AT.isoformat(),)
    ledger = replace(LEDGER, held=True, reservations=(r,))
    mismatched_qty = replace(carry, positions=(obs.Position(100, D(5)),))
    with pytest.raises(obs.Hold):
        obs._evaluate("warm-return", SCOPE, mismatched_qty, ledger)
    fresh_exec = replace(carry, executions=(obs.Execution("unexpected", STOP.perm, STOP.con, "SLD", D(1)),))
    with pytest.raises(obs.Hold):
        obs._evaluate("warm-return", SCOPE, fresh_exec, ledger)


def test_readonly_ledger_uses_real_store_and_exact_pause_provenance(operator, monkeypatch):
    from stock_agent import stage2_pause as p
    from stock_agent.ibkr import stage2_risk, write_interlock
    from stock_agent.ibkr.orders_store import SqliteOrderStore

    epoch, run, _ = operator
    assert run("install-hold") == 0
    _stage2(epoch)
    path = epoch / p.ORDER_DB
    identity = "b" * 32
    writer = SqliteOrderStore(path)
    try:
        stage2_risk.ensure(writer._db)
        writer.put_state(write_interlock.EPOCH_KEY, identity, at=AT)
    finally:
        writer.close()
    interlock = write_interlock.write_state(epoch / (p.ORDER_DB + ".write-interlock"), write_interlock.RUNNING,
                                          epoch_id=identity, init_complete=True, owner=WRITER)
    monkeypatch.setattr(obs, "ROOT", epoch.parent)
    scope = replace(SCOPE, epoch=epoch)
    with pytest.raises(obs.Hold, match="not mounted read-only"):
        obs._read_ledger(scope, AT)
    # Model containment without a mount syscall. SQLite itself still uses mode=ro.
    monkeypatch.setattr(obs.os, "statvfs", lambda _: SimpleNamespace(f_flag=os.ST_RDONLY))
    digest = path.read_bytes()
    assert obs._read_ledger(scope, AT).held
    with pytest.raises(obs.Hold, match="not published"):
        obs._read_ledger(scope, AT, need_gate=True)
    assert path.read_bytes() == digest
    current = datetime.now(timezone.utc)
    writer = SqliteOrderStore(path)
    try:
        state = {**GATE_STATE, "epoch_id": identity, "nonce": interlock["nonce"], "writer": interlock["owner"], "updated_at": current.isoformat(),
                 "heartbeat_at": current.isoformat()}
        events = {**GATE_HISTORY, "events": [{**GATE_HISTORY["events"][0], "at": current.isoformat()}]}
        writer.put_state(obs.GATE_STATUS_ROW, json.dumps(state), at=current)
        writer.put_state(obs.GATE_EVENTS_ROW, json.dumps(events), at=current)
    finally:
        writer.close()
    digest = path.read_bytes()
    assert obs._read_ledger(scope, AT, need_gate=True).gate.seq == state["seq"]
    assert path.read_bytes() == digest
    p._markers(epoch)[0].touch()
    assert not obs._read_ledger(scope, AT).held


def test_release_holds_if_bot_reconcile_events_move_during_the_broker_read(monkeypatch, capsys):
    from stock_agent import ibkr_operator
    from stock_agent.ibkr import ib_api

    gate = obs._gate_proof(GATE_STATE, GATE_HISTORY, GATE_OWNER, AT)
    other_gate = replace(gate, seq=gate.seq + 1)
    snapshots = iter((replace(EMPTY, gate=gate), replace(EMPTY, gate=other_gate)))
    monkeypatch.setattr(ibkr_operator, "_load_config", lambda: None)
    monkeypatch.setattr(obs, "_scope", lambda _: SCOPE)
    monkeypatch.setattr(obs, "_approved_client", lambda *_: 92)
    monkeypatch.setattr(ib_api, "make_ib", object)
    monkeypatch.setattr(obs, "_read_ledger", lambda *_, **kw: next(snapshots))
    monkeypatch.setenv("IBKR_STAGE2_OBSERVER_RUN_ID", "approved-run")
    calls = []

    async def collect(_ib, _scope, client_id, **kw):
        calls.append((client_id, kw["need_cash"]))
        return FLAT

    monkeypatch.setattr(obs, "collect", collect)
    assert obs.main(["pre-release"]) == 1
    out, err = capsys.readouterr()
    assert not out and "durable facts changed" in err and calls == [(92, True)]


@pytest.mark.parametrize("kind", ["spend_negative", "short_position", "unreadable"])
def test_readonly_ledger_refuses_while_an_entry_only_latch_is_open_or_unreadable(operator, monkeypatch, kind):
    """Lead ruling 2 + Risk S4 (29 Dec 2026): the observer refuses while the bot's durable
    spend_negative or short_position latch is open (or unreadable); an operator clear resumes."""
    from stock_agent import stage2_pause as p
    from stock_agent.ibkr import stage2_risk, write_interlock
    from stock_agent.ibkr.orders_store import SqliteOrderStore

    epoch, run, _ = operator
    assert run("install-hold") == 0
    _stage2(epoch)
    path = epoch / p.ORDER_DB
    identity = "b" * 32
    writer = SqliteOrderStore(path)
    try:
        stage2_risk.ensure(writer._db)
        writer.put_state(write_interlock.EPOCH_KEY, identity, at=AT)
    finally:
        writer.close()
    write_interlock.write_state(epoch / (p.ORDER_DB + ".write-interlock"), write_interlock.RUNNING,
                                epoch_id=identity, init_complete=True, owner=WRITER)
    monkeypatch.setattr(obs, "ROOT", epoch.parent)
    monkeypatch.setattr(obs.os, "statvfs", lambda _: SimpleNamespace(f_flag=os.ST_RDONLY))
    scope = replace(SCOPE, epoch=epoch)
    assert obs._read_ledger(scope, AT).held                      # no latch: read (pause held)

    def store():
        return SqliteOrderStore(path)
    if kind == "unreadable":
        from stock_agent.ibkr.orders_store import _ShortPositionLatch

        def broken(self):
            raise OSError("disk")
        monkeypatch.setattr(_ShortPositionLatch, "short_position_open", broken)
        with pytest.raises(obs.Hold, match="latched or unreadable"):
            obs._read_ledger(scope, AT)
        return
    w = store()
    try:
        getattr(w, f"latch_{kind}")(f"{kind}:t", f"{kind} detail", at=AT)
    finally:
        w.close()
    with pytest.raises(obs.Hold, match="latched or unreadable"):
        obs._read_ledger(scope, AT)
    w = store()
    try:
        assert getattr(w, f"clear_{kind}")(by="operator", at=AT) == 1
    finally:
        w.close()
    assert obs._read_ledger(scope, AT).held


# ------------------------------------------------------------------ lead PDT P5 (29 Dec 2026)

WAIVER_ENV = {"IBKR_PDT_WAIVER_ANSWER": "no.20261228T150000Z", "IBKR_PDT_WAIVER_RECONFIRM": "no.20261229T150000Z",
              "IBKR_PDT_WAIVER_EVIDENCE_SHA256": "ab" * 32}                       # synthetic


@pytest.mark.parametrize("uncovered", [None, (datetime(2026, 12, 31).date(),)])
def test_p5_a_release_checkpoint_holds_unless_the_window_is_proved_covered(uncovered):
    gate = obs._gate_proof(GATE_STATE, GATE_HISTORY, GATE_OWNER, AT)
    assert obs._evaluate("pre-release", SCOPE, FLAT, replace(EMPTY, gate=gate))[0]         # the control
    with pytest.raises(obs.Hold, match="PDT session coverage of today's window is not proved"):
        obs._evaluate("pre-release", SCOPE, FLAT, replace(EMPTY, gate=gate, pdt_uncovered=uncovered))
    assert obs.Ledger((), (), (), (), None, (), True, True, D(500)).pdt_uncovered is None   # fail-closed default


def _scope_harness(monkeypatch, tmp_path, env):
    path = tmp_path / "epoch"
    path.mkdir(mode=0o700)
    monkeypatch.setattr(obs, "ROOT", tmp_path)
    monkeypatch.setattr(obs, "EPOCH", path)
    base = {"IBKR_EXPECTED_REGIME": "margin_no_borrow", "MARGIN_ENABLED": "false", "OPTIONS_ENABLED": "false",
            "OPTIONS_DESK_ENABLED": "false", "OPTIONS_MODE": "off"}
    caps = "".join(f"{k}={v}\n" for k, v in {**base, **env}.items()).encode("ascii")
    pins = ("STAGE2_HEAD=" + "1" * 40 + "\nSTAGE2_CAPS_SHA256=" + hashlib.sha256(caps).hexdigest()
            + "".join(f"\n{n}=" + "3" * 64 for n in ("BASE_NFT_SHA256", "STOCK_OBSERVER_SHA256",
                                                       "RELEASE_ADAPTER_SHA256"))).encode("ascii")
    monkeypatch.setattr(obs, "_private", lambda p, *_: pins if p.name == "release-pins" else caps)
    for k, v in {**base, **env}.items():
        monkeypatch.setenv(k, v)

    def no_git(*_a, **_k):
        raise obs.Hold("synthetic: past the caps checks")
    monkeypatch.setattr(obs.subprocess, "run", no_git)
    return SimpleNamespace(DATA_DIR=path, BROKER="ibkr", IBKR_HOST="127.0.0.1", IBKR_PORT=4001, IBKR_CLIENT_ID=17,
                           IBKR_ENTRY_STAGE="2", IBKR_EXPECTED_REGIME="margin_no_borrow", MARGIN_ENABLED=False,
                           OPTIONS_ENABLED=False, OPTIONS_DESK_ENABLED=False, OPTIONS_MODE="off", MODE="LIVE",
                           IBKR_ALLOW_LIVE=True, IBKR_READ_ONLY=False, IBKR_ACCOUNT=ACCT, **env)


@pytest.mark.parametrize("case", ["valid", "missing_key", "config_differs", "answer_not_no", "zero_hash",
                                  "reconfirm_before_answer", "reconfirm_in_future"])
def test_p5_the_scope_requires_the_three_pinned_waiver_keys_accepted_by_the_bot_parser(monkeypatch, tmp_path, case):
    env = dict(WAIVER_ENV)
    if case == "missing_key":
        del env["IBKR_PDT_WAIVER_EVIDENCE_SHA256"]
    elif case == "answer_not_no":
        env["IBKR_PDT_WAIVER_ANSWER"] = "yes.20261228T150000Z"
    elif case == "zero_hash":
        env["IBKR_PDT_WAIVER_EVIDENCE_SHA256"] = "0" * 64
    elif case == "reconfirm_before_answer":
        env["IBKR_PDT_WAIVER_RECONFIRM"] = "no.20261227T150000Z"
    elif case == "reconfirm_in_future":
        env["IBKR_PDT_WAIVER_RECONFIRM"] = "no.29991229T150000Z"
    cfg = _scope_harness(monkeypatch, tmp_path, env)
    if case == "config_differs":
        cfg.IBKR_PDT_WAIVER_RECONFIRM = "no.20261229T150001Z"
    if case == "valid":
        with pytest.raises(obs.Hold, match="synthetic: past the caps checks"):
            obs._scope(cfg)
    elif case in {"missing_key", "config_differs"}:
        with pytest.raises(obs.Hold, match="caps overlay does not pin the PDT waiver keys"):
            obs._scope(cfg)
    else:
        with pytest.raises(obs.Hold, match="PDT waiver keys are not accepted by the bot's parser"):
            obs._scope(cfg)


def test_p5_the_readonly_ledger_holds_on_two_reservations_today_and_computes_p1(operator, monkeypatch):
    from stock_agent import stage2_pause as p
    from stock_agent.ibkr import pdt_gate, stage2_risk, write_interlock
    from stock_agent.ibkr.orders_store import SqliteOrderStore

    epoch, run, _ = operator
    assert run("install-hold") == 0
    _stage2(epoch)
    path = epoch / p.ORDER_DB
    identity = "c" * 32
    writer = SqliteOrderStore(path)
    try:
        stage2_risk.ensure(writer._db)
        writer.put_state(write_interlock.EPOCH_KEY, identity, at=AT)
    finally:
        writer.close()
    write_interlock.write_state(epoch / (p.ORDER_DB + ".write-interlock"), write_interlock.RUNNING,
                                epoch_id=identity, init_complete=True, owner=WRITER)
    monkeypatch.setattr(obs, "ROOT", epoch.parent)
    monkeypatch.setattr(obs.os, "statvfs", lambda _: SimpleNamespace(f_flag=os.ST_RDONLY))
    scope = replace(SCOPE, epoch=epoch)
    ny = AT.astimezone(pdt_gate.ET).date()
    got = obs._read_ledger(scope, AT).pdt_uncovered
    assert got == tuple(pdt_gate.window(ny)[:-1])                     # no stamps, no waiver: all uncovered
    waiver = SimpleNamespace(reconfirm_at=AT)
    assert obs._read_ledger(replace(scope, pdt_waiver=waiver), AT).pdt_uncovered == ()
    assert obs._read_ledger(scope, datetime(2027, 1, 2, 16, tzinfo=timezone.utc)).pdt_uncovered is None  # Saturday
    # the Stage 2 witness/high-water binding is out of scope here (its own tests): rows are
    # written raw, so the rollback proof is stubbed for the count rule alone
    monkeypatch.setattr(SqliteOrderStore, "_rollback_reason", lambda self, db: None)

    def reserve(ref):
        w = SqliteOrderStore(path)
        try:
            w._db.execute(
                "INSERT INTO s2_res (ref, symbol, con_id, qty, cost, ny_day, at, first) VALUES (?,?,?,?,?,?,?,?)",
                (ref, "SYNX", 100, "1", "10", ny.isoformat(), AT.isoformat(), 0))
            w._db.commit()
        finally:
            w.close()
    reserve("sa-p5-a")
    try:                                    # one reservation: it may hold elsewhere, never on the count
        obs._read_ledger(scope, AT)
    except obs.Hold as e:
        assert "more than one Stage 2 reservation" not in str(e)
    reserve("sa-p5-b")
    with pytest.raises(obs.Hold, match="more than one Stage 2 reservation in this New York session"):
        obs._read_ledger(scope, AT)
