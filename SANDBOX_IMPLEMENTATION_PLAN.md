# PostgreSQL remediation sandbox implementation plan

## Goal and current state

Give an operator a repeatable way to copy DBMedic’s main database into an isolated PostgreSQL instance, reproduce a recorded incident, and let a separate client try a fix. Deliver the sandbox lifecycle in this issue. The investigation agent can later consume that interface.

The current Compose stack runs PostgreSQL 16. The sandbox manager is a stub. The example environment already names a sandbox database on port 5433, but the injector resolves its target from main database settings. Its JSONL records describe experiments. They contain timestamps and parameters, but no database backup. Three scenarios depend on live sessions, and the missing-index scenario rolls back its test schema. Re-running a dump after an incident therefore cannot recover the exact historical state.

## 1. Define the isolation boundary

- Add a sandbox service to `docker/postgres/docker-compose.yml` using the same PostgreSQL major version as main. Give it a separate named data volume, health check, login, password and database. Publish only on loopback, default port 5433. Put it on a dedicated Docker bridge network. The bridge supports the loopback port used by host clients. Mount no main data, logs, credentials or Docker socket into it.
- Update `.env.example` so the Compose settings and sandbox URL agree. Keep ordinary main-stack startup working without requiring a sandbox password. An optional Compose override loaded only for sandbox commands is appropriate if variable interpolation would otherwise require sandbox secrets during main startup.
- Run the manager on the host. Read main through a dedicated dump role with the necessary read privileges. Restore through the sandbox administrator. Give remediation clients a separate sandbox-only role with enough ownership to test fixes on restored objects.
- Before any destructive operation, verify the selected Compose project and sandbox service, database name, authenticated role and sandbox cluster identity. Record the cluster identifier during trusted bootstrap via the sandbox container. Reject a target pointing at main, including through a host alias. Never fall back to main credentials or select a target from an incident record.

## 2. Capture a reusable baseline

Implement `capture` in `src/dbmedic/sandbox/manager.py`. Use the PostgreSQL 16 client tools, preferably via Compose exec with the service fixed in code. Run a logical, custom-format pg_dump of the configured application database using a consistent snapshot. Include committed rows, sequences, constraints and indexes. Bound lock waits and report failure if the source cannot be read consistently. Capture before the controlled experiment when possible.

Store the archive outside Git with owner-only access. Write to a temporary location, validate its archive listing, calculate a checksum and publish the archive and manifest together under a generated snapshot ID. Record source database, capture interval, PostgreSQL version and any associated incident ID. A capture taken later must be labeled with its actual capture time. It can support scenario reproduction but cannot establish the rows or schema that existed at the original incident time.

Scope the first version to the trusted local DBMedic database. Inspect the archive for prerequisites such as extensions and external connections. Reject unsupported foreign servers, subscriptions and other external dependencies before restore. Omit original ownership and grants. Record relevant configuration such as connection limits separately because logical backups do not copy server settings.

## 3. Restore and reset

Expose `restore --snapshot ID` and `reset`. Restore produces a fresh working database. Reset restores the same immutable baseline selected for the experiment, even if main has changed. Capture a new snapshot explicitly to refresh the baseline.

1. Serialize lifecycle operations with a sandbox-specific lock. Validate the target and archive checksum before changing any database.
2. Restore into a newly created staging database on the sandbox cluster with pg_restore configured to stop on errors. Assign restored application objects to the sandbox experiment role. Refresh planner statistics and verify representative Olist tables, constraints, indexes and row counts against snapshot-consistent reference data where available.
3. After validation, stop sandbox replay workers, disconnect clients from the sandbox working database and replace it with the staged copy. Keep the previous copy until promotion succeeds. Perform both renames and the baseline update in one database transaction. Reap leftover staging and previous databases on the next restore. A failed staging restore must leave the prior working copy usable.
4. Return the snapshot ID, database identity and readiness status. Avoid exposing credentials in manifests, command output or logs. Never reset by removing Compose volumes for the entire project.

## 4. Replay incidents with a remediation window

Expose `replay --incident-id ID` against the restored sandbox. Read the matching successful record from the injector JSONL, validate the scenario and parameters using the injector’s bounds, and verify that its source matches the snapshot. Refactor the injector to accept an explicit connection factory and record destination while preserving existing main CLI behavior. Keep sandbox records separate from the main incident feed.

| Scenario | Reproduction and readiness check |
|---|---|
| Missing index | Create and commit a sandbox lab table with the recorded row count and lookup distribution, analyze it and leave the lookup index absent. Verify the estimated lookup plan from a second session. This committed fixture lets the remediation client create the index and compare plans. |
| Lock contention | Start a holder and waiter on the same sandbox row. Signal readiness after an independent observer sees the expected blocking relationship. |
| Long transaction | Open the sandbox transaction using the recorded duration. Verify its backend and transaction start time from an observer while it is still running. |
| Connection saturation | Check usable sandbox slots and existing connections before opening sessions. Reuse the recorded pressure threshold and safety reserve. Fail clearly when capacity cannot support both the experiment and a remediation connection. |

Implement a bounded replay worker with a run ID. Expose `status` and `stop` so another process can inspect or remediate during the fault. Record readiness, actual timing, observed symptoms and completion reason. If the original duration is too short for a human experiment, allow a bounded explicit duration override and record both durations. Release worker-owned sessions on timeout, cancellation or failure. Scope cleanup to the verified sandbox and run ID. Reset must also remove committed test fixtures and any attempted fixes.

## 5. Prove the acceptance criteria

Use a disposable Compose project and two independent PostgreSQL instances in CI. Use synthetic fixture data and a unique marker in each cluster. Keep the tests independent of the LLM and ELK services.

- **Independent services.** Stop and restart the sandbox. Verify main still serves queries. Inspect service networks, volume mappings and credential separation.
- **Faithful baseline.** Capture a fixture with data, an index, a constraint and a non-default sequence value. Restore and compare each from an independent connection. Change main after capture and verify reset still reproduces the captured baseline.
- **Observable replay.** Run all four scenarios individually. Observe each documented symptom from a second sandbox connection while the worker reports ready. For missing index, build the proposed index and compare plans. Use plan shape and observed waits for assertions instead of timing alone.
- **Isolation and reuse.** Make sandbox DDL and data changes. Verify the main fixture and main session activity are unaffected. Reset twice, verify the original sandbox schema and rows, then replay a different fault.
- **Failure recovery.** Exercise a main-target alias, wrong credentials, corrupt archive, interrupted restore, simultaneous lifecycle commands and worker cancellation. Assert safe rejection or recovery, no abandoned fault sessions, and continued availability of the previous baseline.
- **Operator handoff.** Document startup, capture, restore, replay, status, stop and reset in the README with one complete experiment. Document which state was copied, which symptom was recreated, and how to select a new baseline.
