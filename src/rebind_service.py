"""Pure-protocol 2FA rebind + logout-all service backed by teamctl AccountOps & SQLite immediate persistence."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable

from teamctl import authflow
from teamctl.account_ops import AccountOps
from teamctl.client import ApiError, Client
from teamctl.proxy_router import ProxyHealthRouter
from teamctl.vendor.oauth_protocol import ProtocolError
from teamctl.vendor.totp import current_totp, normalize_totp_secret


def remaining_seconds() -> int:
    return max(1, 30 - (int(time.time()) % 30))


@dataclass
class RebindOutcome:
    email: str
    old_totp_secret: str
    new_totp_secret: str
    access_token: str = ""
    session_token: str = ""
    old_factors_removed: int = 0
    conversations_hidden: bool = False
    logged_out_all: bool = False
    discovered_workspaces: list[dict[str, Any]] = field(default_factory=list)


def rebind_child_2fa(
    *,
    email: str,
    password: str,
    totp_secret: str,
    proxy: str = "",
    timeout: float = 40.0,
    hide_conversations: bool = True,
    logout_all: bool = True,
    proxy_router: ProxyHealthRouter | None = None,
    on_enrolled: Callable[[str], None] | None = None,
    on_activated: Callable[[str], None] | None = None,
    stage_cb: Callable[[str], None] | None = None,
    log: Callable[[str], None] | None = None,
) -> RebindOutcome:
    """Log in via web auth chain, remove old TOTP, enroll & activate new TOTP (persisting immediately), and logout all."""
    emit = log or (lambda _m: None)
    old_norm = normalize_totp_secret(totp_secret or "") if totp_secret else ""

    def _stage(name: str) -> None:
        if stage_cb:
            stage_cb(name)

    _stage("协议登录(Web)")
    emit(f"开始 Web 协议登录以换绑 2FA: {email}")
    try:
        tok = authflow.web_login(
            {"email": email, "password": password, "totp": old_norm},
            proxy=proxy,
            timeout=timeout,
            log=emit,
            attempts=1,
        )
    except authflow.AuthError as exc:
        retryable = bool(getattr(exc, "retryable", False)) or exc.code in {
            "web_login_failed",
            "web_session_missing",
            "challenge_blocked",
            "network_error",
        }
        raise ProtocolError(str(exc), code=exc.code or "web_login_failed", retryable=retryable) from exc

    access_token = str(tok.get("access_token") or "").strip()
    session_token = str(tok.get("session_token") or "").strip()
    if not access_token:
        raise ProtocolError("Web 登录成功但缺少 access_token", code="web_session_missing", retryable=True)

    profile: dict[str, Any] = {
        "email": email,
        "authorization": f"Bearer {access_token}",
        "session_token": session_token,
        "account_id": "",
        "proxy_pool": [proxy] if proxy else [],
        "auto_heal": False,
        "timeout": timeout,
    }
    client = Client(profile=profile, router=proxy_router)
    ops = AccountOps(client)

    try:
        _stage("移除旧 2FA")
        factors = ops.totp_factors()
        removed = 0
        for f in factors:
            fid = str(f.get("id") or "").strip()
            if fid:
                emit(f"移除旧 TOTP 因子 {fid[:8]}…")
                ops.disable_totp(fid)
                removed += 1

        _stage("生成新 2FA")
        enrolled = ops.enroll_totp()
        new_secret = normalize_totp_secret(enrolled["secret"])
        sid = str(enrolled["session_id"])
        emit(f"新 2FA 密钥已生成 {new_secret[:4]}…{new_secret[-4:]}，立即落盘备份")
        if on_enrolled:
            on_enrolled(new_secret)

        # Avoid failing at the very last 1-2s of a 30s TOTP step
        if remaining_seconds() <= 3:
            time.sleep(remaining_seconds() + 0.5)

        _stage("激活新 2FA")
        code = current_totp(new_secret)
        emit(f"提交新 2FA 激活码（剩余 {remaining_seconds()}s）")
        try:
            ops.activate_totp(sid, code)
        except ApiError as exc:
            if exc.status in (400, 401, 403, 422):
                time.sleep(2.0)
                code2 = current_totp(new_secret)
                ops.activate_totp(sid, code2)
            else:
                raise
        emit(f"新 2FA 已激活成功并写入数据库: {new_secret[:4]}…{new_secret[-4:]}")
        if on_activated:
            on_activated(new_secret)

        hid = False
        if hide_conversations:
            try:
                _stage("隐藏历史对话")
                ops.hide_all_conversations()
                hid = True
            except Exception as exc:
                emit(f"隐藏对话跳过（非关键）: {exc}")

        discovered_ws: list[dict[str, Any]] = []
        try:
            _stage("识别工作空间")
            from .team_bridge import discover_account_workspaces

            discovered_ws = discover_account_workspaces(access_token, proxy=proxy, timeout=min(20.0, timeout))
            if discovered_ws:
                emit(f"发现所属 Team 工作空间 {len(discovered_ws)} 个: {', '.join(w['account_id'][:8] for w in discovered_ws)}")
        except Exception as exc:
            emit(f"探测工作空间跳过: {exc}")

        logged_out = False
        if logout_all:
            try:
                _stage("全设备登出")
                ops.logout_all()
                logged_out = True
                emit("已完成全设备登出")
            except Exception as exc:
                emit(f"全设备登出跳过（新 2FA 已生效）: {exc}")

        return RebindOutcome(
            email=email,
            old_totp_secret=old_norm,
            new_totp_secret=new_secret,
            access_token=access_token,
            session_token=session_token,
            old_factors_removed=removed,
            conversations_hidden=hid,
            logged_out_all=logged_out,
            discovered_workspaces=discovered_ws,
        )
    except ApiError as exc:
        retryable = exc.status in {0, 403, 408, 425, 429, 500, 502, 503, 504}
        raise ProtocolError(
            f"换绑 2FA 接口失败 HTTP {exc.status}: {str(exc)[:220]}",
            code=f"rebind_http_{exc.status}",
            status=exc.status,
            retryable=retryable,
        ) from exc
    finally:
        try:
            client.session.close()
        except Exception:
            pass
