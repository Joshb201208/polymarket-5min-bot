"""B6 (risk on B5): the no-handoff proof is total and unambiguous; incident dedupe types
the durability observation. Synthetic fixtures only."""
from __future__ import annotations

import json
import os

import pytest

from stock_agent.ibkr import write_interlock as wil
from tests.test_ibkr_bootstrap_interlock import dress  # noqa: F401
from tests.test_ibkr_dress_rehearsal import _restore_logging  # noqa: F401
from tests.test_ibkr_equity import _MARKER, _gateway_marker, run  # noqa: F401


def _append_raw(c, line):
    hp = wil.handed_path(wil.interlock_path(c.orders))
    with open(hp, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def _buy(c, **kw):
    row = {"kind": "order", "status": "possibly handed (pre-transport; not confirmed)", "msg": 3, "op": "submit",
           "ref": c._probe_ref, "epoch": c._probe_epoch, "gen": c._probe_gen, "pid": os.getpid(),
           "at": "2026-12-01T15:00:01+00:00"}
    row.update(kw)
    return row


def _witness_rewrite(c, **kw):
    hp = wil.handed_path(wil.interlock_path(c.orders))
    rows = [json.loads(x) for x in hp.read_text().splitlines() if x.strip()]
    for r in rows:
        if "stage" in r:
            r.update(kw)
    hp.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))


_TAMPER = {
    "own_ref_cancel_row": lambda c: wil.record_handed(wil.interlock_path(c.orders), _buy(c, msg=4, op="cancel")),
    "second_exact_buy_row": lambda c: wil.record_handed(wil.interlock_path(c.orders), _buy(c)),
    "duplicate_ref_key": lambda c: _append_raw(
        c, '{"kind": "order", "status": "possibly handed (pre-transport; not confirmed)", "msg": 3, '
           '"op": "submit", "ref": "sa-0000000000000009", "ref": "' + c._probe_ref + '", "epoch": "'
           + str(c._probe_epoch) + '", "gen": 1, "pid": 1, "at": "2026-12-01T15:00:00+00:00"}'),
    "witness_in_year_9000": lambda c: _witness_rewrite(c, at="9000-01-01T00:00:00+00:00"),
    "witness_before_any_epoch": lambda c: _witness_rewrite(c, at="1970-01-01T00:00:00+00:00"),
    "kind_is_a_list": lambda c: _append_raw(c, json.dumps(dict(_buy(c, ref="sa-0000000000000009"), kind=[]))),
    "stage_is_a_list": lambda c: _append_raw(c, json.dumps({"kind": "lane_refused", "stage": [], "msg": 0, "op": "submit",
                                                            "ref": "x", "epoch": "e", "gen": 1, "pid": 1,
                                                            "attempt": "0" * 16, "handoff": "x",
                                                            "at": "2026-12-01T15:00:00+00:00"})),
    "a_second_witness_row": lambda c: (lambda hp: hp.write_text(
        hp.read_text() + [x for x in hp.read_text().splitlines() if '"stage"' in x][0] + "\n"))(
        wil.handed_path(wil.interlock_path(c.orders))),
    "probe_epoch_is_another": lambda c: setattr(c, "_probe_epoch", "0000000000000002"),
    "buy_line_with_a_duplicate_pid": lambda c: _dup_key_line(c, "order", "pid"),
    "witness_line_with_a_duplicate_kind": lambda c: _dup_key_line(c, "witness", "kind"),
    "buy_in_year_9000": lambda c: _rewrite_buy(c, at="9000-01-01T00:00:00+00:00"),
    "cancel_copy_of_the_exact_buy_row": lambda c: wil.record_handed(
        wil.interlock_path(c.orders), dict(_own_buy_row(c), op="cancel", msg=4)),
}


def _rows(c):
    hp = wil.handed_path(wil.interlock_path(c.orders))
    return hp, [json.loads(x) for x in hp.read_text().splitlines() if x.strip()]


def _own_buy_row(c):
    _hp, rows = _rows(c)
    own = [r for r in rows if r.get("kind") == "order" and r.get("ref") == c._probe_ref]
    assert len(own) == 1, rows
    return own[0]


def _rewrite_buy(c, **kw):
    hp, rows = _rows(c)
    for r in rows:
        if r.get("kind") == "order" and r.get("ref") == c._probe_ref:
            r.update(kw)
    hp.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))


def _dup_key_line(c, which, key):
    """Replace the own BUY (or the witness) line by the same JSON with ``key`` repeated
    (the first value bogus, the last the genuine one: last-wins would accept it)."""
    hp, rows = _rows(c)
    out = []
    for r in rows:
        line = json.dumps(r, sort_keys=True)
        hit = ("stage" in r) if which == "witness" else (r.get("kind") == "order" and r.get("ref") == c._probe_ref)
        if hit:
            line = "{" + json.dumps(key) + ": " + json.dumps("bogus") + ", " + line[1:]
        out.append(line + "\n")
    hp.write_text("".join(out))


@pytest.mark.parametrize("how", ["lane", "sink"])
@pytest.mark.parametrize("tamper", sorted(_TAMPER))
def test_b6_1_no_handoff_needs_one_unambiguous_exact_buy_and_is_total(tmp_path, how, tamper):
    """Risk on B5 (1): the only relevant order row is ONE exact own BUY; one witness row;
    the witness epoch is the probe's independently bound epoch; no duplicate keys; no
    impossible timestamps; odd types are unknown, never an exception."""
    from tests.test_ibkr_b3 import _adapter_c
    out = _adapter_c(tmp_path, how, _TAMPER[tamper])
    assert out["nh"] is False, out


@pytest.mark.parametrize("how", ["lane", "sink"])
def test_b6_1_control_the_genuine_refusal_stays_not_handed(tmp_path, how):
    from tests.test_ibkr_b3 import _adapter_c
    assert _adapter_c(tmp_path, how)["nh"] is True


@pytest.mark.parametrize("row", [{"kind": []}, {"kind": "lane_refused", "stage": []}, {"kind": {}}, [], "x",
                                 {1: "x", "kind": "order"}])
def test_b6_1_the_row_schema_check_is_total(row):
    from stock_agent.ibkr.client import IbkrClient
    assert IbkrClient._handed_row_kind(row) is None


def test_b6_1_a_duplicate_key_line_is_a_malformed_journal(tmp_path):
    p = tmp_path / "x.write-interlock"
    wil.handed_path(p).write_text('{"kind": "order", "ref": "a", "ref": "b"}\n')
    entries, err = wil.read_handed(p)
    assert entries == [] and err is not None and "malformed" in err


# ------------------------------------------------------------------ (2) typed durability

def _raises():
    raise RuntimeError("durability read failed")


def _run_with_durability(world, tmp_path, monkeypatch, case, first, after):
    """The lane / sink refusal with an acknowledged first page whose durability read is
    ``first`` (a sequence of results, one per read); every read after that page is
    ``after`` (a callable)."""
    from stock_agent.execution import ExecutionEngine
    from tests.test_ibkr_b3 import _c_engine
    real_alert, real_run = ExecutionEngine.alert, ExecutionEngine.run_ibkr_probe
    seq = list(first)

    async def run_probe(self, *a, **k):
        def first_reads():
            v = seq.pop(0) if len(seq) > 1 else seq[0]
            return v.fn() if isinstance(v, _Call) else v
        self.broker.durable_hold_verified = first_reads
        return await real_run(self, *a, **k)

    async def alert(self, sev, title, body, key=None):
        ok = await real_alert(self, sev, title, body, key=key)
        if sev == "critical" and "probe stop refused" in title:      # the lane / sink page
            self.broker.durable_hold_verified = after     # None = the method is absent
        return ok
    monkeypatch.setattr(ExecutionEngine, "run_ibkr_probe", run_probe)
    monkeypatch.setattr(ExecutionEngine, "alert", alert)
    return _c_engine(world, tmp_path, monkeypatch, case, dedupe=True)


@pytest.mark.parametrize("case", ["lane", "sink"])
def test_b6_2_an_unknown_durability_read_after_a_known_false_page_pages_again(world, tmp_path, monkeypatch, case):
    """Risk on B5 (2): unknown is not a known negative: never deduped."""
    _eng, _calls, crit = _run_with_durability(world, tmp_path, monkeypatch, case, [False], _raises)
    assert len(crit) == 2, [t for t, _b in crit]


@pytest.mark.parametrize("case", ["lane", "sink"])
@pytest.mark.parametrize("odd", ["none", "truthy_int", "string_true"])
def test_b6_2_a_non_bool_durability_read_is_unknown(world, tmp_path, monkeypatch, case, odd):
    after = {"none": lambda: None, "truthy_int": lambda: 1, "string_true": lambda: "true"}[odd]
    _eng, _calls, crit = _run_with_durability(world, tmp_path, monkeypatch, case, [False], after)
    assert len(crit) == 2, [t for t, _b in crit]


@pytest.mark.parametrize("case", ["lane", "sink"])
def test_b6_2_the_key_and_the_body_come_from_one_durability_observation(world, tmp_path, monkeypatch, case):
    """A background transition between the key read and the body read: the page that was
    shown and the remembered identity must agree. During the first page a read made for
    the incident identity says False and any other read says True (a transition between
    two separate reads); afterwards False. A suppressed re-proof is allowed only if the
    page shown said the local-only (unverified) text."""
    import inspect

    from stock_agent import probe_policy as pp

    def racing():
        return not any(f.function == "_stop_incident" for f in inspect.stack())
    # sequence form: [racing] is called through the helper below
    _eng, _calls, crit = _run_with_durability(world, tmp_path, monkeypatch, case, [_Call(racing)], lambda: False)
    assert len(crit) in (1, 2), crit
    if len(crit) == 1:                       # the shown page must be the local-only (False) text
        assert crit[0][1].startswith(pp.LATCH_UNVERIFIED_TEXT), crit[0][1]


class _Call:
    def __init__(self, fn):
        self.fn = fn


@pytest.mark.parametrize("path", ["write_refused", "protect_symbol"])
def test_b6_2_the_generic_probe_hold_page_never_dedupes_on_unknown_durability(world, tmp_path, monkeypatch, path):
    from tests.test_ibkr_b4 import _dedupe_engine, _incident_pages
    eng, st, fire = _dedupe_engine(world, tmp_path, monkeypatch, path)
    st["durable"] = False
    fire()
    assert len(_incident_pages(eng)) == 1
    eng.broker.durable_hold_verified = _raises
    fire()
    assert len(_incident_pages(eng)) == 2, [a[1] for a in eng.alerts]


@pytest.mark.parametrize("path", ["write_refused", "protect_symbol"])
def test_b6_2_control_the_generic_page_still_dedupes_a_known_unchanged_false(world, tmp_path, monkeypatch, path):
    from tests.test_ibkr_b4 import _dedupe_engine, _incident_pages
    eng, st, fire = _dedupe_engine(world, tmp_path, monkeypatch, path)
    st["durable"] = False
    fire()
    fire()
    assert len(_incident_pages(eng)) == 1


@pytest.mark.parametrize("case", ["lane", "sink"])
def test_b6_2_control_a_known_unchanged_false_is_still_deduped(world, tmp_path, monkeypatch, case):
    _eng, _calls, crit = _run_with_durability(world, tmp_path, monkeypatch, case, [False], lambda: False)
    assert len(crit) == 1, [t for t, _b in crit]


@pytest.mark.parametrize("case", ["lane", "sink"])
def test_b6_2_an_absent_durability_method_after_a_known_false_page_pages_again(world, tmp_path, monkeypatch, case):
    _eng, _calls, crit = _run_with_durability(world, tmp_path, monkeypatch, case, [False], None)
    assert len(crit) == 2, [t for t, _b in crit]


@pytest.mark.parametrize("path", ["write_refused", "protect_symbol"])
@pytest.mark.parametrize("start", [False, None])
def test_b6_2_the_generic_page_key_and_body_come_from_one_snapshot(world, tmp_path, monkeypatch, path, start):
    """An alternating durable status (from False, or from None/unknown) must never suppress
    a page whose body says UNVERIFIED: a suppressed repeat is allowed only when the shown
    body and the remembered identity are the same known observation."""
    from stock_agent import probe_policy as pp
    from tests.test_ibkr_b4 import _dedupe_engine, _incident_pages
    eng, st, fire = _dedupe_engine(world, tmp_path, monkeypatch, path)
    vals = [start, True]
    n = {"i": 0}

    def alternating():
        v = vals[n["i"] % 2]
        n["i"] += 1
        return v
    eng.broker.durable_hold_verified = alternating
    fire()
    fire()
    pages = _incident_pages(eng)
    # each fire takes ONE observation (start, then True): they differ, so the second pages;
    # a mixed read (body from one, key from another) would suppress an UNVERIFIED body
    assert len(pages) == 2, [p[2][:60] for p in pages]
    assert pages[0][2].startswith(pp.LATCH_UNVERIFIED_TEXT), pages[0][2]


# ================================================================ Security S-B5-1 / S-B5-2 (B6)

def _runtime_secret() -> str:
    """A synthetic bot-token-shaped secret, built at run time (never a literal in the repo)."""
    return ":".join(["0" * 10, "".join(chr(ord("A") + (i * 7) % 26) for i in range(24))])


def _path_units(n: int) -> str:
    """``n`` 120-char path tokens; each collapses to a 7-char ``[path] `` on a page."""
    return ("/" + "a" * 116 + "/b ") * n


def _s1a_text(case: str, secret: str) -> tuple[str, str]:
    """(text, forbidden fragment): the fragment must never reach the output."""
    if case == "secret_straddles_the_raw_cap":
        return _path_units(34) + secret + " tail", secret.split(":")[1][:4]
    if case == "account_id_straddles_the_raw_cap":
        acct = "DU" + "0" * 6 + "1"
        return _path_units(34) + "q" * 10 + " " + acct + " tail", "DU0"
    if case == "a_token_straddles_the_limit":
        return "w " * 149 + "PARTIALTOKEN tail", "PA"
    raise AssertionError(case)


@pytest.mark.parametrize("case", ["secret_straddles_the_raw_cap", "account_id_straddles_the_raw_cap",
                                  "a_token_straddles_the_limit"])
def test_s1a_a_token_across_a_cut_is_dropped_whole_and_secrets_go_before_the_cap(monkeypatch, case):
    from stock_agent import logging_setup as ls
    secret = _runtime_secret()
    monkeypatch.setattr(ls, "configured_secret_values", lambda config=None: (secret,))
    text, frag = _s1a_text(case, secret)
    out = ls.page_safe_text(text, 300)
    assert len(out) <= 300 and frag not in out, out[-80:]


@pytest.mark.parametrize("limit", [300, 40])
def test_s1a_one_unbroken_over_long_run_is_withheld_and_nothing_raises(limit):
    from stock_agent.logging_setup import page_safe_text
    assert page_safe_text("A" * 10000, limit) == "[redacted]"      # B7: never blank

    class _Bad:
        def __str__(self):
            raise ValueError("no text")
    assert page_safe_text(_Bad(), limit) == "[redacted]"
    assert page_safe_text("short reason", limit) == "short reason"        # control


@pytest.mark.parametrize("text", [
    "orderId='4321 then more", 'permId="4321 then more', "orderId=#4321", "orderId: #4321",
    "orderId(4321)", "orderId [4321]", "order_id=('4321')", "execution id: (4321)",
    "execId=[4321]", "perm_id #4321", "executionId=(4321)"])
def test_s1b_an_id_after_an_open_quote_hash_or_bracket_is_removed(text):
    from stock_agent.logging_setup import page_safe_text
    out = page_safe_text("refused " + text + " ok", 300)
    assert "4321" not in out and "refused" in out, out


def test_s1b_controls_the_id_rewrite_is_idempotent_and_keeps_plain_words():
    from stock_agent.logging_setup import page_safe_text
    once = page_safe_text("orderId=4321 refused", 300)
    assert "4321" not in once and page_safe_text(once, 300) == once, once
    assert page_safe_text("the order was refused", 300) == "the order was refused"
    for t in ("orderId=4321 USD refused", "orderId [id] refused", "orderId=[amount] refused"):
        out = page_safe_text(t, 300)
        assert "]]" not in out and "4321" not in out and page_safe_text(out, 300) == out, out


def test_s2_no_test_file_carries_a_bot_token_shaped_literal():
    import re
    from pathlib import Path
    here = Path(__file__).resolve().parent
    pat = re.compile(r"\d{8,10}:[A-Za-z0-9_-]{16,}")
    hits = [p.name for p in sorted(here.glob("test_ibkr_b*.py")) if pat.search(p.read_text())]
    assert hits == [], hits


def test_s2_the_interlock_directory_fd_is_opened_o_directory_cloexec(tmp_path, monkeypatch):
    if not hasattr(os, "O_DIRECTORY"):
        pytest.skip("no O_DIRECTORY on this platform")
    seen = []
    real_open = os.open

    def rec_open(path, flags, *a, **kw):
        seen.append((str(path), flags))
        return real_open(path, flags, *a, **kw)
    monkeypatch.setattr(wil.os, "open", rec_open)
    p = tmp_path / "x.write-interlock"
    wil.write_state(p, wil.HELD, why="synthetic")
    dirs = [f for path, f in seen if path == str(tmp_path)]
    assert dirs, seen
    want = os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
    assert all(f & want == want for f in dirs), dirs


@pytest.mark.real_interlock
@pytest.mark.real_admission
def test_s2_an_on_disk_proof_started_value_is_page_safe_before_the_hold_cas(tmp_path, dress):  # noqa: F811
    from tests.test_ibkr_r15_da1_postprobe import _cleared, _close, _p
    from tests.test_ibkr_bootstrap_interlock import _boot, _rec
    data = _cleared(tmp_path, dress)
    rec = _rec(_p(data))
    hostile = "/srv/data/x/y orderId=4321 at USD 1000 " + "9" * 7
    wil.cas(_p(data), rec["nonce"], rec["state"], expect=rec["state"], proof_started=hostile)

    async def go():
        ib, c, seen = await _boot(data, must_connect=False)
        try:
            assert not c._interlock_armed
            held = _rec(_p(data))
            assert held["state"] == wil.HELD, held
            for txt in (str(held.get("why")), str(c._interlock_hold)):
                assert "never finished" in txt, txt
                for bad in ("/srv", "4321", "1000", "9" * 7):
                    assert bad not in txt, txt
        finally:
            await _close(c)
    run(go())
