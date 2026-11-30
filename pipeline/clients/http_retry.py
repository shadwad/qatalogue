"""
Shared HTTP client with exponential backoff (+ jitter), Retry-After handling,
monotonic per-host rate limiting, and keep-alive connection pooling.

Non-retryable 4xx statuses (e.g. 400, 404) raise urllib.error.HTTPError immediately;
exhausted attempts raise RetriesExhausted.
"""
from __future__ import annotations

import atexit
import email.utils
import http.client
import io
import logging
import random
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Callable

logger = logging.getLogger("http")

RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECTS = 5
_MAX_RETRY_AFTER_SECONDS = 300.0

_pool_local = threading.local()
_pool_lock = threading.Lock()
_all_pooled_conns: set[http.client.HTTPConnection] = set()
_pace_lock = threading.Lock()
_last_request_by_origin: dict[str, float] = {}


class RetriesExhausted(RuntimeError):
    """Every attempt failed in a retryable way. `status` is the last HTTP status, or None for a network error."""

    def __init__(self, message: str, status: int | None):
        super().__init__(message)
        self.status = status


def doubling(limit: float = 60.0, start: float = 1.0, *, jitter: float = 0.25) -> Callable[[int], float]:
    """Waits of start, 2·start, 4·start, ... seconds after attempts 0, 1, 2, ..., capped at limit with optional jitter."""
    def _wait(attempt: int) -> float:
        base = min(limit, start * 2 ** attempt)
        if jitter > 0 and base > 0:
            factor = random.uniform(max(0.0, 1.0 - jitter), 1.0 + jitter)
            return min(limit, base * factor)
        return base

    return _wait


def parse_retry_after(value: str | None) -> float | None:
    """Parse an HTTP ``Retry-After`` header (delta-seconds or HTTP-date) into non-negative seconds."""
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        secs = float(text)
    except ValueError:
        try:
            dt = email.utils.parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        secs = (dt - datetime.now(timezone.utc)).total_seconds()
    if secs < 0:
        return 0.0
    return min(secs, _MAX_RETRY_AFTER_SECONDS)


def _origin_key(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _pace_origin(url: str, pause: float) -> None:
    """Enforce at most 1 request per ``pause`` seconds to each origin using monotonic wall time."""
    if pause <= 0:
        return
    key = _origin_key(url)
    with _pace_lock:
        now_t = time.monotonic()
        prev = _last_request_by_origin.get(key)
        wait = (pause - (now_t - prev)) if prev is not None else 0.0
        target = max(now_t, (prev + pause) if prev is not None else now_t)
        _last_request_by_origin[key] = target
    if wait > 0:
        time.sleep(wait)


def _thread_pool() -> dict[tuple[str, str, int], http.client.HTTPConnection]:
    pool = getattr(_pool_local, "conns", None)
    if pool is None:
        pool = {}
        _pool_local.conns = pool
    return pool


def _discard_conn(key: tuple[str, str, int], conn: http.client.HTTPConnection | None) -> None:
    pool = _thread_pool()
    if pool.get(key) is conn:
        pool.pop(key, None)
    if conn is not None:
        with _pool_lock:
            _all_pooled_conns.discard(conn)
        try:
            conn.close()
        except Exception:
            pass


def close_http_connections() -> None:
    """Close all pooled HTTP/HTTPS keep-alive connections across threads."""
    with _pool_lock:
        conns = list(_all_pooled_conns)
        _all_pooled_conns.clear()
    for conn in conns:
        try:
            conn.close()
        except Exception:
            pass
    pool = getattr(_pool_local, "conns", None)
    if pool is not None:
        pool.clear()


atexit.register(close_http_connections)


def _new_conn(scheme: str, host: str, port: int, timeout: float) -> http.client.HTTPConnection:
    if scheme == "https":
        return http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl.create_default_context())
    return http.client.HTTPConnection(host, port, timeout=timeout)


def _open_keepalive(
    url: str,
    *,
    data: bytes | None,
    headers: dict[str, str],
    timeout: float,
    read: Callable,
    shown: str | None = None,
):
    """Execute one HTTP/HTTPS request with keep-alive pooling and redirect handling."""
    cur_url = url
    method = "POST" if data is not None else "GET"
    body_data = data
    cur_headers = dict(headers)
    pool = _thread_pool()

    for _ in range(_MAX_REDIRECTS + 1):
        parsed = urllib.parse.urlsplit(cur_url)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https") or not parsed.hostname:
            with urllib.request.urlopen(urllib.request.Request(cur_url, data=body_data, headers=cur_headers),
                                        timeout=timeout) as response:
                return read(response)
        host = parsed.hostname
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        key = (scheme, host, port)

        req_headers = dict(cur_headers)
        if not any(k.lower() == "connection" for k in req_headers):
            req_headers["Connection"] = "keep-alive"
        if body_data is not None and not any(k.lower() == "content-length" for k in req_headers):
            req_headers["Content-Length"] = str(len(body_data))

        response = None
        conn = None
        for retry_stale in (True, False):
            reused = key in pool
            conn = pool.get(key)
            if conn is None:
                conn = _new_conn(scheme, host, port, timeout)
                pool[key] = conn
                with _pool_lock:
                    _all_pooled_conns.add(conn)
            else:
                conn.timeout = timeout
                if conn.sock is not None:
                    try:
                        conn.sock.settimeout(timeout)
                    except OSError:
                        pass
            try:
                conn.request(method, path, body=body_data, headers=req_headers)
                response = conn.getresponse()
                break
            except (http.client.RemoteDisconnected, http.client.BadStatusLine,
                    http.client.CannotSendRequest, BrokenPipeError, ConnectionResetError):
                _discard_conn(key, conn)
                if reused and retry_stale:
                    continue
                raise
            except Exception:
                _discard_conn(key, conn)
                raise

        assert response is not None and conn is not None
        status = response.status
        resp_headers = response.headers

        if status in _REDIRECT_STATUSES:
            location = resp_headers.get("Location")
            try:
                response.read()
            finally:
                if response.will_close:
                    _discard_conn(key, conn)
            if not location:
                raise urllib.error.HTTPError(cur_url, status, response.reason, resp_headers, io.BytesIO(b""))
            next_url = urllib.parse.urljoin(cur_url, location)
            next_parsed = urllib.parse.urlsplit(next_url)
            next_scheme = next_parsed.scheme.lower()
            next_host = next_parsed.hostname
            next_port = next_parsed.port or (443 if next_scheme == "https" else 80 if next_scheme == "http" else None)
            if (next_scheme, next_host, next_port) != (scheme, host, port):
                cur_headers = {
                    k: v for k, v in cur_headers.items()
                    if k.lower() not in ("authorization", "cookie")
                }
            cur_url = next_url
            if status in (301, 302, 303):
                method = "GET"
                body_data = None
            continue

        if status >= 400:
            try:
                err_body = response.read()
            finally:
                if response.will_close:
                    _discard_conn(key, conn)
            raise urllib.error.HTTPError(cur_url, status, response.reason, resp_headers, io.BytesIO(err_body))

        try:
            payload = read(response)
        except Exception:
            _discard_conn(key, conn)
            raise
        if response.will_close or not response.isclosed():
            _discard_conn(key, conn)
        return payload

    raise urllib.error.URLError(f"Too many redirects for {shown or url}")


def request(url: str, *, data: bytes | None = None, headers: dict | None = None, timeout: float = 60,
            attempts: int = 6, pause: float = 0.0, backoff: Callable[[int], float] = doubling(),
            read: Callable = lambda response: response.read(), parse: Callable = lambda body: body,
            parse_errors: tuple = (ValueError,), shown: str | None = None):
    """GET (or POST, with `data`) `url` and return parse(read(response)).

    pause     minimum interval in seconds between requests to the same origin (monotonic pacing)
    backoff   seconds to wait after a failed attempt, given the attempt number
    read      reads the body from the open response (e.g. only the first part of a page)
    parse     turns the body into the result; raising one of parse_errors counts as a cut-short response
    shown     the URL as logged (a client hides its API key this way)
    """
    shown = shown or url
    req_headers = headers or {}
    use_proxies = bool(urllib.request.getproxies())
    last, status = None, None
    for attempt in range(attempts):
        if pause:
            _pace_origin(url, pause)
        retry_after: float | None = None
        try:
            if use_proxies:
                with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=req_headers),
                                            timeout=timeout) as response:
                    body = read(response)
            else:
                body = _open_keepalive(url, data=data, headers=req_headers, timeout=timeout, read=read, shown=shown)
            return parse(body)
        except urllib.error.HTTPError as e:
            if e.code not in RETRY_STATUSES:
                raise
            if e.headers is not None:
                retry_after = parse_retry_after(e.headers.get("Retry-After"))
            e.close()  # the error response holds the connection open
            last, status = e, e.code
        except (OSError, http.client.HTTPException, *parse_errors) as e:   # URLError and timeouts are OSErrors
            last, status = e, None
        if attempt + 1 < attempts:
            wait = backoff(attempt)
            if retry_after is not None:
                wait = max(wait, retry_after)
            logger.warning(f"{last} for {shown}; retrying in {wait:g}s")
            time.sleep(wait)
    raise RetriesExhausted(f"Gave up on {shown} after {attempts} attempts: {last}", status)
