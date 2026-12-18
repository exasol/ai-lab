# AI-Lab #557 · SSM port forwarding for SSH and JupyterLab

## Decision and acceptance criteria

**Prefer `aws-ssm-bridge` 0.6.0 for the standard AWS Systems Manager (SSM) port forwarding document.**
The experiment used its Python API to manage both tunnels in one process and close both
sessions on exit. `pyssm-client` 0.2.1 required manual session cleanup.

Before adopting the bridge, verify [port restrictions](#provisioning-notes-for-558),
confirm [wheel availability](#selection-rationale-and-compatibility) for the machines that run
the client and [review the bundled libraries](#dependency-review). If these requirements rule
out both packages, revisit the scope with the team.

[Live results](#live-aws-proof) · [Package comparison](#comparison) · [Runbook](#reproduce-the-experiment) · [Cleanup](#6-clean-up-and-verify-deletion)

## Live AWS proof

On 2026-12-18, each client ran against a fresh private Ubuntu 24.04 `t3.small` in `eu-central-1`.
The same Linux x86_64 container ran Python 3.12.16, glibc 2.41 and boto3 1.45.3.
Preflight confirmed the AWS CLI and Session Manager plugin were absent. The process guard
recorded zero calls to either tool.

| Client | Result | Shutdown |
|---|---|---|
| `aws-ssm-bridge` 0.6.0 | `all` reported **44 passed, 0 failed** | SIGINT and SIGTERM each produced exit code 0. A deliberate conflict on port 49494 produced exit code 2. Each case left both ports free and zero active sessions. |
| `pyssm-client` 0.2.1 | `prepare` passed all 6 checks. `compare` reported **18 passed, 1 failed** and exited 1. | Both processes exited 0 on SIGINT and released their ports. `DescribeSessions` still listed two active sessions after 90 seconds. |

### What both clients proved

| Check | Evidence |
|---|---|
| Network | Each instance had private IPv4 only and one security group with zero inbound rules. The agent reached Systems Manager through private `ssm` and `ssmmessages` endpoints. |
| Concurrent sessions | `ss` confirmed loopback-only listeners. `127.0.0.1:10022` forwarded to TCP/22 and `127.0.0.1:49494` to TCP/49494 on the same instance. |
| SSH | All three scanned host keys matched the EC2 console fingerprints. Five concurrent connections succeeded. OpenSSH rejected an unexpected key. |
| File transfer | SFTP sent 26 chunks of up to 2 MiB, one at a time, using 8 KiB writes and two outstanding requests. SHA-256 checks passed for each chunk and the full archive. |
| JupyterLab | Authenticated requests to `/api/status` and `/lab` succeeded. The test created, read and deleted a Python kernel through `/api/kernels` while SSH was active. |

### pyssm-client comparison and teardown

The pyssm CLI closes the data channel in `session/session.py`. Ending the session in AWS
requires a separate `TerminateSession` call. The script's `cleanup` command ended both sessions,
removed the comparison resources and exited 0.

For the bridge run, a later `status` showed empty local state. AWS resource deletion remains unverified.

## Provisioning notes for #558

### Enforce the allowed ports

The proof used [`AWS-StartPortForwardingSession`](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/documents.rs#L98-L132).
[Issue #558](https://github.com/exasol/ai-lab/issues/558) requires enforcement on the AWS side.
Allow forwarding only to TCP/22 and TCP/49494 on the selected instance. Test both ports, then request
port 8080. Require an explicit authorization or document validation error from AWS.
A TCP refusal only shows that the connection failed.

**Custom document limitation.** The bridge's [Python binding](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/python/session.rs#L157-L186)
assigns the `Port` type only to document names beginning with `AWS-StartPortForwardingSession`.
AWS [reserves the `AWS-` prefix](https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_CreateDocument.html).
The binding classifies a customer document as `StandardStream`, which the
[forwarder rejects](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/port_forward.rs#L123-L138).
If enforcement requires a custom document, verify explicit support in a newer binding or another
published client before starting #559.

### Prepare the instance

1. Attach an approved instance profile in the [EC2 template](../../exasol/ds/sandbox/templates/ec2_cloudformation.jinja.yaml).
   The proof used `AmazonSSMManagedInstanceCore`, IMDSv2 and `AssociatePublicIpAddress=False`.
   Retry temporary IAM propagation errors with a time limit. Verify that SSM Agent starts at
   boot on each supported AMI.
2. Check private DNS and HTTPS connectivity to the [regional endpoints](https://docs.aws.amazon.com/systems-manager/latest/userguide/setup-create-vpc.html).
   The test VPC allowed TCP/443 from the instance group to a separate endpoint group.
   Production also needs outbound access for packages and images.
3. In the [EC2 setup flow](../../exasol/ds/sandbox/lib/setup_ec2/run_setup_ec2.py), wait for
   `DescribeInstanceInformation` to report `Online` for the target and for EC2 to publish SSH
   fingerprints. The script polls every 15 seconds for up to 300 seconds. Both nodes were online
   at 47 seconds. Fingerprints appeared at 78 and 94 seconds. On timeout, report the last agent
   status, endpoint probes and fingerprint count before exiting.

### Assign permissions

| Identity | Scope |
|---|---|
| Deployment role | Limit [`iam:PassRole`](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_use_passrole.html) to the approved EC2 role. Assign responsibility for managing the role and profile. |
| Developer or CI caller | Scope `ssm:StartSession` to approved targets and the approved document. Limit data channels and termination to the caller's sessions. Test these boundaries with IAM users and assumed roles. |
| Account owner | Document IAM and KMS ownership. Verify the [idle timeout](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-preferences-timeout.html) and [maximum duration](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-preferences-max-timeout.html). |

## [#559](https://github.com/exasol/ai-lab/issues/559) Forwarding lifecycle

* Expose both forwards through one synchronous context manager. Run the bridge's async API on
  a dedicated event loop in a background thread. Enter the context when both sessions are ready.
* Bind each loopback listener before starting its session. The Python binding returns a Future
  from `forward()`. Schedule it with `asyncio.ensure_future()`.
* Handle interruption during startup and active use. On every exit, stop listeners, terminate
  each acquired session and join the thread. Limit retries for network failures and throttling.
  Report any session that still needs cleanup with the original identity.
* Test an established tunnel across credential expiry, then open a new session. Compare the
  results with the [offline checks](#credentials-and-expiry).

## [#560](https://github.com/exasol/ai-lab/issues/560) Ansible and interactive access

[Ansible runner wrapper 3.0.0](https://pypi.org/project/exasol-ansible-runner-wrapper/3.0.0/)
renders a host name and an optional private key path. Keep the existing SSH user and key.
For a single target, give the inventory host a unique name and set the variables below in
[`Playbook.vars`](../../exasol/ds/sandbox/lib/setup_ec2/run_install_dependencies.py).
The wrapper passes them to Ansible as `extravars` for the whole playbook. Use per-host
settings for multiple targets.

```yaml
ansible_host: 127.0.0.1
ansible_port: 10022
ansible_ssh_common_args: >-
  -o HostKeyAlias=ai-lab-<account>-<region>-<instance>
  -o UserKnownHostsFile=<dedicated-file>
  -o GlobalKnownHostsFile=/dev/null
  -o StrictHostKeyChecking=yes
```

Enroll only keys whose SHA-256 fingerprints match the target's EC2 console output.
Protect the key and known-hosts files with mode `0600`. Use the same host identity for
Ansible and manual SSH. Print the SSH command and local Jupyter URL. Keep both forwards
open while the user works.

Test setup and password reset with the real playbooks. Earlier parallel SSH uploads stalled
even though short commands succeeded. Use the [verified SFTP settings](#what-both-clients-proved)
as a starting point for sustained transfers.

## [#561](https://github.com/exasol/ai-lab/issues/561) Rollout checks

* Keep the IPv4 and IPv6 inbound rule sets empty on every security group attached to the instance.
  Test new and upgraded stacks. Verify that the groups block direct external access to SSH and
  Jupyter while Ansible, manual SSH and Jupyter work through SSM.
* Run a notebook cell in the browser to cover WebSocket traffic beyond the REST checks.
* Use CloudTrail for session API events and caller identity. Keep sanitized Ansible logs for
  task details because Session Manager records only metadata for SSH and port forwarding.
* Terminate active sessions when revoking access.

## Comparison

| Feature | [aws-ssm-bridge 0.6.0](https://pypi.org/project/aws-ssm-bridge/0.6.0/) | [pyssm-client 0.2.1](https://pypi.org/project/pyssm-client/0.2.1/) |
|---|---|---|
| Distribution | Python ≥ 3.8, Rust core, MIT | Python ≥ 3.12, pure Python, Apache-2.0 |
| Dependencies | The Linux wheel bundles native libraries, including OpenSSL. | boto3 ≥ 1.34.0, click ≥ 8.1.0, websockets ≥ 15.0.1 |
| API | `SessionManager.start_port_forward()`, `PortForwarder.stop()` and `Session.terminate()` | One CLI process per port. The CLI handles signals and uses the standard document for local forwarding. |
| Maintenance at review | Beta, six releases, latest 2026-09-19. [Public source](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/python/session.rs#L86-L109), one maintainer. | Beta, four releases, latest 2026-12-15. The wheel contains the source. Its metadata omits the repository URL. |

### Selection rationale and compatibility

[AI-Lab uses Python 3.12](../../pyproject.toml). The [system requirements](../user_guide/system-requirements.md)
specify x86_64. [Docker clients](../user_guide/docker/prerequisites.md) can run on Linux, macOS
or Windows. Choose the wheel for the machine that runs the forwarding process.

The `pip download --only-binary=:all: --no-deps` check found a universal pyssm wheel
for all five Python 3.12 targets in [#556](https://github.com/exasol/ai-lab/issues/556).

| Target | Bridge installation |
|---|---|
| Linux x86_64 | `manylinux_2_39_x86_64` wheel, glibc ≥ 2.39 |
| macOS arm64 | `macosx_11_0_arm64` wheel |
| Windows x86_64 | `win_amd64` wheel |
| Linux arm64 and macOS x86_64 | Source build requiring Rust ≥ 1.94.1. Build and runtime support remain unverified. |

Both packages publish source distributions. Verify signal handling separately for Windows deployments.

### Dependency review

On 2026-12-18, PyPI listed zero active advisories for either client or its resolved Python
dependencies. The Open Source Vulnerabilities database matched nine Rust packages in the
bridge Linux wheel. Check which affected code paths the client uses, starting with AWS SDK
certificate verification. Review the bundled OpenSSL package (`libssl3t64` 3.0.13-0ubuntu3.15)
separately. Verify fixes in the replacement wheel's software bill of materials.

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

Both AWS runs used temporary MFA credentials from the environment. The following checks used
the published clients with synthetic credentials and mock services on an isolated loopback network.

| Case | Result |
|---|---|
| Named profile and conflicting environment keys | Both clients signed requests with the profile key. The script clears inherited keys before the bridge reads `AWS_PROFILE`. |
| Assumed role with `credential_source = Environment` | Both used the role identity returned by mock STS. The bridge adapter uses boto3 to resolve the role once per process. Its credentials stay fixed until exit. |
| Expired credentials at startup | Both returned 1 on `ExpiredTokenException`. The raw pyssm CLI echoed the mock error, including the test secret. The script filtered it. |
| Untrusted WebSocket certificate | Both clients rejected the certificate. The bridge also requested session termination. |

### Transport and diagnostics

The [bridge](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/connection.rs#L103-L202)
checks the `wss` scheme and AWS messaging host, strips URL token parameters and sends the token
in the channel-open message over [native TLS](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/Cargo.toml#L78).
The pyssm client sends a bearer header, accepts both `ws` and `wss` URLs and logs the URL at debug level.
Require `wss` and certificate validation. Keep tokens in memory and limit diagnostics to the
operation, status and error code.

## KMS compatibility

Session Manager preferences in `eu-central-1` showed **KMS encryption disabled** between runs.
Both bridge sessions reported `encrypted=False` for the additional KMS layer. TLS protected
the data channel and SSH encrypted its own traffic.

[SSM Agent 3.3.4793.0](https://github.com/aws/amazon-ssm-agent/blob/3.3.4793.0/agent/session/plugins/sessionplugin/sessionplugin.go#L110-L115)
skips the KMS handshake for `Port` sessions even with a key configured. The bridge implements
the handshake and pyssm rejects it. This difference applies to other session types.
[AWS lists the supported types](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-preferences-enable-encryption.html).

Evidence for the KMS-enabled case in #556 comes from source review. For live validation, use a sandbox
where KMS is already enabled. Keep shared preferences unchanged. If policy requires KMS on
`Port` itself, resolve that constraint with the account owner before adoption.

## Reproduce the experiment

Use [`prepare_ssm_poc.py`](../../test/aws/experiments/ssm_forwarding_557/prepare_ssm_poc.py)
in a test account with the [experiment permissions](#required-permissions-of-the-caller).
**EC2, storage and two [interface endpoints](https://aws.amazon.com/privatelink/pricing/) incur charges.**
Keep the container until [cleanup](#6-clean-up-and-verify-deletion) succeeds. It stores resource
IDs, the private key and the JupyterLab bundle in `~/.ai-lab-ssm-poc` (mode `0700`).
Use one run per Region.

### 1. Prepare the proof container

Start in Bash at the repository root with a working Linux x86_64 Docker daemon.
The commands use your existing `DOCKER_LIMA` array or the default Docker connection.

```bash
cd test/aws/experiments/ssm_forwarding_557
declare -p DOCKER_LIMA >/dev/null 2>&1 || DOCKER_LIMA=(docker)
```

Run the next block only when creating a new `ai-lab-ssm-557` container.

```bash
"${DOCKER_LIMA[@]}" run -d --name ai-lab-ssm-557 python:3.12-slim-trixie sleep infinity &&
"${DOCKER_LIMA[@]}" exec ai-lab-ssm-557 sh -ec '
  apt-get update
  apt-get install -y --no-install-recommends ca-certificates openssh-client iproute2
  python -m pip install boto3==1.45.3 aws-ssm-bridge==0.6.0
'
```

Use a host shell where your MFA tool has exported temporary credentials. Enter the test account
ID from the AWS Console. The array passes the three variables by name to the proof process only.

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

Run the following block in the same shell. It checks for saved state, copies the script and
verifies the copy before launch. The [live runs](#live-aws-proof) used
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

1. `preflight` checks the tools, ports and caller account.
2. `prepare` packages JupyterLab locally, creates the private network, IAM role, instance
   profile and SSH key pair, then launches EC2 and waits for SSM and host fingerprints.
3. `smoke` starts the forwards and runs the [traffic and shutdown checks](#live-aws-proof).

### 3. Check the result

Check that `all` exits 0 and the summary shows zero failures. Confirm `active sessions: []`
and save the resource IDs privately for cleanup.

```bash
"${PROOF[@]}" status "${TARGET[@]}"
```

* **Retry a failed smoke test.** With the prepared instance online, run
  `"${PROOF[@]}" smoke "${TARGET[@]}"`. The script reuses verified chunks.
* **Check SSH manually.** Run `"${PROOF[@]}" forward "${TARGET[@]}"`. After `READY`, run
  the SSH command from `status` in a second shell inside the container. Stop forwarding with Ctrl-C.
* **Diagnose a stack failure.** Inspect **CloudFormation → Stacks → Events**.

### 4. Verify the AWS resources

| AWS Console | What to check |
|---|---|
| EC2 → Instances | Match the instance, profile and security group to `status`. Record the volume and network interface IDs. Compare the system log's host fingerprints with the saved fingerprints. |
| Systems Manager → Fleet Manager | Check that the node is online and record its agent version. |
| Systems Manager → Session Manager | Check session history and read the Region's KMS preferences. |
| CloudTrail → Event history | Match `StartSession` and `TerminateSession` to the principal, target and time. Check the document name and the bridge reason `ai-lab #557 ssm poc`. |

### 5. Reproduce the comparison

Choose the target before running `compare`.

* **Existing instance.** Continue with the instance from step 2 to reuse the verified upload.
* **Fresh instance as tested.** Complete step 6, then repeat step 2 with `prepare` in place of `all`.

```bash
"${DOCKER_LIMA[@]}" exec ai-lab-ssm-557 python -m pip install pyssm-client==0.2.1 &&
"${PROOF[@]}" compare "${TARGET[@]}"
```

The comparison exits 1 if sessions remain active. Run step 6 after both success and failure.

### 6. Clean up and verify deletion

Stop any manual forwards. Use the same container, test identity, account and Region.

```bash
"${PROOF[@]}" cleanup "${TARGET[@]}" &&
"${PROOF[@]}" status "${TARGET[@]}"
```

Expect `cleanup finished`, exit code 0 and `no state - nothing prepared`. On failure, keep
the state and key, resolve the reported error and retry `cleanup`.

Verify deletion against the saved IDs. Match any remaining resources by owner, run time and
the tag `exasol:experiment=ai-lab-557-ssm-forwarding` before removing them.

* **Session Manager** shows zero active sessions for the instance.
* **EC2** shows the instance terminated and the volume, network interface and key pair deleted.
* **CloudFormation** shows `DELETE_COMPLETE`. **VPC** confirms deletion of both endpoints,
  the subnet, security groups and VPC.
* **IAM** confirms role deletion. Check the `DeleteInstanceProfile` event in
  [CloudTrail in us-east-1](https://docs.aws.amazon.com/awscloudtrail/latest/userguide/cloudtrail-concepts.html#cloudtrail-concepts-global-service-events).

## Required permissions of the caller

Limit the following actions to disposable resources. See [#558](#assign-permissions) for production permissions.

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
