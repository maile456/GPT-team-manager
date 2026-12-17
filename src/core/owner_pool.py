"""Dynamic All-Owner Workspace Entry Pool.

Eliminates the single-point-of-failure static mother profile problem:
  - Automatically detects disabled / DEAD workspace entries and removes/disables them.
  - Automatically promotes healthy ACTIVE Owner accounts in a workspace into usable entries.
  - Provides ordered failover candidates so if one Owner hits 429/401, the next Owner takes over.
"""
from __future__ import annotations

import re
from typing import Any, Callable

from teamctl import config as team_config

from .models import AccountState, classify_account_state


def _safe_profile_name(email: str, workspace_id: str) -> str:
    prefix = re.sub(r"[^a-zA-Z0-9]+", "_", str(email).split("@")[0]).strip("_")[:18] or "owner"
    return f"{prefix}_{str(workspace_id)[:8]}"


class DynamicOwnerPool:
    """Maintains healthy Owner entry profiles automatically from SQLite + teamctl config."""

    def __init__(self, settings: Any, db: Any, log_fn: Callable[[str, str], None] | None = None) -> None:
        self.settings = settings
        self.db = db
        self._log = log_fn or (lambda _m, _l="INFO": None)

    def reconcile_entries(self) -> dict[str, Any]:
        """Auto-heal workspace admin entries: disable DEAD owners and promote healthy ACTIVE Owners."""
        all_accs = self.db.list_accounts(filter_mode="all", limit=2000, include_secrets=True, include_logs=False)
        state_by_email: dict[str, str] = {}
        acc_by_email: dict[str, dict[str, Any]] = {}
        for a in all_accs:
            em = str(a.get("email") or "").strip().casefold()
            if not em:
                continue
            state_by_email[em] = classify_account_state(a)
            acc_by_email[em] = a

        cfg = team_config.load_all() or {}
        cfg_accs = cfg.get("accounts") if isinstance(cfg.get("accounts"), dict) else {}

        # Collect known workspaces & existing healthy auth templates by email
        ws_ids: set[str] = set()
        auth_template_by_email: dict[str, dict[str, Any]] = {}
        for prof, pval in list(cfg_accs.items()):
            if not isinstance(pval, dict):
                continue
            wid = str(pval.get("account_id") or "").strip()
            em = str(pval.get("email") or "").strip().casefold()
            if wid:
                ws_ids.add(wid)
            if em and state_by_email.get(em) != AccountState.DEAD.value and pval.get("authorization"):
                auth_template_by_email.setdefault(em, dict(pval))

        for s in self.db.list_seat_credentials(limit=2000, include_secrets=False):
            wid = str(s.get("workspace_id") or "").strip()
            if wid and str(s.get("plan_type") or "").strip().lower() != "free":
                ws_ids.add(wid)

        disabled_dead: list[str] = []
        promoted_entries: list[str] = []
        changed = False

        # 1. Disable any entry whose email is confirmed DEAD
        for prof, pval in list(cfg_accs.items()):
            if not isinstance(pval, dict):
                continue
            em = str(pval.get("email") or "").strip().casefold()
            if em and state_by_email.get(em) == AccountState.DEAD.value and bool(pval.get("enabled", True)):
                pval["enabled"] = False
                pval["protected"] = False
                disabled_dead.append(prof)
                changed = True
                self._log(f"动态入口池：自动停用已封号入口 {prof} ({em})", "WARNING")

        # 2. Ensure every known workspace has at least one enabled non-DEAD, non-error Owner entry
        snaps_by_prof = {
            str(s.get("profile") or ""): s
            for s in (self.db.list_mother_snapshots() if hasattr(self.db, "list_mother_snapshots") else [])
        }
        for wid in sorted(ws_ids):
            has_live = False
            existing_emails_in_ws: set[str] = set()
            for prof, pval in cfg_accs.items():
                if not isinstance(pval, dict) or not bool(pval.get("enabled", True)):
                    continue
                if str(pval.get("account_id") or "").strip() != wid:
                    continue
                em = str(pval.get("email") or "").strip().casefold()
                existing_emails_in_ws.add(em)
                snap = snaps_by_prof.get(prof) or {}
                tok_err = str(snap.get("token_status") or "").strip().lower() == "error"
                if state_by_email.get(em) != AccountState.DEAD.value and not tok_err:
                    has_live = True
                    break
            if has_live:
                continue

            # Find a healthy ACTIVE member of this workspace (prefer one not already failing and with auth template)
            seats = self.db.list_seat_credentials(workspace_id=wid, limit=200, include_secrets=False)
            healthy_emails = [
                str(s.get("email") or "").strip().casefold()
                for s in seats
                if str(s.get("seat_status") or "").lower() != "kicked"
                and state_by_email.get(str(s.get("email") or "").strip().casefold()) == AccountState.ACTIVE.value
            ]
            healthy_emails.sort(
                key=lambda e: (
                    0 if e not in existing_emails_in_ws else 1,
                    0 if e in auth_template_by_email else 1,
                    e,
                )
            )
            for cand_em in healthy_emails:
                acc = acc_by_email.get(cand_em)
                if not acc or not acc.get("password") or not acc.get("totp_secret"):
                    continue
                prof_name = _safe_profile_name(cand_em, wid)
                if prof_name in cfg_accs and str((snaps_by_prof.get(prof_name) or {}).get("token_status") or "").lower() == "error":
                    continue
                tmpl = dict(auth_template_by_email.get(cand_em) or {})
                if acc.get("web_access_token") and not tmpl.get("authorization"):
                    tmpl["authorization"] = f"Bearer {acc['web_access_token']}"
                tmpl.update(
                    {
                        "email": cand_em,
                        "password": acc["password"],
                        "totp_secret": acc["totp_secret"],
                        "account_id": wid,
                        "enabled": True,
                        "protected": True,
                        "plan_type": "team",
                    }
                )
                cfg_accs[prof_name] = tmpl
                promoted_entries.append(prof_name)
                changed = True
                self._log(f"动态入口池：空间 {wid[:8]} 自动热备切换健康 Owner 入口 → {prof_name} ({cand_em})", "INFO")
                break

        if changed:
            cfg["accounts"] = cfg_accs
            if not cfg.get("active") or not bool((cfg_accs.get(cfg.get("active")) or {}).get("enabled", False)):
                first_ok = next((k for k, v in cfg_accs.items() if isinstance(v, dict) and v.get("enabled", True)), "")
                if first_ok:
                    cfg["active"] = first_ok
            team_config.save_all(cfg)

        return {"disabled_dead": disabled_dead, "promoted_entries": promoted_entries}
