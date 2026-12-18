# Stoffel EC2 User Deployment (Persistent / Standing Nodes)

Runs a StoffelVM MPC cluster on EC2 instances with a self-service API-key
layer, same as `../stoffel-ec2-user-deployment` - but the coordinator and
every party are started **once** and stay running indefinitely
(`stoffel run-node --standing-node`), instead of a fresh container per job.
"Running a program" admits a new *execution* onto the already-running mesh
through the coordinator; many executions run concurrently, so there is no
cluster-wide job queue or lock. See `app.py`'s docstring for the full
comparison.

The one deliberate restriction that comes with this: **programs are staged
exclusively by the operator**, never by API users. StoffelVM's standing-node
program catalog is loaded once when a party's container starts and never
rescanned afterward, so a newly staged program only becomes runnable after
the mesh is redeployed - an operation that briefly interrupts every other
execution in flight. Letting any API user trigger that at will would mean
one user's upload could kill every other user's running job at an
unpredictable time, so program upload has no API-key path here at all.
Users can only ask to *run* a program the operator has already staged (`GET
/programs` to discover what's available).

## Setup

1. Load the submodules: `git submodule update --init --recursive`.
2. Build the `stoffel` binary: `cd StoffelVM && cargo build --release`.
3. Build the MPC programs used by the deployments below: `./build-programs`
   (compiles everything under `src/` into `.stflb` bytecode in `programs/`).

New programs can be added by creating `*.stfl` and `Stoffel.toml` files under a new directory in `src/`.

### Certificate trust

The coordinator, the parties and native clients (`run-client`, `vote-native`) are
addressed by IP address and use the self-signed identities from `../ids`, so they
all run with `--allow-self-signed-cohort`: no CA vouches for a certificate. Nodes
and clients still check the coordinator's key against `ids/pub/coord.crt`, and the
nodes' keys against the roster it serves. Pinning a cohort CA root (`--cohort-ca-root`) requires
addressing the coordinator and parties by the DNS names their certificates carry;
the `stoffel` CLI accepts IP addresses only when self-signed certificates are allowed.
See StoffelVM's README, "Cohort CA root and endpoint addressing".

## Operator workflow

```sh
cd stoffel-ec2-user-deployment-persistent
cdk deploy                              # provisions instances - no container runs yet
./generate-operator-id                  # once: the identity that may start executions
./upload-ids ../ids                     # sync identity certs/keys to the assets bucket
./upload-program client-prod            # stage a program (looks for ../programs/client-prod.stflb)
./deploy                                # start the standing coordinator + every party
./add-api-key <username>                # hand out an API key (repeatable, no redeploy needed)
```

Re-run `./deploy` whenever you stage a new program, rotate `ids/`, or publish
a new image - it's the only script that ever restarts the containers, and
doing so interrupts every execution currently in flight.

Other operator tools: `./node-status`, `./start-nodes` / `./stop-nodes`
(pause/resume compute billing - standing containers use `--restart
unless-stopped` and come back on their own), `./get-api-key [username]`,
`./revoke-api-key <username>`, and `./run` (admit an execution directly with
your own AWS credentials, bypassing the API - useful for debugging).

## Running MPC Programs (users)

Needs only the API key given to you by the operator - no AWS CLI, no
credentials. `API_URL` defaults to this deployment's endpoint, so you only
need to set it if pointing at a different deployment:

```sh
API_KEY=<api-key-value> ./list-programs
API_KEY=<api-key-value> ./run-program client-prod --n-clients 2
```

`run-program` submits the execution, prints its status and writes `client-env.sh`
(the coordinator and party addresses). There is no `--num-parties`/`--threshold`/`--backend`/`--curve`
choice per run - those are fixed by whatever `./deploy` last used, not
something each execution can pick.

An execution is `RUNNING` once the coordinator has accepted it, and `CANCELLED`
if it is cancelled. Nothing records yet that an execution finished. More scripts:

```sh
./get-execution-status <execution_id>   # one-shot status check
./wait-for-execution <execution_id>     # polls every 5s until the status is final,
                                         # so for now until it is cancelled
./get-logs <execution_id>               # fetch coordinator/party logs, readable format
./cancel-execution <execution_id>       # cancel a running execution
```

`get-logs` is best-effort: the coordinator/party containers log continuously
across every execution they ever run, not one stream per job, so this
time-windows the current log stream around this execution's lifetime -
lines from other executions overlapping in time on the same node can appear
interleaved. There's no ping-RTT/benchmark CSV aggregation tool here (unlike
`../stoffel-ec2-user-deployment`'s `get-results`) - that depended on each
one-off container pinging its peers and printing benchmark markers right
before exiting, neither of which applies to a long-lived standing container.

Every `get-logs` call archives its formatted output to
`logs/<timestamp>-<execution_id>.txt` (the timestamp is the execution's own
start time, not fetch time, so re-fetching the same execution overwrites the
same file) - the same idea as `../stoffel-ec2-cross-region-deployment` and
`../stoffel-docker-compose-one-off` snapshotting a finished run's logs, just
suffixed with the execution_id since many executions can be in flight at
once here. `run-program` and `wait-for-execution` both call this
automatically once an execution reaches a terminal state, so you don't need
to remember to archive it yourself - manual `./get-logs` is for re-viewing
or re-archiving a specific execution on demand.

Once `RUNNING`, run your own MPC client against the endpoints, or use
`./run-client <client_id> <inputs> --program <name>` (needs the matching
local `.stflb` and `../StoffelVM/target/release/stoffel` built).

To do both steps in one go, `./run-with-clients <program> <N>
[--client-input-count <n>] [--operator]` admits an execution for N clients
(via `run-program`, or via `./run` with `--operator`), starts all N clients
in parallel (client `i` inputs `i` repeated `--client-input-count` times,
logs in `client-logs/<execution_id>/client<i>.log`), and, if `API_KEY` is
set, waits for the execution to finish:

```sh
API_KEY=<api-key-value> ./run-with-clients client-prod 2 --client-input-count 2
```

## Full Example

This example runs the `client-prod` program that is in the `src` directory. We assume
you have cloned the repository and are in the root directory, and that the
operator steps above (`cdk deploy`, `./upload-ids`, `./upload-program client-prod`,
`./deploy`) have already been done.

```sh
git submodule update --init --recursive
cd StoffelVM
cargo build --release
cd ..
./build-programs
cd stoffel-ec2-user-deployment-persistent
export API_KEY=<api-key-value>
./run-program client-prod --n-clients 2   # prints execution ID, writes client-env.sh
./run-client 0 1,2 --program client-prod &
./run-client 1 3,4 --program client-prod
./wait-for-execution <execution_id>
./get-logs <execution_id>
```

## Browser Examples (voting, calculator)

The stack also hosts two browser/WASM examples on its CloudFront site
(`./print-urls` lists the pages):

| Example    | Operator page             | Clients | Program            |
|------------|---------------------------|---------|--------------------|
| voting     | `/voting/start.html`      | 3       | `src/voting`       |
| voting (mixed) | `/voting-mixed/start.html` | 2 browsers + 1 native | `src/voting` |
| voting (flexible) | `/voting-flex/start.html` | 3, each browser or native | `src/voting` |
| voting (open) | `/voting-open/start.html` | 3 unregistered, each browser or native | `src/voting` |
| calculator | `/calculator/start.html`  | 2       | `src/calculator`   |

`web/` has one directory per example plus `web/shared/` for what they have in
common (browser client library, QR code library, and `/shared/register.html`,
so one passkey registration works for either). `cdk deploy` also generates
`shared/config.json` and the WASM client `shared/pkg/` there. `/` is a landing
page linking both examples.
Calculator Client A (slot 0) submits the left operand and operation, Client B
(slot 1) the right operand.

```sh
./build-programs                        # from the repo root
./upload-program voting
./upload-program calculator
./materialize-registered-clients        # after users registered via ./generate-registration-link
./upload-ids ../ids
./deploy
```

Then open the example's operator page, enter the API key, pick the registered
clients, and send the resulting link (or QR code) to them.

### Mixed voting: browser and native clients in one execution

`/voting-mixed/start.html` runs the same `voting` program, but only voters 1 and 2
vote in a browser; voter 3 votes with the native `stoffel` client. The
operator page admits one execution whose roster mixes both kinds of identity:
two registered passkeys (seats 0 and 1) and a native X.509 identity from `ids/`
(seat 2, `client0` by default). The coordinator and the parties key every client by
its public key, however it authenticates, so nothing else changes: the browser
voters open the regular voting page through the link, and their "waiting for
other voters" count includes the native ballot.

The operator page shows the native voter's command once the election runs:

```sh
./vote-native <execution-id> 1 --client client0   # 1 = yes, 0 = no
```

`vote-native` reads the mesh's addresses from the site's `config.json`, so it needs
no API key or `client-env.sh`, only `../StoffelVM/target/release/stoffel`,
`../programs/voting.stflb` (`./build-programs`) and the identity's files in `../ids`.
It submits the vote, waits for the other two voters and prints the tally, which all
three voters receive.

A native voter must provide an input, as here: the parties only accept output-only
clients that also open a QUIC route to them, which a browser cannot do but a native
client could.

### Flexible voting: any mix of browser and native clients

`/voting-flex/start.html` generalizes the mixed example: for each of the three seats,
the operator picks a browser voter (a registered passkey) or a native voter (an
identity from `ids/`), so an election can have three, two, one or no browser voters.
Browser voters all get the same link; each native voter gets its own command with its
identity, whose certificate the election registered for its seat, e.g.:

```sh
./vote-native <execution-id> 1 --client client1
```

Loading registered voters is only needed when at least one seat is a browser seat;
an all-native election needs neither passkeys nor browser TLS.

### Open voting: no registered voters

`/voting-open/start.html` starts the same three-seat election with open admission
(`POST /executions` with `"admission": "open"` and no `clients`). Nobody is
registered in advance, and the operator picks neither identities nor a kind per
seat: each seat goes to whichever voter joins first, in a browser or with the
native client, in any mix. The parties wait until all three seats are taken.

- **Browser voters** open the page's link (`../voting/index.html?…&admission=open`).
  There is no passkey prompt: the tab generates its own key, which becomes the
  voter's identity and takes the next free seat. The key is kept in the browser's
  site data, so a reload keeps the seat. `&slot=<n>` asks for a particular seat.
- **Native voters** run `./vote-native` with `--any-seat` to take the next free seat,
  or with `--seat <n>`. Any certificate will do, also a self-signed one nobody has
  registered, but each voter needs their own. `--client <name>` uses one from
  `../ids`; to make a new one, see "Open admission" in
  `../stoffel-ec2-user-deployment/README.md`:

  ```sh
  ./vote-native <execution-id> 1 --any-seat --cert me.crt --key me.der
  ```

Open admission authenticates nobody: anyone who has the link, or can reach the
coordinator, can take a seat. Share the link only with your voters. Browser voters
still need the mesh's browser TLS (`./upload-browser-tls-cert`). This needs a
StoffelVM and coordinator build with open admission (Stoffel-Labs/stoffel#108 and
Stoffel-Labs/stoffel-mpc-coordinator#29).
