import importlib.util
import os
import re
import shlex

import pytest


def _load():
    path = os.path.join(os.path.dirname(__file__), "..", "..", "node_scripts.py")
    spec = importlib.util.spec_from_file_location("node_scripts", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ns = _load()

IPS = ["3.0.0.1", "3.0.0.2", "3.0.0.3", "3.0.0.4"]
COMMON = {
    "image": "123.dkr.ecr.us-east-2.amazonaws.com/repo:tag",
    "region": "us-east-2",
    "log_group": "lg",
    "stream": "party1/run",
    "container": "stoffel-run",
    "bucket": "bucket",
    "client_io": "2:1,0:1",
    "num_parties": 4,
    "threshold": 1,
    "pings": 'echo "Pinging coord..."; ping -c 4 3.0.0.9 || true;',
    "bpf": "",
}


def manifest(clients, dynamic=None):
    return {"program_id": "ab" * 32, "manifest": {"clients": clients, "dynamic_client_inputs": dynamic}}


def client(slot, n_in, n_out):
    return {"client_slot": slot, "inputs": [{}] * n_in, "outputs": [{}] * n_out}


def test_client_io_lists_each_slot():
    assert ns.client_io(manifest([client(0, 2, 1), client(1, 0, 1)]), None) == ("ab" * 32, "2:1,0:1")
    assert ns.client_io(manifest([]), None) == ("ab" * 32, "-")


def test_client_io_needs_a_count_only_for_dynamic_programs():
    with pytest.raises(ValueError):
        ns.client_io(manifest([client(0, 1, 0)]), 3)
    dynamic = manifest([], [{"first_client_slot": 0, "inputs": [{}]}])
    with pytest.raises(ValueError):
        ns.client_io(dynamic, None)
    assert ns.client_io(dynamic, 3)[1] == "1:0,1:0,1:0"


def entry_of(script):
    """The bash -c argument of the docker run line."""
    line = next(l for l in script.splitlines() if l.startswith("docker run -d"))
    words = shlex.split(line)
    return words, words[words.index("-c") + 1]


def test_coord_script_registers_the_program_and_its_client_slots():
    script = ns.coord_script({**COMMON, "program_id": "cd" * 32})
    words, entry = entry_of(script)
    assert "--entrypoint" in words
    assert entry.startswith(" /app/run-coord --addr 0.0.0.0 --one-off ")
    for flag in [
        "--server-cert /app/ids/pub/coord.crt",
        "--node-certs " + ",".join(f"/app/ids/pub/nodes/node{i}.crt" for i in range(4)),
        "--t 1",
        "--allow-self-signed-cohort",
        "--hash " + "cd" * 32,
        "--client-io 2:1,0:1",
        "--client-certs /app/ids/pub/clients/client0.crt,/app/ids/pub/clients/client1.crt",
    ]:
        assert flag in entry
    for gone in ["--n ", "--n-inputs", "--initial-mpc-nodes", "--output-clients", "--backend"]:
        assert gone not in entry
    assert "--include pub/clients/client1.crt" in script
    assert "--include pub/clients/client2.crt" not in script
    assert 'echo "EXECUTION_ID=$ID"' in script


def test_coord_script_without_clients_passes_no_client_flags():
    _, entry = entry_of(ns.coord_script({**COMMON, "program_id": "cd" * 32, "client_io": "-"}))
    assert "--client-io" not in entry and "--client-certs" not in entry


def party_env(script):
    words, _ = entry_of(script)
    return dict(words[i + 1].split("=", 1) for i, w in enumerate(words) if w == "-e")


def test_party_script_dials_every_other_party_at_its_elastic_ip():
    script = ns.party_script({
        **COMMON, "party_id": 1, "program": "p.stflb", "backend": "avss", "curve": "bls12-381",
        "coord_addr": "3.0.0.9:31415", "public_ips": IPS, "label": "node1",
    })
    env = party_env(script)
    assert env["STOFFEL_ROLE"] == "party"
    assert env["STOFFEL_ADVERTISE_IP"] == "3.0.0.2"
    assert env["STOFFEL_BIND_ADDR"] == "0.0.0.0:9001"
    assert env["STOFFEL_RPC_ADDR"] == "0.0.0.0:16181"
    assert env["STOFFEL_PEERS"] == "3.0.0.1:9000,3.0.0.3:9002,3.0.0.4:9003"
    assert env["STOFFEL_COORD_CERT"] == "/app/ids/pub/coord.crt"
    assert env["STOFFEL_EXPECTED_CLIENTS"] == "/app/ids/pub/clients/client0.crt,/app/ids/pub/clients/client1.crt"
    assert env["STOFFEL_CLIENT_INPUT_COUNT"] == "2"
    assert env["STOFFEL_CLIENT_INPUT_TOTAL"] == "2"
    assert env["STOFFEL_PROGRAM"] == "/app/programs/p.stflb"
    for gone in ["STOFFEL_EXECUTION_ID", "STOFFEL_BOOTSTRAP_ADDR", "STOFFEL_AUTH_TOKEN",
                 "STOFFEL_PARTY_CERTIFICATES"]:
        assert gone not in env
    assert "s3://bucket/p.stflb" in script


def test_party_env_matches_the_entrypoint():
    """Every variable a party sets is one docker/entrypoint.sh reads."""
    entrypoint = os.path.join(os.path.dirname(__file__), "..", "..", "..", "StoffelVM", "docker", "entrypoint.sh")
    if not os.path.exists(entrypoint):
        pytest.skip("no StoffelVM checkout next to this deployment")
    read = set(re.findall(r"STOFFEL_[A-Z_]+", open(entrypoint).read()))
    script = ns.party_script({
        **COMMON, "party_id": 0, "program": "p.stflb", "backend": "honeybadger", "curve": "bls12-381",
        "coord_addr": "3.0.0.9:31415", "public_ips": IPS, "label": "node0",
    })
    assert set(k for k in party_env(script) if k.startswith("STOFFEL_")) <= read


def test_execution_id_is_read_from_the_coordinator_output():
    assert ns.execution_id("pulling\nEXECUTION_ID=" + "0f" * 32 + "\n") == "0f" * 32
    with pytest.raises(ValueError):
        ns.execution_id("the coordinator did not start")
