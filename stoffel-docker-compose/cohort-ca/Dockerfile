# Disposable stoffel-ca for ./gen-cohort-ids: provisions AAS, the signer, PostgreSQL
# and the CA service inside one privileged container, issues client certificates,
# then tears everything down. stoffel-ca is Linux-only and needs root, isolated
# numeric identities, setpriv and PostgreSQL 17.
#
# Build context: this directory. Additional context "stoffelca": a stoffel-ca checkout.
FROM rust:1.92.0-trixie

RUN apt-get update && apt-get install -y --no-install-recommends \
        postgresql-17 libpq-dev cmake clang python3 openssl util-linux coreutils procps \
    && rm -rf /var/lib/apt/lists/*

COPY --from=stoffelca . /src/stoffel-ca
WORKDIR /src/stoffel-ca
RUN --mount=type=cache,id=stoffel-ca-cargo-registry,target=/usr/local/cargo/registry \
    --mount=type=cache,id=stoffel-ca-target,target=/src/stoffel-ca/target \
    cargo build --locked --release --workspace --bins \
    && mkdir -p /opt/stoffel-ca/bin/release \
    && cp target/release/stoffel-aas-provision target/release/stoffel-aas-daemon \
          target/release/stoffel-ca-signer-provision target/release/stoffel-ca-signer-daemon \
          target/release/stoffel-ca-service target/release/stoffel-ca-client \
          /opt/stoffel-ca/bin/release/

COPY issue-cohort-ids.py /app/issue-cohort-ids.py
ENTRYPOINT ["python3", "/app/issue-cohort-ids.py", "--repository", "/src/stoffel-ca", \
            "--bin-dir", "/opt/stoffel-ca/bin/release", "--out", "/out"]
