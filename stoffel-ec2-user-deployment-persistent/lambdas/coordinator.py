"""Starts and aborts executions on the coordinator, as its operator.

The coordinator takes both requests only from the operator identity. ./deploy puts that key on
the coordinator's own instance, with a `coord-ctl` wrapper around `stoffel coord-ctl` that
fills in the addresses and certificates; this runs the wrapper there over SSM Run Command, so
no Lambda holds the key.
"""
import base64
import gzip
import os
import shlex
import time

import boto3

ssm = boto3.client("ssm")

COORD_INSTANCE_ID = os.environ["COORD_INSTANCE_ID"]
COORD_CTL = "/home/ec2-user/coord-ctl"
# API Gateway gives up after 29s.
TIMEOUT_S = 24
# SSM refuses commands over 97KB. A client list that long is compressed first.
INLINE_SCRIPT_LIMIT_BYTES = 64 * 1024
SCRIPT_LIMIT_BYTES = 90 * 1024


class CoordinatorError(Exception):
    """coord-ctl could not be run, or failed for a reason that is not the request's."""


class Refused(CoordinatorError):
    """The request itself was refused; the message says why."""


def submit(program_id, entry, client_slots, admission, clients):
    """Returns the execution ID the coordinator picked."""
    args = ["submit", "--program", program_id, "--entry", entry]
    if client_slots != "-":
        args += ["--client-slots", client_slots]
    if admission == "open":
        args.append("--open-admission")
    for client in clients:
        args += ["--client", f"{int(client['manifest_slot'])}=/app/ids/pub/clients/{client['certificate']}"]
    # `<execution id> <registration nonce>`
    return _coord_ctl(args).split()[0]


def abort(execution_id):
    _coord_ctl(["abort", "--execution", execution_id])


def _coord_ctl(args):
    script = shlex.join([COORD_CTL, *args])
    if len(script) > INLINE_SCRIPT_LIMIT_BYTES:
        packed = base64.b64encode(gzip.compress(script.encode())).decode()
        script = f"echo {packed} | base64 -d | gunzip | sh"
        if len(script) > SCRIPT_LIMIT_BYTES:
            raise Refused("too many clients for one execution")
    command_id = ssm.send_command(
        InstanceIds=[COORD_INSTANCE_ID],
        DocumentName="AWS-RunShellScript",
        Parameters={"commands": [script]},
        # Not delivered by then: drop it, rather than start an execution nobody waits for.
        TimeoutSeconds=30,
    )["Command"]["CommandId"]

    deadline = time.monotonic() + TIMEOUT_S
    while True:
        time.sleep(0.4)
        try:
            result = ssm.get_command_invocation(CommandId=command_id, InstanceId=COORD_INSTANCE_ID)
        except ssm.exceptions.InvocationDoesNotExist:
            result = {"Status": "Pending"}
        if result["Status"] == "Success":
            return result["StandardOutputContent"]
        if result["Status"] in ("Cancelled", "TimedOut", "Failed", "Cancelling"):
            break
        if time.monotonic() >= deadline:
            raise CoordinatorError(f"SSM command {command_id} did not finish within {TIMEOUT_S}s")

    error = result.get("StandardErrorContent", "").strip()
    print(f"coord-ctl {args[0]} failed ({result['Status']}): {error}", flush=True)
    for line in error.splitlines():
        for prefix in ("Error: the coordinator refused the submission: ", "Error: the coordinator refused the abort: "):
            if line.startswith(prefix):
                raise Refused(line[len(prefix):])
        if line.startswith("Error: read /app/ids/pub/clients/"):
            raise Refused("unknown client certificate " + line.split("/clients/", 1)[1].split(":")[0])
    raise CoordinatorError(f"coord-ctl {args[0]} failed on the coordinator's instance")
