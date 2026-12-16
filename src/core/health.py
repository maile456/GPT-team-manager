"""Canonical error classification for OpenAI / ChatGPT protocol errors.

Ironclad safety rules:
  - 401 refresh_token_invalidated / reused (e.g. rotated by Sub2API) is NEVER fatal.
  - 429 rate_limit_exceeded is NEVER fatal.
  - 403 Cloudflare / WAF challenge is NEVER fatal.
  - Only confirmed account-level deactivation / ban / bad credentials marks an account DEAD.
"""
from __future__ import annotations

FATAL_ACCOUNT_CODES = frozenset(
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
        "password_flow_unavailable",
        "password_missing",
        "totp_invalid",
        "totp_factor_missing",
    }
)

_DEAD_KEYWORDS = (
    "account_deactivated",
    "deactivated",
    "account_deleted",
    "banned",
    "suspended",
    "invalid_user",
    "wrong password",
    "wrong_password",
    "incorrect password",
)

_DONOR_KEYWORDS = (
    "email_otp_send",
    "email_otp_verification",
    "email_otp_required",
    "邮箱验证码",
)


def classify_protocol_error(exc: Exception) -> tuple[bool, bool, str]:
    """Return (is_seat_fatal, is_account_dead, category).

    category is one of: 'dead' | 'donor' | 'workspace_dead' | 'transient'
    """
    code = str(getattr(exc, "code", "") or "").strip().lower()
    status = int(getattr(exc, "status", 0) or 0)
    msg = str(exc or "").lower()

    if code == "email_otp_required" or any(kw in msg for kw in _DONOR_KEYWORDS):
        return True, False, "donor"

    if code in FATAL_ACCOUNT_CODES or any(kw in msg for kw in _DEAD_KEYWORDS):
        return True, True, "dead"

    if status == 402 and ("workspace_deactivated" in msg or "subscription" in msg):
        return True, False, "workspace_dead"

    return False, False, "transient"
