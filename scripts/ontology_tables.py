#!/usr/bin/env python3
"""Download and index official open-access ontology tables into gitignored state/tables/.

Provides fast, offline O(1) entity disambiguation for claim, recheck, paper, and counter prompts
(e.g., HGNC:8582 -> PAH — phenylalanine hydroxylase [protein-coding gene];
HP:0005667 -> Os odontoideum [phenotype] — Separation of the odontoid process from the body of the axis.).

Standard library only. Writes compact JSONL files compatible with helper.load_table():
  - state/tables/release.HGNC.jsonl   (HGNC official human gene symbols & full names)
  - state/tables/release.HP.jsonl     (Human Phenotype Ontology terms & definitions)
  - state/tables/release.MONDO.jsonl  (Mondo Disease Ontology terms & definitions)
  - state/tables/release.ORPHA.jsonl  (Orphanet rare disease IDs cross-referenced from Mondo)
  - state/tables/release.GO.jsonl     (Gene Ontology basic terms & definitions)
"""

import csv
import datetime
import io
import json
import os
import re
import tempfile
import urllib.request
from typing import Any, Callable, Iterable, Iterator, Optional, Sequence, Tuple

WORKSPACE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_TABLES_DIR = os.path.join(WORKSPACE, "state", "tables")

SOURCES = {
    "HGNC": {
        "url": "https://storage.googleapis.com/public-download-files/hgnc/tsv/tsv/hgnc_complete_set.txt",
        "outputs": ("HGNC",),
    },
    "HP": {
        "url": "https://github.com/obophenotype/human-phenotype-ontology/releases/latest/download/hp.obo",
        "outputs": ("HP",),
    },
    "MONDO": {
        "url": "https://github.com/monarch-initiative/mondo/releases/latest/download/mondo.obo",
        "outputs": ("MONDO", "ORPHA"),
    },
    "GO": {
        "url": "https://purl.obolibrary.org/obo/go/go-basic.obo",
        "outputs": ("GO",),
    },
}

DEFAULT_ORDER = ("HGNC", "HP", "MONDO", "GO")
USER_AGENT = "raredx-agent/ontology-sync (+https://github.com/brightburrow/raredx-agent)"

_OBO_QUOTED_RE = re.compile(r'^"((?:[^"\\]|\\.)*)"')
_ORPHA_XREF_RE = re.compile(r"^Orphanet:(\d+)\b", re.IGNORECASE)
_NS_KINDS = {
    "biological_process": "biological process",
    "molecular_function": "molecular function",
    "cellular_component": "cellular component",
    "human_phenotype": "phenotype",
}


def _unescape_obo(s: str) -> str:
    return (
        s.replace(r"\"", '"')
        .replace(r"\\", "\\")
        .replace(r"\n", " ")
        .replace(r"\t", " ")
        .strip()
    )


_ABBREV_ENDS = ("e.g.", "i.e.", "vs.", "etc.", "al.", "ca.", "cf.", "esp.", "approx.", "fig.", "no.")


def compact_definition(text: str, max_len: int = 160) -> str:
    """Keep the first concise sentence of an ontology definition (<= max_len chars)."""
    s = re.sub(r"\s+", " ", (text or "")).strip()
    if not s:
        return ""
    # Find the first sentence boundary outside parentheses and abbreviations like "e.g." / "i.e."
    depth = 0
    end_idx = None
    for i, ch in enumerate(s):
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif depth == 0 and ch in ".!?" and (i + 1 == len(s) or s[i + 1] == " "):
            prefix_low = s[: i + 1].lower()
            if ch == "." and any(prefix_low.endswith(a) for a in _ABBREV_ENDS):
                continue
            end_idx = i + 1
            break
    first = s[:end_idx].strip() if end_idx is not None else s
    if len(first) <= max_len:
        return first
    cut = first[: max_len - 1].rsplit(" ", 1)[0].rstrip(" ,;:")
    return (cut or first[: max_len - 1]) + "…"


def _split_pipes(val: str) -> list:
    if not val:
        return []
    out = []
    for part in val.strip().strip('"').split("|"):
        p = part.strip()
        if p and p not in out:
            out.append(p)
    return out


def parse_hgnc_tsv(stream: Iterable[str]) -> list[dict[str, Any]]:
    """Parse HGNC hgnc_complete_set.txt TSV into compact JSONL row dicts."""
    rows = []
    reader = csv.DictReader(stream, delimiter="\t")
    for rec in reader:
        cid = (rec.get("hgnc_id") or "").strip()
        symbol = (rec.get("symbol") or "").strip()
        if not cid or not symbol:
            continue
        status = (rec.get("status") or "").strip().lower()
        if status and status not in ("approved", ""):
            continue
        name = (rec.get("name") or "").strip()
        locus_group = (rec.get("locus_group") or "").strip()
        syns = []
        for s in _split_pipes(rec.get("alias_symbol") or "") + _split_pipes(rec.get("prev_symbol") or ""):
            if s.lower() != symbol.lower() and s not in syns:
                syns.append(s)
                if len(syns) >= 5:
                    break
        row = {"id": cid, "label": symbol, "synonyms": syns}
        if name and name.lower() != symbol.lower():
            row["name"] = name
        if locus_group:
            row["kind"] = locus_group
        rows.append(row)
    return rows


def iter_obo_terms(stream: Iterable[str]) -> Iterator[dict[str, Any]]:
    """Yield parsed [Term] stanzas from an OBO text stream (skips obsolete terms)."""
    in_term = False
    cur = None
    for raw in stream:
        ln = raw.rstrip("\r\n")
        if not ln:
            continue
        if ln.startswith("["):
            if in_term and cur and cur.get("id") and not cur.get("obsolete"):
                yield cur
            in_term = ln.strip() == "[Term]"
            cur = {"synonyms": [], "xrefs": []} if in_term else None
            continue
        if not in_term or cur is None or ":" not in ln:
            continue
        key, val = ln.split(":", 1)
        key = key.strip()
        val = val.strip()
        if key == "id":
            cur["id"] = val
        elif key == "name":
            cur["name"] = val
        elif key == "namespace":
            cur["namespace"] = val
        elif key == "is_obsolete" and val.lower() == "true":
            cur["obsolete"] = True
        elif key == "def":
            m = _OBO_QUOTED_RE.match(val)
            if m:
                cur["def"] = _unescape_obo(m.group(1))
        elif key == "synonym":
            m = _OBO_QUOTED_RE.match(val)
            if m and len(cur["synonyms"]) < 8:
                syn = _unescape_obo(m.group(1))
                if syn and syn not in cur["synonyms"]:
                    cur["synonyms"].append(syn)
        elif key == "xref":
            cur["xrefs"].append(val)
    if in_term and cur and cur.get("id") and not cur.get("obsolete"):
        yield cur


def parse_obo_table(stream: Iterable[str], prefix: str, default_kind: str = "", extract_orpha: bool = False) -> Tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse an OBO stream into rows for `prefix` (and optional ORPHA xref rows)."""
    rows = []
    orpha_best = {}  # orpha_id -> (priority, row)
    want = prefix.upper() + ":"
    for term in iter_obo_terms(stream):
        tid = term.get("id") or ""
        if not tid.upper().startswith(want):
            continue
        label = (term.get("name") or "").strip()
        if not label:
            continue
        syns = [s for s in term.get("synonyms") or [] if s.lower() != label.lower()][:5]
        defn = compact_definition(term.get("def") or "")
        ns = (term.get("namespace") or "").strip()
        kind = _NS_KINDS.get(ns, default_kind)
        row = {"id": tid, "label": label, "synonyms": syns}
        if kind:
            row["kind"] = kind
        if defn:
            row["definition"] = defn
        rows.append(row)
        if extract_orpha:
            for xref in term.get("xrefs") or []:
                m = _ORPHA_XREF_RE.match(xref)
                if not m:
                    continue
                oid = f"ORPHA:{m.group(1)}"
                prio = 2 if "equivalentTo" in xref else 1
                prev = orpha_best.get(oid)
                if prev is None or prio > prev[0]:
                    orow = {"id": oid, "label": label, "synonyms": syns, "kind": "disease"}
                    if defn:
                        orow["definition"] = defn
                    orpha_best[oid] = (prio, orow)
    if extract_orpha:
        orpha_rows = [v[1] for _, v in sorted(orpha_best.items())]
        return rows, orpha_rows
    return rows


def _write_jsonl_atomic(path: str, rows: list) -> None:
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tbl-", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _download_text(url: str, timeout_s: int = 120) -> io.StringIO:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        data = resp.read()
    return io.StringIO(data.decode("utf-8", "replace"))


def sync_tables(
    tables_dir: str = "",
    only: Optional[Sequence[str]] = None,
    force: bool = False,
    timeout_s: int = 120,
    log: Callable[[str], Any] = print,
    downloader: Optional[Callable[[str], str]] = None,
) -> dict[str, Any]:
    """Download and build local ontology JSONL tables under `tables_dir` (default: state/tables/)."""
    target = tables_dir or DEFAULT_TABLES_DIR
    os.makedirs(target, exist_ok=True)
    fetch = downloader or (lambda url: _download_text(url, timeout_s=timeout_s))

    selected = list(DEFAULT_ORDER)
    if only:
        req = [x.strip().upper() for x in only if x.strip()]
        selected = []
        for name in req:
            key = "MONDO" if name == "ORPHA" else name
            if key not in SOURCES:
                raise ValueError(f"Unknown ontology source {name!r}; choose from {', '.join(DEFAULT_ORDER)} (or ORPHA)")
            if key not in selected:
                selected.append(key)

    manifest_path = os.path.join(target, "manifest.json")
    manifest = {}
    if os.path.isfile(manifest_path):
        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    manifest = loaded
        except (OSError, ValueError):
            manifest = {}

    summary = {}
    for key in selected:
        spec = SOURCES[key]
        out_paths = [os.path.join(target, f"release.{p}.jsonl") for p in spec["outputs"]]
        if not force and all(os.path.isfile(p) and os.path.getsize(p) > 0 for p in out_paths):
            log(f"Skipping {key} (already present in {target}; pass --force to refresh)")
            for p in spec["outputs"]:
                summary[p] = "skipped"
            continue

        log(f"Fetching {key} from {spec['url']} ...")
        stream = fetch(spec["url"])
        now = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
        if key == "HGNC":
            rows = parse_hgnc_tsv(stream)
            _write_jsonl_atomic(out_paths[0], rows)
            summary["HGNC"] = len(rows)
            manifest["HGNC"] = {"url": spec["url"], "count": len(rows), "synced_at": now}
            log(f"  wrote {len(rows):,} HGNC entries -> {out_paths[0]}")
        elif key == "HP":
            rows = parse_obo_table(stream, "HP", default_kind="phenotype")
            _write_jsonl_atomic(out_paths[0], rows)
            summary["HP"] = len(rows)
            manifest["HP"] = {"url": spec["url"], "count": len(rows), "synced_at": now}
            log(f"  wrote {len(rows):,} HP entries -> {out_paths[0]}")
        elif key == "MONDO":
            m_rows, o_rows = parse_obo_table(stream, "MONDO", default_kind="disease", extract_orpha=True)
            _write_jsonl_atomic(out_paths[0], m_rows)
            _write_jsonl_atomic(out_paths[1], o_rows)
            summary["MONDO"] = len(m_rows)
            summary["ORPHA"] = len(o_rows)
            manifest["MONDO"] = {"url": spec["url"], "count": len(m_rows), "synced_at": now}
            manifest["ORPHA"] = {"url": spec["url"], "count": len(o_rows), "synced_at": now}
            log(f"  wrote {len(m_rows):,} MONDO + {len(o_rows):,} ORPHA entries -> {target}")
        elif key == "GO":
            rows = parse_obo_table(stream, "GO", default_kind="gene ontology")
            _write_jsonl_atomic(out_paths[0], rows)
            summary["GO"] = len(rows)
            manifest["GO"] = {"url": spec["url"], "count": len(rows), "synced_at": now}
            log(f"  wrote {len(rows):,} GO entries -> {out_paths[0]}")

    fd, tmp = tempfile.mkstemp(prefix=".manifest-", suffix=".tmp", dir=target)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2)
        os.replace(tmp, manifest_path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return summary
