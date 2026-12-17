"""Starts an execution on the standing mesh (POST /executions).

Validates the request, resolves the program and submits it to the coordinator (see
coordinator.py), which picks the execution ID and tells the nodes. The response carries that
ID. There is no queue or lock: the mesh runs many executions concurrently.

Coordinator/party addresses are not part of the response: they are fixed Elastic IPs, the same
for every execution, and published in the web site's config.json.
"""
import json
import os
import re
from datetime import datetime, timezone

import boto3

import coordinator

dynamodb = boto3.resource("dynamodb")

EXECUTIONS_TABLE_NAME = os.environ["EXECUTIONS_TABLE_NAME"]
PROGRAMS_TABLE_NAME = os.environ["PROGRAMS_TABLE_NAME"]

executions_table = dynamodb.Table(EXECUTIONS_TABLE_NAME)
programs_table = dynamodb.Table(PROGRAMS_TABLE_NAME)

PROGRAM_ID_RE = re.compile(r"[0-9a-f]{64}")
# ENTRY_RE and CERTIFICATE_RE guard what ends up in a shell command on the coordinator's
# instance.
ENTRY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,255}")
# As many as fit in one SSM command (see coordinator.py).
MAX_CLIENTS = 10_000
CERTIFICATE_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,200}\.crt")


def _now():
    return datetime.now(timezone.utc).isoformat()


def handler(event, context):
    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return _response(400, {"error": "invalid JSON body"})

    program_name = body.get("program_name")
    program_id = body.get("program_id")
    if not program_name and not program_id:
        return _response(400, {"error": "program_name or program_id is required - see GET /programs"})

    if program_id:
        if not isinstance(program_id, str) or not PROGRAM_ID_RE.fullmatch(program_id):
            return _response(400, {"error": "program_id must be 64 lowercase hex characters"})
        item = _program_with_id(program_id)
    else:
        item = programs_table.get_item(Key={"name": program_name}).get("Item")
    if not item:
        return _response(404, {"error": f"no program '{program_id or program_name}' - see GET /programs"})
    program_id = item["program_id"]
    client_slots = item.get("client_slots")
    if not client_slots:
        return _response(409, {"error": "this program was staged by an older ./upload-program - stage it again"})

    entry = body.get("entry", "main")
    if not isinstance(entry, str) or not ENTRY_RE.fullmatch(entry):
        return _response(400, {"error": "entry must be a function name"})

    # "open": no client is named up front. Native and browser clients take the program's
    # client slots first come, first served. "pre-registered" (the default) names
    # every client's certificate in `clients`, as before.
    admission = body.get("admission", "pre-registered")
    if admission not in ("pre-registered", "open"):
        return _response(400, {"error": 'admission must be "pre-registered" or "open"'})

    clients = body.get("clients")
    if admission == "open":
        if clients or body.get("n_clients"):
            return _response(400, {"error": "an open admission names no clients - drop clients and n_clients"})
        clients = []
    elif clients is None:
        try:
            n_clients = int(body.get("n_clients", 0) or 0)
        except (TypeError, ValueError):
            return _response(400, {"error": "n_clients must be an integer"})
        if n_clients > MAX_CLIENTS:
            return _response(400, {"error": f"n_clients must be at most {MAX_CLIENTS}"})
        clients = [{"certificate": f"client{i}.crt", "manifest_slot": i} for i in range(n_clients)]
    elif not isinstance(clients, list) or not all(_is_client(c) for c in clients):
        return _response(400, {"error": "clients must be a list of {certificate, manifest_slot}"})
    # The coordinator numbers clients in the order they are named.
    clients = sorted(clients, key=lambda c: c["manifest_slot"])

    try:
        execution_id = coordinator.submit(program_id, entry, client_slots, admission, clients)
    except coordinator.Refused as e:
        return _response(400, {"error": str(e)})
    except coordinator.CoordinatorError as e:
        print(f"submission failed: {e}", flush=True)
        return _response(502, {"error": f"could not start the execution: {e}"})

    now = _now()

    # The API key ID (not the key's secret value) API Gateway resolves once it's validated
    # `x-api-key` against the usage plan - see event["requestContext"]["identity"]["apiKeyId"]
    # in API Gateway's Lambda-proxy integration event. Recorded so cancel_execution.py
    # can check that only the same key that submitted an execution can cancel
    # it - every key is otherwise equally privileged over every execution_id today.
    api_key_id = ((event.get("requestContext") or {}).get("identity") or {}).get("apiKeyId")

    executions_table.put_item(Item={
        "execution_id": execution_id,
        "status": "RUNNING",
        "program_id": program_id,
        "program_name": program_name,
        "entry": entry,
        "admission": admission,
        "clients": clients,
        "created_at": now,
        "admitted_at": now,
        "updated_at": now,
        "api_key_id": api_key_id,
    })

    return _response(202, {"execution_id": execution_id, "status": "RUNNING"})


def _program_with_id(program_id):
    kwargs = {}
    while True:
        page = programs_table.scan(**kwargs)
        for item in page.get("Items", []):
            if item["program_id"] == program_id:
                return item
        if "LastEvaluatedKey" not in page:
            return None
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _is_client(client):
    return (
        isinstance(client, dict)
        and isinstance(client.get("certificate"), str)
        and CERTIFICATE_RE.fullmatch(client["certificate"]) is not None
        and type(client.get("manifest_slot")) is int
        and client["manifest_slot"] >= 0
    )


def _response(status, payload):
    return {
        "statusCode": status,
        # Access-Control-Allow-Origin lets a browser page (e.g. this deployment's voting
        # example's start.html) call this API with fetch() directly - API Gateway's CORS
        # preflight (OPTIONS, configured via default_cors_preflight_options in app.py) only
        # covers the preflight request itself; the actual GET/POST response still needs this
        # header from the Lambda for the browser to let JS read the response body at all.
        "headers": {"Content-Type": "application/json", "Access-Control-Allow-Origin": "*"},
        "body": json.dumps(payload, default=str),
    }
