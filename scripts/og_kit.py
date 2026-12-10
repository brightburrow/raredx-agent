#!/usr/bin/env python3
"""Offline test kit for claim tasks: the real claim runner against a fake og, scored against hand-made gold answers.

    python3 scripts/og_kit.py run [--backend claude|mtplx|lmstudio] [--model M] [--effort E] [--only id,id]
    python3 scripts/og_kit.py score <workdir>

`run` builds a kit folder from kit/og_claims/fixtures.json (pinned sources, take answers), points the runner at
scripts/fake_og.py, and runs scripts/run_og_claims.py in this process with its own state folder, so nothing touches
opengoat.com, ~/.opengoat or the real state/run_log.jsonl. The reader model is real (it costs tokens or local time).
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
    if os.path.exists(run_og_claims.CONFIG_PATH):
        with open(run_og_claims.CONFIG_PATH, "r", encoding="utf-8") as f:
            real_cfg = json.load(f)
    cfg = {k: real_cfg[k] for k in ("local_servers", "og_routing") if k in real_cfg}
    cfg.update({"owner_approved": True, "max_units_per_run": len(index)})  # offline: no hub, nothing handed in
    cfg_path = os.path.join(state, "config.json")
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    argv = ["--config", cfg_path, "--backend", args.backend]
    for flag, v in (("--model", args.model), ("--effort", args.effort), ("--timeout", args.timeout)):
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


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("run")
    pr.add_argument("--backend", default="claude", choices=("claude", "mtplx", "lmstudio"))
    pr.add_argument("--model", default="")
    pr.add_argument("--effort", default="")
    pr.add_argument("--timeout", default="")
    pr.add_argument("--only", default="", help="Comma-separated fixture ids")
    pr.add_argument("--workdir", default="")
    pr.add_argument("--fixtures", default=FIXTURES)
    ps = sub.add_parser("score")
    ps.add_argument("workdir")
    args = ap.parse_args(argv)
    if args.cmd == "score":
        report(args.workdir)
        return 0
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
