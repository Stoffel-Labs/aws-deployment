# Stoffel Docker Compose

Runs a StoffelVM MPC cluster locally with Docker Compose, in two ways:

| Mode | Start with | Coordinator | Containers | Executions |
|---|---|---|---|---|
| One-off | `./run-nodes <program>` | `run-coord --one-off`, exits with the run | Fresh per run (`down -v` + `up`) | Exactly one, the program the cluster was started with |
| Standing | `./deploy` | Long-lived | Started once, stay up | Many, submitted to the coordinator with `./run` |

One-off and standing are separate Compose projects (`stoffel-one-off` on
`172.28.0.0/16`, `stoffel-standing` on `172.29.0.0/16`) with their own volumes.
No host ports are published (except with `./deploy --browser`), since clients run as
containers on the cluster's network, so a one-off cluster and a standing mesh can run at the same time.

## Prerequisites

- Docker running locally
- Identity files in `../ids` (`nodes/node<i>`, `clients/client<i>`, `coord`), or
  for pinned certificates a set from `./gen-cohort-ids` (see "Certificate trust")
- Compiled programs in `../programs/` (`../build-programs`); scripts take a
  program by name, e.g. `client-prod` for `../programs/client-prod.stflb`

Images are built from `../StoffelVM` and `../stoffel-mpc-coordinator` on first
use. The standing scripts also build them into a `stoffel-tools` image, which they
read programs with.

## One-off runs

```sh
# Cluster + 2 clients, in one go:
./run-with-clients client-prod 2

# Or step by step:
./run-nodes client-prod
./run-client 0 "1,2"
./run-client 1 "3,4"

./get-results                # RTT matrix, PP/EXEC times, per-round durations -> ping-matrix.csv
```

`run-nodes` options: `--num-parties <n>` (default 5; HoneyBadger needs at least 5), `--threshold <t>` (1),
`--backend avss|honeybadger`, `--curve <curve>`, and network shaping with
`--loss <pct>`, `--bandwidth <mbit>`, `--delay <ms>`.

The program says how many clients there are and what each one sends and
receives. Client slot `i` belongs to `client<i>` of `../ids`. Only a program that
takes any number of clients needs `--n-input-clients <n>`. The coordinator makes
up the execution ID, and `run-nodes` saves it for `run-client`.

Each run is named by a timestamp (`RUN_TS`): its logs go to
`logs/one-off/<RUN_TS>.txt` (saved when the next run starts), client output to
`client-logs/<RUN_TS>/`, and bpftrace profiles to `profiles/<RUN_TS>/` (render
one with `./make-flamegraph profiles/<RUN_TS>/node0.bpftrace.txt`).

### Experiments

- `./run-exp <N> <program> [run-nodes options...]`: N runs, each followed by
  `get-results`, then min/max/avg across runs (`values/run-<i>.csv`).
- `./run-delay-sweep <program> --delay-start <ms> --delay-step <ms> --num-steps <n> --results-dir <dir> [...]`:
  one `run-with-clients` per delay; other options (e.g. `--backend`) are passed through.
- `./plot-delay-sweep <results-dir>`: plots a sweep's per-round durations.

## Standing mesh

```sh
./upload-program client-prod                 # stage it (content-addressed); deploy needs at least one
./deploy --num-parties 5 --threshold 1       # start the mesh; picks up staged programs
./run client-prod                            # start an execution, prints its ID
./run-client 0 "1,2"                         # clients default to the last ./run
./run-client 1 "3,4"

# Or start one and run all its clients in one go:
./run-with-clients client-prod 2 --standing

./cancel [execution-id]                      # stop it early (default: last ./run)
```

`./run` submits the execution to the coordinator, which makes up its ID and tells
the parties. The coordinator accepts this only from the operator, an identity
`./deploy` creates in `state/standing/operator/`. The outputs can be fetched for
60 seconds after the parties are done.

By default `client<i>` of `../ids` takes client slot `i` of the program.
`--clients client3.crt:0,client4.crt:1` assigns the slots differently. With
`--open`, each slot goes to whoever asks for it first, with any certificate:

```sh
./run voting --open
./run-client 7 1                             # any client ID, the lowest free slot
./run-client 8 0 --client-slot 2             # or a particular one
```

### Browser examples

The voting and calculator pages of `../stoffel-ec2-user-deployment-persistent/web` also
run against the local mesh:

```sh
./upload-program voting; ./upload-program calculator
./deploy --browser
./serve-web                                  # prints the links and the API key
```

Open `https://localhost/` and accept the warning about the self-signed certificate. The
open election works right away. The others need passkeys: register one per client at
`https://localhost/register?label=<name>`, then run `./deploy --browser` again, because
the parties read the registered clients at startup. Registering adds the client to the
mesh's identity set (`pub/clients/client-<...>.crt`). Only this machine can connect.

### Programs

The parties load their programs once at startup, so a newly uploaded or rebuilt
program needs another `./deploy`, which restarts the mesh and interrupts every
execution in flight. `./run` and `./cancel` never touch the containers.

Standing parties prepare for a program before its clients are known. They can't
run one that compares or divides secret values, has a loop whose size the
compiler can't determine, or takes any number of clients; `./upload-program`
refuses those. Run them one-off.

Preprocessing (named volumes), the operator identity, staged programs and the pool ID
survive redeploys. A party's volume only works with the certificate it was created
with, so a mesh with other certificates, or another `--num-parties` or
`--threshold`, uses its own volumes and starts preprocessing from scratch. To reset
everything:

```sh
docker compose --project-name stoffel-standing -f state/standing/docker-compose.yml down
docker volume ls -q --filter label=com.docker.compose.project=stoffel-standing | xargs docker volume rm
rm -rf state/standing
```

## Certificate trust

Every coordinator, party and client connection uses mutual TLS. Clients reach
the coordinator and parties by their compose service names (`coordinator:31415`,
`party<i>:<rpc-port>`). Which certificates are trusted is chosen when a cluster
starts, with `STOFFEL_COHORT_TRUST`, and recorded in `state/<mode>/env` so
`./run` and `./run-client` follow it:

| `STOFFEL_COHORT_TRUST` | Identities | Every process runs with |
|---|---|---|
| `self-signed` (default) | `../ids` | `--allow-self-signed-cohort`: connections are encrypted, peers are not authenticated |
| `pinned` | `state/cohort-ids` from `./gen-cohort-ids` | `--cohort-ca-root`: clients accept only coordinator/party certificates issued under stoffel-ca's root that name the service they dialed; the coordinator and parties accept only client certificates issued under it |

```sh
./gen-cohort-ids                                   # once; rerun with --force within 24 h of use
STOFFEL_COHORT_TRUST=pinned ./run-with-clients client-prod 2
STOFFEL_COHORT_TRUST=pinned ./deploy               # standing mesh, then ./run and ./run-client as usual
```

`./gen-cohort-ids [--num-parties <n>] [--num-clients <n>] [--stoffel-ca <dir>] [--force]`
runs a disposable stoffel-ca (default checkout: `../../stoffel-ca`, branch
`impl/ca-mvp-astra-candidate` or later) in a privileged Linux container
(`cohort-ca/`) and destroys it afterwards:

- stoffel-ca provisions its own root and issues the **client** certificates
  through its real flow: each client generates its key, AAS grants and admits
  it, and the signer signs it. They are valid for 24 hours, stoffel-ca's maximum.
- stoffel-ca cannot issue coordinator, operator and party certificates yet, so those
  (DNS names `coordinator`, `operator` and `party<i>`, valid 30 days) are signed **outside
  stoffel-ca with the issuer key read from the signer's custody**. This is an
  interim, test-only shortcut: the key must not leave the CA in any real
  deployment, and the step goes away once stoffel-ca issues infrastructure
  certificates itself.

Since the CA's state is discarded, nothing issued can be revoked or renewed;
rerun `./gen-cohort-ids --force` for a fresh set and restart the cluster. The first run compiles stoffel-ca and
takes several minutes.

## Clients

`./run-client <client_id> [inputs [client_slot]] [--client-slot <slot> | <first>-<last>] [--submit-only|--outputs-only] [--program <name>] [--execution-id <id>] [--delay <ms>] [--one-off|--standing]`

Targets the cluster most recently started or used, and takes its topology from
there. A registered client takes the client slot its certificate is registered
for, so it passes no `--client-slot`; the parties refuse one. In an open
execution (`./run --open`), `--client-slot` is the slot to take: one, or the
lowest free one of a range such as `1-5` (default: the lowest free slot). The
program fixes what each slot sends and receives, so an output-only client just leaves out
the inputs: `./run-client 1`. `--delay` shapes only
that client's traffic, independent of the cluster's `--delay`.

By default a client submits its inputs and stays until it has its outputs. It can
also leave in between and come back:

```sh
./run-nodes client-prod --output-retention 600   # keep the outputs for 10 minutes
./run-client 0 "1,2" --submit-only
./run-client 1 "3,4" --submit-only
./run-client 0 --outputs-only
```

`--submit-only` still waits until all clients have joined, because the parties
only hand out the input masks then, so start those clients at the same time.
`--outputs-only` waits for the program to finish. Use the same client ID, but
no `--client-slot`: the coordinator knows the client's slot. The coordinator exits
`--output-retention` seconds (default 30) after the program finished, and the
outputs are gone then. A standing mesh keeps them for 60 seconds.

## Files

| Path | What |
|---|---|
| `common` | Shared shell helpers (paths, Compose wrappers, submitting executions) |
| `gen-docker-compose` | Generates the compose file for a mode; called by `run-nodes`/`deploy` |
| `client-entrypoint` | Client container entrypoint (netem, then `stoffel run-node --client` with the cluster's trust flags) |
| `serve-web` | Serves the browser examples and their API for the standing mesh |
| `gen-cohort-ids`, `cohort-ca/` | Issues a pinned identity set with a disposable stoffel-ca (see "Certificate trust") |
| `profile-pid.bt` | Per-PID bpftrace profile used by one-off containers |
| `state/` (gitignored) | Generated compose files, current topology and trust mode, standing pool ID, programs, party certs, operator identity, last execution, browser certificate, passkey registrations, `cohort-ids/` |
| `logs/`, `client-logs/`, `profiles/` (gitignored) | Run output |
