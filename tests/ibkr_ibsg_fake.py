"""IBSG account profile for the MiniIB gateway double (tests/ibkr_mini_fake.py).

Only the shape comes from first contact with a flat IBSG cash account on 3 Dec 2026;
every value is a synthetic round number. What it models:

- reqAccountSummary answers with exactly the 21 tags in IBSG_SUMMARY_TAGS. There is no
  SettledCash, AccountReady or TradingType-S.
- The connect-time reqAccountUpdates batch carries AccountReady, TradingType-S, the
  "$LEDGER-" prefixed CashBalance, TotalCashBalance, ExchangeRate and
  NetLiquidationByCurrency rows, and the bare (never prefixed) SettledCashByDate and
  SettledCashByDate-S rows. Every family is in exactly USD and BASE. Then comes
  accountDownloadEnd. None of the prefixed four ever arrives bare (C4.2.1 S4 key forms).
- A flat account then sends no value rows, only updateAccountTime ("HH:MM", minute
  resolution) every 180 s.
- Gateway connectivity notices 1100/1101/1102 arrive on errorEvent with reqId -1. The
  API socket stays up.

IbsgIB subclasses MiniIB, so every MiniIB knob still works. heartbeat() wraps
MiniIB.heartbeat and also records the stamp. `mono` is real monotonic time plus a skip, so
the session's polling still advances.
"""

from __future__ import annotations

import dataclasses
import time
from datetime import timedelta, timezone
from decimal import Decimal
from typing import Any

from stock_agent.ibkr.client import IbkrClient
from stock_agent.ibkr.session import IbkrSettings
from tests.ibkr_mini_fake import AccountValue, MiniIB

IBSG_SUMMARY_TAGS = (
    "AccountType", "AccruedCash", "AvailableFunds", "BuyingPower", "Cushion", "EquityWithLoanValue",
    "ExcessLiquidity", "FullAvailableFunds", "FullExcessLiquidity", "FullInitMarginReq", "FullMaintMarginReq",
    "GrossPositionValue", "InitMarginReq", "LookAheadAvailableFunds", "LookAheadExcessLiquidity",
    "LookAheadInitMarginReq", "LookAheadMaintMarginReq", "LookAheadNextChange", "MaintMarginReq",
    "NetLiquidation", "TotalCashValue",
)
IBSG_LEDGER_TAGS = ("$LEDGER-CashBalance", "$LEDGER-TotalCashBalance", "$LEDGER-ExchangeRate",
                    "$LEDGER-NetLiquidationByCurrency")
IBSG_BARE_PER_CURRENCY_TAGS = ("SettledCashByDate", "SettledCashByDate-S")
IBSG_LEDGER_CURRENCIES = ("USD", "BASE")
IBSG_HEARTBEAT_S = 180.0
CONNECTIVITY_CODES = (1100, 1101, 1102)


def ibsg_summary_rows(account: str, *, nlv: str = "10000", cash: str | None = None, gpv: str = "0",
                      available: str | None = None, account_type: str = "INDIVIDUAL") -> list[AccountValue]:
    """The 21-tag IBSG summary answer, in IBSG_SUMMARY_TAGS order, with no SettledCash."""
    cash = nlv if cash is None else cash
    available = cash if available is None else available
    money = {"AccruedCash": "0", "AvailableFunds": available, "BuyingPower": available, "EquityWithLoanValue": nlv,
             "ExcessLiquidity": available, "FullAvailableFunds": available, "FullExcessLiquidity": available,
             "FullInitMarginReq": "0", "FullMaintMarginReq": "0", "GrossPositionValue": gpv, "InitMarginReq": "0",
             "LookAheadAvailableFunds": available, "LookAheadExcessLiquidity": available,
             "LookAheadInitMarginReq": "0", "LookAheadMaintMarginReq": "0", "MaintMarginReq": "0",
             "NetLiquidation": nlv, "TotalCashValue": cash}
    plain = {"AccountType": account_type, "Cushion": "1", "LookAheadNextChange": "0"}
    rows = []
    for tag in IBSG_SUMMARY_TAGS:
        if tag in money:
            rows.append(AccountValue(account, tag, money[tag], "USD"))
        else:
            rows.append(AccountValue(account, tag, plain[tag], ""))
    return rows


def ibsg_stream_rows(account: str, *, cash: str = "10000", regime: str = "cash", ready: str = "true",
                     currencies: tuple[str, ...] = IBSG_LEDGER_CURRENCIES) -> list[AccountValue]:
    """The connect-time stream batch (before accountDownloadEnd)."""
    rows = [AccountValue(account, "AccountReady", ready, ""), AccountValue(account, "TradingType-S", regime, "")]
    for cur in currencies:
        vals = {"$LEDGER-ExchangeRate": "1"}           # synthetic: USD-based account
        rows += [AccountValue(account, tag, vals.get(tag, cash), cur) for tag in IBSG_LEDGER_TAGS]
        rows += [AccountValue(account, tag, cash, cur) for tag in IBSG_BARE_PER_CURRENCY_TAGS]
    return rows


class IbsgIB(MiniIB):
    def __init__(self, accounts=("U0000001",), *, nlv: str = "10000", cash: str | None = None, gpv: str = "0",
                 available: str | None = None, regime: str = "cash", ready: str = "true",
                 currencies: tuple[str, ...] = IBSG_LEDGER_CURRENCIES, **kw: Any) -> None:
        super().__init__(accounts, **kw)
        self._mono_skip = 0.0
        self.account_times: list[str] = []
        self.stream_cache: dict[tuple[str, str, str], AccountValue] = {}
        self.set_account(nlv=nlv, cash=cash, gpv=gpv, available=available, regime=regime, ready=ready,
                         currencies=currencies)
        inner = self.wrapper.updateAccountValue

        def cached(tag, val, currency, account):   # ib_async keeps wrapper.accountValues
            self.stream_cache[(account, tag, currency)] = AccountValue(account, tag, val, currency)
            inner(tag, val, currency, account)
        self.wrapper.updateAccountValue = cached

    def set_account(self, *, nlv: str = "10000", cash: str | None = None, gpv: str = "0",
                    available: str | None = None, regime: str = "cash", ready: str = "true",
                    currencies: tuple[str, ...] = IBSG_LEDGER_CURRENCIES) -> None:
        """Replace the summary answer and the connect-time batch. These override `values`."""
        acct = self.accounts[0]
        self.summary_values = ibsg_summary_rows(acct, nlv=nlv, cash=cash, gpv=gpv, available=available)
        self.stream_values = ibsg_stream_rows(acct, cash=nlv if cash is None else cash, regime=regime,
                                              ready=ready, currencies=currencies)
        # Risk 29 Dec 2026 spend proof: the request-scoped Multi in the shapes measured that
        # day ($LEDGER-CashBalance 4 decimals; SettledCashByDate(-S) one date:amount, 7 decimals)
        usd = Decimal(nlv if cash is None else cash)
        self.multi_values = [AccountValue(acct, "$LEDGER-CashBalance", f"{usd:.4f}", "USD")] + [
            AccountValue(acct, tag, f"{self.now.astimezone(timezone.utc):%Y%m%d}:{usd:.7f}", "USD") for tag in IBSG_BARE_PER_CURRENCY_TAGS]

    def beat_minute(self) -> str:
        """Rule 4: the real Gateway stamps updateAccountTime "HH:MM" in its process timezone
        (America/New_York on the server), from gateway time."""
        from zoneinfo import ZoneInfo
        return (self.now + self.gateway_clock_offset).astimezone(ZoneInfo("America/New_York")).strftime("%H:%M")

    async def connectAsync(self, *a: Any, **kw: Any):
        self.stream_cache = {}   # ib_async's wrapper.reset() on a new connection
        if self.heartbeat_ts:
            self.heartbeat_ts = self.beat_minute()   # the connect batch's beat: this minute
        return await super().connectAsync(*a, **kw)

    def accountValues(self, account=""):
        """ib_async returns what the stream delivered, not the summary."""
        return [v for v in self.stream_cache.values() if not account or v.account == account]

    # clock and heartbeat (MiniIB gets these names too; see the module docstring)
    @property
    def mono(self) -> float:
        """Real monotonic time plus whatever tests skipped. Real time still runs, because the
        session polls on it while it connects. Assigning to it jumps the clock."""
        return time.monotonic() + self._mono_skip

    @mono.setter
    def mono(self, value: float) -> None:
        self._mono_skip = float(value) - time.monotonic()

    def monotonic(self) -> float:
        return self.mono

    def heartbeat(self, ts: str | None = None) -> str:
        """One updateAccountTime via MiniIB.heartbeat. The default is "HH:MM" of gateway time."""
        ts = ts if ts is not None else self.beat_minute()
        self.account_times.append(ts)
        super().heartbeat(ts)
        return ts

    def advance(self, seconds: float, *, heartbeats: bool = False) -> int:
        """Move `now` and `mono` forward. With heartbeats=True, send one updateAccountTime
        at each 180 s step, as a flat IBSG account does. Returns how many were sent."""
        sent, left = 0, float(seconds)
        while heartbeats and left >= IBSG_HEARTBEAT_S:
            self.now += timedelta(seconds=IBSG_HEARTBEAT_S)
            self._mono_skip += IBSG_HEARTBEAT_S
            left -= IBSG_HEARTBEAT_S
            self.heartbeat()
            sent += 1
        self.now += timedelta(seconds=left)
        self._mono_skip += left
        return sent

    def push_ledger(self, currency: str, tag: str = "$LEDGER-CashBalance", value: str = "0", account=None) -> None:
        """A later per-currency ledger row, e.g. EUR appearing after a conversion."""
        self.push(tag, value, currency, account)

    def push_settled_by_date(self, currency: str, value: str = "0", tag: str = "SettledCashByDate",
                             account=None) -> None:
        """A later bare SettledCashByDate(-S) row in another currency."""
        self.push(tag, value, currency, account)

    def connectivity(self, code: int, msg: str = "") -> None:
        """1100 = connectivity lost; 1101 = restored, data lost; 1102 = restored, data kept."""
        if code not in CONNECTIVITY_CODES:
            raise ValueError(f"not a connectivity code: {code}")
        self.errorEvent.emit(-1, code, msg or f"synthetic connectivity {code}", None)


def make_ibsg(accounts=("U0000001",), *, pin="U0000001", marker: str, regime: str = "STKNOPT",
              settings: dict[str, Any] | None = None, **ib_kw: Any) -> tuple[IbsgIB, IbkrClient]:
    """Like tests.test_ibkr_equity.make(), but with the IBSG gateway. `marker` is the mode file
    the autouse _gateway_marker fixture wrote (tests.test_ibkr_equity._MARKER["path"])."""
    from stock_agent.ibkr.account_proof import regime_of   # lead 29 Dec 2026: live STKNOPT -> margin_no_borrow
    from tests.test_ibkr_equity import PersistentStore, clock_spacing

    ib = IbsgIB(accounts, regime=regime, **ib_kw)
    s = IbkrSettings(account=pin, allow_live=True, ack_timeout=0.2, connect_timeout=0.5, request_timeout=1.0,
                     gateway_mode_file=marker, expected_regime=regime_of(regime) or regime, entry_stage=3)
    if settings:
        s = dataclasses.replace(s, **settings)
    c = IbkrClient(ib=ib, settings=s, order_store=PersistentStore(), poll_s=0.01, clock=lambda: ib.now)
    # until make() wires a mono hook: point the session and the stream at the fake clock
    for obj in (c.session, getattr(c, "stream", None), getattr(c, "_rows", None)):
        if obj is not None and hasattr(obj, "_mono"):
            obj._mono = ib.monotonic
    clock_spacing(c)         # the 1.1 s reqCurrentTime spacing waits on a skipped clock, like make()
    return ib, c
