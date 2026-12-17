"""Background Auto-Manager daemon: keeps Mothers fresh, enforces all-Owner roles, and auto-runs pending children."""
from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime
from typing import Any, Callable

from .config import Settings
from .db import AccountDB, utc_now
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

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._cycle_lock = threading.Lock()
        self._events: deque[str] = deque(maxlen=50)
        self._cooldowns: dict[str, float] = {}
        self._state: dict[str, Any] = {
            "enabled": self.settings.get_bool("AUTO_MANAGE_ENABLED", False),
            "running_cycle": False,
            "interval_seconds": self.settings.get_int("AUTO_MANAGE_INTERVAL", 120, minimum=20, maximum=3600),
            "last_run_at": "",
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
                "auto_rebind_2fa": self.settings.get_bool("AUTO_REBIND_2FA", False),
                "last_run_at": str(self._state.get("last_run_at") or ""),
                "last_summary": str(self._state.get("last_summary") or ""),
                "last_error": str(self._state.get("last_error") or ""),
                "events": list(self._events),
            }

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
                    res_m = self._reconciler.run_full(
                        allow_cross_join=cross,
                        kick_on_quota_exhausted=kick_q,
                        auto_sub2=auto_sub2,
                        concurrency=conc,
                    )
                    if res_m.get("summary"):
                        self._log(f"自动收敛巡检: {res_m['summary']}")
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
