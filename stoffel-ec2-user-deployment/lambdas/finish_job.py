"""Terminal step for a job: best-effort stops the coordinator's container
(a one-off coordinator exits by itself after a completed execution, but after
a failed one it would keep waiting) and
records the final status/error in DynamoDB.

A succeeded job that asked for an output retention (output_retention_s) keeps
its coordinator, which exits by itself after that time. Returns how long the
state machine has to hold the job lock for it, as hold_s: the next job replaces
the coordinator.

Invoked either from the normal path (outcome = CheckJobStatus's terminal
SUCCEEDED/FAILED payload) or from the state machine's shared failure path
(outcome = a synthetic {"status": "FAILED", "error": <Step Functions error
info>} built from a caught StartJob/CheckJobStatus/FinishJob exception).
"""
import json
import os
from datetime import datetime, timezone

import boto3

ssm = boto3.client("ssm")
dynamodb = boto3.resource("dynamodb")

JOBS_TABLE_NAME = os.environ["JOBS_TABLE_NAME"]
CONTAINER_NAME = os.environ["CONTAINER_NAME"]
COORD_INSTANCE_ID = os.environ["COORD_INSTANCE_ID"]

jobs_table = dynamodb.Table(JOBS_TABLE_NAME)


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def stop_coordinator():
    try:
        ssm.send_command(
            InstanceIds=[COORD_INSTANCE_ID],
            DocumentName="AWS-RunShellScript",
            Parameters={"commands": [f"docker rm -f {CONTAINER_NAME} >/dev/null 2>&1 || true"]},
        )
    except Exception as e:
        print(f"WARNING: failed to send stop command to coordinator: {e}", flush=True)


def describe_error(error):
    """The message of the exception a Lambda raised, out of the
    {"Error", "Cause"} object Step Functions caught; anything else as it is."""
    try:
        return json.loads(error["Cause"])["errorMessage"]
    except (TypeError, KeyError, ValueError):
        return str(error)


def handler(event, context):
    job = event["job"]
    job_id = job["job_id"]
    outcome = event.get("outcome") or {}
    status = outcome.get("job_status") or outcome.get("status") or "FAILED"
    error = outcome.get("error")

    retention_s = int(job.get("output_retention_s") or 0)
    hold_s = retention_s if status == "SUCCEEDED" else 0
    if not hold_s:
        stop_coordinator()

    expr_names = {"#status": "status"}
    expr_values = {":status": status, ":finished_at": now_iso()}
    set_parts = ["#status = :status", "finished_at = :finished_at"]
    if error:
        expr_names["#error"] = "error"
        expr_values[":error"] = describe_error(error)
        set_parts.append("#error = :error")

    # A job cancelled with ./kill-job stays CANCELLED.
    expr_values[":cancelled"] = "CANCELLED"
    try:
        jobs_table.update_item(
            Key={"job_id": job_id},
            UpdateExpression="SET " + ", ".join(set_parts),
            ConditionExpression="#status <> :cancelled",
            ExpressionAttributeNames=expr_names,
            ExpressionAttributeValues=expr_values,
        )
    except dynamodb.meta.client.exceptions.ConditionalCheckFailedException:
        print(f"[{job_id}] was cancelled; leaving it CANCELLED", flush=True)
        if hold_s:
            stop_coordinator()
        return {"status": "CANCELLED", "hold_s": 0}

    print(f"[{job_id}] finished: {status}", flush=True)
    return {"status": status, "hold_s": hold_s}
