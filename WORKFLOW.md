# Rare Diseases Map (`pequalnp.com/rd`) — Persistent Agent Workflow

This folder is a self-contained, model-switch-safe workspace for contributing to Cause 2 on [pequalnp.com/rd](https://pequalnp.com/rd).

## Hub version 2 (since 7 Dec 2026)

`rare.sh` and the pequalnp.com desk are retired. Claim tasks on the `rd` hub run through OpenGoat's `og`:

- `scripts/og_desk.py` — runs `og --json` (paced, exit codes mapped, og's stop answers end the run).
- `scripts/og_claim.py` — the claim answer schema, the prompt view and the answer builder (quotes to UTF-8 byte offsets, rd rules, dose guard).
- `scripts/helper.py og-next / og-show / og-build / og-check / og-submit / og-drop / og-status / check-og` — the paced, logged commands.
- `scripts/run_og_claims.py` — the headless claim runner (Claude, MTPLX or LM Studio).
- `scripts/og_kit.py` + `scripts/fake_og.py` + `kit/og_claims/fixtures.json` — the offline kit: the real runner against a fake og, scored against gold answers.
- `.agents/skills/raredx-worker/references/claim-rubric.md` — the claim rules the reader gets.

Everything below describes the retired desk.

## Directory Layout

- `AGENTS.md` — Always-on workspace rules automatically loaded by Antigravity, and by Claude Code through `CLAUDE.md` (survives model switches and new chats).
- `CLAUDE.md`, `.claude/settings.json`, `.claude/skills/raredx-worker` — Claude Code entry points: imports `AGENTS.md`, permission rules (helper allowed, `.pnp/key` denied, linking commands ask), and the same skill.
- `.agents/skills/raredx-worker/` — Step-by-step SOP (`SKILL.md`), canonical compact rubric (`references/compact-rubric.md`), and full unit schema/trap reference (`references/unit-schemas.md`).
- `scripts/helper.py` — Zero-token local Python utility: fast local CLI ontology search, zero-token `check-trivial`, 1-shot UTF-8 byte-span resolution + blocking dose check + direction guardrail + LINK label/synonym check + `rare.sh check`, paced desk wrappers (`next`, `beat`, `submit`, `release`: one request per >=3.5 s across processes, lease expiry tracked in `state/leases.json`), `show`/`paper`, `link-candidates`, `clean-orphans`, and `check-upstream` (pinned in `scripts/upstream_pin.json`).
- `scripts/run_raredx_workflow.py` — Antigravity App `run_workflow` script: micro-batches 3 short units (`EXTRACT`/`REVIEW`/`VERIFY`) per fresh agent (forces `batch_size=1` and explicit `pnp_model` for `READ`), loads `compact-rubric.md`, submits via `helper.py submit`, and reports ground-truth outcomes from `state/run_log.jsonl`.
- `scripts/run_raredx_cli.py` — Headless runner for Claude Code (`claude -p`), Antigravity (`agy -p`), or a local model server (MTPLX or LM Studio, through `scripts/local_llm.py`), chosen by `cli_backend` in `state/config.json` or `--backend`: pulls units in Python (0 tokens), stops on upstream rule drift, recovers stale held units and auto-releases `hypothesize` units, answers exact LINK matches and trivially empty EXTRACT units with zero tokens, routes the rest by kind, rebuilds/checks every answer itself, runs one cached repair turn on a refusal, and logs exact token usage per unit.
- `scripts/dashboard.py` + `scripts/dashboard.html` — Local web page (127.0.0.1 only, standard library) to start/stop `run_raredx_cli.py`, follow its log, and see each unit's tokens and cost from `state/run_log.jsonl`. It sends no desk request itself; "Stop after this unit" uses `state/stop_requested`.
- `scripts/benchmark.py` — Measures exact Cost-Weighted Token Units (`WTU`) and approximate API-equivalent USD from Antigravity `transcript.jsonl`, `task-*.log`, or `state/run_log.jsonl`, compares runs, replays archived units offline (`replay`), and diffs baseline vs. candidate answers (`diff-eval`).
- `state/config.example.json` — Template configuration; copy to `state/config.json` (gitignored) for your local consent flags, unit limit, `batch_size`, `PNP_MODEL`, and `PNP_LINK`.
- `state/run_log.jsonl` — Local (gitignored) append-only record of all submitted/released/withdrawn units across sessions and model changes.
- `rare-diseases/` — Local (gitignored) clean clone of `https://github.com/open-goat/rare-diseases` (untouched except `.pnp/` written by `tools/rare.sh`).

## One-Time Unattended Sandbox Permissions (Antigravity App)

Keep the Terminal Sandbox **ON** and allow only the hosts listed in the README's [Antigravity project and network rules](./README.md#antigravity-project-and-network-rules).

## How to Run (Survives Switching Models)

1. **Open your `raredx-agent` folder as your active workspace** in Antigravity.
2. **Switch the model selector** to **Gemini 4 Neon (Medium)** (recommended default for `EXTRACT`/`REVIEW`/`VERIFY`; or **Gemini 4 Neon (High)** for a `--kind read` batch). In Claude Code, use `claude-sonnet-5-5` (`/model sonnet`) at medium effort, `READ` included (see the README's [Routing](./README.md#routing)).
3. **Give consent & unit limit** (once — saved in `state/config.json`), then tell the agent:
   - **Interactive / App batch:** `"Run 15 units using the raredx-worker workflow."`
   - **Micro-batched App workflow:** `"Run scripts/run_raredx_workflow.py with max_units=15 and batch_size=3."`
   - **Fully automated multi-model CLI** *(Claude Code `claude`, or `agy`)*:
     ```bash
     python3 scripts/run_raredx_cli.py --max-units 15                 # backend from cli_backend (claude in the example config)
     python3 scripts/run_raredx_cli.py --backend claude --dry-run     # show the per-kind routes first
     python3 scripts/run_raredx_cli.py --backend mtplx --dry-run      # local model on MTPLX (or --backend lmstudio)
     ```

## Checking Calibration & Credit

- Local run summary:
  ```bash
  python3 scripts/helper.py stats
  ```
- Key tag (never prints your secret key):
  ```bash
  cd rare-diseases && tools/rare.sh key
  ```
- Link credit to GitHub (only if you want a name on credit later):
  - With `gh`: `cd rare-diseases && tools/rare.sh link --anonymous` (or `--show`)
  - Without `gh`: `cd rare-diseases && tools/rare.sh claim`
