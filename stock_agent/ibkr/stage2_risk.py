"""Stage 2 entry risk (item 4; Risk ruling 133b1567 and ramp addendum e4f32657, 28 Dec 2026).

Every number comes from the audited envelope (stage2_envelope.Envelope, item 1); nothing
here widens it. Unknown, stale or missing input = refuse (fail closed).

a. Exposure gate, checked inside fence_debit's BEGIN IMMEDIATE (``check_and_reserve``):
   - all-in cost <= max_order_usd, and the symbol's exposure after it <= max_order_usd
     (no scaling into one symbol);
   - gross long (max of GrossPositionValue and own held marks) + pending entry commitments
     + cost <= min(max_gross_pct x NetLiquidation, max_gross_usd);
   - at most max_symbols held / working / unknown / reserved symbols;
   - SettledCash - pending commitments - cost >= 0;
   - the NY day's new-entry debits (reserved amounts while open, filled all-in once
     released; sales never replenish) + cost <= max_day_usd.
b. Durable reservations (table s2_res), written in that same transaction. One is released
   only by ``release`` with a definitive broker status (Filled / Cancelled / ApiCancelled),
   reconciled executions and a known all-in fill amount. Anything else, including
   Inactive or a missing fee, keeps it across restarts.
c. Daily loss latch (table s2_loss, one row per NY session). The baseline is NetLiquidation
   from a trusted, reconciled account read between BASELINE_EARLIEST before and
   BASELINE_LATEST after the session open. The threshold is fixed at baseline time:
   min(loss_pct x baseline, loss_usd).
   - decline = baseline + operator-recorded flows since the baseline - NetLiquidation;
     decline >= threshold trips it durably.
   - While tripped: no new entries, and ``observe`` asks the client to cancel its
     working ENTRY orders (protection is untouched, nothing is liquidated).
   - A tripped session never reopens. The next session opens only with its own trusted,
     reconciled baseline. No baseline today = no entries.
   - The send-time snapshot measures it too (``snapshot`` -> ``send_trip_tx``): a decline
     at or over the threshold is written durably and the working entries are cancelled
     BEFORE the refusal is returned (Risk HOLD d940dcef, blocker 5).
e. Rollback evidence (Risk HOLD d940dcef blocker 5; Risk's advance ruling on ee24ace;
   Security S1): every Stage 2 change is a row in s2_log or a counted row. The state
   (stage2_witness.state: s2_log sequence + keyed HMAC chain, tripped session dates, first
   entry phase, claim / reservation / release / flow counts; no money) is stamped into
   an external witness OUTSIDE DATA_DIR, inside the transaction BEFORE COMMIT, and into
   the orders ``.hw`` (stamped next, also before COMMIT). The DB must EQUAL the witness.
   Anything else (behind, ahead after a crash, diverged, a missing / unreadable witness
   once there is history, another account / epoch / DB file) is a sticky HARD HOLD: no
   new entries, no baseline, no first-entry discharge, no Stage 2 write; no clear.
d. First-live checkpoint (table s2_first). The first ordinary Stage 2 entry is limited to
   first_entry_usd all-in. No other entry is allowed until ``settle_first_entry`` has
   seen its reservation released (definitive) and, for any filled quantity, the bracket
   PROTECTED.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from stock_agent.ibkr import stage2_caps
from stock_agent.ibkr.entry_fence import FenceRefused, session_hours

logger = logging.getLogger(__name__)

SNAP_MAX_AGE = timedelta(seconds=30)       # snapshot -> send, on the gateway-checked clock
FINAL_GROSS = Decimal("0.98")              # Risk S5: 0.98 x NetLiq - GPV (borrowing off in live)
BASELINE_EARLIEST = timedelta(hours=6)     # before the NY open
BASELINE_LATEST = timedelta(minutes=15)    # after the NY open
DEFINITIVE = frozenset({"Filled", "Cancelled", "ApiCancelled"})
LATCH_BLOCK = "s2_loss_latch"

SCHEMA = """
CREATE TABLE IF NOT EXISTS s2_res (
  ref TEXT PRIMARY KEY, symbol TEXT NOT NULL, con_id INTEGER NOT NULL, qty TEXT NOT NULL,
  cost TEXT NOT NULL, ny_day TEXT NOT NULL, at TEXT NOT NULL, first INTEGER NOT NULL DEFAULT 0,
  status TEXT, filled_qty TEXT, filled_all_in TEXT, released_at TEXT
);
CREATE TABLE IF NOT EXISTS s2_loss (
  session TEXT PRIMARY KEY, baseline TEXT NOT NULL, baseline_at TEXT NOT NULL, threshold TEXT NOT NULL,
  last_nlv TEXT, last_at TEXT, decline TEXT, tripped_at TEXT, trip_reason TEXT
);
CREATE TABLE IF NOT EXISTS s2_flows (
  id INTEGER PRIMARY KEY AUTOINCREMENT, amount TEXT NOT NULL, at TEXT NOT NULL, by TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS s2_first (
  id INTEGER PRIMARY KEY CHECK (id = 1), ref TEXT NOT NULL, cost TEXT NOT NULL, at TEXT NOT NULL,
  settled_at TEXT, evidence TEXT
);
CREATE TABLE IF NOT EXISTS s2_confirm (
  nonce TEXT PRIMARY KEY, ref TEXT NOT NULL, ny_day TEXT NOT NULL, by TEXT NOT NULL, requested_at TEXT NOT NULL,
  claimed_at TEXT NOT NULL, outcome TEXT, reason TEXT, finished_at TEXT
);
CREATE TABLE IF NOT EXISTS s2_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL, at TEXT NOT NULL
);
"""


def ensure(db: Any) -> None:
    """Create the item 4 tables (IF NOT EXISTS: also valid inside an open transaction)."""
    for stmt in SCHEMA.split(";"):
        if stmt.strip():
            db.execute(stmt)


def _dec(v: Any) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        d = v if isinstance(v, Decimal) else Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def _iso(at: datetime) -> str:
    if at.tzinfo is None:
        raise ValueError("a time without a time zone")
    return at.astimezone(timezone.utc).isoformat()


def _log(db: Any, kind: str, ref: str, at: datetime, **detail: Any) -> None:
    db.execute("INSERT INTO s2_log (kind, ref, detail, at) VALUES (?,?,?,?)",
               (kind, ref, json.dumps({k: str(v) for k, v in detail.items()}, sort_keys=True), _iso(at)))


# fixed trip reasons (Security S2 on d940dcef: no account-derived money in any reason text;
# the figures stay in the root-only s2_loss / s2_log columns)
TRIP_OBSERVE = "decline at or over the loss threshold"
TRIP_SEND = "decline at or over the loss threshold (send-time snapshot)"


class LossTripped(FenceRefused):
    """The send-time check found the loss threshold reached (the trip is already durable)."""


# ------------------------------------------------------------------ rollback evidence (e)
# The Stage 2 rollback witness outside DATA_DIR (stage2_witness; Risk's advance ruling on
# ee24ace, Security S1 on d940dcef). The store gives its connection the witness config.


def _witness_cfg(db: Any) -> Any:
    return getattr(db, "s2_witness", None)


def rollback_reason(db: Any) -> str | None:
    """None, or the fixed category of why the Stage 2 risk state cannot be trusted (HOLD)."""
    from stock_agent.ibkr import stage2_witness
    return stage2_witness.reason(db, _witness_cfg(db))


def rollback_guard(db: Any) -> str | None:
    """rollback_reason, sticky for evidence of a restore (witness + DB ``s2_hold``)."""
    from stock_agent.ibkr import stage2_witness
    why = stage2_witness.guard(db, _witness_cfg(db))
    if stage2_witness.is_sticky(why):
        logger.critical("Stage 2 risk state: %s", why)
    return why


def stamp(db: Any) -> bool:
    """Inside the transaction, after its writes and BEFORE COMMIT: the witness first."""
    from stock_agent.ibkr import stage2_witness
    return stage2_witness.stamp(db, _witness_cfg(db))


# ------------------------------------------------------------------ snapshot


@dataclass(frozen=True)
class Snapshot:
    at: datetime | None                    # oldest input, gateway-checked clock (UTC)
    equity: Decimal | None                 # NetLiquidation (USD)
    settled_usd: Decimal | None            # SettledCash (USD)
    gross_long: Decimal | None             # GrossPositionValue (USD)
    held: dict[str, Decimal] = field(default_factory=dict)          # own long marks by symbol
    working: tuple[tuple[str, str, Decimal], ...] = ()              # (ref, symbol, open debit)
    unknown: tuple[tuple[str, str, Decimal], ...] = ()              # unresolved intents
    gaps: tuple[str, ...] = ()
    # Risk S5 (29 Dec 2026), live only: the final bundle's own terms for the BUY room cap
    live: bool = False
    wallet_usd: Decimal | None = None      # this snapshot's own Multi: $LEDGER-CashBalance USD
    cash_usd: Decimal | None = None        # this snapshot's own summary: TotalCashValue USD
    holds: Decimal | None = None           # own fills not yet shown by the account (ExecBook)
    pdt: Any = None                        # lead PDT rulings: pdt_gate.PdtInputs (live only)

    @property
    def ny_day(self) -> date | None:
        from stock_agent.ibkr.calendar import ET
        return None if self.at is None else self.at.astimezone(ET).date()


async def snapshot(client: Any) -> Snapshot:
    """Fresh account summary, positions with marks, all-client open orders and unresolved
    write-ahead intents. Any failure or unknown amount is a gap (check_and_reserve refuses)."""
    from stock_agent.ibkr.account_proof import proof_gaps
    from stock_agent.ibkr.client import _usd
    from stock_agent.ibkr.mapping import bot_symbol, server_status

    proven = False                      # Risk R12: this snapshot's own clock evidence held
    coherent = False                    # Risk T4: this snapshot's own summary passed proof_gaps
    gaps: list[str] = []
    at = equity = settled = gpv = wallet = cash = holds = pdt = None
    raw_execs: list[Any] | None = None
    held: dict[str, Decimal] = {}
    working: list[tuple[str, str, Decimal]] = []
    unknown: list[tuple[str, str, Decimal]] = []
    live = getattr(getattr(client, "settings", None), "allow_live", None) is True
    read = None
    epoch = getattr(client, "_capital_epoch", None)   # Risk T2: bound across every await below
    try:
        if live:                # Risk S2: this snapshot's own Multi read, never a shared attribute
            _rows, summary, sent_at, read = await client._account_bundle()
        else:
            _rows, summary, sent_at = await client._account_view()
        clock, clock_proof = await client._check_clock_proven()   # Risk R5: positive clock evidence
        at = min(clock, sent_at).astimezone(timezone.utc)
        equity, settled, gpv = (_usd(summary, t) for t in ("NetLiquidation", "SettledCash", "GrossPositionValue"))
        if live:
            # Risk 29 Dec 2026: live settled cash comes only from the request-scoped spend
            # proof (the real gateway sends no summary SettledCash): min(wallet, settled).
            spend = client.spend_proof(at, read)
            settled = min(spend.wallet, spend.settled) if spend.state == "proven" else None
            wallet = spend.wallet if spend.state == "proven" else None
            cash = _usd(summary, "TotalCashValue")
            if cash is None:
                gaps.append("TotalCashValue is not a USD amount in this refresh")
            # Risk T1 (29 Dec 2026): the final summary itself must be coherent (no conflicting
            # duplicate of a pinned row: Capture.add keeps the last value) and complete
            pg = proof_gaps(summary)
            gaps += [f"final account summary: {g}" for g in pg]
            coherent = not pg
            if gpv is not None and gpv < 0:
                gaps.append("GrossPositionValue is negative")
            if spend.state == "negative":
                client._spend_negative(spend.reason)
            if settled is None:
                gaps.append(f"spend proof: {spend.reason}")
            try:                          # the durable latch also holds Stage 2 BUYs after a restart
                negative = client.orders.spend_negative_open()
            except Exception as e:  # noqa: BLE001 - unreadable latch = latched
                negative = [("unreadable", type(e).__name__, "")]
            if negative:
                gaps.append("spend_negative latched; an operator must review and clear it")
            try:                          # Risk S4: the durable short_position latch
                short = client.orders.short_position_open()
            except Exception as e:  # noqa: BLE001 - unreadable latch = latched
                short = [("unreadable", type(e).__name__, "")]
            if short:
                gaps.append("short_position latched; an operator must review and clear it")
        for name, v in (("NetLiquidation", equity), ("SettledCash", settled), ("GrossPositionValue", gpv)):
            if v is None:
                gaps.append(f"{name} is not a USD amount in this refresh")
        if equity is not None and equity <= 0:
            gaps.append("NetLiquidation is not positive")
        if live:            # PDT P4: today's executions journalled (strict) before the last reads
            raw_execs = await client._journal_executions(strict=True)
        positions = await client._positions()
        portfolio = {int(getattr(i.contract, "conId", 0) or 0): i for i in client.ib.portfolio(client.account)}
        for p in positions:
            if p.account != client.account:
                continue
            qty = _dec(p.position)
            if qty is None:
                gaps.append("a position quantity is unknown")
                continue
            if qty == 0:
                continue
            sym = bot_symbol(p.contract)
            if qty < 0:
                gaps.append(f"{sym}: a short position (Stage 2 is long only)")
                if live and not short:    # Risk S4: _positions latches it; this snapshot holds too
                    gaps.append("short_position latched; an operator must review and clear it")
                continue
            item = portfolio.get(int(getattr(p.contract, "conId", 0) or 0))
            mv = _dec(getattr(item, "marketValue", None)) if item is not None else None
            avg = _dec(getattr(p, "avgCost", None))
            if mv is None or mv < 0 or avg is None or avg < 0:
                gaps.append(f"{sym}: the position has no current mark")
                continue
            held[sym] = held.get(sym, Decimal(0)) + max(mv, qty * avg)
        seen: set[str] = set()
        for t in await client._refresh_open():
            ref = getattr(t.order, "orderRef", "") or ""
            seen.add(ref)
            if server_status(t) in ("Cancelled", "ApiCancelled", "Inactive", "Filled"):
                continue
            bound = client._open_debit(t)
            if bound is None:
                gaps.append(f"{bot_symbol(t.contract)}: a working order has no executable bound")
                continue
            if bound[0] > 0:
                working.append((ref, bot_symbol(t.contract), bound[0]))
        for ref, (cost, _m) in client.orders.open_intents().items():
            if ref not in seen:
                unknown.append((ref, f"?{ref}", Decimal(str(cost))))
        if live:   # Risk T2: holds read AFTER the last read, and no capital event since the start
            try:                          # Risk S5: own fills the account does not show yet
                book = client._hold_book()
                holds = None if client._holds_bad else book.held()
            except Exception as e:  # noqa: BLE001 - unknown holds = refuse
                logger.warning("Stage 2 hold book unreadable: %s", type(e).__name__)
            if holds is None:
                gaps.append("the own-fill hold book is unreadable")
            if epoch is None or getattr(client, "_capital_epoch", None) != epoch:
                gaps.append("a capital event arrived during the Stage 2 snapshot")
            pdt = _pdt_inputs(client, at, working, unknown, raw_execs)
        if live and settled is not None:   # Risk S2: age, token and liveness after the last await
            spend = client.spend_proof(at, read)
            if spend.state != "proven":
                settled = wallet = None
                gaps.append(f"spend proof: {spend.reason}")
        if not client._clock_proof_ok(clock_proof):      # re-checked after the last await
            gaps.append("the gateway clock is not proven for this snapshot")
        else:
            proven = True
    except Exception as e:  # noqa: BLE001 - unknown = refuse
        gaps.append(f"the Stage 2 snapshot failed ({type(e).__name__})")
    final = {"live": live, "wallet_usd": wallet, "cash_usd": cash, "holds": holds, "pdt": pdt}
    snap = Snapshot(at, equity, settled, gpv, held, tuple(working), tuple(unknown), tuple(gaps), **final)
    if at is not None and equity is not None and equity > 0:
        if not proven or (live and not coherent):
            # Risk R12: an unproven date/NLV never measures or trips the latch; only a trip
            # that is already durable for that day retries its cancel (the gap refuses anyway).
            # Risk T4 (29 Dec 2026): nor does a live summary proof_gaps rejected (a conflicting
            # duplicate NLV keeps only its last value): no new trip, no new cancel.
            await durable_trip_cancel(client, snap)
        elif (why := await send_trip(client, snap)) is not None:
            snap = Snapshot(at, equity, settled, gpv, held, tuple(working), tuple(unknown), tuple(gaps) + (why,),
                            **final)
    return snap


def _pdt_inputs(client: Any, at: datetime, working: list[tuple[str, str, Decimal]],
                unknown: list[tuple[str, str, Decimal]], raw_execs: list[Any] | None = None) -> Any:
    """Lead PDT rulings P2/P4/E: this snapshot's own PDT evidence, computed after its last
    read. The day-trade count comes only from a durable fill journal (else None = refuse);
    exposure from today's journalled fills plus outstanding BUY orders and unresolved
    intents; the waiver from the effective config. Never raises (unknown = None parts)."""
    from stock_agent.ibkr import day_trades, pdt_gate, pdt_waiver
    from stock_agent.ibkr.calendar import ET

    trades = exposure = None
    try:
        today = at.astimezone(ET).date()
        first = pdt_gate.window(today)[0]
        activities = client.fills.activities()
        recent = [a for a in activities
                  if datetime.fromisoformat(str(a["transaction_time"])).astimezone(ET).date() >= first]
        gap = (pdt_gate.raw_scope_gap(raw_execs, client.account) if raw_execs is not None
               else "no strict execution read in this snapshot")                    # Risk V2
        gap = gap or pdt_gate.evidence_gap(client.fills, client.account, first)      # Risk V1
        if gap is None and any(a.get("account") != client.account for a in recent):
            gap = "a journalled fill in the window has no pinned account"            # Risk U3
        if gap is not None:
            logger.warning("Stage 2 PDT inputs unknown: %s", gap)
        else:
            if getattr(client.fills, "persistent", False) is True:
                trades = day_trades.count(activities, at)[0]
            exposure = pdt_gate.exposure(recent, today,
                                         [(r, s) for r, s, _ in working] + [(r, s) for r, s, _ in unknown])
    except Exception as e:  # noqa: BLE001 - unknown = refuse
        logger.warning("Stage 2 PDT inputs unreadable: %s", type(e).__name__)
    waiver, why = pdt_waiver.check(pdt_waiver.from_config(getattr(client, "config", None)), at)
    return pdt_gate.PdtInputs(trades, exposure, waiver, why)


async def durable_trip_cancel(client: Any, snap: Snapshot) -> None:
    """Read only: when the snapshot day's latch is ALREADY tripped (durably, by a proven
    measurement), retry the cancel of working entries. Writes nothing; never trips."""
    try:
        row = client.orders.s2_latch(snap.ny_day) if snap.ny_day is not None else None
    except Exception as e:  # noqa: BLE001 - unreadable: no new side effect (entries refused by the gap)
        logger.warning("Stage 2 latch read failed on an unproven snapshot: %s", type(e).__name__)
        return
    if not row or row.get("tripped_at") is None:
        return
    cancel = getattr(client, "cancel_working_entries", None)
    if cancel is not None:
        try:
            await cancel("daily loss latch")
        except Exception as e:  # noqa: BLE001 - entries stay refused either way; observe retries
            logger.exception("Stage 2 cancel of working entries failed: %s", e)


async def send_trip(client: Any, snap: Snapshot) -> str | None:
    """Blocker 5 (send time): measure the latch on this snapshot's NetLiquidation. At or over
    the threshold the trip is written durably (its own transaction, committed), THEN the
    working entries are cancelled (client.cancel_working_entries: unfilled bracket parents
    only, never a stop); check_and_reserve then refuses on the durable latch. Returns a
    gap when the trip could not be written (the send is refused and the latch faults)."""
    try:
        got = client.orders.s2_send_trip(ny_day=snap.ny_day, nlv=snap.equity, at=snap.at)
    except Exception as e:  # noqa: BLE001 - not persisted: refuse now, fault the latch
        client._s2_latch_fault = f"send-time trip not saved ({type(e).__name__})"
        logger.critical("Stage 2 send-time loss check could not be saved: %s", type(e).__name__)
        return f"the send-time loss check could not be saved ({type(e).__name__})"
    if got.get("tripped"):
        if got.get("new_trip"):
            logger.warning("Stage 2 daily loss latch tripped at send time: entry refused, working entries cancelled")
        cancel = getattr(client, "cancel_working_entries", None)
        if cancel is not None:
            try:
                await cancel("daily loss latch")
            except Exception as e:  # noqa: BLE001 - entries stay refused either way; observe retries
                logger.exception("Stage 2 cancel of working entries failed: %s", e)
    return None


def send_trip_tx(db: Any, *, ny_day: date | None, nlv: Decimal, at: datetime) -> dict[str, Any]:
    """Inside the caller's transaction: trip today's latch durably when this send-time
    NetLiquidation is at or over the threshold. Never sets a baseline."""
    ensure(db)
    if ny_day is None or rollback_guard(db) is not None:
        return {"tripped": False, "new_trip": False}       # refused by _latch_reason anyway
    key = ny_day.isoformat()
    row = db.execute("SELECT baseline, baseline_at, threshold, tripped_at FROM s2_loss WHERE session=?",
                     (key,)).fetchone()
    if row is None:
        return {"tripped": False, "new_trip": False}       # no baseline: refused anyway
    if row[3] is not None:
        return {"tripped": True, "new_trip": False}
    decline = Decimal(row[0]) + _flows_since(db, row[1]) - nlv
    if decline < Decimal(row[2]):
        return {"tripped": False, "new_trip": False}
    why = TRIP_SEND
    db.execute("UPDATE s2_loss SET last_nlv=?, last_at=?, decline=?, tripped_at=?, trip_reason=? WHERE session=?",
               (str(nlv), _iso(at), str(decline), _iso(at), why, key))
    _log(db, "trip", "", at, session=key, decline=decline, threshold=row[2], source="send")
    return {"tripped": True, "new_trip": True}


# ------------------------------------------------------------------ envelope numbers


def _env(env: Any) -> dict[str, Any]:
    from stock_agent.ibkr import stage2_envelope

    try:                                  # item 1's validator: pinned step, never looser
        stage2_envelope.validate(env)
    except Exception as e:  # noqa: BLE001 - any doubt about the envelope refuses
        raise FenceRefused("the Stage 2 envelope is missing or invalid") from None
    out: dict[str, Any] = {}
    for k in ("max_order_usd", "max_day_usd", "max_gross_pct", "max_gross_usd", "loss_pct", "loss_usd",
              "first_entry_usd"):
        d = _dec(getattr(env, k, None))
        if d is None or d <= 0:
            raise FenceRefused(f"the Stage 2 envelope {k} is missing or invalid")
        out[k] = d
    if out["max_gross_pct"] > 1 or out["loss_pct"] > 1:
        raise FenceRefused("the Stage 2 envelope percentages must be fractions (0 < x <= 1)")
    n = getattr(env, "max_symbols", None)
    if type(n) is not int or n < 1:
        raise FenceRefused("the Stage 2 envelope max_symbols is missing or invalid")
    out["max_symbols"] = n
    return out


def loss_threshold(env: Any, baseline: Decimal) -> Decimal:
    e = _env(env)
    return min(e["loss_pct"] * baseline, e["loss_usd"])


# ------------------------------------------------------------------ (a) + (b) + (d) in the fence txn


def _open_res(db: Any) -> list[tuple[str, str, Decimal]]:
    return [(r, s, Decimal(c)) for r, s, c in
            db.execute("SELECT ref, symbol, cost FROM s2_res WHERE released_at IS NULL ORDER BY at")]


def day_used(db: Any, ny_day: date) -> Decimal:
    total = Decimal(0)
    for cost, released, filled in db.execute(
            "SELECT cost, released_at, filled_all_in FROM s2_res WHERE ny_day=?", (ny_day.isoformat(),)):
        total += Decimal(cost) if released is None else Decimal(filled)
    return total


def check_and_reserve(db: Any, o: Any, snap: Snapshot, env: Any) -> None:
    """Inside the caller's BEGIN IMMEDIATE (fence_debit): refuse (FenceRefused) or insert the
    durable reservation of ``o`` (entry_fence.FenceOrder). The caller commits or rolls back."""
    ensure(db)
    if (held := rollback_guard(db)) is not None:
        raise FenceRefused(held)
    e = _env(env)
    if snap.gaps:
        raise FenceRefused("Stage 2 inputs unknown: " + "; ".join(snap.gaps))
    if snap.at is None or snap.equity is None or snap.settled_usd is None or snap.gross_long is None:
        raise FenceRefused("Stage 2 inputs unknown (equity, settled cash or gross position value)")
    if o.at is None or o.at.tzinfo is None:
        raise FenceRefused("the order clock is unknown")
    if not timedelta(0) <= o.at - snap.at <= SNAP_MAX_AGE:
        raise FenceRefused(f"the Stage 2 account snapshot is not 0..{SNAP_MAX_AGE.seconds}s old at the send")
    if o.ny_day is None or o.ny_day != snap.ny_day:
        raise FenceRefused("the New York day of the order and the snapshot differ")
    cost = _dec(o.cost)
    sym = str(o.symbol or "").strip()
    if cost is None or cost <= 0:
        raise FenceRefused("the order has no bounded all-in cost")
    if not sym or not o.ref:
        raise FenceRefused("the order has no symbol or client order id")
    if not o.buy:
        raise FenceRefused("Stage 2 reserves opening longs only")
    if db.execute("SELECT 1 FROM s2_res WHERE ref=?", (o.ref,)).fetchone():
        raise FenceRefused(f"{o.ref} already holds a Stage 2 reservation (never sent twice)")
    # (c) the latch, durable and re-measured on this snapshot (a trip is written by observe)
    if (why := _latch_reason(db, snap.ny_day)) is not None:
        raise FenceRefused(why)
    if snap.live:           # lead PDT rulings P1-P5 (paper unchanged; exits never reach here)
        from stock_agent.ibkr import pdt_gate
        if (why := pdt_gate.check(db, snap.ny_day, snap.pdt)) is not None:
            raise FenceRefused(why)
    row = db.execute("SELECT baseline, baseline_at, threshold FROM s2_loss WHERE session=?",
                     (snap.ny_day.isoformat(),)).fetchone()
    flows = _flows_since(db, row[1])
    decline = Decimal(row[0]) + flows - snap.equity
    if decline >= Decimal(row[2]):      # snapshot() has already written this trip (send_trip_tx)
        raise LossTripped("the daily loss latch threshold is reached (send-time snapshot): no new entries")
    # (d) first-live checkpoint
    first = db.execute("SELECT ref, settled_at FROM s2_first WHERE id=1").fetchone()
    if first is None and cost > e["first_entry_usd"]:
        raise FenceRefused("the first Stage 2 entry is over the first-entry all-in limit")
    if first is not None and first[1] is None:
        raise FenceRefused(f"the first Stage 2 entry {first[0]} is not reconciled yet (outcome and protection)")
    # (a) exposure
    if cost > e["max_order_usd"]:
        raise FenceRefused("the all-in cost is over the per-order cap")
    res = _open_res(db)
    reserved = {r for r, _s, _c in res}
    working = [(s, c) for r, s, c in res] + [(s, c) for r, s, c in snap.working if r not in reserved]
    unknown = [(s, c) for r, s, c in snap.unknown if r not in reserved]
    exp = stage2_caps.exposure(snap.held, working, unknown)     # held + working + unknown (883b327)
    if exp is None:
        raise FenceRefused("Stage 2 exposure is unknown (an amount has no bound)")
    per, _total = exp
    pending = working + unknown
    if per.get(sym, Decimal(0)) + cost > e["max_order_usd"]:
        raise FenceRefused(f"{sym} would exceed the per-symbol cap (no scaling into one symbol)")
    symbols = {s for s, v in per.items() if v > 0} | {sym}
    if len(symbols) > e["max_symbols"]:
        raise FenceRefused(f"more than {e['max_symbols']} concurrent or pending symbols")
    pend = sum((c for _s, c in pending), Decimal(0))
    gross = max(snap.gross_long, sum(snap.held.values(), Decimal(0)))
    cap = min(e["max_gross_pct"] * snap.equity, e["max_gross_usd"])
    if gross + pend + cost > cap:
        raise FenceRefused("gross long + pending + this order would exceed the gross cap")
    if snap.settled_usd - pend - cost < 0:
        raise FenceRefused("settled USD does not cover pending commitments and this order")
    if snap.live:   # Risk S5: the final bundle's BUY room, in addition to the permit
        if snap.wallet_usd is None or snap.cash_usd is None or snap.holds is None:
            raise FenceRefused("Stage 2 inputs unknown (USD wallet, TotalCashValue or own-fill holds)")
        room = min(snap.wallet_usd, snap.cash_usd, snap.settled_usd,
                   FINAL_GROSS * snap.equity - snap.gross_long) - pend - snap.holds
        if room - cost < 0:
            raise FenceRefused("the final account bundle's BUY room (min of USD wallet, TotalCashValue, settled "
                               "cash, 0.98 x NetLiq - GrossPositionValue, less commitments and holds) does not "
                               "cover this order")
    if day_used(db, o.ny_day) + cost > e["max_day_usd"]:
        raise FenceRefused("today's new-entry debits would exceed the daily cap")
    # (b) the reservation (and (d) the first entry), committed with the fence debit
    db.execute("INSERT INTO s2_res (ref, symbol, con_id, qty, cost, ny_day, at, first) VALUES (?,?,?,?,?,?,?,?)",
               (o.ref, sym, int(o.con_id or 0), str(o.qty), str(cost), o.ny_day.isoformat(), _iso(o.at),
                int(first is None)))
    if first is None:
        db.execute("INSERT INTO s2_first (id, ref, cost, at) VALUES (1,?,?,?)", (o.ref, str(cost), _iso(o.at)))
    _log(db, "reserve", o.ref, o.at, symbol=sym, cost=cost, first=first is None)
    try:
        stamp(db)               # the witness BEFORE fence_debit's COMMIT (a rollback after it = HOLD)
    except Exception as ex:  # noqa: BLE001 - nothing is reserved or sent
        raise FenceRefused(f"the Stage 2 rollback witness could not be updated ({type(ex).__name__})") from None


def release(db: Any, ref: str, disposition: dict[str, Any], *, at: datetime) -> bool:
    """Inside the caller's transaction. True = released. A missing or non-definitive
    disposition leaves the reservation (fail closed); malformed evidence raises ValueError."""
    ensure(db)
    row = db.execute("SELECT qty, released_at FROM s2_res WHERE ref=?", (ref,)).fetchone()
    if row is None or row[1] is not None:
        return False
    status = disposition.get("status")
    filled = _dec(disposition.get("filled_qty"))
    all_in = _dec(disposition.get("filled_all_in"))
    if status not in DEFINITIVE or disposition.get("executions_reconciled") is not True or all_in is None:
        detail = {"status": status, "reconciled": disposition.get("executions_reconciled"),
                  "fee_known": all_in is not None}
        last = db.execute("SELECT kind, detail FROM s2_log WHERE ref=? ORDER BY id DESC LIMIT 1", (ref,)).fetchone()
        if last != ("keep", json.dumps({k: str(v) for k, v in detail.items()}, sort_keys=True)):
            _log(db, "keep", ref, at, **detail)          # repeated checks: one row per change
        return False
    qty = _dec(row[0])
    if filled is None or filled < 0 or all_in < 0 or (qty is not None and filled > qty):
        raise ValueError(f"{ref}: the disposition fill quantity or amount is invalid")
    if status == "Filled" and (filled == 0 or (qty is not None and filled != qty)):
        raise ValueError(f"{ref}: Filled with a fill quantity that is not the order quantity")
    if filled == 0 and all_in != 0:
        raise ValueError(f"{ref}: no fill but a non-zero filled amount")
    db.execute("UPDATE s2_res SET status=?, filled_qty=?, filled_all_in=?, released_at=? WHERE ref=?",
               (status, str(filled), str(all_in), _iso(at), ref))
    _log(db, "release", ref, at, status=status, filled=filled, all_in=all_in, perm=disposition.get("perm", ""),
         source=disposition.get("source", "session"))
    return True


def _unresolved_intents(db: Any, ref: str) -> int:
    """Unresolved entry or sell intents of the group's three orders; -1 = unreadable."""
    refs = (ref, f"{ref}-tp", f"{ref}-sl")
    try:
        return sum(int(db.execute(f"SELECT COUNT(*) FROM {table} WHERE resolved_at IS NULL"
                                  " AND client_order_id IN (?,?,?)", refs).fetchone()[0])
                   for table in ("entry_intents", "sell_intents"))
    except Exception:  # noqa: BLE001 - unreadable = unresolved
        return -1


def convert(db: Any, ref: str, *, broker_qty: Any, avg_cost: Any, protected: bool, nothing_working: bool,
            at: datetime) -> bool:
    """Inside the caller's transaction: release a reservation whose execution record is
    gone (a fill from an earlier session) against a fresh broker read. True = released.

    - broker position == the reservation's quantity (AON parent) and the group PROTECTED:
      released as filled at max(avgCost x qty, reserved cost). IBKR's avgCost includes
      commissions, and the max never lowers the recorded exposure below the reservation;
    - broker position 0 and none of the group's legs working: released at the reserved cost
      (outcome unknown, nothing owned or pending now; the day cap keeps the full amount);
    - anything else (other quantity, unprotected, unbounded avgCost): kept (fail closed)."""
    ensure(db)
    row = db.execute("SELECT qty, cost, released_at FROM s2_res WHERE ref=?", (ref,)).fetchone()
    if row is None or row[2] is not None:
        return False
    qty, cost = _dec(row[0]), Decimal(row[1])
    pos, avg = _dec(broker_qty), _dec(avg_cost)
    why = None
    if pos is None or pos < 0:
        why = "position unknown"
    elif pos == 0:
        if nothing_working is not True:
            why = "nothing owned but a leg may still be working"
        elif (n := _unresolved_intents(db, ref)) != 0:
            why = "nothing owned but an order intent of the group is unresolved" if n > 0 else \
                "the order intents are unreadable"
    elif qty is None or pos != qty:
        why = f"broker position {pos} is not the order quantity {qty}"
    elif protected is not True:
        why = "the position is not proven protected"
    elif avg is None or avg <= 0 or avg >= Decimal("1e9"):
        why = "the broker average cost is unknown"
    if why is not None:
        detail = {"convert": why}
        last = db.execute("SELECT kind, detail FROM s2_log WHERE ref=? ORDER BY id DESC LIMIT 1", (ref,)).fetchone()
        if last != ("keep", json.dumps(detail, sort_keys=True)):
            _log(db, "keep", ref, at, **detail)
        return False
    assert pos is not None
    if pos == 0:
        status, all_in, source = "ClosedUnseen", cost, "reserved"
    else:
        assert avg is not None
        status, all_in = "FilledUnseen", max(avg * pos, cost)
        source = "avgCost" if avg * pos >= cost else "reserved"
    db.execute("UPDATE s2_res SET status=?, filled_qty=?, filled_all_in=?, released_at=? WHERE ref=?",
               (status, str(pos), str(all_in), _iso(at), ref))
    _log(db, "convert", ref, at, status=status, source=source, broker_qty=pos, avg_cost=avg, reserved=cost,
         all_in=all_in)
    return True


# ------------------------------------------------------------------ (c) daily loss latch


def _flows_since(db: Any, since_iso: str) -> Decimal:
    return sum((Decimal(a) for (a,) in db.execute("SELECT amount FROM s2_flows WHERE at > ?", (since_iso,))),
               Decimal(0))


def _latch_reason(db: Any, ny_day: date | None) -> str | None:
    if (held := rollback_guard(db)) is not None:
        return held
    if ny_day is None:
        return "the New York day is unknown (loss latch)"
    row = db.execute("SELECT tripped_at, trip_reason FROM s2_loss WHERE session=?", (ny_day.isoformat(),)).fetchone()
    if row is None:
        return f"no trusted loss-latch baseline for the {ny_day} session: no new entries"
    if row[0] is not None:
        return f"the daily loss latch tripped at {row[0]}: no new entries this session"
    return None


def observe_tx(db: Any, *, ny_day: date, nlv: Decimal | None, at: datetime, trusted: bool, reconciled: bool,
               env: Any) -> dict[str, Any]:
    """Inside the caller's transaction: set today's baseline (trusted + reconciled + inside the
    baseline window) or re-measure it; trip durably at decline >= threshold. Returns
    {"tripped": bool, "new_trip": bool, "baseline": bool}."""
    ensure(db)
    if rollback_guard(db) is not None:          # recovery never re-arms: no baseline, no write
        return {"tripped": True, "new_trip": False, "baseline": False, "held": True}
    key = ny_day.isoformat()
    row = db.execute("SELECT baseline, baseline_at, threshold, tripped_at FROM s2_loss WHERE session=?",
                     (key,)).fetchone()
    if row is None:
        hours = session_hours(ny_day)
        ok = (trusted and reconciled and nlv is not None and nlv > 0 and hours is not None
              and hours[0] - BASELINE_EARLIEST <= at <= hours[0] + BASELINE_LATEST)
        if not ok:
            return {"tripped": False, "new_trip": False, "baseline": False}
        assert nlv is not None
        threshold = loss_threshold(env, nlv)
        db.execute("INSERT INTO s2_loss (session, baseline, baseline_at, threshold, last_nlv, last_at, decline)"
                   " VALUES (?,?,?,?,?,?,?)", (key, str(nlv), _iso(at), str(threshold), str(nlv), _iso(at), "0"))
        _log(db, "baseline", "", at, session=key, baseline=nlv, threshold=threshold)
        return {"tripped": False, "new_trip": False, "baseline": True}
    if row[3] is not None:
        return {"tripped": True, "new_trip": False, "baseline": True}
    if not trusted or nlv is None:
        return {"tripped": False, "new_trip": False, "baseline": True}    # stale: no change (entries refused elsewhere)
    decline = Decimal(row[0]) + _flows_since(db, row[1]) - nlv
    db.execute("UPDATE s2_loss SET last_nlv=?, last_at=?, decline=? WHERE session=?",
               (str(nlv), _iso(at), str(decline), key))
    if decline >= Decimal(row[2]):
        why = TRIP_OBSERVE
        db.execute("UPDATE s2_loss SET tripped_at=?, trip_reason=? WHERE session=?", (_iso(at), why, key))
        _log(db, "trip", "", at, session=key, decline=decline, threshold=row[2])
        return {"tripped": True, "new_trip": True, "baseline": True}
    return {"tripped": False, "new_trip": False, "baseline": True}


def _ny_day_now(client: Any) -> date | None:
    from stock_agent.ibkr.calendar import ET
    try:
        return client.now().astimezone(ET).date()
    except Exception:  # noqa: BLE001
        return None


def loss_latch_reason(client: Any) -> str | None:
    """None = no latch and a trusted baseline exists for today's NY session."""
    if (fault := getattr(client, "_s2_latch_fault", None)) is not None:
        return f"the loss latch could not be updated ({fault}): no new entries"
    try:
        return client.orders.s2_latch_reason(_ny_day_now(client))
    except Exception as e:  # noqa: BLE001 - unreadable latch = latched
        return f"the loss latch state is unreadable ({type(e).__name__}): no new entries"


async def observe(client: Any, summary: Any, at: datetime) -> None:
    """After every proven account refresh (client.get_account): baseline / re-measure the
    latch; while tripped, cancel working ENTRY orders (never protection, never liquidation)."""
    from stock_agent.ibkr.calendar import ET
    from stock_agent.ibkr.client import _usd

    try:
        env = client.stage2_envelope()
    except Exception:  # noqa: BLE001 - no envelope = no Stage 2 entries anyway
        return
    if env is None:
        return
    try:
        freeze = getattr(client, "reconcile_freeze_reason", None)
        reconciled = freeze is not None and freeze() is None
        got = client.orders.s2_observe(ny_day=at.astimezone(ET).date(), nlv=_usd(summary, "NetLiquidation"),
                                       at=at, trusted=True, reconciled=reconciled, env=env)
        client._s2_latch_fault = None
    except Exception as e:  # noqa: BLE001 - fail closed: loss_latch_reason refuses
        client._s2_latch_fault = type(e).__name__
        logger.exception("Stage 2 loss latch update failed: %s", e)
        return
    if got["tripped"]:
        if got["new_trip"]:
            logger.warning("Stage 2 daily loss latch tripped: new entries refused, working entries cancelled")
        cancel = getattr(client, "cancel_working_entries", None)
        if cancel is not None:
            try:
                await cancel("daily loss latch")
            except Exception as e:  # noqa: BLE001 - entries stay refused either way
                logger.exception("Stage 2 cancel of working entries failed: %s", e)
    from stock_agent.ibkr import first_confirm
    await first_confirm.process(client)        # a waiting operator request, on this proven refresh
    from stock_agent.ibkr import rearm_release
    await rearm_release.process(client)        # the attended re-arm release, if one waits


# ------------------------------------------------------------------ (d) first-live checkpoint


def first_entry_block(client: Any) -> str | None:
    """None = no first entry yet (check_and_reserve caps it) or the first entry reconciled."""
    try:
        first = client.orders.s2_first()
    except Exception as e:  # noqa: BLE001
        return f"the first-entry checkpoint is unreadable ({type(e).__name__})"
    if first is None or first["settled_at"] is not None:
        return None
    return (f"the first Stage 2 entry {first['ref']} is not reconciled yet (outcome and protection; "
            "discharged only by the operator confirm-first-entry)")


FILLED = frozenset({"Filled", "FilledUnseen"})


class FirstEntryRefused(ValueError):
    """confirm_first_entry refused (the reason is operator-safe text)."""


async def settle_first_entry(client: Any) -> bool:
    """Called by the bracket gate before first_entry_block. Never discharges a filled first
    entry (lead ruling 28 Dec: only the audited confirm_first_entry does). It only voids a
    first entry that ended with nothing filled (definitively released, filled 0), so the
    checkpoint carries to the next entry, again capped at first_entry_usd. True = voided."""
    try:
        from stock_agent.ibkr import first_confirm
        await first_confirm.process(client)            # the operator's request, if one waits
        first = client.orders.s2_first()
        if first is None or first["settled_at"] is not None:
            return False
        res = client.orders.s2_reservation(first["ref"])
        if res is None or res["released_at"] is None or Decimal(res["filled_qty"]) != 0:
            return False
        return bool(client.orders.s2_first_void(first["ref"], {"status": res["status"], "filled_qty": "0"},
                                                at=client.now()))
    except Exception as e:  # noqa: BLE001 - unknown = still blocked
        logger.exception("Stage 2 first-entry check failed: %s", e)
        return False


def _hold_blocks(client: Any, *, rearm_confirm: bool = False) -> list[str]:
    """Every durable hold at this moment (lead ruling (6): hold / latch / freeze = refusal):
    the session write mode, the write interlock (hold-all-writes included), the operator
    entry lock, the engine's durable entry freezes and the Stage 2 pause/release grant.
    Each check that cannot be read counts as a hold."""
    from stock_agent.ibkr import entry_lock
    from stock_agent.ibkr import write_interlock as wil

    out: list[str] = []
    orders = client.orders

    def check(name: str, fn: Any) -> None:
        try:
            if why := fn():
                out.append(str(why))
        except Exception as e:  # noqa: BLE001 - unreadable = held
            out.append(f"{name} could not be checked ({type(e).__name__})")

    session = getattr(client, "session", None)
    if session is not None and hasattr(session, "write_mode_reason"):
        if rearm_confirm:        # R4: only the re-armed run's own wire hold is skipped
            skip = getattr(client, "_rearm_veto_fn", None)
            check("the write mode", lambda: session.write_mode_reason(risk_reducing=False, skip=skip))
        else:
            check("the write mode", lambda: session.write_mode_reason(risk_reducing=False))

    def interlock() -> str | None:
        own = getattr(client, "_release_held", None)
        if callable(own):          # the running client: its own RUNNING record, re-read now
            return own()
        path = wil.interlock_path(orders)
        if path is None:
            return "no durable write interlock (in-memory store)"
        return wil.read_state(path)[1]
    check("the write interlock", interlock)
    post_probe = getattr(client, "post_probe_hold_reason", None)
    if callable(post_probe):
        check("the post-probe hold", post_probe)
    check("the entry lock", lambda: entry_lock.reason(entry_lock.lock_path(orders)))

    def freezes() -> str | None:
        path = wil.freeze_path(orders)
        got = wil.read_freezes(path) if path is not None and path.exists() else {}
        got = {k: v for k, v in got.items() if k not in CONFIRM_TOLERATED}   # the durable re-arm hold waits for this
        return ("durable entry freezes: " + ", ".join(sorted(got))) if got else None
    check("the entry freezes", freezes)

    def pause() -> str | None:
        from stock_agent.stage2_pause import broker_hold_reason, rearm_confirm_hold
        if rearm_confirm:        # R4: markers / no grant tolerated, kept; every other cause holds
            return rearm_confirm_hold(orders, getattr(client, "settings", None))
        return broker_hold_reason(orders, getattr(client, "settings", None))
    check("the Stage 2 pause", pause)
    return out


def _generation(client: Any) -> int | None:
    try:
        g = client.session.connection_generation
    except Exception:  # noqa: BLE001
        return None
    return g if isinstance(g, int) and not isinstance(g, bool) else None


CONFIRM_TOLERATED = frozenset({"rearm_admission", "bracket_freeze_cleared"})
"""Risk 30 Dec: the two entry blocks that exist only to wait for this checkpoint (a reviewed
re-arm, a reviewed bracket-freeze clear). The checkpoint tolerates them and never lifts them:
new entries still need a separately authorised attended release (not in this release)."""


def _confirm_blocks(client: Any) -> list[str]:
    """Every reason the checkpoint may not be discharged at this instant (synchronous)."""
    blocks: list[str] = []
    if why := loss_latch_reason(client):
        blocks.append(why)
    freeze = getattr(client, "reconcile_freeze_reason", None)
    try:
        if freeze is None:
            blocks.append("the reconcile freeze check is not installed")
        elif fwhy := freeze():
            blocks.append(str(fwhy))
    except Exception as e:  # noqa: BLE001
        blocks.append(f"the reconcile freeze check failed ({type(e).__name__})")
    held = getattr(getattr(client, "session", None), "entry_blocks", None)
    held = sorted(k for k in (held or ()) if k not in CONFIRM_TOLERATED)
    if held:
        blocks.append("entry blocks: " + ", ".join(held))
    blocks.extend(_hold_blocks(client, rearm_confirm=_rearm_scope(client)))
    return blocks


def _rearm_scope(client: Any) -> bool:
    """Risk on c30a336 (R4): the narrowly scoped, read-only re-arm confirmation applies only
    to the client's own re-armed RUNNING run with rearm_admission still held."""
    fn = getattr(client, "rearm_confirm_scope", None)
    try:
        return bool(fn()) if callable(fn) else False
    except Exception:  # noqa: BLE001 - unknown = every hold counts
        return False


EVIDENCE_KEYS = ("state", "ref", "symbol", "con_id", "parent_id", "stop_id", "stop_perm", "stop_remaining",
                 "position", "generation")


def _check_evidence(ref: str, res: dict[str, Any], ev: Any, gen: int) -> dict[str, Any]:
    """The integration owner's single-protective-stop predicate, read once (client.
    bracket_evidence): PROTECTED = exactly one working SELL STP GTC child, its remaining
    quantity exactly the position, exact identity, no other working SELL. Here it must
    also be THIS first entry's group, on this generation, for exactly its filled size."""
    from stock_agent.ibkr.bracket import Protection

    if not isinstance(ev, dict) or any(k not in ev for k in EVIDENCE_KEYS):
        raise FirstEntryRefused(f"{ref}: no protection evidence for this group")
    if ev["state"] != Protection.PROTECTED:
        raise FirstEntryRefused(f"{ref}: the protective stop is {getattr(ev['state'], 'value', ev['state'])} "
                                f"{ev.get('why') or ''}".rstrip())
    if ev["ref"] != ref or ev["symbol"] != res["symbol"]:
        raise FirstEntryRefused(f"{ref}: the protection read is for another group ({ev['ref']}, {ev['symbol']})")
    if int(res["con_id"] or 0) and int(ev["con_id"] or 0) != int(res["con_id"]):
        raise FirstEntryRefused(f"{ref}: the protection read is for another contract")
    filled, rem, pos = _dec(res["filled_qty"]), _dec(ev["stop_remaining"]), _dec(ev["position"])
    if filled is None or rem is None or pos is None or not filled == rem == pos:
        raise FirstEntryRefused(f"{ref}: the stop's remaining {ev['stop_remaining']}, the position "
                                f"{ev['position']} and the fill {res['filled_qty']} are not one exact size")
    if not ev["stop_id"] or not ev["parent_id"]:
        raise FirstEntryRefused(f"{ref}: the protection read has no exact order identity")
    if ev["generation"] != gen or ev.get("generation_after", gen) != gen:
        raise FirstEntryRefused(f"{ref}: the protection read is from another connection generation")
    return {k: (getattr(ev[k], "value", ev[k])) for k in EVIDENCE_KEYS}


async def confirm_first_entry(client: Any, *, by: str, deadline: datetime | None = None,
                              nonce: str | None = None, ny_day: date | None = None) -> dict[str, Any]:
    """The audited operator discharge of the first-live checkpoint (lead ruling 28 Dec;
    Risk HOLD d940dcef blocker 5 (f)). It refuses (FirstEntryRefused) unless:
    - the parent filled its exact quantity and its reservation settled on reconciled
      fills (or converted);
    - no loss latch, reconcile freeze, entry block or hold, BEFORE the broker read;
    - one fresh read (client.bracket_evidence) shows THIS group's single protective stop
      PROTECTED for exactly the filled size, on the current connection generation;
    - and AFTER that awaited read, with no await until the commit: the same generation,
      still no latch / freeze / block / hold, the request (``deadline``) unexpired and
      still on its NY day (``ny_day``) (Security S5 on d940dcef).
    The commit itself re-checks the rollback hold and that the checkpoint and reservation
    did not change, and binds the evidence (group identity, sizes, generation, nonce).
    Idempotent: a confirmed checkpoint returns {"already": True}, no new row."""
    if not isinstance(by, str) or not by.strip():
        raise FirstEntryRefused("the operator name is required")
    first = client.orders.s2_first()
    if first is None:
        raise FirstEntryRefused("there is no first Stage 2 entry to confirm")
    if first["settled_at"] is not None:
        return {"already": True, "ref": first["ref"], "settled_at": first["settled_at"]}
    ref = first["ref"]
    res = client.orders.s2_reservation(ref)
    if res is None or res["released_at"] is None:
        raise FirstEntryRefused(f"{ref}: the reservation is not settled (outcome or fees not reconciled)")
    filled, qty = _dec(res["filled_qty"]), _dec(res["qty"])
    if res["status"] not in FILLED or filled is None or qty is None or filled <= 0 or filled != qty:
        raise FirstEntryRefused(f"{ref}: the parent did not fill its exact quantity "
                                f"({res['status']}, {res['filled_qty']} of {res['qty']})")
    if blocks := _confirm_blocks(client):
        raise FirstEntryRefused(f"{ref}: " + "; ".join(blocks))
    if ny_day is not None and _ny_day_now(client) != ny_day:
        raise FirstEntryRefused(f"{ref}: the request is not for this New York day")
    gen = _generation(client)
    if gen is None:
        raise FirstEntryRefused(f"{ref}: the connection generation is unknown")
    read = getattr(client, "bracket_evidence", None)
    if read is None:
        raise FirstEntryRefused(f"{ref}: the single-stop protection read is not installed")
    try:
        ev = await read(ref)
    except Exception as e:  # noqa: BLE001 - unreadable = not protected
        raise FirstEntryRefused(f"{ref}: the protective stop could not be read ({type(e).__name__})") from None
    bound = _check_evidence(ref, res, ev, gen)
    # ---- no await from here to the commit: the final re-check
    now = client.now()
    if deadline is not None and now >= deadline:
        raise FirstEntryRefused(f"{ref}: the request expired during the broker read")
    if ny_day is not None and _ny_day_now(client) != ny_day:
        raise FirstEntryRefused(f"{ref}: the New York day changed during the broker read")
    if _generation(client) != gen:
        raise FirstEntryRefused(f"{ref}: the connection changed during the broker read")
    if blocks := _confirm_blocks(client):
        raise FirstEntryRefused(f"{ref}: during the broker read: " + "; ".join(blocks))
    evidence = {"by": by.strip(), "status": res["status"], "filled_qty": res["filled_qty"],
                "filled_all_in": res["filled_all_in"], "protection": bound["state"], "symbol": res["symbol"],
                "con_id": bound["con_id"], "parent_id": bound["parent_id"], "stop_id": bound["stop_id"],
                "stop_perm": bound["stop_perm"], "stop_remaining": bound["stop_remaining"],
                "position": bound["position"], "generation": gen, "nonce": nonce or ""}
    expect = {"status": res["status"], "filled_qty": res["filled_qty"], "released_at": res["released_at"]}
    if not client.orders.s2_first_settle(ref, evidence, at=now, expect=expect):
        raise FirstEntryRefused(f"{ref}: the checkpoint, its reservation or the risk state changed during the "
                                "confirm (or a hard hold is set); nothing discharged")
    logger.warning("Stage 2 first entry %s confirmed by %s", ref, by.strip())
    return {"already": False, "ref": ref, **evidence}


__all__ = ["BASELINE_EARLIEST", "BASELINE_LATEST", "DEFINITIVE", "SNAP_MAX_AGE", "FirstEntryRefused", "Snapshot",
           "LossTripped", "check_and_reserve", "confirm_first_entry", "rollback_reason", "convert", "day_used", "ensure", "first_entry_block",
           "loss_latch_reason", "loss_threshold", "observe", "observe_tx", "release", "settle_first_entry",
           "snapshot"]
