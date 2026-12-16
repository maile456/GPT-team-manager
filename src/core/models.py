"""Canonical mutually-exclusive state machines for Accounts and Seats.

Every account belongs to EXACTLY ONE AccountState:
  - NEW    : Newly imported, not yet probed/logged in
  - ACTIVE : Healthy worker account (can join workspaces, act as Owner, hold Codex OAuth)
  - DONOR  : Account with paid workspace(s) that triggers email_otp_required (handover & exit)
  - DEAD   : Confirmed deactivated / banned / bad-credentials account (reclaim seats & clean)

Guarantee: count(NEW) + count(ACTIVE) + count(DONOR) + count(DEAD) == count(ALL).
"""
from __future__ import annotations

from enum import Enum
from typing import Any

from .health import FATAL_ACCOUNT_CODES


class AccountState(str, Enum):
    NEW = "new"
    ACTIVE = "active"
    DONOR = "donor"
    DEAD = "dead"


class SeatState(str, Enum):
    INVITED = "invited"
    NEED_OAUTH = "need_oauth"
    READY = "ready"
    LIMITED = "limited"
    DEAD = "dead"


def classify_account_state(row: dict[str, Any]) -> str:
    """Return one of the 4 strictly mutually-exclusive AccountState values."""
    code = str(row.get("error_code") or "").strip().lower()
    health = str(row.get("account_health") or "healthy").strip().lower()
    team_status = str(row.get("team_status") or "").strip().lower()
    status = str(row.get("status") or "").strip().lower()

    # 1. DONOR (email_otp_required / oauth_blocked): takes priority over DEAD because it holds workspaces to hand over
    if code == "email_otp_required" or health == "oauth_blocked" or team_status == "handed_over":
        return AccountState.DONOR.value

    # 2. DEAD: confirmed fatal account error or explicitly marked abnormal with fatal status
    if code in FATAL_ACCOUNT_CODES or (health == "abnormal" and status == "failed"):
        return AccountState.DEAD.value

    # 3. ACTIVE: logged in, rebound, SMS-verified, has OAuth, or already active in any workspace
    has_activity = bool(
        int(row.get("login_ok") or 0)
        or int(row.get("rebind_ok") or 0)
        or int(row.get("sms_ok") or 0)
        or int(row.get("joined_ok") or 0)
        or int(row.get("owner_ok") or 0)
        or int(row.get("has_oauth") or 0)
        or str(row.get("access_token") or "").strip()
        or str(row.get("refresh_token") or "").strip()
        or status == "success"
    )
    if has_activity:
        return AccountState.ACTIVE.value

    # 4. NEW: not yet probed
    return AccountState.NEW.value


def classify_seat_state(seat: dict[str, Any], *, account_state: str = "") -> str:
    """Return one of the 5 strictly mutually-exclusive SeatState values."""
    if account_state == AccountState.DEAD.value or str(seat.get("seat_status") or "").lower() == "abnormal":
        return SeatState.DEAD.value
    if str(seat.get("seat_status") or "").lower() == "invited":
        return SeatState.INVITED.value

    has_oauth = bool(
        int(seat.get("has_oauth") or 0)
        or str(seat.get("access_token") or "").strip()
        or str(seat.get("refresh_token") or "").strip()
    )
    if not has_oauth:
        return SeatState.NEED_OAUTH.value

    allowed = seat.get("quota_allowed")
    p5 = seat.get("quota_5h_pct")
    p7 = seat.get("quota_7d_pct")
    if allowed == 0 or (p5 is not None and int(p5) <= 0) or (p7 is not None and int(p7) <= 0):
        return SeatState.LIMITED.value

    return SeatState.READY.value
