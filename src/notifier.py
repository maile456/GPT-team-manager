"""Lightweight multi-platform Webhook notifier (Feishu, DingTalk, WeCom, Telegram, Slack/Discord, Generic JSON)."""
from __future__ import annotations

import threading
import time
from typing import Any

from curl_cffi import requests as cffi_requests

from .config import Settings


def build_webhook_payload(url: str, title: str, body: str, level: str = "info") -> dict[str, Any]:
    low = str(url or "").strip().lower()
    badge = {"error": "🚨", "warning": "⚠️", "success": "✅"}.get(str(level or "").lower(), "ℹ️")
    full_text = f"{badge} [GPT Team Manager] {title}\n{body}".strip()

    if "open.feishu.cn" in low or "open.larksuite.com" in low:
        return {"msg_type": "text", "content": {"text": full_text}}
    if "oapi.dingtalk.com" in low:
        return {"msgtype": "text", "text": {"content": full_text}}
    if "qyapi.weixin.qq.com" in low:
        return {"msgtype": "text", "text": {"content": full_text}}
    if "discord.com/api/webhooks" in low or "discordapp.com/api/webhooks" in low:
        return {"content": full_text}
    if "hooks.slack.com" in low:
        return {"text": full_text}
    if "api.telegram.org" in low:
        return {"text": full_text}
    return {
        "service": "gpt-team-manager",
        "level": str(level or "info").lower(),
        "title": title,
        "message": body,
        "text": full_text,
    }


def send_webhook(
    url: str,
    title: str,
    body: str,
    *,
    level: str = "info",
    timeout: float = 10.0,
    http_client: Any = None,
) -> dict[str, Any]:
    target = str(url or "").strip()
    if not target:
        return {"ok": False, "error": "未配置 WEBHOOK_URL"}
    payload = build_webhook_payload(target, title, body, level=level)
    try:
        if http_client is not None:
            resp = http_client("POST", target, json=payload, timeout=timeout)
        else:
            resp = cffi_requests.post(target, json=payload, timeout=timeout)
        status = int(getattr(resp, "status_code", 0) or 0)
        if 200 <= status < 300:
            return {"ok": True, "status": status}
        return {"ok": False, "status": status, "error": f"HTTP {status}: {str(getattr(resp, 'text', ''))[:160]}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:200]}


class WebhookNotifier:
    """Thread-safe deduplicating Webhook alert dispatcher."""

    def __init__(self, settings: Settings, *, http_client: Any = None) -> None:
        self.settings = settings
        self._http = http_client
        self._lock = threading.Lock()
        self._last_sent: dict[str, float] = {}

    def is_enabled(self) -> bool:
        return bool(self.settings.get("WEBHOOK_URL", "").strip())

    def notify(
        self,
        title: str,
        body: str,
        *,
        level: str = "info",
        dedup_key: str = "",
        cooldown_seconds: float = 1800.0,
    ) -> dict[str, Any]:
        url = self.settings.get("WEBHOOK_URL", "").strip()
        if not url:
            return {"ok": False, "skipped": True, "reason": "unconfigured"}
        now = time.monotonic()
        if dedup_key and cooldown_seconds > 0:
            with self._lock:
                prev = self._last_sent.get(dedup_key, 0.0)
                if prev > 0 and (now - prev) < cooldown_seconds:
                    return {"ok": True, "skipped": True, "reason": "cooldown"}
                self._last_sent[dedup_key] = now
        return send_webhook(url, title, body, level=level, http_client=self._http)
