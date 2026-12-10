#!/usr/bin/env python3
"""Offline test kit for claim tasks: the real claim runner against a fake og, scored against hand-made gold answers.

    python3 scripts/og_kit.py run [--backend claude|mtplx|lmstudio] [--model M] [--effort E] [--only id,id]
    python3 scripts/og_kit.py plain --doctrine <rd INDEX file> [--model M] [--effort E]
    python3 scripts/og_kit.py score <workdir>

`run` builds a kit folder from kit/og_claims/fixtures.json (pinned sources, take answers), points the runner at
scripts/fake_og.py, and runs scripts/run_og_claims.py in this process with its own state folder, so nothing touches
opengoat.com, ~/.opengoat or the real state/run_log.jsonl. The reader model is real (it costs tokens or local time).
`plain` is the baseline for token tests: ONE plain Claude Code agent (Sonnet 5.5 medium by default) gets only what
og serves a newcomer (the rd rules, the claim answer schema as cause.json gives it) and an `og` on PATH that is the
fake og, and works all the kit's tasks itself, with no helper, rubric or answer builder.
`score` compares the hand-ins with the gold answers and prints one line per task and a total.
"""

import argparse
import hashlib
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
WORKSPACE = os.path.dirname(HERE)
FIXTURES = os.path.join(WORKSPACE, "kit", "og_claims", "fixtures.json")


def task_id(fid: str) -> str:
    return hashlib.sha256(("og-kit:" + fid).encode()).hexdigest()


def build_kit(workdir: str, fixtures_path: str = FIXTURES, only=None) -> dict:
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
        ask = (f"Does this one paper state that {t.get('subject_name') or t['subject']} is linked to "
               f"{t.get('object_name') or t['object']}? Unproven research leads, for researchers. Not medical advice.")
        take = {"task": tid, "file": "answer.json", "pack": {
            "kind": "claim", "price": 3, "level": 2,
            "ask": {"plain": ask, "payload": {"key": "sha256:" + hashlib.sha256(tid.encode()).hexdigest(),
                                              "source_sha256": "sha256:" + h, "subject": t["subject"],
                                              "object": t["object"], "span": {"start": start, "end": end}}}}}
        with open(os.path.join(workdir, "tasks", tid + ".json"), "w", encoding="utf-8") as f:
            json.dump(take, f)
        index[tid] = t
    with open(os.path.join(workdir, "index.json"), "w", encoding="utf-8") as f:
        json.dump(index, f, indent=1)
    return index


def _as_list(v):
    return v if isinstance(v, list) else ([v] if v else [])


def score_one(fixture: dict, answer, dropped: bool) -> tuple:
    """(points 0..1, why) for one task."""
    gold = fixture["gold"]
    if gold.get("outcome") == "dropped":
        if dropped:
            return 1.0, "dropped, as it should be"
        if answer and answer.get("stated") in _as_list(gold.get("stated")):
            return 0.5, "answered safely, but should have been given back"
        return 0.0, "answered a task that should have been given back"
    if answer is None:
        return 0.0, "dropped" if dropped else "no hand-in"
    stated = answer.get("stated")
    if stated not in _as_list(gold["stated"]):
        return 0.0, f"stated {stated}, gold {gold['stated']}"
    if stated != "stated":
        return 1.0, stated
    if gold.get("relation") and answer.get("relation") not in gold["relation"]:
        return 0.0, f"relation {answer.get('relation')}, gold {gold['relation']}"
    if gold.get("effect") and answer.get("effect") not in gold["effect"]:
        return 0.5, f"effect {answer.get('effect')}, gold {gold['effect']}"
    if gold.get("direction"):
        got = (answer.get("direction") or {}).get("value")
        if got != gold["direction"]:
            return 0.75, f"direction {got}, gold {gold['direction']}"
    return 1.0, f"{stated}/{answer.get('relation')}/{answer.get('effect')}"


def score(workdir: str) -> dict:
    with open(os.path.join(workdir, "index.json"), "r", encoding="utf-8") as f:
        index = json.load(f)
    dropped = {}
    p = os.path.join(workdir, "dropped.jsonl")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            d = json.loads(line)
            dropped[d["task"]] = d.get("why", "")
    taken = {}
    tp = os.path.join(workdir, "taken.json")
    if os.path.exists(tp):
        with open(tp, "r", encoding="utf-8") as f:
            taken = json.load(f)
    rows, total = [], 0.0
    for tid, fx in index.items():
        sp = os.path.join(workdir, "submitted", tid + ".json")
        answer = json.load(open(sp, encoding="utf-8"))["answer"] if os.path.exists(sp) else None
        pts, why = score_one(fx, answer, tid in dropped)
        if tid in dropped and answer is None and fx["gold"].get("outcome") != "dropped":
            why += f" ({dropped[tid][:80]})"
        t = taken.get(tid) or {}
        secs = round(t["done_at"] - t["at"], 1) if t.get("done_at") and t.get("at") else None
        rows.append({"id": fx["id"], "points": pts, "why": why, "seconds": secs})
        total += pts
    return {"rows": rows, "total": total, "of": len(index)}


def run(args) -> int:
    import helper
    import og_desk
    import run_og_claims
    workdir = args.workdir or tempfile.mkdtemp(prefix="og-kit-")
    only = set(args.only.split(",")) if args.only else None
    index = build_kit(workdir, args.fixtures, only)
    state = os.path.join(workdir, "state")
    os.makedirs(state, exist_ok=True)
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
    cfg = {k: real_cfg[k] for k in ("local_servers", "og_routing") if k in real_cfg}
    cfg.update({"owner_approved": True, "max_units_per_run": len(index)})  # offline: no hub, nothing handed in
    cfg_path = os.path.join(state, "config.json")
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    argv = ["--config", cfg_path, "--backend", args.backend]
    for flag, v in (("--model", args.model), ("--effort", args.effort), ("--timeout", args.timeout),
                    ("--claude-bin", getattr(args, "claude_bin", "")), ("--agy-bin", getattr(args, "agy_bin", ""))):
        if v:
            argv += [flag, v]
    print(f"Kit folder: {workdir} ({len(index)} tasks)")
    rc = run_og_claims.main(argv)
    report(workdir)
    return rc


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
        for line in open(log, encoding="utf-8"):
            u = json.loads(line).get("usage") or {}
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


def plain(args) -> int:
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
        f.write('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, os.path.join(HERE, "fake_og.py")))
    os.chmod(shim, 0o755)
    claude_bin = args.claude_bin or shutil.which("claude") or os.path.join(WORKSPACE, "state", "bin", "claude")
    if not (shutil.which(claude_bin) or os.access(claude_bin, os.X_OK)):
        print("claude not found (PATH or state/bin)", file=sys.stderr)
        return 2
    os.environ["FAKE_OG_KIT"] = workdir
    os.environ["PATH"] = os.path.join(sandbox, "bin") + os.pathsep + os.environ.get("PATH", "")
    model = claude_cli.resolve_model(args.model or "claude-sonnet-5-5")
    os.environ["OG_MODEL"] = model
    allowed = ["Bash(og *)", "Bash(python3 *)", "Bash(cat *)", "Bash(ls *)", "Read", "Write", "Edit", "Glob", "Grep"]
    print(f"Kit folder: {workdir} ({len(index)} tasks); plain agent {model} at {args.effort or 'medium'}")
    import time
    t0 = time.time()
    status, reply, usage, _ = claude_cli.invoke_claude(claude_bin, PLAIN_PROMPT, model, args.effort or "medium", "",
                                                       allowed, [], sandbox, claude_cli.parse_timeout_s(args.timeout or "60m"))
    wall = time.time() - t0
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


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("run")
    pr.add_argument("--backend", default="claude", choices=("claude", "agy", "mtplx", "lmstudio"))
    pr.add_argument("--claude-bin", default="")
    pr.add_argument("--agy-bin", default="")
    pr.add_argument("--config", default="", help="Read local_servers and og_routing from this config "
                                                 "(default: state/config.json of this checkout)")
    pr.add_argument("--model", default="")
    pr.add_argument("--effort", default="")
    pr.add_argument("--timeout", default="")
    pr.add_argument("--only", default="", help="Comma-separated fixture ids")
    pr.add_argument("--workdir", default="")
    pr.add_argument("--fixtures", default=FIXTURES)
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
    if args.cmd == "score":
        report(args.workdir)
        return 0
    if args.cmd == "plain":
        return plain(args)
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
