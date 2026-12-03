# IBKR operator actions

This file is a short reference for the audited operator actions of the IBKR adapter. The full cut-over and restore runbook is private and kept outside this repository. This file contains no account details or credentials.

Every action takes an operator name (`by=`) and is written to the audit log (`entry_fence_log` or the warning log). Nothing below is released by time alone.

## Stage actions: `entry_stage_action(by=..., ...)`

| Action | What it does | Preconditions |
| --- | --- | --- |
| `set_stage=1` | Changes the durable entry stage. The stage actually used is min(configuration, database, hard cap). | This release is stage 1 only: the hard cap is 1, so `set_stage=2` and `set_stage=3` are refused by the adapter, the store and the operator runner, and a database that already says 2 (for example a restored one) is used as stage 1. Lowering to 1 needs a fresh read showing no option position, no working or unresolved option order, no working stock BUY and no unresolved entry intent. |
| `approve_probe={...}` / `revoke_probe=True` | Arms or revokes the stage 1 probe ticket. | The ticket is valid only from 5 minutes after the open to 5 minutes before the close. A stage change revokes an unused ticket. Nothing is sent until `resubmit_off=True` is declared for this ticket (next row). The bot's ExecutionEngine sends the probe through its ordinary order lifecycle (ref `sa-probe-` + 12 hex, owned by a ledger intent): BUY 1 LMT DAY, regular hours only, at the ask of the live Alpaca book on exactly the configured feed (`ALPACA_DATA_FEED`, `sip` or `iex`; the book's own timestamp, 60 s or newer; any other feed, delayed data or a fallback provider vetoes it), rounded up to a valid tick, only if that is at or below the ticket limit and the price plus fee reserve is at or below the ticket's max_cost and $37.50. Otherwise nothing is sent and the ticket stays. Pause markers block it. No other stage 1 opening is sent. If the deadline or the quote age passes after the ticket is consumed but before the send, nothing is sent, the ticket stays spent, a critical alert is raised, and the entry intent must be cleared with `clear_intents` after checking IBKR. An unknown send outcome stays unresolved (never resent) and pages. On a fill the GTC stop is placed at once; if exactly one own GTC stop covering the shares cannot be verified, a critical alert is raised and new trades pause. |
| `resubmit_off=True` (runner: `declare-resubmit-off`) | The operator's audited declaration that order resubmission is OFF in the Gateway, checked by the operator in the Gateway settings. | Its own action, for the current approved, unused ticket only. It is bound to that ticket's revision: a re-approval, a revoke, a stage change or a rollback clear voids it. The probe's consume checks it in the same transaction. |
| `reset_cumulative=True` | Resets the cumulative dollar budget. Today's dollars are kept. | It is a separate step after `clear_rollback`. |
| `clear_rollback=True` | Clears the rollback lock set when the orders DB no longer matches its `.hw` sidecar sequence marker. While that lock is set, no orders are sent, exits included. | Under the write lock: zero working orders on the account from all clients (an Inactive order counts as working), and successful reads of completed orders, today's executions and positions. If the sidecar was readable, the higher dollars and the probe-used flag are kept. If the sidecar is missing or unreadable, the budget counts as exhausted: cumulative and today's day cap are used, the probe is spent and the ticket is revoked. Lost sends are quarantined. The stage drops to 1. |
| `clean_boundary={"resubmit_off": true, "no_queued_orders": true, "session_reconciled": true}` | An audited declaration that releases quarantined lost sends. | Exactly those three keys, all true, and no other action in the same call (combining it with `clear_rollback` is refused before anything changes). Under the write lock the same account scan as `clear_rollback` runs; a scan torn by a broker event in the middle is refused. |

## Sell resolution: `resolve_sell(client_order_id, by=...)`

This action releases an own SELL that is blocked (for example an Inactive one). It succeeds only when the broker gives proof: a raw terminal status, or a completed-orders row whose cumulative reconciles with the executions. It never succeeds on the operator's word alone. Cancel the order at the broker first.

The bot releases an own SELL reservation automatically only in the clean case. All of these must hold:

- One exact terminal record, attributed by both orderId and permId, with identical repeats allowed.
- No conflicting or late fill count.
- A strict fresh execution read.
- Positions agreeing both ways (IBKR's position equals own plus foreign journal).
- A healthy sell-evidence store.
- No rollback.

In every other case the SELL stays held. New trades pause, and one critical alert says whether a working GTC stop at IBKR covers the shares held, or says UNCOVERED EXPOSURE. Examples include a completed-orders row without an orderId (possible after a restart; not yet verified on the real Gateway), a fill-count conflict, a failed or pending evidence write (the `<db>.latch-wal` folder next to the orders DB) and a rolled-back DB.

`resolve_sell` only re-runs the same clean proof, so it helps after a transient mismatch. It never clears a conflict. A lost-send (quarantined) SELL is released only by the audited `clean_boundary` action. It runs on its own, after any rollback is cleared. It needs the declaration `resubmit_off`, `no_queued_orders` and `session_reconciled`, all true. It also needs fresh reads: zero working orders on the account (all clients), a completed-orders answer, executions journaled strictly and a positions read, with no change during the reads. Every other held SELL needs owner escalation; the bot has no other release route. Restarting does not make any of these safe.

## Intent clear: `clear_intents(by=..., client_order_id=...)`

This action clears an unresolved write-ahead entry (BUY) intent after checking at the broker. It never clears a SELL reservation: naming a SELL ref is refused, and a bulk clear leaves SELL reservations in place. A SELL is released only by `resolve_sell` with broker proof (or, for a quarantined lost send, a clean boundary).

The orders store also refuses, atomically, a second send of an already recorded ref and a second unresolved SELL of the same contract.

## Write interlock and entry freezes (risk (b)/(c))

The file `<db>.write-interlock`, next to the orders DB and its sidecar, is set to `running` at connect, before the process may send any order. Only a clean close of a process that had no failed sell-evidence write sets it back to `clean`. A failed sell-evidence (`.latch-wal`) write sets it to `fault`. If even that write fails, the file still says `running`, so the next start holds as well. At every start, a file that is `running`, `fault`, unreadable, or missing while the orders DB already has a sidecar holds every new order, stop and replace. Own exact cancels still go, and resting stops at IBKR stay. The hold raises a critical alert on every start. A restart never clears it.

Engine entry freezes, for example a filled probe whose stop was not proven, are saved in `<db>.entry-freeze` and reloaded at every start.

Each is cleared only by an offline runner verb, after a staffed reconciliation with IBKR:

- `python -m stock_agent.ibkr_operator --by NAME clear-write-interlock --dress-output FILE --proof "TEXT"`
- `python -m stock_agent.ibkr_operator --by NAME clear-entry-freeze --proof "TEXT"`

`FILE` is the full saved output of today's read-only dress rehearsal (`scripts/ibkr_dress_rehearsal.py`, run against this data dir with the bot stopped). The clear refuses unless its last line is `RESULT PASS`, its `started` time is on the same New York day and at most 12 hours old, and its connect and reconcile lines show one generation. For the `bootstrap_unproven` state it also needs zero open orders (all clients), zero positions and zero executions today. The file's sha256, its time, the generation and the counts are recorded in the interlock file and the alert. The proof text must be at least 20 characters. It is kept in the interlock file (with `by`, the time, and the prior state and reason) and in the audited alert. `status` reports both under `write_interlock`.

Clean and held stops:
- Clean: a graceful stop (SIGTERM from `systemctl stop` or `systemctl restart`, or a deploy restart) when no sell-evidence write failed. The client writes `clean` before it closes the socket, so the scheduler's 1-second close bound cannot turn a routine stop into a hold.
- Held: SIGKILL, OOM, power loss, a crash, a second process started while one runs, or any failed sell-evidence write.

The clear verbs are offline. They take the bot's `agent.lock`, so they refuse while the service is up, and they never connect. The bot itself never writes `clean` after a held start; only the verb does. Before running a clear, the operator checks at IBKR (Client Portal or TWS):
- every open order on the account from all clients;
- today's executions against the bot's fill journal;
- the positions;
- for a sell-evidence fault, the final fill count of the affected SELL.

The proof text says what was checked.

One start sequence for every epoch, bot stopped:
1. `init-orders-db` (a new empty data dir only; refused if the orders DB, its sidecar, `.latch-wal`, `.write-interlock`, `.entry-freeze` or the fill journal exists; offline, takes `agent.lock`, never connects, one audited alert). It writes the interlock as held, `bootstrap_unproven`, because an empty directory is not evidence that the account has no history. An existing epoch skips this step; its first start after this release holds anyway (sidecar but no interlock file).
2. `approve-probe`, then `declare-resubmit-off`. These are offline state changes and work while the interlock is held. The probe itself (`prepare_probe`) refuses while held.
3. `status`.
4. The dress rehearsal (read-only: all-client open orders, executions and positions through the production adapter). Save its full output.
5. `clear-write-interlock --dress-output FILE --proof "..."`. For an existing epoch, also do the Client Portal checks above.
6. `status` shows `clean`.
7. Start.

`clear-entry-freeze` is recovery only: a fresh init has no freeze file. The runner refuses to start without the orders DB, so a production start always goes through this sequence. The client library alone still treats a dir with no sidecar and no interlock file as clean (the test fixtures rely on it).

Stage 2 item: a crash with no failed write also holds new protective stops until an operator clears the interlock. This is acceptable at Stage 1, with one share whose GTC stop already rests at IBKR. With real positions, an unstaffed overnight crash would leave new stops blocked; this needs a design before Stage 2.

## Restore rules (summary)

- Restore state files only with the bot stopped, the market closed and zero working orders.
- Never restore the orders DB together with its sidecar, or the whole data directory (orders DB, sidecar and fill journal). The bot cannot detect a matching older set.
- An empty data directory with no sidecar looks like a fresh install. Never start the IBKR bot on an empty data directory after the first live use without the private restore procedure.
- At startup the bot write-probes the orders DB, the fill journal and the sidecar. If any of them cannot be written, the bot does not start and raises a critical alert.
