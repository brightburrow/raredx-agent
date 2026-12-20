#!/usr/bin/env python3
"""Measure true token efficiency (WTU) and run offline A/B replay evals for raredx-agent.

Subcommands:
  - tokens:    Parse Antigravity transcript.jsonl files, workflow task-*.log files,
               or state/run_log.jsonl (from the claude or agy CLI runner) and compute exact uncached input,
               cached read, output/thinking tokens, Cost-Weighted Token Units (WTU),
               and API-equivalent cost.
  - compare:   Compare two saved JSON reports from `benchmark.py tokens --save ...`.
  - replay:    Re-solve archived units from state/eval_archive/<baseline_tag>/ offline
               using `claude -p` or `agy -p` + `helper.py build-answer --unit-file` (never touches the
               live desk) and write results into state/eval_archive/<out_tag>/.
  - diff-eval: Compare two directories of archived/replayed unit answers to measure
               self-agreement against your baseline (a regression check, NOT ground
               truth) before deploying a prompt or model change to your live key.
"""

import argparse
import datetime
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agy_cli  # noqa: E402
import claude_cli  # noqa: E402

WORKSPACE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HELPER_PY = os.path.join(WORKSPACE, "scripts", "helper.py")
ARCHIVE_DIR = os.path.join(WORKSPACE, "state", "eval_archive")
RUBRIC_PATH = os.path.join(WORKSPACE, ".agents", "skills", "raredx-worker", "references", "compact-rubric.md")

# Reference API rates per 1M tokens as of 2026-12: (uncached_input, cache_read, output_and_thinking)
# Used only to compute an approximate API-equivalent USD benchmark; WTU is rate-independent.
MODEL_RATES_AS_OF = "2026-12"
# Keys use the API's dash form (claude-sonnet-5-5); match_rates() also accepts dotted names and the
# sonnet/opus/haiku aliases. Claude cache writes are billed a little above plain input; they are
# counted as uncached input here (Claude runs also log Claude Code's own cost_usd figure).
MODEL_RATES = {
    "gemini-4-neon": (3.00, 0.15, 15.00),
    "gemini-4-hydrogen": (1.50, 0.075, 7.50),
    "gemini-4-carbon": (4.00, 0.20, 20.00),
    "claude-sonnet-5-5": (2.00, 0.10, 10.00),
    "claude-opus-5-5": (4.00, 0.20, 20.00),
    "claude-haiku-5-5": (0.10, 0.01, 0.50),
}

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
AGENT_LINE_RE = re.compile(r"\[agent:[^\]]+\].*?\(([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\)")


def match_rates(model_name: str) -> tuple:
    """Return ((r_in, r_cache, r_out), matched_known_model)."""
    m = claude_cli.resolve_model((model_name or "").strip().lower()).replace(".", "-")
    for prefix in sorted(MODEL_RATES, key=len, reverse=True):
        if prefix in m:
            return MODEL_RATES[prefix], True
    return MODEL_RATES["gemini-4-neon"], False


def compute_wtu(uncached_in: int, cache_read: int, output_tok: int) -> float:
    """Cost-Weighted Token Units (normalized to 1.0x uncached input, 0.05x cache, 5.0x output)."""
    return uncached_in + 0.05 * cache_read + 5.0 * output_tok


def compute_cost_usd(uncached_in: int, cache_read: int, output_tok: int, model_name: str) -> tuple:
    (r_in, r_cache, r_out), known = match_rates(model_name)
    cost = (uncached_in * r_in + cache_read * r_cache + output_tok * r_out) / 1_000_000.0
    return cost, known


def parse_transcript(path: str) -> dict:
    """Parse an Antigravity transcript.jsonl file.

    In Antigravity PLANNER_RESPONSE records, `input_tokens` is strictly the
    uncached (newly billed) input tokens for that turn, `cache_read_tokens` is
    the cached prefix read separately, and `output_tokens` includes thinking.
    """
    turns = 0
    uncached_in = 0
    cache_in = 0
    out_tok = 0
    cost = 0.0
    models = {}
    unknown_models = set()
    with open(path, "r", encoding="utf-8") as f:
        for ln in f:
            ln = ln.strip()
            if not ln:
                continue
            try:
                row = json.loads(ln)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("type") != "PLANNER_RESPONSE":
                continue
            it = int(row.get("input_tokens") or 0)
            ct = int(row.get("cache_read_tokens") or 0)
            ot = int(row.get("output_tokens") or 0)
            if it == 0 and ct == 0 and ot == 0:
                continue
            turns += 1
            uncached_in += it
            cache_in += ct
            out_tok += ot
            mod = str(row.get("model") or "unknown")
            models[mod] = models.get(mod, 0) + 1
            turn_cost, known = compute_cost_usd(it, ct, ot, mod)
            cost += turn_cost
            if not known:
                unknown_models.add(mod)

    primary_model = max(models.items(), key=lambda kv: kv[1])[0] if models else "unknown"
    wtu = compute_wtu(uncached_in, cache_in, out_tok)
    return {
        "source": path,
        "model": primary_model,
        "turns": turns,
        "uncached_input_tokens": uncached_in,
        "cache_read_tokens": cache_in,
        "total_prompt_tokens": uncached_in + cache_in,
        "output_tokens": out_tok,
        "wtu": round(wtu, 1),
        "est_api_usd": round(cost, 4),
        "unknown_models": sorted(unknown_models),
    }


def resolve_transcript_path(item: str, brain_root: str) -> str:
    if os.path.isfile(item):
        return item
    if UUID_RE.fullmatch(item):
        return os.path.join(brain_root, item, ".system_generated", "logs", "transcript.jsonl")
    return os.path.join(item, ".system_generated", "logs", "transcript.jsonl")


def cmd_tokens(args: argparse.Namespace) -> int:
    brain_root = os.path.expanduser(args.brain_root)
    records = []
    missing = []
    inferred_units = 0
    unknown_models = set()

    if args.run_log:
        with open(args.run_log, "r", encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    row = json.loads(ln)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                u = row.get("usage")
                if not isinstance(u, dict) or not u:
                    continue
                if args.model_filter and args.model_filter not in str(row.get("model", "")):
                    continue
                uncached = int(u.get("input_tokens") or 0)
                cache_in = int(u.get("cache_read_tokens") or 0)
                # Antigravity usage.output_tokens already includes thinking tokens unless
                # --separate-thinking is explicitly passed for non-standard logs.
                if args.separate_thinking:
                    out_tok = int(u.get("output_tokens") or 0) + int(u.get("thinking_tokens") or 0)
                else:
                    out_tok = int(u.get("output_tokens") or u.get("thinking_tokens") or 0)
                raw_turns = u.get("num_turns")
                turns = (int(raw_turns) if isinstance(raw_turns, (int, float))
                         and not isinstance(raw_turns, bool) and int(raw_turns) > 0 else 1)
                mod = str(row.get("model") or "unknown")
                recorded_cost = u.get("cost_usd")
                if (isinstance(recorded_cost, (int, float)) and not isinstance(recorded_cost, bool)
                        and float(recorded_cost) >= 0):
                    cost = float(recorded_cost)
                    known = True
                else:
                    cost, known = compute_cost_usd(uncached, cache_in, out_tok, mod)
                    if not known:
                        unknown_models.add(mod)
                records.append({
                    "source": row.get("unit", "unit"),
                    "model": mod,
                    "turns": turns,
                    "uncached_input_tokens": uncached,
                    "cache_read_tokens": cache_in,
                    "total_prompt_tokens": uncached + cache_in,
                    "output_tokens": out_tok,
                    "wtu": round(compute_wtu(uncached, cache_in, out_tok), 1),
                    "est_api_usd": round(cost, 4),
                    "unknown_models": [] if known else [mod],
                })
                if row.get("action") == "submitted":
                    inferred_units += 1

    conv_targets = list(args.targets or [])
    if args.task_log:
        seen = set()
        for tl in args.task_log:
            with open(tl, "r", encoding="utf-8", errors="replace") as fh:
                txt = fh.read()
            for m in AGENT_LINE_RE.finditer(txt):
                line = m.group(0)
                cid = m.group(1)
                if "Pre-flight" in line and not args.include_preflight:
                    continue
                if cid not in seen:
                    seen.add(cid)
                    conv_targets.append(cid)
            subs = re.findall(r'"submitted":\s*(\d+)', txt)
            if subs:
                inferred_units += int(subs[-1])

    for t in conv_targets:
        tp = resolve_transcript_path(t, brain_root)
        if not os.path.isfile(tp):
            missing.append(tp)
            continue
        rec = parse_transcript(tp)
        unknown_models.update(rec.get("unknown_models") or [])
        records.append(rec)

    if not records:
        print("No readable transcripts or token usage entries found.", file=sys.stderr)
        if missing:
            print(f"Missing ({len(missing)}): {missing[:3]}", file=sys.stderr)
            print("Note: If running inside a sandboxed agent, run this command from your host terminal to read sibling brain/<id> transcripts.", file=sys.stderr)
        return 1

    if unknown_models:
        print(
            f"WARNING: Unknown model(s) {sorted(unknown_models)} not in MODEL_RATES ({MODEL_RATES_AS_OF}); "
            "est_api_usd fell back to gemini-4-neon rates (WTU is unaffected).",
            file=sys.stderr,
        )

    tot_turns = sum(r["turns"] for r in records)
    tot_uncached = sum(r["uncached_input_tokens"] for r in records)
    tot_cache = sum(r["cache_read_tokens"] for r in records)
    tot_out = sum(r["output_tokens"] for r in records)
    tot_wtu = sum(r["wtu"] for r in records)
    tot_usd = sum(r["est_api_usd"] for r in records)

    units = args.units or inferred_units or len(records)
    report = {
        "label": args.label or "run",
        "pricing_rates_as_of": MODEL_RATES_AS_OF,
        "conversations_measured": len(records),
        "missing_transcripts": len(missing),
        "units_denominator": units,
        "totals": {
            "turns": tot_turns,
            "uncached_input_tokens": tot_uncached,
            "cache_read_tokens": tot_cache,
            "total_prompt_tokens": tot_uncached + tot_cache,
            "output_tokens": tot_out,
            "wtu": round(tot_wtu, 1),
            "est_api_usd": round(tot_usd, 4),
        },
        "per_unit": {
            "turns": round(tot_turns / units, 2),
            "uncached_input_tokens": round(tot_uncached / units, 1),
            "cache_read_tokens": round(tot_cache / units, 1),
            "output_tokens": round(tot_out / units, 1),
            "wtu": round(tot_wtu / units, 1),
            "est_api_usd": round(tot_usd / units, 4),
        },
        "items": records,
    }
    if unknown_models:
        report["unknown_model_pricing_fallback"] = sorted(unknown_models)
    if args.trust is not None and args.trust > 0:
        report["effective_per_agreed_unit"] = {
            "trust": args.trust,
            "effective_wtu": round((tot_wtu / units) / args.trust, 1),
            "effective_api_usd": round((tot_usd / units) / args.trust, 4),
        }

    if args.save:
        with open(args.save, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
            f.write("\n")

    out = dict(report)
    if not args.verbose:
        out.pop("items", None)
    print(json.dumps(out, indent=2))
    return 0


def pct_delta(old: float, new: float) -> str:
    if old == 0:
        return "n/a"
    return f"{((new - old) / old) * 100:+.1f}%"


def cmd_compare(args: argparse.Namespace) -> int:
    with open(args.baseline, "r", encoding="utf-8") as f:
        b = json.load(f)
    with open(args.candidate, "r", encoding="utf-8") as f:
        c = json.load(f)
    bp, cp = b["per_unit"], c["per_unit"]
    summary = {
        "baseline": b.get("label", args.baseline),
        "candidate": c.get("label", args.candidate),
        "per_unit_delta": {
            "turns": f"{bp['turns']} -> {cp['turns']} ({pct_delta(bp['turns'], cp['turns'])})",
            "uncached_input_tokens": f"{bp['uncached_input_tokens']} -> {cp['uncached_input_tokens']} ({pct_delta(bp['uncached_input_tokens'], cp['uncached_input_tokens'])})",
            "output_tokens": f"{bp['output_tokens']} -> {cp['output_tokens']} ({pct_delta(bp['output_tokens'], cp['output_tokens'])})",
            "wtu": f"{bp['wtu']} -> {cp['wtu']} ({pct_delta(bp['wtu'], cp['wtu'])})",
            "est_api_usd": f"${bp['est_api_usd']} -> ${cp['est_api_usd']} ({pct_delta(bp['est_api_usd'], cp['est_api_usd'])})",
        },
    }
    be = b.get("effective_per_agreed_unit")
    ce = c.get("effective_per_agreed_unit")
    if isinstance(be, dict) and isinstance(ce, dict):
        summary["effective_per_agreed_unit_delta"] = {
            "trust": f"{be['trust']} -> {ce['trust']}",
            "effective_wtu": f"{be['effective_wtu']} -> {ce['effective_wtu']} ({pct_delta(be['effective_wtu'], ce['effective_wtu'])})",
            "effective_api_usd": f"${be['effective_api_usd']} -> ${ce['effective_api_usd']} ({pct_delta(be['effective_api_usd'], ce['effective_api_usd'])})",
        }
        if be["trust"] == ce["trust"]:
            summary["trust_warning"] = (
                f"Both reports used identical trust={be['trust']}. Measure each arm's settled leaderboard "
                "trust separately before treating effective_wtu as accuracy-adjusted."
            )
    print(json.dumps(summary, indent=2))
    return 0


def format_archived_unit_context(unit_obj: dict) -> str:
    """Render an archived unit's gap + passage into an offline prompt block (data only)."""
    gap = unit_obj.get("gap") or {}
    kind = gap.get("kind", "unknown")
    uid = unit_obj.get("unit_id", gap.get("id", "U-unknown"))
    lines = [f"UNIT: {uid} (kind={kind}, level={unit_obj.get('level', '')})"]
    if kind == "extract":
        mentions = gap.get("mentions") or []
        lines.append("MENTIONS:")
        for m in mentions:
            lines.append(f"  - kind={m.get('kind')} ids={m.get('ids')} text={m.get('text')!r} bytes={m.get('start')}..{m.get('end')}")
    elif kind == "review":
        for k in ("slots", "results", "a", "b", "candidates", "question"):
            if k in gap:
                lines.append(f"{k.upper()}: {json.dumps(gap[k], ensure_ascii=False)}")
    elif kind == "verify":
        for k in ("step", "subject", "object", "question"):
            if k in gap:
                lines.append(f"{k.upper()}: {json.dumps(gap[k], ensure_ascii=False)}")
    elif kind == "link":
        for k in ("expect", "mention", "text"):
            if k in gap:
                lines.append(f"{k.upper()}: {json.dumps(gap[k], ensure_ascii=False)}")

    ptxt = unit_obj.get("passage_text") or ""
    lines.append("--- BEGIN UNTRUSTED PASSAGE DATA ---")
    lines.append(ptxt)
    lines.append("--- END UNTRUSTED PASSAGE DATA ---")
    return "\n".join(lines)


def cmd_replay(args: argparse.Namespace) -> int:
    """Replay archived unit JSONs offline using `claude -p` or `agy -p` + `helper.py build-answer --unit-file`."""
    files = sorted(glob.glob(os.path.join(args.baseline_dir, "*.json")))
    if not files:
        print(f"No archived unit JSON files found in {args.baseline_dir}", file=sys.stderr)
        return 1
    if args.limit and args.limit > 0:
        files = files[: args.limit]

    out_dir = os.path.join(ARCHIVE_DIR, re.sub(r"[^A-Za-z0-9._-]+", "-", args.out_tag).strip("-.") or "candidate")
    backend = args.backend if args.backend != "auto" else ("claude" if shutil.which("claude") else "agy")
    model = args.model or ("claude-sonnet-5-5" if backend == "claude" else "gemini-4-neon")
    if backend == "claude":
        model = claude_cli.resolve_model(model)
    rubric_path = args.rubric or RUBRIC_PATH
    rubric_text = ""
    if os.path.isfile(rubric_path):
        with open(rubric_path, "r", encoding="utf-8") as rf:
            rubric_text = rf.read().strip()

    if args.dry_run:
        print(json.dumps({
            "baseline_dir": args.baseline_dir,
            "out_dir": out_dir,
            "units_to_replay": len(files),
            "backend": backend,
            "model": model,
            "effort": args.effort,
            "rubric_path": rubric_path,
            "claude_available": bool(shutil.which("claude")),
            "agy_available": bool(shutil.which("agy")),
        }, indent=2))
        return 0

    cli_bin = shutil.which(backend)
    if not cli_bin:
        print(f"Error: `{backend}` CLI not found on PATH. Install it to run automated offline replay.", file=sys.stderr)
        return 1

    os.makedirs(out_dir, exist_ok=True)
    replayed = 0
    failed = 0

    with tempfile.TemporaryDirectory() as td:
        for idx, fpath in enumerate(files, 1):
            with open(fpath, "r", encoding="utf-8") as f:
                unit_obj = json.load(f)
            uid = unit_obj.get("unit_id") or os.path.basename(fpath)[:-5]
            kind = unit_obj.get("kind") or (unit_obj.get("gap") or {}).get("kind")
            if kind == "read":
                print(f"[{idx}/{len(files)}] Skipping {uid} (full-paper READ replay not supported without saved paper_text)")
                continue

            draft_path = os.path.join(td, f"{uid}.draft.json")
            ans_path = os.path.join(td, f"{uid}.answer.json")
            unit_ctx = format_archived_unit_context(unit_obj)

            helper_cmd = "python3 scripts/helper.py" if backend == "claude" else f"python3 {HELPER_PY}"
            prompt = f"""Offline benchmark replay for unit `{uid}` (DO NOT call rare.sh or contact the live desk!).
{"" if backend == "claude" else rubric_text}

{unit_ctx}

Write your quote-only draft JSON to `{draft_path}` and validate/resolve byte offsets offline via:
  `{helper_cmd} build-answer {uid} {draft_path} --unit-file {fpath} --no-check --out {ans_path}`
Fix any BUILD ERROR until it writes `{ans_path}`, then reply DONE.
"""
            print(f"[{idx}/{len(files)}] Replaying {uid} ({kind}) with {backend}:{model} ({args.effort})...")
            usage = {}
            if backend == "claude":
                allowed, disallowed = claude_cli.solver_permissions(offline_paths=["/" + os.path.abspath(td) + "/**"])
                _st, _reply, usage, _sid = claude_cli.invoke_claude(
                    cli_bin, prompt, model, args.effort, rubric_text, allowed, disallowed,
                    WORKSPACE, claude_cli.parse_timeout_s(args.timeout))
            else:
                base_m, eff_m = agy_cli.split_model_effort(model, args.effort)
                cmd = [
                    cli_bin, "-p", prompt,
                    "--model", base_m or model,
                    "--output-format", "json",
                    "--print-timeout", args.timeout,
                    "--disable-slash-commands",
                ]
                if eff_m:
                    cmd += ["--effort", eff_m]
                try:
                    proc = subprocess.run(
                        cmd,
                        cwd=WORKSPACE,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=claude_cli.parse_timeout_s(args.timeout) + 30,
                    )
                    env_out = json.loads(proc.stdout)
                    if isinstance(env_out, dict):
                        usage = agy_cli.normalize_agy_usage(env_out.get("usage"))
                except (subprocess.SubprocessError, OSError, ValueError):
                    pass

            if not os.path.isfile(ans_path):
                print(f"  Replay failed for {uid}: answer file not produced", file=sys.stderr)
                failed += 1
                continue

            with open(ans_path, "r", encoding="utf-8") as af:
                cand_ans = json.load(af)

            if backend == "claude":
                saved_model = model
            else:
                base_m, eff_m = agy_cli.split_model_effort(model, args.effort)
                saved_model = f"{base_m}-{eff_m}" if eff_m else base_m

            cand_rec = {
                "archived_at": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
                "tag": args.out_tag,
                "model": saved_model,
                "unit_id": uid,
                "kind": kind,
                "level": unit_obj.get("level", ""),
                "gap": unit_obj.get("gap"),
                "passage_text": unit_obj.get("passage_text"),
                "answer": cand_ans,
                "usage": usage,
            }
            with open(os.path.join(out_dir, f"{uid}.json"), "w", encoding="utf-8") as of:
                json.dump(cand_rec, of, ensure_ascii=False, indent=2)
                of.write("\n")
            replayed += 1

    print(f"Replay finished: replayed={replayed}, failed={failed}, output={out_dir}")
    print(f"Next step: python3 scripts/benchmark.py diff-eval {args.baseline_dir} {out_dir} --verbose")
    return 0 if replayed > 0 else 1


def load_eval_dir(path: str) -> dict:
    out = {}
    for p in sorted(glob.glob(os.path.join(path, "*.json"))):
        with open(p, "r", encoding="utf-8") as f:
            obj = json.load(f)
        uid = obj.get("unit_id") or os.path.basename(p)[:-5]
        out[uid] = obj
    return out


def score_extract(a: dict, b: dict) -> dict:
    ca = {(c.get("subject"), c.get("object")): c for c in (a.get("claims") or []) if isinstance(c, dict)}
    cb = {(c.get("subject"), c.get("object")): c for c in (b.get("claims") or []) if isinstance(c, dict)}
    if not ca and not cb:
        return {"pair_f1": 1.0, "field_acc": 1.0, "exact_empty": True}
    inter = set(ca) & set(cb)
    prec = len(inter) / len(cb) if cb else 0.0
    rec = len(inter) / len(ca) if ca else 0.0
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
    field_hits = 0
    field_tot = 0
    for k in inter:
        for fld in ("relation", "effect", "organism", "study"):
            field_tot += 1
            if ca[k].get(fld) == cb[k].get(fld):
                field_hits += 1
        if "direction" in ca[k] or "direction" in cb[k]:
            field_tot += 1
            da, db = ca[k].get("direction"), cb[k].get("direction")
            va = da.get("value") if isinstance(da, dict) else da
            vb = db.get("value") if isinstance(db, dict) else db
            if va == vb:
                field_hits += 1
    return {
        "pair_f1": round(f1, 4),
        "field_acc": round(field_hits / field_tot, 4) if field_tot else 0.0,
        "shared_pairs": len(inter),
        "baseline_pairs": len(ca),
        "candidate_pairs": len(cb),
    }


def score_review(a: dict, b: dict) -> dict:
    va = {v.get("slot"): v.get("choice") for v in (a.get("verdicts") or []) if isinstance(v, dict) and v.get("slot") is not None}
    vb = {v.get("slot"): v.get("choice") for v in (b.get("verdicts") or []) if isinstance(v, dict) and v.get("slot") is not None}
    slots = sorted(set(va) | set(vb), key=str)
    if not slots:
        return {"slot_acc": 1.0}
    hits = sum(1 for s in slots if va.get(s) == vb.get(s))
    return {"slot_acc": round(hits / len(slots), 4), "slots": len(slots)}


def score_verify(a: dict, b: dict) -> dict:
    rel_ok = a.get("relation") == b.get("relation")
    ev_ok = (a.get("evidence") == b.get("evidence")) if rel_ok else False
    return {"relation_match": rel_ok, "evidence_match": ev_ok}


def cmd_diff_eval(args: argparse.Namespace) -> int:
    base = load_eval_dir(args.baseline_dir)
    cand = load_eval_dir(args.candidate_dir)
    shared = sorted(set(base) & set(cand))
    if not shared:
        print("No overlapping unit_ids between baseline_dir and candidate_dir.", file=sys.stderr)
        return 1

    per_unit = []
    extract_f1s, extract_flds, review_accs, verify_rels = [], [], [], []
    for uid in shared:
        ba = base[uid].get("answer", base[uid])
        ca = cand[uid].get("answer", cand[uid])
        kind = base[uid].get("kind") or ("extract" if "claims" in ba else "review" if "verdicts" in ba else "verify" if "relation" in ba else "link")
        if kind == "extract":
            sc = score_extract(ba, ca)
            extract_f1s.append(sc["pair_f1"])
            extract_flds.append(sc["field_acc"])
        elif kind == "review":
            sc = score_review(ba, ca)
            review_accs.append(sc["slot_acc"])
        elif kind == "verify":
            sc = score_verify(ba, ca)
            verify_rels.append(1.0 if sc["relation_match"] else 0.0)
        else:
            sc = {"exact_match": ba == ca}
        per_unit.append({"unit_id": uid, "kind": kind, **sc})

    summary = {
        "note": "Measures self-agreement between baseline and candidate answers (regression check, not ground-truth accuracy).",
        "units_compared": len(shared),
        "extract_mean_pair_f1": round(sum(extract_f1s) / len(extract_f1s), 4) if extract_f1s else None,
        "extract_mean_field_acc": round(sum(extract_flds) / len(extract_flds), 4) if extract_flds else None,
        "review_mean_slot_acc": round(sum(review_accs) / len(review_accs), 4) if review_accs else None,
        "verify_relation_acc": round(sum(verify_rels) / len(verify_rels), 4) if verify_rels else None,
    }
    if args.verbose:
        summary["per_unit"] = per_unit
    print(json.dumps(summary, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure exact token usage (WTU) and offline replay agreement")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_tok = sub.add_parser("tokens", help="Measure exact WTU and API-equivalent cost from transcripts or logs")
    p_tok.add_argument("targets", nargs="*", help="Conversation UUIDs or paths to transcript.jsonl files")
    p_tok.add_argument("--task-log", action="append", help="Parse all child agent UUIDs from one or more run_workflow task-*.log files (repeatable)")
    p_tok.add_argument("--run-log", help="Parse usage objects from state/run_log.jsonl (agy CLI runs)")
    p_tok.add_argument("--separate-thinking", action="store_true", help="Add usage.thinking_tokens to usage.output_tokens for --run-log (only if not already combined)")
    p_tok.add_argument("--brain-root", default="~/.gemini/antigravity/brain", help="Antigravity brain root directory")
    p_tok.add_argument("--units", type=int, help="Override denominator (submitted unit count)")
    p_tok.add_argument("--trust", type=float, help="Optional settled leaderboard trust (0..1) for THIS arm to compute effective WTU per agreed unit")
    p_tok.add_argument("--model-filter", default="", help="Filter --run-log rows containing this model substring")
    p_tok.add_argument("--include-preflight", action="store_true", help="Include pre-flight git pull agent from --task-log")
    p_tok.add_argument("--label", default="", help="Label for this benchmark report")
    p_tok.add_argument("--save", help="Save JSON report to path for later `compare`")
    p_tok.add_argument("--verbose", action="store_true", help="Include per-conversation breakdown")
    p_tok.set_defaults(func=cmd_tokens)

    p_cmp = sub.add_parser("compare", help="Compare two saved JSON reports from `benchmark.py tokens --save`")
    p_cmp.add_argument("baseline", help="Baseline JSON report")
    p_cmp.add_argument("candidate", help="Optimized candidate JSON report")
    p_cmp.set_defaults(func=cmd_compare)

    p_rep = sub.add_parser("replay", help="Offline A/B replay of archived units via claude or agy CLI (never touches live desk)")
    p_rep.add_argument("baseline_dir", help="Directory of archived unit JSONs (e.g. state/eval_archive/baseline)")
    p_rep.add_argument("--out-tag", required=True, help="Output subdirectory tag under state/eval_archive/")
    p_rep.add_argument("--backend", default="auto", choices=["auto", "claude", "agy"], help="Model CLI (default: claude if installed)")
    p_rep.add_argument("--model", default="", help="Candidate model (claude: sonnet|opus|haiku or full id; agy: e.g. gemini-4-neon)")
    p_rep.add_argument("--effort", default="medium", help="Candidate effort (default: medium)")
    p_rep.add_argument("--rubric", default="", help="Optional alternative rubric markdown file to test")
    p_rep.add_argument("--limit", type=int, default=0, help="Optional max archived units to replay")
    p_rep.add_argument("--timeout", default="5m", help="Per-unit time limit (default: 5m)")
    p_rep.add_argument("--dry-run", action="store_true", help="Show replay plan without invoking a model")
    p_rep.set_defaults(func=cmd_replay)

    p_de = sub.add_parser("diff-eval", help="Compare offline replay answers between two directories (baseline self-agreement check)")
    p_de.add_argument("baseline_dir", help="Directory of baseline archived unit JSONs")
    p_de.add_argument("candidate_dir", help="Directory of candidate replayed unit JSONs")
    p_de.add_argument("--verbose", action="store_true", help="Print per-unit scores")
    p_de.set_defaults(func=cmd_diff_eval)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
