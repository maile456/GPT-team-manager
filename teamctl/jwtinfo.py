"""本地解 JWT：拿邮箱/套餐/过期时间，不用发请求。"""
from __future__ import annotations

import base64
import json
import time


def _b64(seg: str) -> bytes:
    seg += "=" * (-len(seg) % 4)
    return base64.urlsafe_b64decode(seg)


def decode(authorization: str) -> dict:
    """入参可以是 'Bearer xxx' 或裸 token。"""
    tok = (authorization or "").strip()
    if tok.lower().startswith("bearer "):
        tok = tok[7:]
    if tok.count(".") < 2:
        return {}
    try:
        payload = json.loads(_b64(tok.split(".")[1]))
    except Exception:
        return {}
    auth_blk = payload.get("https://api.openai.com/auth") or {}
    prof_blk = payload.get("https://api.openai.com/profile") or {}
    exp = payload.get("exp")
    return {
        "email": prof_blk.get("email") or payload.get("email") or "",
        "user_id": auth_blk.get("user_id") or payload.get("sub") or "",
        "plan": auth_blk.get("chatgpt_plan_type") or "",
        "exp": exp,
        "expires_in": (exp - int(time.time())) if isinstance(exp, int) else None,
        "raw": payload,
    }


def human_expiry(info: dict) -> str:
    left = info.get("expires_in")
    if left is None:
        return "未知"
    if left <= 0:
        return "已过期"
    d, rem = divmod(int(left), 86400)
    h, rem = divmod(rem, 3600)
    return f"{d}天{h}小时" if d else f"{h}小时{rem // 60}分"
