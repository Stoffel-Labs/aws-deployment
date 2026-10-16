#!/usr/bin/env python3

import os
import aws_cdk as cdk
from aws_cdk import (
    CfnOutput,
    Duration,
    Stack,
    aws_ec2 as ec2,
    aws_ecr_assets as ecr_assets,
    aws_ecs as ecs,
    aws_logs as logs,
    aws_s3 as s3,
)
from constructs import Construct


def _load_regions():
    """
    Region assignment: one AWS region per party, plus a dedicated region for
    the coordinator. Read from regions.conf — the single source of truth also
    used by the shell scripts (run-nodes, upload-program, ...), which can't
    import this file directly.
    """
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "regions.conf")
    values = {}
    with open(path) as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip('"')
    return values["COORD_REGION"], values["PARTY_REGIONS"].split()


COORD_REGION, PARTY_REGIONS = _load_regions()
N_PARTIES = len(PARTY_REGIONS)
DEFAULT_NUM_NODES = 4
DEFAULT_THRESHOLD = 1


class StoffelCoordinatorStack(Stack):
    """
    Off-chain coordinator for a cross-region StoffelVM MPC cluster, running
    as a one-off ECS Fargate task per run-nodes invocation instead of a
    long-lived EC2 instance (see stoffel-ec2-cross-region-deployment, whose
    docstrings this one mirrors throughout).

    Unlike the EC2 deployment, a Fargate task's public IP (its ENI's
    associated Elastic IP-equivalent) is assigned only once the task is
    actually RUNNING — it can't be known at `cdk deploy` time, since there is
    no persistent instance to pre-allocate an address for. So:
      - run-nodes resolves each task's public IP only after launching it (via
        `ecs describe-tasks` + `ec2 describe-network-interfaces`), and must
        launch the coordinator, then party0, then the remaining parties, in
        that order — each stage's address is a prerequisite override for the
        next (see run-nodes).
      - Every node's own advertised address is instead self-discovered inside
        the container (STOFFEL_ADVERTISE_PUBLIC=true, baked in here at synth
        time — see StoffelPartyStack), not passed in as a resolved IP.
      - The full peer-to-peer ping sweep (which the EC2 deployment can fire
        immediately after each node's own work finishes, since every address
        was already known before any container started) instead needs an
        S3-published "address book" + AddressWaiter sidecar polling loop:
        run-nodes uploads a small CSV of every resolved public IP only once
        every node is RUNNING, and each task's AddressWaiter container
        (below) polls S3 for it and drops it on a shared volume; the main
        container's own entry_point waits for that file (after its real work
        is done) and pings every peer from it. See ../ping-matrix.

    This deployment does not support the EC2 deployment's eBPF/bpftrace-based
    profiling (--input-path-profile, the bpftrace_snippet in run-nodes,
    make-flamegraph): Fargate tasks cannot run in --privileged mode or share
    the host PID namespace, both of which bpftrace's kprobe/uprobe attachment
    and ustack symbol resolution require. Only the plain cgroup-based
    PEAK_MEM_BYTES figure (unprivileged, works fine under Fargate) is still
    reported.

    CDK context (pass via --context key=value):
      num_nodes  - number of party regions (from regions.conf) to deploy
                   task-definition stacks for (optional, default: 4). Unlike
                   the EC2 deployment, this only bounds how many
                   StoffelParty*Stacks exist to be run-task'd against — it
                   does not provision any always-on compute, so there's no
                   per-deployed-party idle cost to weigh here.
      threshold  - MPC threshold t (optional, default: 1); num_nodes must
                   be >= 2t+1. Not baked into any task definition — run-nodes
                   still passes --threshold per run as a container override;
                   this context value only bounds num_nodes at deploy time.
    """

    def __init__(self, scope: Construct, construct_id: str, *, programs_bucket_name: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        vpc = ec2.Vpc(
            self, "Vpc",
            ip_addresses=ec2.IpAddresses.cidr("172.30.0.0/16"),
            max_azs=2,
            nat_gateways=0,
        )
        cluster = ecs.Cluster(self, "Cluster", vpc=vpc)

        sg = ec2.SecurityGroup(self, "SG", vpc=vpc, allow_all_outbound=True)
        sg.add_ingress_rule(ec2.Peer.any_ipv4(), ec2.Port.tcp(31415))
        # ICMP echo (ping) for RTT measurement — see the full-mesh ping-sweep
        # logic baked into this container's entry_point below.
        sg.add_ingress_rule(ec2.Peer.any_ipv4(), ec2.Port.icmp_ping())

        log_group = logs.LogGroup(self, "Logs", retention=logs.RetentionDays.ONE_WEEK)

        # Central program storage. Party tasks in every region pull from
        # here at run-nodes time. S3 ARNs carry no region/account component,
        # so cross-region reads need no special bucket policy.
        bucket = s3.Bucket(
            self, "ProgramsBucket",
            bucket_name=programs_bucket_name,
            removal_policy=cdk.RemovalPolicy.RETAIN,
            enforce_ssl=True,
        )

        image = ecr_assets.DockerImageAsset(
            self, "Image",
            directory="../stoffel-mpc-coordinator",
            platform=ecr_assets.Platform.LINUX_ARM64,
            file="Dockerfile.benchmark",
            # Dockerfile.benchmark's `COPY --from=stoffelvm` pulls in
            # StoffelVM source (its Cargo.toml patches stoffel-vm-types to
            # a local path there) — this supplies that named build context.
            # Must be absolute: docker resolves relative build-context paths
            # against its own cwd, which is the bundled asset staging dir
            # under cdk.out, not this repo checkout.
            build_contexts={
                "stoffelvm": os.path.join(
                    os.path.dirname(os.path.abspath(__file__)), "..", "StoffelVM"
                ),
            },
        )

        task = ecs.FargateTaskDefinition(
            self, "CoordTask", cpu=1024, memory_limit_mib=2048,
            runtime_platform=ecs.RuntimePlatform(
                cpu_architecture=ecs.CpuArchitecture.ARM64,
                operating_system_family=ecs.OperatingSystemFamily.LINUX,
            ),
        )
        # Identity certs/keys aren't baked into the coordinator image (see
        # StoffelPartyStack's docstring) — an init container pulls the whole
        # ids/ tree from S3 into a task-scoped scratch volume before the
        # coordinator container starts. Its S3 location is identical across
        # runs, so — unlike the program a party downloads — it's baked in
        # here at synth time instead of being supplied as a run-nodes-time
        # override.
        task.add_volume(name="ids")
        # Shared scratch volume between the coordinator and AddressWaiter
        # below — see the class docstring for why the full-mesh ping list
        # arrives this way instead of via a startup override.
        task.add_volume(name="addresses")
        bucket.grant_read(task.task_role)

        container = task.add_container(
            "Container",
            image=image,
            # STOFFEL_AUTH_TOKEN is deliberately not baked in here — like
            # every other per-run value, run-nodes supplies it as a
            # containerOverride (default "1"), mirroring the EC2
            # deployment's build_coord_script.
            environment={},
            # "run-coord" is a $0 placeholder so that the real args
            # (--n/--t/--one-off/--initial-mpc-nodes/...), supplied by
            # run-nodes as a "command" containerOverride, land in "$@"
            # starting at $1 instead of being baked in at synth time — every
            # run-nodes invocation is a fresh one-off execution with its own
            # party count/threshold/execution id, mirroring how the EC2
            # deployment's build_coord_script computes these per run rather
            # than at `cdk deploy` time.
            entry_point=[
                "/bin/bash", "-c",
                '/app/run-coord "$@"; EXIT=$?; '
                'for i in $(seq 1 150); do [ -f /shared/addresses.csv ] && break; sleep 2; done; '
                'if [ -f /shared/addresses.csv ]; then '
                '  while IFS="=" read -r NAME ADDR; do '
                '    [ "$NAME" = "coord" ] && continue; '
                '    echo "Pinging $NAME..."; '
                '    ping -c 4 "$ADDR" || true; '
                '  done < /shared/addresses.csv; '
                'fi; '
                'exit $EXIT',
                "run-coord",
            ],
            port_mappings=[
                ecs.PortMapping(container_port=31415, protocol=ecs.Protocol.TCP),
            ],
            logging=ecs.LogDrivers.aws_logs(stream_prefix="coordinator", log_group=log_group),
        )
        container.add_mount_points(
            ecs.MountPoint(container_path="/app/ids", source_volume="ids", read_only=True),
            ecs.MountPoint(container_path="/shared", source_volume="addresses", read_only=True),
        )

        ids_downloader = task.add_container(
            "IdsDownloader",
            image=ecs.ContainerImage.from_registry("public.ecr.aws/aws-cli/aws-cli"),
            essential=False,
            command=["s3", "cp", "--recursive", f"s3://{programs_bucket_name}/ids/", "/app/ids/"],
            logging=ecs.LogDrivers.aws_logs(stream_prefix="ids-downloader", log_group=log_group),
        )
        ids_downloader.add_mount_points(
            ecs.MountPoint(container_path="/app/ids", source_volume="ids", read_only=False)
        )
        container.add_container_dependencies(
            ecs.ContainerDependency(
                container=ids_downloader,
                condition=ecs.ContainerDependencyCondition.SUCCESS,
            ),
        )

        address_waiter = task.add_container(
            "AddressWaiter",
            image=ecs.ContainerImage.from_registry("public.ecr.aws/aws-cli/aws-cli"),
            essential=False,
            entry_point=["/bin/sh", "-c"],
            # Placeholder — run-nodes overrides this with the real bucket and
            # this run's unique address-book S3 key once every node's public
            # IP has been resolved.
            command=[
                "for i in $(seq 1 150); do aws s3 cp s3://PLACEHOLDER/PLACEHOLDER /shared/addresses.csv "
                ">/dev/null 2>&1 && exit 0; sleep 5; done; exit 1",
            ],
            logging=ecs.LogDrivers.aws_logs(stream_prefix="address-waiter", log_group=log_group),
        )
        address_waiter.add_mount_points(
            ecs.MountPoint(container_path="/shared", source_volume="addresses", read_only=False)
        )

        CfnOutput(self, "ClusterName", value=cluster.cluster_name)
        CfnOutput(self, "CoordTaskDef", value=task.task_definition_arn)
        CfnOutput(self, "SecurityGroupId", value=sg.security_group_id)
        CfnOutput(self, "SubnetIds", value=",".join(s.subnet_id for s in vpc.public_subnets))
        CfnOutput(self, "LogGroupName", value=log_group.log_group_name)
        CfnOutput(self, "ProgramsBucketName", value=bucket.bucket_name)


class StoffelPartyStack(Stack):
    """
    A single StoffelVM party node, deployed as a one-off ECS Fargate task in
    its own AWS region. See StoffelCoordinatorStack's docstring for the
    address-book/AddressWaiter mechanism this deployment needs in place of
    the EC2 deployment's up-front Elastic IPs.

    Programs live in the central S3 bucket owned by StoffelCoordinatorStack.
    Fargate tasks can't mount an S3 bucket like a filesystem, and the
    StoffelVM runtime image doesn't bundle the AWS CLI, so a small
    "Downloader" init container (public amazon/aws-cli image) pulls the
    program run-nodes selected into a task-scoped scratch volume before the
    party container starts, on every run.

    STOFFEL_COORD_ADDR / STOFFEL_BOOTSTRAP_ADDR are intentionally left out of
    the baked-in environment: they depend on the coordinator's and party0's
    public IPs, which aren't known until those tasks are actually running.
    run-nodes supplies them as container overrides at launch time, once
    resolved (see run-nodes' launch ordering: coordinator, then party0, then
    the rest).

    STOFFEL_ADVERTISE_PUBLIC=true (rather than a resolved STOFFEL_ADVERTISE_IP,
    as the EC2 deployment passes) is baked in at synth time instead: unlike a
    pre-allocated Elastic IP, this task's own public IP doesn't exist yet at
    the point run-nodes would need to supply it as a launch override, so
    entrypoint.sh must resolve its own address itself, after the ENI already
    has one.
    """

    PROGRAM_MOUNT = "/app/programs"

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        party_id: int,
        programs_bucket_name: str,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        bind_port = 9000 + party_id
        rpc_port = 16180 + party_id

        vpc = ec2.Vpc(
            self, "Vpc",
            ip_addresses=ec2.IpAddresses.cidr("172.31.0.0/16"),
            max_azs=2,
            nat_gateways=0,
        )
        cluster = ecs.Cluster(self, "Cluster", vpc=vpc)

        # Each region hosts exactly one party, so the security group only
        # needs to open that party's own ports.
        sg = ec2.SecurityGroup(self, "SG", vpc=vpc, allow_all_outbound=True)
        any4 = ec2.Peer.any_ipv4()
        sg.add_ingress_rule(any4, ec2.Port.tcp(bind_port))
        sg.add_ingress_rule(any4, ec2.Port.udp(bind_port))
        sg.add_ingress_rule(any4, ec2.Port.tcp(rpc_port))
        sg.add_ingress_rule(any4, ec2.Port.udp(rpc_port))
        sg.add_ingress_rule(any4, ec2.Port.icmp_ping())
        if party_id == 0:
            sg.add_ingress_rule(any4, ec2.Port.tcp(10000))
            sg.add_ingress_rule(any4, ec2.Port.udp(10000))

        log_group = logs.LogGroup(self, "Logs", retention=logs.RetentionDays.ONE_WEEK)

        bucket = s3.Bucket.from_bucket_name(self, "ProgramsBucket", programs_bucket_name)

        image = ecr_assets.DockerImageAsset(
            self, "Image",
            directory="../StoffelVM",
            platform=ecr_assets.Platform.LINUX_ARM64,
            file="Dockerfile.benchmark",
            # Dockerfile.benchmark's `COPY --from=coordinator` pulls in the
            # stoffel-mpc-coordinator source — see the matching note in
            # StoffelCoordinatorStack.
            build_contexts={
                "coordinator": os.path.join(
                    os.path.dirname(os.path.abspath(__file__)), "..", "stoffel-mpc-coordinator"
                ),
            },
            # All party stacks build from identical source, so without this
            # they'd share one CDK asset hash across regions/stacks.
            # cdk-assets dedupes the *build* correctly in that case but does
            # not reliably re-tag/re-push per destination when the shared
            # asset spans multiple stacks, producing "tag does not exist" on
            # push. extra_hash forces a distinct asset per party so each
            # stack publishes independently.
            extra_hash=str(party_id),
        )

        environment = {
            "STOFFEL_ENTRY": "main",
            "RUST_LOG": "info",
            "RUST_BACKTRACE": "1",
            "STOFFEL_SKIP_HOST_WAIT": "true",
            "STOFFEL_ROLE": "leader" if party_id == 0 else "party",
            "STOFFEL_PARTY_ID": str(party_id),
            "STOFFEL_ADVERTISE_PUBLIC": "true",
            "STOFFEL_BIND_ADDR": f"0.0.0.0:{bind_port}",
            "STOFFEL_RPC_ADDR": f"0.0.0.0:{rpc_port}",
            "STOFFEL_CERT": f"/app/ids/pub/nodes/node{party_id}.crt",
            "STOFFEL_KEY": f"/app/ids/priv/nodes/node{party_id}.der",
        }

        task = ecs.FargateTaskDefinition(
            self, "PartyTask", cpu=1024, memory_limit_mib=2048,
            runtime_platform=ecs.RuntimePlatform(
                cpu_architecture=ecs.CpuArchitecture.ARM64,
                operating_system_family=ecs.OperatingSystemFamily.LINUX,
            ),
        )
        task.add_volume(name="programs")
        task.add_volume(name="ids")
        task.add_volume(name="addresses")
        bucket.grant_read(task.task_role)

        downloader = task.add_container(
            "Downloader",
            image=ecs.ContainerImage.from_registry("public.ecr.aws/aws-cli/aws-cli"),
            essential=False,
            # Placeholder — run-nodes overrides this with the real S3 URI
            # and destination path for the selected program on every run.
            command=[
                "s3", "cp",
                f"s3://{programs_bucket_name}/PLACEHOLDER",
                f"{self.PROGRAM_MOUNT}/PLACEHOLDER",
            ],
            logging=ecs.LogDrivers.aws_logs(stream_prefix="downloader", log_group=log_group),
        )
        downloader.add_mount_points(
            ecs.MountPoint(container_path=self.PROGRAM_MOUNT, source_volume="programs", read_only=False)
        )

        ids_downloader = task.add_container(
            "IdsDownloader",
            image=ecs.ContainerImage.from_registry("public.ecr.aws/aws-cli/aws-cli"),
            essential=False,
            command=["s3", "cp", "--recursive", f"s3://{programs_bucket_name}/ids/", "/app/ids/"],
            logging=ecs.LogDrivers.aws_logs(stream_prefix="ids-downloader", log_group=log_group),
        )
        ids_downloader.add_mount_points(
            ecs.MountPoint(container_path="/app/ids", source_volume="ids", read_only=False)
        )

        port_mappings = [
            ecs.PortMapping(container_port=bind_port, protocol=ecs.Protocol.TCP),
            ecs.PortMapping(container_port=bind_port, protocol=ecs.Protocol.UDP),
        ]
        if party_id == 0:
            port_mappings += [
                ecs.PortMapping(container_port=10000, protocol=ecs.Protocol.TCP),
                ecs.PortMapping(container_port=10000, protocol=ecs.Protocol.UDP),
            ]
        port_mappings += [
            ecs.PortMapping(container_port=rpc_port, protocol=ecs.Protocol.TCP),
            ecs.PortMapping(container_port=rpc_port, protocol=ecs.Protocol.UDP),
        ]

        container_kwargs = dict(
            image=image,
            environment=environment,
            port_mappings=port_mappings,
            logging=ecs.LogDrivers.aws_logs(stream_prefix=f"party{party_id}", log_group=log_group),
            # After the real work is done, wait for AddressWaiter (below) to
            # drop the full-mesh address book on the shared volume, then ping
            # every other entity from it — see StoffelCoordinatorStack's
            # docstring for why this replaces the EC2 deployment's
            # immediate-ping approach. PEAK_MEM_BYTES (cgroup-based, no
            # privileged mode needed) is still reported; bpftrace profiling
            # is not (see the class docstring).
            entry_point=[
                "/bin/bash", "-c",
                '/app/entrypoint.sh; EXIT=$?; '
                'for i in $(seq 1 150); do [ -f /shared/addresses.csv ] && break; sleep 2; done; '
                'if [ -f /shared/addresses.csv ]; then '
                f'  while IFS="=" read -r NAME ADDR; do '
                f'    [ "$NAME" = "node{party_id}" ] && continue; '
                '    echo "Pinging $NAME..."; '
                '    ping -c 4 "$ADDR" || true; '
                '  done < /shared/addresses.csv; '
                'fi; '
                'MEM=$(cat /sys/fs/cgroup/memory.peak 2>/dev/null'
                ' || cat /sys/fs/cgroup/memory/memory.max_usage_in_bytes 2>/dev/null'
                ' || cat /sys/fs/cgroup/memory.current 2>/dev/null);'
                ' [ -n "$MEM" ] && echo "PEAK_MEM_BYTES: $MEM";'
                ' exit $EXIT',
            ],
        )
        if party_id == 0:
            container_kwargs["health_check"] = ecs.HealthCheck(
                command=["CMD-SHELL", "netstat -tuln | grep -q ':9000' || exit 1"],
                interval=Duration.seconds(5),
                timeout=Duration.seconds(3),
                retries=10,
                start_period=Duration.seconds(10),
            )
        container = task.add_container("Container", **container_kwargs)
        container.add_mount_points(
            ecs.MountPoint(container_path=self.PROGRAM_MOUNT, source_volume="programs", read_only=True),
            ecs.MountPoint(container_path="/app/ids", source_volume="ids", read_only=True),
            ecs.MountPoint(container_path="/shared", source_volume="addresses", read_only=True),
        )
        container.add_container_dependencies(
            ecs.ContainerDependency(
                container=downloader,
                condition=ecs.ContainerDependencyCondition.SUCCESS,
            ),
            ecs.ContainerDependency(
                container=ids_downloader,
                condition=ecs.ContainerDependencyCondition.SUCCESS,
            ),
        )

        address_waiter = task.add_container(
            "AddressWaiter",
            image=ecs.ContainerImage.from_registry("public.ecr.aws/aws-cli/aws-cli"),
            essential=False,
            entry_point=["/bin/sh", "-c"],
            # Placeholder — run-nodes overrides this with the real bucket/key
            # for this run once every node's public IP has been resolved.
            command=[
                "for i in $(seq 1 150); do aws s3 cp s3://PLACEHOLDER/PLACEHOLDER /shared/addresses.csv "
                ">/dev/null 2>&1 && exit 0; sleep 5; done; exit 1",
            ],
            logging=ecs.LogDrivers.aws_logs(stream_prefix="address-waiter", log_group=log_group),
        )
        address_waiter.add_mount_points(
            ecs.MountPoint(container_path="/shared", source_volume="addresses", read_only=False)
        )

        CfnOutput(self, "ClusterName", value=cluster.cluster_name)
        CfnOutput(self, "PartyTaskDef", value=task.task_definition_arn)
        CfnOutput(self, "SecurityGroupId", value=sg.security_group_id)
        CfnOutput(self, "SubnetIds", value=",".join(s.subnet_id for s in vpc.public_subnets))
        CfnOutput(self, "LogGroupName", value=log_group.log_group_name)
        CfnOutput(self, "BindPort", value=str(bind_port))
        CfnOutput(self, "RpcPort", value=str(rpc_port))


class StoffelClientStack(Stack):
    """
    Fargate launcher for MPC clients — lets run-client-fargate launch a
    one-off client task instead of running run-client locally. Identical in
    spirit to stoffel-ec2-cross-region-deployment's StoffelClientStack (a
    client only ever makes outbound connections to the coordinator/party
    tasks' already-public addresses, so its own compute backend has no
    bearing on the party/coordinator compute backend — this stack's
    definition is carried over unchanged).

    Deployed once, in COORD_REGION, regardless of how many regions host
    party nodes.
    """

    def __init__(self, scope: Construct, construct_id: str, *, programs_bucket_name: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        vpc = ec2.Vpc(
            self, "Vpc",
            ip_addresses=ec2.IpAddresses.cidr("172.32.0.0/16"),
            max_azs=2,
            nat_gateways=0,
        )
        cluster = ecs.Cluster(self, "Cluster", vpc=vpc)

        sg = ec2.SecurityGroup(self, "SG", vpc=vpc, allow_all_outbound=True)

        log_group = logs.LogGroup(self, "Logs", retention=logs.RetentionDays.ONE_WEEK)

        bucket = s3.Bucket.from_bucket_name(self, "ProgramsBucket", programs_bucket_name)

        image = ecs.ContainerImage.from_asset(
            "../StoffelVM",
            platform=ecr_assets.Platform.LINUX_ARM64,
            file="Dockerfile.benchmark",
            build_contexts={
                "coordinator": os.path.join(
                    os.path.dirname(os.path.abspath(__file__)), "..", "stoffel-mpc-coordinator"
                ),
            },
        )

        task = ecs.FargateTaskDefinition(
            self, "ClientTask", cpu=512, memory_limit_mib=1024,
            runtime_platform=ecs.RuntimePlatform(
                cpu_architecture=ecs.CpuArchitecture.ARM64,
                operating_system_family=ecs.OperatingSystemFamily.LINUX,
            ),
        )
        task.add_volume(name="ids")
        task.add_volume(name="programs")
        bucket.grant_read(task.task_role)

        ids_downloader = task.add_container(
            "IdsDownloader",
            image=ecs.ContainerImage.from_registry("public.ecr.aws/aws-cli/aws-cli"),
            essential=False,
            command=["s3", "cp", "--recursive", f"s3://{programs_bucket_name}/ids/", "/app/ids/"],
            logging=ecs.LogDrivers.aws_logs(stream_prefix="ids-downloader", log_group=log_group),
        )
        ids_downloader.add_mount_points(
            ecs.MountPoint(container_path="/app/ids", source_volume="ids", read_only=False)
        )

        program_downloader = task.add_container(
            "ProgramDownloader",
            image=ecs.ContainerImage.from_registry("public.ecr.aws/aws-cli/aws-cli"),
            essential=False,
            command=["s3", "ls", f"s3://{programs_bucket_name}/"],
            logging=ecs.LogDrivers.aws_logs(stream_prefix="program-downloader", log_group=log_group),
        )
        program_downloader.add_mount_points(
            ecs.MountPoint(container_path="/app/programs", source_volume="programs", read_only=False)
        )

        container = task.add_container(
            "Container",
            image=image,
            environment={
                "STOFFEL_ROLE": "client",
                "RUST_BACKTRACE": "1",
                "STOFFEL_CLIENT_DELAY": "0",
            },
            logging=ecs.LogDrivers.aws_logs(stream_prefix="client", log_group=log_group),
        )
        container.add_mount_points(
            ecs.MountPoint(container_path="/app/ids", source_volume="ids", read_only=True),
            ecs.MountPoint(container_path="/app/programs", source_volume="programs", read_only=True),
        )
        container.add_container_dependencies(
            ecs.ContainerDependency(
                container=ids_downloader,
                condition=ecs.ContainerDependencyCondition.SUCCESS,
            ),
            ecs.ContainerDependency(
                container=program_downloader,
                condition=ecs.ContainerDependencyCondition.SUCCESS,
            ),
        )

        CfnOutput(self, "ClusterName", value=cluster.cluster_name)
        CfnOutput(self, "ClientTaskDef", value=task.task_definition_arn)
        CfnOutput(self, "SecurityGroupId", value=sg.security_group_id)
        CfnOutput(self, "SubnetIds", value=",".join(s.subnet_id for s in vpc.public_subnets))
        CfnOutput(self, "LogGroupName", value=log_group.log_group_name)


if __name__ == "__main__":
    app = cdk.App()
    account = os.getenv("CDK_DEFAULT_ACCOUNT")
    programs_bucket_name = f"stoffel-fargate-cross-region-programs-{account}-{COORD_REGION}"

    threshold_ctx = app.node.try_get_context("threshold")
    threshold = DEFAULT_THRESHOLD if threshold_ctx is None else int(threshold_ctx)
    if threshold < 1:
        raise ValueError(f"threshold must be >= 1; got {threshold}")

    num_nodes_ctx = app.node.try_get_context("num_nodes")
    n_parties = DEFAULT_NUM_NODES if num_nodes_ctx is None else int(num_nodes_ctx)
    min_parties = 2 * threshold + 1
    if not (min_parties <= n_parties <= N_PARTIES):
        raise ValueError(
            f"num_nodes must be between {min_parties} and {N_PARTIES} "
            f"(regions.conf lists {N_PARTIES} party regions) for threshold {threshold}; got {n_parties}"
        )

    StoffelCoordinatorStack(
        app, "StoffelCoordinatorStack",
        programs_bucket_name=programs_bucket_name,
        env=cdk.Environment(account=account, region=COORD_REGION),
    )

    for party_id, region in enumerate(PARTY_REGIONS[:n_parties]):
        StoffelPartyStack(
            app, f"StoffelParty{party_id}Stack",
            party_id=party_id,
            programs_bucket_name=programs_bucket_name,
            env=cdk.Environment(account=account, region=region),
        )

    StoffelClientStack(
        app, "StoffelClientStack",
        programs_bucket_name=programs_bucket_name,
        env=cdk.Environment(account=account, region=COORD_REGION),
    )

    app.synth()
