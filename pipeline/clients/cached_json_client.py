"""Shared base class and typed result for cached JSON HTTP API clients.

Distinguishes terminal responses (``status='ok'`` and ``status='not_found'``) from transient
outages (``status='error'``) so callers never stamp ``*_fetched_at`` or cache negative misses
when an upstream service times out, rate-limits, or returns 5xx.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from typing import Any, Callable, Literal
import urllib.error

from pipeline.clients import cache_store
from pipeline.clients.http_retry import RetriesExhausted, doubling, request
from pipeline.core.api_config import get_email

FetchStatus = Literal["ok", "not_found", "error"]


@dataclass(frozen=True)
class FetchResult:
    """Typed outcome of a cached API lookup."""

    status: FetchStatus
    data: Any = None
    http_status: int | None = None
    error: str | None = None

    @property
    def is_terminal(self) -> bool:
        """True when the lookup settled cleanly (found or confirmed not-found) and need not be retried."""
        return self.status in ("ok", "not_found")


class CachedJsonClient:
    """Base class for CC0 / build-time JSON metadata clients backed by ``api_cache.db``."""

    def __init__(
        self,
        email: str | None = None,
        *,
        pause: float = 0.1,
        timeout: float = 30.0,
        attempts: int = 4,
        backoff: Callable[[int], float] | None = None,
        cache_table: str = "api_cache",
        logger_name: str = "CachedJsonClient",
        extra_headers: dict[str, str] | None = None,
    ):
        self.email = email or get_email()
        self.headers = {"User-Agent": f"Qatalogue (mailto:{self.email})", "Accept": "application/json"}
        if extra_headers:
            self.headers.update(extra_headers)
        self.pause = pause
        self.timeout = timeout
        self.attempts = attempts
        self.backoff = backoff or doubling(start=2)
        self.cache_table = cache_table
        self.logger = logging.getLogger(logger_name)

    def fetch_json_result(
        self,
        url: str,
        *,
        bypass_cache: bool = False,
        shown: str | None = None,
        label: str | None = None,
        not_found_statuses: tuple[int, ...] = (404,),
        extract: Callable[[Any], Any] | None = None,
        cache_key: str | None = None,
    ) -> FetchResult:
        """Fetch and cache one JSON resource, returning a typed ``FetchResult``."""
        key = cache_key or url
        hit, cached = cache_store.get_cached(key, table=self.cache_table, bypass=bypass_cache)
        if hit:
            return FetchResult("ok", cached) if cached is not None else FetchResult("not_found", None)

        target_label = label or shown or url
        try:
            payload = request(
                url,
                headers=self.headers,
                timeout=self.timeout,
                attempts=self.attempts,
                pause=self.pause,
                backoff=self.backoff,
                parse=lambda body: json.loads(body.decode("utf-8")),
                shown=shown,
            )
            data = extract(payload) if extract is not None else payload
        except urllib.error.HTTPError as e:
            if e.code in not_found_statuses:
                cache_store.set_cached(key, None, table=self.cache_table)
                return FetchResult("not_found", None, http_status=e.code)
            self.logger.warning(f"{self.logger.name} HTTP {e.code} for {target_label}")
            return FetchResult("error", None, http_status=e.code, error=str(e))
        except RetriesExhausted as e:
            self.logger.warning(f"{self.logger.name} retries exhausted for {target_label}: {e}")
            return FetchResult("error", None, http_status=e.status, error=str(e))

        cache_store.set_cached(key, data, table=self.cache_table)
        if data is None:
            return FetchResult("not_found", None, http_status=200)
        return FetchResult("ok", data, http_status=200)
