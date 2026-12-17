# Architecture

## Overview

This deployment gives external users a self-service, API-key-authenticated
way to run StoffelVM MPC programs on a shared EC2 cluster, the same goal as
`../stoffel-ec2-user-deployment` - but built around StoffelVM's
`--standing-node` control plane instead of one-container-per-job. The
coordinator and every party start once (`./deploy`) and stay running;
"running a program" becomes admitting a fresh *execution* onto that
already-running mesh, and many executions run concurrently instead of one
job at a time behind a cluster-wide lock.

```
Operator                          Users (API key only)
   |                                    |
   | cdk deploy                        |
   | ./upload-ids                      |
   | ./upload-program <name>           |
   | ./deploy  ---------> [standing mesh: coordinator + N parties, always up]
   |                                    |
   |                          POST /executions {program_name, ...}
   |                                    |
   |                    [submit Lambda -> SSM -> coord-ctl -> coordinator -> parties]
   |                                    |
   |                          GET /executions/{id}      (status)
   |                          GET /executions/{id}/logs
   |                          POST /executions/{id}/cancel
   |                                    |
   |                    user's own MPC client <-> party/coordinator endpoints
```

## Requirements this design satisfies

- **Self-service for users, no AWS credentials needed.** Same API-key
  model as the one-off deployment (API Gateway usage plan + per-user keys
  via `./add-api-key`).
- **Many executions run concurrently.** The standing mesh's whole point is
  serving more than one execution at a time - there is no per-job lock or
  FIFO queue anywhere in this stack (contrast the one-off deployment's
  DynamoDB lock + SQS FIFO queue, needed there because the container itself
  *was* the job).
- **Minimal latency from "submit" to "running".** No container launch in
  the parties' path at all - starting an execution is one SSM command on the
  coordinator's instance, and the coordinator tells the running parties.
- **Program provenance stays operator-controlled.** Because
  `StandingProgramCatalog::load` freezes the program catalog at container
  startup, letting arbitrary users upload-and-run in one step would mean
  any user's new program could force a mesh restart that kills every other
  user's in-flight execution. So staging is operator-only (`./upload-program`
  + `./deploy`); users can only run what's already staged.

## Compute layer

Same shape as the one-off deployment (see `app.py`): one VPC, public
subnets only (no NAT Gateway - every node needs a public IP for external MPC
clients anyway), one coordinator + N party `t4g.small` (Graviton/arm64)
instances, each with
an Elastic IP allocated independently of the instance so every address is a
CloudFormation output the moment `cdk deploy` finishes.

The difference is what runs on them and when:

- **User data** (`cdk deploy` time) only installs Docker, logs into ECR,
  and pre-pulls the coordinator/party images. It does **not** start any
  container - there's nothing to start yet (ids/programs aren't staged, and
  a fresh stack has no reason to guess a topology/threshold).
- **`./deploy`** (operator, over SSM, any time after) is the only thing
  that ever runs `docker run`/`docker rm -f` against these instances. It
  syncs `ids/` and `standing-programs/` from the assets bucket onto each
  instance's local disk, then starts the coordinator and every party
  (`stoffel run-node --standing-node --program-dir ...`), both with
  `--restart unless-stopped`, fresh. The parties get the node roster and
  every execution from the coordinator, which accepts executions only from
  the operator identity (`ids/pub/operator.crt`). Certificates are
  self-signed, so no CA root is checked.
  Mirrors `../stoffel-ec2-cross-region-deployment/standing-deploy`,
  collapsed to a single region.
- Every container carries `--restart unless-stopped`, so `./stop-nodes` +
  `./start-nodes` (pausing compute billing) don't need a `./deploy` in
  between - Docker brings the same containers back once its daemon is up.

Topology (`num_parties`/`threshold`) is fixed at `cdk deploy` time via CDK
context, same bounds as the one-off deployment (`2*threshold+1 <=
num_parties <= 10`). Unlike
`../stoffel-ec2-cross-region-deployment/standing-deploy`, `./deploy` here
always runs the mesh with every deployed party - there's no `--num-parties`
subset option, which removes a whole axis of "what's the live topology
right now" bookkeeping the orchestration Lambdas would otherwise need.
`--threshold` can still be chosen per `./deploy` call (bounded by what's
valid for the deployed party count), since it's purely a `--standing-node`
process flag, not infrastructure.

## User-facing layer

### 1. Program catalog: assets bucket + ProgramsTable

`./upload-program` content-addresses a compiled `.stflb` (the same digest
`StandingProgramCatalog::load` derives, and `stoffel run-node
--print-program-id` prints), uploads it to
`s3://<assets-bucket>/standing-programs/<program_id>.stflb`, and registers
`{name, program_id, client_slots, staged_at}` in `ProgramsTable`
(`client_slots` is what the coordinator needs to know about the program's
clients). Neither step touches
the running mesh - `./deploy` is what syncs the S3 prefix onto every
party's `--program-dir` and restarts the containers so the new entry in the
catalog is actually loaded.

`GET /programs` (`lambdas/list_programs.py`) just scans `ProgramsTable` -
the source of truth for what's *staged*, which may be ahead of what's
*live* on the mesh if `./deploy` hasn't run since the last upload.

### 2. Submit: through the coordinator

`POST /executions` (`lambdas/submit_execution.py`) resolves `program_name` (or
a bare `program_id`) in `ProgramsTable`, builds the client list, and submits
the execution to the coordinator, which picks the execution ID and publishes it
to the parties. The Lambda then writes a `RUNNING` row under that ID to
`ExecutionsTable` and returns the ID. All of it happens within the one request;
there is no queue, lock or background step.

The coordinator takes executions only from the operator identity
(`ids/pub/operator.crt`, see `./generate-operator-id`). `lambdas/coordinator.py`
runs `stoffel coord-ctl submit` over SSM on the coordinator's instance, through
the `/home/ec2-user/coord-ctl` wrapper `./deploy` writes there. That instance is
the only one that gets the operator's private key: it runs the coordinator
anyway, whereas a party holding it could start and cancel executions.

API keys and the operator key are separate on purpose. Every operator may
cancel every execution, and the coordinator reads its operator list only at
startup; API keys can be added and revoked at any time, are rate limited, and
can cancel only what they submitted.

What the coordinator refuses (e.g. the wrong number of clients) comes back as
HTTP 400 with its reason. `RUNNING` means the coordinator accepted the
execution; a party can still refuse it afterwards, which shows in `./get-logs`.

### 3. Cancel

`POST /executions/{id}/cancel` (`lambdas/cancel_execution.py`) checks that the
same API key submitted the execution, runs `coord-ctl abort` the same way, and
records `CANCELLED`. The coordinator tells every party to stop it. An execution
the coordinator no longer knows is answered with HTTP 409.

### 4. Read back: status/logs Lambdas

`GET /executions/{id}` (`get_status.py`) is a plain `ExecutionsTable` read.
`GET /executions/{id}/logs` (`get_logs.py`) has no per-job log stream to
look up (the containers log continuously across every execution), so it
finds each node's *current* stream via `DescribeLogStreams`
latest-by-event-time, then filters by `FilterLogEvents`'
`startTime`/`endTime` bounded to this execution's `created_at`/`finished_at`
- a best-effort time window, since concurrently-running executions on the
same node share that one stream and not every line names its execution. The response also carries `created_at`/`finished_at` back out
so the `get-logs` script can name its local archive after the execution's
own start time rather than fetch time.

Archiving itself is client-side, not part of this Lambda: `./get-logs`
writes its formatted output to `logs/<timestamp>-<execution_id>.txt` on
every call, and `run-program`/`wait-for-execution` call it automatically
once an execution reaches a terminal state - mirroring
`../stoffel-ec2-cross-region-deployment` and
`../stoffel-docker-compose-one-off`'s `logs/<RUN_TS>.txt` snapshot of a
finished run, adapted for many concurrently-in-flight executions (hence the
execution_id suffix, which those single-run-at-a-time deployments don't
need).

### 5. API Gateway + auth

Identical shape to the one-off deployment: one `RestApi`, one default API
key + usage plan (rate limit 5 rps / burst 10 / 1000 req/day), `POST
/executions`, `GET /executions/{id}`, `GET /executions/{id}/logs`, `POST
/executions/{id}/cancel`, `GET /programs`, all `api_key_required=True`.
`./add-api-key <username>` / `./get-api-key [username]` /
`./revoke-api-key <username>` manage additional keys directly via the AWS
CLI, no redeploy needed - unchanged from the one-off deployment.

## End-to-end execution lifecycle

1. Operator: `cdk deploy` → `./generate-operator-id` → `./upload-ids ../ids` →
   `./upload-program client-prod` → `./deploy`. Mesh is up, `client-prod` is
   runnable.
2. User: `POST /executions {"program_name": "client-prod", "n_clients": 2}` →
   the coordinator accepts it, picks its ID and tells the parties → `202
   {execution_id, status: RUNNING}`.
3. User: runs their own MPC client (or `./run-client ... --program client-prod
   --execution-id <id>`) against the endpoints in the web site's `config.json`;
   `GET /executions/{id}`, `GET /executions/{id}/logs` and `POST
   /executions/{id}/cancel` as needed.

## Key design decisions

- **No queue, no cluster lock.** The one-off deployment needs both because
  the container *is* the job. Here the mesh already supports concurrent
  executions, and the coordinator takes concurrent submissions.
- **Program staging is operator-only, deliberately.** Not a limitation of
  what could be built (S3 presign + a content-addressed key would work
  technically), but a product decision: letting any user's upload force a
  mesh-wide restart that interrupts every other in-flight execution isn't
  something a shared multi-tenant deployment should hand to every caller.
- **`get-results`/`ping-matrix` don't exist here.** Both depended on the
  one-off deployment's containers pinging peers and printing benchmark
  markers right before exiting - there is no "container exits" event in
  standing mode to hang that on.

## Where things live

| Concern | File |
|---|---|
| Infra (VPC, instances, tables, Lambdas, API) | `app.py` |
| Start/abort executions on the coordinator over SSM | `lambdas/coordinator.py` |
| API Lambdas | `lambdas/*.py` |
| Create the operator identity | `generate-operator-id` |
| Start/restart the standing mesh | `deploy` |
| Stage a program (operator) | `upload-program` |
| Sync identity certs/keys (operator) | `upload-ids` |
| Direct debug run, bypassing the API (operator) | `run` |
| Submit/poll/fetch logs/cancel (users) | `run-program`, `get-execution-status`, `wait-for-execution`, `get-logs`, `cancel-execution`, `list-programs` |
| Run an MPC client against a live execution | `run-client` |
