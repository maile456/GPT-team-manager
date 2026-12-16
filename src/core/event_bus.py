"""Structured real-time EventBus for live progress bar & terminal logs."""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import threading
from typing import Any, Callable


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class EventBus:
    """Thread-safe ring buffer + progress state that pushes updates via notify_fn."""

    def __init__(self, notify_fn: Callable[[], None] | None = None, *, maxlen: int = 250) -> None:
        self._lock = threading.RLock()
        self._notify = notify_fn
        self._logs: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._seq = 0
        self._progress: dict[str, Any] = {
            "active": False,
            "phase": "idle",
            "step_index": 0,
            "step_total": 4,
            "done": 0,
            "total": 0,
            "message": "",
            "last_summary": "",
            "last_error": "",
        }

    def emit(self, message: str, *, level: str = "INFO", phase: str = "", notify: bool = True) -> None:
        text = str(message or "").strip()
        if not text:
            return
        lvl = str(level or "INFO").strip().upper()
        with self._lock:
            if self._logs and self._logs[-1]["message"] == text and self._logs[-1]["level"] == lvl:
                return
            self._seq += 1
            self._logs.append(
                {
                    "seq": self._seq,
                    "ts": _utc_now(),
                    "level": lvl,
                    "phase": phase or str(self._progress.get("phase") or ""),
                    "message": text,
                }
            )
        if notify and callable(self._notify):
            self._notify()

    def set_progress(self, **kw: Any) -> None:
        log_msg = ""
        log_lvl = "INFO"
        with self._lock:
            self._progress.update(kw)
            if kw.get("last_error"):
                log_msg = str(kw["last_error"])
                log_lvl = "ERROR"
            elif kw.get("message"):
                log_msg = str(kw["message"])
                log_lvl = "INFO"
        if log_msg:
            self.emit(log_msg, level=log_lvl, notify=False)
        if callable(self._notify):
            self._notify()

    def clear(self) -> None:
        with self._lock:
            self._logs.clear()
        if callable(self._notify):
            self._notify()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            out = dict(self._progress)
            out["logs"] = list(self._logs)
            return out
