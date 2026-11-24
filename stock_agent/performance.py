"""Performance from broker truth (pure helpers + the daily close step).

Headline numbers come from live broker equity against the money actually put
in (cash flows), never from the legacy JSON curve or legacy realised P&L.

* Day P&L       = equity - previous trusted close mark (not Alpaca ``last_equity``,
                  which can omit positions).
* Total return  = (equity - net deposits) / net deposits.
* TWR           = chained daily returns between close marks, each adjusted for
                  the cash flows dated inside that interval.
* Drawdown      = equity / high-water mark of close marks - 1 (starts fresh at
                  cut-over: legacy marks are never used).
* Realised P&L  = FIFO over broker FILL activities (stop fills included), with
                  options expiry/assignment/exercise closing the option at zero;
                  dividends and fees reported separately.

``close_session`` is the only function with side effects: it records the close
mark and journals ``performance.close`` and ``shadow.stop`` rows. It never
places orders and never blocks trading; shadow-stop problems become warnings.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from .ledger import BookSnapshot, CashFlow, EquityMark, Ledger

logger = logging.getLogger(__name__)

ZERO = Decimal("0")
DEPOSIT_KINDS = frozenset({"JNLC", "CSD", "CSW", "JNL"})
OPTION_CLOSE_AT_ZERO = frozenset({"OPEXP", "OPASN", "OPEXC", "OPXRC"})
# Closed positions keep being replayed (as "what if still held") for this many calendar
# days after the close, so the 20-session post-stop check can mature (20 sessions plus
# weekends/holidays fits comfortably inside 45 calendar days).
SHADOW_RECENT_DAYS = 45
SHADOW_POST_STOP_SESSIONS = 20

DailyBars = Callable[[str, date, date], Awaitable[Sequence[Any]]]


def _d(x: Any) -> Decimal | None:
    if x is None or x == "":
        return None
    try:
        v = Decimal(str(x))
    except (InvalidOperation, ValueError):
        return None
    return v if v.is_finite() else None


def _pct(num: Decimal, den: Decimal) -> Decimal | None:
    return None if not den else (num / den * 100).quantize(Decimal("0.0001"))


# ------------------------------------------------------------------ pure
def previous_close(marks: Sequence[EquityMark], before: date) -> EquityMark | None:
    prior = [m for m in marks if m.quality == "close" and m.session_date < before]
    return max(prior, key=lambda m: m.session_date) if prior else None


def flows_between(flows: Iterable[CashFlow], after: date, through: date) -> Decimal:
    """External deposits/withdrawals dated in ``(after, through]`` (the interval-end convention)."""
    return sum((f.amount for f in flows if f.kind in DEPOSIT_KINDS and after < f.date <= through), ZERO)


def day_pnl(marks: Sequence[EquityMark], equity: Decimal, session_date: date,
            flows: Iterable[CashFlow] = ()) -> tuple[Decimal | None, Decimal | None]:
    """(P&L, %) versus the previous trusted close mark; (None, None) if there is none.

    External cash flows dated after the previous close and on/before ``session_date``
    are removed, so a deposit is never reported as a gain (same convention as ``twr``)."""
    prev = previous_close(marks, session_date)
    if prev is None:
        return None, None
    pnl = equity - prev.equity - flows_between(flows, prev.session_date, session_date)
    return pnl, _pct(pnl, prev.equity)


def net_deposits(flows: Iterable[CashFlow], through: date | None = None) -> Decimal:
    return sum((f.amount for f in flows if f.kind in DEPOSIT_KINDS and (through is None or f.date <= through)),
               ZERO)


def twr(marks: Sequence[EquityMark], flows: Sequence[CashFlow]) -> Decimal | None:
    """Time-weighted return in % over close marks, flows assumed at the interval end."""
    closes = sorted((m for m in marks if m.quality == "close"), key=lambda m: m.session_date)
    if len(closes) < 2:
        return None
    growth = Decimal(1)
    for a, b in zip(closes, closes[1:], strict=False):
        f = sum((x.amount for x in flows if x.kind in DEPOSIT_KINDS and a.session_date < x.date <= b.session_date),
                ZERO)
        if a.equity <= 0:
            return None
        growth *= (b.equity - f) / a.equity
    return ((growth - 1) * 100).quantize(Decimal("0.0001"))


def drawdown(marks: Sequence[EquityMark], equity: Decimal | None = None) -> tuple[Decimal | None, Decimal | None]:
    """(drawdown %, high-water mark) from close marks (and today's equity if given)."""
    vals = [m.equity for m in marks if m.quality == "close"]
    if equity is not None:
        vals.append(equity)
    if not vals:
        return None, None
    hwm = max(vals)
    cur = vals[-1] if equity is None else equity
    return (_pct(cur - hwm, hwm) if hwm > 0 else None), hwm


def _is_option(symbol: str) -> bool:
    return len(symbol) > 10 and symbol[-9] in "CP" and symbol[-8:].isdigit()


@dataclass
class Realised:
    by_symbol: dict[str, Decimal] = field(default_factory=dict)
    total: Decimal = ZERO
    dividends: Decimal = ZERO
    fees: Decimal = ZERO
    unmatched: list[str] = field(default_factory=list)   # closes with no opening lot in the history
    # one row per closing match: (symbol, activity transaction_time, realised P&L of that lot)
    lots: list[tuple[str, str, Decimal]] = field(default_factory=list)
    # live (IBKR fills carry ``commission``): commissions in USD, already inside the P&L above
    # (opening fee in the lot's cost, closing fee off the proceeds). Provisional orders are
    # charged the schedule minimum until the commission report lands; a non-USD fee with no
    # broker rate is never added as USD (lead rulings).
    commissions: Decimal = ZERO
    provisional_orders: list[str] = field(default_factory=list)
    unknown_currencies: list[str] = field(default_factory=list)

    @property
    def commissions_final(self) -> bool:
        return not self.provisional_orders

    def between(self, symbol: str, start: datetime | None = None, end: datetime | None = None) -> Decimal | None:
        """Realised P&L of ``symbol`` lots closed in ``[start, end]`` (None if none closed).

        Use this for one position or one period; ``by_symbol`` is lifetime and must not
        be re-used for every close of a symbol that was traded more than once."""
        hits = [pnl for sym, ts, pnl in self.lots if sym == symbol and _in_window(ts, start, end)]
        return sum(hits, ZERO) if hits else None


def _ts(x: Any) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(x).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _in_window(ts: str, start: datetime | None, end: datetime | None) -> bool:
    t = _ts(ts)
    if t is None:
        return False
    return (start is None or t >= start) and (end is None or t <= end)


# Provisional per-order minimum until the commission report lands (lead ruling 2/1).
# IBKR fixed-rate US stock minimum per order:
# https://www.interactivebrokers.com/en/pricing/commissions-stocks.php (ASSUMPTIONS D-10).
FX_MAX_AGE = timedelta(days=3)


def live_min_stock_fee_per_order() -> Decimal:
    import os
    return _d(os.getenv("LIVE_MIN_STOCK_FEE_PER_ORDER_USD", "1.00")) or Decimal("1.00")


def _fill_fees(acts: Sequence[dict], fx_to_usd: Mapping[str, Any] | None, out: Realised) -> dict[str, Decimal]:
    """USD commission per FILL activity id, only for fills that carry a ``commission`` key
    (IBKR shape; Alpaca fills have none and stay fee-free here). Missing report or a
    non-USD fee with no broker rate -> the order is charged the provisional minimum once."""
    from .options_ledger import LIVE_MIN_FEE_PER_LEG_USD
    fees: dict[str, Decimal] = {}
    pending: dict[str, list[dict]] = {}
    for a in acts:
        if a.get("activity_type") != "FILL" or "commission" not in a:
            continue
        aid, fee = str(a.get("id") or ""), a.get("commission")
        ccy = str(a.get("commission_currency") or "USD").upper()
        v = _d(fee) if fee is not None else None
        if v is not None and ccy != "USD":
            raw = (fx_to_usd or {}).get(ccy)
            rate = _d(getattr(raw, "usd_per_unit", raw)) if raw is not None else None
            at, when = getattr(raw, "at", None), _ts(a.get("transaction_time"))
            if rate is not None and isinstance(at, datetime) and when is not None \
                    and abs(at - when) > FX_MAX_AGE:
                rate = None       # a rate from a different time is not this fill's: stay provisional
            if rate is None or rate <= 0:
                if ccy not in out.unknown_currencies:
                    out.unknown_currencies.append(ccy)
                v = None
            else:
                v = v * rate
        if v is None:
            pending.setdefault(str(a.get("order_id") or aid), []).append(a)
            fees[aid] = ZERO
        else:
            fees[aid] = abs(v)
    for oid, fs in pending.items():
        sym = str(fs[0].get("symbol") or "")
        floor = Decimal(str(LIVE_MIN_FEE_PER_LEG_USD)) if _is_option(sym) else live_min_stock_fee_per_order()
        known = sum((fees[str(f.get("id") or "")] for f in fs), ZERO)
        if known < floor:
            fees[str(fs[0].get("id") or "")] += floor - known
        out.provisional_orders.append(oid)
    out.commissions = sum(fees.values(), ZERO)
    return fees


def realised_fifo(activities: Iterable[dict], *, fx_to_usd: Mapping[str, Any] | None = None) -> Realised:
    """FIFO realised P&L from broker activities (oldest first is not required).

    Long and short lots are both supported; options use a multiplier of 100.
    OPEXP/OPASN/OPEXC close the option leg at zero (the stock side of an
    assignment arrives as its own OPTRD/FILL and is handled as a trade).
    Live fills with ``commission`` are charged it (``fx_to_usd``: broker rate per currency).
    Recomputed from the stored fills each time, so a corrected execution re-scores.
    """
    acts = sorted(activities, key=lambda a: (str(a.get("transaction_time") or a.get("date") or ""),
                                             str(a.get("id") or "")))
    lots: dict[str, deque[list[Decimal]]] = defaultdict(deque)   # symbol -> [qty(signed), price, fee/unit]
    out = Realised()
    fees = _fill_fees(acts, fx_to_usd, out)

    def trade(sym: str, qty: Decimal, price: Decimal, ts: str = "", fee: Decimal = ZERO) -> None:
        mult = Decimal(100) if _is_option(sym) else Decimal(1)
        q = lots[sym]
        remaining = qty
        per_unit_fee = fee / abs(qty) if qty else ZERO
        while remaining != 0 and q and (q[0][0] > 0) != (remaining > 0):
            lot = q[0]
            take = min(abs(remaining), abs(lot[0]))
            sign = Decimal(1) if lot[0] > 0 else Decimal(-1)          # closing a long (+) or a short (-)
            pnl = (price - lot[1]) * take * sign * mult - (lot[2] + per_unit_fee) * take
            out.by_symbol[sym] = out.by_symbol.get(sym, ZERO) + pnl
            out.total += pnl
            out.lots.append((sym, ts, pnl))
            lot[0] -= take * sign
            remaining += take * sign
            if lot[0] == 0:
                q.popleft()
        if remaining != 0:
            q.append([remaining, price, per_unit_fee])

    for a in acts:
        t = a.get("activity_type")
        sym = str(a.get("symbol") or "")
        when = str(a.get("transaction_time") or a.get("date") or "")
        if t in ("FILL", "OPTRD"):
            qty, price = _d(a.get("qty")), _d(a.get("price"))
            if not sym or qty is None or price is None:
                continue
            side = str(a.get("side") or "")
            signed = (-abs(qty) if side.startswith("sell") else abs(qty)) if t == "FILL" or side else qty
            trade(sym, signed, price, when, fees.get(str(a.get("id") or ""), ZERO))
        elif t in OPTION_CLOSE_AT_ZERO and sym:
            held = sum((lot[0] for lot in lots[sym]), ZERO)
            if held == 0:
                out.unmatched.append(f"{t} {sym}")
                continue
            trade(sym, -held, ZERO, when)
        elif t == "DIV":
            out.dividends += _d(a.get("net_amount")) or ZERO
        elif t == "FEE":
            out.fees += _d(a.get("net_amount")) or ZERO
    return out


# ------------------------------------------------------- margin interest
# Broker interest activity codes (trading-api.json ActivityType): INT "Interest
# (credit/margin)", INTNRA / INTTW withholding adjustments. Sign of net_amount is not
# specified by the docs (unverified): a negative INT is treated as margin interest
# charged, a positive one as credit interest received.
INTEREST_TYPES = frozenset({"INT", "INTNRA", "INTTW"})
DEFAULT_MARGIN_RATE = Decimal("0.065")   # Alpaca non-elite, docs.alpaca.markets/us/docs/margin-and-short-selling
INTEREST_DAY_BASIS = Decimal(360)


def margin_rate(config: Any = None) -> Decimal:
    """Annual rate as a fraction. ``MARGIN_INTEREST_RATE_PCT`` may be 6.5 or 0.065."""
    v = _d(getattr(config, "MARGIN_INTEREST_RATE_PCT", None)) if config is not None else None
    if v is None or v < 0:
        return DEFAULT_MARGIN_RATE
    return v / 100 if v > 1 else v


@dataclass(frozen=True)
class InterestDay:
    session_date: date     # close whose overnight debit balance accrues
    debit: Decimal         # borrowed = max(0, -cash) at that close
    days: int              # calendar days charged (Friday close -> 3)
    amount: Decimal        # ESTIMATED cost (positive = money owed)


@dataclass
class InterestSeries:
    """Estimated margin interest by close, plus real broker postings.

    Broker-reported equity is never changed. ``unposted(d)`` is the estimated interest
    accrued before ``d`` that the broker has not posted yet (estimates on or after the
    latest real posting). Subtracting it gives "after estimated borrowing cost"; once a
    real posting exists its cost is already inside broker equity, so the estimates it
    covers are dropped (no double count)."""

    rate: Decimal
    estimated: list[InterestDay] = field(default_factory=list)
    postings: list[tuple[date, Decimal]] = field(default_factory=list)   # (date, cost>0) charged
    credits: Decimal = ZERO                                              # interest received / adjustments

    def _last_posting(self, d: date) -> date | None:
        ps = [p for p, _ in self.postings if p <= d]
        return max(ps) if ps else None

    def unposted(self, d: date) -> Decimal:
        last = self._last_posting(d)
        return sum((e.amount for e in self.estimated
                    if e.session_date < d and (last is None or e.session_date >= last)), ZERO)

    def actual_cost(self, start: date | None, end: date) -> Decimal:
        return sum((c for p, c in self.postings if (start is None or p > start) and p <= end), ZERO)

    def period_cost(self, start: date | None, end: date) -> Decimal:
        """Borrowing cost in ``(start, end]``: real postings plus the change in unposted estimate."""
        base = self.unposted(start) if start is not None else ZERO
        return self.actual_cost(start, end) + self.unposted(end) - base

    @property
    def basis(self) -> str:
        if self.postings and self.estimated:
            return "mixed"
        return "actual" if self.postings else ("estimated" if self.estimated else "none")


def _next_weekday_gap(d: date) -> int:
    n = d + timedelta(days=1)
    while n.weekday() >= 5:
        n += timedelta(days=1)
    return (n - d).days


def margin_interest(marks: Sequence[EquityMark], activities: Iterable[dict], *,
                    rate: Decimal = DEFAULT_MARGIN_RATE) -> InterestSeries:
    """Build the interest series from trusted close marks and broker activities.

    Daily estimate = overnight debit balance x rate / 360, charged for the calendar days
    until the next close mark (or next weekday for the latest close; holidays then count
    from the next mark). Uses the close-mark cash (trade-date), an approximation of the
    broker's settlement-date debit balance."""
    out = InterestSeries(rate=rate)
    closes = sorted((m for m in marks if m.quality == "close" and m.cash is not None), key=lambda m: m.session_date)
    for m, nxt in zip(closes, [*closes[1:], None], strict=False):
        debit = max(ZERO, -(m.cash or ZERO))
        if debit <= 0:
            continue
        days = (nxt.session_date - m.session_date).days if nxt is not None else _next_weekday_gap(m.session_date)
        days = max(1, min(days, 5))
        out.estimated.append(InterestDay(m.session_date, debit, days,
                                         (debit * rate * days / INTEREST_DAY_BASIS).quantize(Decimal("0.01"))))
    seen: set[str] = set()
    for a in activities:
        t = a.get("activity_type")
        if t not in INTEREST_TYPES:
            continue
        aid = str(a.get("id") or "")
        if aid and aid in seen:
            continue
        seen.add(aid)
        amt = _d(a.get("net_amount"))
        d = _as_date(a.get("date") or a.get("transaction_time"))
        if amt is None or d is None:
            continue
        if t == "INT" and amt < 0:
            out.postings.append((d, -amt))
        else:
            out.credits += amt
    out.postings.sort()
    return out


def after_cost_marks(marks: Sequence[EquityMark], series: InterestSeries) -> list[EquityMark]:
    """Close marks with the unposted estimated interest removed (broker marks untouched)."""
    from dataclasses import replace as _replace

    return [_replace(m, equity=m.equity - series.unposted(m.session_date)) if m.quality == "close" else m
            for m in marks]


def average_leverage(marks: Sequence[EquityMark], start: date | None = None,
                     end: date | None = None) -> Decimal | None:
    """Mean of close-mark leverage (long stock value / equity) over [start, end]."""
    vals = [m.leverage for m in marks if m.quality == "close" and m.leverage is not None
            and (start is None or m.session_date >= start) and (end is None or m.session_date <= end)]
    return (sum(vals, ZERO) / len(vals)).quantize(Decimal("0.01")) if vals else None


# ------------------------------------------------------------ shadow stops
def _anchor_key(r: dict) -> str:
    return str(r.get("fill_id") or r.get("order_id") or
               f"{r.get('position_id')}:{r.get('session_date')}:{r.get('fill_price')}:{r.get('qty')}")


def _as_date(x: Any) -> date | None:
    if isinstance(x, date) and not isinstance(x, datetime):
        return x
    if isinstance(x, datetime):
        return x.date()
    try:
        return date.fromisoformat(str(x)[:10])
    except ValueError:
        return None


def _bar(b: Any):
    from .risk_manager import ShadowDailyBar

    g = b.get if isinstance(b, dict) else (lambda k, d=None: getattr(b, k, d))
    sd = _as_date(g("session_date") or g("date") or g("timestamp") or g("t"))
    vals = [_d(g(k) if g(k) is not None else g(k[0])) for k in ("open", "high", "low", "close")]
    if sd is None or any(v is None for v in vals):
        return None
    return ShadowDailyBar(session_date=sd, open=vals[0], high=vals[1], low=vals[2], close=vals[3])


SHADOW_BASIS_MARGIN = Decimal("0.02")


async def shadow_stops(ledger: Ledger, session_date: date, daily_bars: DailyBars,
                       warnings: list[str]) -> int:
    """Journal one ``shadow.stop`` row per anchor per completed session (idempotent)."""
    from .risk_manager import ShadowEntryAnchor, shadow_stop_results

    done: dict = ledger.store.kv_get("shadow.stop.done", {}) or {}
    open_ids = {m.position_id for m in ledger.all_open_meta()}
    since = (session_date - timedelta(days=SHADOW_RECENT_DAYS)).isoformat()
    closed = {r["position_id"]: _as_date(r["closed_at"]) for r in ledger.store.query(
        "SELECT position_id, closed_at FROM positions_meta WHERE closed_at IS NOT NULL AND closed_at>=?", (since,))}
    rows = 0
    for r in ledger.journal.read(kinds={"entry.filled"}):
        pid = r.get("position_id")
        if not pid and r.get("intent_id"):
            hit = ledger.store.query("SELECT position_id FROM positions_meta WHERE entry_intent_id=?"
                                     " ORDER BY opened_at DESC LIMIT 1", (r["intent_id"],))
            pid = hit[0][0] if hit else None
        if pid not in open_ids and pid not in closed:
            continue
        key = _anchor_key(r)
        # replay through today even after the position closed (bounded by SHADOW_RECENT_DAYS):
        # the post-stop comparison needs sessions AFTER the stop/close
        end = session_date
        if done.get(key) and done[key] >= end.isoformat():
            continue
        try:
            anchor = ShadowEntryAnchor(
                position_id=str(pid), symbol=str(r["symbol"]), session_date=_as_date(r["session_date"]),
                fill_price=Decimal(str(r["fill_price"])), qty=Decimal(str(r["qty"])),
                stop_fraction=Decimal(str(r["stop_fraction"])),
                stop_price=_d(r.get("stop_price")), atr=_d(r.get("atr")), source=str(r.get("source") or ""))
            if anchor.session_date is None or anchor.session_date >= end:
                continue
            raw = await daily_bars(anchor.symbol, anchor.session_date, end)
            bars = sorted((b for b in (_bar(x) for x in raw or ()) if b and b.session_date <= end),
                          key=lambda b: b.session_date)
            if not bars or bars[-1].session_date != end:
                # the provider has not published the bar for ``end`` yet: retry at a later close
                warnings.append(f"shadow stop {anchor.symbol}: no completed bar for {end.isoformat()} yet")
                continue
            entry_bar = next((b for b in bars if b.session_date == anchor.session_date), None)
            if entry_bar is None:
                warnings.append(f"shadow stop {anchor.symbol}: no entry-day bar; price basis unchecked")
            elif not (Decimal(str(entry_bar.low)) * (1 - SHADOW_BASIS_MARGIN) <= anchor.fill_price
                      <= Decimal(str(entry_bar.high)) * (1 + SHADOW_BASIS_MARGIN)):
                # split-adjusted bars on a different basis from the raw fill (e.g. a later split):
                # a replay would write false exits, so record why and stop replaying this anchor
                ledger.journal.append("shadow.stop.skipped", anchor=key, position_id=pid, symbol=anchor.symbol,
                                      entry_session=anchor.session_date, reason="price_basis_mismatch",
                                      fill_price=anchor.fill_price, entry_low=entry_bar.low,
                                      entry_high=entry_bar.high)
                warnings.append(f"shadow stop {anchor.symbol}: fill outside entry-day adjusted range; skipped")
                done[key] = "9999-12-31"
                continue
            results = shadow_stop_results(anchor, bars)
        except Exception as e:  # never let analysis break the close job
            warnings.append(f"shadow stop {r.get('symbol')}: {type(e).__name__}: {e}")
            continue
        if not results:
            continue
        ledger.journal.append("shadow.stop", anchor=key, position_id=pid, symbol=anchor.symbol,
                              entry_session=anchor.session_date, through_session=end,
                              closed=pid in closed, results=[{
                                  "variant": x.variant, "stopped": x.stopped, "exit_session": x.exit_session,
                                  "price": x.price, "return_fraction": x.return_fraction, "pnl": x.pnl,
                                  "through_session": x.through_session,
                                  # completed trading sessions (from the bar calendar) after the exit
                                  "sessions_after_exit": (sum(1 for b in bars if x.exit_session < b.session_date
                                                              <= x.through_session)
                                                          if x.exit_session is not None else None)}
                                 for x in results])
        done[key] = end.isoformat()
        rows += 1
    ledger.store.kv_set("shadow.stop.done", done)
    return rows


# --------------------------------------------------------------- close job
@dataclass
class CloseReport:
    session_date: date
    equity: Decimal
    day_pnl: Decimal | None
    day_pnl_pct: Decimal | None
    total_return_pct: Decimal | None
    twr_pct: Decimal | None
    drawdown_pct: Decimal | None
    hwm: Decimal | None
    deposits: Decimal
    realised_pnl: Decimal
    dividends: Decimal
    fees: Decimal
    shadow_rows: int = 0
    warnings: list[str] = field(default_factory=list)
    # margin (A13j): borrowing itself never changes equity; costs are reported separately
    borrowed: Decimal = ZERO
    leverage: Decimal | None = None
    margin_excess_pct: Decimal | None = None
    interest_unposted_est: Decimal = ZERO      # estimated interest accrued, not yet posted by the broker
    interest_posted: Decimal = ZERO            # real broker margin-interest postings to date
    twr_after_cost_pct: Decimal | None = None
    # I27: set while an unexplained cash move holds performance attribution (never trading)
    attribution_held: dict | None = None
    commissions_provisional: bool = False


async def close_session(ledger: Ledger, snapshot: BookSnapshot, session_date: date, *,
                        daily_bars: DailyBars | None = None, replace_mark: bool = False,
                        mark_extra: Mapping[str, Any] | None = None) -> CloseReport:
    """Daily close: record the trusted close mark, compute and journal performance.

    Idempotent: calling again for a session that already has a close mark keeps
    that mark and does not journal ``performance.close`` again (it only catches up
    shadow stops), unless ``replace_mark=True``."""
    warnings: list[str] = []
    marks_before = ledger.equity_marks("close")
    existing = next((m for m in marks_before if m.session_date == session_date), None)
    retry = existing is not None and not replace_mark
    if retry:
        # a later retry (e.g. close + 16 min for bars): keep the recorded close, only catch up shadows
        equity = existing.equity
        quality = "close"
    else:
        equity = Decimal(str(snapshot.equity))
        quality = "close" if snapshot.quality == "live" else "indicative"
        if quality != "close":
            warnings.append(f"snapshot quality {snapshot.quality}: mark stored as indicative")
        ledger.record_equity_mark(session_date, quality, snapshot, extra=mark_extra)
    flows = ledger.cash_flows()
    pnl, pnl_pct = day_pnl(marks_before, equity, session_date, flows)
    marks = ledger.equity_marks("close")
    dep = net_deposits(flows, session_date)
    dd, hwm = drawdown(marks)
    acts = [json.loads(r[0]) for r in ledger.store.query("SELECT raw_json FROM broker_activities")]
    real = realised_fifo(acts, fx_to_usd=getattr(getattr(snapshot, "margin_capacity", None), "fx_to_usd", None))
    if real.unmatched:
        warnings.append(f"{len(real.unmatched)} option close events without an opening lot in history")
    if real.provisional_orders:
        warnings.append(f"{len(real.provisional_orders)} order(s) on provisional commissions")
    from .cash_flows import performance_hold
    held = performance_hold(ledger.store)
    if held:
        warnings.append("performance attribution held: unexplained cash move "
                        f"(about USD {held.get('residual')}) since {held.get('since')}")
    rep = CloseReport(session_date=session_date, equity=equity, day_pnl=pnl, day_pnl_pct=pnl_pct,
                      total_return_pct=_pct(equity - dep, dep) if dep > 0 else None,
                      twr_pct=twr(marks, flows), drawdown_pct=dd, hwm=hwm, deposits=dep,
                      realised_pnl=real.total, dividends=real.dividends, fees=real.fees, warnings=warnings,
                      attribution_held=held, commissions_provisional=bool(real.provisional_orders))
    interest = margin_interest(marks, acts, rate=margin_rate(getattr(ledger, "config", None)))
    mark_today = next((m for m in marks if m.session_date == session_date), None)
    cash = mark_today.cash if mark_today is not None and mark_today.cash is not None else snapshot.cash
    long_mv = mark_today.long_mv if mark_today is not None and mark_today.long_mv is not None else snapshot.long_mv
    rep.borrowed = max(ZERO, -Decimal(str(cash)))
    rep.leverage = (Decimal(str(long_mv)) / equity).quantize(Decimal("0.0001")) if equity > 0 else None
    mm = getattr(snapshot, "maintenance_margin", None)
    rep.margin_excess_pct = _pct(equity - mm, equity) if mm is not None and equity > 0 else None
    rep.interest_unposted_est = interest.unposted(session_date)
    rep.interest_posted = interest.actual_cost(None, session_date)
    rep.twr_after_cost_pct = twr(after_cost_marks(marks, interest), flows)
    if daily_bars is not None:
        try:
            rep.shadow_rows = await shadow_stops(ledger, session_date, daily_bars, warnings)
        except Exception as e:
            warnings.append(f"shadow stops skipped: {type(e).__name__}: {e}")
    if retry:
        return rep
    ledger.journal.append("performance.close", session_date=session_date, equity=equity, day_pnl=pnl,
                          day_pnl_pct=pnl_pct, total_return_pct=rep.total_return_pct, twr_pct=rep.twr_pct,
                          drawdown_pct=dd, hwm=hwm, deposits=dep, realised_pnl=real.total,
                          dividends=real.dividends, fees=real.fees, quality=quality,
                          borrowed=rep.borrowed, leverage=rep.leverage, margin_excess_pct=rep.margin_excess_pct,
                          interest_unposted_est=rep.interest_unposted_est, interest_posted=rep.interest_posted,
                          interest_basis=interest.basis, twr_after_cost_pct=rep.twr_after_cost_pct,
                          shadow_rows=rep.shadow_rows, warnings=warnings)
    return rep


__all__ = ["CloseReport", "InterestDay", "InterestSeries", "Realised", "after_cost_marks", "average_leverage",
           "margin_interest", "margin_rate", "close_session", "day_pnl", "drawdown", "flows_between", "net_deposits", "previous_close",
           "realised_fifo", "shadow_stops", "twr"]
