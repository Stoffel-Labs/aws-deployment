# Stoffel EC2 User Deployment

Runs a StoffelVM MPC cluster on EC2 instances with a self-service API
layer so external users can submit and run programs without AWS
credentials of their own and without racing each other for the shared cluster.

## Setup

1. Load the submodules: `git submodule update --init --recursive`.
2. Build the `stoffel` binary: `cd StoffelVM && cargo build --release`.
3. Build the MPC programs used by the deployments below: `./build-programs`
   (compiles everything under `src/` into `.stflb` bytecode in `programs/`).

New programs can be added by creating `*.stfl` and `Stoffel.toml` files under a new directory in `src/`.

## Running MPC Programs

Needs only the API key given to you by the operator - no AWS CLI, no
credentials. `API_URL` defaults to this deployment's endpoint, so you only
need to set it if pointing at a different deployment:

```sh
API_KEY=<api-key-value> ./run-program aes.stflb --num-parties 5 --threshold 1
```

This presigns an upload, PUTs the file to S3, submits the job, and prints a
message every 5s while it's `QUEUED`. It exits as soon as the job is no
longer `QUEUED` - normally that means `RUNNING` (printing the party/
coordinator endpoints), but it also exits immediately if the job reaches a
terminal state before ever running.

How many clients take part, and what each one sends and receives, is read from
the program. Only a program that loops over `ClientStore.get_number_clients()`
accepts any number of clients; say how many with `--n-clients <n>`, otherwise
the job is refused.

### Open admission

By default client slot `i` belongs to `client<i>` of `../ids`. With `--open`
the slots go to whoever joins first, without registering anyone beforehand:

```sh
./run-program ../programs/voting.stflb --open
./run-client --client-slot 0-2 --cert me.crt --key me.der 1     # each voter, with their own certificate
```

Any certificate will do, also a self-signed one. To make one:

```sh
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 365 \
    -subj /CN=me -keyout me.pem -outform DER -out me.crt
openssl pkcs8 -topk8 -nocrypt -in me.pem -outform DER -out me.der
```

`--client-slot` names one slot, such as `3`, or a range, such as `0-2`, of which the
client gets the lowest free one. Only open jobs take it: in any other job a client
takes the slot its certificate is registered for, and passing `--client-slot` fails. The program fixes what each slot sends and
receives, so it should number clients with the same role consecutively: all slots
of a range have to take the same inputs, or all be output-only. Their outputs may
differ.
One certificate gets one slot. `./run-client 0 --client-slot 0-2 1` uses `client0`
of `../ids`.

The program runs as soon as every slot is taken and every input has arrived.
The job fails if that takes too long: by default 30 minutes to join and an hour
to send the inputs, both counted from the start of the job (`--join-timeout`
and `--input-timeout`, in seconds). Anyone who can reach the coordinator and
knows the execution ID can take a slot, and one person can take several with
several certificates.

### Submitting now, fetching the outputs later

By default a client submits its inputs and stays until it has its outputs. It can
also leave in between and come back:

```sh
./run-program ../programs/voting.stflb --output-retention 600
./run-client 0 1 --submit-only
./run-client 0 --outputs-only
```

`--submit-only` still waits until all clients have joined, because the parties
only hand out the input masks then. `--outputs-only` waits for the program to
finish. Use the same certificate, but no `--client-slot`: the coordinator knows
which slot the certificate has.

`--output-retention` (at most 3600) is how many seconds after the program
finished the outputs can still be fetched. The job is `SUCCEEDED` right away,
but the next one only starts after that time. Without it the coordinator is
stopped, and the outputs are gone, within seconds of the job's end.

### Following a job

Job status values: `QUEUED` → `RUNNING` → `SUCCEEDED` | `FAILED`. Three more
scripts cover what happens after `run-program` exits at `RUNNING`:

```sh
./get-program-status <job_id>   # one-shot status check
./wait-for-program <job_id>     # polls every 5s, printing each status, until it
                                 # reaches SUCCEEDED or FAILED
./get-logs <job_id>             # fetch coordinator/party logs, readable format
./get-results <job_id>          # wait for the job to finish, then aggregate
                                 # its ping RTTs + benchmark timings into a
                                 # CSV (results.csv by default)
```

`get-logs` works once the job has reached `RUNNING` (log stream names are
recorded at the same time as `endpoints`), though the output is
partial/incomplete until the job actually finishes.

## Full Example

This example runs the AES program that is in the `src` directory.
We assume you have cloned the repository and are in the root directory.

```
git submodule update --init --recursive
cd StoffelVM
cargo build --release
cd ..
./build-programs
cd stoffel-ec2-user-deployment
export API_KEY=<api-key-value>
./run-program ../programs/aes.stflb --num-parties 5 --threshold 1   # prints job ID
./wait-for-program <job_id>
./get-logs <job_id>
./get-results <job_id>
```

## Operator notes

Each job's coordinator registers the uploaded program itself and mints the
execution ID, so this deployment needs no coordinator operator key.

### Killing a job

```sh
./kill-job <job_id>
```

Cancels one job, queued or running, and leaves every other job alone. A
running job's containers are removed, and the job lock is released so the
next queued job starts. Use it on a job that is stuck in `RUNNING`, for
example one whose run hit the state machine's 3-hour timeout: such a run ends
without releasing the lock, so every job behind it stays `QUEUED` until the
stuck job is killed. `./drain-and-stop` instead stops every job and empties
the queue.

### Certificate trust

The coordinator, the parties and `run-client` are addressed by IP address and
use the self-signed identities from `../ids`, so they all run with
`--allow-self-signed-cohort` (`run-coord` directly, the parties through
`STOFFEL_ALLOW_SELF_SIGNED_COHORT=true`): TLS encrypts every connection but
does not authenticate the peer. `run-coord` and `stoffel run-node` refuse a
non-loopback endpoint without an explicit trust choice. Pinning a cohort CA
root (`--cohort-ca-root`) requires addressing the coordinator and parties by
the DNS names their certificates carry; see StoffelVM's README, "Cohort CA
root and endpoint addressing".

### Deploying

The instances are Graviton (`t4g.small`, arm64) and the images are built for
arm64, so they build natively on an arm64 machine. The Amazon Linux 2023 AMI
is pinned in `cdk.context.json`, so a new AMI release never replaces the
instances on an unrelated `cdk deploy`. To move to a newer AMI deliberately:
`npx cdk context --reset <ssm:...al2023-ami-kernel-6.1-arm64... key>`.

`./cdk-deploy-reuse-images [cdk deploy args...]` deploys without rebuilding
either image: it reuses the coordinator and party images the stack currently
runs (from its `CoordImageUri`/`PartyImageUri` outputs), so infrastructure or
Lambda changes don't wait on `docker build` and don't pick up local edits in
`../StoffelVM` or `../stoffel-mpc-coordinator`. Pass the same
`-c auth_token=...` the stack was deployed with, if any, or the instances
restart.
