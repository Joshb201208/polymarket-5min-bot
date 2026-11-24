"""ORATS historical rows -> typed per-contract quotes.

ORATS traps handled here, and only here:
- one strikes row carries both the call and the put; `delta` is the CALL delta.
  Put delta = call delta - 1 (put-call delta parity, no dividends/early exercise
  adjustment; ORATS documents delta per row, not per right);
- IVs on strikes rows (`callMidIv`, `putMidIv`, `smvVol`) are decimals; `/hist/ivrank`
  `iv` and `/hist/cores` `iv30d` / `ivPctile1y` are checked on day one: a value
  above 3 is read as percent and divided by 100 (`as_decimal`), percentiles above 1
  as 0..100;
- `stockPrice` is ORATS's parity-implied price, not a real close: settlement uses
  real closes when supplied (`engine.Closes`).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any


@dataclass(frozen=True)
class OptionQuote:
    ticker: str
    trade_date: date
    expiry: date
    strike: float
    right: str  # "call" | "put"
    bid: float
    ask: float
    bid_size: int | None
    ask_size: int | None
    oi: int | None
    volume: int | None
    delta: float | None  # signed: put deltas are negative
    iv: float | None  # decimal
    spot: float

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def dte(self) -> int:
        return (self.expiry - self.trade_date).days


@dataclass
class Chain:
    ticker: str
    trade_date: date
    spot: float
    quotes: dict[tuple[date, str, float], OptionQuote]

    def expiries(self) -> list[date]:
        return sorted({k[0] for k in self.quotes})

    def side(self, expiry: date, right: str) -> list[OptionQuote]:
        return sorted((q for (e, r, _k), q in self.quotes.items() if e == expiry and r == right),
                      key=lambda q: q.strike)

    def get(self, expiry: date, right: str, strike: float) -> OptionQuote | None:
        return self.quotes.get((expiry, right, float(strike)))


def as_decimal(x: Any) -> float | None:
    if x is None or x == "":
        return None
    v = float(x)
    return v / 100.0 if v > 3.0 else v


def as_unit_pct(x: Any) -> float | None:
    if x is None or x == "":
        return None
    v = float(x)
    return v / 100.0 if v > 1.0 else v


def _d(s: str) -> date:
    return date.fromisoformat(str(s)[:10])


def _i(x: Any) -> int | None:
    return None if x is None or x == "" else int(float(x))


def _f(x: Any) -> float:
    return 0.0 if x is None or x == "" else float(x)


def rows_to_chains(rows: Iterable[Mapping[str, Any]]) -> dict[tuple[str, date], Chain]:
    grouped: dict[tuple[str, date], dict] = defaultdict(dict)
    spots: dict[tuple[str, date], float] = {}
    for r in rows:
        t, td, exp, k = str(r["ticker"]), _d(r["tradeDate"]), _d(r["expirDate"]), float(r["strike"])
        spot = float(r.get("stockPrice") or r.get("spotPrice") or 0.0)
        spots[(t, td)] = spot
        cd = r.get("delta")
        call_delta = None if cd is None or cd == "" else float(cd)
        for right, pre in (("call", "call"), ("put", "put")):
            delta = call_delta if right == "call" or call_delta is None else call_delta - 1.0
            iv = r.get(f"{pre}MidIv")
            if iv in (None, "", 0, 0.0):
                iv = r.get("smvVol")
            grouped[(t, td)][(exp, right, k)] = OptionQuote(
                ticker=t, trade_date=td, expiry=exp, strike=k, right=right,
                bid=_f(r.get(f"{pre}BidPrice")), ask=_f(r.get(f"{pre}AskPrice")),
                bid_size=_i(r.get(f"{pre}BidSize")), ask_size=_i(r.get(f"{pre}AskSize")),
                oi=_i(r.get(f"{pre}OpenInterest")), volume=_i(r.get(f"{pre}Volume")),
                delta=delta, iv=as_decimal(iv), spot=spot,
            )
    return {key: Chain(key[0], key[1], spots[key], q) for key, q in grouped.items()}


def by_date(rows: Iterable[Mapping[str, Any]], value_field: str, *, convert=float) -> dict[date, float]:
    """A per-day series from ticker-only history rows (`tradeDate` + one field)."""
    out: dict[date, float] = {}
    for r in rows:
        v = r.get(value_field)
        if v is None or v == "":
            continue
        out[_d(r["tradeDate"])] = convert(v)
    return out


def earnings_dates(rows: Iterable[Mapping[str, Any]]) -> list[tuple[date, str | None]]:
    """`/hist/earnings` -> sorted (earnDate, anncTod). anncTod as given (e.g. '0800', '1630')."""
    out = [(_d(r["earnDate"]), (str(r["anncTod"]) if r.get("anncTod") not in (None, "") else None))
           for r in rows if r.get("earnDate")]
    return sorted(set(out))
