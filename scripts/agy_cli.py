"""Antigravity CLI (`agy -p`) for one headless reader turn, as the claim runner uses it.

The reader answers from the text in its prompt and needs no tools. agy has no flag that turns tools off, so the
turn runs:
  - in an empty folder outside the repo (no AGENTS.md or workspace files to read or change),
  - with `--sandbox` (terminal sandbox restrictions),
  - without `--dangerously-skip-permissions`, so a tool call waits for an approval that never comes in -p mode
    and the turn ends instead of acting.
agy has no system-prompt flag either: the reader note and the rubric go at the top of the first prompt. A repair turn
resumes the same conversation (`--conversation`), so the rubric is not sent twice.
Docs: https://antigravity.google/docs/cli/headless
"""

import json
import os
import re
import shutil
import subprocess

DEFAULT_MODEL = "gemini-4-hydrogen"
DEFAULT_EFFORT = "medium"
EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")
_EFFORT_SUFFIX_RE = re.compile(r"-(none|low|medium|high|xhigh|max)$", re.IGNORECASE)


def split_model_effort(model: str, effort: str = "") -> tuple:
    """Split an effort-suffixed agy model id (e.g. 'gemini-4-hydrogen-low') into (base_model, effort).

    An explicit effort overrides the suffix; when effort is empty, the suffix supplies it so
    `--model gemini-4-hydrogen-low` never inherits another effort or double-suffixes OG_MODEL.
    """
    m = (model or "").strip()
    e = (effort or "").strip().lower()
    hit = _EFFORT_SUFFIX_RE.search(m)
    if hit:
        base = m[:hit.start()]
        return base, (e or hit.group(1).lower())
    return m, e


def find_agy(given: str = "", workspace: str = "") -> str:
    """The agy to run: the given path, else agy on PATH, else <workspace>/state/bin/agy. '' when none."""
    cands = [given, shutil.which("agy") or ""]
    if workspace:
        cands.append(os.path.join(workspace, "state", "bin", "agy"))
    for c in cands:
        if c and (shutil.which(c) or (os.path.isfile(c) and os.access(c, os.X_OK))):
            return c
    return ""


def build_agy_cmd(agy_bin: str, prompt: str, model: str, effort: str, timeout_s: float, conv_id: str = "") -> list:
    base_model, eff = split_model_effort(model or DEFAULT_MODEL, effort)
    cmd = [agy_bin, "-p", prompt, "--model", base_model or DEFAULT_MODEL, "--output-format", "json",
           "--print-timeout", f"{max(1, int(timeout_s))}s", "--sandbox", "--disable-slash-commands"]
    if eff:
        cmd += ["--effort", eff]
    if conv_id:
        cmd += ["--conversation", conv_id]
    return cmd


def normalize_agy_usage(u: dict) -> dict:
    """agy's usage block onto the run_log keys the Claude reader uses."""
    if not isinstance(u, dict):
        return {}
    out = {}
    for src, dst in (("input_tokens", "input_tokens"), ("output_tokens", "output_tokens"),
                     ("thinking_tokens", "thinking_tokens"), ("cache_read_tokens", "cache_read_tokens"),
                     ("total_tokens", "total_tokens")):
        v = u.get(src)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[dst] = int(v)
    if "total_tokens" not in out and out:
        # agy's output_tokens already includes thinking_tokens; only fall back to thinking_tokens when output_tokens is absent
        out_tok = out.get("output_tokens") or out.get("thinking_tokens") or 0
        out["total_tokens"] = out.get("input_tokens", 0) + out_tok + out.get("cache_read_tokens", 0)
    return out


def merge_usage(a: dict, b: dict) -> dict:
    out = dict(a or {})
    for k, v in (b or {}).items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = out.get(k, 0) + v
    return out


def invoke_agy(agy_bin: str, prompt: str, model: str, effort: str, timeout_s: float, cwd: str,
               conv_id: str = "") -> tuple:
    """One headless turn. Returns (status, reply, usage, conversation_id); status is SUCCESS, ERROR or TIMEOUT."""
    cmd = build_agy_cmd(agy_bin, prompt, model, effort, timeout_s, conv_id)
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout_s + 30,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return "TIMEOUT", "timeout", {}, conv_id
    except OSError as e:
        return "ERROR", f"agy could not run: {e}", {}, conv_id
    try:
        env_out = json.loads(proc.stdout)
    except ValueError:
        return "ERROR", (proc.stderr or proc.stdout or "agy printed nothing").strip()[:300], {}, conv_id
    if not isinstance(env_out, dict):
        return "ERROR", (proc.stderr or proc.stdout or "agy printed non-object JSON").strip()[:300], {}, conv_id
    status = str(env_out.get("status") or "ERROR").upper()
    reply = str(env_out.get("response") or env_out.get("error") or "").strip()
    if status == "WAITING":  # it asked to use a tool: the reader has none, so this turn has no answer
        status, reply = "ERROR", "agy waited for a tool approval; the reader has no tools"
    if status == "SUCCESS" and proc.returncode != 0:
        status = "ERROR"
    out_status = status if status in ("SUCCESS", "TIMEOUT") else "ERROR"
    if out_status == "ERROR" and not reply:
        reply = (proc.stderr or f"agy exited with code {proc.returncode}").strip()[:300]
    return out_status, reply, normalize_agy_usage(env_out.get("usage")), \
        env_out.get("conversation_id") or conv_id
