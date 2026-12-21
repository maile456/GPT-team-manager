"""ChatGPT Team/Business 账号 API 封装 —— 已按 2026-12 真实抓包校准。

实测结论（chatgpt.com，team workspace）：
  GET    /backend-api/accounts/{acc}/users?offset=&limit=       -> {"items":[...],"total":n}
  GET    /backend-api/accounts/{acc}/invites                     -> {"items":[...],"total":n}
  POST   /backend-api/accounts/{acc}/invites                     -> {"account_invites":[...],
                                                                    "errored_emails":[],"already_member_emails":[]}
         body: {"email_addresses":[...], "role":"standard-user", "resend_emails":false}
  DELETE /backend-api/accounts/{acc}/invites                     -> {"success":true}   body: {"email_address":"x@y"}
         （撤销邀请；异步，约 2 秒后列表才消失。DELETE /invites/{id} 是 405，别用）
  POST   /backend-api/accounts/{acc}/invites/{invite_id}/resend   -> 重发邀请邮件
  DELETE /backend-api/accounts/{acc}/users/{user_id}              -> 踢出成员
  PATCH  /backend-api/accounts/{acc}/users/{user_id}              -> {"role"/"onboarding_information":...}
  GET    /backend-api/accounts/optimized/check                    -> 账号/套餐/席位信息
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Any, Iterable

from .client import ApiError, Client, route_from_template

EP = {
    "session": "/api/auth/session",
    "account_info": "/backend-api/accounts/optimized/check",
    "subscription": "/backend-api/subscriptions",
    "seat_preview": "/backend-api/subscriptions/update/preview",
    "seat_counts": "/backend-api/accounts/{account_id}/users/seat_type_counts",
    "members": "/backend-api/accounts/{account_id}/users",
    "member_delete": "/backend-api/accounts/{account_id}/users/{user_id}",
    "member_update": "/backend-api/accounts/{account_id}/users/{user_id}",
    "invites": "/backend-api/accounts/{account_id}/invites",
    "invite_create": "/backend-api/accounts/{account_id}/invites",
    "invite_resend": "/backend-api/accounts/{account_id}/invites/{invite_id}/resend",
    "invite_revoke": "/backend-api/accounts/{account_id}/invites",
    "invite_delete_legacy": "/backend-api/accounts/{account_id}/invites/{invite_id}",
}

# admin.openai.com 控制台用的原始邀请请求体字段（原样复刻，兼容性最好）
INVITE_SURFACE = "admin_console_members"

INVITE_STATUS = {1: "accepted", 2: "pending", 3: "revoked", 4: "expired"}


def _items(data: Any) -> list[dict]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if not isinstance(data, dict):
        return []
    for key in ("items", "users", "data", "invites", "members", "account_invites", "results", "rows"):
        val = data.get(key)
        if isinstance(val, list):
            return [x for x in val if isinstance(x, dict)]
    return []


def norm_member(raw: dict) -> dict:
    return {
        "email": str(raw.get("email") or raw.get("email_address") or "").lower(),
        "name": raw.get("name") or raw.get("account_user_name") or "",
        "id": raw.get("id") or raw.get("user_id") or "",
        "account_user_id": raw.get("account_user_id") or "",
        "role": raw.get("role") or raw.get("account_user_role") or "",
        "seat_type": raw.get("seat_type") or raw.get("seat") or "",
        "status": raw.get("status") or ("deactivated" if raw.get("deactivated_time") else "active"),
        "created": raw.get("created_time") or raw.get("account_user_created_time") or "",
        "raw": raw,
    }


def norm_invite(raw: dict) -> dict:
    st = raw.get("status")
    if isinstance(st, int):
        st = INVITE_STATUS.get(st, str(st))
    return {
        "email": str(raw.get("email_address") or raw.get("email") or "").lower(),
        "id": raw.get("id") or raw.get("invite_id") or "",
        "role": raw.get("role") or "",
        "seat_type": raw.get("seat_type") or "",
        "status": st or "pending",
        "created": raw.get("created_time") or raw.get("created_at") or "",
        "raw": raw,
    }


class TeamAPI:
    def __init__(self, client: Client, settle: float = 2.5):
        self.c = client
        self.settle = settle
        if not self.c.account_id:
            raise SystemExit("缺少 account_id，先跑 `teamctl import` 或 `teamctl init` 填好。")

    def _p(self, key: str, **kw) -> str:
        kw.setdefault("account_id", self.c.account_id)
        return EP[key].format(**kw)

    def _r(self, key: str) -> str:
        return route_from_template(EP[key])

    # ---- 会话 ----
    def refresh_session(self) -> str:
        data = self.c.get(EP["session"], route="/api/auth/session") or {}
        token = data.get("accessToken") or data.get("access_token") or ""
        if not token:
            raise SystemExit(f"cookie 无效或已过期，session 返回：{str(data)[:300]}")
        return f"Bearer {token}"

    def account_info(self) -> dict:
        try:
            return self.c.get(self._p("account_info"), route=self._r("account_info")) or {}
        except ApiError as exc:
            return {"_error": str(exc.status), "_body": exc.body}

    def seat_report(self) -> dict:
        """已购/已用/可用席位（chatgpt.com 侧就能拿全，不用 admin 控制台的 cookie）。"""
        sub: dict = {}
        try:
            sub = self.c.get(
                EP["subscription"],
                params={"account_id": self.c.account_id},
                route="/backend-api/subscriptions",
            ) or {}
        except ApiError as exc:
            sub = {"_error": exc.status, "_body": str(exc.body)[:200]}
        counts: dict = {}
        try:
            counts = self.c.get(self._p("seat_counts"), route=self._r("seat_counts")) or {}
        except ApiError as exc:
            counts = {"_error": exc.status}
        caps = sub.get("seat_capacity") or []
        by_type = {
            c.get("type"): {
                "paid": c.get("paid"),
                "available": c.get("available"),
                "held": c.get("held"),
            }
            for c in caps if isinstance(c, dict)
        }
        return {
            "plan": sub.get("plan_type") or "",
            "plan_name": (sub.get("entitlement") or {}).get("subscription_plan") or "",
            "in_use": sub.get("seats_in_use"),
            "entitled": sub.get("seats_entitled"),
            "minimum": sub.get("minimum_seats"),
            "available": sum(int((c.get("available") or 0)) for c in caps if isinstance(c, dict)),
            "by_type": by_type,
            "assigned": counts.get("seat_type_counts") or {},
            "maximum_seats": counts.get("maximum_seats"),
            "renews_at": (sub.get("entitlement") or {}).get("renews_at") or sub.get("active_until") or "",
            "active_until": (
                sub.get("active_until")
                or (sub.get("entitlement") or {}).get("expires_at")
                or (sub.get("entitlement") or {}).get("renews_at")
                or sub.get("renews_at")
                or ""
            ),
            "_sub_error": sub.get("_error"),
        }

    def seat_quote(self, quantity: int, seat_type: str = "default",
                   prolite_quantity: int = 0) -> dict:
        """席位数量变更预览（只报价，不扣钱）。照抄控制台请求体。"""
        body = {
            "account_id": self.c.account_id,
            "updated_seat_quantities": [
                {"seat_type": seat_type, "quantity": int(quantity)},
                {"seat_type": "prolite", "quantity": int(prolite_quantity)},
            ],
        }
        return self.c.post(self._p("seat_preview"), json_body=body,
                           route=self._r("seat_preview")) or {}

    # ---- 成员 ----
    def members(self, limit: int = 100, max_pages: int = 50) -> list[dict]:
        out: list[dict] = []
        offset = 0
        for _ in range(max_pages):
            data = self.c.get(
                self._p("members"),
                params={"offset": offset, "limit": limit},
                route=self._r("members"),
            )
            page = _items(data)
            out.extend(page)
            total = data.get("total") if isinstance(data, dict) else None
            offset += limit
            if not page or len(page) < limit:
                break
            if isinstance(total, int) and offset >= total:
                break
        return [norm_member(m) for m in out]

    def invites(self, limit: int = 100, max_pages: int = 50) -> list[dict]:
        out: list[dict] = []
        offset = 0
        for _ in range(max_pages):
            data = self.c.get(
                self._p("invites"),
                params={"offset": offset, "limit": limit},
                route=self._r("invites"),
            )
            page = _items(data)
            out.extend(page)
            total = data.get("total") if isinstance(data, dict) else None
            offset += limit
            if not page or len(page) < limit:
                break
            if isinstance(total, int) and offset >= total:
                break
        return [norm_invite(m) for m in out]

    # ---- 拉人 ----
    def invite(self, emails: Iterable[str], role: str = "standard-user",
               resend_emails: bool = False, seat_type: str = "default") -> dict:
        """请求体与 admin.openai.com 控制台完全一致（含 submission_id 幂等键）。"""
        emails = [e.strip().lower() for e in emails if e and e.strip()]
        if not emails:
            return {"account_invites": [], "errored_emails": [], "already_member_emails": []}
        body = {
            "email_addresses": emails,
            "role": role,
            "seat_type": seat_type,
            "resend_emails": resend_emails,
            "submission_id": str(uuid.uuid4()),
            "submission_surface": INVITE_SURFACE,
            "purchase_authorization_choice": "not_shown",
            "entry_surface": INVITE_SURFACE,
        }
        return self.c.post(self._p("invite_create"), json_body=body, route=self._r("invite_create")) or {}

    def revoke_invite(self, email: str = "", invite_id: str = "") -> Any:
        """撤销待接受邀请。真实接口是 DELETE 集合端点 + {"email_address": ...}。"""
        if email:
            try:
                return self.c.delete(
                    self._p("invite_revoke"),
                    json_body={"email_address": email.lower()},
                    route=self._r("invite_revoke"),
                )
            except ApiError as exc:
                if exc.status not in (404, 405, 422) or not invite_id:
                    raise
        if invite_id:  # 老版本兜底
            return self.c.delete(
                self._p("invite_delete_legacy", invite_id=invite_id),
                route=self._r("invite_delete_legacy"),
                raw=True,
            )
        raise SystemExit("撤销邀请需要 email")

    def resend_invite(self, invite_id: str, emails: list[str] | None = None) -> Any:
        body = {"email_addresses": emails} if emails else {}
        return self.c.post(
            self._p("invite_resend", invite_id=invite_id),
            json_body=body,
            route=self._r("invite_resend"),
        )

    # ---- 踢人 ----
    def remove_member(self, user_id: str) -> Any:
        """返回 {"success":true,"billing_notice":...,"policy_notice":...}"""
        return self.c.delete(
            self._p("member_delete", user_id=user_id),
            route=self._r("member_delete"),
        ) or {}

    def update_member(self, user_id: str, **fields) -> Any:
        return self.c.patch(
            self._p("member_update", user_id=user_id),
            json_body=fields,
            route=self._r("member_update"),
        )

    def set_role(self, user_id: str, role: str) -> Any:
        return self.update_member(user_id, role=role)

    # ---- 组合动作 ----
    def find_member(self, email: str) -> dict | None:
        email = email.strip().lower()
        for m in self.members():
            if m["email"] == email:
                return m
        return None

    def find_invite(self, email: str) -> dict | None:
        email = email.strip().lower()
        for i in self.invites():
            if i["email"] == email:
                return i
        return None

    def wait_invite_gone(self, email: str, timeout: float = 12.0) -> bool:
        """撤销后端是异步的，轮询确认真的没了。"""
        deadline = time.time() + timeout
        email = email.lower()
        while time.time() < deadline:
            if not any(i["email"] == email for i in self.invites()):
                return True
            time.sleep(max(1.0, self.settle / 2))
        return False
