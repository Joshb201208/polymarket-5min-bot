"""Stage 2 launch envelope: Risk's approved caps, pinned in code (stocks only).

Sources: Risk ruling ``RISK_STAGE2_FAST_PATH_RULING_2026-12-28.md`` (sha256 133b1567...) for
step 1, and the ramp addendum ``RISK_STAGE2_FAST_PATH_RAMP_ADDENDUM_2026-12-28.md`` (sha256
e4f32657...) for steps 2 and 3. A step is applied only by the audited operator action
``set-envelope`` (never automatically); each value may be set lower than its step, never
looser. The durable envelope lives in the entry-fence state under ``envelope``; missing,
malformed or looser = no stage 2 entry (the fence refuses) and no move to stage 2.

- max_order_usd: all-in per order. max_day_usd: gross new-entry debits per NY day.
- max_gross_pct / max_gross_usd: gross long + pending <= the lower of pct x equity and usd.
- max_symbols: concurrent or pending symbols.
- loss_pct / loss_usd: the daily loss latch is the lesser of loss_pct x opening session
  equity and loss_usd (step 1: 2% and USD 200).
- first_entry_usd: the first ordinary stage 2 entry's all-in ceiling (step 1 only checkpoint).
- parent_aon: allOrNone on the bracket parent (lead D2; default on). Turning it off is an
  "AON change", which the addendum says needs its own approval: refused here (looser).
- require_oca_echo: kept True for the stored form only. The launch bracket is a single stop
  with no OCA group (lead ruling after Risk's HOLD on d940dcef); off is refused.
- exit_margin_pct: the discretionary exit raises the stop to at most the bid less this
  fraction (lead, 28 Dec; default 1%). Lower is looser.
- max_parent_qty: whole shares per bracket parent; pinned at exactly 1 until Risk reviews a
  lift (Risk addendum RISK_STAGE2_SINGLE_STOP_QUANTITY_ADDENDUM_2026-12-28.md). Anything else
  is refused; a stored envelope without it is refused (fail closed).
- account_regime: the IBKR account type the bracket may trade on. Live: "cash" only (Risk
  blocker 1, margin off). Paper only: exactly "cash" or "regt", pre-pinned (Risk addendum
  78a2c069 item 1; Security 218be1e2 s.1); never blank or portfolio. Borrowing stays off
  either way (the Stage 2 sizing needs settled cash).
- account_mode / endpoint_port / account_fp / epoch_id: the identity the envelope is bound
  to (Risk item 1 "mode, keyed account fingerprint, isolated epoch and endpoint"; Security
  dca98859 keyed binding): "live" + 4001 or "paper" + 4002; account_fp is
  "hmac-sha256:<64 hex>" over the mode, regime, port and account (mode_pin.keyed_fp); epoch_id
  is the orders DB's bootstrap epoch. The step templates are unbound; a stored envelope must
  be bound (``bind``), and the client checks every field against the config, the store and
  the broker before any Stage 2 write (mode_pin.identity_reason).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, fields, replace
from decimal import Decimal, InvalidOperation
from typing import Any

D = Decimal


@dataclass(frozen=True)
class Envelope:
    step: int
    max_order_usd: Decimal
    max_day_usd: Decimal
    max_gross_pct: Decimal
    max_gross_usd: Decimal
    max_symbols: int
    loss_pct: Decimal
    loss_usd: Decimal
    first_entry_usd: Decimal
    parent_aon: bool = True
    require_oca_echo: bool = True
    exit_margin_pct: Decimal = D("0.01")
    max_parent_qty: int = 1
    account_regime: str = "cash"
    account_mode: str = ""
    endpoint_port: int = 0
    account_fp: str = ""
    epoch_id: str = ""


STEPS: dict[int, Envelope] = {
    1: Envelope(1, D(1250), D(5000), D("0.50"), D(5000), 4, D("0.02"), D(200), D(500)),
    2: Envelope(2, D(2000), D(6000), D("0.80"), D(8000), 6, D("0.025"), D(250), D(500)),
    3: Envelope(3, D(2500), D(8000), D("0.90"), D(9000), 8, D("0.03"), D(300), D(500)),
}
# Fields where a higher number is looser (the rest: exit_margin_pct lower is looser; the
# two bools must stay True).
_UPPER = ("max_order_usd", "max_day_usd", "max_gross_pct", "max_gross_usd", "max_symbols", "loss_pct", "loss_usd",
          "first_entry_usd")
_KEYS = tuple(f.name for f in fields(Envelope))


def _amount(v: Any, name: str) -> Decimal:
    if isinstance(v, bool) or v is None:
        raise ValueError(f"envelope {name} is missing or not an amount")
    try:
        d = v if isinstance(v, Decimal) else D(str(v).strip())
    except InvalidOperation:
        raise ValueError(f"envelope {name} is not an amount") from None
    if not d.is_finite() or d <= 0:
        raise ValueError(f"envelope {name} must be a positive finite amount")
    return d


def validate(env: Envelope) -> Envelope:
    """The envelope if it is complete and not looser than its step; raises ValueError."""
    if not isinstance(env, Envelope):
        raise ValueError("the Stage 2 envelope is missing")
    if type(env.step) is not int or env.step not in STEPS:
        raise ValueError("the Stage 2 envelope step must be 1, 2 or 3")
    cap = STEPS[env.step]
    for name in _UPPER:
        v = getattr(env, name)
        if name == "max_symbols":
            if type(v) is not int or v < 1:
                raise ValueError("envelope max_symbols must be a positive whole number")
        else:
            v = _amount(v, name)
        if v > getattr(cap, name):
            raise ValueError(f"envelope {name} {v} is looser than step {env.step} ({getattr(cap, name)})")
    if env.max_gross_pct > 1:
        raise ValueError("envelope max_gross_pct must be at most 1")
    if env.loss_pct >= 1:
        raise ValueError("envelope loss_pct must be below 1")
    if env.parent_aon is not True:
        raise ValueError("envelope parent_aon off needs its own approval (AON change); refused")
    if env.require_oca_echo is not True:
        raise ValueError("envelope require_oca_echo off is looser than the approved protection check; refused")
    if type(env.max_parent_qty) is not int or env.max_parent_qty != 1:
        raise ValueError("envelope max_parent_qty must be exactly 1 until Risk reviews a quantity lift")
    _identity(env)
    margin = _amount(env.exit_margin_pct, "exit_margin_pct")
    if margin < cap.exit_margin_pct or margin >= 1:
        raise ValueError(f"envelope exit_margin_pct {margin} must be at least {cap.exit_margin_pct} and below 1")
    return env


_UNBOUND = ("", 0, "", "")
# lead ruling (12-28): written once; every later set-envelope keeps these byte-identical
IDENTITY_FIELDS = ("account_mode", "account_regime", "endpoint_port", "account_fp", "epoch_id")


def account_fp_hex(value: Any) -> str:
    """Alias of mode_pin.fp_hex (the same single strict reader, not a second parser)."""
    from stock_agent.ibkr import mode_pin

    return mode_pin.fp_hex(value)


def identity_change(old: Envelope, new: Envelope) -> list[str]:
    """The identity fields in which ``new`` differs from the stored ``old`` (empty = same)."""
    return [k for k in IDENTITY_FIELDS if getattr(old, k) != getattr(new, k)
            or type(getattr(old, k)) is not type(getattr(new, k))]


def bound(env: Envelope) -> bool:
    return (env.account_mode, env.endpoint_port, env.account_fp, env.epoch_id) != _UNBOUND


def _identity(env: Envelope) -> None:
    from stock_agent.ibkr import mode_pin

    ident = (env.account_mode, env.endpoint_port, env.account_fp, env.epoch_id)
    if ident == _UNBOUND:
        if env.account_regime != "cash":
            raise ValueError("an unbound envelope pins account_regime \"cash\"")
        return
    if env.account_mode == "live":
        if env.account_regime not in mode_pin.LIVE_REGIMES:
            raise ValueError("a live envelope's account_regime must be \"cash\" (margin off)")
        port = mode_pin.LIVE_PORT
    elif env.account_mode == "paper":
        if env.account_regime not in mode_pin.PAPER_REGIMES:
            raise ValueError("a paper envelope's account_regime must be exactly \"cash\" or \"regt\"")
        port = mode_pin.PAPER_PORT
    else:
        raise ValueError("envelope account_mode must be \"live\" or \"paper\"")
    if type(env.endpoint_port) is not int or env.endpoint_port != port:
        raise ValueError(f"a {env.account_mode} envelope's endpoint_port must be {port}")
    try:
        mode_pin.fp_hex(env.account_fp)          # the one strict reader
    except ValueError:
        raise ValueError("envelope account_fp must be hmac-sha256:<64 lowercase hex>") from None
    if not isinstance(env.epoch_id, str) or not mode_pin.EPOCH_RE.fullmatch(env.epoch_id):
        raise ValueError("envelope epoch_id is missing or malformed")


def bind(env: Envelope, *, account_mode: str, account_regime: str, endpoint_port: int, account_fp: str,
         epoch_id: str) -> Envelope:
    """``env`` bound to one mode/regime/endpoint/account/epoch (validated)."""
    return validate(replace(env, account_mode=account_mode, account_regime=account_regime,
                            endpoint_port=endpoint_port, account_fp=account_fp, epoch_id=epoch_id))


def for_step(step: int, **lower: Any) -> Envelope:
    """Step ``step``'s approved envelope, with any value set lower (validated)."""
    if type(step) is not int or step not in STEPS:
        raise ValueError("the Stage 2 envelope step must be 1, 2 or 3")
    bad = sorted(set(lower) - set(_KEYS) - {"step"})
    if bad or "step" in lower:
        raise ValueError(f"unknown envelope settings {bad or ['step']}")
    vals: dict[str, Any] = {}
    for k, v in lower.items():
        if v is None:
            continue
        if k in ("max_symbols", "max_parent_qty"):
            vals[k] = int(v) if not isinstance(v, bool) and str(v).strip().isdigit() else v
        elif k in ("parent_aon", "require_oca_echo", "account_regime", "account_mode", "endpoint_port", "account_fp",
                   "epoch_id"):
            vals[k] = v
        else:
            vals[k] = _amount(v, k)
    return validate(replace(STEPS[step], **vals))


def to_dict(env: Envelope) -> dict[str, Any]:
    return {k: (str(v) if isinstance(v, Decimal) else v) for k, v in asdict(validate(env)).items()}


def from_dict(raw: Any) -> Envelope:
    """Raises ValueError on anything missing, extra, malformed or looser."""
    if not isinstance(raw, dict) or set(raw) != set(_KEYS):
        raise ValueError("the Stage 2 envelope is missing or has unexpected keys")
    vals: dict[str, Any] = {}
    for k in _KEYS:
        v = raw[k]
        if k in ("step", "max_symbols", "max_parent_qty", "endpoint_port"):
            if type(v) is not int:
                raise ValueError(f"envelope {k} must be a whole number")
            vals[k] = v
        elif k in ("parent_aon", "require_oca_echo"):
            if type(v) is not bool:
                raise ValueError(f"envelope {k} must be true or false")
            vals[k] = v
        elif k in ("account_regime", "account_mode", "account_fp", "epoch_id"):
            if not isinstance(v, str):
                raise ValueError(f"envelope {k} must be text")
            vals[k] = v
        else:
            if not isinstance(v, (str, Decimal)):      # stored as decimal strings, never floats
                raise ValueError(f"envelope {k} must be a decimal string")
            vals[k] = _amount(v, k)
    env = validate(Envelope(**vals))
    if not bound(env):
        raise ValueError("the stored Stage 2 envelope is not bound to a mode, account, endpoint and epoch")
    return env


def digest(raw: Any) -> str:
    """sha256 of the stored envelope form (None = 'none'), for the operator audit."""
    if raw is None:
        return "none"
    return hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()


__all__ = ["STEPS", "Envelope", "bind", "bound", "digest", "for_step", "from_dict", "to_dict", "validate"]
