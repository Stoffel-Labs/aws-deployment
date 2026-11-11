# Stoffel Docker Compose

Runs a StoffelVM MPC cluster locally with Docker Compose, in three ways:

| Mode | Start with | Coordinator | Containers | Executions |
|---|---|---|---|---|
| One-off | `./run-nodes <program>` | `run-coord --one-off`, exits with the run | Fresh per run (`down -v` + `up`) | Exactly one, the program the cluster was started with |
| One-off without coordinator | `./run-nodes <program> --no-coord` | None | Fresh per run | Exactly one; parties collect client inputs directly |
| Standing | `./deploy` | Long-lived | Started once, stay up | Many, admitted at runtime with `./run` |

A standing mesh always needs a coordinator: `stoffel-run --standing-node`
requires `--off-chain-coord` and registers every execution it admits with it.
Running without a coordinator is therefore a one-off-only option.

One-off and standing are separate Compose projects (`stoffel-one-off` on
`172.28.0.0/16`, `stoffel-standing` on `172.29.0.0/16`) with their own volumes.
No host ports are published, since clients run as containers on the cluster's
network, so a one-off cluster and a standing mesh can run at the same time.

## Prerequisites

- Docker running locally
- Identity files in `../ids` (`nodes/node<i>`, `clients/client<i>`, `coord`)
- Compiled programs in `../programs/` (`../build-programs`); scripts take a
  program by name, e.g. `client-prod` for `../programs/client-prod.stflb`

Images are built from `../StoffelVM` and `../stoffel-mpc-coordinator` on first
use. Only the standing scripts compute program IDs; they use a host build of
`stoffel-run` if present (`cargo build --release` in `../StoffelVM/`), otherwise
one in a `stoffel-tools` image built from the same Dockerfile.

`STOFFEL_AUTH_TOKEN` (the parties' shared discovery secret) defaults to `1`.

## One-off runs

```sh
# Cluster + 2 clients with 2 inputs each, in one go:
./run-with-clients client-prod 2 --client-input-count 2

# Same without a coordinator:
./run-with-clients client-prod 2 --client-input-count 2 --no-coord

# Or step by step:
./run-nodes client-prod --n-input-clients 2 --client-input-count 2 [--no-coord]
./run-client 0 "1,2"
./run-client 1 "3,4" 2       # 2 = first input slot of client 1 (coordinator mode)

./get-results                # RTT matrix, PP/EXEC times, per-round durations -> ping-matrix.csv
```

`run-nodes` options: `--num-parties <n>` (default 5; HoneyBadger needs at least 5), `--threshold <t>` (1),
`--backend avss|honeybadger`, `--curve <curve>`, `--n-input-clients <n>` (0),
`--client-input-count <n>`, `--wait-for-clients <n>`, and network shaping with
`--loss <pct>`, `--bandwidth <mbit>`, `--delay <ms>`.

With a coordinator, clients authenticate with their `../ids` certificate and
reserve input slots through it. Without one, the parties wait for
`--n-input-clients` direct clients (`--wait-for-clients`, HoneyBadger only), and
each client connects to the parties' QUIC endpoints and is identified by its
manifest slot (`./run-client --slot`, default: the client ID). `get-results` then
has no coordinator row and no per-round durations, which come from the
coordinator's `BENCH_ROUND` lines.

**Known limitation:** with the current StoffelVM, a coordinator-less one-off
party rejects every direct client (`peer certificate public key is not in
allowlist`). Its TLS allowlist only ever holds the other parties' keys: only
standing nodes add client keys (`add_allowed_certificate_public_key`), and the
one-off path reads `--expected-clients` only with a coordinator. Programs without
client inputs (e.g. `adkg`) run fine without a coordinator. The scripts already
pass the client allowlist and certificates, so clients should work once
stoffel-run trusts `--expected-clients` there too.

Each run is named by a timestamp (`RUN_TS`): its logs go to
`logs/one-off/<RUN_TS>.txt` (saved when the next run starts), client output to
`client-logs/<RUN_TS>/`, and bpftrace profiles to `profiles/<RUN_TS>/` (render
one with `./make-flamegraph profiles/<RUN_TS>/node0.bpftrace.txt`).

### Experiments

- `./run-exp <N> <program> [run-nodes options...]`: N runs, each followed by
  `get-results`, then min/max/avg across runs (`values/run-<i>.csv`).
- `./run-delay-sweep <program> --delay-start <ms> --delay-step <ms> --num-steps <n> --results-dir <dir> [...]`:
  one `run-with-clients` per delay; other options (e.g. `--no-coord`) are passed through.
- `./plot-delay-sweep <results-dir>`: plots a sweep's per-round durations.

## Standing mesh

```sh
./upload-program client-prod                 # stage it (content-addressed); deploy needs at least one
./deploy --num-parties 5 --threshold 1       # start the mesh; picks up staged programs
./run client-prod --n-clients 2              # admit an execution, prints its ID
./run-client 0 "1,2"                         # clients default to the last ./run
./run-client 1 "3,4" 2

# Or admit + run all clients in one go:
./run-with-clients client-prod 2 --client-input-count 2 --standing

./cancel [execution-id]                      # cancel early (default: last ./run)
```

Standing nodes load their program catalog once at startup, so a newly uploaded
program needs another `./deploy`, which restarts the mesh and interrupts every
execution in flight. `./run` and `./cancel` never touch the containers: they
publish control commands into each party's journal under
`state/standing/control/` and wait for its events.

**Known limitation:** programs that need RandBit shares (e.g. fixed-point
multiplication, as in `client-prod`) currently fail on a standing mesh with
`Failed to take RandBit shares: NotEnoughPreprocessing`: the standing node's
preprocessing reservoir doesn't provide them. They run fine one-off; `voting`
works standing.

Preprocessing (named volumes), control journals, staged programs and the pool ID
survive redeploys. To reset the mesh completely:

```sh
docker compose --project-name stoffel-standing -f state/standing/docker-compose.yml down -v
rm -rf state/standing
```

## Clients

`./run-client <client_id> [inputs [client_index]] [--outputs <n>] [--program <name>] [--execution-id <id>] [--slot <n>] [--delay <ms>] [--one-off|--standing]`

Targets the cluster most recently started or used, and takes its topology from
there. Output-only client: `./run-client 0 --outputs 2`. `--delay` shapes only
that client's traffic, independent of the cluster's `--delay`.

## Files

| Path | What |
|---|---|
| `common`, `control` | Shared shell helpers (paths, Compose wrappers, control journal) |
| `gen-docker-compose` | Generates the compose file for a mode; called by `run-nodes`/`deploy` |
| `client-entrypoint` | Client container entrypoint (netem, then `stoffel-run --client`) |
| `profile-pid.bt` | Per-PID bpftrace profile used by one-off containers |
| `state/` (gitignored) | Generated compose files, current topology, standing pool ID, programs, party certs, control journals, last execution |
| `logs/`, `client-logs/`, `profiles/` (gitignored) | Run output |
