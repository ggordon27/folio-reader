"""Passcode session authentication for cloud / Railway deployments."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
from typing import Optional

from fastapi import Request

from .db import get_setting, set_setting

_AUTH_CACHE_LOCK = threading.Lock()
_CACHED_PASSCODE: Optional[str] = None
_CACHED_SESSION_SECRET: Optional[bytes] = None


def invalidate_auth_cache():
    global _CACHED_PASSCODE, _CACHED_SESSION_SECRET
    with _AUTH_CACHE_LOCK:
        _CACHED_PASSCODE = None
        _CACHED_SESSION_SECRET = None


def get_active_passcode() -> str:
    env_pc = os.environ.get("FOLIO_PASSCODE", "").strip()
    if env_pc:
        return env_pc
    global _CACHED_PASSCODE
    with _AUTH_CACHE_LOCK:
        if _CACHED_PASSCODE is not None:
            return _CACHED_PASSCODE
    val = get_setting("folio_passcode", "").strip()
    with _AUTH_CACHE_LOCK:
        _CACHED_PASSCODE = val
    return val


def _get_session_secret() -> bytes:
    env_secret = os.environ.get("FOLIO_SESSION_SECRET", "").strip()
    if env_secret:
        return env_secret.encode("utf-8")
    global _CACHED_SESSION_SECRET
    with _AUTH_CACHE_LOCK:
        if _CACHED_SESSION_SECRET is not None:
            return _CACHED_SESSION_SECRET
    secret = get_setting("folio_session_secret", "").strip()
    if not secret:
        secret = secrets.token_hex(32)
        set_setting("folio_session_secret", secret)
    secret_bytes = secret.encode("utf-8")
    with _AUTH_CACHE_LOCK:
        _CACHED_SESSION_SECRET = secret_bytes
    return secret_bytes


def make_session_token(passcode: str) -> str:
    exp = int(time.time()) + 30 * 86400
    payload = f"{exp}.{hashlib.sha256(passcode.encode('utf-8')).hexdigest()[:16]}"
    sig = hmac.new(_get_session_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_session_token(token: str, passcode: str) -> bool:
    if not token or not passcode:
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return False
    exp_s, pc_hash, sig = parts
    try:
        if int(exp_s) < int(time.time()):
            return False
    except ValueError:
        return False
    expected_hash = hashlib.sha256(passcode.encode("utf-8")).hexdigest()[:16]
    if not hmac.compare_digest(pc_hash, expected_hash):
        return False
    expected_sig = hmac.new(_get_session_secret(), f"{exp_s}.{pc_hash}".encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected_sig)


def is_request_authenticated(request: Request) -> bool:
    passcode = get_active_passcode()
    if not passcode:
        return True
    tok = request.cookies.get("folio_session", "")
    return bool(tok and verify_session_token(tok, passcode))
