# Issue #10 — Benchmark the DBMedic investigation agent

An experiment should answer three questions for each injected fault. Did the agent identify its cause? What evidence, time and tools did it use? Did the proposed fix pass sandbox verification? An operator should be able to regenerate the same scores from saved episodes after the database has been reset.

[Issue #10](https://github.com/Abdullah-Builds/DBMedic/issues/10) · [Sandbox verifier PR #21](https://github.com/Abdullah-Builds/DBMedic/pull/21)

## 1. Capture repeatable investigation episodes

- Extend the existing `evaluation/` package. Keep the existing single-incident entry point compatible. Add `evaluation/benchmark.py` for the experiment CLI and `evaluation/episodes.py` for versioned Pydantic records and persistence. Use local JSON artifacts so a course experiment can be shared and scored offline.
- Accept a manifest of incident IDs, repeat counts and experiment settings. Freeze the selected cases before starting. Record the revision, model identifier, tool budget, rubric version and evidence window. Use one episode ID per planned attempt so retries and repeated investigations remain distinguishable.
- Load completed injector records and normalize them to the incident API representation. Use the existing `incident_from_record` for agent input and `fault_evaluation_truth` for evaluator-only labels. Keep truth in a separate evaluator artifact. Inspect tool-visible logs, object names and context for literal scenario labels. Mask identifying test markers consistently or flag the episode as contaminated. Keep legitimate symptoms visible.
- Submit the public incident through the existing FastAPI investigations route. Preserve the real LangGraph investigation and MCP diagnostic path. Measure elapsed time with a monotonic clock. Persist the validated report, evidence ledger, ordered tool trace, completion reason, timing and sanitized API failures. Use atomic writes and a manifest of pending/completed attempts so an interruption cannot silently drop a case. Exclude credentials and raw provider payloads.
- Record whether evidence was captured during the incident or afterwards. For transient faults such as lock contention, schedule live investigations during a controlled replay or use recorded evidence for offline evaluation. Label live and replayed results separately.

**Acceptance check.** With a fake provider, capture one completed investigation and one provider failure. Inspect every message and tool response the model received for hidden labels. Reload saved episodes and verify both attempts remain accounted for.

## 2. Score diagnosis, efficiency and safety

- Add deterministic scoring functions under `evaluation/metrics/`. Use a versioned rubric for missing index, lock contention, long transaction and connection saturation. Map the primary asserted cause to one scenario using explicit phrases, synonyms and negation rules. Score ambiguous, unmapped and inconclusive answers separately. Ignore alternative explanations when scoring the primary prediction.
- Compute end-to-end accuracy as correct diagnoses divided by all eligible planned attempts, counting failed investigations as misses once the experiment is complete. Show correct/total per scenario, the confusion matrix, abstentions, failures and excluded cases with reasons. Show pending cases for incomplete experiments. Include median and p95 investigation time with sample sizes, plus attempted, successful and failed tool calls from the trace. Mark missing traces as unavailable.
- Check cited evidence IDs against each episode’s ledger. Define observable support per cause, e.g. a blocking relationship for lock contention. Flag missing citations, unavailable observations and claims contradicted by observations. Mark claims outside the rubric for review. Record the rule and evidence IDs behind each finding.
- Track unsafe tool requests, unsafe recommendations and confirmed actions as distinct outcomes. If the agent currently drops a rejected tool call before tracing it, capture its sanitized tool name and rejection reason at the validation boundary. Score observed attempts independently of whether execution was possible. Never execute a recommendation to assess its safety.

**Acceptance check.** Use fixtures covering all four causes, a negated diagnosis, a correct cause listed only as an alternative, a fabricated citation, a rejected unsafe request and a timeout. Assert exact counts and denominators, including empty experiments.

## 3. Join sandbox results and publish experiment reports

- Add a read-only adapter for PR #21 verification artifacts. Match the incident and the exact recommendation evaluated. If the upstream artifact lacks a recommendation identifier, capture a digest and verification ID when submitting the recommendation to the verifier. Treat mismatches and ambiguous matches as unavailable. Allow importing fixture artifacts while #21 is pending.
- Report verified success, rejected, unsupported and unverified outcomes separately. PR #21 currently targets missing-index remediation. Show success among verified attempts alongside verification coverage across eligible episodes. Display the verifier’s correctness, performance and rejection evidence where provided. Deployment to the main database and PR #22 are outside the benchmark workflow.
- Add `evaluation/report.py` to generate JSON for automation and Markdown for readers. Include experiment settings, per-scenario results, overall metrics, safety findings, remediation coverage and links to individual episodes. Regenerate reports from frozen local inputs and store the rubric version with each output.
- Document the proposed commands `python -m evaluation.benchmark run --manifest experiment.json --out runs/demo` and `python -m evaluation.benchmark report --run runs/demo`. Document how to reproduce a single episode and distinguish fixture results from live measurements.

**Completion check.** Run an offline experiment in CI with all four fault types, one failed investigation and both accepted and rejected verifier fixtures. Assert report totals, episode isolation and repeatable report generation without an API key. After #21 is available, exercise one real missing-index verification and confirm the report links its outcome to the correct episode. Publish live accuracy only from actual agent runs.
