# Run a controlled deployment

Run the controller in a separate operator environment. Pass its PostgreSQL DSN through
`DBMEDIC_DEPLOYMENT_DSN` and its read-only recovery DSN through `DBMEDIC_DEPLOYMENT_PROBE_DSN`.
Keep these settings out of the investigation API process. The controller config points to public
keys and a directory written by the sandbox verifier. The verifier and operator sign with
their own private keys in their own environments.

The first operation is an ordinary B-tree index on a configured table and columns. In the
course demo, populate the same committed lookup table on main and sandbox before verifying
the fix. An ordinary index build can block writes while it runs. Review the preview and choose
an appropriate experiment window.

## Lifecycle

1. Have the sandbox verifier publish its signed artifact. Capture the exact statement,
   target, catalog fingerprint, workload and outcome.
2. Run `prepare` with the artifact's verification UUID. Review the displayed SQL, target,
   estimated lock impact and rollback preview.
3. Have an authorized operator sign the approved plan and submit it with `approve`.
4. Run `apply` with the deployment UUID. Use `status` to look up its receipt if the client
   loses its connection during execution.
5. Run `monitor` after the configured observation window and ingestion grace period. The
   controller checks the measured workload and searches post-deployment evidence through
   the monitoring MCP server. An inconclusive result can be checked again.
6. To compensate, get a fresh `rollback-preview`, review and sign it, then submit it with
   `rollback`. Use `status` to verify the rollback receipt.

The sandbox verifier in issue #8 owns the production of the signed verification artifact.
The controller's fixtures show that contract and can be used in a disposable demonstration.

## Run the CLI

Copy `controller.example.json` to an operator-owned config location. Public keys are
base64-encoded 32-byte Ed25519 public keys. The verifier registry contains one file named
`<verification_id>.json` per verification. Preserve the verified artifact until deployment
and recovery review are complete. Run the commands with your actual operator config and IDs.

```bash
python -m src.dbmedic.deployment --config controller.json initialize
python -m src.dbmedic.deployment --config controller.json prepare VERIFICATION_ID
python -m src.dbmedic.deployment --config controller.json approve approve.json
python -m src.dbmedic.deployment --config controller.json apply DEPLOYMENT_ID
python -m src.dbmedic.deployment --config controller.json status DEPLOYMENT_ID
python -m src.dbmedic.deployment --config controller.json monitor DEPLOYMENT_ID
python -m src.dbmedic.deployment --config controller.json rollback-preview DEPLOYMENT_ID
python -m src.dbmedic.deployment --config controller.json rollback DEPLOYMENT_ID rollback.json
```

The CLI measures the baseline while the deployment is prepared. It requires the same
probe settings when monitoring, and refuses approval until that baseline has been
recorded. Use an account with `SELECT` on the managed table,
`USAGE` on its schema, and `EXECUTE` on `pg_catalog.pg_control_system()` for
the probe. Keep the table and probe outside the investigation agent's write authority.

The recovery observer collects evidence through the monitoring MCP server.
Its deterministic path works without a model. Course integrations can inject a LangChain
chat model into `monitor_recovery` to choose the monitoring tools and summarize the evidence.
Recovery classification still uses the recorded measurements and source evidence.

## Sign reviewed plans

Configure the target ID as `<system_identifier>/<database>`. Obtain the system
identifier from a trusted administrator session on the intended main cluster
with `SELECT system_identifier FROM pg_control_system()`.

Save the JSON returned by `prepare` as `plan.json` and review it before signing.
Use an Ed25519 PEM private key that corresponds to the configured operator public
key. The key ID is also the operator principal.

```bash
python -m src.dbmedic.deployment.signing plan.json --private-key operator.pem --key-id course-operator --confirm-deployment DEPLOYMENT_ID > approve.json
```

For compensation, review the JSON returned by `rollback-preview` and save it as
`rollback-plan.json`. That approval identifies the exact index created by the
deployment.

```bash
python -m src.dbmedic.deployment.signing rollback-plan.json --rollback --private-key operator.pem --key-id course-operator --confirm-deployment DEPLOYMENT_ID > rollback.json
```

## Provision the lab roles

Create the demo relation in a dedicated schema such as `dbmedic_managed`.
As an administrator of the intended main lab database, set
`DBMEDIC_DEPLOYMENT_CONTROLLER_PASSWORD` and `DBMEDIC_DEPLOYMENT_PROBE_PASSWORD`
in the provisioning process, then run the one-time role setup.

```bash
psql -d dbmedic -v managed_schema=dbmedic_managed -v managed_table=deployment_lookup_fixture -f docker/postgres/provision-deployment.psql
```

This transfers ownership of the selected relation to a dedicated role that
can create objects in that schema. Give the controller DSN the
`dbmedic_controller` login and the probe DSN the `dbmedic_deployment_probe` login.
The configured relation allowlist still governs each controller action.
