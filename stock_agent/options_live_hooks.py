"""Real-money (IBKR epoch) hooks for the options desk, duck-typed so the Alpaca path is unchanged.

Owned by state_ledger_engineer; options_engineer reviews.  Lead rulings: positions the
bot did not create are watch-only (never adopted, closed, rolled or repaired); real
commissions from the commission report replace the modelled fee; a fill correction
re-proves the order, re-records its fees and re-scores (brakes read the re-scored rows).

Every function returns a neutral value when the book store has no core store, when the
ledger lacks the method, or when the epoch is the implicit Alpaca book.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from stock_agent import broker_epoch


def core_store(book_store: Any) -> Any | None:
    """The shared StateStore behind KvOptionsStore / LedgerBookStore."""
    core = getattr(book_store, "store", None)
    return core if core is not None and hasattr(core, "query") and hasattr(core, "kv_get") else None


def real_money(book_store: Any) -> bool:
    core = core_store(book_store)
    if core is None:
        return False
    try:
        return broker_epoch.watch_only_foreign(core)
    except Exception:
        return False


def _open_meta(core: Any) -> dict[str, dict]:
    rows = core.query("SELECT symbol, notes_json FROM positions_meta WHERE closed_at IS NULL")
    out: dict[str, dict] = {}
    for r in rows:
        try:
            out[str(r[0])] = json.loads(r[1] or "{}")
        except (TypeError, ValueError):
            out[str(r[0])] = {"watch_only": True, "watch_reason": "unreadable notes"}
    return out


def watch_only_contracts(book_store: Any) -> frozenset[str]:
    """Symbols the core reconcile marked watch-only (empty on the Alpaca book)."""
    if not real_money(book_store):
        return frozenset()
    core = core_store(book_store)
    try:
        return frozenset(s for s, n in _open_meta(core).items() if n.get("watch_only"))
    except Exception:
        return frozenset()


def split_adoptable(book_store: Any, symbols: Iterable[str]) -> tuple[set[str], set[str]]:
    """(adoptable, held back).  On a real-money epoch a broker leg is adopted only after the
    core reconcile has seen it and not marked it watch-only; anything unseen (or an
    unreadable book) is held back for the next round, never adopted blind."""
    syms = set(symbols)
    if not real_money(book_store):
        return syms, set()
    try:
        meta = _open_meta(core_store(book_store))
    except Exception:
        return set(), syms
    ok = {s for s in syms if s in meta and not meta[s].get("watch_only")}
    return ok, syms - ok


def record_fees(book_store: Any, cid: str, fills: Sequence[Mapping[str, Any]],
                fx_to_usd: Mapping[str, float] | None = None) -> dict[str, Any] | None:
    """OptionsLedger.record_fees when the ledger and an IBKR-shaped fill (commission field)
    are present; None otherwise (Alpaca: modelled fee unchanged)."""
    ledger = getattr(book_store, "ledger", None)
    fn = getattr(ledger, "record_fees", None)
    if fn is None or not real_money(book_store):
        return None
    try:
        return fn(cid, list(fills), fx_to_usd=fx_to_usd)
    except Exception as e:          # unknown order in the tables etc.: never breaks the proof
        return {"status": "error", "error_class": type(e).__name__}


def new_corrections(book_store: Any, seen: Sequence[str]) -> list[dict]:
    """Fill corrections reconcile applied that the desk has not handled yet."""
    core = core_store(book_store)
    if core is None:
        return []
    try:
        from stock_agent.reconcile import fill_corrections
        rows = fill_corrections(core)
    except Exception:
        return []
    done = set(seen)
    return [r for r in rows if str(r.get("activity_id")) not in done]


def collapse_for_reproof(leg_fills: list[dict], cid: str) -> list[dict]:
    """Turn a cid's activity-proved slices back into one ``order_record`` record per
    contract (signed total, quantity-weighted price) so ``_prove_leg_fills`` re-proves it."""
    keep = [f for f in leg_fills if f.get("cid") != cid]
    groups: dict[str, list[dict]] = {}
    for f in leg_fills:
        if f.get("cid") == cid:
            groups.setdefault(str(f.get("contract")), []).append(f)
    for sym, fs in groups.items():
        q = sum(int(f["qty"]) for f in fs)
        w = sum(abs(int(f["qty"])) for f in fs)
        px = (sum(abs(int(f["qty"])) * float(f["price"]) for f in fs) / w) if w else float(fs[-1]["price"])
        ats = [f.get("at") for f in fs if f.get("at")]
        keep.append({"cid": cid, "purpose": fs[0].get("purpose"), "contract": sym, "qty": q, "price": px,
                     "at": max(ats) if ats else None, "proof": "order_record", "slice_id": "order"})
    return keep
