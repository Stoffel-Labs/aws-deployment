# Stoffel Fargate Cross-Region Deployment

Runs a StoffelVM MPC cluster with **each party node in its own AWS region**,
plus an off-chain coordinator in a dedicated region — the same topology as
`../stoffel-ec2-cross-region-deployment`, but every node is a one-off ECS
Fargate task launched fresh per run instead of a long-lived EC2 instance.

## How this differs from stoffel-ec2-cross-region-deployment

| | stoffel-fargate-cross-region-deployment (this) | stoffel-ec2-cross-region-deployment |
|---|---|---|
| Compute | ECS Fargate task, launched fresh per run | One long-lived EC2 instance per node, created once by `cdk deploy` |
| Addressing | Public IP assigned when a task starts — unknown until launch | Elastic IP allocated at `cdk deploy` time — known immediately, before any node ever runs |
| Full-mesh ping | Deferred: S3-published "address book" + an `AddressWaiter` sidecar container polling for it | Immediate: `run-nodes` bakes every peer's address directly into each node's `docker run` invocation |
| Starting a run | `aws ecs run-task` per node, per run, with container overrides supplying every per-run value | `aws ssm send-command` (`AWS-RunShellScript`) per node, per run |
| Logging | ECS `awslogs` log driver, stream named `<role>/Container/<task-id>` | Docker's `awslogs` log driver, stream named `<role>/<run-id>` |
| Program/ids distribution | S3 bucket, downloaded by init containers into task-scoped volumes on every launch | S3 bucket, downloaded once at instance boot and re-synced before every run |
| Billing | Pay only for the seconds a task actually runs — nothing while idle | Pay for every deployed instance continuously, whether or not a run is active |
| eBPF/bpftrace profiling | **Not available** — Fargate tasks can't run `--privileged` or share the host PID namespace | Available (`--input-path-profile`, `make-flamegraph`) |
| Always-on "standing" mesh | **Not ported** (see below) | Available (`standing-deploy`/`standing-run`/...) |

### Why addresses aren't known up front here

A Fargate task's public IP is assigned to its ENI only once the task is
actually `RUNNING` — there's no equivalent of a pre-allocated Elastic IP to
resolve before anything starts. So `run-nodes` here:

1. Launches the coordinator, waits for it to reach `RUNNING`, and resolves
   its public IP (`aws ecs describe-tasks` → `aws ec2
   describe-network-interfaces`).
2. Launches party0 with `STOFFEL_COORD_ADDR` now known, waits for it, and
   resolves *its* public IP.
3. Launches parties 1..N with both `STOFFEL_COORD_ADDR` and
   `STOFFEL_BOOTSTRAP_ADDR` (party0's address) now known.
4. Once every node is `RUNNING` and every address resolved, publishes a
   `coord=<ip>` / `node<i>=<ip>` address book to S3. Every task's
   `AddressWaiter` sidecar (already polling since the task started) picks it
   up, and each node's own container pings every peer from it after its real
   work is done — see `app.py`'s `StoffelCoordinatorStack`/`StoffelPartyStack`
   docstrings.

Each node's *own* advertised address doesn't need this treatment:
`STOFFEL_ADVERTISE_PUBLIC=true` is baked into every party task definition at
synth time, so `entrypoint.sh` resolves its own public address itself, from
inside the running container, rather than being told it as a launch-time
override.

One consequence: unlike the EC2 deployment, `run-nodes --coord-only` cannot
populate any party's public IP in `client-env.sh` (those addresses don't
exist yet), so a client cannot usefully be started until `--parties-only`
has actually launched the parties. The EC2 deployment's
`run-with-clients-first` (start clients before parties, exploiting
known-up-front addresses to shave InputMaskReservation wait time) has no
port here for the same reason — use `run-with-clients` instead.

## Regions

Single source of truth is `regions.conf` (`COORD_REGION` / `PARTY_REGIONS`),
read by both `app.py` (CDK) and `regions` (shell scripts) — edit only there.
Same region assignment as the EC2 cross-region deployment (they're meant to
stay in sync, but check `regions.conf` directly rather than trusting a copy
of it here).

## Task sizing and cost

Coordinator and party tasks are `cpu=1024, memory_limit_mib=2048` (1 vCPU, 2
GiB); the client task is smaller (`cpu=512, memory_limit_mib=1024`). Change
these in `app.py` and redeploy to resize.

Unlike the EC2 deployment, there is no "leave it running overnight" cost to
manage: Fargate bills per-second only while a task is actually `RUNNING`, and
`run-nodes` always tears down any leftover task from a previous invocation
before starting a new one (see `stop_running_tasks` in `ecs-helpers`). A
deployed-but-unused stack costs nothing beyond the CloudFormation
stacks/log groups/S3 bucket themselves (negligible). This is also why this
deployment has no equivalent of the EC2 deployment's `start-nodes`/
`stop-nodes`/`node-status` (nothing to start or stop) or `kill-containers`
(`cleanup-tasks` already covers "stop everything currently running," and
there's no persistent host for a stray container to hide on).

## Prerequisites

- AWS CLI configured (`aws configure`)
- CDK bootstrapped in **every region `regions.conf` lists** (`cdk bootstrap aws://ACCOUNT/REGION` per region)
- Python virtualenv activated (`source .venv/bin/activate`)
- StoffelVM built locally (`cargo build --release` in `../StoffelVM/`) — needed for `run-client`
- Identity files in `../ids/`, uploaded once with `./upload-ids ../ids`
- Docker running locally (only needed at `cdk deploy` time, to build the container images as ECR assets)

## First-time setup

```sh
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt

cdk deploy "Stoffel*"
# or, faster:
cdk deploy "Stoffel*" --concurrency 4

./upload-ids ../ids
```

`extra_hash=str(party_id)` on the party image asset makes all party stacks
publish independently, so `--concurrency` is safe. This also deploys
`StoffelClientStack` — an ECS cluster + task definition for running clients
as one-off Fargate tasks instead of locally (see "Running clients on Fargate
instead of locally" below). It costs nothing while idle, so there's no
reason to deploy it separately or skip it.

`cdk deploy` provisions the ECS clusters and task definitions but starts
nothing — a task only exists for the duration of a `run-nodes` (or
`run-client-fargate`) call.

## Workflow

```sh
# 1. Upload a compiled program to the shared S3 bucket
./upload-program client_mul.stflb

# 2. Start the party nodes (writes client-env.sh and log-env.sh)
./run-nodes client_mul.stflb

# 3. Run a client (in a separate terminal, once nodes are up)
./run-client 0 "input_value"   # client 0
./run-client 1 "input_value"   # client 1
```

To start the cluster and run N clients in one call, use `run-with-clients`
instead of steps 2-3:

```sh
./run-with-clients client_mul.stflb 4 --client-input-count 3
# or, running each client as its own isolated Fargate task:
./run-with-clients client_mul.stflb 4 --client-input-count 3 --fargate
```

## Profiling

Unlike the EC2 deployment, **eBPF/bpftrace-based profiling is not available
here**: ECS Fargate tasks cannot run `--privileged` or share the host PID
namespace, both of which bpftrace's kprobe/uprobe attachment and user-stack
symbol resolution require. There is no Fargate equivalent of
`--input-path-profile` or `make-flamegraph` in this deployment.

The plain cgroup-based peak-memory figure still works (no privileged mode
needed): every node's container prints a `PEAK_MEM_BYTES: <bytes>` line
right before it exits, which `run-exp`/`get-results` already parse into
their output.

If you need bpftrace-level profiling, use `../stoffel-ec2-cross-region-deployment`
instead — same workflow, EC2-backed nodes.

## Running clients on Fargate instead of locally

`run-client` always execs a `stoffel-run --client` binary on your own
machine. `run-client-fargate` is a drop-in alternative with the same CLI
that instead launches that same binary as a one-off ECS Fargate task —
useful when a client needs its own isolated bandwidth/CPU (e.g. running many
concurrent clients for a benchmark without them all competing for one
laptop's uplink), or when you just don't want to keep a local binary built.
This is independent of the party/coordinator compute backend — it works the
same way whether the nodes it's dialing are Fargate tasks (this deployment)
or EC2 instances.

```sh
./run-client-fargate 0 "input_value"   # client 0, in a Fargate task
./run-client-fargate 1 --outputs 2     # output-only client, in a Fargate task
```

It's provisioned by `StoffelClientStack` (`app.py`), deployed once in
`COORD_REGION` alongside the coordinator/party stacks — already included in
`cdk deploy "Stoffel*"`, no separate step needed. Both ways of running a
client talk to the exact same deployed party/coordinator nodes — you can
freely mix them (e.g. `run-client 0 ...` locally while `run-client-fargate 1
...` runs client 1 in Fargate).

## Always-on "standing" mode: not ported

The EC2 deployment has a second operating model (`standing-deploy`/
`standing-run`/`standing-cancel`/`standing-upload-program`) where the
coordinator and every party start once and stay running indefinitely,
admitting individual executions through a small SSM-delivered control-plane
protocol without ever restarting a container — built specifically around
having a persistent instance filesystem to use as an IPC channel.

That mechanism doesn't translate directly to Fargate's one-off `run-task`
model: a genuine port would need an ECS Exec–based (`aws ecs
execute-command`) analog of the same file-based command/event protocol
against a long-running Fargate task or service, which is real additional
design work — not attempted in this pass. If you need an always-on mesh with
ad-hoc execution admission, use `../stoffel-ec2-cross-region-deployment`.

## Benchmarking

```sh
./run-exp client_mul.stflb [n_iterations]
```

Runs `n_iterations` rounds and appends timing and memory metrics per node
(labeled by region) to `results.csv`.

## Scripts

| Script | Description |
|---|---|
| `upload-ids <local-ids-dir>` | Upload identity certs/keys to the shared S3 bucket every task's `IdsDownloader` init container pulls from |
| `upload-program <file.stflb>` | Upload a compiled program to the shared S3 bucket |
| `run-nodes <file.stflb>` | Launch the coordinator, party0, and the remaining parties as Fargate tasks, resolving each one's public IP after it starts, then publish the full-mesh address book |
| `run-client <id> [inputs] [--num-parties <n>] [--threshold <t>]` | Run a client locally against the deployed nodes |
| `run-client-fargate <id> [inputs] [--num-parties <n>] [--threshold <t>]` | Same as `run-client`, but launched as a one-off ECS Fargate task instead of running locally |
| `run-with-clients <file.stflb> <N> [--client-input-count <n>] [--num-parties <n>] [--threshold <t>] [--fargate]` | Start the cluster, then run all `N` clients (optionally each as its own Fargate task) |
| `run-exp <file.stflb> [n]` | Run `n` benchmark iterations, write results to `results.csv` |
| `ping-matrix` | Wait for the last run's party tasks to stop, then build a full-mesh RTT matrix from their ping output |
| `get-results` | `ping-matrix`, plus per-node preprocessing/execution timing and per-round coordinator timings, all from the same CloudWatch logs |
| `get-aws-logs` | Show CloudWatch log group/stream/task info for the last run, across all regions involved |
| `tail-logs <coord\|nodeN>...` | Tail CloudWatch logs for the coordinator and/or one or more parties, in parallel |
| `cleanup-tasks` | Stop every currently running coordinator/party task, across all regions |
| `regions` | Loads `regions.conf` and provides the `party_region()` lookup helper |
| `ecs-helpers` | Shared `get_output`/`task_public_ip`/`stop_running_tasks`/`wait_port` helpers |

## CDK context

| Context key | Default | Description |
|---|---|---|
| `num_nodes` | `4` | Number of party regions (from `regions.conf`) to deploy `StoffelParty*Stack` task definitions for |
| `threshold` | `1` | MPC threshold `t`; `num_nodes` must be >= `2t+1` |

`STOFFEL_AUTH_TOKEN` is not a CDK context value here — like every other
per-run value, `run-nodes` supplies it as a container override (default
`1`), read from the `STOFFEL_AUTH_TOKEN` environment variable if set.

## Notes

- Every run-nodes invocation is a fresh one-off execution (fixed
  `EXECUTION_ID`): a new coordinator/party0/party task per node, every time
  — there's no restart-in-place the way the EC2 deployment's persistent
  instances get one.
- No NAT gateways: every task runs in a public subnet with
  `assignPublicIp=ENABLED`, so there's no need to pay for one per region.
- IAM task roles (granted S3 read on the programs bucket) are used instead
  of SSH or SSM — no key pair or agent to manage.
- The S3 programs bucket and its objects are retained on stack deletion
  (`RemovalPolicy.RETAIN`).
- A stack destroy/redeploy always picks up the latest `StoffelVM`/
  `stoffel-mpc-coordinator` source, since every `run-nodes` launches a fresh
  task from whatever image the most recent `cdk deploy` published — there's
  no stale running container to worry about the way there is on the EC2
  deployment.
