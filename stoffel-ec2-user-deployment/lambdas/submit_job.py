import datetime
import json
import os
import uuid

import boto3

dynamodb = boto3.resource("dynamodb")
sqs = boto3.client("sqs")

JOBS_TABLE_NAME = os.environ["JOBS_TABLE_NAME"]
QUEUE_URL = os.environ["QUEUE_URL"]

jobs_table = dynamodb.Table(JOBS_TABLE_NAME)

# Mirrors the defaults in ../../stoffel-fargate-deployment/run-nodes.
DEFAULTS = {
    "num_parties": "5",
    "threshold": "1",
    "backend": "honeybadger",
    "curve": "bls12-381",
    "n_clients": "",
    # "pre-registered": client<i> of ../ids takes client slot i.
    # "open": whoever joins first takes the slots, with any identity.
    "admission": "pre-registered",
    # Open admission only: seconds after the coordinator's start by which every
    # slot must be taken and every input sent, or the job fails.
    "join_timeout_s": "1800",
    "input_timeout_s": "3600",
    # Seconds the coordinator stays up after the program finished, so clients
    # can still fetch their outputs. The next job waits that long too. "0":
    # stop it with the job.
    "output_retention_s": "0",
}

MAX_OUTPUT_RETENTION_S = 3600

# A job is stopped after 2 hours anyway (see app.py).
MAX_TIMEOUT_S = 7200


def handler(event, context):
    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return _response(400, {"error": "invalid JSON body"})

    program_key = body.get("program_key")
    if not program_key:
        return _response(400, {"error": "program_key is required (obtained from POST /programs/presign)"})

    job = dict(DEFAULTS)
    for field in DEFAULTS:
        if field in body:
            job[field] = str(body[field])

    if job["admission"] not in ("pre-registered", "open"):
        return _response(400, {"error": 'admission must be "pre-registered" or "open"'})
    timeouts = [field for field in ("join_timeout_s", "input_timeout_s") if field in body]
    if timeouts and job["admission"] != "open":
        return _response(400, {"error": f"{timeouts[0]} is only for open admission"})
    for field in timeouts:
        if not (job[field].isascii() and job[field].isdigit() and 1 <= int(job[field]) <= MAX_TIMEOUT_S):
            return _response(400, {"error": f"{field} must be 1-{MAX_TIMEOUT_S} seconds"})
    if int(job["join_timeout_s"]) > int(job["input_timeout_s"]):
        return _response(400, {"error": "join_timeout_s must not be later than input_timeout_s: "
                                        "both count from the start of the job"})

    retention = job["output_retention_s"]
    if not (retention.isascii() and retention.isdigit() and int(retention) <= MAX_OUTPUT_RETENTION_S):
        return _response(400, {"error": f"output_retention_s must be 0-{MAX_OUTPUT_RETENTION_S} seconds"})

    job_id = str(uuid.uuid4())
    job["job_id"] = job_id
    job["program_s3_key"] = program_key

    now = _now()
    jobs_table.put_item(Item={
        "job_id": job_id,
        "status": "QUEUED",
        "program_s3_key": program_key,
        "params": job,
        "created_at": now,
        "updated_at": now,
    })

    # Single message group -> strict FIFO ordering of submissions. Actual
    # one-at-a-time *execution* is enforced by the DynamoDB lock inside the
    # Step Functions state machine, not by this queue (see app.py).
    sqs.send_message(
        QueueUrl=QUEUE_URL,
        MessageBody=json.dumps(job),
        MessageGroupId="jobs",
        MessageDeduplicationId=job_id,
    )

    return _response(202, {"job_id": job_id, "status": "QUEUED"})


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _response(status, payload):
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(payload),
    }
