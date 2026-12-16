"""代理池解析、内存健康路由（自动冷却 + LRU 选择）与并发探活。"""
from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Iterable
from urllib.parse import urlparse

import requests

ALLOWED_SCHEMES = {"http", "https", "socks5", "socks5h", "socks4"}


def mask_proxy_url(url: str) -> str:
    """脱敏代理 URL 中的密码部分，适合日志与 UI 展示。"""
    text = str(url or "").strip()
    if "@" not in text:
        return text
    scheme, _, rest = text.partition("://")
    creds, _, hostport = rest.rpartition("@")
    user, sep, _pwd = creds.partition(":")
    masked = f"{user}:****" if sep else "****"
    return f"{scheme}://{masked}@{hostport}" if scheme else f"{masked}@{hostport}"


def parse_proxy_pool(raw: Any) -> list[str]:
    """解析代理池输入：支持 list、JSON 数组字符串、换行/逗号/分号分隔文本。"""
    if isinstance(raw, list):
        candidates = [str(item).strip() for item in raw]
    else:
        text = str(raw or "").strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                loaded = json.loads(text)
                candidates = [str(item).strip() for item in loaded] if isinstance(loaded, list) else []
            except Exception:
                candidates = []
        else:
            candidates = [seg.strip() for seg in re.split(r"[\r\n,;]+", text)]

    cleaned: list[str] = []
    for item in candidates:
        item = item.strip().strip('"').strip("'")
        if not item or item.startswith("#"):
            continue
        if "://" not in item:
            item = f"http://{item}"
        parsed = urlparse(item)
        if parsed.scheme.lower() not in ALLOWED_SCHEMES or not parsed.hostname or not parsed.port:
            raise ValueError(f"无效的代理格式: {mask_proxy_url(item)}")
        if item not in cleaned:
            cleaned.append(item)
    return cleaned


@dataclass
class _ProxyStats:
    successes: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    cooldown_until: float = 0.0
    last_used_at: float = 0.0
    last_latency_ms: int = 0
    ewma_latency_ms: float = 0.0
    last_error: str = ""


class ProxyHealthRouter:
    """从代理池中选择健康节点（LRU + 最少连续失败），失败节点自动退避冷却。"""

    def __init__(self, *, clock=time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.RLock()
        self._stats: dict[str, _ProxyStats] = {}

    def _entry(self, proxy: str) -> _ProxyStats:
        entry = self._stats.get(proxy)
        if entry is None:
            entry = _ProxyStats()
            self._stats[proxy] = entry
        return entry

    def pick(self, pool: Iterable[str], *, exclude: Iterable[str] = ()) -> str:
        candidates = [p for p in pool if p]
        if not candidates:
            return ""
        excluded = {p for p in exclude if p}
        now = self._clock()
        with self._lock:
            fresh = [p for p in candidates if p not in excluded]
            search_set = fresh or candidates
            available = [p for p in search_set if self._entry(p).cooldown_until <= now]
            if available:
                # Balance LRU fairness with EWMA latency preference (bucket last_used_at into 3s windows so fast nodes win)
                def _score(p: str) -> tuple[int, int, float, float]:
                    st = self._entry(p)
                    recency_bucket = int(st.last_used_at // 3.0) if st.last_used_at > 0 else 0
                    lat_score = st.ewma_latency_ms if st.ewma_latency_ms > 0 else 900.0
                    return (st.consecutive_failures, recency_bucket, lat_score, st.last_used_at)

                chosen = min(available, key=_score)
            else:
                chosen = min(
                    search_set,
                    key=lambda p: (self._entry(p).cooldown_until, self._entry(p).last_used_at),
                )
            self._entry(chosen).last_used_at = now
            return chosen

    def record_success(self, proxy: str, *, latency_ms: int | None = None) -> None:
        if not proxy:
            return
        with self._lock:
            st = self._entry(proxy)
            st.successes += 1
            st.consecutive_failures = 0
            st.cooldown_until = 0.0
            st.last_error = ""
            if latency_ms is not None and latency_ms >= 0:
                lat = int(latency_ms)
                st.last_latency_ms = lat
                st.ewma_latency_ms = float(lat) if st.ewma_latency_ms <= 0 else (0.7 * st.ewma_latency_ms + 0.3 * lat)

    def record_failure(
        self,
        proxy: str,
        reason: str = "",
        *,
        cooldown_seconds: float | None = None,
    ) -> None:
        if not proxy:
            return
        now = self._clock()
        with self._lock:
            st = self._entry(proxy)
            st.failures += 1
            st.consecutive_failures += 1
            st.last_error = str(reason or "")[:160]
            if cooldown_seconds is not None:
                delay = max(15.0, float(cooldown_seconds))
            else:
                low_reason = str(reason or "").lower()
                is_cf_or_rate = any(k in low_reason for k in ("403", "cloudflare", "challenge", "429"))
                base = 120.0 if is_cf_or_rate else 45.0
                cap = 900.0 if is_cf_or_rate else 600.0
                delay = min(cap, base * (2 ** min(3, st.consecutive_failures - 1)))
            st.cooldown_until = max(st.cooldown_until, now + delay)

    def reset(self, proxy: str | None = None) -> None:
        with self._lock:
            if proxy is None:
                self._stats.clear()
            else:
                self._stats.pop(proxy, None)

    def snapshot(self, pool: Iterable[str]) -> list[dict[str, Any]]:
        now = self._clock()
        out: list[dict[str, Any]] = []
        with self._lock:
            for proxy in pool:
                st = self._entry(proxy)
                rem = max(0, int(round(st.cooldown_until - now)))
                out.append(
                    {
                        "proxy": proxy,
                        "masked": mask_proxy_url(proxy),
                        "successes": st.successes,
                        "failures": st.failures,
                        "consecutive_failures": st.consecutive_failures,
                        "cooldown_remaining": rem,
                        "healthy": rem == 0,
                        "latency_ms": st.last_latency_ms,
                        "last_error": st.last_error,
                    }
                )
        return out


_DEFAULT_ROUTER = ProxyHealthRouter()


def get_router() -> ProxyHealthRouter:
    return _DEFAULT_ROUTER


def _is_cf_challenge(resp: Any) -> bool:
    cf_mit = str(resp.headers.get("cf-mitigated") or "").lower()
    if cf_mit == "challenge":
        return True
    try:
        low = str(getattr(resp, "text", "") or "")[:600].lower()
    except Exception:
        low = ""
    return any(m in low for m in ("just a moment", "cf-chl", "verify you are human"))


_PROBE_OAUTH_URL = (
    "https://auth.openai.com/oauth/authorize"
    "?response_type=code"
    "&client_id=app_EMoamEEZ73f0CkXaXp7hrann"
    "&redirect_uri=http%3A%2F%2Flocalhost%3A1455%2Fauth%2Fcallback"
    "&scope=openid+profile+email+offline_access"
    "&code_challenge=E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    "&code_challenge_method=S256"
    "&state=probe"
)


def probe_proxies(
    pool: Iterable[str],
    *,
    target_url: str | None = None,
    timeout: float = 10.0,
    router: ProxyHealthRouter | None = None,
) -> dict[str, Any]:
    """并发探活代理池（最多 10 并发），识别 403/Cloudflare 脏节点并自动标记冷却。"""
    proxies = [p for p in pool if p]
    rt = router or get_router()
    if not proxies:
        return {"ok": True, "results": [], "healthy": 0, "total": 0}

    fallback_headers = {
        "user-agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
        ),
        "accept": "*/*",
    }

    def _get(url: str, proxy: str, sess: Any | None = None) -> Any:
        try:
            from curl_cffi import requests as cffi_requests

            if sess is not None:
                return sess.get(url, timeout=timeout, allow_redirects=False)
            return cffi_requests.get(
                url,
                proxies={"http": proxy, "https": proxy},
                impersonate="chrome136",
                timeout=timeout,
                allow_redirects=False,
            )
        except ImportError:
            return requests.get(
                url,
                headers=fallback_headers,
                proxies={"http": proxy, "https": proxy},
                timeout=timeout,
                allow_redirects=False,
            )

    def _probe_one(proxy: str) -> dict[str, Any]:
        t0 = time.monotonic()
        sess = None
        try:
            if target_url:
                resp = _get(target_url, proxy)
                ms = int((time.monotonic() - t0) * 1000)
                if resp.status_code in {200, 301, 302, 400, 401} and not _is_cf_challenge(resp):
                    rt.record_success(proxy, latency_ms=ms)
                    return {
                        "proxy": proxy,
                        "masked": mask_proxy_url(proxy),
                        "ok": True,
                        "status": resp.status_code,
                        "latency_ms": ms,
                        "reason": "",
                    }
                reason = f"HTTP {resp.status_code} ({'CF challenge' if _is_cf_challenge(resp) else '拦截'})"
                rt.record_failure(proxy, reason=reason, cooldown_seconds=180)
                return {
                    "proxy": proxy,
                    "masked": mask_proxy_url(proxy),
                    "ok": False,
                    "status": resp.status_code,
                    "latency_ms": ms,
                    "reason": reason,
                }

            try:
                from curl_cffi import requests as cffi_requests

                sess = cffi_requests.Session(impersonate="chrome136")
                sess.proxies = {"http": proxy, "https": proxy}
            except ImportError:
                sess = None

            # Two-stage smart probe using native chrome136 TLS/headers:
            # 1) chatgpt.com/auth/login (catches Web/2FA CF 403 early)
            r_login = _get("https://chatgpt.com/auth/login", proxy, sess)
            if r_login.status_code == 403 or _is_cf_challenge(r_login):
                ms = int((time.monotonic() - t0) * 1000)
                reason = f"/auth/login HTTP {r_login.status_code} (CF拦截)"
                rt.record_failure(proxy, reason=reason, cooldown_seconds=180)
                return {
                    "proxy": proxy,
                    "masked": mask_proxy_url(proxy),
                    "ok": False,
                    "status": r_login.status_code,
                    "latency_ms": ms,
                    "reason": reason,
                }

            # 2) auth.openai.com/oauth/authorize with PKCE query params
            r_auth = _get(_PROBE_OAUTH_URL, proxy, sess)
            ms = int((time.monotonic() - t0) * 1000)
            if r_auth.status_code in {200, 301, 302, 400} and not _is_cf_challenge(r_auth):
                rt.record_success(proxy, latency_ms=ms)
                return {
                    "proxy": proxy,
                    "masked": mask_proxy_url(proxy),
                    "ok": True,
                    "status": r_auth.status_code,
                    "latency_ms": ms,
                    "reason": "",
                }
            reason = f"/oauth/authorize HTTP {r_auth.status_code} ({'CF拦截' if _is_cf_challenge(r_auth) else '异常'})"
            rt.record_failure(proxy, reason=reason, cooldown_seconds=180)
            return {
                "proxy": proxy,
                "masked": mask_proxy_url(proxy),
                "ok": False,
                "status": r_auth.status_code,
                "latency_ms": ms,
                "reason": reason,
            }
        except Exception as exc:
            ms = int((time.monotonic() - t0) * 1000)
            reason = f"{type(exc).__name__}: {str(exc)[:80]}"
            rt.record_failure(proxy, reason=reason, cooldown_seconds=180)
            return {
                "proxy": proxy,
                "masked": mask_proxy_url(proxy),
                "ok": False,
                "status": 0,
                "latency_ms": ms,
                "reason": reason,
            }
        finally:
            if sess is not None:
                try:
                    sess.close()
                except Exception:
                    pass

    with ThreadPoolExecutor(max_workers=min(10, len(proxies))) as tp:
        results = list(tp.map(_probe_one, proxies))
    healthy = sum(1 for r in results if r["ok"])
    return {"ok": True, "results": results, "healthy": healthy, "total": len(results)}
