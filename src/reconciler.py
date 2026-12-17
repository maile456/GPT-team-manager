"""Unified 5-Phase Seat Maximization Reconciler.

Converges the entire account & workspace pool to maximum valid paid Codex credentials:
  Phase 1 (probe)    : Web login pending accounts (default no 2FA reset) & discover paid workspaces
  Phase 2 (handover) : Pull verified workers into donor workspaces, register healthy Owner, exit donor & refill
  Phase 3 (fill)     : Greedily fill every remaining free seat (workers first, load-balanced)
  Phase 4 (harvest)  : Fetch Codex OAuth for every paid seat (SMS if phone_required; feedback-loop new donors -> Phase 2)
  Phase 5 (quota)    : Probe real-time 5h/7d Codex quotas for all active paid seats (+ optional Sub2API push)
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import threading
from typing import Any

from .config import Settings
from .db import AccountDB, utc_now
from .matrix_engine import MatrixEngine


class SeatReconciler:
    """Single declarative convergence engine orchestrating all 5 seat-maximization phases."""

    VALID_PHASES = frozenset({"full", "probe", "handover", "fill", "harvest", "quota", "heal", "clean_dead"})

    def __init__(self, settings: Settings, db: AccountDB, matrix_engine: MatrixEngine) -> None:
        self.settings = settings
        self.db = db
        self.matrix = matrix_engine
        self._lock = threading.RLock()
        self._run_lock = threading.Lock()
        self._state: dict[str, Any] = {
            "active": False,
            "phase": "idle",
            "phase_index": 0,
            "phase_total": 5,
            "message": "",
            "last_summary": "",
            "last_run_at": "",
            "last_error": "",
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def stop(self) -> None:
        self.matrix.stop()

    def _set_state(self, **kw: Any) -> None:
        with self._lock:
            self._state.update(kw)
        # Mirror onto matrix status so existing SSE / status pills stay in sync
        self.matrix._set_state(
            active=bool(self._state.get("active")),
            phase=str(self._state.get("phase") or "idle"),
            message=str(self._state.get("message") or ""),
            last_summary=str(self._state.get("last_summary") or ""),
            last_run_at=str(self._state.get("last_run_at") or ""),
            last_error=str(self._state.get("last_error") or ""),
        )

    def clean_dead_accounts(self) -> dict[str, Any]:
        """Safely kick (preserving last owner) and delete all non-protected dead accounts."""
        dead_rows = [
            r
            for r in self.db.list_accounts(filter_mode="dead", limit=2000, include_secrets=False, include_logs=False)
            if not int(r.get("is_protected") or 0)
        ]
        if not dead_rows:
            return {"kicked": 0, "deleted": 0, "skipped_protected": 0, "errors": []}
        ids = [r["id"] for r in dead_rows]
        kres = self.matrix.kick_abnormal_seats(account_ids=ids)
        # Only delete accounts that have no remaining active seats (so last-owner-protected entries aren't orphaned)
        deletable_ids: list[str] = []
        for r in dead_rows:
            rem = [
                s
                for s in self.db.list_seat_credentials(email=r["email"], limit=200, include_secrets=False)
                if s.get("seat_status") != "kicked"
            ]
            if not rem:
                deletable_ids.append(r["id"])
        deleted = self.db.delete_accounts(deletable_ids, skip_running=True) if deletable_ids else 0
        return {
            "kicked": int(kres.get("kicked") or 0),
            "deleted": deleted,
            "skipped_protected": int(kres.get("skipped_protected") or 0),
            "errors": list(kres.get("errors") or [])[:20],
        }

    def push_unpushed_to_sub2(self, *, workspace_id: str = "", cred_ids: list[str] | None = None) -> dict[str, Any]:
        """Push active paid seat_credentials with OAuth to Sub2API (creates new or refreshes existing)."""
        from teamctl.vendor.oauth_protocol import CodexOAuthResult
        from .sub2_bridge import Sub2ApiClient, Sub2ApiConfig, parse_group_ids

        base_url = self.settings.get("SUB2API_API_BASE", "").strip()
        api_key = self.settings.get("SUB2API_API_KEY", "").strip()
        if not base_url or not api_key:
            return {"pushed": 0, "total": 0, "errors": ["未配置 SUB2API_API_BASE 或 SUB2API_API_KEY"]}
        cfg = Sub2ApiConfig(
            api_base=base_url,
            api_key=api_key,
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
        rows = (
            self.db.list_seat_credentials_by_ids(cred_ids, include_secrets=True)
            if cred_ids
            else self.db.list_seat_credentials(workspace_id=workspace_id, status="with_oauth", limit=2000, include_secrets=True)
        )
        health_map = {
            str(a.get("email") or "").strip().casefold(): str(a.get("account_health") or "healthy").strip().lower()
            for a in self.db.list_accounts(filter_mode="all", limit=5000, include_secrets=False, include_logs=False)
        }
        targets = [
            r
            for r in rows
            if r.get("seat_status") == "active"
            and str(r.get("plan_type") or "").strip().lower() != "free"
            and r.get("access_token")
            and r.get("refresh_token")
            and health_map.get(str(r.get("email") or "").strip().casefold(), "healthy") == "healthy"
        ]
        if not targets:
            self.matrix.log("推 Sub2API：没有找到可推送的付费空间 OAuth 凭证")
            return {"pushed": 0, "total": 0, "errors": []}
        workers = max(1, min(5, int(cfg.concurrency or 4), len(targets)))
        self.matrix.log(f"开始并发推送 {len(targets)} 条付费空间 Codex 凭证到 Sub2API（并发 {workers}）...")
        client = Sub2ApiClient(cfg)
        pushed = 0
        errors: list[str] = []
        lock = threading.Lock()

        def _push_one(r: dict[str, Any]) -> None:
            nonlocal pushed
            if self.matrix._stop_event.is_set():
                return
            oauth = CodexOAuthResult(
                email=r["email"],
                access_token=r["access_token"],
                refresh_token=r["refresh_token"],
                id_token=r.get("id_token") or "",
                account_id=r["workspace_id"],
                plan_type=r.get("plan_type") or "team",
                expires_at=r.get("expires_at") or "",
                last_refresh=r.get("last_refresh") or "",
            )
            try:
                existing_s2 = str(r.get("sub2_account_id") or "").strip()
                if existing_s2:
                    client.apply_oauth_credentials(existing_s2, oauth)
                    self.db.upsert_seat_credential(r["email"], r["workspace_id"], sub2_status="active", sub2_error="")
                    self.matrix.log(f"✅ Sub2API 原地更新 #{existing_s2}：{r['email']} ({r['workspace_id'][:8]})")
                else:
                    disp = f"{r['email']} ({r['workspace_id'][:8]})"
                    res = client.create_account_from_oauth_result(oauth, name=disp)
                    new_id = str(res.get("id") or "")
                    self.db.upsert_seat_credential(
                        r["email"],
                        r["workspace_id"],
                        sub2_account_id=new_id,
                        sub2_status="active",
                        sub2_error="",
                    )
                    self.matrix.log(f"✅ Sub2API 新建入池 #{new_id}：{r['email']} ({r['workspace_id'][:8]})")
                with lock:
                    pushed += 1
            except Exception as exc:
                self.db.upsert_seat_credential(r["email"], r["workspace_id"], sub2_status="error", sub2_error=str(exc)[:240])
                with lock:
                    errors.append(f"{r['email']} ({r['workspace_id'][:8]}): {exc}")
                self.matrix.log(f"❌ Sub2API 推送失败 {r['email']} ({r['workspace_id'][:8]})：{str(exc)[:140]}", level="WARNING")

        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(_push_one, targets))
        self.matrix.log(f"🚀 Sub2API 推送完成：成功 {pushed} / 总计 {len(targets)}" + (f" · 失败 {len(errors)}" if errors else ""))
        return {"pushed": pushed, "total": len(targets), "errors": errors[:20]}

    def cleanup_dead_sub2_accounts(self, *, workspace_id: str = "") -> dict[str, Any]:
        """Automatically delete (or disable) Sub2API records belonging to kicked/dead/abnormal accounts."""
        from .sub2_bridge import Sub2ApiClient, Sub2ApiConfig, parse_group_ids

        base_url = self.settings.get("SUB2API_API_BASE", "").strip()
        api_key = self.settings.get("SUB2API_API_KEY", "").strip()
        if not base_url or not api_key:
            return {"cleaned": 0, "total": 0, "errors": []}
        cfg = Sub2ApiConfig(
            api_base=base_url,
            api_key=api_key,
            auth_header=self.settings.get("SUB2API_AUTH_HEADER", "x-api-key"),
            auth_prefix=self.settings.get("SUB2API_AUTH_PREFIX", ""),
            concurrency=self.settings.get_int("SUB2_CONCURRENCY", 3, minimum=1, maximum=20),
            group_ids=tuple(parse_group_ids(self.settings.get("SUB2_GROUP_IDS", ""))),
            timeout=float(self.settings.get_int("SUB2API_TIMEOUT", 20, minimum=5, maximum=120)),
        )
        rows = self.db.list_seat_credentials(workspace_id=workspace_id, limit=5000, include_secrets=False)
        health_map = {
            str(a.get("email") or "").strip().casefold(): str(a.get("account_health") or "healthy").strip().lower()
            for a in self.db.list_accounts(filter_mode="all", limit=5000, include_secrets=False, include_logs=False)
        }
        dead_rows = [
            r
            for r in rows
            if str(r.get("sub2_account_id") or "").strip()
            and (
                str(r.get("seat_status") or "").strip().lower() in {"kicked", "abnormal"}
                or health_map.get(str(r.get("email") or "").strip().casefold(), "healthy") != "healthy"
            )
        ]
        if not dead_rows:
            return {"cleaned": 0, "total": 0, "errors": []}

        client = Sub2ApiClient(cfg)
        cleaned = 0
        errors: list[str] = []
        lock = threading.Lock()
        workers = max(1, min(5, int(cfg.concurrency or 3), len(dead_rows)))
        self.matrix.log(f"🧹 开始自动清理 {len(dead_rows)} 条失效/废号 Sub2API 记录...")

        def _clean_one(r: dict[str, Any]) -> None:
            nonlocal cleaned
            s2_id = str(r.get("sub2_account_id") or "").strip()
            if not s2_id:
                return
            try:
                res = client.delete_account(s2_id)
                action_lbl = "已禁用" if res.get("disabled") else "已删除"
                self.db.upsert_seat_credential(
                    r["email"],
                    r["workspace_id"],
                    sub2_account_id="",
                    sub2_status="deleted" if not res.get("disabled") else "disabled",
                    sub2_error="",
                )
                with lock:
                    cleaned += 1
                self.matrix.log(f"🧹 Sub2API {action_lbl}废号 #{s2_id}：{r['email']} ({r['workspace_id'][:8]})")
            except Exception as exc:
                with lock:
                    errors.append(f"#{s2_id} {r['email']}: {exc}")
                self.matrix.log(f"⚠️ Sub2API 清理废号 #{s2_id} 失败：{str(exc)[:140]}", level="WARNING")

        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(_clean_one, dead_rows))
        return {"cleaned": cleaned, "total": len(dead_rows), "errors": errors[:20]}

    def refresh_expiring_tokens(self, *, workspace_id: str = "", hours_before_expiry: int = 24, concurrency: int = 3) -> dict[str, Any]:
        """Proactively refresh active paid OAuth tokens expiring within hours_before_expiry."""
        from datetime import datetime, timezone

        rows = self.db.list_seat_credentials(workspace_id=workspace_id, status="with_oauth", limit=2000, include_secrets=False)
        now = datetime.now(timezone.utc)
        expiring_ids: list[str] = []
        for r in rows:
            if r.get("seat_status") != "active":
                continue
            if str(r.get("plan_type") or "").strip().lower() == "free":
                continue
            exp_raw = str(r.get("expires_at") or "").strip()
            if not exp_raw:
                continue
            try:
                dt = datetime.fromisoformat(exp_raw.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if (dt - now).total_seconds() <= float(hours_before_expiry) * 3600.0:
                    expiring_ids.append(str(r["id"]))
            except Exception:
                continue
        if not expiring_ids:
            return {"refreshed": 0, "attempted": 0}
        self.matrix.log(f"🔄 检测到 {len(expiring_ids)} 个临近过期 OAuth 凭证，自动提前续期...")
        res = self.matrix.harvest_matrix_credentials(
            workspace_id=workspace_id,
            cred_ids=expiring_ids,
            refresh_all=True,
            concurrency=concurrency,
        )
        return {"refreshed": int(res.get("harvested") or 0), "attempted": len(expiring_ids)}

    def run_full(
        self,
        *,
        allow_cross_join: bool = True,
        rebind_2fa: bool | None = None,
        kick_on_quota_exhausted: bool = False,
        auto_sub2: bool = False,
        concurrency: int = 3,
        workspace_id: str = "",
        ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Execute the full 5-phase seat-maximization convergence loop."""
        if not self._run_lock.acquire(blocking=False):
            return {"ok": False, "busy": True, "status": self.status()}

        do_rebind = self.settings.get_bool("AUTO_REBIND_2FA", False) if rebind_2fa is None else bool(rebind_2fa)
        self.matrix._stop_event.clear()
        self._set_state(
            active=True,
            phase="probe",
            phase_index=1,
            phase_total=5,
            message="① 探活查席位（默认不换2FA）...",
            last_error="",
        )
        try:
            # Phase 0: Self-heal dynamic Owner entries before touching any workspace
            self.matrix.owner_pool.reconcile_entries()
            # Phase 1: Probe & Discover paid workspaces
            p1 = self.matrix.discover_and_group_accounts(ids or None, rebind_2fa=do_rebind, concurrency=concurrency)
            if self.matrix._stop_event.is_set():
                return self._finish_cancelled()

            # Phase 2: Handover any known donor (oauth_blocked) workspaces -> healthy workers & exit
            self._set_state(phase="handover", phase_index=2, message="② 中转号换血交接与退位腾坑...")
            p2 = self.matrix.handover_oauth_blocked_seats(workspace_id=workspace_id, concurrency=concurrency)
            if self.matrix._stop_event.is_set():
                return self._finish_cancelled()

            # Phase 2.5: Auto-clear stale pending invites blocking free seats on online workspaces
            try:
                from .team_bridge import mother_clear_pending_invites

                seen_ws: set[str] = set()
                for snap in self.db.list_mother_snapshots():
                    if self.matrix._stop_event.is_set():
                        break
                    wid_s = str(snap.get("account_id") or "").strip()
                    if not wid_s or wid_s in seen_ws:
                        continue
                    if workspace_id and wid_s != workspace_id:
                        continue
                    if int(snap.get("pending_invites") or 0) <= 0:
                        continue
                    if str(snap.get("token_status") or "").lower() != "valid":
                        continue
                    seen_ws.add(wid_s)
                    try:
                        mother_clear_pending_invites(
                            str(snap["profile"]),
                            self.settings,
                            router=self.matrix.proxy_router,
                            db=self.db,
                        )
                    except Exception:
                        pass
            except Exception:
                pass

            # Phase 3: Greedily fill every remaining free seat (workers first, load-balanced)
            self._set_state(phase="fill", phase_index=3, message="③ 全局贪心拉满空余席位（产能号优先）...")
            p3 = self.matrix.fill_workspace_seats(
                [workspace_id] if workspace_id else None,
                allow_cross_join=allow_cross_join,
                concurrency=concurrency,
            )
            if self.matrix._stop_event.is_set():
                return self._finish_cancelled()

            # Phase 4: Harvest Codex OAuth for all paid seats (SMS if needed)
            self._set_state(phase="harvest", phase_index=4, message="④ 收割全空间 Codex OAuth 凭证（遇手机自动接码）...")
            p4 = self.matrix.harvest_matrix_credentials(
                workspace_id=workspace_id,
                check_quota=False,
                concurrency=concurrency,
            )

            # Feedback loop: if Phase 4 newly discovered any donor (email_otp_required), immediately hand over & refill
            p2_extra = {"handed_over": 0, "invited": 0, "exited": 0}
            if not self.matrix._stop_event.is_set() and int(p4.get("abnormal") or 0) > 0:
                self._set_state(phase="handover", phase_index=4, message="④→② 发现新无法接码中转号，自动换血交接并补位...")
                p2_extra = self.matrix.handover_oauth_blocked_seats(workspace_id=workspace_id, concurrency=concurrency)
                if int(p2_extra.get("invited") or 0) > 0 and not self.matrix._stop_event.is_set():
                    p4_extra = self.matrix.harvest_matrix_credentials(
                        workspace_id=workspace_id,
                        check_quota=False,
                        concurrency=concurrency,
                    )
                    p4["harvested"] = int(p4.get("harvested") or 0) + int(p4_extra.get("harvested") or 0)

            if self.matrix._stop_event.is_set():
                return self._finish_cancelled()

            # Phase 5: Probe 5h/7d quotas across all active paid seats
            self._set_state(phase="quota", phase_index=5, message="⑤ 检测全空间 5h / 7d 实时 Codex 额度...")
            p5 = self.matrix.probe_matrix_quotas(workspace_id=workspace_id, concurrency=concurrency)

            if kick_on_quota_exhausted and not self.matrix._stop_event.is_set():
                self.matrix.heal_and_replace_abnormal(
                    workspace_id=workspace_id,
                    kick_on_quota_exhausted=True,
                    backfill=True,
                    allow_cross_join=allow_cross_join,
                    concurrency=concurrency,
                )

            pushed_sub2 = 0
            cleaned_sub2 = 0
            if self.settings.get_bool("AUTO_DELETE_DEAD_SUB2", True) and not self.matrix._stop_event.is_set():
                c_res = self.cleanup_dead_sub2_accounts(workspace_id=workspace_id)
                cleaned_sub2 = int(c_res.get("cleaned") or 0)
            if auto_sub2 and not self.matrix._stop_event.is_set():
                self._set_state(phase="sub2", phase_index=5, message="⑤+ 正在自动推送付费空间凭证到 Sub2API...")
                s2_res = self.push_unpushed_to_sub2(workspace_id=workspace_id)
                pushed_sub2 = int(s2_res.get("pushed") or 0)

            handed = int(p2.get("handed_over") or 0) + int(p2_extra.get("handed_over") or 0)
            exited = int(p2.get("exited") or 0) + int(p2_extra.get("exited") or 0)
            joined = int(p3.get("joined") or 0) + int(p2.get("invited") or 0) + int(p2_extra.get("invited") or 0)
            summary = (
                f"探活 {p1.get('logged_in', 0)} · 空间 {p1.get('workspaces_found', 0)} · "
                f"换血退位 {handed}/{exited} · 拉满 {joined} · 取凭证 {p4.get('harvested', 0)} · 测额 {p5.get('checked', 0)}"
                + (f" · 清Sub2废号 {cleaned_sub2}" if cleaned_sub2 else "")
                + (f" · 推Sub2 {pushed_sub2}" if auto_sub2 else "")
            )
            self._set_state(
                active=False,
                phase="idle",
                phase_index=0,
                message=summary,
                last_summary=summary,
                last_run_at=utc_now(),
            )
            return {
                "ok": True,
                "probe": p1,
                "handover": p2,
                "handover_feedback": p2_extra,
                "fill": p3,
                "harvest": p4,
                "quota": p5,
                "summary": summary,
            }
        except Exception as exc:
            self._set_state(active=False, phase="error", phase_index=0, last_error=str(exc)[:260], message=f"收敛引擎异常: {exc}")
            raise
        finally:
            self._run_lock.release()

    def _finish_cancelled(self) -> dict[str, Any]:
        msg = "收敛任务已手动停止"
        self._set_state(active=False, phase="idle", phase_index=0, message=msg, last_summary=msg)
        return {"ok": True, "cancelled": True, "summary": msg}
