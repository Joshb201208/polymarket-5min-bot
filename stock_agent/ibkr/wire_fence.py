"""The wire fence's frame classifier (risk pre-ruling on the 4 Dec hold-all-writes design).

The bot's IBKR client wraps ib_async's single byte sink, ``Client.conn.sendMsg`` (ib_async
2.1.0 client.py:226 for the API handshake, :336 for every request, including the throttled
``_msgQ`` drain). Each frame is classified here. The guarantee is narrow: no NEW order-byte
handoff to the transport once a hold is latched. Bytes already handed to the transport
before the hold may still be delivered; they are reconciled as possibly sent.

- ``handshake``: exactly ``API\\0`` + a 4-byte big-endian length + ``v<min>..<max>``
  (optionally `` <connect options>`` in printable ASCII), the length matching.
- ``order``: placeOrder 3 (also what-if previews and modifies), cancelOrder 4,
  exerciseOptions 21. Sent only under the write mutex on this process's own RUNNING
  record with no hold.
- ``forbidden``: never sent by this bot in any state (reqAutoOpenOrders 15, i.e. order
  auto-bind; replaceFA 19; reqGlobalCancel 58; the verify / display-group writes
  65, 66, 69, 72, 73). Dropped, and the hold is latched.
- ``read``: every other request id ib_async 2.1.0 itself defines (the table below, checked
  against the pinned SDK source by a test).
- ``bad``: anything else (unknown id, malformed length or fields). Dropped, and the hold
  is latched. Nothing unknown passes.
"""

from __future__ import annotations

import re
import struct

ORDER_IDS = frozenset({3, 4, 21})
FORBIDDEN_IDS = frozenset({15, 19, 58, 65, 66, 69, 72, 73})
# Every outgoing request id ib_async 2.1.0's Client defines (client.py, ``self.send(N`` /
# ``fields = [N``), minus ORDER_IDS and FORBIDDEN_IDS.
SDK_IDS = frozenset({*range(1, 26), *range(49, 60), *range(61, 105)})
READ_IDS = SDK_IDS - ORDER_IDS - FORBIDDEN_IDS
_HANDSHAKE_BODY = re.compile(rb"v\d{1,4}\.\.\d{1,4}( [\x20-\x7e]{0,200})?")
_ID = re.compile(rb"[0-9]{1,4}")


def classify(msg: object) -> tuple[str, int | None]:
    """(kind, msgId) of one frame handed to the socket sink; fail closed."""
    if not isinstance(msg, (bytes, bytearray, memoryview)):
        return "bad", None
    b = bytes(msg)
    if b[:4] == b"API\0":
        rest = b[4:]
        if len(rest) >= 4 and struct.unpack(">I", rest[:4])[0] == len(rest) - 4 \
                and _HANDSHAKE_BODY.fullmatch(rest[4:]):
            return "handshake", None
        return "bad", None
    if len(b) < 6 or struct.unpack(">I", b[:4])[0] != len(b) - 4 or not b.endswith(b"\0"):
        return "bad", None
    head = b[4:].split(b"\0", 1)[0]
    if not _ID.fullmatch(head):
        return "bad", None
    mid = int(head)
    if mid in ORDER_IDS:
        return "order", mid
    if mid in FORBIDDEN_IDS:
        return "forbidden", mid
    if mid in READ_IDS:
        return "read", mid
    return "bad", mid
