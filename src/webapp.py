"""Flask WebUI + REST API + SSE application for GPT Team Manager."""
from __future__ import annotations

import csv
import hmac
import io
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

try:
    import orjson as _orjson

    def _dumps_str(obj: Any) -> str:
        return _orjson.dumps(obj).decode("utf-8")
except Exception:

    def _dumps_str(obj: Any) -> str:
        return json.dumps(obj, ensure_ascii=False)

from flask import (
    Flask,
    Response,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    stream_with_context,
    url_for,
)

from teamctl import authflow, config as team_config, jwtinfo
from teamctl.proxy_chain import ProxyChainManager
from teamctl.proxy_router import parse_proxy_pool, probe_proxies


def _parse_upstream_text(raw: str) -> list[str]:
    out: list[str] = []
    for line in str(raw or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s not in out:
            out.append(s)
    return out
from teamctl.vendor.totp import current_totp

from .auto_manager import AutoManager
from .config import Settings
from .db import AccountDB
from .matrix_engine import MatrixEngine
from .rebind_service import remaining_seconds
from .reconciler import SeatReconciler
from .scheduler import TeamBatchScheduler
from .sms_bridge import SmsReceiverClient
from .sub2_bridge import Sub2ApiClient, build_codex_auth_bundle, build_sub2api_export_payload, parse_group_ids
from teamctl.vendor.oauth_protocol import CodexOAuthResult
from .team_bridge import (
    build_workspaces_summary,
    delete_mothers,
    import_mothers_text,
    list_configured_mothers,
    mother_clear_pending_invites,
    mother_invite_member,
    mother_kick_member,
    mother_promote_all,
    refresh_or_login_mother,
    sync_mother_snapshot,
    update_mothers_flags,
)

_MAX_SSE_CLIENTS = 6
_SSE_MAX_SECONDS = 45.0


def create_app(
    settings: Settings,
    *,
    db: AccountDB | None = None,
    scheduler: TeamBatchScheduler | None = None,
    proxy_chain: ProxyChainManager | None = None,
    auto_manager: AutoManager | None = None,
    matrix_engine: MatrixEngine | None = None,
    start_proxy_chain: bool = True,
    start_auto_manager: bool = True,
) -> Flask:
    pkg_root = settings.project_root
    app = Flask(
        __name__,
        template_folder=str(pkg_root / "templates"),
        static_folder=str(pkg_root / "static"),
    )
    secret_key = settings.get("FLASK_SECRET_KEY", "").strip()
    if not secret_key:
        sk_file = settings.data_dir / ".flask_secret"
        try:
            sk_file.parent.mkdir(parents=True, exist_ok=True)
            if sk_file.exists():
                secret_key = sk_file.read_text(encoding="utf-8").strip()
            if not secret_key:
                import secrets as _sec

                secret_key = _sec.token_hex(32)
                sk_file.write_text(secret_key, encoding="utf-8")
        except Exception:
            import secrets as _sec

            secret_key = _sec.token_hex(32)
    app.secret_key = secret_key
    app.config["JSON_AS_ASCII"] = False
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

    @app.errorhandler(Exception)
    def _handle_unexpected_error(exc: Exception):
        from werkzeug.exceptions import HTTPException

        if isinstance(exc, HTTPException):
            if (request.path or "").startswith("/api/"):
                return jsonify({"ok": False, "error": exc.description or exc.name}), exc.code or 500
            return exc
        if (request.path or "").startswith("/api/"):
            return jsonify({"ok": False, "error": f"服务器内部异常: {type(exc).__name__}: {exc}"}), 500
        raise exc

    store = db or AccountDB(settings.db_path)
    store.recover_interrupted_state()
    chain = proxy_chain or ProxyChainManager(settings.proxy_chain_path)
    if start_proxy_chain:
        try:
            chain.start_from_config()
        except Exception:
            pass
    runner = scheduler or TeamBatchScheduler(settings, store)
    matrix = matrix_engine or MatrixEngine(settings, store, proxy_router=runner.proxy_router)
    reconciler = SeatReconciler(settings, store, matrix)
    auto_mgr = auto_manager or AutoManager(
        settings,
        store,
        runner,
        matrix_engine=matrix,
        reconciler=reconciler,
        start_thread=start_auto_manager,
    )

    @app.after_request
    def _security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        return resp
    sse_lock = threading.Lock()
    sse_active = {"count": 0}

    def _is_api_token_valid() -> bool:
        configured = settings.get("API_TOKEN", "").strip()
        if not configured:
            return False
        auth = str(request.headers.get("Authorization") or "").strip()
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else str(request.headers.get("X-API-Key") or "").strip()
        return bool(token) and hmac.compare_digest(token, configured)

    @app.before_request
    def _guard_auth():
        path = request.path or "/"
        if path == "/health" or path.startswith("/static/"):
            return None
        password = settings.get("WEBUI_PASSWORD", "").strip()
        if not password:
            return None
        if path == "/login":
            return None
        if session.get("webui_authed") is True:
            return None
        if path.startswith("/api/") and _is_api_token_valid():
            return None
        if path.startswith("/api/"):
            return jsonify({"ok": False, "error": "Unauthorized"}), 401
        return redirect(url_for("login_page"))

    def _mothers_payload() -> list[dict[str, Any]]:
        snaps = {s["profile"]: s for s in store.list_mother_snapshots()}
        ws_meta = store.list_workspaces_meta()
        out: list[dict[str, Any]] = []
        for cfg in list_configured_mothers(settings):
            prof = cfg["profile"]
            snap = snaps.get(prof) or {}
            merged = {**snap, **cfg}
            merged["profile"] = prof
            merged["protected"] = bool(cfg.get("protected", True))
            merged["enabled"] = bool(cfg.get("enabled", True))
            wid = str(merged.get("account_id") or "").strip()
            meta = ws_meta.get(wid) or {}
            merged["workspace_alias"] = str(meta.get("alias") or "")
            merged["workspace_note"] = str(meta.get("note") or "")
            merged.setdefault("members", [])
            merged.setdefault("invites", [])
            out.append(merged)
        return out

    def _workspaces_payload(mothers: list[dict[str, Any]] | None = None) -> tuple[list[dict[str, Any]], dict[str, int]]:
        m_list = mothers if mothers is not None else _mothers_payload()
        return build_workspaces_summary(m_list, store.list_workspaces_meta())

    def _build_state_payload(filter_mode: str = "all", search: str = "", workspace: str = "") -> dict[str, Any]:
        from .core import classify_account_state

        mothers = _mothers_payload()
        workspaces, ws_stats = _workspaces_payload(mothers)
        v2_state_filter = filter_mode[6:] if str(filter_mode).startswith("state_") else ""
        db_filter = "all" if v2_state_filter else filter_mode
        accounts = store.list_accounts(
            filter_mode=db_filter,
            search=search,
            workspace_id=workspace,
            limit=500,
            include_logs=False,
        )
        all_creds = store.list_seat_credentials(limit=2000, include_secrets=False)
        creds_by_email: dict[str, list[dict[str, Any]]] = {}
        all_pool_rows = store.list_accounts(filter_mode="all", limit=2000, include_logs=False)
        v2_counts = {"total": len(all_pool_rows), "active": 0, "donor": 0, "new": 0, "dead": 0}
        pool_kinds: dict[str, str] = {}
        for r in all_pool_rows:
            st = classify_account_state(r)
            v2_counts[st] = v2_counts.get(st, 0) + 1
            em_r = str(r.get("email") or "").strip().lower()
            if em_r:
                pool_kinds[em_r] = "worker" if st == "active" else ("donor" if st == "donor" else ("dead" if st == "dead" else "pending"))
        worker_emails = {em for em, k in pool_kinds.items() if k == "worker"}
        for w in workspaces:
            mems = w.get("members") or []
            w["worker_seat_count"] = sum(
                1 for mem in mems if str(mem.get("email") or "").strip().lower() in worker_emails
            )
        for c in all_creds:
            if c.get("seat_status") == "kicked":
                continue
            em = str(c.get("email") or "").strip().lower()
            if em:
                creds_by_email.setdefault(em, []).append(c)
        for acc in accounts:
            acc["v2_state"] = classify_account_state(acc)
            acc["seat_creds"] = creds_by_email.get(str(acc.get("email") or "").strip().lower(), [])
        if v2_state_filter:
            accounts = [a for a in accounts if a.get("v2_state") == v2_state_filter]
        _state_rank = {"active": 0, "new": 1, "donor": 2, "dead": 3}
        accounts.sort(key=lambda a: (_state_rank.get(str(a.get("v2_state") or ""), 9), str(a.get("email") or "")))
        matrix_creds = (
            [c for c in all_creds if str(c.get("workspace_id") or "") == workspace]
            if workspace
            else all_creds[:1000]
        )
        return {
            "ok": True,
            "version": store.version(),
            "stats": store.stats(),
            "v2_counts": v2_counts,
            "batch": runner.batch_state(),
            "auto_manage": auto_mgr.status(),
            "mothers": mothers,
            "workspaces": workspaces,
            "workspace_stats": ws_stats,
            "accounts": accounts,
            "pool_kinds": pool_kinds,
            "matrix": matrix.status(),
            "reconciler": reconciler.status(),
            "matrix_stats": store.seat_credential_stats(),
            "matrix_credentials": matrix_creds,
            "proxies": runner.proxy_router.snapshot(settings.proxy_pool()),
            "filter": filter_mode,
            "search": search,
            "workspace": workspace,
            "sms_configured": bool(settings.get("SMS_API_BASE", "http://127.0.0.1:5015").strip()),
            "sub2_configured": bool(settings.get("SUB2API_API_BASE", "").strip() and settings.get("SUB2API_API_KEY", "").strip()),
        }

    _state_cache_lock = threading.Lock()
    _state_cache: dict[tuple[str, str, str], tuple[int, tuple[Any, ...], str]] = {}

    def _build_state_json_str(filter_mode: str = "all", search: str = "", workspace: str = "") -> str:
        ver = store.version()
        batch = runner.batch_state()
        am = auto_mgr.status()
        mx = matrix.status()
        rec = reconciler.status()
        px_snap = runner.proxy_router.snapshot(settings.proxy_pool())
        b_sig = (
            bool(batch.get("active")),
            int(batch.get("completed") or 0),
            int(batch.get("total") or 0),
            str(batch.get("status") or ""),
            bool(am.get("enabled")),
            bool(am.get("running_cycle")),
            str(am.get("last_run_at") or ""),
            bool(mx.get("active")),
            str(mx.get("phase") or ""),
            str(mx.get("message") or ""),
            str(mx.get("last_error") or ""),
            str(mx.get("last_run_at") or ""),
            bool(rec.get("active")),
            int(rec.get("phase_index") or 0),
            str(rec.get("message") or ""),
            tuple((p["healthy"], p["successes"], p["failures"], p["latency_ms"]) for p in px_snap),
            bool(settings.get("SMS_API_BASE", "http://127.0.0.1:5015").strip()),
            bool(settings.get("SUB2API_API_BASE", "").strip() and settings.get("SUB2API_API_KEY", "").strip()),
        )
        ck = (filter_mode, search, workspace)
        with _state_cache_lock:
            cached = _state_cache.get(ck)
            if cached is not None and cached[0] == ver and cached[1] == b_sig:
                return cached[2]
        encoded = _dumps_str(_build_state_payload(filter_mode, search, workspace))
        with _state_cache_lock:
            if len(_state_cache) > 16:
                _state_cache.clear()
            _state_cache[ck] = (ver, b_sig, encoded)
        return encoded

    @app.route("/login", methods=["GET", "POST"])
    def login_page():
        password = settings.get("WEBUI_PASSWORD", "").strip()
        if not password:
            return redirect(url_for("index_page"))
        error = ""
        if request.method == "POST":
            body = request.get_json(silent=True) or {}
            pwd = str(body.get("password") or request.form.get("password") or "").strip()
            if hmac.compare_digest(pwd, password):
                session["webui_authed"] = True
                if request.is_json:
                    return jsonify({"ok": True})
                return redirect(url_for("index_page"))
            error = "访问密码错误"
            if request.is_json:
                return jsonify({"ok": False, "error": error}), 401
        return render_template("login.html", error=error)

    @app.route("/logout", methods=["POST"])
    def logout_page():
        session.pop("webui_authed", None)
        return redirect(url_for("login_page"))

    @app.route("/health")
    def health():
        from teamctl.vendor import sentinel as _sentinel

        st = store.stats()
        return jsonify(
            {
                "ok": True,
                "service": "gpt-team-manager",
                "mothers": len(settings.mother_profiles()),
                "accounts": st.get("total", 0),
                "running": st.get("running", 0),
                "batch_active": bool(runner.batch_state().get("active")),
                "chain_running": bool(chain.status().get("running")),
                "proxy_pool_count": len(settings.proxy_pool()),
                "accel": {
                    "orjson": "_orjson" in globals(),
                    "numba_pow": bool(getattr(_sentinel, "_HAS_NUMBA", False)),
                },
            }
        )

    @app.route("/")
    def index_page():
        return render_template(
            "index.html",
            auth_enabled=bool(settings.get("WEBUI_PASSWORD", "").strip()),
        )

    @app.route("/api/state")
    def api_state():
        flt = str(request.args.get("filter") or "all").strip()
        search = str(request.args.get("search") or "").strip()
        ws = str(request.args.get("workspace") or "").strip()
        return Response(_build_state_json_str(flt, search, ws), mimetype="application/json; charset=utf-8")

    @app.route("/api/events")
    def api_events():
        flt = str(request.args.get("filter") or "all").strip()
        search = str(request.args.get("search") or "").strip()
        ws = str(request.args.get("workspace") or "").strip()
        with sse_lock:
            if sse_active["count"] >= _MAX_SSE_CLIENTS:
                return jsonify({"ok": False, "error": "Too many SSE subscribers"}), 429
            sse_active["count"] += 1

        def _gen():
            deadline = time.monotonic() + _SSE_MAX_SECONDS
            try:
                ver = store.version()
                payload = _build_state_json_str(flt, search, ws)
                yield f"event: state\ndata: {payload}\n\n"
                while time.monotonic() < deadline:
                    new_ver = store.wait_for_change(ver, timeout=10.0)
                    if new_ver != ver:
                        # Coalesce rapid concurrent worker bursts (350ms window) to avoid SQLite/DOM thrashing
                        time.sleep(0.35)
                        ver = store.version()
                        payload = _build_state_json_str(flt, search, ws)
                        yield f"event: state\ndata: {payload}\n\n"
                    else:
                        yield f"event: ping\ndata: {ver}\n\n"
            finally:
                with sse_lock:
                    sse_active["count"] = max(0, sse_active["count"] - 1)

        return Response(
            stream_with_context(_gen()),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ==================== PROTECTED MOTHERS & WORKSPACES ====================
    @app.route("/api/mothers")
    def api_mothers():
        mothers = _mothers_payload()
        workspaces, ws_stats = _workspaces_payload(mothers)
        return jsonify({"ok": True, "mothers": mothers, "workspaces": workspaces, "workspace_stats": ws_stats})

    @app.route("/api/workspaces/meta", methods=["POST"])
    def api_workspace_meta():
        body = request.get_json(silent=True) or {}
        wid = str(body.get("account_id") or "").strip()
        if not wid:
            return jsonify({"ok": False, "error": "缺少 Workspace ID (account_id)"}), 400
        alias = str(body.get("alias") or "").strip() if "alias" in body else None
        note = str(body.get("note") or "").strip() if "note" in body else None
        meta = store.upsert_workspace_meta(wid, alias=alias, note=note)
        mothers = _mothers_payload()
        workspaces, ws_stats = _workspaces_payload(mothers)
        return jsonify({"ok": True, "meta": meta, "mothers": mothers, "workspaces": workspaces, "workspace_stats": ws_stats})

    @app.route("/api/mothers/sync", methods=["POST"])
    def api_mothers_sync():
        body = request.get_json(silent=True) or {}
        target = str(body.get("profile") or "").strip()
        target_ws = str(body.get("account_id") or "").strip()
        dedup_ws = bool(body.get("dedup_workspaces", bool(target_ws)))
        if target:
            targets = [target]
        elif target_ws:
            ws_list, _ = _workspaces_payload()
            ws_obj = next((w for w in ws_list if w["account_id"] == target_ws), None)
            if not ws_obj:
                return jsonify({"ok": False, "error": f"未找到 Workspace {target_ws}"}), 404
            targets = [ws_obj["primary_profile"]] if dedup_ws else list(ws_obj["profiles"])
        elif dedup_ws:
            ws_list, _ = _workspaces_payload()
            targets = [w["primary_profile"] for w in ws_list if w.get("primary_profile")]
        else:
            targets = settings.mother_profiles()
        errors: list[str] = []
        if len(targets) <= 1:
            for prof in targets:
                try:
                    sync_mother_snapshot(prof, settings, store, router=runner.proxy_router)
                except Exception as exc:
                    errors.append(f"{prof}: {exc}")
        else:
            def _sync_one(prof_name: str) -> str | None:
                try:
                    sync_mother_snapshot(prof_name, settings, store, router=runner.proxy_router)
                    return None
                except Exception as exc:
                    return f"{prof_name}: {exc}"

            with ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
                for err in pool.map(_sync_one, targets):
                    if err:
                        errors.append(err)
        try:
            store.migrate_legacy_mothers_to_unified((team_config.load_all() or {}).get("accounts") or {})
            matrix.sync_workspace_members_to_matrix()
        except Exception:
            pass
        mothers = _mothers_payload()
        workspaces, ws_stats = _workspaces_payload(mothers)
        return jsonify(
            {
                "ok": len(errors) == 0,
                "mothers": mothers,
                "workspaces": workspaces,
                "workspace_stats": ws_stats,
                "matrix_stats": store.seat_credential_stats(),
                "errors": errors,
            }
        )

    def _with_mothers_payload(extra: dict[str, Any]) -> dict[str, Any]:
        mothers = _mothers_payload()
        workspaces, ws_stats = _workspaces_payload(mothers)
        return {**extra, "mothers": mothers, "workspaces": workspaces, "workspace_stats": ws_stats}

    @app.route("/api/mothers/<profile>/promote-all", methods=["POST"])
    def api_mother_promote_all(profile: str):
        try:
            res = mother_promote_all(profile, settings, router=runner.proxy_router)
        except Exception as exc:
            code = getattr(exc, "code", "")
            return jsonify({"ok": False, "error": str(exc), "code": code}), 404 if code == "mother_not_found" else 400
        try:
            sync_mother_snapshot(profile, settings, store, router=runner.proxy_router)
        except Exception:
            pass
        return jsonify(_with_mothers_payload({"ok": True, **res}))

    @app.route("/api/mothers/<profile>/kick", methods=["POST"])
    def api_mother_kick(profile: str):
        body = request.get_json(silent=True) or {}
        target = str(body.get("target") or body.get("user_id") or body.get("email") or "").strip()
        if not target:
            return jsonify({"ok": False, "error": "缺少 target (user_id / email)"}), 400
        try:
            res = mother_kick_member(profile, target, settings, router=runner.proxy_router, db=store)
        except Exception as exc:
            code = getattr(exc, "code", "")
            status = 403 if code == "protected_mother" else (404 if code == "mother_not_found" else 400)
            return jsonify({"ok": False, "error": str(exc), "code": code}), status
        try:
            sync_mother_snapshot(profile, settings, store, router=runner.proxy_router)
        except Exception:
            pass
        return jsonify(_with_mothers_payload({"ok": True, **res}))

    @app.route("/api/mothers/<profile>/invite", methods=["POST"])
    def api_mother_invite(profile: str):
        body = request.get_json(silent=True) or {}
        email = str(body.get("email") or "").strip().casefold()
        auto_accept = bool(body.get("auto_accept", True))
        if not email or "@" not in email:
            return jsonify({"ok": False, "error": "请输入有效的邮箱地址"}), 400
        try:
            res = mother_invite_member(
                profile,
                email,
                settings,
                store,
                router=runner.proxy_router,
                auto_accept=auto_accept,
            )
        except Exception as exc:
            code = getattr(exc, "code", "")
            status = 404 if code == "mother_not_found" else 400
            return jsonify({"ok": False, "error": str(exc), "code": code}), status
        try:
            sync_mother_snapshot(profile, settings, store, router=runner.proxy_router)
        except Exception:
            pass
        return jsonify(_with_mothers_payload({"ok": True, **res}))

    @app.route("/api/mothers/<profile>/clear-invites", methods=["POST"])
    def api_mother_clear_invites(profile: str):
        body = request.get_json(silent=True) or {}
        emails = [str(e).strip().casefold() for e in (body.get("emails") or []) if str(e).strip()]
        try:
            res = mother_clear_pending_invites(
                profile,
                settings,
                router=runner.proxy_router,
                db=store,
                emails=emails or None,
            )
        except Exception as exc:
            code = getattr(exc, "code", "")
            status = 404 if code == "mother_not_found" else 400
            return jsonify({"ok": False, "error": str(exc), "code": code}), status
        return jsonify(_with_mothers_payload({"ok": True, **res}))

    @app.route("/api/mothers/<profile>/refresh-token", methods=["POST"])
    def api_mother_refresh_token(profile: str):
        accounts = (team_config.load_all().get("accounts") or {})
        if profile not in accounts:
            return jsonify({"ok": False, "error": f"母号 {profile} 不存在"}), 404
        try:
            snap = refresh_or_login_mother(profile, settings, store, router=runner.proxy_router)
            return jsonify(_with_mothers_payload({"ok": True, "mother": snap}))
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

    @app.route("/api/mothers/import", methods=["POST"])
    def api_mothers_import():
        body = request.get_json(silent=True) or {}
        text = str(body.get("text") or "")
        if not text.strip():
            return jsonify({"ok": False, "error": "导入内容不能为空"}), 400
        protected = bool(body.get("protected", False))
        enabled = bool(body.get("enabled", True))
        res = import_mothers_text(text, settings, protected=protected, enabled=enabled)
        store.notify_change()
        return jsonify(_with_mothers_payload({"ok": True, **res}))

    @app.route("/api/mothers/batch", methods=["POST"])
    def api_mothers_batch():
        body = request.get_json(silent=True) or {}
        action = str(body.get("action") or "").strip().lower()
        profiles = [str(p).strip() for p in (body.get("profiles") or []) if str(p).strip()]
        if not profiles:
            profiles = settings.mother_profiles()
        if not profiles:
            return jsonify({"ok": False, "error": "没有可操作的母号"}), 400

        flag_map = {
            "enable": {"enabled": True},
            "disable": {"enabled": False},
            "protect": {"protected": True},
            "unprotect": {"protected": False},
        }
        if action in flag_map:
            res = update_mothers_flags(profiles, **flag_map[action])
            store.notify_change()
            return jsonify(_with_mothers_payload({**res, "processed": res.get("updated", 0)}))
        if action == "delete":
            res = delete_mothers(profiles, settings, store)
            return jsonify(_with_mothers_payload(res))

        def _worker(prof: str) -> str | None:
            try:
                if action == "sync":
                    sync_mother_snapshot(prof, settings, store, router=runner.proxy_router)
                elif action in {"refresh", "login", "login_or_refresh"}:
                    refresh_or_login_mother(prof, settings, store, router=runner.proxy_router)
                elif action == "promote_all":
                    mother_promote_all(prof, settings, router=runner.proxy_router)
                    try:
                        sync_mother_snapshot(prof, settings, store, router=runner.proxy_router)
                    except Exception:
                        pass
                else:
                    return f"未知母号批量操作: {action}"
                return None
            except Exception as exc:
                return f"{prof}: {exc}"

        if action not in {"sync", "refresh", "login", "login_or_refresh", "promote_all"}:
            return jsonify({"ok": False, "error": f"不支持的操作: {action}"}), 400

        errors: list[str] = []
        with ThreadPoolExecutor(max_workers=min(8, len(profiles))) as pool:
            for err in pool.map(_worker, profiles):
                if err:
                    errors.append(err)
        return jsonify(
            _with_mothers_payload(
                {
                    "ok": len(errors) == 0,
                    "processed": len(profiles),
                    "errors": errors,
                }
            )
        )

    # ==================== AUTO-MANAGER ====================
    @app.route("/api/auto-manage", methods=["GET"])
    def api_auto_manage_status():
        return jsonify({"ok": True, "auto_manage": auto_mgr.status()})

    @app.route("/api/auto-manage/toggle", methods=["POST"])
    def api_auto_manage_toggle():
        body = request.get_json(silent=True) or {}
        if "enabled" in body:
            on = bool(body.get("enabled"))
        else:
            on = not auto_mgr.status()["enabled"]
        st = auto_mgr.set_enabled(on)
        return jsonify({"ok": True, "auto_manage": st})

    @app.route("/api/auto-manage/run", methods=["POST"])
    def api_auto_manage_run():
        if auto_mgr.status().get("running_cycle"):
            return jsonify({"ok": True, "busy": True, "auto_manage": auto_mgr.status()})
        t = threading.Thread(target=auto_mgr.run_cycle, name="AutoManageManualRun", daemon=True)
        t.start()
        return jsonify({"ok": True, "started": True, "auto_manage": auto_mgr.status()})

    @app.route("/api/mothers/save", methods=["POST"])
    def api_mother_save():
        body = request.get_json(silent=True) or {}
        profile = str(body.get("profile") or "").strip()
        if not profile:
            return jsonify({"ok": False, "error": "缺少母号名称 profile"}), 400
        accounts = team_config.load_all().get("accounts") or {}
        prof = dict(team_config.load_profile(profile)) if profile in accounts else {}
        if body.get("email"):
            prof["email"] = str(body.get("email") or "").strip().casefold()
        if body.get("account_id"):
            prof["account_id"] = str(body.get("account_id") or "").strip()
        auth_val = str(body.get("authorization") or "").strip()
        if auth_val:
            if not auth_val.lower().startswith("bearer "):
                auth_val = "Bearer " + auth_val
            prof["authorization"] = auth_val
        sess_val = str(body.get("session_token") or "").strip()
        if sess_val:
            prof["session_token"] = sess_val
        prof["protected"] = bool(body.get("protected", prof.get("protected", True)))
        if body.get("enabled") is not None:
            prof["enabled"] = bool(body.get("enabled"))
        if not prof.get("proxy_pool"):
            prof["proxy_pool"] = settings.proxy_pool()
        team_config.save_profile(prof, profile)
        if body.get("workspace_alias") is not None and prof.get("account_id"):
            store.upsert_workspace_meta(str(prof["account_id"]), alias=str(body.get("workspace_alias") or ""))
        store.notify_change()
        return jsonify(_with_mothers_payload({"ok": True}))

    # ==================== CHILD ACCOUNTS ====================
    @app.route("/api/accounts/import", methods=["POST"])
    def api_import_accounts():
        body = request.get_json(silent=True) or {}
        text = str(body.get("text") or "")
        target_mother = str(body.get("target_mother") or "auto").strip() or "auto"
        overwrite = bool(body.get("overwrite_secrets", True))
        if not text.strip():
            return jsonify({"ok": False, "error": "导入内容不能为空"}), 400
        res = store.import_lines(text, target_mother=target_mother, overwrite_secrets=overwrite)
        auto_triggered = auto_mgr.notify_accounts_imported(int(res.get("added") or 0))
        return jsonify({"ok": True, **res, "auto_triggered": auto_triggered, "stats": store.stats()})

    @app.route("/api/accounts/<account_id>/note", methods=["POST"])
    def api_update_note(account_id: str):
        body = request.get_json(silent=True) or {}
        note = str(body.get("note") or "").strip()
        store.update_fields(account_id, note=note)
        return jsonify({"ok": True})

    @app.route("/api/accounts/<account_id>/mother", methods=["POST"])
    def api_update_target_mother(account_id: str):
        body = request.get_json(silent=True) or {}
        target = str(body.get("target_mother") or "auto").strip() or "auto"
        store.update_fields(account_id, target_mother=target)
        return jsonify({"ok": True})

    @app.route("/api/accounts/<account_id>/logs", methods=["GET"])
    def api_get_logs(account_id: str):
        acc = store.get_account(account_id, include_secrets=False, include_logs=True)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        return jsonify({"ok": True, "email": acc.get("email") or "", "logs": acc.get("logs") or []})

    @app.route("/api/accounts/<account_id>/clear-logs", methods=["POST"])
    def api_clear_logs(account_id: str):
        store.clear_logs(account_id)
        return jsonify({"ok": True})

    @app.route("/api/accounts/<account_id>/totp", methods=["POST"])
    def api_totp(account_id: str):
        acc = store.get_account(account_id, include_secrets=True)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        secret = str(acc.get("totp_secret") or "").strip()
        code = ""
        totp_err = ""
        if secret:
            try:
                code = current_totp(secret)
            except Exception as exc:
                totp_err = str(exc)
        return jsonify(
            {
                "ok": True,
                "email": acc.get("email") or "",
                "has_totp": bool(secret),
                "code": code,
                "totp_error": totp_err,
                "remaining_seconds": remaining_seconds() if code else 0,
            }
        )

    @app.route("/api/accounts/<account_id>/reveal", methods=["POST"])
    def api_reveal(account_id: str):
        acc = store.get_account(account_id, include_secrets=True)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        secret = str(acc.get("totp_secret") or "").strip()
        totp_code = ""
        if secret:
            try:
                totp_code = current_totp(secret)
            except Exception:
                totp_code = ""
        cfg = runner.sub2_config()
        auth_bundle = build_codex_auth_bundle([acc])
        sub2_bundle = build_sub2api_export_payload(
            [acc],
            concurrency=cfg.concurrency,
            priority=cfg.priority,
            proxy_key=cfg.proxy_key,
            group_ids=cfg.group_ids,
        )
        return jsonify(
            {
                "ok": True,
                "id": acc["id"],
                "email": acc.get("email") or "",
                "password": acc.get("password") or "",
                "totp_secret": secret,
                "old_totp_secret": acc.get("old_totp_secret") or "",
                "original_line": acc.get("original_line") or "",
                "totp_code": totp_code,
                "remaining_seconds": remaining_seconds() if totp_code else 0,
                "access_token": acc.get("access_token") or "",
                "refresh_token": acc.get("refresh_token") or "",
                "id_token": acc.get("id_token") or "",
                "chatgpt_account_id": acc.get("chatgpt_account_id") or acc.get("team_account_id") or "",
                "plan_type": acc.get("plan_type") or "",
                "team_profile": acc.get("team_profile") or "",
                "team_role": acc.get("team_role") or "",
                "auth_json": auth_bundle[0] if auth_bundle else None,
                "sub2api_json": sub2_bundle if sub2_bundle.get("accounts") else None,
            }
        )

    @app.route("/api/accounts/delete", methods=["POST"])
    def api_delete_accounts():
        body = request.get_json(silent=True) or {}
        ids = [str(i).strip() for i in (body.get("ids") or []) if str(i).strip()]
        if not ids:
            return jsonify({"ok": False, "error": "请选择要删除的账号"}), 400
        deleted = store.delete_accounts(ids, skip_running=True)
        skipped_running = max(0, len(ids) - deleted)
        return jsonify({"ok": True, "deleted": deleted, "skipped_running": skipped_running, "stats": store.stats()})

    @app.route("/api/accounts/protect", methods=["POST"])
    def api_protect_accounts():
        body = request.get_json(silent=True) or {}
        ids = [str(i).strip() for i in (body.get("ids") or []) if str(i).strip()]
        if not ids:
            return jsonify({"ok": False, "error": "请选择要操作的账号"}), 400
        protected = bool(body.get("protected", True))
        updated = store.set_accounts_protected(ids, protected)
        # Mirror lock state to any matching profile in config.json
        try:
            rows = store.list_accounts_by_ids(ids, include_secrets=False)
            email_set = {str(r.get("email") or "").strip().casefold() for r in rows if r.get("email")}
            if email_set:
                cfg = team_config.load_all() or {}
                for pname, prof in (cfg.get("accounts") or {}).items():
                    if not isinstance(prof, dict):
                        continue
                    pem = str(prof.get("email") or "").strip().casefold()
                    if pem in email_set and bool(prof.get("protected", True)) != protected:
                        updated_prof = dict(prof)
                        updated_prof["name"] = pname
                        updated_prof["protected"] = protected
                        team_config.save_profile(updated_prof, set_active=False)
                        if store.get_mother_snapshot(pname):
                            store.upsert_mother_snapshot({"profile": pname, "protected": protected})
        except Exception:
            pass
        return jsonify({"ok": True, "updated": updated, "protected": protected, "stats": store.stats()})

    @app.route("/api/accounts/merge-owners", methods=["POST"])
    def api_merge_owners():
        merged = store.migrate_legacy_mothers_to_unified((team_config.load_all() or {}).get("accounts") or {})
        synced = matrix.sync_workspace_members_to_matrix()
        return jsonify({"ok": True, "merged": merged, "matrix_synced": synced, "stats": store.stats()})

    @app.route("/api/accounts/kick-abnormal", methods=["POST"])
    def api_kick_abnormal_accounts():
        body = request.get_json(silent=True) or {}
        ids = [str(i).strip() for i in (body.get("ids") or []) if str(i).strip()]
        ws_id = str(body.get("workspace_id") or "").strip()
        try:
            res = matrix.kick_abnormal_seats(account_ids=ids or None, workspace_id=ws_id)
            return jsonify({"ok": True, **res, "stats": store.stats()})
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

    @app.route("/api/accounts/clean-dead", methods=["POST"])
    def api_clean_dead_accounts():
        try:
            res = reconciler.clean_dead_accounts()
            return jsonify({"ok": True, **res, "stats": store.stats()})
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

    @app.route("/api/reconcile/run", methods=["POST"])
    def api_reconcile_run():
        body = request.get_json(silent=True) or {}
        if runner.batch_state().get("active"):
            return jsonify({"ok": False, "busy": True, "error": "当前有批量/单号任务运行中，请等待完成或先停止"}), 409
        if reconciler.status().get("active") or matrix.status().get("active"):
            return jsonify({"ok": True, "busy": True, "reconciler": reconciler.status(), "matrix": matrix.status()})
        allow_cross = bool(body.get("allow_cross_join", settings.get_bool("AUTO_CROSS_JOIN", True)))
        kick_quota = bool(body.get("kick_on_quota_exhausted", settings.get_bool("AUTO_KICK_QUOTA", False)))
        rebind_2fa = bool(body["rebind_2fa"]) if "rebind_2fa" in body else settings.get_bool("AUTO_REBIND_2FA", False)
        auto_sub2 = bool(body["auto_sub2"]) if "auto_sub2" in body else settings.get_bool("AUTO_PUSH_SUB2", True)
        ws_id = str(body.get("workspace_id") or "").strip()
        ids = [str(x).strip() for x in (body.get("ids") or []) if str(x).strip()]
        try:
            conc = max(1, min(32, int(body.get("concurrency") or settings.get_int("MAX_CONCURRENCY", 3, minimum=1, maximum=32))))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "concurrency 必须为数字"}), 400

        def _bg():
            try:
                reconciler.run_full(
                    allow_cross_join=allow_cross,
                    rebind_2fa=rebind_2fa,
                    kick_on_quota_exhausted=kick_quota,
                    auto_sub2=auto_sub2,
                    concurrency=conc,
                    workspace_id=ws_id,
                    ids=ids or None,
                )
            except Exception as exc:
                reconciler._set_state(active=False, phase="error", last_error=str(exc)[:260], message=f"收敛异常: {exc}")

        threading.Thread(target=_bg, name="SeatReconciler", daemon=True).start()
        return jsonify({"ok": True, "started": True, "reconciler": reconciler.status()})

    @app.route("/api/reconcile/stop", methods=["POST"])
    def api_reconcile_stop():
        reconciler.stop()
        return jsonify({"ok": True, "reconciler": reconciler.status()})

    # ==================== SCHEDULER & TASKS ====================
    @app.route("/api/tasks/start", methods=["POST"])
    def api_tasks_start():
        if reconciler.status().get("active") or matrix.status().get("active"):
            return jsonify({"ok": False, "busy": True, "error": "收敛/矩阵引擎正在运行中，请先等待完成或停止"}), 409
        body = request.get_json(silent=True) or {}
        mode = str(body.get("mode") or "pipeline").strip().lower()
        flt = str(body.get("filter") or "all").strip().lower()
        target_mother = str(body.get("target_mother") or "auto").strip()
        auto_sub2 = bool(body["auto_sub2"]) if "auto_sub2" in body else settings.get_bool("AUTO_PUSH_SUB2", True)
        rebind_2fa = bool(body["rebind_2fa"]) if "rebind_2fa" in body else settings.get_bool("AUTO_REBIND_2FA", False)
        conc = body.get("concurrency")
        retry_limit = body.get("retry_limit")

        ids = [str(i).strip() for i in (body.get("ids") or []) if str(i).strip()]
        if not ids:
            rows = store.list_accounts(filter_mode=flt, limit=2000)
            if mode == "pipeline" and flt == "all":
                rows = [r for r in rows if not (r.get("owner_ok") and r.get("quota_ok"))] or rows
            elif mode == "login_discover" and flt == "all":
                rows = [r for r in rows if not r.get("login_ok")]
            elif mode == "rebind" and flt == "all":
                rows = [r for r in rows if not r.get("rebind_ok")]
            elif mode == "sms" and flt == "all":
                rows = [r for r in rows if not r.get("sms_ok") or not r.get("has_oauth")]
            elif mode == "join_team" and flt == "all":
                rows = [r for r in rows if not r.get("owner_ok")]
            elif mode == "quota" and flt == "all":
                rows = [r for r in rows if r.get("has_oauth")]
            elif mode == "push_sub2" and flt == "all":
                rows = [r for r in rows if r.get("has_oauth")]
            ids = [r["id"] for r in rows]

        if not ids:
            return jsonify({"ok": False, "error": "没有符合当前条件的待执行子号"}), 400
        try:
            conc_val = int(conc) if conc not in (None, "") else None
            retry_val = int(retry_limit) if retry_limit not in (None, "") else None
            res = runner.start_items(
                ids,
                mode=mode,
                target_mother=target_mother,
                auto_sub2=auto_sub2,
                rebind_2fa=rebind_2fa,
                concurrency=conc_val,
                retry_limit=retry_val,
            )
            return jsonify({"ok": True, **res})
        except (ValueError, TypeError) as exc:
            return jsonify({"ok": False, "error": f"参数错误: {exc}"}), 400

    @app.route("/api/tasks/single/<account_id>", methods=["POST"])
    def api_task_single(account_id: str):
        if reconciler.status().get("active") or matrix.status().get("active"):
            return jsonify({"ok": False, "busy": True, "error": "收敛/矩阵引擎正在运行中，请先等待完成或停止"}), 409
        body = request.get_json(silent=True) or {}
        mode = str(body.get("mode") or "pipeline").strip().lower()
        target_mother = str(body.get("target_mother") or "").strip()
        auto_sub2 = bool(body["auto_sub2"]) if "auto_sub2" in body else settings.get_bool("AUTO_PUSH_SUB2", True)
        rebind_2fa = bool(body["rebind_2fa"]) if "rebind_2fa" in body else settings.get_bool("AUTO_REBIND_2FA", False)
        acc = store.get_account(account_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        try:
            res = runner.start_items(
                [account_id],
                mode=mode,
                target_mother=target_mother or str(acc.get("target_mother") or "auto"),
                auto_sub2=auto_sub2,
                rebind_2fa=rebind_2fa,
            )
            return jsonify({"ok": True, **res})
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

    @app.route("/api/tasks/stop", methods=["POST"])
    def api_tasks_stop():
        return jsonify({"ok": True, "state": runner.stop()})

    # ==================== EXPORT ====================
    @app.route("/api/accounts/materials", methods=["POST"])
    def api_accounts_materials():
        body = request.get_json(silent=True) or {}
        flt = str(body.get("filter") or "all").strip().lower()
        ws = str(body.get("workspace_id") or "").strip()
        ids = [str(i).strip() for i in (body.get("ids") or []) if str(i).strip()]
        rows = (
            store.list_accounts_by_ids(ids, include_secrets=True)
            if ids
            else store.list_accounts(filter_mode=flt, workspace_id=ws, limit=2000, include_secrets=True, include_logs=False)
        )
        items: list[dict[str, Any]] = []
        for r in rows:
            em = str(r.get("email") or "").strip()
            pw = str(r.get("password") or "").strip()
            totp = str(r.get("totp_secret") or "").strip()
            if not em:
                continue
            line = f"{em}----{pw}----{totp}" if (pw and totp) else (f"{em}----{pw}" if pw else em)
            items.append(
                {
                    "id": r["id"],
                    "email": em,
                    "password": pw,
                    "totp_secret": totp,
                    "account_kind": str(r.get("account_kind") or "pending"),
                    "team_account_id": str(r.get("team_account_id") or ""),
                    "has_material": bool(pw and totp),
                    "line": line,
                }
            )
        return jsonify({"ok": True, "count": len(items), "items": items})

    @app.route("/api/export/bundle", methods=["POST"])
    def api_export_bundle():
        body = request.get_json(silent=True) or {}
        fmt = str(body.get("format") or "codex_auth").strip().lower()
        flt = str(body.get("filter") or "all").strip().lower()
        ws = str(body.get("workspace_id") or "").strip()
        ids = [str(i).strip() for i in (body.get("ids") or []) if str(i).strip()]
        mark = bool(body.get("mark_exported", True))

        rows = (
            store.list_accounts_by_ids(ids, include_secrets=True)
            if ids
            else store.list_accounts(filter_mode=flt, workspace_id=ws, limit=2000, include_secrets=True)
        )
        cfg = runner.sub2_config()

        exported_ids: list[str] = []
        filename = "export.txt"
        mime = "text/plain; charset=utf-8"
        content = ""

        def _is_exportable_oauth(r: dict[str, Any]) -> bool:
            if str(r.get("plan_type") or "").strip().lower() == "free":
                return False
            if str(r.get("account_kind") or "").strip().lower() in {"dead", "donor"}:
                return False
            return True

        if fmt == "codex_auth":
            ready = [r for r in rows if r.get("access_token") and _is_exportable_oauth(r)]
            exported_ids = [r["id"] for r in ready]
            bundle = build_codex_auth_bundle(ready)
            content = json.dumps(bundle[0] if len(bundle) == 1 else bundle, ensure_ascii=False, indent=2)
            filename = f"codex-auth-{len(ready)}.json"
            mime = "application/json; charset=utf-8"
        elif fmt == "sub2api":
            ready = [r for r in rows if r.get("access_token") and r.get("refresh_token") and _is_exportable_oauth(r)]
            exported_ids = [r["id"] for r in ready]
            payload = build_sub2api_export_payload(
                ready,
                concurrency=cfg.concurrency,
                priority=cfg.priority,
                proxy_key=cfg.proxy_key,
                group_ids=cfg.group_ids,
            )
            content = json.dumps(payload, ensure_ascii=False, indent=2)
            filename = f"sub2api-data-{len(ready)}.json"
            mime = "application/json; charset=utf-8"
        elif fmt == "refresh_tokens":
            ready_rt = [r for r in rows if r.get("refresh_token") and _is_exportable_oauth(r)]
            lines = [str(r.get("refresh_token") or "").strip() for r in ready_rt]
            exported_ids = [r["id"] for r in ready_rt]
            content = "\n".join(lines)
            filename = f"refresh-tokens-{len(lines)}.txt"
        elif fmt == "credentials":
            lines = []
            for r in rows:
                em = str(r.get("email") or "").strip()
                pw = str(r.get("password") or "").strip()
                totp = str(r.get("totp_secret") or "").strip()
                if em and pw and totp:
                    lines.append(f"{em}----{pw}----{totp}")
                    exported_ids.append(r["id"])
            content = "\n".join(lines)
            filename = f"accounts-2fa-{len(lines)}.txt"
        elif fmt == "csv":
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(
                [
                    "email",
                    "team_profile",
                    "team_account_id",
                    "team_role",
                    "plan_type",
                    "quota_5h_pct",
                    "quota_7d_pct",
                    "phone_number",
                    "rebind_ok",
                    "sms_ok",
                    "owner_ok",
                    "sub2_account_id",
                    "export_count",
                    "updated_at",
                ]
            )
            for r in rows:
                writer.writerow(
                    [
                        r.get("email") or "",
                        r.get("team_profile") or "",
                        r.get("team_account_id") or "",
                        r.get("team_role") or "",
                        r.get("plan_type") or "",
                        "" if r.get("quota_5h_pct") is None else r.get("quota_5h_pct"),
                        "" if r.get("quota_7d_pct") is None else r.get("quota_7d_pct"),
                        r.get("phone_number") or "",
                        r.get("rebind_ok") or 0,
                        r.get("sms_ok") or 0,
                        r.get("owner_ok") or 0,
                        r.get("sub2_account_id") or "",
                        r.get("export_count") or 0,
                        r.get("updated_at") or "",
                    ]
                )
                exported_ids.append(r["id"])
            content = buf.getvalue()
            filename = f"team-children-{len(exported_ids)}.csv"
            mime = "text/csv; charset=utf-8"
        else:
            return jsonify({"ok": False, "error": f"不支持的导出格式: {fmt}"}), 400

        if mark and exported_ids:
            store.mark_exported(exported_ids)
        return jsonify(
            {
                "ok": True,
                "count": len(exported_ids),
                "exported_ids": exported_ids,
                "filename": filename,
                "mime": mime,
                "content": content,
            }
        )

    @app.route("/api/export/mark", methods=["POST"])
    def api_export_mark():
        body = request.get_json(silent=True) or {}
        ids = [str(i).strip() for i in (body.get("ids") or []) if str(i).strip()]
        if not ids:
            return jsonify({"ok": True, "marked": 0})
        marked = store.mark_exported(ids)
        return jsonify({"ok": True, "marked": marked})

    # ==================== SETTINGS & PROBES ====================
    @app.route("/api/settings", methods=["GET"])
    def api_get_settings():
        chain_cfg = chain.load_config()
        chain_st = chain.status()
        pool = settings.proxy_pool()
        return jsonify(
            {
                "ok": True,
                "settings": {
                    "MOTHER_PROFILES": ",".join(settings.mother_profiles()),
                    "MAX_CONCURRENCY": settings.get_int("MAX_CONCURRENCY", 3, minimum=1, maximum=64),
                    "RETRY_LIMIT": settings.get_int("RETRY_LIMIT", 2, minimum=0, maximum=5),
                    "SMS_API_BASE": settings.get("SMS_API_BASE", "http://127.0.0.1:5015"),
                    "SMS_AUTH_CODE": settings.get("SMS_AUTH_CODE", ""),
                    "SMS_MODE": settings.get("SMS_MODE", "auto_on_phone"),
                    "SMS_TIMEOUT": settings.get_int("SMS_TIMEOUT", 180, minimum=20, maximum=900),
                    "SUB2API_API_BASE": settings.get("SUB2API_API_BASE", ""),
                    "SUB2API_API_KEY": settings.get("SUB2API_API_KEY", ""),
                    "SUB2API_AUTH_HEADER": settings.get("SUB2API_AUTH_HEADER", "x-api-key"),
                    "SUB2_GROUP_IDS": settings.get("SUB2_GROUP_IDS", ""),
                    "SUB2_CONCURRENCY": settings.get_int("SUB2_CONCURRENCY", 3, minimum=1, maximum=20),
                    "SUB2_PRIORITY": settings.get_int("SUB2_PRIORITY", 50, minimum=0, maximum=1000),
                    "SUB2API_PROXY_KEY": settings.get("SUB2API_PROXY_KEY", ""),
                    "PROXY_POOL": "\n".join(pool),
                    "WEBUI_PASSWORD_SET": bool(settings.get("WEBUI_PASSWORD", "").strip()),
                    "API_TOKEN": settings.get("API_TOKEN", ""),
                    "AUTO_MANAGE_ENABLED": settings.get_bool("AUTO_MANAGE_ENABLED", False),
                    "AUTO_MANAGE_INTERVAL": settings.get_int("AUTO_MANAGE_INTERVAL", 120, minimum=20, maximum=3600),
                    "AUTO_MOTHER_SYNC": settings.get_bool("AUTO_MOTHER_SYNC", True),
                    "AUTO_PROMOTE_OWNERS": settings.get_bool("AUTO_PROMOTE_OWNERS", True),
                    "AUTO_PROCESS_CHILDREN": settings.get_bool("AUTO_PROCESS_CHILDREN", True),
                    "AUTO_CHILD_BATCH_LIMIT": settings.get_int("AUTO_CHILD_BATCH_LIMIT", 10, minimum=1, maximum=100),
                    "AUTO_PUSH_SUB2": settings.get_bool("AUTO_PUSH_SUB2", True),
                    "AUTO_DELETE_DEAD_SUB2": settings.get_bool("AUTO_DELETE_DEAD_SUB2", True),
                    "AUTO_SUB2_REVERSE_HEAL": settings.get_bool("AUTO_SUB2_REVERSE_HEAL", True),
                    "AUTO_ROTATE_EXHAUSTED_7D": settings.get_bool("AUTO_ROTATE_EXHAUSTED_7D", False),
                    "AUTO_DAILY_DIGEST": settings.get_bool("AUTO_DAILY_DIGEST", True),
                    "AUTO_CLEAR_STALE_INVITES": settings.get_bool("AUTO_CLEAR_STALE_INVITES", True),
                    "AUTO_SYNC_5030": settings.get_bool("AUTO_SYNC_5030", True),
                    "PORTER_5030_BASE": settings.get("PORTER_5030_BASE", ""),
                    "AUTO_RESTOCK_5020": settings.get_bool("AUTO_RESTOCK_5020", False),
                    "AUTO_RESTOCK_WATERMARK": settings.get_int("AUTO_RESTOCK_WATERMARK", 6, minimum=1, maximum=100),
                    "FETCHER_5020_BASE": settings.get("FETCHER_5020_BASE", ""),
                    "AUTO_DAILY_BACKUP": settings.get_bool("AUTO_DAILY_BACKUP", True),
                    "AUTO_MAX_KICK_PER_CYCLE": settings.get_int("AUTO_MAX_KICK_PER_CYCLE", 5, minimum=0, maximum=100),
                    "MAX_WORKSPACES_PER_ACCOUNT": settings.get_int("MAX_WORKSPACES_PER_ACCOUNT", 0, minimum=0, maximum=50),
                    "AUTO_RETRY_DONOR": settings.get_bool("AUTO_RETRY_DONOR", False),
                    "AUTO_DONOR_RETRY_HOURS": settings.get_int("AUTO_DONOR_RETRY_HOURS", 24, minimum=1, maximum=720),
                    "AUTO_OFFPEAK_WINDOW": settings.get("AUTO_OFFPEAK_WINDOW", ""),
                    "AUTO_CONVERGE_ON_IMPORT": settings.get_bool("AUTO_CONVERGE_ON_IMPORT", True),
                    "AUTO_HEAL_INTERVAL": settings.get_int("AUTO_HEAL_INTERVAL", 1800, minimum=120, maximum=86400),
                    "AUTO_MATRIX_MODE": settings.get_bool("AUTO_MATRIX_MODE", False),
                    "AUTO_CROSS_JOIN": settings.get_bool("AUTO_CROSS_JOIN", True),
                    "AUTO_KICK_QUOTA": settings.get_bool("AUTO_KICK_QUOTA", False),
                    "AUTO_REBIND_2FA": settings.get_bool("AUTO_REBIND_2FA", False),
                    "WEBHOOK_URL": settings.get("WEBHOOK_URL", ""),
                },
                "proxy_chain": {"config": chain_cfg, "status": chain_st},
                "proxies": runner.proxy_router.snapshot(pool),
            }
        )

    @app.route("/api/settings", methods=["POST"])
    def api_save_settings():
        body = request.get_json(silent=True) or {}
        updates: dict[str, str] = {}
        allowed_keys = (
            "MOTHER_PROFILES",
            "MAX_CONCURRENCY",
            "RETRY_LIMIT",
            "SMS_API_BASE",
            "SMS_AUTH_CODE",
            "SMS_MODE",
            "SMS_TIMEOUT",
            "SUB2API_API_BASE",
            "SUB2API_API_KEY",
            "SUB2API_AUTH_HEADER",
            "SUB2_GROUP_IDS",
            "SUB2_CONCURRENCY",
            "SUB2_PRIORITY",
            "SUB2API_PROXY_KEY",
            "API_TOKEN",
            "AUTO_MANAGE_INTERVAL",
            "AUTO_CHILD_BATCH_LIMIT",
            "AUTO_HEAL_INTERVAL",
            "WEBHOOK_URL",
            "PORTER_5030_BASE",
            "FETCHER_5020_BASE",
            "AUTO_RESTOCK_WATERMARK",
            "AUTO_MAX_KICK_PER_CYCLE",
            "MAX_WORKSPACES_PER_ACCOUNT",
            "AUTO_DONOR_RETRY_HOURS",
            "AUTO_OFFPEAK_WINDOW",
        )
        for k in allowed_keys:
            if k in body:
                updates[k] = str(body.get(k) if body.get(k) is not None else "").strip()
        for bk in (
            "AUTO_MANAGE_ENABLED",
            "AUTO_MOTHER_SYNC",
            "AUTO_PROMOTE_OWNERS",
            "AUTO_PROCESS_CHILDREN",
            "AUTO_PUSH_SUB2",
            "AUTO_DELETE_DEAD_SUB2",
            "AUTO_SUB2_REVERSE_HEAL",
            "AUTO_ROTATE_EXHAUSTED_7D",
            "AUTO_DAILY_DIGEST",
            "AUTO_CLEAR_STALE_INVITES",
            "AUTO_SYNC_5030",
            "AUTO_RESTOCK_5020",
            "AUTO_DAILY_BACKUP",
            "AUTO_RETRY_DONOR",
            "AUTO_CONVERGE_ON_IMPORT",
            "AUTO_MATRIX_MODE",
            "AUTO_CROSS_JOIN",
            "AUTO_KICK_QUOTA",
            "AUTO_REBIND_2FA",
        ):
            if bk in body:
                updates[bk] = "1" if bool(body.get(bk)) else "0"
        if "PROXY_POOL" in body:
            pool = parse_proxy_pool(body.get("PROXY_POOL"))
            updates["PROXY_POOL"] = json.dumps(pool, ensure_ascii=False)
            if pool:
                team_config.set_global_proxy_pool(pool)
        if body.get("WEBUI_PASSWORD") is not None and str(body.get("WEBUI_PASSWORD")).strip():
            updates["WEBUI_PASSWORD"] = str(body.get("WEBUI_PASSWORD")).strip()
        if updates:
            settings.update_env(updates)
            store.notify_change()
        return jsonify({"ok": True})

    @app.route("/api/proxy-chain/action", methods=["POST"])
    def api_proxy_chain_action():
        body = request.get_json(silent=True) or {}
        action = str(body.get("action") or "status").strip().lower()
        if action == "save_and_start":
            cfg = chain.load_config()
            first_hop = str(body.get("first_hop") or cfg.get("first_hop") or "http://127.0.0.1:7897").strip()
            raw_up = body.get("upstreams_text") or body.get("upstreams")
            upstreams = _parse_upstream_text(raw_up) if isinstance(raw_up, str) else list(cfg.get("upstreams") or [])
            try:
                base_port = int(body.get("base_port") or cfg.get("base_port") or 31300)
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "base_port 必须为数字"}), 400
            if base_port < 1024 or base_port > 65000:
                return jsonify({"ok": False, "error": "base_port 需在 1024..65000 之间"}), 400
            cfg.update({"enabled": True, "first_hop": first_hop, "base_port": base_port, "upstreams": upstreams})
            chain.save_config(cfg)
            st = chain.start_from_config()
            if st.get("local_proxies"):
                settings.update_env({"PROXY_POOL": json.dumps(st["local_proxies"])})
                team_config.set_global_proxy_pool(st["local_proxies"])
            return jsonify({"ok": True, "status": st})
        if action == "start":
            st = chain.start_from_config()
            return jsonify({"ok": True, "status": st})
        if action == "stop":
            chain.stop()
            return jsonify({"ok": True, "status": chain.status()})
        if action == "probe":
            pool = settings.proxy_pool()
            probe_res = probe_proxies(pool, router=runner.proxy_router)
            store.notify_change()
            return jsonify({"ok": True, **probe_res, "proxies": runner.proxy_router.snapshot(pool)})
        if action == "reset_router":
            runner.proxy_router.reset()
            store.notify_change()
            return jsonify({"ok": True, "proxies": runner.proxy_router.snapshot(settings.proxy_pool())})
        return jsonify({"ok": True, "status": chain.status(), "proxies": runner.proxy_router.snapshot(settings.proxy_pool())})

    @app.route("/api/sms/probe", methods=["POST"])
    def api_sms_probe():
        body = request.get_json(silent=True) or {}
        cfg = runner.sms_config()
        if body.get("api_base"):
            cfg.api_base = str(body.get("api_base")).strip()
        if body.get("auth_code") is not None:
            cfg.auth_code = str(body.get("auth_code") or "").strip()
        c = SmsReceiverClient(cfg)
        try:
            return jsonify(c.probe())
        finally:
            c.close()

    @app.route("/api/sub2/probe", methods=["POST"])
    def api_sub2_probe():
        body = request.get_json(silent=True) or {}
        cfg = runner.sub2_config()
        if body.get("api_base"):
            cfg.api_base = str(body.get("api_base")).strip()
        if body.get("api_key"):
            cfg.api_key = str(body.get("api_key")).strip()
        c = Sub2ApiClient(cfg)
        try:
            return jsonify(c.probe_pool_access())
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

    @app.route("/api/sub2/groups")
    def api_sub2_groups():
        c = Sub2ApiClient(runner.sub2_config())
        try:
            return jsonify({"ok": True, "groups": c.list_groups()})
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc), "groups": []}), 400

    # ==================== MATRIX ENGINE (MAXIMIZE CODEX CREDENTIALS) ====================
    @app.route("/api/matrix/credentials", methods=["GET"])
    def api_matrix_credentials():
        ws = str(request.args.get("workspace") or "").strip()
        st = str(request.args.get("status") or "").strip()
        return jsonify(
            {
                "ok": True,
                "matrix": matrix.status(),
                "matrix_stats": store.seat_credential_stats(),
                "credentials": store.list_seat_credentials(workspace_id=ws, status=st, limit=2000, include_secrets=False),
            }
        )

    @app.route("/api/matrix/run", methods=["POST"])
    def api_matrix_run():
        body = request.get_json(silent=True) or {}
        mode = str(body.get("mode") or "full").strip().lower()
        if mode not in {"full", "discover_group", "fill_seats", "harvest", "quota", "heal_replace", "handover"}:
            return jsonify({"ok": False, "error": f"未知矩阵模式: {mode}"}), 400
        if runner.batch_state().get("active"):
            return jsonify({"ok": False, "busy": True, "error": "当前有批量/单号任务运行中，请等待完成或先停止"}), 409
        if matrix.status().get("active") or reconciler.status().get("active"):
            return jsonify({"ok": True, "busy": True, "matrix": matrix.status()})

        allow_cross = bool(body.get("allow_cross_join", settings.get_bool("AUTO_CROSS_JOIN", True)))
        kick_quota = bool(body.get("kick_on_quota_exhausted", settings.get_bool("AUTO_KICK_QUOTA", False)))
        rebind_2fa = bool(body["rebind_2fa"]) if "rebind_2fa" in body else settings.get_bool("AUTO_REBIND_2FA", False)
        auto_sub2 = bool(body["auto_sub2"]) if "auto_sub2" in body else settings.get_bool("AUTO_PUSH_SUB2", True)
        ws_id = str(body.get("workspace_id") or "").strip()
        ids = [str(x).strip() for x in (body.get("ids") or []) if str(x).strip()]
        try:
            conc = max(1, min(32, int(body.get("concurrency") or settings.get_int("MAX_CONCURRENCY", 3, minimum=1, maximum=32))))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "concurrency 必须为数字"}), 400

        def _bg():
            try:
                if mode == "full":
                    reconciler.run_full(
                        allow_cross_join=allow_cross,
                        rebind_2fa=rebind_2fa,
                        kick_on_quota_exhausted=kick_quota,
                        auto_sub2=auto_sub2,
                        concurrency=conc,
                        workspace_id=ws_id,
                        ids=ids or None,
                    )
                elif mode == "discover_group":
                    matrix._set_state(
                        active=True,
                        phase="discover",
                        message="正在换2FA并按 Workspace ID 分组..." if rebind_2fa else "正在登录查席位并按 Workspace ID 分组...",
                        last_error="",
                    )
                    r = matrix.discover_and_group_accounts(ids or None, rebind_2fa=rebind_2fa, concurrency=conc)
                    msg = f"登录 {r.get('logged_in', 0)} · 识别空间 {r['workspaces_found']}" + (f" · 换2FA {r['rebound']}" if r.get("rebound") else "")
                    matrix._set_state(active=False, phase="idle", message=msg, last_summary=msg, last_run_at=matrix.status().get("last_run_at") or "")
                elif mode == "fill_seats":
                    matrix._set_state(
                        active=True,
                        phase="fill",
                        message=f"正在拉入已选 {len(ids)} 个账号填满空位..." if ids else "正在用健康账号自动填满工作空间席位...",
                        last_error="",
                    )
                    r = matrix.fill_workspace_seats(
                        [ws_id] if ws_id else None,
                        account_ids=ids or None,
                        allow_cross_join=allow_cross,
                        concurrency=conc,
                    )
                    msg = f"自动填满席位 {r['joined']}/{r['attempted']}"
                    matrix._set_state(active=False, phase="idle", message=msg, last_summary=msg)
                elif mode == "harvest":
                    matrix._set_state(active=True, phase="harvest", message="正在获取全空间 Codex OAuth 凭证与额度...", last_error="")
                    r = matrix.harvest_matrix_credentials(workspace_id=ws_id, cred_ids=ids or None, refresh_all=bool(body.get("refresh_all")), concurrency=conc)
                    extra_s2 = ""
                    if auto_sub2:
                        s2 = reconciler.push_unpushed_to_sub2(workspace_id=ws_id, cred_ids=ids or None)
                        extra_s2 = f" · 推Sub2 {s2.get('pushed', 0)}"
                    msg = f"获取凭证 {r['harvested']}/{r['attempted']} · 异常 {r['abnormal']}{extra_s2}"
                    matrix._set_state(active=False, phase="idle", message=msg, last_summary=msg)
                elif mode == "quota":
                    matrix._set_state(active=True, phase="quota", message="正在刷新矩阵各空间 Codex 5h/7d 实时额度...", last_error="")
                    r = matrix.probe_matrix_quotas(workspace_id=ws_id, cred_ids=ids or None, concurrency=conc)
                    msg = f"已测额度 {r['checked']}/{r['attempted']} · 异常 {r['abnormal']}"
                    matrix._set_state(active=False, phase="idle", message=msg, last_summary=msg)
                elif mode == "heal_replace":
                    matrix._set_state(active=True, phase="heal", message="正在并发巡检额度/废号、踢出并换号补位取凭证...", last_error="")
                    r = matrix.heal_and_replace_abnormal(
                        workspace_id=ws_id,
                        kick_on_quota_exhausted=kick_quota,
                        backfill=True,
                        allow_cross_join=allow_cross,
                        concurrency=conc,
                    )
                    extra_s2 = ""
                    if settings.get_bool("AUTO_DELETE_DEAD_SUB2", True):
                        c_res = reconciler.cleanup_dead_sub2_accounts(workspace_id=ws_id)
                        if int(c_res.get("cleaned") or 0) > 0:
                            extra_s2 += f" · 清Sub2废号 {c_res['cleaned']}"
                    if auto_sub2:
                        s2 = reconciler.push_unpushed_to_sub2(workspace_id=ws_id)
                        extra_s2 += f" · 推Sub2 {s2.get('pushed', 0)}"
                    msg = f"巡检 {r['checked']} · 踢废 {r['kicked']} · 补位 {r['backfilled']} · 取凭证 {r['harvested']}{extra_s2}"
                    matrix._set_state(active=False, phase="idle", message=msg, last_summary=msg)
                elif mode == "handover":
                    matrix._set_state(active=True, phase="handover", message="正在将无法接码的带空间号换血交接给已接码健康号并退出腾位...", last_error="")
                    r = matrix.handover_oauth_blocked_seats(account_ids=ids or None, workspace_id=ws_id, concurrency=conc)
                    msg = f"交接 {r['handed_over']} 空间 · 拉入 {r['invited']} 健康号 · 退出腾位 {r['exited']}"
                    matrix._set_state(active=False, phase="idle", message=msg, last_summary=msg)
            except Exception as exc:
                matrix._set_state(active=False, phase="error", last_error=str(exc)[:260], message=f"矩阵任务异常: {exc}")

        threading.Thread(target=_bg, name=f"MatrixRun-{mode}", daemon=True).start()
        return jsonify({"ok": True, "started": True, "mode": mode, "matrix": matrix.status()})

    @app.route("/api/matrix/stop", methods=["POST"])
    def api_matrix_stop():
        matrix.stop()
        return jsonify({"ok": True, "matrix": matrix.status()})

    @app.route("/api/matrix/logs/clear", methods=["POST"])
    def api_matrix_logs_clear():
        matrix.clear_logs()
        return jsonify({"ok": True, "matrix": matrix.status()})

    @app.route("/api/sub2/cleanup-dead", methods=["POST"])
    def api_sub2_cleanup_dead():
        body = request.get_json(silent=True) or {}
        ws = str(body.get("workspace_id") or "").strip()
        res = reconciler.cleanup_dead_sub2_accounts(workspace_id=ws)
        return jsonify({"ok": True, **res})

    @app.route("/api/sub2/reverse-heal", methods=["POST"])
    def api_sub2_reverse_heal():
        body = request.get_json(silent=True) or {}
        ws = str(body.get("workspace_id") or "").strip()
        conc = settings.get_int("MAX_CONCURRENCY", 3, minimum=1, maximum=32)
        res = reconciler.sync_sub2_reverse_health(workspace_id=ws, concurrency=conc)
        return jsonify({"ok": True, **res})

    @app.route("/api/matrix/rotate-7d", methods=["POST"])
    def api_matrix_rotate_7d():
        body = request.get_json(silent=True) or {}
        ws = str(body.get("workspace_id") or "").strip()
        conc = settings.get_int("MAX_CONCURRENCY", 3, minimum=1, maximum=32)
        res = reconciler.rotate_exhausted_seats(workspace_id=ws, concurrency=conc)
        return jsonify({"ok": True, **res})

    @app.route("/api/webhook/test", methods=["POST"])
    def api_webhook_test():
        body = request.get_json(silent=True) or {}
        url = str(body.get("webhook_url") or settings.get("WEBHOOK_URL", "")).strip()
        if not url:
            return jsonify({"ok": False, "error": "请先填写 WEBHOOK_URL"}), 400
        from .notifier import send_webhook

        res = send_webhook(url, "Webhook 连通性测试", "GPT Team Manager 自动化通知通道配置成功。", level="success")
        return jsonify(res), (200 if res.get("ok") else 400)

    @app.route("/api/integrations/sync-5030", methods=["POST"])
    def api_sync_5030():
        from .integrations import sync_materials_to_porter5030

        res = sync_materials_to_porter5030(settings, store, force=True, log_fn=lambda m, l="INFO": matrix.log(m, level=l))
        return jsonify(res), (200 if res.get("ok") else 400)

    @app.route("/api/integrations/restock-5020", methods=["POST"])
    def api_restock_5020():
        from .integrations import restock_from_fetcher5020

        body = request.get_json(silent=True) or {}
        cnt = max(1, min(20, int(body.get("count") or 2)))
        res = restock_from_fetcher5020(settings, store, max_pull=cnt, log_fn=lambda m, l="INFO": matrix.log(m, level=l))
        if int(res.get("imported") or 0) > 0:
            auto_mgr.notify_accounts_imported(int(res["imported"]))
        return jsonify(res), (200 if res.get("ok") else 400)

    @app.route("/api/integrations/backup-now", methods=["POST"])
    def api_backup_now():
        from .integrations import backup_database_and_config

        res = backup_database_and_config(settings, retain_days=7, log_fn=lambda m, l="INFO": matrix.log(m, level=l))
        return jsonify(res)

    @app.route("/api/integrations/clear-stale-invites", methods=["POST"])
    def api_clear_stale_invites():
        from .integrations import cleanup_stale_pending_invites

        res = cleanup_stale_pending_invites(
            settings,
            store,
            router=runner.proxy_router,
            log_fn=lambda m, l="INFO": matrix.log(m, level=l),
        )
        return jsonify({"ok": True, **res})

    @app.route("/api/matrix/export", methods=["POST"])
    def api_matrix_export():
        body = request.get_json(silent=True) or {}
        fmt = str(body.get("format") or "codex_auth").strip().lower()
        ids = [str(i).strip() for i in (body.get("ids") or []) if str(i).strip()]
        ws = str(body.get("workspace_id") or "").strip()
        mark = bool(body.get("mark_exported", False))
        rows = (
            store.list_seat_credentials_by_ids(ids, include_secrets=True)
            if ids
            else store.list_seat_credentials(workspace_id=ws, status="with_oauth", limit=2000, include_secrets=True)
        )
        rows = [
            r
            for r in rows
            if r.get("seat_status") != "kicked"
            and str(r.get("plan_type") or "").strip().lower() != "free"
            and (r.get("access_token") or r.get("refresh_token"))
        ]
        exported_ids = [r["id"] for r in rows]
        if fmt == "codex_auth":
            content = json.dumps(build_codex_auth_bundle(rows), ensure_ascii=False, indent=2)
            filename = f"matrix-codex-auth-{len(rows)}.json"
        elif fmt == "sub2api":
            cfg = runner.sub2_config()
            payload = build_sub2api_export_payload(
                rows,
                concurrency=cfg.concurrency,
                priority=cfg.priority,
                proxy_key=cfg.proxy_key,
                group_ids=cfg.group_ids,
            )
            exported_ids = [r["id"] for r in rows if r.get("access_token") and r.get("refresh_token")]
            content = json.dumps(payload, ensure_ascii=False, indent=2)
            filename = f"matrix-sub2api-{len(payload.get('accounts') or [])}.json"
        elif fmt == "refresh_tokens":
            lines = [f"{r['email']}----{r['workspace_id'][:8]}----{r['refresh_token']}" for r in rows if r.get("refresh_token")]
            content = "\n".join(lines)
            filename = f"matrix-refresh-tokens-{len(lines)}.txt"
        else:
            return jsonify({"ok": False, "error": f"不支持的导出格式: {fmt}"}), 400

        if mark and exported_ids:
            store.mark_seat_credentials_exported(exported_ids)
        return jsonify({"ok": True, "count": len(exported_ids), "exported_ids": exported_ids, "filename": filename, "content": content})

    @app.route("/api/matrix/push-sub2", methods=["POST"])
    def api_matrix_push_sub2():
        body = request.get_json(silent=True) or {}
        ids = [str(i).strip() for i in (body.get("ids") or []) if str(i).strip()]
        ws = str(body.get("workspace_id") or "").strip()
        res = reconciler.push_unpushed_to_sub2(workspace_id=ws, cred_ids=ids or None)
        if res.get("total", 0) == 0:
            err = (res.get("errors") or ["没有可推送的矩阵 OAuth 凭证"])[0]
            return jsonify({"ok": False, "error": err}), 400
        return jsonify({"ok": len(res.get("errors") or []) == 0, "pushed": res["pushed"], "total": res["total"], "errors": res["errors"]})

    return app
