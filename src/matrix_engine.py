"""Codex Credential Matrix engine: Workspace discovery, seat-mesh auto-fill, per-workspace OAuth harvesting, and abnormal kick+replace."""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Mapping

from teamctl import config as team_config
from teamctl.proxy_router import ProxyHealthRouter, get_router
from teamctl.vendor.oauth_protocol import (
    CodexOAuthResult,
    ProtocolError,
    fetch_codex_oauth,
    refresh_oauth_token,
)

from .config import Settings
from .core import DynamicOwnerPool, classify_protocol_error
from .db import AccountDB, account_id_for_email, utc_now
from .rebind_service import rebind_child_2fa
from .services.proxy_service import run_with_proxy_retry
from .sms_bridge import SmsReceiverClient, SmsReceiverConfig
from .team_bridge import (
    auto_group_discovered_workspaces,
    build_workspaces_summary,
    discover_account_workspaces,
    ensure_child_joined_as_owner,
    list_configured_mothers,
    mother_kick_member,
    mother_promote_all,
    pick_mother_candidates,
    query_codex_quota,
    sync_mother_snapshot,
    web_login_and_discover,
)

_FATAL_ACCOUNT_CODES = frozenset(
    {
        "account_deactivated",
        "account_deleted",
        "invalid_user_password",
        "password_incorrect",
        "invalid_credentials",
        "bad_credentials",
        "user_not_found",
        "mfa_failed",
        "banned",
        "suspended",
        "email_otp_required",
        "password_flow_unavailable",
        "password_missing",
        "totp_invalid",
        "totp_factor_missing",
        "turnstile_required",
    }
)


def _is_fatal_account_error(exc: Exception) -> tuple[bool, bool]:
    """Return (is_seat_abnormal, is_account_dead_or_donor) using canonical core error classifier."""
    is_fatal, is_dead, cat = classify_protocol_error(exc)
    return is_fatal, bool(is_dead or cat == "donor")


class MatrixEngine:
    """Orchestrates Workspace-first credential maximization and abnormal seat replacement."""

    def __init__(
        self,
        settings: Settings,
        db: AccountDB,
        *,
        proxy_router: ProxyHealthRouter | None = None,
        rebind_fn: Callable[..., Any] | None = None,
        login_discover_fn: Callable[..., dict[str, Any]] | None = None,
        discover_fn: Callable[..., list[dict[str, Any]]] | None = None,
        join_owner_fn: Callable[..., dict[str, Any]] | None = None,
        oauth_fetcher: Callable[..., CodexOAuthResult] | None = None,
        token_refresher: Callable[..., CodexOAuthResult] | None = None,
        quota_fn: Callable[..., dict[str, Any]] | None = None,
        kick_fn: Callable[..., dict[str, Any]] | None = None,
        sync_mother_fn: Callable[..., dict[str, Any]] | None = None,
        promote_all_fn: Callable[..., dict[str, Any]] | None = None,
        sms_client_factory: Callable[[SmsReceiverConfig], SmsReceiverClient] | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.proxy_router = proxy_router or get_router()
        self._rebind_fn = rebind_fn or rebind_child_2fa
        self._login_discover_fn = login_discover_fn or web_login_and_discover
        self._discover_fn = discover_fn or discover_account_workspaces
        self._join_owner_fn = join_owner_fn or ensure_child_joined_as_owner
        self._oauth_fetcher = oauth_fetcher or fetch_codex_oauth
        self._token_refresher = token_refresher or refresh_oauth_token
        self._quota_fn = quota_fn or query_codex_quota
        self._kick_fn = kick_fn or mother_kick_member
        self._sync_mother_fn = sync_mother_fn or sync_mother_snapshot
        self._promote_all_fn = promote_all_fn or mother_promote_all
        self._sms_client_factory = sms_client_factory or (lambda cfg: SmsReceiverClient(cfg))

        self._lock = threading.RLock()
        self._run_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._email_locks: dict[str, threading.Lock] = {}
        self._logs: deque[dict[str, str]] = deque(maxlen=250)
        self.owner_pool = DynamicOwnerPool(settings, db, log_fn=lambda m, l="INFO": self.log(m, level=l))
        self._state: dict[str, Any] = {
            "active": False,
            "phase": "idle",
            "message": "",
            "last_summary": "",
            "last_run_at": "",
            "last_error": "",
        }

    def _email_lock(self, email: str) -> threading.Lock:
        key = str(email or "").strip().casefold()
        with self._lock:
            lk = self._email_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._email_locks[key] = lk
            return lk

    def log(self, message: str, level: str = "INFO", *, notify: bool = True) -> None:
        text = str(message or "").strip()
        if not text:
            return
        lvl = str(level or "INFO").strip().upper()
        with self._lock:
            if self._logs and self._logs[-1]["message"] == text and self._logs[-1]["level"] == lvl:
                return
            self._logs.append({"ts": utc_now(), "level": lvl, "message": text})
        if notify:
            self.db.notify_change()

    def clear_logs(self) -> None:
        with self._lock:
            self._logs.clear()
        self.db.notify_change()

    def status(self) -> dict[str, Any]:
        with self._lock:
            out = dict(self._state)
            out["logs"] = list(self._logs)
            return out

    def stop(self) -> None:
        self._stop_event.set()
        self.log("已收到停止指令，正在中止当前任务...", level="WARNING")

    def _set_state(self, **kw: Any) -> None:
        msg_to_log = ""
        lvl = "INFO"
        with self._lock:
            self._state.update(kw)
            if kw.get("last_error"):
                msg_to_log = str(kw["last_error"])
                lvl = "ERROR"
            elif kw.get("message"):
                msg_to_log = str(kw["message"])
                lvl = "INFO"
        if msg_to_log:
            self.log(msg_to_log, level=lvl, notify=False)
        self.db.notify_change()

    def _pick_proxy(self, bad_proxies: set[str] | None = None) -> str:
        pool = self.settings.proxy_pool()
        if not pool:
            return ""
        return self.proxy_router.pick(pool, exclude=bad_proxies or ()) or pool[0]

    def _run_with_proxy_retry(
        self,
        fn: Callable[[str], Any],
        *,
        retry_limit: int | None = None,
    ) -> Any:
        limit = (
            self.settings.get_int("RETRY_LIMIT", 2, minimum=0, maximum=5)
            if retry_limit is None
            else max(0, int(retry_limit))
        )
        res, _ = run_with_proxy_retry(
            fn,
            proxy_pool=self.settings.proxy_pool(),
            router=self.proxy_router,
            retry_limit=limit,
            stop_event=self._stop_event,
        )
        return res

    def _sms_config(self) -> SmsReceiverConfig:
        return SmsReceiverConfig(
            api_base=self.settings.get("SMS_API_BASE", "http://127.0.0.1:5015"),
            auth_code=self.settings.get("SMS_AUTH_CODE", ""),
            timeout=float(self.settings.get_int("SMS_TIMEOUT", 180, minimum=20, maximum=900)),
        )

    def _resolve_credentials(self, email: str) -> tuple[str, str, str]:
        """Return (account_row_id, password, totp_secret) checking child_accounts then config.json Mothers."""
        em = str(email or "").strip().casefold()
        acc = self.db.get_account_by_email(em, include_secrets=True, include_logs=False)
        if acc and acc.get("password") and acc.get("totp_secret"):
            return str(acc["id"]), str(acc["password"]), str(acc["totp_secret"])
        accounts_cfg = team_config.load_all().get("accounts") or {}
        for prof in accounts_cfg.values():
            if not isinstance(prof, dict):
                continue
            if str(prof.get("email") or "").strip().casefold() == em:
                pwd = str(prof.get("password") or "")
                totp = str(prof.get("totp") or "")
                if pwd and totp:
                    return str(acc["id"]) if acc else account_id_for_email(em), pwd, totp
        return (str(acc["id"]) if acc else account_id_for_email(em)), str((acc or {}).get("password") or ""), str((acc or {}).get("totp_secret") or "")

    def _resolve_bearer_token(self, email: str, workspace_id: str = "") -> str:
        """Look up an existing Bearer token for (email, workspace) from config.json when OAuth isn't fetched yet."""
        em = str(email or "").strip().casefold()
        wid = str(workspace_id or "").strip()
        accounts_cfg = team_config.load_all().get("accounts") or {}
        fallback = ""
        for prof in accounts_cfg.values():
            if not isinstance(prof, dict):
                continue
            if str(prof.get("email") or "").strip().casefold() != em:
                continue
            auth = str(prof.get("authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                auth = auth[7:].strip()
            if not auth:
                continue
            if wid and str(prof.get("account_id") or "").strip() == wid:
                return auth
            fallback = fallback or auth
        return fallback

    def _apply_quota_to_records(self, email: str, workspace_id: str, q: Mapping[str, Any], *, plan_fallback: str = "team") -> None:
        prim = q.get("primary") or {}
        sec = q.get("secondary") or {}
        p5 = prim.get("remaining_percent")
        p7 = sec.get("remaining_percent")
        allowed = 1 if q.get("allowed", True) else 0
        checked_at = str(q.get("checked_at") or utc_now())
        plan = str(q.get("plan_type") or plan_fallback or "team").strip().lower()
        aid_row, _, _ = self._resolve_credentials(email)
        self.db.upsert_seat_credential(
            email,
            workspace_id,
            account_id=aid_row,
            plan_type=plan,
            quota_5h_pct=int(p5) if p5 is not None else None,
            quota_5h_reset=prim.get("reset_at"),
            quota_7d_pct=int(p7) if p7 is not None else None,
            quota_7d_reset=sec.get("reset_at"),
            quota_allowed=allowed,
            quota_checked_at=checked_at,
            quota_ok=1,
            seat_status="active",
            last_error="",
        )
        acc = self.db.get_account_by_email(email, include_secrets=False, include_logs=False)
        if acc and (not int(acc.get("quota_ok") or 0) or str(acc.get("team_account_id") or "") == workspace_id):
            self.db.update_fields(
                acc["id"],
                plan_type=plan,
                quota_5h_pct=int(p5) if p5 is not None else None,
                quota_5h_reset=prim.get("reset_at"),
                quota_7d_pct=int(p7) if p7 is not None else None,
                quota_7d_reset=sec.get("reset_at"),
                quota_allowed=allowed,
                quota_checked_at=checked_at,
                quota_ok=1,
            )

    def _fetch_workspace_oauth(
        self,
        *,
        email: str,
        password: str,
        totp: str,
        workspace_id: str,
        account_row_id: str = "",
    ) -> CodexOAuthResult:
        def _try_oauth(proxy: str) -> CodexOAuthResult:
            try:
                return self._oauth_fetcher(
                    email=email,
                    password=password,
                    totp_secret=totp,
                    proxy=proxy,
                    target_workspace_id=workspace_id,
                    cancel_event=self._stop_event,
                )
            except ProtocolError as exc:
                if exc.code == "phone_required" and self.settings.get("SMS_MODE", "auto_on_phone").strip().lower() != "protocol_only":
                    if account_row_id:
                        self.db.update_fields(account_row_id, phone_required=1)
                    sms_attempts = max(1, self.settings.get_int("RETRY_LIMIT", 2, minimum=0, maximum=5) + 1)
                    outcome = None
                    last_sms_exc: Exception | None = None
                    for sms_idx in range(sms_attempts):
                        if self._stop_event.is_set():
                            raise ProtocolError("任务已手动停止", code="cancelled", retryable=False)
                        client = self._sms_client_factory(self._sms_config())
                        try:
                            outcome = client.verify_account_and_fetch_oauth(
                                email=email,
                                password=password,
                                totp_secret=totp,
                                force=True,
                                cancel_event=self._stop_event,
                            )
                            break
                        except ProtocolError as sms_exc:
                            last_sms_exc = sms_exc
                            if not sms_exc.retryable or sms_idx + 1 >= sms_attempts:
                                raise ProtocolError(
                                    str(sms_exc),
                                    code=sms_exc.code,
                                    status=sms_exc.status,
                                    retryable=False,
                                ) from sms_exc
                            time.sleep(min(5.0, 2.0 * (sms_idx + 1)))
                        finally:
                            try:
                                client.close()
                            except Exception:
                                pass
                    if outcome is None:
                        raise last_sms_exc or ProtocolError("接码失败", code="sms_failed")
                    if account_row_id:
                        self.db.update_fields(
                            account_row_id,
                            sms_ok=1,
                            phone_required=0,
                            phone_number=outcome.phone_number or "",
                            sms_account_id=outcome.sms_account_id or "",
                        )
                    if str(outcome.oauth.account_id or "") == workspace_id or not workspace_id:
                        return outcome.oauth
                    # SMS unblocked the phone gate; now capture target Workspace OAuth cleanly
                    return self._oauth_fetcher(
                        email=email,
                        password=password,
                        totp_secret=totp,
                        proxy=proxy or self._pick_proxy(),
                        target_workspace_id=workspace_id,
                        cancel_event=self._stop_event,
                    )
                raise

        return self._run_with_proxy_retry(_try_oauth)

    def sync_workspace_members_to_matrix(self) -> int:
        """Ensure every synced Workspace member (including Mothers) has an entry in seat_credentials."""
        mothers = list_configured_mothers(self.settings)
        snaps = {s["profile"]: s for s in self.db.list_mother_snapshots()}
        merged = [{**snaps.get(m["profile"], {}), **m} for m in mothers]
        workspaces, _ = build_workspaces_summary(merged, self.db.list_workspaces_meta())

        existing_map = {
            (r["email"].casefold(), r["workspace_id"]): r
            for r in self.db.list_seat_credentials(limit=5000, include_secrets=False)
        }
        changed = False
        added = 0
        for ws in workspaces:
            wid = str(ws.get("account_id") or "").strip()
            if not wid:
                continue
            for mem in ws.get("members") or []:
                em = str(mem.get("email") or "").strip().casefold()
                if not em:
                    continue
                is_deact = str(mem.get("status") or "").lower() == "deactivated"
                mem_uid = str(mem.get("user_id") or mem.get("id") or "")
                mem_role = str(mem.get("role") or "")
                cur = existing_map.get((em, wid))
                if cur is None:
                    self.db.upsert_seat_credential(
                        em,
                        wid,
                        team_user_id=mem_uid,
                        team_role=mem_role,
                        plan_type=str(ws.get("plan_type") or "team"),
                        seat_status="abnormal" if is_deact else "active",
                        notify=False,
                    )
                    added += 1
                    changed = True
                elif is_deact and cur.get("seat_status") != "kicked":
                    self.db.upsert_seat_credential(
                        em,
                        wid,
                        seat_status="abnormal",
                        last_error="Team 成员状态为 deactivated",
                        notify=False,
                    )
                    changed = True
                elif (mem_role and cur.get("team_role") != mem_role) or (mem_uid and cur.get("team_user_id") != mem_uid):
                    self.db.upsert_seat_credential(
                        em,
                        wid,
                        team_user_id=mem_uid or str(cur.get("team_user_id") or ""),
                        team_role=mem_role or str(cur.get("team_role") or ""),
                        notify=False,
                    )
                    changed = True
                acc_row = self.db.get_account_by_email(em, include_secrets=False, include_logs=False)
                if acc_row and str(acc_row.get("team_account_id") or "").strip() == wid and mem_role:
                    new_owner = 1 if mem_role == "account-owner" else 0
                    if str(acc_row.get("team_role") or "") != mem_role or int(acc_row.get("owner_ok") or 0) != new_owner:
                        self.db.update_fields(
                            acc_row["id"],
                            team_role=mem_role,
                            team_status="owner" if new_owner else str(acc_row.get("team_status") or "joined"),
                            owner_ok=new_owner,
                        )
                        changed = True
        if changed:
            self.db.notify_change()
        return added

    def discover_and_group_accounts(
        self,
        account_ids: list[str] | None = None,
        *,
        rebind_2fa: bool | None = None,
        concurrency: int = 3,
    ) -> dict[str, Any]:
        """Log in (default without rotating 2FA) and auto-discover & group Team Workspaces."""
        do_rebind = self.settings.get_bool("AUTO_REBIND_2FA", False) if rebind_2fa is None else bool(rebind_2fa)
        rows = (
            self.db.list_accounts_by_ids(account_ids, include_secrets=True)
            if account_ids
            else self.db.list_accounts(filter_mode="all", limit=1000, include_secrets=True, include_logs=False)
        )
        targets = [
            r
            for r in rows
            if r.get("password")
            and r.get("totp_secret")
            and str(r.get("status") or "") != "running"
            and str(r.get("account_health") or "healthy") == "healthy"
            and (
                (not int(r.get("rebind_ok") or 0) or not int(r.get("login_ok") or 0) or str(r.get("discovered_workspaces") or "[]") == "[]")
                if do_rebind
                else (not int(r.get("login_ok") or 0) and not int(r.get("rebind_ok") or 0))
            )
        ]
        if not targets:
            return {"processed": 0, "logged_in": 0, "rebound": 0, "workspaces_found": 0, "errors": []}

        logged_in = 0
        rebound = 0
        ws_found = 0
        errors: list[str] = []
        lock = threading.Lock()

        def _work(acc: dict[str, Any]) -> None:
            nonlocal logged_in, rebound, ws_found
            if self._stop_event.is_set():
                return
            aid = acc["id"]
            email = acc["email"]
            pwd = acc["password"]
            totp = acc["totp_secret"]
            try:
                web_tok = str(acc.get("web_access_token") or "").strip()
                sess_tok = ""
                if do_rebind and not int(acc.get("rebind_ok") or 0):
                    out = self._run_with_proxy_retry(
                        lambda px: self._rebind_fn(
                            email=email,
                            password=pwd,
                            totp_secret=totp,
                            proxy=px,
                            proxy_router=self.proxy_router,
                            on_enrolled=lambda ns: self.db.update_fields(aid, pending_totp_secret=ns),
                            on_activated=lambda ns: self.db.update_fields(
                                aid, old_totp_secret=totp, totp_secret=ns, pending_totp_secret="", rebind_ok=1
                            ),
                            stage_cb=lambda st: self.db.update_fields(aid, stage=st),
                            log=lambda m: self.db.append_log(aid, m, stage="换绑2FA", proxy=px),
                        )
                    )
                    new_totp = getattr(out, "new_totp_secret", totp) or totp
                    web_tok = str(getattr(out, "access_token", "") or web_tok).strip()
                    sess_tok = str(getattr(out, "session_token", "") or "").strip()
                    self.db.update_fields(
                        aid,
                        old_totp_secret=totp,
                        totp_secret=new_totp,
                        pending_totp_secret="",
                        rebind_ok=1,
                        login_ok=1,
                        **({"web_access_token": web_tok} if web_tok else {}),
                    )
                    disc = list(getattr(out, "discovered_workspaces", None) or [])
                    with lock:
                        rebound += 1
                        logged_in += 1
                elif not int(acc.get("login_ok") or 0) or not web_tok:
                    lout = self._run_with_proxy_retry(
                        lambda px: self._login_discover_fn(
                            email=email,
                            password=pwd,
                            totp_secret=totp,
                            proxy=px,
                            stage_cb=lambda st: self.db.update_fields(aid, stage=st),
                            log=lambda m: self.db.append_log(aid, m, stage="登录查席位", proxy=px),
                        )
                    )
                    web_tok = str(lout.get("access_token") or "").strip()
                    sess_tok = str(lout.get("session_token") or "").strip()
                    disc = list(lout.get("discovered_workspaces") or [])
                    self.db.update_fields(
                        aid,
                        login_ok=1,
                        **({"web_access_token": web_tok} if web_tok else {}),
                    )
                    with lock:
                        logged_in += 1
                else:
                    disc = self._run_with_proxy_retry(lambda px: self._discover_fn(web_tok, proxy=px))

                if disc:
                    fresh = self.db.get_account(aid, include_secrets=True) or acc
                    wids = auto_group_discovered_workspaces(
                        fresh,
                        disc,
                        self.settings,
                        self.db,
                        register_mother=True,
                        access_token=web_tok,
                        session_token=sess_tok,
                    )
                    with lock:
                        ws_found += len(wids)
                else:
                    self.db.update_fields(aid, discovered_workspaces=json.dumps([]))
                self.db.update_fields(
                    aid,
                    status="success",
                    stage="有席位待拉满" if disc else "无自有席位",
                    message=f"登录成功，发现 {len(disc)} 个工作空间" if disc else "登录成功，无自有席位，可互相入坑",
                )
            except Exception as exc:
                abnormal, dead = _is_fatal_account_error(exc)
                self.db.update_fields(
                    aid,
                    status="failed",
                    stage="失败",
                    message=str(exc)[:300],
                    error_code=str(getattr(exc, "code", "") or type(exc).__name__),
                    account_health="abnormal" if (dead or abnormal) else "healthy",
                )
                with lock:
                    errors.append(f"{email}: {exc}")

        with ThreadPoolExecutor(max_workers=max(1, min(concurrency, len(targets)))) as pool:
            list(pool.map(_work, targets))

        # Sync any newly discovered Mother Workspaces once per Workspace
        try:
            mothers = list_configured_mothers(self.settings)
            seen_ws: set[str] = set()
            for m in mothers:
                wid = str(m.get("account_id") or "").strip()
                if not wid or wid in seen_ws or not m.get("enabled", True):
                    continue
                seen_ws.add(wid)
                snap = next((s for s in self.db.list_mother_snapshots() if s["profile"] == m["profile"]), None)
                if not snap or not snap.get("synced_at"):
                    try:
                        from .team_bridge import refresh_or_login_mother

                        refresh_or_login_mother(m["profile"], self.settings, self.db, router=self.proxy_router)
                    except Exception:
                        pass
        except Exception:
            pass

        self.sync_workspace_members_to_matrix()
        self.promote_existing_non_owners()
        return {"processed": len(targets), "logged_in": logged_in, "rebound": rebound, "workspaces_found": ws_found, "errors": errors[:20]}

    def promote_existing_non_owners(self, target_workspaces: list[str] | None = None) -> int:
        """Promote any non-owner Workspace members (`standard-user` / `member`) to `account-owner`."""
        mothers = list_configured_mothers(self.settings)
        snaps = {s["profile"]: s for s in self.db.list_mother_snapshots()}
        merged = [{**snaps.get(m["profile"], {}), **m} for m in mothers]
        workspaces, _ = build_workspaces_summary(merged, self.db.list_workspaces_meta())
        ws_filter = set(target_workspaces) if target_workspaces else None
        promoted_total = 0
        for ws in workspaces:
            wid = str(ws.get("account_id") or "").strip()
            if not wid or (ws_filter is not None and wid not in ws_filter):
                continue
            if int(ws.get("enabled_count") or 0) <= 0:
                continue
            non_owners = [m for m in (ws.get("members") or []) if str(m.get("role") or "") != "account-owner"]
            if not non_owners:
                continue
            try:
                cands = pick_mother_candidates(self.settings, self.db, preferred=f"ws:{wid}")
            except Exception:
                cands = [str(ws.get("primary_profile") or "")] if ws.get("primary_profile") else []
            for prof in cands:
                try:
                    res = self._promote_all_fn(prof, self.settings, router=self.proxy_router)
                    promoted_total += int(res.get("promoted") or 0)
                    try:
                        self._sync_mother_fn(prof, self.settings, self.db, router=self.proxy_router)
                    except Exception:
                        pass
                    break
                except Exception:
                    continue
        if promoted_total:
            self.sync_workspace_members_to_matrix()
        return promoted_total

    def fill_workspace_seats(
        self,
        target_workspaces: list[str] | None = None,
        *,
        account_ids: list[str] | None = None,
        allow_cross_join: bool = True,
        concurrency: int = 3,
    ) -> dict[str, Any]:
        """Automatically invite & promote healthy pool accounts into every empty seat across Workspaces."""
        self.owner_pool.reconcile_entries()
        mothers_init = list_configured_mothers(self.settings)
        ws_filter_init = set(target_workspaces) if target_workspaces else None
        synced_wids: set[str] = set()
        sync_profiles: list[str] = []
        for m in mothers_init:
            if not m.get("enabled", True):
                continue
            wid_m = str(m.get("account_id") or "").strip()
            if not wid_m or wid_m in synced_wids:
                continue
            if ws_filter_init is not None and wid_m not in ws_filter_init:
                continue
            synced_wids.add(wid_m)
            sync_profiles.append(str(m["profile"]))
        if sync_profiles:
            def _sync_one_init(prof_name: str) -> None:
                if self._stop_event.is_set():
                    return
                try:
                    self._sync_mother_fn(prof_name, self.settings, self.db, router=self.proxy_router)
                except Exception:
                    pass

            with ThreadPoolExecutor(max_workers=max(1, min(6, len(sync_profiles)))) as sp:
                list(sp.map(_sync_one_init, sync_profiles))
        self.promote_existing_non_owners(target_workspaces)
        self.sync_workspace_members_to_matrix()
        mothers = list_configured_mothers(self.settings)
        snaps = {s["profile"]: s for s in self.db.list_mother_snapshots()}
        merged = [{**snaps.get(m["profile"], {}), **m} for m in mothers]
        workspaces, _ = build_workspaces_summary(merged, self.db.list_workspaces_meta())

        selected_id_set = {str(x).strip() for x in (account_ids or []) if str(x).strip()}

        # Gather all healthy candidate accounts (or strictly selected accounts when account_ids is given)
        candidates_map: dict[str, dict[str, Any]] = {}
        for r in self.db.list_accounts(filter_mode="all", limit=2000, include_secrets=True, include_logs=False):
            if selected_id_set and str(r.get("id") or "") not in selected_id_set:
                continue
            if r.get("password") and r.get("totp_secret") and str(r.get("account_health") or "healthy") == "healthy":
                candidates_map[r["email"].casefold()] = {
                    "id": r["id"],
                    "email": r["email"].casefold(),
                    "password": r["password"],
                    "totp_secret": r["totp_secret"],
                    "web_access_token": r.get("web_access_token") or "",
                    "access_token": r.get("access_token") or "",
                    "refresh_token": r.get("refresh_token") or "",
                    "sms_ok": int(r.get("sms_ok") or 0),
                    "is_protected": int(r.get("is_protected") or 0),
                }
        if not selected_id_set:
            for prof in (team_config.load_all().get("accounts") or {}).values():
                if not isinstance(prof, dict):
                    continue
                em = str(prof.get("email") or "").strip().casefold()
                if em and em not in candidates_map and prof.get("password") and prof.get("totp"):
                    candidates_map[em] = {
                        "id": account_id_for_email(em),
                        "email": em,
                        "password": str(prof["password"]),
                        "totp_secret": str(prof["totp"]),
                        "access_token": "",
                        "refresh_token": "",
                    }

        active_creds = self.db.list_seat_credentials(limit=5000, include_secrets=False)
        membership_count: dict[str, int] = {em: 0 for em in candidates_map}
        ws_members: dict[str, set[str]] = {}
        for c in active_creds:
            if c.get("seat_status") in {"active", "pending_oauth"}:
                em = c["email"].casefold()
                membership_count[em] = membership_count.get(em, 0) + 1
                ws_members.setdefault(c["workspace_id"], set()).add(em)

        tasks: list[tuple[dict[str, Any], str, str]] = []
        ws_filter = set(target_workspaces) if target_workspaces else None
        for ws in workspaces:
            wid = str(ws.get("account_id") or "").strip()
            if not wid or (ws_filter is not None and wid not in ws_filter):
                continue
            if int(ws.get("enabled_count") or 0) <= 0:
                continue
            ent = int(ws.get("seats_entitled") or 0)
            used = max(int(ws.get("seats_used") or 0), len(ws_members.get(wid, set())))
            pend = int(ws.get("pending_invites") or 0)
            free = max(0, ent - used - pend) if ent > 0 else 0
            if free <= 0:
                continue

            already_in_ws = set(ws_members.get(wid, set()))
            for mem in ws.get("members") or []:
                if mem.get("email"):
                    already_in_ws.add(str(mem["email"]).casefold())
            for inv in ws.get("invites") or []:
                if inv.get("email"):
                    already_in_ws.add(str(inv["email"]).casefold())

            max_ws_per_acc = self.settings.get_int("MAX_WORKSPACES_PER_ACCOUNT", 0, minimum=0, maximum=50)
            pool_cands = [
                cand
                for em, cand in candidates_map.items()
                if em not in already_in_ws
                and (
                    (allow_cross_join and (max_ws_per_acc <= 0 or membership_count.get(em, 0) < max_ws_per_acc))
                    or membership_count.get(em, 0) == 0
                )
            ]
            pool_cands.sort(
                key=lambda c: (
                    0 if c.get("sms_ok") else 1,
                    membership_count.get(c["email"], 0),
                    c["email"],
                )
            )
            for cand in pool_cands[:free]:
                tasks.append((cand, wid, str(ws.get("primary_profile") or "")))
                membership_count[cand["email"]] = membership_count.get(cand["email"], 0) + 1
                already_in_ws.add(cand["email"])

        if not tasks:
            self.log("检查空余席位完成：暂无需要补位的空席或可用健康候选号")
            return {"joined": 0, "attempted": 0, "errors": []}

        self.log(f"开始拉满空位：计划补位 {len(tasks)} 个席位（并发 {concurrency}）...")
        joined = 0
        errors: list[str] = []
        touched_mothers: set[str] = set()
        lock = threading.Lock()

        def _join_task(item: tuple[dict[str, Any], str, str]) -> None:
            nonlocal joined
            if self._stop_event.is_set():
                return
            cand, wid, fallback_prof = item
            try:
                cands_prof = pick_mother_candidates(self.settings, self.db, preferred=f"ws:{wid}")
            except Exception:
                cands_prof = [fallback_prof] if fallback_prof else []
            if not cands_prof:
                self.log(f"拉入失败 {cand['email']} → {wid[:8]}：无可用 Owner 入口", level="WARNING")
                with lock:
                    errors.append(f"{cand['email']} -> {wid[:8]}: 无可用母号")
                return

            last_err: Exception | None = None
            for prof in cands_prof:
                try:
                    self.log(f"正在邀请并升 Owner：{cand['email']} → 空间 {wid[:8]}（入口 {prof}）")
                    res = self._join_owner_fn(
                        child=cand,
                        mother_profile=prof,
                        settings=self.settings,
                        router=self.proxy_router,
                        proxy=self._pick_proxy(),
                    )
                    self.db.upsert_seat_credential(
                        cand["email"],
                        wid,
                        account_id=cand["id"],
                        invited_by=str(res.get("team_profile") or prof),
                        team_user_id=str(res.get("team_user_id") or ""),
                        team_role=str(res.get("team_role") or "account-owner"),
                        seat_status="active",
                        last_error="",
                    )
                    with lock:
                        joined += 1
                        touched_mothers.add(str(res.get("team_profile") or prof))
                    self.log(f"✅ 已拉入并升 Owner：{cand['email']} → 空间 {wid[:8]}")
                    return
                except Exception as exc:
                    last_err = exc
                    _, dead = _is_fatal_account_error(exc)
                    if dead:
                        self.db.update_fields(cand["id"], account_health="abnormal")
                        break
            if last_err:
                self.log(f"❌ 拉入失败 {cand['email']} → 空间 {wid[:8]}：{str(last_err)[:140]}", level="WARNING")
            if last_err is not None:
                with lock:
                    errors.append(f"{cand['email']} -> {wid[:8]}: {last_err}")

        with ThreadPoolExecutor(max_workers=max(1, min(concurrency, len(tasks)))) as pool:
            list(pool.map(_join_task, tasks))

        for prof in touched_mothers:
            try:
                self._sync_mother_fn(prof, self.settings, self.db, router=self.proxy_router)
            except Exception:
                pass
        return {"joined": joined, "attempted": len(tasks), "errors": errors[:20]}

    def harvest_matrix_credentials(
        self,
        *,
        workspace_id: str = "",
        cred_ids: list[str] | None = None,
        refresh_all: bool = False,
        check_quota: bool = True,
        concurrency: int = 3,
    ) -> dict[str, Any]:
        """Fetch Workspace-scoped Codex OAuth tokens + wham/usage quota for every active (email, workspace_id)."""
        self.sync_workspace_members_to_matrix()
        if cred_ids:
            rows = self.db.list_seat_credentials_by_ids(cred_ids, include_secrets=True)
        else:
            rows = self.db.list_seat_credentials(workspace_id=workspace_id, limit=2000, include_secrets=True)

        targets = [
            r
            for r in rows
            if r.get("seat_status") != "kicked"
            and str(r.get("plan_type") or "").strip().lower() != "free"
            and (
                refresh_all
                or not (r.get("access_token") and r.get("refresh_token"))
                or (check_quota and not int(r.get("quota_ok") or 0))
            )
        ]
        if not targets:
            self.log("取全空间凭证：所有付费席位均已有 OAuth 凭证与额度，无需重复获取")
            return {"harvested": 0, "abnormal": 0, "attempted": 0, "errors": []}

        self.log(f"开始收割 {len(targets)} 个席位的 Codex OAuth 凭证与额度（并发 {concurrency}）...")
        harvested = 0
        abnormal_cnt = 0
        errors: list[str] = []
        lock = threading.Lock()

        def _harvest_one(row: dict[str, Any]) -> None:
            nonlocal harvested, abnormal_cnt
            if self._stop_event.is_set():
                return
            email = row["email"]
            wid = row["workspace_id"]
            aid_row, pwd, totp = self._resolve_credentials(email)
            tok = str(row.get("access_token") or "")
            rt = str(row.get("refresh_token") or "")
            plan = str(row.get("plan_type") or "team")

            try:
                if refresh_all or not (tok and rt):
                    if not pwd or not totp:
                        raise ProtocolError("缺少账密/2FA，无法拉取该空间 Codex 凭证", code="missing_material", retryable=False)
                    self.log(f"⏳ 开始获取 Codex OAuth：{email} ({wid[:8]})...")
                    oauth = self._fetch_workspace_oauth(
                        email=email, password=pwd, totp=totp, workspace_id=wid, account_row_id=aid_row
                    )
                    tok = oauth.access_token
                    rt = oauth.refresh_token
                    plan = oauth.plan_type or plan
                    self.db.upsert_seat_credential(
                        email,
                        wid,
                        account_id=aid_row,
                        access_token=tok,
                        refresh_token=rt,
                        id_token=oauth.id_token or "",
                        plan_type=plan,
                        expires_at=oauth.expires_at or "",
                        last_refresh=oauth.last_refresh or utc_now(),
                        seat_status="active",
                        last_error="",
                    )
                    self.log(f"✅ 获取 OAuth 成功：{email} ({wid[:8]}) plan={plan}")

                if check_quota and tok:
                    proxy = self._pick_proxy()
                    try:
                        q = self._quota_fn(access_token=tok, chatgpt_account_id=wid, proxy=proxy)
                    except ProtocolError as exc:
                        if exc.status == 401 and rt:
                            ref = self._token_refresher(refresh_token=rt, fallback_email=email, proxy=proxy)
                            tok = ref.access_token
                            rt = ref.refresh_token
                            self.db.upsert_seat_credential(
                                email,
                                wid,
                                account_id=aid_row,
                                access_token=tok,
                                refresh_token=rt,
                                id_token=ref.id_token or "",
                                expires_at=ref.expires_at or "",
                                last_refresh=ref.last_refresh or utc_now(),
                            )
                            q = self._quota_fn(access_token=tok, chatgpt_account_id=wid, proxy=proxy)
                        else:
                            raise
                    self._apply_quota_to_records(email, wid, q, plan_fallback=plan)
                    p5 = (q.get("primary") or {}).get("remaining_percent")
                    p7 = (q.get("secondary") or {}).get("remaining_percent")
                    self.log(f"📊 测额完成：{email} ({wid[:8]}) 5h={p5}% · 7d={p7}%")
                with lock:
                    harvested += 1
            except Exception as exc:
                self.log(f"⚠️ 获取凭证失败 {email} ({wid[:8]})：{str(exc)[:140]}", level="WARNING")
                is_abn, is_dead = _is_fatal_account_error(exc)
                if is_abn:
                    self.db.upsert_seat_credential(
                        email, wid, account_id=aid_row, seat_status="abnormal", last_error=str(exc)[:260]
                    )
                    if is_dead:
                        acc_row = self.db.get_account(aid_row, include_secrets=False, include_logs=False)
                        if acc_row:
                            err_code = str(getattr(exc, "code", "") or "").strip().lower()
                            new_health = (
                                "oauth_blocked"
                                if err_code == "email_otp_required"
                                and (int(acc_row.get("login_ok") or 0) == 1 or bool(acc_row.get("team_account_id")))
                                else "abnormal"
                            )
                            self.db.update_fields(aid_row, account_health=new_health, error_code=err_code or "error")
                    with lock:
                        abnormal_cnt += 1
                else:
                    self.db.upsert_seat_credential(email, wid, account_id=aid_row, last_error=str(exc)[:260])
                with lock:
                    errors.append(f"{email} ({wid[:8]}): {exc}")

        dead_or_blocked_emails: set[str] = set()

        def _harvest_email_group(group_rows: list[dict[str, Any]]) -> None:
            for row in group_rows:
                if self._stop_event.is_set():
                    break
                em_low = str(row["email"]).strip().casefold()
                with lock:
                    skip_dead = em_low in dead_or_blocked_emails
                if skip_dead:
                    continue
                with self._email_lock(em_low):
                    _harvest_one(row)
                    # Check if _harvest_one marked this account dead/oauth_blocked
                    acc_chk = self.db.get_account_by_email(em_low, include_secrets=False, include_logs=False)
                    if acc_chk and str(acc_chk.get("account_health") or "healthy").lower() != "healthy":
                        with lock:
                            dead_or_blocked_emails.add(em_low)

        by_email: dict[str, list[dict[str, Any]]] = {}
        for r in targets:
            by_email.setdefault(str(r["email"]).strip().casefold(), []).append(r)

        with ThreadPoolExecutor(max_workers=max(1, min(concurrency, len(by_email)))) as pool:
            list(pool.map(_harvest_email_group, by_email.values()))

        return {"harvested": harvested, "abnormal": abnormal_cnt, "attempted": len(targets), "errors": errors[:20]}

    def _probe_single_seat_quota(self, r: Mapping[str, Any], *, fetch_if_missing: bool = False) -> dict[str, Any] | None:
        em = str(r["email"])
        wid = str(r["workspace_id"])
        tok = str(r.get("access_token") or "")
        rt = str(r.get("refresh_token") or "")
        proxy = self._pick_proxy()
        q = None
        if tok:
            try:
                q = self._quota_fn(access_token=tok, chatgpt_account_id=wid, proxy=proxy)
            except ProtocolError as exc:
                if exc.status == 401 and rt:
                    try:
                        ref = self._token_refresher(refresh_token=rt, fallback_email=em, proxy=proxy)
                        tok = ref.access_token
                        self.db.upsert_seat_credential(
                            em, wid, access_token=tok, refresh_token=ref.refresh_token, id_token=ref.id_token or "", last_refresh=utc_now()
                        )
                        q = self._quota_fn(access_token=tok, chatgpt_account_id=wid, proxy=proxy)
                    except ProtocolError as ref_exc:
                        if fetch_if_missing and (ref_exc.status == 401 or "invalid_grant" in str(ref_exc).lower() or "reused" in str(ref_exc).lower()):
                            aid_row, pwd, totp = self._resolve_credentials(em)
                            if pwd and totp:
                                oauth = self._fetch_workspace_oauth(email=em, password=pwd, totp=totp, workspace_id=wid, account_row_id=aid_row)
                                self.db.upsert_seat_credential(
                                    em,
                                    wid,
                                    account_id=aid_row,
                                    access_token=oauth.access_token,
                                    refresh_token=oauth.refresh_token,
                                    id_token=oauth.id_token or "",
                                    plan_type=oauth.plan_type or "team",
                                    expires_at=oauth.expires_at or "",
                                    last_refresh=oauth.last_refresh or utc_now(),
                                )
                                q = self._quota_fn(access_token=oauth.access_token, chatgpt_account_id=wid, proxy=proxy)
                            else:
                                raise
                        else:
                            raise
                else:
                    raise
        elif rt:
            ref = self._token_refresher(refresh_token=rt, fallback_email=em, proxy=proxy)
            self.db.upsert_seat_credential(
                em, wid, access_token=ref.access_token, refresh_token=ref.refresh_token, id_token=ref.id_token or "", last_refresh=utc_now()
            )
            q = self._quota_fn(access_token=ref.access_token, chatgpt_account_id=wid, proxy=proxy)
        else:
            bearer = self._resolve_bearer_token(em, wid)
            if bearer:
                q = self._quota_fn(access_token=bearer, chatgpt_account_id=wid, proxy=proxy)
            elif fetch_if_missing:
                aid_row, pwd, totp = self._resolve_credentials(em)
                if not pwd or not totp:
                    raise ProtocolError("缺少 Token 与账密2FA，无法测额度", code="missing_material", retryable=False)
                oauth = self._fetch_workspace_oauth(email=em, password=pwd, totp=totp, workspace_id=wid, account_row_id=aid_row)
                self.db.upsert_seat_credential(
                    em,
                    wid,
                    account_id=aid_row,
                    access_token=oauth.access_token,
                    refresh_token=oauth.refresh_token,
                    id_token=oauth.id_token or "",
                    plan_type=oauth.plan_type or "team",
                    expires_at=oauth.expires_at or "",
                    last_refresh=oauth.last_refresh or utc_now(),
                )
                q = self._quota_fn(access_token=oauth.access_token, chatgpt_account_id=wid, proxy=proxy)
        if q is not None:
            self._apply_quota_to_records(em, wid, q, plan_fallback=str(r.get("plan_type") or "team"))
        return q

    def probe_matrix_quotas(
        self,
        *,
        workspace_id: str = "",
        cred_ids: list[str] | None = None,
        concurrency: int = 5,
    ) -> dict[str, Any]:
        """Refresh live 5h/7d Codex quota for every active (account, workspace_id) entry without kicking."""
        self.sync_workspace_members_to_matrix()
        rows = (
            self.db.list_seat_credentials_by_ids(cred_ids, include_secrets=True)
            if cred_ids
            else self.db.list_seat_credentials(workspace_id=workspace_id, limit=2000, include_secrets=True)
        )
        targets = [r for r in rows if r.get("seat_status") != "kicked"]
        if not targets:
            return {"checked": 0, "abnormal": 0, "attempted": 0, "errors": []}

        checked = 0
        abnormal_cnt = 0
        errors: list[str] = []
        lock = threading.Lock()

        def _work(r: dict[str, Any]) -> None:
            nonlocal checked, abnormal_cnt
            if self._stop_event.is_set():
                return
            em = r["email"]
            wid = r["workspace_id"]
            try:
                q = self._probe_single_seat_quota(r, fetch_if_missing=True)
                if q is not None:
                    with lock:
                        checked += 1
                    p5 = (q.get("primary") or {}).get("remaining_percent")
                    p7 = (q.get("secondary") or {}).get("remaining_percent")
                    self.log(f"测额完成 {em} ({wid[:8]})：5h={p5}% · 7d={p7}%")
            except Exception as exc:
                is_abn, is_dead = _is_fatal_account_error(exc)
                if is_abn:
                    self.db.upsert_seat_credential(em, wid, seat_status="abnormal", last_error=str(exc)[:260])
                    if is_dead:
                        acc = self.db.get_account_by_email(em, include_secrets=False, include_logs=False)
                        if acc:
                            self.db.update_fields(
                                acc["id"],
                                account_health="abnormal",
                                status="failed",
                                error_code=str(getattr(exc, "code", "") or "account_deactivated"),
                                message=str(exc)[:260],
                            )
                    with lock:
                        abnormal_cnt += 1
                    self.log(f"检测到{'废号' if is_dead else '异常'} {em} ({wid[:8]})：{str(exc)[:140]}", level="WARNING")
                else:
                    self.db.upsert_seat_credential(em, wid, last_error=str(exc)[:260])
                    self.log(f"测额失败 {em} ({wid[:8]})：{str(exc)[:140]}", level="WARNING")
                with lock:
                    errors.append(f"{em} ({wid[:8]}): {exc}")

        with ThreadPoolExecutor(max_workers=max(1, min(concurrency, len(targets)))) as pool:
            list(pool.map(_work, targets))

        return {"checked": checked, "abnormal": abnormal_cnt, "attempted": len(targets), "errors": errors[:20]}

    def heal_and_replace_abnormal(
        self,
        *,
        workspace_id: str = "",
        kick_on_quota_exhausted: bool = False,
        backfill: bool = True,
        allow_cross_join: bool = True,
        concurrency: int = 3,
    ) -> dict[str, Any]:
        """Detect abnormal/exhausted seats, kick non-protected abnormal members, and backfill new accounts."""
        self.owner_pool.reconcile_entries()
        self.sync_workspace_members_to_matrix()
        rows = self.db.list_seat_credentials(workspace_id=workspace_id, limit=2000, include_secrets=True)
        active_or_abn = [r for r in rows if r.get("seat_status") != "kicked"]

        checked = 0
        probed_abnormal = 0
        confirmed_abnormal_keys: set[tuple[str, str]] = set()
        confirmed_dead_emails: set[str] = set()
        probe_lock = threading.Lock()
        # Re-probe ALL non-kicked rows (including previously marked abnormal) so stale 401/RT errors never cause false kicks
        to_probe = [r for r in active_or_abn if r.get("access_token") or r.get("refresh_token")]

        def _probe_one(r: dict[str, Any]) -> None:
            nonlocal checked, probed_abnormal
            if self._stop_event.is_set():
                return
            em = r["email"]
            wid = r["workspace_id"]
            em_low = em.casefold()
            with self._email_lock(em):
                if self._stop_event.is_set():
                    return
                # Short-circuit: if this email was already confirmed DEAD on another seat, skip redundant login!
                with probe_lock:
                    already_dead = em_low in confirmed_dead_emails
                if already_dead:
                    self.db.upsert_seat_credential(em, wid, seat_status="abnormal", last_error="账号已确认封号（联动标记）")
                    with probe_lock:
                        confirmed_abnormal_keys.add((em_low, wid))
                    return
                try:
                    q = self._probe_single_seat_quota(r, fetch_if_missing=True)
                    with probe_lock:
                        checked += 1
                    if q is not None:
                        prim = q.get("primary") or {}
                        sec = q.get("secondary") or {}
                        p5 = prim.get("remaining_percent")
                        p7 = sec.get("remaining_percent")
                        allowed = q.get("allowed", True)
                        if kick_on_quota_exhausted and ((allowed is False) or (p5 is not None and int(p5) <= 0) or (p7 is not None and int(p7) <= 0)):
                            self.db.upsert_seat_credential(em, wid, seat_status="abnormal", last_error="Codex 额度已耗尽")
                            with probe_lock:
                                probed_abnormal += 1
                                confirmed_abnormal_keys.add((em_low, wid))
                        elif r.get("seat_status") == "abnormal":
                            self.db.upsert_seat_credential(em, wid, seat_status="active", last_error="")
                            self.log(f"复核通过，已恢复正常 {em} ({wid[:8]})")
                except Exception as exc:
                    is_abn, is_dead = _is_fatal_account_error(exc)
                    if is_abn:
                        self.db.upsert_seat_credential(em, wid, seat_status="abnormal", last_error=str(exc)[:260])
                        if is_dead:
                            acc = self.db.get_account_by_email(em, include_secrets=False, include_logs=False)
                            if acc:
                                self.db.update_fields(
                                    acc["id"],
                                    account_health="abnormal",
                                    status="failed",
                                    error_code=str(getattr(exc, "code", "") or "account_deactivated"),
                                    message=str(exc)[:260],
                                )
                        with probe_lock:
                            probed_abnormal += 1
                            confirmed_abnormal_keys.add((em_low, wid))
                            if is_dead:
                                confirmed_dead_emails.add(em_low)
                        self.log(f"巡检确认{'废号' if is_dead else '异常'} {em} ({wid[:8]})：{str(exc)[:140]}", level="WARNING")
                    else:
                        self.log(f"巡检跳过非致命错误（不踢）{em} ({wid[:8]})：{str(exc)[:120]}", level="WARNING")

        if to_probe:
            with ThreadPoolExecutor(max_workers=max(1, min(concurrency, len(to_probe)))) as pool:
                list(pool.map(_probe_one, to_probe))

        self._sync_fatal_child_accounts_to_abnormal(workspace_id=workspace_id)
        abn_rows = [
            r
            for r in self.db.list_seat_credentials(workspace_id=workspace_id, status="abnormal", limit=2000, include_secrets=False)
            if (
                (str(r.get("email") or "").strip().casefold(), str(r.get("workspace_id") or "").strip()) in confirmed_abnormal_keys
                or str(r.get("email") or "").strip().casefold() in confirmed_dead_emails
            )
        ]
        kick_res = self._kick_seat_rows(abn_rows)

        fill_res = {"joined": 0}
        harv_res = {"harvested": 0}
        if backfill and not self._stop_event.is_set():
            fill_res = self.fill_workspace_seats(
                list(kick_res["affected_ws"]) if kick_res["affected_ws"] else ([workspace_id] if workspace_id else None),
                allow_cross_join=allow_cross_join,
                concurrency=concurrency,
            )
            harv_res = self.harvest_matrix_credentials(
                workspace_id=workspace_id,
                concurrency=concurrency,
            )

        return {
            "checked": checked,
            "probed_abnormal": probed_abnormal,
            "kicked": kick_res["kicked"],
            "skipped_protected": kick_res["skipped_protected"],
            "backfilled": int(fill_res.get("joined") or 0),
            "harvested": int(harv_res.get("harvested") or 0),
            "errors": kick_res["errors"][:20],
        }

    def _sync_fatal_child_accounts_to_abnormal(self, *, workspace_id: str = "") -> int:
        marked = 0
        accs = self.db.list_accounts(filter_mode="all", limit=2000, include_secrets=False, include_logs=False)
        for a in accs:
            if int(a.get("is_protected") or 0):
                continue
            code = str(a.get("error_code") or "").strip().lower()
            health = str(a.get("account_health") or "healthy").strip().lower()
            if health != "abnormal" and code not in _FATAL_ACCOUNT_CODES:
                continue
            if health != "abnormal":
                self.db.update_fields(a["id"], account_health="abnormal")
            em = str(a.get("email") or "").strip().casefold()
            if not em:
                continue
            for seat in self.db.list_seat_credentials(email=em, workspace_id=workspace_id, limit=200, include_secrets=False):
                if seat.get("seat_status") not in {"kicked", "abnormal"}:
                    self.db.upsert_seat_credential(
                        em,
                        seat["workspace_id"],
                        seat_status="abnormal",
                        last_error=str(a.get("message") or code or "账号异常/风控不可登录")[:260],
                        notify=False,
                    )
                    marked += 1
        if marked:
            self.db.notify_change()
        return marked

    def _kick_seat_rows(
        self,
        rows: list[dict[str, Any]],
        *,
        keep_last_owner: bool = True,
        reason: str = "",
        concurrency: int = 3,
    ) -> dict[str, Any]:
        kicked = 0
        skipped_protected = 0
        circuit_broken = False
        errors: list[str] = []
        affected_ws: set[str] = set()
        touched_mothers: set[str] = set()
        kicked_emails: set[str] = set()
        max_kick = self.settings.get_int("AUTO_MAX_KICK_PER_CYCLE", 5, minimum=0, maximum=100)
        if max_kick > 0 and len(rows) > max_kick:
            circuit_broken = True
            self.log(
                f"⚠️ 触发单轮最大踢席熔断护栏：待踢 {len(rows)} 席超过上限 {max_kick}，本轮仅执行前 {max_kick} 席"
                + (f"（{reason}）" if reason else ""),
                level="WARNING",
            )
            rows = list(rows[:max_kick])
        cfg_data = team_config.load_all() or {}
        cfg_accounts = cfg_data.get("accounts") if isinstance(cfg_data.get("accounts"), dict) else {}
        enabled_by_ws: dict[str, set[str]] = {}
        for pval in cfg_accounts.values():
            if not isinstance(pval, dict) or not bool(pval.get("enabled", True)):
                continue
            pwid = str(pval.get("account_id") or "").strip()
            pem = str(pval.get("email") or "").strip().casefold()
            if pwid and pem:
                enabled_by_ws.setdefault(pwid, set()).add(pem)

        kick_lock = threading.Lock()
        by_ws: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            wid_k = str(r.get("workspace_id") or "").strip()
            if wid_k:
                by_ws.setdefault(wid_k, []).append(r)

        def _kick_ws_bucket(ws_rows: list[dict[str, Any]]) -> None:
            nonlocal kicked, skipped_protected
            for r in ws_rows:
                if self._stop_event.is_set():
                    break
                em = str(r.get("email") or "").strip().casefold()
                wid = str(r.get("workspace_id") or "").strip()
                if not em or not wid or r.get("seat_status") == "kicked":
                    continue
                acc_row = self.db.get_account_by_email(em, include_secrets=False, include_logs=False)
                if acc_row and int(acc_row.get("is_protected") or 0):
                    with kick_lock:
                        skipped_protected += 1
                    self.db.append_log(
                        acc_row["id"],
                        f"账号已锁定防踢保护，跳过踢出空间 [{wid[:8]}]",
                        level="WARNING",
                    )
                    continue
                with kick_lock:
                    ws_enabled = set(enabled_by_ws.get(wid) or set())
                    is_last = keep_last_owner and em in ws_enabled and len(ws_enabled - {em}) == 0
                if is_last:
                    with kick_lock:
                        skipped_protected += 1
                    aid_row = str(r.get("account_id") or "").strip()
                    if aid_row:
                        self.db.append_log(
                            aid_row,
                            f"保留空间 [{wid[:8]}] 最后一个可用 Owner 入口，防止空间失联（先拉入其他健康号后再踢出）",
                            level="WARNING",
                        )
                    continue
                try:
                    cands = pick_mother_candidates(self.settings, self.db, preferred=f"ws:{wid}")
                    cands_non_self = [
                        p
                        for p in cands
                        if str((cfg_accounts.get(p) or {}).get("email") or "").strip().casefold() != em
                    ]
                    if cands_non_self:
                        cands = cands_non_self + [p for p in cands if p not in cands_non_self]
                except Exception as exc:
                    with kick_lock:
                        errors.append(f"踢出 {em} ({wid[:8]}): {exc}")
                    continue

                kick_ok = False
                last_k_err: Exception | None = None
                for prof in cands:
                    try:
                        self._kick_fn(prof, em, self.settings, router=self.proxy_router, db=self.db)
                        self.db.upsert_seat_credential(em, wid, seat_status="kicked")
                        with kick_lock:
                            kicked += 1
                            kicked_emails.add(em)
                            affected_ws.add(wid)
                            touched_mothers.add(prof)
                            if wid in enabled_by_ws:
                                enabled_by_ws[wid].discard(em)
                        self.log(f"已踢出异常/废号 {em} ← 空间 {wid[:8]}", level="WARNING")
                        kick_ok = True
                        break
                    except ProtocolError as exc:
                        if exc.code == "protected_mother":
                            with kick_lock:
                                skipped_protected += 1
                            kick_ok = True
                            break
                        if exc.code == "member_not_found":
                            self.db.upsert_seat_credential(em, wid, seat_status="kicked")
                            with kick_lock:
                                kicked_emails.add(em)
                                affected_ws.add(wid)
                            kick_ok = True
                            break
                        last_k_err = exc
                    except Exception as exc:
                        last_k_err = exc
                if not kick_ok:
                    with kick_lock:
                        errors.append(f"踢出 {em} ({wid[:8]}): {last_k_err}")

        if by_ws:
            with ThreadPoolExecutor(max_workers=max(1, min(6, len(by_ws)))) as kp:
                list(kp.map(_kick_ws_bucket, by_ws.values()))

        # Disable non-protected Mother profile entries belonging to kicked accounts if another Mother remains
        if kicked_emails:
            try:
                from .team_bridge import update_mothers_flags

                to_disable = [
                    pname
                    for pname, pval in cfg_accounts.items()
                    if isinstance(pval, dict)
                    and not bool(pval.get("protected", True))
                    and str(pval.get("email") or "").strip().casefold() in kicked_emails
                ]
                if to_disable:
                    update_mothers_flags(to_disable, enabled=False)
            except Exception:
                pass

        for em in kicked_emails:
            acc = self.db.get_account_by_email(em, include_secrets=False, include_logs=False)
            if not acc:
                continue
            rem = [
                s
                for s in self.db.list_seat_credentials(email=em, limit=200, include_secrets=False)
                if s.get("seat_status") != "kicked"
            ]
            if not rem:
                self.db.update_fields(
                    acc["id"],
                    team_profile="",
                    team_account_id="",
                    team_user_id="",
                    team_role="",
                    team_status="kicked",
                    joined_ok=0,
                    owner_ok=0,
                    account_health="abnormal",
                    stage="已踢出",
                )
                self.db.append_log(acc["id"], "已将风控/异常账号从所有 Team 工作空间席位踢出", stage="已踢出")

        for prof in touched_mothers:
            try:
                self._sync_mother_fn(prof, self.settings, self.db, router=self.proxy_router)
            except Exception:
                pass

        return {
            "kicked": kicked,
            "skipped_protected": skipped_protected,
            "circuit_broken": circuit_broken,
            "affected_ws": affected_ws,
            "errors": errors,
        }

    def kick_abnormal_seats(
        self,
        *,
        account_ids: list[str] | None = None,
        workspace_id: str = "",
    ) -> dict[str, Any]:
        """Kick specified accounts (or all abnormal/fatal accounts) out of their Team Workspaces without touching protected Mothers."""
        self.sync_workspace_members_to_matrix()
        self._sync_fatal_child_accounts_to_abnormal(workspace_id=workspace_id)
        rows: list[dict[str, Any]] = []
        if account_ids:
            accs = self.db.list_accounts_by_ids(account_ids, include_secrets=False)
            for acc in accs:
                if int(acc.get("is_protected") or 0):
                    continue
                em = str(acc.get("email") or "").strip().casefold()
                if not em:
                    continue
                self.db.update_fields(acc["id"], account_health="abnormal")
                for seat in self.db.list_seat_credentials(email=em, workspace_id=workspace_id, limit=200, include_secrets=False):
                    if seat.get("seat_status") != "kicked":
                        rows.append(seat)
        else:
            rows = self.db.list_seat_credentials(workspace_id=workspace_id, status="abnormal", limit=2000, include_secrets=False)
        res = self._kick_seat_rows(rows)
        return {
            "kicked": res["kicked"],
            "skipped_protected": res["skipped_protected"],
            "errors": res["errors"][:20],
        }

    def _register_healthy_owner_profile(
        self,
        *,
        cand: Mapping[str, Any],
        workspace_id: str,
    ) -> str:
        """Register a healthy SMS-verified account as an enabled Owner entry for workspace_id in config.json."""
        em = str(cand.get("email") or "").strip().casefold()
        wid = str(workspace_id or "").strip()
        if not em or not wid:
            return ""
        data = team_config.load_all() or {}
        cfg_accounts = data.get("accounts") if isinstance(data.get("accounts"), dict) else {}

        # Reuse existing profile if already registered for (em, wid)
        existing_prof = ""
        donor_prof: dict[str, Any] = {}
        for pname, pval in cfg_accounts.items():
            if not isinstance(pval, dict):
                continue
            if str(pval.get("email") or "").strip().casefold() == em:
                if str(pval.get("account_id") or "").strip() == wid:
                    existing_prof = pname
                if not donor_prof and (pval.get("authorization") or pval.get("session_token")):
                    donor_prof = dict(pval)

        prof_name = existing_prof
        if not prof_name:
            base = f"{em.split('@', 1)[0][:12].replace('.', '_').replace('+', '_')}_{wid[:8]}"
            base = "".join(ch if (ch.isalnum() or ch in {"_", "-"}) else "_" for ch in base).strip("_") or f"owner_{wid[:8]}"
            prof_name = base
            i = 2
            while prof_name in cfg_accounts:
                prof_name = f"{base}_{i}"
                i += 1

        prof = dict(cfg_accounts.get(prof_name) or donor_prof or {})
        prof["email"] = em
        prof["account_id"] = wid
        if cand.get("password"):
            prof["password"] = str(cand["password"])
        if cand.get("totp_secret"):
            prof["totp"] = str(cand["totp_secret"])
        if not str(prof.get("authorization") or "").strip():
            web_tok = str(cand.get("web_access_token") or cand.get("access_token") or "").strip()
            if web_tok:
                prof["authorization"] = web_tok if web_tok.lower().startswith("bearer ") else f"Bearer {web_tok}"
        headers = dict(prof.get("headers") or {})
        if headers:
            headers["chatgpt-account-id"] = wid
            prof["headers"] = headers
        prof["protected"] = bool(cand.get("is_protected"))
        prof["enabled"] = True
        pool = self.settings.proxy_pool()
        if pool:
            prof["proxy_pool"] = list(pool)
            prof["proxy"] = pool[0]
        cfg_accounts[prof_name] = prof
        data["accounts"] = cfg_accounts
        team_config.save_all(data)
        return prof_name

    def handover_oauth_blocked_seats(
        self,
        *,
        account_ids: list[str] | None = None,
        workspace_id: str = "",
        concurrency: int = 2,
    ) -> dict[str, Any]:
        """For accounts that can Web-login with a workspace but cannot pass Codex OAuth (email_otp_required):
        1) Invite SMS-verified healthy accounts into their workspace(s) and promote to account-owner,
        2) Register the healthy Owner as the new workspace entry,
        3) Remove the oauth_blocked account from the workspace to free its seat,
        4) Fill the freed seat with another SMS-verified healthy account.
        """
        from .team_bridge import delete_mothers

        all_accs = self.db.list_accounts(filter_mode="all", limit=2000, include_secrets=True, include_logs=False)
        if account_ids:
            id_set = {str(x).strip() for x in account_ids if str(x).strip()}
            targets = [a for a in all_accs if a["id"] in id_set and not int(a.get("is_protected") or 0)]
        else:
            targets = [
                a
                for a in all_accs
                if not int(a.get("is_protected") or 0)
                and (
                    str(a.get("account_health") or "") == "oauth_blocked"
                    or (
                        str(a.get("error_code") or "") == "email_otp_required"
                        and (int(a.get("login_ok") or 0) == 1 or bool(a.get("team_account_id")))
                    )
                )
            ]

        if not targets:
            return {"processed": 0, "handed_over": 0, "invited": 0, "exited": 0, "errors": []}

        # Pool of SMS-verified healthy accounts eligible to take over seats
        sms_healthy = [
            a
            for a in all_accs
            if int(a.get("sms_ok") or 0) == 1
            and str(a.get("account_health") or "healthy") == "healthy"
            and (a.get("web_access_token") or a.get("access_token") or (a.get("password") and a.get("totp_secret")))
        ]
        sms_healthy.sort(key=lambda a: (0 if int(a.get("is_protected") or 0) else 1, a["email"].casefold()))

        handed_over = 0
        invited_total = 0
        exited_total = 0
        errors: list[str] = []

        for acc in targets:
            if self._stop_event.is_set():
                break
            aid = acc["id"]
            em = str(acc["email"]).strip().casefold()
            self.db.update_fields(aid, account_health="oauth_blocked")

            seat_rows = [
                s
                for s in self.db.list_seat_credentials(email=em, limit=200, include_secrets=False)
                if s.get("seat_status") != "kicked" and str(s.get("plan_type") or "").strip().lower() != "free"
            ]
            wids: list[str] = []
            for s in seat_rows:
                w = str(s.get("workspace_id") or "").strip()
                if w and w not in wids:
                    wids.append(w)
            tw = str(acc.get("team_account_id") or "").strip()
            if tw and tw not in wids:
                wids.append(tw)
            if workspace_id:
                wids = [w for w in wids if w == workspace_id]

            acc_exited = 0
            acc_invited = 0
            for wid in wids:
                if self._stop_event.is_set():
                    break
                try:
                    cands_prof = pick_mother_candidates(self.settings, self.db, preferred=f"ws:{wid}")
                except Exception as exc:
                    errors.append(f"{em} ({wid[:8]}): 无可用入口 {exc}")
                    continue

                entry_prof = cands_prof[0]
                try:
                    snap = self._sync_mother_fn(entry_prof, self.settings, self.db, router=self.proxy_router)
                except Exception:
                    snap = next((s for s in self.db.list_mother_snapshots() if s["profile"] == entry_prof), {}) or {}

                members_roles = {
                    str(m.get("email") or "").strip().casefold(): str(m.get("role") or "").strip().lower()
                    for m in (snap.get("members") or [])
                    if m.get("email")
                }
                members_now = set(members_roles.keys())
                ent = int(snap.get("seats_entitled") or 0)
                used = int(snap.get("seats_used") or len(members_now))
                pend = int(snap.get("pending_invites") or 0)
                free = max(0, ent - used - pend) if ent > 0 else 0

                # 1) Pull SMS-verified healthy accounts into available free seats
                avail_cands = [c for c in sms_healthy if c["email"].casefold() not in members_now]
                new_owner_cand: dict[str, Any] | None = None
                for c in sms_healthy:
                    cem = c["email"].casefold()
                    if cem in members_now and cem != em:
                        # Ensure existing member is actually account-owner before trusting it to kick
                        if members_roles.get(cem) != "account-owner":
                            try:
                                self._promote_all_fn(entry_prof, self.settings, router=self.proxy_router)
                                members_roles[cem] = "account-owner"
                            except Exception:
                                continue
                        new_owner_cand = c
                        break

                # Deadlock breaker: if workspace is full (free == 0) and has no healthy worker yet,
                # reclaim 1 seat from a non-protected dead pool member inside this workspace first.
                if free <= 0 and new_owner_cand is None and avail_cands:
                    dead_emails = {
                        str(r.get("email") or "").strip().casefold()
                        for r in self.db.list_accounts(filter_mode="dead", limit=500, include_secrets=False, include_logs=False)
                        if not int(r.get("is_protected") or 0)
                    }
                    for dm in sorted(members_now & dead_emails - {em}):
                        try:
                            self._kick_fn(entry_prof, dm, self.settings, router=self.proxy_router, db=self.db)
                            self.db.upsert_seat_credential(dm, wid, seat_status="kicked")
                            members_now.discard(dm)
                            free += 1
                            self.db.append_log(aid, f"空间 [{wid[:8]}] 满员死锁，已先踢出废号 {dm} 腾出交接位", stage="空间交接")
                            break
                        except Exception:
                            continue

                for cand in avail_cands[:free]:
                    try:
                        res = self._join_owner_fn(
                            child=cand,
                            mother_profile=entry_prof,
                            settings=self.settings,
                            router=self.proxy_router,
                            proxy=self._pick_proxy(),
                        )
                        self.db.upsert_seat_credential(
                            cand["email"],
                            wid,
                            account_id=cand["id"],
                            invited_by=entry_prof,
                            team_user_id=str(res.get("team_user_id") or ""),
                            team_role=str(res.get("team_role") or "account-owner"),
                            plan_type="team",
                            seat_status="active",
                            last_error="",
                        )
                        members_now.add(cand["email"].casefold())
                        acc_invited += 1
                        invited_total += 1
                        if new_owner_cand is None:
                            new_owner_cand = cand
                        self.db.append_log(aid, f"已拉入已接码健康号 {cand['email']} 进空间 [{wid[:8]}] 并升为 Owner", stage="空间交接")
                    except Exception as exc:
                        errors.append(f"拉入 {cand['email']} -> {wid[:8]}: {exc}")

                if new_owner_cand is None:
                    errors.append(f"{em} ({wid[:8]}): 空间内尚无已接码健康 Owner，暂保留入口避免失联")
                    continue

                # 2) Register the healthy Owner as an enabled online entry for wid
                new_prof = self._register_healthy_owner_profile(cand=new_owner_cand, workspace_id=wid)
                if not new_prof:
                    errors.append(f"{em} ({wid[:8]}): 注册新 Owner 入口失败")
                    continue
                try:
                    self._sync_mother_fn(new_prof, self.settings, self.db, router=self.proxy_router)
                except Exception as exc:
                    errors.append(f"验证新入口 {new_prof} ({wid[:8]}) 失败: {exc}")
                    continue

                # 3) Remove the oauth_blocked account from wid using the new healthy Owner
                if em in members_now:
                    try:
                        self._kick_fn(new_prof, em, self.settings, router=self.proxy_router, db=self.db)
                        self.db.upsert_seat_credential(em, wid, seat_status="kicked")
                        members_now.discard(em)
                        acc_exited += 1
                        exited_total += 1
                        handed_over += 1
                        self.db.append_log(aid, f"已由新 Owner ({new_owner_cand['email']}) 接管空间 [{wid[:8]}] 并将本号退出腾位", stage="已交接退位")
                    except Exception as exc:
                        errors.append(f"退出 {em} ({wid[:8]}): {exc}")
                        continue

                # Clean up old profile belonging to em for this workspace
                cfg_now = (team_config.load_all() or {}).get("accounts") or {}
                old_profs = [
                    p
                    for p, pv in cfg_now.items()
                    if isinstance(pv, dict)
                    and not bool(pv.get("protected", False))
                    and str(pv.get("email") or "").strip().casefold() == em
                    and str(pv.get("account_id") or "").strip() == wid
                ]
                if old_profs:
                    try:
                        delete_mothers(old_profs, self.settings, self.db)
                    except Exception:
                        pass

                # 4) Refill the newly freed seat with another SMS-verified healthy account
                try:
                    snap_after = self._sync_mother_fn(new_prof, self.settings, self.db, router=self.proxy_router)
                    free_after = max(
                        0,
                        int(snap_after.get("seats_entitled") or 0)
                        - int(snap_after.get("seats_used") or 0)
                        - int(snap_after.get("pending_invites") or 0),
                    )
                    refill_cands = [c for c in sms_healthy if c["email"].casefold() not in members_now]
                    for cand in refill_cands[:free_after]:
                        try:
                            res = self._join_owner_fn(
                                child=cand,
                                mother_profile=new_prof,
                                settings=self.settings,
                                router=self.proxy_router,
                                proxy=self._pick_proxy(),
                            )
                            self.db.upsert_seat_credential(
                                cand["email"],
                                wid,
                                account_id=cand["id"],
                                invited_by=new_prof,
                                team_user_id=str(res.get("team_user_id") or ""),
                                team_role=str(res.get("team_role") or "account-owner"),
                                plan_type="team",
                                seat_status="active",
                                last_error="",
                            )
                            members_now.add(cand["email"].casefold())
                            acc_invited += 1
                            invited_total += 1
                            self.db.append_log(aid, f"腾位后已补拉已接码健康号 {cand['email']} 进空间 [{wid[:8]}]", stage="已交接退位")
                        except Exception as exc:
                            errors.append(f"腾位补拉 {cand['email']} -> {wid[:8]}: {exc}")
                    self._sync_mother_fn(new_prof, self.settings, self.db, router=self.proxy_router)
                except Exception:
                    pass

            if acc_exited > 0:
                rem_active = [
                    s
                    for s in self.db.list_seat_credentials(email=em, limit=200, include_secrets=False)
                    if s.get("seat_status") != "kicked" and str(s.get("plan_type") or "").strip().lower() != "free"
                ]
                upd: dict[str, Any] = {
                    "account_health": "oauth_blocked",
                    "status": "success",
                    "stage": "已交接退位",
                    "message": f"无法接码(email_otp)，已拉入 {acc_invited} 个已接码健康号接管空间并自行退出腾位",
                }
                if not rem_active:
                    upd.update(
                        {
                            "team_profile": "",
                            "team_account_id": "",
                            "team_user_id": "",
                            "team_role": "",
                            "team_status": "handed_over",
                            "joined_ok": 0,
                            "owner_ok": 0,
                        }
                    )
                self.db.update_fields(aid, **upd)

        return {
            "processed": len(targets),
            "handed_over": handed_over,
            "invited": invited_total,
            "exited": exited_total,
            "errors": errors[:20],
        }

    def run_full_matrix_pipeline(
        self,
        *,
        allow_cross_join: bool = True,
        replace_abnormal: bool = True,
        kick_on_quota_exhausted: bool = False,
        rebind_2fa: bool | None = None,
        concurrency: int = 3,
    ) -> dict[str, Any]:
        """Run complete sequence: Login & Discover Seats (default no 2FA reset) -> Fill Seats -> Harvest OAuth -> Probe Quotas."""
        if not self._run_lock.acquire(blocking=False):
            return {"ok": False, "busy": True, "status": self.status()}

        do_rebind = self.settings.get_bool("AUTO_REBIND_2FA", False) if rebind_2fa is None else bool(rebind_2fa)
        self._stop_event.clear()
        self._set_state(
            active=True,
            phase="discover",
            message="① 换2FA并查空间席位..." if do_rebind else "① 登录查空间与席位（不换2FA）...",
            last_error="",
        )
        try:
            d_res = self.discover_and_group_accounts(rebind_2fa=do_rebind, concurrency=concurrency)
            self._set_state(phase="fill", message=f"② 互相拉满空间席位 (已分组 {d_res['workspaces_found']} 空间)...")
            f_res = self.fill_workspace_seats(allow_cross_join=allow_cross_join, concurrency=concurrency)
            self._set_state(phase="harvest", message=f"③ 批量接码获取全空间 Codex 凭证 (新入坑 {f_res['joined']})...")
            h_res = self.harvest_matrix_credentials(check_quota=False, concurrency=concurrency)
            self._set_state(phase="quota", message="④ 检测全空间 Codex 额度...")
            q_res = self.probe_matrix_quotas(concurrency=concurrency)
            r_res = {"kicked": 0, "backfilled": 0}
            if replace_abnormal and not self._stop_event.is_set():
                self._set_state(phase="heal", message="⑤ 检测异常席位并踢出替补...")
                r_res = self.heal_and_replace_abnormal(
                    kick_on_quota_exhausted=kick_on_quota_exhausted,
                    backfill=True,
                    allow_cross_join=allow_cross_join,
                    concurrency=concurrency,
                )
            summary = (
                f"登录 {d_res.get('logged_in', 0)}"
                + (f"(换2FA {d_res['rebound']})" if d_res.get("rebound") else "")
                + f" · 识别空间 {d_res['workspaces_found']} · "
                f"拉满席位 {f_res['joined']} · 接码凭证 {h_res['harvested']} · 测额度 {q_res['checked']} · 踢补 {r_res['kicked']}/{r_res['backfilled']}"
            )
            self._set_state(
                active=False,
                phase="idle",
                message=summary,
                last_summary=summary,
                last_run_at=utc_now(),
            )
            return {
                "ok": True,
                "discover": d_res,
                "fill": f_res,
                "harvest": h_res,
                "quota": q_res,
                "heal": r_res,
                "summary": summary,
            }
        except Exception as exc:
            self._set_state(active=False, phase="error", last_error=str(exc)[:260], message=f"矩阵引擎异常: {exc}")
            raise
        finally:
            self._run_lock.release()
