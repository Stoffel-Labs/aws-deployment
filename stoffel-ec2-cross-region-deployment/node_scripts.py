#!/usr/bin/env python3
"""The shell scripts run-nodes sends over SSM to the coordinator and party
instances, and the program facts run-nodes reads from a program's manifest.

The commands follow ../stoffel-ec2-user-deployment/lambdas/start_job.py, which
runs the same one-off flow, except that every node here is in its own region
and is addressed by its Elastic IP.

    node_scripts.py manifest [<n-clients>]     < manifest.json
    node_scripts.py coord    --json <args>
    node_scripts.py party    --json <args>
    node_scripts.py execution-id               < coordinator SSM output
"""
import json
import re
import shlex
import sys

COORD_PORT = 31415
# Seconds the coordinator script waits for run-coord to mint the execution.
COORD_STARTUP_S = 60
IDS = "/home/ec2-user/ids"
PROFILES = "/home/ec2-user/profiles"
PROGRAMS = "/home/ec2-user/programs"


def bind_port(party_id):
    return 9000 + party_id


def rpc_port(party_id):
    return 16180 + party_id


def node_cert(i):
    return f"/app/ids/pub/nodes/node{i}.crt"


def client_cert(i):
    """The client of slot i is ../ids' client i."""
    return f"/app/ids/pub/clients/client{i}.crt"


def client_io(info, requested):
    """(program id, "<inputs>:<outputs>,..." per client slot or "-") from the
    JSON of `stoffel run-node --print-program-manifest`. A program that loops
    over ClientStore.get_number_clients() declares what each further client
    sends but not how many there are, so `requested` has to say."""
    named = {c["client_slot"]: c for c in info["manifest"]["clients"]}
    templates = info["manifest"].get("dynamic_client_inputs") or []
    fixed = max(named, default=-1) + 1
    if not templates:
        if requested not in (None, fixed):
            raise ValueError(f"--n-clients is {requested}, but the program has {fixed} client(s)")
        count = fixed
    elif requested is None:
        raise ValueError("the program takes any number of clients: say how many with --n-clients")
    elif requested < fixed:
        raise ValueError(f"--n-clients is {requested}, but the program needs at least {fixed}")
    else:
        count = requested
    pairs = []
    for slot in range(count):
        client = named.get(slot, {"inputs": [], "outputs": []})
        inputs = client["inputs"]
        matching = [t for t in templates if t["first_client_slot"] <= slot]
        if not inputs and matching:
            inputs = max(matching, key=lambda t: t["first_client_slot"])["inputs"]
        elif slot not in named:
            raise ValueError(f"the program does not use client slot {slot}")
        pairs.append(f"{len(inputs)}:{len(client['outputs'])}")
    return info["program_id"], ",".join(pairs) or "-"


def input_counts(io):
    return [] if io == "-" else [int(pair.split(":")[0]) for pair in io.split(",")]


def fetch_ids_lines(bucket, files):
    """Fetch only the identity files a node needs: ids/ holds thousands of
    client key pairs. Fetched before every run, so a rotated certificate
    takes effect without replacing the instance."""
    includes = " ".join(f"--include {shlex.quote(f)}" for f in files)
    return [
        f"mkdir -p {IDS}",
        f"aws s3 cp --only-show-errors --recursive s3://{bucket}/ids/ {IDS}/ --exclude '*' {includes}",
    ]


def docker_run(a, extra):
    """docker run of a node's container, with the log, profiling and identity
    mounts every node shares. --privileged, the debugfs mount and --pid=host let
    bpftrace inside the container attach probes and resolve user stacks."""
    return (
        f"docker run -d --name {a['container']} --network host --log-driver awslogs "
        f"--log-opt awslogs-region={a['region']} --log-opt awslogs-group={a['log_group']} "
        f"--log-opt awslogs-stream={a['stream']} "
        f"--privileged --pid=host -v /sys/kernel/debug:/sys/kernel/debug:rw "
        f"-v {IDS}:/app/ids:ro -v {PROFILES}:/app/profiles:rw {extra}"
    )


def pull_lines(a):
    registry = a["image"].split("/")[0]
    return [
        f"aws ecr get-login-password --region {a['region']} "
        f"| docker login --username AWS --password-stdin {registry}",
        f"docker pull {a['image']}",
        f"docker rm -f {a['container']} >/dev/null 2>&1 || true",
        f"mkdir -p {PROFILES}",
    ]


def coord_script(a):
    """Start run-coord for one execution of the program and print the execution
    ID it minted (EXECUTION_ID=<hex>) once it is listening."""
    n = a["num_parties"]
    slots = len(input_counts(a["client_io"]))
    node_files = [f"pub/nodes/node{i}.crt" for i in range(n)]
    client_files = [f"pub/clients/client{i}.crt" for i in range(slots)]
    args = [
        "--addr 0.0.0.0 --one-off",
        "--server-cert /app/ids/pub/coord.crt --server-key /app/ids/priv/coord.der",
        f"--node-certs {','.join(node_cert(i) for i in range(n))} --t {a['threshold']}",
        # Every node is addressed by IP and uses ../ids' self-signed identities;
        # a cohort CA root (--cohort-ca-root) would need DNS names.
        "--allow-self-signed-cohort",
        f"--hash {a['program_id']}",
    ]
    if slots:
        args.append(
            f"--client-io {a['client_io']} --client-certs {','.join(client_cert(i) for i in range(slots))}"
        )
    entry = f"{a['bpf']} /app/run-coord {' '.join(args)}; EXIT=$?; {a['pings']} exit $EXIT"
    c = a["container"]
    return "\n".join([
        "set -e",
        *fetch_ids_lines(a["bucket"], ["pub/coord.crt", "priv/coord.der", *node_files, *client_files]),
        *pull_lines(a),
        docker_run(a, f"--entrypoint /bin/bash {a['image']} -c {shlex.quote(entry)} >/dev/null"),
        "n=0",
        f'while [ "$n" -lt {COORD_STARTUP_S * 2} ]; do',
        f"  LOGS=$(docker logs {c} 2>&1 || true)",
        r'  ID=$(echo "$LOGS" | sed -n "s/^Minted execution \([0-9a-f]\{64\}\) .*/\1/p")',
        f'  if [ -n "$ID" ] && echo "$LOGS" | grep -q "^Listening on " && (ss -ltn | grep -q ":{COORD_PORT} "); then',
        '    echo "EXECUTION_ID=$ID"; exit 0',
        "  fi",
        f'  [ "$(docker inspect --format "{{{{.State.Running}}}}" {c})" = true ] || break',
        '  if echo "$LOGS" | grep -q "^Error: "; then break; fi',
        "  n=$((n + 1)); sleep 0.5",
        "done",
        'echo "the coordinator did not start:" >&2',
        'echo "$LOGS" | grep "^Error: " >&2 || echo "$LOGS" | tail -n 20 >&2',
        "exit 1",
    ])


def party_script(a):
    """Start one party of the execution the coordinator at coord_addr runs."""
    i = a["party_id"]
    ips = a["public_ips"]
    counts = input_counts(a["client_io"])
    env = {
        "STOFFEL_ROLE": "party",
        "STOFFEL_PARTY_ID": str(i),
        "STOFFEL_N_PARTIES": str(a["num_parties"]),
        "STOFFEL_THRESHOLD": str(a["threshold"]),
        "STOFFEL_PROGRAM": f"/app/programs/{a['program']}",
        "STOFFEL_ENTRY": "main",
        "STOFFEL_MPC_BACKEND": a["backend"],
        "STOFFEL_MPC_CURVE": a["curve"],
        "STOFFEL_BIND_ADDR": f"0.0.0.0:{bind_port(i)}",
        "STOFFEL_RPC_ADDR": f"0.0.0.0:{rpc_port(i)}",
        # Each party is in its own region and VPC: the others reach it only at
        # its Elastic IP, which the entrypoint cannot detect on its own.
        "STOFFEL_ADVERTISE_IP": ips[i],
        "STOFFEL_PEERS": ",".join(
            f"{ip}:{bind_port(j)}" for j, ip in enumerate(ips) if j != i
        ),
        "STOFFEL_CERT": node_cert(i),
        "STOFFEL_KEY": f"/app/ids/priv/nodes/node{i}.der",
        "STOFFEL_COORD_ADDR": a["coord_addr"],
        "STOFFEL_COORD_CERT": "/app/ids/pub/coord.crt",
        # The parties exit once the execution finishes.
        "STOFFEL_ONE_OFF": "true",
        # IP-addressed with ../ids' self-signed identities, as for run-coord.
        "STOFFEL_ALLOW_SELF_SIGNED_COHORT": "true",
        "RUST_LOG": "info",
        "RUST_BACKTRACE": "1",
    }
    if counts:
        env["STOFFEL_EXPECTED_CLIENTS"] = ",".join(client_cert(s) for s in range(len(counts)))
        env["STOFFEL_CLIENT_INPUT_COUNT"] = str(max(max(counts), 1))
        env["STOFFEL_CLIENT_INPUT_TOTAL"] = str(sum(counts))
    env_flags = " ".join(f"-e {k}={shlex.quote(v)}" for k, v in env.items())

    tail = (
        f"{a['pings']} "
        "MEM=$(cat /sys/fs/cgroup/memory.peak 2>/dev/null"
        " || cat /sys/fs/cgroup/memory/memory.max_usage_in_bytes 2>/dev/null"
        " || cat /sys/fs/cgroup/memory.current 2>/dev/null);"
        ' [ -n "$MEM" ] && echo "PEAK_MEM_BYTES: $MEM";'
        " exit $EXIT"
    )
    if a.get("input_path_profile"):
        # stoffel-input-path.bt uprobes one PID, so the entrypoint runs in the
        # background to hand its PID (kept across its final exec into stoffel)
        # to bpftrace before stoffel starts.
        entry = (
            f"{a['bpf']} /app/entrypoint.sh & APP_PID=$!; "
            "if command -v bpftrace >/dev/null 2>&1; then "
            f'bpftrace /app/stoffel-input-path.bt $APP_PID >"/app/profiles/{a["label"]}-input-path.txt" 2>&1 & '
            "fi; wait $APP_PID; EXIT=$?; " + tail
        )
    else:
        entry = f"{a['bpf']} /app/entrypoint.sh; EXIT=$?; " + tail

    files = [
        "pub/coord.crt", f"pub/nodes/node{i}.crt", f"priv/nodes/node{i}.der",
        *(f"pub/clients/client{s}.crt" for s in range(len(counts))),
    ]
    return "\n".join([
        "set -e",
        f"mkdir -p {PROGRAMS}",
        f"aws s3 cp --only-show-errors s3://{a['bucket']}/{a['program']} {PROGRAMS}/{a['program']}",
        *fetch_ids_lines(a["bucket"], files),
        *pull_lines(a),
        docker_run(
            a,
            f"-v {PROGRAMS}:/app/programs:ro {env_flags} "
            f"--entrypoint /bin/bash {a['image']} -c {shlex.quote(entry)}",
        ),
    ])


def execution_id(output):
    match = re.search(r"^EXECUTION_ID=([0-9a-f]{64})$", output, re.M)
    if not match:
        raise ValueError(f"the coordinator reported no execution ID: {output[-500:]}")
    return match[1]


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    try:
        if cmd == "manifest":
            requested = int(argv[2]) if len(argv) > 2 and argv[2] else None
            print(*client_io(json.load(sys.stdin), requested))
        elif cmd in ("coord", "party") and len(argv) == 4 and argv[2] == "--json":
            args = json.loads(argv[3])
            print(coord_script(args) if cmd == "coord" else party_script(args))
        elif cmd == "execution-id":
            print(execution_id(sys.stdin.read()))
        else:
            sys.exit(__doc__)
    except ValueError as error:
        sys.exit(f"ERROR: {error}")


if __name__ == "__main__":
    main(sys.argv)
