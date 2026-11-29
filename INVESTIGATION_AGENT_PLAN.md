# PostgreSQL investigation agent implementation plan

Deliver a FastAPI endpoint that accepts an incident, runs a LangGraph investigation with a tool-calling LLM, and returns a diagnosis and proposed remediation backed by evidence. **MCP is required for every diagnostic tool call.** The agent recommends changes for human review. Applying a fix and verifying it in a sandbox belong to later issues.

## Architecture

Use one investigator with a bounded reasoning loop. Give it two MCP servers, one for historical monitoring evidence and one for live PostgreSQL observations. This keeps permissions separate and lets us evaluate tool selection before introducing specialist agents or handoffs.

| Component | Responsibility |
|---|---|
| FastAPI | Validate incident input, invoke the graph, return the investigation ID and structured report. Reuse the existing logs and monitoring endpoints for Elasticsearch access. |
| LangGraph and LLM | Select the next diagnostic tool, reconsider hypotheses after each observation, and compose a report. |
| Investigation harness | Own the MCP clients, permissions, deadlines, evidence ledger, trace and stop conditions. Enforce these in code outside the model. |
| Monitoring MCP server | Expose typed tools that call the FastAPI evidence endpoints over HTTP. |
| PostgreSQL MCP server | Expose fixed diagnostic queries using a dedicated read-only database role. |

For the first local deployment, run both MCP servers as subprocesses over stdio. The FastAPI application owns their lifecycle. Use asynchronous graph execution so the monitoring server can call back into FastAPI while an investigation is running. Configure an explicit internal API base URL and separate credentials for each subprocess.

## Context passed to the LLM

The model should receive a compact, relevant investigation context, then request additional observations through MCP as its hypotheses develop. Do not send the Olist CSV contents or a large unfiltered log window in the initial prompt.

Every model request includes:

1. **System instructions and output contract.** Define the investigator's task, require evidence-based claims and evidence IDs, prohibit data-changing actions, set the uncertainty behavior, and describe the structured diagnosis and remediation schema.
2. **Project and database context.** Supply a versioned context summary with PostgreSQL version, configured schema, supported diagnostic capabilities, and the Olist table catalog. The catalog should describe columns, types, primary/foreign-key relationships and domain meanings for customers, orders, items, payments, products, sellers, and reviews. Add detected indexes and relevant database settings from MCP observations, rather than guessing or copying a stale schema into the prompt. Never include customer or order row contents.
3. **Incident envelope.** Pass incident ID, target database, source, observation start/end in UTC, impact/symptoms, and the workload or service context known at intake. Validate and normalize these fields before the model call. If severity or a business impact is unknown, mark it unknown instead of inventing it.
4. **MCP tool definitions.** Give LangGraph only the approved monitoring and read-only PostgreSQL tools, with argument schemas, limits, and descriptions. The model receives actual tool results as they are requested, with provenance, capture time, target, truncation status, and a harness-assigned evidence ID.
5. **Investigation history.** On later turns, include the previous hypothesis, outstanding questions, prior tool calls and concise observations. Preserve uncertainty and distinguish measured facts from model hypotheses. Keep the evidence ledger authoritative outside the model.

At runtime, relevant context may include the active workload type, target rate and concurrency, database/schema version, and a short pre-incident baseline for the incident's time window. Obtain these from validated run metadata and bounded MCP queries. Do not rely on the latest workload JSONL file as the incident's workload unless its run ID and time overlap match.

For blind evaluation against fault injections, keep the known injected scenario, parameters, and expected diagnosis in the evaluator only. Give the investigator the observable incident and allow it to discover symptoms through MCP. This prevents the test label from becoming the answer. In an operational case where the reporter genuinely knows a cause or action, include it explicitly as reporter-provided context with provenance.

## Implementation sequence

### 1. Define the incident and report contracts

- Add Pydantic models in `src/dbmedic/agents/schemas.py`. Input fields should include incident ID, source, target database, UTC observation window, observed symptoms, workload/run ID and optional evidence references. Resolve the database against configured targets. Represent unprovided facts as unknown, with provenance on supplied observations.
- Add a context builder that produces the bounded project/database summary and incident envelope described above. Keep domain schema documentation versioned and retrieve live PostgreSQL version, selected relation definitions/indexes, and relevant settings with a dedicated MCP `database_overview` operation. Include only relevant tables and time-bounded baseline summaries.
- The report should contain status, root-cause hypothesis, confidence, supporting evidence IDs, alternative explanations, missing evidence and a remediation object with action, rationale, prerequisites, risks and verification steps. Support an explicit inconclusive result.
- Map existing `GET /api/v1/incidents` records into the input model. Retain the injector's scenario label and expected symptoms separately as evaluation ground truth. Giving those answers to the model would make diagnosis accuracy misleading.

### 2. Implement MCP tools and enforce database permissions

- Add the official Python MCP SDK, a compatible LangGraph MCP adapter and a tool-calling chat-model integration to the dependency set. Verify compatible versions together. Configure model name, provider credential, internal evidence API URL and diagnostic database connection through environment settings.
- Under `src/dbmedic/agents/tools/`, implement a monitoring server with `search_logs` and `search_events`. Call the existing FastAPI endpoints with validated filters, time bounds and result limits. Preserve Elasticsearch document IDs and timestamps. Distinguish empty results from service errors.
- Implement a PostgreSQL server with `active_queries` (state, age and waits), `lock_waits` (blocked and blocking sessions), `list_indexes` (qualified relation, indexed columns and validity), and `explain_lookup` (estimated plan for a registered SELECT template with bound parameters). Include client session counts and usable slot capacity for saturation diagnosis.
- Provision a dedicated diagnostic login with only required statistics and relation access. Document setup for existing Docker volumes as well as fresh initialization. Use read-only transactions, statement timeouts, row caps, approved schemas and redacted query text. Use plain EXPLAIN without ANALYZE. Limit plan inspection to registered templates and approved relations.
- Have each tool return typed observations with source, target, capture time and truncation metadata. Exercise MCP initialization, tool discovery and calls over the actual transport before wiring in the model.

### 3. Build the LangGraph workflow and harness

- Implement `src/dbmedic/agents/graph.py` and nodes under `agents/nodes/`. Track context, incident, messages, tool call IDs, evidence ledger, hypotheses, remaining budget and completion reason per request. On each turn, provide the bounded context, unresolved questions, prior observations and available MCP tools. Keep fault-injection oracle labels outside the model state during evaluation.
- Route intake → reason → call MCP tool → record observation → reason. The LLM chooses tools from the discovered allowlist and can request different evidence based on a prior result. End when evidence supports a diagnosis, evidence is exhausted, or a limit is reached.
- Start with configurable budgets of 8 tool calls and 60 seconds overall. Set smaller per-call timeouts, detect repeated identical calls with no new evidence, propagate cancellation, and return a partial report when a source is unavailable. Treat retrieved logs and SQL text as untrusted evidence.
- Assign evidence IDs in the harness. Validate the model's final structured output and reject citations absent from that investigation. Record tool name, sanitized arguments, outcome, latency and evidence IDs. Keep state and traces isolated between concurrent requests.

### 4. Expose the investigation through FastAPI

- Add `POST /api/v1/investigations` under `src/dbmedic/api/routes/` and register it in `src/dbmedic/main.py`. For this issue, await one bounded investigation and return the report in the response.
- Initialize the model and MCP clients through application dependencies. Preserve existing monitoring endpoints when agent configuration is unavailable. Return validation errors for invalid incidents, an explicit unavailable response when investigation cannot start, and a structured partial or inconclusive result for interrupted evidence collection.
- Document local startup and one example request and response in the README. Include instructions for configuring the read-only role and selecting the model.

### 5. Evaluate against the existing incident lab

| Acceptance criterion | Verification |
|---|---|
| FastAPI receives a structured incident | Submit a representative incident from each source. Check target and timestamp validation and the response schema. |
| Agent retrieves additional evidence | Run real MCP servers against FastAPI and a PostgreSQL fixture. Verify source IDs and confirm the diagnostic role cannot modify a fixture table. |
| Investigation takes multiple steps | Use a deterministic model double to request activity, inspect its result, then request blocker details. Assert both MCP calls and their ordering in the trace. |
| Context is relevant and trustworthy | Test that the request contains the Olist schema/domain summary and the incident's matching workload context, excludes customer/order rows and fault-injection oracle labels, bounds evidence by time/size, and preserves unknown facts as unknown. |
| Diagnosis cites supporting evidence | Run a live-model evaluation for each of the four injector scenarios with labels withheld. Check the conclusion and resolve every citation to a captured observation. |
| Remediation is structured | Validate action, rationale, risks and verification steps. Confirm an evidence-poor case produces an inconclusive report without an invented cause. |

Coordinate evaluation timing with fault cleanup. Capture lock waits, long transactions and saturation while the sessions are active. The missing-index injector creates and rolls back its lab table inside one transaction, so a separate diagnostic connection cannot inspect it. Use an independently visible disposable fixture for live plan inspection, or supply sanitized before/after plans as captured evidence. Track which evidence was live versus historical.

Run deterministic contract, routing, deadline and MCP transport tests in CI without provider credentials. Run the live-model evaluation separately with a configured provider. Record root-cause accuracy per scenario, citation validity, tool count and investigation time alongside the model and prompt version.
