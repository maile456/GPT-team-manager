"""Sub2API upload, OAuth credential overwrite, test & Codex/Sub2API export format builders."""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from curl_cffi import requests as cffi_requests

from teamctl.vendor.oauth_protocol import CODEX_CLIENT_ID, CodexOAuthResult, ProtocolError, extract_callback_params


@dataclass
class Sub2ApiConfig:
    api_base: str = ""
    api_key: str = ""
    auth_header: str = "x-api-key"
    auth_prefix: str = ""
    auth_url_path: str = "/api/v1/admin/openai/generate-auth-url"
    callback_path: str = "/api/v1/admin/openai/create-from-oauth"
    payload_mode: str = "create_from_oauth"
    concurrency: int = 3
    priority: int = 50
    proxy_key: str = ""
    group_ids: tuple[int, ...] = ()
    timeout: float = 20.0
    retries: int = 4
    retry_delay: float = 3.0


def parse_group_ids(raw: Any) -> list[int]:
    if raw is None:
        return []
    tokens = list(raw) if isinstance(raw, (list, tuple)) else str(raw).replace("，", ",").split(",")
    out: list[int] = []
    for tok in tokens:
        s = str(tok or "").strip()
        if not s:
            continue
        try:
            gid = int(s)
        except ValueError:
            continue
        if gid > 0 and gid not in out:
            out.append(gid)
    return out


def _first_non_empty(*vals: Any) -> str:
    for v in vals:
        s = str(v or "").strip()
        if s:
            return s
    return ""


def _extract_state_from_auth_url(auth_url: str) -> str:
    try:
        qs = parse_qs(urlparse(str(auth_url or "")).query)
        return str((qs.get("state") or [""])[0] or "").strip()
    except Exception:
        return ""


def _extract_redirect_uri_from_auth_url(auth_url: str) -> str:
    try:
        qs = parse_qs(urlparse(str(auth_url or "")).query)
        return str((qs.get("redirect_uri") or [""])[0] or "").strip()
    except Exception:
        return ""


def build_apply_oauth_payload(res: CodexOAuthResult) -> dict[str, Any]:
    creds: dict[str, Any] = {
        "access_token": res.access_token,
        "client_id": CODEX_CLIENT_ID,
    }
    if res.expires_at:
        creds["expires_at"] = res.expires_at
    if res.refresh_token:
        creds["refresh_token"] = res.refresh_token
    if res.id_token:
        creds["id_token"] = res.id_token
    if res.email:
        creds["email"] = res.email
    if res.account_id:
        creds["chatgpt_account_id"] = res.account_id
    if res.plan_type:
        creds["plan_type"] = res.plan_type
    return {"type": "oauth", "credentials": creds}


class Sub2ApiClient:
    """Client for Sub2API OpenAI OAuth creation, in-place credential overwrite, groups, & testing."""

    def __init__(self, cfg: Sub2ApiConfig, *, http_client: Any = None):
        self.cfg = cfg
        self._http = http_client
        self._local = threading.local()

    def _pooled_session(self):
        sess = getattr(self._local, "sess", None)
        if sess is None:
            sess = cffi_requests.Session()
            self._local.sess = sess
        return sess

    def _base(self) -> str:
        raw = str(self.cfg.api_base or "").strip().rstrip("/")
        if not raw:
            raise ProtocolError("尚未配置 Sub2API 服务地址 (SUB2API_API_BASE)", code="sub2_unconfigured", retryable=False)
        parsed = urlparse(raw)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ProtocolError(f"Sub2API 服务地址格式无效: {raw}", code="sub2_invalid_url", retryable=False)
        return raw

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "gpt-team-manager/2.0",
        }
        key = str(self.cfg.api_key or "").strip()
        auth_header = str(self.cfg.auth_header or "x-api-key").strip() or "x-api-key"
        prefix = str(self.cfg.auth_prefix or "").strip()
        if key:
            headers[auth_header] = f"{prefix} {key}".strip() if prefix else key
        return headers

    def _request_raw(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        accept: str = "application/json",
    ) -> tuple[int, str, dict[str, Any]]:
        base = self._base()
        norm_path = "/" + str(path or "").lstrip("/")
        url = f"{base}{norm_path}"
        headers = self._headers()
        if accept:
            headers["Accept"] = accept
        sess = self._http or self._pooled_session()
        try:
            resp = sess.request(
                method.upper(),
                url,
                headers=headers,
                data=None if body is None else json.dumps(body, ensure_ascii=False),
                timeout=float(self.cfg.timeout or 20.0),
            )
        except Exception as exc:
            raise ProtocolError(
                f"Sub2API 请求异常 {method.upper()} {norm_path}: {type(exc).__name__}: {exc}",
                code="sub2_network_error",
                retryable=True,
            ) from exc

        status = int(getattr(resp, "status_code", 0) or 0)
        raw_text = str(getattr(resp, "text", "") or "")
        try:
            payload = resp.json()
        except Exception:
            payload = {}
        if status < 200 or status >= 300:
            msg = ""
            if isinstance(payload, dict):
                msg = _first_non_empty(
                    payload.get("error"),
                    payload.get("message"),
                    payload.get("detail"),
                    payload.get("reason"),
                )
            text_snip = msg or raw_text[:280]
            retryable = status in {408, 409, 425, 429, 500, 502, 503, 504}
            raise ProtocolError(
                f"Sub2API {method.upper()} {norm_path} 失败 HTTP {status}: {text_snip}",
                code=f"sub2_http_{status}",
                status=status,
                retryable=retryable,
            )
        return status, raw_text, payload if isinstance(payload, dict) else {}

    def _request_json(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        _, _, payload = self._request_raw(method, path, body)
        return payload

    def probe_pool_access(self) -> dict[str, Any]:
        payload = self._request_json("GET", "/api/v1/admin/accounts?platform=openai&type=oauth&page=1&page_size=5")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        total = int(data.get("total") or 0) if isinstance(data, dict) else 0
        return {"ok": True, "pool_total": total}

    def list_groups(self) -> list[dict[str, Any]]:
        payload = self._request_json("GET", "/api/v1/admin/groups?page=1&page_size=100")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        raw_items = data.get("items") if isinstance(data, dict) else None
        if raw_items is None and isinstance(data, list):
            raw_items = data
        return [dict(item) for item in (raw_items or []) if isinstance(item, dict)]

    def list_accounts(self, *, page_size: int = 200) -> list[dict[str, Any]]:
        payload = self._request_json("GET", f"/api/v1/admin/accounts?page=1&page_size={int(page_size)}")
        data = payload.get("data")
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return [x for x in data["items"] if isinstance(x, dict)]
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
        if isinstance(payload.get("items"), list):
            return [x for x in payload["items"] if isinstance(x, dict)]
        return []

    def list_error_accounts(self, *, page_size: int = 200) -> list[dict[str, Any]]:
        """Return OpenAI accounts in Sub2API that are currently in error or unschedulable state."""
        out: list[dict[str, Any]] = []
        for it in self.list_accounts(page_size=page_size):
            if str(it.get("platform") or "").strip().lower() != "openai":
                continue
            st = str(it.get("status") or "").strip().lower()
            err = str(it.get("error_message") or it.get("last_error") or it.get("error") or "").strip()
            if st == "error" or (err and not bool(it.get("schedulable", True))):
                out.append(it)
        return out

    def find_existing_account_id(self, *, email: str = "", account_id: str = "") -> str:
        em = str(email or "").strip().casefold()
        wid = str(account_id or "").strip().casefold()
        if not em and not wid:
            return ""
        for it in self.list_accounts(page_size=200):
            if str(it.get("platform") or "").strip().lower() != "openai":
                continue
            creds = it.get("credentials") if isinstance(it.get("credentials"), dict) else {}
            it_wid = str(creds.get("chatgpt_account_id") or creds.get("account_id") or "").strip().casefold()
            it_em = str(creds.get("email") or "").strip().casefold()
            it_name = str(it.get("name") or "").strip().casefold()
            if wid and it_wid == wid:
                if not em or it_em == em or (em in it_name):
                    return str(it.get("id") or "").strip()
        return ""

    def update_account_groups(self, sub2_account_id: str | int, group_ids: Sequence[int]) -> dict[str, Any]:
        aid = str(sub2_account_id or "").strip()
        gids = [int(g) for g in group_ids if int(g) > 0]
        if not aid or not gids:
            return {}
        return self._request_json("PUT", f"/api/v1/admin/accounts/{aid}", {"group_ids": gids})

    def disable_account(self, sub2_account_id: str | int) -> dict[str, Any]:
        aid = str(sub2_account_id or "").strip()
        if not aid:
            return {}
        return self._request_json(
            "PUT",
            f"/api/v1/admin/accounts/{aid}",
            {"status": "disabled", "schedulable": False},
        )

    def delete_account(self, sub2_account_id: str | int) -> dict[str, Any]:
        aid = str(sub2_account_id or "").strip()
        if not aid:
            return {"ok": True, "deleted": False}
        try:
            res = self._request_json("DELETE", f"/api/v1/admin/accounts/{aid}")
            return {"ok": True, "deleted": True, "data": res}
        except ProtocolError as exc:
            if exc.status == 404:
                return {"ok": True, "deleted": True, "already_missing": True}
            # Fallback to disable if DELETE is disallowed on this Sub2API build
            if exc.status in {403, 405}:
                self.disable_account(aid)
                return {"ok": True, "deleted": False, "disabled": True}
            raise

    def apply_oauth_credentials(self, sub2_account_id: str | int, oauth_res: CodexOAuthResult) -> dict[str, Any]:
        aid = str(sub2_account_id or "").strip()
        if not aid:
            raise ProtocolError("缺少 Sub2API 账号 ID", code="sub2_account_id_missing", retryable=False)
        res = self._request_json(
            "POST",
            f"/api/v1/admin/accounts/{aid}/apply-oauth-credentials",
            build_apply_oauth_payload(oauth_res),
        )
        if self.cfg.group_ids:
            try:
                self.update_account_groups(aid, self.cfg.group_ids)
            except Exception:
                pass
        return res

    def create_account_from_oauth_result(
        self,
        oauth_res: CodexOAuthResult,
        *,
        name: str = "",
        extra_notes: str = "",
    ) -> dict[str, Any]:
        """Try direct admin account creation first (if supported) or fall back cleanly."""
        creds: dict[str, Any] = {
            "client_id": CODEX_CLIENT_ID,
            "access_token": oauth_res.access_token,
            "refresh_token": oauth_res.refresh_token,
        }
        if oauth_res.id_token:
            creds["id_token"] = oauth_res.id_token
        if oauth_res.account_id:
            creds["chatgpt_account_id"] = oauth_res.account_id
            creds["account_id"] = oauth_res.account_id
        if oauth_res.expires_at:
            creds["expires_at"] = oauth_res.expires_at
        if oauth_res.plan_type:
            creds["plan_type"] = oauth_res.plan_type
        if oauth_res.email:
            creds["email"] = oauth_res.email

        body: dict[str, Any] = {
            "name": name or oauth_res.email or "codex-team",
            "platform": "openai",
            "type": "oauth",
            "credentials": creds,
            "concurrency": max(1, int(self.cfg.concurrency or 3)),
            "priority": max(0, int(self.cfg.priority if self.cfg.priority is not None else 50)),
        }
        if extra_notes:
            body["notes"] = extra_notes
        if self.cfg.group_ids:
            body["group_ids"] = [int(g) for g in self.cfg.group_ids if int(g) > 0]
        if str(self.cfg.proxy_key or "").strip():
            body["proxy_key"] = str(self.cfg.proxy_key).strip()
        try:
            payload = self._request_json("POST", "/api/v1/admin/accounts", body)
            data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            sub2_id = _first_non_empty(data.get("id"), data.get("account_id"), payload.get("id"))
            return {"id": sub2_id, "message": f"已入池 Sub2API #{sub2_id}", "raw": payload}
        except ProtocolError as exc:
            if exc.status == 409:
                existing_id = self.find_existing_account_id(email=oauth_res.email, account_id=oauth_res.account_id)
                if existing_id:
                    self.apply_oauth_credentials(existing_id, oauth_res)
                    return {"id": existing_id, "updated": True, "message": f"已自动关联并更新 Sub2API #{existing_id}"}
            raise

    def generate_auth_url(self) -> dict[str, Any]:
        path = str(self.cfg.auth_url_path or "/api/v1/admin/openai/generate-auth-url").strip()
        payload = self._request_json("POST", path, {})
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        auth_url = _first_non_empty(
            payload.get("url"),
            payload.get("auth_url"),
            payload.get("authUrl"),
            data.get("url"),
            data.get("auth_url"),
            data.get("authUrl"),
        )
        session_id = _first_non_empty(
            payload.get("session_id"),
            payload.get("sessionId"),
            data.get("session_id"),
            data.get("sessionId"),
        )
        state = _first_non_empty(
            payload.get("state"),
            data.get("state"),
            _extract_state_from_auth_url(auth_url),
        )
        redirect_uri = _first_non_empty(
            payload.get("redirect_uri"),
            payload.get("redirectUri"),
            data.get("redirect_uri"),
            data.get("redirectUri"),
            _extract_redirect_uri_from_auth_url(auth_url),
        )
        if not auth_url:
            raise ProtocolError("Sub2API 未返回 auth_url", code="sub2_auth_url_missing", retryable=True)
        return {
            "auth_url": auth_url,
            "session_id": session_id,
            "state": state,
            "redirect_uri": redirect_uri,
        }

    def submit_oauth_callback(
        self,
        *,
        callback_url: str,
        session_id: str = "",
        state: str = "",
        redirect_uri: str = "",
        name: str = "",
        log: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        emit = log or (lambda _m: None)
        code, cb_state = extract_callback_params(callback_url, expected_state=state)
        final_state = _first_non_empty(cb_state, state)
        mode = str(self.cfg.payload_mode or "create_from_oauth").strip().lower()
        path = str(self.cfg.callback_path or "/api/v1/admin/openai/create-from-oauth").strip()

        body: dict[str, Any] = {"code": code, "state": final_state}
        if session_id:
            body["session_id"] = session_id
        if redirect_uri:
            body["redirect_uri"] = redirect_uri
        if mode in {"create_from_oauth", "create-from-oauth", "create_oauth_account"}:
            if name:
                body["name"] = name
            body["concurrency"] = max(1, int(self.cfg.concurrency or 3))
            body["priority"] = max(0, int(self.cfg.priority if self.cfg.priority is not None else 50))
            if self.cfg.group_ids:
                body["group_ids"] = [int(g) for g in self.cfg.group_ids if int(g) > 0]
            if str(self.cfg.proxy_key or "").strip():
                body["proxy_key"] = str(self.cfg.proxy_key).strip()

        max_attempts = max(1, int(self.cfg.retries or 4))
        base_delay = max(0.5, float(self.cfg.retry_delay or 3.0))
        last_exc: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                emit(f"上传 OAuth 回调到 Sub2API（第 {attempt}/{max_attempts} 次）")
                payload = self._request_json("POST", path, body)
                data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
                sub2_id = _first_non_empty(data.get("id"), data.get("account_id"), payload.get("id"))
                return {
                    "id": sub2_id,
                    "message": f"已入池 Sub2API #{sub2_id}" if sub2_id else "Sub2API 创建成功",
                    "raw": payload,
                }
            except ProtocolError as exc:
                last_exc = exc
                if attempt >= max_attempts or not exc.retryable:
                    raise
                time.sleep(base_delay * attempt)
        raise last_exc or ProtocolError("Sub2API 回调上传失败", code="sub2_failed")


def build_sub2api_export_payload(
    accounts: list[dict[str, Any]],
    *,
    concurrency: int = 3,
    priority: int = 50,
    proxy_key: str = "",
    group_ids: tuple[int, ...] | list[int] = (),
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for acc in accounts:
        if not (acc.get("access_token") and acc.get("refresh_token")):
            continue
        creds: dict[str, Any] = {
            "client_id": CODEX_CLIENT_ID,
            "access_token": acc.get("access_token") or "",
            "refresh_token": acc.get("refresh_token") or "",
        }
        if acc.get("id_token"):
            creds["id_token"] = acc["id_token"]
        wid = acc.get("chatgpt_account_id") or acc.get("team_account_id") or acc.get("workspace_id") or ""
        if wid:
            creds["account_id"] = wid
        if acc.get("expires_at"):
            creds["expires_at"] = acc["expires_at"]
        disp_name = f"{acc.get('email') or ''} ({wid[:8]})" if (acc.get("workspace_id") and wid) else (acc.get("email") or "")
        entry: dict[str, Any] = {
            "email": acc.get("email") or "",
            "name": disp_name,
            "platform": "openai",
            "type": "oauth",
            "concurrency": max(1, int(concurrency or 3)),
            "priority": max(0, int(priority if priority is not None else 50)),
            "credentials": creds,
        }
        if group_ids:
            entry["group_ids"] = [int(g) for g in group_ids if int(g) > 0]
        if str(proxy_key or "").strip():
            entry["proxy_key"] = str(proxy_key).strip()
        items.append(entry)
    return {"type": "sub2api-data", "accounts": items}


def build_codex_auth_bundle(accounts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for acc in accounts:
        if not acc.get("access_token"):
            continue
        out.append(
            {
                "type": "codex",
                "email": acc.get("email") or "",
                "account_id": acc.get("chatgpt_account_id") or acc.get("team_account_id") or acc.get("workspace_id") or "",
                "plan_type": acc.get("plan_type") or "",
                "access_token": acc.get("access_token") or "",
                "refresh_token": acc.get("refresh_token") or "",
                "id_token": acc.get("id_token") or "",
                "expired": acc.get("expires_at") or "",
                "last_refresh": acc.get("last_refresh") or "",
            }
        )
    return out
