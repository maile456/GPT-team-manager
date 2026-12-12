"""Bridge client for the external Codex SMS verification receiver (codex接码机 HTTP API)."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import quote

import requests

from teamctl.vendor.oauth_protocol import CodexOAuthResult, ProtocolError, _token_response_to_result


@dataclass
class SmsReceiverConfig:
    api_base: str = "http://127.0.0.1:5015"
    auth_code: str = ""
    timeout: float = 180.0
    poll_interval: float = 3.0


@dataclass
class SmsVerifyOutcome:
    sms_account_id: str
    phone_number: str
    oauth: CodexOAuthResult
    raw_credential: dict[str, Any]


def _credential_dict_to_oauth(cred: dict[str, Any], fallback_email: str) -> CodexOAuthResult:
    if isinstance(cred.get("credentials"), dict):
        cred = dict(cred["credentials"])
    access_token = str(cred.get("access_token") or "").strip()
    refresh_token = str(cred.get("refresh_token") or "").strip()
    id_token = str(cred.get("id_token") or "").strip()
    if not access_token:
        raise ProtocolError("接码机返回的凭证缺少 access_token", code="sms_credential_invalid", retryable=True)
    res = _token_response_to_result(
        {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "id_token": id_token,
            "expires_in": 864000,
        },
        fallback_email=fallback_email,
    )
    if cred.get("account_id") and not res.account_id:
        res.account_id = str(cred.get("account_id") or "").strip()
    if cred.get("plan_type") and not res.plan_type:
        res.plan_type = str(cred.get("plan_type") or "").strip().lower()
    if cred.get("expired"):
        res.expires_at = str(cred.get("expired") or "").strip()
    if cred.get("last_refresh"):
        res.last_refresh = str(cred.get("last_refresh") or "").strip()
    return res


class SmsReceiverClient:
    """HTTP client talking to D:\\codex接码机 WebUI/Integration API."""

    def __init__(self, cfg: SmsReceiverConfig, *, session: requests.Session | None = None):
        self.cfg = cfg
        self._owns_session = session is None
        self._sess = session or requests.Session()
        self._authenticated = False

    def close(self) -> None:
        if self._owns_session:
            try:
                self._sess.close()
            except Exception:
                pass

    def _base(self) -> str:
        raw = str(self.cfg.api_base or "").strip().rstrip("/")
        if not raw:
            raise ProtocolError("尚未配置接码机地址 (SMS_API_BASE)", code="sms_unconfigured", retryable=False)
        return raw

    def _ensure_auth(self) -> None:
        auth = str(self.cfg.auth_code or "").strip()
        if self._authenticated or not auth:
            return
        try:
            resp = self._sess.post(
                f"{self._base()}/login",
                json={"password": auth, "auth_code": auth},
                timeout=15.0,
            )
        except Exception as exc:
            raise ProtocolError(
                f"登录接码机失败: {type(exc).__name__}: {exc}",
                code="sms_network_error",
                retryable=True,
            ) from exc
        if resp.status_code == 200:
            self._authenticated = True
            return
        if resp.status_code in {401, 403}:
            raise ProtocolError(
                "接码机管理员密码 (SMS_AUTH_CODE) 校验失败",
                code="sms_auth_failed",
                status=resp.status_code,
                retryable=False,
            )
        raise ProtocolError(
            f"接码机登录异常 HTTP {resp.status_code}",
            code=f"sms_http_{resp.status_code}",
            status=resp.status_code,
            retryable=resp.status_code in {408, 425, 429, 500, 502, 503, 504},
        )

    def _request_json(self, method: str, path: str, *, json_body: dict[str, Any] | None = None) -> dict[str, Any]:
        self._ensure_auth()
        url = f"{self._base()}/{path.lstrip('/')}"
        try:
            resp = self._sess.request(method.upper(), url, json=json_body, timeout=20.0)
            if resp.status_code == 401 and str(self.cfg.auth_code or "").strip():
                self._authenticated = False
                self._ensure_auth()
                resp = self._sess.request(method.upper(), url, json=json_body, timeout=20.0)
        except Exception as exc:
            raise ProtocolError(
                f"请求接码机异常 {method.upper()} {path}: {type(exc).__name__}: {exc}",
                code="sms_network_error",
                retryable=True,
            ) from exc

        try:
            payload = resp.json()
        except Exception:
            payload = {"ok": False, "error": (resp.text or "")[:240]}
        if resp.status_code >= 400 or not isinstance(payload, dict) or payload.get("ok") is False:
            err = str(
                (payload.get("error") or payload.get("message") or f"HTTP {resp.status_code}")
                if isinstance(payload, dict)
                else f"HTTP {resp.status_code}"
            )
            retryable = resp.status_code in {408, 425, 429, 500, 502, 503, 504}
            raise ProtocolError(f"接码机错误 ({path}): {err}", code=f"sms_http_{resp.status_code}", retryable=retryable)
        return payload

    def probe(self) -> dict[str, Any]:
        url = f"{self._base()}/health"
        try:
            r = self._sess.get(url, timeout=6.0)
            if r.status_code != 200:
                return {"ok": False, "url": self._base(), "error": f"HTTP {r.status_code}"}
            self._authenticated = False
            self._ensure_auth()
            auth_check = self._sess.get(f"{self._base()}/api/accounts?page=1&size=1", timeout=8.0)
            if auth_check.status_code in {401, 403}:
                return {
                    "ok": False,
                    "url": self._base(),
                    "status": auth_check.status_code,
                    "error": "接码机鉴权失败：请检查 SMS_AUTH_CODE 是否与接码机 WEBUI_AUTH_CODE 一致",
                }
            if auth_check.status_code >= 400:
                return {
                    "ok": False,
                    "url": self._base(),
                    "status": auth_check.status_code,
                    "error": f"接码机接口异常 HTTP {auth_check.status_code}",
                }
            return {"ok": True, "url": self._base(), "status": 200, "authenticated": True}
        except ProtocolError as exc:
            return {"ok": False, "url": self._base(), "status": exc.status, "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "url": self._base(), "error": f"{type(exc).__name__}: {exc}"}

    @staticmethod
    def _unwrap_account(payload: dict[str, Any]) -> dict[str, Any]:
        acct = payload.get("account")
        return acct if isinstance(acct, dict) else payload

    def _lookup_account_ids(self, email: str) -> tuple[str, str, str]:
        data = self._request_json("GET", f"/api/accounts?q={quote(email)}&size=20")
        items = data.get("items") or data.get("accounts") or []
        target = str(email or "").strip().casefold()
        for item in items:
            if not isinstance(item, dict):
                continue
            if str(item.get("email") or "").strip().casefold() == target:
                return (
                    str(item.get("id") or item.get("account_id") or "").strip(),
                    str(item.get("credential_id") or "").strip(),
                    str(item.get("phone_number") or "").strip(),
                )
        return "", "", ""

    def _download_credential(self, sms_account_id: str, credential_id: str) -> dict[str, Any]:
        self._ensure_auth()
        candidates: list[str] = []
        if sms_account_id:
            candidates.append(f"/api/accounts/{quote(sms_account_id)}/credential/download?confirmed=1")
        if credential_id:
            candidates.append(f"/api/artifacts/credentials/{quote(credential_id)}/download?confirmed=1")

        last_err = "凭证下载地址为空"
        for path in candidates:
            url = f"{self._base()}{path}"
            try:
                resp = self._sess.get(url, timeout=20.0)
                if resp.status_code == 401 and str(self.cfg.auth_code or "").strip():
                    self._authenticated = False
                    self._ensure_auth()
                    resp = self._sess.get(url, timeout=20.0)
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict):
                        return data
                last_err = f"{path} HTTP {resp.status_code}: {(resp.text or '')[:160]}"
            except Exception as exc:
                last_err = f"{path}: {exc}"
        raise ProtocolError(f"下载接码机凭证失败: {last_err}", code="sms_download_failed", retryable=True)

    def verify_account_and_fetch_oauth(
        self,
        *,
        email: str,
        password: str,
        totp_secret: str,
        force: bool = True,
        stage_cb: Callable[[str], None] | None = None,
        log: Callable[[str], None] | None = None,
        cancel_event: Any = None,
    ) -> SmsVerifyOutcome:
        """Import latest email----password----2fa into codex接码机, submit verification, poll until credential ready."""
        emit = log or (lambda _m: None)
        if stage_cb:
            stage_cb("推送接码机")

        line = f"{email}----{password}----{totp_secret}"
        emit(f"正在向接码机 ({self._base()}) 导入最新账密2FA: {email}")
        self._request_json(
            "POST",
            "/api/accounts/import",
            json_body={"source": "password_totp", "text": line},
        )

        emit("提交接码任务到接码机排队执行...")
        sub = self._request_json(
            "POST",
            "/api/v1/integration/accounts/submit",
            json_body={"email": email, "force": bool(force)},
        )
        sub_acct = self._unwrap_account(sub)
        sms_aid = str(sub_acct.get("account_id") or sub_acct.get("id") or sub.get("account_id") or "").strip()
        cred_id = str(sub_acct.get("credential_id") or sub.get("credential_id") or "").strip()
        phone = str(sub_acct.get("phone_number") or sub.get("phone_number") or "").strip()

        if sub_acct.get("credential_ready") or sub.get("credential_ready"):
            if not (sms_aid or cred_id):
                lk_aid, lk_cred, lk_phone = self._lookup_account_ids(email)
                sms_aid = sms_aid or lk_aid
                cred_id = cred_id or lk_cred
                phone = phone or lk_phone
            if sms_aid or cred_id:
                emit("接码机已有就绪 OAuth 凭证，直接回传")
                raw_cred = self._download_credential(sms_aid, cred_id)
                return SmsVerifyOutcome(
                    sms_account_id=sms_aid,
                    phone_number=phone,
                    oauth=_credential_dict_to_oauth(raw_cred, email),
                    raw_credential=raw_cred,
                )

        if stage_cb:
            stage_cb("等待接码完成")
        deadline = time.monotonic() + max(20.0, float(self.cfg.timeout or 180.0))
        poll_sec = max(1.0, float(self.cfg.poll_interval or 3.0))
        last_status = ""
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                raise ProtocolError("任务已停止", code="cancelled", retryable=False)
            st = self._request_json(
                "GET",
                f"/api/v1/integration/accounts/status?email={quote(email)}",
            )
            st_acct = self._unwrap_account(st)
            st_task = st_acct.get("task") if isinstance(st_acct.get("task"), dict) else {}
            sms_aid = str(st_acct.get("account_id") or st_acct.get("id") or st.get("account_id") or sms_aid).strip()
            cred_id = str(st_acct.get("credential_id") or st.get("credential_id") or cred_id).strip()
            phone = str(st_acct.get("phone_number") or st.get("phone_number") or phone).strip()
            status = str(st_acct.get("state") or st_acct.get("status") or st.get("state") or st.get("status") or "").strip().lower()
            step = str(st_acct.get("step") or st_acct.get("stage") or st_task.get("stage") or st.get("step") or st.get("stage") or "").strip()
            if f"{status}:{step}" != last_status:
                last_status = f"{status}:{step}"
                emit(f"接码机进度 status={status or '-'} step={step or '-'} phone={phone or '-'}")

            if st_acct.get("credential_ready") or st.get("credential_ready"):
                if not (sms_aid or cred_id):
                    lk_aid, lk_cred, lk_phone = self._lookup_account_ids(email)
                    sms_aid = sms_aid or lk_aid
                    cred_id = cred_id or lk_cred
                    phone = phone or lk_phone
                if sms_aid or cred_id:
                    raw_cred = self._download_credential(sms_aid, cred_id)
                    return SmsVerifyOutcome(
                        sms_account_id=sms_aid,
                        phone_number=phone,
                        oauth=_credential_dict_to_oauth(raw_cred, email),
                        raw_credential=raw_cred,
                    )

            if status in {"failed", "error", "banned", "wrong_password", "stopped", "deactivated"}:
                err_msg = str(
                    st_acct.get("error")
                    or st_acct.get("message")
                    or st_task.get("message")
                    or st.get("error")
                    or st.get("message")
                    or status
                )
                raise ProtocolError(f"接码机执行失败: {err_msg}", code="sms_worker_failed", retryable=True)

            time.sleep(poll_sec)

        raise ProtocolError(
            f"等待接码机完成超时 ({int(self.cfg.timeout)}s)",
            code="sms_timeout",
            retryable=True,
        )
