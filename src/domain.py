"""Canonical domain types and deterministic account/seat classification for GPT Team Manager."""
from __future__ import annotations

from enum import Enum
from typing import Any, Mapping


class AccountKind(str, Enum):
    """Four orthogonal operational roles in the Team seat-maximization lifecycle."""

    WORKER = "worker"    # Web OK + Codex OAuth OK (core high-value seat producer)
    DONOR = "donor"      # Web OK (brings/manages workspace), Codex OAuth blocked by email_otp -> handover & exit
    PENDING = "pending"  # Newly imported or hit transient 429/proxy error -> ready to probe
    DEAD = "dead"        # Cannot Web login (wrong password, banned, no 2FA /email-verification) -> reclaim & clean


def is_paid_plan(plan_type: Any) -> bool:
    """Return True for paid Team/Business/Enterprise/Plus plans; False for personal Free."""
    norm = str(plan_type or "").strip().lower()
    return norm != "free"


def classify_account(row: Mapping[str, Any]) -> AccountKind:
    """Deterministically classify a child_accounts row into one of the 4 AccountKind roles."""
    health = str(row.get("account_health") or "healthy").strip().lower()
    err = str(row.get("error_code") or "").strip().lower()
    team_status = str(row.get("team_status") or "").strip().lower()
    sms_ok = int(row.get("sms_ok") or 0) == 1
    has_oauth = bool(row.get("has_oauth") or row.get("access_token") or row.get("refresh_token"))
    login_ok = int(row.get("login_ok") or 0) == 1
    rebind_ok = int(row.get("rebind_ok") or 0) == 1
    has_ws = bool(str(row.get("team_account_id") or "").strip())

    # 1. Explicit donor / Web-capable but OAuth email_otp blocked
    if health == "oauth_blocked" or team_status == "handed_over":
        return AccountKind.DONOR
    if err == "email_otp_required" and (login_ok or rebind_ok or has_ws):
        return AccountKind.DONOR

    # 2. Dead accounts (unrecoverable auth/ban/kicked)
    if health not in {"", "healthy"} or team_status == "kicked":
        return AccountKind.DEAD

    # 3. Verified Codex OAuth worker
    if sms_ok or has_oauth:
        return AccountKind.WORKER

    # 4. Pending probe / transient retry
    return AccountKind.PENDING
