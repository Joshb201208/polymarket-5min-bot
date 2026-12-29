"""The IBSG gateway profile (tests/ibkr_ibsg_fake.py) answers in the shape seen at first
contact on 3 Dec 2026. Synthetic ids, round numbers."""

from __future__ import annotations

import pytest

from tests.ibkr_ibsg_fake import (
    IBSG_BARE_PER_CURRENCY_TAGS, IBSG_HEARTBEAT_S, IBSG_LEDGER_CURRENCIES, IBSG_LEDGER_TAGS, IBSG_SUMMARY_TAGS, IbsgIB, make_ibsg,
)
from tests.test_ibkr_equity import _MARKER, LIVE, _gateway_marker, run  # noqa: F401 - fixture


def _summary(ib):
    got = []
    ib.accountSummaryEvent += got.append
    ib.wrapper.startReq(1)
    ib.client.reqAccountSummary(1, "All", ",".join(IBSG_SUMMARY_TAGS))
    return got


def test_summary_is_exactly_the_21_tags_without_settled_cash_ready_or_regime():
    async def go():
        ib = IbsgIB((LIVE,))
        rows = _summary(ib)
        tags = [r.tag for r in rows]
        assert tags == list(IBSG_SUMMARY_TAGS) and len(tags) == 21
        assert not {"SettledCash", "AccountReady", "TradingType-S", "CashBalance"} & set(tags)
        assert {r.currency for r in rows if r.tag == "NetLiquidation"} == {"USD"}
    run(go())


def test_connect_batch_has_ready_regime_and_ledger_rows_in_usd_and_base_then_download_end():
    async def go():
        ib, c = make_ibsg(marker=_MARKER["path"])
        seen = []
        orig_end = ib.wrapper.accountDownloadEnd
        ib.wrapper.accountDownloadEnd = lambda a: (seen.append(("end", a)), orig_end(a))
        assert await c.connect()
        vals = {(v.tag, v.currency): v.value for v in ib.accountValues(LIVE)}
        assert vals[("AccountReady", "")] == "true" and vals[("TradingType-S", "")] == "STKNOPT"
        ledger = {cur for (tag, cur) in vals if tag.startswith("$LEDGER-")}
        assert ledger == set(IBSG_LEDGER_CURRENCIES)
        for cur in IBSG_LEDGER_CURRENCIES:
            for tag in IBSG_LEDGER_TAGS:
                float(vals[(tag, cur)])
        for tag in IBSG_LEDGER_TAGS:                            # prefixed only, never bare
            assert {cur for (t, cur) in vals if t == tag.removeprefix("$LEDGER-")} == set()
        for tag in IBSG_BARE_PER_CURRENCY_TAGS:                 # bare only, never prefixed
            assert {cur for (t, cur) in vals if t == tag} == set(IBSG_LEDGER_CURRENCIES)
            assert not [t for (t, _cur) in vals if t == "$LEDGER-" + tag]
        assert ("SettledCash", "USD") not in vals and ("SettledCash", "BASE") not in vals
        assert seen == [("end", LIVE)]
        assert c.stream._accts[LIVE].download_done
        await c.aclose()
    run(go())


def test_flat_account_is_silent_apart_from_180s_heartbeats_and_the_clock_is_controllable():
    async def go():
        ib, c = make_ibsg(marker=_MARKER["path"])
        assert await c.connect()
        rows = []
        ib.accountValueEvent += rows.append
        t0 = c.session._mono()
        assert ib.advance(420, heartbeats=True) == 2           # 180 s, 360 s
        assert 420 <= c.session._mono() - t0 < 425
        assert rows == []                                       # value silence while flat
        # rule 4: the Gateway stamps in America/New_York (15:03 UTC on a December day is 10:03)
        assert ib.account_times == ["10:03", "10:06"] == c.stream.account_times[-2:]   # after the connect beat
        assert ib.advance(5) == 0 and 425 <= c.session._mono() - t0 < 430
        assert IBSG_HEARTBEAT_S == 180.0
        await c.aclose()
    run(go())


def test_a_later_foreign_currency_ledger_row_can_be_pushed():
    async def go():
        ib, c = make_ibsg(marker=_MARKER["path"])
        assert await c.connect()
        ib.push_settled_by_date("EUR", value="100")
        assert {v.currency for v in ib.accountValues(LIVE) if v.tag == "SettledCashByDate"} == {"USD", "BASE", "EUR"}
        ib.push_ledger("EUR", value="100")
        assert {v.currency for v in ib.accountValues(LIVE) if v.tag.startswith("$LEDGER-")} == {"USD", "BASE", "EUR"}
        await c.aclose()
        await ib.connectAsync(clientId=1)                        # a new socket: a clean batch
        assert {v.currency for v in ib.accountValues(LIVE) if v.tag.startswith("$LEDGER-")} == {"USD", "BASE"}
    run(go())


def test_connectivity_codes_reach_the_session_and_keep_the_socket():
    async def go():
        ib, c = make_ibsg(marker=_MARKER["path"])
        assert await c.connect()
        ib.connectivity(1100)
        assert c.session.upstream_lost and ib.isConnected()
        ib.connectivity(1102)
        assert not c.session.upstream_lost
        ib.connectivity(1100)
        ib.connectivity(1101)
        assert not c.session.upstream_lost and c.session.last_error_code == 1101
        with pytest.raises(ValueError):
            ib.connectivity(2104)
        await c.aclose()
    run(go())
