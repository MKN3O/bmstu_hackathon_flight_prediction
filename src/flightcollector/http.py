"""HTTP-клиент с ретраями (экспоненциальный backoff + jitter, Retry-After) и лимитом частоты на хост."""

from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import HttpConfig

log = logging.getLogger(__name__)

RETRY_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})


class FetchError(RuntimeError):
    """Запрос не удался окончательно (после ретраев или с неретраибельным статусом)."""

    def __init__(self, message: str, response: httpx.Response | None = None):
        super().__init__(message)
        self.response = response

    @property
    def status_code(self) -> int | None:
        return self.response.status_code if self.response is not None else None


class HostRateLimiter:
    """Гарантирует паузу не меньше min_interval между запросами к одному хосту."""

    def __init__(self, min_interval: dict[str, float], default: float = 0.0):
        self._min = min_interval
        self._default = default
        self._last: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def wait(self, host: str) -> None:
        lock = self._locks.setdefault(host, asyncio.Lock())
        async with lock:
            interval = self._min.get(host, self._default)
            delay = self._last.get(host, -math.inf) + interval - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._last[host] = time.monotonic()


def _retry_after_s(resp: httpx.Response) -> float | None:
    value = resp.headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError):
        return None


class HttpClient:
    def __init__(self, cfg: HttpConfig, transport: httpx.AsyncBaseTransport | None = None):
        self.cfg = cfg
        self._client = httpx.AsyncClient(
            timeout=cfg.timeout_s,
            headers={"User-Agent": cfg.user_agent},
            follow_redirects=True,
            transport=transport,
        )
        self._limiter = HostRateLimiter(cfg.min_interval_s)

    async def __aenter__(self) -> HttpClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def get(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        retry_statuses: frozenset[int] = RETRY_STATUSES,
    ) -> httpx.Response:
        return await self.request("GET", url, params=params, headers=headers, retry_statuses=retry_statuses)

    async def request(
        self,
        method: str,
        url: str,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        retry_statuses: frozenset[int] = RETRY_STATUSES,
    ) -> httpx.Response:
        """Запрос с ретраями. Статусы >= 400 вне retry_statuses сразу дают FetchError (с ответом внутри)."""
        host = urlsplit(url).hostname or ""
        last_err = "unknown"
        last_resp: httpx.Response | None = None
        attempts = self.cfg.max_retries + 1
        for attempt in range(attempts):
            await self._limiter.wait(host)
            wait: float | None = None
            try:
                resp = await self._client.request(method, url, params=params, data=data, headers=headers)
            except httpx.TransportError as exc:
                last_err = f"{type(exc).__name__}: {exc}"
            else:
                if resp.status_code < 400:
                    return resp
                if resp.status_code not in retry_statuses:
                    raise FetchError(f"{url}: HTTP {resp.status_code}: {resp.text[:300]}", resp)
                last_err, last_resp = f"HTTP {resp.status_code}", resp
                wait = _retry_after_s(resp)
            if attempt == attempts - 1:
                break
            if wait is None:
                wait = self.cfg.backoff_base_s * 2**attempt * random.uniform(0.5, 1.0)
            wait = min(wait, self.cfg.backoff_max_s)
            log.warning("%s: %s, повтор %d/%d через %.1f с", host, last_err, attempt + 1, attempts - 1, wait)
            await asyncio.sleep(wait)
        raise FetchError(f"{url}: не удалось после {attempts} попыток: {last_err}", last_resp)
