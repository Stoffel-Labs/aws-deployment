#!/usr/bin/env python3

import os
import aws_cdk as cdk
from aws_cdk import (
    CfnOutput,
    Stack,
    aws_ec2 as ec2,
    aws_ecr_assets as ecr_assets,
    aws_ecs as ecs,
    aws_iam as iam,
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

# Constants to change instance sizes later — instances are persistent
# (always-on) rather than billed per-run like the Fargate deployment.
# Graviton (arm64): matches the build platform below, so images build
# natively on an arm64 dev machine instead of cross-compiling under QEMU.
COORD_INSTANCE_TYPE = "c6g.2xlarge"
NODE_INSTANCE_TYPE = "c6g.2xlarge"


class StoffelCoordinatorStack(Stack):
    """
    Off-chain coordinator for a cross-region StoffelVM MPC cluster, running
    on a single long-lived EC2 instance instead of an ECS Fargate task.

    Unlike stoffel-fargate-cross-region-deployment, this deployment doesn't
    need an S3-published "address book" + AddressWaiter sidecar polling loop
    to work around not knowing peer addresses before launch: every node's
    Elastic IP is allocated by this CDK app at `cdk deploy` time, so every
    address is a plain CloudFormation output available immediately — well
    before any container ever runs. run-nodes reads every stack's PublicIp
    output up front and bakes the complete peer list directly into each
    node's `docker run` invocation (sent over SSM), so pings can fire
    immediately after each node finishes its work instead of waiting on a
    file that shows up later.

    The instance is provisioned once by `cdk deploy` and left running.
    run-nodes uses SSM Run Command (`AWS-RunShellScript`) to pull the image
    and (re)start the container for each experiment, the same way the
    Fargate deployment calls `ecs run-task` for each run — the difference is
    the compute underneath is long-lived, so there's no per-run boot time,
    but you pay for every deployed instance whether or not a run is active —
    which is why, unlike Fargate, num_nodes here directly controls how many
    always-on instances get created, not just how many are used per run.

    CDK context (pass via --context key=value):
      num_nodes  - number of party regions (from regions.conf) to deploy
                   persistent instances for (optional, default: 4)
      threshold  - MPC threshold t (optional, default: 1); num_nodes must
                   be >= 2t+1. Not baked into the instance — run-nodes still
                   passes --threshold per experiment (see run-nodes); this
                   context value only bounds num_nodes at deploy time.
                   Keep run-nodes' DEPLOYED_PARTIES/THRESHOLD in sync with
                   whatever num_nodes/threshold you deploy with.
    """

    def __init__(self, scope: Construct, construct_id: str, *, programs_bucket_name: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        vpc = ec2.Vpc(
            self, "Vpc",
            ip_addresses=ec2.IpAddresses.cidr("172.30.0.0/16"),
            max_azs=2,
            nat_gateways=0,
        )

        sg = ec2.SecurityGroup(self, "SG", vpc=vpc, allow_all_outbound=True)
        sg.add_ingress_rule(ec2.Peer.any_ipv4(), ec2.Port.tcp(31415))
        sg.add_ingress_rule(ec2.Peer.any_ipv4(), ec2.Port.icmp_ping())

        log_group = logs.LogGroup(self, "Logs", retention=logs.RetentionDays.ONE_WEEK)

        # Central program storage. Party instances in every region pull from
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
                # bpftrace scripts from aws-deployment/profiles/. Dockerfile.benchmark
                # installs bpftrace and copies every *.bt file to /app/ only when this
                # context is passed; run-nodes then runs /app/profile.bt against run-coord.
                "profiles": os.path.join(
                    os.path.dirname(os.path.abspath(__file__)), "..", "profiles"
                ),
            },
            # Keeps run-coord's symbol table (skips strip) and forces frame
            # pointers so bpftrace's ustack sampling — always on, see
            # run-nodes' bpftrace_snippet — resolves to real function names
            # and can actually walk more than one frame deep. Costs a
            # somewhat larger, marginally different-codegen binary; worth it
            # since this deployment's whole purpose is profiling.
            build_args={"PROFILE_BUILD": "true"},
        )

        instance = ec2.Instance(
            self, "Instance",
            instance_type=ec2.InstanceType(COORD_INSTANCE_TYPE),
            machine_image=ec2.MachineImage.latest_amazon_linux2023(
                cpu_type=ec2.AmazonLinuxCpuType.ARM_64,
            ),
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
            security_group=sg,
            associate_public_ip_address=True,
            # SSM Run Command is how run-nodes starts/restarts the container
            # on this instance for each experiment (see run-nodes) — no SSH
            # key needed.
            ssm_session_permissions=True,
        )
        image.repository.grant_pull(instance.role)
        log_group.grant_write(instance.role)
        bucket.grant_read(instance.role)

        instance.user_data.add_commands(
            "dnf install -y docker",
            "systemctl enable --now docker",
            "usermod -aG docker ec2-user",
        )

        # Elastic IP, allocated independently of instance launch — this is
        # what makes every node's address known right after `cdk deploy`
        # rather than only after a container starts. See the class docstring.
        eip = ec2.CfnEIP(self, "Eip", domain="vpc")
        ec2.CfnEIPAssociation(
            self, "EipAssoc",
            allocation_id=eip.attr_allocation_id,
            instance_id=instance.instance_id,
        )

        CfnOutput(self, "PublicIp", value=eip.attr_public_ip)
        CfnOutput(self, "InstanceId", value=instance.instance_id)
        CfnOutput(self, "ImageUri", value=image.image_uri)
        CfnOutput(self, "LogGroupName", value=log_group.log_group_name)
        CfnOutput(self, "ProgramsBucketName", value=bucket.bucket_name)


class StoffelPartyStack(Stack):
    """
    A single StoffelVM party node, deployed as a long-lived EC2 instance in
    its own AWS region. See StoffelCoordinatorStack's docstring for why this
    deployment doesn't need the S3 address-book/AddressWaiter mechanism used
    by stoffel-fargate-cross-region-deployment.

    Programs live in the central S3 bucket owned by StoffelCoordinatorStack.
    run-nodes downloads the selected program directly to the instance (via
    `aws s3 cp` in the SSM-delivered startup script) before starting the
    container, rather than using an init container as the Fargate deployment
    does — there's no task-local ephemeral volume to share between
    containers here, just the instance's own disk.

    Same pattern as the program file above, and mirroring the ids-downloader init container
    in stoffel-fargate-cross-region-deployment/app.py — this stack's
    user_data pulls the whole ids/ tree from the same S3 bucket down to the
    instance's local disk at boot; run-nodes then bind-mounts that local
    directory into the container as /app/ids (read-only) and re-syncs it
    before every run so a rotated cert doesn't require replacing the
    instance. The ids tree is identical across runs (unlike the program), so
    its S3 location is baked in here at synth time instead of being supplied
    via a run-nodes-time override. Must be uploaded once via
    `aws s3 sync ids s3://<ProgramsBucketName>/ids` before the instance's
    first boot (or re-run `run-nodes` afterward to pick up a later sync).
    """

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
            # StoffelCoordinatorStack above.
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
            # See the matching build_args note in StoffelCoordinatorStack —
            # keeps stoffel-run's symbols and frame pointers so bpftrace's
            # always-on ustack sampling resolves to real function names.
            build_args={"PROFILE_BUILD": "true"},
            extra_hash=str(party_id),
        )

        instance = ec2.Instance(
            self, "Instance",
            instance_type=ec2.InstanceType(NODE_INSTANCE_TYPE),
            machine_image=ec2.MachineImage.latest_amazon_linux2023(
                cpu_type=ec2.AmazonLinuxCpuType.ARM_64,
            ),
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
            security_group=sg,
            associate_public_ip_address=True,
            ssm_session_permissions=True,
        )
        image.repository.grant_pull(instance.role)
        log_group.grant_write(instance.role)
        bucket.grant_read(instance.role)

        instance.user_data.add_commands(
            "dnf install -y docker",
            "systemctl enable --now docker",
            "usermod -aG docker ec2-user",
            "mkdir -p /home/ec2-user/programs",
            # Identity certs/keys: not baked into the image anymore (see the
            # class docstring), so pull the whole ids/ tree down to local
            # disk here; run-nodes bind-mounts this directory into the
            # container as /app/ids and re-syncs it before every run.
            "mkdir -p /home/ec2-user/ids",
            f"aws s3 cp --recursive s3://{programs_bucket_name}/ids/ /home/ec2-user/ids/",
        )

        eip = ec2.CfnEIP(self, "Eip", domain="vpc")
        ec2.CfnEIPAssociation(
            self, "EipAssoc",
            allocation_id=eip.attr_allocation_id,
            instance_id=instance.instance_id,
        )

        CfnOutput(self, "PublicIp", value=eip.attr_public_ip)
        CfnOutput(self, "InstanceId", value=instance.instance_id)
        CfnOutput(self, "ImageUri", value=image.image_uri)
        CfnOutput(self, "LogGroupName", value=log_group.log_group_name)
        CfnOutput(self, "BindPort", value=str(bind_port))
        CfnOutput(self, "RpcPort", value=str(rpc_port))


class StoffelClientStack(Stack):
    """
    Optional Fargate launcher for MPC clients — an alternative to running
    `run-client` locally against the deployed EC2 party/coordinator nodes.
    Every `run-client`-style script in this repo execs a local
    `stoffel-run --client` binary; this stack lets `run-client-fargate`
    launch that same binary as a one-off ECS Fargate task instead, so each
    client can run from its own isolated compute (e.g. to avoid every
    client sharing one laptop's bandwidth/CPU when benchmarking many
    concurrent clients).

    This stack only ever runs a *client*, never a party or coordinator — it
    deploys no long-lived compute of its own (no EC2 instances, no NAT
    gateway), so unlike StoffelCoordinatorStack/StoffelPartyStack it costs
    nothing while idle: an ECS cluster and a task definition are just
    metadata, and Fargate is billed only for the duration of each
    `run-task` call. It reuses the same programs bucket's `ids/` prefix
    (see StoffelPartyStack's docstring) for client certs/keys, pulled by an
    init container into a task-scoped scratch volume — Fargate tasks can't
    mount S3 directly and the StoffelVM runtime image doesn't bundle the
    AWS CLI, same reasoning as stoffel-fargate-cross-region-deployment's
    IdsDownloader. A second init container (ProgramDownloader) pulls the
    specific program run-nodes started the cluster with from the same
    bucket into its own scratch volume, mounted read-only into Container at
    /app/programs — otherwise the client would fall back to whatever
    program is baked into the runtime image (STOFFEL_PROGRAM's image
    default), regardless of what the cluster is actually running.

    Deployed once, in COORD_REGION, regardless of how many regions host
    party nodes — a client only ever makes outbound connections to the
    already-public party/coordinator endpoints, so its own region doesn't
    affect reachability (only latency, if that ever matters for a
    benchmark).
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

        # Outbound only — a client never accepts inbound connections, it
        # only dials the coordinator and party RPC ports (already open to
        # 0.0.0.0/0 on their end, see StoffelCoordinatorStack/
        # StoffelPartyStack), so no ingress rule is needed here.
        sg = ec2.SecurityGroup(self, "SG", vpc=vpc, allow_all_outbound=True)

        log_group = logs.LogGroup(self, "Logs", retention=logs.RetentionDays.ONE_WEEK)

        bucket = s3.Bucket.from_bucket_name(self, "ProgramsBucket", programs_bucket_name)

        # Same image recipe as StoffelPartyStack (Dockerfile.benchmark, with
        # the coordinator source supplied as a named build context) — the
        # same stoffel-run binary handles the client role via STOFFEL_ROLE,
        # see docker/entrypoint.sh in StoffelVM.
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

        # Downloads the specific program run-nodes actually started the
        # cluster with, so this client dials in with the same .stflb (and
        # its client-I/O manifest) instead of falling back to whatever
        # program happens to be baked into the runtime image. The default
        # command below is never actually used — run-client-fargate always
        # overrides it (via containerOverrides) with the real program name,
        # the same way it overrides STOFFEL_PROGRAM on Container.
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

        # Baseline env for the client role; run-client-fargate supplies the
        # per-run values (servers, execution id, cert/key, inputs, ...) as
        # container overrides at `ecs run-task` time, the same way
        # run-nodes overrides STOFFEL_PROGRAM etc. for party tasks in
        # stoffel-fargate-deployment.
        container = task.add_container(
            "Container",
            image=image,
            environment={
                "STOFFEL_ROLE": "client",
                "RUST_BACKTRACE": "1",
                # entrypoint.sh's client path otherwise sleeps 30s to let a
                # freshly-launched cluster finish preprocessing before
                # dialing it — irrelevant here since run-client-fargate is
                # only ever pointed at an already-running cluster.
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
    programs_bucket_name = f"stoffel-ec2-cross-region-programs-{account}-{COORD_REGION}"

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

    # Optional: lets run-client-fargate launch clients as one-off Fargate
    # tasks instead of running run-client locally. Deployed by default
    # alongside the coordinator/party stacks (matched by `cdk deploy
    # "Stoffel*"`) since it costs nothing while idle — see the class
    # docstring.
    StoffelClientStack(
        app, "StoffelClientStack",
        programs_bucket_name=programs_bucket_name,
        env=cdk.Environment(account=account, region=COORD_REGION),
    )

    app.synth()
