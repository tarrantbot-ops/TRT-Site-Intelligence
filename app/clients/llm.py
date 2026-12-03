"""OpenAI Responses wrapper for Client Management — on the CODEX LOGIN.

Two calls, both plain:

* ``research_json(question, schema_hint)`` — runs the model WITH the hosted
  ``web_search`` tool and returns parsed JSON plus the URLs it read. This is
  how the app "searches the internet" on its own at 3 AM.
* ``complete(prompt, instructions)`` — no tools, for classification and
  drafting.

Auth (Shane, 2026-09-10): "the only thing I use API for right now is Voice
from OpenAI" — the pay-as-you-go platform key is for Voice ONLY. Everything
here rides the ChatGPT/Codex OAuth login, resolved by ``ai_oauth`` (env
CODEX_ACCESS_TOKEN → openclaw profile → ~/.codex/auth.json) and sent to
https://chatgpt.com/backend-api/codex/responses. Verified 2026-09-10 that this
endpoint runs ``web_search`` (earlier belief that it did not was wrong).

The Codex CLI refreshes ~/.codex/auth.json itself; we never write it. When the
token is expired ``available()`` is False and callers see a clear message
("run `codex` once to refresh the login").

Shane, 2026-09-09 on external exposure: "This works just like all of TRT MC
and Tracer work now. My standing rule is for the code and design and IP to
stay away from companies that would steal it, not basic email customer
communications." Prospect data, website text and manual excerpts may be sent
to the model; TRT source code never is.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Optional

from .. import ai_oauth

DEFAULT_MODEL = os.environ.get("TRT_CLIENTS_MODEL", "gpt-5.6-sol")
CODEX_URL = ai_oauth.OPENAI_CODEX_RESPONSES_URL
TIMEOUT_S = float(os.environ.get("TRT_CLIENTS_LLM_TIMEOUT_S", "240"))
DEFAULT_INSTRUCTIONS = "You are a careful assistant for a roofing company's sales team. Answer exactly what is asked."


class LLMError(RuntimeError):
    pass


def token() -> tuple[Optional[str], str]:
    """(bearer token, source) for the Codex login, or (None, reason)."""
    try:
        tok, src = ai_oauth.resolve_openai_oauth_token()
    except ai_oauth.OAuthConfigError as e:
        return None, str(e)
    if not tok:
        return None, "no Codex login token (run `codex` once on the box to sign in / refresh)"
    return tok, src


def available() -> bool:
    return token()[0] is not None


def auth_status() -> dict[str, Any]:
    tok, src = token()
    return {"available": tok is not None, "source": src if tok else None, "reason": None if tok else src,
            "endpoint": CODEX_URL, "model": DEFAULT_MODEL}


# ---------------------------------------------------------------- transport
def _parse_sse(body: str) -> dict[str, Any]:
    """Collect output text deltas and the final response object (which carries
    the output items with web_search annotations)."""
    deltas: list[str] = []
    done_text = ""
    final: Optional[dict] = None
    failed: Optional[dict] = None
    ann_urls: list = []   # the Codex stream sends url_citation annotations as events; the final object omits them
    search_urls: list = []
    for block in body.replace("\r\n", "\n").split("\n\n"):
        data_lines = [ln[5:].strip() for ln in block.splitlines() if ln.startswith("data:")]
        if not data_lines:
            continue
        data = "\n".join(data_lines)
        if data == "[DONE]":
            continue
        try:
            ev = json.loads(data)
        except Exception:
            continue
        t = ev.get("type")
        if t == "response.output_text.delta" and isinstance(ev.get("delta"), str):
            deltas.append(ev["delta"])
        elif t == "response.output_text.done" and isinstance(ev.get("text"), str):
            done_text = ev["text"]
        elif t == "response.output_text.annotation.added" and isinstance(ev.get("annotation"), dict):
            ann_urls.append(ev["annotation"].get("url"))
        elif t == "response.output_item.done" and (ev.get("item") or {}).get("type") == "web_search_call":
            # with include=web_search_call.action.sources the searched pages ride on the call item
            for src in ((ev["item"].get("action") or {}).get("sources") or []):
                if isinstance(src, dict) and src.get("url"):
                    search_urls.append(src["url"])
        elif t == "response.completed" and isinstance(ev.get("response"), dict):
            final = ev["response"]
        elif t in {"response.failed", "response.incomplete", "error"}:
            failed = ev
    out = dict(final or {})
    out["output_text"] = "".join(deltas) or done_text or _text_from_items(out)
    out["_annotation_urls"] = [u for u in ann_urls if u] + [u for u in search_urls if u]
    if failed and not out["output_text"]:
        out["error"] = failed
    return out


def _text_from_items(resp: dict) -> str:
    chunks = []
    for item in resp.get("output") or []:
        if isinstance(item, dict) and item.get("type") == "message":
            for c in item.get("content") or []:
                if isinstance(c, dict) and isinstance(c.get("text"), str):
                    chunks.append(c["text"])
    return "".join(chunks)


def _sources(resp: dict) -> list[str]:
    urls: list[str] = []
    for u in resp.get("_annotation_urls") or []:
        u = re.sub(r"[?&]utm_source=openai$", "", u)
        if u not in urls:
            urls.append(u)
    for item in resp.get("output") or []:
        if not isinstance(item, dict):
            continue
        for c in item.get("content") or []:
            for ann in (c.get("annotations") or []) if isinstance(c, dict) else []:
                u = ann.get("url") if isinstance(ann, dict) else None
                if u:
                    u = re.sub(r"[?&]utm_source=openai$", "", u)
                    if u not in urls:
                        urls.append(u)
    return urls


def _call(*, model: str, instructions: str, prompt: str, tools: Optional[list] = None,
          reasoning_effort: Optional[str] = None, timeout_s: Optional[float] = None) -> dict[str, Any]:
    tok, src = token()
    if not tok:
        raise LLMError(src)
    payload: dict[str, Any] = {
        "model": model, "instructions": instructions or DEFAULT_INSTRUCTIONS,
        "input": [{"role": "user", "content": [{"type": "input_text", "text": prompt}]}],
        "store": False, "stream": True,
    }
    if tools:
        payload["tools"] = tools
        payload["include"] = ["web_search_call.action.sources"]
    if reasoning_effort:
        payload["reasoning"] = {"effort": reasoning_effort}
    req = urllib.request.Request(CODEX_URL, data=json.dumps(payload).encode("utf-8"), method="POST", headers={
        "Authorization": f"Bearer {tok}", "Content-Type": "application/json", "Accept": "text/event-stream",
        "chatgpt-account-id": _account_id(tok) or "", "OpenAI-Beta": "responses=experimental",
        "originator": "trt_client_management", "session_id": str(uuid.uuid4()),
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout_s or TIMEOUT_S) as r:
            try:
                body = r.read().decode("utf-8")
            except http.client.IncompleteRead as e:
                body = (e.partial or b"").decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:400]
        raise LLMError(f"Codex login HTTP {e.code}: {detail}") from None
    except Exception as e:
        raise LLMError(f"Codex call failed: {type(e).__name__}: {e}") from None
    resp = _parse_sse(body)
    if not (resp.get("output_text") or "").strip():
        raise LLMError(f"empty model output ({json.dumps(resp.get('error'))[:300]})")
    return resp


def _account_id(tok: str) -> Optional[str]:
    try:
        import base64
        p = tok.split(".")[1]
        p += "=" * ((4 - len(p) % 4) % 4)
        payload = json.loads(base64.urlsafe_b64decode(p.encode()))
        return (payload.get("https://api.openai.com/auth") or {}).get("chatgpt_account_id")
    except Exception:
        return None


def _retryable(e: Exception) -> bool:
    s = str(e).lower()
    return not ("usage limit" in s or "http 401" in s or "http 403" in s)


# ---------------------------------------------------------------- public API
def _extract_json(text: str) -> Any:
    t = (text or "").strip()
    if not t:
        raise LLMError("empty model output")
    fence = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if fence:
        t = fence.group(1).strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        m = re.search(r"(\{.*\}|\[.*\])", t, re.S)
        if not m:
            raise LLMError(f"model output is not JSON: {t[:200]!r}")
        return json.loads(m.group(1))


def research_json(question: str, *, schema_hint: str, model: Optional[str] = None, max_output_tokens: int = 4000,
                  instructions: Optional[str] = None, retries: int = 2, reasoning_effort: Optional[str] = None,
                  timeout_s: Optional[float] = None) -> tuple[Any, list[str]]:
    """Search-backed structured answer. Returns (parsed_json, source_urls).
    ``reasoning_effort`` (high/xhigh/max) and ``timeout_s`` are for the deep
    "Research harder" pass; the nightly jobs leave them at the defaults."""
    sys_msg = (instructions or "You are a careful business researcher. Use web search. Never invent people, "
               "emails or phone numbers: only report what a page actually shows, and cite the page. "
               "When unsure, leave the field null.")
    prompt = f"{question}\n\nRespond with ONLY JSON matching this shape (no prose, no markdown):\n{schema_hint}"
    last: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            resp = _call(model=model or DEFAULT_MODEL, instructions=sys_msg, prompt=prompt, tools=[{"type": "web_search"}],
                         reasoning_effort=reasoning_effort, timeout_s=timeout_s)
            return _extract_json(resp["output_text"]), _sources(resp)
        except Exception as e:
            last = e
            if not _retryable(e):
                break
            time.sleep(2 * (attempt + 1))
    raise LLMError(f"research failed: {last}")


def complete(prompt: str, *, instructions: Optional[str] = None, model: Optional[str] = None,
             max_output_tokens: int = 2000, json_out: bool = False, retries: int = 1) -> Any:
    last: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            resp = _call(model=model or DEFAULT_MODEL, instructions=instructions or DEFAULT_INSTRUCTIONS, prompt=prompt)
            text = resp["output_text"]
            return _extract_json(text) if json_out else text
        except Exception as e:
            last = e
            if not _retryable(e):
                break
            time.sleep(2 * (attempt + 1))
    raise LLMError(f"completion failed: {last}")
