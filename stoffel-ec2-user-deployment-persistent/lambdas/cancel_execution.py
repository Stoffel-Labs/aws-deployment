"""Cancels an execution (POST /executions/{execution_id}/cancel): aborts it on the coordinator
(see coordinator.py), which tells every node to stop it."""
import json
import os
from datetime import datetime, timezone

import boto3

import coordinator

dynamodb = boto3.resource("dynamodb")

EXECUTIONS_TABLE_NAME = os.environ["EXECUTIONS_TABLE_NAME"]

executions_table = dynamodb.Table(EXECUTIONS_TABLE_NAME)

TERMINAL_STATUSES = {"SUCCEEDED", "FAILED", "CANCELLED"}


def _now():
    return datetime.now(timezone.utc).isoformat()


def handler(event, context):
    execution_id = (event.get("pathParameters") or {}).get("execution_id")
    if not execution_id:
        return _response(400, {"error": "execution_id path parameter is required"})

    item = executions_table.get_item(Key={"execution_id": execution_id}).get("Item")
    if not item:
        return _response(404, {"error": "execution not found"})

    # Only the API key that submitted an execution (see submit_execution.py's api_key_id)
    # may cancel it - without this, every key is equally privileged over every execution_id.
    # An execution with no recorded api_key_id (submitted before this check existed) has no
    # ownership to enforce, so it's left cancellable by anyone, same as before.
    owner_key_id = item.get("api_key_id")
    caller_key_id = ((event.get("requestContext") or {}).get("identity") or {}).get("apiKeyId")
    if owner_key_id and owner_key_id != caller_key_id:
        return _response(403, {"error": "this execution was submitted with a different API key"})

    if item.get("status") in TERMINAL_STATUSES:
        return _response(200, {"execution_id": execution_id, "status": item["status"]})

    try:
        coordinator.abort(execution_id)
    except coordinator.Refused as e:
        # Most likely the coordinator no longer knows it, because it has ended.
        return _response(409, {"error": str(e)})
    except coordinator.CoordinatorError as e:
        print(f"[{execution_id}] cancel failed: {e}", flush=True)
        return _response(502, {"error": f"could not cancel the execution: {e}"})

    executions_table.update_item(
        Key={"execution_id": execution_id},
        UpdateExpression="SET #status = :status, updated_at = :now, finished_at = :now",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":status": "CANCELLED", ":now": _now()},
    )
    return _response(200, {"execution_id": execution_id, "status": "CANCELLED"})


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
