#!/usr/bin/env python3
"""Optional Gemini Web handoff backend for scripts/run_og_claims.py via the local `gemini-handoff` skill.

Offloads Gemini reading turns out of `agy` to Gemini Web through the locally installed `agy-gemini-handoff` CLI
(isolated Chrome profile over loopback CDP, zero Antigravity quota wait tokens). Strictly optional: if the skill
is not installed, other backends are unaffected and requesting `--backend gemini-handoff` exits cleanly before
taking any hub task.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agy_cli  # noqa: E402

DEFAULT_MODEL = "gemini-4-hydrogen"
DEFAULT_EFFORT = "medium"
DEFAULT_MODE = "chat"
DEFAULT_PORT = 9223

# Canonical raredx/OG model ids <-> Gemini Web model selector names
WEB_MODEL_MAP = {
    "gemini-4-hydrogen": "Hydrogen",
    "hydrogen": "Hydrogen",
    "gemini-4-neon": "Neon",
    "neon": "Neon",
    "gemini-4-carbon": "Carbon",
    "carbon": "Carbon",
}
CANONICAL_MODEL_MAP = {
    "hydrogen": "gemini-4-hydrogen",
    "gemini-4-hydrogen": "gemini-4-hydrogen",
    "neon": "gemini-4-neon",
    "gemini-4-neon": "gemini-4-neon",
    "carbon": "gemini-4-carbon",
    "gemini-4-carbon": "gemini-4-carbon",
}
VALID_THINKING = {"low", "medium", "high", "auto"}

# Exit codes documented by the gemini-handoff skill
EXIT_OK = 0
EXIT_ERROR = 2
EXIT_AUTH_OR_CAPTCHA = 10
EXIT_TASK_CONFIRM = 11
EXIT_RATE_LIMIT = 12
EXIT_SECRET_BLOCKED = 15

_SKILL_CLI_RE = re.compile(r"Local CLI:\*{0,2}\s*`([^`]+)`")


def _parse_cli_from_skill(skill_md: str) -> str:
    if not skill_md or not os.path.isfile(skill_md):
        return ""
    try:
        with open(skill_md, "r", encoding="utf-8", errors="replace") as f:
            text = f.read(16384)
    except OSError:
        return ""
    m = _SKILL_CLI_RE.search(text)
    if not m:
        return ""
    cand = os.path.expanduser(m.group(1).strip())
    return cand if os.path.isfile(cand) else ""


def find_gemini_handoff(explicit: str = "", workspace: str = "", home: str = "") -> str:
    """Locate the optional `agy-gemini-handoff` CLI script/binary, or '' if the skill is not installed."""
    home_dir = home or os.path.expanduser("~")
    candidates = [
        explicit,
        os.environ.get("AGY_GEMINI_HANDOFF_CLI", "").strip(),
        shutil.which("agy-gemini-handoff") or "",
        shutil.which("gemini_handoff.py") or "",
    ]
    # Check installed skill manifest(s) so any custom local skill path is discovered automatically
    skill_paths = [os.path.join(home_dir, ".agents", "skills", "gemini-handoff", "SKILL.md")]
    if workspace:
        skill_paths.append(os.path.join(workspace, ".agents", "skills", "gemini-handoff", "SKILL.md"))
    for sp in skill_paths:
        parsed = _parse_cli_from_skill(sp)
        if parsed:
            candidates.append(parsed)
    # Conventional scratch install path
    candidates.append(os.path.join(home_dir, ".gemini", "antigravity", "scratch",
                                   "agy-gemini-handoff", "scripts", "gemini_handoff.py"))
    for c in candidates:
        if not c:
            continue
        expanded = os.path.expanduser(c)
        if os.path.isfile(expanded):
            return expanded
        found = shutil.which(expanded)
        if found:
            return found
    return ""


def normalize_route(model: str = "", effort: str = "", mode: str = "", pnp_model: str = "") -> dict:
    """Normalize a gemini-handoff route into canonical model, Gemini Web model name, thinking effort, mode, and OG_MODEL."""
    raw_model = (model or DEFAULT_MODEL).strip()
    raw_effort = (effort or "").strip().lower()
    base, eff_from_name = agy_cli.split_model_effort(raw_model, raw_effort)
    base_low = (base or DEFAULT_MODEL).strip().lower()
    canonical = CANONICAL_MODEL_MAP.get(base_low, base or DEFAULT_MODEL)
    web_model = WEB_MODEL_MAP.get(base_low, WEB_MODEL_MAP.get(canonical.lower(), base or "Hydrogen"))
    eff_mode = (mode or DEFAULT_MODE).strip().lower()
    if eff_mode not in ("chat", "task"):
        eff_mode = DEFAULT_MODE
    if eff_mode == "task":
        # Task mode never sends --thinking; drop effort so pnp_model matches what Gemini Web actually runs.
        eff = ""
    else:
        eff = (eff_from_name or raw_effort or (DEFAULT_EFFORT if canonical == DEFAULT_MODEL else "")).lower()
        if eff and eff not in VALID_THINKING:
            raise ValueError(
                f"unsupported gemini-handoff effort {eff!r}; valid values: {', '.join(sorted(VALID_THINKING))}"
            )
    pnp = (pnp_model or "").strip() or (f"{canonical}-{eff}" if eff else canonical)
    return {
        "model": canonical,
        "web_model": web_model,
        "effort": eff,
        "mode": eff_mode,
        "pnp_model": pnp,
    }


def _cli_prefix(cli: str) -> list:
    if cli.endswith(".py"):
        return [sys.executable, cli]
    return [cli]


def _valid_port(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    try:
        p = int(value)
    except (TypeError, ValueError):
        return None
    return p if 1 <= p <= 65535 else None


def configured_port(explicit_port: Any = None, home: str = "") -> int:
    p = _valid_port(explicit_port)
    if p is not None:
        return p
    cfg_path = os.path.join(home or os.path.expanduser("~"), ".config", "agy-gemini-handoff", "config.json")
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            p = _valid_port(data.get("port"))
            if p is not None:
                return p
    except (OSError, ValueError, TypeError):
        pass
    return DEFAULT_PORT


def _parse_json_stdout(stdout: str) -> Optional[dict[str, Any]]:
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    # Fallback: locate last JSON object in stdout
    dec = json.JSONDecoder()
    idx = text.rfind("{")
    while idx >= 0:
        try:
            obj, _ = dec.raw_decode(text, idx)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        idx = text.rfind("{", 0, idx)
    return None


def doctor(cli: str, *, launch: bool = True, port: Optional[int] = None, timeout_s: float = 35.0) -> Tuple[bool, str, dict[str, Any]]:
    """Run `gemini_handoff.py doctor [--launch] --json`. Returns (ok, message, payload)."""
    cmd = _cli_prefix(cli) + ["doctor", "--json"]
    if launch:
        cmd.append("--launch")
    valid_p = _valid_port(port)
    if valid_p is not None:
        cmd += ["--port", str(valid_p)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return False, "gemini-handoff doctor timed out", {}
    except OSError as e:
        return False, f"gemini-handoff could not run: {e}", {}
    obj = _parse_json_stdout(proc.stdout) or {}
    if proc.returncode == 0 and obj.get("ok") is True and obj.get("signed_in") is not False and not obj.get("captcha_detected"):
        return True, str(obj.get("message") or "ready"), obj
    msg = str(obj.get("message") or obj.get("error") or proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
    return False, msg[:300], obj


def build_ask_cmd(cli: str, prompt_file: str, allowed_root: str, session: str, web_model: str,
                  effort: str = "medium", mode: str = "chat", timeout_s: float = 300.0,
                  new_tab: bool = False, port: Optional[int] = None, no_launch: bool = False) -> list[str]:
    """Build the `ask` command with fail-closed --allowed-root and --prompt-file."""
    cmd = _cli_prefix(cli) + [
        "ask",
        "--prompt-file", prompt_file,
        "--allowed-root", allowed_root,
        "--session", session,
        "--mode", mode,
        "--model", web_model,
        "--timeout", str(max(15, int(timeout_s))),
        "--no-notify",
        "--json",
    ]
    if mode == "chat" and effort in VALID_THINKING:
        cmd += ["--thinking", effort]
    if new_tab:
        cmd.append("--new-tab")
    valid_p = _valid_port(port)
    if valid_p is not None:
        cmd += ["--port", str(valid_p)]
    if no_launch:
        cmd.append("--no-launch")
    return cmd


def invoke_handoff(cli: str, prompt: str, cwd: str, session: str, route: dict[str, Any], timeout_s: float,
                   first: bool = True, port: Optional[int] = None, no_launch: bool = False) -> Tuple[str, str, dict[str, Any], str]:
    """Send one prompt through `agy-gemini-handoff ask`.

    Returns (status, reply, usage, meta):
      status: SUCCESS, TIMEOUT, HUMAN_GATE (sign-in/CAPTCHA/confirm/secret-blocked), RATE_LIMIT, or ERROR.
      meta: {"tab_id": ..., "thread_url": ..., "active_model": ..., "exit_code": ...}.
    """
    cwd = os.path.abspath(cwd)
    os.makedirs(cwd, mode=0o700, exist_ok=True)
    prompt_path = os.path.join(cwd, "prompt.md")
    fd = os.open(prompt_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write((prompt or "").encode("utf-8"))
    cmd = build_ask_cmd(
        cli=cli,
        prompt_file=prompt_path,
        allowed_root=cwd,
        session=session,
        web_model=route["web_model"],
        effort=route.get("effort") or "",
        mode=route.get("mode") or DEFAULT_MODE,
        timeout_s=timeout_s,
        new_tab=first,
        port=port,
        no_launch=no_launch,
    )
    try:
        proc = subprocess.run(cmd, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=max(30.0, float(timeout_s) + 30.0))
    except subprocess.TimeoutExpired:
        return "TIMEOUT", "gemini-handoff timed out", {}, {"exit_code": EXIT_ERROR}
    except OSError as e:
        return "ERROR", f"gemini-handoff could not run: {e}", {}, {"exit_code": EXIT_ERROR}

    obj = _parse_json_stdout(proc.stdout) or {}
    meta = {
        "tab_id": str(obj.get("tab_id") or ""),
        "thread_url": str(obj.get("thread_url") or ""),
        "active_model": str(obj.get("active_model") or route["web_model"]),
        "exit_code": proc.returncode,
        "elapsed_sec": obj.get("elapsed_sec"),
    }
    usage = {
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "cost_usd": 0.0,
        "num_turns": 1,
        "models": [route.get("pnp_model") or route["model"]],
    }
    if proc.returncode == EXIT_OK and obj.get("ok") is True:
        reply = str(obj.get("reply") or "").strip()
        if reply:
            return "SUCCESS", reply, usage, meta
        return "ERROR", "gemini-handoff returned an empty reply", usage, meta

    err = str(obj.get("error") or proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:300]
    if proc.returncode in (EXIT_AUTH_OR_CAPTCHA, EXIT_TASK_CONFIRM, EXIT_SECRET_BLOCKED):
        if proc.returncode == EXIT_SECRET_BLOCKED and "secret" not in err.lower():
            err = f"secret blocked: {err}"[:300]
        return "HUMAN_GATE", err, usage, meta
    if proc.returncode == EXIT_RATE_LIMIT:
        return "RATE_LIMIT", err, usage, meta
    if proc.returncode == EXIT_ERROR and "timeout" in err.lower():
        return "TIMEOUT", err, usage, meta
    return "ERROR", err, usage, meta


def reset_session(cli: str, session: str, port: Optional[int] = None) -> None:
    """Remove a finished session's saved tab binding (best effort)."""
    if not cli or not session:
        return
    cmd = _cli_prefix(cli) + ["reset", "--session", session]
    valid_p = _valid_port(port)
    if valid_p is not None:
        cmd += ["--port", str(valid_p)]
    try:
        subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10.0)
    except (OSError, subprocess.SubprocessError):
        pass


def close_tab_safe(port: int, tab_id: str) -> bool:
    """Close a finished Gemini tab over loopback CDP only when at least 2 Chrome page tabs exist."""
    cid = (tab_id or "").strip()
    valid_p = _valid_port(port)
    if not cid or valid_p is None:
        return False
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{valid_p}/json/list", timeout=2.0) as resp:
            targets = json.loads(resp.read().decode("utf-8", "replace"))
    except (OSError, ValueError, urllib.error.URLError):
        return False
    pages = [t for t in (targets if isinstance(targets, list) else []) if isinstance(t, dict) and t.get("type") == "page"]
    if len(pages) < 2:
        return False
    try:
        url = f"http://127.0.0.1:{valid_p}/json/close/{urllib.parse.quote(cid, safe='')}"
        with opener.open(url, timeout=2.0) as resp:
            return 200 <= int(getattr(resp, "status", 200)) < 300
    except (OSError, urllib.error.URLError):
        return False
