#!/usr/bin/env python3
"""Headless Claude Code (`claude -p`) calls, shared by run_og_claims.py, og_kit.py and benchmark.py.

The claim reader runs with `--system-prompt` (reader note + rubric), `--tools ""` and
`--strict-mcp-config` in an empty folder, so a turn carries nothing but the task. The offline
kit's plain-agent baseline uses the same call with tools and permission rules.
"""

import json
import subprocess

MODEL_ALIASES = {
    "sonnet": "claude-sonnet-5-5",
    "opus": "claude-opus-5-5",
    "haiku": "claude-haiku-5-5",
}
EFFORTS = ("low", "medium", "high", "xhigh", "max")

SOLVER_TOOLS = "Bash,Read,Write,Edit,Glob,Grep"


def resolve_model(name: str) -> str:
    n = (name or "").strip()
    return MODEL_ALIASES.get(n.lower(), n)


def is_claude_model(name: str) -> bool:
    return resolve_model(name).startswith("claude-")


def build_claude_cmd(
    claude_bin: str,
    prompt: str,
    model: str,
    effort: str = "",
    system_append: str = "",
    allowed: list = None,
    disallowed: list = None,
    resume: str = "",
    tools: str = SOLVER_TOOLS,
    system_replace: str = "",
    bare_context: bool = False,
) -> list:
    # The prompt goes right after -p: --allowedTools/--disallowedTools take several values and would swallow it.
    cmd = [claude_bin, "-p", prompt, "--model", resolve_model(model), "--output-format", "json",
           "--permission-mode", "dontAsk"]
    if effort:
        cmd += ["--effort", effort]
    if tools is not None:
        cmd += ["--tools", tools]  # "" turns every built-in tool off
    if system_replace:
        # Replaces Claude Code's own system prompt (tool docs, coding guidance): a reader with no tools needs none of it.
        cmd += ["--system-prompt", system_replace]
    elif system_append:
        cmd += ["--append-system-prompt", system_append]
    if bare_context:
        # No MCP servers from user or project config: their tool lists would ride along in every turn.
        cmd += ["--strict-mcp-config"]
    if resume:
        cmd += ["--resume", resume]
    if allowed:
        cmd += ["--allowedTools", ",".join(allowed)]
    if disallowed:
        cmd += ["--disallowedTools", ",".join(disallowed)]
    return cmd


def normalize_claude_usage(env_out: dict) -> dict:
    """Map a `claude -p --output-format json` result onto the run_log usage keys.

    input_tokens counts every prompt token not read from cache (plain input plus cache writes),
    matching how benchmark.py prices `input_tokens` as uncached. Cache writes cost a little more
    than plain input on the API, so est. USD from benchmark.py is a slight underestimate; the
    exact figure is in cost_usd.
    """
    env_out = env_out or {}
    per_model = env_out.get("modelUsage") or {}
    plain = cache_read = cache_write = out = 0
    if isinstance(per_model, dict) and per_model:
        for mu in per_model.values():
            if not isinstance(mu, dict):
                continue
            plain += int(mu.get("inputTokens") or 0)
            cache_read += int(mu.get("cacheReadInputTokens") or 0)
            cache_write += int(mu.get("cacheCreationInputTokens") or 0)
            out += int(mu.get("outputTokens") or 0)
    else:
        u = env_out.get("usage") or {}
        plain = int(u.get("input_tokens") or 0)
        cache_read = int(u.get("cache_read_input_tokens") or 0)
        cache_write = int(u.get("cache_creation_input_tokens") or 0)
        out = int(u.get("output_tokens") or 0)
    usage = {
        "input_tokens": plain + cache_write,
        "cache_read_tokens": cache_read,
        "cache_creation_tokens": cache_write,
        "output_tokens": out,  # Claude reports thinking inside output_tokens
        "total_tokens": plain + cache_write + cache_read + out,
    }
    if isinstance(env_out.get("total_cost_usd"), (int, float)):
        usage["cost_usd"] = round(float(env_out["total_cost_usd"]), 6)
    if isinstance(env_out.get("num_turns"), int):
        usage["num_turns"] = env_out["num_turns"]
    if isinstance(per_model, dict) and per_model:
        usage["models"] = sorted(per_model)
    return usage


def merge_claude_usage(first: dict, second: dict) -> dict:
    """Combine the usage of a run and its --resume repair turn.

    `claude -p --resume` reports totals for the whole session, so a second report that is at least as
    large as the first on every counter already includes it and is kept as is. A smaller one can only
    be the new turn alone, and is added.
    """
    first, second = first or {}, second or {}
    if not first:
        return dict(second)
    if not second:
        return dict(first)
    keys = ("input_tokens", "cache_read_tokens", "output_tokens", "cost_usd")
    if all(float(second.get(k) or 0) >= float(first.get(k) or 0) for k in keys):
        return dict(second)
    out = {}
    for k in set(first) | set(second):
        a, b = first.get(k), second.get(k)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
            out[k] = round(a + b, 6) if isinstance(a, float) or isinstance(b, float) else a + b
        elif k == "models":
            out[k] = sorted(set(a or []) | set(b or []))
        else:
            out[k] = b if b is not None else a
    return out


def invoke_claude(
    claude_bin: str,
    prompt: str,
    model: str,
    effort: str,
    system_append: str,
    allowed: list,
    disallowed: list,
    cwd: str,
    timeout_s: float,
    resume: str = "",
    tools: str = SOLVER_TOOLS,
    system_replace: str = "",
    bare_context: bool = False,
) -> tuple:
    """Run one headless turn. Returns (status, reply, usage, session_id); status is SUCCESS, ERROR or TIMEOUT.
    tools="" runs the turn with no tools at all (a reader that answers in text). system_replace replaces Claude
    Code's system prompt instead of appending to it; bare_context drops MCP servers from the user's config."""
    cmd = build_claude_cmd(claude_bin, prompt, model, effort, system_append, allowed, disallowed, resume, tools,
                           system_replace, bare_context)
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return "TIMEOUT", "timeout", {}, resume
    except OSError as e:  # claude missing or not runnable: an error the runner can act on, not a crash mid-lease
        return "ERROR", f"claude could not run ({type(e).__name__})", {}, resume
    try:
        env_out = json.loads(proc.stdout)
    except ValueError:
        return "ERROR", (proc.stderr or proc.stdout).strip()[:300], {}, resume
    usage = normalize_claude_usage(env_out)
    ok = env_out.get("subtype") == "success" and not env_out.get("is_error")
    return ("SUCCESS" if ok else "ERROR"), str(env_out.get("result") or "").strip(), usage, env_out.get("session_id") or resume


def parse_timeout_s(value: str) -> float:
    """'15m' / '90s' / '1h' / '600' -> seconds."""
    v = str(value or "").strip().lower()
    mult = {"s": 1, "m": 60, "h": 3600}
    if v and v[-1] in mult:
        return float(v[:-1]) * mult[v[-1]]
    return float(v or 900)
