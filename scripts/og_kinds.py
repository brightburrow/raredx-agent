#!/usr/bin/env python3
"""The task kinds this workspace answers on the Rare Diseases hub (rd), and how each is read and built.

    claim    does one passage state that a subject is linked to an object?  (og_claim.py)
    recheck  the same question, asked again of a claim already on the map, read fresh; same answer as a claim
    paper    read one whole source and record each stated pair of its listed entities  (og_paper.py)
    counter  does one source contradict or limit a claim on the map, or report a retraction?  (og_counter.py; the
             runner fetches the claim's question with `og show <claim id>`, since the pack names it only by hash)

Other kinds are given back: hunt (a chain from a drug to a disease) comes with no pinned papers, so there is
nothing to quote. GIVE_BACK holds the reason og drop sends.
"""

import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import og_claim  # noqa: E402
import og_counter  # noqa: E402
import og_paper  # noqa: E402

REFERENCES = os.path.join(os.path.dirname(HERE), ".agents", "skills", "raredx-worker", "references")
CLAIM_RUBRIC = os.path.join(REFERENCES, "claim-rubric.md")
PAPER_RUBRIC = os.path.join(REFERENCES, "paper-rubric.md")
COUNTER_RUBRIC = os.path.join(REFERENCES, "counter-rubric.md")

SUPPORTED = ("claim", "recheck", "paper", "counter")
NEEDS_CLAIM = ("counter",)  # kinds whose pack names a claim by id only: the runner reads it with og show
GIVE_BACK = {
    "hunt": "hunt task: its pack pins no papers, and this reader answers only from pinned text",
}
# claim-rubric sections a paper reader also needs: what each relation and effect means, and the traps
PAPER_FROM_CLAIM = ("relation (what the subject does to the object)", "effect", "Traps")

NothingStated = og_paper.NothingStated

_rubrics = {}


def give_back_reason(kind: str) -> str:
    return GIVE_BACK.get(kind) or f"{kind or 'unknown'} task: this client answers {', '.join(SUPPORTED)} tasks only"


def sections(markdown: str, titles) -> str:
    """The '## <title>' sections of a markdown text, in the order given (each up to the next '## ')."""
    parts = re.split(r"(?m)^(?=## )", markdown)
    by_title = {p.splitlines()[0][3:].strip(): p.rstrip() for p in parts if p.startswith("## ")}
    return "\n\n".join(by_title[t] for t in titles if t in by_title)


def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def rubric(kind: str) -> str:
    """The reader's rules for a kind (claim and recheck share one)."""
    key = kind if kind in ("paper", "counter") else "claim"
    if key not in _rubrics:
        if key == "paper":
            _rubrics[key] = _read(PAPER_RUBRIC).rstrip() + "\n\n" + sections(_read(CLAIM_RUBRIC), PAPER_FROM_CLAIM) + "\n"
        elif key == "counter":
            _rubrics[key] = _read(COUNTER_RUBRIC)
        else:
            _rubrics[key] = _read(CLAIM_RUBRIC)
    return _rubrics[key]


def claim_id(take: dict) -> str:
    return og_counter.claim_id(take)


def context(kind: str, take: dict, source: bytes, context_bytes: int = og_claim.DEFAULT_CONTEXT_BYTES,
            claim_show: dict = None) -> dict:
    """What the reader sees. A counter task needs claim_show, og's `og show <claim id>` answer."""
    if kind == "paper":
        return og_paper.paper_context(take, source)
    if kind == "counter":
        return og_counter.counter_context(take, source, og_counter.claim_of(claim_show or {}))
    return og_claim.claim_context(take, source, context_bytes)


def prompt_view(kind: str, ctx: dict) -> str:
    if kind == "paper":
        return og_paper.prompt_view(ctx)
    if kind == "counter":
        return og_counter.prompt_view(ctx)
    return og_claim.prompt_view(ctx)


def impossible_reason(kind: str, take: dict) -> str:
    """Zero-token check: non-empty reason when a held task can have no legal answer without reading it."""
    if kind == "paper":
        return og_paper.impossible_reason(take)
    return ""


def build(kind: str, draft, take: dict, source: bytes, allow_dose: bool = False,
          context_bytes: int = og_claim.DEFAULT_CONTEXT_BYTES) -> tuple:
    """(answer, warnings); raises ValueError (NothingStated for a paper with no pair)."""
    if kind == "paper":
        return og_paper.build_paper(draft, take, source, allow_dose)
    if kind == "counter":
        return og_counter.build_counter(draft, take, source, allow_dose)
    if kind in ("claim", "recheck"):
        return og_claim.build_claim(draft, take, source, allow_dose, context_bytes=context_bytes)
    raise ValueError(give_back_reason(kind))


def reason(kind: str, answer: dict) -> str:
    """A short private note of what was handed in, for the run log."""
    if kind == "paper":
        pairs = answer.get("pairs") or []
        return f"{len(pairs)} pairs: " + ", ".join(f"{p['relation']}/{p['effect']}" for p in pairs)[:150]
    if kind == "counter":
        return f"{answer.get('finding')} ({len(answer.get('spans') or [])} spans)"
    return f"{answer.get('stated')}/{answer.get('relation', '-')}/{answer.get('effect', '-')}"
