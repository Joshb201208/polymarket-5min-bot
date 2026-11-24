"""Shared HTTP transport, provider auth binding, and log-redaction safeguards.

Guarantees:
- Header-authenticated providers (`APCA-API-KEY-ID`, `X-Finnhub-Token`, `apikey`,
  `Authorization`, `User-Agent`) bind headers strictly by verified parsed HTTPS
  hostname — never by URL substring.
- ORATS Data API (`https://api.orats.io/datav2/*`) authenticates solely via the
  `token` query parameter injected inside `DataHttpClient.get_orats` via `params`
  (never passed in a caller URL string, never logged, and stripped from the
  returned `httpx.Response.request`).
- Presigned S3 redirects (`301/302/303/307/308`) from `api.orats.io` are handled
  manually (`follow_redirects=False`) for at most 1 hop to verified AWS S3 HTTPS
  hosts with zero auth headers and no `Referer`.
- `SafeHttpError` scrubs secrets and detaches `__cause__`/`__context__` (`from None`)
  so `httpx.HTTPError` request URLs never leak tokens or S3 signatures.
"""

from __future__ import annotations

import logging
import os
import re
import traceback
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx

from stock_agent.config import Config

DEFAULT_ORATS_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_ORATS_S3_MAX_BYTES = 8 * 1024 * 1024

ALLOWED_HTTPS_HOSTS: frozenset[str] = frozenset(
    {
        "paper-api.alpaca.markets",
        "api.alpaca.markets",
        "data.alpaca.markets",
        "api.orats.io",
        "api.unusualwhales.com",
        "finnhub.io",
        "financialmodelingprep.com",
        "data.sec.gov",
        "www.sec.gov",
        "efts.sec.gov",
        "discord.com",
        "discordapp.com",
        "api.telegram.org",
    }
)

_S3_REDIRECT_HOST_RE = re.compile(
    r"^(?:[a-z0-9-]+(?:\.[a-z0-9-]+)*\.)?s3(?:[.-][a-z0-9-]+)?\.amazonaws\.com$",
    re.IGNORECASE,
)

_QUERY_SECRET_RE = re.compile(
    r"(?i)((?:[?&]|\b)(?:"
    r"apikey|api_key|token|access_token|secret|password|auth|key|"
    r"x-amz-signature|x-amz-credential|x-amz-security-token|awsaccesskeyid|signature"
    r")=)([^&\s'\"<>]+)"
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)(\bauthorization\s*[:=]\s*(?:(?:bearer|bot|basic|token)\s+)?)([^\s,'\"<>};]+)"
)
_KV_SECRET_RE = re.compile(
    r"(?i)(\b(?:apikey|api_key|x-finnhub-token|apca-api-key-id|apca-api-secret-key|"
    r"discord_bot_token|telegram_bot_token|bot_token|orats_api_token|unusual_whales_api_key|"
    r"uw_api_token|secret|password)\s*[:=]\s*)"
    r"([^\s,'\"<>};]+)"
)

_TRUTHY = {"1", "true", "yes", "on"}


class SafeHttpError(RuntimeError):
    """Sanitized HTTP transport error guaranteed free of raw URLs/tokens in cause chains."""

    def __init__(
        self,
        provider: str,
        status_code: int | None,
        safe_message: str,
        *,
        retry_after_s: float | None = None,
    ) -> None:
        self.provider = str(provider)
        self.status_code = status_code
        self.safe_message = scrub_secrets(str(safe_message))
        self.retry_after_s = retry_after_s
        super().__init__(self.safe_message)


def is_allowed_s3_redirect_host(hostname: str) -> bool:
    """Return True only for canonical AWS S3 hosts (`s3.amazonaws.com`, `<bucket>.s3.<region>.amazonaws.com`)."""
    host = (hostname or "").strip().lower().rstrip(".")
    if not host or ".." in host:
        return False
    return bool(_S3_REDIRECT_HOST_RE.match(host))


def scrub_secrets(text: str) -> str:
    """Redact query-string, S3 presigned, and header-style credentials from arbitrary text."""
    if not text:
        return text
    cleaned = _QUERY_SECRET_RE.sub(r"\1REDACTED", text)
    cleaned = _AUTH_HEADER_RE.sub(r"\1REDACTED", cleaned)
    cleaned = _KV_SECRET_RE.sub(r"\1REDACTED", cleaned)
    return cleaned


def _scrub_arg(value: Any) -> Any:
    if isinstance(value, str):
        return scrub_secrets(value)
    if isinstance(value, tuple):
        return tuple(_scrub_arg(item) for item in value)
    if isinstance(value, list):
        return [_scrub_arg(item) for item in value]
    if isinstance(value, dict):
        return {k: _scrub_arg(v) for k, v in value.items()}
    if type(value).__name__ in {"URL", "Request"}:
        return scrub_secrets(str(value))
    return value


class RedactingLogFilter(logging.Filter):
    """Logging filter that scrubs secrets from messages, args, and exception tracebacks."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = scrub_secrets(record.msg)
        elif record.msg is not None:
            record.msg = scrub_secrets(str(record.msg))

        if record.args:
            if isinstance(record.args, dict):
                record.args = {k: _scrub_arg(v) for k, v in record.args.items()}
            elif isinstance(record.args, tuple):
                record.args = tuple(_scrub_arg(a) for a in record.args)
            else:
                record.args = (_scrub_arg(record.args),)

        if record.exc_info:
            formatted = "".join(traceback.format_exception(*record.exc_info)).rstrip("\n")
            record.exc_text = scrub_secrets(formatted)
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = scrub_secrets(record.exc_text)

        if record.stack_info:
            record.stack_info = scrub_secrets(record.stack_info)

        return True


def install_redacting_filter(target: logging.Logger | logging.Handler) -> None:
    """Attach RedactingLogFilter idempotently to a logger or handler."""
    if any(isinstance(existing, RedactingLogFilter) for existing in target.filters):
        return
    target.addFilter(RedactingLogFilter())


def configure_safe_http_logging() -> None:
    """Silence verbose httpx/httpcore URL logging and attach redacting filters."""
    for name in ("httpx", "httpcore"):
        ext_logger = logging.getLogger(name)
        if ext_logger.level == logging.NOTSET or ext_logger.level < logging.WARNING:
            ext_logger.setLevel(logging.WARNING)
        install_redacting_filter(ext_logger)

    root = logging.getLogger()
    install_redacting_filter(root)
    for handler in root.handlers:
        install_redacting_filter(handler)
    install_redacting_filter(logging.getLogger("stock_agent"))


def alpaca_headers(config: Any = Config) -> dict[str, str]:
    """Build Alpaca Market Data / Trading authentication headers."""
    key = getattr(config, "ALPACA_API_KEY", "") or ""
    secret = getattr(config, "ALPACA_SECRET_KEY", "") or ""
    if not key or not secret:
        return {}
    return {
        "APCA-API-KEY-ID": key,
        "APCA-API-SECRET-KEY": secret,
    }


def finnhub_headers(config: Any = Config) -> dict[str, str]:
    """Build Finnhub authentication headers (never pass token in URL query string)."""
    key = getattr(config, "FINNHUB_API_KEY", "") or ""
    if not key:
        return {}
    return {"X-Finnhub-Token": key}


def fmp_headers(config: Any = Config) -> dict[str, str]:
    """Build Financial Modeling Prep header authentication (never pass apikey in URL)."""
    key = getattr(config, "FMP_API_KEY", "") or ""
    if not key:
        return {}
    return {"apikey": key}


def sec_headers(config: Any = Config) -> dict[str, str]:
    """Build SEC EDGAR fair-access User-Agent header."""
    ua = (
        getattr(config, "SEC_USER_AGENT", "")
        or "StockTradingAgent/2.0 (contact@stock-agent.invalid)"
    )
    return {
        "User-Agent": ua,
        "Accept": "application/json",
    }


def unusual_whales_headers(config: Any = Config, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build Unusual Whales Bearer authentication headers."""
    env = os.environ if environ is None else environ
    key = (
        getattr(config, "UNUSUAL_WHALES_API_KEY", "")
        or getattr(config, "UW_API_TOKEN", "")
        or env.get("UNUSUAL_WHALES_API_KEY", "")
        or env.get("UW_API_TOKEN", "")
    ).strip()
    if not key:
        return {}
    return {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "User-Agent": "stock-agent/2.0",
    }


def resolve_orats_token(config: Any = Config, environ: Mapping[str, str] | None = None) -> str:
    """Resolve ORATS_API_TOKEN from $CREDENTIALS_DIRECTORY/orats_api_token, config, or env."""
    env = os.environ if environ is None else environ
    cred_dir = env.get("CREDENTIALS_DIRECTORY", "").strip()
    if cred_dir:
        cred_file = Path(cred_dir) / "orats_api_token"
        try:
            if cred_file.is_file():
                val = cred_file.read_text(encoding="utf-8").strip()
                if val:
                    return val
        except OSError:
            pass
    raw = getattr(config, "ORATS_API_TOKEN", None)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return env.get("ORATS_API_TOKEN", "").strip()


def is_credential_proxy_mode(config: Any = Config, environ: Mapping[str, str] | None = None) -> bool:
    """Return True when offline credential-proxy mode is enabled; raise if combined with LIVE mode."""
    env = os.environ if environ is None else environ
    cfg_val = getattr(config, "STOCK_AGENT_CREDENTIAL_PROXY", None)
    if isinstance(cfg_val, bool):
        proxy_on = cfg_val
    elif cfg_val is not None:
        proxy_on = str(cfg_val).strip().lower() in _TRUTHY
    else:
        proxy_on = env.get("STOCK_AGENT_CREDENTIAL_PROXY", "").strip().lower() in _TRUTHY

    if not proxy_on:
        return False

    mode_raw = (
        getattr(config, "MODE", None)
        or getattr(config, "STOCK_AGENT_MODE", None)
        or env.get("STOCK_AGENT_MODE", "")
        or env.get("MODE", "")
    )
    if str(mode_raw).strip().lower() == "live":
        raise SafeHttpError(
            "orats",
            None,
            "STOCK_AGENT_CREDENTIAL_PROXY is forbidden when MODE=LIVE",
        )
    return True


def _host_matches(hostname: str, domain: str) -> bool:
    return hostname == domain or hostname.endswith(f".{domain}")


def _parse_retry_after(headers: httpx.Headers) -> float | None:
    raw = headers.get("Retry-After")
    if not raw:
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    if val < 0 or val != val:
        return None
    return min(val, 300.0)


class DataHttpClient:
    """Shared async HTTP transport for market-data, news, fundamentals, options, and macro services."""

    def __init__(
        self,
        config: Any = Config,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float = 12.0,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        configure_safe_http_logging()
        self.config = config
        self.timeout = timeout
        self._environ = environ
        self._external_client = client
        self._owned_client: httpx.AsyncClient | None = None

    def _raw(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None or self._owned_client.is_closed:
            proxy_mode = is_credential_proxy_mode(self.config, self._environ)
            self._owned_client = httpx.AsyncClient(
                timeout=self.timeout,
                follow_redirects=False,
                trust_env=proxy_mode,
            )
        return self._owned_client

    def default_headers_for_url(self, url: str) -> dict[str, str]:
        """Select auth headers strictly from verified parsed HTTPS hostname."""
        parsed = urlsplit(url)
        if parsed.scheme.lower() != "https":
            return {}
        host = (parsed.hostname or "").lower()
        if not host:
            return {}
        if _host_matches(host, "alpaca.markets"):
            return alpaca_headers(self.config)
        if _host_matches(host, "finnhub.io"):
            return finnhub_headers(self.config)
        if _host_matches(host, "financialmodelingprep.com"):
            return fmp_headers(self.config)
        if _host_matches(host, "sec.gov"):
            return sec_headers(self.config)
        if host == "api.unusualwhales.com":
            return unusual_whales_headers(self.config, self._environ)
        return {}

    async def _send_capped_get(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None,
        headers: Mapping[str, str] | None,
        timeout: float | None,
        max_bytes: int,
        provider: str,
        safe_url_for_response: str,
    ) -> httpx.Response:
        client = self._raw()
        req_kwargs: dict[str, Any] = {}
        if params:
            req_kwargs["params"] = dict(params)
        if headers:
            req_kwargs["headers"] = dict(headers)
        if timeout is not None:
            req_kwargs["timeout"] = timeout

        request = client.build_request("GET", url, **req_kwargs)
        resp: httpx.Response | None = None
        try:
            resp = await client.send(request, follow_redirects=False, stream=True)
            cl_raw = resp.headers.get("Content-Length")
            if cl_raw is not None:
                try:
                    if int(cl_raw) > max_bytes:
                        await resp.aclose()
                        raise SafeHttpError(
                            provider,
                            None,
                            f"{provider} response Content-Length exceeds {max_bytes} bytes",
                        )
                except ValueError:
                    pass

            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    await resp.aclose()
                    raise SafeHttpError(
                        provider,
                        None,
                        f"{provider} response body exceeded {max_bytes} bytes cap",
                    )
                chunks.append(chunk)
            status_code = resp.status_code
            resp_headers = httpx.Headers(resp.headers)
            await resp.aclose()
        except SafeHttpError:
            raise
        except httpx.TimeoutException:
            if resp is not None:
                await resp.aclose()
            raise SafeHttpError(
                provider,
                None,
                f"{provider} request timed out ({safe_url_for_response})",
            ) from None
        except httpx.HTTPError as exc:
            if resp is not None:
                await resp.aclose()
            raise SafeHttpError(
                provider,
                None,
                f"{provider} transport error ({type(exc).__name__}) on {safe_url_for_response}",
            ) from None

        # Strip Content-Encoding because `aiter_bytes()` already decoded transfer/content compression,
        # and attach a token-free Request so `response.request.url` can never leak secrets.
        clean_headers = [(k, v) for k, v in resp_headers.multi_items() if k.lower() != "content-encoding"]
        safe_request = httpx.Request("GET", safe_url_for_response)
        return httpx.Response(
            status_code,
            content=b"".join(chunks),
            headers=clean_headers,
            request=safe_request,
        )

    async def get_orats(
        self,
        path_or_url: str,
        *,
        params: Mapping[str, Any] | None = None,
        timeout: float | None = None,
        max_bytes: int = DEFAULT_ORATS_MAX_BYTES,
    ) -> httpx.Response:
        """Issue an allow-listed GET to `https://api.orats.io/datav2/*` with safe query-param auth."""
        if path_or_url.startswith("/"):
            full_url = f"https://api.orats.io{path_or_url}"
        else:
            full_url = path_or_url

        parsed = urlsplit(full_url)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""

        if scheme != "https" or host != "api.orats.io":
            raise SafeHttpError("orats", None, "disallowed ORATS host or scheme")
        if not path.startswith("/datav2/") or path.lower().endswith(".csv"):
            raise SafeHttpError("orats", None, f"disallowed ORATS path: {scrub_secrets(path)}")
        if parsed.query:
            q_lower = f"&{parsed.query.lower()}"
            if "&token=" in q_lower or "?token=" in q_lower or "email=" in q_lower:
                raise SafeHttpError("orats", None, "inline token or email query parameter is forbidden")

        caller_params: dict[str, Any] = {}
        if params:
            for k, v in params.items():
                k_low = str(k).strip().lower()
                if k_low in {"token", "apikey", "api_key", "key", "email"}:
                    raise SafeHttpError("orats", None, f"caller must not pass {k_low!r} parameter directly")
                if v is not None:
                    caller_params[str(k)] = v

        safe_query = urlencode(caller_params, doseq=True)
        safe_url = urlunsplit(("https", "api.orats.io", path, safe_query, ""))

        wire_params = dict(caller_params)
        if not is_credential_proxy_mode(self.config, self._environ):
            token = resolve_orats_token(self.config, self._environ)
            if not token:
                raise SafeHttpError("orats", 401, "ORATS_API_TOKEN is not configured")
            wire_params["token"] = token

        base_url = urlunsplit(("https", "api.orats.io", path, parsed.query, ""))
        resp = await self._send_capped_get(
            base_url,
            params=wire_params,
            headers={"Accept": "application/json", "User-Agent": "stock-agent/2.0"},
            timeout=timeout,
            max_bytes=max_bytes,
            provider="orats",
            safe_url_for_response=safe_url,
        )

        if resp.status_code in {301, 302, 303, 307, 308}:
            location = (resp.headers.get("Location") or "").strip()
            if not location:
                raise SafeHttpError("orats", resp.status_code, "ORATS redirect missing Location header")
            loc_parts = urlsplit(location)
            loc_host = (loc_parts.hostname or "").lower()
            loc_query_low = f"&{loc_parts.query.lower()}"
            if (
                loc_parts.scheme.lower() != "https"
                or not is_allowed_s3_redirect_host(loc_host)
                or "&token=" in loc_query_low
            ):
                raise SafeHttpError("orats", resp.status_code, "disallowed ORATS redirect target")

            safe_s3_url = urlunsplit(("https", loc_host, loc_parts.path, "", ""))
            resp = await self._send_capped_get(
                location,
                params=None,
                headers={"Accept": "application/json"},
                timeout=timeout,
                max_bytes=max(max_bytes, DEFAULT_ORATS_S3_MAX_BYTES),
                provider="orats",
                safe_url_for_response=safe_s3_url,
            )
            if resp.status_code in {301, 302, 303, 307, 308}:
                raise SafeHttpError("orats", resp.status_code, "ORATS S3 redirect exceeded 1 hop")

        if resp.status_code >= 400:
            retry_after = _parse_retry_after(resp.headers)
            detail = ""
            try:
                payload = resp.json()
                if isinstance(payload, dict):
                    msg = payload.get("message") or payload.get("error") or ""
                    if isinstance(msg, str) and msg.strip():
                        detail = f": {scrub_secrets(msg.strip())[:180]}"
            except ValueError:
                pass
            raise SafeHttpError(
                "orats",
                resp.status_code,
                f"ORATS HTTP {resp.status_code} on {path}{detail}",
                retry_after_s=retry_after,
            )

        return resp

    async def get(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        parsed = urlsplit(url)
        if (parsed.hostname or "").lower() == "api.orats.io":
            return await self.get_orats(url, params=params, timeout=timeout)
        merged_headers = self.default_headers_for_url(url)
        if headers:
            merged_headers.update(headers)
        kwargs: dict[str, Any] = {}
        if params is not None:
            kwargs["params"] = params
        if merged_headers:
            kwargs["headers"] = merged_headers
        if timeout is not None:
            kwargs["timeout"] = timeout
        return await self._raw().get(url, **kwargs)

    async def post(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        json: Any = None,
        data: Any = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        parsed = urlsplit(url)
        if (parsed.hostname or "").lower() == "api.orats.io":
            raise SafeHttpError("orats", None, "POST to api.orats.io is disallowed in runtime")
        merged_headers = self.default_headers_for_url(url)
        if headers:
            merged_headers.update(headers)
        kwargs: dict[str, Any] = {}
        if params is not None:
            kwargs["params"] = params
        if merged_headers:
            kwargs["headers"] = merged_headers
        if json is not None:
            kwargs["json"] = json
        if data is not None:
            kwargs["data"] = data
        if timeout is not None:
            kwargs["timeout"] = timeout
        return await self._raw().post(url, **kwargs)

    async def aclose(self) -> None:
        if self._owned_client is not None and not self._owned_client.is_closed:
            await self._owned_client.aclose()
            self._owned_client = None
