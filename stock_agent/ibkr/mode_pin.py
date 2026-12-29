"""Stage 2 mode pin: one build, two modes (live / paper), never crossed (Risk addendum
78a2c069 items 1-2; Security rulings 218be1e2 and dca98859; plan r3 review 138f1dd5).

- The symmetric session tuple (Security 218be1e2 s.2): LIVE = IBKR_ALLOW_LIVE exactly True,
  a ``U`` account, broker is_paper_account exactly False, 127.0.0.1:4001, regime "cash".
  PAPER = IBKR_ALLOW_LIVE exactly False, a ``DU`` account, is_paper_account exactly True,
  127.0.0.1:4002, regime exactly "cash" or "regt" (pre-pinned; never blank or portfolio).
  Any hybrid (or an unknown mode) refuses every write. Fixed text only.
- The keyed envelope binding (Security dca98859 s.1): HMAC-SHA256 over
  ``stage2-envelope:v1:<LIVE|PAPER>:<regime>:<port>:<account>`` with a 256-bit key that is
  separate per mode, compared in constant time over the full digest. The key file is
  selected by IBKR_STAGE2_ENVELOPE_KEY_FILE (live default /etc/ibkr-stage2/envelope-hmac.key)
  and is never under DATA_DIR or the checkout; it is opened no-follow, must be a regular
  single-link file, root-owned (or, for a systemd credential copy, owned by root or this
  process) with no write and no world bits. A missing or unsound key refuses.
- The durable envelope also pins the mode, regime, endpoint port and the orders DB's epoch
  (Risk item 1: "mode, keyed account fingerprint, isolated epoch and endpoint in both
  directions"); ``identity_reason`` checks all of it against the config, the store, the
  stream's TradingType-S, the current account permit and the actual connected endpoint.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

HOST = "127.0.0.1"
LIVE_PORT = 4001
PAPER_PORT = 4002
# Lead ruling 29 Dec 2026 (Risk item 3 over Security): live runs exactly the pinned
# margin-no-borrow regime of the real account (TradingType-S STKNOPT); live "cash" is dropped.
LIVE_REGIMES = frozenset({"margin_no_borrow"})
PAPER_REGIMES = frozenset({"cash", "regt"})
LIVE_ACCOUNT_RE = re.compile(r"U\d{6,10}")
PAPER_ACCOUNT_RE = re.compile(r"DU\d{6,10}")
FP_PREFIX = "hmac-sha256:"
FP_RE = re.compile(r"hmac-sha256:[0-9a-f]{64}")
EPOCH_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")

LIVE_KEY_FILE = Path("/etc/ibkr-stage2/envelope-hmac.key")
PAPER_KEY_FILE = Path("/etc/ibkr-stage2-paper/envelope-hmac.key")
CREDENTIALS_ROOT = Path("/run/credentials")
CREDENTIAL_NAME = "envelope_hmac_key"
KEY_OWNER_UID = 0
_KEY_RE = re.compile(rb"[0-9a-f]{64}\n?")
_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
_CHECKOUT = Path(__file__).resolve().parents[2]


def mode_of(allow_live: Any) -> str | None:
    """"live" / "paper" for a strict boolean, else None (unknown mode)."""
    if allow_live is True:
        return "live"
    if allow_live is False:
        return "paper"
    return None


def tuple_reason(*, allow_live: Any, account: Any, host: Any, port: Any, regime: Any,
                 is_paper: Any = "unchecked") -> str | None:
    """The symmetric session tuple. ``is_paper`` is the broker-side flag, checked when given
    (``"unchecked"`` = before an account is known; never treated as a pass by callers that
    have one). MARGIN_ENABLED is not part of the tuple: config.py refuses the live
    margin_no_borrow pin unless it is false, and the client's live regime veto re-checks it."""
    mode = mode_of(allow_live)
    if mode is None:
        return "IBKR_ALLOW_LIVE is not a strict true/false (unknown mode)"
    acct = account if isinstance(account, str) else ""
    if mode == "live":
        if PAPER_ACCOUNT_RE.fullmatch(acct):
            return "paper account and IBKR_ALLOW_LIVE is true (live mode refuses a paper identity)"
        if not LIVE_ACCOUNT_RE.fullmatch(acct):
            return "live mode needs a pinned individual live (U) account"
        if is_paper != "unchecked" and is_paper is not False:
            return "live mode and the broker does not report a live account"
        if host != HOST or port != LIVE_PORT or type(port) is not int:
            return "live mode (IBKR_ALLOW_LIVE true) needs 127.0.0.1 and IBKR_PORT 4001"
        if regime not in LIVE_REGIMES:
            return "live mode needs IBKR_EXPECTED_REGIME margin_no_borrow"
        return None
    if not PAPER_ACCOUNT_RE.fullmatch(acct):
        return "live account and IBKR_ALLOW_LIVE is not true"
    if is_paper != "unchecked" and is_paper is not True:
        return "paper mode and the broker does not report a paper account"
    if host != HOST or port != PAPER_PORT or type(port) is not int:
        return "paper mode (IBKR_ALLOW_LIVE false) needs 127.0.0.1 and IBKR_PORT 4002"
    if regime not in PAPER_REGIMES:
        return "paper mode needs IBKR_EXPECTED_REGIME exactly cash or regt"
    return None


def intended_allow_live(*, account: Any, host: Any, port: Any, regime: Any) -> bool | None:
    """The mode a pinned (account, endpoint, regime) tuple can only run in: True = live,
    False = paper, None = neither (unknown). For a process that is itself forced read-only
    (the dress rehearsal) and binds a bootstrap clear to the mode the bot will run in."""
    if tuple_reason(allow_live=True, account=account, host=host, port=port, regime=regime) is None:
        return True
    if tuple_reason(allow_live=False, account=account, host=host, port=port, regime=regime) is None:
        return False
    return None


def message(*, allow_live: bool, regime: str, port: int, account: str) -> bytes:
    """The domain-separated MAC input (Security dca98859 s.1)."""
    return f"stage2-envelope:v1:{'LIVE' if allow_live else 'PAPER'}:{regime}:{port}:{account}".encode("ascii")


def keyed_fp(key: bytes, *, allow_live: bool, regime: str, port: int, account: str) -> str:
    if not isinstance(key, bytes) or len(key) != 32:
        raise ValueError("the envelope key must be exactly 32 bytes")
    if mode_of(allow_live) is None:
        raise ValueError("unknown mode")
    msg = message(allow_live=allow_live, regime=regime, port=port, account=account)
    return FP_PREFIX + hmac.new(key, msg, hashlib.sha256).hexdigest()


def fp_hex(value: Any) -> str:
    """THE single strict reader of the durable account fingerprint (lead ruling): exactly
    "hmac-sha256:" + 64 lowercase hex -> the bare 64 hex; anything else (no prefix,
    uppercase, wrong length, whitespace, non-str) raises ValueError, never normalised.
    Key-free; the witness and the observer import this (or its stage2_envelope alias)."""
    if type(value) is not str or not FP_RE.fullmatch(value):
        raise ValueError("the account fingerprint is not hmac-sha256:<64 lowercase hex>")
    return value[len(FP_PREFIX):]


def fp_matches(stored: Any, expected: str) -> bool:
    """Constant-time compare over the full prefixed digest."""
    if not isinstance(stored, str) or not FP_RE.fullmatch(stored):
        return False
    return hmac.compare_digest(stored.encode("ascii"), expected.encode("ascii"))


def keys_distinct(a: bytes, b: bytes) -> bool:
    """Paper preflight: sha256(live key) != sha256(paper key); no key bytes are returned."""
    return hashlib.sha256(a).digest() != hashlib.sha256(b).digest()


def _inside(p: str, root: Any) -> bool:
    if not root:
        return False
    r = os.path.realpath(str(root))
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def _allowed(path: str, mode: str, environ: Any) -> tuple[frozenset[int], frozenset[int]] | None:
    """(allowed owner uids, allowed permission modes) for this path in this mode, or None."""
    if mode == "live":
        if path == str(LIVE_KEY_FILE):
            return frozenset({KEY_OWNER_UID}), frozenset({0o400})
        return None
    if path == str(PAPER_KEY_FILE):
        return frozenset({KEY_OWNER_UID}), frozenset({0o440, 0o400})
    cred = (environ or {}).get("CREDENTIALS_DIRECTORY") or ""
    if cred and os.path.isabs(cred):
        cdir = os.path.realpath(cred)
        if (_inside(cdir, CREDENTIALS_ROOT) and cdir != os.path.realpath(str(CREDENTIALS_ROOT))
                and path == os.path.join(cdir, CREDENTIAL_NAME)):
            return frozenset({KEY_OWNER_UID, os.geteuid()}), frozenset({0o400, 0o440})
    return None


def load_key(path: Any, *, allow_live: Any, data_dir: Any, environ: Any = None,
             checkout: Any = _CHECKOUT) -> bytes:
    """The 32-byte envelope key for this mode; raises ValueError (fixed text) otherwise."""
    mode = mode_of(allow_live)
    if mode is None:
        raise ValueError("unknown mode: no envelope key")
    if not path or not os.path.isabs(str(path)):
        raise ValueError("IBKR_STAGE2_ENVELOPE_KEY_FILE is not an absolute path")
    p = os.path.normpath(str(path))
    if os.path.realpath(p) != p:
        raise ValueError("the envelope key path goes through a symlink")
    if _inside(p, data_dir) or _inside(p, checkout):
        raise ValueError("the envelope key is inside DATA_DIR or the checkout")
    rule = _allowed(p, mode, os.environ if environ is None else environ)
    if rule is None:
        raise ValueError(f"the envelope key path is not an approved {mode} key location")
    uids, modes = rule
    try:
        ls = os.lstat(p)
    except OSError:
        raise ValueError("the envelope key is missing or unreadable") from None
    if stat.S_ISLNK(ls.st_mode) or not stat.S_ISREG(ls.st_mode):
        raise ValueError("the envelope key is not a regular file")
    try:
        fd = os.open(p, _OPEN_FLAGS)
    except OSError:
        raise ValueError("the envelope key is unreadable") from None
    try:
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != (ls.st_dev, ls.st_ino) or not stat.S_ISREG(st.st_mode):
            raise ValueError("the envelope key changed while it was opened")
        perm = stat.S_IMODE(st.st_mode)
        if st.st_nlink != 1:
            raise ValueError("the envelope key has more than one link")
        if perm & 0o007 or perm & 0o222:
            raise ValueError("the envelope key is writable or world-accessible")
        if st.st_uid not in uids or perm not in modes:
            raise ValueError("the envelope key has the wrong owner or permissions")
        raw = os.read(fd, 67)
    finally:
        os.close(fd)
    if not _KEY_RE.fullmatch(raw):
        raise ValueError("the envelope key is not 64 lowercase hex characters")
    return bytes.fromhex(raw[:64].decode("ascii"))


def default_key_file(settings: Any) -> str | None:
    """IBKR_STAGE2_ENVELOPE_KEY_FILE; in live mode it defaults to the live key path, in paper
    mode it must be set."""
    got = str(getattr(settings, "stage2_envelope_key_file", "") or "").strip()
    if got:
        return got
    return str(LIVE_KEY_FILE) if mode_of(getattr(settings, "allow_live", None)) == "live" else None


def _default_provider(settings: Any, data_dir: Any) -> bytes:
    return load_key(default_key_file(settings), allow_live=getattr(settings, "allow_live", None), data_dir=data_dir)


# The key provider (injectable; the default reads the key file above).
KEY_PROVIDER: Callable[[Any, Any], bytes] = _default_provider


def envelope_key(settings: Any, data_dir: Any) -> bytes:
    """The key through the provider; never logged. Raises ValueError (fixed text) on failure."""
    try:
        key = KEY_PROVIDER(settings, data_dir)
    except ValueError:
        raise
    except Exception as e:  # noqa: BLE001 - unknown = refused
        raise ValueError(f"the envelope key could not be loaded ({type(e).__name__})") from None
    if not isinstance(key, bytes) or len(key) != 32:
        raise ValueError("the envelope key is not 32 bytes")
    return key


def expected_fp(settings: Any, data_dir: Any) -> str:
    """The keyed fingerprint the config pins (raises ValueError)."""
    allow_live, regime = getattr(settings, "allow_live", None), getattr(settings, "expected_regime", None)
    port, account = getattr(settings, "port", None), getattr(settings, "account", None)
    if why := tuple_reason(allow_live=allow_live, account=account, host=getattr(settings, "host", None),
                           port=port, regime=regime):
        raise ValueError(why)
    return keyed_fp(envelope_key(settings, data_dir), allow_live=allow_live, regime=regime, port=port,
                    account=account)


def identity_reason(env: Any, *, settings: Any, data_dir: Any, epoch: Any, is_paper: Any,
                    stream_regime: Any, permit_regime: Any, endpoint: Any) -> str | None:
    """None when the durable envelope, the config, the store's epoch, the broker's account
    flag, the stream's TradingType-S, the current permit and the actual connected endpoint
    all name the same mode/account/regime/endpoint; else the fixed-text reason."""
    allow_live = getattr(settings, "allow_live", None)
    mode = mode_of(allow_live)
    if mode is None:
        return "IBKR_ALLOW_LIVE is not a strict true/false (unknown mode)"
    regime, port = getattr(settings, "expected_regime", None), getattr(settings, "port", None)
    if why := tuple_reason(allow_live=allow_live, account=getattr(settings, "account", None),
                           host=getattr(settings, "host", None), port=port, regime=regime, is_paper=is_paper):
        return why
    if getattr(env, "account_mode", None) != mode:
        return f"the envelope is not bound to {mode} mode"
    if getattr(env, "account_regime", None) != regime:
        return "the envelope's account regime is not the pinned IBKR_EXPECTED_REGIME"
    if type(getattr(env, "endpoint_port", None)) is not int or env.endpoint_port != port:
        return "the envelope's endpoint port is not this mode's port"
    if not isinstance(endpoint, tuple) or endpoint != (HOST, port):
        return "the connected endpoint is unknown or not the pinned one (no fallback)"
    got_epoch = getattr(env, "epoch_id", None)
    if epoch is None or not isinstance(got_epoch, str) or got_epoch != epoch:
        return "the envelope was not made for this orders DB's epoch"
    if stream_regime != regime:
        return f"the account's TradingType-S is {stream_regime or 'unknown'}, not the pinned regime"
    if permit_regime != regime:
        return "the current account permit is not for the pinned regime"
    try:
        want = expected_fp(settings, data_dir)
    except ValueError as e:
        return f"the envelope binding cannot be checked: {e}"
    if not fp_matches(getattr(env, "account_fp", None), want):
        return "the envelope's keyed account binding does not match this mode, regime, port and account"
    return None
