# IBKR operator actions

This file is a short reference for the audited operator actions of the IBKR adapter. The full cut-over and restore runbook is private and kept outside this repository. This file contains no account details or credentials.

Every action takes an operator name (`by=`) and is written to the audit log (`entry_fence_log` or the warning log). Nothing below is released by time alone.

## Stage actions: `entry_stage_action(by=..., ...)`

| Action | What it does | Preconditions |
| --- | --- | --- |
| `set_stage=1` or `set_stage=2` | Changes the durable entry stage. The stage actually used is min(configuration, database, hard cap). | Stage 2 or below (the hard cap is 2; stage 3 is refused). A fresh read showing no option position, no working or unresolved option order, no working stock BUY and no unresolved entry intent. After a `clear_rollback`, a `reset_cumulative` is required before stage 2. |
| `approve_probe={...}` / `revoke_probe=True` | Arms or revokes the stage 1 probe ticket. | The ticket is valid only from 5 minutes after the open to 5 minutes before the close. A stage change revokes an unused ticket. |
| `reset_cumulative=True` | Resets the cumulative dollar budget. Today's dollars are kept. | It is a separate step after `clear_rollback`. |
| `clear_rollback=True` | Clears the rollback lock set when the orders DB no longer matches its `.hw` sidecar sequence marker. While that lock is set, no orders are sent, exits included. | Under the write lock: zero working orders on the account from all clients (an Inactive order counts as working), and successful reads of completed orders, today's executions and positions. If the sidecar was readable, the higher dollars and the probe-used flag are kept. If the sidecar is missing or unreadable, the budget counts as exhausted: cumulative and today's day cap are used, the probe is spent and the ticket is revoked. Lost sends are quarantined. The stage drops to 1. |
| `clean_boundary={"resubmit_off": true, "no_queued_orders": true, "session_reconciled": true}` | An audited declaration that releases quarantined lost sends. | Exactly those three keys, all true, and no other action in the same call (combining it with `clear_rollback` is refused before anything changes). Under the write lock the same account scan as `clear_rollback` runs; a scan torn by a broker event in the middle is refused. |

## Sell resolution: `resolve_sell(client_order_id, by=...)`

This action releases an own SELL that is blocked (for example an Inactive one). It succeeds only when the broker gives proof: a raw terminal status, or a completed-orders row whose cumulative reconciles with the executions. It never succeeds on the operator's word alone. Cancel the order at the broker first.

`resolve_sell` cannot clear a fill-count conflict. Once IBKR has reported different cumulative fills for the same SELL (for example 29 filled, then 0 filled), that contract stays blocked for new SELLs and nothing in this release unblocks it. This also applies when the conflicting report arrives after the reservation was released: the contract is blocked again. The bot also holds every automatic SELL release in three more cases: the fill-count record could not be saved, a saved record is still waiting in the write-ahead folder next to the orders DB (`<db>.latch-wal`), or the orders DB is rolled back. Restarting does not make any of these safe. Check the order and the position at IBKR and escalate to the owner.

## Intent clear: `clear_intents(by=..., client_order_id=...)`

This action clears an unresolved write-ahead entry (BUY) intent after checking at the broker. It never clears a SELL reservation: naming a SELL ref is refused, and a bulk clear leaves SELL reservations in place. A SELL is released only by `resolve_sell` with broker proof (or, for a quarantined lost send, a clean boundary).

The orders store also refuses, atomically, a second send of an already recorded ref and a second unresolved SELL of the same contract.

## Restore rules (summary)

- Restore state files only with the bot stopped, the market closed and zero working orders.
- Never restore the orders DB together with its sidecar, or the whole data directory (orders DB, sidecar and fill journal). The bot cannot detect a matching older set.
- An empty data directory with no sidecar looks like a fresh install. Never start the IBKR bot on an empty data directory after the first live use without the private restore procedure.
- At startup the bot write-probes the orders DB, the fill journal and the sidecar. If any of them cannot be written, the bot does not start and raises a critical alert.
