#!/usr/bin/env python3
"""Measure token use (WTU) and API-equivalent cost for raredx-agent runs.

Subcommands:
  - tokens:    Parse Antigravity transcript.jsonl files, workflow task-*.log files,
               or state/run_log.jsonl (from run_og_claims.py) and compute exact uncached input,
               cached read, output/thinking tokens, Cost-Weighted Token Units (WTU),
               and API-equivalent cost.
  - compare:   Compare two saved JSON reports from `benchmark.py tokens --save ...`.
"""

import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import claude_cli  # noqa: E402

WORKSPACE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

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
                row = json.loads(ln)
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
                mod = str(row.get("model") or "unknown")
                cost, known = compute_cost_usd(uncached, cache_in, out_tok, mod)
                if not known:
                    unknown_models.add(mod)
                records.append({
                    "source": row.get("unit", "unit"),
                    "model": mod,
                    "turns": 1,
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
            m_sub = re.search(r'"submitted":\s*(\d+)', txt)
            if m_sub:
                inferred_units += int(m_sub.group(1))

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


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure exact token usage (WTU) and API-equivalent cost")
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

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
