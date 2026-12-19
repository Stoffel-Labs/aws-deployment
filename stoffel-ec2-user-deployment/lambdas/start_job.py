"""Starts one MPC job on the persistent coordinator/party EC2 instances via
SSM Run Command, then returns once every node's container has actually
started (not finished - see check_job_status for that).

Invoked once per queued job by the state machine's first LambdaInvoke. Every
node's address (instance ID, private IP, public/Elastic IP) is known
statically from CDK outputs baked into this function's environment - unlike
the Fargate deployment's orchestrator, there's no ENI lookup or Cloud Map
registration/DNS-propagation wait here, which is what makes this fast enough
to run as a short Lambda instead of a long-lived task.

The coordinator starts first. It mints the job's execution ID itself and
prints it; the parties connect to it once at startup, without retrying, and
are told the execution and the node roster by it.
"""
import os
import re
import shlex
import time
from datetime import datetime, timezone

import boto3

ssm = boto3.client("ssm")
dynamodb = boto3.resource("dynamodb")

JOBS_TABLE_NAME = os.environ["JOBS_TABLE_NAME"]
PROGRAM_S3_BUCKET = os.environ["PROGRAM_S3_BUCKET"]
LOG_GROUP_NAME = os.environ["LOG_GROUP_NAME"]
CONTAINER_NAME = os.environ["CONTAINER_NAME"]
REGION = os.environ["AWS_REGION"]

COORD_INSTANCE_ID = os.environ["COORD_INSTANCE_ID"]
COORD_PRIVATE_IP = os.environ["COORD_PRIVATE_IP"]
COORD_PUBLIC_IP = os.environ["COORD_PUBLIC_IP"]
COORD_IMAGE_URI = os.environ["COORD_IMAGE_URI"]

PARTY_INSTANCE_IDS = os.environ["PARTY_INSTANCE_IDS"].split(",")
PARTY_PRIVATE_IPS = os.environ["PARTY_PRIVATE_IPS"].split(",")
PARTY_PUBLIC_IPS = os.environ["PARTY_PUBLIC_IPS"].split(",")
PARTY_IMAGE_URI = os.environ["PARTY_IMAGE_URI"]
DEPLOYED_PARTIES = len(PARTY_INSTANCE_IDS)

PROGRAM_MOUNT = "/app/programs"

# Seconds the coordinator script waits for run-coord to mint the execution.
COORD_STARTUP_S = 30

# Run on the coordinator instance over `stoffel run-node --print-program-manifest`,
# with the requested number of clients ("" if the job names none) as argument.
# Prints "<program id> <inputs>:<outputs>,..." with one pair per client slot in
# slot order ("-" for a program without clients). A program that loops over
# ClientStore.get_number_clients() declares what each further client sends, but
# not how many there are, so the job has to say.
MANIFEST_PY = """
import json, sys
info = json.load(sys.stdin)
requested = int(sys.argv[1]) if sys.argv[1] else None
named = {c["client_slot"]: c for c in info["manifest"]["clients"]}
templates = info["manifest"].get("dynamic_client_inputs") or []
fixed = max(named, default=-1) + 1
if not templates:
    if requested not in (None, fixed):
        sys.exit("the job asks for %d client(s), but the program has %d" % (requested, fixed))
    count = fixed
elif requested is None:
    sys.exit("the program takes any number of clients: say how many with --n-clients")
elif requested < fixed:
    sys.exit("the job asks for %d client(s), but the program needs at least %d" % (requested, fixed))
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
        sys.exit("the program does not use client slot %d" % slot)
    pairs.append("%d:%d" % (len(inputs), len(client["outputs"])))
print(info["program_id"], ",".join(pairs) or "-")
"""

jobs_table = dynamodb.Table(JOBS_TABLE_NAME)


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def update_job(job_id, status=None, **fields):
    expr_names = {}
    expr_values = {":updated_at": now_iso()}
    set_parts = ["updated_at = :updated_at"]
    if status is not None:
        expr_names["#status"] = "status"
        expr_values[":status"] = status
        set_parts.append("#status = :status")
    for k, v in fields.items():
        expr_names[f"#{k}"] = k
        expr_values[f":{k}"] = v
        set_parts.append(f"#{k} = :{k}")
    jobs_table.update_item(
        Key={"job_id": job_id},
        UpdateExpression="SET " + ", ".join(set_parts),
        ExpressionAttributeNames=expr_names,
        ExpressionAttributeValues=expr_values,
    )


def fail(job_id, message):
    update_job(job_id, status="FAILED", error=message, finished_at=now_iso())
    raise RuntimeError(message)


def send_ssm(instance_id, script):
    resp = ssm.send_command(
        InstanceIds=[instance_id],
        DocumentName="AWS-RunShellScript",
        Parameters={"commands": [script]},
    )
    return resp["Command"]["CommandId"]


def wait_all_ssm(pending, timeout_s=90, interval_s=1):
    """pending: dict[label] -> (instance_id, command_id). Polls all of them
    concurrently (bounded by the slowest single command, not the sum) until
    every one reaches Success, or raises on the first failure/timeout.
    Returns dict[label] -> standard output."""
    outputs = {}
    deadline = time.time() + timeout_s
    remaining = dict(pending)
    time.sleep(interval_s)  # give SSM a moment to register the commands
    while remaining:
        if time.time() >= deadline:
            raise RuntimeError(f"SSM commands for {sorted(remaining)} did not finish within {timeout_s}s")
        for label, (instance_id, command_id) in list(remaining.items()):
            try:
                resp = ssm.get_command_invocation(CommandId=command_id, InstanceId=instance_id)
            except ssm.exceptions.InvocationDoesNotExist:
                continue
            status = resp["Status"]
            if status == "Success":
                outputs[label] = resp.get("StandardOutputContent", "")
                del remaining[label]
            elif status in ("Cancelled", "TimedOut", "Failed", "Cancelling"):
                raise RuntimeError(
                    f"{label} failed to start ({status}): "
                    f"{resp.get('StandardErrorContent', '')[-1000:]}"
                )
        if remaining:
            time.sleep(interval_s)
    return outputs


def ping_snippet(self_name, addr_book):
    parts = []
    for name, ip in addr_book:
        if name == self_name:
            continue
        parts.append(f'echo "Pinging {name}..."; ping -c 4 {ip} || true;')
    return " ".join(parts)


def client_cert(i):
    """Client i's certificate in the container's /app/ids layout. The client
    of slot i is ids/'s client i."""
    return f"/app/ids/pub/clients/client{i}.crt"


def fetch_ids_lines(files):
    """Shell lines fetching only the identity files a node needs into
    /home/ec2-user/ids. ids/ holds thousands of client key pairs, so syncing
    the whole tree on every job would take minutes."""
    return [
        "rm -rf /home/ec2-user/ids",
        "mkdir -p /home/ec2-user/ids/pub/nodes /home/ec2-user/ids/priv/nodes "
        "/home/ec2-user/ids/pub/clients",
    ] + [
        f"aws s3 cp --only-show-errors s3://{PROGRAM_S3_BUCKET}/ids/{f} /home/ec2-user/ids/{f}"
        for f in files
    ]


def fetch_client_certs_lines(count):
    """Shell lines fetching the certificates of clients 0..count-1; count is a
    number or a shell variable. Beyond a few, one recursive copy is much
    faster than starting the AWS CLI once per file."""
    src, dst = f"s3://{PROGRAM_S3_BUCKET}/ids/pub/clients", "/home/ec2-user/ids/pub/clients"
    return [
        "i=0; set --",
        f'while [ "$i" -lt "{count}" ]; do set -- "$@" --include "client$i.crt"; i=$((i + 1)); done',
        f'if [ "{count}" -gt 8 ]; then',
        f'  aws s3 cp --only-show-errors --recursive {src}/ {dst}/ --exclude "*" "$@"',
        "else",
        "  i=0",
        f'  while [ "$i" -lt "{count}" ]; do',
        f'    aws s3 cp --only-show-errors "{src}/client$i.crt" "{dst}/client$i.crt"; i=$((i + 1))',
        "  done",
        "fi",
    ]


def fetch_program_line(program_s3_key, program_basename):
    return (
        f"aws s3 cp --only-show-errors {shlex.quote(f's3://{PROGRAM_S3_BUCKET}/{program_s3_key}')} "
        f"{shlex.quote(f'/home/ec2-user/programs/{program_basename}')}"
    )


def pull_lines(*image_uris):
    """Log in and pull before every run: the boot-time pre-pull (see
    _base_user_data in app.py) only covers the image the instance was created
    with, and a later `cdk deploy` with new images updates the instance in
    place without re-running user data. A pull of an image that is already
    cached is a quick no-op."""
    return [
        f"aws ecr get-login-password --region {REGION} | docker login --username AWS "
        # Its warning about the stored password would otherwise lead every
        # error message a failing script reports.
        f"--password-stdin {image_uris[0].split('/')[0]} >/dev/null 2>/tmp/stoffel-login.err "
        "|| { cat /tmp/stoffel-login.err >&2; exit 1; }",
        *[f"docker pull --quiet {uri} >/dev/null" for uri in image_uris],
    ]


def coord_admission_lines(open_timeouts):
    """Shell lines adding the program's client slots, and who may take them, to
    PROGRAM_ARGS. open_timeouts is (join, input) seconds for open admission and
    None if the slots belong to client0, client1, ..."""
    if open_timeouts:
        join_s, input_s = open_timeouts
        return [
            '[ "$SLOTS" -gt 0 ] || { echo "the program has no clients to admit" >&2; exit 1; }',
            'PROGRAM_ARGS="$PROGRAM_ARGS --client-io $CLIENT_IO --admission open '
            f'--association-deadline-secs {join_s} --input-deadline-secs {input_s}"',
        ]
    return [
        *fetch_client_certs_lines("$SLOTS"),
        'CERTS=""; i=0',
        'while [ "$i" -lt "$SLOTS" ]; do CERTS="$CERTS,/app/ids/pub/clients/client$i.crt"; i=$((i + 1)); done',
        '[ "$SLOTS" -eq 0 ] || PROGRAM_ARGS="$PROGRAM_ARGS --client-io $CLIENT_IO --client-certs ${CERTS#,}"',
    ]


def build_coord_script(program_s3_key, program_basename, num_parties, threshold,
                       n_clients, open_timeouts, output_retention_s, stream, pings):
    node_files = [f"pub/nodes/node{i}.crt" for i in range(num_parties)]
    run_coord_args = (
        "--addr 0.0.0.0 --one-off "
        + (f"--one-off-output-retention-secs {output_retention_s} " if output_retention_s else "") +
        "--server-cert /app/ids/pub/coord.crt --server-key /app/ids/priv/coord.der "
        f"--node-certs {','.join('/app/ids/' + f for f in node_files)} --t {threshold} "
        # The coordinator and parties are addressed by IP address and use the
        # self-signed identities from ../ids, and run-coord refuses a
        # non-loopback listener without an explicit trust choice. Pinning a
        # cohort CA root (--cohort-ca-root) would need DNS addressing.
        "--allow-self-signed-cohort $PROGRAM_ARGS"
    )
    entry = f'/app/run-coord {run_coord_args}; EXIT=$?; {pings} exit $EXIT'
    program = f"/app/programs/{program_basename}"
    return "\n".join([
        "set -e",
        "mkdir -p /home/ec2-user/programs",
        # The coordinator image carries no identities: fetch the coordinator's
        # own certificate/key plus the party certificates it checks, and mount
        # them at /app/ids.
        *fetch_ids_lines(["pub/coord.crt", "priv/coord.der", *node_files]),
        fetch_program_line(program_s3_key, program_basename),
        *pull_lines(COORD_IMAGE_URI, PARTY_IMAGE_URI),
        # What the coordinator has to register - the program's hash and its
        # client slots - is read from the program with the party image's
        # stoffel, the same build that will run it.
        f"docker run --rm -v /home/ec2-user/programs:/app/programs:ro --entrypoint /app/stoffel "
        f"{PARTY_IMAGE_URI} run-node --print-program-manifest {shlex.quote(program)} "
        "> /tmp/stoffel-manifest.json",
        f"INFO=$(python3 -c {shlex.quote(MANIFEST_PY)} {shlex.quote(str(n_clients or ''))} < /tmp/stoffel-manifest.json)",
        'CLIENT_IO="${INFO#* }"',
        'PROGRAM_ARGS="--hash ${INFO%% *}"',
        'SLOTS=0; [ "$CLIENT_IO" = "-" ] || SLOTS=$(($(echo "$CLIENT_IO" | tr "," "\n" | wc -l)))',
        *coord_admission_lines(open_timeouts),
        f"docker rm -f {CONTAINER_NAME} >/dev/null 2>&1 || true",
        f"docker run -d --name {CONTAINER_NAME} --network host --log-driver awslogs "
        f"--log-opt awslogs-region={REGION} --log-opt awslogs-group={LOG_GROUP_NAME} --log-opt awslogs-stream={stream} "
        f"-v /home/ec2-user/ids:/app/ids:ro "
        f'-e PROGRAM_ARGS="$PROGRAM_ARGS" '
        f"--entrypoint /bin/bash {COORD_IMAGE_URI} -c '{entry}' >/dev/null",
        # Hand back the execution ID run-coord minted, once it is listening.
        "n=0",
        f'while [ "$n" -lt {COORD_STARTUP_S * 2} ]; do',
        f"  LOGS=$(docker logs {CONTAINER_NAME} 2>&1 || true)",
        r'  ID=$(echo "$LOGS" | sed -n "s/^Minted execution \([0-9a-f]\{64\}\) .*/\1/p")',
        '  if [ -n "$ID" ] && echo "$LOGS" | grep -q "^Listening on "'
        ' && (ss -ltn | grep -q ":31415 "); then',
        '    echo "EXECUTION_ID=$ID"; echo "CLIENT_IO=$CLIENT_IO"; exit 0',
        "  fi",
        f'  [ "$(docker inspect --format "{{{{.State.Running}}}}" {CONTAINER_NAME})" = true ] || break',
        '  if echo "$LOGS" | grep -q "^Error: "; then break; fi',
        "  n=$((n + 1)); sleep 0.5",
        "done",
        'echo "the coordinator did not start:" >&2; echo "$LOGS" | grep "^Error: " >&2 '
        '|| echo "$LOGS" | tail -n 20 >&2',
        "exit 1",
    ])


def parse_coord_output(output):
    """The minted execution ID and each client slot's input count, from
    build_coord_script's last lines."""
    execution_id = re.search(r"^EXECUTION_ID=([0-9a-f]{64})$", output, re.M)
    client_io = re.search(r"^CLIENT_IO=(-|[0-9:,]+)$", output, re.M)
    if not execution_id or not client_io:
        raise RuntimeError(f"the coordinator reported no execution ID: {output[-500:]}")
    pairs = [] if client_io[1] == "-" else client_io[1].split(",")
    return execution_id[1], [int(pair.split(":")[0]) for pair in pairs]


def build_party_script(
    party_id, program_s3_key, program_basename, input_counts, open_admission, backend, curve,
    num_parties, threshold, coord_addr, stream, pings,
):
    env = {
        "STOFFEL_N_PARTIES": str(num_parties),
        "STOFFEL_THRESHOLD": str(threshold),
        "STOFFEL_ENTRY": "main",
        "RUST_LOG": "info",
        "RUST_BACKTRACE": "1",
        "STOFFEL_SKIP_HOST_WAIT": "true",
        "STOFFEL_ROLE": "party",
        "STOFFEL_PARTY_ID": str(party_id),
        "STOFFEL_BIND_ADDR": f"0.0.0.0:{9000 + party_id}",
        # The container shares the host's network, where the entrypoint's
        # address detection does not reliably find the private IP.
        "STOFFEL_ADVERTISE_IP": PARTY_PRIVATE_IPS[party_id],
        "STOFFEL_PEERS": ",".join(
            f"{PARTY_PRIVATE_IPS[i]}:{9000 + i}" for i in range(num_parties) if i != party_id
        ),
        "STOFFEL_RPC_ADDR": f"0.0.0.0:{16180 + party_id}",
        "STOFFEL_CERT": f"/app/ids/pub/nodes/node{party_id}.crt",
        "STOFFEL_KEY": f"/app/ids/priv/nodes/node{party_id}.der",
        "STOFFEL_PROGRAM": f"{PROGRAM_MOUNT}/{program_basename}",
        "STOFFEL_MPC_BACKEND": backend,
        "STOFFEL_MPC_CURVE": curve,
        "STOFFEL_COORD_ADDR": coord_addr,
        "STOFFEL_COORD_CERT": "/app/ids/pub/coord.crt",
        # The parties exit once the job's one execution finishes.
        "STOFFEL_ONE_OFF": "true",
        # IP-addressed with ../ids' self-signed identities: see
        # build_coord_script. docker/entrypoint.sh turns this into
        # stoffel run-node's --allow-self-signed-cohort.
        "STOFFEL_ALLOW_SELF_SIGNED_COHORT": "true",
    }
    if open_admission:
        # The coordinator tells the parties the client slots, and who took them.
        env["STOFFEL_ALLOW_OPEN_ADMISSION"] = "true"
    elif input_counts:
        env["STOFFEL_EXPECTED_CLIENTS"] = ",".join(client_cert(i) for i in range(len(input_counts)))
        env["STOFFEL_CLIENT_INPUT_COUNT"] = str(max(max(input_counts), 1))
        env["STOFFEL_CLIENT_INPUT_TOTAL"] = str(sum(input_counts))
    env_flags = " ".join(f'-e {k}="{v}"' for k, v in env.items())

    entry = (
        f'/app/entrypoint.sh; EXIT=$?; {pings} '
        'MEM=$(cat /sys/fs/cgroup/memory.peak 2>/dev/null'
        ' || cat /sys/fs/cgroup/memory/memory.max_usage_in_bytes 2>/dev/null'
        ' || cat /sys/fs/cgroup/memory.current 2>/dev/null);'
        ' [ -n "$MEM" ] && echo "PEAK_MEM_BYTES: $MEM";'
        ' exit $EXIT'
    )

    return "\n".join([
        "set -e",
        "mkdir -p /home/ec2-user/programs",
        fetch_program_line(program_s3_key, program_basename),
        # Identity certs/keys are not baked into the party image: fetch them
        # fresh on every job start (see fetch_ids_lines), so a job started
        # any time after the operator's ./upload-ids picks up current certs,
        # then bind-mount them at /app/ids.
        *fetch_ids_lines([
            "pub/coord.crt",
            f"pub/nodes/node{party_id}.crt", f"priv/nodes/node{party_id}.der",
        ]),
        *([] if open_admission else fetch_client_certs_lines(len(input_counts))),
        *pull_lines(PARTY_IMAGE_URI),
        f"docker rm -f {CONTAINER_NAME} >/dev/null 2>&1 || true",
        f"docker run -d --name {CONTAINER_NAME} --network host --log-driver awslogs "
        f"--log-opt awslogs-region={REGION} --log-opt awslogs-group={LOG_GROUP_NAME} --log-opt awslogs-stream={stream} "
        f"-v /home/ec2-user/programs:/app/programs:ro -v /home/ec2-user/ids:/app/ids:ro "
        f"{env_flags} "
        f"--entrypoint /bin/bash {PARTY_IMAGE_URI} -c '{entry}'",
    ])


def handler(event, context):
    job = event["job"]
    job_id = job["job_id"]
    program_s3_key = job["program_s3_key"]
    num_parties = int(job.get("num_parties", 5))
    threshold = int(job.get("threshold", 1))
    backend = job.get("backend", "honeybadger")
    curve = job.get("curve", "bls12-381")
    if not re.fullmatch(r"[0-9]*", str(job.get("n_clients") or "")):
        fail(job_id, f"invalid n_clients={job['n_clients']!r}")
    open_timeouts = None
    if job.get("admission") == "open":
        open_timeouts = (int(job["join_timeout_s"]), int(job["input_timeout_s"]))
    min_parties = 2 * threshold + 1
    if num_parties < min_parties or num_parties > DEPLOYED_PARTIES:
        fail(job_id, f"invalid num_parties={num_parties} for threshold={threshold} "
                      f"(need {min_parties}-{DEPLOYED_PARTIES})")

    # Only a queued job starts: ./kill-job may have cancelled it while it waited for the lock.
    # Failing here sends the run down the failure path, which releases the lock.
    now = now_iso()
    try:
        jobs_table.update_item(
            Key={"job_id": job_id},
            UpdateExpression="SET #status = :running, started_at = :now, updated_at = :now",
            ConditionExpression="#status = :queued",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={":running": "RUNNING", ":queued": "QUEUED", ":now": now},
        )
    except dynamodb.meta.client.exceptions.ConditionalCheckFailedException:
        raise RuntimeError(f"job {job_id} is no longer queued; it was cancelled") from None

    program_basename = os.path.basename(program_s3_key)
    coord_addr = f"{COORD_PRIVATE_IP}:31415"
    addr_book = [("coord", COORD_PRIVATE_IP)] + [
        (f"node{i}", PARTY_PRIVATE_IPS[i]) for i in range(num_parties)
    ]

    coord_stream = f"coordinator/{job_id}"
    log_streams = {"coordinator": coord_stream}
    endpoints = {"coordinator": f"{COORD_PUBLIC_IP}:31415"}

    print(f"[{job_id}] starting the coordinator...", flush=True)
    try:
        script = build_coord_script(program_s3_key, program_basename, num_parties, threshold,
                                    job.get("n_clients"), open_timeouts,
                                    int(job.get("output_retention_s") or 0), coord_stream,
                                    ping_snippet("coord", addr_book))
        outputs = wait_all_ssm(
            {"coordinator": (COORD_INSTANCE_ID, send_ssm(COORD_INSTANCE_ID, script))},
            timeout_s=150,
        )
        execution_id, input_counts = parse_coord_output(outputs["coordinator"])

        print(f"[{job_id}] execution {execution_id}: starting {num_parties} parties...", flush=True)
        pending = {}
        for i in range(num_parties):
            stream = f"party{i}/{job_id}"
            script = build_party_script(
                i, program_s3_key, program_basename, input_counts, open_timeouts is not None,
                backend, curve,
                num_parties, threshold, coord_addr, stream, ping_snippet(f"node{i}", addr_book),
            )
            pending[f"party{i}"] = (PARTY_INSTANCE_IDS[i], send_ssm(PARTY_INSTANCE_IDS[i], script))
            log_streams[f"party{i}"] = stream
            endpoints[f"party{i}"] = f"{PARTY_PUBLIC_IPS[i]}:{16180 + i}"
        wait_all_ssm(pending, timeout_s=120)
    except Exception as e:
        fail(job_id, f"failed to start nodes: {e}")

    update_job(job_id, endpoints=endpoints, log_streams=log_streams, execution_id=execution_id)
    print(f"[{job_id}] all nodes started.", flush=True)

    return {"job_status": "RUNNING", "endpoints": endpoints, "execution_id": execution_id}
