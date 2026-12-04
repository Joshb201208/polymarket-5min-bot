"""B5 (security on B4): page text for exceptions, page_safe_text bypasses, page-safe
interlock records, the private incident record's secret redaction, own probe refs.
Synthetic fixtures only."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from stock_agent.broker import BrokerError
from stock_agent.logging_setup import page_safe_text
from tests.test_ibkr_equity import _MARKER, _gateway_marker, run  # noqa: F401

# raw broker / OS detail that must never reach a page: a path, ids, an amount, an account
_RAW = "raw detail /srv/agent/data/x.db orderId=4321000 permId='8765000' USD 900.50 DU0000001"
_LEAKS = ("raw detail", "/srv/agent", "4321000", "8765000", "900", "DU0000001")


def _clean(text, leaks=_LEAKS):
    for x in leaks:
        assert x not in text, (x, text)


def _engine(world, tmp_path, monkeypatch):
    from tests.test_ibkr_probe_lifecycle import _setup
    eng, _calls = _setup(world, tmp_path, monkeypatch)
    eng.alerts.clear()
    return eng


# ------------------------------------------------------------------ S-B4-1 page reasons

def test_s_b4_1_account_clean_up_failed_pages_only_the_controlled_reason(world, tmp_path, monkeypatch):
    eng = _engine(world, tmp_path, monkeypatch)

    async def boom():
        raise RuntimeError(_RAW)
    eng.normalise_step = boom
    run(eng.monitor_tick())
    pages = [(t, b) for _s, t, b in eng.alerts if t == "Account clean-up failed"]
    assert pages, eng.alerts
    for t, b in pages:
        _clean(b)
        assert "RuntimeError" in b


def test_s_b4_1_broker_unavailable_during_monitoring_pages_only_the_controlled_reason(world, tmp_path,
                                                                                       monkeypatch):
    eng = _engine(world, tmp_path, monkeypatch)

    async def boom():
        raise BrokerError("timeout", _RAW, uncertain=True)
    eng.resolve_pending = boom
    run(eng.monitor_tick())
    pages = [(t, b) for _s, t, b in eng.alerts if t == "Broker unavailable during monitoring"]
    assert pages, eng.alerts
    for _t, b in pages:
        _clean(b)


def test_s_b4_1_ensure_protection_non_probe_branch_pages_only_the_controlled_reason(world, tmp_path,
                                                                                    monkeypatch):
    eng = _engine(world, tmp_path, monkeypatch)
    # B12 R-H: on a probe-capable broker a MISSING probe_handed hook is unknown = locked; the
    # real adapter always answers (False before any hand-off), so the stub does too
    eng.broker.probe_handed = lambda: False
    assert not eng._probe_epoch_locked()
    pos = SimpleNamespace(symbol="SPYX", is_option=False, is_long=True, is_short=False, qty=1)

    async def positions():
        return [pos]

    async def boom(*a, **k):
        raise BrokerError("timeout", _RAW)
    eng.broker.get_positions = positions
    eng._protect_position = boom
    run(eng.ensure_protection())
    pages = [(t, b) for _s, t, b in eng.alerts if "stop not in place" in t]
    assert pages, eng.alerts
    for _t, b in pages:
        _clean(b)


@pytest.mark.parametrize("exc", [
    BrokerError("timeout", _RAW),
    RuntimeError(_RAW),
    OSError(5, _RAW),
], ids=["broker_error", "runtime_error", "os_error"])
def test_s_b4_1_scheduler_exception_text_matches_the_engine_page_reason(exc):
    from stock_agent.execution import _page_reason
    from stock_agent.scheduler import _exc_text
    assert _exc_text(exc) == _page_reason(exc)
    _clean(_exc_text(exc))


def test_s_b4_1_scheduler_guard_error_with_an_os_cause_is_only_its_type():
    from stock_agent.scheduler import _exc_text
    e = BrokerError("guard", "controlled refusal")
    e.__cause__ = OSError(5, _RAW)
    assert _exc_text(e) == "BrokerError"
    g = BrokerError("guard", "controlled refusal orderId=4321000")
    assert "controlled refusal" in _exc_text(g) and "4321000" not in _exc_text(g)


# ------------------------------------------------------------------ S-B4-2 page_safe_text

@pytest.mark.parametrize("text", ["cash USD 900.50 left", "cash USD900 left", "bal -$900.50 x", "bal -$ 900 x",
                                  "cost US$900 x"])
def test_s_b4_2_a_prefix_currency_and_negative_amounts_are_removed(text):
    out = page_safe_text(text)
    assert "900" not in out and "[amount]" in out, out


@pytest.mark.parametrize("text", ["orderId='4321'", 'permId="8765"', "order_id = '12'", "execId:'0000e0d5.1.01'"])
def test_s_b4_2_b_quoted_ids_are_removed(text):
    out = page_safe_text(text)
    assert "[id]" in out and not any(c.isdigit() for c in out.split("[id]")[-1]), out
    for d in ("4321", "8765", "12", "0000e0d5"):
        assert d not in out, out


def test_s_b4_2_c_the_cut_comes_last_and_never_leaks_a_split_number_or_placeholder():
    # a long number straddling the limit: cutting first would leave its head ("1234") behind
    out = page_safe_text("x" * 296 + " 1234567890", limit=300)
    assert not any(ch.isdigit() for ch in out) and not out.endswith("[") and len(out) <= 300, out
    # a placeholder straddling the limit is dropped whole, never cut open
    out = page_safe_text("y" * 298 + " /srv/a/b/c", limit=300)
    assert out.count("[") == out.count("]") and len(out) <= 300, out
    # an id field after a huge prefix is still redacted (the passes run before the cut)
    out = page_safe_text("z " * 10 + "permId=8765000", limit=300)
    assert "8765000" not in out
    # the raw input is capped (no unbounded regex work) and the output is bounded
    assert len(page_safe_text("9" * 100000, limit=300)) <= 300


# ------------------------------------------------------------------ ruling (b) own refs

@pytest.mark.parametrize("ref", ["sa-probe-0123456789ab", "sa-probe-0123456789ab-ps", "sa-0123456789abcdef"])
def test_ruling_b_the_own_probe_ref_survives_the_page_filter(ref):
    assert page_safe_text(f"probe {ref} held") == f"probe {ref} held"


@pytest.mark.parametrize("ref", ["sa-probe-0123456789abc", "sa-probe-0123456789AB", "sa-probe-01234567",
                                 "sa-0123456789abcdef0", "xsa-probe-0123456789ab"])
def test_ruling_b_only_the_exact_ref_shape_is_kept(ref):
    assert ref not in page_safe_text(f"probe {ref} held")


# ------------------------------------------------------------------ S-B4-3 interlock records

def _held_record(route):
    from stock_agent.ibkr import write_interlock as wil
    from tests.test_ibkr_hold_all_writes import _probe

    async def go(tmp_path):
        ib, c = await _probe(tmp_path)
        try:
            path = wil.interlock_path(c.orders)
            rec = wil.read_record(path)[0]
            assert rec is not None
            c._page_interlock = lambda *a, **k: None
            if route == "hold_after_dispatch":
                c._proof_rec, c._bootstrap_pending = rec, None
                c._hold_after_dispatch("the start proof stopped: " + _RAW)
            else:
                async def check(r):
                    return "the admission refused: " + _RAW, {}
                c._admission_check = check
                c._bootstrap_pending, c._proof_rec = rec, None
                await c._admit()
            return str(c._interlock_hold), wil.read_record(path)[0]
        finally:
            await c.aclose()
    return go


@pytest.mark.parametrize("route", ["hold_after_dispatch", "admit"])
def test_s_b4_3_the_interlock_record_and_the_hold_carry_only_page_safe_text(tmp_path, route):
    from stock_agent.ibkr import write_interlock as wil
    hold, back = run(_held_record(route)(tmp_path))
    _clean(hold, _LEAKS[1:])                  # page-safe text keeps the words, drops ids / paths / money
    assert back["state"] == wil.HELD, back
    _clean(str(back.get("why")), _LEAKS[1:])
    assert "refused" in str(back.get("why")) or "stopped" in str(back.get("why")), back


# ------------------------------------------------------------------ ruling (a) incident record

def test_ruling_a_the_private_incident_record_keeps_raw_detail_but_no_secret(world, tmp_path, monkeypatch):
    from stock_agent.config import Config
    eng = _engine(world, tmp_path, monkeypatch)
    tok = ":".join(["0" * 10, "SYNTHETIC" + "SECRET" + "VALUE" + "0" * 4])   # security S-B5-2: built at run time
    monkeypatch.setattr(Config, "TELEGRAM_BOT_TOKEN", tok, raising=False)
    exc = SimpleNamespace(raw={"price": 30.0, "exec_id": "0000e0d5.1.01",
                               "detail": f"token {tok} orderId=4321000",
                               "nested": {"note": f"bot{tok}"}})
    it = SimpleNamespace(client_order_id="sa-probe-000000000001")
    eng._probe_protection_failed(it, f"why with token {tok}", exc)
    rec = eng._kv_get("exec.probe_incident.sa-probe-000000000001", None)
    assert rec is not None
    assert tok.split(":")[1] not in str(rec) and "SECRETVALUE" not in str(rec), rec
    assert rec["price"] == 30.0 and rec["exec_id"] == "0000e0d5.1.01"     # raw detail stays (private)
    assert "4321000" in rec["detail"]
