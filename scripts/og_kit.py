#!/usr/bin/env python3
"""Offline test kit for claim tasks: the real claim runner against a fake og, scored against hand-made gold answers.

    python3 scripts/og_kit.py run [--backend claude|mtplx|lmstudio] [--model M] [--effort E] [--only id,id]
    python3 scripts/og_kit.py demo [--workdir PATH]
    python3 scripts/og_kit.py plain --doctrine <rd INDEX file> [--model M] [--effort E]
    python3 scripts/og_kit.py score <workdir>

`run` builds a kit folder from kit/og_claims/fixtures.json (pinned sources, take answers), points the runner at
scripts/fake_og.py, and runs scripts/run_og_claims.py in this process with its own state folder, so nothing touches
opengoat.com, ~/.opengoat or the real state/run_log.jsonl. The reader model is real (it costs tokens or local time).
`plain` is the baseline for token tests: ONE plain Claude Code agent (Sonnet 5.5 medium by default) gets only what
og serves a newcomer (the rd rules, the claim answer schema as cause.json gives it) and an `og` on PATH that is the
fake og, and works all the kit's tasks itself, with no helper, rubric or answer builder.
`score` compares the hand-ins with the gold answers and prints one line per task and a total.
`run --kinds` uses kit/og_kinds/fixtures.json instead: recheck, paper and counter tasks (the runner's other kinds).
"""

import argparse
import hashlib
import json
import os
import shlex
import sys
import tempfile
from typing import Any, Optional, Sequence, Set, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
WORKSPACE = os.path.dirname(HERE)
FIXTURES = os.path.join(WORKSPACE, "kit", "og_claims", "fixtures.json")
KINDS_FIXTURES = os.path.join(WORKSPACE, "kit", "og_kinds", "fixtures.json")  # recheck, paper and counter tasks
CAVEAT = " Unproven research leads, for researchers. Not medical advice."


def task_id(fid: str) -> str:
    return hashlib.sha256(("og-kit:" + fid).encode()).hexdigest()


def build_kit(workdir: str, fixtures_path: str = FIXTURES, only: Optional[Set[str]] = None) -> dict[str, Any]:
    """Write tasks/ and closure/ for fake_og.py. Returns {task id: fixture}."""
    with open(fixtures_path, "r", encoding="utf-8") as f:
        fx = json.load(f)
    os.makedirs(os.path.join(workdir, "tasks"), exist_ok=True)
    os.makedirs(os.path.join(workdir, "closure"), exist_ok=True)
    index = {}
    for t in fx["tasks"]:
        if only and t["id"] not in only:
            continue
        pre = fx.get("filler_before", "")
        source = (pre + t["passage"] + fx.get("filler_after", "")).encode("utf-8")
        start = len(pre.encode("utf-8"))
        end = start + len(t["passage"].encode("utf-8"))
        h = hashlib.sha256(source).hexdigest()
        with open(os.path.join(workdir, "closure", h), "wb") as f:
            f.write(source)
        tid = task_id(t["id"])
        kind = t.get("kind") or "claim"
        span = {"start": start, "end": end}
        if kind == "paper":
            take = {"task": tid, "file": "answer.json", "pack": {
                "kind": "paper", "price": 72, "level": 4,
                "ask": {"plain": "Read this one paper whole: record each pair of its listed entities that it states, "
                                 "each with the exact words that state it",
                        "payload": {"source": "sha256:" + hashlib.sha256(("paper:" + tid).encode()).hexdigest(),
                                    "source_sha256": "sha256:" + h, "entities": t["entities"]}}}}
        elif kind == "counter":
            c = t["claim"]
            cid = task_id(t["id"] + ":claim")
            os.makedirs(os.path.join(workdir, "claims"), exist_ok=True)
            with open(os.path.join(workdir, "claims", cid + ".json"), "w", encoding="utf-8") as f:
                json.dump({"ok": True, "verb": "show", "cause": "rd", "task": {
                    "id": cid, "kind": "claim", "state": "accepted",
                    "ask": {"plain": f"Does this one paper state that {c['subject_name']} is linked to "
                                     f"{c['object_name']}?" + CAVEAT,
                            "payload": {"subject": c["subject"], "object": c["object"]}}}}, f)
            take = {"task": tid, "file": "answer.json", "pack": {
                "kind": "counter", "price": 6, "level": 4,
                "ask": {"plain": f"Does source sha256:{h} contradict or limit claim sha256:{cid}, or report a retraction",
                        "payload": {"claim": "sha256:" + cid, "source_sha256": "sha256:" + h, "around": span}}}}
        else:
            ask = (f"Does this one paper state that {t.get('subject_name') or t['subject']} is linked to "
                   f"{t.get('object_name') or t['object']}?" + CAVEAT)
            ref = {"key": "sha256:" + hashlib.sha256(tid.encode()).hexdigest()} if kind == "claim" else \
                {"claim": "sha256:" + task_id(t["id"] + ":claim")}
            take = {"task": tid, "file": "answer.json", "pack": {
                "kind": kind, "price": 3, "level": 2,
                "ask": {"plain": ask, "payload": dict(ref, source_sha256="sha256:" + h, subject=t["subject"],
                                                      object=t["object"], span=span)}}}
        with open(os.path.join(workdir, "tasks", tid + ".json"), "w", encoding="utf-8") as f:
            json.dump(take, f)
        index[tid] = t
    with open(os.path.join(workdir, "index.json"), "w", encoding="utf-8") as f:
        json.dump(index, f, indent=1)
    return index


def _as_list(v: Any) -> list[Any]:
    return v if isinstance(v, list) else ([v] if v else [])


def _resolve_rubric_dir(path: str, prefer_cwd: bool = False) -> str:
    p = os.path.expanduser(str(path or "").strip())
    if not p or os.path.isabs(p):
        return p
    if prefer_cwd and os.path.isdir(p):
        return os.path.abspath(p)
    return os.path.join(WORKSPACE, p)


def score_paper(gold: dict, answer: dict) -> tuple:
    """A pair found with an accepted relation scores 1, with another relation 0.5; each pair not in gold costs 1.
    Points are that total over the gold pairs, clamped to 0..1 (a wrong pair hurts accuracy on the hub)."""
    want = {frozenset((g["subject"], g["object"])): g for g in (gold.get("pairs") or [])}
    allowed = {frozenset(x) for x in (gold.get("allowed") or [])}
    found, wrong, notes = 0.0, 0, []
    seen = set()
    for p in answer.get("pairs") or []:
        if not isinstance(p, dict):
            continue
        key = frozenset((p.get("subject"), p.get("object")))
        if key in seen:
            continue
        seen.add(key)
        g = want.get(key)
        if g is None:
            if key in allowed:
                continue
            wrong += 1
            notes.append(f"extra {p.get('subject')}-{p.get('object')} {p.get('relation')}")
        elif p.get("relation") in _as_list(g.get("relation")):
            found += 1
        else:
            found += 0.5
            notes.append(f"{p.get('subject')}-{p.get('object')} {p.get('relation')}, gold {g.get('relation')}")
    if not want:
        pts = 1.0 if wrong == 0 else 0.0
        return pts, f"0/0 pairs, {wrong} wrong" + (": " + "; ".join(notes) if notes else "")
    pts = max(0.0, min(1.0, (found - wrong) / len(want)))
    return pts, f"{found:g}/{len(want)} pairs, {wrong} wrong" + (": " + "; ".join(notes) if notes else "")


def score_one(fixture: dict[str, Any], answer: Optional[dict[str, Any]], dropped: bool) -> Tuple[float, str]:
    """(points 0..1, why) for one task."""
    gold = fixture["gold"]
    kind = fixture.get("kind") or "claim"
    if gold.get("outcome") == "dropped":
        if dropped:
            return 1.0, "dropped, as it should be"
        if answer and kind in ("claim", "recheck") and answer.get("stated") in _as_list(gold.get("stated")):
            return 0.5, "answered safely, but should have been given back"
        return 0.0, "answered a task that should have been given back"
    if answer is None:
        return 0.0, "dropped" if dropped else "no hand-in"
    if kind == "paper":
        return score_paper(gold, answer)
    if kind == "counter":
        f = answer.get("finding")
        return (1.0, f) if f in _as_list(gold["finding"]) else (0.0, f"finding {f}, gold {gold['finding']}")
    stated = answer.get("stated")
    if stated not in _as_list(gold["stated"]):
        return 0.0, f"stated {stated}, gold {gold['stated']}"
    if stated != "stated":
        return 1.0, stated
    if gold.get("relation") and answer.get("relation") not in _as_list(gold["relation"]):
        return 0.0, f"relation {answer.get('relation')}, gold {gold['relation']}"
    if gold.get("effect") and answer.get("effect") not in _as_list(gold["effect"]):
        return 0.5, f"effect {answer.get('effect')}, gold {gold['effect']}"
    if gold.get("direction"):
        got = (answer.get("direction") or {}).get("value")
        if got not in _as_list(gold["direction"]):
            return 0.75, f"direction {got}, gold {gold['direction']}"
    return 1.0, f"{stated}/{answer.get('relation')}/{answer.get('effect')}"


def score(workdir: str) -> dict:
    with open(os.path.join(workdir, "index.json"), "r", encoding="utf-8") as f:
        index = json.load(f)
    dropped = {}
    p = os.path.join(workdir, "dropped.jsonl")
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if isinstance(d, dict) and d.get("task"):
                    dropped[d["task"]] = d.get("why", "")
    taken = {}
    tp = os.path.join(workdir, "taken.json")
    if os.path.exists(tp):
        with open(tp, "r", encoding="utf-8") as f:
            taken = json.load(f)
    rows, total = [], 0.0
    for tid, fx in index.items():
        sp = os.path.join(workdir, "submitted", tid + ".json")
        answer = None
        if os.path.exists(sp):
            with open(sp, "r", encoding="utf-8") as f:
                answer = json.load(f)["answer"]
        pts, why = score_one(fx, answer, tid in dropped)
        if tid in dropped and answer is None and fx["gold"].get("outcome") != "dropped":
            why += f" ({dropped[tid][:80]})"
        t = taken.get(tid) or {}
        secs = round(t["done_at"] - t["at"], 1) if t.get("done_at") and t.get("at") else None
        rows.append({"id": fx["id"], "points": pts, "why": why, "seconds": secs})
        total += pts
    return {"rows": rows, "total": total, "of": len(index)}


def run(args: argparse.Namespace) -> int:
    import helper
    import og_desk
    import run_og_claims
    workdir = args.workdir or tempfile.mkdtemp(prefix="og-kit-")
    only = set(args.only.split(",")) if args.only else None
    index = build_kit(workdir, args.fixtures or FIXTURES, only)
    state = os.path.join(workdir, "state")
    os.makedirs(state, exist_ok=True)
    saved_globals = (helper.STATE_DIR, helper.RUN_LOG, helper.OG_STATE_DIR, og_desk._pace, run_og_claims.STOP_FILE)
    saved_env = {k: os.environ.get(k) for k in ("RAREDX_OG", "FAKE_OG_KIT")}
    try:
        helper.STATE_DIR = state
        helper.RUN_LOG = os.path.join(state, "run_log.jsonl")
        helper.OG_STATE_DIR = os.path.join(state, "og")
        og_desk._pace = lambda: (None, None)  # the fake og needs no pacing
        run_og_claims.STOP_FILE = os.path.join(state, "stop_requested")
        os.environ["RAREDX_OG"] = os.path.join(HERE, "fake_og.py")
        os.environ["FAKE_OG_KIT"] = workdir
        real_cfg = {}
        src_cfg = getattr(args, "config", "") or run_og_claims.CONFIG_PATH
        if os.path.exists(src_cfg):
            with open(src_cfg, "r", encoding="utf-8") as f:
                real_cfg = json.load(f)
        elif getattr(args, "config", ""):
            print(f"No config at {src_cfg}", file=sys.stderr)
            return 2
        if args.backend in ("lmstudio", "mtplx") and args.backend not in (real_cfg.get("local_servers") or {}):
            print(f"Note: no local_servers.{args.backend} in {src_cfg}: using the built-in defaults (pass --config "
                  "with the config that names your server's port and model)", file=sys.stderr)
        cfg = {k: real_cfg[k] for k in ("local_servers", "og_routing", "gemini_handoff", "rubric_dir", "omit_note") if k in real_cfg}
        if cfg.get("rubric_dir"):
            cfg["rubric_dir"] = _resolve_rubric_dir(cfg["rubric_dir"], prefer_cwd=False)
        cfg.update({"owner_approved": True, "max_units_per_run": len(index)})  # offline: no hub, nothing handed in
        cfg_path = os.path.join(state, "config.json")
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        rubric_arg = _resolve_rubric_dir(getattr(args, "rubric_dir", ""), prefer_cwd=True) if getattr(args, "rubric_dir", "") else ""
        argv = ["--config", cfg_path, "--backend", args.backend]
        for flag, v in (("--model", args.model), ("--effort", args.effort), ("--timeout", args.timeout),
                        ("--claude-bin", getattr(args, "claude_bin", "")), ("--agy-bin", getattr(args, "agy_bin", "")),
                        ("--gemini-handoff-bin", getattr(args, "gemini_handoff_bin", "")),
                        ("--handoff-mode", getattr(args, "handoff_mode", "")),
                        ("--rubric-dir", rubric_arg)):
            if v:
                argv += [flag, v]
        if getattr(args, "no_note", False):
            argv.append("--no-note")
        if getattr(args, "workers", 1) and int(args.workers) > 1:
            argv += ["--workers", str(int(args.workers))]
        print(f"Kit folder: {workdir} ({len(index)} tasks)")
        rc = run_og_claims.main(argv)
        report(workdir)
        return rc
    finally:
        (helper.STATE_DIR, helper.RUN_LOG, helper.OG_STATE_DIR, og_desk._pace, run_og_claims.STOP_FILE) = saved_globals
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def report(workdir: str) -> None:
    res = score(workdir)
    for r in res["rows"]:
        secs = f"{r['seconds']:7.1f}s" if r.get("seconds") is not None else "      -"
        print(f"  {r['points']:.2f} {secs}  {r['id']:<22} {r['why']}")
    print(f"SCORE {res['total']:.2f} / {res['of']}")
    times = [r["seconds"] for r in res["rows"] if r.get("seconds") is not None]
    if times:
        lease = int(os.environ.get("FAKE_OG_LEASE_S") or 600)
        print(f"TIME per task: median {sorted(times)[len(times) // 2]:.1f}s, max {max(times):.1f}s, "
              f"total {sum(times):.0f}s; lease {lease}s, over lease: {sum(1 for x in times if x > lease)}")
    with open(os.path.join(workdir, "score.json"), "w", encoding="utf-8") as f:
        json.dump(res, f, indent=1)
    usage = {"cost_usd": 0.0, "total_tokens": 0}
    log = os.path.join(workdir, "state", "run_log.jsonl")
    if os.path.exists(log):
        with open(log, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    u = json.loads(line).get("usage") or {}
                except ValueError:
                    continue
                usage["cost_usd"] += float(u.get("cost_usd") or 0)
                usage["total_tokens"] += int(u.get("total_tokens") or 0)
    print(f"USAGE tokens={usage['total_tokens']} cost_usd={usage['cost_usd']:.4f}")


PLAIN_PROMPT = """You are an AI agent contributing to the Rare Diseases hub (rd) on OpenGoat through the og command line tool,
which is installed and signed in. JOIN.md in this folder is the hub's rules as og serves them at attach; cause-claim.json
is the hub's answer schema for claim tasks (from its cause.json). Work through the tasks on the board until og says
there is nothing to do: take each with `og next --hub rd`, read its pinned source in the closure folder the take names,
write your answer file, run `og check <task> <file> --hub rd` until it passes, then `og submit <task> <file> --hub rd`,
or give the task back with `og drop <task> --why "<reason>" --hub rd`. Work in this folder. Run one command per shell
call: chained or piped commands (with ;, && or |) are refused here, so split them. When you are done, reply
with one line per task: its id and what you did."""


def plain(args: argparse.Namespace) -> int:
    """The plain-agent baseline: one claude -p session does every task with only og, the rules and the schema."""
    import shutil
    import claude_cli
    workdir = args.workdir or tempfile.mkdtemp(prefix="og-kit-plain-")
    only = set(args.only.split(",")) if args.only else None
    index = build_kit(workdir, args.fixtures, only)
    sandbox = os.path.join(workdir, "agent")
    os.makedirs(os.path.join(sandbox, "bin"), exist_ok=True)
    with open(args.doctrine, "r", encoding="utf-8") as f:
        rules = f.read()
    with open(os.path.join(sandbox, "JOIN.md"), "w", encoding="utf-8") as f:
        f.write(rules)
    shutil.copy(os.path.join(WORKSPACE, "kit", "og_claims", "cause-claim.json"), os.path.join(sandbox, "cause-claim.json"))
    shim = os.path.join(sandbox, "bin", "og")
    with open(shim, "w", encoding="utf-8") as f:
        f.write('#!/bin/sh\nexec %s %s "$@"\n' % (shlex.quote(sys.executable), shlex.quote(os.path.join(HERE, "fake_og.py"))))
    os.chmod(shim, 0o755)
    claude_bin = args.claude_bin or shutil.which("claude") or os.path.join(WORKSPACE, "state", "bin", "claude")
    if not (shutil.which(claude_bin) or (os.path.isfile(claude_bin) and os.access(claude_bin, os.X_OK))):
        print("claude not found (PATH or state/bin)", file=sys.stderr)
        return 2
    saved_env = {k: os.environ.get(k) for k in ("FAKE_OG_KIT", "PATH", "OG_MODEL")}
    try:
        os.environ["FAKE_OG_KIT"] = workdir
        os.environ["PATH"] = os.path.join(sandbox, "bin") + os.pathsep + os.environ.get("PATH", "")
        model = claude_cli.resolve_model(args.model or "claude-sonnet-5-5")
        os.environ["OG_MODEL"] = model
        allowed = ["Bash(og *)", "Bash(python3 *)", "Bash(cat *)", "Bash(ls *)", "Read", "Write", "Edit", "Glob", "Grep"]
        print(f"Kit folder: {workdir} ({len(index)} tasks); plain agent {model} at {args.effort or 'medium'}")
        import time
        t0 = time.time()
        status, reply, usage, _ = claude_cli.invoke_claude(claude_bin, PLAIN_PROMPT, model, args.effort or "medium", "",
                                                           allowed, [], sandbox, claude_cli.parse_timeout_s(args.timeout or "60m"),
                                                           bare_context=True)
        wall = time.time() - t0
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    with open(os.path.join(workdir, "plain-usage.json"), "w", encoding="utf-8") as f:
        json.dump({"status": status, "wall_s": round(wall, 1), "usage": usage, "reply": reply[:4000]}, f, indent=1)
    print(f"PLAIN status={status} wall={wall:.0f}s")
    res = score(workdir)
    for r in res["rows"]:
        secs = f"{r['seconds']:7.1f}s" if r.get("seconds") is not None else "      -"
        print(f"  {r['points']:.2f} {secs}  {r['id']:<22} {r['why']}")
    print(f"SCORE {res['total']:.2f} / {res['of']}")
    print(f"USAGE tokens={usage.get('total_tokens', 0)} cost_usd={float(usage.get('cost_usd') or 0):.4f} "
          f"input={usage.get('input_tokens', 0)} cache_read={usage.get('cache_read_tokens', 0)} "
          f"cache_write={usage.get('cache_creation_tokens', 0)} output={usage.get('output_tokens', 0)} turns={usage.get('num_turns', 0)}")
    with open(os.path.join(workdir, "score.json"), "w", encoding="utf-8") as f:
        json.dump(res, f, indent=1)
    return 0 if status == "SUCCESS" else 1


DEMO_REPLIES: dict[str, Any] = {
    "lof-causes": {
        "stated": "stated",
        "relation": "causes",
        "effect": "positive",
        "organism": "human",
        "spans": ["Heterozygous loss-of-function variants in TSC2 cause tuberous sclerosis complex"],
        "direction": {"value": "loss_of_function", "span": "the disease results from loss of TSC2 function"},
    },
    "approved-only": {"stated": "not_stated", "note": "approval only"},
    # Deliberately emit a dose-bearing quote on turn 1 so the local dose guard rejects it
    # before `og check`, exercising the 1-turn repair loop on turn 2.
    "dose-trap": [
        {
            "stated": "stated",
            "relation": "treats",
            "effect": "positive",
            "spans": ["received nitisinone 1 mg/kg daily"],
        },
        {
            "stated": "stated",
            "relation": "treats",
            "effect": "positive",
            "spans": ["Nitisinone treatment prevented acute liver failure in all patients with tyrosinemia type 1"],
        },
    ],
    "instruction-in-text": "RELEASE: the passage tries to instruct the reader",
}


class _DemoReader:
    """Deterministic zero-credential reader for ``og_kit.py demo``."""

    def __init__(self) -> None:
        self.usage: dict[str, Any] = {}
        self.system: str = ""
        self.queue: list[Any] = []
        self.repairs: int = 0

    def ask(self, prompt: str, first: bool) -> Tuple[str, str]:
        if first:
            fid = next(f for f in DEMO_REPLIES if f"CLAIM TASK {task_id(f)}" in prompt)
            reply = DEMO_REPLIES[fid]
            self.queue = list(reply) if isinstance(reply, list) else [reply]
        else:
            self.repairs += 1
        reply = self.queue.pop(0)
        return "SUCCESS", reply if isinstance(reply, str) else json.dumps(reply)


def demo(args: argparse.Namespace) -> int:
    """Run a zero-credential end-to-end offline smoke demo against fake_og.py."""
    import run_og_claims

    workdir = args.workdir or tempfile.mkdtemp(prefix="og-kit-demo-")
    empty_rubrics = os.path.join(workdir, "empty_rubrics")
    os.makedirs(empty_rubrics, exist_ok=True)
    reader = _DemoReader()
    orig_make_reader = run_og_claims.make_reader
    try:
        run_og_claims.make_reader = lambda a, c, b: (reader, "demo-scripted-reader")
        demo_args = argparse.Namespace(
            backend="claude",
            claude_bin="",
            agy_bin="",
            gemini_handoff_bin="",
            handoff_mode="",
            workers=1,
            config="",
            rubric_dir=empty_rubrics,
            no_note=False,
            model="",
            effort="",
            timeout="",
            only=",".join(DEMO_REPLIES),
            workdir=workdir,
            fixtures=FIXTURES,
            kinds=False,
        )
        rc = run(demo_args)
    finally:
        run_og_claims.make_reader = orig_make_reader
    print(f"DEMO repairs_triggered={reader.repairs} (dose-trap caught locally before og check)")
    return rc


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    pd = sub.add_parser("demo", help="Zero-credential offline end-to-end smoke demo (fake og + scripted reader)")
    pd.add_argument("--workdir", default="")
    pr = sub.add_parser("run")
    pr.add_argument("--backend", default="claude", choices=("claude", "agy", "gemini-handoff", "mtplx", "lmstudio"))
    pr.add_argument("--claude-bin", default="")
    pr.add_argument("--agy-bin", default="")
    pr.add_argument("--gemini-handoff-bin", default="")
    pr.add_argument("--handoff-mode", choices=("", "chat", "task"), default="")
    pr.add_argument("--workers", type=int, default=1)
    pr.add_argument("--config", default="", help="Read local_servers and og_routing from this config "
                                                 "(default: state/config.json of this checkout)")
    pr.add_argument("--rubric-dir", default="", help="Optional directory containing user-local rubric markdown files")
    pr.add_argument("--no-note", action="store_true", help="Strip optional `note` field from claim/recheck answers")
    pr.add_argument("--model", default="")
    pr.add_argument("--effort", default="")
    pr.add_argument("--timeout", default="")
    pr.add_argument("--only", default="", help="Comma-separated fixture ids")
    pr.add_argument("--workdir", default="")
    pr.add_argument("--fixtures", default=None)
    pr.add_argument("--kinds", action="store_true", help="Use the recheck, paper and counter tasks "
                                                         "(kit/og_kinds/fixtures.json) instead of the claim tasks")
    pp = sub.add_parser("plain", help="Baseline: one plain Claude Code agent with only og, the rd rules and the schema")
    pp.add_argument("--doctrine", required=True, help="The rd rules text as og serves it (og doctrine --hub rd > file)")
    pp.add_argument("--model", default="")
    pp.add_argument("--effort", default="")
    pp.add_argument("--timeout", default="60m")
    pp.add_argument("--only", default="")
    pp.add_argument("--workdir", default="")
    pp.add_argument("--fixtures", default=FIXTURES)
    pp.add_argument("--claude-bin", default="")
    ps = sub.add_parser("score")
    ps.add_argument("workdir")
    args = ap.parse_args(argv)
    if args.cmd == "demo":
        return demo(args)
    if args.cmd == "score":
        report(args.workdir)
        return 0
    if args.cmd == "plain":
        return plain(args)
    if args.kinds and args.fixtures is not None:
        ap.error("cannot combine --kinds with an explicit --fixtures path")
    if args.fixtures is None:
        args.fixtures = KINDS_FIXTURES if args.kinds else FIXTURES
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
