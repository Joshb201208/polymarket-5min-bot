"""Synthetic Paper G4 checks, no socket or credentials."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from types import SimpleNamespace as NS

import pytest

from stock_agent.ibkr import stage2_observer as live, stage2_paper_observer as paper
from tests.fakes.ibkr import Event


AT = datetime(2026, 12, 31, 14, 30, tzinfo=timezone.utc)
DU = "DU0000001"
PIN = dict(schema="stage2-paper-observer-v1", mode="PAPER", broker="ibkr", host="127.0.0.1", port=4002,
           engine_client=93, allow_live=False, expected_regime="cash", account=DU, account_fp="e" * 64, head="a" * 40,
           config_sha256="b" * 64, epoch=f"{paper.VIEW}/data-ibkr-stage2-paper-2026-12-31",
           cutoff_utc="2026-12-31T14:40:00Z", network_ns_dev=4, network_ns_ino=29, view_manifest_sha256="c" * 64)
PROFILE = paper._profile(json.dumps(PIN).encode())
BUY = dict(account=DU, clientId=93, orderId=10321, permId=23101, orderRef="private-test-entry",
           action="BUY", orderType="LMT", tif="DAY", totalQuantity=1, lmtPrice=100)
STOP = dict(account=DU, clientId=93, orderId=10322, permId=23102, orderRef="private-test-entry-sl",
            action="SELL", orderType="STP", tif="GTC", totalQuantity=1, parentId=10321, auxPrice=95,
            ocaGroup="private-test-oca", ocaType=1)


class Broker:
    def __init__(self, *, reason="child,trigger", fast=False, extra_sell=False, account=DU, disconnect=False,
                 stop_tif="GTC", share_group=False, explicit=True, terminal_reason=None, post_reason="trigger",
                 late_prefill=False, late_conflict=False, manual=False, duplicate=False):
        # Use the actual SDK wrapper with synthetic callbacks. The outer facade is read-only.
        sdk = pytest.importorskip("ib_async", reason="Paper callback scenarios exercise the real SDK decoder and wrapper")
        self.sdk = sdk.IB()
        self.order, self.order_state = sdk.Order, sdk.OrderState
        self.contract = sdk.Contract(secType="STK", currency="USD", conId=19000)
        self.wrapper = self.sdk.wrapper
        self.sdk.wrapper.clientId = 94
        self.errorEvent = Event("error")
        self.reason, self.fast, self.extra_sell, self.account = reason, fast, extra_sell, account
        self.will_disconnect = disconnect
        self.explicit = explicit
        self.terminal_reason, self.post_reason = terminal_reason, post_reason
        self.late_prefill, self.late_conflict, self.manual, self.duplicate = late_prefill, late_conflict, manual, duplicate
        self.stop = self.order(**{**STOP, "tif": stop_tif})
        self.buy = self.order(**BUY, ocaGroup=STOP["ocaGroup"] if share_group else "")
        self.phase = 0
        self.calls = []
        self.connected = False

    async def connectAsync(self, host, port, **kwargs):
        assert (host, port, kwargs["clientId"], kwargs["readonly"], kwargs["account"]) == ("127.0.0.1", 4002, 94, True, DU)
        self.calls.append("connect")
        self.connected = True

    def disconnect(self):
        self.calls.append("disconnect")
        self.connected = False

    def isConnected(self):
        return self.connected

    def managedAccounts(self):
        return [self.account]

    def accountValues(self):
        return [NS(account=DU, tag="TradingType-S", value="cash"), NS(account=DU, tag="AccountReady", value="true")]

    async def accountSummaryAsync(self):
        return [NS(account=DU, tag="SettledCash", currency="USD", value="1000")]

    async def reqCurrentTimeAsync(self):
        return AT

    @property
    def filled(self):
        return self.phase >= 2 + self.late_prefill or (self.fast and self.phase == 1)

    async def reqPositionsAsync(self):
        return [NS(account=DU, position=1, contract=self.contract)] if self.filled else []

    async def reqExecutionsAsync(self):
        return [NS(contract=self.contract, execution=NS(acctNumber=DU, side="BOT", shares=1, execId="private-execution",
                                                        permId=self.buy.permId, clientId=93, orderId=self.buy.orderId,
                                                        orderRef=self.buy.orderRef, time=AT + timedelta(seconds=2)))] if self.filled else []

    async def reqAllOpenOrdersAsync(self):
        if self.phase == 0:
            return []
        if self.will_disconnect and self.phase >= 2:
            self.connected = False
        status = "PreSubmitted" if self.filled else "Inactive"
        rows = [(self.stop, status, self.post_reason if self.filled else self.reason)]
        if not self.filled:
            rows.insert(0, (self.buy, "Submitted", ""))
        if self.extra_sell:
            o = self.order(**{**STOP, "clientId": 81, "orderId": 12000, "permId": 24000})
            rows.append((o, "Submitted", ""))
        if self.manual:
            o = self.order(**{**STOP, "clientId": 0, "orderId": 0, "permId": 24001})
            rows = [(o, "Submitted", "")]
        if self.duplicate:
            rows = [rows[-1], rows[-1]]
        for order, status, reason in rows:
            self.wrapper.openOrder(order.orderId, self.contract, order, self.order_state(status=status))
            if self.explicit and not (self.late_prefill and self.phase == 1):
                self.status(order, status, reason)
        return rows

    def status(self, order, status, reason):
        filled = status == "Filled"
        # Dispatch the installed SDK decoder, not a direct method on the tap.
        self.sdk.client.decoder.interpret(["3", str(order.orderId), status, str(int(filled)), str(int(not filled)),
                                           "0", str(order.permId), str(order.parentId), "0", str(order.clientId), reason, "0"])

    async def reqCompletedOrdersAsync(self, api_only):
        assert api_only is False
        if not self.filled:
            return []
        o = self.order(**{**BUY, "orderId": 0, "clientId": 0, "filledQuantity": 1})
        future = self.wrapper.startReq("completedOrders")
        self.wrapper.completedOrder(self.contract, o, self.order_state(status="Filled"))
        if self.terminal_reason is not None:
            self.status(self.buy, "Filled", self.terminal_reason)
        if self.late_conflict:
            self.status(self.buy, "Submitted", "")  # Arrives after the actual terminal callback
        self.wrapper.completedOrdersEnd()
        return await future


def run(monkeypatch, broker, rows, *, ledger=None):
    class Clock:
        elapsed = 0

        async def advance(self, _delay):
            self.elapsed += 2
            broker.phase += 1

    clock = Clock()
    monkeypatch.setattr(paper, "_ledger", ledger or (lambda _profile, pair, **_: True))
    monkeypatch.setattr(paper, "MAX_SECONDS", 8)
    asyncio.run(paper._observe(broker, PROFILE, rows.append, lambda: AT + timedelta(seconds=clock.elapsed),
                               lambda: clock.elapsed, clock.advance))


def test_paper_completed_parent_cannot_finish_without_durable_qualification(monkeypatch):
    seen, rows = [], []

    def unqualified(_profile, pair, *, terminal, at):
        assert pair[0].id == BUY["orderId"] and terminal.perm == BUY["permId"]
        assert not terminal.hold_carried and terminal.why_held is None and at >= AT
        seen.append(terminal)
        return False

    with pytest.raises(paper.PaperCutoff):
        run(monkeypatch, Broker(), rows, ledger=unqualified)
    assert seen and [json.loads(row[10:])["phase"] for row in rows] == ["ready", "prefill"]


@pytest.mark.parametrize("patch", [{"port": 4001}, {"mode": "LIVE"}, {"allow_live": True}, {"account": "U0000001"},
                                      {"engine_client": 17}, {"host": "localhost"}, {"network_ns_ino": True},
                                      {"epoch": str(live.EPOCH)}, {"port": 4002.0}, {"expected_regime": ""},
                                      {"expected_regime": "portfolio"}])
def test_paper_pins_refuse_live_and_overrides_before_broker(patch):
    with pytest.raises(paper.Hold):
        paper._profile(json.dumps({**PIN, **patch}).encode())


def test_live_scope_refuses_paper_profile(monkeypatch, tmp_path):
    path = tmp_path / "live-epoch"
    path.mkdir(mode=0o700)
    monkeypatch.setattr(live, "ROOT", tmp_path)
    monkeypatch.setattr(live, "EPOCH", path)
    with pytest.raises(live.Hold, match="broker, stage"):
        live._scope(NS(DATA_DIR=path, BROKER="ibkr", IBKR_HOST="127.0.0.1", IBKR_PORT=4002))
    assert live.API_CLIENT_ID == 92 and paper.CLIENT == 94


def test_paper_scope_rejects_live_unit_wrong_namespace_and_writable_view(monkeypatch, tmp_path):
    cgroup = tmp_path / "cgroup"
    netns = tmp_path / "netns"
    netns.touch()
    view = tmp_path / "view"
    epoch = view / PROFILE.epoch.name
    epoch.mkdir(parents=True)
    (view / "data").mkdir()
    monkeypatch.setattr(paper, "ROOT", view)
    monkeypatch.setattr(paper, "VIEW", view)
    monkeypatch.setattr(paper, "SELF_NETNS", netns)
    monkeypatch.setattr(live, "SELF_CGROUP", cgroup)
    monkeypatch.setattr(paper.pwd, "getpwnam", lambda name: NS(pw_uid=42))
    monkeypatch.setattr(paper.grp, "getgrnam", lambda name: NS(gr_gid=43))
    monkeypatch.setattr(paper.os, "geteuid", lambda: 42)
    monkeypatch.setattr(paper.os, "getegid", lambda: 43)
    monkeypatch.setenv("INVOCATION_ID", "a" * 32)
    monkeypatch.setattr(paper, "_read_pinned", lambda *_: b"{}")
    monkeypatch.setattr(paper, "_profile", lambda _: replace(PROFILE, epoch=epoch))
    cgroup.write_text("0::/system.slice/ibkr-stage2-ops-1-observer-first-bracket.service\n")
    with pytest.raises(paper.Hold, match="dedicated Paper observer unit"):
        paper._scope(AT)
    cgroup.write_text(paper.UNIT + "\n")
    with pytest.raises(paper.Hold, match="pinned host network namespace"):
        paper._scope(AT)
    st = netns.stat()
    monkeypatch.setattr(paper, "_profile", lambda _: replace(PROFILE, epoch=epoch, netns=(st.st_dev, st.st_ino)))
    monkeypatch.setattr(paper.os, "statvfs", lambda _: NS(f_flag=0))
    with pytest.raises(paper.Hold, match="not mounted read-only"):
        paper._scope(AT)


def test_paper_view_rejects_drift_missing_or_extra_files(monkeypatch, tmp_path):
    monkeypatch.setattr(paper, "VIEW", tmp_path)
    name = "stock_agent/ibkr/stage2_paper_observer.py"
    approved = tmp_path / name
    approved.parent.mkdir(parents=True)
    approved.write_bytes(b"checked module")
    m = json.dumps(dict(head=PROFILE.head, archive_sha256="d" * 64,
                        files={name: hashlib.sha256(approved.read_bytes()).hexdigest()})).encode()
    p = replace(PROFILE, manifest_sha256=hashlib.sha256(m).hexdigest())
    paper._verify_view(m, p)
    approved.write_bytes(b"changed module")
    with pytest.raises(paper.Hold, match="file digest differs"):
        paper._verify_view(m, p)
    approved.unlink()
    with pytest.raises(paper.Hold, match="missing approved"):
        paper._verify_view(m, p)
    (approved.parent / "unexpected").touch()
    with pytest.raises(paper.Hold, match="unlisted"):
        paper._verify_view(m, p)


def test_paper_regime_matches_only_the_preapproved_pin_and_settled_usd():
    cash, ready = NS(account=DU, tag="TradingType-S", value="cash"), NS(account=DU, tag="AccountReady", value="true")
    regt = NS(account=DU, tag="TradingType-S", value="regt")
    p = paper._profile(json.dumps({**PIN, "expected_regime": "regt"}).encode())
    summary = [NS(account=DU, tag="SettledCash", currency="USD", value="1000")]
    paper._account(p, [regt, ready], summary)
    with pytest.raises(paper.Hold, match="regime or readiness"):
        paper._account(p, [cash, ready], summary)
    with pytest.raises(paper.Hold, match="USD SettledCash"):
        paper._account(p, [regt, ready], [NS(account=DU, tag="SettledCash", currency="CAD", value="1000")])


def test_paper_durable_envelope_matches_exact_scope_epoch_and_fingerprint_without_key():
    epoch = "paper-epoch:2026-12-31"
    envelope = dict(account_mode="paper", account_regime="cash", endpoint_port=4002,
                    account_fp="hmac-sha256:" + PROFILE.account_fp, epoch_id=epoch)
    paper._envelope_pin(PROFILE, envelope, epoch)
    for patch in (dict(account_mode="live"), dict(endpoint_port=4001), dict(endpoint_port="4002"),
                  dict(account_regime="regt"), dict(account_fp="a" * 64), dict(account_fp=PROFILE.account_fp),
                  dict(account_fp="hmac-sha256:" + PROFILE.account_fp.upper()),
                  dict(account_fp=" " + envelope["account_fp"]), dict(account_fp=envelope["account_fp"] + "\n"),
                  dict(account_fp=envelope["account_fp"][:-1]),
                  dict(account_fp="hmac-sha256:" + "a" * 64), dict(epoch_id="other-epoch"), dict(epoch_id=None)):
        with pytest.raises(paper.Hold):
            paper._envelope_pin(PROFILE, {**envelope, **patch}, epoch)
    for invalid_epoch in (None, "", "/", "x" * 129):
        with pytest.raises(paper.Hold, match="epoch differs"):
            paper._envelope_pin(PROFILE, {**envelope, "epoch_id": invalid_epoch}, invalid_epoch)


def test_one_connection_and_same_order_tokens_for_all_three_facts(monkeypatch):
    broker, rows = Broker(), []
    run(monkeypatch, broker, rows)
    assert broker.calls == ["connect", "disconnect"]
    assert all(r.startswith("PAPEROBS1 ") for r in rows)
    assert not any(private in "".join(rows) for private in (DU, "10321", "23102", "private-test", "private-execution"))
    ready, pending, protected = [json.loads(r.removeprefix("PAPEROBS1 ")) for r in rows]
    assert [r["sequence"] for r in (ready, pending, protected)] == [1, 2, 3]
    assert [r["phase"] for r in (ready, pending, protected)] == ["ready", "prefill", "protected"]
    assert ready["run"] == pending["run"] == protected["run"]
    assert pending["position"] == "0" and protected["position"] == protected["buy_execution"] == "1"
    assert pending["all_client_sell_count"] == protected["all_client_sell_count"] == 1
    before_buy, before_stop = pending["orders"]
    after_buy, after_stop = protected["orders"]
    assert after_buy["status"] == "Filled" and after_buy["filled"] == "1"
    assert before_stop["held_tokens"] == ["child", "trigger"] and before_stop["status"] == "Inactive"
    assert after_stop["held_tokens"] == ["trigger"] and after_buy["held_tokens"] == ["not-carried"]
    assert after_stop["kind"] == "STP" and after_stop["tif"] == "GTC" and after_stop["remaining"] == "1"
    assert after_stop["status"] == "PreSubmitted" and after_stop["oca_group_present"]
    assert after_stop["oca_group_hmac16"] == before_stop["oca_group_hmac16"]
    assert after_stop["token"] == before_stop["token"] != after_buy["token"]
    assert before_stop["parent_token"] == after_stop["parent_token"] == before_buy["token"] == after_buy["token"]


@pytest.mark.parametrize("reason,expected,outcome,phase", [
    ("", [], paper.InconclusiveHoldReason, "inconclusive_hold_reason"),
    ("trigger", ["trigger"], paper.InconclusiveHoldReason, "inconclusive_hold_reason"),
    ("locate", ["locate"], paper.HoldForReview, "hold_for_review"),
    ("child,DU0000001", ["unknown"], paper.HoldForReview, "hold_for_review"),
    ("child,,trigger", ["unknown"], paper.HoldForReview, "hold_for_review"),
    ("Child,trigger", ["unknown"], paper.HoldForReview, "hold_for_review"),
])
def test_missing_positive_parent_reason_is_distinct_and_sanitized(monkeypatch, reason, expected, outcome, phase):
    rows = []
    with pytest.raises(outcome):
        run(monkeypatch, Broker(reason=reason), rows)
    assert len(rows) == 2 and DU not in "".join(rows)
    data = json.loads(rows[-1].removeprefix("PAPEROBS1 "))
    assert data["phase"] == phase and data["orders"][1]["held_tokens"] == expected


@pytest.mark.parametrize("kwargs,reason", [({"fast": True}, "preceded positive"),
                                           ({"extra_sell": True}, "additional Paper orders"),
                                           ({"account": "U0000001"}, "account does not match"),
                                           ({"disconnect": True}, "disconnect"),
                                           ({"stop_tif": "DAY"}, "not the exact attached"),
                                           ({"share_group": True}, "OCA echo is ambiguous or shares"),
                                           ({"explicit": False}, "preceded positive"),
                                           ({"manual": True}, "invalid broker identifier"),
                                           ({"duplicate": True}, "identity or disposition is ambiguous"),
                                           ({"late_conflict": True}, "working callback followed terminal")])
def test_blocking_observations_never_emit_protected(monkeypatch, kwargs, reason):
    broker, rows = Broker(**kwargs), []
    with pytest.raises(paper.Hold, match=reason):
        run(monkeypatch, broker, rows)
    assert "protected" not in "".join(rows)
    assert broker.calls == ["connect", "disconnect"]


def test_delayed_callback_waits_and_real_empty_terminal_callback_is_attributed(monkeypatch):
    rows = []
    run(monkeypatch, Broker(late_prefill=True, terminal_reason=""), rows)
    parent, _ = json.loads(rows[-1].removeprefix("PAPEROBS1 "))["orders"]
    assert parent["held_tokens"] == []


@pytest.mark.parametrize("kwargs", [{"terminal_reason": "child"}, {"post_reason": "child,trigger"},
                                     {"post_reason": "locate"}, {"post_reason": "trigger,unexpected"}])
def test_postfill_reason_disagreement_is_hold_for_review(monkeypatch, kwargs):
    rows = []
    with pytest.raises(paper.HoldForReview):
        run(monkeypatch, Broker(**kwargs), rows)
    assert json.loads(rows[-1].removeprefix("PAPEROBS1 "))["phase"] == "hold_for_review"


def test_invalid_cli_has_no_profile_or_broker_access(monkeypatch, capsys):
    monkeypatch.setattr(paper, "_scope", lambda *_: pytest.fail("must refuse before scope and socket"))
    assert paper.main(["--port=4001"]) == 1
    out, err = capsys.readouterr()
    assert not out and err == "STAGE2 PAPER OBSERVER HOLD: Paper observer accepts no options or overrides\n"
