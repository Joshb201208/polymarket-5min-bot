"""IBKR first-contact read-only handshake (lead ruling D).

    python -m stock_agent.ibkr.first_contact [--client-id 17] [--tick-wait 3]

Runs the ordered read-only checks of notes/ibkr/FIRST_CONTACT.md against the local IB
Gateway and prints one line per ASSUMPTIONS row: PASS, FAIL, STOP, MANUAL or SKIP.
Never imported at boot. Every call goes through ReadOnlyIb, an allowlist that raises on
placeOrder, cancelOrder, whatIf, exercise and anything else not listed; the session is
also opened with readonly=True. The account id is never printed: only its fingerprint,
and every line passes a scrub for account-shaped ids. Balances are never printed, only
which tags are present.

Exit codes: 0 every automatic row passed, 1 a row failed, 2 a STOP row fired.

API references:
  connect / readonly  https://ib-api-reloaded.github.io/ib_async/api.html
  managed accounts    https://www.interactivebrokers.com/docs/tws-api/doc/accounts/managed-accounts
  account updates     https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates
  contract details    https://www.interactivebrokers.com/docs/tws-api/ref/contract-details
  market data type    https://interactivebrokers.github.io/tws-api/market_data_type.html
  generic tick 106    https://interactivebrokers.github.io/tws-api/tick_types.html
  historical data     https://interactivebrokers.github.io/tws-api/historical_bar_data.html
  message codes       https://interactivebrokers.github.io/tws-api/message_codes.html
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

PASS, FAIL, STOP, MANUAL, SKIP = "PASS", "FAIL", "STOP", "MANUAL", "SKIP"
DEFAULT_CLIENT_ID = 17
RESERVED_CLIENT_IDS = frozenset({0, 90})  # 0 = TWS manual orders; 90 = gateway health probe
_ACCOUNT_RE = re.compile(r"\b(DU|DF|FA|U)\d{6,10}\b")

# Read-only IbApi surface. Anything else raises before it reaches the gateway.
ALLOWED = frozenset({
    "connectAsync", "disconnect", "isConnected", "managedAccounts", "reqCurrentTimeAsync",
    "accountSummaryAsync", "reqAccountUpdatesAsync", "accountValues", "portfolio", "reqPositionsAsync",
    "positions", "reqAllOpenOrdersAsync", "openTrades", "trades", "reqCompletedOrdersAsync",
    "reqExecutionsAsync", "fills", "reqContractDetailsAsync", "qualifyContractsAsync",
    "reqSecDefOptParamsAsync", "reqMarketDataType", "reqTickersAsync", "reqMktData", "cancelMktData",
    "reqHistoricalDataAsync", "errorEvent",
})


class WriteRefused(RuntimeError):
    """A first-contact run tried to use a call outside the read-only allowlist."""


class ReadOnlyIb:
    """Allowlist wrapper: only ALLOWED attributes are reachable on the wrapped IB."""

    def __init__(self, ib: Any) -> None:
        object.__setattr__(self, "_ib", ib)

    def __getattr__(self, name: str) -> Any:
        if name not in ALLOWED:
            raise WriteRefused(f"first_contact is read-only: {name} is not allowed")
        return getattr(object.__getattribute__(self, "_ib"), name)

    def __setattr__(self, name: str, value: Any) -> None:
        raise WriteRefused(f"first_contact is read-only: cannot set {name}")


def scrub(text: str) -> str:
    return _ACCOUNT_RE.sub("<acct>", str(text))


def fingerprint(account: str) -> str:
    from stock_agent.config import ibkr_account_fingerprint

    return ibkr_account_fingerprint(account)


@dataclass
class Row:
    step: str
    refs: str
    status: str
    detail: str = ""


@dataclass
class Report:
    rows: list[Row] = field(default_factory=list)
    errors: list[tuple[int, str]] = field(default_factory=list)

    def add(self, step: str, refs: str, status: str, detail: str = "") -> Row:
        row = Row(step, refs, status, scrub(detail))
        self.rows.append(row)
        return row

    @property
    def stopped(self) -> bool:
        return any(r.status == STOP for r in self.rows)

    def exit_code(self) -> int:
        if self.stopped:
            return 2
        return 1 if any(r.status == FAIL for r in self.rows) else 0

    def lines(self) -> list[str]:
        return [scrub(f"{r.status:<6} {r.step:<4} [{r.refs}] {r.detail}") for r in self.rows]


@dataclass
class Settings:
    account: str
    host: str = "127.0.0.1"
    port: int = 4001
    client_id: int = DEFAULT_CLIENT_ID
    mode_file: str | None = None
    tick_wait: float = 3.0
    max_skew_s: float = 5.0
    stop_skew_s: float = 30.0
    min_bars: int = 200

    @classmethod
    def from_env(cls, *, client_id: int, tick_wait: float) -> Settings:
        env = os.environ
        return cls(account=env.get("IBKR_ACCOUNT", "").strip(), host=env.get("IBKR_HOST", "127.0.0.1"),
                   port=int(env.get("IBKR_PORT", "4001") or 4001), client_id=client_id,
                   mode_file=env.get("IBKR_GATEWAY_MODE_FILE") or None, tick_wait=tick_wait)


def _finite(v: Any) -> bool:
    try:
        return v is not None and math.isfinite(float(v)) and float(v) > 0
    except (TypeError, ValueError):
        return False


MANUAL_ROWS = (
    ("PERM-1", "options trading level in Client Portal matches the attested IBKR_OPTIONS_LEVEL"),
    ("ND-6", "OPRA / Cboe index market data subscriptions listed in Client Portal"),
    ("GW-3", "IBC/Gateway auto-restart time and 2FA weekly re-login noted"),
    ("GW-6/E-14/S-2", "Gateway API settings: Read-Only API ticked, trusted IP loopback only, port 4001"),
    ("D-8", "account is IBSG (Singapore entity) on the statement header"),
    ("GW-2", "only one Gateway session for this login (no TWS/mobile session competing)"),
    ("Boot-2/3/E-2", "bot service still BROKER=alpaca; no IBKR writes are enabled"),
    ("H-1", "health marker owner and mode written by the gateway health user"),
    ("PERM-2/3", "permission what-if probes: NOT RUN in first contact (needs a separate approval)"),
)


async def run_checks(ib_raw: Any, s: Settings, *, now: Callable[[], datetime] | None = None) -> Report:
    """The ordered read-only handshake. Returns the report; never sends a write."""
    from stock_agent.ibkr.ib_types import Contract

    clock = now or (lambda: datetime.now(UTC))
    rep = Report()
    ib = ReadOnlyIb(ib_raw)

    # S0 local preflight ------------------------------------------------------------
    if not s.account:
        rep.add("S0", "Boot-1", STOP, "IBKR_ACCOUNT pin is not set")
        return rep
    if s.client_id in RESERVED_CLIENT_IDS:
        rep.add("S0", "GW-4", STOP, f"client id {s.client_id} is reserved")
        return rep
    if s.host not in ("127.0.0.1", "localhost", "::1"):
        rep.add("S0", "GW-6", STOP, "gateway host is not loopback")
        return rep
    try:
        from stock_agent.ibkr.gateway_marker import marker_state

        m = marker_state(s.mode_file)
        rep.add("S0", "H-1", PASS if m.kind in ("ok", "stop") else FAIL,
                f"health marker {m.kind}: {getattr(m, 'reason', '')}")
    except Exception as e:  # noqa: BLE001 - the marker is informative here, not a gate
        rep.add("S0", "H-1", FAIL, f"health marker unreadable: {type(e).__name__}")
    rep.add("S0", "Boot-1", PASS, f"pin fingerprint {fingerprint(s.account)}, client id {s.client_id}, loopback")

    def on_error(req_id: Any, code: Any, msg: Any, *_: Any) -> None:
        try:
            rep.errors.append((int(code), scrub(str(msg))[:120]))
        except (TypeError, ValueError):
            pass

    ev = ib.errorEvent
    ev += on_error

    # S1 connect -------------------------------------------------------------------
    try:
        await ib.connectAsync(s.host, s.port, clientId=s.client_id, timeout=10, readonly=True)
    except Exception as e:  # noqa: BLE001
        rep.add("S1", "GW-1", STOP, f"connect failed: {type(e).__name__}")
        return rep
    rep.add("S1", "GW-1", PASS, "connected read-only")
    try:
        await _after_connect(ib, s, rep, clock, Contract)
    finally:
        try:
            ib.disconnect()
        except Exception:  # noqa: BLE001
            pass
    return rep


async def _after_connect(ib: Any, s: Settings, rep: Report, clock: Callable[[], datetime], Contract: Any) -> None:
    # S2 identity ------------------------------------------------------------------
    accts = [a for a in (ib.managedAccounts() or []) if a]
    if len(accts) != 1:
        rep.add("S2", "E-1/Boot-1/S-1", STOP, f"{len(accts)} managed accounts (need exactly 1)")
        return
    acct = accts[0]
    if fingerprint(acct) != fingerprint(s.account):
        rep.add("S2", "E-1/Boot-1/S-1", STOP, f"account fingerprint {fingerprint(acct)} does not match the pin")
        return
    if acct.startswith("DU"):
        rep.add("S2", "E-1/Boot-1/S-1", STOP, "paper account (DU) is logged in")
        return
    rep.add("S2", "E-1/Boot-1/S-1", PASS, f"one live account, fingerprint {fingerprint(acct)}")

    # S3 clock ---------------------------------------------------------------------
    try:
        t = await ib.reqCurrentTimeAsync()
        t = t if t.tzinfo else t.replace(tzinfo=UTC)
        skew = abs((clock() - t).total_seconds())
        status = PASS if skew <= s.max_skew_s else STOP if skew > s.stop_skew_s else FAIL
        rep.add("S3", "Boot-4", status, f"gateway clock skew {skew:.1f} s")
        if status == STOP:
            return
    except Exception as e:  # noqa: BLE001
        rep.add("S3", "Boot-4", FAIL, f"reqCurrentTime failed: {type(e).__name__}")

    # S4 account values ------------------------------------------------------------
    await ib.reqAccountUpdatesAsync(acct)
    values = list(ib.accountValues(acct) or [])
    tags = {(v.tag, v.currency) for v in values}
    ready = {str(v.value).lower() for v in values if v.tag == "AccountReady"}
    if "false" in ready:
        rep.add("S4", "E-3", STOP, "AccountReady is false")
        return
    rep.add("S4", "E-3", PASS if ready == {"true"} else FAIL, f"AccountReady {sorted(ready) or 'absent'}")
    want = {
        "FK-15/L-2": ("NetLiquidation", "ExcessLiquidity", "FullInitMarginReq", "FullMaintMarginReq"),
        "SG-01A": ("CashBalance",),
        "SG-01B": ("SettledCashByDate",),
        "SG-01C": ("LookAheadNextChange",),
        "L-3/H-3": ("AvailableFunds", "BuyingPower"),
        "D-12": ("TotalCashValue",),
        "I17 FX": ("ExchangeRate",),
    }
    names = {t for t, _ in tags}
    for refs, need in want.items():
        missing = [n for n in need if not any(t == n or t.startswith(n + "-") for t in names)]
        rep.add("S4", refs, PASS if not missing else FAIL,
                "tags present" if not missing else f"missing tags: {', '.join(missing)}")
    ccys = sorted({c for _, c in tags if c})
    rep.add("S4", "I17 FX", PASS if "USD" in ccys else FAIL, f"currencies seen: {', '.join(ccys) or 'none'}")
    try:
        from stock_agent.ibkr.account_map import map_account

        map_account(values, at=clock())
        rep.add("S4", "FK-15", PASS, "map_account accepted the account view")
    except Exception as e:  # noqa: BLE001
        rep.add("S4", "FK-15", FAIL, f"map_account refused: {type(e).__name__}: {e}")

    # S5 account summary -----------------------------------------------------------
    try:
        summ = await ib.accountSummaryAsync(acct)
        rep.add("S5", "E-3", PASS if summ else FAIL, f"{len({v.tag for v in summ or []})} summary tags")
    except Exception as e:  # noqa: BLE001
        rep.add("S5", "E-3", FAIL, f"accountSummary failed: {type(e).__name__}")

    # S6 positions -----------------------------------------------------------------
    pos = list(await ib.reqPositionsAsync() or [])
    mine = [p for p in pos if getattr(p, "account", acct) == acct]
    by: dict[str, int] = {}
    frac = 0
    for p in mine:
        st = getattr(p.contract, "secType", "?")
        by[st] = by.get(st, 0) + 1
        if not float(p.position).is_integer():
            frac += 1
    rep.add("S6", "D-9/E-5", PASS, f"positions by type {dict(sorted(by.items())) or '{}'}; fractional {frac}")

    # S7 open orders ---------------------------------------------------------------
    trades = list(await ib.reqAllOpenOrdersAsync() or [])
    ours = [t for t in trades if str(getattr(t.order, "orderRef", "") or "").startswith("sa-")]
    if ours:
        rep.add("S7", "E-11", STOP, f"{len(ours)} open order(s) already carry the bot's sa- prefix")
        return
    rep.add("S7", "E-11", PASS, f"{len(trades)} open order(s), all manual / foreign")

    # S8 executions / completed ----------------------------------------------------
    try:
        ex = await ib.reqExecutionsAsync()
        done = await ib.reqCompletedOrdersAsync(False)
        rep.add("S8", "D-7/FK-5", PASS, f"{len(ex or [])} execution(s), {len(done or [])} completed order(s)")
    except Exception as e:  # noqa: BLE001
        rep.add("S8", "D-7/FK-5", FAIL, f"execution read failed: {type(e).__name__}")

    # S9 SPY liquid hours ----------------------------------------------------------
    spy = None
    try:
        from stock_agent.ibkr.calendar import check_liquid_hours

        d = await ib.reqContractDetailsAsync(Contract(secType="STK", symbol="SPY", exchange="SMART", currency="USD"))
        spy = d[0] if d else None
        if spy is None:
            rep.add("S9", "E-13", FAIL, "no SPY contract details")
        else:
            problems = check_liquid_hours(spy.liquidHours, spy.timeZoneId)
            rep.add("S9", "E-13", PASS if not problems else FAIL,
                    "liquidHours agree with the calendar" if not problems else "; ".join(problems[:3]))
    except Exception as e:  # noqa: BLE001
        rep.add("S9", "E-13", FAIL, f"SPY details failed: {type(e).__name__}")

    # S10 XSP chain and settlement proof; CBOE route --------------------------------
    opt_samples = await _xsp_and_spy_options(ib, rep, Contract)

    # S11 snapshots ----------------------------------------------------------------
    await _snapshots(ib, s, rep, opt_samples, spy)

    # S13 history ------------------------------------------------------------------
    await _history(ib, s, rep, Contract, spy)

    # S14 error codes --------------------------------------------------------------
    bad = sorted({c for c, _ in rep.errors if c in (100, 326, 1100)})
    rep.add("S14", "FK-10", PASS if not bad else FAIL,
            f"error codes seen: {sorted({c for c, _ in rep.errors}) or 'none'}")

    # S15 manual rows --------------------------------------------------------------
    for refs, what in MANUAL_ROWS:
        rep.add("S15", refs, MANUAL, what)


async def _xsp_and_spy_options(ib: Any, rep: Report, Contract: Any) -> dict[str, Any]:
    from stock_agent.ibkr.contracts import format_occ, index_settlement_proof, occ_from_local_symbol

    out: dict[str, Any] = {}
    try:
        (xsp,) = await ib.qualifyContractsAsync(Contract(secType="IND", symbol="XSP", exchange="CBOE", currency="USD"))
        chains = await ib.reqSecDefOptParamsAsync("XSP", "", "IND", xsp.conId)
        chain = next((c for c in chains or [] if c.tradingClass == "XSP"), None)
        if chain is None:
            rep.add("S10", "D-5/ND-4", FAIL, "no XSP trading class in the option chain")
        else:
            exp = sorted(chain.expirations)[0]
            strikes = sorted(chain.strikes)
            k = strikes[len(strikes) // 2]
            for right in ("C", "P"):
                occ = format_occ("XSP", date(int(exp[:4]), int(exp[4:6]), int(exp[6:])), right, k)
                d = await ib.reqContractDetailsAsync(Contract(
                    secType="OPT", symbol="XSP", lastTradeDateOrContractMonth=exp, strike=float(k), right=right,
                    exchange="SMART", currency="USD", tradingClass="XSP", multiplier="100"))
                det = next((x for x in d or [] if occ_from_local_symbol(x.contract.localSymbol) == occ), None)
                ok, why = index_settlement_proof(occ, det) if det is not None else (False, "no details")
                rep.add("S10", "D-5/ND-4", PASS if ok else FAIL, f"XSP {right} settlement proof: {why or 'proved'}")
                if det is not None:
                    venues = set(str(det.validExchanges).split(","))
                    rep.add("S10", "row 50 (route pin)", PASS if "CBOE" in venues else FAIL,
                            f"XSP {right} validExchanges include CBOE: {'CBOE' in venues}")
                    out[f"XSP{right}"] = det.contract
    except Exception as e:  # noqa: BLE001
        rep.add("S10", "D-5/ND-4", FAIL, f"XSP chain failed: {type(e).__name__}")
    try:
        d = await ib.reqContractDetailsAsync(Contract(secType="OPT", symbol="SPY", exchange="SMART", currency="USD",
                                                      tradingClass="SPY", multiplier="100"))
        det = d[0] if d else None
        venues = set(str(det.validExchanges).split(",")) if det is not None else set()
        rep.add("S10", "row 50 (route pin)", PASS if "CBOE" in venues and det.underSecType == "STK" else FAIL,
                f"SPY option: CBOE listed {'CBOE' in venues}, underlying {getattr(det, 'underSecType', None)}")
        if det is not None:
            out["SPYP" if det.contract.right == "P" else "SPYC"] = det.contract
    except Exception as e:  # noqa: BLE001
        rep.add("S10", "row 50 (route pin)", FAIL, f"SPY option details failed: {type(e).__name__}")
    return out


async def _snapshots(ib: Any, s: Settings, rep: Report, opts: dict[str, Any], spy: Any) -> None:
    ib.reqMarketDataType(1)
    contracts = list(opts.values())
    if not contracts:
        rep.add("S11", "FK-8/H-2/ND-2", FAIL, "no option contracts to snapshot")
        return
    tickers = await ib.reqTickersAsync(*contracts)
    for key, t in zip(opts, tickers or [], strict=False):
        two = _finite(t.bid) and _finite(t.ask)
        g = getattr(t, "modelGreeks", None)
        delta = getattr(g, "delta", None) if g is not None else None
        ok = t.marketDataType == 1 and two and g is not None
        if key.endswith("P") and ok:
            ok = delta is not None and float(delta) < 0
        rep.add("S11", "FK-8/H-2/ND-2", PASS if ok else FAIL,
                f"{key}: type {t.marketDataType}, two-sided {two}, greeks {g is not None}, delta<0 "
                f"{None if delta is None else float(delta) < 0}")
    if spy is not None:
        t = ib.reqMktData(spy.contract, "106", False, False)
        if s.tick_wait > 0:
            await asyncio.sleep(s.tick_wait)
        iv = getattr(t, "impliedVolatility", None)
        rep.add("S12", "ND-1", PASS if _finite(iv) else FAIL, f"tick 106 IV30 present {_finite(iv)}")
        try:
            ib.cancelMktData(spy.contract)
        except Exception:  # noqa: BLE001
            pass
    else:
        rep.add("S12", "ND-1", SKIP, "no SPY contract")


async def _history(ib: Any, s: Settings, rep: Report, Contract: Any, spy: Any) -> None:
    try:
        (xsp,) = await ib.qualifyContractsAsync(Contract(secType="IND", symbol="XSP", exchange="CBOE", currency="USD"))
    except Exception:  # noqa: BLE001
        xsp = None
    asks = [(xsp, "TRADES", "XSP TRADES"), (xsp, "OPTION_IMPLIED_VOLATILITY", "XSP IV"),
            (getattr(spy, "contract", None), "ADJUSTED_LAST", "SPY ADJUSTED_LAST")]
    for c, what, label in asks:
        if c is None:
            rep.add("S13", "ND-1/ND-3/FK-11", FAIL, f"{label}: no contract")
            continue
        try:  # ADJUSTED_LAST needs endDateTime="" (TWS API historical limitations)
            bars = await ib.reqHistoricalDataAsync(c, endDateTime="", durationStr="1 Y", barSizeSetting="1 day",
                                                   whatToShow=what, useRTH=True, formatDate=1)
            n = len(bars or [])
            rep.add("S13", "ND-1/ND-3/FK-11", PASS if n >= s.min_bars else FAIL, f"{label}: {n} daily bars")
        except Exception as e:  # noqa: BLE001
            rep.add("S13", "ND-1/ND-3/FK-11", FAIL, f"{label}: {type(e).__name__}")


def main(argv: list[str] | None = None, *, ib_factory: Callable[[], Any] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m stock_agent.ibkr.first_contact",
                                 description="IBKR read-only first-contact handshake (no orders, ever).")
    ap.add_argument("--client-id", type=int, default=DEFAULT_CLIENT_ID)
    ap.add_argument("--tick-wait", type=float, default=3.0, help="seconds to wait for generic tick 106")
    args = ap.parse_args(argv)
    s = Settings.from_env(client_id=args.client_id, tick_wait=args.tick_wait)
    if ib_factory is None:
        from stock_agent.ibkr.ib_api import make_ib

        ib_factory = make_ib
    rep = asyncio.run(run_checks(ib_factory(), s))
    for line in rep.lines():
        print(line)
    code = rep.exit_code()
    print(scrub(f"RESULT {'STOP' if code == 2 else 'FAIL' if code else 'PASS'} (exit {code})"))
    return code


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
