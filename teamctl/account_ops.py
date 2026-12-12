"""账号级运维（在 chatgpt.com/backend-api 上，用网页会话 token 即可，不需要 admin 控制台）。

端点来源（maile456/gpt-2fa-porter 的 chatgpt_ops.py，已实测对齐）：
  GET   /backend-api/accounts/sessions                登录会话列表（设备）
  POST  /backend-api/accounts/logout_all              强制下线全部设备
  POST  /backend-api/accounts/logout                  登出当前会话
  GET   /backend-api/accounts/mfa_info                2FA 因子
  POST  /backend-api/accounts/mfa/enroll              开始换绑 TOTP
  POST  /backend-api/accounts/mfa/user/activate_enrollment   激活新 TOTP
  POST  /backend-api/accounts/mfa/user/disable_in_house      关闭 TOTP
  GET   /backend-api/conversations                    对话列表
  PATCH /backend-api/conversations  {"is_visible": false}    批量隐藏全部对话
"""
from __future__ import annotations

from typing import Any

from .client import ApiError, Client

BACKEND = "/backend-api"
SESSIONS = f"{BACKEND}/accounts/sessions"
LOGOUT_ALL = f"{BACKEND}/accounts/logout_all"
LOGOUT_CURRENT = f"{BACKEND}/accounts/logout"
MFA_INFO = f"{BACKEND}/accounts/mfa_info"
MFA_ENROLL = f"{BACKEND}/accounts/mfa/enroll"
MFA_ACTIVATE = f"{BACKEND}/accounts/mfa/user/activate_enrollment"
MFA_DISABLE = f"{BACKEND}/accounts/mfa/user/disable_in_house"
CONVERSATIONS = f"{BACKEND}/conversations"
ME = f"{BACKEND}/me"


class AccountOps:
    def __init__(self, client: Client):
        self.c = client

    # ---- 只读 ----
    def me(self) -> dict:
        return self.c.get(ME) or {}

    def sessions(self) -> dict:
        return self.c.get(SESSIONS) or {}

    def mfa_info(self) -> dict:
        return self.c.get(MFA_INFO) or {}

    def conversations(self, limit: int = 20) -> list[dict]:
        data = self.c.get(CONVERSATIONS, params={"offset": 0, "limit": limit, "order": "updated"}) or {}
        items = data.get("items") if isinstance(data, dict) else None
        return items if isinstance(items, list) else []

    def totp_factors(self) -> list[dict]:
        info = self.mfa_info()
        factors = (info or {}).get("factors") or {}
        items = factors.get("totp") or []
        return [f for f in items if isinstance(f, dict) and f.get("id")]

    # ---- 写（破坏性，调用方需二次确认）----
    def logout_all(self) -> Any:
        return self.c.post(LOGOUT_ALL, json_body={})

    def logout_current(self) -> Any:
        return self.c.post(LOGOUT_CURRENT, json_body={})

    def hide_all_conversations(self) -> Any:
        return self.c.patch(CONVERSATIONS, json_body={"is_visible": False})

    def disable_totp(self, factor_id: str) -> Any:
        return self.c.post(MFA_DISABLE, json_body={"factor_id": factor_id})

    def enroll_totp(self) -> dict:
        data = self.c.post(MFA_ENROLL, json_body={"factor_type": "totp", "source": "settings"}) or {}
        secret = str(data.get("secret") or "")
        sid = str(data.get("session_id") or "")
        if not secret or not sid:
            raise ApiError(0, f"enroll 未返回 secret/session_id: {str(data)[:200]}", "POST", MFA_ENROLL)
        return {"secret": secret, "session_id": sid}

    def activate_totp(self, session_id: str, code: str) -> dict:
        return self.c.post(MFA_ACTIVATE, json_body={
            "factor_type": "totp", "session_id": session_id, "code": str(code), "source": "settings"}) or {}
