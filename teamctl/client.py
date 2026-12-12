"""HTTP 客户端：统一带 chatgpt.com backend-api 需要的头部、重试、日志、dry-run。"""
from __future__ import annotations

import json
import random
import re
import time
import urllib.parse
from datetime import datetime
from typing import Any

import requests

from . import config
from .proxy_router import ProxyHealthRouter, get_router, mask_proxy_url

UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)
# 浏览器专属/逐请求变化、固定下来会触发风控的头部
DROP_HEADERS = {
    "content-length",
    "host",
    "connection",
    "accept-encoding",
    "x-openai-target-path",
    "x-openai-target-route",
}


class ApiError(Exception):
    def __init__(self, status: int, body: Any, method: str, url: str):
        self.status = status
        self.body = body
        self.method = method
        self.url = url
        snippet = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
        super().__init__(f"HTTP {status} {method} {url} -> {str(snippet)[:600]}")


def guess_route(path: str) -> str:
    """没有模板时的兜底路由：uuid 段替换成 :id。"""
    p = path.split("?")[0]
    return UUID_RE.sub(":id", p)


def route_from_template(template: str) -> str:
    """'/backend-api/accounts/{account_id}/users' -> '/backend-api/accounts/:account_id/users'"""
    return re.sub(r"\{(\w+)\}", r":\1", template)


class Client:
    def __init__(
        self,
        profile: dict | None = None,
        verbose: bool = False,
        dry_run: bool = False,
        router: ProxyHealthRouter | None = None,
    ):
        self.profile = profile or config.load_profile()
        self.base = str(self.profile.get("base_url") or "https://chatgpt.com").rstrip("/")
        self.account_id = self.profile.get("account_id") or ""
        self.verbose = verbose or bool(self.profile.get("verbose"))
        self.dry_run = dry_run
        self.timeout = float(self.profile.get("timeout") or 40)
        self.retries = int(self.profile.get("retries") or 3)
        self.delay = float(self.profile.get("qps_delay") or 0)
        self._last_call = 0.0
        self.heal = bool(self.profile.get("auto_heal", True))
        self.router = router or get_router()
        self.proxy_pool = config.get_proxy_pool(self.profile)
        self.session, self.impersonated = self._make_session()
        config.ensure_dirs()

    def _make_session(self):
        """优先 curl_cffi（Chrome TLS 指纹），失败退回 requests。"""
        mode = str(self.profile.get("transport") or "auto").lower()
        imp = str(self.profile.get("impersonate") or "chrome136")
        if mode in ("auto", "cffi", "curl_cffi"):
            try:
                from curl_cffi import requests as cffi_requests

                return cffi_requests.Session(impersonate=imp), True
            except Exception:
                if mode != "auto":
                    raise
        return requests.Session(), False

    # ---------------- internals ----------------
    def _log(self, line: str) -> None:
        path = config.LOG_DIR / f"req-{datetime.now():%Y%m%d}.log"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line.rstrip() + "\n")

    def _redact(self, text: str) -> str:
        for key in ("authorization", "cookie"):
            val = (self.profile.get(key) or "")
            if val:
                text = text.replace(val, f"<{key}:redacted>")
        return text

    def _headers(self, path: str, route: str | None, extra: dict | None) -> dict:
        src = self.profile.get("headers") or {}
        h: dict[str, str] = {}
        for k, v in src.items():
            if v is None or v == "":
                continue
            lk = k.lower()
            if lk in DROP_HEADERS:
                continue
            h[lk] = str(v)
        h.setdefault("accept", "*/*")
        h.setdefault("content-type", "application/json")
        h.setdefault("user-agent", DEFAULT_UA)
        h.setdefault("origin", self.base)
        h.setdefault("referer", self.base + "/")
        h.setdefault("oai-language", "zh-CN")
        if self.account_id:
            h.setdefault("chatgpt-account-id", self.account_id)
        if self.profile.get("authorization"):
            h["authorization"] = self.profile["authorization"]
        if self.profile.get("cookie"):
            h["cookie"] = self.profile["cookie"]
        h["x-openai-target-path"] = path
        h["x-openai-target-route"] = route or guess_route(path)
        if extra:
            for k, v in extra.items():
                if v is not None:
                    h[k.lower()] = str(v)
        return h

    def _throttle(self) -> None:
        if self.delay <= 0:
            return
        wait = self.delay - (time.time() - self._last_call)
        if wait > 0:
            time.sleep(wait)

    def _try_heal(self) -> bool:
        """401 时续期：优先用 session-token cookie（1 秒、免密），其次 refresh_token。"""
        from . import authflow

        proxy = self.router.pick(self.proxy_pool) if self.proxy_pool else ""
        st = self.profile.get("session_token") or ""
        rt = self.profile.get("refresh_token") or ""

        result = None
        used = ""
        if st:
            try:
                result = authflow.refresh_with_cookie(st, proxy=proxy, log=lambda _m: None)
                used = "cookie"
            except Exception as exc:
                print(f"[auto-heal] cookie 刷新失败（{type(exc).__name__}），尝试 refresh_token")
                if proxy:
                    self.router.record_failure(proxy, reason=f"cookie_refresh: {exc}")
        if result is None and rt:
            try:
                result = authflow.refresh(rt, proxy=proxy, log=lambda _m: None)
                used = "refresh_token"
            except Exception as exc:
                if proxy:
                    self.router.record_failure(proxy, reason=f"refresh: {exc}")
                print(f"[auto-heal] refresh_token 续期失败: {exc}")
                return False
        if result is None:
            return False
        if proxy:
            self.router.record_success(proxy)

        token = result.get("access_token") or ""
        if not token:
            return False
        self._healed = True
        self.profile["authorization"] = "Bearer " + token
        if result.get("session_token"):
            self.profile["session_token"] = result["session_token"]
        if result.get("refresh_token"):
            self.profile["refresh_token"] = result["refresh_token"]
        self.profile["token_expires_at"] = result.get("expires_at") or ""
        try:
            from . import config as _cfg

            _cfg.save_profile({**self.profile, "name": self.profile.get("name") or "default"})
        except Exception:
            pass
        print(f"[auto-heal] token 已续期（{used}），到期 {str(result.get('expires_at') or '?')[:19]}")
        return True

    # ---------------- public ----------------
    def path(self, template: str, **kw) -> str:
        return template.format(**kw)

    def request(
        self,
        method: str,
        path: str,
        json_body: Any = None,
        params: dict | None = None,
        extra_headers: dict | None = None,
        route: str | None = None,
        dry_run: bool | None = None,
        raw: bool = False,
    ) -> Any:
        url = self.base + path
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        dry = self.dry_run if dry_run is None else dry_run
        if dry:
            payload = {"_dry_run": True, "method": method, "url": url, "body": json_body}
            print(f"[dry-run] {method} {url} {json.dumps(json_body, ensure_ascii=False) if json_body else ''}")
            return payload

        headers = self._headers(path, route, extra_headers)
        last_exc: Exception | None = None
        tried_proxies: set[str] = set()
        resp = None
        for attempt in range(self.retries + 1):
            self._throttle()
            self._last_call = time.time()
            proxy = self.router.pick(self.proxy_pool, exclude=tried_proxies) if self.proxy_pool else ""
            req_proxies = {"http": proxy, "https": proxy} if proxy else None
            via = f"\tvia {mask_proxy_url(proxy)}" if proxy else ""
            t0 = time.monotonic()
            try:
                resp = self.session.request(
                    method.upper(),
                    url,
                    headers=headers,
                    json=json_body,
                    proxies=req_proxies,
                    timeout=self.timeout,
                )
            except Exception as exc:  # 网络层（requests / curl_cffi 都兜住）
                last_exc = exc
                if proxy:
                    self.router.record_failure(proxy, reason=f"{type(exc).__name__}: {exc}")
                    tried_proxies.add(proxy)
                self._log(f"{datetime.now():%F %T}\tERR\t{method} {url}{via}\t{exc}")
                if attempt < self.retries:
                    has_fresh = bool(proxy and len(self.proxy_pool) > len(tried_proxies))
                    time.sleep(0.3 if has_fresh else 1.2 * (2 ** attempt) + random.random())
                    continue
                raise ApiError(0, f"网络错误: {exc}", method, url) from exc

            ms = int((time.monotonic() - t0) * 1000)
            self._log(
                f"{datetime.now():%F %T}\t{resp.status_code}\t{method} {url}{via}\t"
                f"{self._redact(resp.text[:400])}"
            )
            if resp.status_code == 401 and self.heal and not getattr(self, "_healed", False):
                if self._try_heal():
                    headers = self._headers(path, route, extra_headers)
                    continue
            cf_mit = str(resp.headers.get("cf-mitigated") or "").lower()
            is_cf_403 = resp.status_code == 403 and (
                cf_mit == "challenge" or "cloudflare" in resp.text[:400].lower()
            )
            if is_cf_403 and proxy:
                self.router.record_failure(proxy, reason=f"HTTP 403 ({cf_mit or 'cloudflare'})")
                tried_proxies.add(proxy)
                if attempt < self.retries and len(self.proxy_pool) > 1:
                    time.sleep(0.4)
                    continue
            if resp.status_code in (429, 500, 502, 503, 504):
                if proxy:
                    self.router.record_failure(proxy, reason=f"HTTP {resp.status_code}")
                    tried_proxies.add(proxy)
                if attempt < self.retries:
                    has_fresh = bool(proxy and len(self.proxy_pool) > len(tried_proxies))
                    time.sleep(0.5 if has_fresh else 1.5 * (2 ** attempt) + random.random())
                    continue
            elif proxy:
                self.router.record_success(proxy, latency_ms=ms)
            break

        text = resp.text
        if raw:
            if resp.status_code >= 400:
                raise ApiError(resp.status_code, text, method, url)
            return text
        try:
            data = resp.json() if text else {}
        except ValueError:
            data = {"_text": text}
        if resp.status_code >= 400:
            raise ApiError(resp.status_code, data, method, url)
        return data

    def get(self, path: str, **kw) -> Any:
        return self.request("GET", path, **kw)

    def post(self, path: str, **kw) -> Any:
        return self.request("POST", path, **kw)

    def delete(self, path: str, **kw) -> Any:
        return self.request("DELETE", path, **kw)

    def patch(self, path: str, **kw) -> Any:
        return self.request("PATCH", path, **kw)
