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

The file `<db>.write-interlock`, next to the orders DB and its sidecar, holds one versioned record (`v` 2, a state, a tz-aware time and a random nonce). Clean exists only as an explicitly written record: a missing, unreadable, unknown or incomplete record is HELD, never clean. At connect, before the process may send any order, a `clean` record is replaced by this process's own `running` record. While running, the order boundary and every automatic or resolve SELL release re-read the file right before they act and require that same `running` record; any change holds. A failed sell-evidence (`.latch-wal`) write sets `fault`. If even that write fails, the file still says `running`, so the next start holds as well. Only a clean close of a process that still owns its `running` record writes `clean`.

Any other record at connect holds every new order, stop and replace, with a critical alert on every start. Own exact cancels and evidence recording still go, and resting stops at IBKR stay. A restart never clears a hold. A missing or corrupt record is first replaced by an explicit `held_unproven` record (the old bytes are kept beside it as `.prior-<nonce>`).

Engine entry freezes, for example a filled probe whose stop was not proven, are saved in `<db>.entry-freeze` and reloaded at every start.

No tool clears `fault`, `running`, `held_unproven` or an entry freeze in this release. `clear-entry-freeze` refuses, and there is no `clear-write-interlock` verb. A crash, a missing record or a sell-evidence fault is a staffed broker action: the operator acts at IBKR directly (Client Portal or TWS) and the bot's writes stay held. Both files are written through one secure writer (unique 0600 `O_EXCL|O_NOFOLLOW` temp file, fsync, atomic rename); names and proof text are redacted and capped first. `status` reports the state under `write_interlock`.

Clean and held stops:
- Clean: a graceful stop (SIGTERM from `systemctl stop` or `systemctl restart`, or a deploy restart) when no sell-evidence write failed. The client writes `clean` before it closes the socket, so the scheduler's 1-second close bound cannot turn a routine stop into a hold.
- Held: SIGKILL, OOM, power loss, a crash, a second process started while one runs, or any failed sell-evidence write.

### Bootstrap of a new empty epoch (the only clear)

The bootstrap clear proves that the account is empty and that the proof is fresh. It does not prove Gateway continuity, and it is never used for `fault`, `running` or `held_unproven`. Evidence and clearance happen in one process on one connection. Sequence, bot stopped:

1. `python -m stock_agent.ibkr_operator --by NAME init-orders-db` on a new empty data dir. It is refused if the orders DB, its sidecar, `.latch-wal`, `.write-interlock`, `.entry-freeze` or the fill journal exists. It is offline, takes `agent.lock`, never connects, and sends one audited alert. It writes `bootstrap_unproven` (held) with a new epoch id and `init_complete: false` before it creates the DB, writes the same epoch id into the DB, and only then marks the record `init_complete: true` (compare-and-swap). A crash anywhere in between leaves an incomplete epoch that nothing can clear.
2. Gateway A, health mode file `read_only`: `scripts/ibkr_dress_rehearsal.py --data-dir DIR --clear-bootstrap --by NAME --proof "TEXT"`. The dress sends no socket order call. It requires a complete, never-admitted epoch, read from the original files on disk before the proof and again at the write: only the epoch identity row, operator fence rows and an empty hold book. Any id map, send, intent (even a closed one), reservation, latch, quarantine, foreign activity, option state, fill, high-water send, pending sell evidence or deleted row refuses. On one connection generation it reads positions, all-client open orders, executions, then open orders and positions again. It requires zero everywhere, and nothing may move from the first read to the write: no order, status, execution, commission, position or portfolio event, the same inventory epochs, at most 60 s on the monotonic clock. Then it CAS-writes `cleared_bootstrap` (expected prior `bootstrap_unproven` + nonce), bound to the build and producer hashes, the canonical data dir, the account fingerprint and the endpoint, with `cleared_at` and a 45-minute non-renewable expiry.
3. Bot start 1 (Gateway A, entries paused): the bot re-checks the binding, the 45 minutes and the never-admitted epoch, then re-reads the same inventories on its own connection under the same coherence rule, and re-checks coherence, expiry and the epoch synchronously at the CAS. Immediately before the CAS it re-reads the health marker: start A requires it exactly `read_only` (a `write_enabled` marker, or one that flips during the proof, holds). Only then does it write its own `running` record (expected prior `cleared_bootstrap`). At the successful TCP connect, before the first API handshake byte (risk RULING B: identity such as managedAccounts is evidence too), it CAS-writes a proof-in-progress mark (`proof_started`, same state, new nonce) from a guarded first send on the SDK socket; if that write fails no API byte is sent, ever, in that process, and the record is durable `held_unproven`. A cancel, close, kill, handshake stall or mismatched account after that mark is durable `held_unproven`; only a typed TCP-dial failure before it (refused / dial timeout) leaves the record byte-identical. A record carrying `proof_started` reads as held, can never go back to `clean` or `cleared_bootstrap`, and every offline operator verb refuses on it. Any failure after the first proof request is durable `held_unproven` plus a page. What it proves: the exact pin and the live account, a coherent flat inventory and an intact epoch, on a read-only Gateway.
4. Graceful stop: `running` → `clean` (own record only), with provenance and expiry kept. `status` shows `clean`.
5. Offline: `approve-probe`, then `declare-resubmit-off`. approve-probe is refused unless the record is `clean`, carries a complete epoch and its provenance has not expired. It binds the ticket (rev, sha256, epoch id) into the record.
6. Planned Gateway restart into write mode (Gateway B).
7. Bot start 2 (Gateway B, entries paused), within the same 45 minutes from step 2: the same full proof as step 3, plus the write-mode guards (health marker write-ready, re-read synchronously immediately before the CAS; `read_only` or any other mode holds), the exact bound ticket unspent and resubmit OFF. Only then is it `running` again. Nothing is armed directly from `clean`.
8. B stays up, paused, until the order window. At the probe send the bot requires the same Gateway B generation and nonce, the bound epoch, only the approved ticket (spent exactly once, by this probe), a CURRENT coherent flat proof no older than 60 s (never the cached inventory), resubmit OFF and every existing gate.

Bot starts and Gateway starts: exactly two bot starts (A on read-only, B on write mode) and two Gateway starts (A, then the planned B), all inside 45 minutes from the clear. A Gateway reconnect or generation change on B before the probe voids the arm: B re-proves in full inside the original 45 minutes, or holds. After the probe, or past 45 minutes, any restart is HELD in this release.

After the probe (risk R1): ANY connection change (socket loss, 1100/1101/1102, a reconnect) holds every new write in that process, own cancels and replaces included, as durable `held_unproven` plus a critical page; the bot stays held for the staffed direct-broker route (no unattended replacement or cancel churn). The strict probe-stop coverage is void at once: `verify_probe_stop` refuses while the connection is down or not reconciled, and the durable proof is bound to the connection epoch (process + generation), so it never short-circuits a re-check. On every new ready generation, in and out of RTH and whether or not the broker is writable, the scheduler runs a READ-ONLY strict stop monitor (`StockAgentScheduler._monitor_probe_stops` → `ExecutionEngine.recheck_probe_stops`); a missing, unverifiable or changed stop freezes entries and pages critical. It never sends, cancels or replaces.

Event hooks (lead R4): at construction and again at connect, every event the proofs rely on (`openOrderEvent`, `orderStatusEvent`, `execDetailsEvent`, `commissionReportEvent`, `positionEvent`, `updatePortfolioEvent`, and the session's `errorEvent` / `disconnectedEvent`) must be present on the IB object with the bot's handler attached. Any gap = no arm, durable `held_unproven`, critical page.

Option previews (lead R2): Friday ships Stage 1 only. While the release cap is below stage 2 the what-if preview and the option permission preview make no socket call at all (no `whatIfOrderAsync`, no contract build); `what_if` is refused and the permission stays pending.

Transport-only failure (T3): only when a start from a valid `cleared_bootstrap` or `clean`-with-provenance record fails to connect before any proof request was sent (no live socket, no account identified, valid settings, inside the 45 minutes) AND the connect itself raised a typed transport failure (`ConnectionRefusedError`, `TimeoutError`, or `OSError` ECONNREFUSED / ETIMEDOUT / EHOSTUNREACH / ENETUNREACH) is the record left unchanged, with a warning page. Any other exception (ValueError, SDK, parse, identity, EPERM) or a connect that returned without a live socket is durable `held_unproven`. A retry runs the full proof inside the original window and refreshes nothing. A wrong or unknown account, bad marker or settings, rejected provenance, malformed or partial evidence, or a disconnect or generation change after the proof began is durable `held_unproven` plus a page, with no clean-on-close fallback. Anything that cannot be classified as transport-only holds.

Final socket gate: after the durable save (id map, sell reservation or probe consume) and immediately before `placeOrder`, every submit, probe, replace and option order (and exercise) re-checks this process's own `running` record, the connection generation (the armed generation before the probe) and the write-mode guards. A refusal there keeps the reservation; own exact cancels are exempt.

An existing production epoch with a missing interlock is held and cannot be cleared in this release: Friday needs a new empty epoch through `init-orders-db`.

### After the probe (risk R1, e5d4bce block)

- The possibly-sent flag and the admitted connection generation are set before `placeOrder` with no await in between; a send that raises is durable `held_unproven` plus a page (outcome unknown, ticket stays spent).
- Any generation loss after the probe (socket drop, 1100/1101/1102) makes the record durable `held_unproven` and pages critical from the raw handler itself, with the staffed hand-off: at IBKR directly, read the probe symbol's position, today's fills and ALL open orders; if the one probe share has no working SELL STP GTC, place the privately pre-approved SELL STP GTC instruction ONCE; never duplicate a stop. No reconnect write is queued.
- The scheduler's read-only monitor runs every tick: while IBKR is down every filled probe's stop proof is void (entries frozen) and it pages; when up it re-verifies strictly on each new ready generation, on order/fill/position events, and at most 60 s apart (`time.monotonic`). A closed probe goes quiet only on an exact fresh flat proof (terminal intent, books closed, no listed order of the conId, positions explained).

### After the probe (risk + security, 335cbf1 block)

- The all-writes hold (own cancels, the Inactive-stop cancel, exits and replaces too) survives a restart. A new bot process holds every write when the interlock record says `post_probe`, when the orders DB shows the stage 1 probe consumed or used, when the probe state cannot be read, or when the orders DB does not match its high-water (restored / rolled back). The record becomes durable `held_unproven` with `post_probe`, which is never cleared back to `clean`, `cleared` or `running`. Only a new empty epoch's bootstrap starts over. The probe ticket is consumed in one SQLite `synchronous=FULL` commit before the possibly-sent mark and before the socket call, so a process death anywhere after that commit holds on the next start. A ticket consumed for a send that never went out still holds; it is not refunded.
- A closed probe is flat only on an exact attributed proof: the probe's own BUY executions and the closing own SELL executions (each under an own SELL order of the conId, account and symbol exact, finite, sells equal to buys). Each own SELL order must have a raw terminal status on this connection whose cumulative equals its executions. A `Cancelled` status is accepted as the order's end state, never as evidence of an execution; a `Cancelled`/0 next to a full SELL is a conflict and pages critical. The fresh all-client open orders must list nothing for the symbol, and the newly requested positions must have at most one row for the conId: this account, finite, not negative, equal to the foreign remainder. A missing row counts as flat only when that remainder is exactly 0.
- The monitor takes the event mark BEFORE each proof, so an event during a proof triggers another proof on the next tick. A re-check that fails, times out or is cancelled voids every stored stop proof and freezes entries (a cancellation voids them before it propagates). If the connection generation moved during a proof, the result is discarded. A stop proof older than 60 s on this process's monotonic clock is no proof.
- If the start proof's connection drops after the handshake and the supervisor reconnects, the bot sends nothing on the new socket (not even the handshake) and the record goes to `held_unproven`.

### Stage 2 open items

- FAULT clear: a staffed, broker-proven clear of `fault` / `running` / `held_unproven` (spec: risk ruling C). Until then writes stay held.
- Entry-freeze clear with broker proof.
- A crash with no failed write also holds new protective stops. This is acceptable at Stage 1, with one share whose GTC stop already rests at IBKR. With real positions, an unstaffed overnight crash would leave new stops blocked; this needs a design before Stage 2.

### Opening-only pause markers (security S3)

`PAUSED`, `pause-trading`, `OPTIONS_PAUSED`, `options-paused` and `options-deploy-freeze` fail closed: anything at the path except a clean "no such file" pauses new openings, including any symlink (even dangling), a directory, a FIFO or an unreadable parent. Exits and protection never read them.

## Restore rules (summary)

- Restore state files only with the bot stopped, the market closed and zero working orders.
- Never restore the orders DB together with its sidecar, or the whole data directory (orders DB, sidecar and fill journal). The bot cannot detect a matching older set.
- An empty data directory with no sidecar looks like a fresh install. Never start the IBKR bot on an empty data directory after the first live use without the private restore procedure.
- At startup the bot write-probes the orders DB, the fill journal and the sidecar. If any of them cannot be written, the bot does not start and raises a critical alert.
