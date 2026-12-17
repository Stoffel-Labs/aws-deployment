"""Polls the party instances (not the coordinator, which never exits on its
own - same reasoning as the Fargate deployment's orchestrator) to see
whether a job's containers have finished. Invoked repeatedly by the state
machine's Wait/CheckJobStatus/Choice loop until it reports a terminal status.

Each poll is a fresh, non-blocking `docker inspect` sent via SSM - cheap
enough to run every ~10s for the lifetime of a job without materializing any
long-lived compute of its own (the "waiting" happens in Step Functions' Wait
state, not in a running process).
"""
import os
import re
import time

import boto3

ssm = boto3.client("ssm")

CONTAINER_NAME = os.environ["CONTAINER_NAME"]
PARTY_INSTANCE_IDS = os.environ["PARTY_INSTANCE_IDS"].split(",")

INSPECT_CMD = (
    f'docker inspect --format "{{{{.State.Status}}}} {{{{.State.ExitCode}}}}" {CONTAINER_NAME} '
    '2>/dev/null || echo "missing -1"'
)
# After the status line, the reason a party that exited with an error gave.
INSPECT_CMD = (
    f'STATUS=$({INSPECT_CMD}); echo "$STATUS"; case "$STATUS" in "exited 0") ;; exited*) '
    f"docker logs {CONTAINER_NAME} 2>&1 | grep -E '^Error: |^Execution error|failed: ' "
    "| tail -n 1 | cut -c1-500 ;; esac"
)


def send_ssm(instance_id):
    resp = ssm.send_command(
        InstanceIds=[instance_id],
        DocumentName="AWS-RunShellScript",
        Parameters={"commands": [INSPECT_CMD]},
    )
    return resp["Command"]["CommandId"]


def poll_ssm(instance_id, command_id, timeout_s=20, interval_s=1):
    deadline = time.time() + timeout_s
    time.sleep(interval_s)
    while time.time() < deadline:
        try:
            resp = ssm.get_command_invocation(CommandId=command_id, InstanceId=instance_id)
        except ssm.exceptions.InvocationDoesNotExist:
            time.sleep(interval_s)
            continue
        status = resp["Status"]
        if status == "Success":
            return resp["StandardOutputContent"].strip()
        if status in ("Cancelled", "TimedOut", "Failed", "Cancelling"):
            # Treat as inconclusive rather than a hard job failure - a
            # single SSM hiccup shouldn't fail an otherwise-healthy job; the
            # next poll cycle will try again.
            return None
        time.sleep(interval_s)
    return None


def handler(event, context):
    job = event["job"]
    num_parties = int(job.get("num_parties", 5))
    instance_ids = PARTY_INSTANCE_IDS[:num_parties]

    command_ids = [send_ssm(iid) for iid in instance_ids]

    still_running = False
    failures = []
    reasons = []
    for i, (instance_id, command_id) in enumerate(zip(instance_ids, command_ids)):
        output = poll_ssm(instance_id, command_id)
        if not output:
            still_running = True
            continue
        status_line, _, reason = output.strip().partition("\n")
        status, _, exit_code = status_line.strip().partition(" ")
        if status == "exited":
            if exit_code not in ("0", ""):
                failures.append(f"party{i}: exit {exit_code}")
                # The parties mostly fail for the same reason: drop the
                # "[party <rank>] " they put in front and report it once.
                reason = re.sub(r"^\[party \d+\] ", "", reason.strip())
                if reason and reason not in reasons:
                    reasons.append(reason)
        elif status == "missing":
            # StartJob only returns once every node's `docker run -d` has
            # succeeded, and the containers are not auto-removed, so a missing
            # container was removed (or never created) and will never exit.
            # Counting it as running would hold the job lock forever.
            failures.append(f"party{i}: container missing")
        else:
            # "running", "created", or anything else - keep polling.
            still_running = True

    if still_running:
        return {"job_status": "RUNNING"}
    if failures:
        return {"job_status": "FAILED", "error": "; ".join(reasons + failures)}
    return {"job_status": "SUCCEEDED"}
