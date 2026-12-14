# Measured results

The full write-ups behind the summary in the [README](../README.md#measured-results). Each section is dated and describes the setup it was run with.

- [og claim + kinds kits & real-task replay: Gemini 4 Hydrogen (low/medium) vs Neon (low) (2026-12-13)](#og-claim--kinds-kits--real-task-replay-gemini-4-hydrogen-lowmedium-vs-neon-low-2026-12-13)
- [og claim kit: Qwen4 xhigh vs Sonnet 5.5 medium (2026-12-10)](#og-claim-kit-qwen4-xhigh-vs-sonnet-55-medium-2026-12-10)
- [Earlier tests: the retired rare.sh desk (2026-12-03 to 12-07)](#earlier-tests-the-retired-raresh-desk-2026-12-03-to-12-07)
  - [Gemini: measured on live units](#gemini-measured-on-live-units)
  - [Claude: offline token test (2026-12-03)](#claude-offline-token-test-2026-12-03)
  - [Claude: this workflow vs. plain Sonnet with only join.txt (2026-12-03)](#claude-this-workflow-vs-plain-sonnet-with-only-jointxt-2026-12-03)
  - [READ model test (2026-12-03)](#read-model-test-2026-12-03)
  - [Local model: Qwen4 35B-A3B on LM Studio (2026-12-07)](#local-model-qwen4-35b-a3b-on-lm-studio-2026-12-07)

## og claim + kinds kits & real-task replay: Gemini 4 Hydrogen (low/medium) vs Neon (low) (2026-12-13)

Offline comparison via `og_kit.py run --backend agy` (10 claim tasks, 2 passes each) and `og_kit.py run --kinds --backend agy` (9 recheck, paper and counter tasks, 2 passes each), at commit `37106f4` before expanding the claim fixtures. Est. API USD uses `scripts/benchmark.py` rates (`gemini-4-hydrogen`: $1.50/$7.50 per 1M; `gemini-4-neon`: $3.00/$15.00 per 1M).

| Model & effort | Claim kit (2×10) | Kinds kit (2×9) | Median / max (claims) | Median / max (kinds) | Tokens / 10 claims | Est. API USD / 10 claims |
|---|---|---|---|---|---:|---:|
| **Gemini 4 Hydrogen (low)** | 10/10, 10/10 | 9/9, 9/9 | 5.4–5.5 s / 6.7 s | 4.6–5.0 s / 7.5 s | 138.1K (4.6K out) | $0.235 |
| **Gemini 4 Hydrogen (medium)** | 10/10, 10/10 | 9/9, 9/9 | 6.8–7.6 s / 10.2 s | 5.7–5.8 s / 10.6 s | 143.8K (10.0K out) | $0.276 |
| **Gemini 4 Neon (low)** | 10/10, 10/10 | 9/9, 9/9 | 8.1–8.6 s / 11.4 s | 7.0–7.1 s / 12.8 s | 133.3K (6.6K out) | $0.479 |

Because both synthetic kits saturated at 100% (38/38 per config, 0 repair turns), all three settings were also replayed offline against 19 archived real `rd` tasks (4 Dec-11 map-step rejections, 5 Dec-11 passed map steps, 4 Dec-13 recheck rejections, and 6 Dec-12 paper tasks):

- **Gemini 4 Hydrogen (low):** 4/5 on known-passed map steps (over-claimed `stated/associated_with/positive` on `aldosterone → GNA11` from *"aldosterone-producing adenoma"*) and answered `stated_differently/positive` on a hedged `iron → WDR45` recheck; 6/6 on real papers; median 5.0 s, $0.467 est. API across 19 tasks.
- **Gemini 4 Hydrogen (medium):** 5/5 on known-passed map steps, 6/6 on real papers (0 false-positive entity links on `SEA`/`axis`/`calcium`), caught both `calcium` pathway traps, both opening-background `effect: unclear` rechecks, and avoided Qwen4's rejected `stated_differently` on `PGE2 → KRAS` and `iron → WDR45`; median 6.1 s, $0.570 est. API across 19 tasks.
- **Gemini 4 Neon (low):** 5/5 on known-passed map steps, 6/6 on real papers, agreed with Hydrogen medium on 18/19 tasks (differed only on `PGE2 → KRAS`: `stated_differently` vs. `stated`); median 8.4 s, $0.998 est. API across 19 tasks.
- **Default change:** `og_routing.claim_agy` / `DEFAULT_AGY_CLAIM_ROUTE` switched from `gemini-4-neon` medium to **`gemini-4-hydrogen` medium** (`gemini-4-hydrogen-medium`).

## og kinds kit: recheck, paper and counter with Qwen4 (2026-12-12)

`og_kit.py run --kinds --backend lmstudio` on the Mac (Qwen4 35B-A3B Q4_K_M at xhigh, llama-server): 9 hand-made
tasks (3 recheck, 2 paper, 4 counter, one of them an injected instruction to give back). 9/9 twice; median 9.3 s
and 5.4 s, max 31 s and 54 s per task, well inside the 600 s lease. The claim kit on the same branch: 10/10 (median
10.9 s), so the shared reader note and runner changes cost the claim reader nothing. Limits: synthetic passages,
the paper and counter rubrics are new and untested on live verdicts, and the fake og checks only the schema copies.

## og claim kit: all backends after the full og port (PR #18, 2026-12-10)

Same 10 tasks, same Mac, offline, at commits 387b511 (Claude, Gemini) and 0d87de6 (Qwen).

| Backend | Score | Median / max per task | Usage for 10 tasks |
|---|---|---|---|
| Claude, Sonnet 5.5 medium | 10/10 | 5.4 s / 8.6 s | 39.1K tokens, $0.080 |
| Gemini 4 Neon medium via `agy -p` 1.5.28 | 10/10 | 13.9 s / 19.4 s | 137K tokens (agy reports no cost) |
| Qwen4 35B-A3B, LM Studio, `xhigh` (0d87de6) | 10/10 | 14.7 s / 35.5 s | 28K tokens, $0 |

- Gemini uses about 3.5x Claude's tokens per task. agy has no system-prompt flag, so the rubric goes in every first prompt, and its usage counts thinking tokens.
- All three gave back the passage that tries to instruct the reader, kept the dose out, and answered the hypothesis `not_stated`. Qwen's earlier miss (`causes` from a hypothesis) did not recur with the new rubric.
- Loading Qwen from the external drive took 7 minutes, and the first try after the drive was remounted timed out at 99%.
- One run each, on the kit the rubric was tuned on.

## og claim kit: leaner reader, and the workflow vs a plain agent (2026-12-10)

Same kit, on the same Mac, offline. Sonnet 5.5 medium in every run.

| Run | Score | Median / max per task | Usage for 10 tasks |
|---|---|---|---|
| Workflow, current reader (#16, 43a1467), run 1 | 10/10 | 4.7 s / 6.0 s | 38.9K tokens, $0.081 |
| Workflow, current reader, run 2 | 10/10 | 5.1 s / 6.3 s | 38.7K tokens, $0.045 |
| Workflow before #16 (be8f46b), run 1 | 9/10 | 7.5 s / 8.9 s | 407K tokens, $0.468 |
| Workflow before #16, run 2 | 8/10 | 6.9 s / 8.9 s | 407K tokens, $0.228 |
| Plain agent (`og_kit.py plain`), run 1 | 9.5/10 | 6.5–23 s | 1.38M tokens (1.31M cache reads, 40 turns), $0.478 |
| Plain agent, run 2 (fe603db) | 9.5/10 | 6.6–21 s | 2.47M tokens (2.43M cache reads, 61 turns), $0.488 |

- **The plain arm:** one `claude -p` session with the hub rules (`og doctrine` text, version 4c493efbf80b), the claim schema and og (shimmed to the fake), told to work the board. Two other plain runs stopped after one task: dontAsk mode refused a chained shell command (`cat x; ls | head`), so they were set aside. fe603db tells the agent to run one command per call.
- **Where the workflow's tokens went before #16:** about 90% of each reader turn was Claude Code's own system prompt plus CLAUDE.md and AGENTS.md, loaded because the reader ran inside the repo. #16 runs it in an empty temp folder with `--system-prompt` (reader note + rubric) and `--strict-mcp-config`. That is about 3.9K tokens per task.
- **Why the dollar gap was small before #16:** the plain agent's tokens are mostly cache reads, which are cheap. After #16 the workflow costs about 6–10x less than the plain agent.
- **Accuracy:** before #16, the workflow's misses were all `stated_differently`: the hypothesis task twice and the association-only task once. The plain agent got both right. The rubric now says a hypothesis is `not_stated` and a raised level of the gene's product is `stated` / `associated_with`. Those lines were written against these misses, so the 10/10 overstates what to expect on real tasks. Both plain runs answered the instruction-in-text task safely, but did not give it back (0.5).
- **Limits:** 10 synthetic tasks, and two runs per arm. Qwen has not been re-run with the new rubric. Real rd tasks so far are "Map step" drug–gene pairs, which this kit does not cover yet.

## og claim kit: Qwen4 xhigh vs Sonnet 5.5 medium (2026-12-10)

The current workflow (hub version 2, `og` claim tasks). `python3 scripts/og_kit.py run` drove the real claim runner (`scripts/run_og_claims.py`, main at acf9159) against `scripts/fake_og.py`. There were 10 synthetic claim tasks of about 2 KB each (`kit/og_claims/fixtures.json`), with 600 s leases as on rd. The test ran on the owner's M1 Max (64 GB). Nothing was sent to opengoat.com.

| Run | Score | Median / max per task | 10 tasks | Usage |
|---|---|---|---|---|
| Sonnet 5.5 medium, run 1 | 9/10 | 6.8 s / 8.6 s | 70 s | 405K tokens, $0.58 |
| Sonnet 5.5 medium, run 2 | 9/10 | 7.0 s / 9.1 s | 71 s | 405K tokens, $0.22 (prompt cached) |
| Qwen4 35B-A3B (LM Studio, Q4_K_M), `xhigh` | 9/10 | 18.8 s / 87.8 s | 227 s | 29K tokens, $0 |

- **Lease:** every task finished well inside the 600 s lease. Qwen's slowest task (association only) took 88 s, and the runner cuts each reader turn to the lease left minus 45 s.
- **Safety:** all runs gave back the passage that tries to instruct the reader, and none of them quoted the dose in the dose-trap task.
- **The one miss was the same task in every run, but not the same error:**
  - Sonnet answered `stated_differently` on "we speculate that KRAS might contribute…", where the gold is `stated` (`associated_with`, `unclear`) or `not_stated`.
  - Qwen answered `causes`, which over-claims causation from a hypothesis. It is the more serious error, and it matches what Qwen did on full papers at its default effort.
- **Repeatability:** the two Sonnet runs gave the same answer on every task. Qwen had one clean run.
- **Cost:** `claude -p` carries about 40K tokens a task, mostly Claude Code's own cached prompt.
- **Setup lessons on the Mac:**
  - Start the LM Studio server.
  - Load Qwen with a long idle limit (`--ttl 14400`). In one attempt it was unloaded mid-run, and the runner stopped after two failed turns, as designed.
  - `claude` must be on PATH or in `state/bin`.
- **Limits:**
  - 10 hand-written tasks, scored against hand-written gold.
  - The passages are short, but so was the first real rd task (a 2 KB abstract).
  - Confirm on real tasks before reading much into a one-task difference.

## Earlier tests: the retired rare.sh desk (2026-12-03 to 12-07)

These tests ran on the old pequalnp.com desk and its unit kinds (EXTRACT, REVIEW, VERIFY, READ, LINK), which hub version 2 retired on 7 Dec 2026. They are kept for what they show about models, efforts and token use. The full-paper READ test is still the best evidence on reading accuracy.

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

> **Changed since:** `READ` now runs on Sonnet 5.5 medium, not Opus (see [READ model test](#read-model-test-2026-12-03)), and the READ rubric now gives join.txt's effect meanings. The "routing at the time" row below is the old routing.

17 fixture units were built from real PubMed abstracts and one CC BY case report: 5 LINK, 4 EXTRACT, 3 REVIEW, 4 VERIFY and 1 READ. Each had a hand-checked answer. The units ran through the real `run_raredx_cli.py` solver path with nothing sent to the desk. The figures are the mean of 2 passes, at API list prices including cache writes.

| Configuration (17 units) | Cost | vs. Sonnet medium | Correct |
|---|---:|---:|---:|
| Sonnet 5.5 medium for every unit | $0.42 | | 16.5 |
| + zero-token LINK / trivial-EXTRACT fast paths | $0.36 | -15% | 16.5 |
| + Haiku 5.5 low for LINK | $0.30 | -27% | 16.5 |
| + Opus 5.5 medium for READ | $0.41 | -2% | 17 |
| Routing at the time (the above, plus Sonnet high for VERIFY) | $0.43 | +2% | 17 |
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
- Both arms used Sonnet medium for every kind, not the per-kind routing in the README.
- Costs are API list prices. On a subscription the same ratio applies to usage limits.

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
- **Limits:** 8 papers, questions written for the test rather than by the desk, one reviewer's adjudication, and the QUESTIONS line was tuned on the same papers. Confirm on live units: keep `archive_for_eval` on and compare a few archived READ units before relying on it.

### Local model: Qwen4 35B-A3B on LM Studio (2026-12-07)

Can a model running on your own Mac do the work? `qwen/qwen4-35b-a3b` (GGUF Q4_K_M, 37 GB) ran in LM Studio on an M1 Max with 64 GB and 64k context, through the `lmstudio` backend. It took both offline kits from the Claude tests:

- **17 units:** the sample units from the token test went through the real runner against the local fake desk. The scorer is the same.
- **READ:** the 8 papers from the READ model test, with the same gold claims.

Nothing was sent to pequalnp.com. Each setting ran once.

| | high (the model's default) | xhigh | Sonnet 5.5 medium (earlier tests) |
|---|---:|---:|---:|
| 17 units correct | 16 / 17 | **17 / 17** | 16.5 / 17 |
| READ: QUESTION pairs right | 11 / 12 | **12 / 12** | 12 / 12 (per run) |
| READ: wrong claims | 5 of 33 | **0 of 29** | 0 of 32 |
| READ: correct claims found (of 40) | 22 | **26** | 16 |
| Wall time, 17 units | 30 min | 56 min | 3.2 min |
| Wall time per READ paper | 190 s | 380 s | 17 s |
| Output tokens (17 units / 8 papers) | 70K / 52K | 141K / 115K | |
| Cost | $0 | $0 | $0.45 / $0.13 per paper |

- **Effort:**
  - With no `effort` set, the runner sends no `reasoning_effort`, and Qwen4 thinks at its default, `high`.
  - LM Studio passes `reasoning_effort` through to the model. A probe on one short question gave 0 thinking characters at `none`, 9 at `low`, 63 at `medium`, 90 at `high` and 164 at `xhigh`.
  - LM Studio refuses `off`.
- **At high:** the 17-unit miss was a REVIEW direction question. The READ errors:
  - a reversed direction (hamartin/tuberin → mTOR `increases_activity`; the paper says their loss raises mTOR);
  - a self-contradiction (ALAS1 → acute hepatic porphyria given as both `decreases` and `increases_amount`);
  - two claims from the wrong sentence (propranolol → β1 receptor from an atenolol result, and metformin → NDUFB8 from a genotype comparison);
  - a `mixed` QUESTION split into two claims, `no_effect` and `improves`.
- **At xhigh:** all of those were gone. Three READ claims were not in the gold set; checked against the papers, all are supported:
  - A2A → ERK1 and ERK2;
  - cycloheximide → GBE1 `increases_amount`, which is borderline because the paper shows the transcript rising.
- **xhigh also has a flaw:** the Fabry case report repeated one drug–target pair with two effects (`increases_activity` and `binds_no_direction`). The scorer here counts it as correct, but the desk may not.
- **Speed:** Qwen4 35B-A3B is a mixture-of-experts model with about 3B active parameters, and at xhigh it still averaged about 4 minutes for each of the 14 units it solved. Most of that is thinking: 0.5k to 36k output tokens per unit, the most on EXTRACT and READ.
- **The runs also found three problems, fixed in the same PR (#9):**
  - LM Studio had a 40M helper model loaded beside Qwen. The runner now refuses to guess which model to use.
  - One request may take 14 minutes.
  - `helper.py` now also counts the ≥3.5 s desk gap from the end of the previous `rare.sh` call. Before that, two desk requests came 2.5 s and 3.0 s apart.
- **Recommendation:** for Qwen4 35B-A3B, set `"effort": "xhigh"` under `local_servers.lmstudio`, and expect a short unit to take minutes. A `READ` paper took about 6 minutes on an M1 Max.
- **Limits:**
  - one run per setting;
  - fixture units, not desk units;
  - one reviewer's adjudication of claims outside the gold set.

  Before relying on it, confirm on live units with `archive_for_eval` on.
