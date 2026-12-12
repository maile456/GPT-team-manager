"""Multi-threaded Mother/Child pipeline scheduler (Web login & seat discover -> Fill seats & Owner -> SMS OAuth -> Codex Quota -> Sub2API)."""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Any, Callable

from teamctl.proxy_router import ProxyHealthRouter, get_router
from teamctl.vendor.oauth_protocol import (
    CodexOAuthResult,
    ProtocolError,
    fetch_codex_oauth,
    obtain_codex_callback,
    refresh_oauth_token,
)

from .config import Settings
from .db import AccountDB, utc_now
from .rebind_service import rebind_child_2fa
from .sms_bridge import SmsReceiverClient, SmsReceiverConfig
from .sub2_bridge import Sub2ApiClient, Sub2ApiConfig, parse_group_ids
from .team_bridge import (
    auto_group_discovered_workspaces,
    ensure_child_joined_as_owner,
    mother_promote_all,
    pick_mother_candidates,
    pick_mother_profile,
    query_codex_quota,
    sync_mother_snapshot,
    web_login_and_discover,
)


class TeamBatchScheduler:
    """Concurrent batch & single-account runner for the child account lifecycle."""

    VALID_MODES = {"pipeline", "login_discover", "rebind", "sms", "join_team", "quota", "push_sub2"}

    def __init__(
        self,
        settings: Settings,
        db: AccountDB,
        *,
        proxy_router: ProxyHealthRouter | None = None,
        rebind_fn: Callable[..., Any] | None = None,
        login_discover_fn: Callable[..., dict[str, Any]] | None = None,
        oauth_fetcher: Callable[..., CodexOAuthResult] | None = None,
        token_refresher: Callable[..., CodexOAuthResult] | None = None,
        callback_runner: Callable[..., tuple[str, Any]] | None = None,
        sms_client_factory: Callable[[SmsReceiverConfig], SmsReceiverClient] | None = None,
        sub2_client_factory: Callable[[Sub2ApiConfig], Sub2ApiClient] | None = None,
        join_owner_fn: Callable[..., dict[str, Any]] | None = None,
        quota_fn: Callable[..., dict[str, Any]] | None = None,
    ):
        self.settings = settings
        self.db = db
        self.proxy_router = proxy_router or get_router()
        self._rebind_fn = rebind_fn or rebind_child_2fa
        self._login_discover_fn = login_discover_fn or web_login_and_discover
        self._oauth_fetcher = oauth_fetcher or fetch_codex_oauth
        self._token_refresher = token_refresher or refresh_oauth_token
        self._callback_runner = callback_runner or obtain_codex_callback
        self._sms_client_factory = sms_client_factory or (lambda cfg: SmsReceiverClient(cfg))
        self._sub2_client_factory = sub2_client_factory or (lambda cfg: Sub2ApiClient(cfg))
        self._join_owner_fn = join_owner_fn or ensure_child_joined_as_owner
        self._quota_fn = quota_fn or query_codex_quota

        self._lock = threading.RLock()
        self._fill_lock = threading.Lock()
        self._active = False
        self._stop_event = threading.Event()
        self._pending_items: list[dict[str, Any]] = []
        self._queued_ids: set[str] = set()
        self._state: dict[str, Any] = {
            "active": False,
            "status": "idle",
            "mode": "pipeline",
            "total": 0,
            "completed": 0,
            "succeeded": 0,
            "failed": 0,
            "concurrency": 3,
            "retry_limit": 2,
            "started_at": "",
            "finished_at": "",
        }
        self._thread: threading.Thread | None = None

    def sub2_config(self) -> Sub2ApiConfig:
        return Sub2ApiConfig(
            api_base=self.settings.get("SUB2API_API_BASE", ""),
            api_key=self.settings.get("SUB2API_API_KEY", ""),
            auth_header=self.settings.get("SUB2API_AUTH_HEADER", "x-api-key"),
            auth_prefix=self.settings.get("SUB2API_AUTH_PREFIX", ""),
            auth_url_path=self.settings.get("SUB2_CODEX_AUTH_URL_PATH", "/api/v1/admin/openai/generate-auth-url"),
            callback_path=self.settings.get("SUB2_CODEX_CALLBACK_PATH", "/api/v1/admin/openai/create-from-oauth"),
            payload_mode=self.settings.get("SUB2_CALLBACK_PAYLOAD_MODE", "create_from_oauth"),
            concurrency=self.settings.get_int("SUB2_CONCURRENCY", 3, minimum=1, maximum=20),
            priority=self.settings.get_int("SUB2_PRIORITY", 50, minimum=0, maximum=1000),
            proxy_key=self.settings.get("SUB2API_PROXY_KEY", ""),
            group_ids=tuple(parse_group_ids(self.settings.get("SUB2_GROUP_IDS", ""))),
            timeout=float(self.settings.get_int("SUB2API_TIMEOUT", 20, minimum=5, maximum=120)),
        )

    def sms_config(self) -> SmsReceiverConfig:
        return SmsReceiverConfig(
            api_base=self.settings.get("SMS_API_BASE", "http://127.0.0.1:5015"),
            auth_code=self.settings.get("SMS_AUTH_CODE", ""),
            timeout=float(self.settings.get_int("SMS_TIMEOUT", 180, minimum=20, maximum=900)),
            poll_interval=float(self.settings.get_int("SMS_POLL_INTERVAL", 3, minimum=1, maximum=30)),
        )

    def batch_state(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._stop_event.set()
            self._pending_items.clear()
            if self._active:
                self._state["status"] = "stopping"
        self.db.notify_change()
        return self.batch_state()

    def _pick_proxy(self, bad_proxies: set[str] | None = None) -> str:
        pool = self.settings.proxy_pool()
        if not pool:
            return ""
        return self.proxy_router.pick(pool, exclude=bad_proxies or ()) or pool[0]

    def _run_with_proxy_retry(
        self,
        account_id: str,
        label: str,
        fn: Callable[[str], Any],
        *,
        retry_limit: int = 2,
    ) -> Any:
        base_attempts = max(1, int(retry_limit) + 1)
        pool_len = len(self.settings.proxy_pool())
        max_proxy_hops = max(base_attempts, min(pool_len, 10)) if int(retry_limit) > 0 else base_attempts
        bad_proxies: set[str] = set()
        last_exc: Exception | None = None
        idx = 0
        while idx < max_proxy_hops:
            if self._stop_event.is_set():
                raise ProtocolError("任务已手动停止", code="cancelled", retryable=False)
            proxy = self._pick_proxy(bad_proxies)
            if idx > 0:
                self.db.append_log(account_id, f"[{label}] 第 {idx + 1} 次换线重试 proxy={proxy or 'direct'}")
            try:
                res = fn(proxy)
                if proxy:
                    self.proxy_router.record_success(proxy)
                return res
            except ProtocolError as exc:
                last_exc = exc
                is_proxy_issue = exc.code in {"challenge_blocked", "proxy_error", "network_error", "http_403", "authorize_error"} or exc.status == 403
                if proxy and (exc.retryable or exc.status in {403, 408, 425, 429, 500, 502, 503, 504}):
                    self.proxy_router.record_failure(proxy, str(exc))
                    bad_proxies.add(proxy)
                if exc.code == "rate_limited" or exc.status == 429:
                    self.db.append_log(account_id, f"[{label}] 触发 OpenAI 限流 (HTTP 429)，停止继续重试以免延长风控冷却", level="WARNING")
                    raise
                limit_here = max_proxy_hops if (is_proxy_issue and proxy and len(bad_proxies) < pool_len) else base_attempts
                if not exc.retryable or idx + 1 >= limit_here:
                    raise
                self.db.append_log(
                    account_id,
                    f"[{label}] 第 {idx + 1} 次失败 [{exc.code or 'err'}]: {str(exc)[:180]}",
                    level="WARNING",
                )
                time.sleep(0.4 if is_proxy_issue else min(4.0, 1.2 * (idx + 1)))
            except Exception as exc:
                last_exc = exc
                low_msg = str(exc or "").lower()
                is_proxy_issue = any(k in low_msg for k in ("403", "cloudflare", "challenge", "proxy", "timeout", "connection"))
                is_retryable = bool(getattr(exc, "retryable", False)) or is_proxy_issue or "429" in low_msg
                if proxy and is_retryable:
                    self.proxy_router.record_failure(proxy, str(exc))
                    bad_proxies.add(proxy)
                limit_here = max_proxy_hops if (is_proxy_issue and proxy and len(bad_proxies) < pool_len) else base_attempts
                if not is_retryable or idx + 1 >= limit_here:
                    raise ProtocolError(
                        str(exc),
                        code=str(getattr(exc, "code", "") or type(exc).__name__),
                        retryable=is_retryable,
                    ) from exc
                time.sleep(0.4 if is_proxy_issue else min(4.0, 1.2 * (idx + 1)))
            idx += 1
        raise last_exc or ProtocolError(f"{label} 失败", code="failed")

    def _persist_oauth_result(
        self,
        account_id: str,
        res: CodexOAuthResult,
        *,
        mark_sms_ok: bool = False,
        phone_number: str = "",
        sms_account_id: str = "",
    ) -> None:
        fields: dict[str, Any] = {
            "access_token": res.access_token or "",
            "refresh_token": res.refresh_token or "",
            "id_token": res.id_token or "",
            "chatgpt_account_id": res.account_id or "",
            "plan_type": res.plan_type or "",
            "expires_at": res.expires_at or "",
            "last_refresh": res.last_refresh or utc_now(),
        }
        if mark_sms_ok:
            fields["sms_ok"] = 1
            fields["phone_required"] = 0
        if phone_number:
            fields["phone_number"] = phone_number
        if sms_account_id:
            fields["sms_account_id"] = sms_account_id
        self.db.update_fields(account_id, **fields)
        wid = str(res.account_id or "").strip()
        plan_norm = str(res.plan_type or "").strip().lower()
        if wid and wid != "default" and plan_norm != "free":
            acc = self.db.get_account(account_id, include_secrets=False) or {}
            email = str(res.email or acc.get("email") or "").strip().casefold()
            if email:
                self.db.upsert_seat_credential(
                    email,
                    wid,
                    account_id=account_id,
                    access_token=res.access_token or "",
                    refresh_token=res.refresh_token or "",
                    id_token=res.id_token or "",
                    plan_type=res.plan_type or "",
                    expires_at=res.expires_at or "",
                    last_refresh=res.last_refresh or utc_now(),
                    seat_status="active",
                )

    def _step_rebind(self, account_id: str, *, retry_limit: int) -> None:
        acc = self.db.get_account(account_id, include_secrets=True) or {}
        email = str(acc.get("email") or "")
        password = str(acc.get("password") or "")
        totp = str(acc.get("totp_secret") or "")
        if not email or not password or not totp:
            raise ProtocolError("缺少邮箱/密码/2FA，无法换绑 2FA", code="missing_material", retryable=False)

        def _do(proxy: str):
            return self._rebind_fn(
                email=email,
                password=password,
                totp_secret=totp,
                proxy=proxy,
                proxy_router=self.proxy_router,
                on_enrolled=lambda new_sec: self.db.update_fields(
                    account_id,
                    pending_totp_secret=new_sec,
                ),
                on_activated=lambda new_sec: self.db.update_fields(
                    account_id,
                    old_totp_secret=totp,
                    totp_secret=new_sec,
                    pending_totp_secret="",
                    rebind_ok=1,
                ),
                stage_cb=lambda st: self.db.update_fields(account_id, stage=st),
                log=lambda m: self.db.append_log(account_id, m, stage="换绑2FA", proxy=proxy),
            )

        out = self._run_with_proxy_retry(account_id, "换绑2FA", _do, retry_limit=retry_limit)
        web_tok = str(getattr(out, "access_token", "") or "").strip()
        sess_tok = str(getattr(out, "session_token", "") or "").strip()
        self.db.update_fields(
            account_id,
            old_totp_secret=getattr(out, "old_totp_secret", totp) or totp,
            totp_secret=getattr(out, "new_totp_secret", totp) or totp,
            pending_totp_secret="",
            rebind_ok=1,
            login_ok=1,
            **({"web_access_token": web_tok} if web_tok else {}),
        )
        disc_ws = getattr(out, "discovered_workspaces", None) or []
        if disc_ws:
            fresh_acc = self.db.get_account(account_id, include_secrets=True) or {}
            auto_group_discovered_workspaces(
                fresh_acc,
                disc_ws,
                self.settings,
                self.db,
                register_mother=True,
                access_token=web_tok,
                session_token=sess_tok,
            )
            self.db.append_log(account_id, f"自动识别并按 Workspace ID 分组 {len(disc_ws)} 个空间", stage="已分组")
            # Best-effort: immediately promote any workspace where this account is currently standard-user/member
            for w in disc_ws:
                wid = str(w.get("account_id") or "").strip()
                role = str(w.get("role") or "").strip().lower()
                if not wid or role == "account-owner":
                    continue
                try:
                    cands = pick_mother_candidates(self.settings, self.db, preferred=f"ws:{wid}")
                except Exception:
                    cands = []
                for prof in cands:
                    try:
                        pr = mother_promote_all(prof, self.settings, router=self.proxy_router)
                        sync_mother_snapshot(prof, self.settings, self.db, router=self.proxy_router)
                        if int(pr.get("promoted") or 0) > 0:
                            self.db.append_log(account_id, f"已自动将 {wid[:8]} 空间内成员升为 account-owner", stage="已升Owner")
                        break
                    except Exception:
                        continue
        self.db.append_log(account_id, "换绑 2FA 完成并已登出全设备", stage="已换2FA")

    def _step_login_discover(self, account_id: str, *, retry_limit: int) -> list[dict[str, Any]]:
        """Clean Web login (without rotating 2FA) + inspect available Team workspaces & seat capacity."""
        acc = self.db.get_account(account_id, include_secrets=True) or {}
        email = str(acc.get("email") or "")
        password = str(acc.get("password") or "")
        totp = str(acc.get("totp_secret") or "")
        if not email or not password or not totp:
            raise ProtocolError("缺少邮箱/密码/2FA，无法登录查席位", code="missing_material", retryable=False)

        def _do(proxy: str) -> dict[str, Any]:
            return self._login_discover_fn(
                email=email,
                password=password,
                totp_secret=totp,
                proxy=proxy,
                stage_cb=lambda st: self.db.update_fields(account_id, stage=st),
                log=lambda m: self.db.append_log(account_id, m, stage="登录查席位", proxy=proxy),
            )

        out = self._run_with_proxy_retry(account_id, "登录查席位", _do, retry_limit=retry_limit)
        web_tok = str(out.get("access_token") or "").strip()
        sess_tok = str(out.get("session_token") or "").strip()
        disc_ws = list(out.get("discovered_workspaces") or [])
        self.db.update_fields(
            account_id,
            login_ok=1,
            **({"web_access_token": web_tok} if web_tok else {}),
        )
        if disc_ws:
            fresh_acc = self.db.get_account(account_id, include_secrets=True) or {}
            wids = auto_group_discovered_workspaces(
                fresh_acc,
                disc_ws,
                self.settings,
                self.db,
                register_mother=True,
                access_token=web_tok,
                session_token=sess_tok,
            )
            seat_notes: list[str] = []
            for wid in wids:
                try:
                    cands = pick_mother_candidates(self.settings, self.db, preferred=f"ws:{wid}")
                except Exception:
                    cands = []
                for prof in cands:
                    try:
                        snap = sync_mother_snapshot(prof, self.settings, self.db, router=self.proxy_router)
                        used = int(snap.get("seats_used") or 0) + int(snap.get("pending_invites") or 0)
                        ent = int(snap.get("seats_entitled") or 0)
                        free = max(0, ent - used) if ent > 0 else 0
                        seat_notes.append(f"{wid[:8]}({used}/{ent or '?'}·余{free})")
                        if any(str(m.get("role") or "") != "account-owner" for m in (snap.get("members") or [])):
                            mother_promote_all(prof, self.settings, router=self.proxy_router)
                            sync_mother_snapshot(prof, self.settings, self.db, router=self.proxy_router)
                        break
                    except Exception:
                        continue
            note_txt = ", ".join(seat_notes) if seat_notes else ", ".join(w[:8] for w in wids)
            self.db.append_log(account_id, f"Web登录成功（未换2FA），发现 {len(wids)} 个空间席位: {note_txt}", stage="有席位")
        else:
            self.db.update_fields(account_id, discovered_workspaces=json.dumps([]))
            self.db.append_log(account_id, "Web登录成功（未换2FA），当前账号无自有 Team 席位，将加入池内空位空间", stage="待入空间")
        return disc_ws

    def _step_sms_oauth(self, account_id: str, *, retry_limit: int, force_receiver: bool = False) -> None:
        acc = self.db.get_account(account_id, include_secrets=True) or {}
        email = str(acc.get("email") or "")
        password = str(acc.get("password") or "")
        totp = str(acc.get("totp_secret") or "")
        target_wid = str(acc.get("team_account_id") or "").strip()
        if not email or not password or not totp:
            raise ProtocolError("缺少账密2FA，无法接码/拿凭证", code="missing_material", retryable=False)

        sms_mode = self.settings.get("SMS_MODE", "auto_on_phone").strip().lower()
        already_phone_required = int(acc.get("phone_required") or 0) == 1
        use_receiver_directly = force_receiver or sms_mode == "receiver_direct" or (
            already_phone_required and sms_mode != "protocol_only"
        )

        if not use_receiver_directly:
            try:
                self.db.append_log(account_id, "尝试纯协议 Codex OAuth 拿凭证...", stage="拿OAuth")

                def _try_oauth(proxy: str) -> CodexOAuthResult:
                    return self._oauth_fetcher(
                        email=email,
                        password=password,
                        totp_secret=totp,
                        proxy=proxy,
                        target_workspace_id=target_wid,
                        stage_cb=lambda st: self.db.update_fields(account_id, stage=st),
                        log=lambda m: self.db.append_log(account_id, m, stage="拿OAuth", proxy=proxy),
                        cancel_event=self._stop_event,
                    )

                oauth = self._run_with_proxy_retry(account_id, "拿OAuth", _try_oauth, retry_limit=retry_limit)
                self._persist_oauth_result(account_id, oauth, mark_sms_ok=True)
                self.db.append_log(account_id, "协议直拿 Codex OAuth 成功（无需补接码）", stage="已有OAuth")
                return
            except ProtocolError as exc:
                if exc.code != "phone_required" or sms_mode == "protocol_only":
                    raise
                self.db.update_fields(account_id, phone_required=1)
                self.db.append_log(account_id, "触发手机验证 (add_phone)，自动推送到接码机...", stage="推送接码机")

        sms_attempts = max(1, int(retry_limit) + 1)
        last_sms_exc: Exception | None = None
        for sms_idx in range(sms_attempts):
            if self._stop_event.is_set():
                raise ProtocolError("任务已手动停止", code="cancelled", retryable=False)
            if sms_idx > 0:
                self.db.append_log(account_id, f"[接码中] 第 {sms_idx + 1}/{sms_attempts} 次接码重试...", stage="接码重试")
            client = self._sms_client_factory(self.sms_config())
            try:
                outcome = client.verify_account_and_fetch_oauth(
                    email=email,
                    password=password,
                    totp_secret=totp,
                    force=True,
                    stage_cb=lambda st: self.db.update_fields(account_id, stage=st),
                    log=lambda m: self.db.append_log(account_id, m, stage="接码中"),
                    cancel_event=self._stop_event,
                )
                self._persist_oauth_result(
                    account_id,
                    outcome.oauth,
                    mark_sms_ok=True,
                    phone_number=outcome.phone_number,
                    sms_account_id=outcome.sms_account_id,
                )
                self.db.append_log(
                    account_id,
                    f"接码完成并回传 OAuth 凭证 (phone={outcome.phone_number or '已验证'})",
                    stage="已接码",
                )
                return
            except ProtocolError as exc:
                last_sms_exc = exc
                if not exc.retryable or sms_idx + 1 >= sms_attempts:
                    raise
                time.sleep(min(5.0, 2.0 * (sms_idx + 1)))
            finally:
                try:
                    client.close()
                except Exception:
                    pass
        if last_sms_exc is not None:
            raise last_sms_exc

    def _step_join_team_owner(
        self,
        account_id: str,
        *,
        mother_override: str = "",
        retry_limit: int,
    ) -> None:
        acc = self.db.get_account(account_id, include_secrets=True) or {}
        override = str(mother_override or "").strip()
        row_target = str(acc.get("target_mother") or "auto").strip()
        preferred = override if (override and override != "auto") else (row_target or "auto")
        candidates = pick_mother_candidates(self.settings, self.db, preferred=preferred)

        res: dict[str, Any] = {}
        chosen_mother = candidates[0]
        last_exc: Exception | None = None
        child_abort_codes = {"missing_email", "child_no_token", "missing_user_id", "protected_mother"}
        for idx, mother_profile in enumerate(candidates):
            chosen_mother = mother_profile

            def _do_join(proxy: str, _prof: str = mother_profile) -> dict[str, Any]:
                return self._join_owner_fn(
                    child=acc,
                    mother_profile=_prof,
                    settings=self.settings,
                    router=self.proxy_router,
                    proxy=proxy,
                    stage_cb=lambda st: self.db.update_fields(account_id, stage=st),
                    log=lambda m: self.db.append_log(account_id, m, stage="加入Team", proxy=proxy),
                )

            try:
                res = self._run_with_proxy_retry(account_id, "入Team升Owner", _do_join, retry_limit=retry_limit)
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                code = str(getattr(exc, "code", "") or "")
                if code in child_abort_codes or self._stop_event.is_set() or idx + 1 >= len(candidates):
                    raise
                next_prof = candidates[idx + 1]
                self.db.append_log(
                    account_id,
                    f"母号 {mother_profile} 入Team异常 ({exc})，自动切换备用母号 {next_prof}...",
                    level="WARNING",
                    stage="切换母号",
                )
        if last_exc is not None:
            raise last_exc

        if res.get("new_oauth") is not None:
            self._persist_oauth_result(account_id, res["new_oauth"])
        team_prof = str(res.get("team_profile") or chosen_mother)
        team_wid = str(res.get("team_account_id") or "")
        team_uid = str(res.get("team_user_id") or "")
        team_role = str(res.get("team_role") or "account-owner")
        self.db.update_fields(
            account_id,
            team_profile=team_prof,
            team_account_id=team_wid,
            team_user_id=team_uid,
            team_role=team_role,
            team_status="owner",
            joined_ok=1,
            owner_ok=1 if team_role == "account-owner" else 0,
        )
        if team_wid and acc.get("email"):
            self.db.upsert_seat_credential(
                str(acc["email"]),
                team_wid,
                account_id=account_id,
                invited_by=team_prof,
                team_user_id=team_uid,
                team_role=team_role,
                seat_status="active",
            )

    def _step_refresh_and_quota(self, account_id: str, *, retry_limit: int) -> None:
        acc = self.db.get_account(account_id, include_secrets=True) or {}
        email = str(acc.get("email") or "")
        password = str(acc.get("password") or "")
        totp = str(acc.get("totp_secret") or "")
        team_wid = str(acc.get("team_account_id") or "").strip()
        cur_wid = str(acc.get("chatgpt_account_id") or "").strip()

        # Re-capture workspace-scoped Codex OAuth if account joined a Mother workspace or lacks tokens
        if (team_wid and cur_wid != team_wid) or not acc.get("access_token"):
            if email and password and totp:
                self.db.append_log(
                    account_id,
                    f"刷新 Team 工作区 ({team_wid[:8] or 'default'}…) 的 Codex OAuth 凭证...",
                    stage="刷新Team凭证",
                )

                def _fetch_ws(proxy: str) -> CodexOAuthResult:
                    return self._oauth_fetcher(
                        email=email,
                        password=password,
                        totp_secret=totp,
                        proxy=proxy,
                        target_workspace_id=team_wid,
                        stage_cb=lambda st: self.db.update_fields(account_id, stage=st),
                        log=lambda m: self.db.append_log(account_id, m, stage="刷新Team凭证", proxy=proxy),
                        cancel_event=self._stop_event,
                    )

                oauth = self._run_with_proxy_retry(account_id, "刷新Team凭证", _fetch_ws, retry_limit=retry_limit)
                self._persist_oauth_result(account_id, oauth)
            elif acc.get("refresh_token"):
                rt = str(acc.get("refresh_token") or "")
                ref = self._run_with_proxy_retry(
                    account_id,
                    "刷新Token",
                    lambda p: self._token_refresher(refresh_token=rt, fallback_email=email, proxy=p),
                    retry_limit=retry_limit,
                )
                self._persist_oauth_result(account_id, ref)

        acc = self.db.get_account(account_id, include_secrets=True) or {}
        tok = str(acc.get("access_token") or "").strip()
        wid = str(acc.get("team_account_id") or acc.get("chatgpt_account_id") or "").strip()

        try:
            q = self._run_with_proxy_retry(
                account_id,
                "检测Codex额度",
                lambda p: self._quota_fn(access_token=tok, chatgpt_account_id=wid, proxy=p),
                retry_limit=retry_limit,
            )
        except ProtocolError as exc:
            if exc.status == 401 and acc.get("refresh_token"):
                rt = str(acc.get("refresh_token") or "")
                ref = self._run_with_proxy_retry(
                    account_id,
                    "401自动续期",
                    lambda p: self._token_refresher(refresh_token=rt, fallback_email=email, proxy=p),
                    retry_limit=retry_limit,
                )
                self._persist_oauth_result(account_id, ref)
                q = self._run_with_proxy_retry(
                    account_id,
                    "复测Codex额度",
                    lambda p: self._quota_fn(access_token=ref.access_token, chatgpt_account_id=wid or ref.account_id, proxy=p),
                    retry_limit=retry_limit,
                )
            else:
                raise

        primary = q.get("primary") or {}
        secondary = q.get("secondary") or {}
        p5 = primary.get("remaining_percent")
        p7 = secondary.get("remaining_percent")
        plan = str(q.get("plan_type") or acc.get("plan_type") or "").strip().lower()
        self.db.update_fields(
            account_id,
            plan_type=plan,
            quota_5h_pct=int(p5) if p5 is not None else None,
            quota_5h_reset=primary.get("reset_at"),
            quota_7d_pct=int(p7) if p7 is not None else None,
            quota_7d_reset=secondary.get("reset_at"),
            quota_allowed=1 if q.get("allowed", True) else 0,
            quota_checked_at=str(q.get("checked_at") or utc_now()),
            quota_ok=1,
        )
        if wid and wid != "default" and email and plan != "free":
            self.db.upsert_seat_credential(
                email,
                wid,
                account_id=account_id,
                plan_type=plan,
                quota_5h_pct=int(p5) if p5 is not None else None,
                quota_5h_reset=primary.get("reset_at"),
                quota_7d_pct=int(p7) if p7 is not None else None,
                quota_7d_reset=secondary.get("reset_at"),
                quota_allowed=1 if q.get("allowed", True) else 0,
                quota_checked_at=str(q.get("checked_at") or utc_now()),
                quota_ok=1,
                seat_status="active",
                last_error="",
            )
        self.db.append_log(
            account_id,
            f"Codex 额度检测完成 plan={plan or '-'} 5h剩余={p5 if p5 is not None else '-'}% 7d剩余={p7 if p7 is not None else '-'}%",
            stage="额度已测",
        )

        # Also refresh & probe any OTHER active workspaces this account belongs to in seat_credentials
        if email:
            extra_seats = [
                r
                for r in self.db.list_seat_credentials(email=email, limit=200, include_secrets=True)
                if r.get("seat_status") != "kicked"
                and str(r.get("workspace_id") or "").strip()
                and str(r.get("workspace_id") or "").strip() != wid
            ]
            for seat in extra_seats:
                if self._stop_event.is_set():
                    break
                ewid = str(seat["workspace_id"]).strip()
                etok = str(seat.get("access_token") or "").strip()
                ert = str(seat.get("refresh_token") or "").strip()
                eplan = str(seat.get("plan_type") or plan or "team").strip().lower()
                eq: dict[str, Any] | None = None
                try:
                    if (not etok or not ert) and email and password and totp:
                        eoauth = self._run_with_proxy_retry(
                            account_id,
                            f"刷新空间[{ewid[:8]}]凭证",
                            lambda p, _ew=ewid: self._oauth_fetcher(
                                email=email,
                                password=password,
                                totp_secret=totp,
                                proxy=p,
                                target_workspace_id=_ew,
                                cancel_event=self._stop_event,
                            ),
                            retry_limit=retry_limit,
                        )
                        etok = eoauth.access_token
                        ert = eoauth.refresh_token
                        eplan = eoauth.plan_type or eplan
                        self.db.upsert_seat_credential(
                            email,
                            ewid,
                            account_id=account_id,
                            access_token=etok,
                            refresh_token=ert,
                            id_token=eoauth.id_token or "",
                            plan_type=eplan,
                            expires_at=eoauth.expires_at or "",
                            last_refresh=eoauth.last_refresh or utc_now(),
                            seat_status="active",
                            last_error="",
                        )
                    if etok:
                        try:
                            eq = self._run_with_proxy_retry(
                                account_id,
                                f"检测空间[{ewid[:8]}]额度",
                                lambda p, _t=etok, _ew=ewid: self._quota_fn(
                                    access_token=_t, chatgpt_account_id=_ew, proxy=p
                                ),
                                retry_limit=retry_limit,
                            )
                        except ProtocolError as qexc:
                            if qexc.status == 401 and ert:
                                eref = self._run_with_proxy_retry(
                                    account_id,
                                    f"续期空间[{ewid[:8]}]Token",
                                    lambda p, _rt=ert: self._token_refresher(
                                        refresh_token=_rt, fallback_email=email, proxy=p
                                    ),
                                    retry_limit=retry_limit,
                                )
                                etok = eref.access_token
                                ert = eref.refresh_token or ert
                                self.db.upsert_seat_credential(
                                    email,
                                    ewid,
                                    account_id=account_id,
                                    access_token=etok,
                                    refresh_token=ert,
                                    id_token=eref.id_token or "",
                                    expires_at=eref.expires_at or "",
                                    last_refresh=eref.last_refresh or utc_now(),
                                )
                                eq = self._run_with_proxy_retry(
                                    account_id,
                                    f"复测空间[{ewid[:8]}]额度",
                                    lambda p, _t=etok, _ew=ewid: self._quota_fn(
                                        access_token=_t, chatgpt_account_id=_ew, proxy=p
                                    ),
                                    retry_limit=retry_limit,
                                )
                            else:
                                raise
                    if eq is not None:
                        ep1 = eq.get("primary") or {}
                        ep2 = eq.get("secondary") or {}
                        ep5 = ep1.get("remaining_percent")
                        ep7 = ep2.get("remaining_percent")
                        eplan2 = str(eq.get("plan_type") or eplan or "team").strip().lower()
                        self.db.upsert_seat_credential(
                            email,
                            ewid,
                            account_id=account_id,
                            plan_type=eplan2,
                            quota_5h_pct=int(ep5) if ep5 is not None else None,
                            quota_5h_reset=ep1.get("reset_at"),
                            quota_7d_pct=int(ep7) if ep7 is not None else None,
                            quota_7d_reset=ep2.get("reset_at"),
                            quota_allowed=1 if eq.get("allowed", True) else 0,
                            quota_checked_at=str(eq.get("checked_at") or utc_now()),
                            quota_ok=1,
                            seat_status="active",
                            last_error="",
                        )
                        self.db.append_log(
                            account_id,
                            f"Codex 额度检测完成 [{ewid[:8]}] plan={eplan2 or '-'} 5h剩余={ep5 if ep5 is not None else '-'}% 7d剩余={ep7 if ep7 is not None else '-'}%",
                            stage="额度已测",
                        )
                except Exception as exc:
                    self.db.upsert_seat_credential(
                        email, ewid, account_id=account_id, last_error=str(exc)[:260]
                    )
                    self.db.append_log(
                        account_id,
                        f"工作空间 [{ewid[:8]}] 额度刷新失败: {exc}",
                        level="WARNING",
                    )

    def _step_push_sub2(self, account_id: str, *, retry_limit: int) -> None:
        acc = self.db.get_account(account_id, include_secrets=True) or {}
        email = str(acc.get("email") or "")
        password = str(acc.get("password") or "")
        totp = str(acc.get("totp_secret") or "")
        team_wid = str(acc.get("team_account_id") or acc.get("chatgpt_account_id") or "").strip()
        cfg = self.sub2_config()
        client = self._sub2_client_factory(cfg)

        oauth = CodexOAuthResult(
            email=email,
            access_token=str(acc.get("access_token") or ""),
            refresh_token=str(acc.get("refresh_token") or ""),
            id_token=str(acc.get("id_token") or ""),
            account_id=str(acc.get("chatgpt_account_id") or team_wid or ""),
            plan_type=str(acc.get("plan_type") or "team"),
            expires_at=str(acc.get("expires_at") or ""),
            last_refresh=str(acc.get("last_refresh") or ""),
        )

        existing_sub2_id = str(acc.get("sub2_account_id") or "").strip()
        if existing_sub2_id:
            if not oauth.access_token or not oauth.refresh_token:
                raise ProtocolError("缺少 OAuth Token，无法覆写 Sub2API 账号", code="missing_oauth", retryable=False)
            client.apply_oauth_credentials(existing_sub2_id, oauth)
            self.db.update_fields(account_id, sub2_status="active", sub2_error="")
            self.db.append_log(account_id, f"已原地更新 Sub2API #{existing_sub2_id} OAuth 凭证", stage="已推Sub2")
            return

        # Try direct create if access+refresh tokens exist, else standard generate-auth-url -> callback
        if oauth.access_token and oauth.refresh_token:
            try:
                created = client.create_account_from_oauth_result(
                    oauth,
                    name=email,
                    extra_notes=f"team={acc.get('team_profile') or ''} role={acc.get('team_role') or ''}".strip(),
                )
                sub2_id = str(created.get("id") or "")
                self.db.update_fields(account_id, sub2_account_id=sub2_id, sub2_status="active", sub2_error="")
                self.db.append_log(account_id, f"已直接入池 Sub2API #{sub2_id}", stage="已推Sub2")
                return
            except ProtocolError as exc:
                if exc.status not in {400, 404, 405, 422}:
                    raise
                self.db.append_log(account_id, f"直传接口不可用 ({exc.code})，改走 Sub2API OAuth 授权回调入池...")

        if not email or not password or not totp:
            raise ProtocolError("缺少账密2FA，无法走 Sub2API 授权回调入池", code="missing_material", retryable=False)

        auth_info = client.generate_auth_url()

        def _get_cb(proxy: str):
            return self._callback_runner(
                email=email,
                password=password,
                totp_secret=totp,
                authorize_url=auth_info["auth_url"],
                expected_state=auth_info.get("state") or "",
                expected_redirect_uri=auth_info.get("redirect_uri") or "http://localhost:1455/auth/callback",
                proxy=proxy,
                target_workspace_id=team_wid,
                stage_cb=lambda st: self.db.update_fields(account_id, stage=st),
                log=lambda m: self.db.append_log(account_id, m, stage="推Sub2回调", proxy=proxy),
                cancel_event=self._stop_event,
            )

        cb_url, _ = self._run_with_proxy_retry(account_id, "Sub2回调", _get_cb, retry_limit=retry_limit)
        created = client.submit_oauth_callback(
            callback_url=cb_url,
            session_id=auth_info.get("session_id") or "",
            state=auth_info.get("state") or "",
            redirect_uri=auth_info.get("redirect_uri") or "",
            name=email,
            log=lambda m: self.db.append_log(account_id, m, stage="推Sub2上传"),
        )
        sub2_id = str(created.get("id") or "")
        self.db.update_fields(account_id, sub2_account_id=sub2_id, sub2_status="active", sub2_error="")
        self.db.append_log(account_id, f"Sub2API 回调入池成功 #{sub2_id}", stage="已推Sub2")

    def _mutual_fill_discovered_workspaces(self, account_id: str, acc: dict[str, Any]) -> None:
        if not self.settings.get_bool("AUTO_CROSS_JOIN", True):
            return
        try:
            raw = acc.get("discovered_workspaces") or "[]"
            wids = [str(w).strip() for w in (json.loads(raw) if isinstance(raw, str) else raw) if str(w).strip()]
        except Exception:
            wids = []
        if not wids:
            return
        try:
            from .matrix_engine import MatrixEngine

            with self._fill_lock:
                eng = MatrixEngine(
                    self.settings,
                    self.db,
                    proxy_router=self.proxy_router,
                    join_owner_fn=self._join_owner_fn,
                )
                fres = eng.fill_workspace_seats(target_workspaces=wids, allow_cross_join=True, concurrency=2)
                if int(fres.get("joined") or 0) > 0:
                    self.db.append_log(
                        account_id,
                        f"自动互相拉满席位: 已邀请并升 Owner {fres['joined']} 人",
                        stage="拉满席位",
                    )
        except Exception as exc:
            self.db.append_log(account_id, f"互拉填满席位跳过: {exc}", level="WARNING")

    def _run_one_item(self, item: dict[str, Any], *, retry_limit: int) -> bool:
        aid = str(item["id"])
        mode = str(item.get("mode") or "pipeline")
        mother_override = str(item.get("target_mother") or "")
        auto_sub2 = bool(item.get("auto_sub2", False))
        do_rebind = bool(item.get("rebind_2fa", self.settings.get_bool("AUTO_REBIND_2FA", False)))

        with self.db.try_lock_account(aid) as locked:
            if not locked:
                self.db.append_log(aid, "账号正在另一个任务中执行，跳过", level="WARN")
                return False
            self.db.update_fields(aid, status="running", stage=f"启动:{mode}", error_code="", message=f"开始执行 {mode}")
            try:
                acc = self.db.get_account(aid, include_secrets=True)
                if not acc:
                    raise ProtocolError("账号不存在", code="not_found", retryable=False)

                if mode == "login_discover":
                    self._step_login_discover(aid, retry_limit=retry_limit)
                elif mode == "rebind":
                    self._step_rebind(aid, retry_limit=retry_limit)
                elif mode == "sms":
                    self._step_sms_oauth(aid, retry_limit=retry_limit)
                elif mode == "join_team":
                    self._step_join_team_owner(aid, mother_override=mother_override, retry_limit=retry_limit)
                elif mode == "quota":
                    self._step_refresh_and_quota(aid, retry_limit=retry_limit)
                elif mode == "push_sub2":
                    self._step_push_sub2(aid, retry_limit=retry_limit)
                else:
                    # Default pipeline (no 2FA reset unless requested):
                    # (optional) 2FA rebind -> 1. Web login & discover seats -> 2. Fill seats & Owner -> 3. SMS OAuth -> 4. Codex Quota -> 5. Sub2API
                    if do_rebind and not int(acc.get("rebind_ok") or 0):
                        self._step_rebind(aid, retry_limit=retry_limit)
                        acc = self.db.get_account(aid, include_secrets=True) or acc
                    if not int(acc.get("login_ok") or 0) or not (acc.get("web_access_token") or acc.get("access_token")):
                        self._step_login_discover(aid, retry_limit=retry_limit)
                        acc = self.db.get_account(aid, include_secrets=True) or acc
                    if (
                        (mother_override and mother_override != "auto")
                        or not int(acc.get("joined_ok") or 0)
                        or not int(acc.get("owner_ok") or 0)
                    ):
                        self._step_join_team_owner(aid, mother_override=mother_override, retry_limit=retry_limit)
                        acc = self.db.get_account(aid, include_secrets=True) or acc
                    self._mutual_fill_discovered_workspaces(aid, acc)
                    if not int(acc.get("sms_ok") or 0) or not (acc.get("access_token") and acc.get("refresh_token")):
                        self._step_sms_oauth(aid, retry_limit=retry_limit)
                        acc = self.db.get_account(aid, include_secrets=True) or acc
                    self._step_refresh_and_quota(aid, retry_limit=retry_limit)
                    if auto_sub2:
                        self._step_push_sub2(aid, retry_limit=retry_limit)

                self.db.update_fields(aid, status="success", stage="完成", error_code="")
                self.db.append_log(aid, f"任务 [{mode}] 执行完成", stage="完成", status="success")
                return True
            except ProtocolError as exc:
                self._handle_fatal_failure(aid, exc)
                self.db.update_fields(aid, status="failed", stage="失败", error_code=exc.code or "error")
                self.db.append_log(aid, f"失败 [{exc.code}]: {exc}", level="ERROR", stage="失败", status="failed")
                return False
            except Exception as exc:
                self._handle_fatal_failure(aid, exc)
                self.db.update_fields(aid, status="failed", stage="异常", error_code=type(exc).__name__)
                self.db.append_log(aid, f"异常 [{type(exc).__name__}]: {exc}", level="ERROR", stage="异常", status="failed")
                return False

    def _handle_fatal_failure(self, account_id: str, exc: Exception) -> None:
        from .matrix_engine import MatrixEngine, _is_fatal_account_error

        is_abn, is_dead = _is_fatal_account_error(exc)
        if not is_abn:
            return
        acc = self.db.get_account(account_id, include_secrets=False, include_logs=False) or {}
        if int(acc.get("is_protected") or 0):
            return
        code = str(getattr(exc, "code", "") or "").strip().lower()
        is_oauth_blocked_with_ws = (
            code == "email_otp_required"
            and (int(acc.get("login_ok") or 0) == 1 or bool(acc.get("team_account_id")))
        )
        if is_oauth_blocked_with_ws:
            self.db.update_fields(account_id, account_health="oauth_blocked")
            try:
                eng = MatrixEngine(self.settings, self.db, proxy_router=self.proxy_router, join_owner_fn=self._join_owner_fn)
                hres = eng.handover_oauth_blocked_seats(account_ids=[account_id])
                if hres.get("exited"):
                    self.db.append_log(
                        account_id,
                        f"已标记为无法接码中转号：拉入 {hres['invited']} 个已接码健康号接管空间并自行退出腾位",
                        level="WARNING",
                        stage="已交接退位",
                    )
                    return
            except Exception as hexc:
                self.db.append_log(account_id, f"自动换血交接空间失败: {hexc}", level="WARNING")
            return
        if is_dead:
            self.db.update_fields(account_id, account_health="abnormal")
        em = str(acc.get("email") or "").strip().casefold()
        if not em:
            return
        for seat in self.db.list_seat_credentials(email=em, limit=200, include_secrets=False):
            if seat.get("seat_status") != "kicked":
                self.db.upsert_seat_credential(
                    em,
                    seat["workspace_id"],
                    seat_status="abnormal",
                    last_error=str(exc)[:260],
                    notify=False,
                )
        if self.settings.get_bool("AUTO_KICK_ABNORMAL", False):
            try:
                eng = MatrixEngine(self.settings, self.db, proxy_router=self.proxy_router)
                kres = eng.kick_abnormal_seats(account_ids=[account_id])
                if kres.get("kicked"):
                    self.db.append_log(
                        account_id,
                        f"检测到不可登录/风控异常，已自动从 {kres['kicked']} 个 Team 席位踢出",
                        level="WARNING",
                        stage="已踢出",
                    )
            except Exception as kexc:
                self.db.append_log(account_id, f"自动踢出风控席位失败: {kexc}", level="WARNING")

    def start_items(
        self,
        account_ids: list[str],
        *,
        mode: str = "pipeline",
        target_mother: str = "auto",
        auto_sub2: bool = False,
        rebind_2fa: bool | None = None,
        concurrency: int | None = None,
        retry_limit: int | None = None,
    ) -> dict[str, Any]:
        mode_norm = str(mode or "pipeline").strip().lower()
        if mode_norm not in self.VALID_MODES:
            raise ValueError(f"不支持的执行模式: {mode_norm}")
        conc = max(1, min(64, int(concurrency or self.settings.get_int("MAX_CONCURRENCY", 3, minimum=1, maximum=64))))
        ret = max(0, min(5, int(retry_limit if retry_limit is not None else self.settings.get_int("RETRY_LIMIT", 2, minimum=0, maximum=5))))
        do_rebind = self.settings.get_bool("AUTO_REBIND_2FA", False) if rebind_2fa is None else bool(rebind_2fa)

        with self._lock:
            added = 0
            for aid in account_ids:
                s = str(aid or "").strip()
                if not s or s in self._queued_ids:
                    continue
                self._queued_ids.add(s)
                self._pending_items.append(
                    {
                        "id": s,
                        "mode": mode_norm,
                        "target_mother": str(target_mother or "auto"),
                        "auto_sub2": bool(auto_sub2),
                        "rebind_2fa": do_rebind,
                    }
                )
                added += 1
            if added == 0 and not self._active:
                return {"started": False, "queued": 0, "state": self.batch_state()}

            self._stop_event.clear()
            if self._active:
                self._state["total"] = int(self._state.get("total") or 0) + added
                self.db.notify_change()
                return {"started": True, "appended": added, "state": self.batch_state()}

            self._active = True
            self._state = {
                "active": True,
                "status": "running",
                "mode": mode_norm,
                "total": added,
                "completed": 0,
                "succeeded": 0,
                "failed": 0,
                "concurrency": conc,
                "retry_limit": ret,
                "started_at": utc_now(),
                "finished_at": "",
            }
            self._thread = threading.Thread(
                target=self._run_loop,
                args=(conc, ret),
                name="TeamBatchScheduler",
                daemon=True,
            )
            self._thread.start()
        self.db.notify_change()
        return {"started": True, "queued": added, "state": self.batch_state()}

    def _run_loop(self, concurrency: int, retry_limit: int) -> None:
        try:
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                in_flight: dict[Any, dict[str, Any]] = {}
                while True:
                    with self._lock:
                        while len(in_flight) < concurrency and self._pending_items and not self._stop_event.is_set():
                            item = self._pending_items.pop(0)
                            fut = pool.submit(self._run_one_item, item, retry_limit=retry_limit)
                            in_flight[fut] = item
                    if not in_flight:
                        break
                    done, _ = wait(list(in_flight.keys()), timeout=0.4, return_when=FIRST_COMPLETED)
                    for fut in done:
                        item = in_flight.pop(fut)
                        ok = False
                        try:
                            ok = bool(fut.result())
                        except Exception:
                            ok = False
                        with self._lock:
                            self._queued_ids.discard(str(item["id"]))
                            self._state["completed"] = int(self._state.get("completed") or 0) + 1
                            if ok:
                                self._state["succeeded"] = int(self._state.get("succeeded") or 0) + 1
                            else:
                                self._state["failed"] = int(self._state.get("failed") or 0) + 1
                        self.db.notify_change()
        finally:
            with self._lock:
                self._active = False
                self._pending_items.clear()
                self._queued_ids.clear()
                self._state["active"] = False
                self._state["status"] = "stopped" if self._stop_event.is_set() else "idle"
                self._state["finished_at"] = utc_now()
            self.db.notify_change()
