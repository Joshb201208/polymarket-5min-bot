"""DataSource over the ORATS cache (no network once pulled).

Field names are the documented ones (https://orats.com/docs/historical-data-api.md):
- `/hist/dailies`: tradeDate, clsPx, unadjClsPx. Chain strikes and `stockPrice` are
  unadjusted, so closes, moving averages and expiry settlement use `unadjClsPx`;
  a moving-average window that crosses a split (`/hist/splits` splitDate) is None,
  which closes every trend gate for that window.
- `/hist/ivrank`: tradeDate, iv. Our own 1-year percentile uses iv on t-252..t-1
  only (ORATS `ivPct1y` may include day t; we do not rely on its window).
- `/hist/cores`: atmFcstIvM1..M4 with dtExM1..M4 (ATM forecast vol by expiry),
  divDate/divAmt (next dividend as known that day).
- `/hist/earnings`: earnDate (all actual dates; conservative, see PROXIES).
Vol fields arrive in percent or decimal; `as_decimal` normalises.
"""

from __future__ import annotations

import bisect
from collections.abc import Iterable, Sequence
from datetime import date

from stock_agent.options_backtest.families import Features
from stock_agent.options_backtest.normalize import Chain, _d, as_decimal, by_date, earnings_dates, rows_to_chains
from stock_agent.options_backtest.orats_hist import OratsHistClient

CALENDAR_TICKER = "SPY"


def percentile_rank(history: Sequence[float], value: float) -> float | None:
    if len(history) < 200:
        return None
    return sum(1 for h in history if h < value) / len(history)


def moving_average(closes: Sequence[float], n: int) -> float | None:
    return sum(closes[-n:]) / n if len(closes) >= n else None


class SeriesFeatures:
    """Features from per-day series. Pure: built from rows, testable without the cache."""

    def __init__(self, dailies: Iterable[dict], ivrank: Iterable[dict] = (), cores: Iterable[dict] = (),
                 earnings: Iterable[dict] = (), splits: Iterable[dict] = ()):
        self.closes = by_date(dailies, "unadjClsPx")
        self.days = sorted(self.closes)
        self.iv = by_date(ivrank, "iv", convert=lambda v: as_decimal(v) or 0.0)
        self.iv_days = sorted(self.iv)
        self.cores = {_d(r["tradeDate"]): r for r in cores}
        self.earn = tuple(d for d, _ in earnings_dates(earnings))
        self.splits = sorted(_d(r["splitDate"]) for r in splits if r.get("splitDate"))

    def _split_between(self, lo: date, hi: date) -> bool:
        i = bisect.bisect_right(self.splits, lo)
        return i < len(self.splits) and self.splits[i] <= hi

    def at(self, day: date) -> Features | None:
        i = bisect.bisect_right(self.days, day)
        if i == 0 or self.days[i - 1] != day:
            return None
        closes = [self.closes[d] for d in self.days[:i]]

        def ma(n: int) -> float | None:
            if len(closes) < n or self._split_between(self.days[i - n], day):
                return None
            return moving_average(closes, n)

        ma50 = ma(50)
        below = 0
        if ma50 is not None:
            for k in range(i - 1, max(i - 50, 49) - 1, -1):
                if self._split_between(self.days[k - 49], day):
                    break
                m = sum(closes[k - 49:k + 1]) / 50
                if closes[k] < m:
                    below += 1
                else:
                    break
        ret5 = None
        if i > 5 and not self._split_between(self.days[i - 6], day):
            ret5 = closes[-1] / closes[-6] - 1.0
        ivp = None
        j = bisect.bisect_left(self.iv_days, day)
        if j < len(self.iv_days) and self.iv_days[j] == day:
            hist = [self.iv[d] for d in self.iv_days[max(0, j - 252):j]]
            ivp = percentile_rank(hist, self.iv[day])
        fc: list[tuple[int, float]] = []
        divs: list[tuple[date, float]] = []
        core = self.cores.get(day)
        if core:
            for m in (1, 2, 3, 4):
                dt, v = core.get(f"dtExM{m}"), as_decimal(core.get(f"atmFcstIvM{m}"))
                if dt not in (None, "") and v:
                    fc.append((int(float(dt)), v))
            if core.get("divDate") and core.get("divAmt") not in (None, "", 0, "0"):
                divs.append((_d(core["divDate"]), float(core["divAmt"])))
        return Features(spot=closes[-1], ma20=ma(20), ma50=ma50, closes_below_ma50=below, ret5=ret5,
                        iv_pct_1y=ivp, fcst=tuple(fc), earnings=self.earn, dividends=tuple(divs))


class OratsCacheSource:
    """Offline DataSource: every read goes through the client's cache; with
    `offline=True` on the client, a missing file raises instead of fetching."""

    def __init__(self, client: OratsHistClient, tickers: Iterable[str], *, dte: str | None = "7,70"):
        self.client = client
        self.tickers = sorted(set(tickers))
        self.dte = dte
        cal = SeriesFeatures(client.series("/hist/dailies", CALENDAR_TICKER))
        self.trading_days: list[date] = cal.days
        self._series = {
            t: SeriesFeatures(client.series("/hist/dailies", t), client.series("/hist/ivrank", t),
                              client.series("/hist/cores", t), client.series("/hist/earnings", t),
                              client.series("/hist/splits", t))
            for t in self.tickers
        }
        self._chains: dict[date, dict[str, Chain]] = {}

    def _load(self, day: date) -> dict[str, Chain]:
        if day not in self._chains:
            rows = self.client.strikes(self.tickers, day, dte=self.dte)
            if len(self._chains) >= 3:  # signal day, entry day, one spare
                self._chains.pop(min(self._chains))
            self._chains[day] = {k[0]: c for k, c in rows_to_chains(rows).items()}
        return self._chains[day]

    def chain(self, ticker: str, day: date) -> Chain | None:
        return self._load(day).get(ticker)

    def features(self, ticker: str, day: date) -> Features | None:
        s = self._series.get(ticker)
        return s.at(day) if s else None

    def close(self, ticker: str, day: date) -> float | None:
        s = self._series.get(ticker)
        return s.closes.get(day) if s else None
