#!/usr/bin/env python3
"""Issue a cohort identity set with a disposable stoffel-ca (run inside cohort-ca/Dockerfile).

stoffel-ca provisions its own Ed25519 root and issues the *client* certificates through its
real flow: each client generates its key (native-prepare), AAS grants and admits it, and the CA
service has the signer sign it (native-issue).

stoffel-ca cannot issue coordinator/node certificates through its binaries yet. As an interim,
TEST-ONLY step, they are signed outside stoffel-ca with the issuer seed read from the signer's
custody (issuer-seed.v1). This deliberately bypasses stoffel-ca's custody model; once stoffel-ca
issues infrastructure certificates, this step goes away and the key never leaves the CA.

Output (--out), the layout ../ids uses:
  pub/cohort-ca.crt                         stoffel-ca's root (DER)
  pub/coord.crt, priv/coord.der             DNS "coordinator", serverAuth+clientAuth
  pub/operator.crt, priv/operator.der       DNS "operator", submits executions to a standing mesh
  pub/nodes/node<i>.crt, priv/nodes/...     DNS "party<i>", serverAuth+clientAuth
  pub/clients/client<i>.crt, priv/...       issued by stoffel-ca, clientAuth
Certificates are DER, keys P-256 PKCS#8 DER. All CA state, including the seed, is destroyed
when this script exits; the issued set cannot be revoked or renewed afterwards.

Mirrors the provisioning steps of stoffel-ca's tests/mvp/test_e2e.py and reuses its helpers.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import pathlib
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time

# Ed25519 PrivateKeyInfo (RFC 8410) header; the 32-byte seed follows.
ED25519_PKCS8_PREFIX = bytes.fromhex("302e020100300506032b657004220420")
NATIVE_UID = 61235
# The signer caps client certificate lifetime at this (tests/mvp/test_provisioning.py). The
# AAS authority provisioned by that helper expires slightly earlier, and a certificate must not
# outlive its grant, so the actual lifetime ends a little before the authority does.
CLIENT_LIFETIME_SECONDS = 86400
SERVER_DAYS = 30


def openssl(*arguments, **kwargs):
    return subprocess.run(["openssl", *map(str, arguments)], check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)


def canonical(path: pathlib.Path, value: object, uid: int) -> None:
    path.write_text(json.dumps(value, separators=(",", ":")))
    os.chmod(path, 0o400)
    os.chown(path, uid, uid)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository", required=True, type=pathlib.Path)
    parser.add_argument("--bin-dir", required=True, type=pathlib.Path)
    parser.add_argument("--out", required=True, type=pathlib.Path)
    parser.add_argument("--num-parties", required=True, type=int)
    parser.add_argument("--num-clients", required=True, type=int)
    args = parser.parse_args()

    sys.path.insert(0, str(args.repository / "tests" / "mvp"))
    from pg_fixture import PgFixture  # noqa: E402
    import test_provisioning as provisioning  # noqa: E402
    import test_projection as helpers  # noqa: E402

    if os.geteuid() != 0:
        raise RuntimeError("stoffel-ca needs root for its isolated numeric identities")
    bins = {
        "aas_provision": args.bin_dir / "stoffel-aas-provision",
        "aas_daemon": args.bin_dir / "stoffel-aas-daemon",
        "signer_provision": args.bin_dir / "stoffel-ca-signer-provision",
        "signer_daemon": args.bin_dir / "stoffel-ca-signer-daemon",
        "service": args.bin_dir / "stoffel-ca-service",
        "client": args.bin_dir / "stoffel-ca-client",
    }
    environment = dict(os.environ)

    def run_as(uid, groups, binary, arguments):
        result = helpers._run_identity(uid, uid, groups, binary, arguments,
                                       environment=environment, timeout=120,
                                       name=f"cohort-{arguments[0]}")
        if result.returncode != 0:
            raise RuntimeError(f"{binary.name} {arguments[0]} failed: {result.stderr[-4096:]}")
        return result

    run_id = f"cohort-{secrets.token_hex(4)}"
    durable = pathlib.Path("/var/lib") / f"stoffel-ca-{run_id}"
    runtime = pathlib.Path("/dev/shm") / run_id
    fixture = PgFixture(runtime / "pg", product_uid=provisioning.LIFECYCLE_UID)
    owned = provisioning.OwnedProcesses()
    logs = pathlib.Path(tempfile.mkdtemp(prefix="stoffel-ca-logs-"))
    handles = []
    out = args.out
    try:
        durable.mkdir(mode=0o711)
        runtime.mkdir(parents=True, mode=0o711)
        operator = durable / "operator"
        operator.mkdir(mode=0o700)
        operator_public = provisioning.create_operator_keys(operator)
        public = durable / "public"
        public.mkdir(mode=0o711)
        service_state = durable / "service"
        service_state.mkdir(mode=0o700)
        os.chown(service_state, provisioning.LIFECYCLE_UID, provisioning.LIFECYCLE_UID)
        backend_commands = durable / "backend-commands"
        backend_commands.mkdir(mode=0o700)
        os.chown(backend_commands, provisioning.BACKEND_UID, provisioning.BACKEND_UID)

        # 1. Provision AAS and the signer (the signer generates the root and its seed).
        with (logs / "ceremony.log").open("x") as log:
            aas_config, aas_config_path, signer_config, _ = provisioning.provision_case(
                durable / "product", "cohort", {k: str(v) for k, v in bins.items()},
                operator, operator_public, int(time.time()), log,
                listen=helpers._fresh_listen(), ca_uid=provisioning.LIFECYCLE_UID,
            )
            provisioning.run_product(str(bins["aas_provision"]), ["finalize", aas_config_path],
                                     label="AAS finalize", stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE)
        output = pathlib.Path(aas_config["output_directory"])
        aas_public, signer_public = public / "aas-public.json", public / "signer-public.json"
        shutil.copyfile(output / "config/aas-public.json", aas_public)
        shutil.copyfile(aas_config["signer_public_path"], signer_public)
        os.chmod(aas_public, 0o444)
        os.chmod(signer_public, 0o444)
        signer_value = json.loads(signer_public.read_text())
        for name in ("signer", "aas", "service"):
            handles += [(logs / f"{name}.stdout").open("x"), (logs / f"{name}.stderr").open("x")]

        # 2. Start the signer, AAS and PostgreSQL.
        signer = helpers._spawn_identity(
            provisioning.SIGNER_UID, provisioning.SIGNER_UID, [], bins["signer_daemon"],
            [signer_config["daemon_config_path"]], environment=environment,
            stdout=handles[0], stderr=handles[1], supervisor=True, owned=owned, name="signer")
        helpers._wait_path(pathlib.Path(signer_config["socket_path"]), signer)
        aas = helpers._spawn_identity(
            provisioning.AAS_UID, provisioning.AAS_UID, [], bins["aas_daemon"],
            ["serve", output / "config", "daemon.json"], environment=environment,
            stdout=handles[2], stderr=handles[3], supervisor=True, owned=owned, name="aas")
        wait_port(aas_config["listen"], aas, "AAS")
        fixture.initialize()
        fixture.apply_migrations(args.repository)

        # 3. Configure, reconcile and start the CA service (TLS only for its enrollment API).
        tls = durable / "service-tls"
        service_ca, service_cert, service_key = service_tls(tls, provisioning.LIFECYCLE_UID)
        service_listen = helpers._fresh_listen()
        service_config = service_state / "service.json"
        canonical(service_config, {
            "version": 1, "listen": service_listen, "hostname": "localhost",
            "tls_certificate_chain": str(service_cert), "tls_private_key": str(service_key),
            "lifecycle_directory": str(output / "lifecycle"), "lifecycle_leaf": "lifecycle.json",
            "aas_public_path": str(aas_public), "signer_public_path": str(signer_public),
            "signer_socket": signer_config["socket_path"], "signer_uid": provisioning.SIGNER_UID,
            "signer_cgroup": signer_config["expected_ca_cgroup"],
            "projector_database_url": fixture.projector_dsn,
            "application_database_url": fixture.application_dsn,
            "issuer_id": signer_value["epoch"]["issuer_id"],
            "key_epoch_id": signer_value["epoch"]["key_epoch_id"],
            "issuer_common_name": signer_config["issuer_common_name"],
            "authority_id": aas_config["authority_id"],
            "approval_key_id": signer_config["approval_key_id"],
            "current_key_id": signer_config["current_key_id"], "ca_generation": 1,
            "crl_uri": aas_config["crl_uri"], "audience": aas_config["audience"],
            "crl_publication_audience": f"crl-publisher-{run_id}",
            "crl_retained_path": str(service_state / "current-crl.json"),
            "crl_request_directory": str(service_state / "crl-requests"),
            "singleton_lock_path": str(service_state / "singleton.lock"),
            "max_connections": 16, "challenge_lifetime_seconds": 120,
            "crl_lifetime_seconds": 1200, "write_timeout_ms": 5000,
        }, provisioning.LIFECYCLE_UID)
        ca_groups = [provisioning.SIGNER_UID]
        run_as(provisioning.LIFECYCLE_UID, ca_groups, bins["service"],
               ["mvp-reconcile", service_config])
        run_as(provisioning.LIFECYCLE_UID, ca_groups, bins["service"],
               ["mvp-publish-crl", service_config, f"initial-{run_id}"])
        service = helpers._spawn_identity(
            provisioning.LIFECYCLE_UID, provisioning.LIFECYCLE_UID, ca_groups, bins["service"],
            ["mvp-serve", service_config], environment=environment,
            stdout=handles[4], stderr=handles[5], supervisor=True, owned=owned, name="service")
        wait_port(service_listen, service, "CA service")

        # 4. One AAS grant spanning the authority's whole validity (its maximum grant duration);
        #    every client is admitted under it.
        now = int(time.time())
        grant_from, grant_until = int(aas_config["valid_from"]), int(aas_config["valid_until"])
        client_lifetime = min(CLIENT_LIFETIME_SECONDS, grant_until - now - 300)
        grant_id = f"grant-{run_id}"
        backend_dir = output / "backend"
        grant_command = backend_commands / "grant.json"
        canonical(grant_command, {
            "version": 1, "mutation_id": f"grant-mutation-{run_id}",
            "grant": {
                "grant_id": grant_id, "authority_id": aas_config["authority_id"],
                "subject": "stoffel-compose-client", "permissions": ["submit-input", "read-output"],
                "valid_from": grant_from, "valid_until": grant_until,
                "status": "active", "replacement_id": None, "version": 1,
            },
            "expected_authority_version": 1,
        }, provisioning.BACKEND_UID)
        run_as(provisioning.BACKEND_UID, [], bins["client"],
               ["aas-create-grant", backend_dir, "application.json", grant_command])

        for directory in ("pub/nodes", "pub/clients", "priv/nodes", "priv/clients"):
            (out / directory).mkdir(parents=True, exist_ok=True)
        service_port = int(service_listen.split(":")[1])

        # 5. Issue each client through stoffel-ca's native flow.
        for index in range(args.num_clients):
            native = durable / f"native-{index}"
            native.mkdir(mode=0o700)
            os.chown(native, NATIVE_UID, NATIVE_UID)
            native_ca = native / "service-ca.pem"
            shutil.copyfile(service_ca, native_ca)
            os.chown(native_ca, NATIVE_UID, NATIVE_UID)
            os.chmod(native_ca, 0o400)
            native_config = native / "native.json"
            client_id = f"client{index}-{run_id}"
            canonical(native_config, {
                "version": 1, "service_host": "127.0.0.1", "service_port": service_port,
                "service_ca_bundle": str(native_ca),
                "key_path": str(native / "client.key"),
                "certificate_path": str(native / "client.pem"),
                "state_path": str(native / "state.json"),
                "crl_floor_path": str(native / "crl-floor.json"),
                "crl_cache_path": str(native / "current.crl"),
                "issuer_id": signer_value["epoch"]["issuer_id"],
                "key_epoch_id": signer_value["epoch"]["key_epoch_id"],
                "issuer_common_name": signer_config["issuer_common_name"],
                "issuer_public_key_ed25519": signer_value["epoch"]["public_key"],
                "authority_key_identifier": signer_value["epoch"]["spki_sha256"],
                "crl_uri": aas_config["crl_uri"], "domain": aas_config["domain"],
                "authority_id": aas_config["authority_id"],
                "grant_id": grant_id, "client_id": client_id,
                "credential_lifetime_seconds": client_lifetime,
            }, NATIVE_UID)
            prepared = json.loads(run_as(NATIVE_UID, [], bins["client"],
                                         ["native-prepare", native_config]).stdout)
            csr = base64.urlsafe_b64decode(prepared["intent"]["canonical_csr_der"] + "==")
            public_key = openssl("req", "-inform", "DER", "-pubkey", "-noout", input=csr).stdout
            spki = openssl("pkey", "-pubin", "-outform", "DER", input=public_key).stdout
            fingerprint = base64.urlsafe_b64encode(hashlib.sha256(spki).digest()).rstrip(b"=").decode()
            admit_command = backend_commands / f"admit-{index}.json"
            canonical(admit_command, {
                "version": 1, "mutation_id": f"client-mutation-{index}-{run_id}",
                "client": {
                    "client_id": client_id, "lineage_id": f"lineage-{index}-{run_id}",
                    "grant_id": grant_id, "subject": "stoffel-compose-client",
                    "key_fingerprint": fingerprint, "status": "active", "version": 1,
                },
                "expected_grant_version": 1,
            }, provisioning.BACKEND_UID)
            run_as(provisioning.BACKEND_UID, [], bins["client"],
                   ["aas-admit-client", backend_dir, "application.json", admit_command])
            run_as(NATIVE_UID, [], bins["client"], ["native-issue", native_config])
            openssl("x509", "-in", native / "client.pem", "-outform", "DER",
                    "-out", out / f"pub/clients/client{index}.crt")
            # pkcs8 -topk8, not pkey: for EC keys `pkey -outform DER` writes SEC1, and
            # stoffel-run loads PKCS#8 only.
            openssl("pkcs8", "-topk8", "-nocrypt", "-in", native / "client.key", "-outform", "DER",
                    "-out", out / f"priv/clients/client{index}.der")
            print(f"issued client{index} through stoffel-ca", flush=True)

        # 6. Export stoffel-ca's root.
        root_der = pathlib.Path(aas_config["signer_public_path"]).parent / "native-ca.v1.der"
        shutil.copyfile(root_der, out / "pub/cohort-ca.crt")

        # 7. INTERIM, TEST-ONLY: sign coordinator/node certificates with the issuer seed.
        seed = (pathlib.Path(signer_config["custody_directory"]) / "issuer-seed.v1").read_bytes()
        if len(seed) != 32:
            raise RuntimeError("unexpected issuer seed length")
        with tempfile.TemporaryDirectory() as scratch:
            scratch = pathlib.Path(scratch)
            ca_key = scratch / "issuer.pem"
            openssl("pkey", "-inform", "DER", "-out", ca_key, input=ED25519_PKCS8_PREFIX + seed)
            ca_cert = scratch / "root.pem"
            openssl("x509", "-inform", "DER", "-in", root_der, "-out", ca_cert)
            sign_server(scratch, ca_cert, ca_key, "coordinator",
                        out / "pub/coord.crt", out / "priv/coord.der")
            sign_server(scratch, ca_cert, ca_key, "operator",
                        out / "pub/operator.crt", out / "priv/operator.der")
            for index in range(args.num_parties):
                sign_server(scratch, ca_cert, ca_key, f"party{index}",
                            out / f"pub/nodes/node{index}.crt", out / f"priv/nodes/node{index}.der")
        print(f"signed coordinator, operator and {args.num_parties} party certificates with the issuer seed",
              flush=True)
        return 0
    finally:
        owned.cleanup()
        if fixture._data_identity is not None and fixture.stop("fast"):
            fixture.cleanup_data()
        if fixture._socket_identity is not None:
            fixture.cleanup_socket()
        for handle in handles:
            handle.close()
        if sys.exc_info()[0] is not None:
            for log in sorted(logs.glob("*")):
                tail = log.read_text(errors="replace")[-2000:]
                if tail.strip():
                    print(f"--- {log.name} ---\n{tail}", file=sys.stderr)
        shutil.rmtree(durable, ignore_errors=True)
        shutil.rmtree(runtime, ignore_errors=True)
        shutil.rmtree(logs, ignore_errors=True)


def wait_port(listen: str, process, label: str) -> None:
    host, port = listen.split(":")
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"{label} exited before readiness")
        try:
            with socket.create_connection((host, int(port)), timeout=.2):
                return
        except OSError:
            time.sleep(.05)
    raise RuntimeError(f"{label} did not bind {listen}")


def service_tls(root: pathlib.Path, uid: int):
    """TLS material for the CA service's own enrollment endpoint (unrelated to the cohort)."""
    root.mkdir(mode=0o711)
    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
            "-subj", "/CN=stoffel-ca enrollment TLS", "-keyout", root / "ca.key",
            "-out", root / "ca.pem")
    openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
            "-keyout", root / "server.key", "-out", root / "server.csr")
    (root / "server.ext").write_text(
        "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\nsubjectAltName=DNS:localhost,IP:127.0.0.1\n")
    openssl("x509", "-req", "-in", root / "server.csr", "-CA", root / "ca.pem",
            "-CAkey", root / "ca.key", "-CAcreateserial", "-days", "2",
            "-extfile", root / "server.ext", "-out", root / "server.pem")
    for name in ("server.key", "server.pem"):
        os.chown(root / name, uid, uid)
        os.chmod(root / name, 0o400)
    os.chmod(root / "ca.pem", 0o444)
    return root / "ca.pem", root / "server.pem", root / "server.key"


def sign_server(scratch, ca_cert, ca_key, dns_name, cert_out, key_out) -> None:
    key = scratch / f"{dns_name}.key"
    openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", key)
    openssl("pkcs8", "-topk8", "-nocrypt", "-in", key, "-outform", "DER", "-out", key_out)
    csr = scratch / f"{dns_name}.csr"
    openssl("req", "-new", "-key", key, "-subj", f"/CN={dns_name}", "-out", csr)
    extensions = scratch / f"{dns_name}.ext"
    extensions.write_text(
        "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
        f"extendedKeyUsage=serverAuth,clientAuth\nsubjectAltName=DNS:{dns_name}\n")
    # Ed25519 signs without a separate digest, so no -sha256 here.
    openssl("x509", "-req", "-in", csr, "-CA", ca_cert, "-CAkey", ca_key,
            "-set_serial", "0x" + secrets.token_hex(16), "-days", SERVER_DAYS,
            "-extfile", extensions, "-outform", "DER", "-out", cert_out)


if __name__ == "__main__":
    sys.exit(main())
