"""OAuth-only AI provider helpers for TRT.

Mirrors the token-resolution and request-fork pattern used by
`Tarrant/vision_review.py` so TRT honours the same constraint:
**API-key auth is forbidden during development**. After development a
separate API-key path will be added; do not add a silent fallback here.

OpenAI side:
  - Token sources, in priority order:
      1. os.environ[$OPENAI_OAUTH_TOKEN_ENV]   (default env name `OPENAI_ACCESS_TOKEN`)
      2. os.environ["CODEX_ACCESS_TOKEN"]      (current Codex access-token env)
      3. ~/.openclaw/agents/main/agent/auth-profiles.json (provider="openai-codex")
      4. ~/.codex/auth.json                    (tokens.access_token)
  - JWT exp validated with 120-s skew.
  - If $OPENAI_OAUTH_TOKEN_ENV == "OPENAI_API_KEY", raise ValueError.
  - Codex-sourced tokens go to https://chatgpt.com/backend-api/codex/responses
    (SSE, store=false, no max_output_tokens).
    Other OAuth tokens go to https://api.openai.com/v1/responses (plain JSON).

Anthropic side:
  - Not wired yet. Returns a stub. ~/.claude/.credentials.json belongs to
    the Claude Code CLI; reading it from TRT is a separate decision.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

OPENAI_PUBLIC_RESPONSES_URL = "https://api.openai.com/v1/responses"
OPENAI_CODEX_RESPONSES_URL = "https://chatgpt.com/backend-api/codex/responses"
DEFAULT_CODEX_INSTRUCTIONS = (
    "You are a careful assistant. Follow the user's request exactly."
)
DEFAULT_OPENAI_MODEL = "gpt-5.6-sol"
DEFAULT_REASONING_EFFORT = "max"

CODEX_OAUTH_SOURCES = {
    "CODEX_ACCESS_TOKEN",
    "codex_oauth_auth_json",
    "openclaw_codex_oauth_profile",
}


class OAuthConfigError(ValueError):
    """Raised when caller asks us to use a forbidden auth shape (e.g. API key)."""


def _jwt_is_unexpired(token: str, *, skew_seconds: int = 120) -> bool:
    try:
        payload_b64 = token.split(".")[1]
        payload_b64 += "=" * ((4 - len(payload_b64) % 4) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64.encode()))
        exp = float(payload.get("exp") or 0)
    except Exception:
        return True
    return exp > (time.time() + skew_seconds)


def _codex_oauth_token() -> Optional[str]:
    if os.environ.get("OPENAI_USE_CODEX_OAUTH", "0").strip().lower() in {
        "0", "false", "no", "off",
    }:
        return None
    auth_path = Path(os.environ.get(
        "OPENAI_CODEX_AUTH_JSON",
        str(Path.home() / ".codex" / "auth.json"),
    ))
    try:
        data = json.loads(auth_path.read_text())
        token = ((data.get("tokens") or {}).get("access_token") or "").strip()
    except Exception:
        return None
    if token and _jwt_is_unexpired(token):
        return token
    return None


def _openclaw_codex_oauth_token() -> Optional[str]:
    if os.environ.get("OPENAI_USE_OPENCLAW_OAUTH", "0").strip().lower() in {
        "0", "false", "no", "off",
    }:
        return None
    auth_path = Path(os.environ.get(
        "OPENAI_OPENCLAW_AUTH_PROFILES_JSON",
        str(Path.home() / ".openclaw" / "agents" / "main" / "agent" / "auth-profiles.json"),
    ))
    try:
        data = json.loads(auth_path.read_text())
        profiles = data.get("profiles") or {}
        for profile in profiles.values():
            if not isinstance(profile, dict):
                continue
            if profile.get("provider") != "openai-codex":
                continue
            token = (profile.get("access") or "").strip()
            if token and _jwt_is_unexpired(token):
                return token
    except Exception:
        return None
    return None


def resolve_openai_oauth_token() -> tuple[Optional[str], str]:
    """Return (token, source). source identifies where it came from so the
    caller can pick the right endpoint. Raises OAuthConfigError if the env
    asks us to use OPENAI_API_KEY."""
    token_env = os.environ.get("OPENAI_OAUTH_TOKEN_ENV", "OPENAI_ACCESS_TOKEN")
    if token_env == "OPENAI_API_KEY":
        raise OAuthConfigError(
            "OPENAI_API_KEY is not allowed; use an OAuth bearer token env var."
        )
    token = os.environ.get(token_env)
    if token:
        return token, token_env
    if token_env != "CODEX_ACCESS_TOKEN":
        token = os.environ.get("CODEX_ACCESS_TOKEN")
        if token:
            return token, "CODEX_ACCESS_TOKEN"
    token = _openclaw_codex_oauth_token()
    if token:
        return token, "openclaw_codex_oauth_profile"
    token = _codex_oauth_token()
    if token:
        return token, "codex_oauth_auth_json"
    return None, token_env


def _resolve_responses_url(token_source: str) -> str:
    explicit = os.environ.get("OPENAI_RESPONSES_URL")
    if explicit:
        return explicit
    if token_source in CODEX_OAUTH_SOURCES:
        return OPENAI_CODEX_RESPONSES_URL
    return OPENAI_PUBLIC_RESPONSES_URL


def _is_codex_responses_url(url: str) -> bool:
    return "chatgpt.com/backend-api/codex" in url


def _parse_responses_sse(text: str) -> dict:
    deltas: list[str] = []
    done_text = ""
    completed_response: Optional[dict] = None
    failed: Optional[dict] = None
    for block in text.replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        data_lines = [
            line[6:]
            for line in block.splitlines()
            if line.startswith("data: ")
        ]
        if not data_lines:
            continue
        data = "\n".join(data_lines).strip()
        if data == "[DONE]":
            continue
        try:
            event = json.loads(data)
        except Exception:
            continue
        event_type = event.get("type")
        if event_type == "response.output_text.delta" and isinstance(event.get("delta"), str):
            deltas.append(event["delta"])
        elif event_type == "response.output_text.done" and isinstance(event.get("text"), str):
            done_text = event["text"]
        elif event_type == "response.completed" and isinstance(event.get("response"), dict):
            completed_response = event["response"]
        elif event_type in {"response.failed", "response.incomplete"}:
            failed = event
    response = completed_response or {}
    output_text = "".join(deltas) or done_text
    if output_text:
        response["output_text"] = output_text
    if failed and not output_text:
        response["error"] = failed
    return response


def _extract_openai_output_text(response: dict) -> str:
    if not isinstance(response, dict):
        return ""
    if isinstance(response.get("output_text"), str):
        return response["output_text"]
    chunks: list[str] = []
    for item in response.get("output") or []:
        if not isinstance(item, dict):
            continue
        for c in item.get("content") or []:
            if isinstance(c, dict) and isinstance(c.get("text"), str):
                chunks.append(c["text"])
    return "".join(chunks)


def _openai_image_block(image: Any) -> dict[str, str]:
    """Convert a UI-supplied image reference into a Responses input_image.

    Accepted shapes:
      - "data:image/png;base64,..."
      - {"image_url": "data:image/png;base64,..."}
      - {"data": "<base64>", "media_type": "image/png"}
    """
    image_url = ""
    if isinstance(image, str):
        image_url = image.strip()
    elif isinstance(image, dict):
        raw_url = image.get("image_url") or image.get("url")
        if isinstance(raw_url, str) and raw_url.strip():
            image_url = raw_url.strip()
        else:
            data = image.get("data") or image.get("base64")
            if isinstance(data, str) and data.strip():
                data = data.strip()
                if data.startswith("data:"):
                    image_url = data
                else:
                    media_type = str(image.get("media_type") or "image/png")
                    image_url = f"data:{media_type};base64,{data}"
    if not image_url:
        raise ValueError("image must be a data URL or {data, media_type}")
    if not (
        image_url.startswith("data:image/")
        or image_url.startswith("https://")
        or image_url.startswith("http://")
    ):
        raise ValueError("image_url must be an image data URL or http(s) URL")
    return {"type": "input_image", "image_url": image_url}


def auth_status() -> dict[str, Any]:
    """Diagnostics that DO NOT leak secrets. Useful for the UI to check
    'are we ready to call OpenAI?' before showing a Run button."""
    out: dict[str, Any] = {"openai": {}, "anthropic": {}}

    token_env_name = os.environ.get("OPENAI_OAUTH_TOKEN_ENV", "OPENAI_ACCESS_TOKEN")
    out["openai"]["token_env"] = token_env_name
    out["openai"]["api_key_rejected"] = (token_env_name == "OPENAI_API_KEY")

    if token_env_name == "OPENAI_API_KEY":
        out["openai"]["available"] = False
        out["openai"]["reason"] = (
            "OPENAI_OAUTH_TOKEN_ENV is set to OPENAI_API_KEY, which is rejected. "
            "Set it to an OAuth bearer token env var or unset it."
        )
        return out

    sources: list[dict[str, Any]] = []
    env_token = os.environ.get(token_env_name)
    sources.append({
        "source": f"env:{token_env_name}",
        "present": bool(env_token),
        "valid": bool(env_token and _jwt_is_unexpired(env_token)),
    })
    if token_env_name != "CODEX_ACCESS_TOKEN":
        codex_env_token = os.environ.get("CODEX_ACCESS_TOKEN")
        sources.append({
            "source": "env:CODEX_ACCESS_TOKEN",
            "present": bool(codex_env_token),
            "valid": bool(codex_env_token and _jwt_is_unexpired(codex_env_token)),
        })
    openclaw_tok = _openclaw_codex_oauth_token()
    sources.append({
        "source": "openclaw_codex_oauth_profile",
        "present": bool(openclaw_tok),
        "valid": bool(openclaw_tok),  # _openclaw_codex_oauth_token() already checks expiry
    })
    codex_tok = _codex_oauth_token()
    sources.append({
        "source": "codex_oauth_auth_json",
        "present": bool(codex_tok),
        "valid": bool(codex_tok),
    })
    out["openai"]["sources"] = sources

    try:
        token, source = resolve_openai_oauth_token()
    except OAuthConfigError as e:
        out["openai"]["available"] = False
        out["openai"]["reason"] = str(e)
        return out

    out["openai"]["available"] = bool(token)
    out["openai"]["resolved_source"] = source if token else None
    out["openai"]["responses_url"] = _resolve_responses_url(source) if token else None

    out["anthropic"]["available"] = False
    out["anthropic"]["reason"] = (
        "anthropic OAuth not wired (pending decision on whether TRT may read "
        "~/.claude/.credentials.json)"
    )
    return out


def call_openai_responses(
    *,
    prompt: str,
    model: str,
    images: Optional[list[Any]] = None,
    instructions: Optional[str] = None,
    reasoning_effort: str = DEFAULT_REASONING_EFFORT,
    max_output_tokens: int = 4096,
    timeout_seconds: int = 120,
    image_position: str = "after_text",
    allow_effort_override: bool = False,
    text_format: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Text-only call to OpenAI Responses. Returns a uniform result dict:
        {ok, output_text, model, token_source, url, raw}
    On failure: {ok: False, reason, model, token_source?, url?}.
    Never raises for normal HTTP/auth failures — caller maps to HTTP status.
    """
    try:
        token, source = resolve_openai_oauth_token()
    except OAuthConfigError as e:
        return {"ok": False, "reason": str(e), "model": model}
    if not token:
        return {
            "ok": False,
            "reason": (
                f"No OAuth bearer token found. Tried env ${source}, "
                "$CODEX_ACCESS_TOKEN, openclaw profile, and ~/.codex/auth.json. "
                "Run `codex login` or set the OAuth token env var."
            ),
            "model": model,
        }

    url = _resolve_responses_url(source)
    text_block = {"type": "input_text", "text": prompt}
    image_blocks: list[dict[str, Any]] = []
    try:
        for image in images or []:
            image_blocks.append(_openai_image_block(image))
    except ValueError as e:
        return {"ok": False, "reason": str(e), "model": model}
    if image_position == "before_text":
        content = [*image_blocks, text_block]
    else:
        content = [text_block, *image_blocks]

    # Standing mandate: every GPT-5.6/Codex call runs at MAX. Coerce up, never
    # down — UNLESS
    # the caller explicitly opts into an override (`allow_effort_override`),
    # mirroring the sanctioned mechanism on call_openai_responses_conversation.
    # Sanctioned single-call override (2026-07-01): the interactive story /
    # eave-height solve (multi-image elevation read) deterministically TIMES
    # OUT at xhigh on the codex transport (observed 480s/740s/280s in direct
    # tests + the first live 🏠 AI Solve run); it is a read/classify task, not
    # deep geometry, and runs at "high" via the override so it can finish
    # inside an interactive job window.
    # 2026-06-23: TRT_REASONING_EFFORT env overrides the default effort globally
    # (set to 'high' to stop xhigh over-reasoning + deterministic empty output that
    # was killing NHC batch runs). Absent the env, the always-xhigh coercion holds.
    # GPT-5.6 adds ``max``; it is now the TRT default and reasoning floor.
    _VALID_EFFORTS = {"low", "medium", "high", "xhigh", "max"}
    _env_effort = os.environ.get("TRT_REASONING_EFFORT", "").strip().lower()
    if allow_effort_override and str(reasoning_effort).lower() in _VALID_EFFORTS:
        reasoning_effort = str(reasoning_effort).lower()
    elif _env_effort in _VALID_EFFORTS:
        reasoning_effort = _env_effort
    elif str(reasoning_effort).lower() != DEFAULT_REASONING_EFFORT:
        reasoning_effort = DEFAULT_REASONING_EFFORT
    payload: dict[str, Any] = {
        "model": model,
        "input": [{"role": "user", "content": content}],
        "reasoning": {"effort": reasoning_effort},
        "max_output_tokens": max_output_tokens,
    }
    if instructions:
        payload["instructions"] = instructions
    if text_format:
        # Responses Structured Outputs use ``text.format``.  Callers own the
        # schema; this transport helper merely preserves the official request
        # shape for both the public and Codex OAuth endpoints.
        payload["text"] = {"format": text_format}

    return _post_responses(
        payload,
        token=token,
        source=source,
        url=url,
        model=model,
        timeout_seconds=timeout_seconds,
    )


def _post_responses(
    payload: dict[str, Any],
    *,
    token: str,
    source: str,
    url: str,
    model: str,
    timeout_seconds: int,
) -> dict[str, Any]:
    """Shared HTTP/parse tail for the Responses API.

    Applies the Codex SSE fork (stream/store, strip max_output_tokens),
    POSTs the payload, parses the body as SSE or plain JSON depending on
    the endpoint, and returns the uniform result dict. The single place
    that knows the Codex transport rules.
    """
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    if _is_codex_responses_url(url):
        payload.setdefault("instructions", DEFAULT_CODEX_INSTRUCTIONS)
        payload["stream"] = True
        payload["store"] = False
        payload.pop("max_output_tokens", None)
        headers["Accept"] = "text/event-stream"

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            try:
                body = resp.read().decode("utf-8")
            except http.client.IncompleteRead as e:
                body = (e.partial or b"").decode("utf-8", errors="replace")
                if not body.strip():
                    raise
        response = (
            _parse_responses_sse(body)
            if _is_codex_responses_url(url)
            else json.loads(body)
        )
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        return {
            "ok": False,
            "reason": f"OpenAI HTTP {e.code}: {body[:500]}",
            "model": model, "token_source": source, "url": url,
        }
    except Exception as e:
        return {
            "ok": False,
            "reason": f"OpenAI call failed: {type(e).__name__}: {e}",
            "model": model, "token_source": source, "url": url,
        }

    output_text = _extract_openai_output_text(response)
    if not output_text.strip():
        return {
            "ok": False,
            "reason": "OpenAI response did not contain output text",
            "model": model, "token_source": source, "url": url,
            "raw": response,
        }
    return {
        "ok": True,
        "output_text": output_text,
        "model": model,
        "token_source": source,
        "url": url,
        "usage": response.get("usage"),
        "response_id": response.get("id"),
    }


def call_openai_responses_conversation(
    *,
    turns: list[dict[str, Any]],
    model: str,
    images_first_turn: Optional[list[Any]] = None,
    instructions: Optional[str] = None,
    reasoning_effort: str = DEFAULT_REASONING_EFFORT,
    max_output_tokens: int = 24000,
    timeout_seconds: int = 1800,
    assistant_as_plain_string: bool = False,
    allow_effort_override: bool = False,
) -> dict[str, Any]:
    """Multi-turn (continuous conversation) call to OpenAI Responses.

    `turns` is an ordered list of typed turns, e.g.
        [{"role": "user", "text": "..."},
         {"role": "assistant", "text": "..."},
         {"role": "user", "text": "..."}]
    Each turn is mapped to the proper Responses content blocks:
      - user      -> [{"type": "input_text", "text": ...}]
                     plus `input_image` blocks (from `images_first_turn`)
                     prepended to the FIRST user turn only.
      - assistant -> [{"type": "output_text", "text": ...}]
                     (or a bare string if `assistant_as_plain_string`, the
                     fallback shape for endpoints that reject output_text
                     content blocks).

    Because the Codex endpoint runs store:false/stream:true there is no
    server-side `previous_response_id`; the full accumulated `input` array
    is resent on every call. Returns the same uniform dict as
    `call_openai_responses`.
    """
    try:
        token, source = resolve_openai_oauth_token()
    except OAuthConfigError as e:
        return {"ok": False, "reason": str(e), "model": model}
    if not token:
        return {
            "ok": False,
            "reason": (
                f"No OAuth bearer token found. Tried env ${source}, "
                "$CODEX_ACCESS_TOKEN, openclaw profile, and ~/.codex/auth.json. "
                "Run `codex login` or set the OAuth token env var."
            ),
            "model": model,
        }

    url = _resolve_responses_url(source)

    try:
        image_blocks = [_openai_image_block(img) for img in (images_first_turn or [])]
    except ValueError as e:
        return {"ok": False, "reason": str(e), "model": model}

    messages: list[dict[str, Any]] = []
    first_user_seen = False
    for turn in turns:
        role = turn.get("role")
        text = turn.get("text", "")
        if role == "assistant":
            if assistant_as_plain_string:
                messages.append({"role": "assistant", "content": text})
            else:
                messages.append({
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text}],
                })
            continue
        # default to user turn
        content: list[dict[str, Any]] = []
        if not first_user_seen and image_blocks:
            content.extend(image_blocks)
            first_user_seen = True
        content.append({"type": "input_text", "text": text})
        messages.append({"role": "user", "content": content})

    # Standing mandate: every GPT-5.6/Codex call runs at MAX. Coerce up, never
    # down — UNLESS
    # the caller explicitly opts into an override (`allow_effort_override`).
    # The one sanctioned override is the empty-output RESCUE: when xhigh has
    # already spent a whole turn on internal reasoning and emitted zero visible
    # output text (observed deterministically at the heavy Prompt-04 stage, 3x
    # NHC runs 2026-06-22, surviving all 5 xhigh retries), the next attempt drops
    # to a lower effort so the model is forced to STOP reasoning and EMIT. The
    # old claim that xhigh "cannot starve into empty output" because the transport
    # strips max_output_tokens was disproven by those runs — uncapped xhigh still
    # ended turns with no output_text. Demotion (less reasoning), not a token cap,
    # is the lever. Default path is now always MAX.
    _VALID_EFFORTS = {"low", "medium", "high", "xhigh", "max"}
    _env_effort = os.environ.get("TRT_REASONING_EFFORT", "").strip().lower()
    if allow_effort_override and str(reasoning_effort).lower() in _VALID_EFFORTS:
        reasoning_effort = str(reasoning_effort).lower()
    elif _env_effort in _VALID_EFFORTS:
        reasoning_effort = _env_effort
    elif str(reasoning_effort).lower() != DEFAULT_REASONING_EFFORT:
        reasoning_effort = DEFAULT_REASONING_EFFORT
    payload: dict[str, Any] = {
        "model": model,
        "input": messages,
        "reasoning": {"effort": reasoning_effort},
        "max_output_tokens": max_output_tokens,
    }
    if instructions:
        payload["instructions"] = instructions

    return _post_responses(
        payload,
        token=token,
        source=source,
        url=url,
        model=model,
        timeout_seconds=timeout_seconds,
    )


def call_anthropic(*, prompt: str, model: str) -> dict[str, Any]:
    """Stub. Anthropic OAuth path not wired yet."""
    return {
        "ok": False,
        "reason": (
            "anthropic OAuth not wired in TRT yet. ~/.claude/.credentials.json "
            "is owned by the Claude Code CLI; using it from TRT is a separate "
            "decision. See HANDOFF_TRT_OAUTH_2026-05-05.md, question 3."
        ),
        "model": model,
    }
