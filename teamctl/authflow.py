"""纯协议自动登录：`邮箱----密码----2FA密钥` → 新 accessToken。

协议来自 maile456/sub2api-pool-healer（vendor 在 teamctl/vendor）：
  auth.openai.com /api/accounts/authorize/continue  (flow=authorize_continue, 带 Sentinel PoW)
  /api/accounts/password/verify                     (flow=password_verify)
  /api/accounts/mfa/issue_challenge + /mfa/verify   (flow=mfa_verify)
  /api/accounts/workspace/select
  /oauth/token  PKCE(code_verifier) 换取 access/refresh/id_token
  /oauth/token  grant_type=refresh_token 极速续期
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from . import config
from .vendor.oauth_protocol import (
    CODEX_CLIENT_ID,
    ProtocolError,
    fetch_codex_oauth,
    refresh_oauth_token,
)

TOKEN_FILE = config.CONFIG_DIR / "tokens.json"


class AuthError(RuntimeError):
    def __init__(self, message: str, code: str = "auth_error", retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


def parse_line(line: str) -> dict:
    """`email----password----2fa`，2FA 可留空。"""
    raw = (line or "").strip()
    if not raw or raw.startswith("#"):
        return {}
    parts = [p.strip() for p in raw.split("----")]
    if len(parts) < 2:
        raise AuthError(f"账号行格式应为 邮箱----密码----2FA，收到: {raw[:40]}", "bad_line")
    account = {"email": parts[0], "password": parts[1], "totp": parts[2] if len(parts) > 2 else ""}
    if "@" not in account["email"]:
        raise AuthError(f"邮箱不合法: {account['email']}", "bad_line")
    return account


def read_accounts(path: str | Path) -> list[dict]:
    out = []
    for line in Path(path).read_text("utf-8-sig").splitlines():
        if not line.strip():
            continue
        try:
            acc = parse_line(line)
        except AuthError:
            continue
        if acc:
            out.append(acc)
    return out


def _wrap(exc: ProtocolError) -> AuthError:
    code = getattr(exc, "code", "") or "auth_error"
    retryable = bool(getattr(exc, "retryable", False))
    return AuthError(str(exc), code, retryable)


def web_session_token(ps, log=print) -> str:
    """登录态建立后，顺手把 chatgpt.com 网页会话（后台权限用的那种 token）拿下来。

    OAuth 的 Codex token 只有 Codex 接口的 audience；后台 /backend-api/accounts/* 要的是
    web 会话 token。这里复用同一个 cookie 罐：先探 /api/auth/session，401 就导航一次
    chatgpt.com 触发 /api/auth/callback/openai，再取一次。
    """
    url = "https://chatgpt.com/api/auth/session"
    for i in range(3):
        try:
            resp = ps.get(url, headers=ps.navigate_headers(referer="https://chatgpt.com/", same_origin=True),
                          allow_redirects=True)
            if int(getattr(resp, "status_code", 0) or 0) == 200:
                try:
                    data = resp.json() or {}
                except Exception:
                    data = {}
                tok = str(data.get("accessToken") or data.get("access_token") or "")
                if tok:
                    log(f"web 会话 token 已获取（{len(tok)} 字符）")
                    return tok
        except Exception as exc:
            log(f"web 会话探测失败: {type(exc).__name__}")
        if i == 2:
            break
        try:
            ps.get("https://chatgpt.com/", headers=ps.navigate_headers(referer="https://chatgpt.com/",
                                                                      same_origin=False),
                   allow_redirects=True)
        except Exception as exc:
            log(f"导航 chatgpt.com 失败: {type(exc).__name__}")
    return ""


def login(account: dict, *, workspace_id: str = "", proxy: str = "", timeout: float = 40.0,
          locale: str = "", user_agent: str = "", log=print, stage=None,
          web: bool = True) -> dict:
    """跑完整 OAuth 登录，返回 token 结果（web=True 时顺带取网页会话 token）。"""
    if not account.get("email") or not account.get("password"):
        raise AuthError("缺少邮箱或密码", "credential_missing")
    try:
        res = fetch_codex_oauth(
            email=account["email"],
            password=account["password"],
            totp_secret=account.get("totp") or "",
            proxy=proxy,
            timeout=timeout,
            locale=locale,
            user_agent=user_agent,
            stage_cb=stage,
            log=log,
            target_workspace_id=workspace_id,
        )
    except ProtocolError as exc:
        raise _wrap(exc) from exc
    out = {
        "email": res.email or account["email"],
        "access_token": res.access_token,
        "refresh_token": res.refresh_token,
        "id_token": res.id_token,
        "account_id": res.account_id,
        "plan_type": res.plan_type,
        "expires_at": res.expires_at,
        "last_refresh": res.last_refresh,
        "web_access_token": "",
    }
    if web:
        try:
            out["web_access_token"] = _grab_web_token(account, proxy=proxy, timeout=timeout,
                                                      log=log, stage=stage,
                                                      workspace_id=workspace_id)
        except Exception as exc:  # 拿不到不影响主流程
            log(f"web 会话补充失败（不影响 OAuth token）: {type(exc).__name__}: {exc}")
    return out


def login_or_web(account: dict, *, workspace_id: str = "", proxy: str = "", timeout: float = 40.0,
                 log=print, prefer: str = "web") -> dict:
    """统一入口：默认先走网页会话链（后台权限就是它），失败再退 OAuth 链。

    实测：Codex 链在 2FA 后会被 add_phone 挡住，而且 authorize 更容易吃 Cloudflare 403；
    网页链拿到的是 chatgpt.com/api/auth/session 里那种 token，正是后台接口认的。
    """
    order = ("web", "oauth") if prefer == "web" else ("oauth", "web")
    errors: list[str] = []
    for kind in order:
        try:
            if kind == "web":
                log("尝试网页会话登录（chatgpt.com 授权链）")
                return web_login(account, proxy=proxy, timeout=timeout, workspace_id=workspace_id, log=log)
            log("尝试 OAuth 协议登录（Codex 授权链）")
            return login(account, workspace_id=workspace_id, proxy=proxy, timeout=timeout,
                         log=log, web=False)
        except AuthError as exc:
            errors.append(f"{kind}:{exc.code}")
            log(f"{kind} 通道失败 [{exc.code}] {str(exc)[:140]}")
            continue
    raise AuthError("两条通道都失败 -> " + "; ".join(errors), "login_failed")


def _grab_web_token(account: dict, *, proxy: str, timeout: float, log, stage, workspace_id: str) -> str:
    """独立再开一个会话，走一遍登录，末尾拿 chatgpt.com 网页会话 token。"""
    from .vendor.oauth_protocol import (CODEX_REDIRECT_URI, ProtocolSession, build_codex_authorize_url,
                                        generate_pkce, generate_state, obtain_codex_callback)

    verifier, challenge = generate_pkce()
    state = generate_state()
    url = build_codex_authorize_url(state, challenge)
    ps = ProtocolSession(proxy=proxy, timeout=timeout, log=log or (lambda _m: None))
    try:
        callback_url, _ = obtain_codex_callback(
            email=account["email"], password=account["password"],
            totp_secret=account.get("totp") or "",
            authorize_url=url, expected_state=state, expected_redirect_uri=CODEX_REDIRECT_URI,
            proxy=proxy, timeout=timeout, stage_cb=stage, log=log or (lambda _m: None),
            session=ps, target_workspace_id=workspace_id,
        )
        return web_session_token(ps, log=log or (lambda _m: None))
    finally:
        ps.close()


def _session_login(account: dict, *, proxy: str = "", timeout: float = 40.0, log=print):
    """跑到 2FA 通过为止，返回 (ProtocolSession, 最后一步的 page_type)。

    Codex 客户端流程图在 2FA 后会要求 add_phone（手机验证）——这里不视为失败，
    因为此时 auth.openai.com 的会话已经认证，可以借它去建网页会话。
    """
    from .vendor import oauth_protocol as op
    from .vendor.totp import current_totp

    verifier, challenge = op.generate_pkce()
    state = op.generate_state()
    url = op.build_codex_authorize_url(state, challenge)
    ps = op.ProtocolSession(proxy=proxy, timeout=timeout, log=log or (lambda _m: None))
    full = op._with_authorize_context(url, device_id=ps.device_id,
                                      logging_id=ps.auth_session_logging_id,
                                      email=account["email"])
    landing, _resp = op._follow_authorize(ps, full, lambda _m: None)
    log(f"授权落地 {landing.split('auth.openai.com')[-1][:60]}")

    r = ps.post_auth_json(op.AUTHORIZE_CONTINUE_URL, {"username": {"kind": "email", "value": account["email"]}},
                          referer=op.LOGIN_PAGE_URL, flow=op.FLOW_AUTHORIZE_CONTINUE, step="authorize/continue")
    page = op.flow_page_type(op._json_of(r))
    log(f"邮箱已提交 -> {page}")
    if page in ("add_phone", "add_phone_required"):
        return ps, page

    r = ps.post_auth_json(op.PASSWORD_VERIFY_URL, {"password": account["password"]},
                          referer=op.PASSWORD_PAGE_URL, flow=op.FLOW_PASSWORD_VERIFY, step="password/verify")
    payload = op._json_of(r)
    page = op.flow_page_type(payload)
    log(f"密码已通过 -> {page}")
    if page in ("add_phone", "add_phone_required"):
        return ps, page

    factor = op.extract_totp_factor_id(payload, ps.auth_session_cookie_payload())
    if factor:
        code = current_totp(account.get("totp") or "")
        try:
            ps.post_auth_json(op.MFA_ISSUE_CHALLENGE_URL,
                              {"id": factor, "type": "totp", "force_fresh_challenge": False},
                              referer=op.AUTH_ORIGIN + "/", flow=None, step="mfa/issue_challenge")
        except op.ProtocolError as exc:
            log(f"issue_challenge 跳过 {exc.code}")
        r = ps.post_auth_json(op.MFA_VERIFY_URL, {"id": factor, "type": "totp", "code": code},
                              referer=op.MFA_PAGE_URL, flow=op.FLOW_MFA_VERIFY, step="mfa/verify")
        page = op.flow_page_type(op._json_of(r))
        log(f"2FA 已通过 -> {page}")
    return ps, page


def _finish_workspace(ps, *, workspace_id: str = "", log=print) -> str:
    """2FA 后停在 /workspace 时，主动 POST workspace/select 并走完回调。

    上游 protocol_login 只在 page_type 恰为 "workspace_select" 才主动选工作区，
    实测返回的是 "workspace"，于是它直接 GET 页面（200、无跳转）→ callback_interrupted。
    这里补主动选择 + 多种 body 形状兜底。
    """
    from .vendor import protocol_login as pl

    cookie = ps.auth_session_cookie_payload() or {}
    workspaces = cookie.get("workspaces") or []
    ids: list[str] = []
    if workspace_id:
        ids.append(workspace_id)
    for w in workspaces:
        wid = str((w or {}).get("id") or "") if isinstance(w, dict) else ""
        if wid and wid not in ids:
            ids.append(wid)
    direct_wid = str(cookie.get("workspace_id") or "").strip()
    if direct_wid and direct_wid not in ids:
        ids.append(direct_wid)
    if not ids:
        raise AuthError("拿不到可选 workspace id（cookie 里没有 workspaces）", "workspace_missing")

    last: Exception | None = None
    for wid in ids:
        for body in ({"workspace_id": wid}, {"workspace": {"id": wid}},
                     {"workspace_id": wid, "org_id": wid}):
            try:
                resp = ps.post_auth_json(pl.WORKSPACE_SELECT_URL, body,
                                         referer=f"{pl.AUTH_ORIGIN}/workspace", step="workspace/select")
            except Exception as exc:
                last = exc
                continue
            payload = pl._json_of(resp) or {}
            try:
                loc = str(resp.headers.get("location") or "")
            except Exception:
                loc = ""
            hop = pl.next_hop_url(payload) or loc
            log(f"workspace/select ws={wid[:8]} body={sorted(body)} "
                f"status={getattr(resp, 'status_code', '?')} hop={str(hop)[:90]}")
            if hop:
                try:
                    return pl.follow_to_callback(ps, hop, log=log)
                except Exception as exc:
                    last = exc
                    log(f"  跟随 hop 失败 {getattr(exc, 'code', '')}: {str(exc)[:110]}")
    raise AuthError(f"workspace 选择未走通：{last}", "workspace_select_failed")


def web_login(account: dict, *, proxy: str = "", timeout: float = 40.0, workspace_id: str = "",
              log=print, attempts: int = 3) -> dict:
    """网页会话登录（chatgpt.com 自己的 NextAuth/OAuth 链），拿后台权限用的 token。

    实现取自 maile456/gpt-2fa-porter 的 protocol_login：
      providers 预热 → csrf → signin/openai → authorize(**只停在 302，不跟页面导航**) →
      authorize/continue → password/verify → mfa/verify → workspace 选择 →
      回调 /api/auth/callback/openai → /api/auth/session 读 accessToken + session cookie
    关键点：302 之后一旦继续请求 HTML 页就会吃 Cloudflare 403。
    """
    from .vendor import protocol_login as pl

    last: Exception | None = None
    for i in range(max(1, attempts)):
        ps = None
        try:
            ps = pl.ProtocolSession(proxy=proxy, timeout=timeout, log=log or (lambda _m: None))
            try:
                res = pl.login_with_password(
                    email=account["email"], password=account["password"],
                    totp_secret=account.get("totp") or "", proxy=proxy, timeout=timeout,
                    log=log or (lambda _m: None),
                    stage_cb=(lambda m: log(f"[stage] {m}")) if log else None,
                    session=ps,
                )
            except Exception as exc:
                err_low = str(exc or "").lower()
                if getattr(exc, "code", "") != "callback_interrupted" or (
                    "workspace" not in err_low and "consent" not in err_low
                ):
                    raise
                log("停在 /workspace，改为主动选择工作区后继续")
                callback_url = _finish_workspace(ps, workspace_id=workspace_id,
                                                 log=log or (lambda _m: None))
                ps.get(callback_url,
                       headers=ps.navigate_headers(referer=f"{pl.AUTH_ORIGIN}/", same_origin=False),
                       allow_redirects=True)
                res = pl.fetch_session(ps, log=log or (lambda _m: None))

            session = res.session or {}
            token = str(session.get("accessToken") or session.get("access_token") or "")
            if not token:
                raise AuthError("网页登录返回里没有 accessToken", "web_session_missing", retryable=True)
            user = session.get("user") or {}
            return {
                "email": str(user.get("email") or account["email"]),
                "access_token": token,
                "web_access_token": token,
                "session_token": res.session_token or "",
                "refresh_token": "",
                "id_token": "",
                "account_id": workspace_id or "",
                "plan_type": "",
                "expires_at": session.get("expires") or "",
                "last_refresh": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "login_page": res.driver or "protocol",
            }
        except AuthError:
            raise
        except Exception as exc:
            code = getattr(exc, "code", "")
            retryable = bool(getattr(exc, "retryable", False))
            if code in ("phone_required", "email_otp_required", "password_incorrect", "totp_invalid"):
                raise AuthError(str(exc), code, False) from exc
            if attempts <= 1:
                raise AuthError(
                    str(exc),
                    code or "web_login_failed",
                    retryable or code in ("challenge_blocked", "invalid_state", "network_error", "proxy_error"),
                ) from exc
            last = exc
            log(f"第 {i + 1} 次网页登录失败：{code or type(exc).__name__}: {str(exc)[:140]}")
            if i + 1 < max(1, attempts):
                time.sleep(8 + i * 8)
        finally:
            if ps is not None:
                try:
                    ps.close()
                except Exception:
                    pass
    last_code = getattr(last, "code", "") or "web_login_failed"
    last_retry = bool(getattr(last, "retryable", False))
    raise AuthError(f"网页登录失败：{last}", last_code, last_retry)


def refresh_with_cookie(session_token: str, *, proxy: str = "", timeout: float = 30.0, log=print) -> dict:
    """用 __Secure-next-auth.session-token 1 秒免密刷新 accessToken。"""
    from .vendor import protocol_login as pl

    try:
        res = pl.refresh_with_cookie(session_token, proxy=proxy, timeout=timeout,
                                     log=log or (lambda _m: None))
    except Exception as exc:
        raise AuthError(f"cookie 刷新失败: {exc}", "cookie_refresh_failed") from exc
    session = res.session or {}
    return {
        "access_token": str(session.get("accessToken") or ""),
        "web_access_token": str(session.get("accessToken") or ""),
        "session_token": res.session_token or session_token,
        "expires_at": session.get("expires") or "",
        "email": str((session.get("user") or {}).get("email") or ""),
    }


def refresh(refresh_token: str, *, proxy: str = "", timeout: float = 40.0, log=print) -> dict:
    """refresh_token 直接换新 token（不触发密码/2FA）。"""
    if not refresh_token:
        raise AuthError("缺少 refresh_token", "refresh_token_missing")
    try:
        res = refresh_oauth_token(refresh_token=refresh_token, proxy=proxy, timeout=timeout, log=log)
    except ProtocolError as exc:
        raise _wrap(exc) from exc
    return {
        "email": res.email,
        "access_token": res.access_token,
        "refresh_token": res.refresh_token,
        "id_token": res.id_token,
        "account_id": res.account_id,
        "plan_type": res.plan_type,
        "expires_at": res.expires_at,
        "last_refresh": res.last_refresh,
    }


# ---------------- token 存档 ----------------
def load_tokens() -> dict:
    if TOKEN_FILE.exists():
        try:
            return json.loads(TOKEN_FILE.read_text("utf-8") or "{}")
        except json.JSONDecodeError:
            return {}
    return {}


def save_token(result: dict) -> None:
    data = load_tokens()
    email = (result.get("email") or "").lower()
    if not email:
        return
    data[email] = {
        "access_token": result.get("access_token"),
        "web_access_token": result.get("web_access_token") or "",
        "session_token": result.get("session_token") or "",
        "refresh_token": result.get("refresh_token"),
        "id_token": result.get("id_token"),
        "account_id": result.get("account_id") or "",
        "plan_type": result.get("plan_type") or "",
        "expires_at": result.get("expires_at") or "",
        "last_refresh": result.get("last_refresh") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    config.ensure_dirs()
    TOKEN_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")


def apply_to_profile(profile_name: str | None, result: dict, *, set_active: bool = True) -> str:
    """把新 token 写进 profile。优先用网页会话 token（后台权限那个）。"""
    prof = config.load_profile(profile_name)
    token = result.get("web_access_token") or result["access_token"]
    prof["authorization"] = "Bearer " + token
    if result.get("account_id") and not prof.get("account_id"):
        prof["account_id"] = result["account_id"]
    prof.setdefault("headers", {})
    prof["login_email"] = result.get("email") or prof.get("login_email") or ""
    prof["token_expires_at"] = result.get("expires_at") or ""
    prof["refresh_token"] = result.get("refresh_token") or prof.get("refresh_token") or ""
    prof["token_source"] = "web_session" if result.get("web_access_token") else "oauth"
    if result.get("session_token"):
        prof["session_token"] = result["session_token"]
    return config.save_profile(prof, set_active=set_active)
