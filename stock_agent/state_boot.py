"""Open the journal, state store and ledger in one call (startup wiring).

Usage (scheduler startup)::

    self.ledger = build_ledger(config.DATA_DIR, broker=self.broker, alert=self.alerts.alert)
    # ... other areas register migrations on self.ledger.store here ...
    boot = prepare_ledger(self.ledger, config.DATA_DIR)
    boot.ledger.mark_submitting_ambiguous()
    await boot.ledger.refresh("startup", rebuild=boot.needs_rebuild)

Defaults work with no owner action: a missing ``state.db`` next to a legacy
``portfolio.json`` is migrated automatically (``migrate_v0``); an unreadable
``state.db`` is quarantined and the ledger starts blocked until the first clean
rebuild from the broker clears the block (B1).
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import broker_epoch
from .journal import Journal
from .ledger import Ledger
from .migrate_v0 import MigrationReport, has_legacy_state, migrate_v0
from .state_store import StateStore, StoreHealth


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


@dataclass
class Boot:
    ledger: Ledger
    health: StoreHealth
    migration: MigrationReport | None
    # broker-epoch refusal at boot (wrong BROKER for this book, or Alpaca history under
    # another broker).  The scheduler must refuse to start recovery/submits while set.
    epoch_block: str | None = None

    @property
    def needs_rebuild(self) -> bool:
        """True when the first refresh must rebuild from the broker (new or quarantined store)."""
        return bool(self.health.created or self.health.quarantined or self.ledger.trading_block())


def build_ledger(data_dir: Path, *, broker: Any = None, alert: Callable[..., Any] | None = None,
                 clock: Callable | None = None) -> Ledger:
    """Construct journal, store and ledger WITHOUT opening the store, so other
    areas can ``ledger.store.register_migration(...)`` first. Then call
    ``prepare_ledger``."""
    data_dir = Path(data_dir)
    journal = Journal(Path(os.getenv("JOURNAL_DIR") or data_dir / "journal"),
                      max_mb=_env_int("JOURNAL_MAX_MB", 500), clock=clock)
    store = StateStore(Path(os.getenv("STATE_DB_PATH") or data_dir / "state.db"), journal,
                       backup_keep=_env_int("STATE_BACKUP_KEEP", 14), clock=clock)
    return Ledger(store, journal, broker=broker, max_age_s=_env_int("RECONCILE_MAX_AGE_SEC", 120),
                  clock=clock, alert=alert)


def prepare_ledger(ledger: Ledger, data_dir: Path, *, options_importer: Any = None,
                   broker_name: str | None = None) -> Boot:
    """Open the injected ledger's store (runs every registered migration) and
    import legacy v0 JSON state if the store is new. Does not call the broker.

    ``broker_name`` is the configured broker from the loaded settings (``.env`` values
    are not in ``os.environ``); without it the process environment is read."""
    broker = (broker_name or broker_epoch.configured_broker()).strip().lower()
    if broker != broker_epoch.DEFAULT_BROKER:
        # checked BEFORE opening: a stray override must not create or stamp a database
        # outside the epoch's DATA_DIR. The store stays closed; the scheduler refuses.
        bad = _epoch_paths_problem(ledger, Path(data_dir))
        if bad:
            return Boot(ledger=ledger, health=StoreHealth(ok=False, trading_block=bad, notes=[bad]),
                        migration=None, epoch_block=bad)
    health = ledger.store.open()
    migration = None
    # legacy v0 JSON is Alpaca-era state: it is never imported into another broker's epoch
    if health.created and not health.quarantined and has_legacy_state(Path(data_dir)) \
            and broker == broker_epoch.DEFAULT_BROKER:
        migration = migrate_v0(Path(data_dir), ledger.store, options_importer=options_importer)
        health.migrated_v0 = migration.ran
        health.notes.append(migration.summary())
    reason = broker_epoch.boot_check(ledger.store, ledger.store.now(), broker=broker)
    if reason:
        ledger.store.block_for_session(reason)
        health.trading_block = ledger.store.trading_block()
        health.ok = False
        health.notes.append(reason)
    return Boot(ledger=ledger, health=health, migration=migration, epoch_block=reason)


def _epoch_paths_problem(ledger: Ledger, data_dir: Path) -> str | None:
    """A broker epoch is one DATA_DIR: its state.db and journal must live inside it, so a
    global STATE_DB_PATH/JOURNAL_DIR override can never point one epoch at another's files."""
    root = data_dir.resolve()
    db = Path(ledger.store.path).resolve()
    jdir = Path(getattr(ledger.journal, "directory", root / "journal")).resolve()
    bad = [name for name, p in (("STATE_DB_PATH", db), ("JOURNAL_DIR", jdir)) if root not in (p, *p.parents)]
    if bad:
        return f"{' and '.join(bad)} point outside DATA_DIR; a broker epoch keeps its state in its own DATA_DIR"
    return None


def open_ledger(data_dir: Path, *, broker: Any = None, alert: Callable[..., Any] | None = None,
                options_importer: Any = None, clock: Callable | None = None,
                broker_name: str | None = None) -> Boot:
    """build_ledger + prepare_ledger, for standalone tools."""
    return prepare_ledger(build_ledger(data_dir, broker=broker, alert=alert, clock=clock), data_dir,
                          options_importer=options_importer, broker_name=broker_name)
