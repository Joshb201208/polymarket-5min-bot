"""Stage 1 probe policy shared by the engine and the IBKR adapter (risk RULING, 3179d2b).

At Stage 1 the bot never concludes that the one-share probe is closed: there is no
automatic settlement, no ``settled`` record is written or honoured, and the read-only
stop monitor never goes quiet. The only publishable proof is the strict exact-one-share
working GTC stop proof. Everything else is unproven, paged (with normal dedupe) and
resolved by the staffed broker route with the text below.
"""

from __future__ import annotations

# Risk RULING (binding, exact text): the unverifiable-probe page AND the post-probe hold.
# Risk (4 Dec, B2): exact text when the durable HELD could not be read back (mutex
# contention). Process / transport stop and exposure are separately verified facts and
# are never inferred here.
LATCH_UNVERIFIED_TEXT = (
    "Bot writes latched in this process; durable HOLD UNVERIFIED. Do not log in or take over "
    "under this receipt. Staffed broker route now."
)

LATCH_RECEIPT_LABEL = ("Latch receipt (in-process latch and durable read-back only); not an incident "
                       "classification.")
PROBE_STAFFED_TEXT = (
    "The bot cannot verify the one-share probe and its working stop. This does not mean the share is "
    "still open. At IBKR, refresh the exact live account and verify the position, executions, and ALL "
    "open or pending orders. If the stop filled or the account is flat, do not submit another SELL or "
    "replacement stop; confirm the fill/flat and no stray SELL, and escalate any mismatch or stray order. "
    "If exactly +1 share remains, take the separately approved staffed action only after definitive proof "
    "there is no valid stop and no working, pending, or unresolved SELL that could execute. If anything is "
    "uncertain, do not trade; contact the staffed broker route.")

# Risk q7b oracle addendum (03:15 UTC 4 Dec 2026, exact): the unprotected-share incident page.
# Each bracket is chosen only on proved facts; anything not proved takes the weaker form.
PROBE_BUY_VERIFIED = "Probe BUY verified +1."
PROBE_BUY_UNKNOWN = "Probe BUY may still be working or may have filled."
PROBE_STOP_REJECTED = "Initial stop rejected."
PROBE_STOP_CANCEL_CONFIRMED = "Cancel confirmed."
PROBE_STOP_UNVERIFIED = "Status or coverage unverified."
PROBE_STOP_NOT_EXECUTED = "Working stop not proven executed."
PROBE_INCIDENT_TAIL = ("All bot writes held. Staffed broker intervention required now. "
                       "This receipt grants no login, takeover, or trade authority.")


def probe_incident_text(*, buy_verified: bool, stop: str) -> str:
    """The exact Risk page body; ``stop`` must be one of the four stop sentences (any other
    value is replaced by the weakest one, never invented)."""
    if stop not in (PROBE_STOP_REJECTED, PROBE_STOP_CANCEL_CONFIRMED, PROBE_STOP_UNVERIFIED,
                    PROBE_STOP_NOT_EXECUTED):
        stop = PROBE_STOP_UNVERIFIED
    return f"{PROBE_BUY_VERIFIED if buy_verified is True else PROBE_BUY_UNKNOWN} {stop} {PROBE_INCIDENT_TAIL}"


# Lead ruling on Risk's optional point (df08ece): after the exact body, at most ONE separate
# line beginning "Observed:", carrying only a positively observed reason from this fixed,
# typed list: no ids, no paths, no inferred condition. Unknown key = no line.
PROBE_OBSERVED = {
    # risk on scenario C: ONLY with positive same-attempt pre-transport refusal evidence and
    # no contradicting "possibly handed" journal line (adapter probe_stop_not_handed)
    "stop_not_handed": "The bot did not hand a protective stop to the broker connection",
    "stop_proof_failed": "the bot's stop proof did not pass",
    "buy_not_terminal": "the probe BUY was not terminal when read",
    "buy_failed_after_handoff": "the probe BUY call failed after its frame was handed",
    # Risk 7 (B11): an unknown / raising / non-bool handoff hook is only a POSSIBLE handoff
    "buy_failed_after_possible_handoff": "the probe BUY call failed and its frame may have been handed",
    "buy_failed_after_acceptance": "the probe BUY was accepted by the broker connection, then a later call failed",
    "booking_failed": "booking the probe outcome failed",
    "write_refused": "a bot order write after the probe was refused",
}


def probe_q7b_page(*, durable_verified: bool, buy_verified: bool, stop: str, observed: str | None = None) -> str:
    """Risk on df08ece (6): the ONE q7b page body. A VERIFIED durable HOLD: exactly
    probe_incident_text + blank line + PROBE_STAFFED_TEXT. Otherwise: exactly the local-only
    LATCH_UNVERIFIED_TEXT (no checklist, no "stopped", no "flat"). Then, optionally, one
    "Observed:" line from PROBE_OBSERVED."""
    body = (probe_incident_text(buy_verified=buy_verified, stop=stop) + "\n\n" + PROBE_STAFFED_TEXT
            if durable_verified is True else LATCH_UNVERIFIED_TEXT)
    seen = PROBE_OBSERVED.get(observed or "")
    return body + (f"\nObserved: {seen}." if seen else "")


# Stage 1: automatic probe settlement does not exist (neither created nor consumed).
PROBE_SETTLEMENT_ENABLED = False

# risk on B6 (4) / lead ruling: the probe-stop / probe-hold / all-writes-hold page family.
# For these keys ONLY, no layer suppresses by key: the alert service suppresses a page only
# when the same full identity was earlier DELIVERED with an exactly-True ack, and no
# throttle state is recorded before that ack. Every other alert keeps its own throttle.
# risk on B8 (4): also the recovery "not terminal" page (probe-open), the sticky "sent, booking
# failed" page (probe-finish) and every post-handoff / ambiguous probe outcome (probe-unknown);
# only a positively pre-handoff / known-not-sent outcome stays outside (probe-failed, probe-ledger)
# lead M10 (B10): the recovery "not visible" page (probe-missing) is an unresolved possible handoff
PROBE_PAGE_KEY_PREFIXES = ("probe-lane:", "probe-hold:", "probe-stop:", "probe-open:", "probe-finish:",
                           "probe-unknown:", "probe-missing:")
HOLD_PAGE_KEYS = frozenset({"all-writes-held", "all-writes-durable", "post-probe-held", "write-interlock",
                            "retire-held-write-failed", "regime-lapse"})
SESSION_KEY_PREFIX = "ibkr:"          # the IBKR session prefixes its own page keys
# tester T1 on B7: the scheduler's own probe-stop / hold pages (hyphenated keys, raised
# every tick): the post-probe hold and the read-only probe-stop monitor / re-check pages
# risk on B8 (4): plus the probe-send failure that may have been handed to IBKR (only a
# positively pre-handoff failure keeps the ordinary "ibkr-probe-send" key)
SCHEDULER_PAGE_KEYS = frozenset({"ibkr-post-probe-held", "ibkr-probe-monitor-down", "ibkr-probe-monitor",
                                 "ibkr-probe-recheck", "ibkr-probe-send-unknown"})


def is_incident_page_key(key: object) -> bool:
    """True for a probe-stop / probe-hold / all-writes-hold page key (engine or session form)."""
    if type(key) is not str:
        return False
    if key.startswith(PROBE_PAGE_KEY_PREFIXES) or key in SCHEDULER_PAGE_KEYS:
        return True
    return (key[len(SESSION_KEY_PREFIX):] if key.startswith(SESSION_KEY_PREFIX) else key) in HOLD_PAGE_KEYS


def probe_stop_cid(ref: str) -> str:
    """Unit P: the one client order id the probe's bound fill-protection lane may use for
    its single initial protective stop; the client admits the stop slot only for it."""
    return f"{ref}-ps"


class StopNotListed(str):
    """Risk on 3721d2e (5): a stop-proof reason that is ONLY "the probe's stop is not listed
    at IBKR", typed with the probe ref, the lane attempt and the connection generation the
    proof read on. The engine suppresses a re-proof page for it only when all of these equal
    the delivered first page's incident; anything else pages. Risk on B4 (2): it also
    carries the broker event mark and the coverage epoch sampled BEFORE the read; the
    client types the result only when neither (nor the generation) moved during the read,
    and a late result is never typed."""

    ref: str | None = None
    attempt: str | None = None
    gen: int | None = None
    mark: int | None = None
    epoch: str | None = None

    def __new__(cls, text: str, *, ref: str | None = None, attempt: str | None = None,
                gen: int | None = None, mark: int | None = None, epoch: str | None = None) -> "StopNotListed":
        o = super().__new__(cls, text)
        o.ref, o.attempt, o.gen, o.mark, o.epoch = ref, attempt, gen, mark, epoch
        return o
