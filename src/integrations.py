"""Autonomous ecosystem integrations for GPT Team Manager:
1. Stale Pending-Invite auto-reclamation (frees blocked seats).
2. Auto-sync healthy 2FA materials to Codex OAuth Porter (5030).
3. Auto-restock fresh accounts from ChatGPT Session Fetcher (5020) when healthy pool drops below watermark.
4. Workspace expiry warning & downgraded/deactivated workspace auto-decommission + Sub2API purge.
5. Daily rolling online SQLite + config.json hot backup.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

from curl_cffi import requests as cffi_requests

from teamctl import config as team_config
from .config import Settings
from .db import AccountDB
from .notifier import WebhookNotifier
from .team_bridge import list_configured_mothers, mother_clear_pending_invites


_INVITE_FIRST_SEEN_LOCK = threading.Lock()
_INVITE_FIRST_SEEN: dict[tuple[str, str], float] = {}
_LAST_5030_SYNC_HASH_LOCK = threading.Lock()
_LAST_5030_SYNC_HASH: str = ""


def _parse_iso_ts(raw: Any) -> float | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        if s.isdigit():
            val = float(s)
            return val / 1000.0 if val > 1e12 else val
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def cleanup_stale_pending_invites(
    settings: Settings,
    db: AccountDB,
    *,
    router: Any = None,
    max_age_minutes: int = 10,
    clear_fn: Callable[..., dict[str, Any]] | None = None,
    log_fn: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Revoke pending invites that belong to dead/abnormal accounts or have been pending longer than max_age_minutes."""
    log = log_fn or (lambda _m, _l="INFO": None)
    clear_invites = clear_fn or mother_clear_pending_invites
    now = time.time()
    max_age_sec = max(60.0, float(max_age_minutes) * 60.0)

    abnormal_emails = {
        str(a.get("email") or "").strip().casefold()
        for a in db.list_accounts(filter_mode="all", limit=5000, include_secrets=False, include_logs=False)
        if str(a.get("account_health") or "healthy").strip().lower() != "healthy"
    }

    mothers = list_configured_mothers(settings)
    snaps = {str(s.get("profile") or ""): s for s in db.list_mother_snapshots()}
    seen_ws: set[str] = set()
    active_keys: set[tuple[str, str]] = set()
    total_revoked = 0
    touched_ws: list[str] = []
    errors: list[str] = []

    for m in mothers:
        if not m.get("enabled", True):
            continue
        prof = str(m.get("profile") or "").strip()
        snap = snaps.get(prof) or {}
        wid = str(m.get("account_id") or snap.get("account_id") or "").strip()
        if not prof or not wid or wid in seen_ws:
            continue
        seen_ws.add(wid)
        invites = snap.get("invites") or []
        if not invites:
            continue

        stale_emails: list[str] = []
        for inv in invites:
            if not isinstance(inv, dict):
                continue
            em = str(inv.get("email_address") or inv.get("email") or "").strip().casefold()
            if not em:
                continue
            key = (wid, em)
            active_keys.add(key)
            if em in abnormal_emails:
                stale_emails.append(em)
                continue
            created_ts = _parse_iso_ts(inv.get("created_time") or inv.get("created_at"))
            if created_ts is None:
                with _INVITE_FIRST_SEEN_LOCK:
                    created_ts = _INVITE_FIRST_SEEN.setdefault(key, now)
            if (now - created_ts) >= max_age_sec:
                stale_emails.append(em)

        if not stale_emails:
            continue
        try:
            res = clear_invites(prof, settings, router=router, db=db, emails=stale_emails)
            revoked = int(res.get("revoked") or res.get("cleared") or len(stale_emails))
            total_revoked += revoked
            touched_ws.append(wid)
            log(f"🧹 自动撤销空间 {wid[:8]} 的 {revoked} 条超时/异常待接邀请：{', '.join(stale_emails[:5])}", "INFO")
        except Exception as exc:
            errors.append(f"{wid[:8]}: {exc}")
            log(f"⚠️ 撤销空间 {wid[:8]} 待接邀请失败：{str(exc)[:140]}", "WARNING")

    with _INVITE_FIRST_SEEN_LOCK:
        for k in list(_INVITE_FIRST_SEEN.keys()):
            if k not in active_keys:
                _INVITE_FIRST_SEEN.pop(k, None)

    return {"revoked": total_revoked, "workspaces": touched_ws, "errors": errors}


def _login_local_service(sess: Any, base_url: str, password: str, timeout: float = 12.0) -> None:
    pwd = str(password or "").strip()
    if not pwd:
        return
    try:
        sess.post(f"{base_url}/login", data={"password": pwd}, timeout=timeout)
    except Exception:
        pass


def sync_materials_to_porter5030(
    settings: Settings,
    db: AccountDB,
    *,
    force: bool = False,
    http_session: Any = None,
    log_fn: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Incrementally push healthy account materials (email----password----totp) to 5030 Codex OAuth Porter."""
    global _LAST_5030_SYNC_HASH
    log = log_fn or (lambda _m, _l="INFO": None)
    base_url = settings.get("PORTER_5030_BASE", "").strip().rstrip("/")
    if not base_url:
        return {"ok": False, "skipped": True, "synced": 0, "reason": "unconfigured"}

    accs = db.list_accounts(filter_mode="all", limit=5000, include_secrets=True, include_logs=False)
    lines: list[str] = []
    for a in accs:
        if str(a.get("account_health") or "healthy").strip().lower() != "healthy":
            continue
        em = str(a.get("email") or "").strip().casefold()
        pw = str(a.get("password") or "").strip()
        totp = str(a.get("totp_secret") or "").strip()
        if em and pw and totp:
            lines.append(f"{em}----{pw}----{totp}")
    lines.sort()
    if not lines:
        return {"ok": True, "skipped": True, "synced": 0}

    digest = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()
    with _LAST_5030_SYNC_HASH_LOCK:
        if not force and digest == _LAST_5030_SYNC_HASH:
            return {"ok": True, "skipped": True, "synced": 0, "reason": "unchanged"}

    sess = http_session or cffi_requests.Session()
    pwd = settings.get("PORTER_5030_PASSWORD", settings.get("WEBUI_PASSWORD", "")).strip()
    _login_local_service(sess, base_url, pwd)
    try:
        resp = sess.post(f"{base_url}/api/accounts/import", json={"text": "\n".join(lines)}, timeout=15.0)
        status = int(getattr(resp, "status_code", 0) or 0)
        if 200 <= status < 300:
            with _LAST_5030_SYNC_HASH_LOCK:
                _LAST_5030_SYNC_HASH = digest
            data = {}
            try:
                data = resp.json() if callable(getattr(resp, "json", None)) else {}
            except Exception:
                data = {}
            added = int(data.get("added") or data.get("imported") or 0)
            updated = int(data.get("updated") or 0)
            if added or updated:
                log(f"🔁 已同步 {len(lines)} 条健康号 2FA 素材至 5030（新增 {added} · 更新 {updated}）", "INFO")
            return {"ok": True, "synced": len(lines), "added": added, "updated": updated}
        return {"ok": False, "error": f"5030 HTTP {status}: {str(getattr(resp, 'text', ''))[:160]}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:200]}


def restock_from_fetcher5020(
    settings: Settings,
    db: AccountDB,
    *,
    max_pull: int = 3,
    mark_exported: bool = True,
    http_session: Any = None,
    log_fn: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Pull fresh unexported healthy account materials from 5020 and import into 5040."""
    log = log_fn or (lambda _m, _l="INFO": None)
    base_url = settings.get("FETCHER_5020_BASE", "").strip().rstrip("/")
    if not base_url:
        return {"ok": False, "skipped": True, "imported": 0, "reason": "unconfigured"}

    existing_emails = {
        str(a.get("email") or "").strip().casefold()
        for a in db.list_accounts(filter_mode="all", limit=5000, include_secrets=False, include_logs=False)
    }
    sess = http_session or cffi_requests.Session()
    pwd = settings.get("FETCHER_5020_PASSWORD", settings.get("WEBUI_PASSWORD", "")).strip()
    _login_local_service(sess, base_url, pwd)
    try:
        resp = sess.get(f"{base_url}/api/accounts?filter=all&state=unexported", timeout=15.0)
        status = int(getattr(resp, "status_code", 0) or 0)
        if not (200 <= status < 300):
            return {"ok": False, "imported": 0, "error": f"5020 HTTP {status}"}
        payload = resp.json() if callable(getattr(resp, "json", None)) else {}
        rows = payload.get("accounts") if isinstance(payload, dict) else []
        candidates: list[dict[str, Any]] = []
        for r in rows or []:
            if not isinstance(r, dict):
                continue
            em = str(r.get("email") or "").strip().casefold()
            if not em or em in existing_emails:
                continue
            if str(r.get("status") or "").strip().lower() == "failed":
                continue
            candidates.append(r)
            if len(candidates) >= max(1, int(max_pull)):
                break
        if not candidates:
            return {"ok": True, "imported": 0, "reason": "no_new_candidates"}

        lines: list[str] = []
        exported_ids: list[str] = []
        for c in candidates:
            cid = str(c.get("id") or "").strip()
            if not cid:
                continue
            m_resp = sess.get(f"{base_url}/api/accounts/{cid}/material", timeout=12.0)
            if int(getattr(m_resp, "status_code", 0) or 0) != 200:
                continue
            m_data = m_resp.json() if callable(getattr(m_resp, "json", None)) else {}
            line = str(m_data.get("line") or "").strip()
            if line and "----" in line:
                lines.append(line)
                exported_ids.append(cid)
        if not lines:
            return {"ok": True, "imported": 0, "reason": "no_valid_materials"}

        imp = db.import_lines("\n".join(lines), target_mother="auto", overwrite_secrets=False)
        added = int(imp.get("added") or 0)
        if mark_exported and exported_ids and added > 0:
            try:
                sess.post(f"{base_url}/api/accounts/mark-exported", json={"account_ids": exported_ids}, timeout=10.0)
            except Exception:
                pass
        if added > 0:
            log(f"📦 已从 5020 自动补货 {added} 个健康账号入池", "INFO")
        return {"ok": True, "imported": added, "fetched": len(lines)}
    except Exception as exc:
        return {"ok": False, "imported": 0, "error": str(exc)[:200]}


def check_workspace_expiry_and_downgrade(
    settings: Settings,
    db: AccountDB,
    reconciler: Any = None,
    notifier: WebhookNotifier | None = None,
    *,
    warn_days: int = 3,
    log_fn: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Detect downgraded/deactivated workspaces (auto-decommission + Sub2 cleanup) and expiring workspaces (Webhook warning)."""
    log = log_fn or (lambda _m, _l="INFO": None)
    now = time.time()
    warn_sec = max(1.0, float(warn_days)) * 86400.0
    cfg = team_config.load_all() or {}
    cfg_accs = cfg.get("accounts") if isinstance(cfg.get("accounts"), dict) else {}
    snaps = {str(s.get("profile") or ""): s for s in db.list_mother_snapshots()}

    decommissioned: list[str] = []
    expiring_soon: list[str] = []
    changed = False

    ws_checked: set[str] = set()
    for prof, pval in list(cfg_accs.items()):
        if not isinstance(pval, dict) or not bool(pval.get("enabled", True)):
            continue
        snap = snaps.get(prof) or {}
        wid = str(pval.get("account_id") or snap.get("account_id") or "").strip()
        if not wid or wid in ws_checked:
            continue
        ws_checked.add(wid)

        plan = str(snap.get("plan_type") or pval.get("plan_type") or "").strip().lower()
        is_deactivated = bool(snap.get("is_deactivated") or pval.get("is_deactivated"))
        if plan == "free" or is_deactivated:
            for p_k, p_v in cfg_accs.items():
                if isinstance(p_v, dict) and str(p_v.get("account_id") or "").strip() == wid and bool(p_v.get("enabled", True)):
                    p_v["enabled"] = False
                    changed = True
            for c in db.list_seat_credentials(workspace_id=wid, limit=200, include_secrets=False):
                if str(c.get("seat_status") or "").lower() == "active":
                    db.upsert_seat_credential(c["email"], wid, seat_status="abnormal", last_error="workspace_downgraded")
            if reconciler is not None and settings.get_bool("AUTO_DELETE_DEAD_SUB2", True):
                try:
                    reconciler.cleanup_dead_sub2_accounts(workspace_id=wid)
                except Exception:
                    pass
            decommissioned.append(wid)
            msg = f"空间 {wid[:8]} 已降级/失效 (plan={plan or 'deactivated'})，已自动停用入口并清理 Sub2API 凭证"
            log(f"🛑 {msg}", "WARNING")
            if notifier is not None:
                notifier.notify("Team 空间失效自动下线", msg, level="error", dedup_key=f"ws_dead:{wid}", cooldown_seconds=3600.0)
            continue

        exp_raw = snap.get("active_until") or snap.get("subscription_active_until") or pval.get("active_until")
        exp_ts = _parse_iso_ts(exp_raw)
        if exp_ts is not None and 0 < (exp_ts - now) <= warn_sec:
            days_left = round((exp_ts - now) / 86400.0, 1)
            expiring_soon.append(wid)
            msg = f"空间 {wid[:8]} 订阅将在 {days_left} 天后到期 ({exp_raw})，请及时续费或准备替补空间"
            log(f"⏰ {msg}", "WARNING")
            if notifier is not None:
                notifier.notify("Team 空间即将到期预警", msg, level="warning", dedup_key=f"ws_exp:{wid}", cooldown_seconds=43200.0)

    if changed:
        cfg["accounts"] = cfg_accs
        team_config.save_all(cfg)

    return {"decommissioned": decommissioned, "expiring_soon": expiring_soon}


def backup_database_and_config(
    settings: Settings,
    *,
    retain_days: int = 7,
    log_fn: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Perform an online SQLite hot backup of state.db + copy of teamctl config.json with rolling retention."""
    log = log_fn or (lambda _m, _l="INFO": None)
    backup_dir = Path(settings.data_dir) / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    day_tag = datetime.now().strftime("%Y%m%d")
    db_dst = backup_dir / f"state_{day_tag}.db"
    cfg_dst = backup_dir / f"config_{day_tag}.json"

    src_db = Path(settings.db_path)
    if src_db.is_file():
        src_conn = sqlite3.connect(str(src_db), timeout=15.0)
        dst_conn = sqlite3.connect(str(db_dst))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

    cfg_src = Path(team_config.CONFIG_FILE)
    if cfg_src.is_file():
        shutil.copy2(cfg_src, cfg_dst)

    cutoff = time.time() - max(1, int(retain_days)) * 86400.0
    pruned = 0
    for f in backup_dir.iterdir():
        if not f.is_file():
            continue
        if f.name.startswith(("state_", "config_")) and f.stat().st_mtime < cutoff:
            try:
                f.unlink()
                pruned += 1
            except OSError:
                pass

    log(f"💾 已完成每日在线热备：{db_dst.name}" + (f"（已清理 {pruned} 个过期备份）" if pruned else ""), "INFO")
    return {
        "ok": True,
        "db_backup": str(db_dst) if db_dst.is_file() else "",
        "config_backup": str(cfg_dst) if cfg_dst.is_file() else "",
        "pruned": pruned,
    }


def is_within_offpeak_window(window_str: str, now_dt: datetime | None = None) -> bool:
    """Return True if now_dt falls within HH:MM-HH:MM window (empty string = always allowed)."""
    raw = str(window_str or "").strip()
    if not raw or "-" not in raw:
        return True
    try:
        start_s, end_s = [p.strip() for p in raw.split("-", 1)]
        sh, sm = [int(x) for x in start_s.split(":", 1)]
        eh, em = [int(x) for x in end_s.split(":", 1)]
        if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
            return True
        dt = now_dt or datetime.now()
        cur_m = dt.hour * 60 + dt.minute
        start_m = sh * 60 + sm
        end_m = eh * 60 + em
        if start_m == end_m:
            return True
        if start_m < end_m:
            return start_m <= cur_m < end_m
        # Overnight window (e.g. 23:00-06:00)
        return cur_m >= start_m or cur_m < end_m
    except Exception:
        return True


def retry_cooled_donor_accounts(
    settings: Settings,
    db: AccountDB,
    matrix_engine: Any,
    *,
    cooldown_hours: float = 24.0,
    max_probe: int = 2,
    log_fn: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Low-frequency probe of email_otp_required donor accounts after cooldown_hours; restores healthy ones."""
    log = log_fn or (lambda _m, _l="INFO": None)
    now = time.time()
    min_age_sec = max(0.0, float(cooldown_hours)) * 3600.0
    accs = db.list_accounts(filter_mode="all", limit=2000, include_secrets=True, include_logs=False)

    candidates: list[dict[str, Any]] = []
    for a in accs:
        if str(a.get("account_health") or "").strip().lower() != "abnormal":
            continue
        if str(a.get("error_code") or "").strip().lower() != "email_otp_required":
            continue
        if not a.get("password") or not a.get("totp_secret"):
            continue
        upd_ts = _parse_iso_ts(a.get("updated_at"))
        if upd_ts is not None and (now - upd_ts) < min_age_sec:
            continue
        candidates.append(a)
        if len(candidates) >= max(1, int(max_probe)):
            break

    if not candidates:
        return {"probed": 0, "recovered": 0}

    recovered = 0
    for acc in candidates:
        em = str(acc.get("email") or "").strip().casefold()
        try:
            proxy = matrix_engine._pick_proxy() if hasattr(matrix_engine, "_pick_proxy") else ""
            res = matrix_engine._login_discover_fn(
                email=em,
                password=acc["password"],
                totp_secret=acc["totp_secret"],
                proxy=proxy,
            )
            web_tok = str((res or {}).get("access_token") or "").strip()
            db.update_fields(
                acc["id"],
                account_health="healthy",
                status="success",
                error_code="",
                login_ok=1,
                web_access_token=web_tok or acc.get("web_access_token") or "",
                message="中转号冷静期复查通过，已自动恢复为健康产能号",
            )
            recovered += 1
            log(f"🌱 中转号冷静期复查恢复：{em} 已解除邮箱风控，转回健康产能号", "INFO")
        except Exception as exc:
            # Touch updated_at so it waits another cooldown_hours before next probe
            db.update_fields(acc["id"], message=f"中转号冷静期复查仍受限: {str(exc)[:120]}")

    return {"probed": len(candidates), "recovered": recovered}
