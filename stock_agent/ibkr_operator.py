"""Operator runner for the audited IBKR adapter actions (docs/ibkr_operator_actions.md).

    python -m stock_agent.ibkr_operator --by NAME <action> [...]

Every action calls an existing IbkrClient method or a read of its order store. The
runner adds no SQL, no new behaviour and no bypass:

- status, approve-probe, revoke-probe, reset-cumulative: offline. They never connect, so
  no reconnect resync runs. The status read never writes.
- set-stage, resolve-sell, clear-rollback: these connect, because the client method needs
  a fresh reconciled read. The runner refuses every order write on that connection
  (placeOrder, cancelOrder, global cancel, exercise, what-if, at both the IB and the
  socket-client level). If the resync wants to cancel an Inactive own SELL, the cancel is
  refused and logged, and the sell stays blocked (fail closed). Cancel it at IBKR first,
  as the operator actions doc says.

Exclusivity: the runner takes the bot's own DATA_DIR/agent.lock (see
stock_agent/__main__.py) without blocking, and holds it for the whole run. If the bot
holds that lock, the runner refuses, so it never shares the bot's client id or store
handles. It refuses if the orders DB does not exist yet, because an empty data directory
looks like a fresh install.

The account id is never printed: ticket and output fields carry its fingerprint
instead, and log records are scrubbed the same way. The probe ticket's account comes from
the pinned IBKR_ACCOUNT setting and is never typed on the command line.

Alerts: every state-changing action that succeeds queues one audited alert through the
existing AlertService. The account is scrubbed, and the alert goes to the persistent
DATA_DIR outbox the bot uses. The runner prints the same line and flushes the outbox
before it exits. An alert the runner could not deliver stays in the outbox, and the bot
sends it on its next start. The adapter's own session alerts (for example a refused
resolve_sell) are wired to the same service. The probe order itself is never sent from
here: the running bot sends it, with its normal fill alert and stop placement.

Exit codes: 0 done, 1 refused by the adapter (nothing changed), 2 usage,
3 precondition (lock held, wrong broker, no orders DB, no pinned account).
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import logging
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

ORDER_DB = "ibkr_orders.sqlite3"
LOCK_FILE = "agent.lock"
# Every order write on ib_async.IB, and the socket-client calls below them.
WRITE_CALLS = ("placeOrder", "cancelOrder", "reqGlobalCancel", "exerciseOptions",
               "whatIfOrder", "whatIfOrderAsync")
OFFLINE = ("status", "approve-probe", "revoke-probe", "reset-cumulative")


class WriteRefused(RuntimeError):
    """An order write was attempted through the operator runner's connection."""


class Precondition(Exception):
    pass


def _refuse(name: str) -> Callable[..., Any]:
    def refused(*_a: Any, **_k: Any) -> Any:
        raise WriteRefused(f"ibkr_operator refuses {name}: the operator runner never sends, "
                           "cancels or previews an order (cancel at IBKR first)")
    return refused


def guard(ib: Any) -> Any:
    """Shadow every order write on the IB object and on its socket client."""
    for target in (ib, getattr(ib, "client", None)):
        if target is None:
            continue
        for name in WRITE_CALLS:
            try:
                setattr(target, name, _refuse(name))
            except (AttributeError, TypeError):  # pragma: no cover - slots/frozen
                raise Precondition(f"cannot guard {type(target).__name__}.{name}") from None
    return ib


class _Scrub(logging.Filter):
    def __init__(self, account: str, fp: str) -> None:
        super().__init__()
        self.account, self.fp = account, fp

    def filter(self, record: logging.LogRecord) -> bool:
        if self.account:
            msg = record.getMessage()
            if self.account in msg:
                record.msg, record.args = msg.replace(self.account, self.fp), None
        return True


def _jsonable(v: Any) -> Any:
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set, frozenset)):
        return [_jsonable(x) for x in (sorted(v) if isinstance(v, (set, frozenset)) else v)]
    return v if v is None or isinstance(v, (str, int, float, bool)) else str(v)


def _redact(v: Any, account: str, fp: str) -> Any:
    if isinstance(v, dict):
        return {k: (fp if k == "account" else _redact(x, account, fp)) for k, x in v.items()}
    if isinstance(v, list):
        return [_redact(x, account, fp) for x in v]
    if isinstance(v, str) and account and account in v:
        return v.replace(account, fp)
    return v


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m stock_agent.ibkr_operator",
                                description="Audited IBKR operator actions (bot must be stopped).")
    p.add_argument("--by", required=True, help="operator name, written to the audit log")
    sub = p.add_subparsers(dest="action", required=True)
    sub.add_parser("status", help="read the durable stage, ticket, budget and blockers (offline)")
    a = sub.add_parser("approve-probe", help="store the stage 1 one-share probe ticket (offline)")
    a.add_argument("--symbol", required=True)
    a.add_argument("--con-id", required=True, help="the qualified IBKR conId the ticket pins")
    a.add_argument("--limit", required=True, help="limit price, USD")
    a.add_argument("--max-cost", default="37.50", help="all-in ceiling, USD (<= 37.50)")
    a.add_argument("--ref", required=True, help="the client order id the probe will be sent with")
    a.add_argument("--session", required=True, help="NY trading day, YYYY-MM-DD")
    a.add_argument("--expires", help="ISO time with zone (default: that session's close)")
    sub.add_parser("revoke-probe", help="revoke an unused probe ticket (offline)")
    sub.add_parser("reset-cumulative", help="reset the cumulative budget, after clear-rollback (offline)")
    s = sub.add_parser("set-stage", help="change the durable entry stage (connects; reads only)")
    s.add_argument("stage", type=int, choices=(1, 2))
    s.add_argument("--risk-gate", help="required for stage 2: risk's approval reference, logged with --by")
    r = sub.add_parser("resolve-sell", help="release a blocked own SELL on broker proof (connects; reads only)")
    r.add_argument("client_order_id")
    sub.add_parser("clear-rollback", help="clear the orders DB rollback lock (connects; reads only)")
    return p


def _ticket(args: argparse.Namespace, account: str) -> dict[str, Any]:
    from stock_agent.ibkr import entry_fence
    from datetime import date

    expires = args.expires
    if not expires:
        hours = entry_fence.session_hours(date.fromisoformat(args.session))
        if hours is None:
            raise ValueError(f"the probe ticket session {args.session} is not a NY trading day")
        expires = hours[1].isoformat()
    return dict(account=account, symbol=args.symbol.strip().upper(), con_id=args.con_id, side="BUY", qty=1,
                order_type="LMT", limit=args.limit, max_cost=args.max_cost, ref=args.ref, tif="DAY",
                outside_rth="false", session=args.session, expires=expires)


def _status(client: Any) -> dict[str, Any]:
    from stock_agent.ibkr import entry_fence

    orders = client.orders
    try:
        rolled = orders.fence_rollback()
    except Exception as e:  # noqa: BLE001 - reported, not raised
        rolled = f"high-water check failed ({type(e).__name__})"
    st = orders.fence_state()
    return {"durable": st, "config_stage": client.settings.entry_stage, "stage_cap": entry_fence.STAGE_CAP,
            "effective_stage": entry_fence.effective_stage(st, client.settings.entry_stage),
            "rollback": rolled, "open_entry_intents": sorted(orders.open_intents()),
            "open_sell_intents": {ref: {"symbol": sym, "qty": q, "con_id": con}
                                  for ref, (sym, q, con) in orders.open_sell_intents().items()}}


async def _act(client: Any, args: argparse.Namespace, by: str, account: str) -> tuple[int, Any]:
    if args.action == "status":
        return 0, _status(client)
    if args.action == "approve-probe":
        return 0, await client.entry_stage_action(by=by, approve_probe=_ticket(args, account))
    if args.action == "revoke-probe":
        return 0, await client.entry_stage_action(by=by, revoke_probe=True)
    if args.action == "reset-cumulative":
        return 0, await client.entry_stage_action(by=by, reset_cumulative=True)
    if args.action == "set-stage":
        who = by
        if args.stage == 2:
            gate = str(args.risk_gate or "").strip()
            if not gate:
                raise ValueError("stage 2 needs --risk-gate (risk's approval reference); this runner "
                                 "does not replace the stop and fresh reconciliation risk's gate requires")
            who = f"{by} (risk gate {gate})"
        return 0, await client.entry_stage_action(by=who, set_stage=args.stage)
    if args.action == "resolve-sell":
        ok = await client.resolve_sell(args.client_order_id, by=by)
        return (0 if ok else 1), {"client_order_id": args.client_order_id, "proven": ok}
    if args.action == "clear-rollback":
        return 0, await client.entry_stage_action(by=by, clear_rollback=True)
    raise ValueError(f"unknown action {args.action}")  # pragma: no cover - argparse choices


def _summary(action: str, args: argparse.Namespace, result: Any) -> str | None:
    """The one alert/print line of a successful state-changing action (None: read only)."""
    if action == "status":
        return None
    st = result if isinstance(result, dict) else {}
    if action == "approve-probe":
        t = st.get("ticket") or {}
        return (f"stage 1 probe ticket stored: BUY 1 {t.get('symbol')} (conId {t.get('con_id')}) LMT "
                f"{t.get('limit')}, all-in <= {t.get('max_cost')} USD, DAY, RTH only, session {t.get('session')}, "
                f"ref {t.get('ref')}; the running bot sends it")
    if action == "revoke-probe":
        return "stage 1 probe ticket revoked"
    if action == "reset-cumulative":
        return f"cumulative entry budget reset (cumulative now {st.get('cum_usd')} USD)"
    if action == "set-stage":
        gate = f" under risk gate {args.risk_gate.strip()}" if args.stage == 2 else ""
        return f"durable entry stage set to {st.get('stage')}{gate} (an unused probe ticket is revoked)"
    if action == "resolve-sell":
        return f"own SELL {args.client_order_id} released on broker proof"
    if action == "clear-rollback":
        return f"orders DB rollback lock cleared (stage now {st.get('stage')}; budget reset is a separate step)"
    return None  # pragma: no cover


def _load_config() -> Any:  # pragma: no cover - production wiring
    from stock_agent.config import Config, load_settings

    return Config.from_settings(load_settings(load_dotenv_file=True))


def _build_client(config: Any) -> Any:  # pragma: no cover - production wiring (needs ib_async)
    from stock_agent.broker_factory import make_broker
    from stock_agent.ibkr.ib_api import make_ib

    return make_broker(config, ib=guard(make_ib()))


def _build_alerts(config: Any) -> Any:  # pragma: no cover - production wiring
    from stock_agent.alerts import AlertService

    return AlertService(config)


def main(argv: list[str] | None = None, *, config: Any = None,
         client_factory: Callable[[Any], Any] | None = None,
         alert_factory: Callable[[Any], Any] | None = None, out: Any = None) -> int:
    out = out or sys.stdout
    try:
        args = _parser().parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    by = str(args.by or "").strip()
    if not by:
        print(json.dumps({"ok": False, "error": "--by needs an operator name"}), file=out)
        return 2
    try:
        config = config if config is not None else _load_config()
        from stock_agent.broker_factory import broker_name

        if broker_name(config) != "ibkr":
            raise Precondition("BROKER is not ibkr")
        data = Path(config.DATA_DIR)
        if not (data / ORDER_DB).is_file():
            raise Precondition(f"no {ORDER_DB} in DATA_DIR: refusing (an empty data directory looks like a "
                               "fresh install; see the restore rules)")
        lock = (data / LOCK_FILE).open("a")
    except Precondition as e:
        print(json.dumps({"ok": False, "error": str(e)}), file=out)
        return 3
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"ok": False, "error": "the stock-agent lock is held: stop the bot first"}), file=out)
            return 3
        return _locked(args, by, config, client_factory or _build_client, alert_factory or _build_alerts, out)


def _locked(args: argparse.Namespace, by: str, config: Any, factory: Callable[[Any], Any],
            alert_factory: Callable[[Any], Any], out: Any) -> int:
    from stock_agent.ibkr.settings import fingerprint

    client = factory(config)
    guard(client.ib)
    account = str(client.settings.account or "").strip()
    fp = f"fp:{fingerprint(account)}" if account else "fp:none"
    scrub = _Scrub(account, fp)
    root = logging.getLogger()
    root.addFilter(scrub)
    handlers = list(root.handlers)
    for h in handlers:
        h.addFilter(scrub)
    try:
        if not account:
            print(json.dumps({"ok": False, "error": "no pinned IBKR account (IBKR_ACCOUNT)"}), file=out)
            return 3
        alerts = alert_factory(config)

        def say(level: str, title: str, text: str, key: str | None = None) -> None:
            alerts.alert(level, _redact(title, account, fp), _redact(text, account, fp), key=key)
        client.session.alert = say
        box: dict[str, Any] = {}
        try:
            code, result = asyncio.run(_run(client, args, by, account, say, alerts, box))
            body = {"ok": code == 0, "action": args.action, "account": fp, "result": _jsonable(result)}
        except Exception as e:  # noqa: BLE001 - refusal: reported, exit 1
            code = 1
            body = {"ok": False, "action": args.action, "account": fp,
                    "error": f"{type(e).__name__}: {e}"}
        body.update(box)
        print(json.dumps(_redact(body, account, fp), sort_keys=True), file=out)
        return code
    finally:
        root.removeFilter(scrub)
        for h in handlers:
            h.removeFilter(scrub)


async def _run(client: Any, args: argparse.Namespace, by: str, account: str, say: Callable[..., None],
               alerts: Any, box: dict[str, Any]) -> tuple[int, Any]:
    from datetime import datetime, timezone

    try:
        code, result = await _act(client, args, by, account)
        line = _summary(args.action, args, result) if code == 0 else None
        if line is not None:
            box["alert"] = f"IBKR operator ({by}): {line}"
            say("warning", "IBKR operator action", box["alert"],
                f"ibkr-operator:{args.action}:{datetime.now(timezone.utc).isoformat()}")
        return code, result
    finally:
        if args.action not in OFFLINE:
            await client.aclose()
        try:
            await alerts.flush()
        except Exception as e:  # noqa: BLE001 - stays in the outbox for the bot
            logger.warning("IBKR operator alert flush failed (%s); queued in the outbox", type(e).__name__)
        box["alerts_pending"] = len(getattr(alerts, "outbox", []) or [])


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
