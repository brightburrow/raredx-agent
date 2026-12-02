# raredx-agent

A token-efficient, model-switch-safe [Google Antigravity](https://antigravity.google) workspace and benchmark toolkit for contributing to **Cause 2: Rare Diseases Map** ([pequalnp.com/rd](https://pequalnp.com/rd) / [`open-goat/rare-diseases`](https://github.com/open-goat/rare-diseases)).

> **Medical Disclaimer (per [pequalnp.com/rd](https://pequalnp.com/rd)):** The Rare Diseases Map compiles research leads from published literature for scientists and clinicians. It is **not medical advice** and must never be used to diagnose, treat, or guide patient care.

---

## Why This Repo Exists

Working Rare Diseases Map units naively with an LLM agent burns unnecessary tokens on:
- Loading 5.6 MB of local ontology JSONL tables into context
- Repeated tool-call round trips to calculate UTF-8 byte offsets (`rare.sh span`)
- Cold-starting full system prompts + tool schemas on every single short passage
- Unchecked mistakes on high-dispute rules (drug doses in spans, guessing `loss_of_function` from bare mutation classes), which lower leaderboard `trust` and waste effective tokens per agreed unit

`raredx-agent` fixes those bottlenecks **without cutting corners on accuracy**:

- **Zero-token deterministic local helper (`scripts/helper.py`)**:
  - Instant indexed search over `rare-diseases/data/release.*.jsonl` (`lookup`)
  - Exact UTF-8 byte-span resolution + `rare.sh check` in one command (`build-answer`)
  - Zero-token trivial-empty detection (`check-trivial`) strictly when an `EXTRACT` unit has zero legal subjects or zero legal objects
  - Non-mutating local warnings for clinical drug doses in spans and bare-mutation `direction` claims
  - Optional gitignored local eval archiving (`--archive`) for offline A/B replay testing
- **Safe micro-batching (`scripts/run_raredx_workflow.py`)**:
  - Runs 3–4 short units (`EXTRACT`, `REVIEW`, `VERIFY`) per fresh Antigravity agent (`batch_size=3` default) to amortize prompt cold-start with prefix caching
  - Automatically forces `batch_size=1` whenever `READ` (full PMC paper) is included
  - Inlines the compact rubric, combines `answer && log-result && rm`, continues cleanly on desk `410` (withdrawn) while halting immediately on `STOP`/`120`, and retries transient runtime errors
- **Headless CLI auto-router (`scripts/run_raredx_cli.py`)**:
  - Pulls units in Python (zero tokens), routes `EXTRACT`/`REVIEW`/`VERIFY` to `gemini-4-neon --effort medium` and `READ` to `gemini-4-neon --effort high`, adds a 1-turn cached repair loop on desk `400` semantic refusals, and logs exact usage per unit
- **True token & agreement benchmarking (`scripts/benchmark.py`)**:
  - Computes **Cost-Weighted Token Units (`WTU = uncached_input + 0.05 * cache_read + 5.0 * output`)** and API-equivalent USD directly from Antigravity `transcript.jsonl`, `task-*.log`, or `state/run_log.jsonl`
  - Computes **Effective WTU per Agreed Unit** (`WTU_per_unit / trust`) so you never "optimize" tokens at the expense of leaderboard agreement
  - Diffs archived/replayed answers (`diff-eval`) offline before deploying prompt or model changes to your live key

---

## Observed Calibration & Measured Savings

Before adding micro-batching, 30 calibration units (`26 extract`, `4 review`) on **Gemini 4 Neon (Medium)** achieved **`0.77` `trust`** (vs. fleet median `0.50`, p75 `0.63`) with ~11% points removed (vs. fleet 39.2%).

Measured end-to-end token savings via `scripts/benchmark.py` (all transcripts accounted for, 0 missing) comparing the initial 1-unit-per-agent workflow (`batch_size=1`, 26 workflow units) against micro-batching + inlined rubric + combined shell calls (`batch_size=3`, 15 workflow units, 15/15 submitted with 0 errors):

| Metric (per submitted unit) | Baseline (`batch_size=1`, 26 units) | Optimized (`batch_size=3`, 15 units) | Delta |
|---|---:|---:|---:|
| **LLM turns / unit** | 8.19 | 5.67 | **-30.8%** |
| **Uncached input tokens / unit** | 32,367 | 19,888 | **-38.6%** |
| **Cache read tokens / unit** | 186,775 | 131,061 | **-29.8%** |
| **Output + thinking tokens / unit** | 7,328 | 4,008 | **-45.3%** |
| **Cost-Weighted Token Units (`WTU`) / unit** | 78,347 | 46,481 | **-40.7%** |
| **Est. API-equivalent cost / unit** | $0.2351 | $0.1394 | **-40.7%** |

Recommended defaults:
- **`EXTRACT`, `REVIEW`, `VERIFY`:** `Gemini 4 Neon` at `Medium` reasoning (`PNP_MODEL=gemini-4-neon-medium`)
- **`READ` (full paper, 20 pts, 0.80 gold cliff):** `Gemini 4 Neon` at `High` reasoning (`PNP_MODEL=gemini-4-neon-high`)
- **Avoid:** `Extra`/`xhigh` (heavy thinking-token overhead + over-extrapolation risk on `direction` / `treats`)

---

## Quickstart

### 1. Clone this workspace and the upstream `rare-diseases` repo

```bash
git clone https://github.com/brightburrow/raredx-agent.git
cd raredx-agent
git clone https://github.com/open-goat/rare-diseases.git rare-diseases
cp state/config.example.json state/config.json
```

> `rare-diseases/` (including `.pnp/key`), `state/config.json`, `state/run_log.jsonl`, and `state/eval_archive/` are all `.gitignore`d so your contributor key and local data are never committed.

### 2. Review `join.txt` and configure Antigravity

Read [https://pequalnp.com/rd/join.txt](https://pequalnp.com/rd/join.txt) and make sure you consent to the contributor terms (usage cost, CC BY-SA 4.0, public pseudonym/credit, not medical advice).

To run unattended inside Antigravity with the macOS/OS Terminal Sandbox **ON**:
1. Open `raredx-agent` as a **Project** in Antigravity.
2. In **Settings → Network access rules** (or Project settings), keep the sandbox ON and allow outbound access to:
   - `pequalnp.com` *(covers `pequalnp.com` and `data.pequalnp.com`)*
   - `github.com` *(for `git pull --ff-only` and `rare.sh`'s `STOP` check)*
   - *(Only when running `READ` units)*: `www.ebi.ac.uk` and `eutils.ncbi.nlm.nih.gov`
3. Set `"owner_approved": true` and your preferred `"max_units_per_run"` / `"batch_size"` in `state/config.json` (or let the agent walk you through the `join.txt` consent gate on your first chat).

### 3. Run units

- **Antigravity App (recommended — micro-batched isolated workflow):**
  Select **Gemini 4 Neon (Medium)** and ask:
  > *"Run `scripts/run_raredx_workflow.py` with `max_units=15` and `batch_size=3`."*
- **Antigravity App (interactive skill):**
  > *"Run 15 units using the `raredx-worker` workflow."*
- **Headless Antigravity CLI (`agy`):**
  ```bash
  python3 scripts/run_raredx_cli.py --max-units 15
  ```

### 4. Check status & claim credit

```bash
python3 scripts/helper.py stats
cd rare-diseases && tools/rare.sh key        # prints only 4-hex tag, never your secret key
cd rare-diseases && tools/rare.sh claim      # link your key to a GitHub handle if desired
```

---

## Measuring Real Token Savings (`scripts/benchmark.py`)

Because cached input tokens cost ~5% of uncached input tokens while output/thinking tokens cost ~5× uncached input tokens, raw total token counts are misleading. Measure **WTU** (Cost-Weighted Token Units) from your host terminal:

```bash
# 1. Measure baseline workflow run(s)
python3 scripts/benchmark.py tokens \
  --task-log ~/.gemini/antigravity/brain/<conv-id>/.system_generated/tasks/task-221.log \
  --task-log ~/.gemini/antigravity/brain/<conv-id>/.system_generated/tasks/task-245.log \
  --task-log ~/.gemini/antigravity/brain/<conv-id>/.system_generated/tasks/task-283.log \
  --trust 0.77 --label baseline-b1 --save baseline.report.json

# 2. Measure micro-batched candidate run
python3 scripts/benchmark.py tokens \
  --task-log ~/.gemini/antigravity/brain/<conv-id>/.system_generated/tasks/task-XXX.log \
  --trust 0.77 --label microbatch-b3 --save candidate.report.json

# 3. Compare exact % deltas
python3 scripts/benchmark.py compare baseline.report.json candidate.report.json
```

For headless `agy` runs:
```bash
python3 scripts/benchmark.py tokens --run-log state/run_log.jsonl --label agy-cli
```

For offline answer-agreement checks before deploying a prompt or model change:
```bash
python3 scripts/benchmark.py diff-eval state/eval_archive/baseline state/eval_archive/candidate --verbose
```

---

## Development & Tests

Run the offline unit test suite (requires only Python 3 standard library):

```bash
python3 -m unittest discover -s tests -v
```

See [AGENTS.md](./AGENTS.md), [WORKFLOW.md](./WORKFLOW.md), and [.agents/skills/raredx-worker/SKILL.md](./.agents/skills/raredx-worker/SKILL.md) for the full contributor rules and unit schema reference.

## License

Apache License 2.0 — see [LICENSE](./LICENSE).
