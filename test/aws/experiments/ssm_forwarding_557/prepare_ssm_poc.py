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
             JupyterLab (--jupyter) or HTTP on 49494, cleanup after SIGINT and SIGTERM, cleanup after a
             local port conflict
  compare    repeat the traffic checks on the same instance using pyssm-client
  status     show the prepared resources and the SSM ping status
  cleanup    delete every AWS resource created by "prepare"
  all        preflight + prepare + smoke

Neither the AWS CLI nor the Session Manager plugin is used or required.
Credentials, tokens and the private key are never printed. The private key
and the state live in ~/.ai-lab-ssm-poc (mode 0700), never in the repository.

See doc/design/ssm_forwarding_557_handoff.md in the repository for the
Python 3.12 setup, AWS validation and separate cleanup instructions.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import http.client
import json
import os
import queue
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from importlib.metadata import version
from pathlib import Path
from typing import Any, Self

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

# Ubuntu 24.04 includes the agent snap. Emit only diagnostic markers to the
# console, so even a node that cannot register can report DNS/TLS failures.
BOOTSTRAP = """#!/bin/bash
exec > /dev/console 2>&1
echo '-----BEGIN SSH HOST KEY FINGERPRINTS-----'
for key in /etc/ssh/ssh_host_*_key.pub; do ssh-keygen -lf "$key"; done
echo '-----END SSH HOST KEY FINGERPRINTS-----'
agent=snap.amazon-ssm-agent.amazon-ssm-agent.service
systemctl start "$agent" || systemctl start amazon-ssm-agent.service
if systemctl is-active --quiet "$agent" || systemctl is-active --quiet amazon-ssm-agent.service; then
    echo AI-LAB-557:agent=active
else
    echo AI-LAB-557:agent=inactive
fi
python3 - <<'PY'
import socket
import ssl
for service in ("ssm", "ssmmessages"):
    host = service + ".__REGION__.amazonaws.com"
    try:
        with socket.create_connection((host, 443), timeout=6) as conn:
            with ssl.create_default_context().wrap_socket(conn, server_hostname=host):
                result = "TLS-ok"
    except OSError as exc:
        result = type(exc).__name__
    print("AI-LAB-557:" + service + "=" + result, flush=True)
PY
"""

HTTP_STAND_IN = """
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


def checked_identity(sess, args: argparse.Namespace, state: dict[str, Any]) -> dict[str, str]:
    ident = caller_identity(sess)
    if args.expected_account and ident["account"] != args.expected_account:
        raise SystemExit(f"AWS caller is in account {ident['account']}, expected {args.expected_account}")
    if state.get("account") and state["account"] != ident["account"]:
        raise SystemExit(f"saved state for {args.region} belongs to AWS account {state['account']}, "
                         f"but the caller is in account {ident['account']}")
    return ident


class ExperimentError(RuntimeError):
    """A message written by this experiment, safe to show to the operator."""


def aws_error(e: Exception) -> str:
    """Keep SDK messages, credential-provider stderr and signed URLs out of diagnostics."""
    if isinstance(e, ExperimentError):
        return str(e)
    response = getattr(e, "response", None)
    code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
    if code in ("ExpiredToken", "ExpiredTokenException"):
        return f"{code} - refresh the original test identity before retrying or running cleanup"
    if isinstance(code, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]{0,79}", code):
        return code
    return type(e).__name__


def owner_from_arn(arn: str) -> str:
    return arn.rsplit("/", 1)[-1][:64]


def ssm_ping_status(sess, instance_id: str) -> str | None:
    resp = sess.client("ssm").describe_instance_information(
        Filters=[{"Key": "InstanceIds", "Values": [instance_id]}])
    nodes = resp.get("InstanceInformationList", [])
    return nodes[0]["PingStatus"] if nodes else None


def active_sessions(sess, instance_id: str) -> list[str]:
    pages = sess.client("ssm").get_paginator("describe_sessions").paginate(
        State="Active", Filters=[{"key": "Target", "value": instance_id}])
    return [s["SessionId"] for page in pages for s in page.get("Sessions", [])]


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
    out = subprocess.run(["ss", "-ltnH"], check=True, capture_output=True, text=True).stdout
    addrs = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[3].rsplit(":", 1)[-1] == str(port):
            addrs.append(parts[3])
    return addrs


def ssh_fingerprint(key_b64: str) -> str:
    digest = hashlib.sha256(base64.b64decode(key_b64)).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def wait_for_boot(sess, state: dict[str, Any]) -> bool:
    ec2 = sess.client("ec2")
    iid = state["instance_id"]
    # Latest is available on Nitro. Use buffered boot output on other families.
    options = {"Latest": True} if state.get("instance_type", "").startswith("t3.") else {}
    start = time.monotonic()
    fingerprints: set[str] = set()
    while True:
        ping = ssm_ping_status(sess, iid)
        out = ec2.get_console_output(InstanceId=iid, **options).get("Output") or ""
        for block in re.findall(r"-----BEGIN SSH HOST KEY FINGERPRINTS-----(.*?)-----END SSH HOST KEY FINGERPRINTS-----",
                                out, re.DOTALL):
            fingerprints.update(re.findall(r"SHA256:[A-Za-z0-9+/]+", block))
        markers = dict(re.findall(r"AI-LAB-557:(agent|ssm|ssmmessages)=([\w-]+)", out))
        elapsed = int(time.monotonic() - start)
        info(f"boot {elapsed}s: SSM={ping or 'unregistered'}, keys={len(fingerprints)}, probes={markers}")
        if ping == "Online" and fingerprints:
            state["host_key_fingerprints"] = sorted(fingerprints)
            save_state(state["region"], state)
            check("SSM managed node online", True)
            return check("host key fingerprints from EC2 console output", True, f"{len(fingerprints)} keys")
        if elapsed >= 300:
            if ping == "Online":
                return check("SSH host-key fingerprints available", False, "check EC2 system log for cloud-init")
            return check("SSM managed node online", False,
                         "check the agent and instance profile, private DNS and HTTPS 443 to ssm and ssmmessages")
        time.sleep(15)


# --------------------------------------------------------------------------- preflight

def cmd_preflight(args: argparse.Namespace) -> bool:
    ok = True
    ok &= check("python >= 3.12", sys.version_info >= (3, 12), sys.version.split()[0])
    for tool in GUARDED_TOOLS:
        path = shutil.which(tool)
        ok &= check(f"'{tool}' absent from proof environment", path is None)
    for tool in ("ssh", "ssh-keyscan", "ss"):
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
    if args.jupyter:
        ok &= check("'sftp' available for Jupyter upload", shutil.which("sftp") is not None)
        ok &= check("Linux x86_64 Python 3.12 Jupyter packaging environment",
                    sys.platform == "linux" and os.uname().machine == "x86_64" and sys.version_info[:2] == (3, 12))
    state = load_state(args.region)
    for local, _ in FORWARDS:
        ok &= check(f"local port {local} free", port_free(local))
    try:
        ident = checked_identity(aws_session(args), args, state)
        check("AWS credentials (sts:GetCallerIdentity)", True, f"account {ident['account']}, {ident['arn']}")
    except Exception as e:  # noqa: BLE001
        ok &= check("AWS credentials (sts:GetCallerIdentity)", False, aws_error(e))
    if state:
        info(f"existing state found: {state_file(args.region)}")
    return bool(ok)


# --------------------------------------------------------------------------- prepare

def bundle_jupyter(region: str) -> None:
    """Stage only Linux wheels for Ubuntu 24.04 in a fresh directory, outside the AWS environment."""
    info("packaging JupyterLab locally for transfer over verified SSH")
    STATE_DIR.mkdir(mode=0o700, exist_ok=True)
    target = STATE_DIR / f"jupyter-{region}.tar.gz"
    with tempfile.TemporaryDirectory(dir=STATE_DIR) as tmp:
        packages = Path(tmp) / "packages"
        # A newer glibc on the workstation can otherwise select incompatible wheels.
        platforms = [f"manylinux_2_{minor}_x86_64" for minor in range(39, 16, -1)]
        platforms.append("manylinux2014_x86_64")
        command = [sys.executable, "-I", "-m", "pip", "--isolated", "install", "--quiet",
                   "--disable-pip-version-check", "--no-compile", "--only-binary=:all:", "--ignore-installed",
                   "--target", str(packages)]
        for platform in platforms:
            command.extend(["--platform", platform])
        subprocess.run([*command, "jupyterlab>=4.4.8,<5", "ipykernel>=6,<8"],
                       env={"PATH": os.defpath, "PIP_CONFIG_FILE": os.devnull}, check=True, timeout=300)
        archive = Path(tmp) / "bundle.tar.gz"
        with tarfile.open(archive, "w:gz", compresslevel=2) as bundle:
            bundle.add(packages, arcname=".")
        archive.replace(target)


def network_template(region: str, owner: str) -> dict[str, Any]:
    """A one-subnet test VPC. Only the endpoint ENIs accept inbound HTTPS."""
    tags = resource_tags(owner)
    vpc = {"Ref": "Vpc"}
    resources = {
        "Vpc": {"Type": "AWS::EC2::VPC", "Properties": {
            "CidrBlock": "10.57.0.0/24", "EnableDnsSupport": True, "EnableDnsHostnames": True, "Tags": tags}},
        "Subnet": {"Type": "AWS::EC2::Subnet", "Properties": {
            "VpcId": vpc, "CidrBlock": "10.57.0.0/24", "MapPublicIpOnLaunch": False, "Tags": tags}},
        "InstanceGroup": {"Type": "AWS::EC2::SecurityGroup", "Properties": {
            "VpcId": vpc, "GroupDescription": "AI-Lab 557 instance without ingress", "Tags": tags}},
        "EndpointGroup": {"Type": "AWS::EC2::SecurityGroup", "Properties": {
            "VpcId": vpc, "GroupDescription": "AI-Lab 557 private SSM endpoints", "Tags": tags,
            "SecurityGroupIngress": [{"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443,
                                      "SourceSecurityGroupId": {"Ref": "InstanceGroup"}}]}},
    }
    for service in ("ssm", "ssmmessages"):
        resources[service + "Endpoint"] = {"Type": "AWS::EC2::VPCEndpoint", "Properties": {
            "VpcId": vpc, "VpcEndpointType": "Interface", "PrivateDnsEnabled": True,
            "ServiceName": f"com.amazonaws.{region}.{service}", "Tags": tags,
            "SubnetIds": [{"Ref": "Subnet"}], "SecurityGroupIds": [{"Ref": "EndpointGroup"}]}}
    return {"Resources": resources, "Outputs": {
        key: {"Value": {"Ref": key}} for key in ("Vpc", "Subnet", "InstanceGroup")}}


def prepare_network(sess, state: dict[str, Any], owner: str) -> None:
    cf = sess.client("cloudformation")
    region = state["region"]
    if "network_stack" not in state:
        # Record the unique name first so an interrupted CreateStack can be cleaned up.
        state["network_stack"] = f"{NAME_PREFIX}-{secrets.token_hex(8)}"
        save_state(region, state)
        info(f"creating {state['network_stack']} with two billable interface endpoints")
        try:
            response = cf.create_stack(StackName=state["network_stack"], Tags=resource_tags(owner),
                                       TemplateBody=json.dumps(network_template(region, owner)),
                                       OnFailure="ROLLBACK", TimeoutInMinutes=10)
        except cf.exceptions.ClientError as error:
            if error.response["Error"]["Code"] in ("AccessDenied", "AccessDeniedException"):
                # The initial request was rejected. There is no stack for cleanup to query.
                state_file(region).unlink(missing_ok=True)
                info("CreateStack denied. Use --subnet-id with an approved subnet providing SSM HTTPS access.")
            raise
        state["network_stack"] = response["StackId"]
        save_state(region, state)

    def network_ready():
        stack = cf.describe_stacks(StackName=state["network_stack"])["Stacks"][0]
        status = stack["StackStatus"]
        info(f"disposable network: {status}")
        if status in ("CREATE_IN_PROGRESS", "ROLLBACK_IN_PROGRESS"):
            return None
        if status != "CREATE_COMPLETE":
            events = cf.describe_stack_events(StackName=state["network_stack"])["StackEvents"]
            for event in events:
                if event["ResourceStatus"] == "CREATE_FAILED":
                    info(f"{event['LogicalResourceId']} failed")
            raise ExperimentError("network stack failed; check CloudFormation Events and run cleanup")
        return {item["OutputKey"]: item["OutputValue"] for item in stack["Outputs"]}

    network = wait_for("private SSM endpoints", network_ready, 630, 10)
    info(f"private VPC {network['Vpc']}, subnet {network['Subnet']}, instance group {network['InstanceGroup']}")
    state.update(subnet_id=network["Subnet"], security_group_id=network["InstanceGroup"])
    save_state(region, state)


def delete_network(sess, stack_id: str) -> None:
    cf = sess.client("cloudformation")
    try:
        stack = cf.describe_stacks(StackName=stack_id)["Stacks"][0]
    except cf.exceptions.ClientError as exc:
        error = exc.response["Error"]
        if error["Code"] == "ValidationError" and "does not exist" in error["Message"]:
            return
        raise
    if stack["StackStatus"] == "DELETE_COMPLETE":
        return
    if POC_TAG not in stack.get("Tags", []):
        raise ExperimentError("refusing to delete stack without the experiment tag")
    if stack["StackStatus"] != "DELETE_IN_PROGRESS":
        cf.delete_stack(StackName=stack["StackId"])
    info("waiting for endpoint and VPC deletion")
    cf.get_waiter("stack_delete_complete").wait(StackName=stack["StackId"],
                                              WaiterConfig={"Delay": 10, "MaxAttempts": 90})


def ensure_role(sess, state: dict[str, Any], owner: str) -> None:
    iam = sess.client("iam")
    default_name = f"{NAME_PREFIX}-{state['region']}-{owner}-{secrets.token_hex(5)}"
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
    if not check("private IPv4 and only the experiment security group",
                 not inst.get("PublicIpAddress")
                 and {group["GroupId"] for group in inst["SecurityGroups"]} == {state["security_group_id"]}):
        return False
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
    state = load_state(args.region)
    ident = checked_identity(sess, args, state)
    owner = owner_from_arn(ident["arn"])
    if args.isolated_vpc and state and not state.get("network_stack"):
        return check("fresh isolated run", False, "earlier experiment state found; inspect status and run cleanup first")
    if state.get("network_stack") and args.subnet_id:
        return check("saved network", False, "clean up the isolated run before switching subnets")
    if args.jupyter and state.get("instance_id") and not state.get("jupyter"):
        return check("Jupyter setup", False, "saved instance runs the HTTP stand-in; clean up before changing mode")
    if args.jupyter or state.get("jupyter"):
        if sys.platform != "linux" or os.uname().machine != "x86_64" or sys.version_info[:2] != (3, 12):
            return check("Jupyter setup", False, "use the Linux x86_64 Python 3.12 proof container")
        if not (STATE_DIR / f"jupyter-{args.region}.tar.gz").is_file():
            bundle_jupyter(args.region)
        state["jupyter"] = True
    state.update({"region": args.region, "profile": args.profile, "account": ident["account"]})
    if args.isolated_vpc or state.get("network_stack"):
        prepare_network(sess, state, owner)
    subnet_id = args.subnet_id or state.get("subnet_id")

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
            if subnet_id and instance["SubnetId"] != subnet_id:
                raise SystemExit(f"instance {saved_id} is in subnet {instance['SubnetId']}, "
                                 f"but {subnet_id} was requested; run 'cleanup' before changing subnets")
            instance_vpc_id = instance["VpcId"]
            info(f"reusing instance {saved_id} ({instance_state})")
        elif instance_state in ("gone", "terminated"):
            info(f"previous instance is {instance_state}; launching a new one")
            state.pop("instance_id")
            state.pop("host_key_fingerprints", None)
            state.pop("launch_token", None)
        else:
            raise SystemExit(f"cannot prepare saved instance {saved_id} in state {instance_state}")

    if subnet_id:
        vpc_id = ec2.describe_subnets(SubnetIds=[subnet_id])["Subnets"][0]["VpcId"]
    elif instance_vpc_id:
        vpc_id = instance_vpc_id
    else:
        vpcs = ec2.describe_vpcs(Filters=[{"Name": "isDefault", "Values": ["true"]}])["Vpcs"]
        if not vpcs:
            raise SystemExit("no default VPC; supply --subnet-id with SSM access or use --isolated-vpc")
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
    if not check("security group has zero inbound rules", not security_group["IpPermissions"]):
        return False

    if not state.get("instance_id"):
        ami = sess.client("ssm").get_parameter(Name=AMI_PARAMETER)["Parameter"]["Value"]
        root_device = ec2.describe_images(ImageIds=[ami])["Images"][0]["RootDeviceName"]
        state["instance_type"] = args.instance_type
        user_data = BOOTSTRAP.replace("__REGION__", args.region)
        if not state.get("jupyter"):
            user_data += HTTP_STAND_IN
        interface = {"DeviceIndex": 0, "Groups": [state["security_group_id"]],
                     "DeleteOnTermination": True, "AssociatePublicIpAddress": False}
        if subnet_id:
            interface["SubnetId"] = subnet_id
        info(f"launching private EC2 instance in {subnet_id or 'default subnet'}")
        state.setdefault("launch_token", secrets.token_hex(16))
        save_state(args.region, state)
        launch = {
            "ImageId": ami, "InstanceType": args.instance_type, "MinCount": 1, "MaxCount": 1,
            "KeyName": state["key_name"], "UserData": user_data, "NetworkInterfaces": [interface],
            "ClientToken": state["launch_token"],
            "IamInstanceProfile": {"Name": state["instance_profile"]},
            "BlockDeviceMappings": [{"DeviceName": root_device, "Ebs": {"DeleteOnTermination": True}}],
            "MetadataOptions": {"HttpTokens": "required", "HttpEndpoint": "enabled"},
            # Tag the instance and everything run_instances creates with it (root volume, network interface).
            "TagSpecifications": [{"ResourceType": rt, "Tags": resource_tags(owner)}
                                  for rt in ("instance", "volume", "network-interface")],
        }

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
    if not check("all created resources tagged", verify_tags(sess, state),
                 "exasol:project, exasol:experiment, exasol:owner, Name"):
        return False
    info(f"state: {state_file(args.region)}")
    return wait_for_boot(sess, state)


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
                print(f"ERROR cannot listen on 127.0.0.1:{local}: {type(e).__name__}", flush=True)
                return 2
            forwarders.append(fwd)
            sess = await mgr.start_port_forward(instance_id, remote, reason="ai-lab #557 ssm poc")
            sessions.append(sess)
            await asyncio.wait_for(sess.wait_ready(), 60)
            print(f"FORWARD {fwd.address} -> {remote} "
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
        print(f"ERROR forwarding failed: {type(e).__name__}", flush=True)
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
                print(f"ERROR could not terminate session: {type(e).__name__}", flush=True)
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
    checked_identity(aws_session(args), args, state)
    if args.profile:
        configure_forward_profile(args)
    os.environ.setdefault("AWS_REGION", args.region)
    return asyncio.run(run_forwards(state["instance_id"], args.region))


# --------------------------------------------------------------------------- smoke test

class Child:
    """Run a forwarding process and collect its readiness messages."""

    def __init__(self, args: argparse.Namespace, comparison: list[str] | None = None):
        self.is_comparison = comparison is not None
        cmd = comparison or [sys.executable, "-u", __file__, "forward"]
        cmd += ["--region", args.region]
        if args.profile:
            cmd += ["--profile", args.profile]
        if not self.is_comparison and args.expected_account:
            cmd += ["--expected-account", args.expected_account]
        env = dict(os.environ, PATH=f"{GUARD_DIR}{os.pathsep}{os.environ.get('PATH', '')}")
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
        self.lines: queue.Queue[str] = queue.Queue()
        self.forward_kms_status: list[str] = []
        threading.Thread(target=self._pump, daemon=True).start()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.stop(signal.SIGINT)

    def _pump(self) -> None:
        assert self.proc.stdout
        for line in self.proc.stdout:
            if self.is_comparison:
                # The CLI can log stream URLs. Only consume its readiness signal.
                if line.startswith("Port forwarding listening on 127.0.0.1:"):
                    self.lines.put("READY")
                continue
            # Only relay the experiment's control messages. Native logs and SDK
            # tracebacks on the same pipe may contain tokens or stream URLs.
            line = line.strip()
            forward = re.fullmatch(
                r"FORWARD 127\.0\.0\.1:\d+ -> \d+ encrypted=(True|False) agent=(?:None|[\d.]+)", line)
            if forward:
                self.forward_kms_status.append(forward[1])
            elif line.startswith("ERROR forwarding failed: ExpiredToken"):
                line = "ERROR forwarding failed: ExpiredToken - refresh the original test identity"
            elif line not in ("READY", "CLOSED") and not re.fullmatch(
                    r"ERROR (?:cannot listen on 127\.0\.0\.1:\d+|forwarding failed|could not terminate session): \w+"
                    r"|ERROR a forward ended unexpectedly", line):
                continue
            print(f"      | {line}", flush=True)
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
        check(f"{label}: no active SSM sessions", False, "still active after 90s; run cleanup")


def ssh_options(state: dict[str, Any], known_hosts: Path) -> list[str]:
    return ["-F", "/dev/null", "-i", state["key_file"], "-o", f"Port={FORWARDS[0][0]}",
            "-o", f"HostKeyAlias={host_key_alias(state)}", "-o", f"UserKnownHostsFile={known_hosts}",
            "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20",
            "-o", "IdentitiesOnly=yes"]


def ssh_cmd(state: dict[str, Any], known_hosts: Path, remote: str) -> list[str]:
    return ["ssh", *ssh_options(state, known_hosts), f"{SSH_USER}@127.0.0.1", remote]


def enroll_host_key(state: dict[str, Any], known_hosts: Path) -> bool:
    """Trusted first use: accept only keys matching the fingerprints EC2 reported."""
    expected = set(state.get("host_key_fingerprints", []))
    if not expected:
        return check("host key verified against EC2 console fingerprints", False, "no fingerprints recorded")
    scan = subprocess.run(["ssh-keyscan", "-p", str(FORWARDS[0][0]), "-T", "20", "127.0.0.1"],
                          check=False, capture_output=True, text=True)
    entries = [line.split() for line in scan.stdout.splitlines() if line and not line.startswith("#")]
    trusted = [(t, k) for _, t, k, *_ in entries if ssh_fingerprint(k) in expected]
    if not check("host key verified against EC2 console fingerprints", bool(trusted),
                 f"{len(trusted)}/{len(entries)} scanned keys match"):
        return False
    known_hosts.write_text("".join(f"{host_key_alias(state)} {t} {k}\n" for t, k in trusted))
    os.chmod(known_hosts, 0o600)
    return True


def sftp_put(state: dict[str, Any], known_hosts: Path, source: Path, destination: str, requests: int) -> None:
    """Bound unacknowledged writes on the SSH forward, independently of the size of the file."""
    command = ["sftp", *ssh_options(state, known_hosts), "-b", "-", "-B", "8192", "-R", str(requests),
               f"{SSH_USER}@127.0.0.1"]
    # SFTP starts its own ssh process. Stop both if the tunnel stalls or the user interrupts the run.
    with subprocess.Popen(command, cwd=source.parent, start_new_session=True, stdin=subprocess.PIPE,
                          stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as client:
        try:
            _, stderr = client.communicate(f"put {source.name} {destination}\n".encode(), timeout=60)
        finally:
            if client.poll() is None:
                os.killpg(client.pid, signal.SIGKILL)
        if client.returncode:
            reasons = ("Host key verification failed", "Permission denied", "Connection closed", "Connection reset",
                       "Broken pipe", "Connection timed out", "subsystem request failed", "No space left on device")
            reason = next((msg for msg in reasons if msg.encode() in stderr), "transfer failed")
            raise RuntimeError(f"SFTP exit code {client.returncode} ({reason})")


def transfer_jupyter(state: dict[str, Any], known_hosts: Path, directory: str) -> None:
    """Keep verified chunks on the disposable volume across smoke and compare runs."""
    bundle = STATE_DIR / f"jupyter-{state['region']}.tar.gz"
    chunk_size = 2 * 1024 * 1024
    with bundle.open("rb") as archive:
        digest = hashlib.file_digest(archive, "sha256").hexdigest()
    cache = f".ai-lab-557-bundle-{digest}"

    def run(stage: str, command: str) -> str:
        try:
            result = subprocess.run(ssh_cmd(state, known_hosts, command), stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=90, check=True)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"{stage} timed out after {exc.timeout}s") from exc
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"{stage} failed with SSH exit code {exc.returncode}") from exc
        return result.stdout.decode()

    inventory = run("Jupyter cache lookup", f"umask 077; mkdir -p {cache} && cd {cache} && "
                    "for f in part-?????; do if test -f \"$f\"; then sha256sum \"$f\"; fi; done")
    saved = set(inventory.splitlines())
    count = (bundle.stat().st_size + chunk_size - 1) // chunk_size
    info(f"JupyterLab upload: {count} chunks over verified SFTP, one at a time (8 KiB writes)")
    requests = 2
    with tempfile.TemporaryDirectory(dir=STATE_DIR) as tmp, bundle.open("rb") as archive:
        source = Path(tmp) / "chunk"
        for index in range(count):
            name = f"part-{index:05d}"
            data = archive.read(chunk_size)
            checksum = f"{hashlib.sha256(data).hexdigest()}  {name}"
            stage = f"Jupyter upload chunk {index + 1}/{count}"
            if checksum in saved:
                info(f"{stage} verified from cache")
                continue
            source.write_bytes(data)
            for attempt in range(2):
                try:
                    sftp_put(state, known_hosts, source, f"{cache}/{name}.tmp", requests)
                    run(f"{stage} verification", f"cd {cache} && echo '{checksum}.tmp' | "
                        f"sha256sum -c --status && mv {name}.tmp {name}")
                    break
                except (subprocess.TimeoutExpired, RuntimeError) as exc:
                    reason = "SFTP timed out after 60s" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
                    if attempt:
                        raise RuntimeError(f"{stage}: {reason}") from exc
                    requests = 1
                    info(f"{stage}: {reason}; retrying once with one outstanding write")
            info(f"{stage} verified")
    run("Jupyter bundle verification and extraction",
        f"umask 077; mkdir -p {directory}/packages && "
        f"cat {cache}/part-????? | sha256sum | grep -q '^{digest} ' && "
        f"cat {cache}/part-????? | tar xzf - -C {directory}/packages")
    check("JupyterLab bundle verified and extracted", True)


# Keep the server attached to SSH. EOF on the control pipe ends its lifetime.
# The random token travels on stdin. Server logs can contain login URLs.
JUPYTER_SERVER = r"""
set -eu
umask 077
export PYTHONPATH="$PWD/packages"
export JUPYTER_PATH="$PYTHONPATH/share/jupyter"
export JUPYTER_CONFIG_DIR="$PWD/config" JUPYTER_RUNTIME_DIR="$PWD/runtime"
mkdir work
cd work
IFS= read -r JUPYTER_TOKEN
export JUPYTER_TOKEN
python3 -m jupyterlab --no-browser --ServerApp.ip=127.0.0.1 --ServerApp.port=49494 \
    --ServerApp.port_retries=0 --LabApp.app_dir="$JUPYTER_PATH/lab" >/dev/null 2>&1 &
server=$!
trap 'kill "$server" 2>/dev/null || true; wait "$server" || true' EXIT
# Avoid opening the forwarded connection while the remote port is closed.
python3 - "$server" <<'PY'
import os
import socket
import sys
import time
for _ in range(60):
    os.kill(int(sys.argv[1]), 0)
    try:
        with socket.create_connection(("127.0.0.1", 49494), timeout=1):
            print("LISTENING", flush=True)
            break
    except OSError:
        time.sleep(1)
else:
    sys.exit(1)
PY
IFS= read -r stop || true
"""


def verify_jupyter_api(token: str, server: subprocess.Popen, ssh: list[str]) -> None:
    def request(method: str, path: str, expected: int, body: bytes | None = None) -> bytes:
        # Direct loopback connection with no proxy, redirect or URL token.
        conn = http.client.HTTPConnection("127.0.0.1", FORWARDS[1][0], timeout=15)
        try:
            conn.request(method, path, body, {"Authorization": f"token {token}", "Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != expected:
                raise RuntimeError(f"Jupyter {method} {path} returned HTTP {response.status}")
            return response.read()
        except TimeoutError as exc:
            raise RuntimeError(f"Jupyter {method} {path} timed out on port 49494") from exc
        finally:
            conn.close()

    def ready():
        if server.poll() is not None:
            raise RuntimeError("SSH session running JupyterLab exited during startup")
        try:
            return json.loads(request("GET", "/api/status", 200)).get("started")
        except (OSError, http.client.HTTPException):
            return None

    info("checking the authenticated Jupyter API on port 49494")
    wait_for("authenticated Jupyter API on port 49494", ready, 60, 2)
    if b"jupyter-config-data" not in request("GET", "/lab", 200):
        raise RuntimeError("JupyterLab page missing its application configuration")
    check("authenticated JupyterLab page via 127.0.0.1:49494", True)
    kernel = json.loads(request("POST", "/api/kernels", 201, b'{"name":"python3"}'))
    path = "/api/kernels/" + kernel["id"]
    try:
        with ThreadPoolExecutor(2) as pool:
            ssh_check = pool.submit(subprocess.run, ssh, timeout=30, check=True, capture_output=True)
            model = json.loads(request("GET", path, 200))
            try:
                ssh_check.result()
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError("concurrent SSH during Jupyter kernel check timed out after 30s") from exc
        if model["name"] != "python3" or model["id"] != kernel["id"]:
            raise RuntimeError("unexpected kernel returned by Jupyter")
    finally:
        request("DELETE", path, 204)


def verify_jupyter(state: dict[str, Any], known_hosts: Path) -> None:
    label = "JupyterLab page and Python kernel create/read/delete during verified SSH"
    directory = ".ai-lab-557-" + secrets.token_hex(8)
    try:
        transfer_jupyter(state, known_hosts, directory)
        info("starting JupyterLab on instance loopback")
        command = f"cd {directory} && " + shlex.join(["bash", "-c", JUPYTER_SERVER])
        token = secrets.token_hex(32)
        with subprocess.Popen(ssh_cmd(state, known_hosts, command),
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as server:
            try:
                assert server.stdin and server.stdout
                server.stdin.write((token + "\n").encode())
                server.stdin.flush()
                if not select.select([server.stdout], [], [], 80)[0]:
                    raise RuntimeError("remote JupyterLab startup timed out after 80s")
                if server.stdout.readline().strip() != b"LISTENING":
                    raise RuntimeError("JupyterLab failed to start on the instance")
                verify_jupyter_api(token, server, ssh_cmd(state, known_hosts, "true"))
            finally:
                try:
                    server.communicate(input=b"stop\n", timeout=30)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()
                    check("JupyterLab shutdown", False, "SSH did not exit within 30s")
        check(label, server.returncode == 0, f"server SSH exit code {server.returncode}")
    except (OSError, RuntimeError, subprocess.SubprocessError, http.client.HTTPException, ValueError, KeyError) as e:
        check(label, False, str(e) if isinstance(e, (RuntimeError, TimeoutError)) else type(e).__name__)


def check_traffic(state: dict[str, Any]) -> None:
    for local, _ in FORWARDS:
        addrs = listeners_on(local)
        if not check(f"port {local} bound to loopback only",
                     bool(addrs) and all(a.startswith(("127.0.0.1:", "[::1]:")) for a in addrs),
                     ", ".join(addrs) if addrs is not None else "ss unavailable"):
            return

    known_hosts = STATE_DIR / "known_hosts"
    if enroll_host_key(state, known_hosts):
        r = subprocess.run(ssh_cmd(state, known_hosts, "hostname"), check=False, timeout=40,
                           capture_output=True, text=True)
        check("ssh via 127.0.0.1:10022 with per-instance HostKeyAlias", r.returncode == 0,
              f"SSH exit code {r.returncode}")
        with ThreadPoolExecutor(5) as pool:
            codes = list(pool.map(lambda _: subprocess.run(ssh_cmd(state, known_hosts, "true"),
                                                           check=False, timeout=40, capture_output=True).returncode, range(5)))
        check("5 concurrent ssh connections", codes == [0] * 5, str(codes))
        bad = known_hosts.with_name("known_hosts.wrong")
        bad.write_text(f"{host_key_alias(state)} ssh-ed25519 "
                       "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl\n")
        os.chmod(bad, 0o600)
        r = subprocess.run(ssh_cmd(state, bad, "true"), check=False, timeout=40, capture_output=True, text=True)
        rejected = r.returncode != 0 and "Host key verification failed." in r.stderr.splitlines()
        check("unexpected host key is rejected", rejected,
              "" if rejected else f"expected host key verification error, got SSH exit code {r.returncode}")
        bad.unlink()

        if state.get("jupyter"):
            verify_jupyter(state, known_hosts)

    if not state.get("jupyter"):
        import urllib.request

        def http_get(_: int) -> bool:
            with urllib.request.urlopen(f"http://127.0.0.1:{FORWARDS[1][0]}/", timeout=20) as resp:
                return b"ai-lab ssm poc ok" in resp.read()
        try:
            with ThreadPoolExecutor(5) as pool:
                oks = list(pool.map(http_get, range(10)))
            check("10 HTTP requests via 127.0.0.1:49494 (5 concurrent)", all(oks))
        except Exception as e:  # noqa: BLE001
            check("10 HTTP requests via 127.0.0.1:49494 (5 concurrent)", False, type(e).__name__)


def cmd_smoke(args: argparse.Namespace) -> bool:
    sess = aws_session(args)
    state = load_state(args.region)
    iid = state.get("instance_id")
    if not iid:
        raise SystemExit("run 'prepare' first")
    checked_identity(sess, args, state)
    if state.get("jupyter") and not shutil.which("sftp"):
        return check("Jupyter upload", False, "install the OpenSSH sftp client in the proof container")
    if not check("SSM managed node online", ssm_ping_status(sess, iid) == "Online"):
        return False
    if not check("AWS CLI and Session Manager plugin absent", all(not shutil.which(tool) for tool in GUARDED_TOOLS)):
        return False
    if not check("local ports available", all(port_free(port) for port, _ in FORWARDS)):
        return False
    install_tool_guard()
    try:
        if args.command == "compare":
            return compare_pyssm(args, state)
        return smoke_forwards(args, sess, state)
    finally:
        verify_released(sess, iid, "after comparison" if args.command == "compare" else "end of smoke")
        calls = guarded_tool_invocations()
        check("AWS CLI / Session Manager plugin never invoked", not calls, "; ".join(calls))


def compare_pyssm(args: argparse.Namespace, state: dict[str, Any]) -> bool:
    if not shutil.which("pyssm"):
        return check("pyssm CLI available", False, "install pyssm-client==0.2.1 in the proof environment")
    info(f"comparing pyssm-client {version('pyssm-client')} on the same target")
    with ExitStack() as stack:
        children = []
        for local, remote in FORWARDS:
            command = ["pyssm", "port-forward", "--target", state["instance_id"],
                       "--remote-port", str(remote), "--local-port", str(local)]
            child = stack.enter_context(Child(args, command))
            if not check(f"pyssm ready on port {local}", child.wait_line(("READY",), 90) == "READY"):
                return False
            children.append(child)
        check_traffic(state)
        for child in children:
            check("pyssm exits cleanly on SIGINT", child.stop(signal.SIGINT) == 0)
    return True


def smoke_forwards(args: argparse.Namespace, sess, state: dict[str, Any]) -> bool:
    iid = state["instance_id"]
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

        check_traffic(state)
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
    return True


# --------------------------------------------------------------------------- status / cleanup

def cmd_status(args: argparse.Namespace) -> bool:
    state = load_state(args.region)
    if not state:
        info("no state - nothing prepared")
        return True
    sess = aws_session(args)
    checked_identity(sess, args, state)
    print(json.dumps({key: value for key, value in state.items() if key != "launch_token"}, indent=2))
    if state.get("instance_id"):
        info(f"SSM ping status: {ssm_ping_status(sess, state['instance_id'])}")
        info(f"active sessions: {active_sessions(sess, state['instance_id'])}")
        info("manual SSH after smoke while 'forward' runs\n  " + shlex.join(
            ssh_cmd(state, STATE_DIR / "known_hosts", "")[:-1]))
    return True


def cmd_cleanup(args: argparse.Namespace) -> bool:
    from botocore.exceptions import ClientError

    state = load_state(args.region)
    if not state:
        info("no state - nothing to clean up")
        return True
    sess = aws_session(args)
    checked_identity(sess, args, state)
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
        try:
            sessions = active_sessions(sess, iid)
        except ClientError as error:
            check("list sessions before terminating test instance", False, aws_error(error))
            failed = True
            sessions = []
        for index, sid in enumerate(sessions, 1):
            attempt(f"session {index} of {len(sessions)}", lambda sid=sid: ssm.terminate_session(SessionId=sid))
        try:
            ec2.terminate_instances(InstanceIds=[iid])
        except ec2.exceptions.ClientError as e:
            if e.response["Error"]["Code"] != INSTANCE_NOT_FOUND:
                raise
        wait_for_instance_termination(ec2, iid)
        if not failed:
            state.pop("instance_id")
            state.pop("launch_token", None)
            save_state(args.region, state)
    if state.get("network_stack"):
        attempt("disposable network stack", lambda: delete_network(sess, state["network_stack"]))
    elif state.get("security_group_id"):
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

    for path in (state.get("key_file"), STATE_DIR / "known_hosts", STATE_DIR / f"jupyter-{args.region}.tar.gz"):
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
    p.add_argument("command", choices=["preflight", "prepare", "forward", "smoke", "compare", "status", "cleanup", "all"])
    p.add_argument("--profile", default=os.environ.get("AWS_PROFILE"), help="AWS profile (default: $AWS_PROFILE)")
    p.add_argument("--expected-account", help="Refuse to run against a different AWS account ID")
    p.add_argument("--region", default=os.environ.get("AWS_REGION", "eu-central-1"))
    p.add_argument("--instance-type", default="t3.small")
    network = p.add_mutually_exclusive_group()
    network.add_argument("--subnet-id", help="approved subnet with outbound SSM access; always disable public IPv4")
    network.add_argument("--isolated-vpc", action="store_true",
                         help="create a disposable private VPC with two billable SSM endpoints")
    p.add_argument("--jupyter", action="store_true", help="use real JupyterLab with prepare/all, remembered by smoke")
    args = p.parse_args()
    if args.expected_account is not None and not re.fullmatch(r"[0-9]{12}", args.expected_account):
        p.error("--expected-account must be a 12-digit AWS account ID")
    if args.isolated_vpc and not args.expected_account:
        p.error("--isolated-vpc requires --expected-account")
    if (args.jupyter or args.isolated_vpc) and args.command not in ("all", "preflight", "prepare"):
        p.error("choose the network and Jupyter mode at preparation time")

    if args.command == "forward":
        try:
            return cmd_forward(args)
        except Exception as e:  # noqa: BLE001
            print(f"ERROR forwarding failed: {aws_error(e)}", flush=True)
            return 1
    steps = {"preflight": [cmd_preflight], "prepare": [cmd_prepare], "smoke": [cmd_smoke], "compare": [cmd_smoke],
             "status": [cmd_status], "cleanup": [cmd_cleanup],
             "all": [cmd_preflight, cmd_prepare, cmd_smoke]}[args.command]
    completed = True
    for step in steps:
        try:
            success = step(args)
        except Exception as e:  # noqa: BLE001
            success = check(step.__name__[4:], False, aws_error(e))
        if not success:
            info(f"stopping after failed step '{step.__name__[4:]}'")
            completed = False
            break
    if args.command in ("prepare", "smoke", "compare", "all") and state_file(args.region).exists():
        cleanup_cmd = ["python", Path(__file__).name, "cleanup", "--region", args.region]
        if args.profile:
            cleanup_cmd += ["--profile", args.profile]
        if args.expected_account:
            cleanup_cmd += ["--expected-account", args.expected_account]
        info(f"resources keep running (costs!) - remove them with: {shlex.join(cleanup_cmd)}")
    result = summary() if RESULTS else 0
    return result if completed else 1


if __name__ == "__main__":
    sys.exit(main())
