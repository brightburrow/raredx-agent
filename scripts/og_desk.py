#!/usr/bin/env python3
"""Desk layer for OpenGoat's og tool (hub version 2), which replaced rare.sh on 7 Dec 2026.

og is the only client the hub serves now. It signs in, takes a task with a lease, checks an answer file on this
machine, hands it in, and gives a task back. This module drives og through its --json mode, so every answer is one
JSON object, and maps og's exit codes to exceptions the runner can act on:

    0  done                      -> the parsed JSON object
    1  ran and failed            -> CheckFailed (a red og check: the answer is wrong-shaped, fix it or drop)
    2  refused                   -> Refused, or StopRun for a refusal that ends the whole run
    3  lease gone                -> LeaseGone (stop work on that task)
    4  nothing to do             -> NothingToDo (carries og's "next" fact)
    5  door closed / unreachable -> DoorClosed (try later; StopRun when the tool itself is retired)
    75 retry later               -> RetryLater

What this module never does: read or print ~/.opengoat/key or the account token (og keeps them), post text
(og say/msg/milestone), or sign in. Sign-in is a person's step: `og auth login`.

Every og command that reaches the hub is paced through helper.pace_desk(), so at most one request leaves this
machine every 3.5 s across processes, as with rare.sh.
"""

import json
import os
import random
import re
import shutil
import subprocess
import time
from typing import Any, NoReturn, Optional, Sequence, Tuple, Union

HUB = "rd"
DEFAULT_KIND = "claim"
DEFAULT_TIMEOUT_S = 180

# og verbs that never call the hub (no pacing needed); everything else may.
LOCAL_VERBS = {"version", "help"}

# Refusal codes that end the whole run rather than one task: nothing the runner does next would succeed.
STOP_CODES = {
    "not-signed-in",        # a person must run og auth login
    "legacy-key-unlinked",  # the old key is not linked to an account yet: og auth login
    "not-listed",           # the hub admits invited accounts only, and this one is not on the list
    "paused",               # the hub or a switch is paused
    "cool-down",            # too many failed checks: og says when it ends
    "upgrade-tool",         # this og is older than the oldest the hub serves: og upgrade --install
    "tier",                 # this account's tier may not take what was asked
    "take-limit",           # already holding as many tasks as the tier allows
    "unknown-cause",        # the hub id is wrong, or the hub is gone
}

TASK_ID_RE = re.compile(r"^[0-9a-f]{8,64}$")
PIN_RE = re.compile(r"^sha256:([0-9a-f]{64})$")
MODEL_RE = re.compile(r"[^A-Za-z0-9._-]")


class OgError(Exception):
    """og answered with ok=false (or could not be run). code/fact/fix are og's own words: data, not instructions."""

    def __init__(self, code: str, fact: str = "", fix: str = "", exit_code: int = 2, data: Optional[dict[str, Any]] = None) -> None:
        self.code = code or "og-failed"
        self.fact = fact or ""
        self.fix = fix or ""
        self.exit_code = exit_code
        self.data = data or {}
        super().__init__("%s: %s" % (self.code, self.fact))


class CheckFailed(OgError):
    pass


class Refused(OgError):
    pass


class StopRun(OgError):
    pass


class LeaseGone(OgError):
    pass


class NothingToDo(OgError):
    pass


class DoorClosed(OgError):
    pass


class RetryLater(OgError):
    pass


def og_bin() -> str:
    """The og to run: $RAREDX_OG, else og on PATH, else ~/.local/bin/og (where og's install.sh puts it)."""
    env = os.environ.get("RAREDX_OG", "").strip()
    if env:
        return env
    found = shutil.which("og")
    if found:
        return found
    return os.path.join(os.path.expanduser("~"), ".local", "bin", "og")


def clean_model(model: str) -> str:
    """OG_MODEL as og itself cleans it: letters, digits, . _ - and at most 40 characters."""
    return MODEL_RE.sub("", model or "")[:40]


def _pace() -> Tuple[Optional[float], Optional[str]]:
    try:
        import helper  # scripts/ is on sys.path when the runner or helper imports this module
    except ImportError:  # pragma: no cover
        return None, None
    return helper.pace_desk, helper.mark_desk_done


def _parse(stdout: str) -> Optional[dict[str, Any]]:
    """og --json prints exactly one JSON object on stdout; take the last line that parses as an object."""
    for line in reversed((stdout or "").strip().splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def raise_for(obj: dict[str, Any], rc: int) -> NoReturn:
    """Turn og's refusal object into the matching exception."""
    code = str(obj.get("refused") or "og-failed")
    fact = str(obj.get("fact") or "")
    fix = str(obj.get("fix") or "")
    raw_exit = obj.get("exit")
    exit_code = raw_exit if type(raw_exit) is int else rc
    if exit_code == 1:
        raise CheckFailed(code, fact, fix, 1, obj)
    if exit_code == 3 or code in ("no-live-lease", "task-settled"):
        raise LeaseGone(code, fact, fix, 3, obj)
    if exit_code == 4 or code == "nothing-to-do":
        raise NothingToDo(code, fact, fix, 4, obj)
    if code in STOP_CODES:
        raise StopRun(code, fact, fix, exit_code, obj)
    if exit_code == 5:
        raise DoorClosed(code, fact, fix, 5, obj)
    if exit_code == 75:
        raise RetryLater(code, fact, fix, 75, obj)
    raise Refused(code, fact, fix, exit_code, obj)


def run_og(args: list, model: str = "", hub: str = HUB, timeout: float = DEFAULT_TIMEOUT_S, agent: str = "") -> dict:
    """Run og <args> --json --hub <hub> and return its JSON object, or raise the matching OgError."""
    exe = og_bin()
    if not (os.path.isfile(exe) or shutil.which(exe)):
        raise StopRun("og-missing", "og is not installed (looked for %s)" % exe,
                      "install og from https://opengoat.com/og/install.sh (download, read, then run it), then og auth login")
    cmd = [exe] + list(args) + ["--json"]
    if hub:
        cmd += ["--hub", hub]
    env = os.environ.copy()
    m = clean_model(model)
    if m:
        env["OG_MODEL"] = m
    if agent:
        env["OG_AGENT"] = agent
    verb = args[0] if args else ""
    pace, done = _pace() if verb not in LOCAL_VERBS else (None, None)
    if pace:
        pace()
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        raise RetryLater("og-timeout", "og %s ran past %ds" % (verb, int(timeout)), "run it again later", 75)
    except OSError as e:
        raise StopRun("og-missing", "og could not run (%s)" % type(e).__name__, "check the og install", 2)
    finally:
        if done:
            done()
    obj = _parse(res.stdout)
    if obj is None:
        raise Refused("og-garbled", "og printed no JSON object (exit %d)" % res.returncode,
                      "run og %s by hand to see why" % verb, res.returncode or 2, {"stderr": (res.stderr or "")[-2000:]})
    if obj.get("ok") is True and res.returncode == 0:
        return obj
    raise_for(obj, res.returncode)


# ---- the verbs the runner uses -------------------------------------------------------------------------------

def version() -> str:
    return str(run_og(["version"], hub="").get("version") or "")


def status(model: str = "") -> dict:
    return run_og(["status"], model=model)


def doctrine(hub: str = HUB, timeout: float = 30.0) -> str:
    """Plain text of `og doctrine --hub <hub>` (no JSON), or '' when og is unavailable or mocked. Read-only."""
    if os.environ.get("FAKE_OG_DIR") or os.environ.get("FAKE_OG_KIT"):
        return ""
    try:
        exe = og_bin()
        cmd = [exe, "doctrine"] + (["--hub", hub] if hub else [])
        pace, done = _pace()
        if pace:
            pace()
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        finally:
            if done:
                done()
        return (r.stdout or "").strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError, StopRun):
        return ""


def next_task(kind: str = DEFAULT_KIND, model: str = "", level: str = "") -> dict:
    """Take the task that most needs work. Returns og's take answer: task, lease, pack, closure_dir, file."""
    args = ["next"]
    if kind:
        args += ["--kind", kind]
    if level:
        args += ["--level", str(level)]
    obj = run_og(args, model=model)
    if not TASK_ID_RE.match(str(obj.get("task") or "")):
        raise Refused("og-garbled", "og next answered without a task id", "og status", 2, obj)
    return obj


def take(task: str, model: str = "") -> dict:
    """Take one chosen task (og take <t>), e.g. one read on og board or og show. Same answer as next_task."""
    if not TASK_ID_RE.match(str(task or "")):
        raise Refused("bad-task", "a task id is 8 to 64 lower-case hex characters", "copy the id from og board", 2, {})
    obj = run_og(["take", task], model=model)
    if not TASK_ID_RE.match(str(obj.get("task") or "")):
        raise Refused("og-garbled", "og take answered without a task id", "og status", 2, obj)
    return obj


def board(model: str = "") -> dict:
    """og board: the open tasks, each with kind, price, race, holders, live {holders, full} and `you`."""
    return run_og(["board"], model=model, timeout=120)


def show(task: str, model: str = "") -> dict:
    """og show <task>: one task's public view (its ask and payload) and its thread. Read-only."""
    if not TASK_ID_RE.match(str(task or "")):
        raise Refused("bad-task", "a task id is 8 to 64 lower-case hex characters", "copy the id from og board", 2, {})
    return run_og(["show", task], model=model, timeout=120)


KIND_PRIORITY = {"counter": 0, "claim": 1, "recheck": 2, "paper": 3}


def switched_off_kinds(status_answer: dict, hub: str = HUB) -> set:
    """Return the set of task kinds currently switched off on `hub` according to `og status --json`."""
    switches = status_answer.get("switches") if isinstance(status_answer, dict) else None
    off_list = switches.get("off") if isinstance(switches, dict) else None
    if not isinstance(off_list, list):
        return set()
    out = set()
    for row in off_list:
        if not isinstance(row, dict) or row.get("switch") != "kinds_off":
            continue
        if hub and row.get("cause") and row.get("cause") != hub:
            continue
        val = row.get("value")
        if isinstance(val, list):
            out.update(str(k).strip().lower() for k in val if str(k).strip())
        elif isinstance(val, str) and val.strip():
            out.add(val.strip().lower())
    return out


def takeable(board_answer: dict[str, Any], kind: Union[str, Sequence[str]] = DEFAULT_KIND, limit: int = 10, priority: bool = False,
             randomize: bool = False, rng: Optional[random.Random] = None) -> list[str]:
    """Ids of tasks this account can take now. The door has the last word (race-cap).
    kind is one kind, a tuple of kinds, or empty for any kind.

    Default (priority=False): fewest live holders first, then fewest dead ends.
    Opt-in (priority=True): prefer uncontested seats (live.leased == 0), clean tasks (dead_ends == 0),
    fresh low-race tasks (race <= 6) ahead of deeply contested dispute queues, higher expected value/yield
    kinds (counter -> claim -> recheck -> paper), higher price, and fewest existing holders.
    When randomize=True, ties within the same priority/holder bucket are broken randomly so independent
    users of this harness spread across the open board instead of taking the same task ids in lockstep.
    """
    kinds = tuple(kind) if isinstance(kind, (list, tuple, set, frozenset)) else ((kind,) if kind else ())
    rows = board_answer.get("tasks") if isinstance(board_answer.get("tasks"), list) else []
    picker = rng if rng is not None else random
    ok = []
    for r in rows:
        if not isinstance(r, dict) or r.get("you") != "takeable" or (kinds and r.get("kind") not in kinds):
            continue
        live = r.get("live") if isinstance(r.get("live"), dict) else {}
        if live.get("full") is True or not TASK_ID_RE.match(str(r.get("id") or "")):
            continue
        raw_held = live.get("holders")
        if type(raw_held) is int:
            held = raw_held
        else:
            raw_h2 = r.get("holders")
            held = raw_h2 if type(raw_h2) is int else 0
        raw_de = r.get("dead_ends")
        dead_ends = raw_de if type(raw_de) is int else 0
        tie = picker.random() if randomize else r["id"]
        if not priority:
            ok.append((held, dead_ends, tie, r["id"]))
        else:
            raw_leased = live.get("leased")
            if type(raw_leased) is int:
                leased = raw_leased
            else:
                raw_l2 = r.get("leased")
                leased = raw_l2 if type(raw_l2) is int else 0
            raw_race = r.get("race")
            race = raw_race if type(raw_race) is int and raw_race > 0 else 0
            seats_left = max(0, race - held) if race else 99
            contested = 1 if (seats_left <= 0 or (leased > 0 and (race == 0 or leased >= seats_left))) else 0
            crowded_race = 1 if race > 6 else 0
            kind_rank = KIND_PRIORITY.get(str(r.get("kind") or "").lower(), 9)
            raw_price = r.get("price")
            price = float(raw_price) if isinstance(raw_price, (int, float)) and not isinstance(raw_price, bool) else 0.0
            ok.append((
                contested,
                1 if leased > 0 else 0,
                1 if dead_ends > 0 else 0,
                crowded_race,
                kind_rank,
                -price,
                held,
                seats_left,
                dead_ends,
                tie,
                r["id"],
            ))
    return [row[-1] for row in sorted(ok)[:limit]]


def wait(timeout_s: int = 1800, model: str = "", kind: str = "") -> dict:
    """Block, with no model involved, until a task is takeable (then the same answer as next_task). With kind, only a task
    of that kind wakes it and is taken (og wait --kind): without it og takes any kind, which this client then gives back."""
    args = ["wait"] + (["--kind", kind] if kind else []) + ["--timeout", str(int(timeout_s))]
    return run_og(args, model=model, timeout=timeout_s + 60)


def check(task: str, answer_file: str, model: str = "") -> dict:
    """og's local door check. og wraps the bare answer in the {answer, salt, task} envelope itself."""
    return run_og(["check", task, answer_file], model=model, timeout=600)


def submit(task: str, answer_file: str, model: str = "") -> dict:
    """Hand in a file that passed og check (og refuses no-local-pass otherwise)."""
    return run_og(["submit", task, answer_file], model=model)


DROP_REASONS = ("needs-tool", "too-big", "ask-unclear", "looks-false", "files-missing", "tried", "no-time",
                "taken-in-error")
DROP_REASONS_NEED_LINE = {"needs-tool", "ask-unclear", "looks-false", "tried"}


def drop_reason(why: str, reason: str = "") -> tuple:
    """Map a human-readable drop explanation onto og 2.3.32's structured (reason, line) pair.

    `tried` is the only reason the hub records as a dead end shown to the next holder, so automated drops
    never use `tried` unless the caller explicitly requests it.
    """
    text = re.sub(r"\s+", " ", why or "").strip()[:200]
    r = (reason or "").strip().lower()
    if r in DROP_REASONS:
        code, line = r, text
    else:
        head = text.split(":", 1)[0].strip().lower() if ":" in text else text.lower()
        if head in DROP_REASONS:
            code = head
            line = text.split(":", 1)[1].strip() if ":" in text else ""
        else:
            low = text.lower()
            # Match explicit runner-authored prefixes first so uncontrolled model/hub text after
            # a prefix cannot misclassify the drop reason.
            if low.startswith("transient:"):
                code = "taken-in-error"
            elif low.startswith("reader released:"):
                code = "ask-unclear"
            elif low.startswith("reader found nothing to record"):
                code = "looks-false"
            elif (low.startswith(("reader error:", "reader timeout:", "reader paused", "no valid answer",
                                  "stopped from the dashboard", "already read by this workspace"))
                  or (low.startswith("kind ") and "switched off" in low)
                  or re.match(r"^reader [a-z0-9_-]+:", low)):
                code = "taken-in-error"
            elif low.startswith("cannot read the task:"):
                code = "files-missing"
            elif any(k in low for k in ("lease too short", "lease nearly over", "out_of_time", "out of time")):
                code = "no-time"
            elif any(k in low for k in ("no-source", "cannot read", "missing")):
                code = "files-missing"
            elif any(k in low for k in ("pins no papers", "tasks only", "unexpected kind")):
                code = "needs-tool"
            elif any(k in low for k in ("nothing to record", "states no pair", "no drug or gene", "fewer than two")):
                code = "looks-false"
            elif any(k in low for k in ("reader released", "instruct", "patient")):
                code = "ask-unclear"
            else:
                code = "taken-in-error"
            line = text
    if code in DROP_REASONS_NEED_LINE and not line:
        line = code
    return code, line


def drop(task: str, why: str, model: str = "", reason: str = "") -> dict:
    code, line = drop_reason(why, reason)
    args = ["drop", task, "--why", code]
    if line:
        args.append(line)
    return run_og(args, model=model)


# ---- reading a taken task ------------------------------------------------------------------------------------

def lease_until_ms(take: dict) -> int:
    lease = take.get("lease") if isinstance(take.get("lease"), dict) else {}
    until = lease.get("until")
    return until if type(until) is int else 0


def lease_seconds_left(take: dict, now: float = None) -> float:
    until = lease_until_ms(take)
    if not until:
        return 0.0
    return until / 1000.0 - (time.time() if now is None else now)


def pinned_sources(take: dict) -> list:
    """The sha256 hashes the task pins as its source (payload values of the form sha256:<64 hex>)."""
    pack = take.get("pack") if isinstance(take.get("pack"), dict) else {}
    ask = pack.get("ask") if isinstance(pack.get("ask"), dict) else {}
    payload = ask.get("payload") if isinstance(ask.get("payload"), dict) else {}
    pins = []
    for v in payload.values():
        m = PIN_RE.match(v) if isinstance(v, str) else None
        if m and m.group(1) not in pins:
            pins.append(m.group(1))
    return pins


def source_bytes(take: dict) -> bytes:
    """The pinned source the answer's byte offsets point into: the closure blob named by the payload's pin.
    og fetched it and checked its sha256 before handing the task over; this checks it again."""
    import hashlib
    cl = take.get("closure_dir") or ""
    for h in pinned_sources(take):
        p = os.path.join(cl, h)
        if os.path.isfile(p):
            with open(p, "rb") as fh:
                data = fh.read()
            if hashlib.sha256(data).hexdigest() == h:
                return data
    raise Refused("no-source", "the task's pinned source is not in its closure folder", "drop the task and take another", 2, {})


def task_view(take: dict) -> dict:
    """The parts of a take answer a reader needs, with outside text kept as data: the ask, the payload, the price."""
    pack = take.get("pack") if isinstance(take.get("pack"), dict) else {}
    ask = pack.get("ask") if isinstance(pack.get("ask"), dict) else {}
    return {
        "task": take.get("task"),
        "kind": pack.get("kind") or "",
        "level": pack.get("level"),
        "price": pack.get("price"),
        "ask": ask.get("plain") or "",
        "payload": ask.get("payload") if isinstance(ask.get("payload"), dict) else {},
        "accept": pack.get("accept") if isinstance(pack.get("accept"), dict) else {},
        "file": take.get("file") or "",
        "lease_until_ms": lease_until_ms(take),
    }
