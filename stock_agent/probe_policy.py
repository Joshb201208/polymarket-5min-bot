"""Stage 1 probe policy shared by the engine and the IBKR adapter (risk RULING, 3179d2b).

At Stage 1 the bot never concludes that the one-share probe is closed: there is no
automatic settlement, no ``settled`` record is written or honoured, and the read-only
stop monitor never goes quiet. The only publishable proof is the strict exact-one-share
working GTC stop proof. Everything else is unproven, paged (with normal dedupe) and
resolved by the staffed broker route with the text below.
"""

from __future__ import annotations

# Risk RULING (binding, exact text): the unverifiable-probe page AND the post-probe hold.
PROBE_STAFFED_TEXT = (
    "The bot cannot verify the one-share probe and its working stop. This does not mean the share is "
    "still open. At IBKR, refresh the exact live account and verify the position, executions, and ALL "
    "open or pending orders. If the stop filled or the account is flat, do not submit another SELL or "
    "replacement stop; confirm the fill/flat and no stray SELL, and escalate any mismatch or stray order. "
    "If exactly +1 share remains, take the separately approved staffed action only after definitive proof "
    "there is no valid stop and no working, pending, or unresolved SELL that could execute. If anything is "
    "uncertain, do not trade; contact the staffed broker route.")

# Stage 1: automatic probe settlement does not exist (neither created nor consumed).
PROBE_SETTLEMENT_ENABLED = False


def probe_stop_cid(ref: str) -> str:
    """Unit P: the one client order id the probe's bound fill-protection lane may use for
    its single initial protective stop; the client admits the stop slot only for it."""
    return f"{ref}-ps"
