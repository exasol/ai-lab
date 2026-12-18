#!/usr/bin/env python3
"""
Experiment for https://github.com/exasol/ai-lab/issues/557

Prepares everything needed to evaluate plugin-free SSM port forwarding for
AI-Lab and runs a smoke test with aws-ssm-bridge:

  preflight  check local tools, Python packages, free ports and AWS credentials
  prepare    create IAM role + instance profile, key pair, a security group
             WITHOUT inbound rules, launch an Ubuntu 24.04 instance and wait
             until it is an online SSM managed node
  forward    open 127.0.0.1:10022 -> 22 and 127.0.0.1:49494 -> 49494
             (runs until Ctrl-C / SIGTERM)
  smoke      run "forward" in a child process and verify: loopback binding,
             host key against the EC2 console fingerprints, concurrent SSH,
             HTTP on 49494, cleanup after SIGINT and SIGTERM, cleanup after a
             local port conflict
  status     show the prepared resources and the SSM ping status
  cleanup    delete every AWS resource created by "prepare"
  all        preflight + prepare + smoke

Neither the AWS CLI nor the Session Manager plugin is used or required.
Credentials, tokens and the private key are never printed. The private key
and the state live in ~/.ai-lab-ssm-poc (mode 0700), never in the repository.

Usage (in a separate Python 3.12 venv):
  pip install boto3 aws-ssm-bridge==0.6.0
  python prepare_ssm_poc.py all --profile <profile> --region eu-central-1
  python prepare_ssm_poc.py cleanup --profile <profile> --region eu-central-1
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

STATE_DIR = Path.home() / ".ai-lab-ssm-poc"
NAME_PREFIX = "ai-lab-ssm-poc"
FORWARDS = [(10022, 22), (49494, 49494)]  # (local port, instance port)
SSH_USER = "ubuntu"
AMI_PARAMETER = "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
SSM_POLICY_ARN = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
INSTANCE_NOT_FOUND = "InvalidInstanceID.NotFound"
PROJECT_TAG = {"Key": "exasol:project", "Value": "DataScienceSandbox"}
POC_TAG = {"Key": "exasol:experiment", "Value": "ai-lab-557-ssm-forwarding"}


def resource_tags(owner: str) -> list[dict[str, str]]:
    """Tags put on every AWS resource this experiment creates (same keys as the AI-Lab EC2 template)."""
    return [PROJECT_TAG, POC_TAG, {"Key": "exasol:owner", "Value": owner},
            {"Key": "Name", "Value": f"{NAME_PREFIX}-{owner}"}]

# Stand-in for Jupyter: an HTTP server bound to the instance's loopback only,
# so it is reachable exclusively through the SSM tunnel.
USER_DATA = """#!/bin/bash
mkdir -p /srv/poc && echo "ai-lab ssm poc ok" > /srv/poc/index.html
cat > /etc/systemd/system/poc-http.service <<'EOF'
[Unit]
Description=AI-Lab SSM PoC HTTP stand-in for Jupyter
After=network.target
[Service]
ExecStart=/usr/bin/python3 -m http.server 49494 --bind 127.0.0.1 --directory /srv/poc
Restart=always
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now poc-http.service
"""

RESULTS: list[tuple[str, bool, str]] = []

# Tools AI-Lab must not depend on. "smoke" puts fake versions of them first on
# the PATH of the forwarding process; any invocation is recorded and fails the test.
GUARDED_TOOLS = ("aws", "session-manager-plugin")
GUARD_DIR = STATE_DIR / "guard-bin"
GUARD_LOG = STATE_DIR / "guard-invocations.log"


def install_tool_guard() -> None:
    GUARD_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    GUARD_LOG.unlink(missing_ok=True)
    for tool in GUARDED_TOOLS:
        path = GUARD_DIR / tool
        path.write_text(f'#!/bin/sh\necho "{tool} $(date +%s)" >> "{GUARD_LOG}"\n'
                        f'echo "{tool} must not be used" >&2\nexit 99\n')
        os.chmod(path, 0o700)


def guarded_tool_invocations() -> list[str]:
    return GUARD_LOG.read_text().splitlines() if GUARD_LOG.exists() else []


# --------------------------------------------------------------------------- output helpers

def info(msg: str) -> None:
    print(f"[ .. ] {msg}", flush=True)


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{' - ' + detail if detail else ''}", flush=True)
    return ok


def summary() -> int:
    failed = [r for r in RESULTS if not r[1]]
    print("\n==== summary ====")
    for name, ok, detail in RESULTS:
        print(f"  {'PASS' if ok else 'FAIL'}  {name}{' - ' + detail if detail else ''}")
    print(f"{len(RESULTS) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


def wait_for(what: str, probe: Callable[[], Any], timeout: float, interval: float = 5.0) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        result = probe()
        if result:
            return result
        if time.monotonic() > deadline:
            raise TimeoutError(f"timed out after {timeout:.0f}s waiting for {what}")
        time.sleep(interval)


# --------------------------------------------------------------------------- state

def state_file(region: str) -> Path:
    return STATE_DIR / f"state-{region}.json"


def load_state(region: str) -> dict[str, Any]:
    path = state_file(region)
    return json.loads(path.read_text()) if path.exists() else {}


def save_state(region: str, state: dict[str, Any]) -> None:
    STATE_DIR.mkdir(mode=0o700, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    path = state_file(region)
    path.write_text(json.dumps(state, indent=2))
    os.chmod(path, 0o600)


# --------------------------------------------------------------------------- AWS helpers

def aws_session(args: argparse.Namespace):
    import boto3
    return boto3.Session(profile_name=args.profile, region_name=args.region)


def caller_identity(sess) -> dict[str, str]:
    ident = sess.client("sts").get_caller_identity()
    return {"account": ident["Account"], "arn": ident["Arn"]}


def aws_error(e: Exception) -> str:
    """Error code and message only - AWS error messages contain no credentials."""
    err = getattr(e, "response", {}).get("Error", {}) if hasattr(e, "response") else {}
    if err:
        return f"{err.get('Code', type(e).__name__)}: {err.get('Message', '')}"
    return f"{type(e).__name__}: {e}"


def owner_from_arn(arn: str) -> str:
    return arn.rsplit("/", 1)[-1][:64]


def ssm_ping_status(sess, instance_id: str) -> str | None:
    resp = sess.client("ssm").describe_instance_information(
        Filters=[{"Key": "InstanceIds", "Values": [instance_id]}])
    nodes = resp.get("InstanceInformationList", [])
    return nodes[0]["PingStatus"] if nodes else None


def active_sessions(sess, instance_id: str) -> list[str]:
    resp = sess.client("ssm").describe_sessions(
        State="Active", Filters=[{"key": "Target", "value": instance_id}])
    return [s["SessionId"] for s in resp.get("Sessions", [])]


def wait_for_instance_termination(ec2, instance_id: str) -> None:
    from botocore.exceptions import WaiterError

    info(f"waiting for instance {instance_id} to terminate")
    try:
        ec2.get_waiter("instance_terminated").wait(InstanceIds=[instance_id])
    except WaiterError as e:
        if e.last_response.get("Error", {}).get("Code") != INSTANCE_NOT_FOUND:
            raise
        info(f"instance {instance_id} is already absent")


def host_key_alias(state: dict[str, Any]) -> str:
    # Per-instance identity instead of a shared "127.0.0.1" entry (see #560).
    return f"ai-lab-{state['account']}-{state['region']}-{state['instance_id']}"


# --------------------------------------------------------------------------- local helpers

def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def listeners_on(port: int) -> list[str] | None:
    """Local addresses listening on the port, via 'ss'; None if ss is unavailable."""
    if not shutil.which("ss"):
        return None
    out = subprocess.run(["ss", "-ltnH"], capture_output=True, text=True).stdout
    addrs = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[3].rsplit(":", 1)[-1] == str(port):
            addrs.append(parts[3])
    return addrs


def ssh_fingerprint(key_b64: str) -> str:
    digest = hashlib.sha256(base64.b64decode(key_b64)).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def console_fingerprints(sess, instance_id: str) -> set[str]:
    # Buffered boot output is available on both Nitro and non-Nitro instances.
    out = sess.client("ec2").get_console_output(InstanceId=instance_id).get("Output") or ""
    m = re.search(r"-----BEGIN SSH HOST KEY FINGERPRINTS-----(.*?)-----END SSH HOST KEY FINGERPRINTS-----",
                  out, re.S)
    return set(re.findall(r"SHA256:[A-Za-z0-9+/]+", m.group(1))) if m else set()


# --------------------------------------------------------------------------- preflight

def cmd_preflight(args: argparse.Namespace) -> bool:
    ok = True
    ok &= check("python >= 3.12", sys.version_info >= (3, 12), sys.version.split()[0])
    for tool in GUARDED_TOOLS:
        path = shutil.which(tool)
        info(f"'{tool}' is installed at {path} - fine: 'smoke' shadows it and proves it is never invoked"
             if path else f"'{tool}' not installed")
    for tool in ("ssh", "ssh-keyscan"):
        ok &= check(f"'{tool}' available", shutil.which(tool) is not None)
    for mod in ("boto3", "aws_ssm_bridge"):
        try:
            m = __import__(mod)
            check(f"python package {mod}", True, getattr(m, "__version__", "?"))
        except ImportError as e:
            ok &= check(f"python package {mod}", False, f"pip install {mod.replace('_', '-')} ({e})")
    try:
        import pyssm_client  # noqa: F401
        info("pyssm-client is installed (only needed for the manual comparison)")
    except ImportError:
        info("pyssm-client not installed (optional, for the manual comparison)")
    try:
        libc = os.confstr("CS_GNU_LIBC_VERSION") or ""
    except (AttributeError, ValueError, OSError):
        libc = ""
    info(f"platform: {sys.platform} {os.uname().machine if hasattr(os, 'uname') else ''} {libc} "
         "(aws-ssm-bridge wheels: manylinux_2_39 x86_64, macOS arm64, Windows x86_64)")
    state = load_state(args.region)
    for local, _ in FORWARDS:
        ok &= check(f"local port {local} free", port_free(local))
    try:
        ident = caller_identity(aws_session(args))
        check("AWS credentials (sts:GetCallerIdentity)", True, f"account {ident['account']}, {ident['arn']}")
    except Exception as e:  # noqa: BLE001
        ok &= check("AWS credentials (sts:GetCallerIdentity)", False, aws_error(e))
    if state:
        info(f"existing state found: {state_file(args.region)}")
    return bool(ok)


# --------------------------------------------------------------------------- prepare

def ensure_role(sess, state: dict[str, Any], owner: str) -> None:
    iam = sess.client("iam")
    default_name = f"{NAME_PREFIX}-{state['region']}-{owner}"
    if len(default_name) > 64:
        suffix = hashlib.sha256(default_name.encode()).hexdigest()[:12]
        default_name = f"{default_name[:64 - len(suffix) - 1]}-{suffix}"
    name = state.setdefault("role_name", default_name)
    # Cleanup uses this name for both IAM resources, including after partial setup.
    save_state(state["region"], state)
    trust = {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow", "Principal": {"Service": "ec2.amazonaws.com"}, "Action": "sts:AssumeRole"}]}
    try:
        iam.create_role(RoleName=name, AssumeRolePolicyDocument=json.dumps(trust),
                        Description="AI-Lab #557 SSM forwarding experiment", Tags=resource_tags(owner))
        info(f"created IAM role {name} (tagged)")
    except iam.exceptions.EntityAlreadyExistsException:
        iam.tag_role(RoleName=name, Tags=resource_tags(owner))
        info(f"IAM role {name} exists (tags ensured)")
    iam.attach_role_policy(RoleName=name, PolicyArn=SSM_POLICY_ARN)
    try:
        iam.create_instance_profile(InstanceProfileName=name, Tags=resource_tags(owner))
        info(f"created instance profile {name} (tagged)")
    except iam.exceptions.EntityAlreadyExistsException:
        iam.tag_instance_profile(InstanceProfileName=name, Tags=resource_tags(owner))
    roles = iam.get_instance_profile(InstanceProfileName=name)["InstanceProfile"]["Roles"]
    if not any(r["RoleName"] == name for r in roles):
        iam.add_role_to_instance_profile(InstanceProfileName=name, RoleName=name)
    state["instance_profile"] = name


def verify_tags(sess, state: dict[str, Any]) -> bool:
    """Read the tags back from AWS and check every created resource carries the experiment tag."""
    ec2, iam = sess.client("ec2"), sess.client("iam")
    want = (POC_TAG["Key"], POC_TAG["Value"])
    found: dict[str, list[dict[str, str]]] = {
        "IAM role": iam.list_role_tags(RoleName=state["role_name"])["Tags"],
        "instance profile": iam.list_instance_profile_tags(InstanceProfileName=state["instance_profile"])["Tags"],
        "key pair": ec2.describe_key_pairs(KeyNames=[state["key_name"]])["KeyPairs"][0].get("Tags", []),
    }
    inst = ec2.describe_instances(InstanceIds=[state["instance_id"]])["Reservations"][0]["Instances"][0]
    ec2_ids = [state["security_group_id"], state["instance_id"]]
    ec2_ids += [m["Ebs"]["VolumeId"] for m in inst.get("BlockDeviceMappings", []) if "Ebs" in m]
    ec2_ids += [n["NetworkInterfaceId"] for n in inst.get("NetworkInterfaces", [])]
    for rid in ec2_ids:
        found[rid] = ec2.describe_tags(Filters=[{"Name": "resource-id", "Values": [rid]}])["Tags"]
    missing = [name for name, tags in found.items() if want not in {(t["Key"], t["Value"]) for t in tags}]
    if missing:
        info(f"resources without the experiment tag: {', '.join(missing)}")
    return not missing


def cmd_prepare(args: argparse.Namespace) -> bool:
    sess = aws_session(args)
    ec2 = sess.client("ec2")
    ident = caller_identity(sess)
    owner = owner_from_arn(ident["arn"])
    state = load_state(args.region)
    state.update({"region": args.region, "profile": args.profile, "account": ident["account"]})

    instance_state = instance_vpc_id = None
    if saved_id := state.get("instance_id"):
        try:
            reservations = ec2.describe_instances(InstanceIds=[saved_id])["Reservations"]
        except ec2.exceptions.ClientError as e:
            if e.response["Error"]["Code"] != INSTANCE_NOT_FOUND:
                raise
            reservations = []
        instance = reservations[0]["Instances"][0] if reservations else None
        instance_state = instance["State"]["Name"] if instance else "gone"
        if instance_state == "shutting-down":
            wait_for_instance_termination(ec2, saved_id)
            instance_state = "terminated"
        if instance and instance_state in ("pending", "running", "stopping", "stopped"):
            if args.subnet_id and instance["SubnetId"] != args.subnet_id:
                raise SystemExit(f"instance {saved_id} is in subnet {instance['SubnetId']}, "
                                 f"but {args.subnet_id} was requested; run 'cleanup' before changing subnets")
            instance_vpc_id = instance["VpcId"]
            info(f"reusing instance {saved_id} ({instance_state})")
        elif instance_state in ("gone", "terminated"):
            info(f"previous instance is {instance_state}; launching a new one")
            state.pop("instance_id")
            state.pop("host_key_fingerprints", None)
        else:
            raise SystemExit(f"cannot prepare saved instance {saved_id} in state {instance_state}")

    if args.subnet_id:
        vpc_id = ec2.describe_subnets(SubnetIds=[args.subnet_id])["Subnets"][0]["VpcId"]
    elif instance_vpc_id:
        vpc_id = instance_vpc_id
    else:
        vpcs = ec2.describe_vpcs(Filters=[{"Name": "isDefault", "Values": ["true"]}])["Vpcs"]
        if not vpcs:
            raise SystemExit("no default VPC in this region; pass --subnet-id of a subnet with outbound "
                             "internet access (public IP or NAT) or SSM VPC endpoints")
        vpc_id = vpcs[0]["VpcId"]

    security_group = None
    if group_id := state.get("security_group_id"):
        security_group = ec2.describe_security_groups(GroupIds=[group_id])["SecurityGroups"][0]
        if security_group["VpcId"] != vpc_id:
            raise SystemExit(f"saved security group {group_id} is in VPC {security_group['VpcId']}, "
                             f"but the target VPC is {vpc_id}; run 'cleanup' before changing VPCs")

    ensure_role(sess, state, owner)
    save_state(args.region, state)

    if not state.get("key_name"):
        key_name = f"{NAME_PREFIX}-{owner}-{int(time.time())}"
        key = ec2.create_key_pair(KeyName=key_name, KeyType="ed25519", TagSpecifications=[
            {"ResourceType": "key-pair", "Tags": resource_tags(owner)}])
        STATE_DIR.mkdir(mode=0o700, exist_ok=True)
        key_path = STATE_DIR / f"{key_name}.pem"
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(key["KeyMaterial"])
        state.update({"key_name": key_name, "key_file": str(key_path)})
        save_state(args.region, state)
        info(f"created key pair {key_name} (tagged, private key mode 0600 in {STATE_DIR})")

    if security_group is None:
        sg = ec2.create_security_group(
            GroupName=f"{NAME_PREFIX}-{owner}-{int(time.time())}", VpcId=vpc_id,
            Description="AI-Lab #557 SSM PoC - no inbound rules",
            TagSpecifications=[{"ResourceType": "security-group", "Tags": resource_tags(owner)}])
        state["security_group_id"] = sg["GroupId"]
        save_state(args.region, state)
        info(f"created security group {sg['GroupId']} (tagged, no inbound rules, default outbound)")
        security_group = ec2.describe_security_groups(GroupIds=[sg["GroupId"]])["SecurityGroups"][0]
    check("security group has zero inbound rules", not security_group["IpPermissions"])

    if not state.get("instance_id"):
        ami = sess.client("ssm").get_parameter(Name=AMI_PARAMETER)["Parameter"]["Value"]
        launch: dict[str, Any] = dict(
            ImageId=ami, InstanceType=args.instance_type, MinCount=1, MaxCount=1,
            KeyName=state["key_name"], UserData=USER_DATA,
            IamInstanceProfile={"Name": state["instance_profile"]},
            MetadataOptions={"HttpTokens": "required", "HttpEndpoint": "enabled"},
            # Tag the instance and everything run_instances creates with it (root volume, network interface).
            TagSpecifications=[{"ResourceType": rt, "Tags": resource_tags(owner)}
                               for rt in ("instance", "volume", "network-interface")])
        if args.subnet_id:
            launch["NetworkInterfaces"] = [{"DeviceIndex": 0, "SubnetId": args.subnet_id,
                                            "Groups": [state["security_group_id"]],
                                            "AssociatePublicIpAddress": True}]
        else:
            launch["SecurityGroupIds"] = [state["security_group_id"]]

        def try_launch():
            try:
                return ec2.run_instances(**launch)["Instances"][0]["InstanceId"]
            except ec2.exceptions.ClientError as e:
                if "instance profile" in str(e).lower():  # IAM propagation delay
                    info("instance profile not yet visible to EC2, retrying")
                    return None
                raise
        state["instance_id"] = wait_for("instance profile propagation", try_launch, 120, 10)
        state["ami_id"] = ami
        save_state(args.region, state)
        info(f"launched {state['instance_id']} ({args.instance_type}, {ami}); instance, volume and ENI tagged")
    elif instance_state in ("stopping", "stopped"):
        if instance_state == "stopping":
            ec2.get_waiter("instance_stopped").wait(InstanceIds=[saved_id])
        info(f"starting saved instance {saved_id}")
        ec2.start_instances(InstanceIds=[saved_id])

    iid = state["instance_id"]
    ec2.get_waiter("instance_running").wait(InstanceIds=[iid])
    check("instance running", True, iid)
    check("all created resources tagged", verify_tags(sess, state),
          "exasol:project, exasol:experiment, exasol:owner, Name")
    try:
        wait_for("SSM managed node to be Online", lambda: ssm_ping_status(sess, iid) == "Online", 600, 10)
        check("SSM managed node online", True)
    except TimeoutError as e:
        check("SSM managed node online", False,
              f"{e}; check the instance profile, SSM Agent and outbound access to ssm/ssmmessages/ec2messages")
        return False
    try:
        fps = wait_for("SSH host key fingerprints in the console output",
                       lambda: console_fingerprints(sess, iid), 600, 20)
        state["host_key_fingerprints"] = sorted(fps)
        save_state(args.region, state)
        check("host key fingerprints from EC2 console output", True, f"{len(fps)} keys")
    except TimeoutError as e:
        check("host key fingerprints from EC2 console output", False, str(e))
    info(f"state: {state_file(args.region)}")
    return True


# --------------------------------------------------------------------------- forward

async def run_forwards(instance_id: str, region: str) -> int:
    import aws_ssm_bridge as ssm

    forwarders: list[Any] = []
    sessions: list[Any] = []
    forwards: list[asyncio.Future[Any]] = []

    async def forward() -> int:
        mgr = await ssm.SessionManager.new(region=region)
        for local, remote in FORWARDS:
            try:
                fwd = await ssm.PortForwarder.bind(f"127.0.0.1:{local}")
            except Exception as e:  # noqa: BLE001
                print(f"ERROR cannot listen on 127.0.0.1:{local}: {type(e).__name__}: {e}", flush=True)
                return 2
            forwarders.append(fwd)
            sess = await mgr.start_port_forward(instance_id, remote, reason="ai-lab #557 ssm poc")
            sessions.append(sess)
            await asyncio.wait_for(sess.wait_ready(), 60)
            print(f"FORWARD {fwd.address} -> {instance_id}:{remote} session={sess.id} "
                  f"encrypted={sess.is_encrypted} agent={sess.agent_version}", flush=True)
            # The Python binding returns a Future even though its stub uses async def.
            forwards.append(asyncio.ensure_future(fwd.forward(sess)))
        print("READY", flush=True)
        await asyncio.wait(forwards, return_when=asyncio.FIRST_COMPLETED)
        print("ERROR a forward ended unexpectedly", flush=True)
        return 3

    forwarding = asyncio.create_task(forward())
    stop_requested = False

    def request_stop() -> None:
        nonlocal stop_requested
        stop_requested = True
        forwarding.cancel()

    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM)
    for sig in signals:
        loop.add_signal_handler(sig, request_stop)

    rc = 0
    try:
        rc = await forwarding
    except asyncio.CancelledError:
        if not stop_requested:
            raise
    except Exception as e:  # noqa: BLE001
        print(f"ERROR forwarding failed: {type(e).__name__}: {e}", flush=True)
        rc = 1
    finally:
        for future in forwards:
            future.cancel()
        for f in forwarders:
            f.stop()
        for s in sessions:
            try:
                await asyncio.wait_for(s.terminate(), 20)
            except Exception as e:  # noqa: BLE001
                print(f"ERROR could not terminate session {s.id}: {type(e).__name__}", flush=True)
                rc = rc or 4
        await asyncio.gather(*forwards, return_exceptions=True)
        for sig in signals:
            loop.remove_signal_handler(sig)
        print("CLOSED", flush=True)
    return rc


def configure_forward_profile(args: argparse.Namespace) -> None:
    from botocore.session import Session

    credentials = None
    if os.environ.get("AWS_ACCESS_KEY_ID"):
        profiles = Session(profile=args.profile).full_config["profiles"]
        profile_name = args.profile
        seen: set[str] = set()
        while profile_name and profile_name not in seen:
            seen.add(profile_name)
            profile = profiles.get(profile_name, {})
            if profile.get("role_arn") and profile.get("credential_source") == "Environment":
                # Resolve the selected role before removing its source credentials.
                credentials = aws_session(args).get_credentials().get_frozen_credentials()
                break
            profile_name = profile.get("source_profile")

    # The Rust SDK checks these before AWS_PROFILE, unlike boto3 with an explicit profile.
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
        os.environ.pop(name, None)
    os.environ["AWS_PROFILE"] = args.profile
    if credentials is not None:
        os.environ["AWS_ACCESS_KEY_ID"] = credentials.access_key
        os.environ["AWS_SECRET_ACCESS_KEY"] = credentials.secret_key
        if credentials.token:
            os.environ["AWS_SESSION_TOKEN"] = credentials.token


def cmd_forward(args: argparse.Namespace) -> int:
    state = load_state(args.region)
    if not state.get("instance_id"):
        raise SystemExit("run 'prepare' first")
    if args.profile:
        configure_forward_profile(args)
    os.environ.setdefault("AWS_REGION", args.region)
    return asyncio.run(run_forwards(state["instance_id"], args.region))


# --------------------------------------------------------------------------- smoke test

class Child:
    """Runs 'forward' in a subprocess and collects its output lines."""

    def __init__(self, args: argparse.Namespace):
        cmd = [sys.executable, "-u", __file__, "forward", "--region", args.region]
        if args.profile:
            cmd += ["--profile", args.profile]
        env = dict(os.environ, PATH=f"{GUARD_DIR}{os.pathsep}{os.environ.get('PATH', '')}")
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
        self.lines: queue.Queue[str] = queue.Queue()
        self.forward_kms_status: list[str] = []
        threading.Thread(target=self._pump, daemon=True).start()

    def __enter__(self) -> Child:
        return self

    def __exit__(self, *_: object) -> None:
        self.stop(signal.SIGINT)

    def _pump(self) -> None:
        assert self.proc.stdout
        for line in self.proc.stdout:
            print(f"      | {line.rstrip()}", flush=True)
            line = line.strip()
            if line.startswith("FORWARD "):
                self.forward_kms_status.append(line.partition(" encrypted=")[2].partition(" ")[0])
            self.lines.put(line)
        self.lines.put("<EOF>")

    def wait_line(self, prefixes: tuple[str, ...], timeout: float) -> str | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                line = self.lines.get(timeout=1)
            except queue.Empty:
                continue
            if line == "<EOF>" or line.startswith(prefixes):
                return line
        return None

    def stop(self, sig: int, timeout: float = 60) -> int | None:
        if self.proc.poll() is None:
            self.proc.send_signal(sig)
        try:
            return self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
            return None


def verify_released(sess, iid: str, label: str) -> None:
    check(f"{label}: local ports released", all(port_free(p) for p, _ in FORWARDS))
    try:
        wait_for("no active SSM sessions", lambda: not active_sessions(sess, iid), 90, 5)
        check(f"{label}: no active SSM sessions", True)
    except TimeoutError:
        check(f"{label}: no active SSM sessions", False, ", ".join(active_sessions(sess, iid)))


def ssh_cmd(state: dict[str, Any], known_hosts: Path, remote: str) -> list[str]:
    return ["ssh", "-i", state["key_file"], "-p", str(FORWARDS[0][0]),
            "-o", f"HostKeyAlias={host_key_alias(state)}", "-o", f"UserKnownHostsFile={known_hosts}",
            "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20",
            "-o", "IdentitiesOnly=yes", f"{SSH_USER}@127.0.0.1", remote]


def enroll_host_key(state: dict[str, Any], known_hosts: Path) -> bool:
    """Trusted first use: accept only keys matching the fingerprints EC2 reported."""
    expected = set(state.get("host_key_fingerprints", []))
    if not expected:
        return check("host key verified against EC2 console fingerprints", False, "no fingerprints recorded")
    scan = subprocess.run(["ssh-keyscan", "-p", str(FORWARDS[0][0]), "-T", "20", "127.0.0.1"],
                          capture_output=True, text=True)
    entries = [line.split() for line in scan.stdout.splitlines() if line and not line.startswith("#")]
    trusted = [(t, k) for _, t, k, *_ in entries if ssh_fingerprint(k) in expected]
    if not check("host key verified against EC2 console fingerprints", bool(trusted),
                 f"{len(trusted)}/{len(entries)} scanned keys match"):
        return False
    known_hosts.write_text("".join(f"{host_key_alias(state)} {t} {k}\n" for t, k in trusted))
    os.chmod(known_hosts, 0o600)
    return True


def cmd_smoke(args: argparse.Namespace) -> bool:
    sess = aws_session(args)
    state = load_state(args.region)
    iid = state.get("instance_id")
    if not iid:
        raise SystemExit("run 'prepare' first")
    check("SSM managed node online", ssm_ping_status(sess, iid) == "Online")
    install_tool_guard()

    # 1. forwards up, functional checks, then SIGINT
    info("starting forwards (child process)")
    with Child(args) as child:
        if child.wait_line(("READY", "ERROR"), 120) != "READY":
            check("both forwards ready", False)
            return False
        check("both forwards ready", True)
        check("both Port sessions report no additional KMS encryption",
              child.forward_kms_status == ["False"] * len(FORWARDS),
              f"reported values: {child.forward_kms_status}")

        for local, _ in FORWARDS:
            addrs = listeners_on(local)
            if addrs is None:
                info("'ss' not available - loopback check skipped")
            else:
                check(f"port {local} bound to loopback only",
                      bool(addrs) and all(a.startswith(("127.0.0.1:", "[::1]:")) for a in addrs), ", ".join(addrs))

        known_hosts = STATE_DIR / "known_hosts"
        if enroll_host_key(state, known_hosts):
            r = subprocess.run(ssh_cmd(state, known_hosts, "hostname"), capture_output=True, text=True)
            check("ssh via 127.0.0.1:10022 with per-instance HostKeyAlias", r.returncode == 0,
                  r.stdout.strip() or r.stderr.strip()[-200:])
            with ThreadPoolExecutor(5) as pool:
                codes = list(pool.map(lambda _: subprocess.run(ssh_cmd(state, known_hosts, "true"),
                                                               capture_output=True).returncode, range(5)))
            check("5 concurrent ssh connections", codes == [0] * 5, str(codes))
            bad = known_hosts.with_name("known_hosts.wrong")
            bad.write_text(f"{host_key_alias(state)} ssh-ed25519 "
                           "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl\n")
            os.chmod(bad, 0o600)
            r = subprocess.run(ssh_cmd(state, bad, "true"), capture_output=True, text=True)
            rejected = r.returncode != 0 and "Host key verification failed." in r.stderr.splitlines()
            check("unexpected host key is rejected", rejected,
                  "" if rejected else f"exit code {r.returncode}: {r.stderr.strip()[-200:]}")
            bad.unlink()

        import urllib.request

        def http_get(_: int) -> bool:
            with urllib.request.urlopen(f"http://127.0.0.1:{FORWARDS[1][0]}/", timeout=20) as resp:
                return b"ai-lab ssm poc ok" in resp.read()
        try:
            with ThreadPoolExecutor(5) as pool:
                oks = list(pool.map(http_get, range(10)))
            check("10 HTTP requests via 127.0.0.1:49494 (5 concurrent)", all(oks))
        except Exception as e:  # noqa: BLE001
            check("10 HTTP requests via 127.0.0.1:49494 (5 concurrent)", False, f"{type(e).__name__}: {e}")

        rc = child.stop(signal.SIGINT)
    check("SIGINT: forward process exits cleanly", rc == 0, f"exit code {rc}")
    verify_released(sess, iid, "after SIGINT")

    # 2. SIGTERM
    with Child(args) as child:
        if child.wait_line(("READY", "ERROR"), 120) == "READY":
            rc = child.stop(signal.SIGTERM)
            check("SIGTERM: forward process exits cleanly", rc == 0, f"exit code {rc}")
            verify_released(sess, iid, "after SIGTERM")
        else:
            check("SIGTERM scenario started", False)

    # 3. local port conflict on the second forward -> partial startup failure
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", FORWARDS[1][0]))
        blocker.listen()
        with Child(args) as child:
            line = child.wait_line(("READY", "ERROR"), 120)
            check("port conflict reported clearly", bool(line and line.startswith("ERROR cannot listen")), line or "")
            rc = child.stop(signal.SIGINT)
            check("port conflict: non-zero exit", rc not in (0, None), f"exit code {rc}")
    verify_released(sess, iid, "after port conflict")
    calls = guarded_tool_invocations()
    check("AWS CLI / Session Manager plugin never invoked", not calls, "; ".join(calls))
    info("manual follow-ups: forwarding with the required KMS account settings, credential expiry, kill -9, "
         "pyssm-client comparison")
    return True


# --------------------------------------------------------------------------- status / cleanup

def cmd_status(args: argparse.Namespace) -> bool:
    state = load_state(args.region)
    if not state:
        info("no state - nothing prepared")
        return True
    print(json.dumps({k: v for k, v in state.items()}, indent=2))
    if state.get("instance_id"):
        sess = aws_session(args)
        info(f"SSM ping status: {ssm_ping_status(sess, state['instance_id'])}")
        info(f"active sessions: {active_sessions(sess, state['instance_id'])}")
        info("manual ssh while 'forward' runs:\n  " + " ".join(
            ssh_cmd(state, STATE_DIR / "known_hosts", "")).strip())
    return True


def cmd_cleanup(args: argparse.Namespace) -> bool:
    from botocore.exceptions import ClientError

    state = load_state(args.region)
    if not state:
        info("no state - nothing to clean up")
        return True
    sess = aws_session(args)
    ec2, iam, ssm = sess.client("ec2"), sess.client("iam"), sess.client("ssm")

    failed = False

    def attempt(what: str, fn: Callable[[], Any], *, absent_code: str | None = None) -> None:
        nonlocal failed
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            if isinstance(e, ClientError) and e.response["Error"]["Code"] == absent_code:
                info(f"{what} is already absent")
                return
            failed = True
            check(f"delete {what}", False, aws_error(e))
        else:
            info(f"deleted {what}")

    iid = state.get("instance_id")
    if iid:
        for sid in active_sessions(sess, iid):
            attempt(f"session {sid}", lambda sid=sid: ssm.terminate_session(SessionId=sid))
        try:
            ec2.terminate_instances(InstanceIds=[iid])
        except ec2.exceptions.ClientError as e:
            if e.response["Error"]["Code"] != INSTANCE_NOT_FOUND:
                raise
        wait_for_instance_termination(ec2, iid)
    if state.get("security_group_id"):
        sg = state["security_group_id"]
        attempt(f"security group {sg}", lambda: wait_for(
            "security group deletion", lambda: _delete_sg(ec2, sg), 180, 10),
            absent_code="InvalidGroup.NotFound")
    if state.get("key_name"):
        key_name = state["key_name"]
        attempt(f"key pair {key_name}", lambda: ec2.delete_key_pair(KeyName=key_name),
                absent_code="InvalidKeyPair.NotFound")
    if state.get("role_name"):
        name = state["role_name"]
        attempt(f"role from instance profile {name}",
                lambda: iam.remove_role_from_instance_profile(InstanceProfileName=name, RoleName=name),
                absent_code="NoSuchEntity")
        attempt(f"instance profile {name}", lambda: iam.delete_instance_profile(InstanceProfileName=name),
                absent_code="NoSuchEntity")
        attempt(f"policy attachment of {name}", lambda: iam.detach_role_policy(RoleName=name, PolicyArn=SSM_POLICY_ARN),
                absent_code="NoSuchEntity")
        attempt(f"IAM role {name}", lambda: iam.delete_role(RoleName=name), absent_code="NoSuchEntity")
    if failed:
        info(f"cleanup incomplete; state retained at {state_file(args.region)} for retry")
        return False

    for path in (state.get("key_file"), STATE_DIR / "known_hosts"):
        if path:
            Path(path).unlink(missing_ok=True)
    state_file(args.region).unlink(missing_ok=True)
    info("cleanup finished")
    return True


def _delete_sg(ec2, sg: str) -> bool:
    try:
        ec2.delete_security_group(GroupId=sg)
        return True
    except ec2.exceptions.ClientError as e:
        if e.response["Error"]["Code"] == "DependencyViolation":
            return False
        raise


# --------------------------------------------------------------------------- main

def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["preflight", "prepare", "forward", "smoke", "status", "cleanup", "all"])
    p.add_argument("--profile", default=os.environ.get("AWS_PROFILE"), help="AWS profile (default: $AWS_PROFILE)")
    p.add_argument("--region", default=os.environ.get("AWS_REGION", "eu-central-1"))
    p.add_argument("--instance-type", default="t3.small")
    p.add_argument("--subnet-id", help="subnet with outbound access; default: default VPC")
    args = p.parse_args()

    if args.command == "forward":
        return cmd_forward(args)
    steps = {"preflight": [cmd_preflight], "prepare": [cmd_prepare], "smoke": [cmd_smoke],
             "status": [cmd_status], "cleanup": [cmd_cleanup],
             "all": [cmd_preflight, cmd_prepare, cmd_smoke]}[args.command]
    for step in steps:
        if not step(args):
            info(f"stopping after failed step '{step.__name__[4:]}'")
            break
    if args.command in ("prepare", "smoke", "all"):
        info(f"resources keep running (costs!) - remove them with: "
             f"python {Path(__file__).name} cleanup --region {args.region}"
             f"{' --profile ' + args.profile if args.profile else ''}")
    return summary() if RESULTS else 0


if __name__ == "__main__":
    sys.exit(main())
