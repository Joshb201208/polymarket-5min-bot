"""The live USD spend-proof reader (stock_agent.ibkr.settled_usd). Synthetic rows only.

Account value keys: https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates
SettledCashByDate shape: the lead's real-Gateway measurement (29 Dec 2026), one
YYYYMMDD:amount entry with digits, a point and digits; every other shape is refused.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from stock_agent.ibkr.settled_usd import NEGATIVE, PROVEN, REFUSED, schedule_usd, spend_proof

ACCT = "U0000001"
AT = datetime(2026, 12, 29, 15, 0, tzinfo=timezone.utc)      # 10:00 New York, same date in both zones
TODAY = "20261229"


def row(tag, value, currency="USD", account=ACCT):
    return SimpleNamespace(account=account, tag=tag, value=value, currency=currency)


def good(wallet="1000.0000", total=f"{TODAY}:800.0000000", segment=f"{TODAY}:700.5000000"):
    return [row("$LEDGER-CashBalance", wallet), row("SettledCashByDate", total), row("SettledCashByDate-S", segment)]


def read(rows, at=AT):
    return spend_proof(rows, account=ACCT, at=at, source="multi")


def test_proven_is_the_wallet_and_the_min_of_both_schedules():
    got = read(good())
    assert (got.state, got.wallet, got.settled, got.source, got.reason) == (PROVEN, D(1000), D("700.5"), "multi", None)


@pytest.mark.parametrize("missing", ["$LEDGER-CashBalance", "SettledCashByDate", "SettledCashByDate-S"])
def test_each_of_the_three_keys_is_required(missing):
    got = read([r for r in good() if r.tag != missing])
    assert got.state == REFUSED and missing in got.reason and got.wallet is None and got.settled is None


@pytest.mark.parametrize("stand_in", ["CashBalance", "$LEDGER-TotalCashBalance", "TotalCashValue", "SettledCash"])
def test_no_other_tag_stands_in_for_the_wallet(stand_in):
    rows = [r for r in good() if r.tag != "$LEDGER-CashBalance"] + [row(stand_in, "1000.0000")]
    assert read(rows).state == REFUSED


@pytest.mark.parametrize("currency", ["BASE", "SGD", "", "usd"])
def test_a_non_usd_row_is_never_a_substitute(currency):
    rows = [r for r in good() if r.tag != "SettledCashByDate"] + [row("SettledCashByDate", f"{TODAY}:900.0000000", currency)]
    got = read(rows)
    assert got.state == REFUSED and "SettledCashByDate USD is missing" in got.reason


def test_a_base_row_never_overrides_the_usd_row():
    got = read(good() + [row("$LEDGER-CashBalance", "99999.0000", "BASE"), row("SettledCashByDate-S", f"{TODAY}:9.0000000", "BASE")])
    assert (got.state, got.wallet, got.settled) == (PROVEN, D(1000), D("700.5"))


@pytest.mark.parametrize("label", ["All", "U0000002", ""])
def test_a_row_for_any_other_account_refuses_the_whole_read(label):
    got = read(good() + [row("SomeOtherTag", "1", account=label)])
    assert got.state == REFUSED and "another account" in got.reason


def test_conflicting_duplicates_are_refused_and_equal_duplicates_are_one():
    assert read(good() + [row("$LEDGER-CashBalance", "1000.0000")]).state == PROVEN
    got = read(good() + [row("$LEDGER-CashBalance", "1001.0000")])
    assert got.state == REFUSED and "conflicting" in got.reason


@pytest.mark.parametrize("raw", ["", " 100.0000", "100.0000 ", "100", "100.", ".5", "-.5", "1e3", "NaN", "inf",
                                 "+100.0000", "1,000.0000", "abc", None, 100])
def test_a_malformed_wallet_is_refused(raw):
    got = read(good(wallet=raw))
    assert got.state == REFUSED and got.wallet is None


def test_a_proven_negative_wallet_is_negative_not_refused():
    got = read(good(wallet="-0.0100"))
    assert (got.state, got.wallet, got.reason) == (NEGATIVE, D("-0.01"), "proven negative USD wallet")


def test_a_negative_settled_is_proven_negative():
    got = read(good(segment=f"{TODAY}:-50.0000000"))
    assert (got.state, got.settled, got.reason) == (NEGATIVE, D(-50), "proven negative USD settled")


def test_a_model_row_on_the_request_refuses():
    got = read(good() + [SimpleNamespace(account=ACCT, tag="NetLiquidation", value="1", currency="USD",
                                         modelCode="M")])
    assert got.state == REFUSED and "model" in got.reason


def test_masked_shapes_carry_no_digits_and_are_bounded():
    from stock_agent.ibkr.settled_usd import MASK_MAX, masked
    assert masked("20261229:5.0000000;20261230:4") == "DDDDDDDD:D.DDDDDDD;DDDDDDDD:D"
    assert len(masked("9" * 500)) == MASK_MAX + 3 and masked(None) == "<NoneType>"
    assert masked("\u00e9\n") == "??"


def test_any_decimal_count_with_digits_on_both_sides_reads():
    for raw, want in (("5.0", D(5)), ("5.00", D(5)), ("5.0000000", D(5)), ("5.12345678901", D("5.12345678901"))):
        assert schedule_usd(f"{TODAY}:{raw}", AT) == (want, None)
    assert read(good(wallet="1000.5")).wallet == D("1000.5")
    assert read(good(wallet="1000")).state == REFUSED                      # no point: not the shape


def test_the_measured_shape_reads_its_amount():
    assert schedule_usd(f"{TODAY}:12345.6700000", AT) == (D("12345.67"), None)
    assert schedule_usd(f"{TODAY}:0.0000000", AT) == (D(0), None)


def test_one_bad_schedule_refuses_both():
    got = read(good(segment="garbage"))
    assert got.state == REFUSED and got.reason.startswith("SettledCashByDate-S USD")


@pytest.mark.parametrize("raw,why", [
    (None, "not text"),
    (100, "not text"),
    ("", "measured"),
    ("20261229", "measured"),
    ("20261229:", "measured"),
    ("20261229:5", "measured"),                       # no point
    ("20261229:5.", "measured"),
    ("20261229:-.5", "measured"),
    ("20261229:--5.0", "measured"),
    ("20261229:.0000000", "measured"),
    ("20261229:+5.0000000", "measured"),
    ("20261229:5e3", "measured"),
    ("20261229:5.0000000 ", "measured"),
    (" 20261229:5.0000000", "measured"),
    ("20261229: 5.0000000", "measured"),
    ("2026122:5.0000000", "measured"),
    ("20261229:5.0000000;20261230:4.0000000;20261231:3.0000000", "measured"),   # a third entry: never observed
    ("20261229:5.0000000;20261229:4.0000000", "strictly increasing"),
    ("20261230:5.0000000;20261229:4.0000000", "strictly increasing"),
    ("20261229:5.0000000,20261230:4.0000000", "measured"),
    ("20261229:5.0000000;", "measured"),
    ("20261229:1,000.0000000", "measured"),
    ("\uff12\uff10\uff12\uff16\uff11\uff12\uff12\uff19:5.0000000", "measured"),   # non-ASCII digits
    ("20261332:5.0000000", "calendar"),
    ("20261228:5.0000000", "not today"),
    ("20261230:5.0000000", "not today"),
])
def test_schedule_refusals(raw, why):
    value, reason = schedule_usd(raw, AT)
    assert value is None and why in reason and not any(ch.isdigit() for ch in reason)


@pytest.mark.parametrize("raw,want", [
    # Risk ruling C (30 Dec 2026): the measured two-date shape after a buy (today, then the
    # next day); the minimum across dates: a later debit deducted, a later inflow never credited
    ("20261229:5.0000000;20261230:4.00000000", D("4.00000000")),
    ("20261229:4.0000000;20261230:5.00000000", D("4.0000000")),
])
def test_a_two_date_schedule_reads_at_its_minimum(raw, want):
    assert schedule_usd(raw, AT) == (want, None)


def test_the_baseline_must_be_today_in_new_york_too():
    late = datetime(2026, 12, 30, 2, 0, tzinfo=timezone.utc)          # 21:00 on the 29th in New York
    assert schedule_usd("20261230:5.0000000", late)[0] is None
    assert schedule_usd("20261229:5.0000000", late)[0] is None
    assert read(good(), at=late).state == REFUSED


def test_no_account_or_a_naive_time_is_refused():
    assert spend_proof(good(), account="", at=AT, source="multi").state == REFUSED
    assert spend_proof(good(), account=ACCT, at=AT.replace(tzinfo=None), source="multi").state == REFUSED


def test_reasons_carry_no_digits():
    """Security item 11: hold/page strings carry no account digits or amounts."""
    reasons = {read(good(wallet="-1.0000")).reason, read(good(segment=f"{TODAY}:-1.0000000")).reason,
               read(good(wallet="x")).reason, read(good() + [row("$LEDGER-CashBalance", "2.0000")]).reason,
               read(good() + [row("$LEDGER-CashBalance", "1.0000", account="U0000002")]).reason,
               read(good(total="20261228:1.0000000")).reason, read(good(segment="2026:1")).reason}
    assert all(r and not any(ch.isdigit() for ch in r) for r in reasons), reasons


@pytest.mark.parametrize("schedules", [
    [],                                                                     # both omitted
    [row("SettledCashByDate", f"{TODAY}:800.0000000")],                     # one omitted
    [row("SettledCashByDate-S", f"{TODAY}:700.5000000")],
    [row("SettledCashByDate", "800"), row("SettledCashByDate-S", "x")],    # malformed
    [row("SettledCashByDate", "20261228:800.0000000"),
     row("SettledCashByDate-S", "20261228:700.5000000")],                  # not today
])
def test_a_negative_wallet_is_negative_even_with_missing_or_bad_schedules(schedules):
    """Risk S3b (29 Dec 2026): wallet negativity is judged before the schedules."""
    got = read([row("$LEDGER-CashBalance", "-0.0100")] + schedules)
    assert (got.state, got.wallet, got.reason) == (NEGATIVE, D("-0.01"), "proven negative USD wallet")


@pytest.mark.parametrize("tag", ["SettledCashByDate", "SettledCashByDate-S"])
@pytest.mark.parametrize("others", [
    [],                                                                     # partner and wallet missing
    [row("$LEDGER-CashBalance", "x")],                                      # wallet malformed
    [row("$LEDGER-CashBalance", "1000.0000")],                              # partner missing
    "partner-bad",                                                          # partner malformed
    "partner-old",                                                          # partner not today
])
def test_a_negative_schedule_is_negative_even_with_its_partner_or_the_wallet_missing_or_bad(tag, others):
    """Risk T3 (29 Dec 2026): either exact, pinned, current-date schedule proven negative
    establishes NEGATIVE on its own."""
    partner = "SettledCashByDate-S" if tag == "SettledCashByDate" else "SettledCashByDate"
    if others == "partner-bad":
        others = [row("$LEDGER-CashBalance", "1000.0000"), row(partner, "x")]
    elif others == "partner-old":
        others = [row(partner, "20261228:700.5000000")]
    got = read([row(tag, f"{TODAY}:-0.0100000")] + others)
    assert (got.state, got.settled, got.reason) == (NEGATIVE, D("-0.01"), "proven negative USD settled")


@pytest.mark.parametrize("tag", ["SettledCashByDate", "SettledCashByDate-S"])
@pytest.mark.parametrize("case", ["conflict", "foreign", "model", "old", "shape", "naive", "no-account"])
def test_a_negative_schedule_on_an_invalid_request_or_unproven_date_stays_refused(tag, case):
    """Risk T3: a negative row is never trusted when the request itself is conflicted or out
    of scope, or when its own date or shape is unproven."""
    neg = row(tag, f"{TODAY}:-0.0100000")
    rows, at, account = [neg], AT, ACCT
    if case == "conflict":
        rows = [neg, row(tag, f"{TODAY}:-0.0200000")]
    elif case == "foreign":
        rows = [neg, row("$LEDGER-CashBalance", "1.0000", account="U0000002")]
    elif case == "model":
        rows = [neg, SimpleNamespace(account=ACCT, tag="NetLiquidation", value="1", currency="USD",
                                     modelCode="M1")]
    elif case == "old":
        rows = [row(tag, "20261228:-0.0100000")]
    elif case == "shape":
        rows = [row(tag, f"{TODAY}:-1")]
    elif case == "naive":
        at = AT.replace(tzinfo=None)
    else:
        account = ""
    got = spend_proof(rows, account=account, at=at, source="multi")
    assert got.state == REFUSED, got
