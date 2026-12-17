"""POST /executions and POST /executions/{id}/cancel: what they ask of the coordinator and
what they answer. AWS is replaced by in-memory fakes; SSM records the command it was given.
"""
import base64
import gzip
import importlib
import json
import re
import shlex
import sys
import types
from pathlib import Path

import pytest

LAMBDAS = Path(__file__).resolve().parents[2] / "lambdas"
PROGRAM_ID = "ab" * 32
MINTED_ID = "cd" * 32


class FakeTable:
    def __init__(self, items=None):
        self.items = dict(items or {})
        self.updates = []

    def get_item(self, Key):
        item = self.items.get(next(iter(Key.values())))
        return {"Item": item} if item else {}

    def scan(self, **_):
        return {"Items": list(self.items.values())}

    def put_item(self, Item):
        self.items[Item["execution_id"]] = Item

    def update_item(self, **kwargs):
        self.updates.append(kwargs)


class FakeSsm:
    exceptions = types.SimpleNamespace(InvocationDoesNotExist=type("InvocationDoesNotExist", (Exception,), {}))

    def __init__(self):
        self.scripts = []
        self.result = {"Status": "Success", "StandardOutputContent": f"{MINTED_ID} {'ef' * 32}\n"}

    def send_command(self, InstanceIds, Parameters, **_):
        assert InstanceIds == ["i-coord"]
        self.scripts += Parameters["commands"]
        return {"Command": {"CommandId": "c"}}

    def get_command_invocation(self, **_):
        return self.result

    def fail(self, stderr):
        self.result = {"Status": "Failed", "StandardOutputContent": "", "StandardErrorContent": stderr}


@pytest.fixture
def aws(monkeypatch):
    tables = {
        "executions": FakeTable(),
        "programs": FakeTable({
            "voting": {"name": "voting", "program_id": PROGRAM_ID, "client_slots": "1:1,1:1,1:1"},
            "noclients": {"name": "noclients", "program_id": "12" * 32, "client_slots": "-"},
            "old": {"name": "old", "program_id": "34" * 32},
        }),
    }
    ssm = FakeSsm()
    boto3 = types.ModuleType("boto3")
    boto3.resource = lambda _service: types.SimpleNamespace(Table=lambda name: tables[name])
    boto3.client = lambda _service: ssm
    monkeypatch.setitem(sys.modules, "boto3", boto3)
    monkeypatch.setenv("EXECUTIONS_TABLE_NAME", "executions")
    monkeypatch.setenv("PROGRAMS_TABLE_NAME", "programs")
    monkeypatch.setenv("COORD_INSTANCE_ID", "i-coord")
    monkeypatch.syspath_prepend(str(LAMBDAS))
    for module in ("coordinator", "submit_execution", "cancel_execution"):
        sys.modules.pop(module, None)
    modules = {name: importlib.import_module(name) for name in ("coordinator", "submit_execution", "cancel_execution")}
    monkeypatch.setattr(modules["coordinator"].time, "sleep", lambda _s: None)
    return types.SimpleNamespace(tables=tables, ssm=ssm, **modules)


def call(handler, body=None, key="key-1", **event):
    event.update(body=json.dumps(body or {}), requestContext={"identity": {"apiKeyId": key}})
    response = handler(event, None)
    return response["statusCode"], json.loads(response["body"])


def submit(aws, body):
    return call(aws.submit_execution.handler, body)


def cancel(aws, execution_id, key="key-1"):
    return call(aws.cancel_execution.handler, key=key, pathParameters={"execution_id": execution_id})


def test_a_registered_execution_gets_the_coordinators_id(aws):
    clients = [{"certificate": "voter0.crt", "manifest_slot": 1}, {"certificate": "client0.crt", "manifest_slot": 0}]
    status, body = submit(aws, {"program_name": "voting", "clients": clients})
    assert (status, body) == (202, {"execution_id": MINTED_ID, "status": "RUNNING"})
    assert shlex.split(aws.ssm.scripts[0]) == [
        "/home/ec2-user/coord-ctl", "submit", "--program", PROGRAM_ID, "--entry", "main",
        "--client-slots", "1:1,1:1,1:1",
        "--client", "0=/app/ids/pub/clients/client0.crt", "--client", "1=/app/ids/pub/clients/voter0.crt",
    ]
    assert aws.tables["executions"].items[MINTED_ID]["api_key_id"] == "key-1"


def test_an_open_execution_names_no_clients(aws):
    assert submit(aws, {"program_id": PROGRAM_ID, "admission": "open"})[0] == 202
    command = shlex.split(aws.ssm.scripts[0])
    assert "--open-admission" in command and "--client" not in command


def test_a_program_without_clients_sends_no_slots(aws):
    assert submit(aws, {"program_name": "noclients"})[0] == 202
    assert "--client-slots" not in aws.ssm.scripts[0]


@pytest.mark.parametrize("body, status", [
    ({"program_name": "voting", "admission": "open", "n_clients": 3}, 400),
    ({"program_name": "voting", "admission": "invitation"}, 400),
    ({"program_name": "voting", "entry": "main; reboot"}, 400),
    ({"program_name": "voting", "entry": "main\n"}, 400),
    ({"program_name": "voting", "entry": "{{ssm:secret}}"}, 400),
    ({"program_name": "voting", "clients": [{"certificate": "../operator.crt", "manifest_slot": 0}]}, 400),
    ({"program_name": "voting", "clients": [{"certificate": "$(id).crt", "manifest_slot": 0}]}, 400),
    ({"program_name": "voting", "clients": [{"certificate": "a.crt", "manifest_slot": "0"}]}, 400),
    ({"program_name": "voting", "n_clients": 10**9}, 400),
    ({"program_name": "missing"}, 404),
    ({"program_id": "99" * 32}, 404),
    ({"program_name": "old"}, 409),
])
def test_a_bad_request_never_reaches_the_coordinator(aws, body, status):
    assert submit(aws, body)[0] == status
    assert not aws.ssm.scripts


@pytest.mark.parametrize("stderr, status, message", [
    ("Error: the coordinator refused the submission: 2 pre-registered clients were given", 400, "2 pre-registered"),
    ("Error: read /app/ids/pub/clients/x.crt: No such file or directory (os error 2)", 400, "unknown client certificate x.crt"),
    ("Error: connect to the coordinator at 127.0.0.1:31415: refused", 502, "could not start"),
])
def test_a_failed_submission_is_reported_and_not_recorded(aws, stderr, status, message):
    aws.ssm.fail(stderr)
    answer = submit(aws, {"program_name": "voting", "n_clients": 2})
    assert answer[0] == status and message in answer[1]["error"]
    assert not aws.tables["executions"].items


def test_a_long_client_list_is_packed_to_fit_ssm(aws):
    assert submit(aws, {"program_name": "voting", "n_clients": 10_000})[0] == 202
    script = aws.ssm.scripts[0]
    assert len(script) < 97_000
    packed = re.fullmatch(r"echo (\S+) \| base64 -d \| gunzip \| sh", script)[1]
    assert gzip.decompress(base64.b64decode(packed)).decode().count("--client ") == 10_000


def test_only_the_submitting_key_cancels(aws):
    submit(aws, {"program_name": "voting", "n_clients": 3})
    assert cancel(aws, MINTED_ID, key="key-2")[0] == 403
    assert len(aws.ssm.scripts) == 1
    assert cancel(aws, MINTED_ID) == (200, {"execution_id": MINTED_ID, "status": "CANCELLED"})
    assert shlex.split(aws.ssm.scripts[1]) == ["/home/ec2-user/coord-ctl", "abort", "--execution", MINTED_ID]
    assert aws.tables["executions"].updates


def test_an_execution_the_coordinator_forgot_is_not_marked_cancelled(aws):
    submit(aws, {"program_name": "voting", "n_clients": 3})
    aws.ssm.fail(f"Error: the coordinator refused the abort: Execution {MINTED_ID} is not registered")
    status, body = cancel(aws, MINTED_ID)
    assert status == 409 and "not registered" in body["error"]
    assert not aws.tables["executions"].updates
