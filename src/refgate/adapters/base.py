from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Literal, Protocol, TypeVar
import gzip
import time
import zlib
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from refgate.models import AuthorityRecord, BibtexRecord, CandidateRecord, PaperQuery


T = TypeVar("T")

TRANSIENT_HTTP_STATUS = {429, 500, 502, 503, 504}
DEFAULT_RETRY_ATTEMPTS = 3
DEFAULT_RETRY_BACKOFF_SECONDS = 2.0
MAX_RETRY_WAIT_SECONDS = 60.0


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _retry_after_seconds(exc: HTTPError) -> float | None:
    value = exc.headers.get("Retry-After") if exc.headers else None
    if value and value.strip().isdigit():
        return float(value.strip())
    return None


def is_transient_fetch_error(exc: BaseException) -> bool:
    """True for errors worth retrying: timeouts, dropped connections, 429 and 5xx."""
    if isinstance(exc, HTTPError):
        return exc.code in TRANSIENT_HTTP_STATUS
    if isinstance(exc, URLError):
        return isinstance(exc.reason, (TimeoutError, ConnectionError))
    return isinstance(exc, (TimeoutError, ConnectionError))


def fetch_with_retry(
    fetch_once: Callable[[], T],
    *,
    attempts: int = DEFAULT_RETRY_ATTEMPTS,
    backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
    max_wait_seconds: float = MAX_RETRY_WAIT_SECONDS,
    sleep: Callable[[float], None] | None = None,
) -> T:
    """Call ``fetch_once`` with bounded retries and exponential backoff.

    Only transient failures are retried (see ``is_transient_fetch_error``);
    anything else, and the last transient failure, is raised unchanged. A
    ``Retry-After`` header on 429/503 replaces the backoff, capped at
    ``max_wait_seconds``.
    """
    sleeper = sleep or _sleep
    attempts = max(1, attempts)
    for attempt in range(1, attempts + 1):
        try:
            return fetch_once()
        except Exception as exc:
            if attempt >= attempts or not is_transient_fetch_error(exc):
                raise
            wait = backoff_seconds * (2 ** (attempt - 1))
            if isinstance(exc, HTTPError):
                wait = _retry_after_seconds(exc) or wait
            sleeper(min(wait, max_wait_seconds))
    raise AssertionError("unreachable")


def default_fetcher(url: str) -> str:
    request = Request(url, headers={"User-Agent": "refgate/0.1", "Accept-Encoding": "gzip, deflate, identity"})
    with urlopen(request, timeout=30) as response:
        body = response.read()
        encoding = (response.headers.get("Content-Encoding") or "").lower()
        if "gzip" in encoding or body.startswith(b"\x1f\x8b"):
            body = gzip.decompress(body)
        elif "deflate" in encoding:
            body = zlib.decompress(body)
        return body.decode("utf-8", errors="replace")


@dataclass
class ExportEndpoint:
    format: Literal["bibtex", "ris", "endnote"]
    url: str
    confidence: Literal["high", "medium", "low", "none"]
    discovered_by: str
    is_official: bool


class SourceAdapter(Protocol):
    name: str
    role: Literal["discovery", "authority", "both"]

    def discover(self, query: PaperQuery) -> list[CandidateRecord]:
        ...

    def fetch_authority(self, candidate: CandidateRecord) -> AuthorityRecord | None:
        ...

    def find_export_endpoints(self, authority: AuthorityRecord) -> list[ExportEndpoint]:
        ...

    def fetch_bibtex(self, authority: AuthorityRecord, endpoint: ExportEndpoint) -> BibtexRecord | None:
        ...
