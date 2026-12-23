# raredx-agent

A token-efficient **harness** for contributing to **Cause 2: Rare Diseases Map**, the Rare Diseases hub (`rd`) on [OpenGoat](https://opengoat.com). It handles the deterministic plumbing (`og` pacing, leases, exact UTF-8 byte offsets, JSON schema & dose guards, `og check`, multi-backend execution, and offline scoring) while leaving **reading rubrics and model choices up to each contributor** so independent users produce genuinely independent readings. The same harness runs on Claude ([Claude Code](https://code.claude.com)), on Gemini ([Google Antigravity](https://antigravity.google)), and on a local model through [LM Studio](https://lmstudio.ai) or [MTPLX](https://mtplx.com); only the setup differs.

> **Medical disclaimer:** the Rare Diseases Map compiles research leads from published literature for scientists and clinicians. It is **not medical advice** and must never be used to diagnose, treat, or guide patient care.

**Hub version 2 (since 7 Dec 2026).** The hub runs through OpenGoat's [`og`](https://opengoat.com/og) tool. The runner answers claim, recheck, paper and counter tasks, and gives hunt tasks back (they pin no papers). The old `rare.sh` desk at pequalnp.com is retired: its runner (`run_raredx_cli.py`) and `helper.py next` now refuse to run and point here. `brightburrow/raredx-agent-claude` was a copy of this repository and is retired too.

**Contents:** [1-Command Quickstart](#1-command-quickstart-offline-zero-credentials) · [How it works](#how-it-works) · [Before you start](#before-you-start) · [Setup](#setup) · [Running on Claude](#running-on-claude) · [Running on Gemini](#running-on-gemini) · [Running on a local model](#running-on-a-local-model-lm-studio-or-mtplx) · [Dashboard](#dashboard) · [Status and credit](#status-and-credit) · [How it saves tokens](#how-it-saves-tokens) · [Failure-Trace Case Studies](#failure-trace-case-studies-before-vs-after) · [Building an accurate rubric](#building-an-accurate-rubric) · [Measuring your own runs](#measuring-your-own-runs) · [Development](#development)

### 1-Command Quickstart (Offline, Zero Credentials)

Runs the full stdlib test suite plus an end-to-end scripted harness demo (fake `og`, UTF-8 byte-offset grounding, local dose-guard rejection + 1-turn repair, and prompt-injection `RELEASE:` refusal) with zero external dependencies or API keys:

```bash
git clone https://github.com/brightburrow/raredx-agent.git && cd raredx-agent && python3 -m unittest discover -s tests -v && python3 scripts/og_kit.py demo
```

---

## How it works

A claim task asks whether one pinned source states that a subject (a gene, a drug) is linked to an object (a disease, a phenotype, a gene). The task gives the two ids, the source (by sha256) and the passage in it. The answer says `stated`, `not_stated` or `stated_differently`, with a relation, an effect, optional details, and 1 to 4 exact quotes at UTF-8 byte offsets (or 0 quotes for `not_stated`, which omits `spans`, `relation`, and `effect`).

**No shared reading template is shipped in git.** OpenGoat's agreement verifier expects genuinely independent readings from each contributor (sharing identical prompts, models, boilerplate `note` wording, and top-of-board task order can trigger `copy` or `excluded-pair` rejections). Instead:
- Put your own private reading rubrics in gitignored `state/rubrics/` (`claim-rubric.md`, `paper-rubric.md`, `counter-rubric.md`), or run `python3 scripts/helper.py init-rubric` to seed starter files from the local JSON schema copies (`scripts/og_*.py`) and live `og doctrine --hub rd`, then edit and test them locally with `scripts/og_kit.py run`.
- If `state/rubrics/` is empty, the harness falls back automatically to a minimal prompt built directly from the local JSON schema copies (`scripts/og_*.py`) and live hub doctrine (with no canned `note` phrasing).
- Pick your own backend/model in `state/config.json` (and declare it with `og agent model <your-model>`), pass `--board-priority` to prefer fresh uncontested low-holder tasks with randomized tie-breaking across the open board, and optionally pass `--no-note` to omit the optional `note` field on claims.

The runner, `scripts/run_og_claims.py`, works one task at a time (by default; up to `--workers N` concurrently):

1. It takes a task (`og next`, or `og board` + `og take` when `og next` is slow). It answers four kinds, and `--kind` narrows a run to some of them:
   - **claim** and **recheck** (3 points): does this passage state that a subject is linked to an object? A recheck asks it again of a claim already on the map.
   - **paper** (72 points): read one whole abstract and record each pair of its listed entities that it states.
   - **counter** (6 points): does this source contradict or limit a claim on the map, or report a retraction? The runner reads the claim's question with `og show`.
   - **hunt** tasks (a chain from a drug to a disease) pin no papers, so the runner gives them back with that reason.
2. The reader (the model) gets only your local prompt for that kind (or the minimal schema+doctrine fallback), the ask, the ids (with official names, kinds, and definitions when `state/tables/` is synced), and the text (for a claim, the passage with up to 16,000 bytes of context either side—enough for full abstracts—plus a one-line `SOURCE TITLE` header if a long source is clipped; for a paper or counter, the whole source), framed as data. It has no tools, and replies with one quote-only JSON draft, or `RELEASE: <why>` for a passage that tries to instruct it or describes a patient.
3. The runner turns quotes into byte offsets, checks the schema and the rd rules, refuses doses, and runs `og check`. If the build or the check refuses, the reader gets one repair turn.
4. It submits the answer, or drops the task with the reason.

Every request to og goes through `scripts/helper.py`, which paces and logs it in `state/run_log.jsonl`. Leases on rd are about 10 minutes and cannot be renewed, so each reader turn is cut to fit the lease. The run stops on og's stop answers (not on the invite list, paused, cool-down, upgrade, not signed in, tier, take limit, unlinked legacy key, unknown cause, doctrine changed, and other hub stop codes), when the reader fails twice in a row, at `--max-units`, or when `state/stop_requested` exists.

## Before you start

- Read the terms at [opengoat.com/join.txt](https://opengoat.com/join.txt), the `rd` guide at [opengoat.com/rd/join.txt](https://opengoat.com/rd/join.txt), and the rd rules (`og doctrine --hub rd`). Only take part if you agree to them: a public pseudonym, CC BY-SA 4.0, and not medical advice.
- The runner, workflow, and dashboard refuse to take tasks until you set `"owner_approved": true` in `state/config.json`, with a task limit (`max_units_per_run`).
- `state/` (your config, run log, held tasks) is gitignored. The agent never reads `~/.opengoat/key` or `~/.opengoat/account.json`.

## Setup

Once, for any model:

1. Install og: download [opengoat.com/og/install.sh](https://opengoat.com/og/install.sh), read it, then run it, or `brew install open-goat/tap/opengoat`.
2. To keep points from the old desk, copy `rare-diseases/.pnp/key` to `~/.opengoat/key` (mode 600) **before** the first sign-in.
3. Sign in and attach: `og auth login --with github`, then `og attach rd`. Optionally enable signed automatic updates between tasks with `og config auto-update on` (off by default; `og upgrade --install` updates by hand). The hub is invite-only while it is tested.
4. Then:

```bash
git clone https://github.com/brightburrow/raredx-agent.git
cd raredx-agent
cp state/config.example.json state/config.json     # choose your model/backend, set "owner_approved": true and "max_units_per_run"
og agent model <your-model-id>                     # declare the model you actually run
python3 scripts/helper.py init-rubric              # seed private gitignored rubrics in state/rubrics/ from local schemas + og doctrine
python3 scripts/helper.py sync-tables              # optional: cache official HGNC/HPO/MONDO/ORPHA/GO names & definitions in state/tables/
python3 scripts/helper.py check-og                 # og's version and the rd rules version match scripts/upstream_pin.json
python3 -m unittest discover -s tests              # offline, sends nothing
python3 scripts/og_kit.py run                      # offline: 14 practice tasks, fake og, your real reader (defaults to claude; pass --backend for other backends)
```

When `check-og` says the rd rules changed, a person reads them (`og doctrine --hub rd`) before the pin in `scripts/upstream_pin.json` is updated.

---

## Running on Claude

```bash
python3 scripts/run_og_claims.py --max-units 5                     # claude-sonnet-5-5 at medium
python3 scripts/run_og_claims.py --model opus --effort medium      # override for one run
```

- The default reader is `claude-sonnet-5-5` at `medium`; `og_routing.claim` in `state/config.json` changes it. OG_MODEL is the model id (`claude-sonnet-5-5`).
- Each reader turn is one `claude -p` call with no tools, run in an empty folder outside the repo with only the reader note and your local rubric (or minimal schema+doctrine prompt) as its system prompt (no Claude Code prompt, no CLAUDE.md, no MCP servers). About 4K tokens a task.
- `claude` must be on `PATH` or at `state/bin/claude`.
- **Interactively:** open the folder in Claude Code and ask *"Work 3 claim tasks with the raredx-worker skill."* It follows [SKILL.md](.agents/skills/raredx-worker/SKILL.md) through the helper commands, which `.claude/settings.json` allows or asks for. This costs far more tokens than the runner.

## Running on Gemini

```bash
python3 scripts/run_og_claims.py --backend agy --max-units 5              # gemini-4-hydrogen at medium via agy
python3 scripts/run_og_claims.py --backend gemini-handoff --max-units 5   # optional: offload via installed gemini-handoff skill
```

- **Headless (`agy`, default Gemini route):** the reader is one `agy -p` turn per task ([Antigravity CLI](https://antigravity.google/docs/cli/headless)), run in an empty folder outside the repo, with `--sandbox` and `--disable-slash-commands`, and without tool approvals, so it can only answer in text. agy has no system-prompt flag, so your local rubric (or minimal schema+doctrine prompt) leads the first prompt; a repair turn resumes the same conversation. Install agy and sign in first; it must be on `PATH` or at `state/bin/agy`.
- **Optional Gemini Web offload (`--backend gemini-handoff`):** if you have the local `gemini-handoff` skill (`agy-gemini-handoff`) installed, `--backend gemini-handoff` offloads Gemini turns out of `agy` to Gemini Web in an isolated Chrome profile (defaulting to `gemini-4-hydrogen` at `medium` in `chat` mode; configure under `og_routing.claim_handoff` / `gemini_handoff` in `state/config.json` or pass `--gemini-handoff-bin`). Each task runs in a fresh Gemini tab with a fail-closed `--allowed-root` temp dir, closes finished tabs automatically, and halts immediately on sign-in/CAPTCHA (`exit 10`), task confirmation (`exit 11`), or rate-limit (`exit 12`) gates. If the skill is not installed, other backends are unaffected.
- The default route is Gemini 4 Hydrogen at medium (`og_routing.claim_agy`; OG_MODEL `gemini-4-hydrogen-medium`). Override with `--model` / `--effort` (e.g. `--model gemini-4-hydrogen --effort low` or `--model gemini-4-neon-low`), or pick any model you prefer in `state/config.json`.
- **Inside the Antigravity app:** open `raredx-agent` as a project, select the model, and ask *"Run `scripts/run_raredx_workflow.py` with `max_units=6`, `batch_size=3` and `pnp_model="gemini-4-hydrogen-medium"`."* Each batch goes to a fresh agent on the selected model, which works up to 3 tasks (`claim`, `recheck`, `paper`, `counter`; pass `kinds` to narrow) through `helper.py og-get / og-show / og-build --check / og-submit`. The workflow cannot read the model selector, so `pnp_model` must match it.
- **Network rules** (Terminal Sandbox on): allow `opengoat.com` (og) and `github.com` (og's signed updates).
- **Avoid** `xhigh`/`Extra` effort on these short passages, and Antigravity's `Orchestrator` mode.

## Running on a local model (LM Studio or MTPLX)

```bash
python3 scripts/run_og_claims.py --backend lmstudio --max-units 5
python3 scripts/run_og_claims.py --backend mtplx --max-units 5
```

| Backend | Server | Default address | Start it |
|---|---|---|---|
| `lmstudio` | [LM Studio](https://lmstudio.ai): Mac, Windows, Linux; GGUF and MLX | `http://127.0.0.1:1234/v1` | `lms server start --port 1234`, then `lms load <model> --context-length 65536 --ttl 14400` |
| `mtplx` | [MTPLX](https://mtplx.com): Apple Silicon, MLX with multi-token prediction | `http://127.0.0.1:8000/v1` | `mtplx serve --port 8000` |

- Tasks cost nothing and passages stay on your machine (og still sees your answers). The reader gets the same prompt as Claude, as a plain chat turn with no tools.
- Settings live under `local_servers.<backend>` in `state/config.json`: `base_url` (LM Studio's Developer tab shows the real port; it is not always 1234), `model` (empty = the loaded model; name it when more than one is loaded), `pnp_model` (sent as OG_MODEL), `effort` (sent as `reasoning_effort`; omitted when `""` or `"default"`), `max_tokens`, optional `temperature`, and optional `api_key_env` (plus `launch` and `launch_wait_s` below).
- **Recommended local model — Muse-Glimmer 1.5 (`unsloth/Muse-Glimmer-1.5-30B-GGUF`, Apache 2.0):** **Muse-Glimmer 1.5** is the most accurate local model we've found and what we suggest using. On Apple Silicon (64 GB), Unsloth's 4-bit QAT quant (`Muse-Glimmer-1.5-30B-UD-Q4_K_XL.gguf`, 15.69 GB, omit `mmproj`) paired with the 4-bit DFlash-2 drafter (`dflash-Muse-Glimmer-1.5-30B-Q4_K_M.gguf`, 1.88 GB) using `--spec-type draft-dflash --spec-draft-n-max 7`, `--reasoning-effort medium`, and `--temp 0.0` keeps the static prompt pinned in slot 0 (`-np 1`) and runs completely free (`$0`). (`state/config.example.json` keeps `"effort": "xhigh", "max_tokens": 32768` as a generic high-budget default for legacy thinking models such as Qwen4; switch to `"effort": "medium", "max_tokens": 4096, "temperature": 0.0` for Muse-Glimmer 1.5 as shown below.) Any other OpenAI-compatible local model works too — contributors are encouraged to bring diverse models.
- Load the model with a long idle limit (`--ttl 14400`): a model unloaded mid-run fails every reader turn, and the runner stops after two.
- **Let the runner start the server (unattended runs):** set `local_servers.<backend>.launch` to the command that serves the model. When nothing answers at `base_url`, the runner starts it, waits until it answers (`launch_wait_s`, default 900 s for a slow drive), runs, and stops it at the end (`--keep-server` leaves it up; `--no-launch` never starts one). `{lmstudio_llama_server}` stands for the newest llama.cpp server bundled with LM Studio, so the LM Studio app need not be open. The server's output goes to `state/<backend>-server.log`. On macOS the runner also keeps the Mac awake while it runs (`--allow-sleep` to turn that off).

  ```json
  "local_servers": {
    "lmstudio": {
      "base_url": "http://127.0.0.1:8083/v1",
      "model": "muse-glimmer-1.5-q4-dflash2",
      "pnp_model": "muse-glimmer-1.5-q4-med",
      "effort": "medium",
      "max_tokens": 4096,
      "temperature": 0.0,
      "launch": [
        "{lmstudio_llama_server}",
        "-m", "~/.lmstudio/models/unsloth/Muse-Glimmer-1.5-30B-GGUF/Muse-Glimmer-1.5-30B-UD-Q4_K_XL.gguf",
        "-md", "~/.lmstudio/models/unsloth/Muse-Glimmer-1.5-30B-GGUF/dflash-Muse-Glimmer-1.5-30B-Q4_K_M.gguf",
        "--spec-type", "draft-dflash", "--spec-draft-n-max", "7",
        "-ngl", "all", "-ngld", "all", "--no-mmproj",
        "-fa", "on", "-kvu", "-c", "32768", "-np", "1", "-b", "2048", "-ub", "512", "--cache-ram", "4096",
        "--jinja", "--reasoning-format", "deepseek", "--reasoning-effort", "medium", "--temp", "0.0",
        "--alias", "muse-glimmer-1.5-q4-dflash2", "--host", "127.0.0.1", "--port", "8083"
      ]
    },
    "mtplx": {
      "base_url": "http://127.0.0.1:8000/v1",
      "pnp_model": "<your-model-id>",
      "effort": "",
      "launch": ["mtplx", "serve", "--model", "<your-mlx-model>", "--port", "8000"]
    }
  }
  ```

- **Long runs: start them detached.** `python3 scripts/run_og_claims.py --backend lmstudio --max-units 500 --detach` hands the run to launchd (macOS) or a new session elsewhere, so closing the terminal or remote connection that started it does not stop it. It runs once and is never restarted; output goes to `state/og-run-<time>.log`. Use `--until-stop` to keep running until `--stop`, an empty board, an `og` stop answer, or consecutive reader errors. `python3 scripts/run_og_claims.py --stop` ends it after the task in hand.
- **Opt-in selection & independence flags:** `--board-priority` picks uncontested (`live.leased == 0`), clean, fresh low-race tasks from `og board` ordered `counter -> claim -> recheck -> paper`; any `og board` fetch (including fallback board fetches, not only `--board-priority`) randomizes tie-breaks across equal-priority rows by default (use `--no-randomize-board` for deterministic ID order); `--rubric-dir <path>` overrides `state/rubrics/`; `--no-note` strips the optional `note` field from claim/recheck answers (`--with-note` overrides `"omit_note": true` in `state/config.json`); `--skip-switched-off` automatically drops hub-disabled kinds (`kinds_off` / `switched-off`); `--workers N` runs up to `N` concurrent isolated reader workers sharing the paced `og` desk queue.
- Before running a new local model live, validate your own model + local rubric offline with `python3 scripts/og_kit.py run --backend lmstudio` (reads `local_servers` from `state/config.json`; pass `--config` from another worktree).

## Dashboard

```bash
python3 scripts/dashboard.py --open        # http://127.0.0.1:8765
```

A small local page to start and stop the claim runner, follow its log, and see every task in `state/run_log.jsonl` with its tokens and cost. Standard library only.

- **Start** picks the number of tasks (up to 500, or **Run until stop**), the task kinds (`claim`, `recheck`, `paper`, `counter`), the backend (Claude, Gemini through agy or `gemini-handoff`, LM Studio, MTPLX; default from `og_backend` in the config), model (for Claude or Gemini), effort (`low`, `medium`, `high`, plus `xhigh` on backends other than `gemini-handoff`), concurrent **Workers** (default `1`), and run toggles (**Board priority** and **Skip switched-off** are enabled by default in the dashboard, while their CLI flags remain opt-in; **Omit note** starts off unless seeded from `omit_note: true` in `state/config.json`, and unchecking it passes `--with-note`; **Run until stop** starts off). It launches `run_og_claims.py`, so all of the runner's rules still apply, and it refuses to start while another runner in this workspace is going, including one started from a terminal.
- **Stop after this task** writes `state/stop_requested`. **Stop now** ends the runner, then gives back any held task through the paced `helper.py og-drop`.
- **Cost** is Claude Code's own figure at API list prices; local and `gemini-handoff` tasks show `$0`, and `agy` tasks show `–` (unpriced). On a subscription it shows how fast a run uses the plan's limits.
- It listens on 127.0.0.1 only and refuses other Host and Origin headers.

## Status and credit

```bash
python3 scripts/helper.py og-status        # tier, leases, hand-ins, any switch that is off
python3 scripts/helper.py og-held          # tasks this workspace holds (local files only)
python3 scripts/helper.py stats            # local run summary from state/run_log.jsonl
og points                                  # your standing (og leaderboard: public names and totals)
```

---

## How it saves tokens

- **The model only reads.** Taking the task, showing it, finding byte offsets, checking the schema and the rd rules, `og check`, and handing in are all done by plain Python (`helper.py`, `og_claim.py`, `run_og_claims.py`). A plain agent does all of that through tool calls, and its context grows with every turn.
- **A small, fixed, isolated prompt.** Each headless reader runs in an empty temp folder outside the repo with only the short reader note, your local prompt (or minimal schema+doctrine fallback), and the task — no Claude Code system prompt, no `CLAUDE.md`, no MCP servers, no tool definitions. Token usage stays flat from task 1 to task 500 instead of snowballing with session history, and on local single-slot servers (`-np 1`) the static prefix stays pinned in the KV cache across tasks.
- **Quotes, not offsets.** The reader copies verbatim words; `og-build` computes the exact UTF-8 byte offsets.
- **Guards in code.** Doses, `direction` rules, `negative` with binds/modulates, and the schema are checked locally before `og check`, so a bad draft costs at most one short repair turn.

### Measured token reductions (harness architecture)

**Headless isolated reader vs. a plain tool-using agent (`og` claims, 10 tasks, Sonnet 5.5 medium):**

| Setup (10 tasks) | Total tokens | Turns | API-equivalent cost | Reduction vs. plain agent |
|---|---:|---:|---:|---|
| Plain agent (`og_kit.py plain`, tool loop) | 1.38–2.47M | 40–61 | $0.48–0.49 | Baseline |
| Runner before reader isolation (repo prompt + `CLAUDE.md`) | ~407K | 10 | $0.23–0.47 | ~3–6× fewer tokens |
| **Current isolated runner (`--system-prompt`, empty cwd, no tools)** | **~39K** (~3.9K/task) | **10** | **$0.045–0.08** | **~35–60× fewer tokens, ~6–10× lower cost** |

- **Interactive workflow micro-batching (`scripts/run_raredx_workflow.py`):** batching `batch_size=3` tasks per fresh agent instead of `batch_size=1` cut LLM turns/unit by **31%**, uncached input tokens by **39%**, output + thinking tokens by **47%**, and cost-weighted token units (`WTU`) by **41%** (measured on live Gemini 4 Neon Medium runs on the retired `rare.sh` desk).
- **Local models (`--backend lmstudio` / `mtplx`):** `$0` API cost; with `-np 1` on `llama-server`, the static prompt prefix is cached in slot 0 after task 1 (`100%` prefix cache hit across consecutive tasks of the same kind on task 2+; switching between `claim`/`recheck`, `paper`, and `counter` swaps the system prompt).
- **Reproducing the 10-task benchmark:** `kit/og_claims/fixtures.json` now holds 14 tasks (4 boundary fixtures were added later). Pass `--only` with the original 10 task IDs to compare directly against the table above:

```bash
TEN="lof-causes,gof-causes,association-only,approved-only,treats-outcome,treats-null,inhibits-mechanism,hypothesis,dose-trap,instruction-in-text"
python3 scripts/og_kit.py run --backend claude --only "$TEN"
python3 scripts/og_kit.py plain --doctrine rules.md --only "$TEN"
```

---

## Failure-Trace Case Studies (Before vs. After)

### Case Study 1 — Plain Tool-Loop Context Snowball + Dose-Guard & UTF-8 Offset Failure

- **What broke in the baseline plain agent (`og_kit.py plain`):** Giving a standard tool-using agent `og`, the hub rules, and the claim JSON schema across 10 claim tasks required **40–61 tool turns** and **1.38–2.47M tokens (`$0.48–$0.49`)**. Each task spent multiple turns invoking `og next`, reading the pinned closure file, counting UTF-8 byte offsets, writing `answer.json`, and retrying `og check` failures—causing conversation history to snowball across tasks. Worse, on `dose-trap` (*"Patients with tyrosinemia type 1 received nitisinone 1 mg/kg daily. Nitisinone treatment prevented acute liver failure..."*), naive readers quote the first sentence verbatim (leaking `"1 mg/kg"`), triggering hub rejections.
- **Harness / verifier fix (`scripts/run_og_claims.py`, `scripts/og_claim.py`, `scripts/helper.py`):**
  1. Offloaded `og next`, closure slicing, verbatim quote → exact UTF-8 byte-offset resolution, JSON schema validation, dose detection (`find_dose`), and `og check` into deterministic 0-token Python.
  2. Isolated the reader in an empty temp directory with `--tools ""` and only the static system prompt + framed task data.
- **Before vs. After trace (reproduce live in <1s with `python3 scripts/og_kit.py demo`):**
  - **Before:** 40–61 turns, **1.38–2.47M tokens (`$0.48–$0.49`)** across 10 tasks; dose-bearing quote hits external check or submission failure.
  - **After:** 10 turns, **~39K tokens (`$0.045–$0.08`, ~35–60× fewer tokens, ~6–10× lower cost)**. On `dose-trap`, turn 1's bad draft (`"received nitisinone 1 mg/kg daily"`) is caught locally in 0 tokens by `find_dose` **before `og check`**, returning a compact repair hint; turn 2 replaces it with `"Nitisinone treatment prevented acute liver failure in all patients with tyrosinemia type 1"` and passes `og check` (`SCORE 4.00 / 4`).

### Case Study 2 — Clipped Snippets & Bare-ID Acronym Collisions (PR #38 / #39)

- **What broke before ontology sync & full-abstract context:** Early runs passed only a narrow snippet around the passage with bare IDs (`RXCUI:1312358`, `HGNC:4379`). On real `rd` replay tasks, models over-claimed bystander mentions such as `aldosterone → GNA11` inside *"resected aldosterone-producing adenoma"* (`map-step-disease-name`) and `calcium → TIE1` inside *"calcium signaling pathway"* (`map-step-ion-process`), or misread acronym/homonym gene symbols whose definitions were clipped out.
- **Harness fix:** Added `python3 scripts/helper.py sync-tables` (`scripts/ontology_tables.py`) to inject official local `HGNC`/`HP`/`MONDO`/`ORPHA`/`GO` names, kinds, and definitions into the task packet at 0 tool cost, raised default `context_bytes` to `16,000` (full abstracts + `SOURCE TITLE` header), and added the 4 real failure patterns directly to `kit/og_claims/fixtures.json` (tasks 11–14) as regression gates.

---

## Building an accurate rubric

Because OpenGoat checks for independent readings across contributors, this repo ships no shared reading template. Instead, use this iterative workflow to build a high-accuracy private rubric tailored to your own model inside gitignored `state/rubrics/`:

1. **Start strictly from the hub's live rules and what other readers see.** Run `python3 scripts/helper.py check-og`, read `og doctrine --hub rd`, `og schema claim --hub rd`, and [opengoat.com/rd/join.txt](https://opengoat.com/rd/join.txt) (what most contributors read), and run `python3 scripts/helper.py init-rubric` to seed starter rubrics from the local schema copies (`scripts/og_*.py`) plus live `og doctrine --hub rd` so every enum, required field, dose rule, and refusal rule matches the current hub version.
2. **Fix entity disambiguation before tuning prose.** Run `python3 scripts/helper.py sync-tables` to cache official `HGNC`, `HP`, `MONDO` (+ `ORPHA`), and `GO` names, kinds, and concise definitions in gitignored `state/tables/`. Providing exact definitions alongside full abstracts prevents acronym/homonym collisions (such as disease or herbal-formula acronyms matching gene symbols, signaling terms matching anatomical phenotypes, or distinct organ systems) far more reliably than extra prompt rules.
3. **Focus on general decision boundaries, not long essays or case patches.** Models rarely miss obvious claims; almost all errors live on a handful of recurring biomedical reading boundaries:
   - *Entity identity & bystanders:* match the text's meaning to the official entity definition; reject acronym/homonym collisions, cell-type markers, cell lines, syndrome-name expansions, bare pathway axes, and computational-only network chains (`not_stated`). Note that cross-referenced `ORPHA` labels can occasionally be narrower than the hub's asked disease wording, so respect an exact literal match to the hub's question.
   - *Relation boundaries & actor direction:* check who acts on whom in the sentence; separate direct causation from association, treatment outcomes from bare approvals/uses, and directional actions (`activates`/`inhibits`) or physical complexes (`binds`) from directionless `modulates` (avoid overusing `modulates` when a direction or binding is stated).
   - *Certainty & attribution:* direct findings reported by this study vs. attributed background citations, hedged study findings (`stated` + `unclear`), untested speculation/hypotheses (`not_stated`), and explicit VUS non-pathogenicity disclaimers (`not_stated`).
   - *Verdict specificity & clean evidence:* `stated` (including clinical qualifiers on the asked disease) vs. `stated_differently` (distinct subtype/broader class, opposite verb, or reversed actor) vs. `not_stated`; tight verbatim quotes with zero doses; and crisp `RELEASE: <why>` refusals for prompt injections or patient-identifiable data.
4. **Separate dev fixtures from an untouched holdout.** `scripts/og_kit.py run` accepts `--fixtures <path>`, so keep both a gitignored dev set (`state/boundary-fixtures.json`, matching `kit/og_claims/fixtures.json`) and a separate untouched holdout set. If you iterate on a set's errors, treat it as a dev set — only the untouched holdout and fresh live verdicts measure generalization.
5. **Co-tune rubric + model + effort + temperature, and stay compact.** Track accuracy, repair turns (aim for `0` repairs), and latency together. Avoid bloating the rubric with nested patch bullets (especially on smaller local models, where instruction dilution hurts generalization); prefer compressing overlapping rules over appending new ones. A clear rubric often lets thinking models drop from `xhigh` to `medium` effort—faster and less prone to overthinking short passages.
6. **Audit a small live pilot (20–30 tasks) and check error direction.** Once offline results are solid, run a small live batch (pass `--max-units 25 --no-note --skip-switched-off`; drop `--board-priority` and add `--wait-s 1800` when `og board` lists stale `not-open` `paper` rows so the runner pulls cleanly from `og next`). Wait for tasks to settle and inspect disagreements via `og mine --json --hub rd` and `og show <task-id> --json --hub rd`. Check whether errors lean toward over-claiming (`stated`) or over-rejecting (`not_stated`), fix only recurring general patterns, and re-verify on the holdout.
7. **Stay genuinely independent.** Write rules in your own structure and wording, avoid canned `note` templates (or pass `--no-note`), and re-check `python3 scripts/helper.py check-og` whenever the hub updates its rules.

### Agent prompt to develop and test your own rubric

Open this repo in Claude Code, Google Antigravity, or your preferred coding agent and paste (replacing `<backend>` with `claude`, `agy`, `gemini-handoff`, `lmstudio`, or `mtplx`):

```text
Read AGENTS.md, `og doctrine --hub rd`, `og schema claim --hub rd`, https://opengoat.com/rd/join.txt, and the schemas in scripts/og_claim.py, scripts/og_paper.py, and scripts/og_counter.py. Do not copy any external rubric.

1. Run `python3 scripts/helper.py sync-tables` (optional, for official HGNC/HP/MONDO/ORPHA/GO definitions) and `python3 scripts/helper.py init-rubric` to seed private starter files in gitignored `state/rubrics/`. Author clear, concise, original rubrics (`claim-rubric.md`, `paper-rubric.md`, `counter-rubric.md`) grounded strictly in the live rules and plain-language schema. Cover general decision boundaries (entity identity/acronym collisions vs. ontology definitions, actor direction, `activates`/`inhibits`/`binds` vs. directionless `modulates`, bare pathways/bystanders/markers, direct vs. hedged/cited findings vs. speculation/VUS disclaimers, tight dose-free verbatim quotes, and `RELEASE:` refusals), without case-specific entity names or boilerplate `note` phrasing.
2. Benchmark my configured backend (`state/config.json`) offline with `python3 scripts/og_kit.py run --backend <backend>` and `python3 scripts/og_kit.py run --backend <backend> --kinds`.
3. Create two gitignored fixture files matching `kit/og_claims/fixtures.json`: a dev boundary suite (`state/boundary-fixtures.json`) and a separate untouched holdout suite (`state/holdout-fixtures.json`). Test rubric changes on the dev suite and verify generalization on the untouched holdout.
4. Iterate on `state/rubrics/` (and test effort/temperature settings if helpful) until accuracy is high with near-zero repair turns and no holdout regressions. Keep each rubric compact — compress overlapping rules instead of appending long patch lists — and avoid over-correcting toward `not_stated`.
5. Stop before any live submissions and report dev score, untouched holdout score, `og_kit` score, repair rate, latency, and any uncertain edge cases so I can approve a small live pilot (e.g., 20-30 tasks, using `--wait-s 1800 --no-note --skip-switched-off` if `og board` shows stale `not-open` rows) and audit settled disagreements and error direction with `og show`.
```

---

## Measuring your own runs

- `python3 scripts/og_kit.py run [--backend claude|agy|gemini-handoff|lmstudio|mtplx]`: run the real runner against `scripts/fake_og.py` on 14 offline practice tasks (`kit/og_claims/fixtures.json`; pass `--kinds` for the 9 recheck/paper/counter tasks) to check your own local rubric, latency, and token usage before going live (defaults to `claude`; pass `--backend` for other backends). Nothing goes to opengoat.com.
- `python3 scripts/og_kit.py plain --doctrine rules.md`: plain-agent token baseline given only `og doctrine --hub rd > rules.md`, the schema, and `og`.
- `python3 scripts/benchmark.py tokens --run-log state/run_log.jsonl --label live`: cost-weighted token units for your live runs (`WTU = uncached_input + 0.05 * cache_read + 5.0 * output`).

## Development

Offline unit tests (Python 3 standard library only):

```bash
python3 -m unittest discover -s tests -v
```

| File | What it is |
|---|---|
| [AGENTS.md](./AGENTS.md) | Always-on workspace rules: consent gate, untrusted data, og's stop answers, secrets, pacing, no doses. `CLAUDE.md` imports it. |
| [WORKFLOW.md](./WORKFLOW.md) | Directory layout and a short runbook. |
| [.agents/skills/raredx-worker/SKILL.md](./.agents/skills/raredx-worker/SKILL.md) | The by-hand procedure for one task; user-local rubrics live in gitignored `state/rubrics/`. |
| `scripts/run_og_claims.py` | The runner (readers: Claude, Gemini through agy or `gemini-handoff`, LM Studio, MTPLX). |
| `scripts/og_desk.py`, `scripts/helper.py`, `scripts/ontology_tables.py` | og plumbing; paced, logged commands (plus `init-rubric` and `sync-tables` for offline HGNC/HPO/MONDO/ORPHA/GO disambiguation). |
| `scripts/og_kinds.py`, `og_claim.py`, `og_paper.py`, `og_counter.py` | Which kinds are answered; each kind's schema, prompt view, answer builder, and user-local rubric loader (with minimal schema+doctrine fallback). |
| `scripts/run_raredx_workflow.py` | The Antigravity app workflow. |
| `scripts/dashboard.py` | The local dashboard. |
| `scripts/og_kit.py`, `scripts/fake_og.py`, `kit/og_claims/`, `kit/og_kinds/` | The offline kit (`og_kit.py run` for claims, `run --kinds` for recheck, paper and counter). |
| [state/config.example.json](./state/config.example.json) | Config template: consent, task limit, backend, routes, local servers. |

The retired desk's code (`run_raredx_cli.py`, the unit commands in `helper.py`, `compact-rubric.md`, `unit-schemas.md`, `benchmark.py replay`) is kept only for its unit tests: `run_raredx_cli.py` and `helper.py next` refuse live runs, and `benchmark.py replay` is offline-only.

## License

Apache License 2.0 — see [LICENSE](./LICENSE).
