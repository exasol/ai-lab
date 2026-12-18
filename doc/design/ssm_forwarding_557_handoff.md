# AI-Lab #557 · SSM port forwarding for SSH and JupyterLab

## Decision and acceptance criteria

**Prefer `aws-ssm-bridge` 0.6.0 for the standard AWS Systems Manager (SSM) port forwarding document.**
The experiment used its Python API to manage both tunnels in one process and close both
sessions on exit. `pyssm-client` 0.2.1 required manual session cleanup.

Before adoption, verify [port restrictions](#5-restrict-forwarding-to-the-two-ports), confirm
[platform support](#selection-rationale-and-compatibility) and assess the
[dependency advisories](#dependency-review). Revisit the scope if both clients fall short.

[Live results](#live-aws-proof) · [Package comparison](#comparison) · [Runbook](#reproduce-the-experiment) · [Cleanup](#6-clean-up-and-verify-deletion)

## Live AWS proof

On 2026-12-18, each client used a fresh private Ubuntu 24.04 `t3.small` in `eu-central-1`.
The Linux x86_64 container ran Python 3.12.16, glibc 2.41 and boto3 1.45.3.
Preflight confirmed that the AWS CLI and Session Manager plugin were absent.
The script recorded zero calls to either tool.

| Client | Result | Shutdown |
|---|---|---|
| `aws-ssm-bridge` 0.6.0 | `all` recorded **44 passed, 0 failed** | SIGINT and SIGTERM returned 0. A deliberate port conflict returned 2. Each case freed both ports and left zero active sessions. |
| `pyssm-client` 0.2.1 | `compare` recorded **18 passed, 1 failed** | Both processes released their ports on SIGINT. Two SSM sessions remained active after 90 seconds. |

### What both clients proved

* Each instance used private `ssm` and `ssmmessages` endpoints and one security group with
  zero inbound rules. `ss` confirmed that both listeners bound only to `127.0.0.1`.
  Local ports 10022 and 49494 forwarded to instance ports 22 and 49494 respectively.
* All three SSH host keys matched the EC2 console fingerprints. Five concurrent connections
  succeeded. OpenSSH rejected an unexpected key.
* SFTP sent 26 chunks of up to 2 MiB sequentially with 8 KiB writes and two outstanding
  requests. Each chunk and the complete archive passed SHA-256 verification.
* While SSH was active, the test loaded the authenticated JupyterLab page and created,
  read and deleted a Python kernel through the REST API.

### pyssm-client comparison and teardown

`cleanup` called `TerminateSession` for both pyssm sessions, removed the comparison resources
and exited 0. For the bridge run, `status` confirmed empty local state only. AWS resource
deletion remains unverified.

## Provisioning notes for #558

[Register each instance with SSM at boot](https://github.com/exasol/ai-lab/issues/558) and keep the
existing `Ec2SecurityGroup` rules until #561.

### 1. Attach the instance profile

Use [`ensure_role()` in the experiment](../../test/aws/experiments/ssm_forwarding_557/prepare_ssm_poc.py)
as a reference for [`ec2_cloudformation.jinja.yaml`](../../exasol/ds/sandbox/templates/ec2_cloudformation.jinja.yaml).

| Logical ID | CloudFormation change |
|---|---|
| `SsmInstanceRole` | Add an `AWS::IAM::Role` that trusts `ec2.amazonaws.com` for `sts:AssumeRole`. Attach [`AmazonSSMManagedInstanceCore`](https://docs.aws.amazon.com/systems-manager/latest/userguide/setup-instance-permissions.html). |
| `SsmInstanceProfile` | Add an [`AWS::IAM::InstanceProfile`](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-iam-instanceprofile.html) with `Roles: [!Ref SsmInstanceRole]`. |
| `EC2Instance` | Set `IamInstanceProfile: !Ref SsmInstanceProfile`. Encode the boot script in `UserData` with `Fn::Base64`. |

[`AwsAccess.upload_cloudformation_stack()`](../../exasol/ds/sandbox/lib/aws_access/aws_access.py)
already declares IAM capabilities. Limit the deployment identity’s [`iam:PassRole`](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_use_passrole.html)
to the EC2 role with `iam:PassedToService = ec2.amazonaws.com`.

### 2. Start the agent at boot

* Adapt `BOOTSTRAP` for each supported AMI. Install [SSM Agent 3.0.222.0 or later](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-prerequisites.html)
  and enable its service at boot. Start `snap.amazon-ssm-agent.amazon-ssm-agent.service` on Ubuntu snap images
  or `amazon-ssm-agent.service` for Debian packages.
* Verify DNS and HTTPS access to the [regional endpoints](https://docs.aws.amazon.com/systems-manager/latest/userguide/setup-create-vpc.html).
  For PrivateLink, enable private DNS and allow TCP/443 from the instance group to the
  `ssm` and `ssmmessages` endpoint group. Preserve outbound access for packages and images.
* Write agent status, endpoint probe results and SHA-256 host key fingerprints to the EC2 console.

### 3. Wait for SSM before Ansible

1. In `AwsAccess`, use `_get_aws_client("ssm")` and filter `describe_instance_information()`
   by `InstanceIds` as in `ssm_ping_status()`.
2. Add `wait_for_ssm_ready(aws_access, instance_id)`. Use the polling interval and timeout
   from `wait_for_boot()` to check for `PingStatus=Online` every 15 seconds for up to 300 seconds.
3. In [`run_setup_ec2.py`](../../exasol/ds/sandbox/lib/setup_ec2/run_setup_ec2.py) and
   [`run_create_vm()`](../../exasol/ds/sandbox/lib/run_create_vm.py), replace the fixed sleep after
   EC2 reaches `running` with this helper. In `_ec2_status_with_optional_dependencies()`,
   pass in `aws_access` and call the helper before the `installer is None` return.
4. Raise access errors immediately. On timeout, report elapsed time, last ping status and boot
   diagnostics. Propagate the error through `EC2StackLifecycleContextManager` for cleanup.

### 4. Define the caller policy

Provide [IAM policy examples](https://docs.aws.amazon.com/systems-manager/latest/userguide/getting-started-restrict-access-quickstart.html)
with separate statements for the instance and document.

| Action | Scope |
|---|---|
| `ssm:StartSession` on EC2 | Selected instance ARN or trusted tags `exasol:project=DataScienceSandbox` and `exa_ai_lab_id=<lab ID>`. Require [`ssm:SessionDocumentAccessCheck`](https://docs.aws.amazon.com/service-authorization/latest/reference/list_ssm.html). |
| `ssm:StartSession` on documents | Approved document ARN from step 5 only. |
| `ssmmessages:OpenDataChannel`, `ssm:TerminateSession` | Session ARNs in the account and Region with `ssm:resourceTag/aws:ssmmessages:session-id = ${aws:userid}`. |
| Readiness and diagnostics | `ssm:DescribeInstanceInformation` for registration and `ec2:GetConsoleOutput` on the target. |

Record who manages caller policies, instance roles and any [KMS](#kms-compatibility) keys.
Verify and document the [idle timeout](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-preferences-timeout.html)
and [maximum session duration](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-preferences-max-timeout.html).

### 5. Restrict forwarding to the two ports

The proof used [`AWS-StartPortForwardingSession`](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/documents.rs#L98-L132).
Test the following approach on a disposable stack to enforce the port list in AWS.

1. Define an [`AWS::SSM::Document`](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-ssm-document.html)
   with `DocumentType: Session`, [`schemaVersion: '1.0'` and `sessionType: Port`](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-schema.html).
   Set [`allowedValues: ["22", "49494"]`](https://docs.aws.amazon.com/systems-manager/latest/userguide/documents-syntax-data-elements-parameters.html)
   on the string parameter `portNumber`. Use a Jinja raw block to preserve `{{ portNumber }}`
   in `properties.portNumber`. Fix the destination to the target instance.
2. Check client support. Bridge 0.6.0 [infers the session type from the name](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/python/session.rs#L157-L186).
   It assigns `Port` only to names starting with `AWS-StartPortForwardingSession`.
   AWS [reserves the `AWS-` prefix](https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_CreateDocument.html).
   Custom names receive `StandardStream`, which the [forwarder rejects](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/port_forward.rs#L123-L138).
3. Test a published client with custom `Port` support. Give #559 the working version and
   document name. Request upstream support if needed.

### 6. Verify #558

| Check | Acceptance evidence |
|---|---|
| Template | Assert profile attachment in [deployment tests](../../test/unit/aws/test_deploy_ec2.py). Run [`cfn-lint`](../../test/unit/aws/test_lint_cloudformation_templates.py). Update the [LocalStack test](../../test/integration/aws/localstack_test.py) to assert logical IDs and types. |
| Readiness | Check registration before SSH and after reboot. Extend [lifecycle tests](../../test/unit/aws/test_run_lifecycle_for_ec2.py) to cover delayed registration, denied access, agent failure and endpoint timeout. |
| Authorization | As an IAM user and an assumed role, forward TCP/22 and TCP/49494. Record an AWS authorization or validation error for `StartSession` on TCP/8080, unrelated targets and other documents. Verify that only the session owner can terminate it under this policy. |
| Cleanup | Confirm zero active sessions and deletion of the stack, role and profile. |

## [#559](https://github.com/exasol/ai-lab/issues/559) Forwarding lifecycle

* Give callers a synchronous context manager. Run the bridge on a background event loop.
  Bind each loopback listener before starting its session. Enter once both forwards are ready.
* Use `asyncio.ensure_future()` for the Future returned by `forward()` in 0.6.0.
* Handle interruptions during startup and use. On every exit, stop listeners, terminate acquired
  sessions and join the thread. Bound retries and report sessions that need manual cleanup.
* After [credentials expire](#credentials-and-expiry), test the active tunnel and start a new session.

## [#560](https://github.com/exasol/ai-lab/issues/560) Ansible and interactive access

Keep the existing SSH user and key. For one target, set these variables in
[`Playbook.vars`](../../exasol/ds/sandbox/lib/setup_ec2/run_install_dependencies.py).
[Ansible runner wrapper 3.0.0](https://pypi.org/project/exasol-ansible-runner-wrapper/3.0.0/)
passes them as `extravars` to the whole playbook. Use per-host settings for multiple targets.

```yaml
ansible_host: 127.0.0.1
ansible_port: 10022
ansible_ssh_common_args: >-
  -o HostKeyAlias=ai-lab-<account>-<region>-<instance>
  -o UserKnownHostsFile=<dedicated-file>
  -o GlobalKnownHostsFile=/dev/null
  -o StrictHostKeyChecking=yes
```

Wait separately for the EC2 console fingerprints. SSM was online after 47 seconds, while the
fingerprints appeared after 78 and 94 seconds. Save only keys whose SHA-256 fingerprints match.
Set the private key and known-hosts files to mode `0600`. Use the same alias for manual SSH.
Print the SSH command and local Jupyter URL. Keep both tunnels open during use.

Test setup and password reset with the real playbooks. Parallel SSH uploads stalled in the proof.
Use the [tested SFTP settings](#what-both-clients-proved) for large transfers.

## [#561](https://github.com/exasol/ai-lab/issues/561) Rollout checks

* Verify empty IPv4 and IPv6 ingress rules on every instance security group for new and upgraded stacks.
  Confirm direct access is blocked and test Ansible, manual SSH and Jupyter through SSM.
  Run a notebook cell in the browser to exercise WebSockets.
* Use CloudTrail for caller identity and session events. Keep sanitized Ansible logs for task details.
  Terminate active sessions when revoking access.

## Comparison

| Feature | [aws-ssm-bridge 0.6.0](https://pypi.org/project/aws-ssm-bridge/0.6.0/) | [pyssm-client 0.2.1](https://pypi.org/project/pyssm-client/0.2.1/) |
|---|---|---|
| Distribution | Python ≥ 3.8, Rust core, MIT | Python ≥ 3.12, pure Python, Apache-2.0 |
| Dependencies | The Linux wheel bundles native libraries, including OpenSSL. | boto3 ≥ 1.34.0, click ≥ 8.1.0, websockets ≥ 15.0.1 |
| API | `SessionManager.start_port_forward()`, `PortForwarder.stop()` and `Session.terminate()` | One CLI process per port using the standard AWS document. |
| Maintenance at review | Beta, six releases, latest 2026-09-19. [Public source](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/python/session.rs#L86-L109), one maintainer. | Beta, four releases, latest 2026-12-15. Source in the wheel, repository URL absent from metadata. |

### Selection rationale and compatibility

[AI-Lab](../../pyproject.toml) uses Python 3.12. Its [system requirements](../user_guide/system-requirements.md)
specify x86_64. Choose the wheel for the [client machine](../user_guide/docker/prerequisites.md).
Both clients publish source distributions. A binary-only download check found a universal
pyssm wheel for all five [targets](https://github.com/exasol/ai-lab/issues/556).

| Platform | Bridge 0.6.0 installation |
|---|---|
| Linux x86_64 | `manylinux_2_39_x86_64` wheel, glibc ≥ 2.39 |
| macOS arm64 | `macosx_11_0_arm64` wheel |
| Windows x86_64 | `win_amd64` wheel. Verify signal handling on Windows. |
| Linux arm64 and macOS x86_64 | Source build with Rust ≥ 1.94.1. Build and runtime support remain unverified. |

### Dependency review

On 2026-12-18, PyPI listed zero active advisories for the clients and resolved Python dependencies.
The OSV database matched nine Rust packages in the bridge Linux wheel. Check which affected paths
the client uses, starting with certificate verification. Review bundled OpenSSL
(`libssl3t64` 3.0.13-0ubuntu3.15) separately. Verify fixes against the replacement wheel’s
software bill of materials.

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

### Credentials and expiry

Both AWS runs used temporary MFA credentials from the environment. Offline tests used synthetic
credentials and mock services.

| Offline test | Result |
|---|---|
| Named profile and conflicting environment keys | Both clients used the profile. The script clears inherited keys before the bridge reads `AWS_PROFILE`. |
| Assumed role with `credential_source = Environment` | Both used the mock STS role. The bridge adapter resolves credentials once per process through boto3. |
| Expired credentials at startup | Both exited 1 on `ExpiredTokenException`. The pyssm CLI echoed the mock secret in the error. The script filtered it. |
| Untrusted WebSocket certificate | Both rejected the certificate. The bridge requested session termination. |

### Transport and diagnostics

The [bridge](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/connection.rs#L103-L202)
validates the `wss` scheme and AWS messaging host, strips URL tokens and sends the token over
[native TLS](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/Cargo.toml#L78).
The pyssm client uses a bearer header, accepts `ws` and `wss` and logs the URL at debug level.
Require `wss` and certificate validation. Keep tokens in memory. Log only the operation, status and error code.

## KMS compatibility

Session Manager had **KMS encryption disabled** in `eu-central-1`. Both bridge sessions reported
`encrypted=False` for the additional KMS layer. TLS protected the data channel and SSH encrypted
its own traffic.

[SSM Agent 3.3.4793.0](https://github.com/aws/amazon-ssm-agent/blob/3.3.4793.0/agent/session/plugins/sessionplugin/sessionplugin.go#L110-L115)
skips the KMS handshake for `Port` sessions even with a configured key. For
[session types that use KMS](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-preferences-enable-encryption.html),
the bridge implements the handshake and pyssm rejects it.

Source review covers the KMS-enabled case. For live validation, use a sandbox with KMS already
enabled. If policy requires KMS on `Port` sessions, resolve that constraint with the account owner.

## Reproduce the experiment

Run [`prepare_ssm_poc.py`](../../test/aws/experiments/ssm_forwarding_557/prepare_ssm_poc.py)
in a test account with the [experiment permissions](#required-permissions-of-the-caller).
**EC2, storage and two [interface endpoints](https://aws.amazon.com/privatelink/pricing/) incur charges.**
Use one run per Region. Keep the container through [cleanup](#6-clean-up-and-verify-deletion).
It holds the resource IDs, private key and JupyterLab bundle in `~/.ai-lab-ssm-poc` (mode `0700`).

### 1. Prepare the proof container

Start in Bash at the repository root with a Linux x86_64 Docker daemon.
Use the existing `DOCKER_LIMA` array or the default Docker connection.

```bash
cd test/aws/experiments/ssm_forwarding_557
declare -p DOCKER_LIMA >/dev/null 2>&1 || DOCKER_LIMA=(docker)
```

For a new container, run this block once.

```bash
"${DOCKER_LIMA[@]}" run -d --name ai-lab-ssm-557 python:3.12-slim-trixie sleep infinity &&
"${DOCKER_LIMA[@]}" exec ai-lab-ssm-557 sh -ec '
  apt-get update
  apt-get install -y --no-install-recommends ca-certificates openssh-client iproute2
  python -m pip install boto3==1.45.3 aws-ssm-bridge==0.6.0
'
```

Use a shell with temporary credentials exported by your MFA tool. Enter the test account ID
from the AWS Console. Docker passes the variables by name to the proof process.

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

In the same shell, copy and verify the current script. The [live runs](#live-aws-proof) used
[revision `5af9c62`](https://github.com/exasol/ai-lab/blob/5af9c62d7fff02b8982c424ed0f95e29631642d6/test/aws/experiments/ssm_forwarding_557/prepare_ssm_poc.py)
with SHA-256 `cb92ef4eb7886a6c5a40e9e43c7db6a62ce0072b7b282765d129225e7a00e81e`.
The current revision updates help and filters diagnostics. It was checked offline.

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

Expect `/tmp/ssm557-sftp.py: OK`. The `all` command runs three stages.

1. `preflight` checks tools, ports and caller account.
2. `prepare` packages JupyterLab, creates the private network, role, profile and key pair,
   launches EC2 and waits for SSM and SSH fingerprints.
3. `smoke` runs the [traffic and shutdown checks](#live-aws-proof).

### 3. Check the result

Expect `all` to exit 0 with zero failures. Check `status` for `active sessions: []` and save
the resource IDs for cleanup.

```bash
"${PROOF[@]}" status "${TARGET[@]}"
```

To retry the traffic checks on the prepared instance, run `"${PROOF[@]}" smoke "${TARGET[@]}"`.
The script reuses verified chunks. For stack errors, check **CloudFormation → Stacks → Events**.

### 4. Verify the AWS resources

| AWS Console | Check |
|---|---|
| EC2 → Instances | Match the instance, profile and security group to `status`. Compare host fingerprints with the system log. Record volume and network interface IDs. |
| Systems Manager → Fleet Manager | Confirm the node is online and record its agent version. |
| Systems Manager → Session Manager | Check session history and regional KMS preferences. |
| CloudTrail → Event history | Match `StartSession` and `TerminateSession` to the principal, target and time. Check the document and bridge reason `ai-lab #557 ssm poc`. |

### 5. Reproduce the comparison

For a fresh instance as tested, complete step 6 and repeat step 2 with `prepare` in place
of `all`. To reuse the prepared instance, run the comparison directly.

```bash
"${DOCKER_LIMA[@]}" exec ai-lab-ssm-557 python -m pip install pyssm-client==0.2.1 &&
"${PROOF[@]}" compare "${TARGET[@]}"
```

The comparison exits 1 if sessions remain active. Run step 6 after every outcome.

### 6. Clean up and verify deletion

Stop any manual forwards. Use the same container, test identity, account and Region.

```bash
"${PROOF[@]}" cleanup "${TARGET[@]}" &&
"${PROOF[@]}" status "${TARGET[@]}"
```

Expect `cleanup finished`, exit code 0 and `no state - nothing prepared`. On failure, keep
the state and key, resolve the reported error and retry `cleanup`.

Verify deletion against the saved IDs and the tag `exasol:experiment=ai-lab-557-ssm-forwarding`.

* **Session Manager** shows zero active sessions for the instance.
* **EC2** shows the instance terminated and its volume, network interface and key pair deleted.
* **CloudFormation** shows `DELETE_COMPLETE`. **VPC** confirms deletion of both endpoints,
  the subnet, security groups and VPC.
* **IAM** confirms role deletion. Check `DeleteInstanceProfile` in
  [CloudTrail in us-east-1](https://docs.aws.amazon.com/awscloudtrail/latest/userguide/cloudtrail-concepts.html#cloudtrail-concepts-global-service-events).

## Required permissions of the caller

Limit these permissions to the experiment. See [#558](#4-define-the-caller-policy) for the AI-Lab caller policy.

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
