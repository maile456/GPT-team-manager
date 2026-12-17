"""Background Auto-Manager daemon: keeps Mothers fresh, enforces all-Owner roles, and auto-runs pending children."""
from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime
from typing import Any, Callable

from .config import Settings
from .db import AccountDB, utc_now
from .integrations import (
    backup_database_and_config,
    check_workspace_expiry_and_downgrade,
    cleanup_stale_pending_invites,
    is_within_offpeak_window,
    restock_from_fetcher5020,
    retry_cooled_donor_accounts,
    sync_materials_to_porter5030,
)
from .notifier import WebhookNotifier
from .scheduler import TeamBatchScheduler
from .team_bridge import (
    list_configured_mothers,
    mother_promote_all,
    refresh_or_login_mother,
    sync_mother_snapshot,
)


class AutoManager:
    """Periodic & on-demand automation loop covering both Mother accounts and Child accounts."""

    def __init__(
        self,
        settings: Settings,
        db: AccountDB,
        scheduler: TeamBatchScheduler,
        *,
        mother_sync_fn: Callable[..., dict[str, Any]] | None = None,
        mother_refresh_fn: Callable[..., dict[str, Any]] | None = None,
        mother_promote_fn: Callable[..., dict[str, Any]] | None = None,
        matrix_engine: Any = None,
        reconciler: Any = None,
        start_thread: bool = False,
    ) -> None:
        self.settings = settings
        self.db = db
        self.scheduler = scheduler
        self._mother_sync_fn = mother_sync_fn or sync_mother_snapshot
        self._mother_refresh_fn = mother_refresh_fn or refresh_or_login_mother
        self._mother_promote_fn = mother_promote_fn or mother_promote_all
        self._matrix_engine = matrix_engine
        self._reconciler = reconciler
        self.notifier = WebhookNotifier(settings)

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._cycle_lock = threading.Lock()
        self._events: deque[str] = deque(maxlen=50)
        self._cooldowns: dict[str, float] = {}
        self._last_heal_mono: float = 0.0
        self._last_sub2_watch_mono: float = 0.0
        self._last_digest_day: str = ""
        self._last_backup_day: str = ""
        self._state: dict[str, Any] = {
            "enabled": self.settings.get_bool("AUTO_MANAGE_ENABLED", False),
            "running_cycle": False,
            "interval_seconds": self.settings.get_int("AUTO_MANAGE_INTERVAL", 120, minimum=20, maximum=3600),
            "last_run_at": "",
            "last_heal_at": "",
            "last_summary": "",
            "last_error": "",
        }
        self._thread: threading.Thread | None = None
        if start_thread:
            self.start()

    def _log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        with self._lock:
            self._events.appendleft(f"[{ts}] {msg}")
        self.db.notify_change()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.settings.get_bool("AUTO_MANAGE_ENABLED", bool(self._state.get("enabled"))),
                "running_cycle": bool(self._state.get("running_cycle")),
                "interval_seconds": self.settings.get_int("AUTO_MANAGE_INTERVAL", 120, minimum=20, maximum=3600),
                "auto_mother_sync": self.settings.get_bool("AUTO_MOTHER_SYNC", True),
                "auto_promote_owners": self.settings.get_bool("AUTO_PROMOTE_OWNERS", True),
                "auto_process_children": self.settings.get_bool("AUTO_PROCESS_CHILDREN", True),
                "auto_child_batch_limit": self.settings.get_int("AUTO_CHILD_BATCH_LIMIT", 10, minimum=1, maximum=100),
                "auto_push_sub2": self.settings.get_bool("AUTO_PUSH_SUB2", True),
                "auto_delete_dead_sub2": self.settings.get_bool("AUTO_DELETE_DEAD_SUB2", True),
                "auto_sub2_reverse_heal": self.settings.get_bool("AUTO_SUB2_REVERSE_HEAL", True),
                "auto_rotate_exhausted_7d": self.settings.get_bool("AUTO_ROTATE_EXHAUSTED_7D", False),
                "auto_daily_digest": self.settings.get_bool("AUTO_DAILY_DIGEST", True),
                "auto_clear_stale_invites": self.settings.get_bool("AUTO_CLEAR_STALE_INVITES", True),
                "auto_sync_5030": self.settings.get_bool("AUTO_SYNC_5030", True),
                "auto_restock_5020": self.settings.get_bool("AUTO_RESTOCK_5020", False),
                "auto_daily_backup": self.settings.get_bool("AUTO_DAILY_BACKUP", True),
                "auto_max_kick_per_cycle": self.settings.get_int("AUTO_MAX_KICK_PER_CYCLE", 5, minimum=0, maximum=100),
                "max_workspaces_per_account": self.settings.get_int("MAX_WORKSPACES_PER_ACCOUNT", 0, minimum=0, maximum=50),
                "auto_retry_donor": self.settings.get_bool("AUTO_RETRY_DONOR", False),
                "auto_donor_retry_hours": self.settings.get_int("AUTO_DONOR_RETRY_HOURS", 24, minimum=1, maximum=720),
                "auto_offpeak_window": self.settings.get("AUTO_OFFPEAK_WINDOW", ""),
                "auto_converge_on_import": self.settings.get_bool("AUTO_CONVERGE_ON_IMPORT", True),
                "auto_heal_interval": self.settings.get_int("AUTO_HEAL_INTERVAL", 1800, minimum=120, maximum=86400),
                "auto_rebind_2fa": self.settings.get_bool("AUTO_REBIND_2FA", False),
                "webhook_enabled": self.notifier.is_enabled(),
                "last_run_at": str(self._state.get("last_run_at") or ""),
                "last_heal_at": str(self._state.get("last_heal_at") or ""),
                "last_summary": str(self._state.get("last_summary") or ""),
                "last_error": str(self._state.get("last_error") or ""),
                "events": list(self._events),
            }

    def notify_accounts_imported(self, added_count: int) -> bool:
        """Wake up background auto-manager immediately after importing new accounts."""
        if int(added_count or 0) <= 0:
            return False
        if not self.settings.get_bool("AUTO_MANAGE_ENABLED", False):
            return False
        if not self.settings.get_bool("AUTO_CONVERGE_ON_IMPORT", True):
            return False
        self._log(f"📥 检测到新导入 {added_count} 个账号，立即唤醒自动收敛巡检...")
        self.wake_now()
        return True

    def set_enabled(self, enabled: bool) -> dict[str, Any]:
        on = bool(enabled)
        self.settings.update_env({"AUTO_MANAGE_ENABLED": "1" if on else "0"})
        with self._lock:
            self._state["enabled"] = on
        self._log("🤖 已开启自动管理巡检" if on else "⏸ 已暂停自动管理巡检")
        if on:
            self.wake_now()
        return self.status()

    def wake_now(self) -> None:
        self._wake_event.set()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="TeamAutoManager", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            interval = self.settings.get_int("AUTO_MANAGE_INTERVAL", 120, minimum=20, maximum=3600)
            enabled = self.settings.get_bool("AUTO_MANAGE_ENABLED", False)
            if enabled:
                try:
                    self.run_cycle()
                except Exception as exc:
                    with self._lock:
                        self._state["last_error"] = str(exc)[:240]
                    self._log(f"巡检异常: {exc}")
            self._wake_event.wait(timeout=float(interval))
            self._wake_event.clear()

    def run_cycle(self) -> dict[str, Any]:
        """Run one complete Mother + Child auto-management cycle."""
        if not self._cycle_lock.acquire(blocking=False):
            return {"ok": False, "busy": True, "status": self.status()}

        with self._lock:
            self._state["running_cycle"] = True
            self._state["last_error"] = ""
        self.db.notify_change()

        mothers_synced = 0
        mothers_healed = 0
        owners_promoted = 0
        children_queued = 0
        errors: list[str] = []

        try:
            auto_mother_sync = self.settings.get_bool("AUTO_MOTHER_SYNC", True)
            auto_promote = self.settings.get_bool("AUTO_PROMOTE_OWNERS", True)
            auto_children = self.settings.get_bool("AUTO_PROCESS_CHILDREN", True)
            batch_limit = self.settings.get_int("AUTO_CHILD_BATCH_LIMIT", 10, minimum=1, maximum=100)
            auto_sub2 = self.settings.get_bool("AUTO_PUSH_SUB2", True)

            mothers = list_configured_mothers(self.settings)
            snaps_before = {s["profile"]: s for s in self.db.list_mother_snapshots()}
            synced_workspaces: set[str] = set()

            # Phase 1: Mother token auto-heal + workspace-deduped sync
            if auto_mother_sync:
                for m in mothers:
                    if self._stop_event.is_set():
                        break
                    if not m.get("enabled", True):
                        continue
                    prof = m["profile"]
                    snap = snaps_before.get(prof) or {}
                    wid = str(m.get("account_id") or snap.get("account_id") or "").strip()
                    needs_heal = (
                        not m.get("has_token")
                        or m.get("token_expired")
                        or snap.get("token_status") == "error"
                    )
                    can_heal = bool(m.get("has_session_token") or m.get("has_credentials"))
                    if wid and wid in synced_workspaces and not (needs_heal and can_heal):
                        continue
                    try:
                        if needs_heal and can_heal:
                            self._log(f"母号 {prof} Token 需续期，自动重登/刷新中...")
                            res_snap = self._mother_refresh_fn(prof, self.settings, self.db, router=self.scheduler.proxy_router)
                            mothers_healed += 1
                            mothers_synced += 1
                        else:
                            res_snap = self._mother_sync_fn(prof, self.settings, self.db, router=self.scheduler.proxy_router)
                            mothers_synced += 1
                        res_wid = str((res_snap or {}).get("account_id") or wid or "").strip()
                        if res_wid:
                            synced_workspaces.add(res_wid)
                    except Exception as exc:
                        errors.append(f"母号 {prof}: {exc}")

            # Phase 2: Auto-promote any non-owner members once per Workspace
            if auto_promote:
                snaps_now = {s["profile"]: s for s in self.db.list_mother_snapshots()}
                promoted_workspaces: set[str] = set()
                for m in mothers:
                    if self._stop_event.is_set():
                        break
                    if not m.get("enabled", True):
                        continue
                    prof = m["profile"]
                    snap = snaps_now.get(prof) or {}
                    ws_key = str(m.get("account_id") or snap.get("account_id") or "").strip() or f"prof:{prof}"
                    if ws_key in promoted_workspaces:
                        continue
                    members = snap.get("members") or []
                    non_owners = [mem for mem in members if str(mem.get("role") or "") != "account-owner"]
                    if non_owners:
                        try:
                            res = self._mother_promote_fn(prof, self.settings, router=self.scheduler.proxy_router)
                            promoted = int(res.get("promoted") or 0)
                            owners_promoted += promoted
                            promoted_workspaces.add(ws_key)
                            if promoted:
                                self._log(f"母号 {prof} 自动将 {promoted} 名成员升为 account-owner")
                                try:
                                    self._mother_sync_fn(prof, self.settings, self.db, router=self.scheduler.proxy_router)
                                except Exception:
                                    pass
                        except Exception as exc:
                            errors.append(f"升权 {prof}: {exc}")
                    else:
                        promoted_workspaces.add(ws_key)

            # Phase 3: Unified 5-phase SeatReconciler (if AUTO_MATRIX_MODE) or standard child pipeline
            auto_matrix = self.settings.get_bool("AUTO_MATRIX_MODE", False)
            if auto_matrix and self._reconciler is not None and not self._reconciler.status().get("active"):
                try:
                    cross = self.settings.get_bool("AUTO_CROSS_JOIN", True)
                    kick_q = self.settings.get_bool("AUTO_KICK_QUOTA", False)
                    conc = self.settings.get_int("MAX_CONCURRENCY", 3, minimum=1, maximum=32)
                    if self._matrix_engine is not None and hasattr(self._matrix_engine, "owner_pool"):
                        try:
                            self._matrix_engine.owner_pool.reconcile_entries()
                        except Exception:
                            pass
                    # 1. Reclaim stale/abnormal pending invites before filling seats
                    if self.settings.get_bool("AUTO_CLEAR_STALE_INVITES", True):
                        try:
                            cleanup_stale_pending_invites(
                                self.settings,
                                self.db,
                                router=getattr(self.scheduler, "proxy_router", None),
                                log_fn=lambda m, _l="INFO": self._log(m),
                            )
                        except Exception as exc:
                            errors.append(f"清理挂起邀请: {exc}")
                    # 2. Check workspace expiry & auto-decommission downgraded workspaces
                    try:
                        check_workspace_expiry_and_downgrade(
                            self.settings,
                            self.db,
                            reconciler=self._reconciler,
                            notifier=self.notifier,
                            log_fn=lambda m, _l="INFO": self._log(m),
                        )
                    except Exception as exc:
                        errors.append(f"空间到期检查: {exc}")
                    # 3. Optional auto-restock from 5020 when healthy pool drops below watermark
                    if self.settings.get_bool("AUTO_RESTOCK_5020", False):
                        try:
                            watermark = self.settings.get_int("AUTO_RESTOCK_WATERMARK", 6, minimum=1, maximum=100)
                            healthy_cnt = sum(
                                1
                                for a in self.db.list_accounts(filter_mode="all", limit=2000, include_secrets=False, include_logs=False)
                                if str(a.get("account_health") or "healthy").strip().lower() == "healthy"
                            )
                            if healthy_cnt < watermark:
                                restock_from_fetcher5020(
                                    self.settings,
                                    self.db,
                                    max_pull=max(1, watermark - healthy_cnt),
                                    log_fn=lambda m, _l="INFO": self._log(m),
                                )
                        except Exception as exc:
                            errors.append(f"5020自动补货: {exc}")
                    # Proactively refresh tokens expiring within 24h
                    if hasattr(self._reconciler, "refresh_expiring_tokens"):
                        try:
                            ref_res = self._reconciler.refresh_expiring_tokens(concurrency=conc)
                            if int(ref_res.get("refreshed") or 0) > 0:
                                self._log(f"🔄 自动续期临近过期凭证 {ref_res['refreshed']} 条")
                        except Exception as exc:
                            errors.append(f"自动续期: {exc}")

                    res_m = self._reconciler.run_full(
                        allow_cross_join=cross,
                        kick_on_quota_exhausted=kick_q,
                        auto_sub2=auto_sub2,
                        concurrency=conc,
                    )
                    if res_m.get("summary"):
                        self._log(f"自动收敛巡检: {res_m['summary']}")

                    # Fast Sub2API reverse health watch (every 5 min by default): instant 401 heal or banned purge+backfill
                    now_mono = time.monotonic()
                    sub2_watch_iv = self.settings.get_int("AUTO_SUB2_WATCH_INTERVAL", 300, minimum=60, maximum=3600)
                    if (
                        self.settings.get_bool("AUTO_SUB2_REVERSE_HEAL", True)
                        and hasattr(self._reconciler, "sync_sub2_reverse_health")
                        and not self._stop_event.is_set()
                        and (self._last_sub2_watch_mono <= 0 or (now_mono - self._last_sub2_watch_mono) >= float(sub2_watch_iv))
                    ):
                        self._last_sub2_watch_mono = now_mono
                        try:
                            rh = self._reconciler.sync_sub2_reverse_health(concurrency=conc)
                            if int(rh.get("healed") or 0) or int(rh.get("kicked") or 0) or int(rh.get("cleaned") or 0):
                                rh_msg = (
                                    f"Sub2反向自愈: 续期 {rh.get('healed', 0)} · 踢废 {rh.get('kicked', 0)} · "
                                    f"补位 {rh.get('backfilled', 0)} · 清死号 {rh.get('cleaned', 0)}"
                                )
                                self._log(rh_msg)
                                self.notifier.notify(
                                    "Sub2API 反向秒级自愈战报",
                                    rh_msg,
                                    level="warning" if int(rh.get("kicked") or 0) > 0 else "success",
                                    dedup_key="sub2_reverse_heal",
                                    cooldown_seconds=300.0,
                                )
                        except Exception as exc:
                            errors.append(f"Sub2反向自愈: {exc}")

                    # Optional low-frequency cooldown probe of email_otp_required donor accounts
                    if (
                        self.settings.get_bool("AUTO_RETRY_DONOR", False)
                        and self._matrix_engine is not None
                        and not self._stop_event.is_set()
                    ):
                        try:
                            donor_hrs = self.settings.get_int("AUTO_DONOR_RETRY_HOURS", 24, minimum=1, maximum=720)
                            retry_cooled_donor_accounts(
                                self.settings,
                                self.db,
                                self._matrix_engine,
                                cooldown_hours=donor_hrs,
                                log_fn=lambda m, _l="INFO": self._log(m),
                            )
                        except Exception as exc:
                            errors.append(f"中转号复查: {exc}")

                    offpeak_ok = is_within_offpeak_window(self.settings.get("AUTO_OFFPEAK_WINDOW", ""))

                    # Optional 7d-exhausted smart seat rotation (when spare healthy accounts exist & within off-peak window)
                    if (
                        offpeak_ok
                        and self.settings.get_bool("AUTO_ROTATE_EXHAUSTED_7D", False)
                        and hasattr(self._reconciler, "rotate_exhausted_seats")
                        and not self._stop_event.is_set()
                    ):
                        try:
                            rot = self._reconciler.rotate_exhausted_seats(concurrency=conc)
                            if int(rot.get("rotated") or 0) > 0:
                                self._log(f"🔄 7d耗尽自动轮换: 轮出 {rot['rotated']} · 补位 {rot.get('backfilled', 0)} · 取凭证 {rot.get('harvested', 0)}")
                        except Exception as exc:
                            errors.append(f"7d自动轮换: {exc}")

                    # Periodic deep heal & dead-seat purge + backfill + Sub2 cleanup (respects off-peak window if configured)
                    heal_interval = self.settings.get_int("AUTO_HEAL_INTERVAL", 1800, minimum=120, maximum=86400)
                    if (
                        offpeak_ok
                        and self._matrix_engine is not None
                        and not self._stop_event.is_set()
                        and (self._last_heal_mono <= 0 or (now_mono - self._last_heal_mono) >= float(heal_interval))
                    ):
                        self._last_heal_mono = now_mono
                        h_res = self._matrix_engine.heal_and_replace_abnormal(
                            kick_on_quota_exhausted=kick_q,
                            backfill=True,
                            allow_cross_join=cross,
                            concurrency=conc,
                        )
                        cleaned_s2 = 0
                        pushed_s2 = 0
                        if self.settings.get_bool("AUTO_DELETE_DEAD_SUB2", True) and hasattr(self._reconciler, "cleanup_dead_sub2_accounts"):
                            cleaned_s2 = int((self._reconciler.cleanup_dead_sub2_accounts() or {}).get("cleaned") or 0)
                        if auto_sub2 and (int(h_res.get("harvested") or 0) > 0 or int(h_res.get("backfilled") or 0) > 0):
                            pushed_s2 = int((self._reconciler.push_unpushed_to_sub2() or {}).get("pushed") or 0)
                        with self._lock:
                            self._state["last_heal_at"] = utc_now()
                        h_msg = (
                            f"定期清废巡检: 巡检 {h_res.get('checked', 0)} · 踢废 {h_res.get('kicked', 0)} · "
                            f"补位 {h_res.get('backfilled', 0)} · 取凭证 {h_res.get('harvested', 0)}"
                            + (f" · 清Sub2 {cleaned_s2}" if cleaned_s2 else "")
                            + (f" · 推Sub2 {pushed_s2}" if pushed_s2 else "")
                        )
                        self._log(h_msg)
                        if int(h_res.get("kicked") or 0) > 0 or int(h_res.get("backfilled") or 0) > 0:
                            self.notifier.notify(
                                "自动清废与补位战报",
                                h_msg,
                                level="warning" if int(h_res.get("kicked") or 0) > 0 else "success",
                                dedup_key="auto_heal_report",
                                cooldown_seconds=300.0,
                            )
                except Exception as exc:
                    errors.append(f"自动收敛巡检: {exc}")
            elif auto_matrix and self._matrix_engine is not None and not self._matrix_engine.status().get("active"):
                try:
                    cross = self.settings.get_bool("AUTO_CROSS_JOIN", True)
                    kick_q = self.settings.get_bool("AUTO_KICK_QUOTA", False)
                    conc = self.settings.get_int("MAX_CONCURRENCY", 3, minimum=1, maximum=32)
                    res_m = self._matrix_engine.run_full_matrix_pipeline(
                        allow_cross_join=cross,
                        replace_abnormal=True,
                        kick_on_quota_exhausted=kick_q,
                        concurrency=conc,
                    )
                    if res_m.get("summary"):
                        self._log(f"矩阵巡检: {res_m['summary']}")
                except Exception as exc:
                    errors.append(f"矩阵巡检: {exc}")
            elif auto_children and not self.scheduler.batch_state().get("active"):
                snaps_after = {s["profile"]: s for s in self.db.list_mother_snapshots()}
                has_capacity = False
                for m in mothers:
                    if not m.get("enabled", True):
                        continue
                    snap = snaps_after.get(m["profile"]) or {}
                    ent = int(snap.get("seats_entitled") or 0)
                    used = int(snap.get("seats_used") or 0) + int(snap.get("pending_invites") or 0)
                    if ent <= 0 or used < ent:
                        has_capacity = True
                        break

                if has_capacity:
                    now_m = time.monotonic()
                    rows = self.db.list_accounts(filter_mode="all", limit=500, include_logs=False)
                    candidate_ids: list[str] = []
                    for r in rows:
                        if r.get("status") == "running":
                            continue
                        if r.get("owner_ok") and r.get("quota_ok") and (not auto_sub2 or r.get("sub2_account_id")):
                            continue
                        if not r.get("has_material"):
                            continue
                        if self._cooldowns.get(r["id"], 0.0) > now_m:
                            continue
                        # Failed items wait 5 minutes before auto-retry
                        if r.get("status") == "failed":
                            cd = self._cooldowns.get(r["id"])
                            if cd is None:
                                self._cooldowns[r["id"]] = now_m + 300.0
                                continue
                            if cd > now_m:
                                continue
                            self._cooldowns[r["id"]] = now_m + 600.0
                        candidate_ids.append(r["id"])
                        if len(candidate_ids) >= batch_limit:
                            break
                    if candidate_ids:
                        started = self.scheduler.start_items(
                            candidate_ids,
                            mode="pipeline",
                            target_mother="auto",
                            auto_sub2=auto_sub2,
                        )
                        children_queued = int(started.get("queued") or started.get("appended") or 0)
                        if children_queued:
                            self._log(f"自动入队 {children_queued} 个待处理子号执行流水线")

            summary = (
                f"同步母号 {mothers_synced} · 续期 {mothers_healed} · 升Owner {owners_promoted} · 自动入队子号 {children_queued}"
            )
            # Incremental sync healthy 2FA materials to 5030 Porter (if configured)
            if self.settings.get_bool("AUTO_SYNC_5030", True) and self.settings.get("PORTER_5030_BASE", "").strip():
                try:
                    sync_materials_to_porter5030(self.settings, self.db, log_fn=lambda m, _l="INFO": self._log(m))
                except Exception:
                    pass
            # Daily rolling SQLite + config.json online hot backup
            today_str = datetime.now().strftime("%Y-%m-%d")
            if self.settings.get_bool("AUTO_DAILY_BACKUP", True) and self._last_backup_day != today_str:
                try:
                    self._last_backup_day = today_str
                    backup_database_and_config(self.settings, retain_days=7, log_fn=lambda m, _l="INFO": self._log(m))
                except Exception:
                    pass
            # Proxy pool health & Daily Digest Webhook notifications
            if self.notifier.is_enabled():
                try:
                    pool = self.settings.proxy_pool()
                    if pool and hasattr(self.scheduler, "proxy_router"):
                        snap_p = self.scheduler.proxy_router.snapshot(pool)
                        healthy_p = sum(1 for x in snap_p if x.get("healthy"))
                        if healthy_p == 0:
                            self.notifier.notify(
                                "代理池全挂告警",
                                f"当前配置的 {len(pool)} 个代理全部不可用，请检查链式代理或上游节点。",
                                level="error",
                                dedup_key="proxy_pool_down",
                                cooldown_seconds=1800.0,
                            )
                except Exception:
                    pass
                try:
                    today_str = datetime.now().strftime("%Y-%m-%d")
                    if (
                        self.settings.get_bool("AUTO_DAILY_DIGEST", True)
                        and datetime.now().hour >= 9
                        and self._last_digest_day != today_str
                    ):
                        self._last_digest_day = today_str
                        st_all = self.db.stats()
                        creds_all = self.db.list_seat_credentials(limit=2000, include_secrets=False)
                        active_paid = [
                            c for c in creds_all
                            if c.get("seat_status") == "active" and str(c.get("plan_type") or "").lower() != "free"
                        ]
                        avail_q = sum(
                            1 for c in active_paid
                            if (c.get("quota_5h_pct") is None or int(c.get("quota_5h_pct") or 0) > 0)
                            and (c.get("quota_7d_pct") is None or int(c.get("quota_7d_pct") or 0) > 0)
                        )
                        digest_body = (
                            f"日期: {today_str}\n"
                            f"在线付费席位: {len(active_paid)} · 可用额度: {avail_q}/{len(active_paid)}\n"
                            f"账号池总计: {st_all.get('total', 0)} · 成功/健康: {st_all.get('success', 0)} · 失败/异常: {st_all.get('failed', 0)}\n"
                            f"本轮巡检: {summary}"
                        )
                        self.notifier.notify("每日号池运行日报", digest_body, level="info", dedup_key=f"daily:{today_str}", cooldown_seconds=80000.0)
                except Exception:
                    pass

            with self._lock:
                self._state["last_run_at"] = utc_now()
                self._state["last_summary"] = summary
                self._state["last_error"] = "; ".join(errors)[:300]
            self._log(f"巡检完成: {summary}")
            return {
                "ok": len(errors) == 0,
                "mothers_synced": mothers_synced,
                "mothers_healed": mothers_healed,
                "owners_promoted": owners_promoted,
                "children_queued": children_queued,
                "errors": errors,
                "status": self.status(),
            }
        finally:
            with self._lock:
                self._state["running_cycle"] = False
            self.db.notify_change()
            self._cycle_lock.release()
