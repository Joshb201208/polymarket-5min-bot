"""The PDT waiver parser (lead PDT ruling P2): synthetic values only."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from stock_agent.ibkr import pdt_waiver as pw

NOW = datetime(2031, 3, 5, 14, 0, tzinfo=timezone.utc)
GOOD = {pw.ANSWER_KEY: "no.20310303T090000Z", pw.RECONFIRM_KEY: "no.20310305T120000Z",
        pw.EVIDENCE_KEY: "ab" * 32}


def test_a_well_formed_waiver_parses_to_utc_times():
    w = pw.parse(GOOD, NOW)
    assert w.answer_at == datetime(2031, 3, 3, 9, 0, tzinfo=timezone.utc)
    assert w.reconfirm_at == datetime(2031, 3, 5, 12, 0, tzinfo=timezone.utc)
    assert w.evidence_sha256 == "ab" * 32
    assert pw.check(GOOD, NOW) == (w, "")


def test_equal_times_and_a_reconfirm_exactly_now_are_valid():
    same = {**GOOD, pw.RECONFIRM_KEY: "no.20310303T090000Z"}
    assert pw.parse(same, NOW).reconfirm_at == pw.parse(same, NOW).answer_at
    at_now = {**GOOD, pw.RECONFIRM_KEY: "no.20310305T140000Z"}
    assert pw.parse(at_now, NOW).reconfirm_at == NOW


@pytest.mark.parametrize("key", pw.KEYS)
@pytest.mark.parametrize("value", [None, "", 7])
def test_an_absent_or_blank_key_is_invalid(key, value):
    bad = dict(GOOD)
    if value is None:
        del bad[key]
    else:
        bad[key] = value
    assert pw.check(bad, NOW)[0] is None
    with pytest.raises(pw.WaiverInvalid):
        pw.parse(bad, NOW)


@pytest.mark.parametrize("key", [pw.ANSWER_KEY, pw.RECONFIRM_KEY])
@pytest.mark.parametrize("value", ["yes.20310303T090000Z", "No.20310303T090000Z", "no", "no.",
                                   "no.20310303T0900Z", "no.20310303T090000", "no.20311303T090000Z",
                                   "no.20310230T090000Z", " no.20310303T090000Z", "no.20310303T090000Z ",
                                   "no.2031-03-03T09:00:00Z", "no.20310303t090000z"])
def test_a_malformed_answer_or_reconfirm_is_invalid(key, value):
    w, why = pw.check({**GOOD, key: value}, NOW)
    assert w is None and why


@pytest.mark.parametrize("value", ["0" * 64, "AB" * 32, "ab" * 31, "ab" * 33, "g" * 64, "ab" * 32 + "\n"])
def test_a_bad_evidence_hash_is_invalid(value):
    assert pw.check({**GOOD, pw.EVIDENCE_KEY: value}, NOW)[0] is None


def test_a_reconfirm_before_the_answer_or_after_now_is_invalid():
    assert pw.check({**GOOD, pw.RECONFIRM_KEY: "no.20310303T085959Z"}, NOW)[1] == (
        "the reconfirmation is earlier than the answer")
    assert pw.check({**GOOD, pw.RECONFIRM_KEY: "no.20310305T140001Z"}, NOW)[1] == (
        "the reconfirmation is in the future")


def test_an_unknown_clock_is_invalid():
    assert pw.check(GOOD, None)[0] is None                                    # type: ignore[arg-type]
    assert pw.check(GOOD, datetime(2031, 3, 5, 14, 0))[0] is None             # naive


def test_from_config_reads_exactly_the_three_keys_and_unset_is_invalid():
    class Cfg:
        IBKR_PDT_WAIVER_ANSWER = GOOD[pw.ANSWER_KEY]
        IBKR_PDT_WAIVER_RECONFIRM = GOOD[pw.RECONFIRM_KEY]
        IBKR_PDT_WAIVER_EVIDENCE_SHA256 = GOOD[pw.EVIDENCE_KEY]
        OTHER = "x"
    assert pw.from_config(Cfg()) == GOOD
    assert pw.check(pw.from_config(object()), NOW)[0] is None


def test_the_product_code_hardcodes_no_waiver_value():
    from pathlib import Path
    import re

    root = Path(pw.__file__).resolve().parents[1]
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="replace")
        assert not re.search(r"no\.[0-9]{8}T[0-9]{6}Z", text), path
