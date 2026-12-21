"""SQLite (WAL) store for sub-accounts, protected mother snapshots, pipeline progress, quota, exports & logs."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

try:
    import orjson as _orjson

    def _json_dumps(obj: Any) -> str:
        return _orjson.dumps(obj).decode("utf-8")

    def _json_loads(raw: str | bytes) -> Any:
        return _orjson.loads(raw)
except Exception:

    def _json_dumps(obj: Any) -> str:
        return json.dumps(obj, ensure_ascii=False)

    def _json_loads(raw: str | bytes) -> Any:
        return json.loads(raw)

from teamctl.vendor.totp import normalize_totp_secret

from .domain import AccountKind, classify_account


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def account_id_for_email(email: str) -> str:
    return hashlib.sha256(email.strip().casefold().encode("utf-8")).hexdigest()[:24]


def seat_cred_id(email: str, workspace_id: str) -> str:
    raw = f"{email.strip().casefold()}:{workspace_id.strip().casefold()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _is_ignorable_import_line(line: str) -> bool:
    s = line.strip()
    if not s or s.startswith("#"):
        return True
    if (s.startswith("===") and s.endswith("===")) or (s.startswith("---") and s.endswith("---")):
        return True
    return any(s.startswith(prefix) for prefix in ("登录教程", "使用说明", "卡密内容", "注意事项", "发货内容"))


def parse_account_line_full(raw: str) -> tuple[str, str, str, str, str] | None:
    """Parse 3-part or multi-part account lines: email----password----[extra...]----totp[----extra_url]."""
    line = str(raw or "").strip()
    if _is_ignorable_import_line(line):
        return None
    for sep in ("----", "====", "|"):
        if sep not in line:
            continue
        parts = line.split(sep)
        if len(parts) < 3:
            continue
        email = parts[0].strip()
        if "@" not in email or " " in email:
            continue
        extra_url = ""
        last_part = parts[-1].strip()
        if len(parts) >= 4 and last_part.lower().startswith(("http://", "https://")):
            extra_url = last_part
            body_parts = parts[1:-1]
        else:
            body_parts = parts[1:]
        if len(body_parts) < 2:
            continue
        password = body_parts[0].strip()
        if not password:
            continue
        totp = ""
        for cand in (body_parts[-1].strip(), body_parts[1].strip()):
            if not cand or "@" in cand or " " in cand:
                continue
            try:
                norm = normalize_totp_secret(cand)
                if len(norm) >= 16:
                    totp = norm
                    break
            except ValueError:
                continue
        if totp:
            return email, password, totp, extra_url, line
    return None


def parse_account_line(raw: str) -> tuple[str, str, str] | None:
    parsed = parse_account_line_full(raw)
    return (parsed[0], parsed[1], parsed[2]) if parsed is not None else None


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class AccountDB:
    """Thread-safe WAL-mode SQLite store for GPT Team Manager."""

    _SQL_HAS_OAUTH = "(access_token != '' OR refresh_token != '')"
    _VALID_COLUMNS = frozenset(
        {
            "email",
            "password",
            "totp_secret",
            "old_totp_secret",
            "pending_totp_secret",
            "original_line",
            "target_mother",
            "team_profile",
            "team_account_id",
            "team_user_id",
            "team_role",
            "team_status",
            "rebind_ok",
            "login_ok",
            "sms_ok",
            "phone_required",
            "phone_number",
            "sms_account_id",
            "joined_ok",
            "owner_ok",
            "quota_ok",
            "web_access_token",
            "access_token",
            "refresh_token",
            "id_token",
            "chatgpt_account_id",
            "plan_type",
            "expires_at",
            "last_refresh",
            "quota_5h_pct",
            "quota_5h_reset",
            "quota_7d_pct",
            "quota_7d_reset",
            "quota_allowed",
            "quota_checked_at",
            "sub2_account_id",
            "sub2_status",
            "sub2_error",
            "status",
            "stage",
            "message",
            "error_code",
            "proxy_used",
            "note",
            "export_count",
            "last_exported_at",
            "discovered_workspaces",
            "account_health",
            "is_protected",
            "logs_json",
            "updated_at",
        }
    )

    _VALID_SEAT_COLUMNS = frozenset(
        {
            "account_id",
            "invited_by",
            "team_user_id",
            "team_role",
            "seat_status",
            "access_token",
            "refresh_token",
            "id_token",
            "plan_type",
            "expires_at",
            "last_refresh",
            "quota_5h_pct",
            "quota_5h_reset",
            "quota_7d_pct",
            "quota_7d_reset",
            "quota_allowed",
            "quota_ok",
            "quota_checked_at",
            "sub2_account_id",
            "sub2_status",
            "sub2_error",
            "export_count",
            "last_exported_at",
            "last_error",
        }
    )

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self._local = threading.local()
        self._all_conns: dict[int, tuple[threading.Thread, sqlite3.Connection]] = {}
        self._conn_list_lock = threading.Lock()
        self._write_lock = threading.RLock()
        self._init_lock = threading.RLock()
        self._initialized = False
        self._version = 0
        self._change_cond = threading.Condition()
        self._acct_lock_guard = threading.Lock()
        self._acct_locks: dict[str, tuple[int, int]] = {}
        self._pending_logs: list[tuple[str, str]] = []
        self._cache_lock = threading.Lock()
        self._cache_ver = -1
        self._stats_cache: dict[str, int] | None = None
        self._list_cache: dict[tuple[str, str, int], list[dict[str, Any]]] = {}

    def close(self) -> None:
        try:
            self.flush_logs()
        except Exception:
            pass
        with self._conn_list_lock:
            conns = [c for _th, c in self._all_conns.values()]
            self._all_conns.clear()
        for c in conns:
            try:
                c.close()
            except Exception:
                pass
        self._local = threading.local()

    def flush_logs(self) -> int:
        with self._write_lock:
            if not self._pending_logs:
                return 0
            batch = list(self._pending_logs)
            self._pending_logs.clear()
            conn = self._conn()
            conn.executemany("INSERT INTO account_logs (account_id, line) VALUES (?, ?)", batch)
            conn.commit()
            return len(batch)

    @contextmanager
    def try_lock_account(self, account_id: str) -> Iterator[bool]:
        aid = str(account_id or "").strip()
        if not aid:
            yield True
            return
        tid = threading.get_ident()
        acquired = False
        with self._acct_lock_guard:
            owner = self._acct_locks.get(aid)
            if owner is None:
                self._acct_locks[aid] = (tid, 1)
                acquired = True
            elif owner[0] == tid:
                self._acct_locks[aid] = (tid, owner[1] + 1)
                acquired = True
        if not acquired:
            yield False
            return
        try:
            yield True
        finally:
            with self._acct_lock_guard:
                owner = self._acct_locks.get(aid)
                if owner and owner[0] == tid:
                    if owner[1] <= 1:
                        self._acct_locks.pop(aid, None)
                    else:
                        self._acct_locks[aid] = (tid, owner[1] - 1)

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=10000")
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.execute("PRAGMA cache_size=-16000")
            conn.execute("PRAGMA mmap_size=67108864")
            self._local.conn = conn
            cur_th = threading.current_thread()
            cur_tid = threading.get_ident()
            stale_conns: list[sqlite3.Connection] = []
            with self._conn_list_lock:
                for tid_k in list(self._all_conns.keys()):
                    th_k, conn_k = self._all_conns[tid_k]
                    if tid_k == cur_tid or not th_k.is_alive():
                        self._all_conns.pop(tid_k, None)
                        stale_conns.append(conn_k)
                self._all_conns[cur_tid] = (cur_th, conn)
            for sc in stale_conns:
                try:
                    sc.close()
                except Exception:
                    pass
        if not self._initialized:
            self._ensure_schema(conn)
        return conn

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        with self._init_lock:
            if self._initialized:
                return
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS child_accounts (
                    id TEXT PRIMARY KEY,
                    email TEXT NOT NULL UNIQUE,
                    password TEXT NOT NULL DEFAULT '',
                    totp_secret TEXT NOT NULL DEFAULT '',
                    old_totp_secret TEXT NOT NULL DEFAULT '',
                    pending_totp_secret TEXT NOT NULL DEFAULT '',
                    original_line TEXT NOT NULL DEFAULT '',
                    target_mother TEXT NOT NULL DEFAULT 'auto',
                    team_profile TEXT NOT NULL DEFAULT '',
                    team_account_id TEXT NOT NULL DEFAULT '',
                    team_user_id TEXT NOT NULL DEFAULT '',
                    team_role TEXT NOT NULL DEFAULT '',
                    team_status TEXT NOT NULL DEFAULT '',
                    rebind_ok INTEGER NOT NULL DEFAULT 0,
                    login_ok INTEGER NOT NULL DEFAULT 0,
                    sms_ok INTEGER NOT NULL DEFAULT 0,
                    phone_required INTEGER NOT NULL DEFAULT 0,
                    phone_number TEXT NOT NULL DEFAULT '',
                    sms_account_id TEXT NOT NULL DEFAULT '',
                    joined_ok INTEGER NOT NULL DEFAULT 0,
                    owner_ok INTEGER NOT NULL DEFAULT 0,
                    quota_ok INTEGER NOT NULL DEFAULT 0,
                    web_access_token TEXT NOT NULL DEFAULT '',
                    access_token TEXT NOT NULL DEFAULT '',
                    refresh_token TEXT NOT NULL DEFAULT '',
                    id_token TEXT NOT NULL DEFAULT '',
                    chatgpt_account_id TEXT NOT NULL DEFAULT '',
                    plan_type TEXT NOT NULL DEFAULT '',
                    expires_at TEXT NOT NULL DEFAULT '',
                    last_refresh TEXT NOT NULL DEFAULT '',
                    quota_5h_pct INTEGER,
                    quota_5h_reset INTEGER,
                    quota_7d_pct INTEGER,
                    quota_7d_reset INTEGER,
                    quota_allowed INTEGER,
                    quota_checked_at TEXT NOT NULL DEFAULT '',
                    sub2_account_id TEXT NOT NULL DEFAULT '',
                    sub2_status TEXT NOT NULL DEFAULT '',
                    sub2_error TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    stage TEXT NOT NULL DEFAULT '未执行',
                    message TEXT NOT NULL DEFAULT '',
                    error_code TEXT NOT NULL DEFAULT '',
                    proxy_used TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    export_count INTEGER NOT NULL DEFAULT 0,
                    last_exported_at TEXT NOT NULL DEFAULT '',
                    logs_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_child_status ON child_accounts(status);
                CREATE INDEX IF NOT EXISTS idx_child_team ON child_accounts(team_profile);
                CREATE INDEX IF NOT EXISTS idx_child_updated ON child_accounts(updated_at DESC);

                CREATE TABLE IF NOT EXISTS account_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id TEXT NOT NULL,
                    line TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_acclogs_aid ON account_logs(account_id, id DESC);

                CREATE TABLE IF NOT EXISTS mother_snapshots (
                    profile TEXT PRIMARY KEY,
                    email TEXT NOT NULL DEFAULT '',
                    account_id TEXT NOT NULL DEFAULT '',
                    protected INTEGER NOT NULL DEFAULT 1,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    role TEXT NOT NULL DEFAULT '',
                    plan_type TEXT NOT NULL DEFAULT '',
                    seats_used INTEGER NOT NULL DEFAULT 0,
                    seats_entitled INTEGER NOT NULL DEFAULT 0,
                    pending_invites INTEGER NOT NULL DEFAULT 0,
                    token_status TEXT NOT NULL DEFAULT '',
                    members_json TEXT NOT NULL DEFAULT '[]',
                    invites_json TEXT NOT NULL DEFAULT '[]',
                    last_error TEXT NOT NULL DEFAULT '',
                    synced_at TEXT NOT NULL DEFAULT '',
                    active_until TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS workspaces (
                    account_id TEXT PRIMARY KEY,
                    alias TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS seat_credentials (
                    id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL DEFAULT '',
                    email TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    invited_by TEXT NOT NULL DEFAULT '',
                    team_user_id TEXT NOT NULL DEFAULT '',
                    team_role TEXT NOT NULL DEFAULT '',
                    seat_status TEXT NOT NULL DEFAULT 'active',
                    access_token TEXT NOT NULL DEFAULT '',
                    refresh_token TEXT NOT NULL DEFAULT '',
                    id_token TEXT NOT NULL DEFAULT '',
                    plan_type TEXT NOT NULL DEFAULT '',
                    expires_at TEXT NOT NULL DEFAULT '',
                    last_refresh TEXT NOT NULL DEFAULT '',
                    quota_5h_pct INTEGER,
                    quota_5h_reset INTEGER,
                    quota_7d_pct INTEGER,
                    quota_7d_reset INTEGER,
                    quota_allowed INTEGER,
                    quota_ok INTEGER NOT NULL DEFAULT 0,
                    quota_checked_at TEXT NOT NULL DEFAULT '',
                    sub2_account_id TEXT NOT NULL DEFAULT '',
                    sub2_status TEXT NOT NULL DEFAULT '',
                    sub2_error TEXT NOT NULL DEFAULT '',
                    export_count INTEGER NOT NULL DEFAULT 0,
                    last_exported_at TEXT NOT NULL DEFAULT '',
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(email, workspace_id)
                );
                CREATE INDEX IF NOT EXISTS idx_seat_ws ON seat_credentials(workspace_id, seat_status);
                CREATE INDEX IF NOT EXISTS idx_seat_email ON seat_credentials(email);
                CREATE INDEX IF NOT EXISTS idx_seat_email_status ON seat_credentials(email, seat_status);
                CREATE INDEX IF NOT EXISTS idx_acclogs_aid_id ON account_logs(account_id, id DESC);
                """
            )
            cols = {r[1] for r in conn.execute("PRAGMA table_info(child_accounts)").fetchall()}
            if "pending_totp_secret" not in cols:
                conn.execute("ALTER TABLE child_accounts ADD COLUMN pending_totp_secret TEXT NOT NULL DEFAULT ''")
            if "discovered_workspaces" not in cols:
                conn.execute("ALTER TABLE child_accounts ADD COLUMN discovered_workspaces TEXT NOT NULL DEFAULT '[]'")
            if "account_health" not in cols:
                conn.execute("ALTER TABLE child_accounts ADD COLUMN account_health TEXT NOT NULL DEFAULT 'healthy'")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_child_health_status ON child_accounts(account_health, status)")
            if "is_protected" not in cols:
                conn.execute("ALTER TABLE child_accounts ADD COLUMN is_protected INTEGER NOT NULL DEFAULT 0")
            if "login_ok" not in cols:
                conn.execute("ALTER TABLE child_accounts ADD COLUMN login_ok INTEGER NOT NULL DEFAULT 0")
            if "web_access_token" not in cols:
                conn.execute("ALTER TABLE child_accounts ADD COLUMN web_access_token TEXT NOT NULL DEFAULT ''")
            mcols = {r[1] for r in conn.execute("PRAGMA table_info(mother_snapshots)").fetchall()}
            if "active_until" not in mcols:
                conn.execute("ALTER TABLE mother_snapshots ADD COLUMN active_until TEXT NOT NULL DEFAULT ''")
            conn.commit()
            self._initialized = True

    def notify_change(self) -> int:
        with self._change_cond:
            self._version += 1
            ver = self._version
            with self._cache_lock:
                self._cache_ver = -1
                self._stats_cache = None
                self._list_cache.clear()
            self._change_cond.notify_all()
        return ver

    def version(self) -> int:
        with self._change_cond:
            return self._version

    def wait_for_change(self, last_version: int, timeout: float = 15.0) -> int:
        with self._change_cond:
            if self._version == last_version:
                self._change_cond.wait(timeout=timeout)
            return self._version

    def recover_interrupted_state(self) -> int:
        with self._write_lock:
            conn = self._conn()
            now = utc_now()
            cur = conn.execute(
                """
                UPDATE child_accounts
                SET status = 'failed',
                    stage = '中断恢复',
                    message = '服务重启，运行中任务已标记中断（可重试）',
                    updated_at = ?
                WHERE status = 'running'
                """,
                (now,),
            )
            conn.commit()
        changed = int(cur.rowcount or 0)
        if changed:
            self.notify_change()
        return changed

    _SQL_LIST_PROJECTION = """
        id, email, target_mother, team_profile, team_account_id, team_user_id, team_role, team_status,
        rebind_ok, login_ok, sms_ok, phone_required, phone_number, sms_account_id, joined_ok, owner_ok, quota_ok,
        chatgpt_account_id, plan_type, expires_at, last_refresh,
        quota_5h_pct, quota_5h_reset, quota_7d_pct, quota_7d_reset, quota_allowed, quota_checked_at,
        sub2_account_id, sub2_status, sub2_error,
        status, stage, message, error_code, proxy_used, note,
        export_count, last_exported_at, discovered_workspaces, account_health, is_protected, created_at, updated_at,
        (password != '' AND totp_secret != '') AS has_material,
        (access_token != '' OR refresh_token != '') AS has_oauth,
        (sub2_account_id != '') AS has_sub2,
        (password != '') AS has_password,
        (totp_secret != '') AS has_totp,
        (web_access_token != '') AS has_web_token,
        (access_token != '') AS has_access_token,
        (refresh_token != '') AS has_refresh_token,
        (id_token != '') AS has_id_token,
        CASE WHEN length(totp_secret) > 8 THEN substr(totp_secret, 1, 4) || '…' || substr(totp_secret, -4) ELSE totp_secret END AS totp_masked,
        CASE WHEN length(old_totp_secret) > 8 THEN substr(old_totp_secret, 1, 4) || '…' || substr(old_totp_secret, -4) ELSE old_totp_secret END AS old_totp_masked
    """

    @staticmethod
    def _mask_row(row: sqlite3.Row, *, include_secrets: bool = False, logs: list[str] | None = None) -> dict[str, Any]:
        d = dict(row)
        if logs is not None:
            d["logs"] = logs
        elif "logs_json" in d:
            try:
                parsed = _json_loads(d.pop("logs_json", "[]") or "[]")
                d["logs"] = parsed if isinstance(parsed, list) else []
            except Exception:
                d["logs"] = []
        else:
            d["logs"] = []
        if "has_material" in d:
            d["has_material"] = bool(d["has_material"])
            d["has_oauth"] = bool(d["has_oauth"])
            d["has_sub2"] = bool(d["has_sub2"])
            d["has_password"] = bool(d["has_password"])
            d["has_totp"] = bool(d["has_totp"])
            d["has_web_token"] = bool(d.get("has_web_token"))
            d["has_access_token"] = bool(d["has_access_token"])
            d["has_refresh_token"] = bool(d["has_refresh_token"])
            d["has_id_token"] = bool(d["has_id_token"])
            d["account_kind"] = classify_account(d).value
            return d
        d["has_material"] = bool(d.get("password") and d.get("totp_secret"))
        d["has_oauth"] = bool(d.get("access_token") or d.get("refresh_token"))
        d["has_sub2"] = bool(d.get("sub2_account_id"))
        d["account_kind"] = classify_account(d).value
        if not include_secrets:
            for key in ("web_access_token", "access_token", "refresh_token", "id_token"):
                val = str(d.get(key) or "")
                out_key = "has_web_token" if key == "web_access_token" else f"has_{key}"
                d[out_key] = bool(val)
                d.pop(key, None)
            pwd = str(d.get("password") or "")
            d["has_password"] = bool(pwd)
            d.pop("password", None)
            totp = str(d.get("totp_secret") or "")
            d["has_totp"] = bool(totp)
            d["totp_masked"] = (totp[:4] + "…" + totp[-4:]) if len(totp) > 8 else totp
            d.pop("totp_secret", None)
            old_t = str(d.get("old_totp_secret") or "")
            d["old_totp_masked"] = (old_t[:4] + "…" + old_t[-4:]) if len(old_t) > 8 else old_t
            d.pop("old_totp_secret", None)
            d.pop("pending_totp_secret", None)
            d.pop("original_line", None)
        return d

    def get_account_logs(self, account_id: str, *, limit: int = 200) -> list[str]:
        self.flush_logs()
        conn = self._conn()
        aid = str(account_id)
        rows = conn.execute(
            "SELECT line FROM account_logs WHERE account_id = ? ORDER BY id DESC LIMIT ?",
            (aid, max(1, int(limit or 200))),
        ).fetchall()
        if rows:
            return [r[0] for r in reversed(rows)]
        legacy = conn.execute("SELECT logs_json FROM child_accounts WHERE id = ?", (aid,)).fetchone()
        if legacy and legacy[0]:
            try:
                parsed = _json_loads(legacy[0])
                if isinstance(parsed, list):
                    return [str(x) for x in parsed[-limit:]]
            except Exception:
                pass
        return []

    def import_lines(
        self,
        text: str,
        *,
        target_mother: str = "auto",
        overwrite_secrets: bool = True,
    ) -> dict[str, Any]:
        now = utc_now()
        added = 0
        updated = 0
        skipped = 0
        errors: list[str] = []
        target = str(target_mother or "auto").strip() or "auto"

        parsed_by_email: dict[str, tuple[str, str, str, str]] = {}
        for idx, raw_line in enumerate(str(text or "").splitlines(), start=1):
            s = raw_line.strip()
            if _is_ignorable_import_line(s):
                continue
            parsed = parse_account_line_full(s)
            if not parsed:
                skipped += 1
                if len(errors) < 20:
                    errors.append(f"第 {idx} 行格式无效（需 邮箱----密码----2FA）")
                continue
            email, password, totp, _, orig = parsed
            parsed_by_email[email.casefold()] = (password, totp, orig, email.casefold())

        if not parsed_by_email:
            return {"added": 0, "updated": 0, "skipped": skipped, "errors": errors}

        emails = list(parsed_by_email.keys())
        with self._write_lock:
            conn = self._conn()
            existing_map: dict[str, tuple[str, str, str, str]] = {}
            for off in range(0, len(emails), 500):
                chunk = emails[off : off + 500]
                ph = ",".join("?" for _ in chunk)
                for r in conn.execute(
                    f"SELECT id, email, password, totp_secret, status FROM child_accounts WHERE email IN ({ph})",
                    chunk,
                ).fetchall():
                    existing_map[str(r[1]).casefold()] = (str(r[0]), str(r[2]), str(r[3]), str(r[4]))

            inserts: list[tuple[Any, ...]] = []
            updates: list[tuple[Any, ...]] = []
            for email_l, (password, totp, orig, _) in parsed_by_email.items():
                ex = existing_map.get(email_l)
                if ex is None:
                    aid = account_id_for_email(email_l)
                    inserts.append((aid, email_l, password, totp, orig, target, now, now))
                    added += 1
                else:
                    ex_id, ex_pwd, ex_totp, ex_status = ex
                    if overwrite_secrets or not ex_pwd or not ex_totp:
                        secret_changed = (password != ex_pwd) or (totp != ex_totp)
                        reset_flag = 1 if (secret_changed and ex_status == "failed") else 0
                        updates.append(
                            (
                                password,
                                totp,
                                orig,
                                target,
                                target,
                                reset_flag,
                                reset_flag,
                                reset_flag,
                                reset_flag,
                                now,
                                ex_id,
                            )
                        )
                        updated += 1
                    else:
                        skipped += 1

            if inserts:
                conn.executemany(
                    """
                    INSERT INTO child_accounts (
                        id, email, password, totp_secret, original_line,
                        target_mother, status, stage, message, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', '已导入', '等待执行', ?, ?)
                    """,
                    inserts,
                )
            if updates:
                conn.executemany(
                    """
                    UPDATE child_accounts
                    SET password = ?, totp_secret = ?, original_line = ?,
                        target_mother = CASE WHEN ? != '' THEN ? ELSE target_mother END,
                        status = CASE WHEN ? THEN 'pending' ELSE status END,
                        stage = CASE WHEN ? THEN '已更新素材' ELSE stage END,
                        error_code = CASE WHEN ? THEN '' ELSE error_code END,
                        message = CASE WHEN ? THEN '已更新账密/2FA，等待重试' ELSE message END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    updates,
                )
            conn.commit()
        if added or updated:
            self.notify_change()
        return {"added": added, "updated": updated, "skipped": skipped, "errors": errors[:20]}

    def get_account(self, account_id: str, *, include_secrets: bool = False, include_logs: bool = True) -> dict[str, Any] | None:
        conn = self._conn()
        row = conn.execute("SELECT * FROM child_accounts WHERE id = ?", (str(account_id),)).fetchone()
        if row is None:
            return None
        logs = self.get_account_logs(str(account_id)) if include_logs else []
        return self._mask_row(row, include_secrets=include_secrets, logs=logs if logs else None)

    def get_account_by_email(self, email: str, *, include_secrets: bool = False, include_logs: bool = True) -> dict[str, Any] | None:
        conn = self._conn()
        row = conn.execute(
            "SELECT * FROM child_accounts WHERE email = ?",
            (str(email or "").strip().casefold(),),
        ).fetchone()
        if row is None:
            return None
        logs = self.get_account_logs(str(row["id"])) if include_logs else []
        return self._mask_row(row, include_secrets=include_secrets, logs=logs if logs else None)

    def _filter_where(self, filter_mode: str, search: str, workspace_id: str = "") -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        mode = str(filter_mode or "all").strip().lower()
        if mode == "needs_login":
            clauses.append("(login_ok = 0 AND rebind_ok = 0 AND sms_ok = 0)")
        elif mode == "needs_rebind":
            clauses.append("rebind_ok = 0")
        elif mode == "needs_sms":
            clauses.append("sms_ok = 0")
        elif mode == "needs_team":
            clauses.append("(joined_ok = 0 OR owner_ok = 0)")
        elif mode == "ready_owner":
            clauses.append("owner_ok = 1")
        elif mode == "has_oauth":
            clauses.append(self._SQL_HAS_OAUTH)
        elif mode == "quota_checked":
            clauses.append("quota_ok = 1")
        elif mode == "sub2_uploaded":
            clauses.append("sub2_account_id != ''")
        elif mode == "unexported":
            clauses.append(f"(export_count = 0 AND {self._SQL_HAS_OAUTH})")
        elif mode == "phone_required":
            clauses.append("phone_required = 1")
        elif mode == "failed":
            clauses.append("status = 'failed'")
        elif mode == "running":
            clauses.append("status = 'running'")
        elif mode == "healthy":
            clauses.append("(COALESCE(account_health, 'healthy') = 'healthy' AND COALESCE(team_status, '') != 'kicked')")
        elif mode == "abnormal":
            clauses.append("(COALESCE(account_health, 'healthy') != 'healthy' OR COALESCE(team_status, '') = 'kicked')")
        elif mode == "worker":
            clauses.append(
                f"(COALESCE(account_health, 'healthy') = 'healthy' AND COALESCE(team_status, '') NOT IN ('kicked', 'handed_over') "
                f"AND (sms_ok = 1 OR {self._SQL_HAS_OAUTH}))"
            )
        elif mode == "donor":
            clauses.append(
                "(COALESCE(account_health, '') = 'oauth_blocked' OR COALESCE(team_status, '') = 'handed_over' "
                "OR (error_code = 'email_otp_required' AND (login_ok = 1 OR rebind_ok = 1 OR team_account_id != '')))"
            )
        elif mode == "pending":
            clauses.append(
                f"(COALESCE(account_health, 'healthy') = 'healthy' AND COALESCE(team_status, '') NOT IN ('kicked', 'handed_over') "
                f"AND sms_ok = 0 AND NOT {self._SQL_HAS_OAUTH} "
                f"AND NOT (error_code = 'email_otp_required' AND (login_ok = 1 OR rebind_ok = 1 OR team_account_id != '')))"
            )
        elif mode == "dead":
            clauses.append(
                "((COALESCE(account_health, 'healthy') NOT IN ('', 'healthy', 'oauth_blocked') OR COALESCE(team_status, '') = 'kicked') "
                "AND COALESCE(team_status, '') != 'handed_over' "
                "AND NOT (error_code = 'email_otp_required' AND (login_ok = 1 OR rebind_ok = 1 OR team_account_id != '')))"
            )

        ws = str(workspace_id or "").strip()
        if ws == "__none__":
            clauses.append(
                "(team_account_id = '' AND chatgpt_account_id = '' "
                "AND NOT EXISTS (SELECT 1 FROM seat_credentials sc "
                "WHERE lower(sc.email) = lower(child_accounts.email) AND sc.seat_status != 'kicked'))"
            )
        elif ws:
            clauses.append(
                "(team_account_id = ? OR team_profile = ? "
                "OR EXISTS (SELECT 1 FROM seat_credentials sc "
                "WHERE sc.workspace_id = ? AND sc.seat_status != 'kicked' "
                "AND lower(sc.email) = lower(child_accounts.email)))"
            )
            params.extend([ws, ws, ws])

        q = str(search or "").strip().lower()
        if q:
            clauses.append(
                "(lower(email) LIKE ? ESCAPE '\\' OR lower(note) LIKE ? ESCAPE '\\' "
                "OR lower(team_profile) LIKE ? ESCAPE '\\' OR lower(team_account_id) LIKE ? ESCAPE '\\' "
                "OR lower(message) LIKE ? ESCAPE '\\' OR lower(sub2_account_id) LIKE ? ESCAPE '\\')"
            )
            like = f"%{_escape_like(q)}%"
            params.extend([like, like, like, like, like, like])
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        return where_sql, params

    def list_accounts(
        self,
        *,
        filter_mode: str = "all",
        search: str = "",
        workspace_id: str = "",
        limit: int = 500,
        include_secrets: bool = False,
        include_logs: bool = False,
    ) -> list[dict[str, Any]]:
        lim = max(1, min(2000, int(limit or 500)))
        flt = str(filter_mode or "all").strip().lower()
        q = str(search or "").strip()
        ws = str(workspace_id or "").strip()
        if not include_secrets and not include_logs:
            ver = self.version()
            ck = (flt, q, ws, lim)
            with self._cache_lock:
                if self._cache_ver == ver and ck in self._list_cache:
                    return [dict(item) for item in self._list_cache[ck]]

        conn = self._conn()
        where_sql, params = self._filter_where(flt, q, ws)
        cols_sql = "*" if (include_secrets or include_logs) else self._SQL_LIST_PROJECTION
        cur = conn.execute(
            f"""
            SELECT {cols_sql} FROM child_accounts
            {where_sql}
            ORDER BY
                CASE status WHEN 'running' THEN 0 WHEN 'failed' THEN 1 WHEN 'pending' THEN 2 ELSE 3 END,
                updated_at DESC
            LIMIT ?
            """,
            (*params, lim),
        )
        rows = cur.fetchall()
        out = [self._mask_row(r, include_secrets=include_secrets, logs=[] if not include_logs else None) for r in rows]
        if not include_secrets and not include_logs:
            ver_after = self.version()
            with self._cache_lock:
                if self._cache_ver != ver_after:
                    self._cache_ver = ver_after
                    self._stats_cache = None
                    self._list_cache.clear()
                if len(self._list_cache) > 16:
                    self._list_cache.clear()
                self._list_cache[(flt, q, ws, lim)] = [dict(item) for item in out]
        return out

    def list_accounts_by_ids(
        self, ids: list[str], *, include_secrets: bool = False
    ) -> list[dict[str, Any]]:
        clean = [str(i).strip() for i in ids if str(i).strip()]
        if not clean:
            return []
        conn = self._conn()
        placeholders = ",".join("?" for _ in clean)
        rows = conn.execute(
            f"SELECT * FROM child_accounts WHERE id IN ({placeholders}) ORDER BY updated_at DESC",
            tuple(clean),
        ).fetchall()
        return [self._mask_row(r, include_secrets=include_secrets, logs=[]) for r in rows]

    def stats(self) -> dict[str, int]:
        ver = self.version()
        with self._cache_lock:
            if self._cache_ver == ver and self._stats_cache is not None:
                return dict(self._stats_cache)
        conn = self._conn()
        row = conn.execute(
            f"""
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN login_ok = 0 AND rebind_ok = 0 AND sms_ok = 0 THEN 1 ELSE 0 END) AS needs_login,
                SUM(CASE WHEN login_ok = 1 OR rebind_ok = 1 OR sms_ok = 1 THEN 1 ELSE 0 END) AS login_done,
                SUM(CASE WHEN rebind_ok = 0 THEN 1 ELSE 0 END) AS needs_rebind,
                SUM(CASE WHEN sms_ok = 0 THEN 1 ELSE 0 END) AS needs_sms,
                SUM(CASE WHEN joined_ok = 0 OR owner_ok = 0 THEN 1 ELSE 0 END) AS needs_team,
                SUM(CASE WHEN rebind_ok = 1 THEN 1 ELSE 0 END) AS rebind_done,
                SUM(CASE WHEN sms_ok = 1 THEN 1 ELSE 0 END) AS sms_done,
                SUM(CASE WHEN joined_ok = 1 THEN 1 ELSE 0 END) AS joined_done,
                SUM(CASE WHEN owner_ok = 1 THEN 1 ELSE 0 END) AS ready_owner,
                SUM(CASE WHEN {self._SQL_HAS_OAUTH} THEN 1 ELSE 0 END) AS has_oauth,
                SUM(CASE WHEN quota_ok = 1 THEN 1 ELSE 0 END) AS quota_checked,
                SUM(CASE WHEN sub2_account_id != '' THEN 1 ELSE 0 END) AS sub2_uploaded,
                SUM(CASE WHEN export_count = 0 AND {self._SQL_HAS_OAUTH} THEN 1 ELSE 0 END) AS unexported,
                SUM(CASE WHEN phone_required = 1 THEN 1 ELSE 0 END) AS phone_required,
                SUM(CASE WHEN is_protected = 1 THEN 1 ELSE 0 END) AS protected_count,
                SUM(CASE WHEN COALESCE(account_health, 'healthy') = 'healthy' AND COALESCE(team_status, '') != 'kicked' THEN 1 ELSE 0 END) AS healthy_count,
                SUM(CASE WHEN COALESCE(account_health, 'healthy') != 'healthy' OR COALESCE(team_status, '') = 'kicked' THEN 1 ELSE 0 END) AS abnormal_count,
                SUM(CASE WHEN COALESCE(account_health, 'healthy') = 'healthy' AND COALESCE(team_status, '') NOT IN ('kicked', 'handed_over') AND (sms_ok = 1 OR {self._SQL_HAS_OAUTH}) THEN 1 ELSE 0 END) AS worker_count,
                SUM(CASE WHEN COALESCE(account_health, '') = 'oauth_blocked' OR COALESCE(team_status, '') = 'handed_over' OR (error_code = 'email_otp_required' AND (login_ok = 1 OR rebind_ok = 1 OR team_account_id != '')) THEN 1 ELSE 0 END) AS donor_count,
                SUM(CASE WHEN COALESCE(account_health, 'healthy') = 'healthy' AND COALESCE(team_status, '') NOT IN ('kicked', 'handed_over') AND sms_ok = 0 AND NOT {self._SQL_HAS_OAUTH} AND NOT (error_code = 'email_otp_required' AND (login_ok = 1 OR rebind_ok = 1 OR team_account_id != '')) THEN 1 ELSE 0 END) AS pending_count,
                SUM(CASE WHEN (COALESCE(account_health, 'healthy') NOT IN ('', 'healthy', 'oauth_blocked') OR COALESCE(team_status, '') = 'kicked') AND COALESCE(team_status, '') != 'handed_over' AND NOT (error_code = 'email_otp_required' AND (login_ok = 1 OR rebind_ok = 1 OR team_account_id != '')) THEN 1 ELSE 0 END) AS dead_count,
                SUM(CASE WHEN status = 'running' THEN 1 ELSE 0 END) AS running,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS succeeded
            FROM child_accounts
            """
        ).fetchone()
        res = {k: int(row[k] or 0) for k in row.keys()} if row is not None else {}
        ver_after = self.version()
        with self._cache_lock:
            if self._cache_ver != ver_after:
                self._cache_ver = ver_after
                self._list_cache.clear()
            self._stats_cache = dict(res)
        return res

    def update_fields(self, account_id: str, notify: bool = True, **fields: Any) -> None:
        if not fields:
            return
        unknown = set(fields.keys()) - self._VALID_COLUMNS
        if unknown:
            raise ValueError(f"Unsupported column(s): {', '.join(sorted(unknown))}")
        fields["updated_at"] = utc_now()
        cols = ", ".join(f"{k} = ?" for k in fields.keys())
        vals = list(fields.values()) + [str(account_id)]
        with self._write_lock:
            conn = self._conn()
            conn.execute(f"UPDATE child_accounts SET {cols} WHERE id = ?", vals)
            conn.commit()
        if notify:
            self.notify_change()

    def append_log(
        self,
        account_id: str,
        message: str,
        *,
        level: str = "INFO",
        stage: str | None = None,
        status: str | None = None,
        proxy: str | None = None,
    ) -> None:
        aid = str(account_id)
        ts = datetime.now().strftime("%Y/%m/%d %H:%M:%S")
        line = f"[{ts}] [{level}] {message}"
        updates: dict[str, Any] = {
            "message": str(message)[:400],
            "updated_at": utc_now(),
        }
        if stage is not None:
            updates["stage"] = stage
        if status is not None:
            updates["status"] = status
        if proxy is not None:
            updates["proxy_used"] = proxy
        cols = ", ".join(f"{k} = ?" for k in updates.keys())
        vals = list(updates.values()) + [aid]
        with self._write_lock:
            conn = self._conn()
            cur = conn.execute(f"UPDATE child_accounts SET {cols} WHERE id = ?", vals)
            if cur.rowcount == 0:
                return
            self._pending_logs.append((aid, line))
            if len(self._pending_logs) >= 32 or status in {"success", "failed"}:
                batch = list(self._pending_logs)
                self._pending_logs.clear()
                conn.executemany("INSERT INTO account_logs (account_id, line) VALUES (?, ?)", batch)
            conn.commit()
        self.notify_change()

    def clear_logs(self, account_id: str) -> None:
        aid = str(account_id)
        with self._write_lock:
            self._pending_logs = [item for item in self._pending_logs if item[0] != aid]
            conn = self._conn()
            conn.execute("DELETE FROM account_logs WHERE account_id = ?", (aid,))
            conn.execute("UPDATE child_accounts SET logs_json = '[]', updated_at = ? WHERE id = ?", (utc_now(), aid))
            conn.commit()
        self.notify_change()

    def mark_exported(self, account_ids: list[str]) -> int:
        clean = [str(i).strip() for i in account_ids if str(i).strip()]
        if not clean:
            return 0
        now = utc_now()
        with self._write_lock:
            conn = self._conn()
            placeholders = ",".join("?" for _ in clean)
            cur = conn.execute(
                f"""
                UPDATE child_accounts
                SET export_count = COALESCE(export_count, 0) + 1,
                    last_exported_at = ?,
                    updated_at = ?
                WHERE id IN ({placeholders})
                """,
                (now, now, *clean),
            )
            conn.commit()
        changed = int(cur.rowcount or 0)
        if changed:
            self.notify_change()
        return changed

    def delete_accounts(self, account_ids: list[str], *, skip_running: bool = False) -> int:
        clean = [str(i).strip() for i in account_ids if str(i).strip()]
        if not clean:
            return 0
        with self._write_lock:
            conn = self._conn()
            placeholders = ",".join("?" for _ in clean)
            extra = " AND status != 'running'" if skip_running else ""
            if skip_running:
                conn.execute(
                    f"DELETE FROM seat_credentials WHERE account_id IN (SELECT id FROM child_accounts WHERE id IN ({placeholders}) AND status != 'running') "
                    f"OR lower(email) IN (SELECT lower(email) FROM child_accounts WHERE id IN ({placeholders}) AND status != 'running')",
                    tuple(clean) + tuple(clean),
                )
                conn.execute(
                    f"DELETE FROM account_logs WHERE account_id IN (SELECT id FROM child_accounts WHERE id IN ({placeholders}) AND status != 'running')",
                    tuple(clean),
                )
            else:
                conn.execute(
                    f"DELETE FROM seat_credentials WHERE account_id IN ({placeholders}) "
                    f"OR lower(email) IN (SELECT lower(email) FROM child_accounts WHERE id IN ({placeholders}))",
                    tuple(clean) + tuple(clean),
                )
                conn.execute(f"DELETE FROM account_logs WHERE account_id IN ({placeholders})", tuple(clean))
            cur = conn.execute(
                f"DELETE FROM child_accounts WHERE id IN ({placeholders}){extra}",
                tuple(clean),
            )
            conn.commit()
            if cur.rowcount:
                clean_set = set(clean)
                self._pending_logs = [item for item in self._pending_logs if item[0] not in clean_set]
        changed = int(cur.rowcount or 0)
        if changed:
            self.notify_change()
        return changed

    def upsert_mother_snapshot(self, snap: dict[str, Any]) -> None:
        with self._write_lock:
            conn = self._conn()
            conn.execute(
                """
                INSERT INTO mother_snapshots (
                    profile, email, account_id, protected, enabled, role, plan_type,
                    seats_used, seats_entitled, pending_invites, token_status,
                    members_json, invites_json, last_error, synced_at, active_until
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile) DO UPDATE SET
                    email=excluded.email,
                    account_id=excluded.account_id,
                    protected=excluded.protected,
                    enabled=excluded.enabled,
                    role=excluded.role,
                    plan_type=excluded.plan_type,
                    seats_used=excluded.seats_used,
                    seats_entitled=excluded.seats_entitled,
                    pending_invites=excluded.pending_invites,
                    token_status=excluded.token_status,
                    members_json=excluded.members_json,
                    invites_json=excluded.invites_json,
                    last_error=excluded.last_error,
                    synced_at=excluded.synced_at,
                    active_until=CASE WHEN excluded.active_until != '' THEN excluded.active_until ELSE mother_snapshots.active_until END
                """,
                (
                    str(snap.get("profile") or ""),
                    str(snap.get("email") or ""),
                    str(snap.get("account_id") or ""),
                    1 if snap.get("protected", True) else 0,
                    1 if snap.get("enabled", True) else 0,
                    str(snap.get("role") or ""),
                    str(snap.get("plan_type") or ""),
                    int(snap.get("seats_used") or 0),
                    int(snap.get("seats_entitled") or 0),
                    int(snap.get("pending_invites") or 0),
                    str(snap.get("token_status") or ""),
                    json.dumps(snap.get("members") or [], ensure_ascii=False),
                    json.dumps(snap.get("invites") or [], ensure_ascii=False),
                    str(snap.get("last_error") or ""),
                    str(snap.get("synced_at") or utc_now()),
                    str(snap.get("active_until") or ""),
                ),
            )
            conn.commit()
        self.notify_change()

    def list_mother_snapshots(self) -> list[dict[str, Any]]:
        conn = self._conn()
        rows = conn.execute("SELECT * FROM mother_snapshots ORDER BY profile ASC").fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["members"] = json.loads(d.pop("members_json", "[]") or "[]")
            except Exception:
                d["members"] = []
            try:
                d["invites"] = json.loads(d.pop("invites_json", "[]") or "[]")
            except Exception:
                d["invites"] = []
            d["protected"] = bool(d.get("protected", 1))
            d["enabled"] = bool(d.get("enabled", 1))
            out.append(d)
        return out

    def delete_mother_snapshot(self, profile: str) -> None:
        with self._write_lock:
            conn = self._conn()
            conn.execute("DELETE FROM mother_snapshots WHERE profile = ?", (str(profile),))
            conn.commit()
        self.notify_change()

    def delete_workspace_meta(self, account_id: str) -> None:
        wid = str(account_id or "").strip()
        if not wid:
            return
        with self._write_lock:
            conn = self._conn()
            conn.execute("DELETE FROM workspaces WHERE account_id = ?", (wid,))
            conn.commit()
        self.notify_change()

    def list_workspaces_meta(self) -> dict[str, dict[str, Any]]:
        conn = self._conn()
        rows = conn.execute("SELECT account_id, alias, note, updated_at FROM workspaces ORDER BY account_id ASC").fetchall()
        return {str(r["account_id"]): dict(r) for r in rows}

    def upsert_workspace_meta(
        self,
        account_id: str,
        *,
        alias: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        wid = str(account_id or "").strip()
        if not wid:
            raise ValueError("account_id is required")
        with self._write_lock:
            conn = self._conn()
            cur = conn.execute("SELECT account_id, alias, note FROM workspaces WHERE account_id = ?", (wid,)).fetchone()
            new_alias = str(alias).strip() if alias is not None else (str(cur["alias"]) if cur else "")
            new_note = str(note).strip() if note is not None else (str(cur["note"]) if cur else "")
            now = utc_now()
            conn.execute(
                """
                INSERT INTO workspaces (account_id, alias, note, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    alias=excluded.alias,
                    note=excluded.note,
                    updated_at=excluded.updated_at
                """,
                (wid, new_alias, new_note, now),
            )
            conn.commit()
        self.notify_change()
        return {"account_id": wid, "alias": new_alias, "note": new_note, "updated_at": now}

    # ==================== MATRIX SEAT CREDENTIALS (account x workspace) ====================
    @staticmethod
    def _mask_seat_row(row: sqlite3.Row, *, include_secrets: bool = False) -> dict[str, Any]:
        d = dict(row)
        d["has_oauth"] = bool(d.get("access_token") or d.get("refresh_token"))
        d["has_sub2"] = bool(d.get("sub2_account_id"))
        if not include_secrets:
            for k in ("access_token", "refresh_token", "id_token"):
                d[f"has_{k}"] = bool(d.get(k))
                d.pop(k, None)
        return d

    def upsert_seat_credential(
        self,
        email: str,
        workspace_id: str,
        *,
        account_id: str = "",
        notify: bool = True,
        **fields: Any,
    ) -> str:
        em = str(email or "").strip().casefold()
        wid = str(workspace_id or "").strip()
        if not em or not wid:
            raise ValueError("email and workspace_id are required")
        unknown = set(fields.keys()) - self._VALID_SEAT_COLUMNS
        if unknown:
            raise ValueError(f"Unsupported seat column(s): {', '.join(sorted(unknown))}")
        cid = seat_cred_id(em, wid)
        aid = str(account_id or account_id_for_email(em)).strip()
        now = utc_now()
        clean = {k: v for k, v in fields.items()}
        clean["account_id"] = aid
        clean["updated_at"] = now

        with self._write_lock:
            conn = self._conn()
            cur = conn.execute("SELECT id FROM seat_credentials WHERE id = ?", (cid,)).fetchone()
            if cur is None:
                cols = ["id", "email", "workspace_id", "created_at"] + list(clean.keys())
                vals = [cid, em, wid, now] + list(clean.values())
                qs = ",".join("?" for _ in cols)
                conn.execute(f"INSERT INTO seat_credentials ({','.join(cols)}) VALUES ({qs})", vals)
            else:
                assigns = ", ".join(f"{k} = ?" for k in clean.keys())
                conn.execute(f"UPDATE seat_credentials SET {assigns} WHERE id = ?", list(clean.values()) + [cid])
            conn.commit()
        if notify:
            self.notify_change()
        return cid

    def get_seat_credential(self, cred_id: str, *, include_secrets: bool = False) -> dict[str, Any] | None:
        conn = self._conn()
        row = conn.execute("SELECT * FROM seat_credentials WHERE id = ?", (str(cred_id),)).fetchone()
        return self._mask_seat_row(row, include_secrets=include_secrets) if row is not None else None

    def list_seat_credentials(
        self,
        *,
        workspace_id: str = "",
        email: str = "",
        status: str = "",
        limit: int = 1000,
        include_secrets: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        ws = str(workspace_id or "").strip()
        if ws and ws != "__none__":
            clauses.append("workspace_id = ?")
            params.append(ws)
        em = str(email or "").strip().casefold()
        if em:
            clauses.append("email = ?")
            params.append(em)
        st = str(status or "").strip().lower()
        if st and st != "all":
            if st == "with_oauth":
                clauses.append("(access_token != '' OR refresh_token != '')")
            elif st == "missing_oauth":
                clauses.append("(access_token = '' AND refresh_token = '' AND seat_status = 'active')")
            elif st == "quota_checked":
                clauses.append("quota_ok = 1")
            else:
                clauses.append("seat_status = ?")
                params.append(st)
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        lim = max(1, min(5000, int(limit or 1000)))
        conn = self._conn()
        rows = conn.execute(
            f"""
            SELECT * FROM seat_credentials
            {where_sql}
            ORDER BY
                CASE seat_status WHEN 'abnormal' THEN 0 WHEN 'pending_oauth' THEN 1 WHEN 'active' THEN 2 ELSE 3 END,
                updated_at DESC
            LIMIT ?
            """,
            (*params, lim),
        ).fetchall()
        return [self._mask_seat_row(r, include_secrets=include_secrets) for r in rows]

    def list_seat_credentials_by_ids(self, cred_ids: list[str], *, include_secrets: bool = False) -> list[dict[str, Any]]:
        clean = [str(i).strip() for i in cred_ids if str(i).strip()]
        if not clean:
            return []
        conn = self._conn()
        qs = ",".join("?" for _ in clean)
        rows = conn.execute(f"SELECT * FROM seat_credentials WHERE id IN ({qs}) ORDER BY updated_at DESC", tuple(clean)).fetchall()
        return [self._mask_seat_row(r, include_secrets=include_secrets) for r in rows]

    def seat_credential_stats(self) -> dict[str, int]:
        conn = self._conn()
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN sc.seat_status = 'active' THEN 1 ELSE 0 END) AS active,
                SUM(CASE WHEN sc.seat_status = 'abnormal' THEN 1 ELSE 0 END) AS abnormal,
                SUM(CASE WHEN sc.seat_status = 'kicked' THEN 1 ELSE 0 END) AS kicked,
                SUM(CASE WHEN sc.seat_status != 'kicked' AND LOWER(COALESCE(sc.plan_type, 'team')) != 'free' THEN 1 ELSE 0 END) AS active_paid,
                SUM(CASE WHEN (sc.access_token != '' OR sc.refresh_token != '') AND sc.seat_status != 'kicked' AND LOWER(COALESCE(sc.plan_type, 'team')) != 'free' THEN 1 ELSE 0 END) AS with_oauth,
                SUM(CASE WHEN sc.quota_ok = 1 AND sc.seat_status != 'kicked' AND LOWER(COALESCE(sc.plan_type, 'team')) != 'free' THEN 1 ELSE 0 END) AS quota_checked,
                SUM(CASE WHEN sc.quota_ok = 1 AND sc.seat_status != 'kicked' AND LOWER(COALESCE(sc.plan_type, 'team')) != 'free'
                    AND COALESCE(sc.quota_allowed, 1) = 1
                    AND (sc.quota_5h_pct IS NULL OR sc.quota_5h_pct > 0)
                    AND (sc.quota_7d_pct IS NULL OR sc.quota_7d_pct > 0) THEN 1 ELSE 0 END) AS quota_available,
                SUM(CASE WHEN sc.seat_status != 'kicked' AND LOWER(COALESCE(sc.plan_type, 'team')) != 'free'
                    AND (sc.sub2_account_id != '' OR COALESCE(ca.sub2_account_id, '') != '') THEN 1 ELSE 0 END) AS sub2_uploaded,
                SUM(CASE WHEN (sc.access_token != '' OR sc.refresh_token != '') AND sc.seat_status != 'kicked' AND LOWER(COALESCE(sc.plan_type, 'team')) != 'free'
                    AND sc.export_count = 0 AND COALESCE(ca.export_count, 0) = 0 THEN 1 ELSE 0 END) AS unexported
            FROM seat_credentials sc
            LEFT JOIN child_accounts ca
              ON lower(ca.email) = lower(sc.email) AND ca.team_account_id = sc.workspace_id
            """
        ).fetchone()
        return {k: int(row[k] or 0) for k in row.keys()} if row is not None else {}

    def mark_seat_credentials_exported(self, cred_ids: list[str]) -> int:
        clean = [str(i).strip() for i in cred_ids if str(i).strip()]
        if not clean:
            return 0
        now = utc_now()
        with self._write_lock:
            conn = self._conn()
            qs = ",".join("?" for _ in clean)
            cur = conn.execute(
                f"UPDATE seat_credentials SET export_count = export_count + 1, last_exported_at = ?, updated_at = ? WHERE id IN ({qs})",
                (now, now, *clean),
            )
            conn.commit()
        changed = int(cur.rowcount or 0)
        if changed:
            self.notify_change()
        return changed

    def delete_seat_credentials(self, cred_ids: list[str]) -> int:
        clean = [str(i).strip() for i in cred_ids if str(i).strip()]
        if not clean:
            return 0
        with self._write_lock:
            conn = self._conn()
            qs = ",".join("?" for _ in clean)
            cur = conn.execute(f"DELETE FROM seat_credentials WHERE id IN ({qs})", tuple(clean))
            conn.commit()
        changed = int(cur.rowcount or 0)
        if changed:
            self.notify_change()
        return changed

    def set_accounts_protected(self, account_ids: list[str], protected: bool) -> int:
        clean = [str(i).strip() for i in account_ids if str(i).strip()]
        if not clean:
            return 0
        now = utc_now()
        val = 1 if protected else 0
        with self._write_lock:
            conn = self._conn()
            qs = ",".join("?" for _ in clean)
            cur = conn.execute(
                f"UPDATE child_accounts SET is_protected = ?, updated_at = ? WHERE id IN ({qs})",
                (val, now, *clean),
            )
            conn.commit()
        changed = int(cur.rowcount or 0)
        if changed:
            self.notify_change()
        return changed

    def list_protected_emails(self) -> set[str]:
        conn = self._conn()
        rows = conn.execute("SELECT email FROM child_accounts WHERE is_protected = 1").fetchall()
        return {str(r["email"] or "").strip().casefold() for r in rows if r["email"]}

    def migrate_legacy_mothers_to_unified(self, accounts_cfg: dict[str, Any]) -> int:
        """Idempotently merge legacy config/config.json Mother accounts into the unified account pool."""
        if not isinstance(accounts_cfg, dict) or not accounts_cfg:
            return 0
        from teamctl import jwtinfo

        now = utc_now()
        added = 0
        with self._write_lock:
            conn = self._conn()
            for prof_name, prof in accounts_cfg.items():
                if not isinstance(prof, dict):
                    continue
                auth_tok = str(prof.get("authorization") or "").strip()
                tok_info = jwtinfo.decode(auth_tok) if auth_tok else {}
                snap_row = conn.execute(
                    "SELECT email, account_id FROM mother_snapshots WHERE profile = ?",
                    (str(prof_name),),
                ).fetchone()
                email = str(
                    prof.get("email")
                    or tok_info.get("email")
                    or (snap_row["email"] if snap_row else "")
                    or ""
                ).strip().casefold()
                if not email or "@" not in email:
                    continue
                wid = str(
                    prof.get("account_id")
                    or tok_info.get("account_id")
                    or (snap_row["account_id"] if snap_row else "")
                    or ""
                ).strip()
                is_prot = 1 if prof.get("protected", True) else 0
                cur = conn.execute("SELECT id, team_account_id, is_protected FROM child_accounts WHERE email = ?", (email,)).fetchone()
                if cur is None:
                    aid = account_id_for_email(email)
                    pwd = str(prof.get("password") or "")
                    totp = str(prof.get("totp") or "")
                    rebind_ok = 1 if (pwd and totp) else 0
                    conn.execute(
                        """
                        INSERT INTO child_accounts (
                            id, email, password, totp_secret, team_profile, team_account_id,
                            team_role, team_status, rebind_ok, joined_ok, owner_ok, plan_type,
                            status, stage, message, discovered_workspaces, is_protected, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'account-owner', 'owner', ?, ?, 1, 'team', 'success', '所有者就绪', '已并入统一全员 Owner 池', ?, ?, ?, ?)
                        """,
                        (
                            aid,
                            email,
                            pwd,
                            totp,
                            str(prof_name),
                            wid,
                            rebind_ok,
                            1 if wid else 0,
                            json.dumps([wid] if wid else []),
                            is_prot,
                            now,
                            now,
                        ),
                    )
                    added += 1
                elif wid and not str(cur["team_account_id"] or "").strip():
                    conn.execute(
                        "UPDATE child_accounts SET team_profile = ?, team_account_id = ?, joined_ok = 1, owner_ok = 1, updated_at = ? WHERE id = ?",
                        (str(prof_name), wid, now, str(cur["id"])),
                    )
                    added += 1
                if wid:
                    cid = seat_cred_id(email, wid)
                    aid_link = str(cur["id"]) if cur is not None else account_id_for_email(email)
                    ex_seat = conn.execute("SELECT id FROM seat_credentials WHERE id = ?", (cid,)).fetchone()
                    if ex_seat is None:
                        conn.execute(
                            """
                            INSERT INTO seat_credentials (
                                id, account_id, email, workspace_id, invited_by, team_role, seat_status, plan_type, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, 'account-owner', 'active', 'team', ?, ?)
                            """,
                            (cid, aid_link, email, wid, str(prof_name), now, now),
                        )
                        added += 1
            conn.commit()
        if added:
            self.notify_change()
        return added
