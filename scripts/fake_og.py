#!/usr/bin/env python3
"""A stand-in for og, for offline runs of the claim runner (scripts/og_kit.py). It never touches the network.

It answers the verbs the runner uses (version, status, next, wait, show, check, submit, drop) the way og 2.3.16 does with
--json: one JSON object on stdout, og's exit codes (1 check failed, 2 refused, 3 lease gone, 4 nothing to do).
Tasks come from the kit folder in $FAKE_OG_KIT:
  tasks/<task>.json     a take answer (task, lease, pack, closure_dir, file), served once each, in name order
  closure/<sha256>      the pinned sources
  claims/<id>.json      og show answers for the claims counter tasks ask about
It writes taken.json, checked/<task>.sha256, submitted/<task>.json and dropped.jsonl there.

`check` does what og's built-in check does for rd: the answer must fit its kind's schema (the copies in og_claim.py,
og_paper.py and og_counter.py, so it cannot catch a change on the hub) and every span must be the pinned source's bytes
at its offsets.
"""

import contextlib
import datetime
import hashlib
import json
import os
import sys
import time
import uuid
from typing import Any, Iterator, NoReturn, Sequence

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import og_claim  # noqa: E402
import og_counter  # noqa: E402
import og_paper  # noqa: E402

SCHEMAS = {"claim": og_claim.CLAIM_SCHEMA, "recheck": og_claim.CLAIM_SCHEMA, "paper": og_paper.PAPER_SCHEMA,
           "counter": og_counter.COUNTER_SCHEMA}

VERSION = "2.3.16-fake"


def out(obj: dict[str, Any], code: int = 0) -> NoReturn:
    print(json.dumps(obj, ensure_ascii=False))
    sys.exit(code)


def refuse(verb: str, code: str, exit_code: int, fact: str, fix: str = "") -> NoReturn:
    out({"ok": False, "verb": verb, "refused": code, "fact": fact, "fix": fix, "exit": exit_code}, exit_code)


def _load(path: str, default: Any) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save(path: str, obj: Any) -> None:
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
            f.flush()
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def _taken_lock(kit: str) -> Iterator[None]:
    lock_path = os.path.join(kit, ".taken.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def _flag_value(args: list, flag: str) -> str:
    if flag in args:
        i = args.index(flag)
        return args[i + 1] if i + 1 < len(args) else ""
    prefix = flag + "="
    for a in args:
        if a.startswith(prefix):
            return a[len(prefix):]
    return ""


def _is_expired(rec: dict, now: float = None) -> bool:
    if not isinstance(rec, dict):
        return False
    exp = rec.get("expires_at")
    if exp is None:
        return False
    now_s = time.time() if now is None else now
    if isinstance(exp, (int, float)) and not isinstance(exp, bool):
        return now_s >= float(exp)
    if isinstance(exp, str) and exp.strip():
        try:
            ts = datetime.datetime.fromisoformat(exp.strip().replace("Z", "+00:00")).timestamp()
            return now_s >= ts
        except ValueError:
            return False
    return False


def _grant_lease(kit: str, taken: dict, taken_path: str, task: str, take: dict, verb: str) -> dict:
    now_s = time.time()
    raw_lease = os.environ.get("FAKE_OG_LEASE_S")
    lease_s = int(raw_lease) if (raw_lease is not None and raw_lease != "") else 600  # rd's leases were about 600 s on 10 Dec
    expires_at = now_s + lease_s
    until = int(expires_at * 1000)
    take["closure_dir"] = os.path.join(kit, "closure")
    take["lease"] = {"until": until}
    take.setdefault("pack", {})["lease"] = {"until": until}
    taken[task] = {"model": os.environ.get("OG_MODEL", ""), "at": now_s, "expires_at": expires_at}
    _save(taken_path, taken)
    return dict(take, ok=True, verb=verb, cause="rd")


def main(argv: Sequence[str]) -> NoReturn:
    kit = os.environ.get("FAKE_OG_KIT", "")
    args = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--json" or a.startswith("--hub="):
            i += 1
            continue
        if a == "--hub":
            i += 2
            continue
        args.append(a)
        i += 1
    verb = args[0] if args else ""
    if verb == "version":
        out({"ok": True, "verb": "version", "version": VERSION})
    if not kit or not os.path.isdir(kit):
        refuse(verb, "not-signed-in", 2, "FAKE_OG_KIT names no kit folder")
    taken_path = os.path.join(kit, "taken.json")
    if verb == "status":
        with _taken_lock(kit):
            taken = _load(taken_path, {})
        active = [t for t, rec in taken.items() if not rec.get("done") and not _is_expired(rec)]
        off_kinds = [k.strip().lower() for k in os.environ.get("FAKE_OG_OFF_KINDS", "").split(",") if k.strip()]
        off_list = [{"cause": "rd", "switch": "kinds_off", "value": off_kinds}] if off_kinds else []
        out({"ok": True, "verb": "status", "tier": 1, "take_limit": 30, "leases": active,
             "switches": {"off": off_list}})
    if verb == "board":
        with _taken_lock(kit):
            taken = _load(taken_path, {})
        tasks_dir = os.path.join(kit, "tasks")
        tasks = sorted(f[:-5] for f in os.listdir(tasks_dir) if f.endswith(".json")) if os.path.isdir(tasks_dir) else []
        rows = []
        for t in tasks:
            take = _load(os.path.join(tasks_dir, t + ".json"), {})
            pack = take.get("pack") or {}
            rec = taken.get(t)
            taken_live = bool(rec) and not rec.get("done") and not _is_expired(rec)
            done = bool(rec) and bool(rec.get("done"))
            you = "held" if taken_live else ("done" if done else "takeable")
            rows.append({
                "id": t,
                "kind": pack.get("kind") or "claim",
                "price": pack.get("price", 3),
                "race": 3,
                "holders": 1 if done else 0,
                "dead_ends": 0,
                "you": you,
                "live": {"holders": 1 if done else 0, "leased": 1 if taken_live else 0, "full": done},
            })
        out({"ok": True, "verb": "board", "tasks": rows})
    if verb == "take":
        task = args[1] if len(args) > 1 else ""
        tpath = os.path.join(kit, "tasks", task + ".json")
        if not task or not os.path.isfile(tpath):
            refuse("take", "unknown-task", 2, "no such task")
        result = None
        with _taken_lock(kit):
            taken = _load(taken_path, {})
            if task in taken:
                refuse("take", "already-taken", 2, "this account already took that task")
            take = _load(tpath, {})
            result = _grant_lease(kit, taken, taken_path, task, take, "take")
        out(result)
    if verb in ("next", "wait"):
        want_kind = _flag_value(args, "--kind").strip().lower()
        want_level = _flag_value(args, "--level").strip()
        tasks_dir = os.path.join(kit, "tasks")
        tasks = sorted(f[:-5] for f in os.listdir(tasks_dir) if f.endswith(".json")) if os.path.isdir(tasks_dir) else []
        result = None
        with _taken_lock(kit):
            taken = _load(taken_path, {})
            for t in tasks:
                if t in taken:
                    continue
                take = _load(os.path.join(tasks_dir, t + ".json"), {})
                pack = take.get("pack") or {}
                kind = str(pack.get("kind") or "claim").lower()
                if want_kind and kind != want_kind:
                    continue
                if want_level and str(pack.get("level") or "") != want_level:
                    continue
                result = _grant_lease(kit, taken, taken_path, t, take, verb)
                break
        if result is not None:
            out(result)
        refuse(verb, "nothing-to-do", 4, "the board has no task for this account")
    if verb == "show":
        shown = _load(os.path.join(kit, "claims", (args[1] if len(args) > 1 else "") + ".json"), None)
        if shown is None:
            refuse("show", "unknown-task", 2, "no such task or finding")
        out(shown)
    if verb in ("check", "submit", "drop"):
        task = args[1] if len(args) > 1 else ""
        if verb == "drop":
            reason, line = "", ""
            if "--why" in args:
                i = args.index("--why")
                reason = args[i + 1] if i + 1 < len(args) else ""
                if i + 2 < len(args) and not args[i + 2].startswith("--"):
                    line = args[i + 2]
            rec = {"task": task, "why": line or reason, "model": os.environ.get("OG_MODEL", "")}
            if line:
                rec["reason"] = reason
            with _taken_lock(kit):
                taken = _load(taken_path, {})
                if task not in taken or taken[task].get("done") or _is_expired(taken[task]):
                    refuse(verb, "no-live-lease", 3, "this account holds no lease on that task")
                with open(os.path.join(kit, "dropped.jsonl"), "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec) + "\n")
                taken[task]["done"] = "dropped"
                taken[task]["done_at"] = time.time()
                _save(taken_path, taken)
            out({"ok": True, "verb": "drop", "task": task})
        if verb == "submit":
            with _taken_lock(kit):
                taken = _load(taken_path, {})
                if task not in taken or taken[task].get("done") or _is_expired(taken[task]):
                    refuse(verb, "no-live-lease", 3, "this account holds no lease on that task")
                path = args[2] if len(args) > 2 else ""
                try:
                    with open(path, "rb") as f:
                        data = f.read()
                except OSError:
                    refuse(verb, "no-file", 2, "no answer file at %s" % path)
                digest = hashlib.sha256(data).hexdigest()
                if _load(os.path.join(kit, "checked", task + ".json"), {}).get("sha256") != digest:
                    refuse("submit", "no-local-pass", 2, "these bytes have not passed og check")
                try:
                    submitted_answer = json.loads(data.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    refuse("submit", "check-failed", 1, "the file is not one JSON object")
                if isinstance(submitted_answer, dict) and sorted(submitted_answer) == ["answer", "salt", "task"]:
                    submitted_answer = submitted_answer["answer"]
                _save(os.path.join(kit, "submitted", task + ".json"),
                      {"answer": submitted_answer, "model": os.environ.get("OG_MODEL", "")})
                taken[task]["done"] = "submitted"
                taken[task]["done_at"] = time.time()
                _save(taken_path, taken)
            out({"ok": True, "verb": "submit", "task": task, "stage": "sealed"})
        with _taken_lock(kit):
            taken = _load(taken_path, {})
        if task not in taken or taken[task].get("done") or _is_expired(taken[task]):
            refuse(verb, "no-live-lease", 3, "this account holds no lease on that task")
        path = args[2] if len(args) > 2 else ""
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            refuse(verb, "no-file", 2, "no answer file at %s" % path)
        digest = hashlib.sha256(data).hexdigest()
        try:
            answer = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            refuse("check", "check-failed", 1, "the file is not one JSON object")
        if isinstance(answer, dict) and sorted(answer) == ["answer", "salt", "task"]:
            answer = answer["answer"]
        take = _load(os.path.join(kit, "tasks", task + ".json"), {})
        kind = (take.get("pack") or {}).get("kind") or "claim"
        if kind not in SCHEMAS:
            refuse("check", "check-failed", 1, f"unknown kind {kind}")
        bad = og_claim.schema_fails(SCHEMAS[kind], answer, "answer") if isinstance(answer, dict) else "not an object"
        if bad:
            refuse("check", "check-failed", 1, f"the answer does not fit the {kind} answer schema: " + bad)
        pin = ((take.get("pack") or {}).get("ask") or {}).get("payload", {}).get("source_sha256", "")
        try:
            with open(os.path.join(kit, "closure", pin.split(":", 1)[-1]), "rb") as f:
                source = f.read()
        except OSError:
            refuse("check", "check-failed", 1, "the pinned source could not be read")
        spans = list(answer.get("spans") or [])
        for p in answer.get("pairs") or []:
            spans += list(p.get("spans") or [])
        if isinstance(answer.get("direction"), dict) and isinstance(answer["direction"].get("span"), dict):
            spans.append(answer["direction"]["span"])
        for s in spans:
            a, e = s["start"], s["end"]
            if not (isinstance(a, int) and not isinstance(a, bool)
                    and isinstance(e, int) and not isinstance(e, bool)):
                refuse("check", "check-failed", 1, "span offsets must be integers")
            if a < 0 or e <= a or e > len(source):
                refuse("check", "check-failed", 1, "offsets %d..%d are outside the source (%d bytes)" % (a, e, len(source)))
            if source[a:e] != s["quote"].encode("utf-8"):
                refuse("check", "check-failed", 1, "the quote is not the source's bytes at %d..%d" % (a, e))
        _save(os.path.join(kit, "checked", task + ".json"), {"sha256": digest})
        out({"ok": True, "verb": "check", "task": task, "verdict": "pass"})
    refuse(verb, "unknown-verb", 2, "the fake og does not answer %r" % verb)


if __name__ == "__main__":
    main(sys.argv[1:])
