"""Shared HTTP transport, outbound HTTPS allow-list, ORATS S3 redirect guard, and unified redaction.

Guarantees:
- Outbound requests via ``DataHttpClient`` are restricted to an explicit HTTPS host,
  method, and path allow-list (``ALLOWED_HTTPS_HOSTS``); ``http://``, ``wss://``,
  embedded URL credentials, non-443 ports, and unknown hosts fail closed.
- Query-string credentials (``token=``, ``apikey=``, ``api_key=``, ``secret=``) are
  forbidden on every host EXCEPT ``GET https://api.orats.io/datav2/*`` via
  ``DataHttpClient.get_orats`` / ``DataHttpClient.get``, which injects
  ``ORATS_API_TOKEN`` internally (never in caller URLs or logs) and attaches a
  token-free ``httpx.Request`` to the returned ``httpx.Response``.
- Automatic redirects are disabled (``follow_redirects=False``). Presigned S3
  redirects (``301/302/303/307/308``) from ``api.orats.io`` are handled manually
  for at most 1 hop to verified AWS S3 HTTPS hosts with zero auth/cookie/referer
  headers, no leaked ORATS ``token``, and a streaming byte cap.
- ``scrub_secrets``, ``SafeHttpError`` (raised ``from None``), and
  ``RedactingLogFilter`` delegate to ``logging_setup.redact_text`` so logs,
  exceptions, and alerts share one unified redactor.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import logging
import os
from pathlib import Path
import re
import traceback
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from stock_agent.config import Config
from stock_agent.logging_setup import redact_text

DEFAULT_ORATS_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_ORATS_S3_MAX_BYTES = 8 * 1024 * 1024

_FORBIDDEN_QUERY_SECRET_KEYS = frozenset({
    "apikey",
    "api_key",
    "token",
    "access_token",
    "secret",
    "password",
    "auth",
    "key",
    "email",
})

ALLOWED_HTTPS_HOSTS: dict[str, frozenset[str]] = {
    "paper-api.alpaca.markets": frozenset({"GET", "POST", "DELETE", "PATCH"}),
    "api.alpaca.markets": frozenset({"GET", "POST", "DELETE", "PATCH"}),
    "data.alpaca.markets": frozenset({"GET"}),
    "finnhub.io": frozenset({"GET"}),
    "financialmodelingprep.com": frozenset({"GET"}),
    "data.sec.gov": frozenset({"GET"}),
    "www.sec.gov": frozenset({"GET"}),
    "efts.sec.gov": frozenset({"GET"}),
    "sec.gov": frozenset({"GET"}),
    "api.orats.io": frozenset({"GET"}),
    "api.unusualwhales.com": frozenset({"GET"}),
    "api.openai.com": frozenset({"POST"}),
    "api.anthropic.com": frozenset({"POST"}),
    "api.perplexity.ai": frozenset({"POST"}),
    "discord.com": frozenset({"GET", "POST"}),
    "discordapp.com": frozenset({"GET", "POST"}),
    "api.telegram.org": frozenset({"GET", "POST"}),
    "hc-ping.com": frozenset({"GET", "POST", "HEAD"}),
}

_UW_ALLOWED_PATH_PREFIXES: tuple[str, ...] = (
    "/api/option-trades/",
    "/api/screener/",
    "/api/stock/",
    "/api/market/",
    "/api/net-flow/",
    "/api/darkpool/",
    "/api/news/headlines",
    "/api/etfs/",
    "/api/seasonality/",
)
_UW_FORBIDDEN_PATH_PREFIXES: tuple[str, ...] = (
    "/api/portfolio",
    "/api/watchlists",
    "/api/alerts",
)
_UW_DEPRECATED_TICKER_FLOW_RE = re.compile(r"^/api/stock/[^/]+/flow-alerts/?$", re.IGNORECASE)

_S3_HOST_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^s3\.amazonaws\.com$"),
    re.compile(r"^s3[.-][a-z0-9-]+\.amazonaws\.com$"),
    re.compile(r"^[a-z0-9][a-z0-9.-]*\.s3\.amazonaws\.com$"),
    re.compile(r"^[a-z0-9][a-z0-9.-]*\.s3[.-][a-z0-9-]+\.amazonaws\.com$"),
)

_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_TRUTHY = {"1", "true", "yes", "on"}


class SafeHttpError(httpx.HTTPError, RuntimeError):
    """Sanitized HTTP transport error guaranteed free of raw URLs/tokens in cause chains."""

    def __init__(
        self,
        provider: str,
        status_code: int | None,
        safe_message: str,
        *,
        retry_after_s: float | None = None,
        config: Any = None,
    ) -> None:
        cleaned = scrub_secrets(str(safe_message), config=config)
        httpx.HTTPError.__init__(self, cleaned)
        self.provider = str(provider)
        self.status_code = status_code
        self.safe_message = cleaned
        self.retry_after_s = retry_after_s


def scrub_secrets(
    text: str,
    *,
    config: Any = None,
    secrets: Iterable[str] = (),
) -> str:
    """Redact query-string, S3 presigned, header, and configured secrets from text."""
    if not text:
        return text
    return redact_text(
        text,
        secrets=secrets,
        include_config_secrets=True,
        config=config,
    )


def _scrub_arg(value: Any, *, config: Any = None) -> Any:
    if isinstance(value, str):
        return scrub_secrets(value, config=config)
    if isinstance(value, tuple):
        return tuple(_scrub_arg(item, config=config) for item in value)
    if isinstance(value, list):
        return [_scrub_arg(item, config=config) for item in value]
    if isinstance(value, dict):
        return {k: _scrub_arg(v, config=config) for k, v in value.items()}
    if type(value).__name__ in {"URL", "Request"}:
        return scrub_secrets(str(value), config=config)
    return value


class RedactingLogFilter(logging.Filter):
    """Logging filter that scrubs secrets from messages, args, and exception tracebacks."""

    def __init__(self, config: Any = None) -> None:
        super().__init__()
        self._config = config

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = scrub_secrets(record.msg, config=self._config)
        elif record.msg is not None:
            record.msg = scrub_secrets(str(record.msg), config=self._config)

        if record.args:
            if isinstance(record.args, dict):
                record.args = {k: _scrub_arg(v, config=self._config) for k, v in record.args.items()}
            elif isinstance(record.args, tuple):
                record.args = tuple(_scrub_arg(a, config=self._config) for a in record.args)
            else:
                record.args = (_scrub_arg(record.args, config=self._config),)

        if record.exc_info:
            formatted = "".join(traceback.format_exception(*record.exc_info)).rstrip("\n")
            record.exc_text = scrub_secrets(formatted, config=self._config)
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = scrub_secrets(record.exc_text, config=self._config)

        if record.stack_info:
            record.stack_info = scrub_secrets(record.stack_info, config=self._config)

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


def is_allowed_s3_redirect_host(hostname: str) -> bool:
    """Return True only for canonical AWS S3 hosts (`s3.amazonaws.com`, `<bucket>.s3.<region>.amazonaws.com`)."""
    host = (hostname or "").strip().lower().rstrip(".")
    if not host or ".." in host:
        return False
    return any(pattern.fullmatch(host) is not None for pattern in _S3_HOST_PATTERNS)


is_allowed_orats_s3_redirect_host = is_allowed_s3_redirect_host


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
            config=config,
        )
    return True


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
    """Build Unusual Whales Bearer authentication headers (header-only; never query-string)."""
    env = os.environ if environ is None else environ
    key = (
        getattr(config, "UNUSUAL_WHALES_API_KEY", "")
        or getattr(config, "UW_API_TOKEN", "")
        or env.get("UNUSUAL_WHALES_API_KEY", "")
        or env.get("UW_API_TOKEN", "")
    ).strip()
    if not key:
        if is_credential_proxy_mode(config, environ):
            return {"Accept": "application/json", "User-Agent": "stock-agent/2.0"}
        return {}
    return {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "User-Agent": "stock-agent/2.0",
    }


def _host_matches(hostname: str, domain: str) -> bool:
    return hostname == domain or hostname.endswith(f".{domain}")


def _has_dot_segment(path: str) -> bool:
    segments = path.split("/")
    return any(seg in {"..", "."} for seg in segments if seg)


def _provider_for_host(host: str) -> str:
    if host == "api.orats.io":
        return "orats"
    if host == "api.unusualwhales.com":
        return "unusual_whales"
    if _host_matches(host, "alpaca.markets"):
        return "alpaca"
    if _host_matches(host, "finnhub.io"):
        return "finnhub"
    if _host_matches(host, "financialmodelingprep.com"):
        return "fmp"
    if _host_matches(host, "sec.gov"):
        return "sec"
    return "http_safety"


def validate_orats_s3_redirect_url(
    location: str,
    *,
    orats_token: str = "",
    status_code: int | None = None,
    config: Any = None,
) -> str:
    """Validate an ORATS 3xx Location target against the 1-hop S3 security contract."""
    if not location or not isinstance(location, str):
        raise SafeHttpError(
            "orats", status_code, "ORATS redirect missing Location header", config=config
        )
    parsed = urlsplit(location.strip())
    if parsed.scheme.lower() != "https":
        raise SafeHttpError(
            "orats", status_code, "disallowed ORATS redirect target (non-HTTPS)", config=config
        )
    if parsed.username or parsed.password:
        raise SafeHttpError(
            "orats", status_code, "disallowed ORATS redirect target (embedded credentials)", config=config
        )
    if parsed.port not in (None, 443):
        raise SafeHttpError(
            "orats", status_code, "disallowed ORATS redirect target (non-443 port)", config=config
        )
    host = (parsed.hostname or "").lower()
    if not is_allowed_s3_redirect_host(host):
        raise SafeHttpError(
            "orats",
            status_code,
            f"disallowed ORATS redirect target host {host or '<empty>'}",
            config=config,
        )
    for q_key, _ in parse_qsl(parsed.query, keep_blank_values=True):
        if q_key.strip().lower() == "token":
            raise SafeHttpError(
                "orats",
                status_code,
                "disallowed ORATS redirect target leaked token query parameter",
                config=config,
            )
    if orats_token and orats_token in location:
        raise SafeHttpError(
            "orats",
            status_code,
            "disallowed ORATS redirect target leaked ORATS credential value",
            config=config,
        )
    return location.strip()


def validate_outbound_url(
    url: str,
    *,
    method: str = "GET",
    params: Mapping[str, Any] | None = None,
    allow_orats_query_token: bool = False,
    config: Any = None,
) -> tuple[str, str]:
    """Validate scheme, host, method, path, and query parameters against allow-list."""
    if not url or not isinstance(url, str):
        raise SafeHttpError("http_safety", None, "Outbound URL must be a non-empty string", config=config)
    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    if scheme != "https":
        raise SafeHttpError(
            "http_safety",
            None,
            f"Blocked non-HTTPS scheme {scheme or '<empty>'} in outbound request",
            config=config,
        )
    if parsed.username or parsed.password:
        raise SafeHttpError(
            "http_safety",
            None,
            "Blocked embedded credentials in outbound URL",
            config=config,
        )
    if parsed.port not in (None, 443):
        raise SafeHttpError(
            "http_safety",
            None,
            f"Blocked non-443 port {parsed.port} in outbound URL",
            config=config,
        )
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or host not in ALLOWED_HTTPS_HOSTS:
        raise SafeHttpError(
            "http_safety",
            None,
            f"Outbound host {host or '<empty>'} is not in ALLOWED_HTTPS_HOSTS",
            config=config,
        )
    verb = method.strip().upper()
    provider = _provider_for_host(host)
    allowed_methods = ALLOWED_HTTPS_HOSTS[host]
    if verb not in allowed_methods:
        raise SafeHttpError(
            provider,
            None,
            f"HTTP method {verb} is not allowed for host {host}",
            config=config,
        )
    path = parsed.path or "/"
    if _has_dot_segment(path) or "%2e%2e" in path.lower():
        raise SafeHttpError(
            provider,
            None,
            f"Blocked path traversal segment on {host}",
            config=config,
        )

    query_keys: list[str] = [k.strip().lower() for k, _ in parse_qsl(parsed.query, keep_blank_values=True)]
    if params:
        query_keys.extend(str(k).strip().lower() for k in params.keys())

    if host == "api.orats.io":
        if not (path == "/datav2" or path.startswith("/datav2/")) or path.lower().endswith(".csv"):
            raise SafeHttpError(
                "orats",
                None,
                f"disallowed ORATS path {path!r} (only JSON /datav2/* allowed)",
                config=config,
            )
        for qk in query_keys:
            if qk == "token" and allow_orats_query_token:
                continue
            if qk in _FORBIDDEN_QUERY_SECRET_KEYS:
                raise SafeHttpError(
                    "orats",
                    None,
                    f"Query parameter {qk!r} is forbidden on {host} unless injected by DataHttpClient",
                    config=config,
                )
    elif host == "api.unusualwhales.com":
        low_path = path.lower()
        if any(low_path.startswith(bad) for bad in _UW_FORBIDDEN_PATH_PREFIXES):
            raise SafeHttpError(
                "unusual_whales",
                None,
                f"Unusual Whales account/mutation path {path!r} is forbidden",
                config=config,
            )
        if _UW_DEPRECATED_TICKER_FLOW_RE.match(path):
            raise SafeHttpError(
                "unusual_whales",
                None,
                "Deprecated /api/stock/{ticker}/flow-alerts path is blocked; use /api/option-trades/flow-alerts",
                config=config,
            )
        if not any(path.startswith(prefix) for prefix in _UW_ALLOWED_PATH_PREFIXES):
            raise SafeHttpError(
                "unusual_whales",
                None,
                f"Unusual Whales path {path!r} is outside read-only allow-list",
                config=config,
            )
        for qk in query_keys:
            if qk in _FORBIDDEN_QUERY_SECRET_KEYS:
                raise SafeHttpError(
                    "unusual_whales",
                    None,
                    f"Credential query parameter {qk!r} is forbidden on {host}",
                    config=config,
                )
    else:
        for qk in query_keys:
            if qk in _FORBIDDEN_QUERY_SECRET_KEYS:
                raise SafeHttpError(
                    provider,
                    None,
                    f"Credential query parameter {qk!r} is forbidden on {host}",
                    config=config,
                )

    return host, path


def build_orats_url(
    endpoint: str,
    *,
    params: Mapping[str, Any] | None = None,
    config: Any = Config,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build validated ORATS URL and query params with controlled ``token`` injection."""
    stripped = endpoint.strip()
    if stripped.startswith(("https://", "http://")):
        url = stripped
    elif stripped.startswith("/"):
        url = f"https://api.orats.io{stripped}"
    else:
        rel = stripped if stripped.startswith("datav2/") else f"datav2/{stripped}"
        url = f"https://api.orats.io/{rel}"

    clean_params: dict[str, Any] = {}
    if params:
        for k, v in params.items():
            if v is None:
                continue
            if str(k).strip().lower() in _FORBIDDEN_QUERY_SECRET_KEYS:
                raise SafeHttpError(
                    "orats",
                    None,
                    f"caller must not pass {k!r} parameter directly",
                    config=config,
                )
            clean_params[str(k)] = v

    validate_outbound_url(url, method="GET", params=clean_params, allow_orats_query_token=False, config=config)

    if not is_credential_proxy_mode(config, environ):
        token = resolve_orats_token(config, environ)
        if not token:
            raise SafeHttpError("orats", 401, "ORATS_API_TOKEN is not configured", config=config)
        clean_params["token"] = token
    return url, clean_params


def _parse_retry_after(headers: Mapping[str, str]) -> float | None:
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if not raw:
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    if val < 0 or val != val:
        return None
    return min(val, 300.0)


def _scrub_response_request(resp: httpx.Response, *, config: Any = None) -> httpx.Response:
    """Replace ``resp._request`` URL with a scrubbed URL so ``resp.request`` never leaks secrets."""
    req = getattr(resp, "_request", None)
    if req is None:
        return resp
    raw_url = str(req.url)
    scrubbed_url = scrub_secrets(raw_url, config=config)
    if scrubbed_url != raw_url:
        parsed = urlsplit(raw_url)
        safe_pairs = [
            (
                k,
                "REDACTED"
                if k.strip().lower()
                in {
                    "token",
                    "apikey",
                    "api_key",
                    "access_token",
                    "secret",
                    "password",
                    "x-amz-signature",
                    "x-amz-credential",
                    "x-amz-security-token",
                    "awsaccesskeyid",
                    "signature",
                }
                else v,
            )
            for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        ]
        rebuilt = urlunsplit((
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            urlencode(safe_pairs),
            parsed.fragment,
        ))
        resp._request = httpx.Request(req.method, rebuilt)
    return resp


def _raise_clean(err: SafeHttpError) -> None:
    err.__cause__ = None
    err.__context__ = None
    err.__suppress_context__ = True
    raise err from None


class DataHttpClient:
    """Shared async HTTP transport for market-data, ORATS, Unusual Whales, news, and filings."""

    def __init__(
        self,
        config: Any = Config,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float = 12.0,
        environ: Mapping[str, str] | None = None,
        orats_s3_max_bytes: int = DEFAULT_ORATS_S3_MAX_BYTES,
    ) -> None:
        configure_safe_http_logging()
        self.config = config
        self.timeout = timeout
        self._environ = environ
        self.orats_s3_max_bytes = int(orats_s3_max_bytes)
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
        if parsed.scheme.lower() != "https" or parsed.username or parsed.password:
            return {}
        if parsed.port not in (None, 443):
            return {}
        host = (parsed.hostname or "").lower()
        if not host or host not in ALLOWED_HTTPS_HOSTS:
            return {}
        if host == "api.orats.io":
            return {"Accept": "application/json", "User-Agent": "stock-agent/2.0"}
        if host == "api.unusualwhales.com":
            return unusual_whales_headers(self.config, self._environ)
        if _host_matches(host, "alpaca.markets"):
            return alpaca_headers(self.config)
        if _host_matches(host, "finnhub.io"):
            return finnhub_headers(self.config)
        if _host_matches(host, "financialmodelingprep.com"):
            return fmp_headers(self.config)
        if _host_matches(host, "sec.gov"):
            return sec_headers(self.config)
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
        strip_auth_headers: bool = False,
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
        if strip_auth_headers:
            for forbidden_hdr in (
                "authorization",
                "cookie",
                "referer",
                "apca-api-key-id",
                "apca-api-secret-key",
            ):
                if forbidden_hdr in request.headers:
                    del request.headers[forbidden_hdr]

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
                            config=self.config,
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
                        config=self.config,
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
            _raise_clean(
                SafeHttpError(
                    provider,
                    None,
                    f"{provider} request timed out ({safe_url_for_response})",
                    config=self.config,
                )
            )
        except httpx.HTTPError as exc:
            if resp is not None:
                await resp.aclose()
            _raise_clean(
                SafeHttpError(
                    provider,
                    None,
                    f"{provider} transport error ({type(exc).__name__}) on {safe_url_for_response}",
                    config=self.config,
                )
            )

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
        max_bytes: int | None = None,
    ) -> httpx.Response:
        """Issue an allow-listed GET to `https://api.orats.io/datav2/*` with safe query-param auth."""
        direct_cap = DEFAULT_ORATS_MAX_BYTES if max_bytes is None else int(max_bytes)
        s3_cap = self.orats_s3_max_bytes if max_bytes is None else int(max_bytes)

        if path_or_url.startswith("/"):
            full_url = f"https://api.orats.io{path_or_url}"
        else:
            full_url = path_or_url

        parsed = urlsplit(full_url)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""

        if scheme != "https" or host != "api.orats.io" or parsed.username or parsed.password or parsed.port not in (None, 443):
            raise SafeHttpError("orats", None, "disallowed ORATS host or scheme", config=self.config)
        if _has_dot_segment(path) or "%2e%2e" in path.lower():
            raise SafeHttpError("orats", None, "disallowed ORATS path traversal", config=self.config)
        if not path.startswith("/datav2/") or path.lower().endswith(".csv"):
            raise SafeHttpError(
                "orats", None, f"disallowed ORATS path: {scrub_secrets(path, config=self.config)}", config=self.config
            )
        if parsed.query:
            for qk, _ in parse_qsl(parsed.query, keep_blank_values=True):
                if qk.strip().lower() in _FORBIDDEN_QUERY_SECRET_KEYS:
                    raise SafeHttpError(
                        "orats", None, "inline token or email query parameter is forbidden", config=self.config
                    )

        caller_params: dict[str, Any] = {}
        if params:
            for k, v in params.items():
                k_low = str(k).strip().lower()
                if k_low in _FORBIDDEN_QUERY_SECRET_KEYS:
                    raise SafeHttpError(
                        "orats", None, f"caller must not pass {k_low!r} parameter directly", config=self.config
                    )
                if v is not None:
                    caller_params[str(k)] = v

        safe_query = urlencode(caller_params, doseq=True)
        safe_url = urlunsplit(("https", "api.orats.io", path, safe_query, ""))

        wire_params = dict(caller_params)
        token = ""
        if not is_credential_proxy_mode(self.config, self._environ):
            token = resolve_orats_token(self.config, self._environ)
            if not token:
                raise SafeHttpError("orats", 401, "ORATS_API_TOKEN is not configured", config=self.config)
            wire_params["token"] = token

        base_url = urlunsplit(("https", "api.orats.io", path, parsed.query, ""))
        resp = await self._send_capped_get(
            base_url,
            params=wire_params,
            headers={"Accept": "application/json", "User-Agent": "stock-agent/2.0"},
            timeout=timeout,
            max_bytes=direct_cap,
            provider="orats",
            safe_url_for_response=safe_url,
            strip_auth_headers=True,
        )

        if resp.status_code in _REDIRECT_STATUS_CODES:
            location = (resp.headers.get("Location") or resp.headers.get("location") or "").strip()
            s3_target = validate_orats_s3_redirect_url(
                location,
                orats_token=token,
                status_code=resp.status_code,
                config=self.config,
            )
            loc_parts = urlsplit(s3_target)
            loc_host = (loc_parts.hostname or "").lower()
            safe_s3_url = urlunsplit(("https", loc_host, loc_parts.path, "", ""))
            resp = await self._send_capped_get(
                s3_target,
                params=None,
                headers={"Accept": "application/json"},
                timeout=timeout,
                max_bytes=s3_cap,
                provider="orats",
                safe_url_for_response=safe_s3_url,
                strip_auth_headers=True,
            )
            if resp.status_code in _REDIRECT_STATUS_CODES:
                raise SafeHttpError(
                    "orats", resp.status_code, "ORATS S3 redirect exceeded 1 hop", config=self.config
                )

        if resp.status_code >= 400:
            retry_after = _parse_retry_after(resp.headers)
            detail = ""
            try:
                payload = resp.json()
                if isinstance(payload, dict):
                    msg = payload.get("message") or payload.get("error") or ""
                    if isinstance(msg, str) and msg.strip():
                        detail = f": {scrub_secrets(msg.strip(), config=self.config)[:180]}"
            except ValueError:
                pass
            raise SafeHttpError(
                "orats",
                resp.status_code,
                f"ORATS HTTP {resp.status_code} on {path}{detail}",
                retry_after_s=retry_after,
                config=self.config,
            )

        return resp

    async def get(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        max_bytes: int | None = None,
    ) -> httpx.Response:
        parsed = urlsplit(url)
        if (parsed.hostname or "").lower() == "api.orats.io":
            return await self.get_orats(url, params=params, timeout=timeout, max_bytes=max_bytes)

        host, _ = validate_outbound_url(
            url,
            method="GET",
            params=params,
            allow_orats_query_token=False,
            config=self.config,
        )
        provider = _provider_for_host(host)
        merged_headers = self.default_headers_for_url(url)
        if host == "api.unusualwhales.com" and "Authorization" not in merged_headers:
            if not is_credential_proxy_mode(self.config, self._environ):
                raise SafeHttpError(
                    "unusual_whales",
                    None,
                    "UNUSUAL_WHALES_API_KEY is missing",
                    config=self.config,
                )
        if headers:
            merged_headers.update(headers)
        kwargs: dict[str, Any] = {"follow_redirects": False}
        if params is not None:
            kwargs["params"] = params
        if merged_headers:
            kwargs["headers"] = merged_headers
        if timeout is not None:
            kwargs["timeout"] = timeout
        try:
            resp = await self._raw().get(url, **kwargs)
        except httpx.HTTPError as exc:
            _raise_clean(
                SafeHttpError(
                    provider,
                    None,
                    f"{provider} transport error ({type(exc).__name__}): {scrub_secrets(str(exc), config=self.config)}",
                    config=self.config,
                )
            )
        if resp.status_code in _REDIRECT_STATUS_CODES:
            raise SafeHttpError(
                provider,
                resp.status_code,
                f"Blocked unexpected HTTP {resp.status_code} redirect from {host}",
                retry_after_s=_parse_retry_after(resp.headers),
                config=self.config,
            )
        return _scrub_response_request(resp, config=self.config)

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
        host, _ = validate_outbound_url(
            url,
            method="POST",
            params=params,
            allow_orats_query_token=False,
            config=self.config,
        )
        provider = _provider_for_host(host)
        merged_headers = self.default_headers_for_url(url)
        if headers:
            merged_headers.update(headers)
        kwargs: dict[str, Any] = {"follow_redirects": False}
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
        try:
            resp = await self._raw().post(url, **kwargs)
        except httpx.HTTPError as exc:
            _raise_clean(
                SafeHttpError(
                    provider,
                    None,
                    f"{provider} transport error ({type(exc).__name__}): {scrub_secrets(str(exc), config=self.config)}",
                    config=self.config,
                )
            )
        if resp.status_code in _REDIRECT_STATUS_CODES:
            raise SafeHttpError(
                provider,
                resp.status_code,
                f"Blocked unexpected HTTP {resp.status_code} redirect from {host}",
                config=self.config,
            )
        return _scrub_response_request(resp, config=self.config)

    async def aclose(self) -> None:
        if self._owned_client is not None and not self._owned_client.is_closed:
            await self._owned_client.aclose()
            self._owned_client = None


__all__ = [
    "ALLOWED_HTTPS_HOSTS",
    "DEFAULT_ORATS_MAX_BYTES",
    "DEFAULT_ORATS_S3_MAX_BYTES",
    "DataHttpClient",
    "RedactingLogFilter",
    "SafeHttpError",
    "alpaca_headers",
    "build_orats_url",
    "configure_safe_http_logging",
    "finnhub_headers",
    "fmp_headers",
    "install_redacting_filter",
    "is_allowed_orats_s3_redirect_host",
    "is_allowed_s3_redirect_host",
    "is_credential_proxy_mode",
    "resolve_orats_token",
    "scrub_secrets",
    "sec_headers",
    "unusual_whales_headers",
    "validate_orats_s3_redirect_url",
    "validate_outbound_url",
]
