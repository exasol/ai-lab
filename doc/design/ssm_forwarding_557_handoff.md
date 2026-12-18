# AI-Lab #557 · SSM port forwarding for SSH and JupyterLab

## Decision and acceptance criteria

**Prefer `aws-ssm-bridge` 0.6.0 for the standard AWS Systems Manager (SSM) port forwarding document.**
The experiment used its Python API to manage both tunnels in one process and close both
sessions on exit. `pyssm-client` 0.2.1 required manual session cleanup.

Before adoption, verify [port restrictions](#5-restrict-forwarding-to-the-two-ports),
[platform support](#selection-rationale-and-compatibility) and
[dependency fixes](#dependency-review). Revisit the scope if both clients fall short.

[#558 provisioning](#provisioning-notes-for-558) · [Package comparison](#comparison) · [Runbook](#reproduce-the-experiment) · [Cleanup](#6-clean-up-and-verify-deletion)

## Live AWS proof

On 2026-12-18, each client used a fresh private Ubuntu 24.04 instance in `eu-central-1`.
The Linux x86_64 container ran Python 3.12.16, glibc 2.41 and boto3 1.45.3.
The AWS CLI and Session Manager plugin were absent. The script recorded zero calls to either.

| Client | Result | After shutdown |
|---|---|---|
| `aws-ssm-bridge` 0.6.0 | `all` · **44 passed, 0 failed** | SIGINT, SIGTERM and a deliberate port conflict each left both ports free and zero active sessions. |
| `pyssm-client` 0.2.1 | `compare` · **18 passed, 1 failed** | SIGINT freed both ports. Two sessions remained active after 90 seconds. |

### What both clients proved

* **Network** — One instance security group with zero inbound rules. Private endpoints for
  `ssm` and `ssmmessages`. Both tunnels ran together on loopback only.
* **SSH** — Five concurrent connections through `127.0.0.1:10022` reached TCP/22.
  All three host keys matched EC2 console fingerprints. OpenSSH rejected a different key.
* **SFTP** — Sequential chunks of up to 2 MiB with 8 KiB writes and two outstanding requests worked after
  parallel SSH uploads stalled. SHA-256 checks passed for each chunk and the archive.
* **JupyterLab** — While SSH was active, authenticated requests through `127.0.0.1:49494`
  reached TCP/49494, loaded the page and created, read and deleted a Python kernel.

### pyssm-client comparison and teardown

`cleanup` terminated both pyssm sessions and deleted the comparison resources.
For the bridge run, the available evidence confirms empty local state only.

## Provisioning notes for #558

[Register each instance with SSM at boot](https://github.com/exasol/ai-lab/issues/558).
Keep the existing ingress rules until #561.

### 1. Attach the instance profile

In [`ec2_cloudformation.jinja.yaml`](../../exasol/ds/sandbox/templates/ec2_cloudformation.jinja.yaml),
follow [`ensure_role()`](../../test/aws/experiments/ssm_forwarding_557/prepare_ssm_poc.py).

* Create `SsmInstanceRole` with EC2 trust (`ec2.amazonaws.com`) and
  [`AmazonSSMManagedInstanceCore`](https://docs.aws.amazon.com/systems-manager/latest/userguide/setup-instance-permissions.html).
* Create [`SsmInstanceProfile`](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-iam-instanceprofile.html)
  with `Roles: [!Ref SsmInstanceRole]`. Set `EC2Instance.IamInstanceProfile` to `!Ref SsmInstanceProfile`.
* Limit the deployer’s [`iam:PassRole`](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_use_passrole.html)
  to this role with `iam:PassedToService = ec2.amazonaws.com`.

### 2. Start the agent at boot

Adapt `BOOTSTRAP` for `EC2Instance.UserData` on each supported AMI.

* Install and enable [SSM Agent 3.0.222.0 or later](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-prerequisites.html).
* Verify DNS and HTTPS access to [regional endpoints](https://docs.aws.amazon.com/systems-manager/latest/userguide/setup-create-vpc.html).
  For PrivateLink, enable private DNS and allow TCP/443 from the instance group to the endpoint group.
  Preserve outbound access for package and image downloads.
* Write agent status, endpoint checks and SHA-256 host key fingerprints to the EC2 console.

### 3. Wait for SSM before Ansible

1. In [`AwsAccess`](../../exasol/ds/sandbox/lib/aws_access/aws_access.py), call
   `describe_instance_information()` with the target `InstanceIds` filter.
   Poll for `PingStatus=Online` every 15 seconds for up to 300 seconds.
2. Replace the fixed sleep after EC2 reaches `running` in
   [`run_setup_ec2.py`](../../exasol/ds/sandbox/lib/setup_ec2/run_setup_ec2.py) and
   [`run_create_vm.py`](../../exasol/ds/sandbox/lib/run_create_vm.py) with this check.
   In `_ec2_status_with_optional_dependencies()`, check before the `installer is None` return.
3. Raise permission errors immediately. On timeout, report the last ping status and boot diagnostics.
   Propagate errors through `EC2StackLifecycleContextManager` for cleanup.

### 4. Define the caller policy

Use separate [IAM statements](https://docs.aws.amazon.com/systems-manager/latest/userguide/getting-started-restrict-access-quickstart.html)
for the instance and document.

| Action | Scope |
|---|---|
| `ssm:StartSession` on EC2 | Instance ARN or both trusted tags `exasol:project=DataScienceSandbox` and `exa_ai_lab_id=<lab ID>`. Require [`ssm:SessionDocumentAccessCheck`](https://docs.aws.amazon.com/service-authorization/latest/reference/list_ssm.html). |
| `ssm:StartSession` on documents | Approved document ARN from step 5 only. |
| `ssmmessages:OpenDataChannel`, `ssm:TerminateSession` | Sessions in the account and Region with `ssm:resourceTag/aws:ssmmessages:session-id = ${aws:userid}`. |
| Readiness and diagnostics | `ssm:DescribeInstanceInformation` for registration and `ec2:GetConsoleOutput` on the target. |

Record who manages caller policies, instance roles and any [KMS](#kms-compatibility) keys.
Verify and document the [idle timeout](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-preferences-timeout.html)
and [maximum session duration](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-preferences-max-timeout.html).

### 5. Restrict forwarding to the two ports

The proof used [`AWS-StartPortForwardingSession`](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/documents.rs#L98-L132).
Bridge 0.6.0 [recognizes `Port` by that name prefix](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/python/session.rs#L157-L186).
AWS [reserves `AWS-`](https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_CreateDocument.html).
The binding classifies custom names as `StandardStream`, which the [forwarder rejects](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/port_forward.rs#L123-L138).

Test this proposed restriction on a disposable stack.

1. Define a [Session document](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-schema.html)
   with `sessionType: Port`. Limit `portNumber` to [`allowedValues`](https://docs.aws.amazon.com/systems-manager/latest/userguide/documents-syntax-data-elements-parameters.html)
   `["22", "49494"]`. Preserve `{{ portNumber }}` in `properties.portNumber` with a Jinja raw block.
2. Verify a published client that supports custom `Port` documents. Give #559 the tested
   client version and document name.

### 6. Verify #558

* Run [`cfn-lint`](../../test/unit/aws/test_lint_cloudformation_templates.py).
  Assert profile attachment in [deployment tests](../../test/unit/aws/test_deploy_ec2.py)
  and resource IDs and types in [LocalStack](../../test/integration/aws/localstack_test.py).
* Verify registration before SSH and after reboot. Cover delays, access errors, agent failure
  and endpoint timeouts in [lifecycle tests](../../test/unit/aws/test_run_lifecycle_for_ec2.py).
* Test an IAM user and an assumed role. Confirm both allowed ports work. Require an AWS
  authorization or validation error for TCP/8080, unrelated instances and other documents.
  Check that each caller can terminate only their own sessions.
* Confirm zero active sessions and deletion of the stack, role and profile.

## [#559](https://github.com/exasol/ai-lab/issues/559) Forwarding lifecycle

* Wrap both tunnels in a synchronous context manager. Run the bridge on a background event loop.
  Bind each listener before starting its session. Return once both forwards are ready.
* Schedule the Future from `forward()` with `asyncio.ensure_future()` in 0.6.0.
* On every exit, including interrupted startup, stop listeners, terminate acquired sessions
  and join the thread. Limit retries and report any sessions left open.
* After [credential expiry](#credentials-and-expiry), test the active tunnel and start a new session.

## [#560](https://github.com/exasol/ai-lab/issues/560) Ansible and interactive access

Keep the SSH user and key. For one target, set [`Playbook.vars`](../../exasol/ds/sandbox/lib/setup_ec2/run_install_dependencies.py)
as shown below. [Runner wrapper 3.0.0](https://pypi.org/project/exasol-ansible-runner-wrapper/3.0.0/)
applies these settings to the whole playbook. Use per-host variables for multiple targets.

```yaml
ansible_host: 127.0.0.1
ansible_port: 10022
ansible_ssh_common_args: >-
  -o HostKeyAlias=ai-lab-<account>-<region>-<instance>
  -o UserKnownHostsFile=<dedicated-file>
  -o GlobalKnownHostsFile=/dev/null
  -o StrictHostKeyChecking=yes
```

Wait for EC2 console fingerprints separately. SSM came online at 47 seconds and fingerprints
appeared at 78 and 94 seconds. Save only matching keys. Set the private key and known-hosts files to mode `0600`.

Test setup and password reset with the [verified SFTP settings](#what-both-clients-proved).
Show the manual SSH command with the same alias and the local Jupyter URL. Keep both tunnels open during use.

## [#561](https://github.com/exasol/ai-lab/issues/561) Rollout checks

* Clear IPv4 and IPv6 ingress on all instance security groups in new and upgraded stacks.
  Verify that direct access is blocked. Run Ansible, manual SSH and a browser notebook cell
  through SSM to cover SSH and WebSockets.
* Track session events in CloudTrail and task details in sanitized Ansible logs.
  Terminate active sessions when revoking access.

## Comparison

| Feature | [aws-ssm-bridge 0.6.0](https://pypi.org/project/aws-ssm-bridge/0.6.0/) | [pyssm-client 0.2.1](https://pypi.org/project/pyssm-client/0.2.1/) |
|---|---|---|
| Distribution | Python ≥ 3.8, Rust core, MIT | Python ≥ 3.12, pure Python, Apache-2.0 |
| Dependencies | The Linux wheel bundles native libraries, including OpenSSL. | boto3 ≥ 1.34.0, click ≥ 8.1.0, websockets ≥ 15.0.1 |
| API | `SessionManager.start_port_forward()`, `PortForwarder.stop()` and `Session.terminate()` | One CLI process per port using the standard AWS document. |
| Maintenance at review | Beta, six releases, latest 2026-09-19. [Public source](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/python/session.rs#L86-L109), one maintainer. | Beta, four releases, latest 2026-12-15. Source in the wheel, repository URL absent from metadata. |

### Selection rationale and compatibility

[AI-Lab](../../pyproject.toml) uses Python 3.12 and targets [x86_64](../user_guide/system-requirements.md).
Both clients ship source distributions. The universal pyssm wheel covers all five
[targets](https://github.com/exasol/ai-lab/issues/556). Choose the bridge build for the
[client machine](../user_guide/docker/prerequisites.md).

| Platform | Bridge 0.6.0 installation |
|---|---|
| Linux x86_64 | `manylinux_2_39_x86_64` wheel, glibc ≥ 2.39 |
| macOS arm64 | `macosx_11_0_arm64` wheel |
| Windows x86_64 | `win_amd64` wheel. Verify signal handling on Windows. |
| Linux arm64 and macOS x86_64 | Source build with Rust ≥ 1.94.1. Build and runtime support remain unverified. |

### Dependency review

The 2026-12-18 PyPI check found zero active advisories for the clients and their Python dependencies.
OSV matched nine Rust packages in the bridge Linux wheel. Check which affected paths the client uses,
starting with certificate verification. Review bundled OpenSSL (`libssl3t64` 3.0.13-0ubuntu3.15)
separately.

<details>
<summary>Bundled Rust packages, advisories and upstream fixes</summary>

| Bundled version | Advisory | Upstream fix |
|---|---|---|
| rustls-webpki 0.103.14 | [CVE-2026-111943](https://rustsec.org/advisories/RUSTSEC-2026-0382.html) · distrusted certificate intermediates | 0.103.16 |
| rustls 0.23.45 | [CVE-2026-123609](https://rustsec.org/advisories/RUSTSEC-2026-0346.html), [CVE-2026-123612](https://rustsec.org/advisories/RUSTSEC-2026-0347.html), [CVE-2026-123610](https://rustsec.org/advisories/RUSTSEC-2026-0348.html), [CVE-2026-123611](https://rustsec.org/advisories/RUSTSEC-2026-0349.html) | 0.23.46 |
| serde_json 1.0.151 | [Map validation](https://rustsec.org/advisories/RUSTSEC-2026-0649.html), [stack exhaustion](https://rustsec.org/advisories/RUSTSEC-2026-0650.html), [boolean map keys](https://rustsec.org/advisories/RUSTSEC-2026-0659.html) | 1.0.157 |
| crypto-bigint 0.5.5 | [Timing variability](https://rustsec.org/advisories/RUSTSEC-2026-0387.html) | 0.7.9 recommended |
| ctutils 0.4.2 | [Timing variability](https://rustsec.org/advisories/RUSTSEC-2026-0385.html) | 0.4.4 |
| url 2.5.8 | [Nested blob URL handling](https://rustsec.org/advisories/RUSTSEC-2026-0592.html) | 2.5.9 |
| tokio 1.53.1 | [Soundness notice](https://rustsec.org/advisories/RUSTSEC-2026-0386.html) for asynchronous file descriptors | 1.53.3 |
| rustix 1.1.4 | [Soundness notice](https://rustsec.org/advisories/RUSTSEC-2026-0486.html) for extended attributes | 1.1.6 |
| pin-utils 0.1.0 | [Unmaintained](https://rustsec.org/advisories/RUSTSEC-2026-0441.html) | Replace upstream |

</details>

### Credentials and expiry

Both AWS runs used temporary MFA credentials. Offline tests with synthetic credentials showed that
both clients used the selected profile, assumed a role through mock STS and rejected expired
credentials at startup. The bridge adapter resolves role credentials once per process.

### Transport and diagnostics

Both clients rejected an untrusted WebSocket certificate in offline tests.
The [bridge](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/connection.rs#L103-L202)
checks `wss` and the AWS host, strips URL tokens and sends the token over
[native TLS](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/Cargo.toml#L78).
The pyssm CLI accepts `ws`, logs URLs at debug level and echoed a mock secret in an error.
Require `wss`, validate certificates and limit logs to operation, status and error code.

## KMS compatibility

Session Manager KMS encryption was **disabled** in `eu-central-1`. Both bridge sessions reported
`encrypted=False` for the additional KMS layer. TLS and SSH encryption remained active.

Source review of [SSM Agent 3.3.4793.0](https://github.com/aws/amazon-ssm-agent/blob/3.3.4793.0/agent/session/plugins/sessionplugin/sessionplugin.go#L110-L115)
shows that `Port` sessions skip the KMS handshake even with a configured key.
For [other session types](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-preferences-enable-encryption.html),
the bridge supports the handshake and pyssm rejects it. Confirm any requirement for KMS on
`Port` sessions with the account owner.

## Reproduce the experiment

Use [`prepare_ssm_poc.py`](../../test/aws/experiments/ssm_forwarding_557/prepare_ssm_poc.py)
with [test account permissions](#required-permissions-of-the-caller).
**EC2, storage and two [interface endpoints](https://aws.amazon.com/privatelink/pricing/) incur charges.**
Use one run per Region. Keep the container until [cleanup](#6-clean-up-and-verify-deletion)
succeeds. It stores the resource IDs and private key in `~/.ai-lab-ssm-poc`.

### 1. Prepare the proof container

Start in Bash at the repository root with a Linux x86_64 Docker daemon.

```bash
cd test/aws/experiments/ssm_forwarding_557
declare -p DOCKER_LIMA >/dev/null 2>&1 || DOCKER_LIMA=(docker)
```

Create the container once.

```bash
"${DOCKER_LIMA[@]}" run -d --name ai-lab-ssm-557 python:3.12-slim-trixie sleep infinity &&
"${DOCKER_LIMA[@]}" exec ai-lab-ssm-557 sh -ec '
  apt-get update
  apt-get install -y --no-install-recommends ca-certificates openssh-client iproute2
  python -m pip install boto3==1.45.3 aws-ssm-bridge==0.6.0
'
```

Use a shell with temporary credentials exported by your MFA tool. Enter the test account ID
from the AWS Console.

```bash
read -r -p 'Expected 12-digit test account ID: ' POC_ACCOUNT
TARGET=(--expected-account "$POC_ACCOUNT" --region eu-central-1)
PROOF=(
  "${DOCKER_LIMA[@]}" exec -it
  --env AWS_ACCESS_KEY_ID
  --env AWS_SECRET_ACCESS_KEY
  --env AWS_SESSION_TOKEN
  --env AWS_CONFIG_FILE=/dev/null
  --env AWS_SHARED_CREDENTIALS_FILE=/dev/null
  --env AWS_EC2_METADATA_DISABLED=true
  ai-lab-ssm-557
  env -u AWS_PROFILE -u AWS_DEFAULT_PROFILE -u AWS_SECURITY_TOKEN
  python /tmp/ssm557-sftp.py
)
```

### 2. Run the clean experiment

The live runs used [revision `5af9c62`](https://github.com/exasol/ai-lab/blob/5af9c62d7fff02b8982c424ed0f95e29631642d6/test/aws/experiments/ssm_forwarding_557/prepare_ssm_poc.py)
with SHA-256 `cb92ef4eb7886a6c5a40e9e43c7db6a62ce0072b7b282765d129225e7a00e81e`.
The current script includes help and diagnostic changes verified offline.

```bash
"${DOCKER_LIMA[@]}" exec -i ai-lab-ssm-557 sh -ec '
  test ! -e "$HOME/.ai-lab-ssm-poc/state-eu-central-1.json" || {
    echo "STOP - previous run still has state"
    exit 1
  }
  command -v sftp || { echo "STOP - sftp missing"; exit 1; }
  cat > /tmp/ssm557-sftp.py
  echo "35a95874627e82feb182255b280c32204608623236ad1505cfa5ae62e90b68a8  /tmp/ssm557-sftp.py" | sha256sum -c -
' < ./prepare_ssm_poc.py &&
"${PROOF[@]}" all "${TARGET[@]}" --isolated-vpc --jupyter
```

Expect `/tmp/ssm557-sftp.py: OK`. The `all` command checks prerequisites, packages JupyterLab,
provisions the private network and instance, waits for SSM and host keys, then runs the
[traffic and shutdown checks](#live-aws-proof).

### 3. Check the result

Expect exit code 0 and zero failures. Confirm `active sessions: []` and save the IDs for cleanup.

```bash
"${PROOF[@]}" status "${TARGET[@]}"
```

To retry the traffic checks on the same instance, run `"${PROOF[@]}" smoke "${TARGET[@]}"`.

### 4. Verify the AWS resources

* **EC2** — Match the instance, profile, security group and system log fingerprints to `status`.
  Record the volume and network interface IDs.
* **Systems Manager** — Check node status, agent version, session history and regional KMS preferences.
* **CloudTrail** — Check the caller, target and document for `StartSession` and match each
  session to its `TerminateSession` event.

### 5. Reproduce the comparison

Run `compare` directly to reuse the instance. For a fresh instance as tested, complete step 6
and repeat step 2 with `prepare` in place of `all`.

```bash
"${DOCKER_LIMA[@]}" exec ai-lab-ssm-557 python -m pip install pyssm-client==0.2.1 &&
"${PROOF[@]}" compare "${TARGET[@]}"
```

Active sessions cause exit code 1. Run cleanup after every outcome.

### 6. Clean up and verify deletion

Use the same container, identity, account and Region.

```bash
"${PROOF[@]}" cleanup "${TARGET[@]}" &&
"${PROOF[@]}" status "${TARGET[@]}"
```

Expect `cleanup finished`, exit code 0 and `no state - nothing prepared`.
On failure, keep the state and key, resolve the reported error and retry `cleanup`.

Verify deletion against the saved IDs and the tag `exasol:experiment=ai-lab-557-ssm-forwarding`.

* **Session Manager** shows zero active sessions for the instance.
* **EC2** shows the instance terminated and its volume, network interface and key pair deleted.
* **CloudFormation** shows `DELETE_COMPLETE`. **VPC** confirms deletion of both endpoints,
  the subnet, security groups and VPC.
* **IAM** confirms role deletion. Check `DeleteInstanceProfile` in
  [CloudTrail in us-east-1](https://docs.aws.amazon.com/awscloudtrail/latest/userguide/cloudtrail-concepts.html#cloudtrail-concepts-global-service-events).

## Required permissions of the caller

These actions apply to the disposable experiment. See the [#558 caller policy proposal](#4-define-the-caller-policy)
for AI-Lab.

<details>
<summary>Experiment permissions by service</summary>

| Service | Operations used by the experiment |
|---|---|
| STS | `GetCallerIdentity` for the expected account check |
| SSM | `GetParameter` for the Ubuntu AMI, `DescribeInstanceInformation`, `DescribeSessions`, `StartSession`, `TerminateSession` |
| SSM Messages | [`OpenDataChannel`](https://docs.aws.amazon.com/systems-manager/latest/userguide/getting-started-restrict-access-quickstart.html) for the caller's sessions |
| EC2 | `RunInstances`, `TerminateInstances`, `DescribeInstances`, `DescribeImages`, `DescribeSubnets`, `DescribeSecurityGroups`, `GetConsoleOutput`, `CreateTags`, `DescribeTags`, `CreateKeyPair`, `DescribeKeyPairs`, `DeleteKeyPair` |
| IAM role | `CreateRole`, `TagRole`, `ListRoleTags`, `AttachRolePolicy`, `PassRole`, `DetachRolePolicy`, `DeleteRole` |
| IAM instance profile | `CreateInstanceProfile`, `TagInstanceProfile`, `ListInstanceProfileTags`, `GetInstanceProfile`, `AddRoleToInstanceProfile`, `RemoveRoleFromInstanceProfile`, `DeleteInstanceProfile` |
| CloudFormation | `CreateStack`, `DescribeStacks`, `DescribeStackEvents`, `DeleteStack`. The stack uses caller permissions to create, configure, tag and delete the network resources in step 6. |

Restarting a saved instance uses `ec2:StartInstances`. The existing-network path uses
`ec2:CreateSecurityGroup` and `ec2:DeleteSecurityGroup`. Default VPC discovery uses `ec2:DescribeVpcs`.

</details>
