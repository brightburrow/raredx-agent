#!/usr/bin/env python3
"""Local model servers (MTPLX, LM Studio) as claim readers for run_og_claims.py.

Both servers speak the OpenAI Chat Completions API (MTPLX on 127.0.0.1:8000/v1, LM Studio on
127.0.0.1:1234/v1). The reader gets one plain chat turn with no tools and answers in text with a
quote-only JSON draft; the runner builds, checks and hands in the answer. Standard library only.
"""

import ipaddress
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

PRESETS = {
    "mtplx": {
        "label": "MTPLX",
        "base_url": "http://127.0.0.1:8000/v1",
        # MTPLX serves one chat model and answers with it whatever model name a request carries.
        "model": "mtplx",
        "start_hint": "Start it with `mtplx serve --port 8000` (install: `brew install youssofal/mtplx/mtplx` "
                      "or `python3 -m pip install -U mtplx`).",
    },
    "lmstudio": {
        "label": "LM Studio",
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "",  # empty = the loaded model, found at startup
        "start_hint": "Start the server in LM Studio (Developer tab) or with `lms server start`, and load a model "
                      "with enough context, e.g. `lms load <model> --context-length 65536`.",
    },
}
LOCAL_BACKENDS = tuple(PRESETS)

DEFAULT_MAX_TOKENS = 16384
# The runner also cuts each reader turn to the lease left (rd leases are about 10 minutes).
REQUEST_TIMEOUT_CAP_S = 840

# A model label keeps only these characters, then 40 of them
_PNP_DROP = re.compile(r"[^A-Za-z0-9._-]")

class LocalServerError(Exception):
    def __init__(self, message: str, status: int = 0, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


class AmbiguousModel(LocalServerError):
    """More than one chat model is loaded, so the one to use (and report as OG_MODEL) must be named."""

    def __init__(self, candidates: list):
        super().__init__("several chat models are loaded: " + ", ".join(candidates))
        self.candidates = list(candidates)


# ----------------------------------------------------------------------------- config

def server_settings(cfg: dict, backend: str) -> dict:
    """The preset for this backend, overlaid with state/config.json `local_servers.<backend>`."""
    preset = PRESETS[backend]
    over = ((cfg or {}).get("local_servers") or {}).get(backend) or {}
    out = {
        "base_url": str(over.get("base_url") or preset["base_url"]).rstrip("/"),
        "model": str(over.get("model") if over.get("model") is not None else preset["model"]).strip(),
        "pnp_model": str(over.get("pnp_model") or "").strip(),
        "effort": str(over.get("effort") or "").strip(),
        "max_tokens": int(over.get("max_tokens") or DEFAULT_MAX_TOKENS),
        "temperature": over.get("temperature"),
        "api_key_env": str(over.get("api_key_env") or "").strip(),
    }
    return out


def clean_pnp_model(name: str) -> str:
    """A model label (OG_MODEL) from a served model id: no publisher prefix, no `mtplx-`, only safe characters.

    `qwen/qwen3.6-27b` -> `qwen3.6-27b`; `mtplx-qwen38-27b-optimized-speed` -> `qwen38-27b-optimized-speed`.
    """
    n = (name or "").strip().rsplit("/", 1)[-1].lower()
    if n.startswith("mtplx-"):
        n = n[len("mtplx-"):]
    n = _PNP_DROP.sub("", n)[:40]
    return n


# ----------------------------------------------------------------------------- HTTP

def _is_loopback(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _opener(url: str):
    # A local server must not go through an HTTP(S)_PROXY from the environment
    if _is_loopback(url):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def api_key_for(settings: dict) -> str:
    env = settings.get("api_key_env") or "RAREDX_LOCAL_API_KEY"
    return os.environ.get(env, "")


def http_json(url: str, payload=None, api_key: str = "", timeout: float = 30.0) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    # Localhost needs no key; servers that insist on one accept any non-empty string.
    req.add_header("Authorization", f"Bearer {api_key or 'local'}")
    try:
        with _opener(url).open(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace") if exc.fp else ""
        raise LocalServerError(f"HTTP {exc.code} from {url}: {body[:300]}", exc.code, body) from None
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, TimeoutError) or "timed out" in str(reason):
            raise LocalServerError(f"timeout after {int(timeout)}s waiting for {url}", 0, "timeout") from None
        raise LocalServerError(f"cannot reach {url}: {reason}") from None
    try:
        return json.loads(body)
    except ValueError:
        raise LocalServerError(f"not JSON from {url}: {body[:200]}") from None


def list_models(base_url: str, api_key: str = "", timeout: float = 5.0) -> list:
    out = http_json(f"{base_url}/models", api_key=api_key, timeout=timeout)
    return [str(m.get("id")) for m in (out.get("data") or []) if isinstance(m, dict) and m.get("id")]


def detect_served_model(backend: str, base_url: str, api_key: str = "", timeout: float = 5.0) -> str:
    """The chat model the server has loaded, or ''.

    Raises LocalServerError when the server is down, and AmbiguousModel when LM Studio has several chat
    models loaded (a small helper model can sit beside the big one), since guessing would misreport OG_MODEL.
    """
    if backend == "lmstudio":
        # LM Studio lists every downloaded model at /v1/models; its REST API says which ones are loaded.
        root = base_url[:-3] if base_url.endswith("/v1") else base_url
        try:
            out = http_json(f"{root}/api/v0/models", api_key=api_key, timeout=timeout)
            loaded = [str(m.get("id")) for m in out.get("data") or []
                      if isinstance(m, dict) and m.get("id") and m.get("state") == "loaded"
                      and m.get("type") in ("llm", "vlm")]
            if len(loaded) > 1:
                raise AmbiguousModel(loaded)
            if loaded:
                return loaded[0]
        except AmbiguousModel:
            raise
        except LocalServerError as exc:
            if not exc.status:
                raise
    ids = list_models(base_url, api_key, timeout)
    return ids[0] if ids else ""


# ----------------------------------------------------------------------------- the chat turn

_THINK = re.compile(r"<think>.*?</think>", re.S)


def strip_thinking(text: str) -> str:
    text = _THINK.sub("", text or "")
    if "</think>" in text:  # an opening tag the template already sent
        text = text.split("</think>", 1)[1]
    return text.strip()


def extract_json_object(text: str):
    """The first JSON object in a reply (fenced or bare)."""
    t = text or ""
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", t, re.S)
    candidates = [fence.group(1)] if fence else []
    start = t.find("{")
    if start >= 0:
        candidates.append(t[start:t.rfind("}") + 1])
    for c in candidates:
        try:
            obj = json.loads(c)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def add_usage(acc: dict, usage: dict, served: str = "") -> dict:
    """Map an OpenAI-style usage block onto the run_log keys (local runs cost nothing: cost_usd 0)."""
    acc = dict(acc or {})
    u = usage or {}
    prompt = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
    details = u.get("prompt_tokens_details") or {}
    cached = int((details.get("cached_tokens") if isinstance(details, dict) else 0) or u.get("cached_tokens") or 0)
    cached = min(cached, prompt)
    out = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
    acc["input_tokens"] = acc.get("input_tokens", 0) + prompt - cached
    acc["cache_read_tokens"] = acc.get("cache_read_tokens", 0) + cached
    acc["cache_creation_tokens"] = acc.get("cache_creation_tokens", 0)
    acc["output_tokens"] = acc.get("output_tokens", 0) + out
    acc["total_tokens"] = acc.get("total_tokens", 0) + prompt + out
    acc["cost_usd"] = 0.0
    acc["num_turns"] = acc.get("num_turns", 0) + 1
    if served:
        acc["models"] = sorted(set(acc.get("models") or []) | {served})
    return acc


def chat(*, base_url: str, model: str, messages: list, effort: str = "", max_tokens: int = DEFAULT_MAX_TOKENS,
         temperature=None, api_key: str = "", timeout_s: float = 900.0) -> tuple:
    """One plain chat turn with no tools (the og claim reader answers in text).
    Returns (status, content, usage, messages): status SUCCESS, ERROR or TIMEOUT; messages has the reply appended."""
    messages = list(messages)
    send_effort = effort not in ("", "default")
    deadline = time.monotonic() + float(timeout_s)
    usage = {}
    for _ in range(2):
        left = deadline - time.monotonic()
        if left <= 1:
            return "TIMEOUT", "timeout", usage, messages
        payload = {"model": model or "local", "messages": messages, "max_tokens": int(max_tokens), "stream": False}
        if send_effort:
            payload["reasoning_effort"] = effort
        if temperature is not None:
            payload["temperature"] = temperature
        try:
            resp = http_json(f"{base_url}/chat/completions", payload, api_key, timeout=min(left, REQUEST_TIMEOUT_CAP_S))
        except LocalServerError as exc:
            if exc.status == 400 and send_effort and "reasoning" in (exc.body or "").lower():
                send_effort = False
                continue
            return ("TIMEOUT" if exc.body == "timeout" else "ERROR"), str(exc)[:300], usage, messages
        usage = add_usage(usage, resp.get("usage") or {}, str(resp.get("model") or ""))
        choices = resp.get("choices") or []
        msg = (choices[0].get("message") if choices and isinstance(choices[0], dict) else None) or {}
        content = strip_thinking(msg.get("content") or "")
        messages.append({"role": "assistant", "content": content})
        return "SUCCESS", content, usage, messages
    return "ERROR", "the server refused the request", usage, messages

