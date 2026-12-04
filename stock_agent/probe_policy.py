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


# Stage 1: automatic probe settlement does not exist (neither created nor consumed).
PROBE_SETTLEMENT_ENABLED = False


def probe_stop_cid(ref: str) -> str:
    """Unit P: the one client order id the probe's bound fill-protection lane may use for
    its single initial protective stop; the client admits the stop slot only for it."""
    return f"{ref}-ps"
