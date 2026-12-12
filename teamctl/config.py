"""多账号配置读写：config/config.json"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

_CONFIG_LOCK = threading.RLock()

ROOT = Path(__file__).resolve().parent.parent
_override = os.environ.get("TEAMCTL_CONFIG")
CONFIG_FILE = Path(_override) if _override else ROOT / "config" / "config.json"
CONFIG_DIR = CONFIG_FILE.parent
PROXY_CHAIN_FILE = CONFIG_DIR / "proxy_chain.json"
LOG_DIR = ROOT / "logs"
OUT_DIR = ROOT / "out"

DEFAULT_PROFILE = {
    "base_url": "https://chatgpt.com",
    "account_id": "",
    "authorization": "",
    "cookie": "",
    "headers": {},
    "proxy": "",
    "proxy_pool": [],
    "timeout": 40,
    "retries": 3,
    "qps_delay": 0.8,
}


def ensure_dirs() -> None:
    for d in (CONFIG_DIR, LOG_DIR, OUT_DIR):
        d.mkdir(parents=True, exist_ok=True)


def load_all() -> dict:
    with _CONFIG_LOCK:
        ensure_dirs()
        if CONFIG_FILE.exists():
            try:
                data = json.loads(CONFIG_FILE.read_text("utf-8") or "{}")
            except json.JSONDecodeError:
                data = {}
        else:
            data = {}
        data.setdefault("active", "default")
        data.setdefault("accounts", {})
        return data


def save_all(data: dict) -> None:
    with _CONFIG_LOCK:
        ensure_dirs()
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        tmp = CONFIG_FILE.with_suffix(CONFIG_FILE.suffix + f".tmp.{os.getpid()}.{threading.get_ident()}")
        tmp.write_text(payload, "utf-8")
        os.replace(tmp, CONFIG_FILE)


def load_profile(name: str | None = None) -> dict:
    with _CONFIG_LOCK:
        data = load_all()
        name = name or data.get("active") or "default"
        prof = dict(DEFAULT_PROFILE)
        prof.update(data["accounts"].get(name) or {})
        prof["name"] = name
        return prof


def save_profile(profile: dict, set_active: bool = True) -> str:
    with _CONFIG_LOCK:
        data = load_all()
        name = profile.get("name") or "default"
        clean = {k: v for k, v in profile.items() if k != "name"}
        data["accounts"][name] = clean
        if set_active:
            data["active"] = name
        save_all(data)
        return name


def list_profiles() -> list[str]:
    data = load_all()
    return sorted(data["accounts"].keys())


def get_proxy_pool(profile: dict | None) -> list[str]:
    """返回规范化代理池。

    优先级：profile.proxy_pool → profile.proxy → config.json 顶层的全局 proxy_pool。
    全局池让新建 profile 自动继承同一套链式代理，不用一条条配。
    """
    from .proxy_router import parse_proxy_pool

    if profile:
        raw_pool = profile.get("proxy_pool")
        if raw_pool:
            try:
                parsed = parse_proxy_pool(raw_pool)
                if parsed:
                    return parsed
            except ValueError:
                pass
        single = str(profile.get("proxy") or "").strip()
        if single:
            try:
                return parse_proxy_pool(single)
            except ValueError:
                return [single]

    data = load_all()
    global_pool = data.get("proxy_pool")
    if global_pool:
        try:
            return parse_proxy_pool(global_pool)
        except ValueError:
            return []
    return []


def set_global_proxy_pool(pool: list[str]) -> None:
    """把代理池写成全局默认（新 profile 自动继承）。"""
    data = load_all()
    data["proxy_pool"] = list(pool or [])
    save_all(data)


def get_global_proxy_pool() -> list[str]:
    data = load_all()
    raw = data.get("proxy_pool")
    if not raw:
        return []
    from .proxy_router import parse_proxy_pool

    try:
        return parse_proxy_pool(raw)
    except ValueError:
        return []
