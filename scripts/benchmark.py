#!/usr/bin/env python3
"""Measure true token efficiency (WTU) and offline replay accuracy for raredx-agent.

Subcommands:
  - tokens:    Parse Antigravity transcript.jsonl files, workflow task-*.log files,
               or state/run_log.jsonl (from agy CLI) and compute exact uncached input,
               cached read, output/thinking tokens, Cost-Weighted Token Units (WTU),
               and API-equivalent cost.
  - compare:   Compare two saved JSON reports from `benchmark.py tokens --save ...`.
  - diff-eval: Compare two directories of archived/replayed unit answers to measure
               exact agreement % before deploying an optimization to your live key.
"""

import argparse
import glob
import json
import os
import re
import sys

# Standard API rates per 1M tokens: (uncached_input, cache_read, output_and_thinking)
MODEL_RATES = {
    "gemini-4-neon": (3.00, 0.15, 15.00),
    "gemini-4-hydrogen": (1.50, 0.075, 7.50),
    "gemini-4-carbon": (4.00, 0.20, 20.00),
    "claude-sonnet-5.5": (2.00, 0.10, 10.00),
    "claude-opus-5.5": (4.00, 0.20, 20.00),
}

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
AGENT_LINE_RE = re.compile(r"\[agent:[^\]]+\].*?\(([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\)")


def match_rates(model_name: str) -> tuple:
    m = (model_name or "").lower()
    for prefix, rates in MODEL_RATES.items():
        if prefix in m:
            return rates
    return MODEL_RATES["gemini-4-neon"]


def compute_wtu(uncached_in: int, cache_read: int, output_tok: int) -> float:
    """Cost-Weighted Token Units (normalized to 1.0x uncached input, 0.05x cache, 5.0x output)."""
    return uncached_in + 0.05 * cache_read + 5.0 * output_tok


def compute_cost_usd(uncached_in: int, cache_read: int, output_tok: int, model_name: str) -> float:
    r_in, r_cache, r_out = match_rates(model_name)
    return (uncached_in * r_in + cache_read * r_cache + output_tok * r_out) / 1_000_000.0


def parse_transcript(path: str) -> dict:
    """Parse an Antigravity transcript.jsonl file.

    In Antigravity PLANNER_RESPONSE records, `input_tokens` is strictly the
    uncached (newly billed) input tokens for that turn, while `cache_read_tokens`
    is the cached prefix read separately (total prompt = input_tokens + cache_read_tokens).
    """
    turns = 0
    uncached_in = 0
    cache_in = 0
    out_tok = 0
    cost = 0.0
    models = {}
    with open(path, "r", encoding="utf-8") as f:
        for ln in f:
            ln = ln.strip()
            if not ln:
                continue
            row = json.loads(ln)
            if row.get("type") != "PLANNER_RESPONSE":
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
            cost += compute_cost_usd(it, ct, ot, mod)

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

    if args.run_log:
        with open(args.run_log, "r", encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                row = json.loads(ln)
                u = row.get("usage")
                if not isinstance(u, dict) or not u:
                    continue
                if args.model_filter and args.model_filter not in str(row.get("model", "")):
                    continue
                uncached = int(u.get("input_tokens") or 0)
                cache_in = int(u.get("cache_read_tokens") or 0)
                out_tok = int(u.get("output_tokens") or 0) + int(u.get("thinking_tokens") or 0)
                mod = str(row.get("model") or "unknown")
                records.append({
                    "source": row.get("unit", "unit"),
                    "model": mod,
                    "turns": 1,
                    "uncached_input_tokens": uncached,
                    "cache_read_tokens": cache_in,
                    "total_prompt_tokens": uncached + cache_in,
                    "output_tokens": out_tok,
                    "wtu": round(compute_wtu(uncached, cache_in, out_tok), 1),
                    "est_api_usd": round(compute_cost_usd(uncached, cache_in, out_tok, mod), 4),
                })
                if row.get("action") == "submitted":
                    inferred_units += 1

    conv_targets = list(args.targets or [])
    if args.task_log:
        seen = set()
        for tl in args.task_log:
            txt = open(tl, "r", encoding="utf-8", errors="replace").read()
            for m in AGENT_LINE_RE.finditer(txt):
                line = m.group(0)
                cid = m.group(1)
                if "Pre-flight" in line and not args.include_preflight:
                    continue
                if cid not in seen:
                    seen.add(cid)
                    conv_targets.append(cid)
            m_sub = re.search(r'"submitted":\s*(\d+)', txt)
            if m_sub:
                inferred_units += int(m_sub.group(1))

    for t in conv_targets:
        tp = resolve_transcript_path(t, brain_root)
        if not os.path.isfile(tp):
            missing.append(tp)
            continue
        records.append(parse_transcript(tp))

    if not records:
        print("No readable transcripts or token usage entries found.", file=sys.stderr)
        if missing:
            print(f"Missing ({len(missing)}): {missing[:3]}", file=sys.stderr)
            print("Note: If running inside a sandboxed agent, run this command from your host terminal to read sibling brain/<id> transcripts.", file=sys.stderr)
        return 1

    tot_turns = sum(r["turns"] for r in records)
    tot_uncached = sum(r["uncached_input_tokens"] for r in records)
    tot_cache = sum(r["cache_read_tokens"] for r in records)
    tot_out = sum(r["output_tokens"] for r in records)
    tot_wtu = sum(r["wtu"] for r in records)
    tot_usd = sum(r["est_api_usd"] for r in records)

    units = args.units or inferred_units or len(records)
    report = {
        "label": args.label or "run",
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

    # Print concise summary (omit verbose items unless --verbose)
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
    b = json.load(open(args.baseline, "r", encoding="utf-8"))
    c = json.load(open(args.candidate, "r", encoding="utf-8"))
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
    print(json.dumps(summary, indent=2))
    return 0


def load_eval_dir(path: str) -> dict:
    out = {}
    for p in sorted(glob.glob(os.path.join(path, "*.json"))):
        obj = json.load(open(p, "r", encoding="utf-8"))
        uid = obj.get("unit_id") or os.path.basename(p)[:-5]
        out[uid] = obj
    return out


def score_extract(a: dict, b: dict) -> dict:
    ca = {(c["subject"], c["object"]): c for c in a.get("claims", [])}
    cb = {(c["subject"], c["object"]): c for c in b.get("claims", [])}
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
            if (ca[k].get("direction") or {}).get("value") == (cb[k].get("direction") or {}).get("value"):
                field_hits += 1
    return {
        "pair_f1": round(f1, 4),
        "field_acc": round(field_hits / field_tot, 4) if field_tot else 0.0,
        "shared_pairs": len(inter),
        "baseline_pairs": len(ca),
        "candidate_pairs": len(cb),
    }


def score_review(a: dict, b: dict) -> dict:
    va = {v["slot"]: v["choice"] for v in a.get("verdicts", [])}
    vb = {v["slot"]: v["choice"] for v in b.get("verdicts", [])}
    slots = sorted(set(va) | set(vb))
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
    p_tok.add_argument("--brain-root", default="~/.gemini/antigravity/brain", help="Antigravity brain root directory")
    p_tok.add_argument("--units", type=int, help="Override denominator (submitted unit count)")
    p_tok.add_argument("--trust", type=float, help="Optional leaderboard trust (0..1) to compute effective WTU per agreed unit")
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

    p_de = sub.add_parser("diff-eval", help="Compare offline replay answers between two directories")
    p_de.add_argument("baseline_dir", help="Directory of baseline archived unit JSONs")
    p_de.add_argument("candidate_dir", help="Directory of candidate replayed unit JSONs")
    p_de.add_argument("--verbose", action="store_true", help="Print per-unit scores")
    p_de.set_defaults(func=cmd_diff_eval)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
