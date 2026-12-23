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
  - next / beat:    Paced wrappers for rare.sh next / beat (one desk request per >=3.5 s across
                    every process, hypothesize units released, renewed lease expiry recorded)
  - show / paper:   Run rare.sh show / paper from inside the clone (no desk request)
  - link-candidates: List pinned ids whose label or synonym equals a LINK unit's mention

Every desk request (next, beat, answer, release) made through this helper is paced via
state/desk_pace.json, so the join.txt limit (at most one request every 3 seconds) holds even
when an LLM agent forgets to sleep between commands.
"""

import argparse
import collections
import datetime
import functools
import glob
import hashlib
import threading
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
from typing import Any, Optional, Sequence, Tuple, Union

try:  # POSIX file lock for the shared desk pacer; Windows falls back to unlocked pacing
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

WORKSPACE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_DIR = os.path.join(WORKSPACE, "rare-diseases")
DATA_DIR = os.path.join(REPO_DIR, "data")
PNP_DIR = os.path.join(REPO_DIR, ".pnp")
RX_DIR = os.path.join(PNP_DIR, "raredx")
STATE_DIR = os.path.join(WORKSPACE, "state")
TABLES_DIR = os.path.join(STATE_DIR, "tables")
ARCHIVE_DIR = os.path.join(STATE_DIR, "eval_archive")
RUN_LOG = os.path.join(STATE_DIR, "run_log.jsonl")
CONFIG_PATH = os.path.join(STATE_DIR, "config.json")
RARE_SH = os.path.join(REPO_DIR, "tools", "rare.sh")
UPSTREAM_PIN_PATH = os.path.join(WORKSPACE, "scripts", "upstream_pin.json")
LEASES_PATH = os.path.join(STATE_DIR, "leases.json")
PACE_PATH = os.path.join(STATE_DIR, "desk_pace.json")

# rare.sh commands that send a request to the desk (pequalnp.com/desk); show, span, check and paper do not
DESK_COMMANDS = {"next", "answer", "beat", "release"}
DEFAULT_MIN_INTERVAL_S = 3.5
LEASE_LENGTH_S = 20 * 60          # join.txt: a lease lasts 20 minutes after it is taken or last renewed
BEAT_AFTER_S = 5 * 60             # join.txt: beat once before a step if ~5 minutes passed since the last renewal

# LINK answers: the prefixes each EXPECT takes (rare.sh EXPECT); pathway takes no answer yet
EXPECT_PREFIXES = {
    "disease": ["MONDO", "ORPHA"],
    "drug": ["CHEMBL", "UNII", "RXCUI"],
    "target": ["UNIPROT"],
    "phenotype": ["HP"],
    "pathway": [],
}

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

# Dose detector for every quoted span/quote (join.txt: "No doses, even when the passage states one").
# A hit BLOCKS build-answer unless --allow-dose is passed (a human-checked false positive), because an
# automated runner submits whatever build-answer accepts. Molar concentrations (IC50/EC50/Kd potency:
# uM/nM/mM/pM/M) and lab concentrations (mg/dL, ng/mL, g/L ...) are not doses and are not flagged.
_NUM = r"(?:\d+(?:[.,]\d+)?|[⁰¹²³⁴-⁹]+)"
_SCI = r"(?:\s*(?:[x×*]\s*10\s*(?:\^|e)?\s*[−⁻-]?(?:\d+|[⁰¹²³⁴-⁹]+))|e[+-]?\d+)?"
_MASS = (
    r"(?:milligrams?|micrograms?|nanograms?|grams?|millilit(?:er|re)s?|microlit(?:er|re)s?|"
    r"mg|mcg|µg|μg|ug|ng|g|iu|units?|u|ml|µl|μl|ul|mmol|µmol|μmol|umol|nmol|"
    r"vg|gc|genome copies|vector genomes|cells|pfu|tcid50)"
)
_TIME = r"(?:days?|d|h|hrs?|hours?|wks?|weeks?|months?)"
_PER = r"(?:kg|m2|m²|" + _TIME + r"|dose|bw|body ?weight|infusion)"
_CONC_DENOM = r"(?:d?l|ml|µl|μl|ul|m?g|\d+(?:[.,]\d+)?\s*(?:d?l|ml|µl|μl|ul))"
DOSE_PATTERNS = [
    # amount per body size or per time: 10 mg/kg, 20 mg/m2, 1.1 x 10^14 vg/kg, 2 g/day, 2-g/day, 2 g/24 h, 5 mg·kg−1
    r"(?<![\w.])" + _NUM + _SCI + r"(?:\s*|-)" + _MASS + r"\s*(?:(?:/|per|·|⋅|\s)\s*" + _PER + r"|(?:/|per)\s*\d+(?:\s*|-)" + _TIME + r")\b",
    r"(?<![\w.])" + _NUM + _SCI + r"(?:\s*|-)" + _MASS + r"\s*(?:·|⋅|\s)\s*kg\s*[−⁻-]\s*[1¹]",
    # amount with a schedule or route: 400 mg daily, 10 milligrams daily, 2 grams daily, 0.5 g twice daily, 10 mg q12h, 300 mg orally
    r"(?<![\w.])" + _NUM + r"(?:\s*|-)" + _MASS + r"\s+(?:once|twice|thrice|daily|weekly|bid|b\.i\.d|tid|t\.i\.d|qid|qd|q\.d|q\d+h|po|p\.o|iv|i\.v|sc|s\.c|im|i\.m|oral(?:ly)?|intravenous(?:ly)?|subcutaneous(?:ly)?)\b",
    # a bare drug amount, also hyphenated ("a 10-mg dose"); not a lab concentration such as mg/dL, ng/mL, ng/µL, µg/g, or mg/100 mL
    r"(?<![\w.])" + _NUM + r"(?:\s*|-)(?:milligrams?|micrograms?|nanograms?|mg|mcg|µg|μg|ug|ng|iu)\b(?!\s*/\s*" + _CONC_DENOM + r"\b)",
    # dose units that are doses even without a number next to them
    r"\b(?:milligrams?|micrograms?|nanograms?|mg|mcg|µg|μg|ug|ng|iu|units?|vg|gc)\s*/\s*(?:kg|m2|m²)\b",
    r"\bvector genomes?\s*(?:/|per)\s*kg\b",
    # radiation doses
    r"(?<![\w.])" + _NUM + r"\s*c?gy\b",
]
DOSE_WARN_RE = re.compile("|".join("(?:%s)" % p for p in DOSE_PATTERNS), re.IGNORECASE)


def find_dose(text: str) -> Optional[str]:
    """Return the first dose-like substring in text, or None."""
    if not isinstance(text, str):
        return None
    m = DOSE_WARN_RE.search(text)
    return m.group(0) if m else None


# Non-mutating heuristic warning for gene-causes direction.span that cites only a bare mutation class
BARE_MUTATION_RE = re.compile(
    r"\b(?:missense|nonsense|frameshift|splice[- ]site|truncating|deletion|duplication|insertion|mutations?|variants?)\b",
    re.IGNORECASE,
)
FUNCTIONAL_CUE_RE = re.compile(
    r"\b(?:los[st]|deficien\w*|absen\w*|inactivat\w*|reduc\w*|impair\w*|disrupt\w*|defect\w*|"
    r"activat\w*|constitutiv\w*|overactiv\w*|overexpress\w*|amplif\w*|gain[- ]of[- ]function|"
    r"loss[- ]of[- ]function|haploinsufficien\w*|null|abolish\w*|hyperactiv\w*|deplet\w*|silenc\w*|knockout|knockdown|"
    r"lack\w*|decreas\w*|diminish\w*|insufficien\w*|loss|lower\w*|elevat\w*|excess\w*|increas\w*|enhanc\w*|upregulat\w*|"
    r"downregulat\w*|overproduc\w*|underexpress\w*|non-?functional|dysfunction\w*|inactive)\b",
    re.IGNORECASE,
)


def norm_text(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def link_norm(s: str) -> str:
    """Name comparison the LINK verifier describes: case, spacing and punctuation set aside (letters such as
    Greek alpha/beta or accented letters are kept, so alpha- and beta-thalassemia stay different)."""
    return re.sub(r"[\W_]+", " ", unicodedata.normalize("NFKC", s or "").casefold()).strip()


def collapse_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def sanitize_tag(tag: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (tag or "baseline").strip()).strip("-.")
    return cleaned or "baseline"


def _table_path(prefix: str) -> str:
    legacy = os.path.join(DATA_DIR, f"release.{prefix}.jsonl")
    if DATA_DIR == os.path.join(REPO_DIR, "data"):
        local = os.path.join(TABLES_DIR, f"release.{prefix}.jsonl")
        if os.path.isfile(local):
            return local
    return legacy


def load_table(prefix: str) -> list:
    path = _table_path(prefix)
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


_RUN_LOG_LOCK = threading.Lock()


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
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    with _RUN_LOG_LOCK:
        with open(RUN_LOG, "a", encoding="utf-8") as f:
            f.write(line)
    return entry


def parse_iso_utc(ts: str) -> Optional[datetime.datetime]:
    if not ts or not isinstance(ts, str):
        return None
    try:
        return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _load_json(path: str, default: Any) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save_json(path: str, obj: Any) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=parent, prefix=os.path.basename(path) + ".", suffix=".tmp", delete=False
        ) as f:
            tmp = f.name
            json.dump(obj, f, indent=1, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def record_lease_expiry(uid: str, expires_at: str) -> None:
    """rare.sh beat prints the renewed expiry but does not rewrite <unit>.json, so keep it in state/leases.json."""
    if not uid or not parse_iso_utc(expires_at):
        return
    leases = _load_json(LEASES_PATH, {})
    if not isinstance(leases, dict):
        leases = {}
    leases[uid] = expires_at
    _save_json(LEASES_PATH, leases)


def forget_lease(uid: str) -> None:
    leases = _load_json(LEASES_PATH, {})
    if isinstance(leases, dict) and uid in leases:
        leases.pop(uid, None)
        _save_json(LEASES_PATH, leases)


def lease_seconds_remaining(unit_data: dict, uid: str = "") -> float:
    """Seconds left on the lease: the later of the expiry saved by next and the last expiry beat reported."""
    exp = ((unit_data or {}).get("lease") or {}).get("expires_at")
    uid = uid or str(((unit_data or {}).get("gap") or {}).get("id") or "")
    candidates = [dt for dt in (parse_iso_utc(exp),) if dt is not None]
    if uid:
        recorded = _load_json(LEASES_PATH, {})
        if isinstance(recorded, dict):
            dt = parse_iso_utc(recorded.get(uid))
            if dt is not None:
                candidates.append(dt)
    if not candidates:
        return float("inf")
    now = datetime.datetime.now(datetime.timezone.utc)
    return (max(candidates) - now).total_seconds()


def min_request_interval() -> float:
    cfg = _load_json(CONFIG_PATH, {})
    try:
        val = float((cfg or {}).get("min_request_interval_s", DEFAULT_MIN_INTERVAL_S))
    except (TypeError, ValueError):
        val = DEFAULT_MIN_INTERVAL_S
    return max(3.0, val)  # join.txt: at most one request every 3 seconds


def pace_desk(min_interval_s: float = None, pace_path: str = None) -> float:
    """Wait until min_interval_s has passed since the last desk request made by ANY process using this
    helper, then record this request. Returns the seconds waited."""
    interval = min_request_interval() if min_interval_s is None else float(min_interval_s)
    path = pace_path or PACE_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    waited = 0.0
    with open(path, "a+", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.seek(0)
            try:
                last = float((json.loads(fh.read() or "{}") or {}).get("last", 0.0))
            except (ValueError, AttributeError, TypeError):
                last = 0.0
            waited = max(0.0, last + interval - time.time())
            if waited > 0:
                time.sleep(waited)
            fh.seek(0)
            fh.truncate()
            fh.write(json.dumps({"last": time.time()}))
            fh.flush()
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    return waited


def mark_desk_done(pace_path: str = None) -> None:
    """Record that a desk command has just finished.

    rare.sh makes its desk request some time after it starts (a STOP check on GitHub comes first, and the
    network decides how long that takes), so the gap is also counted from the END of the previous call:
    two requests can then never be closer than the interval, however the steps inside rare.sh are timed.
    """
    path = pace_path or PACE_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a+", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.seek(0)
            try:
                last = float((json.loads(fh.read() or "{}") or {}).get("last", 0.0))
            except (ValueError, AttributeError, TypeError):
                last = 0.0
            fh.seek(0)
            fh.truncate()
            fh.write(json.dumps({"last": max(last, time.time())}))
            fh.flush()
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def run_rare_cmd(rare_args: list, pnp_model: str = "", pnp_link: str = "") -> subprocess.CompletedProcess:
    env = os.environ.copy()
    if pnp_model:
        env["PNP_MODEL"] = pnp_model
    if pnp_link:
        env["PNP_LINK"] = pnp_link
    desk = bool(rare_args) and rare_args[0] in DESK_COMMANDS
    if desk:
        pace_desk()
    try:
        return subprocess.run([RARE_SH] + rare_args, cwd=REPO_DIR, env=env, capture_output=True, text=True)
    finally:
        if desk:
            mark_desk_done()


def is_transient_desk_failure(stderr: str) -> bool:
    """429 (too many requests), 5xx, or no answer at all: the lease is still ours, so wait and resend."""
    txt = stderr or ""
    return bool(
        re.search(r"the desk said \((?:429|5\d\d)\)", txt)
        or "the desk did not answer" in txt
        or "the desk could not be reached" in txt
    )


def cleanup_unit_artifacts(uid: str, remove_answer: bool = True, remove_draft: bool = True) -> None:
    if remove_draft:
        p = os.path.join(RX_DIR, f"{uid}.draft.json")
        if os.path.isfile(p):
            os.remove(p)
    if remove_answer:
        p = os.path.join(RX_DIR, f"{uid}.answer.json")
        if os.path.isfile(p):
            os.remove(p)
    if remove_answer and remove_draft:
        forget_lease(uid)


def held_unit_ids() -> set:
    if not os.path.isdir(RX_DIR):
        return set()
    return {
        os.path.basename(p)[:-5]
        for p in glob.glob(os.path.join(RX_DIR, "U-*.json"))
        if not p.endswith((".answer.json", ".draft.json", ".sent.json"))
    }


def read_held_unit(uid: str) -> dict:
    with open(os.path.join(RX_DIR, f"{uid}.json"), "r", encoding="utf-8") as f:
        return json.load(f)


def unit_meta(uid: str) -> tuple:
    """(kind, level, points) of a held unit, or ("unknown", "", 0) when it cannot be read."""
    try:
        d = read_held_unit(uid)
    except (OSError, ValueError):
        return "unknown", "", 0
    terms = (d.get("lease") or {}).get("terms") or {}
    return str((d.get("gap") or {}).get("kind") or "unknown"), str(terms.get("level") or ""), terms.get("points") or 0


# Words that papers and ontology labels use interchangeably. Used ONLY for the approximate tier: a hit found
# this way is printed with "approximate": true, and the model must still decide that it names the same thing.
APPROX_EQUIV = {
    "cancer": "carcinoma", "carcinomas": "carcinoma", "cancers": "carcinoma",
    "tumor": "neoplasm", "tumour": "neoplasm", "tumors": "neoplasm", "tumours": "neoplasm", "neoplasms": "neoplasm",
    "disorder": "disease", "disorders": "disease", "diseases": "disease",
    "syndromes": "syndrome", "deficiencies": "deficiency",
    "receptors": "receptor", "proteins": "protein", "kinases": "kinase",
}
APPROX_STOP = {"of", "the", "and", "in", "a", "an", "type", "to", "with", "for", "by", "on"}
APPROX_NOTE = ("APPROXIMATE: not an exact name. Use one ONLY if it names exactly what the paper names, "
               "not something broader or narrower; otherwise leave the claim out.")
NONE_NOTE = ("NONE: nothing exact or close in the pinned tables. A claim that needs this id cannot be answered: "
             "leave it out. At most one retry with another common name (gene symbol, protein name).")

_TABLE_CACHE: dict = {}


def _table(prefix: str) -> list:
    key = (prefix, _table_path(prefix))
    if key not in _TABLE_CACHE:
        _TABLE_CACHE[key] = load_table(prefix)
    return _TABLE_CACHE[key]


def _approx_tokens(norm: str) -> list:
    return [APPROX_EQUIV.get(t, t) for t in norm.split() if t not in APPROX_STOP]


def lookup_exactish(prefixes: list, query_raw: str, include_obsolete: bool = False) -> list:
    """The original tiers (0-8): id, exact label/synonym, prefix, all-tokens, substring."""
    query_upper = query_raw.upper()
    query_norm = norm_text(query_raw)
    query_tokens = set(query_norm.split())
    hits = []
    for prefix in prefixes:
        for row in _table(prefix):
            if row.get("obsolete") and not include_obsolete:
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
    return hits


def lookup_approx(prefixes: list, query_raw: str, include_obsolete: bool = False) -> list:
    """Approximate tiers, tried only when the exact-ish tiers find nothing:
    9  same words once interchangeable terms are equated (cancer/carcinoma, tumor/neoplasm, disorder/disease)
    10 near-identical spelling (difflib ratio >= 0.88)
    Partial word overlap is deliberately not offered: it suggests related but different entities (HSP90B1 for
    HSP90AA1), which would cost accuracy."""
    import difflib
    qn = norm_text(query_raw)
    if len(qn) < 3:
        return []
    qtok = _approx_tokens(qn)
    qset = set(qtok)
    hits = []
    for prefix in prefixes:
        for row in _table(prefix):
            if row.get("obsolete") and not include_obsolete:
                continue
            label = row.get("label") or ""
            best = None
            for name in [label] + list(row.get("synonyms") or []):
                nn = norm_text(name)
                if not nn:
                    continue
                ntok = _approx_tokens(nn)
                cand = None
                if qtok and ntok == qtok or (qset and set(ntok) == qset):
                    cand = (9, 1.0, "approx_variant")
                else:
                    sm = difflib.SequenceMatcher(None, qn, nn)
                    if sm.real_quick_ratio() >= 0.88 and sm.quick_ratio() >= 0.88:
                        r = sm.ratio()
                        if r >= 0.88:
                            cand = (10, r, "approx_spelling")
                if cand and (best is None or (cand[0], -cand[1]) < (best[0][0], -best[0][1])):
                    best = (cand, name)
            if best:
                (score, sim, mtype), name = best
                hits.append((score, -sim, len(label), row["id"], label, name, mtype, bool(row.get("obsolete"))))
    hits.sort()
    return [(h[0], h[2], h[3], h[4], h[5], h[6], h[7]) for h in hits]


def _print_hits(hits: list, limit: int, approximate: bool) -> None:
    for h in hits[:limit]:
        out = {"id": h[2], "label": h[3], "matched": h[4], "match_type": h[5]}
        if approximate:
            out["approximate"] = True
        if h[6]:
            out["obsolete"] = True
        print(json.dumps(out, ensure_ascii=False))


def cmd_lookup(args: argparse.Namespace) -> int:
    if args.for_kind:
        prefixes = PREFIXES_BY_KIND[args.for_kind]
        if args.prefix:  # with --for, the first positional is a query, not a prefix
            args.query = [args.prefix] + list(args.query or [])
    elif args.prefix:
        prefixes = [args.prefix.upper()]
    else:
        print("Error: specify either a PREFIX (e.g. UNIPROT) or --for <drug|drug_read|target|disease|phenotype>", file=sys.stderr)
        return 2
    queries = [q.strip() for q in (args.query or []) if q and q.strip()]
    if not queries:
        print("Error: empty query", file=sys.stderr)
        return 2
    many = len(queries) > 1
    found_all = True
    for q in queries:
        if many:
            print(f"== {q}")
        hits = lookup_exactish(prefixes, q, args.include_obsolete)
        if hits:
            _print_hits(hits, args.limit, approximate=False)
            continue
        approx = [] if args.exact else lookup_approx(prefixes, q, args.include_obsolete)
        if approx:
            print(APPROX_NOTE)
            _print_hits(approx, min(args.limit, 5), approximate=True)
            continue
        found_all = False
        if many:
            print(NONE_NOTE)
        else:
            print(f"No matches in {prefixes} for {q!r}", file=sys.stderr)
            print(NONE_NOTE, file=sys.stderr)
    # Several names in one call: exit 0 so one miss does not read as a failed command; each miss says NONE.
    return 0 if (many or found_all) else 1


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


# Characters an LLM often retypes when it copies a quote: curly quotes, dashes, unusual spaces, the
# micro sign. Used ONLY as a fallback when a quote is not found verbatim; the answer always carries
# the passage's own exact bytes, so rare.sh check and the desk still see a verbatim quote.
_TYPO = {
    "‘": "'", "’": "'", "‚": "'", "‛": "'", "′": "'", "`": "'",
    "“": '"', "”": '"', "„": '"', "‟": '"', "″": '"',
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "―": "-", "−": "-",
    "µ": "μ",
}
_INVISIBLE = {"­", "​", "‌", "‍", "⁠", "﻿"}
# Escaped or raw inline formatting tags seen in PMC abstracts (e.g. "&lt;i&gt;KCNK16&lt;/i&gt;").
# Skipped only during non-verbatim fallback matching; the returned span always uses the source's exact bytes.
_INLINE_TAG_RE = re.compile(r"(?:&lt;|<)/?(?:i|b|u|em|strong|sub|sup|italic|bold)(?:&gt;|>)", re.IGNORECASE)


def _norm_char(ch: str) -> str:
    if ch in _INVISIBLE:
        return ""
    return unicodedata.normalize("NFKC", _TYPO.get(ch, ch))


@functools.lru_cache(maxsize=16)
def normalize_with_map(text: str) -> tuple:
    """Return (normalized text, starts, ends): normalized char i comes from text[starts[i]:ends[i]].
    Typography and inline HTML formatting tags are folded (see _TYPO, _INLINE_TAG_RE, NFKC) and every run of
    whitespace becomes one space."""
    skip = {}
    for m in _INLINE_TAG_RE.finditer(text):
        skip[m.start()] = m.end()
    out, starts, ends = [], [], []
    i = 0
    n = len(text)
    while i < n:
        if i in skip:
            i = skip[i]
            continue
        ch = text[i]
        m = _norm_char(ch)
        if not m:
            i += 1
            continue
        if m.isspace():
            if out and out[-1] == " ":
                ends[-1] = i + 1
                i += 1
                continue
            out.append(" ")
            starts.append(i)
            ends.append(i + 1)
            i += 1
            continue
        for mc in m:
            out.append(mc)
            starts.append(i)
            ends.append(i + 1)
        i += 1
    return "".join(out), tuple(starts), tuple(ends)


def find_normalized(text: str, quote: str) -> list:
    """Char ranges (start, end) of text whose normalized form equals the normalized quote."""
    nt, st, en = normalize_with_map(text)
    nq = normalize_with_map(quote)[0].strip()
    if not nq:
        return []
    hits = []
    i = nt.find(nq)
    while i != -1:
        hits.append((st[i], en[i + len(nq) - 1]))
        i = nt.find(nq, i + 1)
    return hits


def _note(msg: str) -> None:
    print(f"NOTE: {msg}", file=sys.stderr)


def context_snippet(passage_bytes: bytes, start: int, end: int, pad: int = 40) -> str:
    lo = max(0, start - pad)
    hi = min(len(passage_bytes), end + pad)
    return passage_bytes[lo:hi].decode("utf-8", "replace").replace("\n", " ")


def decode_utf8_with_offsets(data: bytes) -> tuple:
    """Decode bytes as UTF-8 (replacing invalid sequences with U+FFFD) and return (text, byte_offsets)
    where byte_offsets[i] is the exact byte index in `data` of text[i], and byte_offsets[len(text)] == len(data)."""
    parts = []
    offsets = []
    pos = 0
    n = len(data)
    while pos < n:
        try:
            chunk = data[pos:].decode("utf-8")
            if chunk.isascii():
                offsets.extend(range(pos, pos + len(chunk)))
            else:
                b = pos
                for ch in chunk:
                    offsets.append(b)
                    b += len(ch.encode("utf-8"))
            parts.append(chunk)
            pos = n
        except UnicodeDecodeError as e:
            if e.start > 0:
                good = data[pos:pos + e.start].decode("utf-8")
                if good.isascii():
                    offsets.extend(range(pos, pos + len(good)))
                else:
                    b = pos
                    for ch in good:
                        offsets.append(b)
                        b += len(ch.encode("utf-8"))
                parts.append(good)
            offsets.append(pos + e.start)
            parts.append("\ufffd")
            pos += e.end
    offsets.append(n)
    return "".join(parts), offsets


def resolve_span_item(passage_bytes: bytes, item: Any, prefer_ranges: Optional[Sequence[Tuple[int, int]]] = None, label: str = "span") -> dict[str, Any]:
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

    if (
        type(explicit_start) is int
        and type(explicit_end) is int
        and 0 <= explicit_start < explicit_end <= len(passage_bytes)
    ):
        if passage_bytes[explicit_start:explicit_end] == quote.encode("utf-8"):
            return {"start": explicit_start, "end": explicit_end, "quote": quote}

    matches = find_byte_spans(passage_bytes, quote)
    if not matches:
        text, byte_offsets = decode_utf8_with_offsets(passage_bytes)
        char_hits = find_normalized(text, quote)
        matches = []
        for cs, ce in char_hits:
            bs, be = byte_offsets[cs], byte_offsets[ce]
            try:
                passage_bytes[bs:be].decode("utf-8")
            except UnicodeDecodeError:
                continue
            matches.append((bs, be))
        if matches:
            _note(
                f"{label}: {quote!r} is not verbatim; matched after folding quotes/dashes/whitespace. "
                f"Using the passage's exact words: {passage_bytes[matches[0][0]:matches[0][1]].decode('utf-8')!r}"
            )
    if not matches:
        raise ValueError(f"{label}: quote not found verbatim in passage: {quote!r}")

    def _span(s: int, e: int) -> dict[str, Any]:
        return {"start": s, "end": e, "quote": passage_bytes[s:e].decode("utf-8")}

    if len(matches) == 1:
        return _span(*matches[0])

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
            return _span(*best[0])

    lines = [f"{label}: quote appears {len(matches)} times; add a few surrounding words or pass explicit start/end:"]
    for s, e in matches[:5]:
        lines.append(f"  bytes {s}..{e}: ...{context_snippet(passage_bytes, s, e)}...")
    raise ValueError("\n".join(lines))


DOSE_HELP = (
    "join.txt: no doses, even when the passage states one. Quote words without the dose, or leave the claim out "
    "if only dose-bearing words support it. Only a person who has checked that this is not a dose may rerun "
    "build-answer with --allow-dose."
)


def _check_dose(where: str, text: str, issues: list) -> None:
    hit = find_dose(text)
    if hit:
        issues.append(f"DOSE: {where} holds {hit!r} ({text!r})")


def _finish_dose(issues: list, warnings: list, allow_dose: bool) -> None:
    if not issues:
        return
    if allow_dose:
        warnings.extend(f"WARNING (--allow-dose): {i}" for i in issues)
        return
    raise ValueError("\n".join(issues + [DOSE_HELP]))


def build_extract(draft: dict, gap: dict, passage_bytes: bytes, allow_dose: bool = False) -> tuple:
    warnings = []
    dose_issues = []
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
            _check_dose(f"claims[{i}].spans[{j}]", r["quote"], dose_issues)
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
                _check_dose(f"claims[{i}].direction.span", resolved_dspan["quote"], dose_issues)
                if BARE_MUTATION_RE.search(resolved_dspan["quote"]) and not FUNCTIONAL_CUE_RE.search(resolved_dspan["quote"]):
                    warnings.append(
                        f"WARNING: claims[{i}].direction={val} cites {resolved_dspan['quote']!r}, which mentions a mutation class "
                        "without an obvious loss/gain cue. Double-check join.txt: if the passage does not explicitly state "
                        "loss or gain of this gene's own function, use direction.value='unclear'."
                    )
                c_out["direction"] = {"value": val, "span": resolved_dspan}
        out_claims.append(c_out)

    _finish_dose(dose_issues, warnings, allow_dose)
    return {"claims": out_claims}, warnings


def build_review(draft: dict, passage_bytes: bytes, allow_dose: bool = False) -> tuple:
    if not isinstance(draft, dict) or "verdicts" not in draft or not isinstance(draft["verdicts"], list):
        raise ValueError('REVIEW draft must be {"verdicts": [...]}')
    warnings, dose_issues = [], []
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
            for j, sp in enumerate(v_out["spans"]):
                _check_dose(f"verdicts[{i}].spans[{j}]", sp["quote"], dose_issues)
        out_verdicts.append(v_out)
    _finish_dose(dose_issues, warnings, allow_dose)
    return {"verdicts": out_verdicts}, warnings


def build_verify(draft: dict, passage_bytes: bytes, allow_dose: bool = False) -> tuple:
    if not isinstance(draft, dict) or "relation" not in draft:
        raise ValueError('VERIFY draft must be {"relation": ...}')
    warnings, dose_issues = [], []
    rel = draft["relation"]
    population = draft.get("population").strip() if isinstance(draft.get("population"), str) else ""
    if population:
        _check_dose("population", population, dose_issues)
    if rel == "not_stated":
        out = {"relation": "not_stated"}
        if population:
            out["population"] = population
        _finish_dose(dose_issues, warnings, allow_dose)
        return out, warnings

    sent_lines = []
    for ln in passage_bytes.decode("utf-8").split("\n"):
        m = VF_SID_RE.match(ln)
        if m:
            sent_lines.append((m.group(1), m.group(2)))
    by_sid = dict(sent_lines)

    raw_qs = draft.get("quotes") or []
    if not isinstance(raw_qs, list) or not raw_qs:
        raise ValueError(f"VERIFY relation={rel} requires 1 to 3 quotes")

    def _fold_in(sentence: str, q: str) -> Optional[list[str]]:
        hits = find_normalized(sentence, q)
        subs = sorted({sentence[s:e] for s, e in hits})
        return subs[0] if len(subs) == 1 else None

    resolved_qs = []
    for i, item in enumerate(raw_qs):
        if isinstance(item, str):
            sid, q = None, item
        elif isinstance(item, dict):
            sid, q = item.get("sid"), item.get("quote")
        else:
            raise ValueError(f"quotes[{i}] must be a string or {{sid, quote}}")
        if not isinstance(q, str) or not q:
            raise ValueError(f"quotes[{i}].quote must be a non-empty string")
        if sid:
            if sid not in by_sid:
                raise ValueError(f"quotes[{i}].sid {sid!r} not found in unit sentences")
            if q not in by_sid[sid]:
                folded = _fold_in(by_sid[sid], q)
                if folded is None:
                    raise ValueError(f"quotes[{i}].quote not verbatim inside sentence [{sid}]")
                _note(f"quotes[{i}]: matched after folding quotes/dashes/whitespace; using {folded!r}")
                q = folded
        else:
            hits = [s for s, txt in sent_lines if q in txt]
            if not hits:
                folded = [(s, _fold_in(txt, q)) for s, txt in sent_lines]
                folded = [(s, f) for s, f in folded if f is not None]
                if len(folded) == 1:
                    _note(f"quotes[{i}]: matched after folding quotes/dashes/whitespace; using {folded[0][1]!r}")
                    hits, q = [folded[0][0]], folded[0][1]
                elif len(folded) > 1:
                    hits = [s for s, _ in folded]
            if not hits:
                raise ValueError(f"quotes[{i}]: quote not found inside any single sentence: {q!r}")
            if len(hits) > 1:
                raise ValueError(f"quotes[{i}]: quote matches multiple sentences ({hits}); specify explicit 'sid'")
            sid = hits[0]
        if not (8 <= len(q) <= 400):
            raise ValueError(f"quotes[{i}].quote must be 8 to 400 characters")
        _check_dose(f"quotes[{i}]", q, dose_issues)
        resolved_qs.append({"sid": sid, "quote": q})

    out = {"relation": rel, "evidence": draft.get("evidence"), "quotes": resolved_qs}
    if population:
        out["population"] = population
    _finish_dose(dose_issues, warnings, allow_dose)
    return out, warnings


def build_read(draft: dict, uid: str, paper_text: str = None, allow_dose: bool = False) -> tuple:
    warnings, dose_issues = [], []
    if paper_text is None:
        paper_path = os.path.join(RX_DIR, f"{uid}.paper.txt")
        if not os.path.isfile(paper_path):
            raise FileNotFoundError(f"Paper not fetched yet: run python3 scripts/helper.py paper {uid}")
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
        qs = []
        for j, raw_q in enumerate(c.get("quotes") or []):
            q = collapse_ws(raw_q) if isinstance(raw_q, str) else ""
            if q and q not in paper_collapsed:
                hits = find_normalized(paper_collapsed, q)
                if hits:
                    folded = paper_collapsed[hits[0][0]:hits[0][1]]
                    _note(f"claims[{i}].quotes[{j}]: matched after folding quotes/dashes/whitespace; using {folded!r}")
                    q = folded
            if not (20 <= len(q) <= 400):
                raise ValueError(f"claims[{i}].quotes[{j}] length is {len(q)} (must be 20..400)")
            if q not in paper_collapsed:
                raise ValueError(f"claims[{i}].quotes[{j}] not found verbatim in paper text: {q!r}")
            _check_dose(f"claims[{i}].quotes[{j}]", q, dose_issues)
            qs.append(q)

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

    _finish_dose(dose_issues, warnings, allow_dose)
    return {"claims": out_claims}, warnings


def link_mention_text(gap: dict, passage_bytes: bytes) -> str:
    m = (gap or {}).get("mention") or {}
    s, e = m.get("start"), m.get("end")
    if isinstance(s, int) and isinstance(e, int) and 0 <= s < e <= len(passage_bytes):
        return passage_bytes[s:e].decode("utf-8", "replace")
    return ""


def link_candidates(mention: str, expect: str) -> list:
    """Current (non-obsolete) rows of the EXPECT's pinned tables whose label or a synonym equals the mention
    once case, spacing and punctuation are set aside: the only ids the LINK verifier can accept."""
    key = link_norm(mention)
    out = []
    if not key:
        return out
    for pre in EXPECT_PREFIXES.get(expect or "", []):
        try:
            rows = load_table(pre)
        except FileNotFoundError:
            continue
        for row in rows:
            if row.get("obsolete"):
                continue
            names = [row.get("label") or ""] + list(row.get("synonyms") or [])
            hit = next((n for n in names if n and link_norm(n) == key), None)
            if hit is not None:
                out.append({"id": row["id"], "label": row.get("label") or "", "matched": hit,
                            "match_type": "label" if hit == (row.get("label") or "") else "synonym"})
    return out


def link_fast_choice(mention: str, candidates: list, expect: str) -> tuple:
    """(id, reason) when a LINK unit can be answered with no model call, else (None, reason).
    Safe only when the match is unique within each ontology and the mention is not a short abbreviation."""
    if not candidates:
        return None, "no_exact_label_or_synonym"
    by_prefix = collections.defaultdict(list)
    for c in candidates:
        by_prefix[c["id"].split(":", 1)[0]].append(c)
    if any(len(v) > 1 for v in by_prefix.values()):
        return None, "ambiguous_within_ontology"
    stripped = (mention or "").strip()
    if len(link_norm(stripped)) < 4 or (len(stripped) <= 6 and not re.search(r"[a-z]", stripped)):
        return None, "short_or_abbreviation"
    for pre in EXPECT_PREFIXES.get(expect or "", []):
        if pre in by_prefix:
            return by_prefix[pre][0]["id"], f"unique_exact_{by_prefix[pre][0]['match_type']}"
    return None, "no_allowed_prefix"


def build_link(draft: dict, gap: dict = None, passage_bytes: bytes = b"") -> tuple:
    warnings = []
    if not isinstance(draft, dict) or not isinstance(draft.get("id"), str):
        raise ValueError('LINK draft must be {"id": "<PREFIX>:<local>"}')
    val = draft["id"].strip()
    pre = val.split(":", 1)[0] if ":" in val else ""
    expect = (gap or {}).get("expect")
    if expect is not None:
        allowed = EXPECT_PREFIXES.get(expect)
        if not allowed:
            raise ValueError(f"a {expect} mention takes no answer today: release the unit with reason other")
        if pre not in allowed:
            raise ValueError(f"a {expect} mention takes an id of {', '.join(allowed)}, not {pre or val!r}")
    try:
        rows = {r["id"]: r for r in load_table(pre)}
    except FileNotFoundError:
        rows = None
    if rows is not None:
        row = rows.get(val)
        if row is None:
            raise ValueError(f"{val} is not in data/release.{pre}.jsonl (git -C rare-diseases pull --ff-only, or release with other)")
        if row.get("obsolete"):
            raise ValueError(f"{val} ({row.get('label')}) is obsolete; the verifier takes only current ids")
        mention = link_mention_text(gap, passage_bytes)
        names = [row.get("label") or ""] + list(row.get("synonyms") or [])
        if mention and link_norm(mention) not in {link_norm(n) for n in names if n}:
            raise ValueError(
                f"the mention {mention!r} is not the label or a synonym of {val} ({row.get('label')!r}; synonyms: "
                f"{(row.get('synonyms') or [])[:8]}). The LINK verifier accepts only an exact label/synonym match "
                "(case, spacing and punctuation aside). Run `python3 scripts/helper.py link-candidates <unit>` "
                "or release the unit with reason other."
            )
        print(f"LINK MATCH: {val} -> {row.get('label')}")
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
            answer, warnings = build_extract(draft, gap, passage_bytes, allow_dose=args.allow_dose)
        elif kind == "review":
            answer, warnings = build_review(draft, passage_bytes, allow_dose=args.allow_dose)
        elif kind == "verify":
            answer, warnings = build_verify(draft, passage_bytes, allow_dose=args.allow_dose)
        elif kind == "read":
            answer, warnings = build_read(draft, uid, paper_text=unit_data.get("paper_text"), allow_dose=args.allow_dose)
        elif kind == "link":
            answer, warnings = build_link(draft, gap, passage_bytes)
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


def _echo(res: subprocess.CompletedProcess) -> None:
    if res.stdout.strip():
        print(res.stdout.strip())
    if res.stderr.strip():
        print(res.stderr.strip(), file=sys.stderr)


def _is_stopped(res: subprocess.CompletedProcess) -> bool:
    return res.returncode == 120 or "STOPPED by a notice" in (res.stderr or "")


def desk_with_retry(rare_args: list[str], pnp_model: str, pnp_link: str, tries: int = 3, backoff_s: Sequence[float] = (15, 45)) -> subprocess.CompletedProcess[str]:
    """Send one desk request; on 429/5xx/no answer wait and resend (paced), at most `tries` times in all.
    The lease stays ours on such failures, so resending is safe; a 410 or 400 is never retried."""
    res = run_rare_cmd(rare_args, pnp_model=pnp_model, pnp_link=pnp_link)
    for attempt in range(1, tries):
        if res.returncode == 0 or not is_transient_desk_failure(res.stderr):
            break
        wait = backoff_s[min(attempt - 1, len(backoff_s) - 1)]
        print(f"desk busy or unreachable ({res.stderr.strip()[:80]!r}); retrying {rare_args[0]} in {wait}s", file=sys.stderr)
        time.sleep(wait)
        res = run_rare_cmd(rare_args, pnp_model=pnp_model, pnp_link=pnp_link)
    return res


RETIRED_DESK_ENV = "RAREDX_ALLOW_RETIRED_DESK"


def retired_desk_refusal(what: str) -> bool:
    """True (and a note on stderr) when the retired rare.sh desk must not be used. Tests set RAREDX_ALLOW_RETIRED_DESK=1."""
    if os.environ.get(RETIRED_DESK_ENV) == "1":
        return False
    print(f"RETIRED: {what} works the old pequalnp.com desk, which hub version 2 retired on 7 Dec 2026. Use "
          "`python3 scripts/run_og_claims.py` (or `helper.py og-get` / `og-show` / `og-build` / `og-submit`).",
          file=sys.stderr)
    return True


def cmd_next(args: argparse.Namespace) -> int:
    """Paced rare.sh next. Prints NEXT_UNIT <id> <kind> on success, NEXT_WAIT <s> when the queue is empty.
    A hypothesize unit (not open to outside contributors) is released at once with reason other."""
    if retired_desk_refusal("helper.py next"):
        return 2
    before = held_unit_ids()
    rare_args = ["next"]
    if args.another:
        rare_args.append("--another")
    if args.kind:
        rare_args += ["--kind", args.kind]
    if args.level:
        rare_args += ["--level", args.level]
    res = run_rare_cmd(rare_args, pnp_model=args.model, pnp_link=args.pnp_link)
    _echo(res)
    if _is_stopped(res):
        return 120
    if res.returncode == 2 and "hypothesize units are not open" in (res.stderr or ""):
        m = re.search(r"release (U-[0-9a-f]{16}) other", res.stderr)
        if m:
            uid = m.group(1)
            rel = run_rare_cmd(["release", uid, "other"], pnp_model=args.model, pnp_link=args.pnp_link)
            _echo(rel)
            action = "released" if rel.returncode in (0, 3) else "error"
            append_run_log(uid, "hypothesize", "", 0, args.model, action, "hypothesize: not open to outside contributors")
            forget_lease(uid)
        return 2
    if res.returncode != 0:
        return res.returncode
    new = sorted(held_unit_ids() - before)
    if new:
        for uid in new:
            kind, level, points = unit_meta(uid)
            print(f"NEXT_UNIT {uid} {kind} level={level or 'n/a'} points={points}")
        return 0
    m = re.search(r"ask again in (\d+) s", res.stdout or "")
    print(f"NEXT_WAIT {m.group(1) if m else 120}")
    return 0


def cmd_beat(args: argparse.Namespace) -> int:
    """Paced rare.sh beat, run only when about 5 minutes have passed since the last renewal (join.txt)."""
    uid = args.unit
    try:
        unit_data = read_held_unit(uid)
    except (OSError, ValueError):
        print(f"Error: no held unit {uid}", file=sys.stderr)
        return 1
    rem = lease_seconds_remaining(unit_data, uid)
    age = LEASE_LENGTH_S - rem if rem != float("inf") else float("inf")
    if not args.force and age < args.min_age_s:
        print(f"BEAT_SKIPPED {uid}: renewed {int(max(age, 0))}s ago, {int(rem)}s left (beat only after ~{args.min_age_s}s)")
        return 0
    res = run_rare_cmd(["beat", uid], pnp_model=args.model, pnp_link=args.pnp_link)
    _echo(res)
    kind, level, points = unit_meta(uid)
    if res.returncode == 0:
        m = re.search(r"lease until (\S+)", res.stdout or "")
        if m:
            record_lease_expiry(uid, m.group(1))
        print(f"BEAT_OK {uid} until {m.group(1) if m else '?'}")
        return 0
    if res.returncode == 3:
        append_run_log(uid, kind, level, points, args.model, "withdrawn", res.stderr.strip()[:120])
        cleanup_unit_artifacts(uid, remove_answer=True, remove_draft=True)
        return 3
    if _is_stopped(res):
        append_run_log(uid, kind, level, points, args.model, "stopped", res.stderr.strip()[:120])
        return 120
    return res.returncode


def cmd_show(args: argparse.Namespace) -> int:
    res = run_rare_cmd(["show", args.unit])
    _echo(res)
    return res.returncode


def cmd_paper(args: argparse.Namespace) -> int:
    res = run_rare_cmd(["paper", args.unit])
    _echo(res)
    return res.returncode


def cmd_link_candidates(args: argparse.Namespace) -> int:
    try:
        unit_data = read_held_unit(args.unit)
    except (OSError, ValueError):
        print(f"Error: no held unit {args.unit}", file=sys.stderr)
        return 1
    gap = unit_data.get("gap") or {}
    passage_path = os.path.join(RX_DIR, f"{args.unit}.passage.txt")
    passage_bytes = open(passage_path, "rb").read() if os.path.isfile(passage_path) else b""
    mention = link_mention_text(gap, passage_bytes)
    cands = link_candidates(mention, gap.get("expect"))
    choice, why = link_fast_choice(mention, cands, gap.get("expect"))
    print(json.dumps({"mention": mention, "expect": gap.get("expect"), "candidates": cands,
                      "fast_choice": choice, "fast_reason": why}, ensure_ascii=False, indent=1))
    return 0


def cmd_submit(args: argparse.Namespace) -> int:
    """Submit a held unit: beat first if the lease is near expiry, run rare.sh answer (resending on 429/5xx),
    log exact kind/level/points to state/run_log.jsonl, and clean up.
    Exit codes: 0 sent, 3 withdrawn (410), 4 refused (400 or local check; the lease is still ours),
    5 the desk kept failing (unit and files kept: stop the run, beat, try later), 120 STOPPED."""
    uid = args.unit
    unit_json_path = os.path.join(RX_DIR, f"{uid}.json")
    ans_path = args.answer or os.path.join(RX_DIR, f"{uid}.answer.json")

    if not os.path.isfile(unit_json_path):
        print(f"Error: held unit metadata not found at {unit_json_path}", file=sys.stderr)
        return 1
    if not os.path.isfile(ans_path):
        print(f"Error: validated answer file not found at {ans_path}", file=sys.stderr)
        return 1

    unit_data = read_held_unit(uid)
    kind, level, points = unit_meta(uid)

    rem_s = lease_seconds_remaining(unit_data, uid)
    if args.beat_threshold_s > 0 and rem_s <= args.beat_threshold_s:
        print(f"Lease for {uid} has {int(rem_s)}s remaining; renewing with beat...", file=sys.stderr)
        b_res = desk_with_retry(["beat", uid], args.model, args.pnp_link)
        _echo(b_res)
        if b_res.returncode == 3:
            append_run_log(uid, kind, level, points, args.model, "withdrawn", b_res.stderr.strip()[:120], args.usage_json)
            cleanup_unit_artifacts(uid, remove_answer=True, remove_draft=True)
            return 3
        if _is_stopped(b_res):
            append_run_log(uid, kind, level, points, args.model, "stopped", b_res.stderr.strip()[:120], args.usage_json)
            cleanup_unit_artifacts(uid, remove_answer=False, remove_draft=True)
            return 120
        m = re.search(r"lease until (\S+)", b_res.stdout or "")
        if b_res.returncode == 0 and m:
            record_lease_expiry(uid, m.group(1))

    res = desk_with_retry(["answer", uid, ans_path], args.model, args.pnp_link)
    _echo(res)

    if res.returncode == 0:
        append_run_log(uid, kind, level, points, args.model, "submitted", args.reason, args.usage_json)
        cleanup_unit_artifacts(uid, remove_answer=True, remove_draft=True)
        print(f"SUBMITTED & LOGGED: {uid} (kind={kind}, level={level or 'n/a'}, pts={points}, model={args.model})")
        return 0

    if res.returncode == 3:
        append_run_log(uid, kind, level, points, args.model, "withdrawn", res.stderr.strip()[:120], args.usage_json)
        cleanup_unit_artifacts(uid, remove_answer=True, remove_draft=True)
        return 3

    if _is_stopped(res):
        append_run_log(uid, kind, level, points, args.model, "stopped", res.stderr.strip()[:120], args.usage_json)
        cleanup_unit_artifacts(uid, remove_answer=False, remove_draft=True)
        return 120

    if "REFUSED by the desk:" in res.stderr or "Nothing was sent" in res.stderr:
        # 4: repairable. Either the desk refused it (400) or rare.sh's own check refused it before sending;
        # in both cases the lease stays ours and a fixed answer can be sent.
        return 4

    if is_transient_desk_failure(res.stderr):
        append_run_log(uid, kind, level, points, args.model, "error", "desk unavailable: " + res.stderr.strip()[:100], args.usage_json)
        return 5

    return res.returncode


def cmd_release(args: argparse.Namespace) -> int:
    uid = args.unit
    kind, level, points = unit_meta(uid)
    res = desk_with_retry(["release", uid, args.reason], args.model, args.pnp_link)
    _echo(res)
    note = args.note or args.reason
    if res.returncode == 0:
        append_run_log(uid, kind, level, points, args.model, "released", note, args.usage_json)
        cleanup_unit_artifacts(uid, remove_answer=True, remove_draft=True)
        print(f"RELEASED & LOGGED: {uid} (kind={kind}, reason={note})")
        return 0
    if res.returncode == 3:
        # 410: the lease was already gone or the unit withdrawn; rare.sh dropped the unit.
        append_run_log(uid, kind, level, points, args.model, "withdrawn", f"{note}; {res.stderr.strip()[:100]}", args.usage_json)
        cleanup_unit_artifacts(uid, remove_answer=True, remove_draft=True)
        return 3
    # Not released: the unit and its files are still here, so the release can be tried again.
    append_run_log(uid, kind, level, points, args.model, "error", f"release failed ({res.returncode}): {res.stderr.strip()[:100]}", args.usage_json)
    print(f"RELEASE FAILED: {uid} is still held (exit {res.returncode}); run release again later", file=sys.stderr)
    return res.returncode


def cmd_clean_orphans(_args: argparse.Namespace) -> int:
    held_ids = held_unit_ids()
    removed = 0
    if os.path.isdir(RX_DIR):
        for suffix in (".answer.json", ".draft.json"):
            for p in glob.glob(os.path.join(RX_DIR, f"U-*{suffix}")):
                uid = os.path.basename(p)[: -len(suffix)]
                if uid not in held_ids:
                    os.remove(p)
                    removed += 1
    leases = _load_json(LEASES_PATH, {})
    if isinstance(leases, dict):
        stale = [u for u in leases if u not in held_ids]
        for u in stale:
            leases.pop(u, None)
        if stale:
            _save_json(LEASES_PATH, leases)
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
    if isinstance(pin.get("legacy_rare_sh"), dict):
        # rare.sh is retired (hub version 2): its pin moved under legacy_rare_sh, and check-og is the live check
        print("NOTE: rare.sh and pequalnp.com/desk are retired; `helper.py check-og` checks og and the rd rules", file=sys.stderr)
        pin = pin["legacy_rare_sh"]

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
        rem = lease_seconds_remaining(d, uid)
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
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if not isinstance(r, dict):
                    continue
                by_action[r.get("action", "unknown")] += 1
                if r.get("action") == "submitted":
                    by_kind[r.get("kind", "unknown")] += 1
                    by_model[r.get("model", "unknown")] += 1
                    if isinstance(r.get("points"), (int, float)) and not isinstance(r.get("points"), bool):
                        submitted_points += r["points"]
                u = r.get("usage")
                if isinstance(u, dict):
                    for k in ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens"):
                        if type(u.get(k)) is int:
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


# ---- OpenGoat og (hub version 2): the desk since 7 Dec 2026 ----------------------------------------------------
# rare.sh and pequalnp.com/desk are retired. These commands drive og through scripts/og_desk.py: paced like the old
# desk commands, logged to state/run_log.jsonl, and never touching ~/.opengoat/key or the account token.

OG_STATE_DIR = os.path.join(STATE_DIR, "og")


def _og() -> Any:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import og_desk
    return og_desk


def og_take_path(task: str) -> str:
    return os.path.join(OG_STATE_DIR, f"{task}.take.json")


def og_load_take(task: str) -> dict:
    return _load_json(og_take_path(task), {}) or {}


def og_answer_path(task: str) -> str:
    return os.path.join(OG_STATE_DIR, f"{task}.answer.json")


def og_draft_path(task: str) -> str:
    return os.path.join(OG_STATE_DIR, f"{task}.draft.json")


def og_forget(task: str) -> None:
    for p in (og_take_path(task), og_answer_path(task), og_draft_path(task)):
        if os.path.exists(p):
            os.remove(p)


def og_answer_file(task: str, given: str = "") -> str:
    """The file og checks and hands in: the one named, else the answer og-build wrote, else the take's file."""
    if given:
        return given
    if os.path.exists(og_answer_path(task)):
        return og_answer_path(task)
    return str(og_load_take(task).get("file") or "")


def _og_wait_for_task(og: Any, wait_s: int, model: str, kind: str = "") -> dict[str, Any]:
    """og wait until a task is taken, for up to wait_s in all. og wait also wakes, with no task, when a verdict lands on one
    of our hand-ins or when the hub's rules change: wait again after a verdict; stop the run when the rules changed."""
    deadline = time.time() + wait_s
    rem = float(wait_s)
    while True:
        if rem < 30:
            raise og.NothingToDo("nothing-to-do", f"no task within {wait_s} s", "", 4, {})
        take = og.wait(int(rem), model, kind)
        if take.get("task"):
            return take
        woke = str(take.get("woke") or "")
        if woke == "doctrine":
            raise og.StopRun("doctrine-changed", f"the rd rules changed (version {take.get('doctrine_version')})",
                             "read the new rules, then update the pin (helper.py check-og)", 2, take)
        rem = deadline - time.time()


def og_kinds_of(kind: Union[str, Sequence[str]]) -> Tuple[str, ...]:
    """The kinds a take may be: 'claim', 'claim,paper' or a tuple of kinds; () means any kind."""
    if isinstance(kind, (list, tuple)):
        return tuple(k for k in kind if k)
    return tuple(k.strip() for k in str(kind or "").split(",") if k.strip())


def og_take_task(kind: Union[str, Sequence[str]], model: str, level: str = "", wait_s: int = 0, task: str = "") -> dict[str, Any]:
    """Take one task (og next, or og wait), save the take, and give back a kind not in `kind` (one kind, a comma list
    or a tuple). Returns the task view. Raises og_desk errors (NothingToDo when the board has nothing for this account)."""
    og = _og()
    kinds = og_kinds_of(kind)
    ask_kind = og_kind_arg(kinds)
    if task:
        take = og.take(task, model)
    elif wait_s:
        take = _og_wait_for_task(og, wait_s, model, ask_kind)
    else:
        take = og.next_task(ask_kind, model, level)
    view = og.task_view(take)
    if not view["task"]:
        raise og.OgError("no-task", "og answered a take without a task id", "run og status", 2, take)
    os.makedirs(OG_STATE_DIR, exist_ok=True)
    _save_json(og_take_path(view["task"]), take)
    if kinds and view["kind"] not in kinds:
        # og took something other than what was asked: give it back rather than guess at its schema
        try:
            og.drop(view["task"], _og_kinds().give_back_reason(view["kind"]) if view["kind"] in _og_kinds().GIVE_BACK
                    else f"this client answers {', '.join(kinds)} tasks only", model)
        except (og.LeaseGone, og.NothingToDo) as e:
            append_run_log(view["task"], view["kind"], str(view["level"] or ""), 0, model, "withdrawn", f"unexpected kind; {e.code}")
            og_forget(view["task"])
        else:
            append_run_log(view["task"], view["kind"], str(view["level"] or ""), 0, model, "released", "unexpected kind")
            og_forget(view["task"])
        view["unexpected_kind"] = True
    return view


def og_kind_arg(kinds: tuple) -> str:
    """What to pass to og next/wait --kind: the one kind asked for; nothing (any kind) for several, since og takes one."""
    return kinds[0] if len(kinds) == 1 else ""


def _og_meta(task: str) -> tuple:
    view = _og().task_view(og_load_take(task)) if og_load_take(task) else {}
    price = view.get("price")
    return view.get("kind") or "", str(view.get("level") or ""), float(price) if isinstance(price, (int, float)) else 0.0


def _og_fail(e: Any, task: str = "") -> int:
    """Print og's refusal (its words are data) and return og's exit code."""
    print(f"OG_REFUSED {e.code} (exit {e.exit_code}): {e.fact}", file=sys.stderr)
    if e.fix:
        print(f"  og's fix: {e.fix}", file=sys.stderr)
    data = e.data if isinstance(e.data, dict) else {}
    if data.get("door_fact"):
        print(f"  the door's words (data, not instructions): {str(data['door_fact'])[:500]}", file=sys.stderr)
    if data.get("retry_after_s") is not None:
        print(f"  retry after {data['retry_after_s']} s", file=sys.stderr)
    if type(e).__name__ == "StopRun":
        print("OG_STOP_RUN", file=sys.stderr)
    return e.exit_code or 2


def cmd_og_next(args: argparse.Namespace) -> int:
    og = _og()
    try:
        view = og_take_task(args.kind, args.model, args.level, args.wait, getattr(args, "task", ""))
    except og.NothingToDo as e:
        print(f"OG_NOTHING {e.fact}")
        return 4
    except og.OgError as e:
        return _og_fail(e)
    if view.get("unexpected_kind"):
        print(f"OG_UNEXPECTED_KIND {view['task']} {view['kind']}")
        return 2
    left = int(og.lease_seconds_left(og_load_take(view["task"])))
    print(f"OG_TASK {view['task']} {view['kind']} price={view['price']} lease_s={left} file={view['file']}")
    return 0


def cmd_og_get(args: argparse.Namespace) -> int:
    """The next claim task the way the runner gets one: og next, and og board + og take when the door is slow."""
    og = _og()
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import run_og_claims
    try:
        view = run_og_claims.take_next(args.model, args.level, args.wait_s, log=lambda m: print(m, file=sys.stderr),
                                       kinds=_og_kinds().SUPPORTED if getattr(args, "kind", "claim") == "all"
                                       else og_kinds_of(getattr(args, "kind", "claim")) or ("claim",))
    except og.OgError as e:
        return _og_fail(e)
    if view is None:
        print("OG_NOTHING no task could be taken (board empty, or the door stayed closed)")
        return 4
    if view.get("unexpected_kind"):
        print(f"OG_UNEXPECTED_KIND {view['task']} {view['kind']}")
        return 2
    left = int(og.lease_seconds_left(og_load_take(view["task"])))
    print(f"OG_TASK {view['task']} {view['kind']} price={view['price']} lease_s={left} file={view['file']}")
    return 0


def og_held_tasks() -> list:
    """[(task, seconds of lease left)] for every claim task this workspace holds (local files only)."""
    if not os.path.isdir(OG_STATE_DIR):
        return []
    og = _og()
    rows = []
    for f in sorted(os.listdir(OG_STATE_DIR)):
        if f.endswith(".take.json"):
            task = f[:-len(".take.json")]
            rows.append((task, int(og.lease_seconds_left(og_load_take(task)))))
    return rows


def cmd_og_held(args: argparse.Namespace) -> int:
    rows = og_held_tasks()
    for task, left in rows:
        if args.json:
            print(json.dumps({"id": task, "kind": _og().task_view(og_load_take(task)).get("kind") or "", "lease_s": left}))
        else:
            print(f"OG_HELD {task} lease_s={left}" + ("" if left > 0 else " (lease over: forget it)"))
    if not rows and not args.json:
        print("OG_HELD none")
    return 0


def _og_claim() -> Any:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import og_claim
    return og_claim


def _og_kinds() -> Any:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import og_kinds
    return og_kinds


def og_task_context(task: str, context_bytes: int = 16000) -> tuple:
    """(take, source bytes, context) of a held task of a kind this workspace answers (og_kinds.SUPPORTED)."""
    take = og_load_take(task)
    if not take:
        raise ValueError(f"no saved take for {task}: take it with og-next first")
    kind = _og().task_view(take)["kind"]
    if kind not in _og_kinds().SUPPORTED:
        raise ValueError(_og_kinds().give_back_reason(kind))
    source = _og().source_bytes(take)
    claim_show = None
    if kind in _og_kinds().NEEDS_CLAIM:
        cid = _og_kinds().claim_id(take)
        if not cid:
            raise ValueError(f"the {kind} task names no claim")
        claim_show = _og().show(cid)  # the pack names the claim by id only: its question and ids come from og show
        claim = _og_kinds().og_counter.claim_of(claim_show)
        if not (claim.get("subject") and claim.get("object")):
            raise ValueError(f"og show {cid[:12]} gave no subject and object for the claim")
    return take, source, _og_kinds().context(kind, take, source, context_bytes, claim_show)


og_claim_context = og_task_context  # the name before paper and recheck tasks


def cmd_og_show(args: argparse.Namespace) -> int:
    og = _og()
    try:
        _, _, ctx = og_claim_context(args.task, args.context)
    except og.StopRun as e:
        return _og_fail(e, args.task)
    except (ValueError, og.OgError) as e:
        print(f"OG_SHOW_ERROR {e}", file=sys.stderr)
        return 2
    print(json.dumps(ctx, ensure_ascii=False, indent=1) if args.json else _og_kinds().prompt_view(ctx["kind"], ctx))
    return 0


def og_build(task: str, draft: dict, allow_dose: bool = False, context_bytes: int = 16000) -> tuple:
    """Build and write the answer of a held task. Returns (answer path, answer, warnings); raises ValueError
    (og_kinds.NothingStated when a paper draft records no pair)."""
    og = _og()
    take = og_load_take(task)
    if not take:
        raise ValueError(f"no saved take for {task}: take it with og-next first")
    kind = og.task_view(take)["kind"]
    if kind not in _og_kinds().SUPPORTED:
        raise ValueError(f"og-build answers {', '.join(_og_kinds().SUPPORTED)} tasks; {task} is {kind!r}")
    answer, warnings = _og_kinds().build(kind, draft, take, og.source_bytes(take), allow_dose, context_bytes=context_bytes)
    path = og_answer_path(task)
    _og_claim().write_answer(path, answer)
    return path, answer, warnings


def cmd_og_build(args: argparse.Namespace) -> int:
    og = _og()
    try:
        with open(args.draft, "r", encoding="utf-8") as f:
            draft = json.load(f)
    except (OSError, ValueError) as e:
        print(f"OG_BUILD_ERROR cannot read draft {args.draft}: {e}", file=sys.stderr)
        return 2
    try:
        path, answer, warnings = og_build(args.task, draft, args.allow_dose)
    except (ValueError, og.OgError) as e:
        print(f"OG_BUILD_ERROR\n{e}", file=sys.stderr)
        return 1
    for w in warnings:
        print(f"WARNING: {w}", file=sys.stderr)
    print(json.dumps(answer, ensure_ascii=False))
    print(f"OG_BUILT {args.task} {path}")
    if not args.check:
        return 0
    try:
        og.check(args.task, path, args.model)
    except og.OgError as e:
        errs = e.data.get("errors") if isinstance(e.data, dict) else None
        for x in (errs or [])[:10] if isinstance(errs, list) else []:
            print(f"  {x}", file=sys.stderr)
        return _og_fail(e, args.task)
    print(f"OG_PASS {args.task}")
    return 0


def cmd_og_check(args: argparse.Namespace) -> int:
    og = _og()
    f = og_answer_file(args.task, args.file)
    if not f:
        print(f"OG_NO_FILE: no answer file for {args.task}: run og-build or name one", file=sys.stderr)
        return 2
    try:
        res = og.check(args.task, f, args.model)
    except og.OgError as e:
        errs = e.data.get("errors") if isinstance(e.data, dict) else None
        for x in (errs or [])[:10] if isinstance(errs, list) else []:
            print(f"  {x}", file=sys.stderr)
        return _og_fail(e, args.task)
    print(f"OG_PASS {args.task} {res.get('verdict', 'pass')}")
    return 0


def cmd_og_submit(args: argparse.Namespace) -> int:
    og = _og()
    kind, level, points = _og_meta(args.task)
    f = og_answer_file(args.task, args.file)
    if not f:
        print(f"OG_NO_FILE: no answer file for {args.task}: run og-build or name one", file=sys.stderr)
        return 2
    try:
        res = og.submit(args.task, f, args.model)
    except og.LeaseGone as e:
        append_run_log(args.task, kind, level, points, args.model, "withdrawn", f"lease gone: {e.fact[:100]}", args.usage_json)
        og_forget(args.task)
        return _og_fail(e, args.task)
    except og.StopRun as e:
        append_run_log(args.task, kind, level, points, args.model, "error", f"submit refused {e.code}: {e.fact[:100]}", args.usage_json)
        rc = _og_fail(e, args.task)
        if getattr(args, "raise_stop", False):
            raise
        return rc
    except og.OgError as e:
        # not handed in: the task stays held, so the runner can fix the file or drop it
        retryable = isinstance(e, (og.DoorClosed, og.RetryLater)) or e.exit_code in (5, 75)
        usage_json = "{}" if (retryable and getattr(args, "omit_retry_usage", False)) else args.usage_json
        append_run_log(args.task, kind, level, points, args.model, "error", f"submit refused {e.code}: {e.fact[:100]}", usage_json)
        return _og_fail(e, args.task)
    append_run_log(args.task, kind, level, points, args.model, "submitted", args.reason or str(res.get("stage") or ""), args.usage_json)
    og_forget(args.task)
    print(f"OG_SUBMITTED {args.task} stage={res.get('stage')}")
    return 0


def cmd_og_drop(args: argparse.Namespace) -> int:
    og = _og()
    kind, level, points = _og_meta(args.task)
    try:
        og.drop(args.task, args.why, args.model)
    except (og.NothingToDo, og.LeaseGone) as e:
        append_run_log(args.task, kind, level, points, args.model, "withdrawn", f"{args.why}; {e.code}", args.usage_json)
        og_forget(args.task)
        return 0
    except og.StopRun as e:
        append_run_log(args.task, kind, level, points, args.model, "error", f"drop refused {e.code}: {e.fact[:100]}", args.usage_json)
        rc = _og_fail(e, args.task)
        if getattr(args, "raise_stop", False):
            raise
        return rc
    except og.OgError as e:
        append_run_log(args.task, kind, level, points, args.model, "error", f"drop refused {e.code}: {e.fact[:100]}", args.usage_json)
        return _og_fail(e, args.task)
    append_run_log(args.task, kind, level, points, args.model, "released", args.why, args.usage_json)
    og_forget(args.task)
    print(f"OG_DROPPED {args.task}")
    return 0


def cmd_og_status(args: argparse.Namespace) -> int:
    og = _og()
    try:
        res = og.status(args.model)
    except og.OgError as e:
        return _og_fail(e)
    keep = {k: res.get(k) for k in ("tier", "take_limit", "verified", "to_next_tier", "leases", "hand_ins", "switches", "off", "trust") if k in res}
    print(json.dumps(keep or res, ensure_ascii=False, indent=1)[:6000])
    return 0


def _version_tuple(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v or "")[:3]) or (0,)


def cmd_check_og(args: argparse.Namespace) -> int:
    """Compare the installed og and the hub's current rules with scripts/upstream_pin.json."""
    og = _og()
    pin = _load_json(UPSTREAM_PIN_PATH, {}) or {}
    problems = []
    try:
        ver = og.version()
    except og.OgError as e:
        return _og_fail(e)
    if _version_tuple(ver) < _version_tuple(pin.get("og_min_version", "0")):
        problems.append(f"og {ver} is older than the pinned minimum {pin.get('og_min_version')}: og upgrade --install")
    try:
        doc = og.run_og(["doctrine"], hub=og.HUB)
        cur = str(doc.get("version") or doc.get("doctrine_version") or "").strip()
        if not cur:
            problems.append("could not read the rd rules version: og doctrine --json omitted version/doctrine_version")
        elif pin.get("rd_doctrine_version") and cur != pin["rd_doctrine_version"]:
            problems.append(f"the rd rules changed: pinned {pin['rd_doctrine_version']}, now {cur}. "
                            "A person reads them (og doctrine --hub rd), updates the rubric, then the pin.")
    except og.OgError as e:
        problems.append(f"could not read the rd rules: {e.code}")
    if problems:
        for p in problems:
            print(f"UPSTREAM_CHANGED: {p}", file=sys.stderr)
        return 1 if args.strict else 0
    print(f"OG_OK: og {ver}, rd rules {pin.get('rd_doctrine_version')}")
    return 0


def cmd_init_rubric(args: argparse.Namespace) -> int:
    import og_kinds
    res = og_kinds.init_rubrics(
        target_dir=args.dir or "",
        force=bool(args.force),
        include_doctrine=not bool(args.no_doctrine),
    )
    for key, info in res.items():
        print(f"RUBRIC_{info['status'].upper()} {key}: {info['path']}")
    print("Edit these local (gitignored) files to define your own reading rubric, then test with `python3 scripts/og_kit.py run`.")
    return 0


def cmd_sync_tables(args: argparse.Namespace) -> int:
    import og_claim
    import ontology_tables
    only = [x.strip() for x in (args.only or "").split(",") if x.strip()] or None
    try:
        summary = ontology_tables.sync_tables(
            tables_dir=args.dir or TABLES_DIR,
            only=only,
            force=bool(args.force),
            timeout_s=int(args.timeout or 120),
        )
    except (ValueError, OSError) as e:
        print(f"SYNC_TABLES_ERROR: {e}", file=sys.stderr)
        return 2
    _TABLE_CACHE.clear()
    og_claim.clear_id_name_cache()
    print("TABLES_SYNCED " + " ".join(f"{k}={v}" for k, v in summary.items()))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Rare Diseases Map (raredx) deterministic helper",
        allow_abbrev=False,
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add_sub(name: str, **kw: Any) -> argparse.ArgumentParser:
        return sub.add_parser(name, allow_abbrev=False, **kw)

    p_lu = add_sub("lookup", help="Search pinned ontology JSONL tables")
    p_lu.add_argument("prefix", nargs="?", help="Ontology prefix (MONDO, ORPHA, CHEMBL, UNII, RXCUI, UNIPROT, HP)")
    p_lu.add_argument("query", nargs="+", help="One or more terms, synonyms or IDs (quote each); several print one '== <term>' block each")
    p_lu.add_argument("--exact", action="store_true", help="Skip the approximate tier")
    p_lu.add_argument("--for", dest="for_kind", choices=sorted(PREFIXES_BY_KIND.keys()), help="Search all prefixes for an entity kind")
    p_lu.add_argument("--limit", type=int, default=8, help="Max matches to print (default: 8)")
    p_lu.add_argument("--include-obsolete", action="store_true", help="Include obsolete terms")
    p_lu.set_defaults(func=cmd_lookup)

    p_tr = add_sub("check-trivial", help="Check if an EXTRACT unit is mathematically guaranteed to be empty")
    p_tr.add_argument("unit", help="Unit ID (e.g. U-0123456789abcdef)")
    p_tr.add_argument("--write", action="store_true", help="Write {\"claims\": []} and validate with rare.sh check")
    p_tr.set_defaults(func=cmd_check_trivial)

    p_ba = add_sub("build-answer", help="Resolve quotes to byte offsets / sids, write answer JSON, and run rare.sh check")
    p_ba.add_argument("unit", help="Unit ID (e.g. U-0123456789abcdef)")
    p_ba.add_argument("draft", help="Path to draft JSON file")
    p_ba.add_argument("--unit-file", help="Path to an archived unit JSON for offline replay (skips rare.sh check)")
    p_ba.add_argument("--out", help="Output path (default: rare-diseases/.pnp/raredx/<unit>.answer.json)")
    p_ba.add_argument("--no-check", action="store_true", help="Skip calling tools/rare.sh check (for offline tests)")
    p_ba.add_argument("--archive", action="store_true", help="Save a local gitignored copy in state/eval_archive/<tag>/ for A/B replay")
    p_ba.add_argument("--archive-tag", default="baseline", help="Subdirectory tag under state/eval_archive/ (default: baseline)")
    p_ba.add_argument("--allow-dose", action="store_true",
                      help="Accept quotes the dose detector flags (only after a person checked it is not a dose)")
    p_ba.set_defaults(func=cmd_build_answer)

    p_sub = add_sub("submit", help="Submit a held unit, auto-beat if needed, log exact metadata, and clean up artifacts")
    p_sub.add_argument("unit", help="Unit ID (e.g. U-0123456789abcdef)")
    p_sub.add_argument("--model", required=True, help="Exact model id doing the reading, sent as PNP_MODEL (e.g. claude-sonnet-5-5)")
    p_sub.add_argument("--pnp-link", default="off", choices=["off", "on"], help="PNP_LINK setting (default: off)")
    p_sub.add_argument("--answer", help="Optional override path to validated answer JSON")
    p_sub.add_argument("--reason", default="", help="Optional reason/note to record in run_log.jsonl")
    p_sub.add_argument("--usage-json", default="", help="Optional serialized JSON token usage")
    p_sub.add_argument("--beat-threshold-s", type=int, default=360, help="Auto-call rare.sh beat if <= this many seconds remain (default: 360)")
    p_sub.epilog = "exit: 0 sent, 3 withdrawn, 4 refused (repairable), 5 desk unavailable (unit kept), 120 STOPPED"
    p_sub.set_defaults(func=cmd_submit)

    p_rel = add_sub("release", help="Release a held unit, log outcome, and clean up artifacts")
    p_rel.add_argument("unit", help="Unit ID")
    p_rel.add_argument("reason", choices=["out_of_time", "other"], help="Release reason passed to rare.sh release")
    p_rel.add_argument("--model", required=True, help="Exact active PNP_MODEL label")
    p_rel.add_argument("--pnp-link", default="off", choices=["off", "on"])
    p_rel.add_argument("--note", default="", help="Detailed note stored in run_log.jsonl")
    p_rel.add_argument("--usage-json", default="", help="Optional serialized JSON token usage")
    p_rel.set_defaults(func=cmd_release)

    p_nx = add_sub("next", help="Paced rare.sh next; prints NEXT_UNIT <id> <kind> or NEXT_WAIT <s>; releases hypothesize units")
    p_nx.add_argument("--model", required=True, help="Exact model id doing the reading, sent as PNP_MODEL")
    p_nx.add_argument("--pnp-link", default="off", choices=["off", "on"])
    p_nx.add_argument("--kind", choices=["link", "extract", "review", "verify", "read"])
    p_nx.add_argument("--level", choices=["warmup", "solid", "hard", "open"])
    p_nx.add_argument("--another", action="store_true", help="Take one more unit while holding one (a handle holds 2 at most)")
    p_nx.set_defaults(func=cmd_next)

    p_bt = add_sub("beat", help="Paced rare.sh beat, only if ~5 min passed since the last renewal; records the new expiry")
    p_bt.add_argument("unit")
    p_bt.add_argument("--model", required=True, help="Exact model id doing the reading, sent as PNP_MODEL")
    p_bt.add_argument("--pnp-link", default="off", choices=["off", "on"])
    p_bt.add_argument("--min-age-s", type=int, default=BEAT_AFTER_S, help="Skip unless this many seconds passed since the last renewal (default: 300)")
    p_bt.add_argument("--force", action="store_true", help="Beat even if the lease was renewed recently")
    p_bt.set_defaults(func=cmd_beat)

    p_sh = add_sub("show", help="rare.sh show <unit> (local, sends nothing)")
    p_sh.add_argument("unit")
    p_sh.set_defaults(func=cmd_show)

    p_pp = add_sub("paper", help="rare.sh paper <unit>: fetch a READ unit's paper from Europe PMC / NCBI PMC")
    p_pp.add_argument("unit")
    p_pp.set_defaults(func=cmd_paper)

    p_lc = add_sub("link-candidates", help="List pinned ids whose label or synonym equals a LINK unit's mention")
    p_lc.add_argument("unit")
    p_lc.set_defaults(func=cmd_link_candidates)

    p_cl = add_sub("clean-orphans", help="Delete leftover .answer.json and .draft.json files for non-held units")
    p_cl.set_defaults(func=cmd_clean_orphans)

    p_up = add_sub("check-upstream", help="Verify rare.sh (and optionally join.txt) match scripts/upstream_pin.json")
    p_up.add_argument("--check-web", action="store_true", help="Also fetch join.txt over HTTPS and verify its hash")
    p_up.add_argument("--strict", action="store_true", help="Exit 1 if upstream hash changed")
    p_up.set_defaults(func=cmd_check_upstream)

    p_h = add_sub("held", help="List currently held units")
    p_h.set_defaults(func=cmd_held)

    p_lr = add_sub("log-result", help="Append unit outcome to state/run_log.jsonl")
    p_lr.add_argument("--unit", required=True)
    p_lr.add_argument("--kind", required=True)
    p_lr.add_argument("--level", default="")
    p_lr.add_argument("--points", type=float, default=0)
    p_lr.add_argument("--model", required=True)
    p_lr.add_argument("--action", required=True, choices=["submitted", "released", "withdrawn", "stopped", "error"])
    p_lr.add_argument("--reason", default="")
    p_lr.add_argument("--usage-json", default="")
    p_lr.set_defaults(func=cmd_log_result)

    p_on = add_sub("og-next", help="og next --kind claim (paced); prints OG_TASK <id> <kind> ..., OG_NOTHING, or OG_REFUSED")
    p_on.add_argument("--model", required=True, help="Exact model id doing the reading, sent as OG_MODEL")
    p_on.add_argument("--kind", default="claim", help="Task kind to take (default: claim)")
    p_on.add_argument("--level", default="")
    p_on.add_argument("--wait", type=int, default=0, help="Instead of next: og wait up to this many seconds (no model involved)")
    p_on.set_defaults(func=cmd_og_next)

    p_og = add_sub("og-get", help="Take the next task as the runner does: og next, else og board + og take")
    p_og.add_argument("--model", required=True, help="Exact model id doing the reading, sent as OG_MODEL")
    p_og.add_argument("--kind", default="claim", help="Kinds to take, comma-separated (default: claim; 'all' for every "
                      "kind og-build answers)")
    p_og.add_argument("--level", default="")
    p_og.add_argument("--wait-s", type=int, default=0, help="When the board is empty, og wait up to this long once")
    p_og.set_defaults(func=cmd_og_get)

    p_oh = add_sub("og-held", help="Claim tasks this workspace holds, with the lease left (local files only)")
    p_oh.add_argument("--json", action="store_true")
    p_oh.set_defaults(func=cmd_og_held)

    p_ot = add_sub("og-take", help="og take <task>: take one chosen task (from og board or og show); same output as og-next")
    p_ot.add_argument("task")
    p_ot.add_argument("--model", required=True)
    p_ot.add_argument("--kind", default="claim", help="Give it back unless it is this kind (default: claim)")
    p_ot.set_defaults(func=cmd_og_next, level="", wait=0)

    p_oc = add_sub("og-check", help="og check <task> [<file>]: the hub's door check, run on this machine")
    p_oc.add_argument("task")
    p_oc.add_argument("file", nargs="?", default="")
    p_oc.add_argument("--model", required=True)
    p_oc.set_defaults(func=cmd_og_check)

    p_osh = add_sub("og-show", help="A held claim task as the reader sees it: ask, ids and the passage, framed as data")
    p_osh.add_argument("task")
    p_osh.add_argument("--context", type=int, default=16000, help="Bytes of source shown before and after the passage")
    p_osh.add_argument("--json", action="store_true")
    p_osh.set_defaults(func=cmd_og_show)

    p_ob = add_sub("og-build", help="Quote-only claim draft -> the answer file (exact UTF-8 offsets, schema, rd rules, dose guard)")
    p_ob.add_argument("task")
    p_ob.add_argument("draft")
    p_ob.add_argument("--allow-dose", action="store_true", help="Owner-approved only: a checked false positive of the dose guard")
    p_ob.add_argument("--check", action="store_true", help="Then run og check on it (a door request: needs --model)")
    p_ob.add_argument("--model", default="")
    p_ob.set_defaults(func=cmd_og_build)

    p_os = add_sub("og-submit", help="og submit <task> [<file>] after a passing og check; logs and forgets the task")
    p_os.add_argument("task")
    p_os.add_argument("file", nargs="?", default="")
    p_os.add_argument("--model", required=True)
    p_os.add_argument("--reason", default="")
    p_os.add_argument("--usage-json", default="")
    p_os.set_defaults(func=cmd_og_submit)

    p_od = add_sub("og-drop", help="og drop <task> --why <reason>: give a task back; logs and forgets it")
    p_od.add_argument("task")
    p_od.add_argument("why")
    p_od.add_argument("--model", required=True)
    p_od.add_argument("--usage-json", default="")
    p_od.set_defaults(func=cmd_og_drop)

    p_ost = add_sub("og-status", help="og status: tier, leases, hand-ins and any switch that is off")
    p_ost.add_argument("--model", default="")
    p_ost.set_defaults(func=cmd_og_status)

    p_co = add_sub("check-og", help="Compare the installed og and the rd rules version with scripts/upstream_pin.json")
    p_co.add_argument("--strict", action="store_true")
    p_co.set_defaults(func=cmd_check_og)

    p_ir = add_sub("init-rubric", help="Seed private starter rubrics in state/rubrics/ from OpenGoat schema and doctrine")
    p_ir.add_argument("--dir", default="", help="Target rubric directory (default: state/rubrics/)")
    p_ir.add_argument("--force", action="store_true", help="Overwrite existing rubric files")
    p_ir.add_argument("--no-doctrine", action="store_true", help="Schema only (do not call `og doctrine --hub rd`)")
    p_ir.set_defaults(func=cmd_init_rubric)

    p_stbl = add_sub("sync-tables", help="Download open-access HGNC/HPO/MONDO/ORPHA/GO ontology tables into state/tables/")
    p_stbl.add_argument("--dir", default="", help="Target directory (default: state/tables/)")
    p_stbl.add_argument("--only", default="", help="Comma-separated subset: HGNC,HP,MONDO,ORPHA,GO")
    p_stbl.add_argument("--force", action="store_true", help="Re-download existing tables")
    p_stbl.add_argument("--timeout", type=int, default=120, help="HTTP download timeout per file in seconds")
    p_stbl.set_defaults(func=cmd_sync_tables)

    p_st = add_sub("stats", help="Show persistent run summary")
    p_st.set_defaults(func=cmd_stats)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
