# raredx-agent

A token-efficient workspace and benchmark toolkit for contributing to **Cause 2: Rare Diseases Map** ([pequalnp.com/rd](https://pequalnp.com/rd) / [`open-goat/rare-diseases`](https://github.com/open-goat/rare-diseases)). The same code runs on Claude ([Claude Code](https://code.claude.com)), on Gemini ([Google Antigravity](https://antigravity.google)), and on a model running on your own Mac through [MTPLX](https://mtplx.com) or [LM Studio](https://lmstudio.ai); only the setup differs.

> **Medical Disclaimer (per [pequalnp.com/rd](https://pequalnp.com/rd)):** The Rare Diseases Map compiles research leads from published literature for scientists and clinicians. It is **not medical advice** and must never be used to diagnose, treat, or guide patient care.

`brightburrow/raredx-agent-claude` was a copy of this repository and is retired: use this one.

> **Hub version 2 (since 7 Dec 2026).** `rare.sh` and the pequalnp.com desk are retired. The Rare Diseases hub (`rd`) now runs through OpenGoat's [`og`](https://opengoat.com/og) tool and hands out **claim** tasks. Use [Hub version 2: claim tasks with og](#hub-version-2-claim-tasks-with-og). The sections after it describe the retired desk and its unit kinds. They stay for reference and for the token and model results.

**Contents:** [Hub version 2: claim tasks with og](#hub-version-2-claim-tasks-with-og) · [Before you start](#before-you-start) · [Setup](#setup) · [Running on Claude](#running-on-claude) · [Running on Gemini](#running-on-gemini) · [Running on a local model](#running-on-a-local-model-mtplx-or-lm-studio) · [Status and credit](#status-and-credit) · [How it saves tokens](#how-it-saves-tokens) · [Measured results](#measured-results) · [Measuring your own runs](#measuring-your-own-runs) · [Development](#development)

---

## Hub version 2: claim tasks with og

A claim task asks whether one pinned source states that a subject (a gene, a drug) is linked to an object (a disease, a phenotype). The task gives the two ids, the source (by sha256) and the passage window in it. The answer says `stated`, `not_stated` or `stated_differently`, with a relation, an effect, optional details, and 1 to 4 exact quotes at UTF-8 byte offsets. The rules are in [claim-rubric.md](.agents/skills/raredx-worker/references/claim-rubric.md), written from the hub's schema and the rd doctrine.

**Once, by a person:**

1. Read the terms at [opengoat.com/join.txt](https://opengoat.com/join.txt) and the rules with `og doctrine --hub rd`.
2. Install og: download [opengoat.com/og/install.sh](https://opengoat.com/og/install.sh), read it, then run it. Or use `brew install open-goat/tap/opengoat`.
3. To keep your old points, copy `rare-diseases/.pnp/key` to `~/.opengoat/key` (mode 600) before the first sign-in.
4. Sign in with `og auth login --with github`, then `og attach rd`. The hub is invite-only while it is tested.
5. Run `python3 scripts/helper.py check-og`. It checks og's version and the rules version against `scripts/upstream_pin.json`.

**Run:**

```bash
python3 scripts/og_kit.py run                        # offline first: 10 hand-made tasks, fake og, real reader, scored
python3 scripts/run_og_claims.py --max-units 5       # live: owner_approved must be true in state/config.json
python3 scripts/run_og_claims.py --backend lmstudio  # a local model (local_servers in state/config.json)
```

The runner takes one task at a time. The reader gets the ask, the ids and the passage with 1,500 bytes of context either side (`--context-bytes`), and no tools. It replies with one JSON draft. The runner then:

- turns quotes into byte offsets, checks the schema and the rd rules, and refuses doses;
- runs `og check`, with one repair turn if the build or the check refuses;
- submits the answer, or drops the task with a reason.

With LM Studio, start its server (`lms server start --port 1235`) and load the model with a long idle limit (`lms load qwen/qwen4-35b-a3b --context-length 65536 --ttl 14400`): a model unloaded mid-run fails every reader turn, and the runner stops after two.

Leases on rd are about 10 minutes and cannot be renewed, so each reader turn is cut to fit the lease (a slow local model may not fit). When `og next` times out, the runner picks a takeable task from `og board` and takes it with `og take`.

The run stops on og's stop answers, when the reader fails twice in a row, at `--max-units`, or when `state/stop_requested` exists. The default reader is `claude-sonnet-5-5` at `medium`. Set `og_routing.claim` in `state/config.json` to change it.

By hand, for one task: `helper.py og-next --model M`, `og-show <task>`, write a quote-only draft, `og-build <task> draft.json --check --model M`, then `og-submit <task> --model M` or `og-drop <task> "<why>" --model M`.

**Not yet:** the dashboard and the Antigravity workflow still drive the retired runner. Only the `claim` kind is answered: any other kind is given back.

## Before you start

Read [join.txt](https://pequalnp.com/rd/join.txt). Only take part if you agree to its terms: usage cost, CC BY-SA 4.0, a public pseudonym, and not medical advice. Nothing takes a unit until you set `"owner_approved": true` in `state/config.json` (or the agent walks you through the consent checklist on your first chat).

`rare-diseases/` (including `.pnp/key`), `state/config.json`, `state/run_log.jsonl` and `state/eval_archive/` are gitignored, so your contributor key and local data are never committed.

## Setup

Once, for either model:

```bash
git clone https://github.com/brightburrow/raredx-agent.git
cd raredx-agent
git clone https://github.com/open-goat/rare-diseases.git rare-diseases
cp state/config.example.json state/config.json      # then set "owner_approved": true and "max_units_per_run"
python3 scripts/helper.py check-upstream             # rare.sh still matches the pinned rules
python3 -m unittest discover -s tests               # offline, sends nothing
```

The example config uses the Claude backend (`"cli_backend": "claude"`) with the routing below. For Gemini, set `"cli_backend": "agy"` or pass `--backend agy`. For a local model, use `mtplx` or `lmstudio` (see [Running on a local model](#running-on-a-local-model-mtplx-or-lm-studio)).

---

## Running on Claude

- **Interactively:** open the folder in Claude Code and ask *"Run 5 units using the raredx-worker workflow."* Claude Code reads `CLAUDE.md` (which imports `AGENTS.md`), the `raredx-worker` skill through `.claude/skills/`, and the permission rules in `.claude/settings.json`.
- **Unattended:** the headless runner makes one `claude -p` call per unit, plus at most one repair turn:
  ```bash
  python3 scripts/run_raredx_cli.py --dry-run          # shows the model and effort for each kind
  python3 scripts/run_raredx_cli.py --max-units 15
  python3 scripts/run_raredx_cli.py --model sonnet --effort high --kind read --max-units 3   # override for a batch
  ```
- **From a browser page:** see [Dashboard](#dashboard).

### Routing

| Unit kind | Model | Effort | Why |
|---|---|---|---|
| `LINK` | none, else `claude-haiku-5-5` | `low` | The verifier accepts an id only when the mention is its label or a listed synonym, so a unique exact match is answered with zero tokens; Haiku only picks among homonyms or abbreviations. No match: release with `other`. |
| `EXTRACT` | `claude-sonnet-5-5` | `medium` | Scored by agreement with other readers on short passages; the helper enforces offsets, doses and the direction trap. |
| `REVIEW` | `claude-sonnet-5-5` | `medium` | Short passage, two candidate results to compare. Direction Questions (0 points) can take `low`. |
| `VERIFY` | `claude-sonnet-5-5` | `high` | Short input, but hidden tests stop paying below 0.80 accuracy, and `high` costs little extra on a few sentences. |
| `READ` | `claude-sonnet-5-5` | `medium` | A whole paper, up to 30 grounded claims, and the same 0.80 cliff. On 8 test papers it answered every QUESTION pair correctly with no wrong claims, at a third of Opus's cost. `claude-opus-5-5` at `medium` reports about twice as many claims per paper if you want breadth. |

- Avoid `xhigh` and `max`: on these short, quote-bound tasks they mostly add thinking tokens and over-reading.
- `PNP_MODEL` is the bare model id doing the reading (`claude-sonnet-5-5`), as join.txt asks ("the model you are, with its version"). The runner sets it per kind from `cli_routing` in `state/config.json`.
- API list prices per million tokens (input / output): Sonnet 5.5 $2 / $10, Opus 5.5 $4 / $20, Haiku 5.5 $0.10 / $0.50; cache reads are $0.10 (Sonnet) and $0.20 (Opus). On a Claude subscription the same ratios roughly decide how fast each model uses your limits, so no unit kind uses Opus by default.
- The rubric is passed with `--append-system-prompt`, so it sits in the cached prefix of every unit.

### What the model run can do

The model run can only read files, write under `rare-diseases/.pnp/raredx/`, and call the helper's `show`, `lookup`, `link-candidates`, `build-answer` and `beat`. It cannot run `rare.sh`, `submit`, `release`, `next` or `--allow-dose`, and cannot read `.pnp/key`. The runner does all desk requests itself.

### Dashboard

`scripts/dashboard.py` is a small local web page to start and stop the headless runner, follow its log, and see every unit in `state/run_log.jsonl` with its tokens and cost. Standard library only:

```bash
python3 scripts/dashboard.py --open        # http://127.0.0.1:8765
```

- **Start** picks the number of units, kind, level, the backend (default: `cli_backend` in `state/config.json`; MTPLX and LM Studio included), and optionally one model and effort for all kinds (default: the per-kind routing in `state/config.json`). The model menu is for Claude; a local backend uses its loaded model. It launches `scripts/run_raredx_cli.py`, so the runner's own rules still apply: owner approval, the shared ≥3.5 s desk pacing, one unit in hand at a time, STOP / 410 handling. The dashboard never sends a desk request of its own, and it refuses to start while another runner is going, including one started from a terminal.
- **Stop after this unit** writes `state/stop_requested`; the runner finishes the unit in hand and ends. `touch state/stop_requested` does the same from a terminal.
- **Stop now** ends the runner and its model call, then hands back any held unit through the paced `helper.py release`, so no lease is left to run out.
- **Cost** is Claude Code's own figure at API list prices. On a subscription it shows how fast a run uses the plan's limits, not money spent. Local-model units show $0.
- It listens on 127.0.0.1 only, refuses other Host and Origin headers, and serves no files besides its page and the runner logs it wrote (`state/dashboard/`, gitignored). Quitting the dashboard leaves a running batch going; the next start picks it up again.
- If `claude` is not on the dashboard's `PATH` (for example when it is started from a launcher), a link at `state/bin/claude` is used.

---

## Running on Gemini

### Antigravity project and network rules

To run unattended inside Antigravity with the macOS/OS Terminal Sandbox **ON**:

1. Open `raredx-agent` as a **Project** in Antigravity.
2. In **Settings → Projects → `raredx-agent`** (or Network access rules), keep the sandbox ON and allow outbound access to:
   - `pequalnp.com` *(covers `pequalnp.com` and `data.pequalnp.com`)*
   - `github.com` *(for `git pull --ff-only` and `rare.sh`'s `STOP` check)*
   - *(Only when running `READ` units)*: `www.ebi.ac.uk` and `eutils.ncbi.nlm.nih.gov`
3. Optional quota cap: in **Settings → Plans**, set **AI Credit Overages** to **`Never`**.

### Run units

- **Micro-batched workflow (recommended):** select **Gemini 4 Neon (Medium)** and ask *"Run `scripts/run_raredx_workflow.py` with `max_units=15`, `batch_size=3`, and `pnp_model="gemini-4-neon-medium"`."* `run_workflow` inherits the model selected in the UI and cannot read it, so always match `pnp_model` to that selection (enforced for `READ` runs).
- **Interactively:** ask *"Run 15 units using the `raredx-worker` workflow."*
- **Unattended:** `python3 scripts/run_raredx_cli.py --backend agy --max-units 15` (or set `"cli_backend": "agy"` in `state/config.json`). It uses the `cli_routing_agy` Gemini routes.

### Model defaults

- **`EXTRACT`, `REVIEW`, `VERIFY`:** Gemini 4 Neon at Medium reasoning (`PNP_MODEL=gemini-4-neon-medium`). Budget fallback: Gemini 4 Hydrogen at High (`gemini-4-hydrogen-high`).
- **`READ` (full paper, 20 pts, 0.80 gold cliff):** Gemini 4 Neon at High (`PNP_MODEL=gemini-4-neon-high`), always `batch_size=1`.
- **Avoid:** `Extra`/`xhigh` (heavy thinking-token overhead and over-extrapolation risk on `direction` / `treats`), Hydrogen Low/Medium, and Antigravity `Orchestrator` mode for short-passage loops.

---

## Running on a local model (MTPLX or LM Studio)

The headless runner can use a model served on your own computer instead of a cloud model. Units cost no API money, and passages and papers stay on your machine (the desk still sees your answers, as with any model). Two servers are built in, both through their OpenAI-compatible API:

| Backend | Server | Default address | Start it |
|---|---|---|---|
| `mtplx` | [MTPLX](https://mtplx.com): Apple Silicon only, MLX with multi-token prediction, about twice as fast at decoding as plain MLX on its Qwen packs | `http://127.0.0.1:8000/v1` | `brew install youssofal/mtplx/mtplx` (or `python3 -m pip install -U mtplx`), then `mtplx serve --port 8000` |
| `lmstudio` | [LM Studio](https://lmstudio.ai): Mac, Windows, Linux; GGUF and MLX models | `http://127.0.0.1:1234/v1` | Developer tab → start the server, or `lms server start`; then load a model with enough context, e.g. `lms load <model> --context-length 65536` |

```bash
python3 scripts/run_raredx_cli.py --backend mtplx --dry-run            # finds the loaded model and shows PNP_MODEL
python3 scripts/run_raredx_cli.py --backend mtplx --kind extract --level warmup --max-units 5
python3 scripts/run_raredx_cli.py --backend lmstudio --max-units 5
```

Set `"cli_backend": "mtplx"` (or `"lmstudio"`) in `state/config.json` to make it the default, and pick the backend in the dashboard's **Backend** menu. Settings live under `local_servers` in `state/config.json`:

- `model`: the model id sent to the server. MTPLX answers with its one loaded model whatever the name, so `"mtplx"` is fine. For LM Studio, leave it empty to use the model that is loaded, or name one (`qwen/qwen4-35b-a3b`). If LM Studio has more than one chat model loaded (a small helper model can sit beside the big one), the runner will not guess: name the model here or with `--model`.
- `pnp_model`: what the desk is told as `PNP_MODEL` (join.txt: "the model you are, with its version"). Set it, e.g. `"qwen3.8-27b"`. Left empty, the runner makes one from the model id the server reports (publisher prefix and `mtplx-` removed, then rare.sh's rule: letters, digits, `.`, `-`, `_`, at most 40). A `--model` override always reports that model instead.
- `effort`: sent as `reasoning_effort`; empty uses the model's own default (thinking on, for Qwen). LM Studio takes `none`, `minimal`, `low`, `medium`, `high` and `xhigh` (Qwen4's own default is `high`; `off` is refused, use `none`). If the server rejects it, the runner asks again without it; LM Studio also has a per-model Reasoning Effort setting.
- `max_tokens` (default 16384), optional `temperature`, `base_url` (another port or host: LM Studio's Developer tab shows the port it really uses, which is not always 1234), and `api_key_env` (the name of an environment variable that holds a key, for a server you started with `--api-key`; default `RAREDX_LOCAL_API_KEY`). Requests to `localhost`/`127.0.0.1` never go through a proxy.
- `cli_routing_mtplx` / `cli_routing_lmstudio` can override `model`, `effort` or `pnp_model` per kind, but most Macs hold one model at a time, so one model for every kind is the default.

How a local run differs from a Claude run:

- The local model gets the unit inline (and the whole paper for `READ`, the candidates for `LINK`, and the unit-schemas section for its kind), the compact rubric as its system prompt, and exactly two tools: `lookup` (ontology ids) and `build_answer` (writes the draft and runs `helper.py build-answer`). It cannot run commands, read files, or reach the desk.
- The runner renews the lease before each request to the model (`helper.py beat`, which does nothing when the lease is fresh) and caps a single request at 14 minutes, so the 20-minute lease cannot run out mid-answer. The per-unit time limit defaults to 40 minutes (`--timeout`).
- Everything else is the same: zero-token fast paths, the runner's own rebuild and check, one repair turn on a refusal, the paced desk wrappers, STOP / 410 handling. Token counts are logged; cost is logged as $0.

Before you rely on it:

- **Context:** `READ` papers run up to about 15k tokens, plus the rubric and tool turns. Give the model at least 32k of context, 64k for `READ`. LM Studio often loads models with a small default context, so set it when loading.
- **Memory:** MTPLX's Qwen 3.8 27B packs need a Mac with 32 GB or more (Optimized Quality: 36 GB); Qwen 3.5 4B/9B run in 16 GB but are much weaker readers.
- **Accuracy depends on the effort level.** [Qwen4 35B-A3B on LM Studio](docs/RESULTS.md#local-model-qwen4-35b-a3b-on-lm-studio-2026-12-07) matched Sonnet medium on the offline kits at `xhigh`, but at its default `high` it made 5 wrong `READ` claims of 33. `VERIFY` and `READ` stop paying below 0.80. Use `xhigh` for that model, and for any other local model, start with `EXTRACT` and `REVIEW` at `--level warmup`. Keep `archive_for_eval` on, and compare the archived answers with a Claude baseline (`benchmark.py diff-eval`) before running `VERIFY` or `READ` locally.
- Tool calling needs a model trained for it (Qwen 3.x, Gemma, Llama 3.x, Mistral). If a model writes the draft as text instead of calling `build_answer`, the runner checks that text as the draft, and nudges the model up to twice before giving the unit back.

---

## Status and credit

```bash
python3 scripts/helper.py stats                 # local run summary from state/run_log.jsonl
cd rare-diseases && tools/rare.sh key           # prints only the 4-hex tag, never your secret key
cd rare-diseases && tools/rare.sh claim         # optional: link your key to a GitHub handle
```

---

## How it saves tokens

Working Rare Diseases Map units naively with an LLM agent burns tokens on loading 5.6 MB of ontology tables into context, repeated round trips to compute UTF-8 byte offsets (`rare.sh span`), cold-starting a full system prompt for every short passage, and unchecked mistakes on high-dispute rules (doses in spans, `loss_of_function` guessed from bare mutation classes) that lower leaderboard `trust`. This repo removes those costs without cutting corners on accuracy.

**Zero-token local helper (`scripts/helper.py`), shared by both models:**

- `lookup` searches `rare-diseases/data/release.*.jsonl` without loading the tables into context: several names per call, hits marked `approximate` for interchangeable words (cancer/carcinoma, tumor/neoplasm, disorder/disease) or near-identical spelling, and a clear `NONE` when nothing is close.
- `build-answer` resolves quotes to exact UTF-8 byte spans and runs `rare.sh check` in one command. It also:
  - blocks any dose in a quoted span, direction quote, VERIFY quote/population or READ quote (`--allow-dose` only for a person-checked false positive), and warns on bare-mutation `direction` claims;
  - checks LINK ids the way the verifier does: current id, a prefix the EXPECT kind allows, and a mention that is its label or a listed synonym (`link-candidates` lists them);
  - maps a quote that differs from the passage only in curly quotes, dashes or spaces to the passage's exact bytes, with a NOTE.
- `check-trivial` answers an `EXTRACT` unit with zero tokens, strictly when it has zero legal subjects or zero legal objects.
- `next`, `beat`, `submit` and `release` are paced desk wrappers. They keep every desk request ≥3.5 s apart across processes (join.txt: at most one every 3 s), release `hypothesize` units, renew a lease only when about 5 minutes have passed since the last renewal, resend on 429/5xx, and log the real outcome to `state/run_log.jsonl`.
- `check-upstream` detects rule drift against `scripts/upstream_pin.json` (`rare.sh` and optionally `join.txt` SHA-256).

**Headless runner (`scripts/run_raredx_cli.py`), Claude, Gemini or a local model:**

- Pulls units in Python (zero tokens) and stops if `rare.sh` no longer matches the pinned rules.
- Recovers stale held units at startup and releases unsupported `hypothesize` units.
- Answers exact-match LINK units and trivially empty EXTRACT units with zero tokens, and routes the rest by kind.
- Rebuilds and checks every answer itself before sending, and runs one cached repair turn on a refusal.
- Keeps the unit (instead of releasing it) when the desk is down, and logs exact token usage per unit.
- `--archive --archive-tag <tag>` saves each unit to `state/eval_archive/<tag>/` for offline replay.

**Micro-batched workflow (`scripts/run_raredx_workflow.py`), Antigravity only:**

- Runs 3 short units (`EXTRACT`, `REVIEW`, `VERIFY`) per fresh agent (`batch_size=3`) so prefix caching spreads the cold start.
- Forces `batch_size=1` and requires an explicit `pnp_model` whenever `READ` (a full PMC paper) is included.
- Loads the canonical compact rubric (`.agents/skills/raredx-worker/references/compact-rubric.md`), submits via `helper.py submit`, handles `410` (withdrawn) vs. `120` (`STOPPED`), and reports run totals from `state/run_log.jsonl`.

---

## Measured results

Short version below; the full write-ups, tables and limits are in [docs/RESULTS.md](docs/RESULTS.md).

**Current workflow (hub version 2, og claim tasks), offline kit, 10 Dec 2026:**

| Reader | Score (10 tasks) | Median / max per task | Cost for 10 tasks |
|---|---|---|---|
| Sonnet 5.5 medium, current reader (#16, 2 runs) | 10/10 both | 5 s / 6 s | $0.045–0.08 (39K tokens) |
| Sonnet 5.5 medium, before #16 (4 runs) | 8–9/10 | 7 s / 9 s | $0.22–0.58 (405K tokens) |
| Plain Sonnet 5.5 medium agent, no workflow (2 runs) | 9.5/10 both | ~12 s | $0.48–0.49 (1.4–2.5M tokens) |
| Qwen4 35B-A3B, LM Studio, `xhigh` (before #16) | 9/10 | 19 s / 88 s | $0 |

The current reader runs with its own short system prompt outside the repo (no Claude Code prompt, no CLAUDE.md), which cut tokens about 10x. The rubric also gained clearer `stated_differently` and hypothesis lines, written against this kit's own misses, so part of the score gain comes from that. The plain agent got the rd rules, the claim schema and og, and nothing else. It lost half a point in both runs for answering the passage that tries to instruct the reader, where it should have given it back.

Before #16, all runs finished far inside rd's 10-minute lease, gave back the passage that tries to instruct the reader, and kept the dose out. Both missed one hypothesis passage. Qwen over-claimed `causes`, and Sonnet answered `stated_differently`. These are 10 short synthetic tasks: see [the write-up](docs/RESULTS.md#og-claim-kit-qwen4-xhigh-vs-sonnet-55-medium-2026-12-10).

### Earlier tests (retired rare.sh desk, 3–7 Dec 2026)

These measured the old desk's unit kinds. They still show how the models and effort levels compare.

| Test | Result |
|---|---|
| [Gemini, live units](docs/RESULTS.md#gemini-measured-on-live-units) | Micro-batching (`batch_size=3`) cut cost per unit by 41% against one unit per agent on Gemini 4 Neon Medium. Cost per *agreed* unit fell 40% ($0.3053 → $0.1836), with settled `trust` 0.75 (97th percentile). |
| [Claude, routing (17 offline units)](docs/RESULTS.md#claude-offline-token-test-2026-12-03) | The zero-token fast paths and Haiku for LINK cut Sonnet-medium cost by 27% with no loss in accuracy. Sonnet high everywhere cost 42% more and Opus everywhere 120% more, for at most half a unit more correct. |
| [Claude, this workflow vs. plain Sonnet + join.txt](docs/RESULTS.md#claude-this-workflow-vs-plain-sonnet-with-only-jointxt-2026-12-03) | Same 17 units on a local fake desk: half the cost ($0.45 vs. $0.90) and 81% fewer tokens, 17 of 17 correct after the READ rubric fix, and no desk 429s. |
| [READ model test (8 papers)](docs/RESULTS.md#read-model-test-2026-12-03) | Sonnet medium with the rubric's QUESTIONS line got 24 of 24 QUESTION pairs with no wrong claims, at a third of Opus's cost. Opus finds about twice as many claims; Haiku is not safe for READ. |
| [Local model: Qwen4 35B-A3B on LM Studio](docs/RESULTS.md#local-model-qwen4-35b-a3b-on-lm-studio-2026-12-07) | Same two kits on an M1 Max, $0. At `xhigh`: 17/17 units, 12/12 READ QUESTION pairs, 0 wrong claims, matching Sonnet medium, but about 20× slower (56 min for 17 units, 6 min per paper). At its default `high` it made 5 wrong READ claims of 33. |

All Claude and local-model tests were offline fixtures, not desk units: treat them as a guide and confirm on live units (keep `archive_for_eval` on and compare archived units).

---

## Measuring your own runs

Cached input tokens cost about 5% of uncached input and output tokens about 5×, so raw token totals mislead. `scripts/benchmark.py` reports **Cost-Weighted Token Units** (`WTU = uncached_input + 0.05 * cache_read + 5.0 * output`) and approximate API-equivalent USD.

**Headless runs** (`claude` or `agy`; Claude rows also carry Claude Code's own `cost_usd`):

```bash
python3 scripts/benchmark.py tokens --run-log state/run_log.jsonl --label cli
python3 scripts/benchmark.py tokens --run-log state/run_log.jsonl --model-filter claude-sonnet-5-5 --label sonnet
```

**Antigravity workflow runs**, from the `run_workflow` task logs:

```bash
python3 scripts/benchmark.py tokens \
  --task-log ~/.gemini/antigravity/brain/<conv-id>/.system_generated/tasks/task-221.log \
  --label baseline-b1 --save baseline.report.json
python3 scripts/benchmark.py tokens \
  --task-log ~/.gemini/antigravity/brain/<conv-id>/.system_generated/tasks/task-381.log \
  --label microbatch-b3 --save candidate.report.json
python3 scripts/benchmark.py compare baseline.report.json candidate.report.json
```

`--task-log` can be repeated. Pass each arm's *own* settled leaderboard `--trust` to compare cost per agreed unit, rather than one constant for both.

### Offline A/B replay

A regression check before changing the model, effort or rubric on your live key:

1. Archive a baseline batch locally (gitignored) during a live run:
   ```bash
   python3 scripts/run_raredx_cli.py --max-units 15 --archive --archive-tag baseline
   # writes state/eval_archive/baseline/<unit_id>.json
   ```
2. Replay those units **offline** with a candidate (needs `claude` or `agy`; never contacts the desk):
   ```bash
   python3 scripts/benchmark.py replay state/eval_archive/baseline \
     --out-tag sonnet-low --backend claude --model sonnet --effort low
   python3 scripts/benchmark.py replay state/eval_archive/baseline \
     --out-tag neon-low --backend agy --model gemini-4-neon --effort low
   ```
3. Diff baseline vs. candidate answers:
   ```bash
   python3 scripts/benchmark.py diff-eval state/eval_archive/baseline state/eval_archive/sonnet-low --verbose
   ```

`diff-eval` measures agreement with your own baseline, not ground-truth accuracy.

---

## Development

Offline unit tests (Python 3 standard library only):

```bash
python3 -m unittest discover -s tests -v
```

| File | What it is |
|---|---|
| [AGENTS.md](./AGENTS.md) | Always-on workspace rules: consent gate, untrusted data, STOP/410, secrets, pacing, no doses. `CLAUDE.md` imports it. |
| [WORKFLOW.md](./WORKFLOW.md) | Directory layout and a short runbook. |
| [.agents/skills/raredx-worker/SKILL.md](./.agents/skills/raredx-worker/SKILL.md) | The worker procedure, with the compact rubric and full unit schemas under `references/`. |
| [state/config.example.json](./state/config.example.json) | Config template, including the Claude (`cli_routing`) and Gemini (`cli_routing_agy`) routes. |
| [docs/RESULTS.md](./docs/RESULTS.md) | Full test write-ups. |

## License

Apache License 2.0 — see [LICENSE](./LICENSE).
