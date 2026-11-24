"""OptionsManager's book store when ``OPTIONS_DESK_LEDGER`` is on (slice D wiring).

``LedgerBookStore`` has ``KvOptionsStore``'s ``load()``/``save()`` interface, so
the manager and the desk engine are unchanged: every path that changes a
structure ends in ``OptionsManager._save()``, and here one ``save`` is one
SQLite transaction that writes

1. the manager's full-fidelity book, ``kv['options.desk.book.v2']``;
2. the nine ``opt_*`` tables (``OptionsLedger.sync_book``: rows, orders, events);
3. the 691e98a-shaped mirror ``kv['options.book.v1']`` plus its sha256 (R8).

If any step fails nothing is written.  With the flag off ``build_options_store``
returns the plain ``KvOptionsStore`` and registers nothing.

Boot gate: when the mirror was written by something other than the desk (a
rollback ran the old code, or this is the first switch-on over an old book),
``load()`` takes the state-carrying fields from the mirror, keeps the desk-only
fields from v2, and sets ``meta['rebuild']`` so ``open_blocker()`` refuses new
opens until the next broker reconcile.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import asdict
from typing import Any

from stock_agent.options_book import (
    Cooldown, KvOptionsStore, OptionsStateError, OptionsStoreUnavailable, Structure, _decode, _encode,
)
from stock_agent.options_ledger import FLAG, MIRROR_KEY, OptionsLedger
from stock_agent.options_settings import resolve_flag

logger = logging.getLogger(__name__)

FULL_KEY = "options.desk.book.v2"
# what 691e98a may change on a structure; everything else comes from the desk's own copy
_OLD_CODE_FIELDS = ("state", "qty", "legs", "source", "open_client_id", "open_order_id", "close_client_id",
                    "close_order_id", "close_attempts", "exit_reason", "exit_credit", "realized_pnl", "partial_pnl",
                    "partial_qty", "closed_at", "max_loss", "notes", "opened_at", "entry_debit")


class LedgerBookStore:
    KEY = MIRROR_KEY

    def __init__(self, store: Any, ledger: OptionsLedger):
        self.store = store
        self.ledger = ledger
        self.key = MIRROR_KEY
        self.boot_foreign: dict[str, list[str]] | None = None

    # ----------------------------------------------------------------- load
    def load(self) -> tuple[list[Structure], dict[str, Cooldown], dict[str, Any]]:
        try:
            full = self.store.kv_get(FULL_KEY, None)
            mirror = self.store.kv_get(MIRROR_KEY, None)
            # no desk copy yet but an old book exists: first switch-on, treat like a rollback
            foreign = self.ledger.foreign_mirror() or (full is None and bool((mirror or {}).get("structures")))
        except Exception as e:
            raise OptionsStoreUnavailable(f"options store unavailable ({e})") from e
        try:
            if not foreign:
                return _decode(full) if full else ([], {}, {})
            raw = self._merge(full, mirror)
            structs, cds, meta = _decode(raw)
        except (TypeError, ValueError, KeyError) as e:
            raise OptionsStateError(f"options book malformed ({e})") from e
        self.boot_foreign = self.ledger.foreign_changes()
        meta["rebuild"] = True  # cleared by the next reconcile; opens blocked until then
        meta["ledger_foreign_mirror"] = self.boot_foreign
        logger.warning("options book written outside the desk (rollback or first switch-on): %s", self.boot_foreign)
        return structs, cds, meta

    @staticmethod
    def _merge(full: Mapping[str, Any] | None, mirror: Mapping[str, Any] | None) -> dict[str, Any]:
        """The old code's view of each structure wins for the fields it can change."""
        if not full:
            return dict(mirror or {})
        if not mirror:
            return dict(full)
        mine = {d["id"]: d for d in full.get("structures", [])}
        out = []
        for d in mirror.get("structures", []):
            base = dict(mine.pop(d.get("id"), {}) or {})
            if base:
                base.update({k: d[k] for k in _OLD_CODE_FIELDS if k in d})
                out.append(base)
            else:
                out.append(dict(d))
        for d in mine.values():  # the old code dropped it: no evidence either way
            if d.get("state") not in ("closed", "void"):
                d = {**d, "state": "unknown"}
            out.append(d)
        return {"schema": mirror.get("schema", 1), "structures": out,
                "cooldowns": mirror.get("cooldowns", full.get("cooldowns", {})),
                "meta": {**full.get("meta", {}), **mirror.get("meta", {})}}

    # ----------------------------------------------------------------- save
    def save(self, structures: Iterable[Structure], cooldowns: Mapping[str, Cooldown], meta: Mapping[str, Any]) -> None:
        structures = list(structures)
        blob = _encode(structures, cooldowns, meta)
        with self.store.transaction() as c:
            self.store.kv_set(FULL_KEY, blob)
            self.ledger.sync_book(c, [asdict(s) for s in structures])
            self.ledger._write_mirror(c, cooldowns=blob["cooldowns"], meta=blob["meta"])


def build_options_store(store: Any, config: Any = None, environ: Mapping[str, str] | None = None, *,
                        clock: Any = None) -> tuple[Any, OptionsLedger | None]:
    """(book store, ledger or None).  Call before ``store.open()``: with the flag
    on this registers the ``options`` v1 migration; with it off it does nothing
    beyond what 691e98a did."""
    if not resolve_flag(FLAG, config, environ):
        return KvOptionsStore(store), None
    ledger = OptionsLedger(store, clock)
    return LedgerBookStore(store, ledger), ledger


def boot_options_ledger(ledger: OptionsLedger | None) -> list[str]:
    """After ``store.open()`` and before ``OptionsManager.load_state()``: on the
    first switch-on copy the old book's live structures into the tables."""
    if ledger is None:
        return []
    if ledger.store.kv_get(FULL_KEY, None) is not None:
        return []
    return ledger.import_book()
