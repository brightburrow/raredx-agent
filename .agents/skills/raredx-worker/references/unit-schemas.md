# Rare Diseases Map — Unit Schemas & Strict-Grounding Rules

**Golden Rule:** Record **only** what the passage/sentences/paper literally state. **Never** use outside biomedical knowledge. Never infer, never extrapolate, never include drug doses, and never give medical advice.

---

## 1. `EXTRACT` (Short Passage, Pre-Linked Mentions)

**High-dispute traps (40% fleet dispute rate — read carefully):**
- **Only listed IDs:** Every `subject` and `object` MUST appear in the unit's `MENTIONS` block (prefer the first listed ID) under a matching kind, AND that mention's byte range must fall **inside** at least one of the claim's `spans`.
- **No doses in spans:** Choose spans containing **no dose** (e.g., `50 mg/day`, `10 mg/kg`). If the only supporting words include a dose, **omit the claim completely**.
- **`treats` requires a measured outcome:** Use `treats` ONLY for an actually measured treatment outcome in the named organism — NEVER for a hypothesis, suggestion, review speculation, or study plan.
- **Background statements:** Inherit the organism and study design of the **paper's own study** (per `schemas/unit.extract.json`).
- **One claim per organism:** Same relation in human and mouse = two separate claims.
- **`direction` on EVERY gene/protein `causes` claim (subject in `HGNC`, `UNIPROT`, `ENSEMBL`) — and ONLY on those claims:**
  - `loss_of_function` + `"quote"`: passage explicitly says the disease comes from too little of *this gene's own* activity (lost, deficient, absent, inactivated, reduced, impaired, disrupted, defective).
  - `gain_of_function` + `"quote"`: passage explicitly says too much of *this gene's own* activity (activating mutation, constitutively active, overactive, overexpressed, amplified, gain of function).
  - `unclear` (NO quote/span): **the right answer for most passages!** Mandatory whenever the passage only says `"caused by mutations/variants in X"`, names only a mutation class (`missense`, `nonsense`, `frameshift`, `splice-site`, `truncating`, `deletion`) without stating effect on gene function, describes an effect on *another* gene/pathway/tissue, or requires prior knowledge (e.g., knowing CFTR is LOF when the passage doesn't say so).
- **Empty answer:** `{"claims": []}` is a complete, valid answer when the passage makes no supported claim. Max 12 claims.

**Enums:**
- `relation`: `inhibits | activates | binds | modulates | treats | associated_with | causes`
- `effect`: `"positive" | "negative" | "null" | "unclear"` (`"null"` is the string `"null"`, never JSON `null`)
- `organism`: `human | mouse | rat | zebrafish | fly | worm | yeast | cell_line | in_silico | other`
- `study`: `rct | cohort | case_control | case_series | case_report | animal | in_vitro | in_silico | review | other`
- Optional fields (omit when not explicitly stated): `n_subjects` (integer), `study_id` (NCT + 8 digits or cohort name, max 60 chars), `potency` (`{"value": <num>, "unit": "uM|nM|mM|M|pM"}` — IC50/EC50/Kd only, never convert units, never a dose). Never include `note` (free text is refused).

**Draft JSON format for `scripts/helper.py build-answer`:**
```json
{
  "claims": [
    {
      "subject": "UNIPROT:P11532",
      "relation": "causes",
      "object": "MONDO:0010679",
      "effect": "positive",
      "organism": "human",
      "study": "review",
      "direction": {
        "value": "loss_of_function",
        "quote": "caused by dystrophin deficiency"
      },
      "quotes": [
        "Duchenne muscular dystrophy (DMD) is a fatal X-linked recessive disorder caused by dystrophin deficiency"
      ]
    }
  ]
}
```
*(For `direction.value == "unclear"`, write `"direction": {"value": "unclear"}` with no `"quote"`.)*

---

## 2. `REVIEW` & Direction Questions

- Judge strictly by the passage alone — **never** pick whichever result looks longer or more complete.
- Every slot has form `claims[<subject>|<object>].<field>` where `<field>` is one of `present | relation | effect | organism | study | n_subjects | study_id | potency | direction`.
- `choice`: `"a"` | `"b"` | `"none"`.
  - On **Direction Questions** (passage is only a single agreed quote): `"a"` = loss of function, `"b"` = gain of function, `"none"` = unclear/neither (often the right answer!).
  - When `choice` is `"a"` or `"b"`, supply 1–4 `"quotes"` (1 quote for Direction Questions). When `choice` is `"none"`, omit `"quotes"`/`"spans"`.

**Draft JSON format for `scripts/helper.py build-answer`:**
```json
{
  "verdicts": [
    {
      "slot": "claims[CHEMBL:CHEMBL941|HGNC:6342].effect",
      "choice": "a",
      "quotes": ["Imatinib inhibited KIT"]
    },
    {
      "slot": "claims[UNIPROT:P13569|MONDO:0009061].direction",
      "choice": "none"
    }
  ]
}
```

---

## 3. `VERIFY` (Frozen Sentences, Hidden Gold Tests — 0.80 Cliff!)

- Answer **only** from the frozen `[sid] sentence` lines.
- If the sentences do not explicitly state the queried relation, return `{"relation": "not_stated"}` (no `evidence`, no `quotes` — paid identically to any other answer!).
- **Step-specific relations (`rare.sh@5`):**
  - `step == "treats"`: `improves | worsens | mixed | no_effect | not_stated` (measured outcome only; plans/hypotheses = `not_stated`).
  - `step == "cause"` (gene → disease): `increases_activity | increases_amount | decreases | mixed | no_effect | not_stated` (`binds_no_direction` is forbidden for `cause`; LOF = `decreases`, GOF = `increases_activity`).
  - `step == "action"` (drug → target) or `"regulates"` (gene → gene): `increases_activity | increases_amount | decreases | binds_no_direction | mixed | no_effect | not_stated`.
- `evidence`: `human_patients | human_cells | animal | computational | review_restating`.
- `quotes`: 1–3 verbatim substrings (8–400 chars), each from inside a **single** `[sid]` sentence (never across two sentences).
- `population` (optional, max 120 chars).

**Draft JSON format for `scripts/helper.py build-answer`:**
```json
{
  "relation": "decreases",
  "evidence": "human_patients",
  "quotes": [
    {"sid": "ab12:s1", "quote": "Loss-of-function variants in GENE1"}
  ],
  "population": "germline carriers"
}
```
*(You may omit `"sid"` in a draft quote string and `helper.py` will auto-match its unique `[sid]` line, or pass `{"sid": "...", "quote": "..."}` explicitly.)*

---

## 4. `READ` (Full PMC Paper, Hidden Gold Tests — 0.80 Cliff!)

- Fetch with `python3 scripts/helper.py paper <unit>`, read the entire `.paper.txt` (abstract + body + figures), and extract ALL stated claims (up to 30; `{"claims": []}` if none) whether or not they answer the unit's `QUESTIONS`.
- Ground EVERY `subject` and `object` ID via `python3 scripts/helper.py lookup ...` so it exists in `rare-diseases/data/release.<PREFIX>.jsonl`:
  - `drug_target`: `DRUG (CHEMBL|UNII)` → `TARGET (UNIPROT)` | `effect`: `increases_activity | increases_amount | decreases | binds_no_direction | mixed | no_effect`
  - `target_target`: `TARGET (UNIPROT)` → `TARGET (UNIPROT)` *(must differ)* | `effect`: same molecular list
  - `gene_disease`: `TARGET (UNIPROT)` → `DISEASE (MONDO|ORPHA)` | `effect`: `decreases | increases_activity | increases_amount | mixed | linked`
  - `drug_disease`: `DRUG (CHEMBL|UNII)` → `DISEASE (MONDO|ORPHA)` | `effect`: `improves | worsens | no_effect | mixed`
- `evidence`: `human_patients | human_cells | animal | computational | review_restating`
- `section`: `abstract | introduction | methods | results | discussion | conclusion | figure_or_table | other`
- `quotes`: 1–3 verbatim strings, **20 to 400 characters** each, single line (no tabs/newlines), no duplicates in a claim, no two claims with identical `(type, subject, object, effect)`.
- **Agreement rule:** 3 blind readers; a claim counts when 2/3 match `(type, subject, object, effect direction)` with ≥30 overlapping quote characters — prefer clear, self-contained evidence sentences (40–250 chars) with no doses.

---

## 5. `LINK` (Single Mention → Ontology ID)

- Allowed prefixes by `EXPECT`:
  - `disease`: `MONDO`, `ORPHA`
  - `drug`: `CHEMBL`, `UNII`, `RXCUI`
  - `target`: `UNIPROT`
  - `phenotype`: `HP`
  - `pathway`: not supported yet → `python3 scripts/helper.py release <unit> other --model <pnp_model>`
- Answer: `{"id": "<PREFIX>:<local>"}`. Must be a current (not obsolete) row of `rare-diseases/data/release.<PREFIX>.jsonl`, and the mention must BE that row's `label` or one of its `synonyms` (case, spacing and punctuation aside): the verifier accepts nothing looser, so a near match, a broader term or a guess from context is refused. `python3 scripts/helper.py link-candidates <unit>` lists the ids that qualify; `build-answer` refuses any other. If none fits, release with `other`.
