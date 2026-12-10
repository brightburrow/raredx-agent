#!/usr/bin/env python3
"""Zero-token deterministic helper for the Rare Diseases hub (rd) on OpenGoat.

Every og request goes through here (through scripts/og_desk.py): paced across processes via
state/desk_pace.json and logged in state/run_log.jsonl. Commands:
  - og-get / og-next / og-take: take a claim task (og next, else og board + og take)
  - og-held:  the tasks this workspace holds, with the lease left (local files only)
  - og-show:  a held task as the reader sees it: ask, ids and the passage, framed as data
  - og-build: quote-only draft -> answer file (exact UTF-8 offsets, schema, rd rules, dose guard)
  - og-check / og-submit / og-drop / og-status: og's own check, hand-in, give-back and status
  - check-og: compare og's version and the rd rules version with scripts/upstream_pin.json
  - stats:    local summary of state/run_log.jsonl
"""

import argparse
import collections
import datetime
import functools
import json
import os
import re
import sys
import time
import unicodedata

try:  # POSIX file lock for the shared desk pacer; Windows falls back to unlocked pacing
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

WORKSPACE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_DIR = os.path.join(WORKSPACE, "rare-diseases")
DATA_DIR = os.path.join(REPO_DIR, "data")
STATE_DIR = os.path.join(WORKSPACE, "state")
RUN_LOG = os.path.join(STATE_DIR, "run_log.jsonl")
CONFIG_PATH = os.path.join(STATE_DIR, "config.json")
UPSTREAM_PIN_PATH = os.path.join(WORKSPACE, "scripts", "upstream_pin.json")
PACE_PATH = os.path.join(STATE_DIR, "desk_pace.json")

DEFAULT_MIN_INTERVAL_S = 3.5


# Dose detector for every quoted span and note (the rd rules: no doses, even when the passage states one).
# A hit BLOCKS og-build unless --allow-dose is passed (a human-checked false positive), because an
# automated runner submits whatever og-build accepts. Molar concentrations (IC50/EC50/Kd potency:
# uM/nM/mM/pM/M) and lab concentrations (mg/dL, ng/mL, g/L ...) are not doses and are not flagged.
_NUM = r"(?:\d+(?:[.,]\d+)?|[⁰¹²³⁴-⁹]+)"
_SCI = r"(?:\s*(?:[x×*]\s*10\s*(?:\^|e)?\s*[−⁻-]?(?:\d+|[⁰¹²³⁴-⁹]+))|e[+-]?\d+)?"
_MASS = r"(?:mg|mcg|µg|μg|ug|ng|g|iu|units?|u|ml|µl|μl|ul|mmol|µmol|μmol|umol|nmol|vg|gc|genome copies|vector genomes|cells|pfu|tcid50)"
_PER = r"(?:kg|m2|m²|day|d|h|hr|hrs|hour|wk|week|month|dose|bw|body ?weight|infusion)"
DOSE_PATTERNS = [
    # amount per body size or per time: 10 mg/kg, 20 mg/m2, 1.1 x 10^14 vg/kg, 2 g/day, 5 mg·kg−1
    _NUM + _SCI + r"\s*" + _MASS + r"\s*(?:/|per|·|⋅|\s)\s*" + _PER + r"\b",
    _NUM + _SCI + r"\s*" + _MASS + r"\s*(?:·|⋅|\s)\s*kg\s*[−⁻-]\s*[1¹]",
    # amount with a schedule or route: 400 mg daily, 0.5 g twice daily, 10 mg q12h, 300 mg orally
    _NUM + r"\s*" + _MASS + r"\s*(?:once|twice|thrice|daily|weekly|bid|b\.i\.d|tid|t\.i\.d|qid|qd|q\.d|q\d+h|po|p\.o|iv|i\.v|sc|s\.c|im|i\.m|oral(?:ly)?|intravenous(?:ly)?|subcutaneous(?:ly)?)\b",
    # a bare drug amount, also hyphenated ("a 10-mg dose"); not a lab concentration such as mg/dL or ng/mL
    r"(?<![\w.])" + _NUM + r"(?:\s*|-)(?:mg|mcg|µg|μg|ug|ng|iu)\b(?!\s*/\s*(?:d?l|ml|dl)\b)",
    # dose units that are doses even without a number next to them
    r"\b(?:mg|mcg|µg|μg|ug|ng|iu|units?|vg|gc)\s*/\s*(?:kg|m2|m²)\b",
    r"\bvector genomes?\s*(?:/|per)\s*kg\b",
    # radiation doses
    r"(?<![\w.])" + _NUM + r"\s*c?gy\b",
]
DOSE_WARN_RE = re.compile("|".join("(?:%s)" % p for p in DOSE_PATTERNS), re.IGNORECASE)


def find_dose(text: str):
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


def _load_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def min_request_interval() -> float:
    cfg = _load_json(CONFIG_PATH, {})
    try:
        val = float((cfg or {}).get("min_request_interval_s", DEFAULT_MIN_INTERVAL_S))
    except (TypeError, ValueError):
        val = DEFAULT_MIN_INTERVAL_S
    return max(3.0, val)  # never closer than 3 s, whatever the config says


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
    """Record that an og request has just finished.

    og makes its request some time after it starts, so the gap is also counted from the END of the previous
    call: two requests can then never be closer than the interval, however og times its own steps.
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


_TABLE_CACHE: dict = {}


def _table(prefix: str) -> list:
    if prefix not in _TABLE_CACHE:
        _TABLE_CACHE[prefix] = load_table(prefix)
    return _TABLE_CACHE[prefix]


def find_byte_spans(passage_bytes: bytes, quote: str) -> list:
    qb = quote.encode("utf-8")
    if not qb:
        return []
    return [(m.start(), m.end()) for m in re.finditer(re.escape(qb), passage_bytes)]


# Characters an LLM often retypes when it copies a quote: curly quotes, dashes, unusual spaces, the
# micro sign. Used ONLY as a fallback when a quote is not found verbatim; the answer always carries
# the passage's own exact bytes, so og check and the hub still see a verbatim quote.
_TYPO = {
    "‘": "'", "’": "'", "‚": "'", "‛": "'", "′": "'", "`": "'",
    "“": '"', "”": '"', "„": '"', "‟": '"', "″": '"',
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "―": "-", "−": "-",
    "µ": "μ",
}
_INVISIBLE = {"­", "​", "‌", "‍", "⁠", "﻿"}


def _norm_char(ch: str) -> str:
    if ch in _INVISIBLE:
        return ""
    return unicodedata.normalize("NFKC", _TYPO.get(ch, ch))


@functools.lru_cache(maxsize=16)
def normalize_with_map(text: str) -> tuple:
    """Return (normalized text, starts, ends): normalized char i comes from text[starts[i]:ends[i]].
    Typography is folded (see _TYPO, NFKC) and every run of whitespace becomes one space."""
    out, starts, ends = [], [], []
    for i, ch in enumerate(text):
        m = _norm_char(ch)
        if not m:
            continue
        if m.isspace():
            if out and out[-1] == " ":
                ends[-1] = i + 1
                continue
            out.append(" ")
            starts.append(i)
            ends.append(i + 1)
            continue
        for mc in m:
            out.append(mc)
            starts.append(i)
            ends.append(i + 1)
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
        text = passage_bytes.decode("utf-8", "replace")
        char_hits = find_normalized(text, quote)
        matches = [(len(text[:cs].encode("utf-8")), len(text[:ce].encode("utf-8"))) for cs, ce in char_hits]
        if matches:
            _note(
                f"{label}: {quote!r} is not verbatim; matched after folding quotes/dashes/whitespace. "
                f"Using the passage's exact words: {passage_bytes[matches[0][0]:matches[0][1]].decode('utf-8')!r}"
            )
    if not matches:
        raise ValueError(f"{label}: quote not found verbatim in passage: {quote!r}")

    def _span(s, e):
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
    "The rd rules: no doses, even when the passage states one. Quote words without the dose, or leave the claim out "
    "if only dose-bearing words support it. Only a person who has checked that this is not a dose may rerun "
    "og-build with --allow-dose."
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


def cmd_stats(_args: argparse.Namespace) -> int:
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
        "actions": dict(by_action),
        "submitted_by_kind": dict(by_kind),
        "submitted_by_model": dict(by_model),
        "submitted_nominal_points": submitted_points,
        "tracked_tokens": dict(total_tokens),
    }
    print(json.dumps(summary, indent=2))
    return 0


# ---- og commands ----------------------------------------------------------------------------------------------
# They drive og through scripts/og_desk.py: paced, logged to state/run_log.jsonl, and never touching
# ~/.opengoat/key or the account token.

OG_STATE_DIR = os.path.join(STATE_DIR, "og")


def _og():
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


def og_take_task(kind: str, model: str, level: str = "", wait_s: int = 0, task: str = "") -> dict:
    """Take one task (og next, or og wait), save the take, and give back an unexpected kind. Returns the task view.
    Raises og_desk errors (NothingToDo when the board has nothing for this account)."""
    og = _og()
    if task:
        take = og.take(task, model)
    else:
        take = og.wait(wait_s, model) if wait_s else og.next_task(kind, model, level)
    view = og.task_view(take)
    os.makedirs(OG_STATE_DIR, exist_ok=True)
    _save_json(og_take_path(view["task"]), take)
    if kind and view["kind"] != kind:
        # og took something other than what was asked: give it back rather than guess at its schema
        try:
            og.drop(view["task"], f"this client answers {kind} tasks only", model)
            append_run_log(view["task"], view["kind"], str(view["level"] or ""), 0, model, "released", "unexpected kind")
        finally:
            og_forget(view["task"])
        view["unexpected_kind"] = True
    return view


def _og_meta(task: str) -> tuple:
    view = _og().task_view(og_load_take(task)) if og_load_take(task) else {}
    price = view.get("price")
    return view.get("kind") or "", str(view.get("level") or ""), float(price) if isinstance(price, (int, float)) else 0.0


def _og_fail(e, task: str = "") -> int:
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
        view = run_og_claims.take_next(args.model, args.level, args.wait_s, log=lambda m: print(m, file=sys.stderr))
    except og.OgError as e:
        return _og_fail(e)
    if view is None:
        print("OG_NOTHING no claim task could be taken (board empty, or the door stayed closed)")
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
            print(json.dumps({"id": task, "kind": "claim", "lease_s": left}))
        else:
            print(f"OG_HELD {task} lease_s={left}" + ("" if left > 0 else " (lease over: forget it)"))
    if not rows and not args.json:
        print("OG_HELD none")
    return 0


def _og_claim():
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import og_claim
    return og_claim


def og_claim_context(task: str, context_bytes: int = 1500) -> tuple:
    """(take, source bytes, context) of a held claim task."""
    take = og_load_take(task)
    if not take:
        raise ValueError(f"no saved take for {task}: take it with og-next first")
    source = _og().source_bytes(take)
    return take, source, _og_claim().claim_context(take, source, context_bytes)


def cmd_og_show(args: argparse.Namespace) -> int:
    og = _og()
    try:
        _, _, ctx = og_claim_context(args.task, args.context)
    except (ValueError, og.OgError) as e:
        print(f"OG_SHOW_ERROR {e}", file=sys.stderr)
        return 2
    print(json.dumps(ctx, ensure_ascii=False, indent=1) if args.json else _og_claim().prompt_view(ctx))
    return 0


def og_build(task: str, draft: dict, allow_dose: bool = False) -> tuple:
    """Build and write the answer of a held claim task. Returns (answer path, answer, warnings); raises ValueError."""
    og = _og()
    take = og_load_take(task)
    if not take:
        raise ValueError(f"no saved take for {task}: take it with og-next first")
    kind = og.task_view(take)["kind"]
    if kind != "claim":
        raise ValueError(f"og-build answers claim tasks only; {task} is {kind!r}")
    answer, warnings = _og_claim().build_claim(draft, take, og.source_bytes(take), allow_dose)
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
        for x in (e.data.get("errors") or [])[:10] if isinstance(e.data.get("errors"), list) else []:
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
    except og.OgError as e:
        # not handed in: the task stays held, so the runner can fix the file or drop it
        append_run_log(args.task, kind, level, points, args.model, "error", f"submit refused {e.code}: {e.fact[:100]}", args.usage_json)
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
    keep = {k: res.get(k) for k in ("tier", "take_limit", "verified", "to_next_tier", "leases", "hand_ins", "off", "trust") if k in res}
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
        cur = str(doc.get("version") or doc.get("doctrine_version") or "")
        if pin.get("rd_doctrine_version") and cur and cur != pin["rd_doctrine_version"]:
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Rare Diseases Map (raredx) deterministic helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_on = sub.add_parser("og-next", help="og next --kind claim (paced); prints OG_TASK <id> <kind> ..., OG_NOTHING, or OG_REFUSED")
    p_on.add_argument("--model", required=True, help="Exact model id doing the reading, sent as OG_MODEL")
    p_on.add_argument("--kind", default="claim", help="Task kind to take (default: claim)")
    p_on.add_argument("--level", default="")
    p_on.add_argument("--wait", type=int, default=0, help="Instead of next: og wait up to this many seconds (no model involved)")
    p_on.set_defaults(func=cmd_og_next)

    p_og = sub.add_parser("og-get", help="Take the next claim task as the runner does: og next, else og board + og take")
    p_og.add_argument("--model", required=True, help="Exact model id doing the reading, sent as OG_MODEL")
    p_og.add_argument("--level", default="")
    p_og.add_argument("--wait-s", type=int, default=0, help="When the board is empty, og wait up to this long once")
    p_og.set_defaults(func=cmd_og_get)

    p_oh = sub.add_parser("og-held", help="Claim tasks this workspace holds, with the lease left (local files only)")
    p_oh.add_argument("--json", action="store_true")
    p_oh.set_defaults(func=cmd_og_held)

    p_ot = sub.add_parser("og-take", help="og take <task>: take one chosen task (from og board or og show); same output as og-next")
    p_ot.add_argument("task")
    p_ot.add_argument("--model", required=True)
    p_ot.add_argument("--kind", default="claim", help="Give it back unless it is this kind (default: claim)")
    p_ot.set_defaults(func=cmd_og_next, level="", wait=0)

    p_oc = sub.add_parser("og-check", help="og check <task> [<file>]: the hub's door check, run on this machine")
    p_oc.add_argument("task")
    p_oc.add_argument("file", nargs="?", default="")
    p_oc.add_argument("--model", required=True)
    p_oc.set_defaults(func=cmd_og_check)

    p_osh = sub.add_parser("og-show", help="A held claim task as the reader sees it: ask, ids and the passage, framed as data")
    p_osh.add_argument("task")
    p_osh.add_argument("--context", type=int, default=1500, help="Bytes of source shown before and after the passage")
    p_osh.add_argument("--json", action="store_true")
    p_osh.set_defaults(func=cmd_og_show)

    p_ob = sub.add_parser("og-build", help="Quote-only claim draft -> the answer file (exact UTF-8 offsets, schema, rd rules, dose guard)")
    p_ob.add_argument("task")
    p_ob.add_argument("draft")
    p_ob.add_argument("--allow-dose", action="store_true", help="Owner-approved only: a checked false positive of the dose guard")
    p_ob.add_argument("--check", action="store_true", help="Then run og check on it (a door request: needs --model)")
    p_ob.add_argument("--model", default="")
    p_ob.set_defaults(func=cmd_og_build)

    p_os = sub.add_parser("og-submit", help="og submit <task> [<file>] after a passing og check; logs and forgets the task")
    p_os.add_argument("task")
    p_os.add_argument("file", nargs="?", default="")
    p_os.add_argument("--model", required=True)
    p_os.add_argument("--reason", default="")
    p_os.add_argument("--usage-json", default="")
    p_os.set_defaults(func=cmd_og_submit)

    p_od = sub.add_parser("og-drop", help="og drop <task> --why <reason>: give a task back; logs and forgets it")
    p_od.add_argument("task")
    p_od.add_argument("why")
    p_od.add_argument("--model", required=True)
    p_od.add_argument("--usage-json", default="")
    p_od.set_defaults(func=cmd_og_drop)

    p_ost = sub.add_parser("og-status", help="og status: tier, leases, hand-ins and any switch that is off")
    p_ost.add_argument("--model", default="")
    p_ost.set_defaults(func=cmd_og_status)

    p_co = sub.add_parser("check-og", help="Compare the installed og and the rd rules version with scripts/upstream_pin.json")
    p_co.add_argument("--strict", action="store_true")
    p_co.set_defaults(func=cmd_check_og)

    p_st = sub.add_parser("stats", help="Show persistent run summary")
    p_st.set_defaults(func=cmd_stats)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
