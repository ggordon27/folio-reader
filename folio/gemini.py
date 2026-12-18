"""Gemini Interactions API client using httpx with automatic model fallback and SSE streaming."""

from __future__ import annotations

import json
import sys
import threading
from typing import Iterator, Optional, Tuple

import httpx

from .config import GEMINI_API_BASE
from .db import resolve_gemini_api_key

_GEMINI_HTTP_LOCK = threading.Lock()
_GEMINI_HTTP_CLIENT: Optional[httpx.Client] = None


def _get_gemini_client() -> httpx.Client:
    """Shared keep-alive HTTP client for Gemini API calls."""
    global _GEMINI_HTTP_CLIENT
    with _GEMINI_HTTP_LOCK:
        if _GEMINI_HTTP_CLIENT is None or _GEMINI_HTTP_CLIENT.is_closed:
            _GEMINI_HTTP_CLIENT = httpx.Client(
                timeout=httpx.Timeout(180.0, connect=15.0),
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
        return _GEMINI_HTTP_CLIENT


def _extract_text_from_interaction(resp_json: dict) -> str:
    if not isinstance(resp_json, dict):
        return ""
    target = resp_json
    if isinstance(resp_json.get("interaction"), dict):
        target = resp_json["interaction"]

    output_text = target.get("output_text") or ""
    if output_text:
        return str(output_text).strip()

    texts = []
    for step in target.get("steps") or []:
        if not isinstance(step, dict):
            continue
        if step.get("type") == "model_output":
            for part in step.get("content") or []:
                if not isinstance(part, dict):
                    continue
                part_type = (part.get("type") or "").lower()
                if part_type in ("", "text") and part.get("text"):
                    texts.append(str(part["text"]))
    if texts:
        return "".join(texts).strip()

    for output in target.get("outputs") or []:
        if not isinstance(output, dict):
            continue
        out_type = (output.get("type") or "").lower()
        if out_type in ("", "text") and output.get("text"):
            texts.append(str(output["text"]))
    return "".join(texts).strip()


def _extract_interaction_error(obj: dict, sse_event_name: str = "") -> str:
    """Returns a non-empty error string if an interaction or SSE event reports an error or failed status."""
    if not isinstance(obj, dict):
        return ""
    ev_type = (obj.get("event_type") or sse_event_name or "").lower()
    err = obj.get("error")
    if not err and isinstance(obj.get("interaction"), dict):
        err = obj["interaction"].get("error")
    if err:
        if isinstance(err, dict):
            code = err.get("code") or ""
            msg = err.get("message") or json.dumps(err, ensure_ascii=False)
            return f"{code}: {msg}".strip(": ")
        return str(err)
    if ev_type in ("error", "interaction.failed", "interaction.cancelled", "interaction.incomplete"):
        return f"stream event {ev_type}"

    status = (obj.get("status") or "").lower()
    if not status and isinstance(obj.get("interaction"), dict):
        status = (obj["interaction"].get("status") or "").lower()
    if status in ("failed", "cancelled", "incomplete"):
        return f"interaction status {status}"
    return ""


_RETIRED_MODEL_REMAP = {
    "gemini-4-argon": "gemini-4-helium",
}


def _model_fallback_order(primary_model: str) -> list:
    raw = (primary_model or "").strip()
    primary = _RETIRED_MODEL_REMAP.get(raw, raw) or "gemini-4-helium"
    order = [primary]
    for m_cand in ("gemini-4-helium", "gemini-4-hydrogen", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-4-neon", "gemini-4-carbon"):
        if m_cand not in order:
            order.append(m_cand)
    return order


def call_gemini_interactions_api(
    prompt: str,
    system_instruction: str = "",
    model: str = "gemini-4-helium",
    previous_interaction_id: str = "",
) -> dict:
    """
    Calls the Gemini Interactions API (`POST https://generativelanguage.googleapis.com/v1/interactions`)
    with automatic fallback on 429/5xx demand spikes.
    """
    api_key = resolve_gemini_api_key()
    if not api_key:
        raise RuntimeError("MISSING_API_KEY")

    fallback_order = _model_fallback_order(model)
    last_err = None
    used_model = fallback_order[0]
    resp_json = None

    client = _get_gemini_client()
    active_prev_id = previous_interaction_id
    for candidate_model in fallback_order:
        body = {"model": candidate_model, "input": prompt}
        if system_instruction:
            body["system_instruction"] = system_instruction
        if active_prev_id:
            body["previous_interaction_id"] = active_prev_id

        try:
            resp = client.post(
                GEMINI_API_BASE,
                json=body,
                headers={"x-goog-api-key": api_key},
                timeout=httpx.Timeout(150.0, connect=15.0),
            )
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            print(
                f"Gemini non-stream fallback from {candidate_model}: {exc}",
                file=sys.stderr,
                flush=True,
            )
            last_err = f"Gemini ({candidate_model}): {exc}"
            continue
        if resp.status_code == 200:
            cand_json = resp.json()
            cand_err = _extract_interaction_error(cand_json)
            cand_text = _extract_text_from_interaction(cand_json)
            if cand_err or not cand_text:
                reason = cand_err or f"empty output (status={cand_json.get('status', 'unknown')})"
                print(
                    f"Gemini non-stream fallback from {candidate_model}: {reason}",
                    file=sys.stderr,
                    flush=True,
                )
                last_err = f"Gemini ({candidate_model}): {reason}"
                continue
            resp_json = cand_json
            used_model = candidate_model
            break
        if active_prev_id and resp.status_code in (400, 404) and "interaction" in resp.text.lower():
            # Stale or expired previous_interaction_id — retry once without chaining
            active_prev_id = ""
            body.pop("previous_interaction_id", None)
            try:
                resp = client.post(
                    GEMINI_API_BASE,
                    json=body,
                    headers={"x-goog-api-key": api_key},
                    timeout=httpx.Timeout(150.0, connect=15.0),
                )
            except (httpx.TimeoutException, httpx.RequestError) as exc:
                print(
                    f"Gemini non-stream retry fallback from {candidate_model}: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                last_err = f"Gemini ({candidate_model}): {exc}"
                continue
            if resp.status_code == 200:
                cand_json = resp.json()
                cand_err = _extract_interaction_error(cand_json)
                cand_text = _extract_text_from_interaction(cand_json)
                if cand_err or not cand_text:
                    reason = cand_err or f"empty output (status={cand_json.get('status', 'unknown')})"
                    print(
                        f"Gemini non-stream retry fallback from {candidate_model}: {reason}",
                        file=sys.stderr,
                        flush=True,
                    )
                    last_err = f"Gemini ({candidate_model}): {reason}"
                    continue
                resp_json = cand_json
                used_model = candidate_model
                break
        last_err = f"Gemini API error ({resp.status_code}): {resp.text}"
        if resp.status_code in (404, 429, 500, 502, 503, 504):
            continue
        raise RuntimeError(last_err)

    if resp_json is None:
        raise RuntimeError(last_err or "Gemini API call failed")

    return {
        "id": resp_json.get("id", ""),
        "status": resp_json.get("status", "completed"),
        "output_text": _extract_text_from_interaction(resp_json),
        "model": used_model,
        "usage": resp_json.get("usage", {}),
    }


def _extract_stream_delta(event_obj: dict) -> Tuple[str, str]:
    """Extracts (delta_text, interaction_id) from a Gemini Interactions SSE JSON payload."""
    inter_id = event_obj.get("id") or event_obj.get("interaction_id") or ""
    if not inter_id and isinstance(event_obj.get("interaction"), dict):
        inter_id = event_obj["interaction"].get("id") or ""

    # Common Interactions streaming shapes:
    # 1) {"delta": {"type": "text", "text": "..."}} or {"delta": "..."}
    delta = event_obj.get("delta")
    if isinstance(delta, str) and delta:
        return delta, inter_id
    if isinstance(delta, dict):
        delta_type = (delta.get("type") or "").lower()
        if "thought" in delta_type:
            return "", inter_id
        if delta.get("text"):
            return str(delta["text"]), inter_id
        if isinstance(delta.get("content"), list):
            parts = [
                str(p["text"])
                for p in delta["content"]
                if isinstance(p, dict)
                and p.get("text")
                and "thought" not in (p.get("type") or "").lower()
            ]
            if parts:
                return "".join(parts), inter_id

    return "", inter_id


def stream_gemini_interactions_api(
    prompt: str,
    system_instruction: str = "",
    model: str = "gemini-4-helium",
    previous_interaction_id: str = "",
) -> Iterator[Tuple[str, object]]:
    """
    Streams response tokens from Gemini Interactions API.
    Yields ("delta", text_chunk) and finally ("done", result_dict).
    Falls back cleanly to non-streaming if the endpoint rejects stream=True or returns JSON.
    """
    api_key = resolve_gemini_api_key()
    if not api_key:
        raise RuntimeError("MISSING_API_KEY")

    fallback_order = _model_fallback_order(model)
    last_err = None

    client = _get_gemini_client()
    active_prev_id = previous_interaction_id
    for candidate_model in fallback_order:
        body = {"model": candidate_model, "input": prompt, "stream": True}
        if system_instruction:
            body["system_instruction"] = system_instruction
        if active_prev_id:
            body["previous_interaction_id"] = active_prev_id

        try:
            with client.stream(
                "POST",
                GEMINI_API_BASE,
                json=body,
                headers={"x-goog-api-key": api_key, "Accept": "text/event-stream"},
                timeout=httpx.Timeout(180.0, connect=15.0),
            ) as resp:
                if resp.status_code in (404, 429, 500, 502, 503, 504):
                    err_body = resp.read().decode("utf-8", errors="replace")
                    if active_prev_id and resp.status_code == 404 and "interaction" in err_body.lower():
                        # Stale/expired interaction ID — fall back to non-streaming call without chaining
                        res = call_gemini_interactions_api(prompt, system_instruction, candidate_model, "")
                        if res["output_text"]:
                            yield ("delta", res["output_text"])
                        yield ("done", res)
                        return
                    last_err = f"Gemini API error ({resp.status_code}): {err_body}"
                    continue
                if resp.status_code == 400:
                    # Endpoint may not accept stream=True on this model or interaction ID expired; fall back
                    res = call_gemini_interactions_api(prompt, system_instruction, candidate_model, active_prev_id)
                    if res["output_text"]:
                        yield ("delta", res["output_text"])
                    yield ("done", res)
                    return
                if resp.status_code >= 400:
                    err_text = resp.read().decode("utf-8", errors="replace")
                    raise RuntimeError(f"Gemini API error ({resp.status_code}): {err_text}")

                ctype = (resp.headers.get("content-type") or "").lower()
                if "text/event-stream" not in ctype:
                    raw_json = json.loads(resp.read().decode("utf-8"))
                    non_sse_err = _extract_interaction_error(raw_json)
                    full_text = _extract_text_from_interaction(raw_json)
                    if non_sse_err or not full_text:
                        reason = non_sse_err or f"empty output (status={raw_json.get('status', 'unknown')})"
                        print(
                            f"Gemini stream (non-SSE) fallback from {candidate_model}: {reason}",
                            file=sys.stderr,
                            flush=True,
                        )
                        last_err = f"Gemini ({candidate_model}): {reason}"
                        continue
                    yield ("delta", full_text)
                    yield (
                        "done",
                        {
                            "id": raw_json.get("id", ""),
                            "status": raw_json.get("status", "completed"),
                            "output_text": full_text,
                            "model": candidate_model,
                            "usage": raw_json.get("usage", {}),
                        },
                    )
                    return

                collected = []
                collected_len = 0
                inter_id = ""
                stream_error = ""
                completed_obj = None
                sse_event_name = ""
                seen_events = []
                for line in resp.iter_lines():
                    if not line:
                        sse_event_name = ""
                        continue
                    if line.startswith("event:"):
                        sse_event_name = line[6:].strip()
                        continue
                    if not line.startswith("data:"):
                        continue
                    payload_str = line[5:].strip()
                    if not payload_str or payload_str == "[DONE]":
                        continue
                    try:
                        ev = json.loads(payload_str)
                    except Exception:
                        continue
                    ev_type = ev.get("event_type") or sse_event_name or ""
                    if ev_type and (not seen_events or seen_events[-1] != ev_type):
                        seen_events.append(ev_type)

                    err_msg = _extract_interaction_error(ev, sse_event_name)
                    if err_msg:
                        stream_error = err_msg
                        break

                    if isinstance(ev.get("interaction"), dict):
                        inter_obj = ev["interaction"]
                        if ev_type == "interaction.completed" or inter_obj.get("steps") or inter_obj.get("outputs") or inter_obj.get("output_text"):
                            completed_obj = inter_obj
                    elif not ev.get("delta") and (ev.get("steps") or ev.get("outputs") or ev.get("output_text")):
                        completed_obj = ev

                    chunk, found_id = _extract_stream_delta(ev)
                    if found_id:
                        inter_id = found_id
                    if chunk:
                        # Avoid O(N^2) join: only check for duplicated full output when lengths match
                        if collected_len and len(chunk) == collected_len and chunk == "".join(collected):
                            continue
                        collected.append(chunk)
                        collected_len += len(chunk)
                        yield ("delta", chunk)

                if not collected and completed_obj is not None and not stream_error:
                    fallback_txt = _extract_text_from_interaction(completed_obj)
                    if fallback_txt:
                        collected.append(fallback_txt)
                        collected_len += len(fallback_txt)
                        yield ("delta", fallback_txt)

                full_text = "".join(collected).strip()
                if stream_error and not full_text:
                    print(
                        f"Gemini stream error on {candidate_model} (events={seen_events[-8:]}): {stream_error}",
                        file=sys.stderr,
                        flush=True,
                    )
                    last_err = f"Gemini ({candidate_model}): {stream_error}"
                    continue
                if not full_text:
                    print(
                        f"Gemini stream returned empty text on {candidate_model} (events={seen_events[-8:]})",
                        file=sys.stderr,
                        flush=True,
                    )
                    last_err = f"Gemini ({candidate_model}) returned an empty response."
                    continue

                if stream_error:
                    print(
                        f"Gemini stream ended with error after partial output on {candidate_model}: {stream_error}",
                        file=sys.stderr,
                        flush=True,
                    )

                yield (
                    "done",
                    {
                        "id": inter_id,
                        "status": "completed",
                        "output_text": full_text,
                        "model": candidate_model,
                        "usage": (completed_obj.get("usage", {}) if isinstance(completed_obj, dict) else {}),
                    },
                )
                return
        except RuntimeError:
            raise
        except Exception as exc:
            last_err = str(exc)
            continue

    raise RuntimeError(last_err or "Gemini API streaming call failed")
