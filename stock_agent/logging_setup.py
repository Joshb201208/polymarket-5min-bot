"""Central logging setup with unified secret redaction, httpx clamping, and rotating logs."""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Iterable
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from stock_agent.config import Config, Settings

DEFAULT_LOG_FORMAT = "%(asctime)s %(name)s %(levelname)s %(message)s"
DEFAULT_LOG_MAX_BYTES = 10_000_000
DEFAULT_LOG_BACKUP_COUNT = 12

_QUERY_SECRET_RE = re.compile(
    r"(?i)((?:[?&]|\b)(?:(?:[a-z0-9_]*_)?(?:apikey|api_key|token|access_token|secret|password|auth|key)|"
    r"x-amz-signature|x-amz-credential|x-amz-security-token|awsaccesskeyid|signature)=)"
    r"([^&\s'\"<>]+)"
)
_URLENC_QUERY_SECRET_RE = re.compile(
    r"(?i)(%(?:3f|26)(?:(?:[a-z0-9_]*_)?(?:apikey|api_key|token|access_token|secret|password|auth|key)|"
    r"x-amz-signature|x-amz-credential|x-amz-security-token|awsaccesskeyid|signature)%3d)"
    r"([^%&\s'\"<>]+)"
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)(\bauthorization\s*[:=]\s*(?:(?:bearer|bot|token|basic)\s+)?)([^\s,'\"<>};]+)"
)
_BARE_KV_SECRET_RE = re.compile(
    r"(?i)(\b(?:(?:[a-z0-9_]*_)?(?:apikey|api_key|access_token|secret_key|token)|"
    r"orats_api_token|unusual_whales_api_key|uw_api_token|"
    r"ibloginid|ibpassword|ib_login_id|ib_password|ibkr_username|ibkr_password|ibkr_login|ibkr_account|"
    r"x-finnhub-token|x-api-key|x-apikey|x-apitoken|apca-api-secret-key|apca-api-key-id|"
    r"discord_bot_token|telegram_bot_token|bot_token|password|secret)"
    r"\s*[:=]\s*['\"]?)([^&\s,'\"<>};]+)"
)
# Case-sensitive uppercase prefix so lowercase hex digests (e.g. fa0123456789) and
# 21-char OCC symbols (e.g. U261218C00025000, no word boundary after date) never match.
_IBKR_ACCOUNT_ID_RE = re.compile(r"\b(?:DU|DF|FA|U|F|I)\d{6,10}\b")   # security S2: F/I subaccounts too
_HEADER_SCHEME_KV_RE = re.compile(
    r"(?i)(\bauthorization\s*[:=]\s*)(?:(?:bearer|bot|basic|token)\s+)?([^\s,'\"<>};]+)"
)
# A credential after "Bearer"/"Bot" carries a digit, one of _~+/=, an internal dot
# (Discord bot tokens and JWTs), a sk-/rk-/pk- prefix, or >=24 letters, and never swallows
# trailing sentence periods; plain English ("the bot finishes.", "Bot Activity.") never matches.
_BEARER_TOKEN_RE = re.compile(
    r"(?i)(\b(?:bearer|bot)\s+)"
    r"(?=[A-Za-z0-9._~+/=-]{7,}[A-Za-z0-9_~+/=-])"
    r"("
    r"(?:sk|rk|pk)-[A-Za-z0-9_~+/=-](?:[A-Za-z0-9._~+/=-]*[A-Za-z0-9_~+/=-])?"
    r"|[A-Za-z]{24,}"
    r"|[A-Za-z-]*(?:[0-9_~+/=]|\.[A-Za-z0-9_~+/=-])(?:[A-Za-z0-9._~+/=-]*[A-Za-z0-9_~+/=-])?"
    r")"
)
_TELEGRAM_BOT_KEEP_ID_RE = re.compile(r"(/bot\d+:)[A-Za-z0-9_-]+", re.IGNORECASE)
_TELEGRAM_BOT_MASK_ID_RE = re.compile(r"/bot\d+:[A-Za-z0-9_-]+", re.IGNORECASE)


def configured_secret_values(config: Any = None) -> tuple[str, ...]:
    """Collect non-empty configured secret values from ``Config`` and optional ``config``."""
    collected: list[str] = []
    for target in (Config, config):
        if target is None:
            continue
        secret_fn = getattr(target, "secret_values", None)
        if callable(secret_fn):
            try:
                collected.extend(s for s in secret_fn() if isinstance(s, str) and s)
            except Exception:  # noqa: BLE001
                continue
    return tuple(collected)


def _normalize_secrets(secrets: Iterable[str]) -> tuple[str, ...]:
    unique = {s for s in secrets if isinstance(s, str) and len(s) >= 4}
    # Longest first so prefix substrings do not leave trailing secret characters.
    return tuple(sorted(unique, key=len, reverse=True))


def redact_text(
    text: str,
    secrets: Iterable[str] = (),
    *,
    mask_bot_id: bool = False,
    include_config_secrets: bool = False,
    config: Any = None,
) -> str:
    """Unified scrubber for query/path secrets, S3 presigned params, headers, and config literals."""
    if not text:
        return text
    combined_secrets: Iterable[str] = secrets
    if include_config_secrets or config is not None:
        combined_secrets = (*configured_secret_values(config), *secrets)
    # security S-B8-1: literal (configured) secrets, longest first, BEFORE any heuristic
    # regex, so a heuristic match can never split a literal secret and leave part of it
    text = _replace_literal_secrets(text, combined_secrets)
    if mask_bot_id:
        cleaned = _TELEGRAM_BOT_MASK_ID_RE.sub("/bot[REDACTED]", text)
        cleaned = _HEADER_SCHEME_KV_RE.sub(r"\1[REDACTED]", cleaned)
    else:
        cleaned = _TELEGRAM_BOT_KEEP_ID_RE.sub(r"\1[REDACTED]", text)
        cleaned = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _QUERY_SECRET_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _URLENC_QUERY_SECRET_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _BARE_KV_SECRET_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _BEARER_TOKEN_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _IBKR_ACCOUNT_ID_RE.sub("[REDACTED]", cleaned)
    return _replace_literal_secrets(cleaned, combined_secrets)


def _replace_literal_secrets(text: str, secrets: Iterable[str]) -> str:
    for secret in _normalize_secrets(secrets):
        if secret in text:
            text = text.replace(secret, "[REDACTED]")
    return text


# security S-B2-1 / S-B3-1: the page-safety filter shared by the IBKR client and the
# broker-agnostic engine: secrets and account ids redacted, numbers of 5+ digits
# (balances, order / perm ids) masked, filesystem paths and permId / orderId / execId
# tokens removed.
PAGE_LONG_NUMBER_RE = re.compile(r"\d[\d,]{4,}(?:\.\d+)?")
PAGE_PATH_RE = re.compile(r"(?:~|\.{1,2})?(?:/[^\s'\"()\[\]{}<>,;:]+){2,}/?")
# security S-B4-2 (b): a quoted id value (orderId='4321', permId="8765") is removed too
# security S-B5-1 (b): also an id after an UNCLOSED quote, after '#' (``orderId=#4321``), or
# inside (...) / [...]; any length. An already-written placeholder is never re-matched.
# security S-B6-2 (lead B7 F): labels perm / order / exec / execution / req joined by a space
# (NBSP too), hyphen, underscore or camelCase, optional plural; a value must carry a digit
# (any Unicode digit), so prose ("no permId yet", "order id is missing") is kept; wrappers
# # ' " ( [ { < and their closers; comma- / slash-joined lists after one label; a quote never
# spans prose; an existing placeholder is never re-matched (idempotent).
_ID_TOKEN = r"[#'\"(\[{<]*(?=[\w.\-]*\d)[\w.\-]+['\")\]}>]*"
PAGE_ID_FIELD_RE = re.compile(r"(?i)\b((?:perm|order|exec|execution|req)[_\-\s]?id)s?\b"
                              r"(?:[\s=:#]+|(?=[#'\"(\[{<]))(?!\[(?:id|n|path|amount|REDACTED)\])"
                              + _ID_TOKEN + r"(?:\s*[,/]\s*" + _ID_TOKEN + r")*")


def _page_id_sub(m: re.Match[str]) -> str:
    """``label [id]``; a closer the match did not open (the bracket of the surrounding
    text, e.g. ``(orderId 4321)``) is put back, so no wrapper is left unbalanced."""
    tail = m.group(0)[m.end(1) - m.start(0):]
    closers = [ch for ch in tail if ch in ")]}>"]
    surplus = len(closers) - sum(tail.count(ch) for ch in "([{<")
    return f"{m.group(1)} [id]" + ("".join(closers[-surplus:]) if surplus > 0 else "")


PAGE_EXEC_ID_RE = re.compile(r"\b[0-9a-f]{4,}(?:\.[0-9a-f]+){2,}\b", re.I)
# security S-B3-1c: a dollar / currency amount (a balance) never reaches a record or a
# page (policy P2); stripped before every other filter. S-B4-2 (a): also a prefix
# currency code ("USD 900.50", "USD900") and a leading minus before the dollar sign
PAGE_MONEY_RE = re.compile(r"(?i)-?(?:US)?\$\s*-?\d[\d,]*(?:\.\d+)?(?:\s*[km]\b)?|"
                           r"\bUSD\s*-?\d[\d,]*(?:\.\d+)?(?:\s*[km]\b)?|"
                           r"-?\d[\d,]*(?:\.\d+)?\s*(?:usd|dollars?)\b")
# security ruling (b) on B4: the bot's own probe refs (exact lowercase hex, exact length,
# word boundaries) are kept intact by the long-number rewrite
PAGE_OWN_REF_RE = re.compile(r"\bsa-probe-[0-9a-f]{12}(?:-ps)?\b|\bsa-[0-9a-f]{16}\b")


# risk on B6 (3): the fixed text for an input the filter would otherwise empty
PAGE_WITHHELD = "[redacted]"


def _cut_whole(text: str, n: int) -> str:
    """Security S-B5-1 (a): at most ``n`` characters, and a token (a whitespace-free run)
    that straddles the cut is dropped WHOLE, never cut; a single unbroken over-long run
    gives ""."""
    if len(text) <= n:
        return text
    head = text[:n]
    if text[n].isspace():
        return head
    # S-B6-1: ONE whitespace definition (str.isspace, NBSP included) in both branches: the
    # rightmost whitespace index < n
    cut = next((i for i in range(n - 1, -1, -1) if head[i].isspace()), -1)
    return head[:cut] if cut >= 0 else ""


def page_safe_text(text: Any, limit: int = 300) -> str:
    """Operator / exception text before it reaches a chat page, a status line or a record.
    ``limit`` bounds the REASON only (callers wrap it in their fixed template).

    Security S-B4-2 (c) / S-B5-1 (a): configured secrets are replaced on the WHOLE input
    first; then the text is capped at max(limit * 4, 4096) characters, every redaction pass
    (secrets / account ids, amounts, id fields, exec ids, paths, then long numbers) runs on
    that whole text, and the result is cut to ``limit`` LAST. Both cuts drop a straddling
    token whole (never a partial account id or secret), never inside a ``[..]`` placeholder.
    Never raises. A non-empty input that would come out blank (one unbroken over-long run,
    an exception) gives the fixed ``PAGE_WITHHELD`` text, never "" (risk on B6 (3))."""
    try:
        out = _page_safe_text(text, limit)
    except Exception:  # noqa: BLE001 - fail closed: nothing of the input
        out = ""
    if out.strip():
        return out
    # risk on B6 (3): a non-empty input never comes out blank (a blank hold reason would read
    # as "not held"; a blank body is a lost page): the fixed placeholder instead
    try:
        had = bool(str(text).strip())
    except Exception:  # noqa: BLE001 - unknown input = non-empty
        had = True
    return PAGE_WITHHELD if had else out


def _page_safe_text(text: Any, limit: int) -> str:
    # S-B7-1 (lead B8 E2): the whole-token cut at raw_cap is made in UNSHRUNK coordinates
    # first, so no character that starts at or beyond raw_cap can reach the working text
    # whatever the redactions before it shrink; the cut is extended only to the exact end of
    # a configured secret or a money match that STARTED before it (look-ahead slack
    # max(512, longest configured secret + 64), so a long multi-line secret is matched whole)
    raw_cap = max(limit * 4, 4096)
    secrets = _normalize_secrets(configured_secret_values())
    slack = max(512, (len(secrets[0]) if secrets else 0) + 64)
    window = str(text).replace("\x00", "")[:raw_cap + slack]
    end = len(_cut_whole(window, raw_cap))
    if end < len(window):
        ext = end
        for secret in secrets:
            i = window.find(secret, max(0, end - len(secret) + 1))
            while 0 <= i < end:                       # started before the cut, ends after it
                ext = max(ext, i + len(secret))
                i = window.find(secret, i + 1)
        for m in PAGE_MONEY_RE.finditer(window):
            if m.start() >= end:
                break
            if m.end() > end:
                ext = max(ext, m.end())
        end = ext
    # security S-B8-1: literal secrets first, then money, then the remaining heuristics
    work = _replace_literal_secrets(window[:end], secrets)
    work = PAGE_MONEY_RE.sub("[amount]", work)
    out = redact_text(work, [], include_config_secrets=True)
    out = PAGE_ID_FIELD_RE.sub(_page_id_sub, out)
    out = PAGE_EXEC_ID_RE.sub("[id]", out)
    out = PAGE_PATH_RE.sub("[path]", out)
    kept: list[str] = []

    def _keep(m: re.Match[str]) -> str:
        kept.append(m.group(0))
        return f"\x00{len(kept) - 1}\x00"
    out = PAGE_OWN_REF_RE.sub(_keep, out)
    out = PAGE_LONG_NUMBER_RE.sub("[n]", out)
    out = re.sub("\x00(\\d+)\x00", lambda m: kept[int(m.group(1))], out)
    out = _cut_whole(out, limit)
    if out.rfind("[") > out.rfind("]"):
        out = out[:out.rfind("[")]               # never a cut-open placeholder
    return out


class SecretRedactingFilter(logging.Filter):
    """Filter that scrubs rendered log messages (including Exception args) in place."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = _normalize_secrets(secrets)

    def set_secrets(self, secrets: Iterable[str]) -> None:
        self._secrets = _normalize_secrets(secrets)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:  # noqa: BLE001
            rendered = str(record.msg)
        record.msg = redact_text(rendered, self._secrets, include_config_secrets=True)
        record.args = ()
        return True


class SecretRedactingFormatter(logging.Formatter):
    """Formatter that scrubs formatted output including tracebacks (`exc_info`)."""

    def __init__(
        self,
        fmt: str = DEFAULT_LOG_FORMAT,
        datefmt: str | None = None,
        *,
        secrets: Iterable[str] = (),
    ) -> None:
        super().__init__(fmt=fmt, datefmt=datefmt)
        self._secrets = _normalize_secrets(secrets)

    def set_secrets(self, secrets: Iterable[str]) -> None:
        self._secrets = _normalize_secrets(secrets)

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        return redact_text(rendered, self._secrets, include_config_secrets=True)


def configure_logging(
    settings: Settings | Config | Any | None = None,
    *,
    stream: Any = None,
    enable_file_handler: bool = True,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    backup_count: int = DEFAULT_LOG_BACKUP_COUNT,
) -> Path | None:
    """Configure root logging, clamp noisy HTTP loggers, and attach redaction + rotation.

    Returns the log file path when ``enable_file_handler`` is True and creation succeeds.
    """
    cfg = Config if settings is None else settings
    level_name = str(getattr(cfg, "LOG_LEVEL", "INFO") or "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    if not isinstance(level, int):
        level = logging.INFO

    secrets = configured_secret_values(cfg)

    redacting_filter = SecretRedactingFilter(secrets)
    formatter = SecretRedactingFormatter(DEFAULT_LOG_FORMAT, secrets=secrets)

    root = logging.getLogger()
    root.setLevel(level)

    # Close and replace existing handlers we own so repeated calls stay idempotent.
    for existing in list(root.handlers):
        if getattr(existing, "_stock_agent_managed", False):
            root.removeHandler(existing)
            try:
                existing.close()
            except Exception:  # noqa: BLE001
                pass
        else:
            # Ensure any pytest caplog/custom handler also gets secret redaction.
            if not any(isinstance(f, SecretRedactingFilter) for f in existing.filters):
                existing.addFilter(SecretRedactingFilter(secrets))
            else:
                for f in existing.filters:
                    if isinstance(f, SecretRedactingFilter):
                        f.set_secrets(secrets)

    stream_handler = logging.StreamHandler(sys.stderr if stream is None else stream)
    stream_handler.setLevel(level)
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(redacting_filter)
    stream_handler._stock_agent_managed = True  # type: ignore[attr-defined]
    root.addHandler(stream_handler)

    log_file_path: Path | None = None
    if enable_file_handler:
        data_dir = Path(getattr(cfg, "DATA_DIR", Path("data/stock_agent")))
        log_dir = data_dir / "logs"
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            log_file_path = log_dir / "stock_agent.log"
            file_handler = RotatingFileHandler(
                log_file_path,
                maxBytes=max_bytes,
                backupCount=backup_count,
                encoding="utf-8",
            )
            file_handler.setLevel(level)
            file_handler.setFormatter(formatter)
            file_handler.addFilter(redacting_filter)
            file_handler._stock_agent_managed = True  # type: ignore[attr-defined]
            root.addHandler(file_handler)
        except OSError as exc:
            root.warning("Could not initialize rotating file log at %s: %s", log_dir, exc)
            log_file_path = None

    # Silence httpx INFO request-URL lines and httpcore DEBUG frames.
    for noisy_logger_name in ("httpx", "httpcore"):
        noisy = logging.getLogger(noisy_logger_name)
        noisy.setLevel(logging.WARNING)
        if not any(isinstance(f, SecretRedactingFilter) for f in noisy.filters):
            noisy.addFilter(SecretRedactingFilter(secrets))

    if not any(isinstance(f, SecretRedactingFilter) for f in root.filters):
        root.addFilter(SecretRedactingFilter(secrets))
    else:
        for f in root.filters:
            if isinstance(f, SecretRedactingFilter):
                f.set_secrets(secrets)

    return log_file_path


__all__ = [
    "DEFAULT_LOG_BACKUP_COUNT",
    "DEFAULT_LOG_FORMAT",
    "DEFAULT_LOG_MAX_BYTES",
    "SecretRedactingFilter",
    "SecretRedactingFormatter",
    "configure_logging",
    "configured_secret_values",
    "redact_text",
]
