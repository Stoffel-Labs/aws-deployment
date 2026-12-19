"""StartJob and FinishJob against a job cancelled with ./kill-job. AWS is replaced by
in-memory fakes."""
import importlib
import sys
import types
from pathlib import Path

import pytest

LAMBDAS = Path(__file__).resolve().parents[2] / "lambdas"


class ConditionalCheckFailed(Exception):
    pass


class FakeTable:
    """Keeps job items and checks the `#status = :x` / `#status <> :x` conditions."""

    def __init__(self, items):
        self.items = items

    def update_item(self, Key, UpdateExpression, ExpressionAttributeNames,
                    ExpressionAttributeValues, ConditionExpression=None):
        item = self.items[Key["job_id"]]
        if ConditionExpression:
            name, op, value = ConditionExpression.split()
            actual = item[ExpressionAttributeNames[name]]
            expected = ExpressionAttributeValues[value]
            if (actual == expected) != (op == "="):
                raise ConditionalCheckFailed()
        for part in UpdateExpression.removeprefix("SET ").split(", "):
            field, value = part.split(" = ")
            item[ExpressionAttributeNames.get(field, field)] = ExpressionAttributeValues[value]


class FakeSsm:
    exceptions = types.SimpleNamespace(InvocationDoesNotExist=type("InvocationDoesNotExist", (Exception,), {}))

    def __init__(self):
        self.commands = []

    def send_command(self, InstanceIds, Parameters, **_):
        self.commands.append((InstanceIds, Parameters["commands"]))
        return {"Command": {"CommandId": "c"}}


@pytest.fixture
def aws(monkeypatch):
    items = {}
    ssm = FakeSsm()
    dynamodb = types.SimpleNamespace(
        Table=lambda _: FakeTable(items),
        meta=types.SimpleNamespace(client=types.SimpleNamespace(
            exceptions=types.SimpleNamespace(ConditionalCheckFailedException=ConditionalCheckFailed))),
    )
    boto3 = types.SimpleNamespace(
        client=lambda service, **_: ssm,
        resource=lambda service, **_: dynamodb,
    )
    monkeypatch.setitem(sys.modules, "boto3", boto3)
    for name, value in {
        "JOBS_TABLE_NAME": "jobs", "PROGRAM_S3_BUCKET": "bucket", "LOG_GROUP_NAME": "logs",
        "CONTAINER_NAME": "stoffel-run", "AWS_REGION": "eu-north-1",
        "COORD_INSTANCE_ID": "i-coord", "COORD_PRIVATE_IP": "10.0.0.1",
        "COORD_PUBLIC_IP": "1.1.1.1", "COORD_IMAGE_URI": "coord:1",
        "PARTY_INSTANCE_IDS": "i-p0,i-p1,i-p2", "PARTY_PRIVATE_IPS": "10.0.0.2,10.0.0.3,10.0.0.4",
        "PARTY_PUBLIC_IPS": "1.1.1.2,1.1.1.3,1.1.1.4", "PARTY_IMAGE_URI": "party:1",
        "DEPLOYED_PARTIES": "3", "UPLOADS_BUCKET": "bucket",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.syspath_prepend(str(LAMBDAS))
    return types.SimpleNamespace(items=items, ssm=ssm)


def load(name):
    sys.modules.pop(name, None)
    return importlib.import_module(name)


def job(job_id="j1", **fields):
    return {"job_id": job_id, "program_s3_key": "uploads/p.stflb", "num_parties": "3",
            "threshold": "1", **fields}


def test_a_cancelled_job_does_not_start(aws):
    aws.items["j1"] = {"job_id": "j1", "status": "CANCELLED"}
    start_job = load("start_job")
    with pytest.raises(RuntimeError, match="no longer queued"):
        start_job.handler({"job": job()}, None)
    assert aws.items["j1"]["status"] == "CANCELLED"
    assert aws.ssm.commands == []


def test_finishing_a_cancelled_job_leaves_it_cancelled(aws):
    aws.items["j1"] = {"job_id": "j1", "status": "CANCELLED"}
    finish_job = load("finish_job")
    result = finish_job.handler(
        {"job": job(output_retention_s="600"), "outcome": {"job_status": "SUCCEEDED"}}, None)
    assert result == {"status": "CANCELLED", "hold_s": 0}
    assert aws.items["j1"]["status"] == "CANCELLED"
    # No outputs are kept for a cancelled job: its coordinator is stopped.
    assert [ids for ids, _ in aws.ssm.commands] == [["i-coord"]]


def test_finishing_a_running_job_records_its_outcome(aws):
    aws.items["j1"] = {"job_id": "j1", "status": "RUNNING"}
    finish_job = load("finish_job")
    result = finish_job.handler({"job": job(), "outcome": {"job_status": "SUCCEEDED"}}, None)
    assert result == {"status": "SUCCEEDED", "hold_s": 0}
    assert aws.items["j1"]["status"] == "SUCCEEDED"
