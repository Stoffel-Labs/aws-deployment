"""Open admission through the self-service API: POST /executions accepts
`admission: "open"`, and admit_execution.py hands StoffelVM the prepare
payload that StandingExecutionAdmissionV1 expects for it. Pre-registered
requests must produce exactly the payload they did before.

boto3 is replaced by in-memory fakes, so these run with no AWS access.
"""
import importlib
import json
import os
import sys
import types
from pathlib import Path

import pytest

LAMBDAS = Path(__file__).resolve().parents[2] / "lambdas"
PROGRAM_ID = "ab" * 32


class FakeTable:
    def __init__(self, items=None):
        self.items = dict(items or {})
        self.put = []
        self.updates = []

    def get_item(self, Key):
        item = self.items.get(next(iter(Key.values())))
        return {"Item": item} if item else {}

    def put_item(self, Item):
        self.put.append(Item)

    def update_item(self, **kwargs):
        self.updates.append(kwargs)


class FakeLambda:
    def __init__(self):
        self.invocations = []

    def invoke(self, FunctionName, InvocationType, Payload):
        self.invocations.append(json.loads(Payload))


@pytest.fixture
def aws(monkeypatch):
    tables = {
        "executions": FakeTable(),
        "programs": FakeTable({"voting": {"name": "voting", "program_id": PROGRAM_ID}}),
    }
    lambda_client = FakeLambda()
    prepared = []

    boto3 = types.ModuleType("boto3")
    boto3.resource = lambda _service: types.SimpleNamespace(Table=lambda name: tables[name])
    boto3.client = lambda _service: lambda_client
    party_control = types.ModuleType("party_control")
    party_control.send_prepare_command = lambda **kwargs: prepared.append(kwargs)
    monkeypatch.setitem(sys.modules, "boto3", boto3)
    monkeypatch.setitem(sys.modules, "party_control", party_control)
    monkeypatch.setenv("EXECUTIONS_TABLE_NAME", "executions")
    monkeypatch.setenv("PROGRAMS_TABLE_NAME", "programs")
    monkeypatch.setenv("ADMIT_EXECUTION_FUNCTION_NAME", "admit")
    monkeypatch.setenv("PARTY_INSTANCE_IDS", "i-0,i-1")
    monkeypatch.syspath_prepend(str(LAMBDAS))
    for module in ("submit_execution", "admit_execution"):
        sys.modules.pop(module, None)
    return types.SimpleNamespace(
        tables=tables,
        lambda_client=lambda_client,
        prepared=prepared,
        submit=importlib.import_module("submit_execution"),
        admit=importlib.import_module("admit_execution"),
    )


def submit(aws, body):
    response = aws.submit.handler({"body": json.dumps(body)}, None)
    return response["statusCode"], json.loads(response["body"])


def prepare_payloads(aws, execution):
    aws.admit.handler({"execution": execution}, None)
    return [json.loads(command["payload_json"]) for command in aws.prepared]


def test_an_open_election_names_no_clients_and_reaches_every_party_as_open(aws):
    status, body = submit(aws, {"program_name": "voting", "admission": "open"})
    assert status == 202
    assert aws.tables["executions"].put[0]["admission"] == "open"
    assert aws.tables["executions"].put[0]["clients"] == []

    execution = aws.lambda_client.invocations[0]["execution"]
    assert execution["admission"] == "open"
    payloads = prepare_payloads(aws, execution)
    assert len(payloads) == 2, "every party gets the prepare command"
    for payload in payloads:
        assert payload["operation"] == "prepare"
        assert payload["admission"] == {
            "execution_id": body["execution_id"],
            "program_id": PROGRAM_ID,
            "entry": "main",
            "clients": [],
            "admission": "open",
        }


@pytest.mark.parametrize(
    "extra",
    [
        {"clients": [{"certificate": "client0.crt", "manifest_slot": 0}]},
        {"n_clients": 3},
    ],
)
def test_an_open_election_refuses_a_client_list(aws, extra):
    status, body = submit(aws, {"program_name": "voting", "admission": "open", **extra})
    assert status == 400
    assert "names no clients" in body["error"]
    assert not aws.lambda_client.invocations


def test_an_unknown_admission_is_refused(aws):
    status, body = submit(aws, {"program_name": "voting", "admission": "invitation"})
    assert status == 400
    assert "admission must be" in body["error"]


def test_a_pre_registered_prepare_payload_is_unchanged(aws):
    clients = [{"certificate": f"client{seat}.crt", "manifest_slot": seat} for seat in range(3)]
    status, body = submit(aws, {"program_name": "voting", "clients": clients})
    assert status == 202
    execution = aws.lambda_client.invocations[0]["execution"]
    assert execution["admission"] == "pre-registered"
    for payload in prepare_payloads(aws, execution):
        assert payload["admission"] == {
            "execution_id": body["execution_id"],
            "program_id": PROGRAM_ID,
            "entry": "main",
            "clients": clients,
        }


def test_an_execution_submitted_before_open_admission_existed_is_admitted_as_before(aws):
    # Admission events queued by an older submit_execution carry no "admission" key.
    execution = {
        "execution_id": "cd" * 32,
        "program_id": PROGRAM_ID,
        "entry": "main",
        "clients": [{"certificate": "client0.crt", "manifest_slot": 0}],
    }
    for payload in prepare_payloads(aws, execution):
        assert "admission" not in payload["admission"]
