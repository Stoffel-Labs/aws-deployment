# Stoffel EC2 Cross-Region Deployment

Runs a 10-party StoffelVM MPC cluster with **each party node in its own AWS
region**, plus an off-chain coordinator in a dedicated region — the same
topology as `../stoffel-fargate-cross-region-deployment`, but on long-lived
EC2 instances instead of ECS Fargate tasks.

## How this differs from stoffel-fargate-cross-region-deployment

| | stoffel-fargate-cross-region-deployment | stoffel-ec2-cross-region-deployment |
|---|---|---|
| Compute | ECS Fargate task, launched fresh per run | One long-lived EC2 instance per node, created once by `cdk deploy` |
| Addressing | Public IP assigned when a task starts — unknown until launch | **Elastic IP allocated at `cdk deploy` time** — known immediately, before any node ever runs |
| Full-mesh ping | Deferred: S3-published "address book" + an `AddressWaiter` sidecar container polling for it | Immediate: `run-nodes` bakes every peer's address directly into each node's `docker run` invocation, since every address is already known |
| Starting a run | `ecs run-task` per node, per run | `aws ssm send-command` (`AWS-RunShellScript`) per node, per run — pulls the image, downloads the program, and does `docker run -d` |
| Logging | ECS `awslogs` log driver | Docker's built-in `awslogs` log driver, same CloudWatch Logs API underneath |
| Program distribution | S3 bucket, downloaded by an init container into a task-scoped volume | S3 bucket, downloaded by the SSM-delivered script directly onto the instance's disk |
| Billing | Pay only while a task is running | Pay for 11 running instances continuously, whether or not a run is active |

### Why this fixes the "addresses aren't known" problem

The Fargate cross-region deployment can't know any node's public IP until
that node's Fargate task actually starts (ENI attachment happens at launch).
That forced a deferred design: every node pings blind, publishing an
"address book" to S3 only after every node has launched, with each
container's own entry_point polling S3 for it before it can ping anyone.

EC2 Elastic IPs don't have that constraint — `ec2.CfnEIP` is allocated as
its own resource, independent of instance launch, so it's a plain
CloudFormation output the moment `cdk deploy` finishes. `run-nodes` reads
every stack's `PublicIp` output up front (see "Resolve stack outputs" in
`run-nodes`) and builds the complete `name=ip` address book *before starting
anything*. That address book gets embedded directly into every node's
`docker run` command, so each node can ping every peer immediately after
finishing its own work — no waiting on a file, no sidecar container, no
polling loop.

This also simplifies orchestration: the Fargate version has to launch
party0 first, wait for its ENI's public IP, and only then compute the
bootstrap address for parties 1-9. Here, party0's address is already known,
so `run-nodes` only waits for party0's *container* to actually start (the
underlying P2P bootstrap protocol still needs party0 listening before others
dial it) — it never needs to look up an IP mid-run.

## Regions

Single source of truth is `regions.conf` (`COORD_REGION` / `PARTY_REGIONS`),
read by both `app.py` (CDK) and `regions` (shell scripts) — edit only there.
Same region assignment as the Fargate cross-region deployment:

| Node | Region |
|---|---|
| Coordinator | us-east-1 |
| party0 | us-east-2 |
| party1 | us-west-1 |
| party2 | us-west-2 |
| party3 | ca-central-1 |
| party4 | eu-west-1 |
| party5 | eu-west-2 |
| party6 | eu-central-1 |
| party7 | ap-southeast-1 |
| party8 | ap-southeast-2 |
| party9 | ap-northeast-1 |

## Instance type and cost

All 11 nodes use `INSTANCE_TYPE` in `app.py` (currently `t3.small`) — change
that one constant and `cdk deploy` to resize every node.

Because instances are long-lived rather than billed per-run, cost is driven
by how long the stack stays deployed, not how many experiments you run:

- `t3.small` (2 vCPU, 2 GiB, current default): roughly **$180-200/mo** if
  left running 24/7 (~$0.021-0.027/hr/instance x 11 instances, plus a few
  dollars for EBS root volumes). Elastic IPs are free while attached to a
  running instance.
- `c5.2xlarge` (8 vCPU, 16 GiB, compute-optimized, no CPU credits): roughly
  **$2,700/mo** at 24/7 — about 16x `t3.small`. Only worth it for real
  benchmark runs, not day-to-day development.

Since nothing about the CDK stacks depends on instance size, the cheap
default is safe to leave deployed for iterating on the deployment itself;
bump `INSTANCE_TYPE` only when you're about to run real benchmarks, and
`cdk destroy` (or stop the instances — see below) when you're done.

Pausing without destroying: `aws ec2 stop-instances --region <region>
--instance-ids <id>` stops billing for compute (EBS still bills a small
amount) while keeping the instance, its Elastic IP association, and
everything else intact — `start-instances` brings it back with the same
public IP. There's no bundled script for this since it's a two-line AWS CLI
call per region; ask if you want one added.

## Prerequisites

- AWS CLI configured (`aws configure`)
- CDK bootstrapped in **every region above** (`cdk bootstrap aws://ACCOUNT/REGION` per region, or `cdk bootstrap --trust ACCOUNT aws://ACCOUNT/us-east-1 aws://ACCOUNT/us-east-2 ...`)
- Python virtualenv activated (`source .venv/bin/activate`)
- StoffelVM built locally (`cargo build --release` in `../StoffelVM/`) — needed for `run-client`
- Identity files in `../ids/`
- Docker running locally (only needed at `cdk deploy` time, to build the two container images)

## First-time setup

```sh
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt

cdk deploy "Stoffel*"
# or, faster:
cdk deploy "Stoffel*" --concurrency 4
```

Same `extra_hash=str(party_id)` trick as the Fargate deployment is used on
the party image asset, so all 10 party stacks publish independently and
`--concurrency` is safe.

This also deploys `StoffelClientStack` — an optional ECS Fargate cluster +
task definition for running clients as one-off Fargate tasks instead of
locally (see "Running clients on Fargate instead of locally" below). It
costs nothing while idle, so there's no reason to deploy it separately or
skip it.

`cdk deploy` provisions the EC2 instances and Elastic IPs but does **not**
start any containers — instances just sit there running Docker, waiting for
`run-nodes` to tell them what to do via SSM. It can take ~30-60s after an
instance first boots before its SSM agent registers; if `run-nodes` fails
with an SSM error immediately after a fresh deploy, wait a minute and retry.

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
```

## Profiling

Both images ship `bpftrace`. `run-nodes` launches it automatically in the
background inside every node's and the coordinator's container (targeting
`stoffel-run`/`run-coord` by process name, via `/app/profile.bt` — an
on-CPU stack sampler + per-syscall latency histogram, see that file's header
for details) — no flag needed, it's on for every run. Getting bpftrace to
attach requires the containers to run `--privileged` with `/sys/kernel/debug`
bind-mounted in and `--pid=host`; all three are added automatically. This is
a single-tenant, operator-owned deployment, so that tradeoff is made without
asking.

`--pid=host` specifically is what makes user-stack *symbols* (not just
attaching) work: `profile:hz` samples carry the PID as seen from the
kernel's root PID namespace, and bpftrace resolves each frame by opening
`/proc/<pid>/exe` — without `--pid=host` that lookup runs against the
container's own remapped `/proc`, where that PID doesn't exist, so every
user frame prints as a raw address even though bpftrace attached and
sampled successfully.

Output is written to `/home/ec2-user/profiles/<name>.bpftrace.txt` on each
instance's own disk (not inside the container), so it survives the
coordinator's container being force-killed (`docker rm -f`, no graceful
shutdown) on every subsequent run — `profile.bt` flushes its maps every 20s
for exactly that reason, rather than only at process exit. `./get-results`
pulls every instance's file down into `profiles/<RUN_TS>/<name>.bpftrace.txt`
(`RUN_TS` from `run-env.sh`, shared with that same run's `client-logs/<RUN_TS>/`
and `logs/<RUN_TS>.txt`) alongside everything else it already collects.

Both images build with `PROFILE_BUILD=true` by default (`app.py`'s
`build_args`), which keeps `stoffel-run`/`run-coord` unstripped with frame
pointers — the other half of clean user-stack symbolication, since even
with `--pid=host` a stripped binary or an unwind that loses the frame chain
after one hop still prints addresses. Kernel stacks resolve via kallsyms
regardless of either setting.

## Running clients on Fargate instead of locally

`run-client` always execs a `stoffel-run --client` binary on your own
machine. `run-client-fargate` is a drop-in alternative with the same CLI
that instead launches that same binary as a one-off ECS Fargate task —
useful when a client needs its own isolated bandwidth/CPU (e.g. running
many concurrent clients for a benchmark without them all competing for one
laptop's uplink), or when you just don't want to keep a local binary built.

```sh
./run-client-fargate 0 "input_value"   # client 0, in a Fargate task
./run-client-fargate 1 --outputs 2     # output-only client, in a Fargate task
```

It's provisioned by `StoffelClientStack` (`app.py`), deployed once in
`COORD_REGION` alongside the coordinator/party stacks — already included in
`cdk deploy "Stoffel*"`, no separate step needed. Unlike
`StoffelCoordinatorStack`/`StoffelPartyStack`, it costs nothing while idle:
it's just an ECS cluster + task definition (no EC2 instances, no NAT
gateway), and Fargate is billed only for the ~1-2 minutes a client task
actually runs.

Both ways of running a client talk to the exact same deployed party/
coordinator nodes — `run-nodes` doesn't need to know or care which one you
use, and you can freely mix them (e.g. `run-client 0 ...` locally while
`run-client-fargate 1 ...` runs client 1 in Fargate) since each client's
`ids/` cert identifies it independently of how its process was launched.

The client task pulls `ids/` from the same S3 bucket the party instances
use (see `StoffelPartyStack`'s docstring) via an init container, since
Fargate can't mount S3 directly and the StoffelVM runtime image doesn't
bundle the AWS CLI — the same pattern `stoffel-fargate-cross-region-deployment`
uses for its party tasks. `run-client-fargate` blocks until the task stops,
then prints its CloudWatch logs and exits with the container's exit code,
so it behaves like a local `run-client` call from the caller's point of
view.

## Standing mode: always-on nodes, ad-hoc executions

Everything above is the *one-off* workflow: `run-nodes` replaces every
node's container for each run (`docker rm -f` + `docker run -d`), baking in
a single fixed program and execution ID. **Standing mode** is a different
operating model, built on StoffelVM's `--standing-node` support: the
coordinator and every party start once and stay running indefinitely, and
individual *executions* of *any already-staged program* are admitted at
runtime through a small control-plane protocol — no container restart per
run.

By default, **nothing here ever restarts a container**. Only
`standing-deploy` does; run it once to bring the mesh up, and again only
when you want it to pick up newly-uploaded programs, a rotated `ids/` tree,
or a new image.

```sh
# 1. Bring up the persistent mesh (coordinator + every party), once.
#    Re-run this any time you want the mesh itself to restart.
./standing-deploy

# 2. Stage a compiled program onto every party's disk, content-addressed.
#    Never touches the running containers.
./standing-upload-program client_mul.stflb

# 3. Redeploy so the already-running nodes pick up the newly-staged program
#    — each standing node loads its whole program catalog once at container
#    startup and never rescans afterward, so this step is unavoidable.
./standing-deploy

# 4. Admit and start an execution of that program on the live mesh. Never
#    touches the containers; can be run many times, for many programs,
#    without ever repeating steps 1 or 3.
./standing-run client_mul.stflb --n-clients 1

# 5. Run a client exactly like the one-off workflow — standing-run writes
#    the same client-env.sh run-nodes always has.
./run-client 0 "input_value"
```

Cancel a still-preparing or running execution early with
`./standing-cancel <execution-id>`.

Key differences from the one-off workflow:

- **Topology is fixed at `standing-deploy` time**, not chosen per run:
  `--num-parties`/`--threshold` become baked into every node's
  `--standing-node` invocation, recorded in `standing-env.sh`, and every
  `standing-run` afterward is stuck with them until the next
  `standing-deploy`.
- **A program must be staged before it's runnable.** `standing-upload-program`
  content-addresses the `.stflb` (the same digest `stoffel-run
  --print-program-id` derives) and uploads it to a dedicated
  `standing-programs/` S3 prefix; `standing-deploy` syncs that whole prefix
  onto every party instance's `--program-dir` and restarts the containers so
  they reload their catalog. There is no live reload — see
  `StandingProgramCatalog::load` in StoffelVM.
- **Many executions, many programs, one mesh.** `standing-run` can be called
  repeatedly for different programs (or the same program with different
  clients/inputs) without ever touching the containers — each call allocates
  a fresh execution ID and admits it via a `prepare` control command, mirroring
  `docker/standing-concurrency/acceptance.py` in the StoffelVM repo, just
  delivered over SSM instead of a local filesystem mount (parties here live in
  separate regions with no shared disk).
- **Coordinator runs without `--one-off`** and stays up across every
  execution, instead of registering exactly one execution and shutting
  itself down.

If your deployment requires an auth token, pass it via CDK context at
deploy time — same as the Fargate deployment. It's written into each
instance's user data (`/etc/stoffel-env`) and picked up by `run-nodes` via
`docker run --env-file`, so it doesn't need to be re-supplied per run:

```sh
cdk deploy --all --context auth_token=<token>
```

Changing the token requires a redeploy that replaces the instance (user
data only runs on first boot) — a plain `cdk deploy` with a new
`auth_token` won't retroactively update an already-running instance.

## Benchmarking

```sh
./run-exp client_mul.stflb [n_iterations]
```

Runs `n_iterations` rounds and appends timing and memory metrics per node
(labeled by region) to `results.csv`.

## Scripts

| Script | Description |
|---|---|
| `upload-program <file.stflb>` | Upload a compiled program to the shared S3 bucket |
| `run-nodes <file.stflb>` | Resolve every node's address, then start the coordinator, party0, and parties 1-9 via SSM |
| `run-client <id> [inputs] [--num-parties <n>] [--threshold <t>]` | Run a client locally against the deployed nodes |
| `run-client-fargate <id> [inputs] [--num-parties <n>] [--threshold <t>]` | Same as `run-client`, but launched as a one-off ECS Fargate task instead of running locally (see "Running clients on Fargate instead of locally") |
| `run-with-clients <file.stflb> <N> [--client-input-count <n>] [--num-parties <n>] [--threshold <t>]` | Start the cluster with `--input-total` set for `N` clients, then run all `N` clients |
| `run-exp <file.stflb> [n]` | Run `n` benchmark iterations, write results to `results.csv` |
| `ping-matrix` | Wait for the last run's containers to stop, then build a full-mesh RTT matrix from their ping output |
| `get-aws-logs` | Show CloudWatch log group/stream info for the last run, across all regions involved |
| `tail-logs <coord\|nodeN>...` | Tail CloudWatch logs for the coordinator and/or one or more parties, in parallel |
| `cleanup-tasks` | Stop the running one-off container (if any) on every node's instance, across all 11 regions — does not touch standing-mode containers (different container name) |
| `regions` | Loads `regions.conf` and provides the `party_region()` lookup helper, sourced by the other scripts |
| `ssm-helpers` | Shared `get_output`/`send_ssm`/`wait_ssm`/`standing_pool_id` helpers, sourced by the standing-* scripts |
| `standing-deploy [--num-parties <n>] [--threshold <t>]` | (Re)start the persistent standing coordinator + every party. The only standing-* script that ever restarts a container |
| `standing-upload-program <file.stflb>` | Content-address a program and upload it for standing nodes to pick up on their next `standing-deploy` |
| `standing-run <file.stflb\|program-id> [--n-clients <n>] [--entry <name>]` | Admit and start one execution on the already-running standing mesh; writes `client-env.sh` |
| `standing-cancel <execution-id>` | Cancel a still-preparing or running standing execution |

## CDK context

| Context key | Default | Description |
|---|---|---|
| `auth_token` | `""` | `STOFFEL_AUTH_TOKEN`, baked into every instance's `/etc/stoffel-env` at deploy time |
| `num_nodes` | `4` | Number of party regions (from `regions.conf`) to deploy persistent instances for |
| `threshold` | `1` | MPC threshold `t`; `num_nodes` must be >= `2t+1` |

## Notes

- Every node's container is named `stoffel-run` and is replaced (`docker rm
  -f` then `docker run -d`) on every `run-nodes` call — same restart-per-run
  behavior as the Fargate deployment's coordinator/party0, just applied
  uniformly to every node here since compute is persistent.
- No NAT gateways: every instance runs in a public subnet with a public IP
  (`associate_public_ip_address=True`), so there's no need to pay for one
  per region.
- SSM Run Command (`ssm_session_permissions=True` on each instance) is used
  instead of SSH — no key pair to manage, and it works the same way whether
  you're on a laptop or CI.
- The S3 programs bucket and its objects are retained on stack deletion
  (`RemovalPolicy.RETAIN`), matching the Fargate deployment.
- `docker pull` runs before every `docker run`, so a `cdk deploy` that
  changes the image (StoffelVM/coordinator source changed) is picked up by
  the very next `run-nodes` — no need to replace or reboot the instance.
