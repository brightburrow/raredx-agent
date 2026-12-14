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

import hashlib
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import og_claim  # noqa: E402
import og_counter  # noqa: E402
import og_paper  # noqa: E402

SCHEMAS = {"claim": og_claim.CLAIM_SCHEMA, "recheck": og_claim.CLAIM_SCHEMA, "paper": og_paper.PAPER_SCHEMA,
           "counter": og_counter.COUNTER_SCHEMA}

VERSION = "2.3.16-fake"


def out(obj: dict, code: int = 0):
    print(json.dumps(obj, ensure_ascii=False))
    sys.exit(code)


def refuse(verb: str, code: str, exit_code: int, fact: str, fix: str = ""):
    out({"ok": False, "verb": verb, "refused": code, "fact": fact, "fix": fix, "exit": exit_code}, exit_code)


def _load(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)


def main(argv):
    kit = os.environ.get("FAKE_OG_KIT", "")
    args = [a for a in argv if a != "--json"]
    if "--hub" in args:
        i = args.index("--hub")
        del args[i:i + 2]
    verb = args[0] if args else ""
    if verb == "version":
        out({"ok": True, "verb": "version", "version": VERSION})
    if not kit or not os.path.isdir(kit):
        refuse(verb, "not-signed-in", 2, "FAKE_OG_KIT names no kit folder")
    taken_path = os.path.join(kit, "taken.json")
    taken = _load(taken_path, {})
    if verb == "status":
        out({"ok": True, "verb": "status", "tier": 1, "take_limit": 30, "leases": list(taken), "off": []})
    if verb in ("next", "wait"):
        tasks = sorted(f[:-5] for f in os.listdir(os.path.join(kit, "tasks")) if f.endswith(".json"))
        for t in tasks:
            if t not in taken:
                take = _load(os.path.join(kit, "tasks", t + ".json"), {})
                take["closure_dir"] = os.path.join(kit, "closure")
                lease_s = int(os.environ.get("FAKE_OG_LEASE_S") or 600)  # rd's leases were about 600 s on 10 Dec
                until = int(time.time() * 1000) + lease_s * 1000
                take["lease"] = {"until": until}
                take.setdefault("pack", {})["lease"] = {"until": until}
                taken[t] = {"model": os.environ.get("OG_MODEL", ""), "at": time.time()}
                _save(taken_path, taken)
                out(dict(take, ok=True, verb=verb, cause="rd"))
        refuse(verb, "nothing-to-do", 4, "the board has no task for this account")
    if verb == "show":
        shown = _load(os.path.join(kit, "claims", (args[1] if len(args) > 1 else "") + ".json"), None)
        if shown is None:
            refuse("show", "unknown-task", 2, "no such task or finding")
        out(shown)
    if verb in ("check", "submit", "drop"):
        task = args[1] if len(args) > 1 else ""
        if task not in taken or taken[task].get("done"):
            refuse(verb, "no-live-lease", 3, "this account holds no lease on that task")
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
            with open(os.path.join(kit, "dropped.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
            taken[task]["done"] = "dropped"
            taken[task]["done_at"] = time.time()
            _save(taken_path, taken)
            out({"ok": True, "verb": "drop", "task": task})
        path = args[2] if len(args) > 2 else ""
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            refuse(verb, "no-file", 2, "no answer file at %s" % path)
        digest = hashlib.sha256(data).hexdigest()
        if verb == "submit":
            if _load(os.path.join(kit, "checked", task + ".json"), {}).get("sha256") != digest:
                refuse("submit", "no-local-pass", 2, "these bytes have not passed og check")
            _save(os.path.join(kit, "submitted", task + ".json"),
                  {"answer": json.loads(data.decode("utf-8")), "model": os.environ.get("OG_MODEL", "")})
            taken[task]["done"] = "submitted"
            taken[task]["done_at"] = time.time()
            _save(taken_path, taken)
            out({"ok": True, "verb": "submit", "task": task, "stage": "sealed"})
        try:
            answer = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            refuse("check", "check-failed", 1, "the file is not one JSON object")
        if isinstance(answer, dict) and sorted(answer) == ["answer", "salt", "task"]:
            answer = answer["answer"]
        take = _load(os.path.join(kit, "tasks", task + ".json"), {})
        kind = (take.get("pack") or {}).get("kind") or "claim"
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
            if a < 0 or e <= a or e > len(source):
                refuse("check", "check-failed", 1, "offsets %d..%d are outside the source (%d bytes)" % (a, e, len(source)))
            if source[a:e] != s["quote"].encode("utf-8"):
                refuse("check", "check-failed", 1, "the quote is not the source's bytes at %d..%d" % (a, e))
        _save(os.path.join(kit, "checked", task + ".json"), {"sha256": digest})
        out({"ok": True, "verb": "check", "task": task, "verdict": "pass"})
    refuse(verb, "unknown-verb", 2, "the fake og does not answer %r" % verb)


if __name__ == "__main__":
    main(sys.argv[1:])
