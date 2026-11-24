"""Options desk ledger (slice D): nine tables under migration owner ``options`` v1.

Turned on by ``OPTIONS_DESK_LEDGER=1``; when it is off nothing here is
registered and the 691e98a book (``KvOptionsStore``) is the only store.

Every write is one ``BEGIN IMMEDIATE`` transaction that also rewrites the
old-shape book ``kv['options.book.v1']`` (R8).  That mirror is what a rolled
back 691e98a reads: every leg the desk holds is a claimed leg, so the old
reconcile never adopts a lone short into REPAIR and never buys one back.

Sign convention (INTERFACES.md): every ``*_net`` is per share, signed as the
order net: ``+`` debit paid, ``-`` credit received.  An opening debit spread has
``entry_net > 0``; selling it back has ``exit_net < 0``.  Realised dollars on
``q`` units are ``-(entry_net + exit_net) * 100 * q``.  Money columns ending
``_usd`` are whole-structure dollars.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any

from stock_agent import options_haircut as _hc
from stock_agent.market_calendar import ET

MULTIPLIER = 100
FLAG = "OPTIONS_DESK_LEDGER"
# R6 fill provenance (lead ruling): broker evidence only; legs of one package pair
# when their broker fill times are within this window
PROVED_FILL_SOURCES = frozenset({"broker_fill", "book_order_complete", "book_activity"})
PAIR_WINDOW_S = 2.0
OWNER = "options"
MIRROR_KEY = "options.book.v1"
MIRROR_DIGEST_KEY = "options.desk.mirror_sha256"
BRAKE_KEY = "options.desk.brake.v1"
BRAKE_CHECKPOINT_KEY = "options.desk.brake_checkpoint.v1"
MIRROR_SCHEMA = 1  # options_book.SCHEMA_VERSION at 691e98a
CLOSED_KEEP_DAYS = 30

STATES = ("planned", "pending", "legging", "open", "closing", "closed", "void", "unknown", "repair")
LIVE_STATES = ("planned", "pending", "legging", "open", "closing", "unknown", "repair")
QUOTE_GRADES = ("realtime", "delayed", "indicative")
PURPOSES = ("open", "close", "repair")
ORDER_STATUSES = ("prepared", "submitted", "filled", "partially_filled", "canceled", "expired",
                  "rejected", "failed")
TERMINAL_ORDER = ("filled", "partially_filled", "canceled", "expired", "rejected", "failed")
MARK_QUALITY = ("mid", "intrinsic", "untrusted")
STAGES = ("probation", "active", "demoted", "paused", "killed")
EVENT_KINDS = ("open", "partial_open", "partial_close", "close", "roll_out", "roll_in", "assignment",
               "exercise", "expiry", "adopt", "unknown", "resolve", "void", "leg_abandoned", "state",
               "desk_rolling_pause_latched", "desk_rolling_pause_released", "desk_session_loss_latched",
               "desk_pnl_inception", "desk_session_close_recovered")

# 691e98a Strategy strings for the four legacy families (INTERFACES.md §2 LEGACY_STRATEGY, inverted)
LEGACY_STRATEGY_OF = {"long_call": "long_call", "long_put": "long_put",
                      "call_debit_spread": "bull_call_spread", "put_debit_spread": "bear_put_spread"}
FAMILY_OF_LEGACY = {"long_call": "long_call", "long_put": "long_put",
                    "bull_call_spread": "call_debit_spread", "bear_put_spread": "put_debit_spread",
                    "unknown": "custom"}
VERTICALS = ("call_debit_spread", "put_debit_spread", "put_credit_spread", "call_credit_spread")
# 691e98a StructState values; desk states the old code doesn't know are mapped
_MIRROR_STATE = {"planned": "pending", "legging": "pending"}


def ledger_enabled(env: Mapping[str, str] | None = None) -> bool:
    v = (env if env is not None else os.environ).get(FLAG, "")
    return v.strip().lower() in ("1", "true", "yes", "on")


class LedgerError(RuntimeError):
    pass


# ------------------------------------------------------------------ schema
def migrate_v1(c: sqlite3.Connection) -> None:
    # statement by statement: executescript() would COMMIT the migration transaction
    for stmt in _SCHEMA_V1.split(";\n"):
        if stmt.strip():
            c.execute(stmt)


_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS opt_structures (
    structure_id TEXT PRIMARY KEY,
    underlying TEXT NOT NULL,
    family TEXT NOT NULL,
    family_rev INTEGER NOT NULL DEFAULT 1,
    direction TEXT,
    idea_source TEXT NOT NULL,
    idea_ref TEXT,
    thesis_id TEXT,
    story_id TEXT,
    conviction INTEGER,
    state TEXT NOT NULL,
    qty_initial INTEGER NOT NULL CHECK (qty_initial > 0),
    qty_open INTEGER NOT NULL DEFAULT 0 CHECK (qty_open >= 0),
    qty_closed INTEGER NOT NULL DEFAULT 0 CHECK (qty_closed >= 0),
    first_expiry TEXT NOT NULL,
    last_expiry TEXT NOT NULL,
    entry_limit_net REAL,
    entry_net REAL,
    exit_net REAL,
    width REAL,
    max_loss_usd REAL NOT NULL CHECK (max_loss_usd >= 0),
    max_loss_open_usd REAL NOT NULL DEFAULT 0,
    max_profit_usd REAL,
    cash_reserved_usd REAL NOT NULL DEFAULT 0,
    budget_bucket TEXT,
    stage_at_entry TEXT NOT NULL,
    quote_grade TEXT NOT NULL CHECK (quote_grade IN ('realtime','delayed','indicative')),
    parent_structure_id TEXT,
    roll_id TEXT,
    equity_position_id TEXT,
    exit_reason TEXT,
    realised_usd REAL NOT NULL DEFAULT 0,
    pnl_live_equiv_usd REAL,
    pnl_live_equiv_stress_usd REAL,
    live_equiv_reason TEXT,
    fees_usd REAL,
    haircut_model TEXT,
    created_at TEXT NOT NULL,
    opened_at TEXT,
    closed_at TEXT,
    updated_at TEXT NOT NULL,
    row_version INTEGER NOT NULL DEFAULT 0,
    notes_json TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS ix_opt_structures_state ON opt_structures(state);
CREATE INDEX IF NOT EXISTS ix_opt_structures_family ON opt_structures(family, closed_at);

CREATE TABLE IF NOT EXISTS opt_legs (
    structure_id TEXT NOT NULL REFERENCES opt_structures(structure_id),
    leg_no INTEGER NOT NULL,
    contract TEXT NOT NULL,
    "right" TEXT NOT NULL CHECK ("right" IN ('call','put')),
    strike REAL NOT NULL,
    expiry TEXT NOT NULL,
    open_side TEXT NOT NULL CHECK (open_side IN ('buy','sell')),
    ratio INTEGER NOT NULL DEFAULT 1 CHECK (ratio > 0),
    resolved_kind TEXT,
    resolved_net REAL,
    resolved_qty INTEGER,
    resolved_at TEXT,
    PRIMARY KEY (structure_id, leg_no)
);
CREATE INDEX IF NOT EXISTS ix_opt_legs_contract ON opt_legs(contract);

CREATE TABLE IF NOT EXISTS opt_orders (
    client_order_id TEXT PRIMARY KEY,
    structure_id TEXT NOT NULL REFERENCES opt_structures(structure_id),
    purpose TEXT NOT NULL CHECK (purpose IN ('open','close','repair')),
    attempt INTEGER NOT NULL,
    qty INTEGER NOT NULL CHECK (qty > 0),
    status TEXT NOT NULL,
    limit_net REAL,
    mid_net REAL,
    natural_net REAL,
    quote_grade TEXT NOT NULL CHECK (quote_grade IN ('realtime','delayed','indicative')),
    reason TEXT,
    leg_quotes_json TEXT NOT NULL DEFAULT '{}',
    actual_fees_usd REAL,
    body_json TEXT NOT NULL DEFAULT '{}',
    broker_order_id TEXT,
    filled_qty INTEGER NOT NULL DEFAULT 0,
    avg_net REAL,
    prepared_at TEXT NOT NULL,
    submitted_at TEXT,
    terminal_at TEXT,
    last_error TEXT,
    UNIQUE (structure_id, purpose, attempt)
);
CREATE INDEX IF NOT EXISTS ix_opt_orders_structure ON opt_orders(structure_id);

CREATE TABLE IF NOT EXISTS opt_fills (
    evidence_id TEXT PRIMARY KEY,
    structure_id TEXT NOT NULL REFERENCES opt_structures(structure_id),
    client_order_id TEXT,
    contract TEXT NOT NULL,
    qty INTEGER NOT NULL,
    price REAL NOT NULL,
    at TEXT NOT NULL,
    source TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_opt_fills_order ON opt_fills(client_order_id);

CREATE TABLE IF NOT EXISTS opt_events (
    event_id TEXT PRIMARY KEY,
    structure_id TEXT,
    kind TEXT NOT NULL,
    qty INTEGER,
    at TEXT NOT NULL,
    cash_usd REAL,
    realised_usd REAL,
    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ix_opt_events_structure ON opt_events(structure_id, at);

CREATE TABLE IF NOT EXISTS opt_signals (
    structure_id TEXT PRIMARY KEY REFERENCES opt_structures(structure_id),
    captured_at TEXT NOT NULL,
    quote_grade TEXT NOT NULL CHECK (quote_grade IN ('realtime','delayed','indicative')),
    spot REAL, iv_rank REAL, iv_pctile REAL, iv30 REAL, hv20 REAL, hv60 REAL,
    term_slope_30_90 REAL, skew_25d REAL, earn_implied_move REAL, earn_hist_move REAL,
    fcst_vs_implied REAL, flow_score REAL, net_premium_1d REAL, market_tide REAL,
    catalyst_kind TEXT, catalyst_at TEXT, dte INTEGER,
    net_delta REAL, net_gamma REAL, net_theta REAL, net_vega REAL,
    entry_mid REAL, entry_natural REAL, quote_age_s REAL,
    provider_asof_json TEXT NOT NULL DEFAULT '{}',
    signal_schema INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS opt_marks (
    structure_id TEXT NOT NULL REFERENCES opt_structures(structure_id),
    session_date TEXT NOT NULL,
    mark_net REAL,
    quality TEXT NOT NULL CHECK (quality IN ('mid','intrinsic','untrusted')),
    unrealised_usd REAL,
    taken_at TEXT NOT NULL,
    PRIMARY KEY (structure_id, session_date)
);

CREATE TABLE IF NOT EXISTS opt_lot_links (
    link_id TEXT PRIMARY KEY,
    structure_id TEXT NOT NULL REFERENCES opt_structures(structure_id),
    position_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('protects','covers','secures_cash')),
    shares INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_opt_lot_links_position ON opt_lot_links(position_id);

CREATE TABLE IF NOT EXISTS opt_family_stage (
    family TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    stage TEXT NOT NULL CHECK (stage IN ('probation','active','demoted','paused','killed')),
    rule_text TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    decided_by TEXT NOT NULL DEFAULT 'rule',
    PRIMARY KEY (family, decided_at)
);

CREATE VIEW IF NOT EXISTS v_opt_family_stage_current AS
SELECT f.family, f.stage, f.decided_at, f.rule_text
FROM opt_family_stage f
WHERE f.decided_at = (SELECT MAX(g.decided_at) FROM opt_family_stage g WHERE g.family = f.family);

CREATE VIEW IF NOT EXISTS v_opt_closed AS
SELECT s.structure_id, s.underlying, s.family, s.family_rev, s.direction, s.idea_source, s.idea_ref,
       s.thesis_id, s.story_id, s.stage_at_entry, s.quote_grade, s.budget_bucket, s.qty_initial,
       s.first_expiry, s.entry_limit_net, s.entry_net, s.exit_net, s.width, s.max_loss_usd,
       s.max_profit_usd, s.exit_reason, s.realised_usd, s.pnl_live_equiv_usd,
       s.pnl_live_equiv_stress_usd, s.live_equiv_reason, s.fees_usd, s.haircut_model,
       s.opened_at, s.closed_at,
       julianday(s.closed_at) - julianday(s.opened_at) AS held_days,
       CASE WHEN s.max_loss_usd > 0 THEN s.pnl_live_equiv_usd / s.max_loss_usd END AS r_multiple,
       CASE WHEN s.max_loss_usd > 0 THEN s.realised_usd / s.max_loss_usd END AS r_multiple_raw,
       s.entry_net - g.entry_mid AS slippage_entry_net,
       (SELECT MIN(m.unrealised_usd) FROM opt_marks m WHERE m.structure_id = s.structure_id) AS mae_usd,
       (SELECT MAX(m.unrealised_usd) FROM opt_marks m WHERE m.structure_id = s.structure_id) AS mfe_usd,
       g.iv_rank, g.skew_25d, g.flow_score, g.catalyst_kind
FROM opt_structures s LEFT JOIN opt_signals g ON g.structure_id = s.structure_id
WHERE s.state = 'closed';
"""


# ------------------------------------------------------------------ inputs
@dataclass(frozen=True)
class LegRow:
    contract: str
    right: str  # call | put
    strike: float
    expiry: date | str
    open_side: str  # buy | sell
    ratio: int = 1

    @property
    def sign(self) -> int:
        return 1 if self.open_side == "buy" else -1


@dataclass(frozen=True)
class StructureSpec:
    underlying: str
    family: str
    direction: str | None
    idea_source: str
    qty: int
    legs: Sequence[LegRow | tuple]
    entry_limit_net: float
    max_loss_usd: float
    stage_at_entry: str
    family_rev: int = 1
    idea_ref: str | None = None
    thesis_id: str | None = None
    story_id: str | None = None
    conviction: int | None = None
    max_profit_usd: float | None = None
    width: float | None = None
    budget_bucket: str | None = None
    cash_reserved_usd: float | None = None  # default: max loss
    equity_position_id: str | None = None  # protective_put: the lot it protects
    equity_shares: int | None = None
    parent_structure_id: str | None = None
    roll_id: str | None = None
    structure_id: str | None = None


@dataclass(frozen=True)
class OrderSpec:
    limit_net: float
    quote_grade: str
    body: Mapping[str, Any] = field(default_factory=dict)
    mid_net: float | None = None
    natural_net: float | None = None
    qty: int | None = None
    reason: str | None = None
    # {occ: (bid, ask, quote time)} at submit; order_terminal may replace them with fill-time quotes
    leg_quotes: Mapping[str, tuple[float | None, float | None, datetime | str | None]] | None = None


@dataclass(frozen=True)
class SignalSnapshot:
    quote_grade: str
    captured_at: datetime | None = None
    spot: float | None = None
    iv_rank: float | None = None
    iv_pctile: float | None = None
    iv30: float | None = None
    hv20: float | None = None
    hv60: float | None = None
    term_slope_30_90: float | None = None
    skew_25d: float | None = None
    earn_implied_move: float | None = None
    earn_hist_move: float | None = None
    fcst_vs_implied: float | None = None
    flow_score: float | None = None
    net_premium_1d: float | None = None
    market_tide: float | None = None
    catalyst_kind: str | None = None
    catalyst_at: datetime | str | None = None
    dte: int | None = None
    net_delta: float | None = None
    net_gamma: float | None = None
    net_theta: float | None = None
    net_vega: float | None = None
    entry_mid: float | None = None
    entry_natural: float | None = None
    quote_age_s: float | None = None
    provider_asof: Mapping[str, str] = field(default_factory=dict)
    signal_schema: int = 1


@dataclass(frozen=True)
class FillEvidence:
    evidence_id: str
    client_order_id: str
    contract: str
    qty: int  # signed contracts: + bought, - sold
    price: float  # per share, >= 0
    at: datetime
    source: str = "broker_fill"


# -------------------------------------------------------- live-equivalent P&L
# R2/R6: scored by slice J's model (stock_agent/options_haircut.py, v1 agreed with
# strategy_analyst); the ledger only assembles its inputs and never re-implements it.
HAIRCUT_MODEL = f"options_haircut/{_hc.HAIRCUT_MODEL_VERSION}"
# I10: on a live account P&L is real: real executions and real commissions, no haircut.
LIVE_MODEL = "live_real/v1"
LIVE_PROVISIONAL = "+provisional_fees"   # suffix while any commission report is missing
# lead ruling: until a commission report arrives, charge the schedule's per-leg minimum
# (and never less than the per-contract model rate), marked provisional
LIVE_MIN_FEE_PER_LEG_USD = float(os.getenv("LIVE_MIN_OPTION_FEE_PER_LEG_USD", "1.00"))


# ------------------------------------------------------------------ helpers
def _iso(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc).isoformat() if v.tzinfo else v.isoformat()
    if isinstance(v, date):
        return v.isoformat()
    return str(v)


def _sha(*parts: Any) -> str:
    return hashlib.sha1("|".join("" if p is None else str(p) for p in parts).encode()).hexdigest()


def _cid(purpose: str, sid: str, attempt: int) -> str:
    # same family of shape as 691e98a's sa-opt-{kind}-{id12}-{n}-{sha10}; 'dsk' marks the desk
    return f"sa-dsk-{purpose}-{sid[-12:]}-{attempt}-{_sha(purpose, sid, attempt)[:10]}"


def _as_leg(leg: LegRow | tuple) -> LegRow:
    return leg if isinstance(leg, LegRow) else LegRow(*leg)


def _quotes_json(q: Mapping[str, Sequence[Any]] | None) -> str:
    return _canon({k: [v[0], v[1], _iso(v[2])] for k, v in (q or {}).items()})


def _dt(v: str | None) -> datetime | None:
    if not v:
        return None
    d = datetime.fromisoformat(v)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def mirror_digest(blob: Any) -> str:
    return hashlib.sha256(_canon(blob).encode()).hexdigest()


# ------------------------------------------------------------------ ledger
class OptionsLedger:
    """Write API of INTERFACES.md §11.  Construct before ``store.open()`` (or call
    ``store.apply_migrations()`` after) so the ``options`` v1 migration runs."""

    def __init__(self, store: Any, clock: Callable[[], datetime] | None = None, *,
                 max_quote_age_s: float = _hc.DEFAULT_MAX_QUOTE_AGE_S, register: bool = True):
        self.store = store
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.max_quote_age_s = max_quote_age_s
        if register:
            store.register_migration(1, OWNER, migrate_v1)
            if getattr(store, "_conn", None) is not None:
                store.apply_migrations()

    # ------------------------------------------------------------ plumbing
    def _now(self) -> str:
        return _iso(self._clock())

    def _txn(self):
        return self.store.transaction()

    def _live(self) -> bool:
        """The book belongs to a live broker account (broker epoch stamp, I9/I10)."""
        try:
            from stock_agent import broker_epoch
            return broker_epoch.read(self.store).real_money
        except Exception:
            return False

    def _q(self, c, sql: str, args: Sequence[Any] = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in c.execute(sql, tuple(args)).fetchall()]

    def _one(self, c, sql: str, args: Sequence[Any] = ()) -> dict[str, Any] | None:
        r = c.execute(sql, tuple(args)).fetchone()
        return dict(r) if r is not None else None

    def _struct(self, c, sid: str) -> dict[str, Any]:
        s = self._one(c, "SELECT * FROM opt_structures WHERE structure_id=?", (sid,))
        if s is None:
            raise LedgerError(f"unknown structure {sid}")
        return s

    def _event(self, c, sid: str | None, kind: str, *, key: Any, qty: int | None = None,
               cash_usd: float | None = None, realised_usd: float | None = None,
               evidence: Sequence[str] = (), detail: Mapping[str, Any] | None = None,
               at: str | None = None) -> bool:
        if kind not in EVENT_KINDS:
            raise LedgerError(f"bad event kind {kind}")
        eid = _sha(sid, kind, key)
        cur = c.execute(
            "INSERT OR IGNORE INTO opt_events(event_id, structure_id, kind, qty, at, cash_usd, realised_usd,"
            " evidence_ids_json, detail_json) VALUES (?,?,?,?,?,?,?,?,?)",
            (eid, sid, kind, qty, at or self._now(), cash_usd, realised_usd,
             json.dumps(list(evidence)), _canon(dict(detail or {}))))
        return cur.rowcount == 1

    def _touch(self, c, sid: str, **cols: Any) -> None:
        cols["updated_at"] = self._now()
        sets = ", ".join(f"{k}=?" for k in cols)
        c.execute(f"UPDATE opt_structures SET {sets}, row_version=row_version+1 WHERE structure_id=?",
                  (*cols.values(), sid))

    def _note(self, c, sid: str, text: str) -> None:
        s = self._struct(c, sid)
        notes = json.loads(s["notes_json"] or "[]")
        notes.append(f"{self._now()} {text}")
        self._touch(c, sid, notes_json=json.dumps(notes[-50:]))

    # --------------------------------------------------------------- opens
    def open_structure(self, spec: StructureSpec, order: OrderSpec, signal: SignalSnapshot) -> str:
        legs = [_as_leg(lg) for lg in spec.legs]
        if not legs:
            raise LedgerError("structure without legs")
        if spec.qty <= 0:
            raise LedgerError("qty must be positive")
        for g in (order.quote_grade, signal.quote_grade):
            if g not in QUOTE_GRADES:
                raise LedgerError(f"bad quote grade {g!r}")
        if spec.stage_at_entry not in STAGES:
            raise LedgerError(f"bad stage {spec.stage_at_entry!r}")
        if spec.max_loss_usd is None or spec.max_loss_usd < 0:
            raise LedgerError("max_loss_usd is required and >= 0")
        sid = spec.structure_id or f"dsk-{uuid.uuid4().hex[:16]}"
        now = self._now()
        expiries = sorted(_iso(lg.expiry) for lg in legs)
        cash = spec.max_loss_usd if spec.cash_reserved_usd is None else spec.cash_reserved_usd
        with self._txn() as c:
            c.execute(
                "INSERT INTO opt_structures(structure_id, underlying, family, family_rev, direction, idea_source,"
                " idea_ref, thesis_id, story_id, conviction, state, qty_initial, qty_open, first_expiry,"
                " last_expiry, entry_limit_net, width, max_loss_usd, max_loss_open_usd, max_profit_usd,"
                " cash_reserved_usd, budget_bucket, stage_at_entry, quote_grade, parent_structure_id, roll_id,"
                " equity_position_id, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,'pending',?,0,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (sid, spec.underlying, spec.family, spec.family_rev, spec.direction, spec.idea_source,
                 spec.idea_ref, spec.thesis_id, spec.story_id, spec.conviction, spec.qty, expiries[0],
                 expiries[-1], spec.entry_limit_net, spec.width, spec.max_loss_usd, spec.max_loss_usd,
                 spec.max_profit_usd, cash, spec.budget_bucket, spec.stage_at_entry, signal.quote_grade,
                 spec.parent_structure_id, spec.roll_id, spec.equity_position_id, now, now))
            for i, lg in enumerate(legs):
                c.execute('INSERT INTO opt_legs(structure_id, leg_no, contract, "right", strike, expiry,'
                          " open_side, ratio) VALUES (?,?,?,?,?,?,?,?)",
                          (sid, i, lg.contract, lg.right, float(lg.strike), _iso(lg.expiry), lg.open_side,
                           int(lg.ratio)))
            sig = asdict(signal)
            sig["captured_at"] = _iso(signal.captured_at) or now
            sig["catalyst_at"] = _iso(signal.catalyst_at)
            sig["provider_asof_json"] = _canon(dict(sig.pop("provider_asof") or {}))
            cols = ["structure_id", *sig]
            c.execute(f"INSERT INTO opt_signals({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                      (sid, *sig.values()))
            if spec.equity_position_id:
                c.execute("INSERT INTO opt_lot_links(link_id, structure_id, position_id, role, shares, started_at)"
                          " VALUES (?,?,?,?,?,?)",
                          (_sha(sid, spec.equity_position_id, "protects"), sid, spec.equity_position_id,
                           "protects", int(spec.equity_shares or 0), now))
            self._prepare(c, sid, "open", order)
            self._write_mirror(c)
        return sid

    # -------------------------------------------------------------- orders
    def prepare_order(self, structure_id: str, purpose: str, limit_net: float, body: Mapping[str, Any],
                      *, quote_grade: str = "indicative", mid_net: float | None = None,
                      natural_net: float | None = None, qty: int | None = None,
                      reason: str | None = None, leg_quotes: Mapping[str, Sequence[Any]] | None = None) -> str:
        if purpose not in PURPOSES:
            raise LedgerError(f"bad purpose {purpose!r}")
        with self._txn() as c:
            cid = self._prepare(c, structure_id, purpose,
                                OrderSpec(limit_net, quote_grade, body, mid_net, natural_net, qty, reason,
                                          leg_quotes))
            self._write_mirror(c)
        return cid

    def _prepare(self, c, sid: str, purpose: str, o: OrderSpec) -> str:
        if o.quote_grade not in QUOTE_GRADES:
            raise LedgerError(f"bad quote grade {o.quote_grade!r}")
        s = self._struct(c, sid)
        live = self._one(c, "SELECT client_order_id FROM opt_orders WHERE structure_id=? AND status IN"
                            " ('prepared','submitted')", (sid,))
        if live:
            raise LedgerError(f"{sid} already has a working order {live['client_order_id']}")
        if purpose == "open":
            qty = o.qty or (s["qty_initial"] - s["qty_open"])
        else:
            qty = o.qty or s["qty_open"]
            if s["state"] not in ("open", "closing", "repair", "unknown"):
                raise LedgerError(f"cannot {purpose} a structure in state {s['state']}")
        if qty <= 0:
            raise LedgerError("order qty must be positive")
        n = self._one(c, "SELECT COALESCE(MAX(attempt), 0) AS n FROM opt_orders WHERE structure_id=? AND purpose=?",
                      (sid, purpose))["n"] + 1
        cid = _cid(purpose, sid, n)
        c.execute("INSERT INTO opt_orders(client_order_id, structure_id, purpose, attempt, qty, status, limit_net,"
                  " mid_net, natural_net, quote_grade, reason, leg_quotes_json, body_json, prepared_at)"
                  " VALUES (?,?,?,?,?,'prepared',?,?,?,?,?,?,?,?)",
                  (cid, sid, purpose, n, qty, o.limit_net, o.mid_net, o.natural_net, o.quote_grade, o.reason,
                   _quotes_json(o.leg_quotes), _canon(dict(o.body or {})), self._now()))
        if purpose != "open":
            self._touch(c, sid, state="closing" if purpose == "close" else s["state"],
                        exit_reason=o.reason or s["exit_reason"])
        return cid

    def order_submitted(self, cid: str, broker_order_id: str) -> None:
        with self._txn() as c:
            c.execute("UPDATE opt_orders SET status='submitted', broker_order_id=?, submitted_at=?"
                      " WHERE client_order_id=? AND status IN ('prepared','submitted')",
                      (broker_order_id, self._now(), cid))
            self._write_mirror(c)

    def order_terminal(self, cid: str, status: str, filled_qty: int, avg_net: float | None,
                       evidence_ids: Sequence[str] = (), *,
                       leg_quotes: Mapping[str, Sequence[Any]] | None = None,
                       actual_fees_usd: float | None = None) -> bool:
        """Final state of an order.  ``avg_net`` is the cumulative signed average
        per unit.  ``leg_quotes`` ({occ: (bid, ask, time)} valid at the fill)
        replace the submit-time quotes for scoring.  Replays are no-ops (False)."""
        if status not in TERMINAL_ORDER:
            raise LedgerError(f"bad terminal status {status!r}")
        with self._txn() as c:
            o = self._one(c, "SELECT * FROM opt_orders WHERE client_order_id=?", (cid,))
            if o is None:
                raise LedgerError(f"unknown order {cid}")
            if o["status"] in TERMINAL_ORDER:
                return False
            if leg_quotes is not None or actual_fees_usd is not None:
                c.execute("UPDATE opt_orders SET leg_quotes_json=COALESCE(?, leg_quotes_json),"
                          " actual_fees_usd=COALESCE(?, actual_fees_usd) WHERE client_order_id=?",
                          (None if leg_quotes is None else _quotes_json(leg_quotes), actual_fees_usd, cid))
                o = self._one(c, "SELECT * FROM opt_orders WHERE client_order_id=?", (cid,))
            self._progress(c, o, int(filled_qty), avg_net, list(evidence_ids))
            c.execute("UPDATE opt_orders SET status=?, terminal_at=? WHERE client_order_id=?",
                      (status, self._now(), cid))
            s = self._struct(c, o["structure_id"])
            if o["purpose"] == "open" and int(filled_qty) == 0 and s["qty_open"] == 0 and s["qty_closed"] == 0:
                self._touch(c, s["structure_id"], state="void", closed_at=self._now(), cash_reserved_usd=0,
                            max_loss_open_usd=0)
                self._event(c, s["structure_id"], "void", key=cid, qty=0, evidence=evidence_ids)
            elif o["purpose"] == "open":
                self._touch(c, s["structure_id"], cash_reserved_usd=0)
            elif s["state"] == "closing":  # close ended with contracts still open
                self._touch(c, s["structure_id"], state="open")
            if s["state"] == "closed":  # re-score with the fill-time quotes and fees just recorded
                self._score(c, s["structure_id"])
            self._write_mirror(c)
        return True

    def record_fill(self, ev: FillEvidence) -> bool:
        """Per-leg fill evidence; complete units move the structure.  Idempotent."""
        with self._txn() as c:
            o = self._one(c, "SELECT * FROM opt_orders WHERE client_order_id=?", (ev.client_order_id,))
            if o is None:
                raise LedgerError(f"fill for unknown order {ev.client_order_id}")
            cur = c.execute("INSERT OR IGNORE INTO opt_fills(evidence_id, structure_id, client_order_id, contract,"
                            " qty, price, at, source) VALUES (?,?,?,?,?,?,?,?)",
                            (ev.evidence_id, o["structure_id"], ev.client_order_id, ev.contract, int(ev.qty),
                             float(ev.price), _iso(ev.at), ev.source))
            if cur.rowcount == 0:
                return False
            legs = self._unresolved_legs(c, o["structure_id"])
            fills = self._q(c, "SELECT contract, SUM(qty) AS q, SUM(qty * price) AS v FROM opt_fills"
                               " WHERE client_order_id=? GROUP BY contract", (ev.client_order_id,))
            by = {f["contract"]: f for f in fills}
            units, net = None, 0.0
            for lg in legs:
                f = by.get(lg["contract"])
                done = 0 if f is None else abs(int(f["q"])) // int(lg["ratio"])
                units = done if units is None else min(units, done)
                if f is not None and f["q"]:
                    net += float(f["v"]) / int(f["q"]) * (1 if int(f["q"]) > 0 else -1) * int(lg["ratio"])  # avg price, signed
            if units and units > int(o["filled_qty"]) and o["status"] not in TERMINAL_ORDER:
                self._progress(c, o, units, round(net, 4), [ev.evidence_id])
            self._write_mirror(c)
        return True

    def _unresolved_legs(self, c, sid: str) -> list[dict[str, Any]]:
        return self._q(c, "SELECT * FROM opt_legs WHERE structure_id=? AND resolved_kind IS NULL ORDER BY leg_no",
                       (sid,))

    def _progress(self, c, o: Mapping[str, Any], filled: int, avg_net: float | None,
                  evidence: list[str]) -> None:
        prev = int(o["filled_qty"] or 0)
        delta = filled - prev
        if delta < 0:
            raise LedgerError(f"filled qty went backwards on {o['client_order_id']}")
        if delta == 0:
            return
        if avg_net is None:
            raise LedgerError(f"fill without a price on {o['client_order_id']}")
        prev_avg = float(o["avg_net"] or 0.0)
        tranche = (float(avg_net) * filled - prev_avg * prev) / delta
        c.execute("UPDATE opt_orders SET filled_qty=?, avg_net=? WHERE client_order_id=?",
                  (filled, avg_net, o["client_order_id"]))
        sid = o["structure_id"]
        s = self._struct(c, sid)
        now = self._now()
        key = (o["client_order_id"], filled)
        if o["purpose"] == "open":
            q_open = s["qty_open"] + delta
            entry = ((float(s["entry_net"] or 0.0) * s["qty_open"]) + tranche * delta) / q_open
            whole = q_open >= s["qty_initial"]
            per_unit_ml = s["max_loss_usd"] / s["qty_initial"]
            self._touch(c, sid, qty_open=q_open, entry_net=round(entry, 4), state="open",
                        opened_at=s["opened_at"] or now, max_loss_open_usd=round(per_unit_ml * q_open, 2))
            self._event(c, sid, "open" if whole else "partial_open", key=key, qty=delta,
                        cash_usd=round(-tranche * MULTIPLIER * delta, 2), evidence=evidence,
                        detail={"net": round(tranche, 4), "client_order_id": o["client_order_id"]})
            return
        resolved = sum(float(r["resolved_net"] or 0.0) for r in
                       self._q(c, "SELECT resolved_net FROM opt_legs WHERE structure_id=? AND resolved_kind IS"
                                  " NOT NULL", (sid,)))
        self._close_units(c, s, delta, tranche + resolved, key, evidence, o["client_order_id"])

    def _close_units(self, c, s: Mapping[str, Any], qty: int, exit_unit: float, key: Any,
                     evidence: Sequence[str], cid: str | None) -> None:
        sid = s["structure_id"]
        if qty > s["qty_open"]:
            raise LedgerError(f"{sid}: closing {qty} of {s['qty_open']} open")
        entry = float(s["entry_net"] or 0.0)
        realised = round(-(entry + exit_unit) * MULTIPLIER * qty, 2)
        q_left = s["qty_open"] - qty
        closed = s["qty_closed"] + qty
        exit_avg = ((float(s["exit_net"] or 0.0) * s["qty_closed"]) + exit_unit * qty) / closed
        cols: dict[str, Any] = dict(qty_open=q_left, qty_closed=closed, exit_net=round(exit_avg, 4),
                                    realised_usd=round(float(s["realised_usd"] or 0.0) + realised, 2),
                                    max_loss_open_usd=round(s["max_loss_usd"] / s["qty_initial"] * q_left, 2))
        if q_left == 0:
            cols.update(state="closed", closed_at=self._now())
        self._touch(c, sid, **cols)
        self._event(c, sid, "close" if q_left == 0 else "partial_close", key=key, qty=qty,
                    cash_usd=round(-exit_unit * MULTIPLIER * qty, 2), realised_usd=realised, evidence=evidence,
                    detail={"net": round(exit_unit, 4), "client_order_id": cid})
        if q_left == 0:
            self._score(c, sid)

    def _score(self, c, sid: str) -> None:
        """pnl_live_equiv via slice J's model, one Execution per proved fill slice.

        The haircut is nonlinear (a sub-mid fill is clamped to the model, a worse one
        is kept), so slices of one order are never averaged first: each slice is
        scored with its own units, per-leg prices, broker fill time and the leg quote
        in force at that time, and the model sums them.  If any slice cannot be
        proved (no fills, no broker time, legs not in the structure's lot ratio,
        fills not covering the order's filled qty) the whole trade is unscorable:
        pnl NULL with the reason, never an order average, a local clock or paper.
        The R denominator is ``max_loss_usd``, the certified loss pinned at open."""
        s = self._struct(c, sid)
        leg_rows = self._q(c, "SELECT * FROM opt_legs WHERE structure_id=? ORDER BY leg_no", (sid,))
        ratio = {lg["contract"]: int(lg["ratio"]) for lg in leg_rows}
        execs: list[Any] = []
        reason = None
        live = self._live()
        for o in self._q(c, "SELECT * FROM opt_orders WHERE structure_id=? AND filled_qty > 0 ORDER BY prepared_at,"
                            " CASE purpose WHEN 'open' THEN 0 ELSE 1 END, attempt", (sid,)):
            got = self._order_slices(c, o, ratio, live=live)
            if isinstance(got, str):
                reason = reason or got
                continue
            execs.extend(got)
        execs.sort(key=lambda e: (e.at, 0 if e.kind == "open" else 1))
        setts = [_hc.Settlement(kind=lg["resolved_kind"], symbol=lg["contract"],
                                contracts=int(lg["ratio"]) * int(lg["resolved_qty"] or 0),
                                cashflow=round(-float(lg["resolved_net"]) * MULTIPLIER * int(lg["resolved_qty"] or 0), 2),
                                proven=True)
                 for lg in leg_rows if lg["resolved_kind"] in ("expiry", "assignment", "exercise")]
        ml = float(s["max_loss_usd"]) or None
        if live:
            self._score_live(c, sid, execs, setts, reason)
            return
        if reason is None:
            try:
                base = _hc.pnl_live_equiv(execs, setts, max_loss=ml, max_quote_age_s=self.max_quote_age_s)
                stress = _hc.pnl_live_equiv(execs, setts, max_loss=ml, stress=True,
                                            max_quote_age_s=self.max_quote_age_s)
                pnl, spnl, reason, fees = base.pnl, stress.pnl, base.reason, base.fees
            except ValueError as e:  # the model refuses inconsistent evidence (e.g. close exceeds open)
                pnl = spnl = fees = None
                reason = f"{e}"
        else:
            pnl = spnl = fees = None
        self._touch(c, sid, pnl_live_equiv_usd=None if pnl is None else round(pnl, 2),
                    pnl_live_equiv_stress_usd=None if spnl is None else round(spnl, 2),
                    fees_usd=None if fees is None else round(fees, 2), live_equiv_reason=reason,
                    haircut_model=HAIRCUT_MODEL)

    def _score_live(self, c, sid: str, execs: list[Any], setts: list[Any], reason: str | None) -> None:
        """I10: real P&L = real fill cash + settlements - real commissions.  No quotes, no
        haircut.  A missing commission is charged provisionally (per-leg minimum, never
        below the per-contract model rate) and the model label says so until it lands."""
        pnl = fees = None
        provisional = False
        if reason is None:
            try:
                cash = fees = 0.0
                net: dict[str, int] = {}
                for ex in sorted(execs, key=lambda e: e.at):
                    for lg in ex.legs:
                        q = lg.ratio * ex.units
                        cash += (1 if lg.side == "sell" else -1) * lg.price * q * MULTIPLIER
                        net[lg.symbol] = net.get(lg.symbol, 0) + (q if ex.kind == "open" else -q)
                    if ex.actual_fees is None:
                        provisional = True
                        fees += sum(max(LIVE_MIN_FEE_PER_LEG_USD, _hc.MODEL_FEE_FLOOR_PER_CONTRACT * lg.ratio * ex.units)
                                    for lg in ex.legs)
                    else:
                        fees += float(ex.actual_fees)
                if not any(e.kind == "open" for e in execs):
                    raise ValueError("no opening execution")
                for st in setts:
                    cash += st.cashflow
                    net[st.symbol] = net.get(st.symbol, 0) - st.contracts
                if any(v for v in net.values()):
                    raise ValueError("structure not flat: " + ", ".join(sorted(k for k, v in net.items() if v)))
                pnl = cash - fees
            except ValueError as e:
                pnl = fees = None
                reason = str(e)
        self._touch(c, sid, pnl_live_equiv_usd=None if pnl is None else round(pnl, 2),
                    pnl_live_equiv_stress_usd=None if pnl is None else round(pnl, 2),
                    fees_usd=None if fees is None else round(fees, 2), live_equiv_reason=reason,
                    haircut_model=LIVE_MODEL + (LIVE_PROVISIONAL if provisional else ""))

    def record_fees(self, cid: str, fills: Sequence[Mapping[str, Any]], *,
                    fx_to_usd: Mapping[str, float] | None = None) -> dict[str, Any]:
        """Real commissions for one order from its FILL activities (``commission``,
        ``commission_currency``).  Lead rulings: a missing report keeps the order on the
        provisional fee; a non-USD commission is converted only with a broker-reported
        rate in ``fx_to_usd`` ({currency: usd per unit}), otherwise the fee stays unknown
        (provisional) and ``status='unknown_currency'`` tells the caller to alert once.
        Never adds a non-USD number as USD.  Writes ``actual_fees_usd`` only when every
        fill's fee is known in USD, then re-scores the structure if it is closed."""
        total, missing, unknown_ccy = 0.0, 0, set()
        for a in fills:
            fee, ccy = a.get("commission"), str(a.get("commission_currency") or "USD").upper()
            if fee is None:
                missing += 1
                continue
            if ccy != "USD":
                rate = (fx_to_usd or {}).get(ccy)
                if not rate or rate <= 0:
                    unknown_ccy.add(ccy)
                    continue
                fee = float(fee) * float(rate)
            total += abs(float(fee))
        status = ("unknown_currency" if unknown_ccy else "provisional" if missing or not fills else "final")
        with self._txn() as c:
            o = self._one(c, "SELECT * FROM opt_orders WHERE client_order_id=?", (cid,))
            if o is None:
                raise LedgerError(f"fees for unknown order {cid}")
            if status == "final":
                c.execute("UPDATE opt_orders SET actual_fees_usd=? WHERE client_order_id=?", (round(total, 4), cid))
                s = self._struct(c, o["structure_id"])
                if s["state"] == "closed":
                    self._score(c, s["structure_id"])
                self._write_mirror(c)
        return {"status": status, "fees_usd": round(total, 4) if status == "final" else None,
                "missing_reports": missing, "unknown_currencies": sorted(unknown_ccy)}

    def _order_slices(self, c, o: Mapping[str, Any], ratio: Mapping[str, int], *,
                      live: bool = False) -> list[Any] | str:
        """The order's fills as proved structure-unit slices, or the reason they can't be.

        Proof (lead's R6 ruling): only broker evidence counts (``PROVED_FILL_SOURCES``:
        a broker fill event, an order first seen complete with its broker filled_at, or
        a FILL account activity).  A slice is one fill per leg, the i-th of each leg in
        broker-time order, ``units x ratio`` contracts each, with the legs' fill times
        within ``PAIR_WINDOW_S``.  Each leg's quote is checked against that leg's own
        fill time: after it, or older than the quote window, is unscorable.  Fees are
        the order's, apportioned to slices by units."""
        cid = o["client_order_id"]
        rows = [dict(r) for r in c.execute(
            "SELECT evidence_id, contract, qty, price, at, source FROM opt_fills WHERE client_order_id=?"
            " ORDER BY at, evidence_id", (cid,)).fetchall()]
        if not rows:
            return f"no leg fills for {cid}"
        by: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            if r["source"] not in PROVED_FILL_SOURCES:
                return f"fill {r['evidence_id']} on {cid} is not proved by the broker ({r['source']})"
            try:
                r["at_dt"] = _dt(r["at"]) if r["at"] not in (None, "", "None") else None
            except ValueError:
                r["at_dt"] = None
            if r["at_dt"] is None:
                return f"fill {r['evidence_id']} on {cid} has no broker time"
            if r["contract"] not in ratio:
                return f"fill on {cid} for {r['contract']} is not a leg of the structure"
            by.setdefault(r["contract"], []).append(r)
        for fs in by.values():
            fs.sort(key=lambda r: (r["at_dt"], r["evidence_id"]))
        counts = {len(v) for v in by.values()}
        if len(counts) != 1:
            return f"leg fills on {cid} do not pair into slices"
        quotes = json.loads(o["leg_quotes_json"] or "{}")
        kind = "open" if o["purpose"] == "open" else "close"
        age = float(self.max_quote_age_s)
        slices: list[tuple[datetime, int, list[Any]]] = []
        for i in range(counts.pop()):
            group = {k: fs[i] for k, fs in by.items()}
            times = [f["at_dt"] for f in group.values()]
            if (max(times) - min(times)).total_seconds() > PAIR_WINDOW_S:
                return f"leg fills of slice {i + 1} on {cid} are {(max(times) - min(times)).total_seconds():.0f}s" \
                       f" apart: not proved to pair (window {PAIR_WINDOW_S:.0f}s)"
            units = set()
            legs = []
            for k, f in group.items():
                q, r_ = abs(int(f["qty"])), ratio[k]
                if q == 0 or q % r_:
                    return f"{k} fill of {q} on {cid} is not a whole number of {r_}-lots"
                units.add(q // r_)
                qt = None if live else quotes.get(k)    # live P&L is real: quotes are not inputs
                lq = None
                if qt is not None:
                    ts = _dt(qt[2]) if qt[2] else None
                    if ts is None:
                        return f"quote for {k} on {cid} has no time"
                    gap = (f["at_dt"] - ts).total_seconds()
                    if gap < 0:
                        return f"quote for {k} on {cid} is after its own fill"
                    if gap > age:
                        return f"stale quote for {k} on {cid} ({gap:.0f}s before its fill)"
                    lq = (qt[0], qt[1], ts)
                legs.append((k, "buy" if int(f["qty"]) > 0 else "sell", r_, float(f["price"]), lq))
            if len(units) != 1:
                return f"leg fills of slice {i + 1} on {cid} break the lot ratio"
            # J's Execution has one time.  Each quote was validated above against its own
            # leg's fill time; the model's re-check runs at the slice's earliest leg, so a
            # timely quote for a later leg (stamped between the two fills) is handed over
            # at min(quote time, slice time): bid/ask unchanged, and the model's age test
            # (slice time - quote time) is never longer than the validated own-leg age.
            at = min(times)
            slices.append((at, units.pop(), [
                _hc.LegFill(symbol=k, side=sd, ratio=r_, price=px,
                            quote=None if lq is None else _hc.LegQuote(lq[0], lq[1], min(lq[2], at)))
                for k, sd, r_, px, lq in legs]))
        total = sum(u for _, u, _ in slices)
        if total != int(o["filled_qty"]):
            return f"leg fills on {cid} prove {total} of {o['filled_qty']} filled units"
        fees = o["actual_fees_usd"]
        return [_hc.Execution(kind=kind, at=at, units=u, grade=o["quote_grade"], legs=legs,
                              actual_fees=None if fees is None else float(fees) * u / total)
                for at, u, legs in slices]

    # ---------------------------------------------------------- activities
    def record_activity(self, activity: Mapping[str, Any], *, underlying_price: float | None = None) -> bool:
        """OPEXP / OPASN / OPEXC on a desk leg.  The leg is resolved at 0 (expiry)
        or intrinsic (assignment/exercise, from ``underlying_price`` or
        ``activity['intrinsic']``).  OPTRD (the paired stock trade) belongs to the
        core ledger and is ignored here.  Returns True when something changed."""
        kind = str(activity.get("activity_type") or "").upper()
        if kind == "OPTRD" or kind not in ("OPEXP", "OPASN", "OPEXC"):
            return False
        contract = activity.get("symbol")
        aid = activity.get("id") or _sha(kind, contract, activity.get("date"), activity.get("qty"))
        ek = {"OPEXP": "expiry", "OPASN": "assignment", "OPEXC": "exercise"}[kind]
        with self._txn() as c:
            row = self._one(
                c, "SELECT l.*, s.qty_open FROM opt_legs l JOIN opt_structures s USING(structure_id)"
                   " WHERE l.contract=? AND l.resolved_kind IS NULL AND s.state IN ('open','closing','repair',"
                   "'unknown') ORDER BY s.opened_at, s.structure_id LIMIT 1", (contract,))
            if row is None:
                return False
            sid = row["structure_id"]
            if not self._event(c, sid, ek, key=aid, qty=int(abs(float(activity.get("qty") or 0))),
                               evidence=[str(aid)], detail={"contract": contract, "activity_type": kind}):
                return False
            intrinsic = activity.get("intrinsic")
            if intrinsic is None and kind == "OPEXP":
                intrinsic = 0.0
            if intrinsic is None and underlying_price is not None:
                k = float(row["strike"])
                intrinsic = max(0.0, (underlying_price - k) if row["right"] == "call" else (k - underlying_price))
            want = int(row["ratio"]) * int(row["qty_open"])
            got = int(abs(float(activity.get("qty") or 0)))
            if intrinsic is None or got != want:
                self._touch(c, sid, state="unknown")
                self._note(c, sid, f"{kind} on {contract} qty {got} (expected {want}); needs evidence")
                self._write_mirror(c)
                return True
            # value per structure unit, signed as an order net to dispose of the leg
            sign = 1 if row["open_side"] == "buy" else -1
            resolved = -sign * float(intrinsic) * int(row["ratio"])
            c.execute("UPDATE opt_legs SET resolved_kind=?, resolved_net=?, resolved_qty=?, resolved_at=?"
                      " WHERE structure_id=? AND leg_no=?",
                      (ek, round(resolved, 4), int(row["qty_open"]), self._now(), sid, row["leg_no"]))
            s = self._struct(c, sid)
            left = self._unresolved_legs(c, sid)
            if not left:
                total = sum(float(r["resolved_net"] or 0.0) for r in
                            self._q(c, "SELECT resolved_net FROM opt_legs WHERE structure_id=?", (sid,)))
                if s["exit_reason"] is None:
                    self._touch(c, sid, exit_reason=ek)
                    s = self._struct(c, sid)
                self._close_units(c, s, s["qty_open"], total, ("resolve", aid), [str(aid)], None)
            elif kind != "OPEXP" or any(r["open_side"] == "sell" for r in left):
                # shares from an assignment/exercise, or a short left alone: slice A repairs it
                self._touch(c, sid, state="repair")
            self._write_mirror(c)
        return True

    # ------------------------------------------------------- state & marks
    def set_state(self, structure_id: str, state: str, note: str) -> None:
        if state not in STATES:
            raise LedgerError(f"bad state {state!r}")
        with self._txn() as c:
            s = self._struct(c, structure_id)
            cols: dict[str, Any] = {"state": state}
            if state in ("closed", "void") and not s["closed_at"]:
                cols["closed_at"] = self._now()
            self._touch(c, structure_id, **cols)
            self._note(c, structure_id, f"{s['state']}->{state}: {note}")
            self._event(c, structure_id, "state", key=(s["row_version"], state),
                        detail={"from": s["state"], "to": state, "note": note})
            self._write_mirror(c)

    def upsert_mark(self, structure_id: str, session_date: date | str, mark_net: float | None,
                    quality: str) -> None:
        """Daily mark: ``mark_net`` is the signed net to open the structure now
        (a debit spread worth 3.00 is +3.00).  Untrusted marks keep no P&L."""
        if quality not in MARK_QUALITY:
            raise LedgerError(f"bad mark quality {quality!r}")
        with self._txn() as c:
            s = self._struct(c, structure_id)
            unreal = None
            if quality != "untrusted" and mark_net is not None and s["entry_net"] is not None:
                unreal = round((float(mark_net) - float(s["entry_net"])) * MULTIPLIER * s["qty_open"]
                               + float(s["realised_usd"] or 0.0), 2)
            c.execute("INSERT INTO opt_marks(structure_id, session_date, mark_net, quality, unrealised_usd, taken_at)"
                      " VALUES (?,?,?,?,?,?) ON CONFLICT(structure_id, session_date) DO UPDATE SET"
                      " mark_net=excluded.mark_net, quality=excluded.quality,"
                      " unrealised_usd=excluded.unrealised_usd, taken_at=excluded.taken_at",
                      (structure_id, _iso(session_date), mark_net, quality, unreal, self._now()))

    def set_family_stage(self, family: str, stage: str, rule_text: str, evidence: Mapping[str, Any],
                         *, decided_by: str = "rule") -> None:
        if stage not in STAGES:
            raise LedgerError(f"bad stage {stage!r}")
        with self._txn() as c:
            c.execute("INSERT OR REPLACE INTO opt_family_stage(family, decided_at, stage, rule_text, evidence_json,"
                      " decided_by) VALUES (?,?,?,?,?,?)",
                      (family, self._now(), stage, rule_text, _canon(dict(evidence)), decided_by))

    def end_lot_link(self, position_id: str) -> int:
        with self._txn() as c:
            return c.execute("UPDATE opt_lot_links SET ended_at=? WHERE position_id=? AND ended_at IS NULL",
                             (self._now(), position_id)).rowcount

    # ---------------------------------------------------------------- brake
    def save_brake(self, state: Mapping[str, Any], events: Iterable[tuple[str, str, Mapping[str, Any]]],
                   *, checkpoint: Mapping[str, Any] | None = None) -> None:
        """Slice B's BrakeState record plus its latch/release events, atomically."""
        with self._txn() as c:
            c.execute("INSERT OR REPLACE INTO kv(key, value_json, updated_at) VALUES (?,?,?)",
                      (BRAKE_KEY, _canon(dict(state)), self._now()))
            if checkpoint is not None:
                c.execute("INSERT OR REPLACE INTO kv(key, value_json, updated_at) VALUES (?,?,?)",
                          (BRAKE_CHECKPOINT_KEY, _canon(dict(checkpoint)), self._now()))
            for name, at, detail in events:
                if not name.startswith("desk_"):
                    raise LedgerError(f"not a desk event {name!r}")
                self._event(c, None, name, key=(at, (detail or {}).get("session_index")), at=at, detail=detail)

    def load_brake(self) -> dict[str, Any] | None:
        return self.store.kv_get(BRAKE_KEY, None)

    def load_desk_brake(self) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        with self._txn() as c:
            rows = {row["key"]: json.loads(row["value_json"]) for row in self._q(
                c, "SELECT key, value_json FROM kv WHERE key IN (?,?)", (BRAKE_KEY, BRAKE_CHECKPOINT_KEY),
            )}
        return rows.get(BRAKE_KEY), rows.get(BRAKE_CHECKPOINT_KEY)

    def desk_risk_totals(self, session: date, *, through: datetime) -> tuple[
        Decimal, tuple[tuple[str, Decimal], ...],
    ]:
        """Cumulative fill-based realized P&L and gross session opens/reservations.

        Read each structure's cumulative realized figure exactly once. A final
        close event can contain P&L already booked by partial closes.
        """
        start = datetime.combine(session, time.min, ET)
        stamp = _iso(through)
        with self._txn() as c:
            unresolved = self._one(
                c, "SELECT 1 FROM opt_events WHERE kind IN ('partial_close','close','assignment','exercise','expiry')"
                   " AND qty > 0 AND realised_usd IS NULL AND julianday(at) BETWEEN julianday(?) AND julianday(?)"
                   " LIMIT 1", (_iso(start), stamp),
            )
            if unresolved is not None:
                raise LedgerError("desk realized P&L has missing close evidence")
            rows = self._q(
                c, "SELECT structure_id, state, max_loss_usd, qty_closed, realised_usd, created_at, opened_at"
                   " FROM opt_structures",
            )
        realized = sum((Decimal(str(row["realised_usd"])) for row in rows), Decimal(0))
        session_openings = []
        for row in rows:
            reserved_at = datetime.fromisoformat(row["opened_at"] or row["created_at"])
            if reserved_at.tzinfo is None:
                raise LedgerError("desk opening timestamp unverified")
            if not start <= reserved_at <= through or row["state"] == "void" and not row["qty_closed"]:
                continue
            loss = Decimal(str(row["max_loss_usd"]))
            if not loss.is_finite() or loss <= 0:
                raise LedgerError("desk session risk unverified")
            session_openings.append((row["structure_id"], loss))
        return realized, tuple(session_openings)

    # ---------------------------------------------------------------- reads
    def get(self, structure_id: str) -> dict[str, Any] | None:
        with self._txn() as c:
            s = self._one(c, "SELECT * FROM opt_structures WHERE structure_id=?", (structure_id,))
            if s is not None:
                s["legs"] = self._q(c, "SELECT * FROM opt_legs WHERE structure_id=? ORDER BY leg_no", (structure_id,))
        return s

    def live(self) -> list[dict[str, Any]]:
        ph = ",".join("?" * len(LIVE_STATES))
        with self._txn() as c:
            return self._q(c, f"SELECT * FROM opt_structures WHERE state IN ({ph}) ORDER BY created_at, structure_id",
                           LIVE_STATES)

    def events(self, structure_id: str | None = None) -> list[dict[str, Any]]:
        with self._txn() as c:
            if structure_id is None:
                return self._q(c, "SELECT * FROM opt_events WHERE structure_id IS NULL ORDER BY at, event_id")
            return self._q(c, "SELECT * FROM opt_events WHERE structure_id=? ORDER BY at, rowid", (structure_id,))

    def last_recovered_session(self) -> date | None:
        with self._txn() as c:
            row = self._one(c, "SELECT detail_json FROM opt_events WHERE kind='desk_session_close_recovered'"
                               " ORDER BY at DESC, rowid DESC LIMIT 1")
        return date.fromisoformat(json.loads(row["detail_json"])["session_date"]) if row else None

    def marks(self, structure_id: str) -> list[dict[str, Any]]:
        with self._txn() as c:
            return self._q(c, "SELECT * FROM opt_marks WHERE structure_id=? ORDER BY session_date", (structure_id,))

    def orders(self, structure_id: str) -> list[dict[str, Any]]:
        with self._txn() as c:
            return self._q(c, "SELECT * FROM opt_orders WHERE structure_id=? ORDER BY prepared_at, attempt",
                           (structure_id,))

    def closed(self, since: datetime | str | None = None, family: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM v_opt_closed WHERE 1=1", []
        if since is not None:
            sql += " AND closed_at >= ?"
            args.append(_iso(since))
        if family is not None:
            sql += " AND family = ?"
            args.append(family)
        with self._txn() as c:
            rows = self._q(c, sql + " ORDER BY closed_at, structure_id", args)
            for r in rows:
                r["fill_provenance"] = self._provenance(c, r["structure_id"])
            return rows

    scorecard = closed

    def _provenance(self, c, sid: str) -> str | None:
        """How the trade's fills are proved (lead's R6 terminal-order ruling):
        ``activity`` when every executed attempt is covered by broker fill events or FILL
        activities only; ``order_record`` when any slice falls back to the broker's
        terminal order record; None when any executed attempt has no fills or an
        unproved one (book sync / poller guess, or a missing broker time).  Raw broker
        times are kept as given."""
        label = "activity"
        orders = self._q(c, "SELECT client_order_id FROM opt_orders WHERE structure_id=? AND filled_qty > 0", (sid,))
        if not orders:
            return None
        for o in orders:
            srcs = self._q(c, "SELECT source, at FROM opt_fills WHERE client_order_id=?", (o["client_order_id"],))
            if not srcs:
                return None
            for f in srcs:
                if f["source"] not in PROVED_FILL_SOURCES or f["at"] in (None, "", "None"):
                    return None
                if f["source"] == "book_order_complete":
                    label = "order_record"
        return label

    def rescore_unscorable(self) -> list[str]:
        """Report-time retry: re-run R6 scoring for every closed trade from its stored
        evidence (a book sync already re-scores on evidence change; this also covers
        evidence written by direct broker events after the close).  Scoring is a pure
        function of the evidence, so a second run changes nothing; raw broker times are
        never rewritten.  Returns the structure ids whose score changed."""
        changed: list[str] = []
        with self._txn() as c:
            for r in self._q(c, "SELECT * FROM opt_structures WHERE state='closed' ORDER BY closed_at, structure_id"):
                sid = r["structure_id"]
                before = (r["pnl_live_equiv_usd"], r["pnl_live_equiv_stress_usd"], r["live_equiv_reason"],
                          r["fees_usd"])
                self._score(c, sid)
                a = self._struct(c, sid)
                if (a["pnl_live_equiv_usd"], a["pnl_live_equiv_stress_usd"], a["live_equiv_reason"],
                        a["fees_usd"]) != before:
                    changed.append(sid)
        return changed

    def certified_loss_breaches(self, since: datetime | str | None = None, mult: float = 1.05) -> list[dict[str, Any]]:
        """Closed, broker-proved trades whose raw realised loss exceeds ``mult`` x the
        certified max loss pinned at open (G's telemetry).  Excludes adopted / legacy /
        rollback-import / custom rows and any trade without fill provenance (unverified
        exits are reported separately).  ``certified_max_loss_usd`` is the immutable
        ``max_loss_usd``."""
        sql = ("SELECT structure_id, family, max_loss_usd, realised_usd, closed_at FROM v_opt_closed"
               " WHERE max_loss_usd > 0 AND realised_usd < -? * max_loss_usd"
               " AND COALESCE(idea_source, '') NOT IN ('adopted', 'legacy', 'legacy_adopted', 'rollback_import')"
               " AND COALESCE(stage_at_entry, '') != 'adopted' AND family != 'custom'")
        args: list[Any] = [float(mult)]
        if since is not None:
            sql += " AND closed_at >= ?"
            args.append(_iso(since))
        out = []
        with self._txn() as c:
            for r in self._q(c, sql + " ORDER BY closed_at, structure_id", args):
                prov = self._provenance(c, r["structure_id"])
                if prov is None:
                    continue
                out.append({"family": r["family"], "structure_id": r["structure_id"],
                            "certified_max_loss_usd": r["max_loss_usd"], "realised_usd": r["realised_usd"],
                            "fill_provenance": prov, "closed_at": r["closed_at"]})
        return out

    def family_stages(self) -> dict[str, str]:
        with self._txn() as c:
            return {r["family"]: r["stage"] for r in self._q(c, "SELECT * FROM v_opt_family_stage_current")}

    def family_stage_decisions(self) -> dict[str, dict[str, Any]]:
        """Current stage decision per family with its evidence (read-only, for G's
        automatic lift/expiry): {family: {stage, rule_text, evidence (decoded JSON),
        decided_at, decided_by}}.  Same "current" rule as v_opt_family_stage_current
        (latest decided_at per family); read from the table so nothing is dropped."""
        with self._txn() as c:
            rows = self._q(c, "SELECT f.* FROM opt_family_stage f WHERE f.decided_at ="
                              " (SELECT MAX(g.decided_at) FROM opt_family_stage g WHERE g.family = f.family)"
                              " ORDER BY f.family")
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            try:
                ev = json.loads(r["evidence_json"] or "{}")
            except ValueError:
                ev = {"_undecodable": r["evidence_json"]}
            out[r["family"]] = {"stage": r["stage"], "rule_text": r["rule_text"], "evidence": ev,
                                "decided_at": r["decided_at"], "decided_by": r["decided_by"]}
        return out

    def stage_of(self, family: str, default: str = "probation") -> str:
        return self.family_stages().get(family, default)

    def commitments(self) -> tuple:
        """Same shape as OptionsManager.commitments(): max loss for every live
        structure, plus the reserved cash and order ids while it is pending."""
        from stock_agent.risk_manager import OptionCommitment
        out = []
        with self._txn() as c:
            for s in self._q(c, f"SELECT * FROM opt_structures WHERE state IN ({','.join('?' * len(LIVE_STATES))})"
                                " ORDER BY created_at, structure_id", LIVE_STATES):
                pending = s["state"] in ("planned", "pending", "legging")
                ml = s["max_loss_usd"] if pending and s["qty_open"] == 0 else s["max_loss_open_usd"]
                ids: tuple[str, ...] = ()
                cash = Decimal(0)
                if pending:
                    o = self._one(c, "SELECT * FROM opt_orders WHERE structure_id=? AND purpose='open' AND status IN"
                                     " ('prepared','submitted') ORDER BY attempt DESC LIMIT 1", (s["structure_id"],))
                    if o is not None:
                        ids = tuple(i for i in (o["broker_order_id"], o["client_order_id"]) if i)
                        cash = Decimal(str(round(s["cash_reserved_usd"], 2)))
                out.append(OptionCommitment(s["structure_id"], Decimal(str(round(ml, 2))), cash, order_ids=ids))
        return tuple(out)

    # ------------------------------------------------- manager write-through
    def sync_book(self, c, structures: Iterable[Mapping[str, Any]]) -> None:
        """Bring the tables in line with the manager's book (``asdict(Structure)``
        rows), inside the caller's transaction, and emit one event per lifecycle
        step seen.  Used by ``LedgerBookStore.save`` so every manager path (open,
        close, partial close, expiry, assignment, repair, adoption) writes the
        tables and the mirror together."""
        now = self._now()
        for d in structures:
            legs = d.get("legs") or []
            if not legs:
                continue
            sid = d["id"]
            old = self._one(c, "SELECT * FROM opt_structures WHERE structure_id=?", (sid,))
            st = d.get("state") or "pending"
            qty = int(d.get("qty") or 0)
            pq = int(d.get("partial_qty") or 0)
            live_qty = st in ("open", "closing", "unknown", "repair")
            q_open = qty if live_qty else 0
            q_closed = pq + (qty if st == "closed" else 0)
            q_init = max(qty + pq, 1)
            entry = d.get("net_open_ps") if d.get("net_open_ps") is not None else d.get("entry_debit")
            exit_net = None if d.get("exit_credit") is None else -float(d["exit_credit"])
            realised = d.get("realized_pnl") if st == "closed" else d.get("partial_pnl")
            fam = d.get("family") or FAMILY_OF_LEGACY.get(d.get("strategy") or "unknown", "custom")
            src = d.get("idea_source") or ("legacy_adopted" if d.get("source") == "adopted" else d.get("source") or "scan")
            ml_now = float(d["max_loss"]) if d.get("max_loss") is not None else 0.0
            # R6 denominator: B's certified loss at admission, never rewritten.  Without one
            # (legacy/adopted) the loss is pinned when the structure first opens.
            cert = d.get("certified_max_loss")
            if cert is not None:
                ml_cert = float(cert)
            elif old is None or old["state"] == "pending":
                ml_cert = ml_now
            else:
                ml_cert = float(old["max_loss_usd"])
            res = d.get("reservation") or {}
            exps = sorted(str(lg["expiry"]) for lg in legs)
            opened = d.get("opened_at") or (old or {}).get("opened_at") or (now if st != "pending" else None)
            closed_at = (d.get("closed_at") or (old or {}).get("closed_at") or now) if st in ("closed", "void") \
                else d.get("closed_at")  # an unfilled open rung goes void -> pending again
            if old is None:
                c.execute(
                    "INSERT INTO opt_structures(structure_id, underlying, family, direction, idea_source, idea_ref,"
                    " thesis_id, story_id, conviction, state, qty_initial, qty_open, qty_closed, first_expiry,"
                    " last_expiry, entry_limit_net, entry_net, exit_net, width, max_loss_usd, max_loss_open_usd,"
                    " max_profit_usd, cash_reserved_usd, stage_at_entry, quote_grade, parent_structure_id,"
                    " exit_reason, realised_usd, created_at, opened_at, closed_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (sid, d["underlying"], fam, d.get("view") or d.get("direction"), src, d.get("idea_id"),
                     d.get("thesis_id"), d.get("story_id"), d.get("conviction"), st, q_init, q_open, q_closed,
                     exps[0], exps[-1], d.get("limit_debit"), entry, exit_net, d.get("width"), ml_cert,
                     ml_now if q_open else 0.0, d.get("max_profit"),
                     float(res.get("cash", ml_now)) if st == "pending" else 0.0,
                     d.get("stage_at_entry") or "active", d.get("quote_grade") or "indicative", d.get("roll_of"),
                     d.get("exit_reason"), float(realised or 0.0), now, opened, closed_at, now))
                for i, lg in enumerate(legs):
                    c.execute('INSERT INTO opt_legs(structure_id, leg_no, contract, "right", strike, expiry,'
                              " open_side, ratio) VALUES (?,?,?,?,?,?,?,?)",
                              (sid, i, lg["symbol"], lg["type"], float(lg["strike"]), str(lg["expiry"]),
                               lg["side"], int(lg.get("ratio") or 1)))
                c.execute("INSERT OR IGNORE INTO opt_signals(structure_id, captured_at, quote_grade, signal_schema)"
                          " VALUES (?,?,?,0)", (sid, now, d.get("quote_grade") or "indicative"))
            else:
                self._touch(c, sid, state=st, qty_initial=max(old["qty_initial"], q_init), qty_open=q_open,
                            qty_closed=q_closed, entry_net=entry, exit_net=exit_net,
                            max_loss_open_usd=ml_now if q_open else 0.0,
                            max_loss_usd=ml_cert,
                            cash_reserved_usd=float(res.get("cash", ml_now)) if st == "pending" else 0.0,
                            exit_reason=d.get("exit_reason"), realised_usd=float(realised or 0.0),
                            opened_at=opened, closed_at=closed_at)
                # legs the book dropped (an assigned or expired leg) are resolved here
                now_syms = {lg["symbol"] for lg in legs}
                for lg in self._unresolved_legs(c, sid):
                    if lg["contract"] not in now_syms and st not in ("closed", "void"):
                        c.execute("UPDATE opt_legs SET resolved_kind='book_removed', resolved_at=? WHERE"
                                  " structure_id=? AND leg_no=?", (now, sid, lg["leg_no"]))
            if d.get("equity_link"):
                el = d["equity_link"]
                c.execute("INSERT OR IGNORE INTO opt_lot_links(link_id, structure_id, position_id, role, shares,"
                          " started_at) VALUES (?,?,?,?,?,?)",
                          (_sha(sid, el.get("position_id"), el.get("role")), sid, str(el.get("position_id")),
                           el.get("role") or "protects", int(el.get("shares") or 0), now))
            fp = self._evidence_fp(c, sid) if old is not None and old["state"] == "closed" else None
            self._sync_orders(c, sid, d, st, q_init, entry)
            self._sync_leg_evidence(c, sid, d)
            self._sync_events(c, sid, old, d, st, q_closed, realised)
            # score on close, and re-score in the same transaction whenever a closed
            # trade's scored evidence changes (e.g. a FILL-activities retry replaces an
            # order-record slice): the score never lags the evidence it is labelled with
            if st == "closed" and (fp is None or fp != self._evidence_fp(c, sid)):
                self._score(c, sid)

    def _sync_leg_evidence(self, c, sid: str, d: Mapping[str, Any]) -> None:
        """R6 inputs the manager carries on the structure (slice A): per-leg fills and the
        leg quotes each order was priced on.  Idempotent; quotes never overwrite ones
        already recorded (order_terminal's fill-time quotes win)."""
        for cid, q in (d.get("order_quotes") or {}).items():
            if q:
                c.execute("UPDATE opt_orders SET leg_quotes_json=? WHERE client_order_id=? AND structure_id=?"
                          " AND leg_quotes_json='{}'", (_quotes_json(q), cid, sid))
        for cid, g in (d.get("order_grades") or {}).items():
            if g in ("realtime", "delayed", "indicative"):
                c.execute("UPDATE opt_orders SET quote_grade=? WHERE client_order_id=? AND structure_id=?", (g, cid, sid))
        # A's records are fill slices with their proof (book_order_complete | book_activity |
        # book_unproved); a pair re-proved later replaces its earlier book rows
        pairs: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
        for f in d.get("leg_fills") or []:
            pairs.setdefault((str(f["cid"]), str(f["contract"])), []).append(f)
        for (cid, contract), recs in pairs.items():
            if not self._one(c, "SELECT 1 AS x FROM opt_orders WHERE client_order_id=?", (cid,)):
                continue
            rows = self._q(c, "SELECT evidence_id, source FROM opt_fills WHERE client_order_id=? AND contract=?",
                           (cid, contract))
            if any(not str(r["source"]).startswith("book_") and r["source"] != "book_sync" for r in rows):
                continue  # broker-event evidence (record_fill) already covers this leg
            keep = {_sha(cid, contract, str(f.get("slice_id") or f.get("at"))) for f in recs}
            for r in rows:
                if r["evidence_id"] not in keep:
                    c.execute("DELETE FROM opt_fills WHERE evidence_id=?", (r["evidence_id"],))
            for f in recs:
                proof = str(f.get("proof") or "unproved")
                source = {"order_record": "book_order_complete", "order_complete": "book_order_complete",
                          "activity": "book_activity"}.get(
                    proof, "book_unproved")
                c.execute("INSERT OR REPLACE INTO opt_fills(evidence_id, structure_id, client_order_id, contract, qty,"
                          " price, at, source) VALUES (?,?,?,?,?,?,?,?)",  # book rows mirror the book exactly
                          (_sha(cid, contract, str(f.get("slice_id") or f.get("at"))), sid, cid, contract,
                           int(f["qty"]), float(f["price"]), str(f.get("at")), source))

    @staticmethod
    def _cid_units(d: Mapping[str, Any], cid: str) -> int:
        """Whole units filled under ``cid`` from the carried per-leg fills (0 if unknown)."""
        ratio = {lg["symbol"]: int(lg.get("ratio") or 1) for lg in d.get("legs") or []}
        by: dict[str, int] = {}
        for f in d.get("leg_fills") or []:
            if f.get("cid") == cid:
                by[f["contract"]] = by.get(f["contract"], 0) + abs(int(f["qty"]))
        if not ratio or set(by) != set(ratio):
            return 0
        return min(by[k] // ratio[k] for k in ratio)

    def _sync_orders(self, c, sid: str, d: Mapping[str, Any], st: str, q_init: int, entry: float | None) -> None:
        for purpose, cid, oid in (("open", d.get("open_client_id"), d.get("open_order_id")),
                                  ("close", d.get("close_client_id"), d.get("close_order_id"))):
            if not cid:
                continue
            working = (purpose == "open" and st == "pending") or (purpose == "close" and st == "closing")
            if working:
                status = "submitted" if oid else "prepared"
            elif purpose == "open":
                status = "canceled" if st == "void" else "filled"
            else:
                status = "filled" if st == "closed" else "canceled"
            filled = q_init if (purpose == "open" and status == "filled") else 0
            if purpose == "open" and status == "filled" and self._cid_units(d, cid):
                filled = self._cid_units(d, cid)  # this attempt's own reconciled units, not the total
            if purpose == "close" and status == "canceled":
                filled = self._cid_units(d, cid)  # a cancelled close keeps its executed partial
            avg = entry
            if purpose == "close" and status == "filled":
                # the close fill counts for scoring only with its per-leg evidence
                filled = self._cid_units(d, cid)
                avg = None if d.get("exit_credit") is None else -float(d["exit_credit"])
                if filled and avg is None:
                    filled = 0
            row = self._one(c, "SELECT * FROM opt_orders WHERE client_order_id=?", (cid,))
            if row is None:
                n = self._one(c, "SELECT COALESCE(MAX(attempt), 0) AS n FROM opt_orders WHERE structure_id=? AND"
                                 " purpose=?", (sid, purpose))["n"] + 1
                c.execute("INSERT INTO opt_orders(client_order_id, structure_id, purpose, attempt, qty, status,"
                          " limit_net, quote_grade, broker_order_id, filled_qty, avg_net, prepared_at, reason)"
                          " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (cid, sid, purpose, n, max(q_init, 1), status,
                           d.get("limit_debit") if purpose == "open" else None,
                           (d.get("order_grades") or {}).get(cid)
                           or ((d.get("quote_grade") or "indicative") if purpose == "open" else "indicative"),
                           oid, filled, avg if filled else None, self._now(),
                           d.get("exit_reason") if purpose == "close" else None))
            elif row["status"] not in TERMINAL_ORDER:
                c.execute("UPDATE opt_orders SET status=?, broker_order_id=COALESCE(?, broker_order_id),"
                          " filled_qty=MAX(filled_qty, ?), avg_net=COALESCE(?, avg_net),"
                          " terminal_at=CASE WHEN ? IN ('prepared','submitted') THEN NULL ELSE ? END"
                          " WHERE client_order_id=?",
                          (status, oid, filled, avg if filled else None, status, self._now(), cid))
        self._sync_superseded(c, sid, d, q_init)

    def _evidence_fp(self, c, sid: str) -> tuple:
        """Everything ``_score`` reads for a structure, for change detection."""
        return (tuple(tuple(r) for r in c.execute(
                    "SELECT evidence_id, client_order_id, contract, qty, price, at, source FROM opt_fills"
                    " WHERE structure_id=? ORDER BY evidence_id", (sid,)).fetchall()),
                tuple(tuple(r) for r in c.execute(
                    "SELECT client_order_id, purpose, attempt, filled_qty, leg_quotes_json, quote_grade,"
                    " actual_fees_usd, prepared_at FROM opt_orders WHERE structure_id=? ORDER BY client_order_id",
                    (sid,)).fetchall()),
                tuple(tuple(r) for r in c.execute(
                    "SELECT leg_no, resolved_kind, resolved_qty, resolved_net FROM opt_legs WHERE structure_id=?"
                    " ORDER BY leg_no", (sid,)).fetchall()),
                tuple(c.execute("SELECT max_loss_usd FROM opt_structures WHERE structure_id=?", (sid,)).fetchone()))

    def _sync_superseded(self, c, sid: str, d: Mapping[str, Any], q_init: int) -> None:
        """Attempts the book no longer names (a cancelled/replaced open rung or close)
        keep the units they executed: filled_qty is raised to the carried per-leg fills
        under that client id, durably (MAX) and whether or not those fills are proved."""
        current = {d.get("open_client_id"), d.get("close_client_id")}
        purposes = {str(f.get("cid")): str(f.get("purpose") or "") for f in d.get("leg_fills") or []}
        for cid, purpose in purposes.items():
            if cid in current:
                continue
            units = self._cid_units(d, cid)
            row = self._one(c, "SELECT * FROM opt_orders WHERE client_order_id=?", (cid,))
            if row is None:
                if purpose not in ("open", "close") or not units:
                    continue
                n = self._one(c, "SELECT COALESCE(MAX(attempt), 0) AS n FROM opt_orders WHERE structure_id=? AND"
                                 " purpose=?", (sid, purpose))["n"] + 1
                c.execute("INSERT INTO opt_orders(client_order_id, structure_id, purpose, attempt, qty, status,"
                          " quote_grade, filled_qty, prepared_at, terminal_at, reason) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                          (cid, sid, purpose, n, max(units, 1), "canceled",
                           (d.get("order_grades") or {}).get(cid) or "indicative", units, self._now(), self._now(),
                           "superseded"))
                continue
            if row["structure_id"] != sid:
                continue
            status = row["status"] if row["status"] in TERMINAL_ORDER else "canceled"
            c.execute("UPDATE opt_orders SET filled_qty=MAX(filled_qty, ?), status=?,"
                      " terminal_at=COALESCE(terminal_at, ?) WHERE client_order_id=?",
                      (units, status, self._now(), cid))

    def _sync_events(self, c, sid: str, old: Mapping[str, Any] | None, d: Mapping[str, Any], st: str,
                     q_closed: int, realised: Any) -> None:
        was = None if old is None else old["state"]
        if st == was and (old is None or old["qty_closed"] == q_closed):
            return
        key = (st, q_closed, d.get("close_client_id"))
        if was in (None, "pending") and st in ("open", "closing", "repair", "unknown", "closed"):
            self._event(c, sid, "adopt" if d.get("source") == "adopted" else "open", key=("open", d.get("open_client_id")),
                        qty=int(d.get("qty") or 0) + int(d.get("partial_qty") or 0),
                        detail={"net": d.get("net_open_ps") if d.get("net_open_ps") is not None else d.get("entry_debit")})
        if old is not None and q_closed > old["qty_closed"] and st != "closed":
            self._event(c, sid, "partial_close", key=key, qty=q_closed - old["qty_closed"],
                        realised_usd=None if realised is None else float(realised) - float(old["realised_usd"] or 0))
        if st == was:
            return
        reason = str(d.get("exit_reason") or "").lower()
        if st == "closed":
            kind = ("assignment" if "assign" in reason else "exercise" if "exercis" in reason
                    else "expiry" if "expir" in reason else "close")
            self._event(c, sid, kind, key=key, qty=int(d.get("qty") or 0),
                        realised_usd=None if realised is None else float(realised),
                        detail={"exit_reason": d.get("exit_reason"), "exit_credit": d.get("exit_credit")})
        elif st in ("void", "unknown"):
            self._event(c, sid, st, key=key, detail={"from": was})
        elif was is not None:
            self._event(c, sid, "state", key=key, detail={"from": was, "to": st})

    # --------------------------------------------------------------- mirror
    def _write_mirror(self, c, *, cooldowns: Mapping[str, Any] | None = None,
                      meta: Mapping[str, Any] | None = None) -> None:
        row = c.execute("SELECT value_json FROM kv WHERE key=?", (MIRROR_KEY,)).fetchone()
        blob = json.loads(row[0]) if row else {}
        if cooldowns is not None:
            blob["cooldowns"] = dict(cooldowns)
        if meta is not None:
            blob["meta"] = dict(meta)
        cutoff = _iso(self._clock() - timedelta(days=CLOSED_KEEP_DAYS))
        mine = self._q(c, "SELECT * FROM opt_structures WHERE state NOT IN ('closed','void') OR closed_at >= ?"
                          " ORDER BY created_at, structure_id", (cutoff,))
        desk_ids = {s["structure_id"] for s in mine}
        all_desk = {r[0] for r in c.execute("SELECT structure_id FROM opt_structures")}
        # structures the old manager owned and the desk never imported are kept verbatim
        kept = [d for d in blob.get("structures", []) if d.get("id") not in all_desk]
        structs = kept + [self._old_shape(c, s) for s in mine if s["structure_id"] in desk_ids]
        new = {"schema": MIRROR_SCHEMA, "structures": structs,
               "cooldowns": blob.get("cooldowns", {}), "meta": blob.get("meta", {})}
        now = self._now()
        c.execute("INSERT OR REPLACE INTO kv(key, value_json, updated_at) VALUES (?,?,?)",
                  (MIRROR_KEY, json.dumps(new, default=str), now))
        c.execute("INSERT OR REPLACE INTO kv(key, value_json, updated_at) VALUES (?,?,?)",
                  (MIRROR_DIGEST_KEY, json.dumps(mirror_digest(json.loads(json.dumps(new, default=str)))), now))

    def _old_shape(self, c, s: Mapping[str, Any]) -> dict[str, Any]:
        """One structure as 691e98a's options_book.Structure dict."""
        legs = self._unresolved_legs(c, s["structure_id"])
        if s["state"] in ("closed", "void"):
            legs = self._q(c, "SELECT * FROM opt_legs WHERE structure_id=? ORDER BY leg_no", (s["structure_id"],))
        legacy = s["family"] in LEGACY_STRATEGY_OF
        orders = self._q(c, "SELECT * FROM opt_orders WHERE structure_id=? ORDER BY attempt", (s["structure_id"],))
        last_open = next((o for o in reversed(orders) if o["purpose"] == "open"), None)
        last_close = next((o for o in reversed(orders) if o["purpose"] != "open"), None)
        state = _MIRROR_STATE.get(s["state"], s["state"])
        qty = s["qty_open"] if s["qty_open"] > 0 else (s["qty_initial"] if state == "pending" else s["qty_closed"])
        entry = s["entry_net"]
        exit_credit = None if s["exit_net"] is None else round(-float(s["exit_net"]), 4)
        d: dict[str, Any] = {
            "id": s["structure_id"], "underlying": s["underlying"],
            "strategy": LEGACY_STRATEGY_OF.get(s["family"], "unknown" if s["family"] == "custom" else s["family"]),
            # thesis exits and profit/loss limits only for the four legacy families: the
            # old rules don't know credit or volatility shapes, so they get T-2 and ex-div only
            "direction": s["direction"] if legacy and s["direction"] in ("bullish", "bearish") else None,
            "qty": max(int(qty), 1), "expiry": s["first_expiry"],
            "legs": [{"symbol": lg["contract"], "side": lg["open_side"], "type": lg["right"],
                      "strike": float(lg["strike"]), "expiry": lg["expiry"], "ratio": int(lg["ratio"])}
                     for lg in legs],
            "state": state,
            # adopted by the manager stays adopted (its T-2 rule); desk opens are never 'adopted'
            "source": {"news": "news", "legacy_adopted": "adopted"}.get(s["idea_source"], "scan"),
            "thesis_id": s["thesis_id"], "conviction": s["conviction"], "story_id": s["story_id"],
            "opened_at": s["opened_at"],
            "entry_debit": entry if legacy else None,
            "width": s["width"] if legacy and s["family"] in VERTICALS else None,
            "max_loss": s["max_loss_open_usd"] if s["qty_open"] > 0 else s["max_loss_usd"],
            "limit_debit": s["entry_limit_net"] if legacy else None,
            "open_client_id": last_open["client_order_id"] if last_open else None,
            "open_order_id": last_open["broker_order_id"] if last_open else None,
            "close_client_id": last_close["client_order_id"] if last_close else None,
            "close_order_id": last_close["broker_order_id"] if last_close else None,
            "close_attempts": sum(1 for o in orders if o["purpose"] != "open"),
            "exit_reason": s["exit_reason"],
            "exit_credit": exit_credit,
            "realized_pnl": float(s["realised_usd"]) if s["state"] == "closed" else None,
            "partial_pnl": float(s["realised_usd"]) if s["state"] != "closed" else 0.0,
            "partial_qty": int(s["qty_closed"]) if s["state"] != "closed" else 0,
            "closed_at": s["closed_at"],
            "entry_greeks": {}, "notes": [],
            # INTERFACES.md §3 optional fields (ignored by 691e98a's from_dict)
            "family": s["family"], "net_open_ps": entry, "quote_grade": s["quote_grade"],
            "stage_at_entry": s["stage_at_entry"], "idea_source": s["idea_source"], "idea_id": s["idea_ref"],
            "max_profit": s["max_profit_usd"], "desk": True,
        }
        return d

    def foreign_mirror(self) -> bool:
        """True when ``kv['options.book.v1']`` changed since the desk last wrote it:
        old code ran (a rollback) and the book must be reconciled before opens."""
        blob = self.store.kv_get(MIRROR_KEY, None)
        want = self.store.kv_get(MIRROR_DIGEST_KEY, None)
        if blob is None and want is None:
            return False
        return want is None or blob is None or mirror_digest(blob) != want

    def foreign_changes(self) -> dict[str, list[str]]:
        """Per structure id, what old code changed in the mirror: ids it added
        (adopted), and desk ids whose state or close order differ."""
        blob = self.store.kv_get(MIRROR_KEY, None) or {}
        out: dict[str, list[str]] = {"added": [], "changed": [], "missing": []}
        with self._txn() as c:
            desk = {s["structure_id"]: self._old_shape(c, s) for s in
                    self._q(c, "SELECT * FROM opt_structures")}
        seen = set()
        for d in blob.get("structures", []):
            sid = d.get("id")
            seen.add(sid)
            if sid not in desk:
                if d.get("source") == "adopted":
                    out["added"].append(sid)
                continue
            mine = desk[sid]
            if any(d.get(k) != mine.get(k) for k in ("state", "qty", "close_client_id", "exit_credit")):
                out["changed"].append(sid)
        out["missing"] = sorted(k for k, v in desk.items() if k not in seen and v["state"] not in ("closed", "void")
                                and not v["closed_at"])
        return out

    def acknowledge_mirror(self) -> None:
        """After reconcile: rewrite the mirror from the tables."""
        with self._txn() as c:
            self._write_mirror(c)

    # ------------------------------------------------------- legacy import
    def import_book(self, *, stage: str = "active") -> list[str]:
        """First switch-on: copy the live structures of the old book into the
        tables (ids and client ids kept) so the desk owns them.  Only rows the
        desk doesn't already have; quote grade is unknown so 'indicative'."""
        blob = self.store.kv_get(MIRROR_KEY, None) or {}
        done: list[str] = []
        now = self._now()
        with self._txn() as c:
            have = {r[0] for r in c.execute("SELECT structure_id FROM opt_structures")}
            for d in blob.get("structures", []):
                if d.get("id") in have or d.get("state") not in ("pending", "open", "closing", "unknown", "repair"):
                    continue
                legs = d.get("legs") or []
                if not legs:
                    continue
                qty = int(d.get("qty") or 0) or 1
                fam = d.get("family") or FAMILY_OF_LEGACY.get(d.get("strategy") or "unknown", "custom")
                exps = sorted(lg["expiry"] for lg in legs)
                st = d["state"]
                qopen = qty if st != "pending" else 0
                ml = float(d.get("max_loss") or 0.0)
                c.execute(
                    "INSERT INTO opt_structures(structure_id, underlying, family, direction, idea_source, thesis_id,"
                    " story_id, conviction, state, qty_initial, qty_open, first_expiry, last_expiry, entry_limit_net,"
                    " entry_net, width, max_loss_usd, max_loss_open_usd, cash_reserved_usd, stage_at_entry,"
                    " quote_grade, created_at, opened_at, updated_at, notes_json)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'indicative',?,?,?,?)",
                    (d["id"], d["underlying"], fam, d.get("direction"),
                     "legacy_adopted" if d.get("source") == "adopted" else (d.get("source") or "scan"),
                     d.get("thesis_id"), d.get("story_id"), d.get("conviction"), st, qty, qopen, exps[0], exps[-1],
                     d.get("limit_debit"), d.get("entry_debit"), d.get("width"), ml, ml if qopen else 0.0,
                     ml if st == "pending" else 0.0, stage, now, d.get("opened_at"), now,
                     json.dumps(["imported from options.book.v1"])))
                for i, lg in enumerate(legs):
                    c.execute('INSERT INTO opt_legs(structure_id, leg_no, contract, "right", strike, expiry, open_side,'
                              " ratio) VALUES (?,?,?,?,?,?,?,?)",
                              (d["id"], i, lg["symbol"], lg["type"], float(lg["strike"]), lg["expiry"], lg["side"],
                               int(lg.get("ratio") or 1)))
                c.execute("INSERT INTO opt_signals(structure_id, captured_at, quote_grade, signal_schema)"
                          " VALUES (?,?,'indicative',0)", (d["id"], now))
                for purpose, cid, oid in (("open", d.get("open_client_id"), d.get("open_order_id")),
                                          ("close", d.get("close_client_id"), d.get("close_order_id"))):
                    if not cid:
                        continue
                    working = (purpose == "open" and st == "pending") or (purpose == "close" and st == "closing")
                    c.execute("INSERT OR IGNORE INTO opt_orders(client_order_id, structure_id, purpose, attempt, qty,"
                              " status, limit_net, quote_grade, broker_order_id, filled_qty, avg_net, prepared_at)"
                              " VALUES (?,?,?,1,?,?,?,'indicative',?,?,?,?)",
                              (cid, d["id"], purpose, qty, "submitted" if working else "filled",
                               d.get("limit_debit") if purpose == "open" else None, oid,
                               0 if working else qty,
                               None if working else (d.get("entry_debit") if purpose == "open" else None), now))
                self._event(c, d["id"], "adopt", key="import", qty=qty, detail={"from": MIRROR_KEY})
                done.append(d["id"])
            self._write_mirror(c)
        return done
