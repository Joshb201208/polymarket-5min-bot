"""The real ib_async 2.1.0 SDK against a wire-level Gateway double that behaves as the real
live IB Gateway 10.50.1h did on 29 Dec 2026 (notes/ibkr/REAL_GATEWAY_DEFECTS_2026-12-29.md):

- the SDK's constant future key "openOrders" orphans the first of two concurrent
  reqAllOpenOrders (SDK behaviour, real here, not modelled);
- the Gateway drops a reqCurrentTime sent < 1 s after the previous answered one on the
  same connection (never answered); connections are independent;
- the farm notices 2104 / 2107 / 2158 arrive as errors with reqId -1 at API start;
- the listener is bound to the wildcard address on the live API port.

Why the earlier suites passed: MiniIB answered every request synchronously with no future
keys (so a second resync could not orphan the first) and answered every reqCurrentTime,
while the only real-SDK socket tests used a silent server that never completed a
handshake. The dress ran in-process, never by script path under the EnvironmentFiles.

The bot-level tests here are the acceptance tests for the connect fix: on 41d047a they
fail exactly as the server did ("resync failed (BrokerError timeout ibkr:reqAllOpenOrders)").
Synthetic ids only (U0000001). Loopback only.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path

import pytest

from stock_agent.ibkr import ib_types
from tests.fakes.gateway_wire import FARM_NOTICES, ThreadedWireGateway, WireGateway

real_sdk = pytest.mark.skipif(not ib_types.REAL_IB_ASYNC, reason="needs the real ib_async SDK")
ROOT = Path(__file__).resolve().parents[1]
ACCT = "U0000001"


def _run(coro):
    return asyncio.run(coro)


async def _raw(gw: WireGateway, client_id: int = 93):
    import ib_async

    ib = ib_async.IB()
    errors: list[tuple[int, int]] = []
    ib.errorEvent += lambda req, code, *_a: errors.append((req, code))
    await ib.connectAsync("127.0.0.1", gw.port, clientId=client_id, timeout=4, readonly=True, account=ACCT)
    return ib, errors


# ------------------------------------------------------------------ the double itself (raw SDK)

@real_sdk
def test_the_listener_is_bound_to_the_wildcard_address():
    async def go():
        gw = WireGateway()
        await gw.start()
        try:
            assert gw.bound[0] == "0.0.0.0"
        finally:
            await gw.stop()
    _run(go())


@real_sdk
def test_farm_notices_arrive_at_api_start_as_reqid_minus_one_errors():
    async def go():
        gw = WireGateway()
        await gw.start()
        ib, errors = await _raw(gw)
        try:
            await asyncio.sleep(0.05)
            assert [e for e in errors if e[0] == -1] == [(-1, code) for code, _ in FARM_NOTICES]
        finally:
            ib.disconnect()
            await gw.stop()
    _run(go())


@real_sdk
def test_reqcurrenttime_inside_one_second_is_dropped_on_that_connection_only():
    async def go():
        gw = WireGateway()
        await gw.start()
        a, _ = await _raw(gw, 93)
        b, _ = await _raw(gw, 94)
        try:
            assert await asyncio.wait_for(a.reqCurrentTimeAsync(), 1.0)
            assert await asyncio.wait_for(b.reqCurrentTimeAsync(), 1.0)      # another connection: answered
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(a.reqCurrentTimeAsync(), 0.5)        # 0 s after the last: dropped
            await asyncio.sleep(1.05)
            assert await asyncio.wait_for(a.reqCurrentTimeAsync(), 1.0)      # spaced: answered
            assert len(gw.conns[0].clock_dropped) == 1 and not gw.conns[1].clock_dropped
        finally:
            a.disconnect()
            b.disconnect()
            await gw.stop()
    _run(go())


@real_sdk
def test_the_sdk_orphans_the_first_of_two_concurrent_reqallopenorders():
    """ib_async behaviour, not the double's: one future per constant key "openOrders"."""
    async def go():
        gw = WireGateway()
        await gw.start()
        ib, _ = await _raw(gw)
        try:
            first = asyncio.ensure_future(ib.reqAllOpenOrdersAsync())
            second = asyncio.ensure_future(ib.reqAllOpenOrdersAsync())
            done, pending = await asyncio.wait([first, second], timeout=1.0)
            assert done == {second} and pending == {first}
            first.cancel()
        finally:
            ib.disconnect()
            await gw.stop()
    _run(go())


@real_sdk
@pytest.mark.parametrize("call", ["reqOpenOrdersAsync", "reqCompletedOrdersAsync"])
def test_read_only_api_refuses_order_info_with_321_on_reqid_minus_one_and_never_ends(call):
    """29 Dec probe: 321 with reqId -1, no End; ib_async fails only futures keyed by the
    error's reqId, so the SDK future stays pending (a caller waits its own timeout)."""
    async def go():
        gw = WireGateway(read_only_api=True)
        await gw.start()
        ib, errors = await _raw(gw)
        try:
            fut = asyncio.ensure_future(getattr(ib, call)(*([False] if "Completed" in call else [])))
            await asyncio.sleep(0.5)
            assert not fut.done() and (-1, 321) in errors
            fut.cancel()
        finally:
            ib.disconnect()
            await gw.stop()
    _run(go())


# ------------------------------------------------------------------ the bot on the faithful double

def _marker(d: Path, mode: str = "read_only\n") -> str:
    from tests.test_ibkr_equity import write_marker
    return write_marker(d, mode=mode)


@real_sdk
@pytest.mark.parametrize("mode", ["read_only\n", "write_enabled\n"])
def test_bot_connect_is_ready_with_one_resync_and_no_dropped_clock_sample(tmp_path, mode):
    """The server's failure on 41d047a: two concurrent resyncs, the orphaned
    reqAllOpenOrders timing out, and the second back-to-back clock sample dropped."""
    from stock_agent.ibkr.client import IbkrClient
    from stock_agent.ibkr.ib_api import make_ib
    from stock_agent.ibkr.session import IbkrSettings
    from tests.test_ibkr_equity import PersistentStore

    async def go():
        # write_enabled = Gateway B, Read-Only API off: ib_async also sends reqOpenOrders and
        # reqCompletedOrders inside connectAsync; the double answers both (UNVERIFIED live)
        ro = mode == "read_only\n"
        gw = WireGateway(read_only_api=ro, completed_answers=not ro, profile="cash")
        await gw.start()
        s = IbkrSettings(host="127.0.0.1", port=gw.port, account=ACCT, allow_live=True,
                         gateway_mode_file=_marker(tmp_path, mode), expected_regime="margin_no_borrow", entry_stage=3,
                         connect_timeout=4, request_timeout=15)
        c = IbkrClient(ib=make_ib(), settings=s, order_store=PersistentStore(), poll_s=0.01)
        try:
            t = time.monotonic()
            ready = await asyncio.wait_for(c.connect(), 30)
            took = time.monotonic() - t
            await asyncio.sleep(0.2)                              # let a racing supervisor resync show
            conn = gw.conns[0]
            names = [n for _, n in conn.requests]
            assert ready and c.session.status_reason is None, (c.session.status_reason, names)
            assert took < 10, took
            assert names.count("reqAllOpenOrders") == 1, names   # one resync on one generation
            assert ("reqOpenOrders" in names) is not ro and ("reqCompletedOrders" in names) is not ro, names
            assert not conn.clock_dropped, names
            clocks = [t for t, n in conn.requests if n == "reqCurrentTime"]
            assert all(b - a >= 1.0 for a, b in zip(clocks, clocks[1:])), clocks
            assert not conn.order_calls and not conn.unknown, (conn.order_calls, conn.unknown)
        finally:
            await c.aclose()
            await gw.stop()
    _run(go())


# ------------------------------------------------------------------ the dress as the server runs it

def _port_free(port: int) -> bool:
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", port))
        except OSError:
            return False
    return True


def _env_files(tmp: Path, port: int, data: Path) -> dict[str, str]:
    """The three EnvironmentFiles of the runner (.env, caps.env, stock.env; synthetic), read
    in order with later assignments winning, as systemd does. Nothing inherited but PATH."""
    files = {".env": "BROKER=ibkr\nSTOCK_AGENT_MODE=LIVE\nIBKR_ALLOW_LIVE=true\n",
             "caps.env": ("IBKR_EXPECTED_REGIME=margin_no_borrow\nMARGIN_ENABLED=false\nOPTIONS_ENABLED=false\n"
                          "OPTIONS_DESK_ENABLED=false\nOPTIONS_MODE=off\n"),
             "stock.env": f"IBKR_HOST=127.0.0.1\nIBKR_PORT={port}\nIBKR_CLIENT_ID=17\nSTOCK_DATA_DIR={data}\n"}
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp), "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
    for name, text in files.items():
        p = tmp / name
        p.write_text(text)
        p.chmod(0o600)
        for line in text.splitlines():
            k, _, v = line.partition("=")
            env[k] = v
    env["PYTHONPATH"] = str(ROOT)                  # p08r: a script-path launch does not see the repo root
    return env


def _box(tmp: Path, health: Path) -> list[str]:
    """The real fixed health path /run/ibkr-gateway-health (live config refuses an override),
    owned by an ``ibkr-health`` user, via an unprivileged bind (no network namespace: the
    double listens on this host's loopback)."""
    pw = tmp / "passwd"
    pw.write_text(Path("/etc/passwd").read_text() + f"ibkr-health:x:{os.getuid()}:{os.getgid()}::/:/bin/false\n")
    return ["bwrap", "--dev-bind", "/", "/", "--tmpfs", "/run", "--bind", str(health), "/run/ibkr-gateway-health",
            "--ro-bind", str(pw), "/etc/passwd", "--chdir", str(ROOT), "--"]


@real_sdk
@pytest.mark.skipif(shutil.which("bwrap") is None, reason="needs bwrap for the fixed /run health path")
def test_dress_by_script_path_under_the_env_files_clears_the_bootstrap(tmp_path):
    """init-orders-db, then scripts/ibkr_dress_rehearsal.py --clear-bootstrap, each a fresh
    venv-python process on the script path, on the double bound to *:4001 (the clear binds
    the live endpoint, so an ephemeral port cannot clear). On 41d047a this fails at connect
    with the server's exact status_reason and the bootstrap stays uncleared."""
    if not _port_free(4001):
        pytest.skip("port 4001 is in use on this host")
    health = tmp_path / "health"
    health.mkdir()
    _marker(health)
    data = tmp_path / "epoch"
    data.mkdir(mode=0o700)
    pin = tmp_path / "account"
    pin.write_text(f"IBKR_ACCOUNT={ACCT}\n")
    pin.chmod(0o600)
    with ThreadedWireGateway(port=4001, profile="cash") as gw:
        env = _env_files(tmp_path, 4001, data)
        box = _box(tmp_path, health)
        init = subprocess.run(box + [sys.executable, "-B", "-m", "stock_agent.ibkr_operator", "--by", "th",
                                     "init-orders-db"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
        assert init.returncode == 0, init.stdout[-500:] + init.stderr[-500:]
        r = subprocess.run(box + [sys.executable, "-B", str(ROOT / "scripts/ibkr_dress_rehearsal.py"),
                                  "--data-dir", str(data), "--account-file", str(pin), "--timeout", "40",
                                  "--clear-bootstrap", "--by", "th", "--proof", "synthetic wire double"],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=180)
        lines = {}
        for raw in r.stdout.splitlines():
            if raw.startswith("{"):
                rec = json.loads(raw)
                lines[rec["check"]] = rec
        assert lines.get("connect", {}).get("ready") is True, lines.get("connect")
        assert r.returncode == 0 and r.stdout.rstrip().endswith("RESULT PASS"), \
            [k for k, v in lines.items() if not v.get("ok")]
        assert lines["clear_bootstrap"]["cleared"] is True and lines["socket_order_calls.final"]["calls"] == []
        assert ACCT not in r.stdout and ACCT not in r.stderr           # the account id is never printed
        assert all(not c.order_calls and not c.clock_dropped and not c.unknown for c in gw.conns), \
            [(c.order_calls, len(c.clock_dropped), c.unknown) for c in gw.conns]


# ------------------------------------------------------------------ MiniIB carries the same rules

def test_mini_fake_orphans_a_second_keyed_request_and_drops_a_close_clock_sample():
    from tests.ibkr_mini_fake import MiniIB

    async def go():
        ib = MiniIB((ACCT,))
        notices: list[int] = []
        ib.errorEvent += lambda req, code, *_a: notices.append(code)
        await ib.connectAsync(account=ACCT)
        assert notices == [code for code, _ in FARM_NOTICES]
        first = asyncio.ensure_future(ib.reqAllOpenOrdersAsync())
        second = asyncio.ensure_future(ib.reqAllOpenOrdersAsync())
        done, pending = await asyncio.wait([first, second], timeout=0.2)
        assert done == {second} and pending == {first} and ib.orphaned == ["openOrders"]
        t = [100.0]
        ib.mono = lambda: t[0]
        assert await asyncio.wait_for(ib.reqCurrentTimeAsync(), 0.2)
        t[0] += 0.5
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(ib.reqCurrentTimeAsync(), 0.2)
        t[0] += 0.6                                   # 1.1 s after the last answered one
        assert await asyncio.wait_for(ib.reqCurrentTimeAsync(), 0.2) and ib.clock_dropped == 1
        pending_clock = asyncio.ensure_future(ib.reqCurrentTimeAsync())   # 0 s after: dropped, keyed
        await asyncio.sleep(0)
        ib.peer_close()
        with pytest.raises(ConnectionError):          # ib_async connectionClosed fails the keyed future
            await asyncio.wait_for(pending_clock, 0.2)
        await asyncio.sleep(0.05)
        assert not first.done()                       # an orphan is in no table: it never resolves (SDK)
        first.cancel()
    _run(go())


# ------------------------------------------------------------------ the real account profile

@real_sdk
@pytest.mark.parametrize("regime", ["cash", "STKNOPT"])
def test_real_account_profile_proves_only_with_a_known_trading_type(tmp_path, regime):
    """The real 29 Dec tag set (no SettledCash, DayTradesRemaining, SMA, RegT*, ...; -S rows;
    $LEDGER summary rows; each summary row twice). Lead 29 Dec 2026: the live pin is
    margin_no_borrow, the exact TradingType-S "STKNOPT" the real account sent, so STKNOPT
    proves the account; "cash" is no longer the live regime: no permit and every write held."""
    from stock_agent.ibkr.client import IbkrClient
    from stock_agent.ibkr.ib_api import make_ib
    from stock_agent.ibkr.session import IbkrSettings
    from tests.test_ibkr_equity import PersistentStore

    async def go():
        # entries need the write_enabled marker (Gateway B, Read-Only API off; its account
        # rows are assumed to be the same account's as Gateway A's probe: UNVERIFIED)
        gw = WireGateway(regime=regime, read_only_api=False, completed_answers=True)
        await gw.start()
        s = IbkrSettings(host="127.0.0.1", port=gw.port, account=ACCT, allow_live=True,
                         gateway_mode_file=_marker(tmp_path, "write_enabled\n"), expected_regime="margin_no_borrow",
                         entry_stage=3, connect_timeout=4, request_timeout=15)
        c = IbkrClient(ib=make_ib(), settings=s, order_store=PersistentStore(), poll_s=0.01)
        try:
            await asyncio.wait_for(c.connect(), 30)
            try:
                await asyncio.wait_for(c.get_account(), 30)
            except Exception as e:  # noqa: BLE001 - an unproven account may refuse the read
                err = repr(e)
            else:
                err = None
            names = [n for _, n in gw.conns[0].requests]
            if regime == "STKNOPT":
                assert c.session.permit is not None, (err, c.session.entry_blocks)
                assert c.session.permit.funds == Decimal("9800")       # F1: 0.98 x NetLiq - GPV, flat
            else:
                assert c.session.permit is None
                why = c.session.entry_blocks.get("account_proof", "")
                # the live regime veto: every write is held, own cancels too (not entries only)
                assert "is not the pinned margin_no_borrow" in why and "every write held" in why, why
            assert not gw.conns[0].order_calls and not gw.conns[0].unknown, names
        finally:
            await c.aclose()
            await gw.stop()
    _run(go())


# ------------------------------------------------------------------ the real profile is the default

@real_sdk
def test_the_default_wire_profile_is_the_real_29_dec_account():
    async def go():
        gw = WireGateway()
        await gw.start()
        ib, _ = await _raw(gw)
        try:
            vals = {(v.tag, v.currency): v.value for v in ib.accountValues()}
            assert vals[("TradingType-S", "")] == "STKNOPT" and vals[("LookAheadNextChange", "")] == "0"
            for missing in ("SettledCash", "DayTradesRemaining", "SMA", "RegTEquity", "RegTMargin"):
                assert not any(t == missing for t, _ in vals), missing
            for tag in ("SettledCashByDate", "SettledCashByDate-S"):
                assert {c for t, c in vals if t == tag} == {"USD", "BASE"}
                assert all(len(v.split(":")[0]) == 8 and v.split(":")[0].isdigit()
                           for (t, _), v in vals.items() if t == tag)
            summary = await asyncio.wait_for(ib.accountSummaryAsync(ACCT), 5)
            assert not {"SettledCash", "DayTradesRemaining", "SMA"} & {v.tag for v in summary}
        finally:
            ib.disconnect()
            await gw.stop()
    _run(go())


@real_sdk
def test_old_minute_beats_and_an_early_tick_never_count_and_the_180_s_tick_does(tmp_path):
    """Lead's probes (29 Dec): the connect beat is the previous tick; right after the
    summary request the Gateway sends OLD minutes (-93 / -252 min); the first genuine tick
    (+3 min) comes 16-28 s after connect, the next 180 s later (+3 min again). Rule 4: the
    burst is implausible (ignored), a beat under BEAT_GAP_S after the anchor is ignored,
    and the 180 s tick counts and becomes the anchor. The double's clock, the client's
    wall clock and its monotonic clock move together (``skew``), so 180 s pass instantly."""
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo

    from stock_agent.ibkr.account_proof import BEAT_GAP_S
    from stock_agent.ibkr.client import IbkrClient
    from stock_agent.ibkr.ib_api import make_ib
    from stock_agent.ibkr.session import IbkrSettings
    from tests.test_ibkr_equity import PersistentStore

    async def go():
        skew = [0.0]
        gw = WireGateway(regime="STKNOPT", read_only_api=False, completed_answers=True, beat_auto=False)
        await gw.start()
        s = IbkrSettings(host="127.0.0.1", port=gw.port, account=ACCT, allow_live=True,
                         gateway_mode_file=_marker(tmp_path, "write_enabled\n"), expected_regime="margin_no_borrow",
                         entry_stage=3, connect_timeout=4, request_timeout=15)
        c = IbkrClient(ib=make_ib(), settings=s, order_store=PersistentStore(), poll_s=0.01,
                       clock=lambda: datetime.now(timezone.utc) + timedelta(seconds=skew[0]))
        c.session._mono = lambda: time.monotonic() + skew[0]
        st = c.stream

        def state():
            return st._beat_ref, st._beat_ref_at, st._beat_at

        try:
            await asyncio.wait_for(c.connect(), 30)
            await asyncio.wait_for(c.get_account(), 30)          # proves the clock; summary burst
            log = gw.conns[0]
            assert log.stale_beats == 10 and log.beats == 0
            ref0, ref_at0, at0 = state()
            assert ref0 is not None and at0 is not None                     # the connect beat counted
            assert c.session.permit is not None
            # the first genuine tick, < BEAT_GAP_S after the anchor: ignored (no credit, no move)
            stamp1, due1 = gw.tick()
            await asyncio.sleep(0.2)
            assert st.account_times[-1] == stamp1
            assert c.session._mono() - ref_at0 < BEAT_GAP_S
            assert state() == (ref0, ref_at0, at0)
            # 180 s later on every clock: the next tick counts and becomes the anchor exactly
            skew[0] += 180.0
            gw.clock_offset_s = skew[0]
            stamp2, due2 = gw.tick()
            assert due2 == due1 + 180.0
            await asyncio.sleep(0.2)
            assert st.account_times[-1] == stamp2
            expect = datetime.fromtimestamp(due2, ZoneInfo("America/New_York")).replace(second=0, microsecond=0)
            assert expect.strftime("%H:%M") == stamp2
            ref2, ref_at2, at2 = state()
            assert ref2 == expect and ref2 > ref0
            assert at2 is not None and at2 > at0 and ref_at2 == at2
        finally:
            await c.aclose()
            await gw.stop()
    _run(go())


@real_sdk
@pytest.mark.parametrize("p", [25.0, 180.0])
def test_a_stale_connect_stamp_recovers_by_p_plus_180_with_the_regime_writable(tmp_path, p):
    """Risk, 30 Dec 2026 (real Gateway A r6): the double's connect beat is made stale
    (beat_first_s < 0: the minute 280 s before connect, > BEAT_OLD_S), the genuine ticks are
    sent by hand three times each, every clock skewed together. p = 25 s: the first tick is
    inside the 30 s floor from the stale receipt and the next (p + 180 = 205 s) takes the
    credit; p = 180 s: the first tick takes it. The pinned regime stays fresh (download end
    within 240 s) through the recovery, and a BUY stays denied: no spend proof without
    liveness, then the read_only marker (not writable) even with it."""
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo

    from stock_agent.ibkr import settled_usd as su
    from stock_agent.ibkr.client import IbkrClient
    from stock_agent.ibkr.ib_api import make_ib
    from stock_agent.ibkr.session import IbkrSettings
    from tests.test_ibkr_equity import PersistentStore

    async def go():
        skew = [0.0]
        gw = WireGateway(regime="STKNOPT", read_only_api=True, beat_auto=False, beat_first_s=-100.0)
        await gw.start()
        s = IbkrSettings(host="127.0.0.1", port=gw.port, account=ACCT, allow_live=True,
                         gateway_mode_file=_marker(tmp_path), expected_regime="margin_no_borrow",
                         entry_stage=3, connect_timeout=4, request_timeout=15)
        c = IbkrClient(ib=make_ib(), settings=s, order_store=PersistentStore(), poll_s=0.01,
                       clock=lambda: datetime.now(timezone.utc) + timedelta(seconds=skew[0]))
        c.session._mono = lambda: time.monotonic() + skew[0]
        st = c.stream

        def move(dt):
            skew[0] += dt
            gw.clock_offset_s = skew[0]

        async def tick():
            stamp = datetime.fromtimestamp(time.time() + skew[0], ZoneInfo("America/New_York")).strftime("%H:%M")
            for _ in range(3):                                # each tick delivered 3 times
                gw.conns[0].beat_send(8, 1, stamp)
            await asyncio.sleep(0.2)

        async def spend():
            await asyncio.sleep(1.1)                          # the double drops a clock sample < 1 s apart
            _rows, _summary, sent_at, read = await c._account_bundle()
            at, _proof = await c._check_clock_proven()
            return c.spend_proof(min(at, sent_at), read)

        try:
            assert await asyncio.wait_for(c.connect(), 30)
            await asyncio.sleep(0.2)
            assert st.account_times and st._beat_at is None and st._beat_ref is None
            assert st._beat_credit and st._beat_hwm is None and st._beat_held_at is not None
            assert c._live_regime_state() == ("ok", None)
            refused = await spend()
            assert refused.state == su.REFUSED and "liveness" in refused.reason
            assert c.session._mono() - st._beat_held_at < 5.0          # p is counted from here
            t0 = c.session._mono()
            move(p)
            await tick()
            if p < 30:
                assert st._beat_at is None and st._beat_credit        # inside the floor
                move(180.0)
                assert c._live_regime_state() == ("ok", None)        # 205 s after download end
                await tick()
            assert st._beat_at is not None and not st._beat_credit
            assert 0 <= st._beat_at - t0 - (p if p >= 30 else p + 180) < 1.0
            assert st.reason() is None and c._live_regime_state() == ("ok", None)
            move(180.0)
            await tick()                                              # the next tick counts
            assert st.reason() is None and c._live_regime_state() == ("ok", None)
            proven = await spend()
            assert proven.state == su.PROVEN
            assert not c.writable and not c.exits_writable            # read_only marker: no BUY
            log = gw.conns[0]
            assert not log.order_calls and not log.unknown
        finally:
            await c.aclose()
            await gw.stop()
    _run(go())


def _beats(stamps_at, proven0):
    """Rule 4 on a StreamProof with a proven clock: ``stamps_at`` = [(stamp, seconds after
    the first arrival)]; ``proven0`` = the proven clock at the first arrival. Returns, per
    beat, whether it was credited (liveness renewed)."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    from stock_agent.ibkr.account_proof import StreamProof

    t = [0.0]
    p = StreamProof(lambda: ACCT, lambda: t[0], 60.0, lambda _r: None,
                    proven_now=lambda: proven0 + timedelta(seconds=t[0]), beat_tz=ZoneInfo("America/New_York"))
    counted = []
    for ts, at in stamps_at:
        t[0] = float(at)
        before = p._beat_at
        p.on_time(ts)
        counted.append(p._beat_at != before)
    return counted


def _ny(hh: int, mm: int, ss: int):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime(2026, 12, 29, hh, mm, ss, tzinfo=ZoneInfo("America/New_York"))


def test_the_heartbeat_rule_on_the_real_burst_sequence():
    """The measured sequence: connect beat 04:34 (166 s old), the burst 1.4 s later, the
    first tick 04:37 at 16 s (under BEAT_GAP_S: ignored), then 04:40 and 04:43 every 180 s."""
    seq = [("04:34", 0)] + [("03:19", 1.4)] * 6 + [("00:40", 1.4)] * 4 + \
        [("04:37", 16), ("04:40", 196), ("04:43", 376)]
    assert _beats(seq, _ny(4, 36, 46)) == [True] + [False] * 10 + [False, True, True]


def test_a_stale_first_beat_keeps_the_credit_for_the_next_plausible_tick():
    """Rewritten (Risk, 30 Dec 2026, real Gateway A r6): an implausible first beat (00:40 at
    04:36:46) is neither credit, anchor nor high-water mark, and the socket keeps its one
    credit. R16's 30 s floor runs from the stale receipt: a tick at 16 s is ignored and the
    196 s tick takes the credit (p < 30: p + 180); a tick at 40 s takes it at once (was:
    it only anchored and liveness waited for the tick after it)."""
    assert _beats([("00:40", 0), ("04:37", 16), ("04:40", 196)], _ny(4, 36, 46)) == [False, False, True]
    assert _beats([("00:40", 0), ("04:37", 40)], _ny(4, 36, 46)) == [False, True]


def test_mini_fake_real_profile_switch_sends_the_old_minute_burst_before_the_summary_end():
    from tests.ibkr_mini_fake import MiniIB

    async def go():
        ib = MiniIB((ACCT,)).use_real_profile()
        await ib.connectAsync(account=ACCT)
        seen: list[str] = []
        orig = ib.wrapper.updateAccountTime
        ib.wrapper.updateAccountTime = lambda ts: (seen.append(ts), orig(ts))
        assert {v.value for v in ib.values if v.tag == "TradingType-S"} == {"STKNOPT"}
        assert not any(v.tag == "SettledCash" for v in ib.summary_values)
        ib._summary(9, "All", "")
        assert seen == ["03:19"] * 6 + ["00:40"] * 4
        assert MiniIB((ACCT,)).summary_stale_beats == ()                    # cash default unchanged
    _run(go())


@real_sdk
def test_the_default_wire_summary_and_stream_labels_match_the_real_gateway():
    """Lead's dup probe (client 79) and stream-label probe (client 80), 29 Dec: summary 142
    rows, every key twice with equal values, pinned 21 keys / 42 rows, "All" 50 / 100, 50
    rows after End (modelled as the "All" second copies: inferred); stream 118 rows all
    under the pinned account, "$LEDGER-" keys in USD and BASE, currencies "", BASE, USD."""
    async def go():
        gw = WireGateway()
        await gw.start()
        ib, _ = await _raw(gw)
        rows: list[tuple[bool, str, str, str, str]] = []
        wrap = ib.wrapper
        orig_row, orig_end = wrap.accountSummary, wrap.accountSummaryEnd
        ended = [False]
        wrap.accountSummary = lambda rid, a, t, v, c: (rows.append((ended[0], a, t, v, c)), orig_row(rid, a, t, v, c))
        wrap.accountSummaryEnd = lambda rid: (ended.__setitem__(0, True), orig_end(rid))
        try:
            stream = ib.accountValues()
            # 118 stream rows; the SDK's connect-time Multi adds $LEDGER-Cryptocurrency BASE/USD
            assert len([v for v in gw.values if v.account == ACCT]) == 118
            assert len(stream) == 120 and {v.account for v in stream} == {ACCT}
            assert {v.currency for v in stream} == {"", "BASE", "USD"}
            assert {v.currency for v in stream if v.tag == "$LEDGER-CashBalance"} == {"USD", "BASE"}
            from stock_agent.ibkr.client import ACCOUNT_SUMMARY_TAGS
            ib.client.reqAccountSummary(4242, "All", ACCOUNT_SUMMARY_TAGS)
            await asyncio.sleep(0.3)
            assert len(rows) == 142
            keys: dict[tuple[str, str, str], list[str]] = {}
            for _, a, t, v, c in rows:
                keys.setdefault((a, t, c), []).append(v)
            assert all(len(v) == 2 and len(set(v)) == 1 for v in keys.values())
            assert sum(1 for a, _, _ in keys if a == ACCT) == 21 and sum(1 for a, _, _ in keys if a == "All") == 50
            assert sum(1 for r in rows if r[0]) == 50 and all(r[1] == "All" for r in rows if r[0])
            assert gw.conns[0].stale_beats == 10
        finally:
            ib.disconnect()
            await gw.stop()
    _run(go())


# ------------------------------------------------------------------ reqAccountUpdatesMulti (real profile)

async def _multi_ib(gw: WireGateway, client_id: int = 95):
    """A raw SDK connection whose wrapper records every accountUpdateMulti row as
    (reqId, account, model, tag, value, currency, after_end) and every End as (reqId, t)."""
    import ib_async

    ib = ib_async.IB()
    rows: list[tuple] = []
    ends: list[tuple[int, float]] = []
    errors: list[tuple[int, int]] = []
    wrap, loop = ib.wrapper, asyncio.get_running_loop()
    orig_row, orig_end = wrap.accountUpdateMulti, wrap.accountUpdateMultiEnd

    def row(rid, a, m, t, v, c):
        rows.append((rid, a, m, t, v, c, any(e == rid for e, _ in ends)))
        orig_row(rid, a, m, t, v, c)

    def end(rid):
        ends.append((rid, loop.time()))
        orig_end(rid)

    wrap.accountUpdateMulti, wrap.accountUpdateMultiEnd = row, end
    ib.errorEvent += lambda req, code, *_a: errors.append((req, code))
    await ib.connectAsync("127.0.0.1", gw.port, clientId=client_id, timeout=4, readonly=True, account=ACCT)
    return ib, rows, ends, errors


RID = 9001


async def _ask(ib, ledger_and_nlv: bool = False, wait: float = 0.4) -> float:
    t0 = asyncio.get_running_loop().time()
    ib.client.reqAccountUpdatesMulti(RID, ACCT, "", ledger_and_nlv)
    await asyncio.sleep(wait)
    return t0


def _ours(rows, *, ended=None):
    return [r for r in rows if r[0] == RID and (ended is None or r[6] == ended)]


@real_sdk
def test_multi_default_answer_is_request_scoped_with_the_measured_shapes():
    """Lead's read-only probe, 29 Dec: ledgerAndNLV=False -> 120 rows / 93 keys on that
    reqId, every row the pinned account and an empty model, End ~100 ms later; the SDK's
    own connect-time Multi is a second reqId on the same connection with its own 120."""
    import re
    from datetime import datetime, timezone

    from tests.fakes.gateway_wire import MULTI_REQUIRED

    async def go():
        gw = WireGateway()
        await gw.start()
        ib, rows, ends, _ = await _multi_ib(gw)
        try:
            sdk = {r[0] for r in rows}
            assert len(sdk) == 1 and RID not in sdk                     # the SDK's connect-time request
            sdk_rid = sdk.pop()
            assert sum(1 for r in rows if r[0] == sdk_rid) == 120 and [e for e, _ in ends] == [sdk_rid]
            t0 = await _ask(ib)
            ours = _ours(rows)
            assert len(ours) == 120 and len({r[3] for r in ours}) == 93
            assert {(r[1], r[2]) for r in ours} == {(ACCT, "")} and not any(r[6] for r in ours)
            end_t = [t for e, t in ends if e == RID]
            assert len(end_t) == 1 and 0.08 <= end_t[0] - t0 < 0.3
            have = {(r[3], r[5]) for r in ours}
            assert all((t, "USD") in have for t in MULTI_REQUIRED)
            assert all((t, "BASE") in have for t in MULTI_REQUIRED if t[0] == "$" or t.startswith("Settled"))
            usd = {r[3]: r[4] for r in ours if r[5] == "USD"}
            day = datetime.fromtimestamp(gw._clock(), timezone.utc).strftime("%Y%m%d")
            for tag in ("SettledCashByDate", "SettledCashByDate-S"):
                assert re.fullmatch(r"\d{8}:\d+\.\d{7}", usd[tag]) and usd[tag][:8] == day
            assert re.fullmatch(r"\d+\.\d{4}", usd["$LEDGER-CashBalance"])
            four = [usd["$LEDGER-CashBalance"], usd["SettledCashByDate"].split(":")[1], usd["TotalCashValue"],
                    usd["NetLiquidation"]]
            assert len(set(four)) == 4 and max(map(Decimal, four)) - min(map(Decimal, four)) < 1
            assert len(ib.accountValues()) == 120          # the 118 stream keys + 2 Multi-only ($LEDGER-Cryptocurrency)
        finally:
            ib.disconnect()
            await gw.stop()
    _run(go())


@real_sdk
def test_multi_ledger_and_nlv_sends_the_ledger_rows_only():
    async def go():
        gw = WireGateway()
        await gw.start()
        ib, rows, ends, _ = await _multi_ib(gw)
        try:
            await _ask(ib, True)
            ours = _ours(rows)
            assert len(ours) == 50 and len({r[3] for r in ours}) == 25
            assert all(r[3].startswith("$LEDGER-") for r in ours) and RID in [e for e, _ in ends]
            assert not any("SettledCash" in r[3] for r in ours)
            assert gw.conns[0].multi[RID] == (ACCT, True)
        finally:
            ib.disconnect()
            await gw.stop()
    _run(go())


@real_sdk
def test_multi_cancel_stops_the_request_then_warns_2100():
    async def go():
        gw = WireGateway()
        await gw.start()
        ib, rows, ends, errors = await _multi_ib(gw)
        try:
            gw.multi_late_rows = True
            ib.client.reqAccountUpdatesMulti(RID, ACCT, "", False)
            await asyncio.sleep(0.02)
            ib.client.cancelAccountUpdatesMulti(RID)
            await asyncio.sleep(0.4)
            assert len(_ours(rows)) == 120 and RID not in [e for e, _ in ends]    # End and late rows stopped
            assert (-1, 2100) in errors and gw.conns[0].multi_cancelled == [RID]
        finally:
            ib.disconnect()
            await gw.stop()
    _run(go())


@real_sdk
@pytest.mark.parametrize("knob", ["drop_end", "delay_end", "foreign", "bad_account", "bad_model", "late",
                                  "settled", "omit", "conflict"])
def test_multi_knobs_change_only_our_answer_and_only_as_asked(knob):
    """Each knob is set after connect, so the SDK's connect-time Multi stays the default."""
    async def go():
        gw = WireGateway()
        await gw.start()
        ib, rows, ends, _ = await _multi_ib(gw)
        sdk_rid = rows[0][0]
        base = {(r[3], r[5]): r[4] for r in rows if r[0] == sdk_rid}
        try:
            setattr(gw, *{"drop_end": ("multi_drop_end", True), "delay_end": ("multi_end_delay_s", 1.0),
                          "foreign": ("multi_foreign_rows", True), "bad_account": ("multi_bad_row", "account"),
                          "bad_model": ("multi_bad_row", "model"), "late": ("multi_late_rows", True),
                          "settled": ("multi_settled", "20261229:1.0000000;20261230:-2.5000000"),
                          "omit": ("multi_omit", "SettledCashByDate-S"),
                          "conflict": ("multi_conflict", "$LEDGER-CashBalance")}[knob])
            await _ask(ib)
            ours, ended = _ours(rows), RID in [e for e, _ in ends]
            clean = [r for r in ours if (r[1], r[2]) == (ACCT, "")]
            if knob == "drop_end":
                await asyncio.sleep(0.6)
                assert len(ours) == 120 and RID not in [e for e, _ in ends]
            elif knob == "delay_end":
                assert len(ours) == 120 and not ended
                await asyncio.sleep(0.8)
                assert RID in [e for e, _ in ends]
            elif knob == "foreign":
                other = [r for r in rows if r[0] == RID + 1000]
                assert len(other) == 120 and RID + 1000 not in [e for e, _ in ends]
                assert {(r[3], r[5]): r[4] for r in other}[("NetLiquidation", "USD")] != base[("NetLiquidation", "USD")]
                assert len(ours) == 120 and {(r[3], r[5]): r[4] for r in ours} == base and ended
            elif knob in ("bad_account", "bad_model"):
                bad = [r for r in ours if (r[1], r[2]) != (ACCT, "")]
                want = ("U0000002", "") if knob == "bad_account" else (ACCT, "MODEL1")
                assert len(ours) == 121 and len(bad) == 1 and (bad[0][1], bad[0][2]) == want
                assert bad[0][3] == "NetLiquidation" and bad[0][4] != base[("NetLiquidation", "USD")]
                assert {(r[3], r[5]): r[4] for r in clean} == base and ended
            elif knob == "late":
                late = _ours(rows, ended=True)
                assert ended and len(_ours(rows, ended=False)) == 120 and len(late) == 9
                assert all(r[5] == "USD" and r[4] != base[(r[3], "USD")] for r in late)
            elif knob == "settled":
                usd = {r[3]: r[4] for r in ours if r[5] == "USD"}
                assert usd["SettledCashByDate"] == usd["SettledCashByDate-S"] == "20261229:1.0000000;20261230:-2.5000000"
                assert len(ours) == 120 and ended
            elif knob == "omit":
                assert len(ours) == 119 and ("SettledCashByDate-S", "USD") not in {(r[3], r[5]) for r in ours}
                assert ("SettledCashByDate-S", "BASE") in {(r[3], r[5]) for r in ours} and ended
            else:
                wallet = [r[4] for r in ours if (r[3], r[5]) == ("$LEDGER-CashBalance", "USD")]
                assert len(ours) == 121 and len(wallet) == 2 and len(set(wallet)) == 2 and ended
        finally:
            ib.disconnect()
            await gw.stop()
    _run(go())


def test_multi_knobs_refuse_unknown_values():
    for kw in ({"multi_bad_row": "currency"}, {"multi_omit": "NetLiquidation-S"}, {"multi_conflict": "Cushion"}):
        with pytest.raises(ValueError):
            WireGateway(**kw)


@real_sdk
def test_multi_on_the_legacy_cash_profile_is_unchanged():
    from tests.ibkr_mini_fake import proven_rows

    async def go():
        gw = WireGateway(profile="cash", multi_drop_end=True, multi_foreign_rows=True)
        await gw.start()
        ib, rows, ends, errors = await _multi_ib(gw)
        try:
            await _ask(ib, wait=0.2)
            ib.client.cancelAccountUpdatesMulti(RID)
            await asyncio.sleep(0.1)
            assert len(_ours(rows)) == len([v for v in proven_rows(ACCT) if v.account == ACCT])
            assert RID in [e for e, _ in ends] and not [r for r in rows if r[0] == RID + 1000]
            assert (-1, 2100) not in errors and gw.conns[0].multi == {}
        finally:
            ib.disconnect()
            await gw.stop()
    _run(go())
