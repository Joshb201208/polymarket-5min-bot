"""Research-owned work and metering tables on the shared SQLite state store."""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import urllib.parse
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from stock_agent.llm_client import ModelRoute
from stock_agent.state_store import StateStore, StateUnavailable

logger = logging.getLogger(__name__)

NY = ZoneInfo("America/New_York")
CONFIRMATION_NO_RETRY_BEFORE_EXPIRY_REASON = "work_time_budget_no_retry_before_expiry"
ISOLATED_SQLITE_TIMEOUT_S = 0.05
ISOLATED_BUSY_TIMEOUT_MS = 50


class _CasRollback(Exception):
    """Internal sentinel to roll back partial terminal CAS updates."""


@dataclass(frozen=True)
class _IsolatedTxResult:
    status: str  # "committed" | "declined" | "shared_in_tx" | "busy" | "rolled_back_fault" | "unconfirmed_fault"
    value: object = None
    exc_type: str | None = None
    exc: Exception | None = None


def _is_sqlite_busy(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return True
    msg = str(exc).lower()
    return "database is locked" in msg or "database table is locked" in msg or "busy" in msg


def _sqlite_file_uri(db_path: Path, mode: str) -> str:
    try:
        candidate = Path(db_path)
        if candidate.is_symlink() or not candidate.is_file():
            raise StateUnavailable("invalid state database file")
        resolved = candidate.resolve(strict=True)
        if not resolved.is_file():
            raise StateUnavailable("invalid state database file")
    except StateUnavailable:
        raise
    except OSError:
        raise StateUnavailable("state database file unavailable") from None
    return f"file:{urllib.parse.quote(str(resolved), safe='/')}?mode={mode}"


def _open_isolated_rw(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(
        _sqlite_file_uri(db_path, "rw"),
        uri=True,
        isolation_level=None,
        check_same_thread=False,
        timeout=ISOLATED_SQLITE_TIMEOUT_S,
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={ISOLATED_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=FULL")
        if conn.in_transaction:
            raise StateUnavailable("isolated connection started in transaction")
    except BaseException:
        conn.close()
        raise
    return conn


def _open_isolated_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(
        _sqlite_file_uri(db_path, "ro"),
        uri=True,
        isolation_level=None,
        check_same_thread=False,
        timeout=ISOLATED_SQLITE_TIMEOUT_S,
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={ISOLATED_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA query_only=ON")
    except BaseException:
        conn.close()
        raise
    return conn


def _verify_on_independent_reader(db_path: Path, verify_committed, expected):
    ro = _open_isolated_ro(db_path)
    try:
        return verify_committed(ro, expected)
    finally:
        try:
            ro.close()
        except Exception:
            pass


def _run_isolated_tx(
    store: StateStore,
    mutator,
    verify_committed,
    *,
    verify_always: bool = False,
) -> _IsolatedTxResult:
    try:
        with store._lock:
            shared_conn = store.conn
            if shared_conn.in_transaction:
                return _IsolatedTxResult("shared_in_tx")
            db_path = Path(store.path)
    except Exception as exc:
        return _IsolatedTxResult("rolled_back_fault", exc_type=type(exc).__name__, exc=exc)

    try:
        conn = _open_isolated_rw(db_path)
    except Exception as exc:
        kind = "busy" if _is_sqlite_busy(exc) else "rolled_back_fault"
        return _IsolatedTxResult(kind, exc_type=type(exc).__name__, exc=exc)

    try:
        if conn.in_transaction:
            err = StateUnavailable("nested isolated transaction")
            return _IsolatedTxResult("rolled_back_fault", exc_type=type(err).__name__, exc=err)
        try:
            conn.execute("BEGIN IMMEDIATE")
        except Exception as exc:
            rb_ok = False
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                rb_ok = not bool(conn.in_transaction)
            except Exception:
                rb_ok = False
            if _is_sqlite_busy(exc) and rb_ok:
                return _IsolatedTxResult("busy", exc_type=type(exc).__name__, exc=exc)
            return _IsolatedTxResult(
                "rolled_back_fault" if rb_ok else "unconfirmed_fault",
                exc_type=type(exc).__name__,
                exc=exc,
            )

        try:
            expected = mutator(conn)
        except _CasRollback:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                if not conn.in_transaction:
                    return _IsolatedTxResult("declined")
            except Exception as rb_exc:
                return _IsolatedTxResult("unconfirmed_fault", exc_type=type(rb_exc).__name__, exc=rb_exc)
            err = StateUnavailable("isolated rollback left transaction active")
            return _IsolatedTxResult("unconfirmed_fault", exc_type=type(err).__name__, exc=err)
        except Exception as exc:
            rb_ok = False
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                rb_ok = not bool(conn.in_transaction)
            except Exception:
                rb_ok = False
            if _is_sqlite_busy(exc) and rb_ok:
                return _IsolatedTxResult("busy", exc_type=type(exc).__name__, exc=exc)
            return _IsolatedTxResult(
                "rolled_back_fault" if rb_ok else "unconfirmed_fault",
                exc_type=type(exc).__name__,
                exc=exc,
            )

        try:
            conn.execute("COMMIT")
            still_open = bool(conn.in_transaction)
        except BaseException as commit_exc:
            if isinstance(commit_exc, (KeyboardInterrupt, SystemExit)):
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            # A thrown COMMIT (even with in_transaction == False) is never assumed rolled back;
            # roll back if still open, close this handle, and prove exact disposition via read-back.
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass
            try:
                verified = _verify_on_independent_reader(db_path, verify_committed, expected)
            except Exception:
                verified = None
            if verified is not None:
                return _IsolatedTxResult("committed", value=verified)
            err = commit_exc if isinstance(commit_exc, Exception) else RuntimeError("commit failed")
            return _IsolatedTxResult("unconfirmed_fault", exc_type=type(commit_exc).__name__, exc=err)
    finally:
        try:
            conn.close()
        except Exception:
            pass

    if still_open or verify_always:
        try:
            verified = _verify_on_independent_reader(db_path, verify_committed, expected)
        except Exception as exc:
            return _IsolatedTxResult("unconfirmed_fault", exc_type=type(exc).__name__, exc=exc)
        if still_open or verified is None:
            err = StateUnavailable("isolated commit verification failed")
            return _IsolatedTxResult("unconfirmed_fault", exc_type=type(err).__name__, exc=err)
        return _IsolatedTxResult("committed", value=verified)
    return _IsolatedTxResult("committed", value=expected[0] if isinstance(expected, tuple) else expected)


class _VerifiedJsonObject(dict):
    pairs: list[tuple[str, object]]


def _parse_verified_deferral_detail(raw: object) -> tuple[dict[str, object], float] | None:
    if not isinstance(raw, str):
        return None

    def _pairs_hook(pairs: list[tuple[str, object]]) -> _VerifiedJsonObject:
        obj = _VerifiedJsonObject()
        obj.pairs = pairs
        for key, value in pairs:
            obj[key] = value
        return obj

    def _reject_constant(_const: str) -> object:
        raise ValueError("non-finite json constant")

    try:
        parsed = json.loads(raw, object_pairs_hook=_pairs_hook, parse_constant=_reject_constant)
    except ValueError:
        return None
    if not isinstance(parsed, _VerifiedJsonObject):
        return None
    if len(parsed.pairs) != 2 or {k for k, _ in parsed.pairs} != {"reason", "deferred_s"}:
        return None
    if parsed.get("reason") != "deferral_bound_exceeded":
        return None
    bound_val = parsed.get("deferred_s")
    if isinstance(bound_val, bool) or not isinstance(bound_val, (int, float)):
        return None
    try:
        fval = float(bound_val)
    except OverflowError:
        return None
    if not math.isfinite(fval) or fval < 0:
        return None
    clean_fval = 0.0 if fval == 0.0 else fval
    return ({"reason": "deferral_bound_exceeded", "deferred_s": clean_fval}, clean_fval)


def _record_news_deferral_bound_verified(
    store: StateStore,
    window_key: str,
    *,
    now: datetime,
    deferred_s: float,
) -> tuple[bool, bool, float]:
    if (
        isinstance(deferred_s, bool)
        or not isinstance(deferred_s, (int, float))
        or not math.isfinite(deferred_s)
        or deferred_s < 0
    ):
        raise StateUnavailable("invalid deferral bound")
    now_iso = now.isoformat()
    clean_input = 0.0 if float(deferred_s) == 0.0 else float(deferred_s)
    expected_detail = {"reason": "deferral_bound_exceeded", "deferred_s": clean_input}
    detail_json = json.dumps(expected_detail, default=str)

    def mutator(conn: sqlite3.Connection) -> tuple[str, bool]:
        cur = conn.execute(
            """INSERT INTO job_runs(
                   job, window_key, status, attempts, started_at, finished_at, eligible_retry_at, detail_json
               ) VALUES ('live_news_deferral', ?, 'failed', 1, ?, ?, NULL, ?)
               ON CONFLICT(job, window_key) DO UPDATE SET
                   status='failed',
                   attempts=CASE WHEN typeof(job_runs.attempts)='integer' AND job_runs.attempts >= 1 THEN job_runs.attempts ELSE 1 END,
                   started_at=CASE
                       WHEN typeof(job_runs.started_at)='text' AND length(job_runs.started_at) > 0
                       THEN job_runs.started_at
                       ELSE excluded.started_at
                   END,
                   finished_at=excluded.finished_at,
                   eligible_retry_at=NULL,
                   detail_json=excluded.detail_json
               WHERE CASE
                   WHEN typeof(job_runs.status) = 'text'
                    AND job_runs.status = 'failed'
                    AND typeof(job_runs.attempts) = 'integer'
                    AND job_runs.attempts >= 1
                    AND typeof(job_runs.started_at) = 'text'
                    AND length(job_runs.started_at) > 0
                    AND typeof(job_runs.finished_at) = 'text'
                    AND length(job_runs.finished_at) > 0
                    AND job_runs.eligible_retry_at IS NULL
                    AND typeof(job_runs.detail_json) = 'text'
                    AND json_valid(job_runs.detail_json) = 1
                   THEN CASE
                       WHEN json_type(job_runs.detail_json) = 'object'
                        AND (SELECT COUNT(*) FROM json_each(job_runs.detail_json)) = 2
                        AND (
                            SELECT COUNT(DISTINCT key)
                            FROM json_each(job_runs.detail_json)
                            WHERE key IN ('reason', 'deferred_s')
                        ) = 2
                        AND json_type(job_runs.detail_json, '$.reason') = 'text'
                        AND json_extract(job_runs.detail_json, '$.reason') IS 'deferral_bound_exceeded'
                        AND json_type(job_runs.detail_json, '$.deferred_s') IN ('integer', 'real')
                        AND json_extract(job_runs.detail_json, '$.deferred_s') >= 0
                        AND json_extract(job_runs.detail_json, '$.deferred_s') < 9e999
                       THEN 1
                       ELSE 0
                   END
                   ELSE 0
               END = 0""",
            (window_key, now_iso, now_iso, detail_json),
        )
        return ("committed", cur.rowcount == 1)

    def verify(ro: sqlite3.Connection, expected: tuple[str, bool]) -> tuple[bool, bool, float] | None:
        row = ro.execute(
            """SELECT status, attempts, started_at, finished_at, eligible_retry_at, detail_json,
                      CASE
                          WHEN typeof(job_runs.status) = 'text'
                           AND job_runs.status = 'failed'
                           AND typeof(job_runs.attempts) = 'integer'
                           AND job_runs.attempts >= 1
                           AND typeof(job_runs.started_at) = 'text'
                           AND length(job_runs.started_at) > 0
                           AND typeof(job_runs.finished_at) = 'text'
                           AND length(job_runs.finished_at) > 0
                           AND job_runs.eligible_retry_at IS NULL
                           AND typeof(job_runs.detail_json) = 'text'
                           AND json_valid(job_runs.detail_json) = 1
                          THEN CASE
                              WHEN json_type(job_runs.detail_json) = 'object'
                               AND (SELECT COUNT(*) FROM json_each(job_runs.detail_json)) = 2
                               AND (
                                   SELECT COUNT(DISTINCT key)
                                   FROM json_each(job_runs.detail_json)
                                   WHERE key IN ('reason', 'deferred_s')
                               ) = 2
                               AND json_type(job_runs.detail_json, '$.reason') = 'text'
                               AND json_extract(job_runs.detail_json, '$.reason') IS 'deferral_bound_exceeded'
                               AND json_type(job_runs.detail_json, '$.deferred_s') IN ('integer', 'real')
                               AND json_extract(job_runs.detail_json, '$.deferred_s') >= 0
                               AND json_extract(job_runs.detail_json, '$.deferred_s') < 9e999
                              THEN 1
                              ELSE 0
                          END
                          ELSE 0
                      END AS sql_complete
               FROM job_runs WHERE job='live_news_deferral' AND window_key=?""",
            (window_key,),
        ).fetchone()
        if row is None or row["sql_complete"] != 1:
            return None
        attempts_val = row["attempts"]
        if (
            row["status"] != "failed"
            or isinstance(attempts_val, bool)
            or not isinstance(attempts_val, int)
            or attempts_val < 1
            or not isinstance(row["started_at"], str)
            or not row["started_at"]
            or not isinstance(row["finished_at"], str)
            or not row["finished_at"]
            or row["eligible_retry_at"] is not None
        ):
            return None
        detail_ok = _parse_verified_deferral_detail(row["detail_json"])
        if detail_ok is None:
            return None
        canonical_parsed, bound_float = detail_ok
        if expected[1] and canonical_parsed != expected_detail:
            return None
        return (True, bool(expected[1]), bound_float)

    res = _run_isolated_tx(store, mutator, verify, verify_always=True)
    if res.status == "committed" and isinstance(res.value, tuple):
        return res.value
    if res.status == "shared_in_tx":
        raise StateUnavailable("shared state store transaction active")
    if res.exc is not None:
        if isinstance(res.exc, sqlite3.Error):
            raise type(res.exc)("deferral bound database error") from None
        if isinstance(res.exc, OSError):
            raise StateUnavailable("state database file unavailable") from None
        if isinstance(res.exc, StateUnavailable):
            raise StateUnavailable("deferral bound persistence unconfirmed") from None
    raise StateUnavailable("deferral bound persistence unconfirmed")


def record_news_deferral_bound(
    store: StateStore,
    window_key: str,
    *,
    now: datetime,
    deferred_s: float,
) -> tuple[bool, bool]:
    """Atomically and idempotently persist FAILED/deferral_bound_exceeded on an isolated handle.

    Returns ``(committed, newly_transitioned)`` after independent read-back verification.
    Raises a sanitized ``StateUnavailable`` or ``sqlite3.Error`` (by original class) on fault.
    """
    committed, newly_transitioned, _ = _record_news_deferral_bound_verified(
        store, window_key, now=now, deferred_s=deferred_s
    )
    return (committed, newly_transitioned)


@dataclass(frozen=True)
class WorkClaim:
    work_key: str
    symbol: str
    claimed_at: str
    attempts: int


@dataclass(frozen=True)
class ConfirmationClaim:
    work_key: str
    claimed_attempts: int
    thesis_id: str


def week_key(now: datetime) -> str:
    day = now.astimezone(NY).date()
    return (day - timedelta(days=day.weekday())).isoformat()


def _migrate(conn) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS research_usage (
        request_id TEXT PRIMARY KEY, week TEXT NOT NULL,
        reserved_microusd INTEGER NOT NULL, settled_microusd INTEGER,
        exit_work INTEGER NOT NULL, created_at TEXT NOT NULL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS research_usage_week ON research_usage(week)")
    conn.execute("""CREATE TABLE IF NOT EXISTS research_work (
        work_key TEXT PRIMARY KEY, symbol TEXT NOT NULL, claimed_at TEXT NOT NULL,
        status TEXT NOT NULL, thesis_id TEXT, details_json TEXT
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS research_exit_slots (
        session TEXT NOT NULL, position_id TEXT NOT NULL,
        PRIMARY KEY (session, position_id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS research_cooldowns (
        provider TEXT NOT NULL, model TEXT NOT NULL, until_at TEXT NOT NULL,
        PRIMARY KEY (provider, model)
    )""")


def _migrate_retry(conn) -> None:
    conn.execute("ALTER TABLE research_work ADD COLUMN retry_after_s INTEGER")
    conn.execute("""CREATE TABLE research_option_ideas (
        story_id TEXT PRIMARY KEY, expires_at_s INTEGER NOT NULL, payload_json TEXT NOT NULL,
        handled INTEGER NOT NULL DEFAULT 0
    )""")


def _migrate_confirmation(conn) -> None:
    conn.execute("ALTER TABLE research_work ADD COLUMN attempts INTEGER NOT NULL DEFAULT 1")
    conn.execute("""CREATE TABLE research_confirmations (
        work_key TEXT PRIMARY KEY, symbol TEXT NOT NULL, position_id TEXT NOT NULL,
        due_at_s INTEGER NOT NULL, expires_at_s INTEGER NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'waiting',
        payload_json TEXT NOT NULL
    )""")


def _migrate_handoff(conn) -> None:
    # Research-only, additive; old versions do not read this table.
    conn.execute("""CREATE TABLE research_pending_buys (
        work_key TEXT PRIMARY KEY, symbol TEXT NOT NULL, session_date TEXT NOT NULL,
        thesis_id TEXT NOT NULL, due_at_s INTEGER NOT NULL, expires_at_s INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'waiting', details_json TEXT NOT NULL, intent_id TEXT
    )""")
    conn.execute("""CREATE INDEX research_pending_due
        ON research_pending_buys(status,due_at_s,expires_at_s)""")
    conn.execute("""CREATE UNIQUE INDEX research_pending_thesis
        ON research_pending_buys(symbol,session_date,thesis_id)""")


def _migrate_indirect_news(conn) -> None:
    conn.execute("""CREATE TABLE research_indirect_news (
        ny_date TEXT NOT NULL, symbol TEXT NOT NULL, story_id TEXT NOT NULL,
        PRIMARY KEY(ny_date, symbol)
    )""")


class ResearchStore:
    def __init__(self, store: StateStore, config):
        self.store = store
        self.config = config
        self._ambiguous_claims: set[str] = set()
        store.register_migration(1, "research", _migrate)
        store.register_migration(2, "research", _migrate_retry)
        store.register_migration(3, "research", _migrate_confirmation)
        store.register_migration(4, "research", _migrate_handoff)
        store.register_migration(5, "research", _migrate_indirect_news)

    def reserve_indirect_news(self, ny_date: str, symbol: str, story_id: str) -> bool:
        """One indirect trigger per unheld symbol/day; that story may retry."""
        with self.store.transaction() as conn:
            conn.execute("INSERT OR IGNORE INTO research_indirect_news VALUES (?,?,?)",
                         (ny_date, symbol, story_id))
            return conn.execute("SELECT story_id FROM research_indirect_news WHERE ny_date=? AND symbol=?",
                                (ny_date, symbol)).fetchone()[0] == story_id

    def available_budget(self, now: datetime) -> dict:
        rows = self.store.query(
            """SELECT COALESCE(sum(COALESCE(settled_microusd, reserved_microusd)), 0),
            COALESCE(sum(CASE WHEN exit_work=0 THEN COALESCE(settled_microusd, reserved_microusd) END), 0)
            FROM research_usage WHERE week=?""",
            (week_key(now),),
        )
        return {"week": week_key(now), "billed_or_reserved_microusd": rows[0][0], "entry_microusd": rows[0][1]}

    def reserve(self, request_id: str, now: datetime, ceiling_microusd: int, *, exit_work: bool) -> bool:
        if ceiling_microusd <= 0:
            raise ValueError("invalid research reservation")
        budget = int(Decimal(str(self.config.RESEARCH_WEEKLY_BUDGET_USD)) * 1_000_000)
        max_entries = budget * (100 - self.config.RESEARCH_EXIT_RESERVE_PCT) // 100
        week = week_key(now)
        with self.store.transaction() as conn:
            total, non_exit = conn.execute(
                """SELECT COALESCE(sum(COALESCE(settled_microusd, reserved_microusd)), 0),
                COALESCE(sum(CASE WHEN exit_work=0 THEN COALESCE(settled_microusd, reserved_microusd) END), 0)
                FROM research_usage WHERE week=?""",
                (week,),
            ).fetchone()
            if total + ceiling_microusd > budget or not exit_work and non_exit + ceiling_microusd > max_entries:
                return False
            conn.execute(
                "INSERT INTO research_usage VALUES(?,?,?,NULL,?,?)",
                (request_id, week, ceiling_microusd, int(exit_work), now.isoformat()),
            )
        return True

    def settle(self, request_id: str, actual_microusd: int | None) -> None:
        if actual_microusd is None:
            return  # Crash, timeout or no meter: preserve upper-bound charge.
        if actual_microusd < 0:
            raise ValueError("negative research cost")
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE research_usage SET settled_microusd=? WHERE request_id=? AND settled_microusd IS NULL",
                (actual_microusd, request_id),
            )

    def get_cooldown(self, route: ModelRoute) -> datetime | None:
        rows = self.store.query(
            "SELECT max(until_at) FROM research_cooldowns WHERE provider=? AND model IN (?, '')",
            (route.provider, route.model),
        )
        return datetime.fromisoformat(rows[0][0]) if rows[0][0] else None

    def set_cooldown(self, route: ModelRoute, until: datetime, *, provider_wide: bool) -> None:
        with self.store.transaction() as conn:
            conn.execute(
                """INSERT INTO research_cooldowns VALUES(?,?,?)
                ON CONFLICT(provider,model) DO UPDATE SET until_at=max(until_at,excluded.until_at)""",
                (route.provider, "" if provider_wide else route.model, until.astimezone(UTC).isoformat()),
            )

    def claim_work(self, work_key: str, symbol: str, now: datetime) -> WorkClaim | None:
        # An observed retryable failure can reopen work, with a hard cap.
        # An ambiguous process crash leaves 'started' and is never redrawn.
        if work_key in self._ambiguous_claims:
            return None
        with self.store.transaction() as conn:
            row = conn.execute(
                """INSERT INTO research_work(work_key,symbol,claimed_at,status)
                VALUES(?,?,?,'started') ON CONFLICT(work_key) DO UPDATE SET
                    claimed_at=excluded.claimed_at,status='started',retry_after_s=NULL,attempts=attempts+1
                WHERE status='retry' AND attempts<3 AND retry_after_s<=?
                RETURNING work_key, symbol, claimed_at, attempts""",
                (work_key, symbol, now.isoformat(), int(now.timestamp())),
            ).fetchone()
            if row is None:
                return None
            return WorkClaim(row["work_key"], row["symbol"], row["claimed_at"], int(row["attempts"]))

    def _finalize_cas_tx(self, work_key: str, res: _IsolatedTxResult) -> str:
        if res.status == "committed":
            return str(res.value)
        if res.status in {"declined", "shared_in_tx"}:
            return "unresolved"
        if res.status in {"busy", "rolled_back_fault"}:
            logger.warning(
                "live_news CAS declined after rollback: work_key=%s err=%s",
                work_key,
                res.exc_type or "UnknownError",
            )
            return "unresolved"
        self._ambiguous_claims.add(work_key)
        logger.error(
            "live_news CAS outcome unconfirmed; claim held: work_key=%s err=%s",
            work_key,
            res.exc_type or "UnknownError",
        )
        return "cas_error"

    def requeue_expired_work(
        self,
        claim: WorkClaim,
        *,
        now: datetime,
        story_payload: dict | None,
        option_idea_id: str,
    ) -> str:
        """Atomically transition an unmodified 'started' news claim on own-work expiry."""
        if claim.work_key in self._ambiguous_claims:
            return "unresolved"
        if claim.attempts < 3 and story_payload is None:
            return "unresolved"
        can_retry = claim.attempts < 3
        target_status = "retry" if can_retry else "unavailable"
        retry_after_s = int((now + timedelta(minutes=2)).timestamp()) if can_retry else None
        detail: dict[str, object] = {"kind": "news", "reason": "work_time_budget"}
        if can_retry:
            detail["story"] = story_payload
        details_json = json.dumps(detail, default=str)
        outcome_label = "requeued" if can_retry else "exhausted"

        def mutator(conn: sqlite3.Connection) -> str:
            updated = conn.execute(
                """UPDATE research_work
                   SET status=?, details_json=?, retry_after_s=?
                   WHERE work_key=?
                     AND status='started'
                     AND thesis_id IS NULL
                     AND claimed_at=?
                     AND attempts=?
                     AND NOT EXISTS (
                         SELECT 1 FROM theses WHERE decision_id=?
                     )
                     AND NOT EXISTS (
                         SELECT 1 FROM order_intents
                         WHERE dedupe_key IN (?, 'handoff:' || ?) OR decision_id=?
                     )
                     AND NOT EXISTS (
                         SELECT 1 FROM research_pending_buys WHERE work_key=?
                     )
                     AND NOT EXISTS (
                         SELECT 1 FROM research_confirmations WHERE work_key=?
                     )
                     AND NOT EXISTS (
                         SELECT 1 FROM research_option_ideas
                         WHERE story_id IN (?, 'research:' || ?)
                     )""",
                (
                    target_status,
                    details_json,
                    retry_after_s,
                    claim.work_key,
                    claim.claimed_at,
                    claim.attempts,
                    claim.work_key,
                    claim.work_key,
                    claim.work_key,
                    claim.work_key,
                    claim.work_key,
                    claim.work_key,
                    option_idea_id,
                    claim.work_key,
                ),
            ).rowcount
            if updated != 1:
                raise _CasRollback
            return outcome_label

        def verify(ro: sqlite3.Connection, expected: str) -> str | None:
            row = ro.execute(
                """SELECT work_key, symbol, claimed_at, status, thesis_id, details_json, retry_after_s, attempts
                   FROM research_work WHERE work_key=?""",
                (claim.work_key,),
            ).fetchone()
            if row is None:
                return None
            if (
                row["work_key"] == claim.work_key
                and row["symbol"] == claim.symbol
                and row["claimed_at"] == claim.claimed_at
                and row["status"] == target_status
                and row["thesis_id"] is None
                and row["details_json"] == details_json
                and row["retry_after_s"] == retry_after_s
                and int(row["attempts"]) == claim.attempts
            ):
                return expected
            return None

        res = _run_isolated_tx(self.store, mutator, verify)
        return self._finalize_cas_tx(claim.work_key, res)

    def requeue_expired_confirmation(
        self,
        claim: ConfirmationClaim,
        *,
        now: datetime,
    ) -> str:
        """Atomically transition an unmodified 'checking' confirmation on own-work expiry."""
        key = claim.work_key
        if key in self._ambiguous_claims:
            return "unresolved"
        due_at_s = int((now + timedelta(minutes=2)).timestamp())

        def mutator(conn: sqlite3.Connection) -> tuple[str, int, int, str | None]:
            conf_row = conn.execute(
                """SELECT due_at_s, expires_at_s FROM research_confirmations
                   WHERE work_key=? AND status='checking' AND attempts=?""",
                (key, claim.claimed_attempts),
            ).fetchone()
            if conf_row is None:
                raise _CasRollback
            pre_due_at_s = int(conf_row["due_at_s"])
            expires_at_s = int(conf_row["expires_at_s"])
            if claim.claimed_attempts < 3 and due_at_s < expires_at_s:
                updated = conn.execute(
                    """UPDATE research_confirmations
                       SET status='waiting', due_at_s=?
                       WHERE work_key=?
                         AND status='checking'
                         AND attempts=?
                         AND ? < expires_at_s
                         AND EXISTS (
                             SELECT 1 FROM research_work
                             WHERE work_key=? AND status='confirmation_pending' AND thesis_id=?
                         )
                         AND NOT EXISTS (
                             SELECT 1 FROM theses
                             WHERE decision_id=? AND role='exit_confirmation'
                         )
                         AND NOT EXISTS (
                             SELECT 1 FROM order_intents
                             WHERE dedupe_key IN (?, 'handoff:' || ?) OR decision_id=?
                         )""",
                    (
                        due_at_s,
                        key,
                        claim.claimed_attempts,
                        due_at_s,
                        key,
                        claim.thesis_id,
                        key,
                        key,
                        key,
                        key,
                    ),
                ).rowcount
                if updated != 1:
                    raise _CasRollback
                return ("requeued", due_at_s, expires_at_s, None)
            if claim.claimed_attempts < 3:
                w_details = json.dumps({"reason": CONFIRMATION_NO_RETRY_BEFORE_EXPIRY_REASON})
                c_updated = conn.execute(
                    """UPDATE research_confirmations
                       SET status='unavailable'
                       WHERE work_key=?
                         AND status='checking'
                         AND attempts=?
                         AND ? >= expires_at_s
                         AND EXISTS (
                             SELECT 1 FROM research_work
                             WHERE work_key=? AND status='confirmation_pending' AND thesis_id=?
                         )
                         AND NOT EXISTS (
                             SELECT 1 FROM theses
                             WHERE decision_id=? AND role='exit_confirmation'
                         )
                         AND NOT EXISTS (
                             SELECT 1 FROM order_intents
                             WHERE dedupe_key IN (?, 'handoff:' || ?) OR decision_id=?
                         )""",
                    (
                        key,
                        claim.claimed_attempts,
                        due_at_s,
                        key,
                        claim.thesis_id,
                        key,
                        key,
                        key,
                        key,
                    ),
                ).rowcount
                w_updated = conn.execute(
                    """UPDATE research_work
                       SET status='confirmation_unavailable', details_json=?, retry_after_s=NULL
                       WHERE work_key=? AND status='confirmation_pending' AND thesis_id=?""",
                    (w_details, key, claim.thesis_id),
                ).rowcount
                if c_updated != 1 or w_updated != 1:
                    raise _CasRollback
                return ("no_retry_before_expiry", pre_due_at_s, expires_at_s, w_details)
            w_details = json.dumps({"reason": "work_time_budget"})
            c_updated = conn.execute(
                """UPDATE research_confirmations
                   SET status='unavailable'
                   WHERE work_key=?
                     AND status='checking'
                     AND attempts=?
                     AND EXISTS (
                         SELECT 1 FROM research_work
                         WHERE work_key=? AND status='confirmation_pending' AND thesis_id=?
                     )
                     AND NOT EXISTS (
                         SELECT 1 FROM theses
                         WHERE decision_id=? AND role='exit_confirmation'
                     )
                     AND NOT EXISTS (
                         SELECT 1 FROM order_intents
                         WHERE dedupe_key IN (?, 'handoff:' || ?) OR decision_id=?
                     )""",
                (
                    key,
                    claim.claimed_attempts,
                    key,
                    claim.thesis_id,
                    key,
                    key,
                    key,
                    key,
                ),
            ).rowcount
            w_updated = conn.execute(
                """UPDATE research_work
                   SET status='confirmation_unavailable', details_json=?, retry_after_s=NULL
                   WHERE work_key=? AND status='confirmation_pending' AND thesis_id=?""",
                (w_details, key, claim.thesis_id),
            ).rowcount
            if c_updated != 1 or w_updated != 1:
                raise _CasRollback
            return ("exhausted", pre_due_at_s, expires_at_s, w_details)

        def verify(ro: sqlite3.Connection, expected: tuple[str, int, int, str | None]) -> str | None:
            branch, exp_due_s, exp_expires_s, exp_w_details = expected
            c_row = ro.execute(
                """SELECT work_key, due_at_s, expires_at_s, attempts, status
                   FROM research_confirmations WHERE work_key=?""",
                (key,),
            ).fetchone()
            w_row = ro.execute(
                """SELECT work_key, status, thesis_id, details_json, retry_after_s
                   FROM research_work WHERE work_key=?""",
                (key,),
            ).fetchone()
            if c_row is None or w_row is None:
                return None
            if (
                int(c_row["attempts"]) != claim.claimed_attempts
                or int(c_row["due_at_s"]) != exp_due_s
                or int(c_row["expires_at_s"]) != exp_expires_s
                or w_row["thesis_id"] != claim.thesis_id
            ):
                return None
            if branch == "requeued":
                if c_row["status"] == "waiting" and w_row["status"] == "confirmation_pending":
                    return "requeued"
                return None
            if (
                c_row["status"] == "unavailable"
                and w_row["status"] == "confirmation_unavailable"
                and w_row["details_json"] == exp_w_details
                and w_row["retry_after_s"] is None
            ):
                return branch
            return None

        res = _run_isolated_tx(self.store, mutator, verify)
        return self._finalize_cas_tx(key, res)

    def ready(self, work_key: str, now: datetime) -> bool:
        row = self.work_state(work_key)
        return row is None or (
            row["status"] == "retry" and row["attempts"] < 3 and row["retry_after_s"] <= int(now.timestamp())
        )

    def work_state(self, work_key: str):
        rows = self.store.query("SELECT * FROM research_work WHERE work_key=?", (work_key,))
        return rows[0] if rows else None

    def retained_news_fingerprints(self, symbol: str, thesis_id: str, since: datetime) -> frozenset[str]:
        rows = self.store.query(
            """SELECT json_extract(payload_json, '$.retained_news_fingerprint') FROM theses
               WHERE symbol=? AND created_at>=? AND json_extract(payload_json, '$.job')='news'
               AND json_extract(payload_json, '$.retained_scheduled_thesis_id')=?""",
            (symbol, since.isoformat(), thesis_id),
        )
        return frozenset(row[0] for row in rows if isinstance(row[0], str))

    def retry_story_payloads(self, now: datetime, kind: str) -> list[dict]:
        rows = self.store.query(
            """SELECT work_key, details_json FROM research_work
            WHERE status='retry' AND attempts<3 AND retry_after_s<=? ORDER BY claimed_at LIMIT 100""",
            (int(now.timestamp()),),
        )
        details = (
            json.loads(row[1])
            for row in rows
            if row[0] not in self._ambiguous_claims
        )
        return [detail["story"] for detail in details if detail.get("kind") == kind and detail.get("story")]

    def finish_work(self, work_key: str, status: str, *, thesis_id: str | None = None, detail: dict | None = None,
                    retry_at: datetime | None = None) -> None:
        with self.store.transaction() as conn:
            conn.execute(
                """UPDATE research_work SET status=?, thesis_id=?, details_json=?, retry_after_s=?
                WHERE work_key=? AND status IN ('started','confirmation_pending')""",
                (status, thesis_id, json.dumps(detail or {}, default=str),
                 int(retry_at.timestamp()) if retry_at is not None else None, work_key),
            )

    def unqueued_proposals(self) -> list[dict]:
        """Recover completed research when a restart happened before job enqueue."""
        rows = self.store.query(
            """SELECT w.details_json FROM research_work w
            WHERE w.status='proposed' AND NOT EXISTS (
                SELECT 1 FROM order_intents i WHERE i.dedupe_key=w.work_key
            ) ORDER BY w.claimed_at LIMIT 100""",
        )
        return [json.loads(row[0])["intent"] for row in rows]

    def has_unqueued_exit(self, symbol: str, now: datetime) -> bool:
        rows = self.store.query(
            """SELECT w.details_json FROM research_work w
            WHERE w.symbol=? AND w.status='proposed' AND NOT EXISTS (
                SELECT 1 FROM order_intents i WHERE i.dedupe_key=w.work_key
            )""",
            (symbol,),
        )
        for row in rows:
            intent = json.loads(row[0])["intent"]
            if intent["side"] == "sell" and datetime.fromisoformat(intent["expires_at"]) > now:
                return True
        return False

    def has_pending_confirmation(self, symbol: str, now: datetime) -> bool:
        at = int(now.timestamp())
        return bool(self.store.query(
            """SELECT 1 FROM research_confirmations c
            WHERE c.symbol=?
              AND c.expires_at_s>?
              AND (
                  c.status IN ('waiting','checking')
                  OR (
                      c.status='unavailable'
                      AND c.attempts<3
                      AND EXISTS (
                          SELECT 1 FROM research_work w
                          WHERE w.work_key=c.work_key
                            AND w.status='confirmation_unavailable'
                            AND w.details_json IS NOT NULL
                            AND json_valid(w.details_json)=1
                            AND json_extract(w.details_json, '$.reason')=?
                      )
                  )
              )
            LIMIT 1""",
            (symbol, at, CONFIRMATION_NO_RETRY_BEFORE_EXPIRY_REASON),
        ))

    def schedule_confirmation(self, work_key: str, symbol: str, position_id: str, now: datetime,
                              expires_at: datetime, payload: dict) -> None:
        with self.store.transaction() as conn:
            conn.execute(
                """INSERT INTO research_confirmations(work_key,symbol,position_id,due_at_s,expires_at_s,payload_json)
                VALUES(?,?,?,?,?,?)""",
                (work_key, symbol, position_id, int(now.timestamp()), int(expires_at.timestamp()),
                 json.dumps(payload, default=str)),
            )
            self.finish_work(work_key, "confirmation_pending", thesis_id=payload["thesis_id"])

    def due_confirmations(self, now: datetime):
        at = int(now.timestamp())
        rows = self.store.query(
            """SELECT * FROM research_confirmations
            WHERE status='waiting' AND due_at_s<=? AND expires_at_s>? ORDER BY due_at_s LIMIT 4""",
            (at, at),
        )
        if not self._ambiguous_claims:
            return rows
        return [row for row in rows if row["work_key"] not in self._ambiguous_claims]

    def claim_confirmation(self, key: str, now: datetime):
        if key in self._ambiguous_claims:
            return None
        at = int(now.timestamp())
        with self.store.transaction() as conn:
            return conn.execute(
                """UPDATE research_confirmations SET status='checking',attempts=attempts+1
                WHERE work_key=? AND status='waiting' AND due_at_s<=? AND expires_at_s>? RETURNING *""",
                (key, at, at),
            ).fetchone()

    def finish_confirmation(self, key: str, status: str, *, retry_at: datetime | None = None) -> None:
        with self.store.transaction() as conn:
            conn.execute(
                """UPDATE research_confirmations SET status=?, due_at_s=COALESCE(?, due_at_s)
                WHERE work_key=? AND status IN ('waiting','checking')""",
                (status, int(retry_at.timestamp()) if retry_at is not None else None, key),
            )

    def reserve_exit(self, session: str, position_id: str) -> bool:
        with self.store.transaction() as conn:
            if conn.execute(
                "SELECT 1 FROM research_exit_slots WHERE session=? AND position_id=?", (session, position_id),
            ).fetchone():
                return False
            count = conn.execute("SELECT count(*) FROM research_exit_slots WHERE session=?", (session,)).fetchone()[0]
            if count >= self.config.RESEARCH_MAX_MODEL_EXITS_PER_SESSION:
                return False
            conn.execute("INSERT INTO research_exit_slots VALUES (?,?)", (session, position_id))
            return True

    def record_proposal(self, work_key: str, thesis_id: str, intent) -> None:
        self.finish_work(work_key, "proposed", thesis_id=thesis_id, detail={"intent": asdict(intent)})

    def stage_pending_buy(self, work_key: str, thesis_id: str, intent, anchor_kind: str) -> None:
        with self.store.transaction() as conn:
            conn.execute(
                """INSERT INTO research_pending_buys
                   (work_key,symbol,session_date,thesis_id,due_at_s,expires_at_s,details_json)
                   VALUES (?,?,?,?,?,?,?)""",
                (work_key, intent.symbol, intent.session_date.isoformat(), thesis_id,
                 int(intent.next_attempt_at.timestamp()), int(intent.expires_at.timestamp()),
                 json.dumps({"intent": asdict(intent), "anchor_kind": anchor_kind}, default=str)),
            )
            self.finish_work(work_key, "no_action", thesis_id=thesis_id)

    def pending_buys(self, now: datetime):
        # Include expiry past close so outages/restarts are reported, not silently lost.
        return self.store.query(
            """SELECT * FROM research_pending_buys WHERE status='waiting'
               AND due_at_s<=? ORDER BY due_at_s, work_key LIMIT 8""",
            (int(now.timestamp()),),
        )

    def pending_buy(self, key: str):
        rows = self.store.query("SELECT * FROM research_pending_buys WHERE work_key=?", (key,))
        return rows[0] if rows else None

    def supersede_pending_buys(self, symbol: str, session_date: str) -> int:
        with self.store.transaction() as conn:
            return conn.execute(
                """UPDATE research_pending_buys SET status='handoff_superseded'
                   WHERE symbol=? AND session_date=? AND status='waiting'""",
                (symbol, session_date),
            ).rowcount

    def protects_scheduled_buy(self, symbol: str, session_date: str) -> bool:
        return bool(self.store.query(
            """SELECT 1 FROM research_pending_buys p JOIN current_thesis t
               ON t.symbol=p.symbol AND t.thesis_id=p.thesis_id
               WHERE p.symbol=? AND p.session_date=? AND
               (p.status='waiting' OR (p.status='handoff_promoted' AND EXISTS (
                   SELECT 1 FROM order_intents i WHERE i.intent_id=p.intent_id AND i.status='queued'
               ))) LIMIT 1""",
            (symbol, session_date),
        ))

    def has_waiting_owner_buy(self, symbol: str, session_date: str, now: datetime,
                              *, generation: str | None = None) -> bool:
        # Live reviews protect the active handoff; stock-first ordering also
        # waits for any matching staged attempt until the handoff resolves it.
        return bool(self.store.query(
            """SELECT 1 FROM research_pending_buys p LEFT JOIN current_thesis t
               ON t.symbol=p.symbol AND t.thesis_id=p.thesis_id
               WHERE p.symbol=? AND p.session_date=? AND p.status='waiting' AND p.expires_at_s>?
               AND json_extract(p.details_json, '$.intent.meta.owner_directive_added') IS NOT NULL
               AND ((? IS NULL AND t.thesis_id IS NOT NULL)
                    OR json_extract(p.details_json, '$.intent.meta.owner_directive_added')=?) LIMIT 1""",
            (symbol, session_date, int(now.timestamp()), generation, generation),
        ))

    def has_unqueued_owner_buy(self, symbol: str, session_date: str, generation: str, now: datetime) -> bool:
        return bool(self.store.query(
            """SELECT 1 FROM research_work w
               WHERE w.symbol=? AND w.status='proposed'
               AND json_extract(w.details_json, '$.intent.side')='buy'
               AND json_extract(w.details_json, '$.intent.session_date')=?
               AND json_extract(w.details_json, '$.intent.meta.owner_directive_added')=?
               AND julianday(json_extract(w.details_json, '$.intent.expires_at'))>julianday(?)
               AND NOT EXISTS (SELECT 1 FROM order_intents i WHERE i.dedupe_key=w.work_key)
               LIMIT 1""",
            (symbol, session_date, generation, now.isoformat()),
        ))

    def finish_pending_buy(self, key: str, status: str, *, intent_id: str | None = None,
                           retry_at: datetime | None = None, hold_reason: str | None = None) -> bool:
        with self.store.transaction() as conn:
            return bool(conn.execute(
                """UPDATE research_pending_buys SET status=?,intent_id=?,due_at_s=COALESCE(?,due_at_s),
                   details_json=CASE WHEN ? IS NULL THEN details_json ELSE json_set(details_json,'$.last_hold',?) END
                   WHERE work_key=? AND status='waiting'""",
                (status, intent_id, int(retry_at.timestamp()) if retry_at is not None else None,
                 hold_reason, hold_reason, key),
            ).rowcount)

    def record_option_idea(self, story_id: str, idea, expires_at: datetime) -> None:
        with self.store.transaction() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO research_option_ideas(story_id,expires_at_s,payload_json) VALUES (?,?,?)""",
                (story_id, int(expires_at.timestamp()), json.dumps(asdict(idea), default=str)),
            )

    def pending_option_ideas(self, now: datetime) -> list[dict]:
        return [json.loads(row[0]) for row in self.store.query(
            """SELECT payload_json FROM research_option_ideas
            WHERE handled=0 AND expires_at_s>? ORDER BY rowid LIMIT 20""",
            (int(now.timestamp()),),
        )]

    def has_pending_option_idea(self, story_id: str, thesis_id: str, now: datetime) -> bool:
        return bool(self.store.query(
            """SELECT 1 FROM research_option_ideas WHERE story_id=? AND handled=0 AND expires_at_s>?
               AND json_extract(payload_json, '$.thesis_id')=?""",
            (story_id, int(now.timestamp()), thesis_id),
        ))

    def acknowledge_options(self, story_ids: tuple[str, ...]) -> None:
        with self.store.transaction() as conn:
            conn.executemany("UPDATE research_option_ideas SET handled=1 WHERE story_id=?",
                             ((story_id,) for story_id in story_ids))
