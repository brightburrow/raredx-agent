#!/usr/bin/env python3
"""Local dashboard for the claim runner (hub version 2, OpenGoat og): start and stop runs, follow the live log,
and see every task in state/run_log.jsonl with its tokens and cost.

    python3 scripts/dashboard.py            # then open http://127.0.0.1:8765

Standard library only. It listens on 127.0.0.1 and nowhere else, and it never talks to og itself:
"Start" launches scripts/run_og_claims.py (Claude, Gemini through agy, or a local MTPLX / LM Studio server),
which keeps every rule it already enforces (owner approval in state/config.json, the paced and logged og
wrappers in helper.py, one task in hand at a time, the task limit, og's stop answers). The dashboard adds one
rule of its own: only one runner at a time, including runners started from a terminal.

Stopping:
  - "Stop after this unit" writes state/stop_requested; the runner finishes the task in hand and ends.
  - "Stop now" ends the runner and its model call, then gives back any task still held through the paced
    `helper.py og-drop`, so no lease is left to run out.
"""

import argparse
import datetime
import glob
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
WORKSPACE = os.path.dirname(SCRIPTS_DIR)
STATE_DIR = os.path.join(WORKSPACE, "state")
RUN_LOG = os.path.join(STATE_DIR, "run_log.jsonl")
CONFIG_PATH = os.path.join(STATE_DIR, "config.json")
STOP_FILE = os.path.join(STATE_DIR, "stop_requested")
DASH_DIR = os.path.join(STATE_DIR, "dashboard")
RUNS_DIR = os.path.join(DASH_DIR, "runs")
RUNS_INDEX = os.path.join(DASH_DIR, "runs.json")
RUNNER_PY = os.path.join(SCRIPTS_DIR, "run_og_claims.py")
RUNNER_NAMES = ("run_og_claims.py", "run_raredx_cli.py")  # the old runner too: one runner at a time
HELPER_PY = os.path.join(SCRIPTS_DIR, "helper.py")
PAGE_PATH = os.path.join(SCRIPTS_DIR, "dashboard.html")

KINDS = ("claim", "recheck", "paper", "counter")
CLAUDE_MODELS = ("sonnet", "opus", "haiku")
AGY_MODELS = ("gemini-4-hydrogen", "gemini-4-neon")
HANDOFF_MODELS = ("gemini-4-hydrogen", "gemini-4-neon", "gemini-4-carbon")
MODELS = CLAUDE_MODELS  # kept for backwards compatibility
BACKENDS = ("claude", "agy", "gemini-handoff", "mtplx", "lmstudio")
LOCAL_BACKENDS = ("mtplx", "lmstudio")
EFFORTS = ("low", "medium", "high", "xhigh")
MAX_UNITS_CEILING = 500
MAX_WORKERS = 16
LOG_CHUNK = 64 * 1024

sys.path.insert(0, SCRIPTS_DIR)


# ----------------------------------------------------------------------------- files

def load_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1)
    os.replace(tmp, path)


def read_run_log(path: str = "") -> list:
    path = path or RUN_LOG
    rows = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    row = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        pass
    return rows


def _num(v) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0


def unit_rows(rows: list) -> list:
    """The run log as the table shows it: newest first, one flat row per logged outcome."""
    out = []
    for r in rows:
        u = r.get("usage") if isinstance(r.get("usage"), dict) else {}
        total = u.get("total_tokens")
        if not isinstance(total, (int, float)):
            total = sum(int(_num(u.get(k))) for k in ("input_tokens", "cache_read_tokens", "output_tokens"))
        out.append({
            "at": r.get("at", ""),
            "unit": r.get("unit", ""),
            "kind": r.get("kind", ""),
            "level": r.get("level", ""),
            "points": r.get("points", 0),
            "model": r.get("model", ""),
            "action": r.get("action", ""),
            "reason": r.get("reason", ""),
            "input_tokens": int(_num(u.get("input_tokens"))),
            "cache_read_tokens": int(_num(u.get("cache_read_tokens"))),
            "output_tokens": int(_num(u.get("output_tokens"))),
            "total_tokens": int(total),
            "cost_usd": round(_num(u.get("cost_usd")), 6) if "cost_usd" in u else None,
            "turns": u.get("num_turns"),
        })
    out.reverse()
    return out


def summarize(rows: list) -> dict:
    """Totals for the tiles. Cost is Claude Code's own figure (API list prices); on a subscription it
    measures how fast a run uses the plan's limits rather than money spent."""
    counts = {}
    cost = 0.0
    tokens = output = cache_read = 0
    by_kind = {}
    by_model = {}
    points_sent = 0.0
    submitted_cost = 0.0
    priced_sub = 0
    free_sub = 0
    for r in unit_rows(rows):
        a = r["action"] or "unknown"
        counts[a] = counts.get(a, 0) + 1
        c = r["cost_usd"] or 0.0
        cost += c
        tokens += r["total_tokens"]
        output += r["output_tokens"]
        cache_read += r["cache_read_tokens"]
        k = by_kind.setdefault(r["kind"] or "unknown", {"units": 0, "submitted": 0, "cost_usd": 0.0, "tokens": 0})
        k["units"] += 1
        k["cost_usd"] += c
        k["tokens"] += r["total_tokens"]
        m_key = r["model"] or "unknown"
        m = by_model.setdefault(m_key, {"units": 0, "submitted": 0, "cost_usd": 0.0, "tokens": 0})
        m["units"] += 1
        m["cost_usd"] += c
        m["tokens"] += r["total_tokens"]
        if a == "submitted":
            k["submitted"] += 1
            m["submitted"] += 1
            submitted_cost += c
            points_sent += _num(r["points"])
            if (r["cost_usd"] is not None and r["cost_usd"] > 0) or (
                r["cost_usd"] is None and m_key.startswith("claude-")
            ):
                priced_sub += 1
            else:
                free_sub += 1
    for k in by_kind.values():
        k["cost_usd"] = round(k["cost_usd"], 4)
    for m in by_model.values():
        m["cost_usd"] = round(m["cost_usd"], 4)
    sub = counts.get("submitted", 0)
    return {
        "units": sum(counts.values()),
        "actions": counts,
        "submitted": sub,
        "priced_submitted": priced_sub,
        "free_submitted": free_sub,
        "released": counts.get("released", 0),
        "cost_usd": round(cost, 4),
        "cost_per_submitted_usd": round(cost / sub, 4) if sub else None,
        "cost_per_priced_submitted_usd": round(cost / priced_sub, 4) if priced_sub else None,
        "submitted_cost_usd": round(submitted_cost, 4),
        "tokens": tokens,
        "output_tokens": output,
        "cache_read_tokens": cache_read,
        "points_sent": points_sent,
        "by_kind": by_kind,
        "by_model": by_model,
    }


# ----------------------------------------------------------------------------- config & routes

def config_view() -> dict:
    cfg = load_json(CONFIG_PATH, None)
    if not isinstance(cfg, dict):
        return {
            "exists": False, "owner_approved": False, "max_units_per_run": 5,
            "backend": "", "routes": {}, "all_routes": {}, "omit_note": False, "rubric_source": "",
        }
    routes = {}
    all_routes = {}
    backend = ""
    rubric_source = ""
    try:
        import og_kinds
        import run_og_claims as roc  # local import: it reads nothing at import time
        backend = roc.default_backend(cfg)
        for b in BACKENDS:
            r = roc.claim_route(cfg, b)  # no request to a local server here (this runs on every refresh)
            all_routes[b] = {
                "model": r.get("model") or "loaded model",
                "effort": r.get("effort") or "",
                "pnp_model": r.get("pnp_model") or "",
            }
        routes["claim"] = dict(all_routes[backend])
        rdir = str(cfg.get("rubric_dir") or "").strip()
        rpath = og_kinds.rubric_path("claim", rdir)
        if rpath:
            rel = os.path.relpath(rpath, WORKSPACE)
            rubric_source = rel if not rel.startswith("..") else rpath
        else:
            rubric_source = "minimal schema + doctrine fallback"
    except Exception as exc:  # noqa: BLE001 - the page still works without the routes
        routes = {"error": str(exc)[:200]}
    return {
        "exists": True,
        "owner_approved": bool(cfg.get("owner_approved")),
        "max_units_per_run": int(cfg.get("max_units_per_run") or 5),
        "backend": backend,
        "routes": routes,
        "all_routes": all_routes,
        "omit_note": bool(cfg.get("omit_note", False)),
        "rubric_source": rubric_source,
    }


def route_pnp_model(kind: str = "claim", backend: str = "") -> str:
    """The OG_MODEL a drop of a held task should report (the model that would read it)."""
    view = config_view()
    b = (backend or "").strip().lower() or view.get("backend") or ""
    r = (view.get("all_routes") or {}).get(b) or (view.get("routes") or {}).get("claim") or {}
    return r.get("pnp_model") or ("unknown" if b in LOCAL_BACKENDS else "claude-sonnet-5-5")


# ----------------------------------------------------------------------------- processes

def pid_alive(pid: int) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def external_runner_pids(exclude: set) -> list:
    """Runners started outside the dashboard (e.g. from a terminal) for this workspace."""
    try:
        out = subprocess.run(["ps", "-ax", "-o", "pid=,command="], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    ws_real = os.path.realpath(WORKSPACE)
    pids = []
    for ln in out.splitlines():
        ln = ln.strip()
        m = re.match(r"(\d+)\s+(.*)", ln)
        if not m:
            continue
        pid, cmd = int(m.group(1)), m.group(2)
        if pid in exclude or pid == os.getpid():
            continue
        if not any(n in cmd for n in RUNNER_NAMES) or "--dry-run" in cmd:
            continue
        # If the command names an absolute path to the runner script, only count runners belonging to this workspace
        path_match = re.search(r"(/[^\s]+/(?:run_og_claims|run_raredx_cli)\.py)", cmd)
        if path_match:
            script_ws = os.path.realpath(os.path.dirname(os.path.dirname(path_match.group(1))))
            if script_ws != ws_real:
                continue
        pids.append(pid)
    return pids


def held_units() -> list:
    """Claim tasks held now (local files only; this sends nothing to og)."""
    try:
        res = subprocess.run([sys.executable, HELPER_PY, "og-held", "--json"], cwd=WORKSPACE, capture_output=True,
                             text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for ln in res.stdout.splitlines():
        try:
            row = json.loads(ln)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("id"):
            row.setdefault("seconds_remaining", row.get("lease_s"))
            rows.append(row)
    return rows


def build_command(opts: dict, cfg_cap: int, cfg_backend: str = "") -> list:
    """Validate the form and turn it into run_og_claims.py arguments. Raises ValueError on bad input.

    cfg_backend is the backend state/config.json picks, used when the form leaves the backend to the config."""
    until_stop = bool(opts.get("until_stop"))
    if until_stop:
        cmd = [sys.executable, "-u", RUNNER_PY, "--until-stop"]
    else:
        raw = opts.get("max_units")
        if isinstance(raw, bool):
            raise ValueError("Tasks must be a whole number.")
        try:
            n = int(cfg_cap if raw is None or raw == "" else raw)
        except (TypeError, ValueError):
            raise ValueError("Tasks must be a whole number.")
        if not 1 <= n <= MAX_UNITS_CEILING:
            raise ValueError(f"Tasks must be between 1 and {MAX_UNITS_CEILING}.")
        cmd = [sys.executable, "-u", RUNNER_PY, "--max-units", str(n)]
    backend = (opts.get("backend") or "").strip().lower()
    if backend:
        if backend not in BACKENDS:
            raise ValueError("Unknown backend.")
        cmd += ["--backend", backend]
    eff_backend = backend or cfg_backend or "claude"
    model = (opts.get("model") or "").strip().lower()
    if model:
        if eff_backend == "claude":
            if model not in CLAUDE_MODELS:
                raise ValueError("Unknown Claude model.")
        elif eff_backend == "agy":
            if model not in AGY_MODELS:
                raise ValueError("Unknown Gemini model.")
        elif eff_backend == "gemini-handoff":
            if model not in HANDOFF_MODELS:
                raise ValueError("Unknown Gemini model.")
        else:
            raise ValueError("The model choice is for Claude or Gemini (agy / gemini-handoff). A local server uses the model it has "
                             "loaded (local_servers in state/config.json).")
        cmd += ["--model", model]
    effort = (opts.get("effort") or "").strip().lower()
    if effort:
        if effort not in EFFORTS:
            raise ValueError("Unknown effort.")
        cmd += ["--effort", effort]
    raw_kinds = opts.get("kinds")
    if raw_kinds:
        if isinstance(raw_kinds, str):
            picked = [k.strip().lower() for k in raw_kinds.split(",") if k.strip()]
        elif isinstance(raw_kinds, list):
            picked = [str(k).strip().lower() for k in raw_kinds if str(k).strip()]
        else:
            raise ValueError("Invalid kinds.")
        bad = [k for k in picked if k not in KINDS]
        if bad:
            raise ValueError(f"Unknown task kind: {', '.join(bad)}.")
        dedup = [k for k in KINDS if k in picked]
        if dedup and len(dedup) < len(KINDS):
            cmd += ["--kind", ",".join(dedup)]
    if opts.get("board_priority"):
        cmd.append("--board-priority")
    if opts.get("skip_switched_off"):
        cmd.append("--skip-switched-off")
    if opts.get("no_note"):
        cmd.append("--no-note")
    raw_workers = opts.get("workers")
    if raw_workers is not None and raw_workers != "":
        if isinstance(raw_workers, bool):
            raise ValueError(f"Workers must be between 1 and {MAX_WORKERS}.")
        try:
            w = int(raw_workers)
        except (TypeError, ValueError):
            raise ValueError(f"Workers must be between 1 and {MAX_WORKERS}.")
        if not 1 <= w <= MAX_WORKERS:
            raise ValueError(f"Workers must be between 1 and {MAX_WORKERS}.")
        if w > 1:
            cmd += ["--workers", str(w)]
    return cmd


class Runner:
    """At most one run_og_claims.py process, started and watched by this dashboard."""

    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.current = None  # the runs.json entry of the live run
        self.stopping = ""   # "", "graceful" or "now"
        self.note = ""       # last message about a stop or a release
        self._recover()

    # runs.json keeps the last 50 runs so the page can list them across restarts
    def _runs(self) -> list:
        runs = load_json(RUNS_INDEX, [])
        return runs if isinstance(runs, list) else []

    def _save_run(self, entry: dict) -> None:
        runs = [r for r in self._runs() if r.get("id") != entry.get("id")]
        runs.insert(0, entry)
        save_json(RUNS_INDEX, runs[:50])

    def _recover(self) -> None:
        """A run left marked live by an earlier dashboard: adopt it while its process lives, else close it."""
        for r in self._runs():
            if r.get("ended_at"):
                continue
            if pid_alive(int(r.get("pid") or 0)):
                self.current = r
            else:
                r["ended_at"] = r.get("ended_at") or now_iso()
                r["exit_code"] = r.get("exit_code")
                r["result"] = r.get("result") or last_result_line(r.get("log", ""))
                self._save_run(r)

    def runs(self) -> list:
        return self._runs()

    def live_pid(self) -> int:
        if self.proc is not None:
            return self.proc.pid if self.proc.poll() is None else 0
        if self.current and pid_alive(int(self.current.get("pid") or 0)):
            return int(self.current["pid"])
        return 0

    def start(self, opts: dict) -> dict:
        with self.lock:
            self._reap()
            if self.live_pid():
                raise RuntimeError("A run is already going. Stop it first.")
            others = external_runner_pids(exclude=set())
            if others:
                raise RuntimeError("A runner started outside the dashboard is still running "
                                   f"(pid {', '.join(map(str, others))}). Only one runner may hold tasks at a time.")
            cfg = config_view()
            if not cfg["exists"]:
                raise RuntimeError("state/config.json is missing. Copy state/config.example.json first.")
            if not cfg["owner_approved"]:
                raise RuntimeError("owner_approved is false in state/config.json, so the runner will not take tasks.")
            cmd = build_command(opts, cfg["max_units_per_run"], cfg.get("backend") or "")
            if os.path.isfile(STOP_FILE):
                os.remove(STOP_FILE)
            os.makedirs(RUNS_DIR, exist_ok=True)
            run_id = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
            log_path = os.path.join(RUNS_DIR, f"run-{run_id}.log")
            env = dict(os.environ)
            env["PYTHONUNBUFFERED"] = "1"
            local_bin = os.path.join(STATE_DIR, "bin")  # optional: a `claude` link for a GUI-launched dashboard
            if os.path.isdir(local_bin):
                env["PATH"] = local_bin + os.pathsep + env.get("PATH", "")
            logf = open(log_path, "ab")
            try:
                self.proc = subprocess.Popen(cmd, cwd=WORKSPACE, stdout=logf, stderr=subprocess.STDOUT,
                                             stdin=subprocess.DEVNULL, env=env, start_new_session=True)
            finally:
                logf.close()
            eff_backend = (opts.get("backend") or "").strip().lower() or cfg.get("backend") or "claude"
            self.stopping = ""
            self.note = ""
            self.current = {
                "id": run_id,
                "pid": self.proc.pid,
                "started_at": now_iso(),
                "ended_at": None,
                "exit_code": None,
                "backend": eff_backend,
                "args": [a for a in cmd[3:]],
                "log": os.path.relpath(log_path, WORKSPACE),
                "result": "",
            }
            self._save_run(self.current)
            threading.Thread(target=self._wait, args=(self.proc, self.current), daemon=True).start()
            return self.current

    def _wait(self, proc, entry) -> None:
        code = proc.wait()
        with self.lock:
            entry["ended_at"] = now_iso()
            entry["exit_code"] = code
            entry["result"] = last_result_line(entry.get("log", ""))
            if self.stopping == "now":
                entry["result"] = entry["result"] or "Stopped from the dashboard"
            self._save_run(entry)
            if self.proc is proc:
                self.proc = None
            if self.current is entry:
                self.current = None
            if os.path.isfile(STOP_FILE):
                os.remove(STOP_FILE)
            self.stopping = ""

    def _reap(self) -> None:
        if self.current and not self.proc and not pid_alive(int(self.current.get("pid") or 0)):
            self.current["ended_at"] = now_iso()
            self.current["result"] = last_result_line(self.current.get("log", ""))
            self._save_run(self.current)
            self.current = None

    def stop_graceful(self) -> str:
        with self.lock:
            # The stop file works for a runner started from a terminal too
            if not self.live_pid() and not external_runner_pids(exclude=set()):
                raise RuntimeError("Nothing is running.")
            os.makedirs(STATE_DIR, exist_ok=True)
            with open(STOP_FILE, "w", encoding="utf-8") as f:
                f.write(now_iso() + "\n")
            self.stopping = "graceful"
            self.note = "The run will end after the task in hand."
            return self.note

    def stop_now(self) -> str:
        with self.lock:
            pid = self.live_pid()
            if not pid:
                raise RuntimeError("Nothing is running.")
            active_backend = (self.current or {}).get("backend") or ""
            self.stopping = "now"
            try:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        for _ in range(50):
            if not pid_alive(pid):
                break
            time.sleep(0.2)
        else:
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            time.sleep(0.5)
        released = release_held(note="dashboard_stop_now", backend=active_backend)
        self.note = ("Stopped. " + (f"Gave back {', '.join(released)}." if released else "No task was held."))
        return self.note

    def status(self) -> dict:
        with self.lock:
            self._reap()
            pid = self.live_pid()
            others = external_runner_pids(exclude={pid} if pid else set())
            return {
                "running": bool(pid),
                "pid": pid or None,
                "run": self.current,
                "stopping": self.stopping if pid else "",
                "external_pids": others,
                "note": self.note,
            }


def release_held(note: str, backend: str = "") -> list:
    """Give back every claim task still held, through helper.py og-drop (paced; logged in state/run_log.jsonl)."""
    done = []
    pnp = route_pnp_model(backend=backend)
    for row in held_units():
        task = row["id"]
        res = subprocess.run([sys.executable, HELPER_PY, "og-drop", task, f"stopped from the dashboard ({note})",
                              "--model", pnp], cwd=WORKSPACE, capture_output=True, text=True, timeout=180)
        if res.returncode in (0, 3):
            done.append(task)
    return done


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def last_result_line(rel_log: str) -> str:
    path = os.path.join(WORKSPACE, rel_log) if rel_log else ""
    if not path or not os.path.isfile(path):
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - 8192))
            tail = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    for ln in reversed(tail):
        if ln.startswith(("{\"done\"", "Finished run", "Refusing", "Stopping:", "Stop requested", "Error:",
                          "og says stop", "og refused", "Nothing to do", "The door stayed closed")) or "failed" in ln:
            return ln.strip()[:200]
    return ""


def read_log(rel_log: str, offset: int) -> dict:
    """A chunk of a run's log from byte `offset` (the page polls with the returned next offset)."""
    path = os.path.realpath(os.path.join(WORKSPACE, rel_log or ""))
    if not path.startswith(os.path.realpath(RUNS_DIR) + os.sep) or not os.path.isfile(path):
        return {"text": "", "offset": 0, "size": 0}
    size = os.path.getsize(path)
    if offset < 0 or offset > size:
        offset = max(0, size - LOG_CHUNK)
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read(LOG_CHUNK)
    return {"text": data.decode("utf-8", "replace"), "offset": offset + len(data), "size": size}


# ----------------------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    runner = None  # set in serve()
    port = 0
    server_version = "raredx-dashboard"

    def log_message(self, fmt, *args):  # keep the terminal quiet; errors still print
        pass

    def _allowed_hosts(self) -> set:
        return {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}

    def _host_ok(self) -> bool:
        # Blocks DNS-rebinding: another site's name pointed at 127.0.0.1 arrives with its own Host header
        return (self.headers.get("Host") or "") in self._allowed_hosts()

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        return origin in {f"http://{h}" for h in self._allowed_hosts()}

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

    def _error(self, code: int, msg: str) -> None:
        self._json({"error": msg}, code)

    def do_GET(self):  # noqa: N802
        if not self._host_ok():
            return self._error(HTTPStatus.FORBIDDEN, "Host not allowed")
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if url.path in ("/", "/index.html"):
            try:
                with open(PAGE_PATH, "rb") as f:
                    page = f.read()
            except OSError:
                return self._error(HTTPStatus.NOT_FOUND, "dashboard.html missing")
            self.send_response(200)
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                             "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")
            return self._send_page(page)
        if url.path == "/api/status":
            return self._json({"runner": self.runner.status(), "config": config_view(), "held": held_units()})
        if url.path == "/api/units":
            rows = read_run_log()
            return self._json({"summary": summarize(rows), "units": unit_rows(rows)})
        if url.path == "/api/runs":
            return self._json({"runs": self.runner.runs()})
        if url.path == "/api/log":
            rel = (q.get("run") or [""])[0]
            if not rel:
                cur = self.runner.current or (self.runner.runs() or [{}])[0]
                rel = cur.get("log", "")
            else:
                match = [r for r in self.runner.runs() if r.get("id") == rel]
                rel = match[0].get("log", "") if match else ""
            try:
                offset = int((q.get("offset") or ["-1"])[0])
            except ValueError:
                offset = -1
            out = read_log(rel, offset)
            out["log"] = rel
            return self._json(out)
        return self._error(HTTPStatus.NOT_FOUND, "Not found")

    def _send_page(self, page: bytes) -> None:
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(page)

    def do_POST(self):  # noqa: N802
        if not self._host_ok() or not self._origin_ok():
            return self._error(HTTPStatus.FORBIDDEN, "Origin not allowed")
        # A JSON body forces a CORS preflight on cross-site requests, which this server never answers
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Send JSON")
        try:
            length = min(int(self.headers.get("Content-Length") or 0), 16384)
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._error(HTTPStatus.BAD_REQUEST, "Bad JSON")
        if not isinstance(body, dict):
            body = {}
        path = urlparse(self.path).path
        try:
            if path == "/api/start":
                return self._json({"ok": True, "run": self.runner.start(body)})
            if path == "/api/stop":
                if body.get("mode") == "now":
                    return self._json({"ok": True, "note": self.runner.stop_now()})
                return self._json({"ok": True, "note": self.runner.stop_graceful()})
        except (RuntimeError, ValueError) as exc:
            return self._error(HTTPStatus.CONFLICT, str(exc))
        return self._error(HTTPStatus.NOT_FOUND, "Not found")


def serve(port: int, open_browser: bool) -> int:
    Handler.runner = Runner()
    Handler.port = port
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.daemon_threads = True
    url = f"http://127.0.0.1:{port}"
    print(f"raredx dashboard on {url} (local only). Ctrl-C to quit; a running batch keeps going.")
    if open_browser:
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Local dashboard for scripts/run_og_claims.py (127.0.0.1 only)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--open", action="store_true", help="Open the page in the default browser")
    args = ap.parse_args()
    return serve(args.port, args.open)


if __name__ == "__main__":
    sys.exit(main())
