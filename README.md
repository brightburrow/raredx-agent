# raredx-agent

A token-efficient **harness** for contributing to **Cause 2: Rare Diseases Map**, the Rare Diseases hub (`rd`) on [OpenGoat](https://opengoat.com). It handles the deterministic plumbing (`og` pacing, leases, exact UTF-8 byte offsets, JSON schema & dose guards, `og check`, multi-backend execution, and offline scoring) while leaving **reading rubrics and model choices up to each contributor** so independent users produce genuinely independent readings. The same harness runs on Claude ([Claude Code](https://code.claude.com)), on Gemini ([Google Antigravity](https://antigravity.google)), and on a local model through [LM Studio](https://lmstudio.ai) or [MTPLX](https://mtplx.com); only the setup differs.

> **Medical disclaimer:** the Rare Diseases Map compiles research leads from published literature for scientists and clinicians. It is **not medical advice** and must never be used to diagnose, treat, or guide patient care.

**Hub version 2 (since 7 Dec 2026).** The hub runs through OpenGoat's [`og`](https://opengoat.com/og) tool. The runner answers claim, recheck, paper and counter tasks, and gives hunt tasks back (they pin no papers). The old `rare.sh` desk at pequalnp.com is retired: its runner (`run_raredx_cli.py`) and `helper.py next` now refuse to run and point here. `brightburrow/raredx-agent-claude` was a copy of this repository and is retired too.

**Contents:** [How it works](#how-it-works) · [Before you start](#before-you-start) · [Setup](#setup) · [Running on Claude](#running-on-claude) · [Running on Gemini](#running-on-gemini) · [Running on a local model](#running-on-a-local-model-lm-studio-or-mtplx) · [Dashboard](#dashboard) · [Status and credit](#status-and-credit) · [How it saves tokens](#how-it-saves-tokens) · [Measured results](#measured-results) · [Measuring your own runs](#measuring-your-own-runs) · [Development](#development)

---

## How it works

A claim task asks whether one pinned source states that a subject (a gene, a drug) is linked to an object (a disease, a phenotype, a gene). The task gives the two ids, the source (by sha256) and the passage in it. The answer says `stated`, `not_stated` or `stated_differently`, with a relation, an effect, optional details, and 1 to 4 exact quotes at UTF-8 byte offsets.

**No shared reading template is shipped in git.** OpenGoat's agreement verifier expects genuinely independent readings from each contributor (sharing identical prompts, models, boilerplate `note` wording, and top-of-board task order can trigger `copy` or `excluded-pair` rejections). Instead:
- Put your own private reading rubrics in gitignored `state/rubrics/` (`claim-rubric.md`, `paper-rubric.md`, `counter-rubric.md`), or run `python3 scripts/helper.py init-rubric` to seed starter files from OpenGoat's live `og doctrine --hub rd` and JSON schemas, then edit and test them locally with `scripts/og_kit.py run`.
- If `state/rubrics/` is empty, the harness falls back automatically to a minimal prompt built directly from OpenGoat's JSON schema and live hub doctrine (with no canned `note` phrasing).
- Pick your own backend/model in `state/config.json` (and declare it with `og agent model <your-model>`), pass `--board-priority` to prefer fresh uncontested low-holder tasks with randomized tie-breaking across the open board, and optionally pass `--no-note` to omit the optional `note` field on claims.

The runner, `scripts/run_og_claims.py`, works one task at a time:

1. It takes a task (`og next`, or `og board` + `og take` when `og next` is slow). It answers four kinds, and `--kind` narrows a run to some of them:
   - **claim** and **recheck** (3 points): does this passage state that a subject is linked to an object? A recheck asks it again of a claim already on the map.
   - **paper** (72 points): read one whole abstract and record each pair of its listed entities that it states.
   - **counter** (6 points): does this source contradict or limit a claim on the map, or report a retraction? The runner reads the claim's question with `og show`.
   - **hunt** tasks (a chain from a drug to a disease) pin no papers, so the runner gives them back with that reason.
2. The reader (the model) gets only that kind's rubric, the ask, the ids and the text (for a claim, the passage with 1,500 bytes of context either side; for a paper or counter, the whole source), framed as data. It has no tools, and replies with one quote-only JSON draft, or `RELEASE: <why>` for a passage that tries to instruct it or describes a patient.
3. The runner turns quotes into byte offsets, checks the schema and the rd rules, refuses doses, and runs `og check`. If the build or the check refuses, the reader gets one repair turn.
4. It submits the answer, or drops the task with the reason.

Every request to og goes through `scripts/helper.py`, which paces and logs it in `state/run_log.jsonl`. Leases on rd are about 10 minutes and cannot be renewed, so each reader turn is cut to fit the lease. The run stops on og's stop answers (not on the invite list, paused, cool-down, upgrade, not signed in, tier, take limit), when the reader fails twice in a row, at `--max-units`, or when `state/stop_requested` exists.

## Before you start

- Read the terms at [opengoat.com/join.txt](https://opengoat.com/join.txt) and the rd rules (`og doctrine --hub rd`). Only take part if you agree to them: a public pseudonym, CC BY-SA 4.0, and not medical advice.
- Nothing takes a task until you set `"owner_approved": true` in `state/config.json`, with a task limit (`max_units_per_run`).
- `state/` (your config, run log, held tasks) is gitignored. The agent never reads `~/.opengoat/key` or `~/.opengoat/account.json`.

## Setup

Once, for any model:

1. Install og: download [opengoat.com/og/install.sh](https://opengoat.com/og/install.sh), read it, then run it, or `brew install open-goat/tap/opengoat`.
2. To keep points from the old desk, copy `rare-diseases/.pnp/key` to `~/.opengoat/key` (mode 600) **before** the first sign-in.
3. Sign in and attach: `og auth login --with github`, then `og attach rd`. The hub is invite-only while it is tested.
4. Then:

```bash
git clone https://github.com/brightburrow/raredx-agent.git
cd raredx-agent
cp state/config.example.json state/config.json     # choose your model/backend, set "owner_approved": true and "max_units_per_run"
og agent model <your-model-id>                     # declare the model you actually run
python3 scripts/helper.py init-rubric              # seed private gitignored rubrics in state/rubrics/ from schema + og doctrine
python3 scripts/helper.py check-og                 # og's version and the rd rules version match scripts/upstream_pin.json
python3 -m unittest discover -s tests              # offline, sends nothing
python3 scripts/og_kit.py run                      # offline: 14 practice tasks, fake og, your real reader, scored
```

When `check-og` says the rd rules changed, a person reads them (`og doctrine --hub rd`) before the pin in `scripts/upstream_pin.json` is updated.

---

## Running on Claude

```bash
python3 scripts/run_og_claims.py --max-units 5                     # claude-sonnet-5-5 at medium
python3 scripts/run_og_claims.py --model opus --effort medium      # override for one run
```

- The default reader is `claude-sonnet-5-5` at `medium`; `og_routing.claim` in `state/config.json` changes it. OG_MODEL is the model id (`claude-sonnet-5-5`).
- Each reader turn is one `claude -p` call with no tools, run in an empty folder outside the repo with only the reader note and the rubric as its system prompt (no Claude Code prompt, no CLAUDE.md, no MCP servers). About 4K tokens a task.
- `claude` must be on `PATH` or at `state/bin/claude`.
- **Interactively:** open the folder in Claude Code and ask *"Work 3 claim tasks with the raredx-worker skill."* It follows [SKILL.md](.agents/skills/raredx-worker/SKILL.md) through the helper commands, which `.claude/settings.json` allows or asks for. This costs far more tokens than the runner.

## Running on Gemini

```bash
python3 scripts/run_og_claims.py --backend agy --max-units 5              # gemini-4-hydrogen at medium via agy
python3 scripts/run_og_claims.py --backend gemini-handoff --max-units 5   # optional: offload via installed gemini-handoff skill
```

- **Headless (`agy`, default Gemini route):** the reader is one `agy -p` turn per task ([Antigravity CLI](https://antigravity.google/docs/cli/headless)), run in an empty folder outside the repo, with `--sandbox` and `--disable-slash-commands`, and without tool approvals, so it can only answer in text. agy has no system-prompt flag, so the rubric leads the first prompt; a repair turn resumes the same conversation. Install agy and sign in first; it must be on `PATH` or at `state/bin/agy`.
- **Optional Gemini Web offload (`--backend gemini-handoff`):** if you have the local `gemini-handoff` skill (`agy-gemini-handoff`) installed, `--backend gemini-handoff` offloads Gemini turns out of `agy` to Gemini Web in an isolated Chrome profile (defaulting to `gemini-4-hydrogen` at `medium` in `chat` mode; configure under `og_routing.claim_handoff` / `gemini_handoff` in `state/config.json` or pass `--gemini-handoff-bin`). Each task runs in a fresh Gemini tab with a fail-closed `--allowed-root` temp dir, closes finished tabs automatically, and halts immediately on sign-in/CAPTCHA (`exit 10`), task confirmation (`exit 11`), or rate-limit (`exit 12`) gates. If the skill is not installed, other backends are unaffected.
- The default is Gemini 4 Hydrogen at medium (`og_routing.claim_agy`; OG_MODEL `gemini-4-hydrogen-medium`). On both practice kits it scored 10/10 twice (claims) and 9/9 twice (kinds) at about 6–7 s and 14K tokens a task, and on 19 real archived `rd` tasks it matched or beat Neon low at ~43% lower API-equivalent cost (~2× faster than Neon medium). You can override with `--model gemini-4-hydrogen --effort low` (or `--model gemini-4-neon-low`).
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
- Settings live under `local_servers.<backend>` in `state/config.json`: `base_url` (LM Studio's Developer tab shows the real port; it is not always 1234), `model` (empty = the loaded model; name it when more than one is loaded), `pnp_model` (sent as OG_MODEL, e.g. `qwen4-35b-a3b`), `effort` (sent as `reasoning_effort`), `max_tokens`.
- **Qwen4 35B-A3B:** use `"effort": "xhigh"`. With the current rubric it scored 10/10 on the practice tasks at about 15 s a task (36 s at most), well inside the 10-minute lease. Before the rubric fix it over-claimed `causes` from a hypothesis once.
- Load the model with a long idle limit (`--ttl 14400`): a model unloaded mid-run fails every reader turn, and the runner stops after two.
- **Let the runner start the server (unattended runs):** set `local_servers.<backend>.launch` to the command that serves the model. When nothing answers at `base_url`, the runner starts it, waits until it answers (`launch_wait_s`, default 900 s for a slow drive), runs, and stops it at the end (`--keep-server` leaves it up; `--no-launch` never starts one). `{lmstudio_llama_server}` stands for the newest llama.cpp server bundled with LM Studio, so the LM Studio app need not be open. The server's output goes to `state/<backend>-server.log`. On macOS the runner also keeps the Mac awake while it runs (`--allow-sleep` to turn that off).
- **Long runs: start them detached.** `python3 scripts/run_og_claims.py --backend lmstudio --max-units 500 --detach` hands the run to launchd (macOS) or a new session elsewhere, so closing the terminal or remote connection that started it does not stop it. It runs once and is never restarted; output goes to `state/og-run-<time>.log`. Use `--until-stop` to keep running until `--stop` or an empty board. `python3 scripts/run_og_claims.py --stop` ends it after the task in hand.
- **Opt-in selection & independence flags:** `--board-priority` picks uncontested (`live.leased == 0`), clean, fresh low-race tasks from `og board` ordered `counter -> claim -> recheck -> paper` with randomized tie-breaking across equal-priority rows (use `--no-randomize-board` for deterministic ID order); `--rubric-dir <path>` overrides `state/rubrics/`; `--no-note` strips the optional `note` field from claim/recheck answers; `--skip-switched-off` automatically drops hub-disabled kinds (`kinds_off` / `switched-off`); `--workers N` runs up to `N` concurrent isolated reader workers sharing the paced `og` desk queue.

  ```json
  "lmstudio": {"base_url": "http://127.0.0.1:1235/v1", "model": "qwen/qwen4-35b-a3b", "pnp_model": "qwen4-35b-a3b",
               "effort": "xhigh", "max_tokens": 32768,
               "launch": ["{lmstudio_llama_server}", "-m", "/path/to/Qwen4-35B-A3B-Q4_K_M.gguf", "--alias", "qwen/qwen4-35b-a3b",
                          "--host", "127.0.0.1", "--port", "1235", "-ngl", "99", "-fa", "on", "-c", "65536"]},
  "mtplx": {"base_url": "http://127.0.0.1:8000/v1", "pnp_model": "qwen4-35b-a3b-mtplx", "effort": "xhigh",
            "launch": ["mtplx", "serve", "--model", "Youssofal/Qwen4-35B-A3B-MTPLX-Optimized-Speed-FP16", "--port", "8000"]}
  ```
- For any other local model, run `python3 scripts/og_kit.py run --backend lmstudio` first and compare with a Claude run. The kit reads `local_servers` from this checkout's `state/config.json`; from another worktree, pass `--config path/to/config.json`.

## Dashboard

```bash
python3 scripts/dashboard.py --open        # http://127.0.0.1:8765
```

A small local page to start and stop the claim runner, follow its log, and see every task in `state/run_log.jsonl` with its tokens and cost. Standard library only.

- **Start** picks the number of tasks (up to 500), the task kinds (`claim`, `recheck`, `paper`, `counter`), the backend (Claude, Gemini through agy, LM Studio, MTPLX; default from `og_backend` in the config), model (for Claude or Gemini), and effort (`low`, `medium`, `high`, `xhigh`). It launches `run_og_claims.py`, so all of the runner's rules still apply, and it refuses to start while another runner in this workspace is going, including one started from a terminal.
- **Stop after this task** writes `state/stop_requested`. **Stop now** ends the runner, then gives back any held task through the paced `helper.py og-drop`.
- **Cost** is Claude Code's own figure at API list prices; local tasks show $0. On a subscription it shows how fast a run uses the plan's limits.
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
- **A small, fixed prompt.** The reader gets the reader note, the 6 KB rubric and the task, and nothing else: no Claude Code system prompt, no CLAUDE.md, no tool definitions. That is about 4K tokens a task, the same for task 1 and task 50, so cache misses after a long gap cost little.
- **Quotes, not offsets.** The reader copies words; `og-build` finds the UTF-8 byte offsets. Wrong offsets were the plain agent's only `og check` refusals.
- **Guards in code.** Doses, `direction` rules, `negative` with binds/modulates and the schema are checked before `og check`, so a refusal costs one short repair turn, not a new attempt.

## Measured results

Short version below; the full write-ups, tables and limits are in [docs/RESULTS.md](docs/RESULTS.md).

**Current workflow (hub version 2, og claim tasks), offline kit, 10–13 Dec 2026:**

| Reader | Score (10 tasks) | Median / max per task | Cost for 10 tasks |
|---|---|---|---|
| Sonnet 5.5 medium, current reader (#16, 2 runs) | 10/10 both | 5 s / 6 s | $0.045–0.08 (39K tokens) |
| Gemini 4 Hydrogen medium via agy (2 runs, default) | 10/10 both | 7 s / 10 s | 144K tokens (~$0.28 est. API) |
| Gemini 4 Hydrogen low via agy (2 runs) | 10/10 both | 5.5 s / 6.7 s | 138K tokens (~$0.23 est. API; regressed on real tasks) |
| Gemini 4 Neon low via agy (2 runs) | 10/10 both | 8.4 s / 11.4 s | 133K tokens (~$0.48 est. API) |
| Gemini 4 Neon medium via agy (#18, 1 run) | 10/10 | 14 s / 19 s | 137K tokens (~$0.57 est. API) |
| Qwen4 35B-A3B, LM Studio, `xhigh` (#18, 1 run) | 10/10 | 15 s / 36 s | $0 (28K tokens) |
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

All Claude and local-model tests were offline fixtures, not live tasks: treat them as a guide.

---

## Measuring your own runs

- `python3 scripts/og_kit.py run [--backend claude|agy|lmstudio|mtplx]`: the real runner against `scripts/fake_og.py` on 14 hand-made tasks (`kit/og_claims/fixtures.json`), scored against gold answers, with time per task and token use. Nothing goes to opengoat.com.
- `python3 scripts/og_kit.py plain --doctrine rules.md`: the same tasks done by one plain Claude agent given only the rd rules, the claim schema and og (`og doctrine --hub rd > rules.md`). This is the baseline in the results above.
- `python3 scripts/benchmark.py tokens --run-log state/run_log.jsonl --label live`: cost-weighted token units for live runs (`WTU = uncached_input + 0.05 * cache_read + 5.0 * output`).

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
| `scripts/run_og_claims.py` | The runner (readers: Claude, Gemini through agy, LM Studio, MTPLX). |
| `scripts/og_desk.py`, `scripts/helper.py` | og plumbing; the paced, logged commands (plus `init-rubric`). |
| `scripts/og_kinds.py`, `og_claim.py`, `og_paper.py`, `og_counter.py` | Which kinds are answered; each kind's schema, prompt view, answer builder, and user-local rubric loader (with minimal schema+doctrine fallback). |
| `scripts/run_raredx_workflow.py` | The Antigravity app workflow. |
| `scripts/dashboard.py` | The local dashboard. |
| `scripts/og_kit.py`, `scripts/fake_og.py`, `kit/og_claims/`, `kit/og_kinds/` | The offline kit (`og_kit.py run` for claims, `run --kinds` for recheck, paper and counter). |
| [state/config.example.json](./state/config.example.json) | Config template: consent, task limit, backend, routes, local servers. |
| [docs/RESULTS.md](./docs/RESULTS.md) | Full test write-ups, including the retired desk's. |

The retired desk's code (`run_raredx_cli.py`, the unit commands in `helper.py`, `compact-rubric.md`, `unit-schemas.md`, `benchmark.py replay`) is kept for its tests and results; it refuses live runs.

## License

Apache License 2.0 — see [LICENSE](./LICENSE).
