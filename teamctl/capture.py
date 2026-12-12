"""抓包解析：把「Copy as cURL」或 HAR 文件转成可用 profile。

用法（脚本内）：
    from teamctl.capture import parse_curl, parse_har, build_profile
"""
from __future__ import annotations

import json
import re
import shlex
from urllib.parse import urlparse

UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
ACC_RE = re.compile(r"/backend-api/accounts/([0-9a-fA-F-]{36})")

# 逐请求变化 / 会让 python-requests 出错的头
DROP = {
    "content-length",
    "host",
    "connection",
    "accept-encoding",
    "x-openai-target-path",
    "x-openai-target-route",
    "if-none-match",
    "if-modified-since",
    "priority",
    "cache-control",
    "pragma",
}


def _clean_headers(headers: dict) -> dict:
    out = {}
    for k, v in (headers or {}).items():
        if not k:
            continue
        if k.startswith(":"):  # HTTP/2 伪头部
            continue
        if k.lower() in DROP:
            continue
        if v in (None, ""):
            continue
        out[k.lower()] = v
    return out


def har_access_token(obj: dict) -> str:
    """从 HAR 的 /api/auth/session 响应里抠 accessToken（WebInspector 导出常不含 cookie）。"""
    entries = ((obj or {}).get("log") or {}).get("entries") or []
    for e in entries:
        url = ((e.get("request") or {}).get("url")) or ""
        if "/api/auth/session" not in url:
            continue
        text = ((e.get("response") or {}).get("content") or {}).get("text") or ""
        m = re.search(r'"accessToken"\s*:\s*"([^"]+)"', text)
        if m:
            return m.group(1)
    return ""


def _norm_curl(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\\\n", " ")
    text = re.sub(r"\^\s*\n", " ", text)  # Windows cmd 续行符
    return re.sub(r"\s+", " ", text).strip()


def parse_curl(text: str) -> dict:
    raw = _norm_curl(text)
    if raw.lower().startswith("curl "):
        raw = raw[5:]
    try:
        tokens = shlex.split(raw, posix=True)
    except ValueError:
        tokens = re.findall(r"'([^']*)'|\"([^\"]*)\"|(\S+)", raw)
        tokens = [a or b or c for a, b, c in tokens]

    req = {"method": None, "url": None, "headers": {}, "body": None, "cookies": []}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        if low in ("-h", "--header") and i + 1 < len(tokens):
            h = tokens[i + 1]
            i += 2
            if ":" in h:
                k, v = h.split(":", 1)
                req["headers"][k.strip().lower()] = v.strip()
            continue
        if low in ("-b", "--cookie") and i + 1 < len(tokens):
            val = tokens[i + 1]
            i += 2
            if "=" in val and not val.strip().startswith("{"):
                req["headers"]["cookie"] = val.strip()
            else:
                req["cookies"].append(val.strip())
            continue
        if low in ("--data-raw", "--data", "--data-binary", "--data-ascii", "-d") and i + 1 < len(tokens):
            req["body"] = tokens[i + 1]
            i += 2
            continue
        if low in ("-x", "--request") and i + 1 < len(tokens):
            req["method"] = tokens[i + 1].upper()
            i += 2
            continue
        if low in ("-x", "--proxy") and i + 1 < len(tokens):
            req["proxy"] = tokens[i + 1]
            i += 2
            continue
        if low == "--url" and i + 1 < len(tokens):
            req["url"] = tokens[i + 1]
            i += 2
            continue
        if tok.startswith("http://") or tok.startswith("https://"):
            req["url"] = tok
        i += 1

    if not req["url"]:
        m = re.search(r"https?://[^\s'\"]+", raw)
        req["url"] = m.group(0) if m else ""
    if not req["method"]:
        req["method"] = "POST" if req["body"] else "GET"
    if not req["headers"].get("cookie") and req["cookies"]:
        req["headers"]["cookie"] = "; ".join(req["cookies"])
    return req


def parse_har(obj: dict | str) -> dict:
    if isinstance(obj, str):
        obj = json.loads(obj)
    entries = ((obj or {}).get("log") or {}).get("entries") or []
    scored: list[tuple[int, dict]] = []
    for e in entries:
        req = e.get("request") or {}
        url = req.get("url") or ""
        if "/backend-api/accounts/" not in url and "/api/auth/session" not in url:
            continue
        score = 0
        if ACC_RE.search(url):
            score += 10
        if "/users" in url:
            score += 5
        if "/invites" in url:
            score += 4
        if req.get("method", "GET").upper() in ("POST", "DELETE", "PATCH"):
            score += 2
        scored.append((score, e))
    if not scored:
        return {"error": "HAR 里没找到 backend-api/accounts 相关请求"}
    scored.sort(key=lambda x: -x[0])
    best = scored[0][1]["request"]
    headers = {h.get("name", "").lower(): h.get("value", "") for h in best.get("headers") or []}
    cookies = best.get("cookies") or []
    if cookies and not headers.get("cookie"):
        headers["cookie"] = "; ".join(f"{c.get('name')}={c.get('value')}" for c in cookies)
    body = ((best.get("postData") or {}).get("text")) or None
    return {
        "method": (best.get("method") or "GET").upper(),
        "url": best.get("url") or "",
        "headers": headers,
        "body": body,
        "cookies": [],
    }


def parse_capture_text(text: str) -> dict:
    """自动判断是 cURL 还是 HAR。"""
    stripped = text.lstrip()
    if stripped.startswith("{"):
        return parse_har(stripped)
    return parse_curl(text)


def summarize(req: dict) -> dict:
    url = req.get("url") or ""
    m = ACC_RE.search(url)
    up = urlparse(url)
    body = req.get("body")
    try:
        body_obj = json.loads(body) if body else None
    except (ValueError, TypeError):
        body_obj = body
    return {
        "method": req.get("method"),
        "url": url,
        "path": up.path,
        "base_url": f"{up.scheme}://{up.netloc}" if up.netloc else "https://chatgpt.com",
        "account_id": m.group(1) if m else "",
        "body": body_obj,
        "header_names": sorted(req.get("headers", {}).keys()),
        "has_cookie": bool(req.get("headers", {}).get("cookie")),
        "has_auth": bool(req.get("headers", {}).get("authorization")),
    }


def build_profile(req: dict, name: str = "default", token: str = "") -> dict:
    url = req.get("url") or ""
    up = urlparse(url)
    m = ACC_RE.search(url)
    headers = _clean_headers(req.get("headers") or {})
    auth = headers.pop("authorization", "")
    cookie = headers.pop("cookie", "")
    if not auth and token:
        auth = token if token.lower().startswith("bearer ") else f"Bearer {token}"
    return {
        "name": name,
        "base_url": f"{up.scheme}://{up.netloc}" if up.netloc else "https://chatgpt.com",
        "account_id": m.group(1) if m else "",
        "authorization": auth,
        "cookie": cookie,
        "headers": headers,
        "proxy": req.get("proxy", ""),
        "timeout": 40,
        "retries": 3,
        "qps_delay": 0.8,
    }
