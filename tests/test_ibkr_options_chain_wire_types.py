"""Lead audit (3 Dec, D31 check failure): real ib_async 2.1.0 delivers
OptionChain.underlyingConId and .multiplier as raw wire strings
(Decoder.securityDefinitionOptionParameter does no coercion). These tests drive the REAL
Decoder -> Wrapper path (no hand-built OptionChain) and prove:

1. the wire types themselves (str underlyingConId / multiplier, float strikes, str expirations);
2. IbkrOptionsData.get_option_contracts is NOT silently emptied by them (it never compares
   underlyingConId and compares multiplier via str());
3. the option-probe filters key on Contract.conId, which the real Decoder parses to int on
   positions; a str conId there is a refusal (fail-closed), never a silent miss;
4. option_probe / option_probe_hooks / options_exec_ibkr never read OptionChain fields.
"""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ib_async = pytest.importorskip("ib_async")
from ib_async.decoder import Decoder  # noqa: E402

from stock_agent.ibkr import option_probe_hooks as h  # noqa: E402
from stock_agent.ibkr.contracts import format_occ  # noqa: E402
from stock_agent.ibkr.ib_types import Contract  # noqa: E402
from stock_agent.ibkr.options_data import IbkrOptionsData  # noqa: E402
from test_ibkr_options_data import _make_opt_details, _StubIb  # noqa: E402

NOW = datetime(2026, 12, 3, 15, 30, tzinfo=timezone.utc)
SERVER_VERSION = 176


def _wire_chains(fields_rows: list[list[str]], req_id: int = 7) -> list:
    """Feed raw wire fields through the real ib_async Decoder into the real Wrapper."""
    async def run() -> list:
        ib = ib_async.IB()
        dec = Decoder(ib.wrapper, SERVER_VERSION)
        fut = ib.wrapper.startReq(req_id)
        for f in fields_rows:
            dec.interpret(["75", str(req_id), *f])
        dec.interpret(["76", str(req_id)])
        return await asyncio.wait_for(fut, 1)
    return asyncio.run(run())


def _row(exchange: str, und: str, tc: str, mult: str, exps: list[str], strikes: list[str]) -> list[str]:
    return [exchange, und, tc, mult, str(len(exps)), *exps, str(len(strikes)), *strikes]


def test_real_decoder_delivers_wire_strings():
    [ch] = _wire_chains([_row("SMART", "756733", "SMH", "100", ["20261231"], ["240", "245"])])
    assert type(ch).__name__ == "OptionChain"
    assert ch.underlyingConId == "756733" and type(ch.underlyingConId) is str      # NOT int
    assert ch.multiplier == "100" and type(ch.multiplier) is str
    assert ch.expirations == ["20261231"] and ch.strikes == [240.0, 245.0]
    assert ch.underlyingConId != 756733                                            # the v3 bug


def test_options_data_chain_discovery_is_not_emptied_by_wire_strings():
    exp = date(2026, 12, 31)
    ymd = exp.strftime("%Y%m%d")
    chains = _wire_chains([
        _row("SMART", "756733", "SMH", "100", [ymd], ["240", "245"]),
        _row("SMART", "756733", "SMH", "10", [ymd], ["240"]),              # mini: filtered by multiplier
        _row("CBOE", "756733", "SMH", "100", [ymd], ["240"]),              # non-SMART: filtered
    ])
    assert all(type(c.underlyingConId) is str for c in chains)
    ib = _StubIb(clock_fn=lambda: NOW)
    ib.contracts_by_key[("STK", "SMH")] = Contract(secType="STK", conId=756733, symbol="SMH", exchange="SMART",
                                                   currency="USD", localSymbol="SMH")
    ib.opt_chains[756733] = chains                                         # the stub keys on the int request id
    ib.details_by_query = [
        _make_opt_details("SMH", exp, 240.0, "C", con_id=9201, under_con_id=756733),
        _make_opt_details("SMH", exp, 245.0, "C", con_id=9202, under_con_id=756733),
    ]
    data = IbkrOptionsData(ib, broker=SimpleNamespace(connection_generation=1), clock=lambda: NOW,
                           settle_timeout_s=0.0)
    rows = asyncio.run(data.get_option_contracts("SMH", expiration_date="2026-12-31", type="call"))
    assert {r["symbol"] for r in rows} == {format_occ("SMH", exp, "C", 240), format_occ("SMH", exp, "C", 245)}


def test_options_data_wire_multiplier_variants_do_not_pass_as_100():
    # a non-canonical wire multiplier is excluded (str compare), never coerced to 100
    exp = date(2026, 12, 31)
    ymd = exp.strftime("%Y%m%d")
    for mult in ("100.0", " 100", ""):
        chains = _wire_chains([_row("SMART", "756733", "SMH", mult, [ymd], ["240"])])
        ib = _StubIb(clock_fn=lambda: NOW)
        ib.contracts_by_key[("STK", "SMH")] = Contract(secType="STK", conId=756733, symbol="SMH")
        ib.opt_chains[756733] = chains
        ib.details_by_query = [_make_opt_details("SMH", exp, 240.0, "C", con_id=9201, under_con_id=756733)]
        data = IbkrOptionsData(ib, broker=SimpleNamespace(connection_generation=1), clock=lambda: NOW,
                               settle_timeout_s=0.0)
        assert asyncio.run(data.get_option_contracts("SMH")) == []


def _wire_position(con_id: str, sec: str = "OPT", qty: str = "1") -> SimpleNamespace:
    async def run() -> list:
        ib = ib_async.IB()
        dec = Decoder(ib.wrapper, SERVER_VERSION)
        dec.interpret(["61", "3", "U0000001", con_id, "SMH", sec, "20261231", "240", "C", "100", "", "USD",
                       "SMH   261231C00240000", "SMH", qty, "1.5"])
        return list(ib.wrapper.positions.get("U0000001", {}).values())
    return asyncio.run(run())


def test_real_decoder_parses_position_con_id_to_int_and_probe_filters_match():
    [p] = _wire_position("9201")
    assert p.contract.conId == 9201 and type(p.contract.conId) is int
    assert type(p.contract.multiplier) is str                              # multiplier stays str; never keyed on
    assert h.held_non_stk([p], "U0000001") == {9201: 1}
    assert h._touches(p.contract, (9201, 9202)) is True                    # noqa: SLF001


def test_a_string_con_id_is_a_refusal_never_a_silent_miss():
    p = SimpleNamespace(account="U0000001", position=1.0,
                        contract=SimpleNamespace(conId="9201", secType="OPT", symbol="SMH"))
    assert h._touches(p.contract, (9201, 9202)) is None                    # noqa: SLF001  unreadable
    assert h.held_non_stk([p], "U0000001") is None                          # unreadable = no exemption


def test_probe_and_exec_modules_never_read_option_chain_fields():
    root = Path(__file__).resolve().parents[1] / "stock_agent" / "ibkr"
    pat = re.compile(r"underlyingConId|reqSecDefOptParams|OptionChain|\.expirations\b|\.strikes\b")
    for name in ("option_probe.py", "option_probe_hooks.py", "options_exec_ibkr.py", "combos.py"):
        assert not pat.search((root / name).read_text()), name
    src = (root / "options_data.py").read_text()
    assert "underlyingConId" not in src                                    # never compared, so never emptied
    assert 'str(getattr(ch, "multiplier", "")) != "100"' in src
