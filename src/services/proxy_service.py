"""Unified proxy-health-aware retry runner shared across scheduler, matrix engine, and reconciler."""
from __future__ import annotations

import threading
import time
from typing import Callable, TypeVar

from teamctl.proxy_router import ProxyHealthRouter
from teamctl.vendor.oauth_protocol import ProtocolError

T = TypeVar("T")

_PROXY_ISSUE_CODES = frozenset(
    {
        "proxy_error",
        "network_error",
        "challenge_blocked",
        "http_403",
        "http_429",
        "rate_limited",
        "quota_http_403",
        "quota_http_429",
        "authorize_error",
        "cf_challenge",
        "timeout",
    }
)


def is_proxy_or_rate_error(exc: Exception) -> bool:
    code = str(getattr(exc, "code", "") or "").strip().lower()
    status = int(getattr(exc, "status", 0) or 0)
    low = str(exc or "").lower()
    if code in _PROXY_ISSUE_CODES or status in {403, 408, 425, 429, 500, 502, 503, 504}:
        return True
    return any(k in low for k in ("403", "429", "cloudflare", "challenge", "proxy", "timeout", "connection", "rate_limit"))


def run_with_proxy_retry(
    fn: Callable[[str], T],
    *,
    proxy_pool: list[str],
    router: ProxyHealthRouter | None = None,
    retry_limit: int = 2,
    stop_event: threading.Event | None = None,
    on_retry: Callable[[int, str, Exception], None] | None = None,
) -> tuple[T, str]:
    """Execute `fn(proxy)` with smart proxy rotation on transport/CF/429 errors; returns (result, proxy_used)."""
    pool = list(proxy_pool or [])
    pool_len = len(pool)
    base_attempts = max(1, int(retry_limit) + 1)
    max_proxy_hops = max(base_attempts, min(pool_len, 8)) if pool_len > 1 else base_attempts
    bad_proxies: set[str] = set()
    last_exc: Exception | None = None

    idx = 0
    while idx < max_proxy_hops:
        if stop_event is not None and stop_event.is_set():
            raise ProtocolError("任务已手动停止", code="cancelled", retryable=False)

        proxy = ""
        if pool:
            if router is not None:
                proxy = router.pick(pool, exclude=bad_proxies) or pool[idx % pool_len]
            else:
                avail = [p for p in pool if p not in bad_proxies]
                proxy = avail[0] if avail else pool[idx % pool_len]

        try:
            res = fn(proxy)
            if proxy and router is not None:
                router.record_success(proxy)
            return res, proxy
        except ProtocolError as exc:
            last_exc = exc
            px_issue = is_proxy_or_rate_error(exc)
            if proxy and (px_issue or exc.retryable):
                if router is not None:
                    router.record_failure(proxy, str(exc))
                bad_proxies.add(proxy)
            if stop_event is not None and stop_event.is_set():
                raise
            limit_here = max_proxy_hops if (px_issue and proxy and len(bad_proxies) < pool_len) else base_attempts
            if not exc.retryable or idx + 1 >= limit_here:
                raise
            if on_retry:
                on_retry(idx + 1, proxy, exc)
            time.sleep(0.4 if px_issue else min(3.0, 1.0 * (idx + 1)))
        except Exception as exc:
            last_exc = exc
            px_issue = is_proxy_or_rate_error(exc)
            retryable = bool(getattr(exc, "retryable", False)) or px_issue
            if proxy and retryable:
                if router is not None:
                    router.record_failure(proxy, str(exc))
                bad_proxies.add(proxy)
            limit_here = max_proxy_hops if (px_issue and proxy and len(bad_proxies) < pool_len) else base_attempts
            if not retryable or idx + 1 >= limit_here:
                raise ProtocolError(
                    str(exc),
                    code=str(getattr(exc, "code", "") or type(exc).__name__),
                    retryable=retryable,
                ) from exc
            if on_retry:
                on_retry(idx + 1, proxy, exc)
            time.sleep(0.4 if px_issue else min(3.0, 1.0 * (idx + 1)))
        idx += 1

    raise last_exc or ProtocolError("代理路由重试耗尽", code="failed")
