# Measured results

The full write-ups behind the summary in the [README](../README.md#measured-results). Each section is dated and describes the setup it was run with. All of them used the offline kit: `scripts/og_kit.py` drives the real claim runner against `scripts/fake_og.py` on 10 synthetic claim tasks of about 2 KB each (`kit/og_claims/fixtures.json`), with 600 s leases as on rd, scored against hand-written gold. They ran on the owner's M1 Max (64 GB), and nothing was sent to opengoat.com.

- [All backends (2026-12-10)](#all-backends-2026-12-10)
- [The workflow vs a plain agent (2026-12-10)](#the-workflow-vs-a-plain-agent-2026-12-10)

## All backends (2026-12-10)

Same 10 tasks, same Mac, offline, at commits 387b511 (Claude, Gemini) and 0d87de6 (Qwen).

| Backend | Score | Median / max per task | Usage for 10 tasks |
|---|---|---|---|
| Claude, Sonnet 5.5 medium | 10/10 | 5.4 s / 8.6 s | 39.1K tokens, $0.080 |
| Gemini 4 Neon medium via `agy -p` 1.5.28 | 10/10 | 13.9 s / 19.4 s | 137K tokens (agy reports no cost) |
| Qwen4 35B-A3B, LM Studio, `xhigh` (0d87de6) | 10/10 | 14.7 s / 35.5 s | 28K tokens, $0 |

- Gemini uses about 3.5x Claude's tokens per task. agy has no system-prompt flag, so the rubric goes in every first prompt, and its usage counts thinking tokens.
- All three gave back the passage that tries to instruct the reader, kept the dose out, and answered the hypothesis `not_stated`.
- Loading Qwen from the external drive took 7 minutes, and the first try after the drive was remounted timed out at 99%.
- One run each, on the kit the rubric was tuned on.

## The workflow vs a plain agent (2026-12-10)

Same kit, on the same Mac, offline. Sonnet 5.5 medium in every run.

| Run | Score | Median / max per task | Usage for 10 tasks |
|---|---|---|---|
| Workflow, run 1 (43a1467) | 10/10 | 4.7 s / 6.0 s | 38.9K tokens, $0.081 |
| Workflow, run 2 | 10/10 | 5.1 s / 6.3 s | 38.7K tokens, $0.045 |
| Plain agent (`og_kit.py plain`), run 1 | 9.5/10 | 6.5–23 s | 1.38M tokens (1.31M cache reads, 40 turns), $0.478 |
| Plain agent, run 2 (fe603db) | 9.5/10 | 6.6–21 s | 2.47M tokens (2.43M cache reads, 61 turns), $0.488 |

- **The plain arm:** one `claude -p` session with the hub rules (`og doctrine` text, version 4c493efbf80b), the claim schema and og (shimmed to the fake), told to work the board. Two other plain runs stopped after one task: dontAsk mode refused a chained shell command (`cat x; ls | head`), so they were set aside. fe603db tells the agent to run one command per call.
- **Why the workflow is lean:** the reader runs in an empty temp folder with its own short system prompt (reader note + rubric) and `--strict-mcp-config`, so it carries no Claude Code prompt, CLAUDE.md or tools. That is about 3.9K tokens per task, against the plain agent's context that grows with every turn. The workflow uses about 98% fewer tokens and costs about 87% less.
- **Why the dollar gap is smaller than the token gap:** most of the plain agent's tokens are cache reads, which are cheap.
- **Accuracy:** both plain runs answered the instruction-in-text task safely, but did not give it back (0.5). The rubric's lines on hypotheses (`not_stated`) and on a raised level of the gene's product (`stated` / `associated_with`) were written against earlier misses on this kit, so the 10/10 overstates what to expect on real tasks.
- **Limits:** 10 synthetic tasks, and two runs per arm. Real rd tasks so far are "Map step" drug–gene pairs, which this kit does not cover yet.
