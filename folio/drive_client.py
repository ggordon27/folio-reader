"""Google Drive OAuth2 REST client & gdrive CLI transport with 401 refresh and 429/5xx retry."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Optional

import httpx

from .config import GDRIVE_BIN
from .db import get_setting, set_setting

_DRIVE_TOKEN_CACHE = {"access_token": "", "expires_at": 0.0}
_DRIVE_TOKEN_LOCK = threading.Lock()

_DRIVE_HTTP_LOCK = threading.Lock()
_DRIVE_HTTP_CLIENT: Optional[httpx.Client] = None

_RETRY_STATUSES = {429, 500, 502, 503, 504}


def _get_drive_client() -> httpx.Client:
    """Shared keep-alive HTTP client for Google Drive REST & OAuth calls."""
    global _DRIVE_HTTP_CLIENT
    with _DRIVE_HTTP_LOCK:
        if _DRIVE_HTTP_CLIENT is None or _DRIVE_HTTP_CLIENT.is_closed:
            _DRIVE_HTTP_CLIENT = httpx.Client(
                timeout=httpx.Timeout(120.0, connect=15.0),
                follow_redirects=True,
                limits=httpx.Limits(max_connections=30, max_keepalive_connections=15),
            )
        return _DRIVE_HTTP_CLIENT


def run_gdrive(args: list, timeout: int = 60) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PATH"] = f"/Users/dr_geoff/.gemini/antigravity/bin:{env.get('PATH', '')}"
    cmd = [GDRIVE_BIN] + args
    return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)


def get_drive_oauth_config() -> dict:
    return {
        "client_id": os.environ.get("GOOGLE_CLIENT_ID", "").strip() or get_setting("google_client_id", "").strip(),
        "client_secret": os.environ.get("GOOGLE_CLIENT_SECRET", "").strip() or get_setting("google_client_secret", "").strip(),
        "refresh_token": os.environ.get("GOOGLE_REFRESH_TOKEN", "").strip() or get_setting("google_refresh_token", "").strip(),
    }


def has_drive_oauth() -> bool:
    cfg = get_drive_oauth_config()
    return bool(cfg["client_id"] and cfg["client_secret"] and cfg["refresh_token"])


def set_drive_token_cache(access_token: str, expires_in: float = 3500.0):
    with _DRIVE_TOKEN_LOCK:
        _DRIVE_TOKEN_CACHE["access_token"] = access_token
        _DRIVE_TOKEN_CACHE["expires_at"] = time.time() + float(expires_in)


def invalidate_drive_token_cache():
    with _DRIVE_TOKEN_LOCK:
        _DRIVE_TOKEN_CACHE["access_token"] = ""
        _DRIVE_TOKEN_CACHE["expires_at"] = 0.0


def get_drive_access_token(force_refresh: bool = False) -> str:
    with _DRIVE_TOKEN_LOCK:
        if not force_refresh and _DRIVE_TOKEN_CACHE["access_token"] and time.time() < _DRIVE_TOKEN_CACHE["expires_at"] - 60:
            return _DRIVE_TOKEN_CACHE["access_token"]
        cfg = get_drive_oauth_config()
        if not (cfg["client_id"] and cfg["client_secret"] and cfg["refresh_token"]):
            raise RuntimeError("Google Drive OAuth is not configured.")
        client = _get_drive_client()
        resp = client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": cfg["client_id"],
                "client_secret": cfg["client_secret"],
                "refresh_token": cfg["refresh_token"],
                "grant_type": "refresh_token",
            },
            timeout=30.0,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"Google OAuth token refresh failed ({resp.status_code}): {resp.text}")
        data = resp.json()
        tok = data["access_token"]
        _DRIVE_TOKEN_CACHE["access_token"] = tok
        _DRIVE_TOKEN_CACHE["expires_at"] = time.time() + float(data.get("expires_in", 3500))
        if data.get("refresh_token") and not os.environ.get("GOOGLE_REFRESH_TOKEN", "").strip():
            try:
                set_setting("google_refresh_token", str(data["refresh_token"]).strip())
            except Exception:
                pass
        return tok


def drive_rest_json(
    url: str,
    method: str = "GET",
    body_bytes: Optional[bytes] = None,
    content_type: str = "application/json",
    max_retries: int = 3,
) -> dict:
    client = _get_drive_client()
    refreshed = False
    for attempt in range(max_retries + 1):
        token = get_drive_access_token(force_refresh=refreshed)
        headers = {"Authorization": f"Bearer {token}"}
        if body_bytes is not None:
            headers["Content-Type"] = content_type
        resp = client.request(method, url, content=body_bytes, headers=headers, timeout=60.0)
        if resp.status_code == 401 and not refreshed:
            invalidate_drive_token_cache()
            refreshed = True
            continue
        if resp.status_code in _RETRY_STATUSES and attempt < max_retries:
            time.sleep(min(8.0, 0.5 * (2 ** attempt)))
            continue
        if resp.status_code >= 400:
            raise RuntimeError(f"Google Drive API error ({resp.status_code}): {resp.text}")
        return resp.json() if resp.text else {}
    raise RuntimeError("Google Drive API request failed after retries")


def drive_rest_download(file_id: str, out_path: Path, max_retries: int = 2):
    url = f"https://www.googleapis.com/drive/v3/files/{urllib.parse.quote(file_id)}?alt=media"
    client = _get_drive_client()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    refreshed = False
    for attempt in range(max_retries + 1):
        token = get_drive_access_token(force_refresh=refreshed)
        tmp_path = out_path.with_name(f".{out_path.name}.{secrets.token_hex(6)}.tmp")
        try:
            with client.stream("GET", url, headers={"Authorization": f"Bearer {token}"}, timeout=120.0) as resp:
                if resp.status_code == 401 and not refreshed:
                    invalidate_drive_token_cache()
                    refreshed = True
                    continue
                if resp.status_code in _RETRY_STATUSES and attempt < max_retries:
                    time.sleep(min(8.0, 0.75 * (2 ** attempt)))
                    continue
                if resp.status_code >= 400:
                    raise RuntimeError(
                        f"Google Drive download error ({resp.status_code}): {resp.read().decode('utf-8', errors='replace')}"
                    )
                with tmp_path.open("wb") as f:
                    for chunk in resp.iter_bytes(chunk_size=65536):
                        f.write(chunk)
            os.replace(tmp_path, out_path)
            return
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            if attempt >= max_retries:
                raise
            time.sleep(min(4.0, 0.5 * (2 ** attempt)))


def drive_rest_upload_file(
    name: str,
    data_bytes: bytes,
    mime_type: str,
    parent_id: str = "",
    existing_id: str = "",
    target_mime: str = "",
    max_retries: int = 2,
) -> dict:
    boundary = f"folio_{secrets.token_hex(12)}"
    meta: dict = {"name": name}
    if target_mime:
        meta["mimeType"] = target_mime
    if parent_id and not existing_id:
        meta["parents"] = [parent_id]

    parts = [
        f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{json.dumps(meta)}\r\n".encode("utf-8"),
        f"--{boundary}\r\nContent-Type: {mime_type}\r\n\r\n".encode("utf-8") + data_bytes + b"\r\n",
        f"--{boundary}--\r\n".encode("utf-8"),
    ]
    body = b"".join(parts)
    if existing_id:
        url = f"https://www.googleapis.com/upload/drive/v3/files/{urllib.parse.quote(existing_id)}?uploadType=multipart&fields=id,name,webViewLink"
        method = "PATCH"
    else:
        url = "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&fields=id,name,webViewLink"
        method = "POST"

    client = _get_drive_client()
    refreshed = False
    for attempt in range(max_retries + 1):
        token = get_drive_access_token(force_refresh=refreshed)
        resp = client.request(
            method,
            url,
            content=body,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": f"multipart/related; boundary={boundary}",
            },
            timeout=90.0,
        )
        if resp.status_code == 401 and not refreshed:
            invalidate_drive_token_cache()
            refreshed = True
            continue
        if resp.status_code in _RETRY_STATUSES and attempt < max_retries:
            time.sleep(min(8.0, 0.75 * (2 ** attempt)))
            continue
        if resp.status_code >= 400:
            raise RuntimeError(f"Google Drive upload error ({resp.status_code}): {resp.text}")
        return resp.json()
    raise RuntimeError("Google Drive upload failed after retries")


def drive_rest_search_epubs() -> list:
    files = []
    page_token = ""
    while True:
        params = {
            "q": "trashed = false and (mimeType = 'application/epub+zip' or name contains '.epub')",
            "fields": "nextPageToken, files(id, name, size, modifiedTime, webViewLink, parents)",
            "pageSize": "500",
        }
        if page_token:
            params["pageToken"] = page_token
        url = "https://www.googleapis.com/drive/v3/files?" + urllib.parse.urlencode(params)
        data = drive_rest_json(url)
        files.extend(data.get("files") or [])
        page_token = data.get("nextPageToken") or ""
        if not page_token:
            break
    return files


def drive_rest_find_by_name(name: str, parent_id: str = "") -> str:
    safe_name = name.replace("'", "\\'")
    q = f"trashed = false and name = '{safe_name}'"
    if parent_id:
        safe_parent = parent_id.replace("'", "\\'")
        q += f" and '{safe_parent}' in parents"
    params = {"q": q, "fields": "files(id)", "pageSize": "1"}
    data = drive_rest_json("https://www.googleapis.com/drive/v3/files?" + urllib.parse.urlencode(params))
    files = data.get("files") or []
    return files[0]["id"] if files else ""
