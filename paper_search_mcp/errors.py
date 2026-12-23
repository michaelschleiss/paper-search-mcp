"""Shared error handling for the academic sources.

A search that fails must never look like a search that found nothing: sources
raise SourceError, which the MCP server reports to the caller as a tool error.

Messages are built only from the status code, the exception type and the
server's response body. Exception strings from ``requests`` are never used,
because they contain the request URL (which may carry an API key) and header
values.
"""

import logging
import re
from typing import Any, Callable, Iterable, List, Optional

import requests

DEFAULT_TIMEOUT = 30
_MAX_DETAIL = 300
_REDACTED = "***"


class SourceError(RuntimeError):
    """A source could not answer a request."""

    def __init__(self, source: str, message: str, status: Optional[int] = None):
        super().__init__(f"{source}: {message}")
        self.source = source
        self.status = status


class _ApiKeyFilter(logging.Filter):
    """urllib3 logs request URLs at DEBUG level; mask key query parameters."""

    _PATTERN = re.compile(r"(api_key=)[^&\s\"']+")

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if "api_key=" in message:
            record.msg = self._PATTERN.sub(r"\1" + _REDACTED, message)
            record.args = ()
        return True


logging.getLogger("urllib3.connectionpool").addFilter(_ApiKeyFilter())


def _detail(response, secrets: Iterable[str]) -> str:
    """Short, key-free excerpt of an error response body."""
    text = ""
    try:
        data = response.json()
        if isinstance(data, dict):
            text = str(data.get("message") or data.get("error") or "")
    except ValueError:
        pass
    if not text:
        text = response.text or ""
        # HTML error pages are noise; XML and plain text carry the reason
        if "<html" in text[:500].lower():
            return ""
        text = re.sub(r"<[^>]+>", " ", text)
    for secret in secrets:
        text = text.replace(secret, _REDACTED)
    return " ".join(text.split())[:_MAX_DETAIL]


def request(
    source: str,
    get: Callable[..., Any],
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    allow_404: bool = False,
    hint: str = "",
    **kwargs,
):
    """Perform a GET and turn every failure into a SourceError.

    Args:
        source: Source name used in error messages.
        get: ``requests.get`` or a session's ``get``.
        url: Request URL.
        timeout: Timeout in seconds.
        allow_404: Return None on HTTP 404 instead of raising.
        hint: Advice appended to rate limit and access errors.
        **kwargs: Passed on to ``get``.
    """
    try:
        response = get(url, timeout=timeout, **kwargs)
    except requests.Timeout:
        raise SourceError(source, f"request timed out after {timeout}s") from None
    except requests.RequestException as e:
        raise SourceError(source, f"request failed ({type(e).__name__})") from None

    status = response.status_code
    if status == 404 and allow_404:
        return None
    if status < 400:
        return response

    secrets = [
        value
        for values in (kwargs.get("params"), kwargs.get("headers"))
        for name, value in (values or {}).items()
        if name.lower() in ("api_key", "x-api-key") and value
    ]
    if status == 429:
        message = "rate limited (HTTP 429)"
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            message += f", retry after {retry_after}s"
    elif status in (401, 403):
        message = f"access denied or blocked (HTTP {status})"
    else:
        message = f"HTTP {status}"
    detail = _detail(response, secrets)
    if detail:
        message += f": {detail}"
    if hint and status in (401, 403, 429):
        message += f" [{hint}]"
    raise SourceError(source, message, status)


def parse_json(source: str, response) -> dict:
    """Decode a JSON object response."""
    try:
        data = response.json()
    except ValueError:
        raise SourceError(source, "could not parse response (invalid JSON)") from None
    if not isinstance(data, dict):
        raise SourceError(source, "could not parse response (unexpected JSON)")
    return data


def require(source: str, data: dict, key: str):
    """Return data[key], raising if the response does not have the expected shape."""
    if key not in data:
        raise SourceError(source, f"unexpected response (no '{key}' field)")
    return data[key]


def parse_items(source: str, items: Iterable, parse: Callable) -> List:
    """Parse result items, skipping bad ones.

    If there were items but none could be parsed, that is a failure rather than
    an empty result.
    """
    items = list(items)
    parsed = []
    for item in items:
        try:
            result = parse(item)
        except Exception as e:
            logging.getLogger(__name__).warning(
                "%s: failed to parse a result (%s)", source, type(e).__name__
            )
            continue
        if result is not None:
            parsed.append(result)
    if items and not parsed:
        raise SourceError(source, f"could not parse any of {len(items)} results")
    return parsed
