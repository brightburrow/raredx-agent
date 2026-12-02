#!/usr/bin/env python3
"""Zero-token deterministic helper for the pequalnp.com/rd (Rare Diseases Map) workflow.

Capabilities:
  - lookup:         Fast local CLI search over rare-diseases/data/release.<PREFIX>.jsonl
  - check-trivial:  Zero-token check for mathematically empty EXTRACT units (no legal subject/object)
  - build-answer:   Resolve quote-only draft JSON to exact UTF-8 byte spans / VERIFY sids /
                    READ quotes, write .pnp/raredx/<unit>.answer.json, and run rare.sh check
                    (optional --archive saves locally to state/eval_archive/<tag>/<unit>.json)
  - submit:         Read kind/level/points from held unit JSON, auto-beat if lease is near
                    expiry, run rare.sh answer, log to state/run_log.jsonl, and clean up
                    both .draft.json and .answer.json
  - release:        Release a held unit, log outcome, and clean up .draft.json/.answer.json
  - clean-orphans:  Remove leftover .answer.json/.draft.json for already-finished units
  - check-upstream: Compare rare-diseases/tools/rare.sh (and optionally join.txt) against
                    scripts/upstream_pin.json so upstream rule changes are caught immediately
  - held:           Inspect currently held units in rare-diseases/.pnp/raredx/
  - log-result:     Append a unit outcome to state/run_log.jsonl
  - stats:          Summarize persistent run history and local key tag (never prints .pnp/key)
"""

import argparse
import collections
import datetime
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import time

WORKSPACE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_DIR = os.path.join(WORKSPACE, "rare-diseases")
DATA_DIR = os.path.join(REPO_DIR, "data")
PNP_DIR = os.path.join(REPO_DIR, ".pnp")
RX_DIR = os.path.join(PNP_DIR, "raredx")
STATE_DIR = os.path.join(WORKSPACE, "state")
ARCHIVE_DIR = os.path.join(STATE_DIR, "eval_archive")
RUN_LOG = os.path.join(STATE_DIR, "run_log.jsonl")
CONFIG_PATH = os.path.join(STATE_DIR, "config.json")
RARE_SH = os.path.join(REPO_DIR, "tools", "rare.sh")
UPSTREAM_PIN_PATH = os.path.join(WORKSPACE, "scripts", "upstream_pin.json")

PREFIXES_BY_KIND = {
    "drug": ["CHEMBL", "UNII", "RXCUI"],
    "drug_read": ["CHEMBL", "UNII"],
    "target": ["UNIPROT"],
    "disease": ["MONDO", "ORPHA"],
    "phenotype": ["HP"],
}

LEGAL_EXTRACT_SUBJECT_KINDS = {"drug", "target"}
LEGAL_EXTRACT_OBJECT_KINDS = {"target", "pathway", "disease", "phenotype"}

VF_SID_RE = re.compile(r"^\[([A-Za-z0-9:_.-]{1,40})\] (.*)$")

# Non-mutating heuristic warning for clinical drug doses inside EXTRACT/READ spans
# (does not flag molar concentration potency units uM/nM/mM/pM/M)
DOSE_WARN_RE = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:mg|mcg|ug|µg|g|iu|units?)\s*(?:/\s*(?:kg|day|d|m2|h|hr|wk|week|dose)|daily|once|twice|bid|tid|qid|q\d+h|po|iv|sc|im|oral)\b"
    r"|\b\d+(?:\.\d+)?\s*(?:mg|mcg|µg)\b",
    re.IGNORECASE,
)

# Non-mutating heuristic warning for gene-causes direction.span that cites only a bare mutation class
BARE_MUTATION_RE = re.compile(
    r"\b(?:missense|nonsense|frameshift|splice[- ]site|truncating|deletion|duplication|insertion|mutations?|variants?)\b",
    re.IGNORECASE,
)
FUNCTIONAL_CUE_RE = re.compile(
    r"\b(?:los[st]|deficien\w*|absen\w*|inactivat\w*|reduc\w*|impair\w*|disrupt\w*|defect\w*|"
    r"activat\w*|constitutiv\w*|overactiv\w*|overexpress\w*|amplif\w*|gain[- ]of[- ]function|"
    r"loss[- ]of[- ]function|haploinsufficien\w*|null|abolish\w*|hyperactiv\w*|deplet\w*|silenc\w*|knockout|knockdown)\b",
    re.IGNORECASE,
)


def norm_text(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def collapse_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def sanitize_tag(tag: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (tag or "baseline").strip()).strip("-.")
    return cleaned or "baseline"


def load_table(prefix: str) -> list:
    path = os.path.join(DATA_DIR, f"release.{prefix}.jsonl")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Missing ontology table: {path}")
    rows = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rows.append(json.loads(line))
    return rows


def append_run_log(
    unit: str,
    kind: str,
    level: str,
    points: float,
    model: str,
    action: str,
    reason: str = "",
    usage_json: str = "",
) -> dict:
    os.makedirs(STATE_DIR, exist_ok=True)
    entry = {
        "at": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
        "unit": unit,
        "kind": kind,
        "level": level or "",
        "points": points,
        "model": model,
        "action": action,
        "reason": reason or "",
    }
    if usage_json:
        try:
            entry["usage"] = json.loads(usage_json) if isinstance(usage_json, str) else usage_json
        except Exception:
            pass
    with open(RUN_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def parse_iso_utc(ts: str):
    if not ts or not isinstance(ts, str):
        return None
    try:
        return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def lease_seconds_remaining(unit_data: dict) -> float:
    exp = ((unit_data or {}).get("lease") or {}).get("expires_at")
    dt = parse_iso_utc(exp)
    if dt is None:
        return float("inf")
    now = datetime.datetime.now(datetime.timezone.utc)
    return (dt - now).total_seconds()


def run_rare_cmd(rare_args: list, pnp_model: str = "", pnp_link: str = "") -> subprocess.CompletedProcess:
    env = os.environ.copy()
    if pnp_model:
        env["PNP_MODEL"] = pnp_model
    if pnp_link:
        env["PNP_LINK"] = pnp_link
    return subprocess.run([RARE_SH] + rare_args, cwd=REPO_DIR, env=env, capture_output=True, text=True)


def cleanup_unit_artifacts(uid: str, remove_answer: bool = True, remove_draft: bool = True) -> None:
    if remove_draft:
        p = os.path.join(RX_DIR, f"{uid}.draft.json")
        if os.path.isfile(p):
            os.remove(p)
    if remove_answer:
        p = os.path.join(RX_DIR, f"{uid}.answer.json")
        if os.path.isfile(p):
            os.remove(p)


def cmd_lookup(args: argparse.Namespace) -> int:
    if args.for_kind:
        prefixes = PREFIXES_BY_KIND[args.for_kind]
    elif args.prefix:
        prefixes = [args.prefix.upper()]
    else:
        print("Error: specify either a PREFIX (e.g. UNIPROT) or --for <drug|drug_read|target|disease|phenotype>", file=sys.stderr)
        return 2

    query_raw = args.query.strip()
    query_upper = query_raw.upper()
    query_norm = norm_text(query_raw)
    query_tokens = set(query_norm.split())
    if not query_norm and not query_raw:
        print("Error: empty query", file=sys.stderr)
        return 2

    hits = []
    for prefix in prefixes:
        rows = load_table(prefix)
        for row in rows:
            if row.get("obsolete") and not args.include_obsolete:
                continue
            rid = row["id"]
            local_id = rid.split(":", 1)[1] if ":" in rid else rid
            label = row.get("label") or ""
            synonyms = row.get("synonyms") or []

            score = None
            matched = None
            match_type = None

            if query_upper == rid.upper() or query_upper == local_id.upper():
                score, matched, match_type = 0, rid, "exact_id"
            else:
                ln = norm_text(label)
                if ln == query_norm:
                    score, matched, match_type = 1, label, "exact_label"
                else:
                    for syn in synonyms:
                        if norm_text(syn) == query_norm:
                            score, matched, match_type = 2, syn, "exact_synonym"
                            break
                if score is None:
                    if ln.startswith(query_norm):
                        score, matched, match_type = 3, label, "prefix_label"
                    else:
                        for syn in synonyms:
                            if norm_text(syn).startswith(query_norm):
                                score, matched, match_type = 4, syn, "prefix_synonym"
                                break
                if score is None and query_tokens:
                    ltoks = set(ln.split())
                    if query_tokens.issubset(ltoks):
                        score, matched, match_type = 5, label, "tokens_label"
                    else:
                        for syn in synonyms:
                            if query_tokens.issubset(set(norm_text(syn).split())):
                                score, matched, match_type = 6, syn, "tokens_synonym"
                                break
                if score is None and len(query_norm) >= 3:
                    if query_norm in ln:
                        score, matched, match_type = 7, label, "substr_label"
                    else:
                        for syn in synonyms:
                            if query_norm in norm_text(syn):
                                score, matched, match_type = 8, syn, "substr_synonym"
                                break

            if score is not None:
                hits.append((score, len(label), rid, label, matched, match_type, bool(row.get("obsolete"))))

    hits.sort(key=lambda x: (x[0], x[1], x[2]))
    for h in hits[: args.limit]:
        out = {
            "id": h[2],
            "label": h[3],
            "matched": h[4],
            "match_type": h[5],
        }
        if h[6]:
            out["obsolete"] = True
        print(json.dumps(out, ensure_ascii=False))
    if not hits:
        print(f"No matches in {prefixes} for {query_raw!r}", file=sys.stderr)
        return 1
    return 0


def is_trivially_empty_extract(gap: dict) -> tuple:
    """Return (is_empty, reason) ONLY when no schema-legal claim is mathematically possible."""
    if gap.get("kind") != "extract":
        return False, "not an extract unit"
    if "mentions" not in gap:
        return False, "mentions list not present"
    mentions = gap["mentions"] or []
    if not mentions:
        return True, "zero mentions listed"
    kinds = {m.get("kind") for m in mentions}
    has_subject = bool(kinds & LEGAL_EXTRACT_SUBJECT_KINDS)
    has_object = bool(kinds & LEGAL_EXTRACT_OBJECT_KINDS)
    if not has_subject:
        return True, f"no legal subject mention (only kinds={sorted(kinds)})"
    if not has_object:
        return True, f"no legal object mention (only kinds={sorted(kinds)})"
    return False, "legal subject and object mentions exist"


def cmd_check_trivial(args: argparse.Namespace) -> int:
    uid = args.unit
    unit_json_path = os.path.join(RX_DIR, f"{uid}.json")
    if not os.path.isfile(unit_json_path):
        print(f"Error: held unit not found at {unit_json_path}", file=sys.stderr)
        return 1
    with open(unit_json_path, "r", encoding="utf-8") as f:
        gap = json.load(f)["gap"]
    trivial, reason = is_trivially_empty_extract(gap)
    if not trivial:
        print(f"NON_TRIVIAL: {reason}")
        return 1
    print(f"TRIVIAL_EMPTY: {reason}")
    if args.write:
        out_path = os.path.join(RX_DIR, f"{uid}.answer.json")
        with open(out_path, "w", encoding="utf-8") as f:
            f.write('{"claims": []}\n')
        proc = subprocess.run([RARE_SH, "check", uid, out_path], cwd=REPO_DIR, capture_output=True, text=True)
        if proc.stdout.strip():
            print(proc.stdout.strip())
        if proc.stderr.strip():
            print(proc.stderr.strip(), file=sys.stderr)
        return proc.returncode
    return 0


def find_byte_spans(passage_bytes: bytes, quote: str) -> list:
    qb = quote.encode("utf-8")
    if not qb:
        return []
    return [(m.start(), m.end()) for m in re.finditer(re.escape(qb), passage_bytes)]


def context_snippet(passage_bytes: bytes, start: int, end: int, pad: int = 40) -> str:
    lo = max(0, start - pad)
    hi = min(len(passage_bytes), end + pad)
    return passage_bytes[lo:hi].decode("utf-8", "replace").replace("\n", " ")


def resolve_span_item(passage_bytes: bytes, item, prefer_ranges=None, label="span") -> dict:
    if isinstance(item, str):
        quote = item
        explicit_start = None
        explicit_end = None
    elif isinstance(item, dict):
        quote = item.get("quote")
        explicit_start = item.get("start")
        explicit_end = item.get("end")
    else:
        raise ValueError(f"{label}: expected quote string or span object")

    if not isinstance(quote, str) or not quote:
        raise ValueError(f"{label}: missing non-empty quote string")

    if isinstance(explicit_start, int) and isinstance(explicit_end, int):
        if passage_bytes[explicit_start:explicit_end] == quote.encode("utf-8"):
            return {"start": explicit_start, "end": explicit_end, "quote": quote}

    matches = find_byte_spans(passage_bytes, quote)
    if not matches:
        raise ValueError(f"{label}: quote not found verbatim in passage: {quote!r}")
    if len(matches) == 1:
        s, e = matches[0]
        return {"start": s, "end": e, "quote": quote}

    if prefer_ranges:
        best_score = -1
        best = []
        for s, e in matches:
            covered = sum(1 for (ms, me) in prefer_ranges if s <= ms and me <= e)
            if covered > best_score:
                best_score = covered
                best = [(s, e)]
            elif covered == best_score:
                best.append((s, e))
        if len(best) == 1 and best_score > 0:
            s, e = best[0]
            return {"start": s, "end": e, "quote": quote}

    lines = [f"{label}: quote appears {len(matches)} times; add a few surrounding words or pass explicit start/end:"]
    for s, e in matches[:5]:
        lines.append(f"  bytes {s}..{e}: ...{context_snippet(passage_bytes, s, e)}...")
    raise ValueError("\n".join(lines))


def build_extract(draft: dict, gap: dict, passage_bytes: bytes) -> tuple:
    warnings = []
    if not isinstance(draft, dict) or "claims" not in draft or not isinstance(draft["claims"], list):
        raise ValueError('EXTRACT draft must be {"claims": [...]}')

    mentions = gap.get("mentions") or []
    out_claims = []
    for i, c in enumerate(draft["claims"]):
        if not isinstance(c, dict):
            raise ValueError(f"claims[{i}] must be an object")
        c_out = {}
        for k in ("subject", "relation", "object", "effect", "organism", "study", "n_subjects", "study_id", "potency"):
            if k in c and c[k] is not None:
                c_out[k] = c[k]

        subj = c_out.get("subject")
        obj = c_out.get("object")
        prefer = [
            (m["start"], m["end"])
            for m in mentions
            if (subj and subj in m.get("ids", [])) or (obj and obj in m.get("ids", []))
        ]

        raw_spans = c.get("spans") if "spans" in c else c.get("quotes")
        if not isinstance(raw_spans, list) or not raw_spans:
            raise ValueError(f"claims[{i}]: provide non-empty 'quotes' or 'spans'")
        resolved_spans = []
        for j, sp in enumerate(raw_spans):
            r = resolve_span_item(passage_bytes, sp, prefer_ranges=prefer, label=f"claims[{i}].spans[{j}]")
            if DOSE_WARN_RE.search(r["quote"]):
                warnings.append(
                    f"WARNING: claims[{i}].spans[{j}] may contain a drug dose ({r['quote']!r}). "
                    "Per join.txt, choose a span without doses or omit the claim if only support holds a dose."
                )
            resolved_spans.append(r)
        c_out["spans"] = resolved_spans

        if "direction" in c and c["direction"] is not None:
            d = c["direction"]
            if not isinstance(d, dict) or "value" not in d:
                raise ValueError(f"claims[{i}].direction must be an object with 'value'")
            val = d["value"]
            if val == "unclear":
                c_out["direction"] = {"value": "unclear"}
            else:
                dsp = d.get("span") if "span" in d else d.get("quote")
                if not dsp:
                    raise ValueError(f"claims[{i}].direction ({val}) requires 'quote' or 'span'")
                resolved_dspan = resolve_span_item(
                    passage_bytes, dsp, prefer_ranges=prefer, label=f"claims[{i}].direction.span"
                )
                if BARE_MUTATION_RE.search(resolved_dspan["quote"]) and not FUNCTIONAL_CUE_RE.search(resolved_dspan["quote"]):
                    warnings.append(
                        f"WARNING: claims[{i}].direction={val} cites {resolved_dspan['quote']!r}, which mentions a mutation class "
                        "without an obvious loss/gain cue. Double-check join.txt: if the passage does not explicitly state "
                        "loss or gain of this gene's own function, use direction.value='unclear'."
                    )
                c_out["direction"] = {"value": val, "span": resolved_dspan}
        out_claims.append(c_out)

    return {"claims": out_claims}, warnings


def build_review(draft: dict, passage_bytes: bytes) -> tuple:
    if not isinstance(draft, dict) or "verdicts" not in draft or not isinstance(draft["verdicts"], list):
        raise ValueError('REVIEW draft must be {"verdicts": [...]}')
    out_verdicts = []
    for i, v in enumerate(draft["verdicts"]):
        if not isinstance(v, dict):
            raise ValueError(f"verdicts[{i}] must be an object")
        choice = v.get("choice")
        v_out = {"slot": v.get("slot"), "choice": choice}
        if choice in ("a", "b"):
            raw_spans = v.get("spans") if "spans" in v else v.get("quotes")
            if not isinstance(raw_spans, list) or not raw_spans:
                raise ValueError(f"verdicts[{i}] (choice={choice}) requires non-empty 'quotes' or 'spans'")
            v_out["spans"] = [
                resolve_span_item(passage_bytes, sp, label=f"verdicts[{i}].spans[{j}]")
                for j, sp in enumerate(raw_spans)
            ]
        out_verdicts.append(v_out)
    return {"verdicts": out_verdicts}, []


def build_verify(draft: dict, passage_bytes: bytes) -> tuple:
    if not isinstance(draft, dict) or "relation" not in draft:
        raise ValueError('VERIFY draft must be {"relation": ...}')
    rel = draft["relation"]
    if rel == "not_stated":
        out = {"relation": "not_stated"}
        if isinstance(draft.get("population"), str) and draft["population"].strip():
            out["population"] = draft["population"].strip()
        return out, []

    sent_lines = []
    for ln in passage_bytes.decode("utf-8").split("\n"):
        m = VF_SID_RE.match(ln)
        if m:
            sent_lines.append((m.group(1), m.group(2)))
    by_sid = dict(sent_lines)

    raw_qs = draft.get("quotes") or []
    if not isinstance(raw_qs, list) or not raw_qs:
        raise ValueError(f"VERIFY relation={rel} requires 1 to 3 quotes")

    resolved_qs = []
    for i, item in enumerate(raw_qs):
        if isinstance(item, str):
            sid, q = None, item
        elif isinstance(item, dict):
            sid, q = item.get("sid"), item.get("quote")
        else:
            raise ValueError(f"quotes[{i}] must be a string or {{sid, quote}}")
        if not isinstance(q, str) or not (8 <= len(q) <= 400):
            raise ValueError(f"quotes[{i}].quote must be 8 to 400 characters")
        if sid:
            if sid not in by_sid:
                raise ValueError(f"quotes[{i}].sid {sid!r} not found in unit sentences")
            if q not in by_sid[sid]:
                raise ValueError(f"quotes[{i}].quote not verbatim inside sentence [{sid}]")
            resolved_qs.append({"sid": sid, "quote": q})
        else:
            hits = [s for s, txt in sent_lines if q in txt]
            if not hits:
                raise ValueError(f"quotes[{i}]: quote not found inside any single sentence: {q!r}")
            if len(hits) > 1:
                raise ValueError(f"quotes[{i}]: quote matches multiple sentences ({hits}); specify explicit 'sid'")
            resolved_qs.append({"sid": hits[0], "quote": q})

    out = {"relation": rel, "evidence": draft.get("evidence"), "quotes": resolved_qs}
    if isinstance(draft.get("population"), str) and draft["population"].strip():
        out["population"] = draft["population"].strip()
    return out, []


def build_read(draft: dict, uid: str, paper_text: str = None) -> tuple:
    warnings = []
    if paper_text is None:
        paper_path = os.path.join(RX_DIR, f"{uid}.paper.txt")
        if not os.path.isfile(paper_path):
            raise FileNotFoundError(f"Paper not fetched yet: run tools/rare.sh paper {uid}")
        with open(paper_path, "r", encoding="utf-8", errors="replace") as f:
            paper_text = f.read()
    paper_collapsed = collapse_ws(paper_text)

    if not isinstance(draft, dict) or "claims" not in draft or not isinstance(draft["claims"], list):
        raise ValueError('READ draft must be {"claims": [...]}')

    table_cache = {}
    out_claims = []
    for i, c in enumerate(draft["claims"]):
        if not isinstance(c, dict):
            raise ValueError(f"claims[{i}] must be an object")
        qs = [collapse_ws(q) for q in (c.get("quotes") or [])]
        for j, q in enumerate(qs):
            if not (20 <= len(q) <= 400):
                raise ValueError(f"claims[{i}].quotes[{j}] length is {len(q)} (must be 20..400)")
            if q not in paper_collapsed:
                raise ValueError(f"claims[{i}].quotes[{j}] not found verbatim in paper text: {q!r}")
            if DOSE_WARN_RE.search(q):
                warnings.append(f"WARNING: claims[{i}].quotes[{j}] may contain a drug dose ({q!r}).")

        for field in ("subject", "object"):
            val = c.get(field, "")
            if isinstance(val, str) and ":" in val:
                pre = val.split(":", 1)[0]
                if pre not in table_cache:
                    try:
                        table_cache[pre] = {r["id"]: r for r in load_table(pre)}
                    except FileNotFoundError:
                        table_cache[pre] = {}
                row = table_cache[pre].get(val)
                if row is None:
                    raise ValueError(f"claims[{i}].{field} {val} not found in data/release.{pre}.jsonl")
                if row.get("obsolete"):
                    warnings.append(f"WARNING: claims[{i}].{field} {val} ({row.get('label')}) is marked obsolete")

        out_claims.append({
            "type": c.get("type"),
            "subject": c.get("subject"),
            "object": c.get("object"),
            "effect": c.get("effect"),
            "evidence": c.get("evidence"),
            "section": c.get("section"),
            "quotes": qs,
        })

    return {"claims": out_claims}, warnings


def build_link(draft: dict) -> tuple:
    warnings = []
    if not isinstance(draft, dict) or not isinstance(draft.get("id"), str):
        raise ValueError('LINK draft must be {"id": "<PREFIX>:<local>"}')
    val = draft["id"].strip()
    pre = val.split(":", 1)[0] if ":" in val else ""
    try:
        rows = {r["id"]: r for r in load_table(pre)}
    except FileNotFoundError:
        rows = {}
    if val in rows:
        row = rows[val]
        if row.get("obsolete"):
            warnings.append(f"WARNING: {val} ({row.get('label')}) is marked obsolete")
        else:
            print(f"LINK MATCH: {val} -> {row.get('label')} (synonyms: {row.get('synonyms', [])[:5]})")
    return {"id": val}, warnings


def save_eval_archive(
    uid: str,
    unit_data: dict,
    passage_bytes: bytes,
    answer: dict,
    tag: str,
    archive_root: str = None,
) -> str:
    """Save unit inputs + validated answer locally (gitignored) under state/eval_archive/<tag>/<uid>.json."""
    safe_tag = sanitize_tag(tag)
    base_dir = os.path.join(archive_root or ARCHIVE_DIR, safe_tag)
    os.makedirs(base_dir, exist_ok=True)
    safe_gap = dict(unit_data.get("gap") or {})
    record = {
        "archived_at": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
        "tag": safe_tag,
        "unit_id": uid,
        "kind": safe_gap.get("kind"),
        "level": ((unit_data.get("lease") or {}).get("terms") or {}).get("level", unit_data.get("level", "")),
        "gap": safe_gap,
        "passage_text": passage_bytes.decode("utf-8", "replace") if passage_bytes else None,
        "answer": answer,
    }
    out_path = os.path.join(base_dir, f"{uid}.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return out_path


def cmd_build_answer(args: argparse.Namespace) -> int:
    uid = args.unit
    if args.unit_file:
        with open(args.unit_file, "r", encoding="utf-8") as f:
            unit_data = json.load(f)
        gap = unit_data["gap"]
        kind = gap["kind"]
        ptxt = unit_data.get("passage_text")
        passage_bytes = ptxt.encode("utf-8") if isinstance(ptxt, str) else b""
    else:
        unit_json_path = os.path.join(RX_DIR, f"{uid}.json")
        if not os.path.isfile(unit_json_path):
            print(f"Error: held unit not found at {unit_json_path}", file=sys.stderr)
            return 1
        with open(unit_json_path, "r", encoding="utf-8") as f:
            unit_data = json.load(f)
        gap = unit_data["gap"]
        kind = gap["kind"]
        passage_path = os.path.join(RX_DIR, f"{uid}.passage.txt")
        passage_bytes = open(passage_path, "rb").read() if os.path.isfile(passage_path) else b""

    with open(args.draft, "r", encoding="utf-8") as f:
        draft = json.load(f)

    try:
        if kind == "extract":
            answer, warnings = build_extract(draft, gap, passage_bytes)
        elif kind == "review":
            answer, warnings = build_review(draft, passage_bytes)
        elif kind == "verify":
            answer, warnings = build_verify(draft, passage_bytes)
        elif kind == "read":
            answer, warnings = build_read(draft, uid, paper_text=unit_data.get("paper_text"))
        elif kind == "link":
            answer, warnings = build_link(draft)
        else:
            raise ValueError(f"Unsupported unit kind: {kind}")
    except Exception as exc:
        print(f"BUILD ERROR: {exc}", file=sys.stderr)
        return 1

    for w in warnings:
        print(w, file=sys.stderr)

    out_path = args.out or os.path.join(RX_DIR, f"{uid}.answer.json")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(answer, f, ensure_ascii=False, indent=2)
        f.write("\n")

    if not args.no_check and not args.unit_file:
        proc = subprocess.run(
            [RARE_SH, "check", uid, out_path],
            cwd=REPO_DIR,
            capture_output=True,
            text=True,
        )
        if proc.stdout.strip():
            print(proc.stdout.strip())
        if proc.stderr.strip():
            print(proc.stderr.strip(), file=sys.stderr)
        if proc.returncode != 0:
            return proc.returncode

    if args.archive:
        arch = save_eval_archive(uid, unit_data, passage_bytes, answer, args.archive_tag)
        print(f"ARCHIVED (local eval): {arch}")

    if args.no_check or args.unit_file:
        print(f"WROTE (offline/unchecked): {out_path}")
    else:
        print(f"OK: ready to submit -> {out_path}")
    return 0


def cmd_submit(args: argparse.Namespace) -> int:
    """Deterministically submit a held unit: inspect metadata, beat if close to expiry,
    run rare.sh answer, log exact kind/level/points to state/run_log.jsonl, and clean up."""
    uid = args.unit
    unit_json_path = os.path.join(RX_DIR, f"{uid}.json")
    ans_path = args.answer or os.path.join(RX_DIR, f"{uid}.answer.json")

    if not os.path.isfile(unit_json_path):
        print(f"Error: held unit metadata not found at {unit_json_path}", file=sys.stderr)
        return 1
    if not os.path.isfile(ans_path):
        print(f"Error: validated answer file not found at {ans_path}", file=sys.stderr)
        return 1

    with open(unit_json_path, "r", encoding="utf-8") as f:
        unit_data = json.load(f)

    gap = unit_data.get("gap") or {}
    terms = (unit_data.get("lease") or {}).get("terms") or {}
    kind = str(gap.get("kind") or "unknown")
    level = str(terms.get("level") or "")
    points = terms.get("points") or 0

    rem_s = lease_seconds_remaining(unit_data)
    if args.beat_threshold_s > 0 and rem_s <= args.beat_threshold_s:
        print(f"Lease for {uid} has {int(rem_s)}s remaining; renewing with beat...", file=sys.stderr)
        b_res = run_rare_cmd(["beat", uid], pnp_model=args.model, pnp_link=args.pnp_link)
        if b_res.returncode == 3:
            if b_res.stderr.strip():
                print(b_res.stderr.strip(), file=sys.stderr)
            append_run_log(uid, kind, level, points, args.model, "withdrawn", b_res.stderr.strip()[:120], args.usage_json)
            cleanup_unit_artifacts(uid, remove_answer=True, remove_draft=True)
            return 3
        if b_res.returncode == 120 or "STOPPED" in b_res.stderr:
            if b_res.stderr.strip():
                print(b_res.stderr.strip(), file=sys.stderr)
            append_run_log(uid, kind, level, points, args.model, "stopped", b_res.stderr.strip()[:120], args.usage_json)
            cleanup_unit_artifacts(uid, remove_answer=False, remove_draft=True)
            return 120
        time.sleep(3.5)

    res = run_rare_cmd(["answer", uid, ans_path], pnp_model=args.model, pnp_link=args.pnp_link)
    if res.stdout.strip():
        print(res.stdout.strip())
    if res.stderr.strip():
        print(res.stderr.strip(), file=sys.stderr)

    if res.returncode == 0:
        append_run_log(uid, kind, level, points, args.model, "submitted", args.reason, args.usage_json)
        cleanup_unit_artifacts(uid, remove_answer=True, remove_draft=True)
        print(f"SUBMITTED & LOGGED: {uid} (kind={kind}, level={level or 'n/a'}, pts={points}, model={args.model})")
        return 0

    if res.returncode == 3:
        append_run_log(uid, kind, level, points, args.model, "withdrawn", res.stderr.strip()[:120], args.usage_json)
        cleanup_unit_artifacts(uid, remove_answer=True, remove_draft=True)
        return 3

    if res.returncode == 120 or "STOPPED" in res.stderr:
        append_run_log(uid, kind, level, points, args.model, "stopped", res.stderr.strip()[:120], args.usage_json)
        cleanup_unit_artifacts(uid, remove_answer=False, remove_draft=True)
        return 120

    if "REFUSED by the desk:" in res.stderr:
        # Distinct exit code 4: repairable desk 400 semantic feedback (lease stays ours)
        return 4

    return res.returncode


def cmd_release(args: argparse.Namespace) -> int:
    uid = args.unit
    unit_json_path = os.path.join(RX_DIR, f"{uid}.json")
    kind, level, points = "unknown", "", 0
    if os.path.isfile(unit_json_path):
        try:
            with open(unit_json_path, "r", encoding="utf-8") as f:
                unit_data = json.load(f)
            kind = str((unit_data.get("gap") or {}).get("kind") or "unknown")
            terms = (unit_data.get("lease") or {}).get("terms") or {}
            level = str(terms.get("level") or "")
            points = terms.get("points") or 0
        except Exception:
            pass

    res = run_rare_cmd(["release", uid, args.reason], pnp_model=args.model, pnp_link=args.pnp_link)
    if res.stdout.strip():
        print(res.stdout.strip())
    if res.stderr.strip():
        print(res.stderr.strip(), file=sys.stderr)

    note = args.note or args.reason
    append_run_log(uid, kind, level, points, args.model, "released", note, args.usage_json)
    cleanup_unit_artifacts(uid, remove_answer=True, remove_draft=True)
    print(f"RELEASED & LOGGED: {uid} (kind={kind}, reason={note})")
    return res.returncode


def cmd_clean_orphans(_args: argparse.Namespace) -> int:
    if not os.path.isdir(RX_DIR):
        print("Cleaned 0 orphan files.")
        return 0
    held_ids = {
        os.path.basename(p)[:-5]
        for p in glob.glob(os.path.join(RX_DIR, "U-*.json"))
        if not p.endswith((".answer.json", ".draft.json", ".sent.json"))
    }
    removed = 0
    for suffix in (".answer.json", ".draft.json"):
        for p in glob.glob(os.path.join(RX_DIR, f"U-*{suffix}")):
            uid = os.path.basename(p)[: -len(suffix)]
            if uid not in held_ids:
                os.remove(p)
                removed += 1
    print(f"Cleaned {removed} orphan file(s).")
    return 0


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def cmd_check_upstream(args: argparse.Namespace) -> int:
    if not os.path.isfile(UPSTREAM_PIN_PATH):
        print(f"WARNING: missing upstream pin file at {UPSTREAM_PIN_PATH}", file=sys.stderr)
        return 1 if args.strict else 0
    with open(UPSTREAM_PIN_PATH, "r", encoding="utf-8") as f:
        pin = json.load(f)

    changed = []
    if os.path.isfile(RARE_SH):
        raw = open(RARE_SH, "rb").read()
        cur_sha = sha256_bytes(raw)
        m = re.search(r"rare\.sh@(\d+)", raw.decode("utf-8", "replace"))
        cur_ver = m.group(0) if m else "unknown"
        if cur_sha != pin.get("rare_sh_sha256"):
            changed.append(
                f"rare.sh changed! pinned={pin.get('rare_sh_version')} ({pin.get('rare_sh_sha256', '')[:12]}), "
                f"current={cur_ver} ({cur_sha[:12]}). Review upstream rules and update scripts/upstream_pin.json."
            )
    else:
        changed.append(f"rare.sh not found at {RARE_SH}")

    if args.check_web and pin.get("join_txt_url"):
        proc = subprocess.run(["curl", "-sSL", "-m", "10", pin["join_txt_url"]], capture_output=True)
        if proc.returncode == 0 and proc.stdout:
            web_sha = sha256_bytes(proc.stdout)
            if web_sha != pin.get("join_txt_sha256"):
                changed.append(
                    f"join.txt changed! pinned={pin.get('join_txt_sha256', '')[:12]}, "
                    f"live={web_sha[:12]}. Review {pin['join_txt_url']} and update rubric + scripts/upstream_pin.json."
                )
        else:
            print(f"WARNING: could not fetch {pin['join_txt_url']} to verify join.txt hash", file=sys.stderr)

    if changed:
        for msg in changed:
            print(f"UPSTREAM_CHANGED: {msg}", file=sys.stderr)
        return 1 if args.strict else 0

    print(f"UPSTREAM_OK: {pin.get('rare_sh_version')} ({pin.get('rare_sh_sha256', '')[:12]}) matches pinned rules.")
    return 0


def cmd_held(_args: argparse.Namespace) -> int:
    if not os.path.isdir(RX_DIR):
        print("No held units (.pnp/raredx does not exist yet).")
        return 0
    files = sorted(glob.glob(os.path.join(RX_DIR, "U-*.json")))
    held = [f for f in files if not f.endswith((".answer.json", ".draft.json", ".sent.json"))]
    if not held:
        print("No held units.")
        return 0
    for f in held:
        try:
            with open(f, "r", encoding="utf-8") as fh:
                d = json.load(fh)
        except Exception:
            continue
        g = d.get("gap") or {}
        l = d.get("lease") or {}
        t = l.get("terms") or {}
        uid = g.get("id", os.path.basename(f))
        rem = lease_seconds_remaining(d)
        row = {
            "id": uid,
            "kind": g.get("kind"),
            "level": t.get("level"),
            "points": t.get("points"),
            "expires_at": l.get("expires_at"),
            "seconds_remaining": None if rem == float("inf") else int(rem),
            "has_passage": os.path.isfile(os.path.join(RX_DIR, f"{uid}.passage.txt")),
            "has_paper": os.path.isfile(os.path.join(RX_DIR, f"{uid}.paper.txt")),
            "has_answer": os.path.isfile(os.path.join(RX_DIR, f"{uid}.answer.json")),
        }
        print(json.dumps(row, ensure_ascii=False))
    return 0


def cmd_log_result(args: argparse.Namespace) -> int:
    entry = append_run_log(
        unit=args.unit,
        kind=args.kind,
        level=args.level,
        points=args.points,
        model=args.model,
        action=args.action,
        reason=args.reason,
        usage_json=args.usage_json,
    )
    print(f"LOGGED: {entry['action']} {entry['unit']} ({entry['kind']}, model={entry['model']})")
    return 0


def cmd_stats(_args: argparse.Namespace) -> int:
    key_path = os.path.join(PNP_DIR, "key")
    key_tag = None
    if os.path.isfile(key_path):
        with open(key_path, "r", encoding="utf-8") as f:
            raw = f.read().strip()[:64]
        key_tag = "key " + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:4].upper()

    by_action = collections.Counter()
    by_kind = collections.Counter()
    by_model = collections.Counter()
    submitted_points = 0
    total_tokens = collections.Counter()

    if os.path.isfile(RUN_LOG):
        with open(RUN_LOG, "r", encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                r = json.loads(ln)
                by_action[r.get("action", "unknown")] += 1
                if r.get("action") == "submitted":
                    by_kind[r.get("kind", "unknown")] += 1
                    by_model[r.get("model", "unknown")] += 1
                    if isinstance(r.get("points"), (int, float)):
                        submitted_points += r["points"]
                u = r.get("usage") or {}
                for k in ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens"):
                    if isinstance(u.get(k), int):
                        total_tokens[k] += u[k]

    summary = {
        "key_tag": key_tag or "not created yet",
        "actions": dict(by_action),
        "submitted_by_kind": dict(by_kind),
        "submitted_by_model": dict(by_model),
        "submitted_nominal_points": submitted_points,
        "tracked_tokens": dict(total_tokens),
    }
    print(json.dumps(summary, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Rare Diseases Map (raredx) deterministic helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_lu = sub.add_parser("lookup", help="Search pinned ontology JSONL tables")
    p_lu.add_argument("prefix", nargs="?", help="Ontology prefix (MONDO, ORPHA, CHEMBL, UNII, RXCUI, UNIPROT, HP)")
    p_lu.add_argument("query", help="Term, synonym, or ID to search")
    p_lu.add_argument("--for", dest="for_kind", choices=sorted(PREFIXES_BY_KIND.keys()), help="Search all prefixes for an entity kind")
    p_lu.add_argument("--limit", type=int, default=8, help="Max matches to print (default: 8)")
    p_lu.add_argument("--include-obsolete", action="store_true", help="Include obsolete terms")
    p_lu.set_defaults(func=cmd_lookup)

    p_tr = sub.add_parser("check-trivial", help="Check if an EXTRACT unit is mathematically guaranteed to be empty")
    p_tr.add_argument("unit", help="Unit ID (e.g. U-0123456789abcdef)")
    p_tr.add_argument("--write", action="store_true", help="Write {\"claims\": []} and validate with rare.sh check")
    p_tr.set_defaults(func=cmd_check_trivial)

    p_ba = sub.add_parser("build-answer", help="Resolve quotes to byte offsets / sids, write answer JSON, and run rare.sh check")
    p_ba.add_argument("unit", help="Unit ID (e.g. U-0123456789abcdef)")
    p_ba.add_argument("draft", help="Path to draft JSON file")
    p_ba.add_argument("--unit-file", help="Path to an archived unit JSON for offline replay (skips rare.sh check)")
    p_ba.add_argument("--out", help="Output path (default: rare-diseases/.pnp/raredx/<unit>.answer.json)")
    p_ba.add_argument("--no-check", action="store_true", help="Skip calling tools/rare.sh check (for offline tests)")
    p_ba.add_argument("--archive", action="store_true", help="Save a local gitignored copy in state/eval_archive/<tag>/ for A/B replay")
    p_ba.add_argument("--archive-tag", default="baseline", help="Subdirectory tag under state/eval_archive/ (default: baseline)")
    p_ba.set_defaults(func=cmd_build_answer)

    p_sub = sub.add_parser("submit", help="Submit a held unit, auto-beat if needed, log exact metadata, and clean up artifacts")
    p_sub.add_argument("unit", help="Unit ID (e.g. U-0123456789abcdef)")
    p_sub.add_argument("--model", required=True, help="Exact active PNP_MODEL label (e.g. gemini-4-neon-medium)")
    p_sub.add_argument("--pnp-link", default="off", choices=["off", "on"], help="PNP_LINK setting (default: off)")
    p_sub.add_argument("--answer", help="Optional override path to validated answer JSON")
    p_sub.add_argument("--reason", default="", help="Optional reason/note to record in run_log.jsonl")
    p_sub.add_argument("--usage-json", default="", help="Optional serialized JSON token usage")
    p_sub.add_argument("--beat-threshold-s", type=int, default=360, help="Auto-call rare.sh beat if <= this many seconds remain (default: 360)")
    p_sub.set_defaults(func=cmd_submit)

    p_rel = sub.add_parser("release", help="Release a held unit, log outcome, and clean up artifacts")
    p_rel.add_argument("unit", help="Unit ID")
    p_rel.add_argument("reason", choices=["out_of_time", "other"], help="Release reason passed to rare.sh release")
    p_rel.add_argument("--model", required=True, help="Exact active PNP_MODEL label")
    p_rel.add_argument("--pnp-link", default="off", choices=["off", "on"])
    p_rel.add_argument("--note", default="", help="Detailed note stored in run_log.jsonl")
    p_rel.add_argument("--usage-json", default="", help="Optional serialized JSON token usage")
    p_rel.set_defaults(func=cmd_release)

    p_cl = sub.add_parser("clean-orphans", help="Delete leftover .answer.json and .draft.json files for non-held units")
    p_cl.set_defaults(func=cmd_clean_orphans)

    p_up = sub.add_parser("check-upstream", help="Verify rare.sh (and optionally join.txt) match scripts/upstream_pin.json")
    p_up.add_argument("--check-web", action="store_true", help="Also fetch join.txt over HTTPS and verify its hash")
    p_up.add_argument("--strict", action="store_true", help="Exit 1 if upstream hash changed")
    p_up.set_defaults(func=cmd_check_upstream)

    p_h = sub.add_parser("held", help="List currently held units")
    p_h.set_defaults(func=cmd_held)

    p_lr = sub.add_parser("log-result", help="Append unit outcome to state/run_log.jsonl")
    p_lr.add_argument("--unit", required=True)
    p_lr.add_argument("--kind", required=True)
    p_lr.add_argument("--level", default="")
    p_lr.add_argument("--points", type=float, default=0)
    p_lr.add_argument("--model", required=True)
    p_lr.add_argument("--action", required=True, choices=["submitted", "released", "withdrawn", "stopped", "error"])
    p_lr.add_argument("--reason", default="")
    p_lr.add_argument("--usage-json", default="")
    p_lr.set_defaults(func=cmd_log_result)

    p_st = sub.add_parser("stats", help="Show persistent run summary")
    p_st.set_defaults(func=cmd_stats)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
