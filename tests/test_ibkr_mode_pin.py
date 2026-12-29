"""Risk addendum 78a2c069 items 1-2; Security rulings 218be1e2 (paper regime + symmetric
admission tuple), dca98859 (keyed envelope binding, key custody) and plan r3 138f1dd5 (G5).

Synthetic fixtures only (U0000001 / DU0000001; synthetic keys). Every refusal is proven on
the production gated order path with real on-disk stores: nothing placed, no bracket group,
no reservation.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import hmac
import os
import re
from datetime import timedelta
from types import SimpleNamespace

import pytest

from stock_agent import stage2_pause
from stock_agent.broker import BrokerError
from stock_agent.ibkr import entry_fence, mode_pin
from stock_agent.ibkr import stage2_envelope as s2e
from stock_agent.ibkr import write_interlock as wil
from stock_agent.ibkr.orders_store import SqliteOrderStore
from tests.ibkr_mini_fake import proven_rows
from tests.ibkr_mode_pin_shim import TEST_LIVE_KEY, TEST_PAPER_KEY, bound_test_envelope
from tests.test_ibkr_equity import LIVE, PAPER, make, paper_marker, req, run
from tests.test_ibkr_equity import _gateway_marker  # noqa: F401 - autouse fixture
from tests.test_ibkr_stage2_bracket import _nothing_sent, _pause_action, _s2_client, _send, s2  # noqa: F401


# ------------------------------------------------------------------ the keyed binding

def test_the_keyed_fingerprint_is_domain_separated_hmac_sha256():
    want = hmac.new(TEST_LIVE_KEY, b"stage2-envelope:v1:LIVE:margin_no_borrow:4001:U0000001", hashlib.sha256).hexdigest()
    fp = mode_pin.keyed_fp(TEST_LIVE_KEY, allow_live=True, regime="margin_no_borrow", port=4001, account=LIVE)
    assert fp == "hmac-sha256:" + want and mode_pin.FP_RE.fullmatch(fp)
    others = {mode_pin.keyed_fp(TEST_PAPER_KEY, allow_live=True, regime="margin_no_borrow", port=4001, account=LIVE),
              mode_pin.keyed_fp(TEST_LIVE_KEY, allow_live=False, regime="cash", port=4001, account=LIVE),
              mode_pin.keyed_fp(TEST_LIVE_KEY, allow_live=True, regime="regt", port=4001, account=LIVE),
              mode_pin.keyed_fp(TEST_LIVE_KEY, allow_live=True, regime="margin_no_borrow", port=4002, account=LIVE),
              mode_pin.keyed_fp(TEST_LIVE_KEY, allow_live=True, regime="margin_no_borrow", port=4001, account="U0000002")}
    assert fp not in others and len(others) == 5
    assert mode_pin.fp_matches(fp, fp) and not mode_pin.fp_matches(fp.upper(), fp)
    assert not mode_pin.fp_matches(None, fp) and not mode_pin.fp_matches(fp[:-1], fp)
    for bad in (b"short", TEST_LIVE_KEY + b"x", "x" * 32):
        with pytest.raises(ValueError):
            mode_pin.keyed_fp(bad, allow_live=True, regime="margin_no_borrow", port=4001, account=LIVE)
    with pytest.raises(ValueError):
        mode_pin.keyed_fp(TEST_LIVE_KEY, allow_live=None, regime="cash", port=4001, account=LIVE)
    assert mode_pin.keys_distinct(TEST_LIVE_KEY, TEST_PAPER_KEY) and not mode_pin.keys_distinct(TEST_LIVE_KEY,
                                                                                                TEST_LIVE_KEY)


@pytest.mark.parametrize("kw,ok", [
    (dict(account_mode="live", account_regime="margin_no_borrow", endpoint_port=4001), True),
    (dict(account_mode="paper", account_regime="cash", endpoint_port=4002), True),
    (dict(account_mode="paper", account_regime="regt", endpoint_port=4002), True),
    (dict(account_mode="live", account_regime="regt", endpoint_port=4001), False),       # live: margin_no_borrow only
    (dict(account_mode="live", account_regime="cash", endpoint_port=4001), False),       # live cash: dropped 29 Dec
    (dict(account_mode="paper", account_regime="margin_no_borrow", endpoint_port=4002), False),  # never paper
    (dict(account_mode="paper", account_regime="portfolio", endpoint_port=4002), False),
    (dict(account_mode="paper", account_regime="", endpoint_port=4002), False),
    (dict(account_mode="live", account_regime="margin_no_borrow", endpoint_port=4002), False),       # cross-wired port
    (dict(account_mode="paper", account_regime="cash", endpoint_port=4001), False),
    (dict(account_mode="", account_regime="cash", endpoint_port=4001), False),
    (dict(account_mode="LIVE", account_regime="cash", endpoint_port=4001), False),
    (dict(account_mode="live", account_regime="margin_no_borrow", endpoint_port=4001, account_fp="hmac-sha256:" + "A" * 64),
     False),
    (dict(account_mode="live", account_regime="margin_no_borrow", endpoint_port=4001, account_fp="0" * 12), False),
    (dict(account_mode="live", account_regime="margin_no_borrow", endpoint_port=4001, epoch_id=""), False),
    (dict(account_mode="live", account_regime="margin_no_borrow", endpoint_port=4001, epoch_id="a b"), False),
])
def test_the_envelope_identity_shape(kw, ok):
    full = {"account_fp": "hmac-sha256:" + "0" * 64, "epoch_id": "e1", **kw}
    if ok:
        env = s2e.bind(s2e.STEPS[1], **full)
        assert s2e.from_dict(s2e.to_dict(env)) == env
    else:
        with pytest.raises(ValueError):
            s2e.bind(s2e.STEPS[1], **full)
        raw = dict(s2e.to_dict(bound_test_envelope()), **full)
        with pytest.raises(ValueError):
            s2e.from_dict(raw)


def test_an_unbound_or_pre_binding_envelope_is_never_loaded():
    raw = s2e.to_dict(bound_test_envelope())
    with pytest.raises(ValueError, match="not bound"):
        s2e.from_dict(s2e.to_dict(s2e.STEPS[1]))
    old = {k: v for k, v in raw.items() if k not in ("account_mode", "endpoint_port", "account_fp", "epoch_id")}
    with pytest.raises(ValueError, match="unexpected keys"):
        s2e.from_dict(old)                         # an envelope stored before this release
    with pytest.raises(ValueError):
        s2e.from_dict(dict(raw, endpoint_port="4001"))
    with pytest.raises(ValueError):
        s2e.validate(dataclasses.replace(s2e.STEPS[1], account_regime="regt"))   # unbound regt


# ------------------------------------------------------------------ the bracket path (live)

def _store_envelope(c, env):
    """A valid bound envelope through the store's audited operator action."""
    c.orders.fence_operator(by="operator", at=c.now(), envelope=s2e.to_dict(env))


def _store_raw_envelope(c, raw):
    """A stored envelope written as raw bytes (a tampered / hand-edited row)."""
    text = entry_fence.dump(dict(c.orders.fence_state(), envelope=raw))
    c.orders._db.execute("INSERT INTO entry_fence (id, state, at) VALUES (1,?,?) ON CONFLICT(id) DO UPDATE SET "
                         "state=excluded.state, at=excluded.at", (text, c.now().isoformat()))
    c.orders._db.commit()


@pytest.mark.parametrize("bad", [
    "copied_epoch", "copied_paper_envelope", "other_account_fp", "other_key_fp", "no_key", "unknown_mode",
    "broker_mode_unknown", "broker_says_paper", "endpoint_moved", "stale_generation", "no_epoch_row",
    "live_regt", "envelope_regime"])
def test_a_mode_pin_mismatch_refuses_the_bracket_before_any_write(tmp_path, monkeypatch, s2, bad):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        assert c.mode_pin_reason(c.stage2_envelope()) is None            # the clean baseline
        if bad == "copied_epoch":                   # the envelope (or its DB) moved to another epoch
            c.orders.put_state(wil.EPOCH_KEY, "another-epoch-0002", at=c.now())
        elif bad == "copied_paper_envelope":        # a paper envelope copied into the live store
            _store_raw_envelope(c, s2e.to_dict(bound_test_envelope(allow_live=False, regime="regt")))
        elif bad == "other_account_fp":                # (a copied row: set-envelope itself refuses it)
            _store_raw_envelope(c, s2e.to_dict(bound_test_envelope(account="U0000002")))
        elif bad == "other_key_fp":                 # bound with the paper key: never the live key
            fp = mode_pin.keyed_fp(TEST_PAPER_KEY, allow_live=True, regime="margin_no_borrow", port=4001, account=LIVE)
            _store_raw_envelope(c, dict(s2e.to_dict(bound_test_envelope()), account_fp=fp))
        elif bad == "no_key":
            def no_key(settings, data_dir):
                raise ValueError("the envelope key is missing or unreadable")
            monkeypatch.setattr(mode_pin, "KEY_PROVIDER", no_key)
        elif bad == "unknown_mode":
            c.settings = c.session.settings = dataclasses.replace(c.settings, allow_live=None)
        elif bad == "broker_mode_unknown":
            c.session.is_paper_account = None
        elif bad == "broker_says_paper":
            c.session.is_paper_account = True
        elif bad == "endpoint_moved":               # the socket is not on the pinned port
            ib.client.port = 4002
        elif bad == "stale_generation":             # a new connection generation: the permit is stale
            c.session._bump("synthetic reconnect")
            async def no_renewal():                  # no fresh proof arrives on the new generation
                return None
            c._renew_permit = no_renewal
            assert "not current" in c._bracket_admission("SPYX", 1, c.stage2_envelope())
        elif bad == "no_epoch_row":
            c.orders._db.execute("DELETE FROM adapter_state WHERE key=?", (wil.EPOCH_KEY,))
            c.orders._db.commit()
        elif bad == "live_regt":
            c.settings = c.session.settings = dataclasses.replace(c.settings, expected_regime="regt")
        elif bad == "envelope_regime":
            _store_raw_envelope(c, dict(s2e.to_dict(bound_test_envelope()), account_regime="regt"))
        with pytest.raises(BrokerError, match="refused|not sent|read-only|held"):
            await _send(c)
        assert _nothing_sent(ib, c, s2)
        env = c.stage2_envelope()
        why = c._bracket_admission("SPYX", 1, env) if env is not None else "no envelope"
        assert why                                   # the admission itself refuses, too
        await c.aclose()
    run(go())


def test_a_mismatch_found_right_before_the_first_frame_still_sends_nothing(tmp_path, monkeypatch, s2):
    """The admission (with the mode pin) re-runs right before the first frame."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        orig, n = c.mode_pin_reason, []

        def second_call_moves(env):
            n.append(1)
            if len(n) == 2:
                ib.client.port = 4002
            return orig(env)
        c.mode_pin_reason = second_call_moves
        with pytest.raises(BrokerError, match="connected endpoint"):
            await _send(c)
        assert _nothing_sent(ib, c, s2) and len(n) == 2
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ the bracket path (paper)

async def _paper_client(tmp_path, monkeypatch, *, regime="regt", stream="regt", env_regime=None):
    monkeypatch.setattr(entry_fence, "STAGE_CAP", 2)
    epoch = tmp_path / "data-ibkr-stage2-2027-01-04"
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(stage2_pause, "ROOT", tmp_path)
    monkeypatch.setattr(stage2_pause, "ORDER_DB", "orders.sqlite3")
    monkeypatch.setattr(stage2_pause, "_stopped", lambda: None)
    paper_marker(monkeypatch)
    ib, c = make((PAPER,), pin=PAPER, allow=False)
    ib.values = [v if v.tag != "TradingType-S" else dataclasses.replace(v, value=stream) for v in proven_rows(PAPER)]
    epoch.mkdir()
    c.orders = SqliteOrderStore(epoch / "orders.sqlite3")
    c.settings = c.session.settings = dataclasses.replace(c.settings, port=4002, expected_regime=regime, entry_stage=2)
    ib.positions = []
    assert await c.connect()
    await c.get_account()
    # the conftest seeds every new test store with the live test envelope; a paper DB starts
    # with its own (replaced as a row: set-envelope itself never changes a stored identity)
    _store_raw_envelope(c, s2e.to_dict(bound_test_envelope(allow_live=False, regime=env_regime or regime, account=PAPER)))
    await c.entry_stage_action(by="operator", set_stage=2)
    assert _pause_action(epoch, "install-hold", "--install-id", "test-install") == 0
    end = (stage2_pause._now() + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert _pause_action(epoch, "release", "--expires", end) == 0
    c.reconcile_freeze_reason = lambda: None
    c.order_state_unknown_reason = lambda: None
    c.reconcile_symbol_block = lambda symbol, con_id=0: None
    return ib, c


@pytest.mark.parametrize("regime", ["cash", "regt"])
def test_a_paper_bracket_on_the_pinned_regime_uses_the_production_path(tmp_path, monkeypatch, s2, regime):
    async def go():
        ib, c = await _paper_client(tmp_path, monkeypatch, regime=regime, stream=regime)
        assert c.writable and c.stage2_enabled() and c.mode_pin_reason(c.stage2_envelope()) is None
        await _send(c)
        legs = [o for _c, o in ib.placed]
        assert [(o.action, o.orderType, o.tif, o.transmit, o.totalQuantity) for o in legs] == [
            ("BUY", "LMT", "DAY", False, 1), ("SELL", "STP", "GTC", True, 1)]
        await c.aclose()
    run(go())


@pytest.mark.parametrize("regime,stream,env_regime,why", [
    ("regt", "cash", None, "TradingType-S is cash"),                  # broker evidence differs: no adoption
    ("cash", "regt", None, "TradingType-S is regt"),
    ("regt", "regt", "cash", "regime is not the pinned"),            # the envelope pins another regime
    ("regt", None, None, "TradingType-S is unknown"),
])
def test_a_paper_regime_mismatch_refuses_before_any_write(tmp_path, monkeypatch, s2, regime, stream, env_regime,
                                                          why):
    async def go():
        ib, c = await _paper_client(tmp_path, monkeypatch, regime=regime, stream=stream or "regt",
                                    env_regime=env_regime)
        if stream is None:
            monkeypatch.setattr(c.stream, "regime", lambda: None)
        with pytest.raises(BrokerError, match="stage 2 entry refused"):
            await _send(c)
        assert why in (c.mode_pin_reason(c.stage2_envelope()) or "")
        assert _nothing_sent(ib, c, s2)
        await c.aclose()
    run(go())


def test_a_live_envelope_copied_into_a_paper_store_refuses(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _paper_client(tmp_path, monkeypatch, regime="cash", stream="cash")
        _store_raw_envelope(c, s2e.to_dict(bound_test_envelope()))         # live, U0000001, 4001 (copied row)
        with pytest.raises(BrokerError, match="stage 2 entry refused"):
            await _send(c)
        assert "not bound to paper mode" in c.mode_pin_reason(c.stage2_envelope())
        assert _nothing_sent(ib, c, s2)
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ bootstrap admission binding

def test_the_bootstrap_binding_carries_the_mode_and_regime(tmp_path, monkeypatch):
    _ib, live = make()
    live.orders = SqliteOrderStore(tmp_path / "orders.sqlite3")
    assert live.bootstrap_binding()["allow_live"] is True and live.bootstrap_binding()["expected_regime"] == "margin_no_borrow"
    paper_marker(monkeypatch)
    _ib, paper = make((PAPER,), pin=PAPER, allow=False)
    paper.orders = live.orders
    b = paper.bootstrap_binding()
    assert b["allow_live"] is False and b["account_fp"] != live.bootstrap_binding()["account_fp"]
    paper.settings = dataclasses.replace(paper.settings, expected_regime="regt")
    assert paper.bootstrap_binding()["expected_regime"] == "regt"
    paper.settings = dataclasses.replace(paper.settings, allow_live=None)
    assert paper.bootstrap_binding()["allow_live"] is None           # unknown: never matches a record


@pytest.mark.parametrize("change", ["allow_live", "expected_regime", "both"])
def test_a_bootstrap_clear_from_the_other_mode_or_regime_is_not_admitted(tmp_path, change):
    """Security 218be1e2 s.2(3): a clear made for one mode / regime never validates in another,
    refused before any proof read or write."""
    async def go():
        ib, c = make()
        c.orders = SqliteOrderStore(tmp_path / "orders.sqlite3")
        bind = dict(c.bootstrap_binding())
        if change in ("allow_live", "both"):
            bind["allow_live"] = False
        if change in ("expected_regime", "both"):
            bind["expected_regime"] = "regt"
        why, proof = await c._admission_check({"binding": bind})
        assert why == "the bootstrap clear was made for another data dir, account, endpoint or build" and proof == {}
        assert ib.placed == [] and ib.cancelled == []
        await c.aclose()
    run(go())


@pytest.mark.parametrize("flag,allow,want", [(True, True, "pinned live account"), (None, True, "pinned live account"),
                                             (False, False, "pinned paper account"),
                                             (None, False, "pinned paper account")])
def test_the_admission_needs_the_broker_flag_to_be_exactly_the_mode(tmp_path, monkeypatch, flag, allow, want):
    """client.py admission line: is_paper_account is (not allow_live), strictly; None never passes."""
    async def go():
        if allow is False:
            paper_marker(monkeypatch)
        acct = LIVE if allow else PAPER
        ib, c = make((acct,), pin=acct, allow=allow)
        c.settings = c.session.settings = dataclasses.replace(c.settings, port=4001 if allow else 4002)
        c.orders = SqliteOrderStore(tmp_path / "orders.sqlite3")
        assert await c.connect()
        monkeypatch.setattr(wil, "provenance_expired", lambda rec, now: None)
        monkeypatch.setattr(wil, "never_admitted", lambda db, rec: [])
        c.session.is_paper_account = flag
        why, proof = await c._admission_check({"binding": dict(c.bootstrap_binding())})
        assert want in why and proof == {}
        assert ib.placed == [] and ib.cancelled == []
        await c.aclose()
    run(go())


def test_the_admission_refuses_an_endpoint_fallback(tmp_path, monkeypatch):
    async def go():
        ib, c = make()
        c.orders = SqliteOrderStore(tmp_path / "orders.sqlite3")
        assert await c.connect()
        monkeypatch.setattr(wil, "provenance_expired", lambda rec, now: None)
        monkeypatch.setattr(wil, "never_admitted", lambda db, rec: [])
        ib.client.port = 4002
        why, proof = await c._admission_check({"binding": dict(c.bootstrap_binding())})
        assert "connected endpoint" in why and proof == {}
        assert ib.placed == [] and ib.cancelled == []
        await c.aclose()
    run(go())


# ------------------------------------------------------------------ key custody (real loader)

def _key_file(path, *, mode=0o400, text=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text if text is not None else TEST_LIVE_KEY.hex() + "\n")
    os.chmod(path, mode)
    return path


@pytest.fixture
def key_paths(tmp_path, monkeypatch):
    """The fixed key locations moved under tmp, owned by this test's uid (production: root)."""
    etc = tmp_path / "etc"
    live, paper = etc / "ibkr-stage2" / "envelope-hmac.key", etc / "ibkr-stage2-paper" / "envelope-hmac.key"
    monkeypatch.setattr(mode_pin, "LIVE_KEY_FILE", live)
    monkeypatch.setattr(mode_pin, "PAPER_KEY_FILE", paper)
    monkeypatch.setattr(mode_pin, "CREDENTIALS_ROOT", tmp_path / "run" / "credentials")
    monkeypatch.setattr(mode_pin, "KEY_OWNER_UID", os.geteuid())
    return SimpleNamespace(live=live, paper=paper, root=tmp_path, data=tmp_path / "data", checkout=tmp_path / "repo")


def _load(p, k, *, allow_live=True, environ=None):
    return mode_pin.load_key(str(p), allow_live=allow_live, data_dir=k.data, environ=environ or {},
                             checkout=k.checkout)


@pytest.mark.real_mode_pin
def test_the_live_key_loads_only_from_its_exact_root_0400_file(key_paths):
    k = key_paths
    assert _load(_key_file(k.live), k) == TEST_LIVE_KEY
    os.chmod(k.live, 0o440)
    with pytest.raises(ValueError, match="wrong owner or permissions"):
        _load(k.live, k)                                         # live is exactly 0400
    os.chmod(k.live, 0o400)
    with pytest.raises(ValueError, match="approved live key location"):
        _load(_key_file(k.paper), k)                             # the paper key in live mode
    with pytest.raises(ValueError, match="unknown mode"):
        _load(k.live, k, allow_live=None)


@pytest.mark.real_mode_pin
@pytest.mark.parametrize("bad", ["symlink", "dir_symlink", "hardlink", "world", "group_write", "owner_write",
                                 "content_upper", "content_short", "content_long", "missing", "relative",
                                 "in_data_dir", "in_checkout", "other_owner"])
def test_an_unsound_key_file_refuses(key_paths, monkeypatch, bad):
    k = key_paths
    p = _key_file(k.live)
    if bad == "symlink":
        os.unlink(p)
        real = _key_file(k.root / "elsewhere.key")
        os.symlink(real, p)
    elif bad == "dir_symlink":
        real_dir = k.root / "realdir"
        _key_file(real_dir / "envelope-hmac.key")
        os.unlink(p)
        os.rmdir(p.parent)
        os.symlink(real_dir, p.parent)
    elif bad == "hardlink":
        os.link(p, k.root / "second-link")
    elif bad == "world":
        os.chmod(p, 0o404)
    elif bad == "group_write":
        os.chmod(p, 0o420)
    elif bad == "owner_write":
        os.chmod(p, 0o600)
    elif bad.startswith("content"):
        os.chmod(p, 0o600)
        p.write_text({"content_upper": TEST_LIVE_KEY.hex().upper(), "content_short": "ab" * 31,
                      "content_long": TEST_LIVE_KEY.hex() + "00"}[bad])
        os.chmod(p, 0o400)
    elif bad == "missing":
        os.unlink(p)
    elif bad == "relative":
        p = "etc/ibkr-stage2/envelope-hmac.key"
    elif bad in ("in_data_dir", "in_checkout"):
        target = k.data if bad == "in_data_dir" else k.checkout
        monkeypatch.setattr(mode_pin, "LIVE_KEY_FILE", target / "envelope-hmac.key")
        p = _key_file(target / "envelope-hmac.key")
    elif bad == "other_owner":
        monkeypatch.setattr(mode_pin, "KEY_OWNER_UID", os.geteuid() + 1)
    with pytest.raises(ValueError):
        _load(p, k)


@pytest.mark.real_mode_pin
def test_the_paper_key_file_and_a_verified_systemd_credential_copy(key_paths, monkeypatch):
    k = key_paths
    pk = _key_file(k.paper, mode=0o440, text=TEST_PAPER_KEY.hex())
    assert _load(pk, k, allow_live=False) == TEST_PAPER_KEY
    with pytest.raises(ValueError, match="approved paper key location"):
        _load(_key_file(k.live), k, allow_live=False)            # the live key in paper mode
    cred_dir = k.root / "run" / "credentials" / "stock-agent-paper.service"
    cred = _key_file(cred_dir / "envelope_hmac_key", text=TEST_PAPER_KEY.hex())
    env = {"CREDENTIALS_DIRECTORY": str(cred_dir)}
    assert _load(cred, k, allow_live=False, environ=env) == TEST_PAPER_KEY
    os.chmod(cred, 0o444)
    with pytest.raises(ValueError):
        _load(cred, k, allow_live=False, environ=env)            # world-readable copy
    os.chmod(cred, 0o400)
    with pytest.raises(ValueError, match="approved live key location"):
        _load(cred, k, allow_live=True, environ=env)             # never the live key
    rogue = _key_file(k.root / "tmp" / "creds" / "envelope_hmac_key", text=TEST_PAPER_KEY.hex())
    with pytest.raises(ValueError, match="approved paper key location"):
        _load(rogue, k, allow_live=False, environ={"CREDENTIALS_DIRECTORY": str(rogue.parent)})
    with pytest.raises(ValueError, match="approved paper key location"):
        _load(cred, k, allow_live=False, environ={})             # no credential directory announced


@pytest.mark.real_mode_pin
def test_the_default_provider_needs_an_explicit_paper_key_file(key_paths, monkeypatch):
    k = key_paths
    _key_file(k.live)
    live = SimpleNamespace(allow_live=True, stage2_envelope_key_file="")
    assert mode_pin.default_key_file(live) == str(k.live)
    paper = SimpleNamespace(allow_live=False, stage2_envelope_key_file="")
    assert mode_pin.default_key_file(paper) is None
    with pytest.raises(ValueError, match="not an absolute path"):
        mode_pin.envelope_key(paper, str(k.data))
    assert mode_pin.envelope_key(live, str(k.data)) == TEST_LIVE_KEY


@pytest.mark.real_mode_pin
def test_without_the_test_key_the_live_bracket_refuses(tmp_path, monkeypatch, s2):
    """The production provider and no key on this host: the mode pin refuses (fail closed)."""
    monkeypatch.setattr(mode_pin, "LIVE_KEY_FILE", tmp_path / "absent" / "envelope-hmac.key")

    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        with pytest.raises(BrokerError, match="stage 2 entry refused"):
            await _send(c)
        assert "envelope binding cannot be checked" in c.mode_pin_reason(c.stage2_envelope())
        assert _nothing_sent(ib, c, s2)
        await c.aclose()
    run(go())



# --- lead rulings 12-28: one strict fingerprint reader; identity written once --------------

def test_fp_hex_is_the_one_strict_reader():
    hexd = "0123456789abcdef" * 4
    assert mode_pin.fp_hex("hmac-sha256:" + hexd) == hexd
    assert s2e.account_fp_hex("hmac-sha256:" + hexd) == hexd
    for bad in (hexd, "HMAC-SHA256:" + hexd, "hmac-sha256:" + hexd.upper(), "hmac-sha256:" + hexd[:-1],
                "hmac-sha256:" + hexd + "0", " hmac-sha256:" + hexd, "hmac-sha256:" + hexd + "\n",
                "hmac-sha256: " + hexd[1:], "", None, b"hmac-sha256:" + hexd.encode(), 0):
        with pytest.raises(ValueError, match="not hmac-sha256"):
            mode_pin.fp_hex(bad)
    with pytest.raises(ValueError, match="account_fp must be"):
        s2e.bind(s2e.for_step(1), account_mode="live", account_regime="margin_no_borrow", endpoint_port=4001,
                 account_fp="hmac-sha256:" + hexd.upper(), epoch_id="e1")


@pytest.mark.parametrize("field,value", [
    ("account_mode", "paper"), ("account_regime", "regt"), ("endpoint_port", 4002),
    ("account_fp", "hmac-sha256:" + "f" * 64), ("epoch_id", "another-epoch-0002"),
])
def test_set_envelope_never_changes_a_stored_identity(tmp_path, field, value):
    store = SqliteOrderStore(tmp_path / "orders.sqlite3")
    now = __import__("datetime").datetime(2026, 12, 28, 8, 0, tzinfo=__import__("datetime").timezone.utc)
    first = bound_test_envelope(step=1)
    store.fence_operator(by="operator", at=now, envelope=s2e.to_dict(first))    # fresh DB: written once
    store.fence_operator(by="operator", at=now, envelope=s2e.to_dict(bound_test_envelope(step=2)))  # ramp ok
    assert s2e.from_dict(store.fence_state()["envelope"]).step == 2
    if field in ("account_mode", "endpoint_port"):           # a valid other identity (paper tuple)
        other = bound_test_envelope(step=2, allow_live=False, regime="regt", account=PAPER)
    else:
        other = dataclasses.replace(bound_test_envelope(step=2), **{field: value})
        if field == "account_regime":
            other = dataclasses.replace(other, account_mode="paper", endpoint_port=4002)
    other = s2e.validate(other)
    assert field in s2e.identity_change(first, other)
    with pytest.raises(ValueError, match="identity is fixed"):
        store.fence_operator(by="operator", at=now, envelope=s2e.to_dict(other))
    kept = s2e.from_dict(store.fence_state()["envelope"])
    assert s2e.identity_change(first, kept) == [] and kept.step == 2       # nothing written


def test_the_dress_binds_the_mode_its_pinned_tuple_can_only_run_in():
    """The dress rehearsal process is forced read-only; its bootstrap clear binds the bot's
    mode from the pinned account + endpoint + regime, so a paper clear never validates live."""
    f = mode_pin.intended_allow_live
    assert f(account=LIVE, host="127.0.0.1", port=4001, regime="margin_no_borrow") is True
    assert f(account=PAPER, host="127.0.0.1", port=4002, regime="regt") is False
    assert f(account=PAPER, host="127.0.0.1", port=4002, regime="cash") is False
    for acct, port, regime in ((LIVE, 4001, "regt"), (LIVE, 4002, "margin_no_borrow"), (PAPER, 4001, "cash"),
                               (PAPER, 4002, "portfolio"), ("", 4001, "margin_no_borrow"),
                               ("DF0000001", 4002, "cash"),
                               (LIVE, 4001, "cash"), (PAPER, 4002, "margin_no_borrow")):   # 29 Dec: neither
        assert f(account=acct, host="127.0.0.1", port=port, regime=regime) is None
    assert f(account=LIVE, host="localhost", port=4001, regime="margin_no_borrow") is None



# --- Risk (12-28) on the fail-closed live regime: durable all-writes hold + critical page ----

def _latched_durably(c):
    rec, _ = wil.read_record(wil.interlock_path(c.orders))
    return isinstance(rec, dict) and wil.all_writes_held(rec) and c.durable_hold_verified()


def _fixed_pages(seen, text):
    crit = [s for s in seen if s[0] == "critical" and text in s[1] + " " + s[2]]
    for _lvl, title, body in crit:
        assert LIVE not in title + body and not re.search(r"\d+\.\d\d", title + body)
    return crit


@pytest.mark.parametrize("regime", ["", "regt", "portfolio", "cash", "STKNOPT"])
def test_a_live_pin_other_than_margin_no_borrow_latches_every_write_durably_and_pages(tmp_path, monkeypatch, s2, regime):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        seen = []
        c.session.alert = lambda level, title, body, key: seen.append((level, title, body))
        c.settings = c.session.settings = dataclasses.replace(c.settings, expected_regime=regime)
        for op, reducing in (("submit", False), ("cancel", True), ("modify_stop", True)):   # entries, cancels, stops
            with pytest.raises(BrokerError, match="live mode needs IBKR_EXPECTED_REGIME margin_no_borrow"):
                c.session.require_write(op, risk_reducing=reducing)
        with pytest.raises(BrokerError, match="live mode needs IBKR_EXPECTED_REGIME margin_no_borrow"):
            await _send(c)
        assert _nothing_sent(ib, c, s2) and ib.cancelled == []
        assert _latched_durably(c)                                   # survives a restart (sticky HELD)
        assert _fixed_pages(seen, "live mode needs IBKR_EXPECTED_REGIME margin_no_borrow")
        c.settings = c.session.settings = dataclasses.replace(c.settings, expected_regime="margin_no_borrow")
        with pytest.raises(BrokerError, match="every write held"):  # never cleared in-process
            c.session.require_write("cancel", risk_reducing=True)
        await c.aclose()
    run(go())


_LIVE_SWITCHES = dict(MARGIN_ENABLED=False, OPTIONS_ENABLED=False, OPTIONS_DESK_ENABLED=False, OPTIONS_MODE="off")


@pytest.mark.parametrize("key,value,why", [
    ("MARGIN_ENABLED", True, "MARGIN_ENABLED false"),
    ("MARGIN_ENABLED", None, "MARGIN_ENABLED false"),
    ("OPTIONS_ENABLED", True, "OPTIONS_ENABLED false"),
    ("OPTIONS_ENABLED", 0, "OPTIONS_ENABLED false"),               # strictly False, not falsy
    ("OPTIONS_DESK_ENABLED", True, "OPTIONS_DESK_ENABLED false"),
    ("OPTIONS_DESK_ENABLED", None, "OPTIONS_DESK_ENABLED false"),
    ("OPTIONS_MODE", "defined_risk", "OPTIONS_MODE off"),
    ("OPTIONS_MODE", "close_only", "OPTIONS_MODE off"),
    ("OPTIONS_MODE", "OFF", "OPTIONS_MODE off"),                    # exactly "off"
])
def test_a_live_margin_no_borrow_config_that_could_borrow_or_trade_options_latches_every_write(
        tmp_path, monkeypatch, s2, key, value, why):
    """Lead 29 Dec 2026 (Risk rule, ruling A): under the live pin the client veto latches
    every write (entries, cancels, stops; durable, paged) unless MARGIN_ENABLED,
    OPTIONS_ENABLED and OPTIONS_DESK_ENABLED are strictly False and OPTIONS_MODE is "off".
    A patched Config cannot walk around it."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        seen = []
        c.session.alert = lambda level, title, body, key: seen.append((level, title, body))
        c.config = SimpleNamespace(**{**_LIVE_SWITCHES, key: value})
        for op, reducing in (("submit", False), ("cancel", True), ("modify_stop", True)):
            with pytest.raises(BrokerError, match=why):
                c.session.require_write(op, risk_reducing=reducing)
        with pytest.raises(BrokerError, match=why):
            await _send(c)
        assert _nothing_sent(ib, c, s2) and ib.cancelled == []
        assert _latched_durably(c)
        assert _fixed_pages(seen, why)
        c.config = SimpleNamespace(**_LIVE_SWITCHES)
        with pytest.raises(BrokerError, match="every write held"):  # never cleared in-process
            c.session.require_write("cancel", risk_reducing=True)
        await c.aclose()
    run(go())


def test_a_live_config_missing_an_options_switch_latches(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        c.session.alert = lambda *a, **k: None
        c.config = SimpleNamespace(MARGIN_ENABLED=False, OPTIONS_ENABLED=False, OPTIONS_MODE="off")
        with pytest.raises(BrokerError, match="OPTIONS_DESK_ENABLED false"):
            c.session.require_write("cancel", risk_reducing=True)
        await c.aclose()
    run(go())


@pytest.mark.parametrize("drift", ["REGT", "PORTFOLIO", "CASH", "conflict", "missing"])
def test_a_live_broker_regime_drift_latches_every_write_durably_and_pages(tmp_path, monkeypatch, s2, drift):
    """The broker's TradingType-S readback, not only the pin: drifted, conflicting or missing
    after a completed account download = the same durable all-writes hold."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        seen = []
        c.session.alert = lambda level, title, body, key: seen.append((level, title, body))
        a = c.stream._pinned()
        assert a.download_done and a.regime == "margin_no_borrow"
        if drift == "conflict":
            a.regime_conflict = True
        elif drift == "missing":
            a.regime = None
        else:
            a.regime = drift.lower()
        with pytest.raises(BrokerError, match="TradingType-S readback is not the pinned regime"):
            c.session.require_write("cancel", risk_reducing=True)
        with pytest.raises(BrokerError):
            await _send(c)
        assert _nothing_sent(ib, c, s2) and ib.cancelled == []
        assert _latched_durably(c)
        assert _fixed_pages(seen, "TradingType-S readback is not the pinned regime")
        await c.aclose()
    run(go())


def test_a_live_broker_regime_drift_seen_by_the_account_refresh_latches(tmp_path, monkeypatch, s2):
    """No write attempted: the account refresh itself latches on a drifted readback."""
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        ib.values = [v if v.tag != "TradingType-S" else dataclasses.replace(v, value="REGT") for v in ib.values]
        c.stream._pinned().regime = "regt"                     # the streamed readback drifted
        assert c._all_writes_latch is None
        try:
            await c.get_account()
        except BrokerError:
            pass                                               # the refresh may refuse; the latch is the point
        assert _latched_durably(c)
        with pytest.raises(BrokerError, match="every write held"):
            c.session.require_write("cancel", risk_reducing=True)
        assert ib.cancelled == []
        await c.aclose()
    run(go())


def test_a_live_regime_not_yet_proven_on_this_connection_refuses_without_latching(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _s2_client(tmp_path, monkeypatch)
        for cb in c.session.on_connecting:                       # a new connection: no download yet
            cb()
        with pytest.raises(BrokerError, match="not yet proven on this connection"):
            c.session.require_write("cancel", risk_reducing=True)
        assert c._all_writes_latch is None and ib.cancelled == []
        await c.aclose()
    run(go())


def test_paper_regt_is_not_touched_by_the_live_regime_hold(tmp_path, monkeypatch, s2):
    async def go():
        ib, c = await _paper_client(tmp_path, monkeypatch, regime="regt", stream="regt")
        assert c._live_regime_veto(True) is None and c._all_writes_latch is None
        await c.aclose()
    run(go())


# --- Risk ruling (28 Dec, final): the live regime clocks ---
# Q1: one 240 s unproven window from connect / entry into the unproven state.
# Q2 (option B): a once-valid proof older than 240 s refuses without a latch; 420 s latches.
# Q3: independent of the identity/tuple gate. Q4: a new window only after a genuine proof.

def _clock(c):
    """Advance the session's monotonic clock by hand (both clocks and the heartbeat use it)."""
    real = c.session._mono
    c.offset = 0.0
    c.session._mono = lambda: real() + c.offset


def _connect_attempt(c):
    """What every (re)connect attempt runs before the socket opens (session.on_connecting):
    the stream resets (nothing from before counts) and the unproven state is entered."""
    for cb in c.session.on_connecting:
        cb()


def _never_proven(c):
    """A process that has not yet seen a proof (the state before its first connect)."""
    c._regime_proven_at = None
    c._regime_window_t0 = None


def _prove(c, saved):
    """A fresh, complete, matching cash proof on the CURRENT connection: the pinned account's
    download (with its TradingType-S cash) ended and an advancing heartbeat just arrived."""
    c.stream._accts = {k: dataclasses.replace(v) if dataclasses.is_dataclass(v) else v for k, v in saved.items()}
    c.stream._beat_at = c.session._mono()


async def _window_client(tmp_path, monkeypatch):
    ib, c = await _s2_client(tmp_path, monkeypatch)
    _clock(c)
    seen = []
    c.session.alert = lambda level, title, body, key: seen.append((level, title, body))
    c.stream._beat_at = c.session._mono()
    c._live_regime_tick()
    assert c._all_writes_latch is None and c._regime_proven_at is not None   # a normal connect
    return ib, c, seen, dict(c.stream._accts)


def _no_hold_row(c):
    rec, _ = wil.read_record(wil.interlock_path(c.orders))
    return c._all_writes_latch is None and not (isinstance(rec, dict) and wil.all_writes_held(rec))


def test_the_regime_bounds_are_the_reviewed_constants():
    from stock_agent.ibkr import account_proof
    from stock_agent.ibkr.client import IbkrClient
    assert IbkrClient.LIVE_REGIME_WINDOW_S == account_proof.HEARTBEAT_S == 240.0
    assert IbkrClient.LIVE_REGIME_STALE_LATCH_S == 420.0


def test_the_window_starts_at_connect_not_at_a_later_tick_or_write(tmp_path, monkeypatch, s2):
    """Q1: stamped by the connect attempt itself; nothing observes it until 241 s later."""
    async def go():
        ib, c, seen, _saved = await _window_client(tmp_path, monkeypatch)
        _never_proven(c)
        c.offset = 5.0
        _connect_attempt(c)
        assert c._regime_window_t0 == pytest.approx(c.session._mono(), abs=0.5)
        c.offset = 5.0 + c.LIVE_REGIME_WINDOW_S + 1             # no tick or write in between
        c._live_regime_tick()                                  # the first observation latches
        assert _latched_durably(c) and "not proven within" in c._all_writes_latch
        await c.aclose()
    run(go())


def test_a_window_timeout_with_no_write_attempted_latches_durably_and_pages(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, seen, _saved = await _window_client(tmp_path, monkeypatch)
        _never_proven(c)
        _connect_attempt(c)
        c._live_regime_tick()                                  # inside the window: refused, not latched
        with pytest.raises(BrokerError, match="not yet proven on this connection"):
            c.session.require_write("cancel", risk_reducing=True)
        assert _no_hold_row(c)
        c.offset += c.LIVE_REGIME_WINDOW_S + 1
        c._live_regime_tick()                                  # timer tick only: no write attempted
        assert _latched_durably(c) and "not proven within" in c._all_writes_latch
        assert len(_fixed_pages(seen, "not proven within the account heartbeat bound")) == 1
        assert _nothing_sent(ib, c, s2) and ib.cancelled == []
        await c.aclose()
    run(go())


def test_never_proven_reconnects_keep_the_original_deadline(tmp_path, monkeypatch, s2):
    """Q4: a continuous unproven episode (never any proof) keeps its first deadline."""
    async def go():
        ib, c, seen, _saved = await _window_client(tmp_path, monkeypatch)
        _never_proven(c)
        _connect_attempt(c)
        for _ in range(4):                                     # a reconnect storm
            c.offset += 50
            c.session._bump("synthetic reconnect")
            _connect_attempt(c)
            c._live_regime_tick()
            assert c._all_writes_latch is None
        c.offset += c.LIVE_REGIME_WINDOW_S - 200 + 1           # 241 s after the FIRST connect
        c._live_regime_tick()
        assert _latched_durably(c) and "not proven within" in c._all_writes_latch
        await c.aclose()
    run(go())


def test_a_proven_connection_then_a_reconnect_opens_a_new_window(tmp_path, monkeypatch, s2):
    """Q4: after a genuinely proven connection a later reconnect starts a fresh window."""
    async def go():
        ib, c, seen, saved = await _window_client(tmp_path, monkeypatch)
        c.offset = 100.0
        _prove(c, saved)
        c._live_regime_tick()
        assert c._regime_window_t0 is None
        c.offset = 200.0
        _connect_attempt(c)                                    # a new window from 200 s
        assert c._regime_window_t0 == pytest.approx(c.session._mono(), abs=0.5)
        c.offset = 300.0
        _prove(c, saved)                                       # proven on the new connection in time
        c._live_regime_tick()
        assert c._all_writes_latch is None and c._regime_window_t0 is None
        c.session.require_write("cancel", risk_reducing=True)
        await c.aclose()
    run(go())


def test_a_late_proof_after_the_latch_never_clears_it(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, seen, saved = await _window_client(tmp_path, monkeypatch)
        _never_proven(c)
        _connect_attempt(c)
        c.offset += c.LIVE_REGIME_WINDOW_S + 1
        c._live_regime_tick()
        held = c._all_writes_latch
        assert held is not None
        _prove(c, saved)                                       # the proof arrives late
        c._live_regime_tick()
        assert c._all_writes_latch == held and _latched_durably(c)
        with pytest.raises(BrokerError, match="every write held"):
            c.session.require_write("cancel", risk_reducing=True)
        assert ib.cancelled == []
        await c.aclose()
    run(go())


def test_stale_at_241_s_refuses_without_a_latch_or_hold_row(tmp_path, monkeypatch, s2):
    """Q2 option B: a once-valid proof older than 240 s refuses every write, exits too."""
    async def go():
        ib, c, seen, _saved = await _window_client(tmp_path, monkeypatch)
        c.offset = 241.0
        c._live_regime_tick()
        with pytest.raises(BrokerError, match="older than the account heartbeat bound"):
            c.session.require_write("cancel", risk_reducing=True)
        with pytest.raises(BrokerError, match="older than the account heartbeat bound"):
            c.session.require_write("submit")
        assert _no_hold_row(c) and _fixed_pages(seen, "every write held") == []
        assert ib.cancelled == []
        await c.aclose()
    run(go())


def test_a_fresh_cash_proof_at_300_s_lifts_only_the_transient_veto(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, seen, saved = await _window_client(tmp_path, monkeypatch)
        c.session.entry_blocks["other_hold"] = "a different hold"   # another hold stays put
        c.offset = 241.0
        with pytest.raises(BrokerError, match="older than the account heartbeat bound"):
            c.session.require_write("cancel", risk_reducing=True)
        c.offset = 300.0
        _prove(c, saved)
        c._live_regime_tick()
        assert c._live_regime_veto(False) is None and _no_hold_row(c)
        c.session.require_write("cancel", risk_reducing=True)  # writes allowed again
        assert c.session.entry_blocks["other_hold"] == "a different hold"
        with pytest.raises(BrokerError, match="a different hold"):
            c.session.require_write("submit")                  # the other hold still refuses
        c.offset = 300.0 + c.LIVE_REGIME_STALE_LATCH_S - 1     # the stale clock restarted at 300 s
        c._live_regime_tick()
        assert c._all_writes_latch is None
        await c.aclose()
    run(go())


def test_an_incomplete_or_other_account_proof_does_not_lift_the_veto(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, seen, saved = await _window_client(tmp_path, monkeypatch)
        c.offset = 241.0
        _connect_attempt(c)                                    # a new connection, not yet proven
        c.offset = 300.0
        c.stream._beat_at = c.session._mono()                  # a heartbeat but no download end
        assert c._live_regime_veto(False) is not None
        with pytest.raises(BrokerError, match="not yet proven"):
            c.session.require_write("cancel", risk_reducing=True)
        other = {"U0000009": v for v in saved.values()}        # another account's complete download
        c.stream._accts = other
        assert c._live_regime_veto(False) is not None
        with pytest.raises(BrokerError, match="not yet proven"):
            c.session.require_write("cancel", risk_reducing=True)
        assert _no_hold_row(c) and ib.cancelled == []
        await c.aclose()
    run(go())


def test_stale_at_421_s_with_no_write_latches_and_pages_once(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, seen, _saved = await _window_client(tmp_path, monkeypatch)
        c.offset = 300.0
        c._live_regime_tick()
        assert c._all_writes_latch is None
        c.offset = c.LIVE_REGIME_STALE_LATCH_S + 1
        c._live_regime_tick()                                  # no write attempted
        c._live_regime_tick()
        assert _latched_durably(c) and "proof went stale" in c._all_writes_latch
        assert len(_fixed_pages(seen, "proof went stale")) == 1
        assert ib.cancelled == []
        await c.aclose()
    run(go())


def test_a_reconnect_between_240_and_420_s_never_resets_the_stale_clock(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, seen, _saved = await _window_client(tmp_path, monkeypatch)
        c.offset = 250.0
        c.session._bump("synthetic reconnect")
        _connect_attempt(c)                                    # a new window would end at 490 s
        c._live_regime_tick()
        assert c._all_writes_latch is None
        c.offset = c.LIVE_REGIME_STALE_LATCH_S + 1             # the stale clock (420 s) wins
        c._live_regime_tick()
        assert _latched_durably(c) and "proof went stale" in c._all_writes_latch
        await c.aclose()
    run(go())


def test_with_both_clocks_running_the_earlier_deadline_wins(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, seen, _saved = await _window_client(tmp_path, monkeypatch)
        c.offset = 10.0
        _connect_attempt(c)                                    # window ends at 250 s, stale at 420 s
        c.offset = 249.0
        c._live_regime_tick()
        assert c._all_writes_latch is None
        c.offset = 251.0
        c._live_regime_tick()
        assert _latched_durably(c) and "not proven within" in c._all_writes_latch
        await c.aclose()
    run(go())


def test_the_tuple_gate_never_suppresses_the_regime_clock(tmp_path, monkeypatch, s2):
    """Q3: the identity/tuple gate may deny writes; the regime timer and page still run."""
    async def go():
        ib, c, seen, _saved = await _window_client(tmp_path, monkeypatch)
        c.session._gate_reason = "IBKR_ACCOUNT does not match the account on the connection"
        _never_proven(c)
        _connect_attempt(c)
        c._live_regime_tick()
        assert c._all_writes_latch is None
        c.offset += c.LIVE_REGIME_WINDOW_S + 1
        c._live_regime_tick()                                  # no write attempted
        assert _latched_durably(c) and "not proven within" in c._all_writes_latch
        assert len(_fixed_pages(seen, "not proven within the account heartbeat bound")) == 1
        await c.aclose()
    run(go())


@pytest.mark.parametrize("when", [0.0, 241.0, 300.0])
def test_a_positive_drift_latches_at_once_at_any_time(tmp_path, monkeypatch, s2, when):
    async def go():
        ib, c, seen, saved = await _window_client(tmp_path, monkeypatch)
        c.offset = when
        acct = c.stream._pinned()
        acct.regime = "regt"                                   # the broker readback drifted
        c._live_regime_tick()
        assert _latched_durably(c) and "readback is not the pinned regime" in c._all_writes_latch
        await c.aclose()
    run(go())


def test_an_invalid_live_pin_latches_at_once_on_the_tick(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, seen, _saved = await _window_client(tmp_path, monkeypatch)
        c.settings = c.session.settings = dataclasses.replace(c.settings, expected_regime="regt")
        c._live_regime_tick()                                  # no write, no waiting for a window
        assert _latched_durably(c) and "IBKR_EXPECTED_REGIME margin_no_borrow" in c._all_writes_latch
        assert _fixed_pages(seen, "live mode needs IBKR_EXPECTED_REGIME margin_no_borrow")
        await c.aclose()
    run(go())


def test_the_supervisor_tick_drives_the_live_regime_check():
    from stock_agent.ibkr.client import IbkrClient
    _ib, c = make()
    assert c._live_regime_tick in c.session.on_tick and isinstance(c, IbkrClient)
    assert c._live_regime_unproven in c.session.on_connecting


def test_the_running_supervisor_latches_a_window_timeout_without_any_call(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, seen, _saved = await _window_client(tmp_path, monkeypatch)
        assert c.session.started
        _never_proven(c)
        _connect_attempt(c)
        c.offset += c.LIVE_REGIME_WINDOW_S + 1
        for _ in range(40):                                    # the real supervisor loop's next pass
            c.session._wake.set()
            await asyncio.sleep(0.05)
            if c._all_writes_latch is not None:
                break
        assert _latched_durably(c) and "not proven within" in c._all_writes_latch
        await c.aclose()
    run(go())


# --- Risk (28 Dec, regime window only): the download end is the regime clock's first stamp ---

async def _reconnect_without_a_beat(ib, c):
    """A real reconnect whose initial batch carries the pinned account's values and its
    accountDownloadEnd, but no updateAccountTime yet."""
    ib.heartbeat_ts = None
    ib.disconnect()
    assert await c.connect() is True
    a = c.stream._pinned()
    assert a.download_done and a.regime == "margin_no_borrow" and c.stream._beat_at is None
    return a


def test_a_download_without_a_beat_closes_the_regime_window_but_entries_stay_on_liveness(
        tmp_path, monkeypatch, s2):
    async def go():
        ib, c, seen, _saved = await _window_client(tmp_path, monkeypatch)
        await _reconnect_without_a_beat(ib, c)
        start = c.offset
        c._live_regime_tick()
        assert c._regime_window_t0 is None                     # proven by the download end
        c.offset = start + c.LIVE_REGIME_WINDOW_S - 1          # still inside 240 s of the download end
        c._live_regime_tick()
        assert c._all_writes_latch is None and c._live_regime_veto(False) is None
        c.session.require_write("cancel", risk_reducing=True)  # exits / cancels allowed
        assert c.stream.reason() is not None                   # the entries liveness gate: no beat yet
        with pytest.raises(BrokerError, match="paused"):
            c.session.require_write("submit")                  # entries still refused
        await c.aclose()
    run(go())


def test_no_beat_after_the_download_refuses_at_240_and_latches_at_420(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, seen, _saved = await _window_client(tmp_path, monkeypatch)
        await _reconnect_without_a_beat(ib, c)
        start = c.offset
        c._live_regime_tick()
        c.offset = start + c.LIVE_REGIME_WINDOW_S + 1
        c._live_regime_tick()
        with pytest.raises(BrokerError, match="older than the account heartbeat bound"):
            c.session.require_write("cancel", risk_reducing=True)
        assert _no_hold_row(c)
        c.offset = start + c.LIVE_REGIME_STALE_LATCH_S + 1
        c._live_regime_tick()                                  # no write attempted
        assert _latched_durably(c) and "proof went stale" in c._all_writes_latch
        assert len(_fixed_pages(seen, "proof went stale")) == 1
        assert ib.cancelled == []
        await c.aclose()
    run(go())


def test_a_conflict_in_the_download_still_latches_at_once(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, seen, _saved = await _window_client(tmp_path, monkeypatch)
        ib.heartbeat_ts = None
        ib.stream_values = [v for v in ib.values if v.tag != "TradingType-S"] + [
            type(ib.values[0])(LIVE, "TradingType-S", "regt", "")]
        ib.disconnect()
        await c.connect()
        c._live_regime_tick()
        assert _latched_durably(c) and "readback is not the pinned regime" in c._all_writes_latch
        await c.aclose()
    run(go())


def test_a_download_for_another_account_does_not_prove(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, seen, _saved = await _window_client(tmp_path, monkeypatch)
        _connect_attempt(c)                                    # a new connection
        for v in ib.values:                                    # another account's complete batch
            ib.wrapper.updateAccountValue(v.tag, v.value, v.currency, "U0000009")
        ib.wrapper.accountDownloadEnd("U0000009")
        c._live_regime_tick()
        assert c._regime_window_t0 is not None and c._all_writes_latch is None
        with pytest.raises(BrokerError, match="not yet proven"):
            c.session.require_write("cancel", risk_reducing=True)
        await c.aclose()
    run(go())


def test_a_partial_download_completed_after_the_deadline_latches_and_stays(tmp_path, monkeypatch, s2):
    """Risk: partial at 239 s, completion at 245 s -> the window had expired before the proof
    arrived: latched (even with no evaluation between 240 and 245 s), never cleared."""
    async def go():
        ib, c, seen, _saved = await _window_client(tmp_path, monkeypatch)
        _never_proven(c)
        _connect_attempt(c)
        start = c.offset
        c.offset = start + 239.0
        for v in ib.values:                                    # the batch, no download end yet
            if v.account == LIVE:
                ib.wrapper.updateAccountValue(v.tag, v.value, v.currency, v.account)
        c._live_regime_tick()
        assert c._all_writes_latch is None
        c.offset = start + 245.0
        ib.wrapper.accountDownloadEnd(LIVE)                    # completes after the 240 s deadline
        ib.wrapper.updateAccountTime("15:05")
        c._live_regime_tick()                                  # first evaluation since 239 s
        assert _latched_durably(c) and "not proven within" in c._all_writes_latch
        c.offset = start + 250.0
        c._live_regime_tick()
        assert _latched_durably(c)                             # stays latched
        await c.aclose()
    run(go())


def test_a_heartbeat_alone_without_this_connections_download_proves_nothing(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, seen, _saved = await _window_client(tmp_path, monkeypatch)
        _connect_attempt(c)
        ib.now += timedelta(seconds=60)                          # R13: newer than the credited minute
        c.skip += 60
        ib.wrapper.updateAccountTime(ib.now.strftime("%H:%M"))  # a (plausible) beat, no download here
        assert c.stream._beat_at is not None
        c._live_regime_tick()
        assert c._regime_window_t0 is not None
        with pytest.raises(BrokerError, match="not yet proven"):
            c.session.require_write("cancel", risk_reducing=True)
        await c.aclose()
    run(go())


def test_a_cached_or_default_regime_is_not_proof(tmp_path, monkeypatch, s2):
    """The SDK cache still carries TradingType-S STKNOPT, but this connection's download has no
    TradingType-S row: missing regime evidence, never a default."""
    async def go():
        ib, c, seen, _saved = await _window_client(tmp_path, monkeypatch)
        assert any(v.tag == "TradingType-S" and v.value == "STKNOPT" for v in ib.values)   # cached
        _connect_attempt(c)
        for v in ib.values:
            if v.account == LIVE and v.tag != "TradingType-S":
                ib.wrapper.updateAccountValue(v.tag, v.value, v.currency, v.account)
        ib.wrapper.accountDownloadEnd(LIVE)
        ib.wrapper.updateAccountTime("15:08")
        assert c.stream._pinned().regime is None
        assert c._live_regime_veto(False) is not None          # not proven
        c._live_regime_tick()
        assert _latched_durably(c) and "readback is not the pinned regime" in c._all_writes_latch
        await c.aclose()
    run(go())


def test_a_download_does_not_reproof_once_the_latch_is_set(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, seen, _saved = await _window_client(tmp_path, monkeypatch)
        c.offset = c.LIVE_REGIME_STALE_LATCH_S + 1
        c._live_regime_tick()
        held = c._all_writes_latch
        assert held is not None
        await _reconnect_without_a_beat(ib, c)                 # a later complete cash download
        c._live_regime_tick()
        assert c._all_writes_latch == held and _latched_durably(c)
        await c.aclose()
    run(go())


def test_each_stamp_is_judged_at_receipt_with_no_tick_between(tmp_path, monkeypatch, s2):
    """Beats every 180 s keep the proof alive with no supervisor pass; a beat arriving after
    the 420 s deadline (nothing evaluated between) latches at its receipt, never revives."""
    async def go():
        ib, c, seen, _saved = await _window_client(tmp_path, monkeypatch)
        t0 = ib.now                                            # rule 4: beats track the proven clock
        for i in range(1, 5):
            c.offset = 180.0 * i
            ib.now = t0 + timedelta(seconds=180.0 * i)
            ib.wrapper.updateAccountTime(f"15:{3 * i:02d}")
        assert c._all_writes_latch is None and c._live_regime_veto(False) is None
        c.offset = 720.0 + c.LIVE_REGIME_STALE_LATCH_S + 10    # the chain broke, no tick ran
        ib.now = t0 + timedelta(seconds=c.offset)
        ib.wrapper.updateAccountTime("15:19")                  # 7 min on: a plausible advance
        assert _latched_durably(c) and "proof went stale" in c._all_writes_latch
        await c.aclose()
    run(go())


# --- Risk ruling (30 Dec): immediate deduplicated CRITICAL page at 240 s regime lapse ---

async def _lapse_client(root, monkeypatch):
    root.mkdir(parents=True, exist_ok=True)
    ib, c, _seen, saved = await _window_client(root, monkeypatch)
    base = float(c.session._mono())
    c.offset = 0.0
    c.session._mono = lambda: base + c.offset
    for acct in c.stream._accts.values():
        if getattr(acct, "download_at", None) is not None:
            acct.download_at = base
    c.stream._beat_at = base
    c._regime_proven_at = base
    await c._refresh_open()
    await c._positions()
    c._live_regime_tick()
    pages = []
    c.session.alert = lambda level, title, body, key: pages.append((level, title, body, key))
    saved = {k: dataclasses.replace(v) if dataclasses.is_dataclass(v) else v for k, v in c.stream._accts.items()}
    return ib, c, pages, saved


def _with_exposure(ib, c, qty=10.0):
    from stock_agent.ibkr.ib_types import Position
    from tests.test_ibkr_equity import stock

    row = Position(LIVE, stock("SPYX", 1340), float(qty), 52.34)
    ib.positions = [row]
    c._last_positions = [row]
    c._positions_cut = (c.session.connection_generation, float(c.session._mono()), c._sig, False)


def _lapse_pages(pages):
    out = [p for p in pages if p[3] == "ibkr:regime-lapse"]
    for lvl, title, body, _key in out:
        assert lvl == "critical"
        assert LIVE not in title + body
        assert "SPYX" not in title + body
        assert not re.search(r"\d", title + body)
    return out


def test_regime_lapse_key_reuses_durable_incident_page_plumbing(tmp_path):
    from datetime import datetime, timezone
    from stock_agent.alerts import AlertService
    from stock_agent.ibkr.client import IbkrClient
    from stock_agent.probe_policy import HOLD_PAGE_KEYS, is_incident_page_key

    assert IbkrClient.LIVE_REGIME_LAPSE_KEY == "regime-lapse"
    assert "regime-lapse" in HOLD_PAGE_KEYS and is_incident_page_key("ibkr:regime-lapse")
    d = tmp_path / "inc"
    d.mkdir(mode=0o700)
    svc = AlertService(
        outbox_path=d / "alert_outbox.json",
        clock=lambda: datetime(2026, 12, 30, tzinfo=timezone.utc),
    )
    svc.claim_incident_owner()
    body = f"{IbkrClient.LIVE_REGIME_LAPSED_TEXT}. {IbkrClient.LIVE_REGIME_LAPSE_BODY}"
    assert svc.alert("critical", IbkrClient.LIVE_REGIME_LAPSE_TITLE, body, key="ibkr:regime-lapse")
    assert svc.alert("critical", IbkrClient.LIVE_REGIME_LAPSE_TITLE, body, key="ibkr:regime-lapse")
    assert svc.outbox == [] and [it.event.key for it in svc.incidents.items] == [
        "ibkr:regime-lapse",
        "ibkr:regime-lapse",
    ]


def test_regime_lapse_fires_once_at_first_240s_lapse_with_exposure_and_unproven_refusal(
    tmp_path, monkeypatch, s2
):
    async def go():
        ib, c, pages, _saved = await _lapse_client(tmp_path / "lapsed", monkeypatch)
        _with_exposure(ib, c)
        c.offset = 240.0                                       # exact 240 s bound: still fresh
        c._live_regime_tick()
        c.session.require_write("cancel", risk_reducing=True)
        assert pages == []
        c.offset = 240.1                                       # first lapse past 240 s
        c._live_regime_tick()
        got = _lapse_pages(pages)
        assert len(got) == 1 and _no_hold_row(c)
        assert got[0][1] == c.LIVE_REGIME_LAPSE_TITLE
        assert got[0][2] == f"{c.LIVE_REGIME_LAPSED_TEXT}. {c.LIVE_REGIME_LAPSE_BODY}"
        await c.aclose()

        ib2, c2, pages2, _saved2 = await _lapse_client(tmp_path / "unproven", monkeypatch)
        _with_exposure(ib2, c2)
        c2.offset = 10.0
        _never_proven(c2)
        _connect_attempt(c2)
        c2._live_regime_tick()                                 # unproven, no write refused yet: quiet
        assert pages2 == []
        with pytest.raises(BrokerError, match="not yet proven on this connection"):
            c2.session.require_write("cancel", risk_reducing=True)
        got2 = _lapse_pages(pages2)
        assert len(got2) == 1 and _no_hold_row(c2)
        assert got2[0][2] == f"{c2.LIVE_REGIME_UNPROVEN_TEXT}. {c2.LIVE_REGIME_LAPSE_BODY}"
        await c2.aclose()
    run(go())


@pytest.mark.parametrize(
    "unknown_kind",
    [
        "order_state_unknown",
        "disconnected_bump",
        "positions_none",
        "pos_unknown_mark",
        "bracket_block",
        "bracket_confirming",
        "open_intent",
    ],
)
def test_regime_lapse_fires_when_inventory_or_protection_is_unknown(
    tmp_path, monkeypatch, s2, unknown_kind
):
    from decimal import Decimal

    async def go():
        ib, c, pages, _saved = await _lapse_client(tmp_path, monkeypatch)
        assert ib.positions == [] and not c._regime_lapse_exposure_or_unknown()
        if unknown_kind == "order_state_unknown":
            c.order_state_unknown_reason = lambda: "IBKR order state unknown: reconciling"
        elif unknown_kind == "disconnected_bump":
            c.session._bump("synthetic socket loss")
        elif unknown_kind == "positions_none":
            c._last_positions = None
        elif unknown_kind == "pos_unknown_mark":
            c._pos_unknown = 1
        elif unknown_kind == "bracket_block":
            c.session.entry_blocks["bracket_unprotected"] = "stop coverage unverified"
        elif unknown_kind == "bracket_confirming":
            c._bracket_confirming["sa-b-1"] = 1
        elif unknown_kind == "open_intent":
            c.orders.reserve_intent("sa-i-1", Decimal("50"), Decimal("0"), at=c.now())
        assert c._regime_lapse_exposure_or_unknown() is True
        c.offset = 241.0
        c._live_regime_tick()
        assert len(_lapse_pages(pages)) == 1 and _no_hold_row(c)
        await c.aclose()
    run(go())


def test_regime_lapse_does_not_fire_when_flat_and_known(tmp_path, monkeypatch, s2):
    async def go():
        _ib, c, pages, _saved = await _lapse_client(tmp_path / "lapsed", monkeypatch)
        assert not c._regime_lapse_exposure_or_unknown()
        c.offset = 180.0
        await c._refresh_open()
        await c._positions()
        for off in (241.0, 300.0, 419.0):
            if off == 419.0:
                c.offset = 360.0
                await c._refresh_open()
                await c._positions()
            c.offset = off
            assert not c._regime_lapse_exposure_or_unknown()
            c._live_regime_tick()
            with pytest.raises(BrokerError, match="older than the account heartbeat bound"):
                c.session.require_write("cancel", risk_reducing=True)
            with pytest.raises(BrokerError, match="older than the account heartbeat bound"):
                c.session.require_write("submit")
        assert _lapse_pages(pages) == [] and _no_hold_row(c)
        await c.aclose()

        _ib2, c2, pages2, _saved2 = await _lapse_client(tmp_path / "unproven", monkeypatch)
        _never_proven(c2)
        _connect_attempt(c2)
        assert not c2._regime_lapse_exposure_or_unknown()
        with pytest.raises(BrokerError, match="not yet proven on this connection"):
            c2.session.require_write("cancel", risk_reducing=True)
        assert _lapse_pages(pages2) == [] and _no_hold_row(c2)
        await c2.aclose()
    run(go())


@pytest.mark.parametrize("which", ["positions_timeout", "positions_unsound", "open_orders_timeout"])
def test_regime_lapse_pages_when_flat_snapshot_invalidated_by_failed_read(
    tmp_path, monkeypatch, s2, which
):
    async def go():
        ib, c, pages, _saved = await _lapse_client(tmp_path, monkeypatch)
        c.offset = 180.0
        await c._refresh_open()
        await c._positions()
        assert not c._regime_lapse_exposure_or_unknown()

        c.offset = 200.0
        if which == "positions_timeout":
            async def bad_pos():
                raise TimeoutError("positions timed out")
            monkeypatch.setattr(ib, "reqPositionsAsync", bad_pos)
            with pytest.raises(BrokerError):
                await c._positions()
            assert c._positions_cut is None and c._last_positions is None
        elif which == "positions_unsound":
            async def unsound_pos():
                return [SimpleNamespace(account=LIVE, contract=None, position=float("nan"))]
            monkeypatch.setattr(ib, "reqPositionsAsync", unsound_pos)
            with pytest.raises(BrokerError):
                await c._positions()
            assert c._positions_cut is None and c._last_positions is None
        else:
            async def bad_open():
                raise TimeoutError("open orders timed out")
            monkeypatch.setattr(ib, "reqAllOpenOrdersAsync", bad_open)
            with pytest.raises(BrokerError):
                await c._refresh_open()
            assert c._open_orders_cut is None

        assert c._regime_lapse_exposure_or_unknown() is True
        c.offset = 241.0
        c._live_regime_tick()
        assert len(_lapse_pages(pages)) == 1 and _no_hold_row(c)
        await c.aclose()
    run(go())


def test_regime_lapse_pages_when_event_arrives_after_flat_snapshot(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, pages, _saved = await _lapse_client(tmp_path, monkeypatch)
        c.offset = 180.0
        await c._refresh_open()
        await c._positions()
        assert not c._regime_lapse_exposure_or_unknown()

        c.offset = 190.0
        ib.openOrderEvent.emit(SimpleNamespace())              # moves _sig after both cuts
        assert c._regime_lapse_exposure_or_unknown() is True
        c.offset = 241.0
        c._live_regime_tick()
        assert len(_lapse_pages(pages)) == 1 and _no_hold_row(c)
        await c.aclose()
    run(go())


def test_regime_lapse_pages_when_unmatched_known_conid_position_event_arrives_during_positions_read(
    tmp_path, monkeypatch, s2
):
    from stock_agent.ibkr.ib_types import Position
    from tests.test_ibkr_equity import stock

    async def go():
        ib, c, pages, _saved = await _lapse_client(tmp_path, monkeypatch)
        c.offset = 180.0

        async def empty_pos_with_unmatched_event():
            ib.positionEvent.emit(Position(LIVE, stock("SPYX", 1340), 5.0, 52.34))
            return []

        monkeypatch.setattr(ib, "reqPositionsAsync", empty_pos_with_unmatched_event)
        got = await c._positions()
        assert got == [] and c._pos_unknown == 0 and c._pos_epoch.get(1340, 0) == 1
        assert c._positions_cut is None
        assert await c._refresh_open() == []                   # empty all-open read takes post-event _sig
        assert c._open_orders_cut is not None and c._open_orders_cut[2] == c._sig
        assert c._regime_lapse_exposure_or_unknown() is True

        c.offset = 241.0
        c._live_regime_tick()
        assert len(_lapse_pages(pages)) == 1 and _no_hold_row(c)
        await c.aclose()
    run(go())


def test_regime_lapse_pages_when_flat_snapshot_is_older_than_heartbeat_bound(
    tmp_path, monkeypatch, s2
):
    async def go():
        _ib, c, pages, _saved = await _lapse_client(tmp_path, monkeypatch)
        c.offset = 240.0                                       # exact 240.0 s bound: flat cut still valid
        assert not c._regime_lapse_exposure_or_unknown()
        c.offset = 240.1                                       # flat cut from t=0 is now > 240 s old
        assert c._regime_lapse_exposure_or_unknown() is True
        c._live_regime_tick()
        assert len(_lapse_pages(pages)) == 1 and _no_hold_row(c)
        await c.aclose()
    run(go())


def test_regime_lapse_dedupes_across_ticks_require_write_and_mid_episode_reconnect(
    tmp_path, monkeypatch, s2
):
    async def go():
        ib, c, pages, _saved = await _lapse_client(tmp_path, monkeypatch)
        _with_exposure(ib, c)
        c.offset = 241.0
        assert c.session.write_mode_reason(risk_reducing=True) is not None
        assert pages == []                                     # side-effect-free inspection never pages
        c._live_regime_tick()
        assert len(_lapse_pages(pages)) == 1
        for off in (241.5, 255.0, 310.0, 419.5):
            c.offset = off
            c._live_regime_tick()
            for op, red in (("submit", False), ("modify_stop", True), ("cancel", True)):
                with pytest.raises(BrokerError, match="older than|not yet proven"):
                    c.session.require_write(op, risk_reducing=red)
            if off == 310.0:
                c.session._bump("mid-lapse reconnect")
                _connect_attempt(c)                            # unproven reconnect does NOT re-arm
        assert len(_lapse_pages(pages)) == 1 and _no_hold_row(c)
        await c.aclose()
    run(go())


def test_regime_lapse_rearms_only_after_fresh_proof_recovery(tmp_path, monkeypatch, s2):
    async def go():
        ib, c, pages, saved = await _lapse_client(tmp_path, monkeypatch)
        _with_exposure(ib, c)
        c.offset = 241.0
        c._live_regime_tick()
        assert len(_lapse_pages(pages)) == 1

        c.offset = 300.0
        _prove(c, saved)                                       # fresh proof recovers state -> "ok"
        c._live_regime_tick()
        c.session.require_write("cancel", risk_reducing=True)
        c.offset = 300.0 + 239.0
        c._live_regime_tick()
        assert len(_lapse_pages(pages)) == 1                   # still fresh: no second page yet

        c.offset = 300.0 + 241.0                               # second lapse episode
        c._live_regime_tick()
        c._live_regime_tick()
        with pytest.raises(BrokerError, match="older than the account heartbeat bound"):
            c.session.require_write("modify_stop", risk_reducing=True)
        assert len(_lapse_pages(pages)) == 2 and _no_hold_row(c)
        await c.aclose()
    run(go())


def test_regime_lapse_keeps_420s_latch_boundary_and_existing_hold_page_unchanged(
    tmp_path, monkeypatch, s2
):
    async def go():
        ib, c, pages, _saved = await _lapse_client(tmp_path, monkeypatch)
        _with_exposure(ib, c)
        c.offset = 241.0
        c._live_regime_tick()
        assert len(_lapse_pages(pages)) == 1 and _no_hold_row(c)

        c.offset = c.LIVE_REGIME_STALE_LATCH_S                 # exact 420.0 s boundary: not yet expired
        c._live_regime_tick()
        assert _no_hold_row(c)
        assert [p for p in pages if p[3] == "ibkr:all-writes-held"] == []
        assert len(_lapse_pages(pages)) == 1

        c.offset = c.LIVE_REGIME_STALE_LATCH_S + 0.1           # past 420 s: durable latch + existing page
        c._live_regime_tick()
        c._live_regime_tick()
        assert _latched_durably(c) and "proof went stale" in c._all_writes_latch
        held_pages = [p for p in pages if p[3] == "ibkr:all-writes-held"]
        assert len(held_pages) == 1 and held_pages[0][1] == "IBKR: every write held"
        assert "proof went stale" in held_pages[0][2]
        assert len(_lapse_pages(pages)) == 1
        await c.aclose()
    run(go())


def test_missed_3min_beat_refuses_and_pages_once_then_recovers_on_next_beat_and_late_burst(
    tmp_path, monkeypatch, s2
):
    async def go():
        ib, c, pages, _saved = await _lapse_client(tmp_path, monkeypatch)

        # (a) Late-burst start: downloadEnd proves at connect, first beat arrives >240 s but <420 s
        await _reconnect_without_a_beat(ib, c)
        _with_exposure(ib, c)
        start = c.offset
        t0 = ib.now
        c.offset = start + 241.0
        c._live_regime_tick()
        with pytest.raises(BrokerError, match="older than the account heartbeat bound"):
            c.session.require_write("modify_stop", risk_reducing=True)
        with pytest.raises(BrokerError, match="older than the account heartbeat bound"):
            c.session.require_write("cancel", risk_reducing=True)
        assert len(_lapse_pages(pages)) == 1 and _no_hold_row(c)

        c.offset = start + 300.0                               # late beat arrives at +300 s (< 420 s)
        ib.now = t0 + timedelta(seconds=300.0)
        ib.wrapper.updateAccountTime(ib.now.strftime("%H:%M"))
        assert c._live_regime_veto(False) is None and _no_hold_row(c)
        c.session.require_write("modify_stop", risk_reducing=True)
        c.session.require_write("cancel", risk_reducing=True)

        # (b) Steady-state missed 3-min beat (+480 s missed -> lapse at +541 s -> beat at +660 s)
        c.offset = start + 541.0                               # 241 s after the +300 s beat
        with pytest.raises(BrokerError, match="older than the account heartbeat bound"):
            c.session.require_write("modify_stop", risk_reducing=True)
        assert len(_lapse_pages(pages)) == 2 and _no_hold_row(c)

        c.offset = start + 660.0                               # next 3-min beat (360 s < 420 s since +300 s)
        ib.now = t0 + timedelta(seconds=660.0)
        ib.wrapper.updateAccountTime(ib.now.strftime("%H:%M"))
        assert c._live_regime_veto(False) is None and _no_hold_row(c)
        c.session.require_write("modify_stop", risk_reducing=True)
        assert len(_lapse_pages(pages)) == 2
        await c.aclose()
    run(go())


def test_regime_lapse_swallows_alert_sender_exception_without_blocking_veto(
    tmp_path, monkeypatch, s2
):
    async def go():
        ib, c, _pages, saved = await _lapse_client(tmp_path, monkeypatch)
        _with_exposure(ib, c)
        calls = {"alert": 0, "say": 0}

        def boom_alert(level, title, body, key):
            calls["alert"] += 1
            raise RuntimeError("pager transport down")

        c.session.alert = boom_alert
        c.offset = 241.0
        c._live_regime_tick()                                  # never raises
        with pytest.raises(BrokerError, match="older than the account heartbeat bound"):
            c.session.require_write("cancel", risk_reducing=True)
        assert calls["alert"] == 1 and _no_hold_row(c)

        c.offset = 300.0
        _prove(c, saved)
        c._live_regime_tick()

        def boom_say(*_a, **_kw):
            calls["say"] += 1
            raise RuntimeError("_say exploded")

        monkeypatch.setattr(c.session, "_say", boom_say)
        c.offset = 300.0 + 241.0
        with pytest.raises(BrokerError, match="older than the account heartbeat bound"):
            c.session.require_write("modify_stop", risk_reducing=True)
        c._live_regime_tick()
        assert calls["say"] == 1 and _no_hold_row(c)
        await c.aclose()
    run(go())