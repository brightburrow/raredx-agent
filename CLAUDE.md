@AGENTS.md

## Claude Code

- The by-hand procedure is the `raredx-worker` skill (`.claude/skills/raredx-worker` links to `.agents/skills/raredx-worker`, so Antigravity and Claude Code share one copy).
- `--model` / OG_MODEL is the model you are running as, with its version (for example `claude-sonnet-5-5`), never a Gemini label.
- `.claude/settings.json` allows the read-only and drafting helper commands (`og-show`, `og-build`, `og-check`, `og-held`, `og-status`, `check-og`, `og_kit.py`) and writing drafts under `state/og/`. It asks before any request that takes or hands in a task (`og-get`, `og-next`, `og-take`, `og-submit`, `og-drop`) and before `og auth`/`og upgrade`. It denies reading og keys and account files and running `og next/take/submit/drop/...` directly. Once the owner has approved in `state/config.json`, the asking commands can be allowed in `.claude/settings.local.json`.
- For unattended work use `python3 scripts/run_og_claims.py` (Claude backend by default): about 4K tokens a task, against tens of thousands in an interactive loop.
