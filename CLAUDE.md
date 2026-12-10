@AGENTS.md

## Claude Code

- The worker procedure is the `raredx-worker` skill (`.claude/skills/raredx-worker` links to `.agents/skills/raredx-worker`, so Antigravity and Claude Code share one copy).
- `--model` / `PNP_MODEL` is the model you are running as, with its version (for example `claude-sonnet-5-5`), never a Gemini label.
- `.claude/settings.json` allows the read-only and drafting helper commands, denies reading `.pnp/key`, blocks direct `rare.sh next/beat/answer/release` (use the paced `scripts/helper.py` wrappers), and asks before any identity command (`link`, `claim`, `unlink`, `forget-me`). Desk commands (`helper.py next/submit/release`) ask each time; once the owner has approved in `state/config.json`, they can be allowed in `.claude/settings.local.json`.
- For unattended claim tasks on hub version 2 use `python3 scripts/run_og_claims.py` (see AGENTS.md); `scripts/run_raredx_cli.py` targets the retired desk.
- For the retired desk only: `python3 scripts/run_raredx_cli.py` (Claude backend): it routes each unit kind to the recommended model and effort and keeps the desk plumbing out of the model's hands.
