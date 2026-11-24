"""IBKR error codes and their mapping to BrokerError kinds.

Codes: https://interactivebrokers.github.io/tws-api/message_codes.html
mapping.py re-exports these names for existing imports.
"""

from __future__ import annotations

CONNECTIVITY_LOST = frozenset({1100, 2110})
CONNECTIVITY_RESTORED = frozenset({1101, 1102})
INFO_CODES = frozenset({2104, 2106, 2107, 2108, 2119, 2158, 2100, 2150})
ORDER_REJECT_CODES = frozenset({103, 104, 105, 110, 135, 161, 200, 201, 202, 203, 382, 383, 387, 404, 434,
                                10147, 10148, 10243, 10311})


def error_kind(code: int) -> str:
    if code in (100,):
        return "rate_limited"
    if code in (502, 504, 1100, 2110, 10197, 326, 1300, 507):
        return "network"
    if code in (135, 10147):
        return "not_found"
    if code in (104, 161, 10148):
        return "conflict"
    return "rejected"


__all__ = ["CONNECTIVITY_LOST", "CONNECTIVITY_RESTORED", "INFO_CODES", "ORDER_REJECT_CODES", "error_kind"]
