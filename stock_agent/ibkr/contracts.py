"""OCC option symbols <-> IBKR contracts (INTERFACES §7, §11).

Equity/ETF options: OPT on SMART, multiplier 100, USD; the underlying is STK.
Cash-settled European index options (I13): the underlying is IND on CBOE and the
option is filtered to its PM-settled trading class (XSP first).

Sources:
- Contract fields and localSymbol: https://www.interactivebrokers.com/docs/tws-api/ref/contract
- BAG / combo legs: https://www.interactivebrokers.com/docs/tws-api/contracts/combos-spreads
- XSP (European, cash-settled, PM): https://www.cboe.com/tradable-products/sp-500/xsp-options/
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from stock_agent.ibkr.ib_types import ComboLeg, Contract

# Bound on every Gateway request here: an unanswered request raises TimeoutError and caches
# nothing (the real Gateway left contract-details requests unanswered, Phase B 3 Dec 2026).
REQUEST_TIMEOUT_S = 15.0

OCC_RE = re.compile(r"^([A-Z][A-Z0-9.]{0,5})(\d{6})([CP])(\d{8})$")


@dataclass(frozen=True)
class OccParts:
    root: str
    expiry: date
    right: str  # "C" | "P"
    strike: Decimal

    @property
    def ymd(self) -> str:
        return self.expiry.strftime("%Y%m%d")


@dataclass(frozen=True)
class IndexOptionSpec:
    root: str
    underlying_sec_type: str
    underlying_exchange: str
    trading_class: str
    style: str
    settlement: str
    multiplier: int
    deliverable_shares: int


# Cash-settled European index options usable on a small account (I13). MRUT/XND are
# pending assessment (data fees) and are deliberately absent.
INDEX_OPTIONS: dict[str, IndexOptionSpec] = {
    "XSP": IndexOptionSpec(root="XSP", underlying_sec_type="IND", underlying_exchange="CBOE",
                           trading_class="XSP", style="european", settlement="cash",
                           multiplier=100, deliverable_shares=0),
}


class ContractError(ValueError):
    pass


def parse_occ(symbol: str) -> OccParts:
    m = OCC_RE.match(symbol or "")
    if not m:
        raise ContractError(f"not an OCC option symbol: {symbol!r}")
    root, ymd, cp, strike = m.groups()
    exp = date(2000 + int(ymd[:2]), int(ymd[2:4]), int(ymd[4:6]))
    return OccParts(root=root, expiry=exp, right=cp, strike=Decimal(strike) / Decimal(1000))


def format_occ(root: str, expiry: date, right: str, strike: Decimal | float) -> str:
    k = int((Decimal(str(strike)) * 1000).to_integral_value())
    return f"{root}{expiry:%y%m%d}{right[0].upper()}{k:08d}"


def occ_from_local_symbol(local_symbol: str) -> str:
    """IBKR's US option localSymbol is the OCC symbol padded with spaces."""
    return (local_symbol or "").replace(" ", "")


def index_option_spec(root: str) -> IndexOptionSpec | None:
    return INDEX_OPTIONS.get(root)


def is_cash_settled(symbol: str) -> bool:
    try:
        return parse_occ(symbol).root in INDEX_OPTIONS
    except ContractError:
        return False


def underlying_contract(root: str) -> Any:
    spec = INDEX_OPTIONS.get(root)
    if spec is not None:
        return Contract(secType=spec.underlying_sec_type, symbol=root, exchange=spec.underlying_exchange,
                        currency="USD")
    return Contract(secType="STK", symbol=root, exchange="SMART", currency="USD")


def option_contract(symbol: str) -> Any:
    p = parse_occ(symbol)
    spec = INDEX_OPTIONS.get(p.root)
    c = Contract(secType="OPT", symbol=p.root, lastTradeDateOrContractMonth=p.ymd, strike=float(p.strike),
                 right=p.right, multiplier="100", exchange="SMART", currency="USD")
    if spec is not None:
        c.tradingClass = spec.trading_class
    return c


def bag_contract(underlying: str, legs: list[tuple[int, int, str]], *, exchange: str = "SMART") -> Any:
    """legs: (conId, ratio, "BUY"|"SELL"). The BAG and every leg route to `exchange`."""
    if not legs:
        raise ContractError("a combo needs legs")
    return Contract(secType="BAG", symbol=underlying, exchange=exchange, currency="USD",
                    comboLegs=[ComboLeg(conId=c, ratio=r, action=a, exchange=exchange) for c, r, a in legs])


class ConIdCache:
    """OCC symbol -> conId. Filled only from qualified contracts whose localSymbol
    (normalised) equals the OCC symbol we asked for, so a wrong match never caches."""

    def __init__(self) -> None:
        self._by_occ: dict[str, int] = {}
        self._details: dict[int, Any] = {}
        self._us_equity: set[str] = set()

    def get(self, occ: str) -> int | None:
        return self._by_occ.get(occ)

    def put(self, occ: str, con_id: int) -> None:
        if con_id <= 0:
            raise ContractError(f"bad conId for {occ}")
        self._by_occ[occ] = con_id

    async def resolve(self, ib: Any, symbols: list[str]) -> dict[str, int]:
        missing = [s for s in dict.fromkeys(symbols) if s not in self._by_occ]
        if missing:
            wanted = [option_contract(s) for s in missing]
            got = await asyncio.wait_for(ib.qualifyContractsAsync(*wanted), REQUEST_TIMEOUT_S)
            for sym, c in zip(missing, got or [], strict=False):
                if c is None or not getattr(c, "conId", 0):
                    continue
                local = occ_from_local_symbol(getattr(c, "localSymbol", ""))
                if local and local != sym:
                    raise ContractError(f"IBKR qualified {sym} as {local}")
                self.put(sym, int(c.conId))
        out = {s: self._by_occ[s] for s in symbols if s in self._by_occ}
        unresolved = [s for s in symbols if s not in out]
        if unresolved:
            raise ContractError(f"no IBKR contract for {', '.join(unresolved)}")
        return out

    async def details(self, ib: Any, con_id: int) -> Any:
        """ContractDetails for one qualified conId (cached once found; None if unknown).
        https://www.interactivebrokers.com/docs/tws-api/ref/contract-details"""
        if con_id not in self._details:
            rows = await asyncio.wait_for(ib.reqContractDetailsAsync(Contract(conId=int(con_id))), REQUEST_TIMEOUT_S)
            hit = next((r for r in rows or [] if getattr(getattr(r, "contract", None), "conId", 0) == con_id), None)
            if hit is None:
                return None  # not cached: a later call may succeed
            self._details[con_id] = hit
        return self._details[con_id]

    async def us_equity_underlying(self, ib: Any, root: str) -> bool:
        """Positive proof that `root` is a US-listed stock/ETF at IBKR: its STK/SMART/USD
        ContractDetails resolve to one conId (ETFs report secType STK). Cached once proved.
        https://www.interactivebrokers.com/docs/tws-api/ref/contract-details"""
        if root in self._us_equity:
            return True
        rows = await asyncio.wait_for(ib.reqContractDetailsAsync(
            Contract(secType="STK", symbol=root, exchange="SMART", currency="USD")), REQUEST_TIMEOUT_S)
        hits = {int(getattr(getattr(r, "contract", None), "conId", 0) or 0) for r in rows or []
                if getattr(getattr(r, "contract", None), "secType", "") == "STK"
                and getattr(getattr(r, "contract", None), "currency", "") == "USD"
                and getattr(getattr(r, "contract", None), "symbol", "") == root}
        if len(hits) == 1 and 0 not in hits:
            self._us_equity.add(root)
            return True
        return False

    @staticmethod
    def exchanges_of(details: Any) -> frozenset[str]:
        raw = str(getattr(details, "validExchanges", "") or "")
        return frozenset(x.strip().upper() for x in raw.split(",") if x.strip())


def index_settlement_proof(symbol: str, details: Any) -> tuple[bool, str]:
    """(proved, reason) that an index option leg is the PM-settled, European, cash-settled
    series (I20). `details` is an ib_async ContractDetails for exactly this OCC symbol.

    Evidence used (all must hold): settlementMethod, when the client populates it, equals
    Cash (https://www.interactivebrokers.com/docs/tws-api/ref/contract-details); known root in INDEX_OPTIONS; qualified localSymbol
    equals `symbol`; tradingClass equals the spec's PM class; underSecType IND;
    multiplier 100; realExpirationDate equals the OCC expiry; lastTradeTime, when given,
    is in the afternoon (AM-settled series stop trading the day before). European style
    and cash settlement are the Cboe product spec for that trading class:
    https://www.cboe.com/tradable-products/sp-500/xsp-options/ . The PM/AM reading of
    lastTradeTime is a first-contact check (ASSUMPTIONS.md); a ticker alone never proves.
    """
    try:
        p = parse_occ(symbol)
    except ContractError as e:
        return False, str(e)
    spec = INDEX_OPTIONS.get(p.root)
    if spec is None:
        return False, f"{p.root} is not a known cash-settled index option"
    c = getattr(details, "contract", None)
    if c is None:
        return False, "no contract details"
    if occ_from_local_symbol(getattr(c, "localSymbol", "")) != symbol:
        return False, "details are for a different series"
    if getattr(c, "tradingClass", "") != spec.trading_class:
        return False, f"trading class {getattr(c, 'tradingClass', '')!r} is not {spec.trading_class}"
    if getattr(details, "underSecType", "") != spec.underlying_sec_type:
        return False, "underlying is not an index"
    if str(getattr(c, "multiplier", "")) != str(spec.multiplier):
        return False, "multiplier differs"
    method = str(getattr(details, "settlementMethod", "") or "")
    if method and method.lower() != spec.settlement:
        return False, f"settlementMethod {method} is not {spec.settlement}"
    real = str(getattr(details, "realExpirationDate", "") or "")
    if real != p.ymd:
        return False, f"real expiration {real or 'missing'} differs from {p.ymd}"
    ltt = str(getattr(details, "lastTradeTime", "") or "")
    hhmm = ltt.split(" ")[-1].replace(":", "")[:4]
    if hhmm and hhmm.isdigit() and int(hhmm) < 1200:
        return False, f"last trade time {ltt} looks AM-settled"
    return True, "pm/european/cash proved"
