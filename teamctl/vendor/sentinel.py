"""Sentinel proof-of-work token generation (Numba-accelerated FNV-1a + pure-Python fallback)."""
from __future__ import annotations

import base64
import hashlib
import json
import random
import time
from typing import Any, Callable

from .fingerprint import js_date_string

try:
    import numpy as _np
    from numba import njit, uint8, uint32  # type: ignore

    _HAS_NUMBA = True
except Exception:
    _np = None  # type: ignore
    njit = None  # type: ignore
    _HAS_NUMBA = False

SENTINEL_REQ_URL = "https://sentinel.openai.com/backend-api/sentinel/req"
SENTINEL_REQUIREMENTS_PREFIX = "gAAAAAC"
SENTINEL_ENFORCEMENT_PREFIX = "gAAAAAB"
SENTINEL_POW_SUFFIX = "~S"

# `sv` = the sdk.js build the server expects; overridable through .env.
DEFAULT_SENTINEL_SV = "20260219f9f6"

# Flows the login protocol uses.
FLOW_AUTHORIZE_CONTINUE = "authorize_continue"
FLOW_PASSWORD_VERIFY = "password_verify"
FLOW_MFA_VERIFY = "mfa_verify"

_MAX_POW_ATTEMPTS = 500_000
_B64_ALPHABET = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"


class SentinelError(RuntimeError):
    """Raised when the challenge cannot be turned into a usable token."""


def _imul(a: int, b: int) -> int:
    return (int(a) * int(b)) & 0xFFFFFFFF


def fnv1a_hash(text: str) -> str:
    """32-bit FNV-1a + murmur finalizer, exactly as sdk.js computes it."""
    h = 2166136261
    for b in text.encode("utf-8"):
        h = ((h ^ b) * 16777619) & 0xFFFFFFFF
    h ^= h >> 16
    h = (h * 2246822507) & 0xFFFFFFFF
    h ^= h >> 13
    h = (h * 3266489909) & 0xFFFFFFFF
    h ^= h >> 16
    return format(h & 0xFFFFFFFF, "08x")


def _fnv1a_state_bytes(data: bytes, h: int = 2166136261) -> int:
    for b in data:
        h = ((h ^ b) * 16777619) & 0xFFFFFFFF
    return h


def _fnv1a_finalize_int(h: int) -> int:
    h ^= h >> 16
    h = (h * 2246822507) & 0xFFFFFFFF
    h ^= h >> 13
    h = (h * 3266489909) & 0xFFFFFFFF
    h ^= h >> 16
    return h & 0xFFFFFFFF


if _HAS_NUMBA:
    _B64_NP = _np.frombuffer(_B64_ALPHABET, dtype=_np.uint8)

    @njit(nogil=True, cache=True)
    def _solve_pow_numba(
        h_base: int,
        rem_a: Any,
        raw_b: Any,
        raw_c: Any,
        elapsed_base: int,
        start_i: int,
        end_i: int,
        shift: int,
        target_int: int,
        b64_lut: Any,
    ) -> tuple[int, int]:
        """Zero-allocation uint32 Base64+FNV-1a PoW solver (releases Python GIL)."""
        max_tail = len(rem_a) + 12 + len(raw_b) + 12 + len(raw_c)
        buf = _np.empty(max_tail, dtype=uint8)
        digits = _np.empty(16, dtype=uint8)
        prime = uint32(16777619)
        m1 = uint32(2246822507)
        m2 = uint32(3266489909)
        pad_b = uint8(61)  # '='

        la = len(rem_a)
        lb = len(raw_b)
        lc = len(raw_c)
        for k in range(la):
            buf[k] = rem_a[k]

        for i in range(start_i, end_i):
            pos = la
            # Decimal encode i
            v = i
            if v == 0:
                buf[pos] = uint8(48)
                pos += 1
            else:
                d_len = 0
                while v > 0:
                    digits[d_len] = uint8(48 + (v % 10))
                    v //= 10
                    d_len += 1
                for k in range(d_len - 1, -1, -1):
                    buf[pos] = digits[k]
                    pos += 1

            for k in range(lb):
                buf[pos + k] = raw_b[k]
            pos += lb

            # Decimal encode elapsed_ms (deterministic smooth progression matching wall-clock ms)
            el_val = elapsed_base + (i >> 8)
            el = el_val
            if el <= 0:
                buf[pos] = uint8(48)
                pos += 1
            else:
                d_len = 0
                while el > 0:
                    digits[d_len] = uint8(48 + (el % 10))
                    el //= 10
                    d_len += 1
                for k in range(d_len - 1, -1, -1):
                    buf[pos] = digits[k]
                    pos += 1

            for k in range(lc):
                buf[pos + k] = raw_c[k]
            pos += lc

            # Stream Base64 + FNV-1a directly in strict uint32
            h = uint32(h_base)
            idx = 0
            full_end = pos - (pos % 3)
            while idx < full_end:
                t = (uint32(buf[idx]) << uint32(16)) | (uint32(buf[idx + 1]) << uint32(8)) | uint32(buf[idx + 2])
                c0 = uint32(b64_lut[(t >> uint32(18)) & uint32(0x3F)])
                c1 = uint32(b64_lut[(t >> uint32(12)) & uint32(0x3F)])
                c2 = uint32(b64_lut[(t >> uint32(6)) & uint32(0x3F)])
                c3 = uint32(b64_lut[t & uint32(0x3F)])
                h = uint32(uint32(h ^ c0) * prime)
                h = uint32(uint32(h ^ c1) * prime)
                h = uint32(uint32(h ^ c2) * prime)
                h = uint32(uint32(h ^ c3) * prime)
                idx += 3

            rem = pos - full_end
            if rem == 1:
                b0 = uint32(buf[idx])
                c0 = uint32(b64_lut[b0 >> uint32(2)])
                c1 = uint32(b64_lut[(b0 & uint32(0x03)) << uint32(4)])
                h = uint32(uint32(h ^ c0) * prime)
                h = uint32(uint32(h ^ c1) * prime)
                h = uint32(uint32(h ^ uint32(pad_b)) * prime)
                h = uint32(uint32(h ^ uint32(pad_b)) * prime)
            elif rem == 2:
                t = (uint32(buf[idx]) << uint32(8)) | uint32(buf[idx + 1])
                c0 = uint32(b64_lut[(t >> uint32(10)) & uint32(0x3F)])
                c1 = uint32(b64_lut[(t >> uint32(4)) & uint32(0x3F)])
                c2 = uint32(b64_lut[(t & uint32(0x0F)) << uint32(2)])
                h = uint32(uint32(h ^ c0) * prime)
                h = uint32(uint32(h ^ c1) * prime)
                h = uint32(uint32(h ^ c2) * prime)
                h = uint32(uint32(h ^ uint32(pad_b)) * prime)

            h = uint32(h ^ (h >> uint32(16)))
            h = uint32(h * m1)
            h = uint32(h ^ (h >> uint32(13)))
            h = uint32(h * m2)
            h = uint32(h ^ (h >> uint32(16)))

            if (h >> uint32(shift)) <= uint32(target_int):
                return i, el_val

        return -1, 0


def build_config(
    profile: dict[str, Any],
    *,
    device_id: str,
    attempt: int | float = 1,
    elapsed_ms: float = 0.0,
    sentinel_sid: str = "",
    search_params: str = "",
) -> list[Any]:
    """Build the `p` fingerprint array (25 slots) for one challenge."""
    flags = dict(profile.get("window_feature_flags") or {})
    script_samples = list(profile.get("script_src_samples") or [])
    document_keys = list(profile.get("document_key_samples") or [])
    window_keys = list(profile.get("window_key_samples") or [])
    navigator_samples = list(profile.get("navigator_proto_samples") or [])

    react_keys = [
        str(profile.get("react_listening_key") or ""),
        str(profile.get("react_container_key") or ""),
        str(profile.get("react_resources_key") or ""),
    ]
    react_keys = [k for k in react_keys if k]

    perf_now = random.uniform(1000, 8000)
    time_origin = time.time() * 1000 - perf_now

    return [
        int(profile.get("screen_width", 1680)) + int(profile.get("screen_height", 1050)),
        js_date_string(profile),
        int(profile.get("js_heap_size_limit", 4294967296)),
        attempt,
        str(profile.get("user_agent") or ""),
        random.choice(script_samples) if script_samples else "https://sentinel.openai.com/sentinel/sdk.js",
        str(profile.get("build_id") or ""),
        str(profile.get("navigator_language") or "en-US"),
        ",".join(profile.get("navigator_languages") or ["en-US"]),
        round(elapsed_ms) if elapsed_ms else random.randint(1, 100),
        random.choice(navigator_samples) if navigator_samples else "javaEnabled-function javaEnabled() { [native code] }",
        random.choice(document_keys + react_keys) if (document_keys or react_keys) else "cookie",
        random.choice(window_keys) if window_keys else "window",
        round(perf_now, 10),
        str(sentinel_sid or device_id),
        search_params,
        int(profile.get("hardware_concurrency", 8)),
        round(time_origin, 1),
        int(flags.get("ai", 0)),
        int(flags.get("InstallTrigger", 0)),
        int(flags.get("cache", 0)),
        int(flags.get("data", 0)),
        int(flags.get("solana", 0)),
        int(flags.get("dump", 0)),
        int(flags.get("requestIdleCallback", 1)),
    ]


def encode_config(config: list[Any]) -> str:
    """`JSON.stringify` -> UTF-8 bytes -> base64, same as TextEncoder + btoa."""
    raw = json.dumps(config, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def requirements_token(
    profile: dict[str, Any],
    *,
    device_id: str,
    sentinel_sid: str = "",
    search_params: str = "",
) -> str:
    """The `p` value sent with the very first sentinel/req (no PoW yet)."""
    config = build_config(
        profile,
        device_id=device_id,
        attempt=1,
        sentinel_sid=sentinel_sid,
        search_params=search_params,
    )
    return SENTINEL_REQUIREMENTS_PREFIX + encode_config(config) + SENTINEL_POW_SUFFIX


def solve_proof_of_work(
    seed: str,
    difficulty: str,
    profile: dict[str, Any],
    *,
    device_id: str,
    sentinel_sid: str = "",
    max_attempts: int = _MAX_POW_ATTEMPTS,
    cancel_check: Callable[[], bool] | None = None,
) -> str:
    """Brute-force the nonce so `fnv1a(seed + base64(p))[:len(difficulty)] <= difficulty`."""
    if not seed or not difficulty:
        raise SentinelError("PoW challenge 缺少 seed/difficulty")
    diff_str = str(difficulty)
    diff_len = len(diff_str)
    config = build_config(
        profile,
        device_id=device_id,
        attempt=0,
        sentinel_sid=sentinel_sid,
    )
    attempts = max(1, int(max_attempts))

    # Pre-serialize static JSON slices once (only config[3]=i and config[9]=elapsed_ms vary).
    raw_a = json.dumps(config[:3], ensure_ascii=False, separators=(",", ":")).encode("utf-8")[:-1] + b","
    raw_b = b"," + json.dumps(config[4:9], ensure_ascii=False, separators=(",", ":")).encode("utf-8")[1:-1] + b","
    raw_c = b"," + json.dumps(config[10:], ensure_ascii=False, separators=(",", ":")).encode("utf-8")[1:]

    split = len(raw_a) - (len(raw_a) % 3)
    static_b64 = base64.b64encode(raw_a[:split])
    rem_a = raw_a[split:]
    h_base = _fnv1a_state_bytes(static_b64, _fnv1a_state_bytes(seed.encode("utf-8")))

    try:
        is_hex = 1 <= diff_len <= 8 and all(c in "0123456789abcdefABCDEF" for c in diff_str)
    except Exception:
        is_hex = False

    if _HAS_NUMBA and is_hex:
        shift = (8 - diff_len) * 4
        target_int = int(diff_str.lower(), 16)
        rem_np = _np.frombuffer(rem_a, dtype=_np.uint8)
        b_np = _np.frombuffer(raw_b, dtype=_np.uint8)
        c_np = _np.frombuffer(raw_c, dtype=_np.uint8)

        chunk = 16384 if cancel_check is not None else attempts
        cursor = 0
        elapsed_base = 1
        while cursor < attempts:
            if cancel_check is not None and cancel_check():
                raise SentinelError("PoW 求解被取消")
            end_i = min(attempts, cursor + chunk)
            win_i, win_el = _solve_pow_numba(
                h_base, rem_np, b_np, c_np, elapsed_base, cursor, end_i, shift, target_int, _B64_NP
            )
            if win_i >= 0:
                config[3] = win_i
                config[9] = win_el
                return encode_config(config) + SENTINEL_POW_SUFFIX
            cursor = end_i
        raise SentinelError(f"PoW 在 {attempts} 次尝试内未求解（difficulty={difficulty}）")

    # Fast pure-Python fallback (template splice + prefix-state FNV-1a)
    b64encode = base64.b64encode
    started = time.time() * 1000
    for i in range(attempts):
        if cancel_check is not None and (i & 0x3FF) == 0 and cancel_check():
            raise SentinelError("PoW 求解被取消")
        el = round(time.time() * 1000 - started)
        tail_raw = rem_a + str(i).encode("ascii") + raw_b + str(el).encode("ascii") + raw_c
        tail_b64 = b64encode(tail_raw)
        h = _fnv1a_finalize_int(_fnv1a_state_bytes(tail_b64, h_base))
        if format(h, "08x")[:diff_len] <= diff_str:
            return (static_b64 + tail_b64).decode("ascii") + SENTINEL_POW_SUFFIX
    raise SentinelError(f"PoW 在 {attempts} 次尝试内未求解（difficulty={difficulty}）")


def build_requirements_body(*, p: str, device_id: str, flow: str) -> str:
    """Body of POST sentinel/req."""
    return json.dumps({"p": p, "id": device_id, "flow": flow}, separators=(",", ":"))


def challenge_requirements(challenge: dict[str, Any]) -> list[str]:
    """Which anti-automation checks the server currently demands."""
    out: list[str] = []
    for key in ("turnstile", "so", "proofofwork"):
        item = challenge.get(key)
        if isinstance(item, dict) and item.get("required"):
            out.append(key)
    return out


def build_sentinel_headers(
    challenge: dict[str, Any] | None,
    *,
    flow: str,
    device_id: str,
    profile: dict[str, Any],
    sentinel_sid: str = "",
    max_pow_attempts: int = _MAX_POW_ATTEMPTS,
    cancel_check: Callable[[], bool] | None = None,
) -> tuple[str, str]:
    """Return (openai-sentinel-token, openai-sentinel-so-token) header values."""
    challenge = challenge or {}
    token = str(challenge.get("token") or "")

    pow_data = challenge.get("proofofwork") if isinstance(challenge.get("proofofwork"), dict) else {}
    if pow_data.get("required"):
        answer = solve_proof_of_work(
            str(pow_data.get("seed") or ""),
            str(pow_data.get("difficulty") or ""),
            profile,
            device_id=device_id,
            sentinel_sid=sentinel_sid,
            max_attempts=max_pow_attempts,
            cancel_check=cancel_check,
        )
        proof = SENTINEL_ENFORCEMENT_PREFIX + answer
    else:
        proof = requirements_token(profile, device_id=device_id, sentinel_sid=sentinel_sid)

    turnstile = challenge.get("turnstile") if isinstance(challenge.get("turnstile"), dict) else {}
    turnstile_token = str(turnstile.get("dx") or turnstile.get("token") or "")

    payload: dict[str, Any] = {
        "p": proof,
        "t": turnstile_token,
        "c": token,
        "id": device_id,
        "flow": flow,
    }
    so_value = challenge.get("so") if isinstance(challenge.get("so"), dict) else None
    if so_value:
        payload["so"] = str(so_value.get("dx") or so_value.get("token") or "")

    header = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    so_header = ""
    if payload.get("so"):
        so_header = json.dumps(
            {"so": payload["so"], "c": token, "id": device_id, "flow": flow},
            separators=(",", ":"),
            ensure_ascii=False,
        )
    return header, so_header


def turnstile_wall(challenge: dict[str, Any] | None) -> bool:
    """True when the server insists on an interactive Turnstile pass."""
    item = (challenge or {}).get("turnstile")
    return bool(isinstance(item, dict) and item.get("required") and not (item.get("dx") or item.get("token")))


def digest(text: str) -> str:
    """Stable short digest used for log correlation (never leaks token contents)."""
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()[:12]
