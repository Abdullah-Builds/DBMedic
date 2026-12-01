# Issue #9 implementation plan — controlled PostgreSQL remediation deployment

**Goal.** Deploy a sandbox-verified change to the configured main database after operator authorization, then use PostgreSQL and ELK evidence to determine whether the original symptom improved. A committed change and a recovered incident are two distinct facts in the deployment record.

**Starting point.** This branch contains the LangGraph investigator, an MCP diagnostic client with an explicit tool allowlist, FastAPI monitoring endpoints, and the PostgreSQL sandbox. The remediation engine and verification validator are stubs. Issue #8 owns sandbox execution and verification. Issue #9 owns consumption of that result, approval, main execution, monitoring and recovery. The interface below is a proposal for Abdullah to review. Development can start with fixtures immediately.

## 1. Define the handoff from #8

Add versioned Pydantic contracts in `src/dbmedic/deployment/contracts.py` and publish a JSON Schema plus a synthetic passing and failing example. Give #8 a producer-side contract test it can run independently.

| Field group | Information the controller needs |
|---|---|
| Identity | Schema version, verification run ID, incident ID, sandbox snapshot and source main target ID, completion and expiry times |
| Change | Typed operation and parameters, template version, exact SQL tested, bound parameter values and types, change digest, expected catalog preconditions and postconditions |
| Verification | Terminal outcome, workload identity, before/after measurements with units, correctness and regression results, evidence IDs, recovery criteria |
| Provenance | Trusted verifier identity, key ID and signature over the complete canonical artifact, including target and all results |

Use an immutable artifact addressed by verification ID. A trusted local registry with a verifier-only writer and controller-only reader is a workable first transport. Sign deterministic serialized bytes with a verifier private key and verify against a configured public key. Specify encoding, canonicalization and timestamp handling once in the contract. Reject unknown versions, invalid signatures, expired or incomplete runs, failed required checks, and target mismatches. API callers supply an ID. Resolve it server-side. Keep fixture keys and artifacts confined to tests. Final integration requires a real passing and a real failing artifact produced by #8.

## 2. Bound what can be deployed

Start with a vertical slice that can be exercised in the course lab: creating a named, ordinary B-tree index on approved columns of an existing, schema-qualified application table. Define a shared operation renderer using psycopg identifiers. Map the logical target to both databases before sandbox verification so the exact statement tested can be executed on main. Compare rendered SQL and parameters to the verified artifact before approval and again before execution. A snapshot-specific lab schema or a relation missing on main makes the change ineligible. Build the demonstration around the same committed fixture on both databases.

Apply an allowlist of templates, configured relations, columns, types and index options. Check object ownership, relation kind, existing indexes and the expected schema fingerprint on main. Treat arbitrary SQL, multi-statement text, session termination, configuration changes and unsupported recommendations as manual review. A normal index build can block writers. Enforce configurable relation-size, lock-wait and statement-time limits appropriate for the lab, and disclose the lock impact during review. Add more operations only with a defined verification criterion, privilege model and rollback strategy for each.

## 3. Establish deployment authority

Run the controller as a separate process with its own configuration and credentials. Start with an operator CLI backed by the same Python service methods that an authenticated operator API could later call. Support prepare, approve, apply, status, monitor and rollback. Use distinct authenticated identities for verification, approval and execution. For a local demo, a restricted operator signing key can authorize an immutable deployment plan offline. Bind approval to deployment ID, target cluster/database, change digest, operation, policy version, expiry and one-time nonce. Record the principal derived from the verified credential. Require separate authorization for a compensating change.

Provision a controller-only PostgreSQL role with the minimum ownership rights required for the explicitly managed lab tables. PostgreSQL index creation requires ownership rights on the table. Document provisioning for existing volumes and verify grants in CI. Ensure the agent process and its MCP children have only diagnostic credentials, including in their environment, mounted files and database roles. Keep deployment keys and the writer DSN outside the shared agent environment. Verify actual cluster identity, database and role on the live connection before any write.

## 4. Make execution auditable and retry-safe

Implement policy, persistence and execution in `deployment/policy.py`, `deployment/store.py` and `deployment/controller.py`. Store deployment state, approval consumption, transaction receipts and append-only audit events in a controller-owned schema on main. Restrict direct access to this schema. Redact secrets and raw source log payloads from audit events.

1. **Prepare** validates the verifier artifact, resolves target identity, checks drift and captures the baseline. Persist a reviewable change, expected effect, recovery thresholds and rollback preview.
2. **Approve** records authorization for that exact plan. Rejections and expired approvals have explicit outcomes.
3. **Apply** records the attempt, obtains a target/resource advisory lock, rechecks approval, verification expiry and catalog preconditions, and uses a bounded transaction. Lock the affected table before the final catalog check to prevent concurrent DDL from invalidating it.
4. In that transaction execute the verified statement, check the resulting index, consume the approval, store its object identity and definition, and commit the receipt. Enforce unique keys for the deployment and verified change. A duplicate request returns the existing receipt. A second deployment targeting the same resource must recheck the updated state.
5. On statement failure, roll back the transaction and record the outcome separately. If the connection drops during commit, reconcile by deployment ID on the primary before retrying. A missing or unreadable receipt during an outage leaves the attempt pending reconciliation. Resume monitoring from the stored commit time after restart.

## 5. Use MCP and tool calling for recovery evidence

Reuse the existing monitoring MCP server and its FastAPI evidence path. Open a fresh, deployment-scoped monitoring session for each observation window. The current server fixes its target and time bounds at startup, so reusing the original incident session could exclude every post-deployment event.

Give a bounded LangGraph observer the incident symptom, verified expectation, deployment timestamp, baseline, evidence budget and read-only tool definitions. It can choose `search_events` to inspect workload activity, then `search_logs` to investigate a new error. Keep each observation’s source ID, timestamp, target, window and truncation flag. Treat log contents as untrusted data. If exposing deployment status to the investigator, add a separate read-only MCP tool scoped by deployment ID. Approval, SQL execution and rollback remain controller operations accessible to authorized operators.

Define the recovery decision in code. For the index demo, use a registered read-only lookup, comparable workload and minimum sample count to measure latency, verify the index postcondition, and check fresh ELK telemetry for errors or regressions. Use source timestamps, allow a bounded ingestion delay and distinguish missing telemetry from zero errors. Capped search results cannot establish an error rate. Add a scoped aggregate query to the evidence API/MCP server if that criterion needs counts. Persist one of recovered, regressed or inconclusive with measurements and cited evidence. The model explains that outcome. It cannot grant approval or override the measured result.

## 6. Handle rollback and partial recovery

Before commit, a SQL or postcondition failure aborts the transaction. After commit, the initial compensating operation may drop only the exact ordinary index this deployment created. Check its stored object identity, qualified name, definition, dependencies and current target under lock. Use a bounded transaction and restrictive drop semantics. Refuse automatic compensation after drift or if ownership is uncertain. Record the separate rollback receipt and verify the resulting catalog and monitoring evidence. An ELK outage leaves monitoring resumable. It must never trigger another deployment automatically.

## 7. Verification and delivery

| Gate | Evidence required |
|---|---|
| Verification and authorization | Valid signed artifact proceeds only after approval. Tampered SQL, forged success, wrong target, expired approval, reused nonce and changed schema each produce an audit event and zero application DDL. |
| Privilege boundary | Agent and MCP diagnostic roles cannot create an index or approve a deployment. The controller can modify only the configured managed objects. |
| Execution reliability | Two concurrent apply calls produce one index and one receipt. Cover lock timeout, statement error, disconnect during commit and restart before monitoring. |
| Recovery | Test comparable before/after samples, regression, delayed events, empty results, stale events and truncated evidence. Require an inconclusive result when evidence is insufficient. |
| Rollback | A separately approved rollback removes the created index. An index replaced under the same name or with new dependencies remains untouched and is reported for review. |
| Course demonstration | Use disposable main and sandbox databases. Show the proposed fix, #8 verification artifact, authorization, one deployment, actual MCP tool calls and cited recovery results. Show one rejected deployment with its reason. |

**Suggested build order.** First deliver contracts, fixtures, policy, authorization and preview. Then deliver the transactional executor, journal, rollback and disposable PostgreSQL tests. Finally connect MCP monitoring, run the demo with ELK and wire in #8’s actual output. CI can run the complete controller against a signed fixture and deterministic tool-calling model while #8 is in progress. Track the real producer-to-controller integration as a separate acceptance gate.
