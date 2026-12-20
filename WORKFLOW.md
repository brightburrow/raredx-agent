# Rare Diseases Map (OpenGoat hub `rd`) — Runbook

A self-contained, model-switch-safe workspace for contributing `claim`, `recheck`, `paper` and `counter` tasks to the Rare Diseases hub on OpenGoat.

## Directory Layout

- `AGENTS.md` — always-on workspace rules, loaded by Antigravity and by Claude Code through `CLAUDE.md`.
- `CLAUDE.md`, `.claude/settings.json`, `.claude/skills/raredx-worker` — Claude Code entry points: imports `AGENTS.md`, permission rules, and the shared skill.
- `.agents/skills/raredx-worker/` — the by-hand procedure (`SKILL.md`). User-local rubrics live in gitignored `state/rubrics/` (`claim-rubric.md`, `paper-rubric.md`, `counter-rubric.md`; seed starters from local schema copies `scripts/og_*.py` + live `og doctrine --hub rd` with `python3 scripts/helper.py init-rubric`). `references/compact-rubric.md` and `unit-schemas.md` belong to the retired desk.
- `scripts/run_og_claims.py` — the multi-kind runner (`claim`, `recheck`, `paper`, `counter`; gives `hunt` back). Readers: Claude (`claude -p`, `scripts/claude_cli.py`), Gemini (`agy -p`, `scripts/agy_cli.py`, default `gemini-4-hydrogen` medium; or optional Gemini Web handoff `gemini-handoff`, `scripts/gemini_handoff_cli.py`), or a local server (LM Studio, MTPLX; `scripts/local_llm.py`). Each reader runs outside the repo with no tools.
- `scripts/helper.py`, `scripts/ontology_tables.py` — paced, logged og commands (`og-get`, `og-held`, `og-next`, `og-take`, `og-show`, `og-build`, `og-check`, `og-submit`, `og-drop`, `og-status`), `init-rubric`, `sync-tables` (caches HGNC/HPO/MONDO/ORPHA/GO names & definitions in gitignored `state/tables/`), `check-og`, `stats`.
- `scripts/og_desk.py` — runs `og --json`, maps its exit codes, ends the run on og's stop answers.
- `scripts/og_kinds.py`, `scripts/og_claim.py`, `scripts/og_paper.py`, `scripts/og_counter.py` — supported kinds, answer schemas, prompt views, and answer builders (quotes to UTF-8 byte offsets, rd rules, dose guard).
- `scripts/run_raredx_workflow.py` — Antigravity app `run_workflow` script: batches of up to 3 tasks (`kinds="all"` by default) per fresh agent on the selected model.
- `scripts/dashboard.py` + `scripts/dashboard.html` — local page (127.0.0.1 only) to start and stop the runner on any backend, kind subset, model and effort, and see each task's tokens and cost.
- `scripts/og_kit.py`, `scripts/fake_og.py`, `kit/og_claims/`, `kit/og_kinds/` — the offline kit (`run`, `run --kinds`, `plain`, `score`).
- `scripts/upstream_pin.json` — the og version and rd rules version a person last checked.
- `state/config.example.json` — template; copy to `state/config.json` (gitignored).
- `state/run_log.jsonl`, `state/og/` — local run log and held tasks (gitignored).
- Retired with the old desk, kept only for their unit tests: `scripts/run_raredx_cli.py`, `scripts/benchmark.py replay`, the unit commands in `helper.py`.

## How to Run

1. Install og, sign in and attach rd (README "Setup"), then `python3 scripts/helper.py check-og`.
2. Give consent and a task limit once, in `state/config.json` (`owner_approved`, `max_units_per_run`).
3. Pick one:
   - **Headless, fewest tokens:** `python3 scripts/run_og_claims.py --max-units 5` (Claude), `--backend agy` or `--backend gemini-handoff` (Gemini), `--backend lmstudio` or `--backend mtplx` (local). Add `--detach` for a long run, so closing the terminal or remote connection does not stop it; `--stop` ends it after the task in hand.
   - **Dashboard:** `python3 scripts/dashboard.py --open`.
   - **Antigravity app:** select the model, then *"Run `scripts/run_raredx_workflow.py` with `max_units=6`, `batch_size=3`, and `pnp_model="gemini-4-hydrogen-medium"`."*
   - **Interactively, one task at a time:** *"Work 3 claim tasks with the raredx-worker skill."*
4. Before changing your model, effort, or private rubric in `state/rubrics/`: run `python3 scripts/og_kit.py run --backend <b>` offline to verify your setup.

## Checking Status & Credit

```bash
python3 scripts/helper.py og-status     # tier, leases, hand-ins, any switch that is off
python3 scripts/helper.py og-held       # held tasks (local files only)
python3 scripts/helper.py stats         # local summary from state/run_log.jsonl
og points                               # your standing
```
