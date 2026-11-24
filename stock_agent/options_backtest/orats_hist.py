"""Cached, metered client for the ORATS historical data API.

Docs: https://orats.com/docs/historical-data-api.md (base https://api.orats.io/datav2,
`token` query parameter, responses `{"data": [...]}`; `/hist/strikes` needs
`ticker` (<=10, comma separated) and `tradeDate`).

Rules:
- The token comes from the environment (`ORATS_API_TOKEN`), is sent only as the
  documented query parameter, and never appears in the cache key, cache files,
  log lines or exception text.
- Every response is cached on disk (gzip JSON keyed by endpoint + params) and
  never requested twice.
- A request meter persists counts per calendar month and refuses to exceed the
  configured monthly allowance or the per-run cap (`BudgetExceeded`).
- A minimum interval between live requests keeps us polite (the data API's rate
  limit is not documented; Backtest Finder documents 10/min).
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import time as _time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

BASE_URL = "https://api.orats.io/datav2"
TOKEN_ENV = "ORATS_API_TOKEN"
MAX_TICKERS_PER_REQUEST = 10

# Monthly request allowances by plan, from the brief (orats.com pricing, checked 24 Nov 2026).
PLAN_ALLOWANCE = {"delayed": 20_000, "live": 100_000, "live_intraday": 1_000_000, "all_in": 1_000_000}

Fetch = Callable[[str, Mapping[str, str]], Any]  # (endpoint, params without token) -> parsed JSON


class OratsError(RuntimeError):
    """A failed ORATS request. The message never contains the URL or token."""


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class RequestBudget:
    meter_path: Path
    monthly_allowance: int
    run_cap: int
    # stop at this share of the monthly allowance (leave room for the live desk)
    monthly_share: float = 0.80
    used_this_run: int = 0

    def _load(self) -> dict[str, int]:
        try:
            return json.loads(self.meter_path.read_text())
        except (FileNotFoundError, ValueError):
            return {}

    def used_in_month(self, month: str | None = None) -> int:
        return int(self._load().get(month or _month(), 0))

    def charge(self, n: int = 1) -> None:
        month = _month()
        counts = self._load()
        used = int(counts.get(month, 0))
        if self.used_this_run + n > self.run_cap:
            raise BudgetExceeded(f"run cap reached ({self.run_cap} requests)")
        if used + n > int(self.monthly_allowance * self.monthly_share):
            raise BudgetExceeded(f"monthly share reached ({used} of {self.monthly_allowance} x {self.monthly_share})")
        counts[month] = used + n
        self.meter_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.meter_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(counts, sort_keys=True))
        tmp.replace(self.meter_path)
        self.used_this_run += n


def _month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def cache_key(endpoint: str, params: Mapping[str, str]) -> str:
    clean = {k: str(v) for k, v in params.items() if k.lower() != "token"}
    raw = endpoint + "?" + "&".join(f"{k}={clean[k]}" for k in sorted(clean))
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def httpx_fetch(token_env: str = TOKEN_ENV, timeout: float = 60.0) -> Fetch:
    """Live fetcher. Reads the token at call time; errors carry no URL."""
    import httpx

    def fetch(endpoint: str, params: Mapping[str, str]) -> Any:
        token = os.environ.get(token_env)
        if not token:
            raise OratsError(f"{token_env} is not set")
        try:
            r = httpx.get(BASE_URL + endpoint, params={**params, "token": token}, timeout=timeout,
                          follow_redirects=False)
        except httpx.HTTPError as e:
            raise OratsError(f"{endpoint}: transport error {type(e).__name__}") from None
        if r.status_code != 200:
            raise OratsError(f"{endpoint}: HTTP {r.status_code}")
        try:
            return r.json()
        except ValueError:
            raise OratsError(f"{endpoint}: response is not JSON") from None

    return fetch


class OratsHistClient:
    def __init__(self, cache_dir: Path, budget: RequestBudget | None, fetch: Fetch | None = None, *,
                 min_interval_s: float = 0.5, offline: bool = False,
                 sleep: Callable[[float], None] = _time.sleep):
        self.cache_dir = Path(cache_dir)
        self.budget = budget
        self.fetch = fetch
        self.min_interval_s = min_interval_s
        self.offline = offline
        self.sleep = sleep
        self._last = 0.0
        self.hits = 0
        self.misses = 0

    def _path(self, endpoint: str, params: Mapping[str, str]) -> Path:
        return self.cache_dir / endpoint.strip("/").replace("/", "_") / f"{cache_key(endpoint, params)}.json.gz"

    def cached(self, endpoint: str, params: Mapping[str, str]) -> bool:
        return self._path(endpoint, params).exists()

    def get(self, endpoint: str, **params: Any) -> list[dict]:
        p = {k: str(v) for k, v in params.items() if v is not None}
        path = self._path(endpoint, p)
        if path.exists():
            self.hits += 1
            with gzip.open(path, "rt") as f:
                return json.load(f)["data"]
        if self.offline or self.fetch is None:
            raise OratsError(f"{endpoint}: not cached and offline")
        if self.budget is not None:
            self.budget.charge()
        wait = self.min_interval_s - (_time.monotonic() - self._last)
        if wait > 0:
            self.sleep(wait)
        self._last = _time.monotonic()
        body = self.fetch(endpoint, p)
        self.misses += 1
        rows = body.get("data") if isinstance(body, dict) else None
        if not isinstance(rows, list):
            raise OratsError(f"{endpoint}: unexpected response shape")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with gzip.open(tmp, "wt") as f:
            json.dump({"endpoint": endpoint, "params": p, "data": rows}, f)
        tmp.replace(path)
        return rows

    # ---- typed helpers
    def strikes(self, tickers: Iterable[str], trade_date: date, *, dte: str | None = "7,70") -> list[dict]:
        tickers = sorted(set(tickers))
        out: list[dict] = []
        for i in range(0, len(tickers), MAX_TICKERS_PER_REQUEST):
            batch = ",".join(tickers[i:i + MAX_TICKERS_PER_REQUEST])
            out.extend(self.get("/hist/strikes", ticker=batch, tradeDate=trade_date.isoformat(), dte=dte))
        return out

    def series(self, endpoint: str, ticker: str) -> list[dict]:
        """Ticker-only history (`/hist/cores`, `/hist/ivrank`, `/hist/dailies`, `/hist/hvs`,
        `/hist/earnings`, `/hist/splits`). Whether a ticker-only call returns the full
        history is not stated in the docs; `plan` checks it on day one."""
        return self.get(endpoint, ticker=ticker)


def plan_requests(n_tickers: int, n_days: int, *, series_endpoints: int = 6) -> dict[str, int]:
    """Request count for a pull, before any network call."""
    batches = -(-n_tickers // MAX_TICKERS_PER_REQUEST)
    chains = batches * n_days
    series = n_tickers * series_endpoints
    return {"chain_requests": chains, "series_requests": series, "total": chains + series}
