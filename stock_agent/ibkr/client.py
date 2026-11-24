"""IbkrClient: the Broker protocol over a GatewayPort (INTERFACES.md §5-§8).

Skeleton: the seam is published; methods land slice by slice. Until connected and
validated every method raises BrokerError("network", "IBKR not ready: ...")."""

from __future__ import annotations

from typing import Any

from stock_agent.broker import BrokerError
from stock_agent.ibkr import IBKR_CAPABILITIES


class IbkrClient:
    capabilities = IBKR_CAPABILITIES

    def __init__(self, *, config: Any = None, port: Any = None, **kw: Any):
        self.config = config
        self.port = port
        self.status_reason: str | None = "not connected"
        self._account: str | None = None

    @property
    def ready(self) -> bool:
        return self.status_reason is None

    @property
    def is_paper(self) -> bool:
        return bool(self._account) and str(self._account).startswith("DU")

    async def close(self) -> None:
        if self.port is not None:
            await self.port.disconnect()

    def _not_ready(self, method: str) -> BrokerError:
        return BrokerError("network", f"IBKR not ready: {self.status_reason}", method=method, path="ibkr")

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)

        async def _unavailable(*a: Any, **k: Any):
            raise self._not_ready(name)

        return _unavailable
