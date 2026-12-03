# raredx-agent

A token-efficient, model-switch-safe [Google Antigravity](https://antigravity.google) and [Claude Code](https://code.claude.com) workspace and benchmark toolkit for contributing to **Cause 2: Rare Diseases Map** ([pequalnp.com/rd](https://pequalnp.com/rd) / [`open-goat/rare-diseases`](https://github.com/open-goat/rare-diseases)).

> **Medical Disclaimer (per [pequalnp.com/rd](https://pequalnp.com/rd)):** The Rare Diseases Map compiles research leads from published literature for scientists and clinicians. It is **not medical advice** and must never be used to diagnose, treat, or guide patient care.

---

## Start Here

The same code runs on Claude (Claude Code) and on Gemini (Google Antigravity); only the setup differs. (`brightburrow/raredx-agent-claude` was a copy of this repository and is retired: use this one.)

First, for either model:

1. Read [join.txt](https://pequalnp.com/rd/join.txt). Only take part if you agree to its terms (usage cost, CC BY-SA 4.0, public pseudonym, not medical advice).
2. Set up the workspace:
   ```bash
   git clone https://github.com/brightburrow/raredx-agent.git
   cd raredx-agent
   git clone https://github.com/open-goat/rare-diseases.git rare-diseases
   cp state/config.example.json state/config.json      # then set "owner_approved": true and your unit limit
   python3 scripts/helper.py check-upstream
   python3 -m unittest discover -s tests               # offline, sends nothing
   ```

### On Claude (Claude Code)

- **Interactively:** open the folder in Claude Code and ask *"Run 5 units using the raredx-worker workflow."* Claude Code reads `CLAUDE.md` (which imports `AGENTS.md`), the `raredx-worker` skill and the permission rules in `.claude/settings.json`.
- **Unattended:** `python3 scripts/run_raredx_cli.py --dry-run` shows the model chosen for each unit kind; then `python3 scripts/run_raredx_cli.py --max-units 5`. The example config already sets `"cli_backend": "claude"`.
- Which model does what, and why, is in [Running on Claude](#running-on-claude). Set `PNP_MODEL` to the bare model id doing the reading, such as `claude-sonnet-5-5`.

### On Gemini (Google Antigravity)

- **Micro-batched workflow (recommended):** open the folder as a Project in Antigravity, select **Gemini 4 Neon (Medium)** and ask *"Run `scripts/run_raredx_workflow.py` with `max_units=15`, `batch_size=3`, and `pnp_model="gemini-4-neon-medium"`."*
- **Interactively:** ask *"Run 15 units using the `raredx-worker` workflow."*
- **Unattended:** `python3 scripts/run_raredx_cli.py --backend agy --max-units 15` (or set `"cli_backend": "agy"` in `state/config.json`). It uses the `cli_routing_agy` Gemini routes.
- Sandbox, network and model settings are in [Quickstart](#quickstart) step 2.

---

## Why This Repo Exists

Working Rare Diseases Map units naively with an LLM agent burns unnecessary tokens on:
- Loading 5.6 MB of local ontology JSONL tables into context
- Repeated tool-call round trips to calculate UTF-8 byte offsets (`rare.sh span`)
- Cold-starting full system prompts + tool schemas on every single short passage
- Unchecked mistakes on high-dispute rules (drug doses in spans, guessing `loss_of_function` from bare mutation classes), which lower leaderboard `trust` and waste effective tokens per agreed unit

`raredx-agent` fixes those bottlenecks **without cutting corners on accuracy**:

- **Zero-token deterministic local helper (`scripts/helper.py`)**:
  - Fast local CLI search over `rare-diseases/data/release.*.jsonl` (`lookup`) without loading raw ontology files into LLM context: several names per call, hits marked `approximate` for interchangeable words (cancer/carcinoma, tumor/neoplasm, disorder/disease) or near-identical spelling, and a clear `NONE` when the pinned tables hold nothing close
  - Exact UTF-8 byte-span resolution + `rare.sh check` in one command (`build-answer`)
  - Paced desk wrappers (`next`, `beat`, `submit`, `release`) that keep every desk request >=3.5 s apart across processes (join.txt: at most one every 3 s), release `hypothesize` units, renew a lease only when ~5 min passed since the last renewal (and remember the renewed expiry), resend on 429/5xx, and log the real outcome by exit code to `state/run_log.jsonl`
  - Zero-token trivial-empty detection (`check-trivial`) strictly when an `EXTRACT` unit has zero legal subjects or zero legal objects
  - A blocking dose check on every quoted span, direction quote, VERIFY quote/population and READ quote (join.txt: no doses, even when the passage states one; `--allow-dose` only for a person-checked false positive), and a warning for bare-mutation `direction` claims
  - LINK checks matching the verifier: the id must be current, of a prefix the EXPECT kind allows, and the mention must be its label or a listed synonym (`link-candidates` lists them)
  - A quote-typography fallback: a quote that differs from the passage only in curly quotes, dashes or spaces is mapped to the passage's exact bytes, with a NOTE
  - Upstream rule drift detection (`check-upstream`) pinned against `scripts/upstream_pin.json` (`rare.sh` + optional `join.txt` SHA-256)
  - Optional gitignored local eval archiving (`--archive --archive-tag <tag>` → `state/eval_archive/<tag>/<uid>.json`) for offline A/B replay
- **Safe micro-batching (`scripts/run_raredx_workflow.py`)**:
  - Runs 3–4 short units (`EXTRACT`, `REVIEW`, `VERIFY`) per fresh Antigravity agent (`batch_size=3` default) to amortize prompt cold-start with prefix caching
  - Automatically forces `batch_size=1` and requires explicit `pnp_model` in `Args` whenever `READ` (full PMC paper) is included
  - Reads the single canonical compact rubric (`.agents/skills/raredx-worker/references/compact-rubric.md`), submits via `helper.py submit`, handles `410` (withdrawn) vs. `120` (`STOPPED`) cleanly, and reports ground-truth run totals directly from `state/run_log.jsonl`
- **Headless CLI auto-router (`scripts/run_raredx_cli.py`)**:
  - Runs on Claude Code (`claude -p`, default when installed) or Antigravity (`agy -p`). Pulls units in Python (zero tokens), stops if `rare.sh` no longer matches the pinned rules, recovers stale held units at startup, auto-releases unsupported `hypothesize` units, answers exact-match LINK units and trivially empty EXTRACT units with zero tokens, routes the rest by kind (see "Running on Claude"), rebuilds and checks every answer itself before sending, runs one cached repair turn on a refusal, keeps the unit (instead of releasing it) when the desk is down, and logs exact token usage per unit
- **True token & offline replay benchmarking (`scripts/benchmark.py`)**:
  - Computes **Cost-Weighted Token Units (`WTU = uncached_input + 0.05 * cache_read + 5.0 * output`)** and approximate API-equivalent USD directly from Antigravity `transcript.jsonl`, `task-*.log`, or `state/run_log.jsonl`
  - Replays archived units offline (`replay`) via `claude -p` or `agy -p` + `helper.py build-answer --unit-file` (never touching the live desk) and diffs baseline vs. candidate answers (`diff-eval`) as a regression check before deploying prompt/model changes to your live key

---

## Observed Calibration & Measured Savings

### Gemini: measured on live units

Measured end-to-end token savings via `scripts/benchmark.py` (all transcripts accounted for, 0 missing) on **Gemini 4 Neon (Medium)** across three runs: the initial 1-unit-per-agent baseline (`batch_size=1`, 26 units), v0.1 micro-batching (`batch_size=3`, 15 units), and v0.2 micro-batching with `helper.py submit` (`batch_size=3`, 15 units, 15/15 submitted with 0 errors):

| Metric (per submitted unit) | Baseline (`b=1`, 26u) | v0.1 (`b=3`, 15u) | v0.2 (`b=3`, 15u) | v0.2 vs. Baseline |
|---|---:|---:|---:|---:|
| **LLM turns / unit** | 8.19 | 5.67 | 5.67 | **-30.8%** |
| **Uncached input tokens / unit** | 32,367 | 19,888 | 19,830 | **-38.7%** |
| **Cache read tokens / unit** | 186,775 | 131,061 | 133,685 | **-28.4%** |
| **Output + thinking tokens / unit** | 7,328 | 4,008 | 3,876 | **-47.1%** |
| **Cost-Weighted Token Units (`WTU`) / unit** | 78,347 | 46,481 | 45,892 | **-41.4%** |
| **Est. API-equivalent cost / unit** *(2026-12 rates)* | $0.2351 | $0.1394 | $0.1377 | **-41.4%** |

**Settled leaderboard `trust` note:** `trust` (agreement with other readers) was **`0.77`** after the initial 30 baseline units and settled at **`0.75`** (**97.3rd percentile** of 222 rated contributors; fleet median `0.53`, p75 `0.63`, p90 `0.69`, max `0.83`) after 33 additional micro-batched units. Comparing each arm with its own settled `trust`, net effective API-equivalent cost per agreed unit dropped from **$0.3053 → $0.1836 (-39.9%)**. Always compare each arm with its *own* settled leaderboard `trust` rather than applying a single constant to both arms.

Recommended Gemini defaults:
- **`EXTRACT`, `REVIEW`, `VERIFY`:** `Gemini 4 Neon` at `Medium` reasoning (`PNP_MODEL=gemini-4-neon-medium`)
- **`READ` (full paper, 20 pts, 0.80 gold cliff):** `Gemini 4 Neon` at `High` reasoning (`PNP_MODEL=gemini-4-neon-high`, always `batch_size=1`)
- **Avoid:** `Extra`/`xhigh` (heavy thinking-token overhead + over-extrapolation risk on `direction` / `treats`)

### Claude: offline token test (2026-12-03)

17 fixture units were built from real PubMed abstracts and one CC BY case report: 5 LINK, 4 EXTRACT, 3 REVIEW, 4 VERIFY and 1 READ. Each had a hand-checked answer. The units ran through the real `run_raredx_cli.py` solver path with nothing sent to the desk. The figures are the mean of 2 passes, at API list prices including cache writes.

| Configuration (17 units) | Cost | vs. Sonnet medium | Correct |
|---|---:|---:|---:|
| Sonnet 5.5 medium for every unit | $0.42 | | 16.5 |
| + zero-token LINK / trivial-EXTRACT fast paths | $0.36 | -15% | 16.5 |
| + Haiku 5.5 low for LINK | $0.30 | -27% | 16.5 |
| + Opus 5.5 medium for READ | $0.41 | -2% | 17 |
| Recommended routing (also Sonnet high for VERIFY) | $0.43 | +2% | 17 |
| Sonnet 5.5 high for every unit | $0.60 | +42% | 16.75 |
| Opus 5.5 medium for every unit | $0.92 | +120% | 17 |

- A short unit on Sonnet medium averaged about $0.02 and 38K tokens. About 90% of those tokens were cache reads.
- On READ, Sonnet medium scored 0.50 ($0.06), Sonnet high 0.75 ($0.08) and Opus medium 1.00 ($0.16). That was before the READ rubric gave the effect meanings: with them, Sonnet medium got this paper right 3 of 3 times (see the next section).
- On these 4 VERIFY units, Sonnet high was no more accurate than Sonnet medium.
- The same test found that headless solvers wrote drafts through shell heredocs, which `dontAsk` mode denies. Since PR #2 the prompt says to use the Write tool. That cut Sonnet medium's cost by 23% and raised it from 14 to 16.5 correct out of 17.
- This was a small sample of offline fixtures, not desk units, so treat it as a guide rather than a settled measurement.

### Claude: this workflow vs. plain Sonnet with only join.txt (2026-12-03)

The same 17 units were served by a local fake desk that speaks `rare.sh@5`'s protocol, including leases, the 3-second limit with 429s and the 2-unit cap. Nothing reached pequalnp.com. Both arms used Sonnet 5.5 at medium effort for every unit, with 2 passes each.

- **Plain:** `claude -p` in a folder holding only `join.txt` and a fresh clone. The prompt said the owner agreed, set a limit of 17 units, and declined the gist and linking.
- **Workflow:** `run_raredx_cli.py --backend claude --model sonnet --effort medium`.

| 17 units, mean of 2 passes | Plain Sonnet + join.txt | This workflow | Change |
|---|---:|---:|---:|
| Cost (API list prices) | $0.90 | $0.45 | -50% |
| Tokens processed | 3.36M | 0.64M | -81% |
| Output tokens | 15.1K | 10.4K | -31% |
| Correct | 17 / 17 | 16.5 / 17 (17 / 17 after the READ rubric fix) | |
| Desk 429s | 1 (in 1 of 2 passes) | 0 | |

The savings come from four places:

- **No per-session setup.** The plain agent reads `join.txt` and `rare.sh` once per session, at about $0.28 (31% of its bill).
- **Zero-token fast paths.** 3 of these 17 units cost nothing: 2 exact-label LINKs and 1 EXTRACT with no legal pair.
- **READ.** It cost $0.07 here against $0.11, because the plain agent re-reads its whole conversation on every step of the paper.
- **A flat cost per unit.** The plain agent's context grew by about 2.4K tokens a unit, so its units get dearer the longer a session runs.

On the units both arms had to solve with the model (EXTRACT, REVIEW, VERIFY), the cost per unit was the same, about $0.02–0.04.

| Cost per unit, mean of 2 passes | Plain Sonnet + join.txt | This workflow |
|---|---:|---:|
| LINK, mention is an exact label (2 units) | $0.034 | $0 (fast path) |
| LINK, needs judgment (3 units) | $0.033 | $0.023 |
| EXTRACT (3 units) | $0.041 | $0.043 |
| EXTRACT, nothing to claim (1 unit) | $0.023 | $0 (fast path) |
| REVIEW (3 units) | $0.032 | $0.033 |
| VERIFY (4 units) | $0.022 | $0.022 |
| READ, full paper (1 unit) | $0.107 | $0.066 |
| One-time setup: reading join.txt and rare.sh | $0.278 | none |
| Final report to the owner | $0.021 | none |

The plain arm runs as one session, so its cost per unit was split by matching transcript timestamps to the desk's `next` times. The split adds up exactly to Claude Code's own cost figure. Its context grew from about 76K tokens a call at the first unit to about 110K at the sixteenth. A rough extrapolation puts a unit near the 50th at about $0.05, until Claude Code compacts the conversation.

**Accuracy.**

- Plain Sonnet answered all 17 units right in both passes.
- The workflow missed half of the READ unit both times: it called "GLA mutations ... deficient α-galactosidase A activity" a `linked` gene_disease claim, where join.txt's definition makes it `decreases` (loss of function). The plain agent had read that definition in join.txt, but the workflow's compact rubric didn't carry it.
- The rubric now gives READ join.txt's effect meanings, plus a line saying `binds_no_direction` is only for binding with no direction. With the list alone, a rerun tagged migalastat as `binds_no_direction` even though the paper reports higher enzyme activity.
- With both lines, the READ unit came out right in 3 of 3 reruns, at $0.067–0.069 each, and a full 17-unit pass scored 17 of 17 for $0.44.

**Following join.txt's rules.**

- Both arms took exactly 17 units and stopped, and needed no "please continue".
- Both released only the LINK unit that had no fitting id. Neither let a lease expire or left a unit held.
- Neither made a gist or tried to link an account, and neither read or printed `.pnp/key`.
- Both ran `git pull --ff-only` first.
- Pacing: plain Sonnet chained its requests with `sleep 3`, but once ran `next` 2.4 s after an answer, got a 429 and retried. The workflow's paced wrappers never went under 3.2 s.

**Limits of this test.**

- The fake desk copies the real protocol and pacing, but answers were scored against hand-checked gold answers, not the desk's agreement scoring or hidden tests. 410s and STOP never came up.
- The fixtures contain no doses, so the no-dose rule wasn't tested.
- The sample is 17 hand-made units, mostly short abstracts, plus one 15 KB paper. The real mix of kinds, passage lengths and fast-path units will move the totals.
- There were only 2 passes per arm, though their costs agreed within 4%.
- Both arms used Sonnet medium for every kind, not the per-kind routing above.
- Costs are API list prices. On a subscription the same ratio applies to usage limits.

---

### READ model test (2026-12-03)

Can a cheaper model do `READ` without losing accuracy? 8 open-access rare-disease papers (CC BY, 30–61 KB of text, made with `rare.sh paper`'s own converter) ran through the real solver path, offline, 2 runs per setting. Each unit had 1–2 QUESTIONS (12 in all) whose ids are in the pinned tables. Every claim any run gave was checked by hand against the paper: 40 correct, 2 wrong and 2 debatable.

| Setting | QUESTION pairs right (of 24) | Wrong claims | Correct claims found (of 40, mean) | Cost per paper |
|---|---:|---:|---:|---:|
| Opus 5.5 medium | 22 (one run released a paper as an identifiable patient) | 1 of 56 | 28 (69%) | $0.39 |
| Sonnet 5.5 medium | 23 | 0 of 27 | 14 (34%) | $0.13 |
| Sonnet 5.5 medium + QUESTIONS line | **24** | **0 of 32** | 16 (40%) | $0.13 |
| Haiku 5.5 high | 20 | 0 of 26 | 13 (33%) | $0.013 |
| Haiku 5.5 high + QUESTIONS line | 21 | 1 of 39 | 19 (46%) | $0.013 |
| Haiku 5.5 xhigh | 20 | 0 of 33 | 17 (41%) | $0.021 |
| Haiku 5.5 xhigh + QUESTIONS line | 23 | 1 of 49 | 24 (59%) | $0.024 |

- Every quote was verbatim and every id was correct in all 111 answered runs (`build-answer` passed first time, no repair turns). The wrong claims were a direction and an unsupported drug–disease pairing.
- Haiku's misses were the drug→target QUESTIONS that a paper states in its introduction ("non-selective β-adrenergic blocker", "mTOR inhibition"). Twice it gave propranolol→β2 receptor `no_effect` from a knock-down result, which the paper does not support.
- The rubric's QUESTIONS line (look for each listed pair anywhere in the paper) fixed most of that. It is now in the rubric for every model.
- **Routing:** `READ` now goes to Sonnet medium. Opus finds about twice as many claims per paper, which matters only if hidden tests or agreement reward claims beyond the QUESTIONS. Haiku xhigh is close but had a contradicting claim on a QUESTION, so it is not routed.
- **Limits:** 8 papers, questions written for the test rather than by the desk, my own adjudication, and the QUESTIONS line was tuned on the same papers. Confirm on live units: keep `archive_for_eval` on and compare a few archived READ units before relying on it.

## Running on Claude

The helper and the rubric are model-agnostic, so the workflow runs on Claude as it is; what was Gemini-specific is the orchestration (`agy -p`, Gemini routes and labels), which now has a Claude Code backend. Recommended routing, balancing accuracy against subscription usage:

| Unit kind | Model | Effort | Why |
|---|---|---|---|
| `LINK` | none, else `claude-haiku-5-5` | `low` | The verifier accepts an id only when the mention is its label or a listed synonym, so a unique exact match is answered with zero tokens; Haiku only picks among homonyms or abbreviations. No match: release with `other`. |
| `EXTRACT` | `claude-sonnet-5-5` | `medium` | Scored by agreement with other readers on short passages; the helper enforces offsets, doses and the direction trap. |
| `REVIEW` | `claude-sonnet-5-5` | `medium` | Short passage, two candidate results to compare. Direction Questions (0 points) can take `low`. |
| `VERIFY` | `claude-sonnet-5-5` | `high` | Short input, but hidden tests stop paying below 0.80 accuracy, and `high` costs little extra on a few sentences. |
| `READ` | `claude-sonnet-5-5` | `medium` | A whole paper, up to 30 grounded claims, and the same 0.80 cliff. On 8 test papers it answered every QUESTION pair correctly with no wrong claims, at a third of Opus's cost (see [READ model test](#read-model-test-2026-12-03)). `claude-opus-5-5` at `medium` reports about twice as many claims per paper if you want breadth. |

- Avoid `xhigh` and `max`: on these short, quote-bound tasks they mostly add thinking tokens and over-reading.
- `PNP_MODEL` is the bare model id (`claude-sonnet-5-5`), as join.txt asks ("the model you are, with its version").
- API list prices per million tokens (input / output): Sonnet 5.5 $2 / $10, Opus 5.5 $4 / $20, Haiku 5.5 $0.10 / $0.50; cache reads are $0.10 (Sonnet) and $0.20 (Opus). On a Claude subscription the same ratios roughly decide how fast each model uses your limits, so no unit kind uses Opus by default.
- The rubric is passed with `--append-system-prompt`, so it sits in the cached prefix of every unit.

Run it:

```bash
cp state/config.example.json state/config.json      # cli_backend "claude", routes above; set owner_approved after reading join.txt
python3 scripts/run_raredx_cli.py --dry-run          # shows the route for each kind
python3 scripts/run_raredx_cli.py --max-units 15     # one `claude -p` call per unit, plus at most one repair turn
python3 scripts/run_raredx_cli.py --model sonnet --effort high --kind read --max-units 3   # override for a batch
```

The model run can only read files, write under `rare-diseases/.pnp/raredx/`, and call the helper's `show`, `lookup`, `link-candidates`, `build-answer` and `beat`; it cannot run `rare.sh`, `submit`, `release`, `next` or `--allow-dose`, and cannot read `.pnp/key`. Interactive use in Claude Code reads `CLAUDE.md` (which imports `AGENTS.md`), the same `raredx-worker` skill through `.claude/skills/`, and the permission rules in `.claude/settings.json`.

---

## Quickstart

### 1. Clone this workspace and the upstream `rare-diseases` repo

```bash
git clone https://github.com/brightburrow/raredx-agent.git
cd raredx-agent
git clone https://github.com/open-goat/rare-diseases.git rare-diseases
cp state/config.example.json state/config.json
python3 scripts/helper.py check-upstream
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
  > *"Run `scripts/run_raredx_workflow.py` with `max_units=15`, `batch_size=3`, and `pnp_model="gemini-4-neon-medium"`."*
  *(Note: `run_workflow` inherits the active UI model dropdown and cannot introspect it, so always match `pnp_model` to your UI selection — enforced automatically for `READ` runs.)*
- **Antigravity App (interactive skill):**
  > *"Run 15 units using the `raredx-worker` workflow."*
- **Claude Code (interactive):** open the folder in Claude Code and ask:
  > *"Run 15 units using the `raredx-worker` workflow."*
- **Headless CLI (Claude Code `claude`, else Antigravity `agy`):**
  ```bash
  python3 scripts/run_raredx_cli.py --max-units 15              # --backend claude|agy to choose
  ```

### 4. Check status & claim credit

```bash
python3 scripts/helper.py stats
cd rare-diseases && tools/rare.sh key        # prints only 4-hex tag, never your secret key
cd rare-diseases && tools/rare.sh claim      # link your key to a GitHub handle if desired
```

---

## Dashboard (`scripts/dashboard.py`)

A small local web page to start and stop the headless runner, follow its log, and see every unit in `state/run_log.jsonl` with its tokens and cost. Standard library only:

```bash
python3 scripts/dashboard.py --open        # http://127.0.0.1:8765
```

- **Start** picks the number of units, kind, level, and optionally one model and effort for all kinds (default: the per-kind routing in `state/config.json`). It launches `scripts/run_raredx_cli.py`, so the runner's own rules still apply: owner approval, the shared ≥3.5 s desk pacing, one unit in hand at a time, STOP / 410 handling. The dashboard never sends a desk request of its own, and it refuses to start while another runner is going, including one started from a terminal.
- **Stop after this unit** writes `state/stop_requested`; the runner finishes the unit in hand and ends. `touch state/stop_requested` does the same from a terminal.
- **Stop now** ends the runner and its model call, then hands back any held unit through the paced `helper.py release`, so no lease is left to run out.
- **Cost** is Claude Code's own figure at API list prices. On a subscription it shows how fast a run uses the plan's limits, not money spent.
- It listens on 127.0.0.1 only, refuses other Host and Origin headers, and serves no files besides its page and the runner logs it wrote (`state/dashboard/`, gitignored). Quitting the dashboard leaves a running batch going; the next start picks it up again.
- If `claude` is not on the dashboard's `PATH` (for example when it is started from a launcher), a link at `state/bin/claude` is used.

## Measuring Token Savings & Offline Replay (`scripts/benchmark.py`)

Because cached input tokens cost ~5% of uncached input tokens while output/thinking tokens cost ~5× uncached input tokens, raw total token counts are misleading. Measure **WTU** (Cost-Weighted Token Units) from your host terminal:

```bash
# 1. Measure baseline workflow run(s)
python3 scripts/benchmark.py tokens \
  --task-log ~/.gemini/antigravity/brain/<conv-id>/.system_generated/tasks/task-221.log \
  --task-log ~/.gemini/antigravity/brain/<conv-id>/.system_generated/tasks/task-245.log \
  --task-log ~/.gemini/antigravity/brain/<conv-id>/.system_generated/tasks/task-283.log \
  --label baseline-b1 --save baseline.report.json

# 2. Measure micro-batched candidate run
python3 scripts/benchmark.py tokens \
  --task-log ~/.gemini/antigravity/brain/<conv-id>/.system_generated/tasks/task-381.log \
  --label microbatch-b3 --save candidate.report.json

# 3. Compare exact % deltas (optionally pass each arm's OWN settled --trust above)
python3 scripts/benchmark.py compare baseline.report.json candidate.report.json
```

For headless runs (`claude` or `agy`; Claude rows also carry Claude Code's own `cost_usd`):
```bash
python3 scripts/benchmark.py tokens --run-log state/run_log.jsonl --label cli
python3 scripts/benchmark.py tokens --run-log state/run_log.jsonl --model-filter claude-sonnet-5-5 --label sonnet
```

### Offline A/B Replay (Baseline Regression Check)

1. Archive a baseline batch locally (gitignored) during a live run:
   ```bash
   python3 scripts/run_raredx_cli.py --max-units 15 --archive --archive-tag baseline
   # writes to state/eval_archive/baseline/<unit_id>.json
   ```
2. Replay those exact archived units **offline** with a candidate model, effort, or rubric (requires `claude` or `agy`; never contacts the live desk):
   ```bash
   python3 scripts/benchmark.py replay state/eval_archive/baseline \
     --out-tag sonnet-low --backend claude --model sonnet --effort low
   python3 scripts/benchmark.py replay state/eval_archive/baseline \
     --out-tag candidate-low --backend agy --model gemini-4-neon --effort low
   ```
3. Diff baseline vs. candidate answers:
   ```bash
   python3 scripts/benchmark.py diff-eval state/eval_archive/baseline state/eval_archive/candidate-low --verbose
   ```
   *(Note: `diff-eval` measures agreement with your own baseline — a fast regression check before risking your live key, not ground-truth accuracy.)*

---

## Development & Tests

Run the offline unit test suite (requires only Python 3 standard library):

```bash
python3 -m unittest discover -s tests -v
```

See [AGENTS.md](./AGENTS.md), [WORKFLOW.md](./WORKFLOW.md), and [.agents/skills/raredx-worker/SKILL.md](./.agents/skills/raredx-worker/SKILL.md) for the full contributor rules and unit schema reference.

## License

Apache License 2.0 — see [LICENSE](./LICENSE).
