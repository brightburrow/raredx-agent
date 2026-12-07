#!/usr/bin/env python3
"""Local dashboard for the headless runner: start and stop runs, follow the live log, and see every
unit in state/run_log.jsonl with its tokens and cost.

    python3 scripts/dashboard.py            # then open http://127.0.0.1:8765

Standard library only. It listens on 127.0.0.1 and nowhere else, and it never talks to the desk itself:
"Start" launches scripts/run_raredx_cli.py, which keeps every rule it already enforces (owner approval in
state/config.json, the shared >= 3.5 s pacing in helper.py, one unit in hand at a time, the unit limit,
STOP / 410 handling). The dashboard adds one rule of its own: only one runner at a time, including runners
started from a terminal.

Stopping:
  - "Stop after this unit" writes state/stop_requested; the runner finishes the unit in hand and ends.
  - "Stop now" ends the runner and its model call, then hands back any unit still held through the paced
    `helper.py release` (reason `other`), so no lease is left to expire.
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
RUNNER_PY = os.path.join(SCRIPTS_DIR, "run_raredx_cli.py")
HELPER_PY = os.path.join(SCRIPTS_DIR, "helper.py")
PAGE_PATH = os.path.join(SCRIPTS_DIR, "dashboard.html")

KINDS = ("link", "extract", "review", "verify", "read")
LEVELS = ("warmup", "solid", "hard", "open")
MODELS = ("sonnet", "opus", "haiku")
BACKENDS = ("claude", "agy", "mtplx", "lmstudio")
LOCAL_BACKENDS = ("mtplx", "lmstudio")
EFFORTS = ("low", "medium", "high")
MAX_UNITS_CEILING = 50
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
    points_sent = 0.0
    submitted_cost = 0.0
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
        if a == "submitted":
            k["submitted"] += 1
            submitted_cost += c
            points_sent += _num(r["points"])
    for k in by_kind.values():
        k["cost_usd"] = round(k["cost_usd"], 4)
    sub = counts.get("submitted", 0)
    return {
        "units": sum(counts.values()),
        "actions": counts,
        "submitted": sub,
        "released": counts.get("released", 0),
        "cost_usd": round(cost, 4),
        "cost_per_submitted_usd": round(cost / sub, 4) if sub else None,
        "submitted_cost_usd": round(submitted_cost, 4),
        "tokens": tokens,
        "output_tokens": output,
        "cache_read_tokens": cache_read,
        "points_sent": points_sent,
        "by_kind": by_kind,
    }


# ----------------------------------------------------------------------------- config & routes

def config_view() -> dict:
    cfg = load_json(CONFIG_PATH, None)
    if not isinstance(cfg, dict):
        return {"exists": False, "owner_approved": False, "max_units_per_run": 5, "backend": "", "routes": {}}
    routes = {}
    backend = ""
    try:
        import run_raredx_cli as rc  # local import: it reads nothing at import time
        backend = rc.pick_backend("", cfg)
        routing = rc.routing_for_backend(cfg, backend)
        for k in KINDS:
            if backend in LOCAL_BACKENDS:
                # No request to the server here (this runs on every page refresh): an empty model is
                # the one the server has loaded, which the runner finds when it starts.
                m, e, p = rc.local_llm.resolve_local_route(routing, k, "", "", "")
                m = m or "loaded model"
            else:
                m, e, p = rc.resolve_route(routing, k, "", "", str(cfg.get("pnp_model") or ""),
                                           effort_in_pnp=backend != "claude")
            routes[k] = {"model": m, "effort": e, "pnp_model": p}
    except Exception as exc:  # noqa: BLE001 - the page still works without the routes
        routes = {"error": str(exc)[:200]}
    return {
        "exists": True,
        "owner_approved": bool(cfg.get("owner_approved")),
        "max_units_per_run": int(cfg.get("max_units_per_run") or 5),
        "backend": backend,
        "routes": routes,
    }


def route_pnp_model(kind: str) -> str:
    """The PNP_MODEL a release of a held unit of this kind should report (the model that would read it)."""
    view = config_view()
    routes = view.get("routes") or {}
    r = routes.get(kind) or routes.get("extract") or {}
    return r.get("pnp_model") or ("unknown" if view.get("backend") in LOCAL_BACKENDS else "claude-sonnet-5-5")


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
    pids = []
    for ln in out.splitlines():
        ln = ln.strip()
        m = re.match(r"(\d+)\s+(.*)", ln)
        if not m:
            continue
        pid, cmd = int(m.group(1)), m.group(2)
        if pid in exclude or pid == os.getpid():
            continue
        if "run_raredx_cli.py" in cmd and "--dry-run" not in cmd:
            pids.append(pid)
    return pids


def held_units() -> list:
    """Units held now (local files only; this sends nothing to the desk)."""
    try:
        res = subprocess.run([sys.executable, HELPER_PY, "held"], cwd=WORKSPACE, capture_output=True,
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
            rows.append(row)
    return rows


def build_command(opts: dict, cfg_cap: int, cfg_backend: str = "") -> list:
    """Validate the form and turn it into run_raredx_cli.py arguments. Raises ValueError on bad input.

    cfg_backend is the backend state/config.json picks, used when the form leaves the backend to the config."""
    try:
        raw = opts.get("max_units")
        n = int(cfg_cap if raw is None or raw == "" else raw)
    except (TypeError, ValueError):
        raise ValueError("Units must be a whole number.")
    if not 1 <= n <= MAX_UNITS_CEILING:
        raise ValueError(f"Units must be between 1 and {MAX_UNITS_CEILING}.")
    cmd = [sys.executable, "-u", RUNNER_PY, "--max-units", str(n)]
    backend = (opts.get("backend") or "").strip().lower()
    if backend:
        if backend not in BACKENDS:
            raise ValueError("Unknown backend.")
        cmd += ["--backend", backend]
    kind = (opts.get("kind") or "").strip().lower()
    if kind:
        if kind not in KINDS:
            raise ValueError("Unknown unit kind.")
        cmd += ["--kind", kind]
    level = (opts.get("level") or "").strip().lower()
    if level:
        if level not in LEVELS:
            raise ValueError("Unknown level.")
        cmd += ["--level", level]
    model = (opts.get("model") or "").strip().lower()
    if model:
        if model not in MODELS:
            raise ValueError("Unknown model.")
        if (backend or cfg_backend) in LOCAL_BACKENDS:
            raise ValueError("The model choice is for Claude. A local server uses the model it has loaded "
                             "(or local_servers in state/config.json).")
        cmd += ["--model", model]
    effort = (opts.get("effort") or "").strip().lower()
    if effort:
        if effort not in EFFORTS:
            raise ValueError("Unknown effort.")
        cmd += ["--effort", effort]
    if opts.get("archive"):
        cmd += ["--archive", "--archive-tag", "dashboard"]
    return cmd


class Runner:
    """At most one run_raredx_cli.py process, started and watched by this dashboard."""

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
                                   f"(pid {', '.join(map(str, others))}). Only one runner may hold units at a time.")
            cfg = config_view()
            if not cfg["exists"]:
                raise RuntimeError("state/config.json is missing. Copy state/config.example.json first.")
            if not cfg["owner_approved"]:
                raise RuntimeError("owner_approved is false in state/config.json, so the runner will not take units.")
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
            self.stopping = ""
            self.note = ""
            self.current = {
                "id": run_id,
                "pid": self.proc.pid,
                "started_at": now_iso(),
                "ended_at": None,
                "exit_code": None,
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
            self.note = "The run will end after the unit in hand."
            return self.note

    def stop_now(self) -> str:
        with self.lock:
            pid = self.live_pid()
            if not pid:
                raise RuntimeError("Nothing is running.")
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
        released = release_held(note="dashboard_stop_now")
        self.note = ("Stopped. " + (f"Released {', '.join(released)}." if released else "No unit was held."))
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


def release_held(note: str) -> list:
    """Hand back every unit still held, through helper.py (paced; logged in state/run_log.jsonl)."""
    done = []
    for row in held_units():
        uid = row["id"]
        kind = row.get("kind") or "extract"
        res = subprocess.run([sys.executable, HELPER_PY, "release", uid, "other", "--model", route_pnp_model(kind),
                              "--note", note], cwd=WORKSPACE, capture_output=True, text=True, timeout=180)
        if res.returncode in (0, 3):
            done.append(uid)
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
        if ln.startswith("Finished run") or ln.startswith("Refusing") or ln.startswith("Stopping:") \
                or ln.startswith("Error:") or "failed" in ln:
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
    ap = argparse.ArgumentParser(description="Local dashboard for scripts/run_raredx_cli.py (127.0.0.1 only)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--open", action="store_true", help="Open the page in the default browser")
    args = ap.parse_args()
    return serve(args.port, args.open)


if __name__ == "__main__":
    sys.exit(main())
