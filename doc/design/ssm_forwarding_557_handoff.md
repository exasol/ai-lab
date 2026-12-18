# AI-Lab #557 handoff and SSM forwarding experiment

| | |
|---|---|
| Issue | [#557](https://github.com/exasol/ai-lab/issues/557) (part of [#556](https://github.com/exasol/ai-lab/issues/556), epic PI-7800) |
| Branch / PR | `skyglass/feature/558-provision-ec2-for-ssm` / [#562](https://github.com/exasol/ai-lab/pull/562) |
| Status | **aws-ssm-bridge 0.6.0 passed the live AWS proof.** All 44 checks passed. Package selection remains preliminary. |
| Date | 2026-12-18 |

[Reproduce the experiment](#reproduce-the-experiment) · [Proof results](#live-aws-proof) ·
[Package comparison](#comparison) · [Inputs for #558](#provisioning-notes-for-558) ·
[Cleanup](#6-clean-up-and-verify-deletion)

## Decision and acceptance criteria

**Keep aws-ssm-bridge 0.6.0 as the leading candidate.** The published Python wheel passed the
[clean AWS run](#live-aws-proof) with real SSH and JupyterLab. Its library API can run both forwards
in one process. A potential blocker for [#558](#provisioning-notes-for-558) is the Python binding's
handling of account-owned forwarding documents.

| [#557](https://github.com/exasol/ai-lab/issues/557) criterion | Status | Evidence or remaining work |
|---|---|---|
| Package comparison and rationale | Partial | [Versions, artifacts, licenses and security review](#comparison) are recorded. Confirm required developer platforms, compare pyssm-client on the same workload and decide whether the intended document works. |
| Concurrent SSH and Jupyter without AWS tools | Passed | Python 3.12.16, both forwards active, authenticated JupyterLab and Python kernel API with concurrent verified SSH. Neither executable was installed or called. |
| KMS compatibility with required account settings | Partial | Both port sessions reported `encrypted=False`. [Confirm the applicable requirement](#kms-compatibility) for the account and Region. |
| Loopback binding and cleanup | Passed | Both listeners were loopback-only. SIGINT, SIGTERM and a second-port conflict left no listeners or active sessions. |
| Credential providers, expiry and TLS | Partial | Temporary environment credentials worked. Test named profiles, assumed roles and expiry. Source review found no TLS override in the tested path. Negative certificate and diagnostic checks remain open. |
| If neither package passes | Conditional | Document the blocker on #557 and revisit scope before implementation. Do not start a custom Session Manager protocol. |

## Live AWS proof

On 2026-12-18 the operator ran the [experiment](#reproduce-the-experiment)
with a fresh private Ubuntu 24.04 `t3.small` in `eu-central-1`. Inside the container the effective command was
`python /tmp/ssm557-sftp.py all --expected-account <test-account-id> --region eu-central-1 --isolated-vpc --jupyter`.
The summary reported **44 passed, 0 failed**. The Linux x86_64 container used Python 3.12.16,
glibc 2.41, boto3 1.45.3 and aws-ssm-bridge 0.6.0. The AWS CLI and Session Manager plugin were
absent. Before provisioning, the container verified the SHA-256 digest of the
[tested script](https://github.com/exasol/ai-lab/blob/5af9c62d7fff02b8982c424ed0f95e29631642d6/test/aws/experiments/ssm_forwarding_557/prepare_ssm_poc.py)
(`cb92ef4eb7886a6c5a40e9e43c7db6a62ce0072b7b282765d129225e7a00e81e`).

| Check | Observed result |
|---|---|
| Network and readiness | No public IPv4 address. The only instance security group had zero inbound rules. SSM was online by 47 seconds. At 78 seconds both endpoint TLS probes had passed and three host-key fingerprints were available. |
| Concurrent forwards | Both listeners bound exclusively to `127.0.0.1`. Port 10022 forwarded to SSH on 22 and 49494 forwarded to JupyterLab on 49494. Both sessions reported `encrypted=False` for additional KMS encryption. One reported agent version 3.3.4793.0. |
| SSH identity | All three scanned keys matched the EC2 console fingerprints. SSH with a per-instance `HostKeyAlias` and five concurrent connections succeeded. OpenSSH rejected an unexpected key. |
| SFTP upload | All 26 chunks transferred sequentially with 8 KiB writes. The script verified the chunk and archive checksums and extracted the bundle. |
| JupyterLab | The authenticated Lab page loaded. The test created, read and deleted a Python kernel while SSH was active. The server's SSH process exited with code 0. |
| Tunnel cleanup | SIGINT and SIGTERM each produced exit code 0. The deliberate second-port conflict produced exit code 2 as expected. The final checks found both ports free and no active SSM sessions. |

The log ends before teardown. The separate `cleanup` result and
AWS resource deletion remain to be confirmed. Production Ansible integration belongs to #560.

`all` ran `preflight`, `prepare` and `smoke`. The forwarding child bound each listener, opened
a session with `SessionManager.start_port_forward` and waited for readiness. The parent checked
`ss`, verified SSH host identity, then installed the local Jupyter bundle over that same SSH forward.
It authenticated `GET /api/status` and `GET /lab` on the second forward. It created a kernel with
`POST /api/kernels`, checked its ID and name with `GET /api/kernels/{id}` alongside SSH `true` and
deleted it with `DELETE /api/kernels/{id}`. This exercised the REST lifecycle. Notebook cell execution
over WebSockets was outside this run.

Separate offline checks used synthetic AWS responses for provisioning, rollback, retry and deletion,
and simulated bridge clients for startup interruption and partial failure. A local OpenSSH SFTP
server exercised retry, resume and replacement of a corrupt chunk. The local JupyterLab test passed
with JupyterLab 4.7.0 and ipykernel 7.4.0. The live log did not record those two package versions.

### Lessons from the failed runs

* The initial `RunInstances` request hit an explicit Organizations deny on the network interface.
  A launch with public IPv4 explicitly disabled succeeded. The exact deny condition is unknown.
* The private default-subnet launch reached EC2 `running` but timed out after 600 seconds waiting for
  SSM. The cause was unresolved. A fresh isolated network with private endpoints worked.
* Three isolated runs each passed 40 checks and failed the Jupyter check. The first timeout had no
  stage detail. Two later logs identified the parallel SSH uploads. The first three 2 MiB chunks
  timed out after 90 seconds and a retry exited 255. Short SSH commands had passed.
* The successful run verified the container copy, then used sequential SFTP with 8 KiB writes.
  Preserve the digest check. Updating the checkout alone leaves an earlier container copy unchanged.
  The evidence establishes a working upload configuration without isolating the cause of the earlier
  stalls. Test sustained transfers with Ansible's chosen transfer method during #560.

## Comparison

The artifact review used the published [pyssm-client 0.2.1](https://pypi.org/project/pyssm-client/0.2.1/)
and [aws-ssm-bridge 0.6.0](https://pypi.org/project/aws-ssm-bridge/0.6.0/) packages, their metadata,
license files, Python sources or type stubs, and the bridge's tagged Rust source.

| Criterion | pyssm-client 0.2.1 | aws-ssm-bridge 0.6.0 |
|---|---|---|
| Live AWS proof | Pending | 44 checks passed, including concurrent SSH and JupyterLab, sequential SFTP and tunnel cleanup |
| License | Apache-2.0, license included in wheel | MIT, license included in wheel |
| Python | `>=3.12` | `>=3.8`, abi3 wheels (works with 3.12) |
| Implementation | Pure Python, boto3 >=1.34.0, click >=8.1.0, websockets >=15.0.1 | Rust core with Python bindings. The inspected Linux wheel bundles OpenSSL and a CycloneDX SBOM. No Python dependencies. |
| Artifacts | `py3-none-any` wheel and sdist | `manylinux_2_39_x86_64`, `macosx_11_0_arm64`, `win_amd64` wheels and sdist (needs Rust >= 1.94.1) |
| **Client handling of KMS negotiation when requested by the agent** | Rejects the request in `communicator/message_handlers.py` | Implements the handshake and reports its result via `Session.is_encrypted` |
| Port forwarding API | `SessionManagerPlugin.run_port_forward_session()` in `cli/coordinator.py` installs signal handlers and runs one listener per CLI process | `SessionManager.start_port_forward`, `PortForwarder.bind`, `forward`, `stop`, `Session.terminate` and async context managers |
| Concurrent connections | via smux | smux-multiplexed, `max_connections` per forwarder (default 100) |
| Bind address | `127.0.0.1` fixed in `cli/port_forward.py` | Caller selects `127.0.0.1` in `PortForwarder.bind` |
| Session document | The 0.2.1 `port-forward` command selects `AWS-StartPortForwardingSession` for the local target. It exposes no custom document option. | `start_port_forward` uses `AWS-StartPortForwardingSession`. [Custom document names can fail the session type check](#provisioning-notes-for-558). |
| AWS credentials | The 0.2.1 CLI accepts `--profile` and passes it to boto3. | Rust AWS SDK default chain. The Python API has no profile parameter. Verify profile selection and assumed roles in live runs. |
| Audit | – | `reason` is passed to StartSession (recorded in CloudTrail) |
| Errors | Generic CLI failures | Distinct AWS, protocol, transport, closure, crypto and timeout exceptions |
| Logging | Python logging | `configure_logging(level)` writes to stderr. Check debug output for sensitive values. |
| Releases | 0.1.0 (2025-09), 0.1.1 (2025-09), 0.2.0 (2026-03), **0.2.1 uploaded 2026-12-15 21:32 UTC** | 6 releases 0.1.0–0.6.0, last 2026-09-19 |
| Maintenance / provenance | Beta. Wheel metadata includes an author email but no source repository URL. The wheel contains readable Python source. | Beta. Public repository created 2026-01, single maintainer at review time. Review native dependencies in the bundled SBOM on upgrades. |

### Selection rationale and compatibility

* The bridge offers async bind, forward, stop and terminate operations in one library. pyssm-client's
  forwarding CLI owns signal handling and needs one process per listener. The bridge's public source,
  typed exceptions and SBOM make upgrades easier to review. Keep the version pinned until the
  remaining checks pass. Both projects declare beta status.
* [AI-Lab's Python constraint](../../pyproject.toml) is 3.12. The [system requirements](../user_guide/system-requirements.md)
  specify x86_64. The [Docker client scenarios](../user_guide/docker/prerequisites.md) cover Linux,
  Windows and macOS with a Linux daemon. The [developer setup](../developer_guide/dev-requirements-and-setup.md)
  does not specify native support for each OS and CPU combination. Confirm where the forwarding
  process must run. The proof covers Linux x86_64 with glibc 2.41. The bridge has no native wheel
  for macOS x86_64, Linux arm64 or Linux x86_64 with glibc below 2.39. A source build and the
  Windows signal-handling path remain untested. A platform's wheel alone cannot establish that this
  Linux-specific proof harness runs there.
* Keep the bundled license texts with the artifact review. Review third-party notices for the bridge's
  native libraries before redistributing binaries. No production dependency was added.

### Transport and diagnostics

* The [bridge connection code](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/connection.rs#L103-L202)
  checks the secure WebSocket scheme and AWS messaging host under the default policy, strips token
  parameters and sends the session token in the channel-open message. Its
  [WebSocket connection](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/connection.rs#L408-L435)
  uses [native TLS](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/Cargo.toml#L78).
* In pyssm-client 0.2.1, `communicator/websocket_channel.py` passes a bearer token in a header,
  logs the stream URL at debug level and leaves [WebSocket TLS defaults](https://websockets.readthedocs.io/en/stable/reference/asyncio/client.html)
  in place for `wss://`. Its URL validation also permits `ws://`. Check that the selected integration
  rejects insecure schemes. The experiment consumes the comparison child's readiness message and
  suppresses its other output.
* The instance's `TLS-ok` markers cover outbound endpoint probes. They cannot establish client-side
  certificate rejection. Use synthetic invalid certificates and sentinel tokens to test error paths
  and redaction. Avoid publishing raw diagnostics, account IDs, session IDs or stream URLs.

## KMS compatibility

AWS lists three session types for additional KMS encryption and omits `Port`. The upstream SSM Agent's
`isEncryptionEnabled` explicitly disables the KMS handshake for the `Port` plugin even when a KMS key ID is set.
The clients' different KMS capabilities therefore do not distinguish them for the standard port-forwarding
session in the agent implementation reviewed. [AWS KMS session settings](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-preferences-enable-encryption.html),
[SSM Agent encryption check](https://github.com/aws/amazon-ssm-agent/blob/mainline/agent/session/plugins/sessionplugin/sessionplugin.go#L110-L115).

Both sessions in the successful traffic test reported `encrypted=False`. This describes the
additional KMS layer. The transport still used TLS and SSH retained its own encryption. Confirm
the account's requirement with its owner and read the existing Session Manager settings in
`eu-central-1`. Record the policy, document, agent and observed flag together. If the account
requires additional KMS encryption for `Port`, report the incompatibility. Changing packages
cannot make the agent request that handshake.

A separate positive KMS control can use a dedicated `Standard_Stream` session document configured
with a test key. Verify that the client reports `encrypted=True` and can exchange session data. The caller needs
[`kms:GenerateDataKey`](https://docs.aws.amazon.com/systems-manager/latest/userguide/getting-started-restrict-access-quickstart.html),
and the instance role needs [`kms:Decrypt`](https://docs.aws.amazon.com/systems-manager/latest/userguide/getting-started-create-iam-instance-profile.html).
Scope both permissions to the test key and ensure its key policy permits the access. The caller permissions
above and the experiment's `AmazonSSMManagedInstanceCore` instance role do not grant these KMS actions.
Any separately created test document, KMS key or temporary IAM grant needs its own cleanup through the account's
usual process.

**Shared settings warning.** Changes to the default Session Manager preferences can affect other users in the
AWS account and Region. Use a dedicated test session document and leave the default preferences in place.
[AWS Session Manager preferences](https://docs.aws.amazon.com/systems-manager/latest/userguide/getting-started-create-preferences-cli.html).

## Provisioning notes for #558

[Issue #558](https://github.com/exasol/ai-lab/issues/558) owns production provisioning, readiness,
caller permissions and restricted forwarding. The following are inputs for that work. This PR
changes only the disposable experiment and documentation.

### Decide how to enforce the two allowed ports first

The experiment opens only 22 and 49494. This demonstrates functional forwarding. It leaves open
whether the caller can request a third port directly. Restricting access to a document still
requires checking which parameters it accepts.

* The tested [Python method](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/python/session.rs#L86-L109)
  uses [`AWS-StartPortForwardingSession`](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/documents.rs#L98-L132).
* In 0.6.0, passing a custom name to `start_session` is insufficient. The Python binding's
  [`build_config`](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/python/session.rs#L157-L186)
  sets `SessionType::Port` only for names starting with `AWS-StartPortForwardingSession`.
  Other names receive `StandardStream`. The [forwarder checks the type](https://github.com/hupe1980/aws-ssm-bridge/blob/v0.6.0/src/port_forward.rs#L123-L138)
  and returns a configuration error. AWS [reserves document name prefixes](https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_CreateDocument.html).
  Treat a normally named account-owned document as unsupported on this Python path.
* This finding comes from the tagged source. Repeating the standard-document proof cannot resolve it.
  If #558 needs a constrained document, request explicit support for custom port documents upstream
  or evaluate another supported client path before selecting a package. Keep #557 conditional until
  the required path is known. Avoid implementing a custom Session Manager protocol.

**Acceptance test for #558.** With the intended restricted caller on a disposable target, prove that
22 and 49494 work through the approved document. Request a third port such as 8080 and require
authorization or document validation to reject it. A refused TCP connection to an unused port
does not demonstrate enforcement. Check that the caller cannot switch to an unrestricted document,
select an unrelated target or terminate another principal's session. Record the actual rejection
reason and verify session and listener cleanup. These are proposed checks for #558, outside the 44 results.

### Provisioning and readiness

| Area | Observed in #557 | What to implement or verify in #558 |
|---|---|---|
| EC2 | The disposable launch used `AssociatePublicIpAddress=False`, IMDSv2, an ED25519 key and a profile with `AmazonSSMManagedInstanceCore`. IAM propagation briefly delayed launch. | Add or reference an instance profile in the [EC2 template](../../exasol/ds/sandbox/templates/ec2_cloudformation.jinja.yaml). Bound retries for propagation and report permanent authorization failures promptly. Test template rendering and a fresh stack. |
| Source AMIs | Ubuntu 24.04 included the SSM Agent snap. The bootstrap started it and reported its state on the EC2 console. The proof observed agent 3.3.4793.0. | Check agent installation, startup, reboot persistence and forwarding on each supported source AMI, including GPU images. Bootstrap without inbound SSH. Verify host fingerprints independently on these images. |
| Network | Both private endpoints had private DNS. The instance group had no ingress. A separate endpoint group accepted TCP/443 only from the instance group. | Verify DNS and HTTPS to the required regional services for each agent and subnet. Reuse suitable existing connectivity. Preserve package, image and other outbound access that the isolated test avoided by uploading dependencies. [AWS endpoint guidance](https://docs.aws.amazon.com/systems-manager/latest/userguide/setup-create-vpc.html). |
| Timing | After EC2 reached `running`, SSM was first seen `Online` at 47 s. Three fingerprints and two successful TLS probes were visible at 78 s. | In [`_ec2_status_with_optional_dependencies`](../../exasol/ds/sandbox/lib/setup_ec2/run_setup_ec2.py), replace reliance on a sleep before Ansible with bounded polling of `DescribeInstanceInformation` filtered by instance ID. The proof used a 15 s interval and a 300 s deadline. Treat the observed times as examples. |
| Failure modes | Earlier runs sometimes saw a one-off TLS timeout even though SSM came online and SSH worked. A different private launch never registered. | Distinguish access denied, agent inactive, no registration, offline status, DNS, endpoint connectivity and missing host keys. Test each failure with fixtures and ensure no Ansible invocation on timeout. Report the last status and elapsed time without tokens. |

### Ownership and permissions

* **Deployment role.** The current [CI and release permission list](../developer_guide/aws.md)
  does not include IAM role/profile management. Prefer an approved profile if one is available.
  Scope [`iam:PassRole`](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_use_passrole.html)
  to the corresponding role for EC2. Agree who maintains the role and profile. Keep the experiment's
  resource-creation permissions separate from the day-to-day caller.
* **Instance role.** Scope Systems Manager permissions to the workload. The working baseline was
  `AmazonSSMManagedInstanceCore`. Review any extra service access per AMI. Nothing in this run
  demonstrates a need for a new KMS key or a change to an Organizations policy.
* **Interactive and CI callers.** Test the intended tagged instances and approved document with
  `ssm:StartSession`, scope data-channel and termination access to the caller's own sessions,
  and account for readiness, session inventory and console fingerprint reads. Validate the session
  owner mapping with both user and assumed-role identities. [AWS policy examples](https://docs.aws.amazon.com/systems-manager/latest/userguide/getting-started-restrict-access-quickstart.html).
* **Account owner.** Record who manages IAM, KMS policy, [idle timeout](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-preferences-timeout.html)
  and [maximum duration](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-preferences-max-timeout.html).
  Exercise the intended limits with the approved document. The signal tests cover graceful termination.
  A hard process kill may leave a session until service timeout.

### Integration boundaries

* **#559** can expose a synchronous context manager around the async library. Bind before starting
  a session, handle cancellation during startup and terminate acquired sessions in `finally`.
  The Python binding returns a Future from `forward`. The proof uses `asyncio.ensure_future`.
* **#560** should pass `ansible_host=127.0.0.1`, `ansible_port=10022` and the existing private key
  to the inventory. Set `ansible_ssh_common_args` with `HostKeyAlias=ai-lab-<account>-<region>-<instance>`,
  a dedicated `UserKnownHostsFile` and `StrictHostKeyChecking=yes` as OpenSSH `-o` options.
  Enroll only scanned keys whose SHA-256 fingerprints match trusted EC2 console output. Fail closed if
  no key matches. Check the real playbook's file transfers as well as short commands.
* **#561** owns removal of production ingress. The existing template and its public DNS setup path
  remain unchanged in #557. Coordinate the rollout so private addressing does not strand current users.

## Reproduce the experiment

[`prepare_ssm_poc.py`](../../test/aws/experiments/ssm_forwarding_557/prepare_ssm_poc.py)
is a manual experiment outside pytest and the shipped package. The [production AMI build and AWS CI](../developer_guide/aws.md)
are independent. Check the [experiment permissions](#required-permissions-of-the-caller) first.

**Cost and cleanup.** Use a test account. The EC2 instance, storage and two interface endpoints incur charges.
Keep the container until [cleanup](#6-clean-up-and-verify-deletion) succeeds, even after a failed run.
Its private state directory holds the resource IDs, SSH key and local bundle. Use one run per Region.

### 1. Prepare the proof container

Use Bash from the repository root, an x86_64 Linux Docker daemon and a working Docker connection.
The client can use a forwarded Docker socket. This keeps a preconfigured `DOCKER_LIMA` array
or uses the default Docker connection.

```bash
cd test/aws/experiments/ssm_forwarding_557
declare -p DOCKER_LIMA >/dev/null 2>&1 || DOCKER_LIMA=(docker)
```

For an **existing** `ai-lab-ssm-557` container skip the following block. For a new environment,
this creates an equivalent Python 3.12 container with no published ports or mounted credential files.
Neither the AWS CLI nor the Session Manager plugin is installed. The successful run used Python
3.12.16 and glibc 2.41. Record the versions printed by preflight if the base image has changed.

```bash
"${DOCKER_LIMA[@]}" run -d --name ai-lab-ssm-557 python:3.12-slim-trixie sleep infinity &&
"${DOCKER_LIMA[@]}" exec ai-lab-ssm-557 sh -ec '
  apt-get update
  apt-get install -y --no-install-recommends ca-certificates openssh-client iproute2
  python -m pip install boto3==1.45.3 aws-ssm-bridge==0.6.0
'
```

Start with your existing temporary MFA session in the host shell. This run used temporary environment
credentials. The following command passes the three variables by name only to the proof process.
If your MFA tool writes a profile only, use your team's approved method to obtain a temporary
environment session first. Never paste key values into the commands. Enter the test account ID from
the AWS Console independently of the identity that the script will check.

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

Run this block in the same shell. The digest checks the PR revision copied into the container.
Only the module help text changed from the [tested revision](#live-aws-proof) to point to this merged guide.
A previous run with saved state needs inspection and cleanup before a fresh launch.

```bash
"${DOCKER_LIMA[@]}" exec -i ai-lab-ssm-557 sh -ec '
  test ! -e "$HOME/.ai-lab-ssm-poc/state-eu-central-1.json" || {
    echo "STOP - previous run still has state"
    exit 1
  }
  command -v sftp || { echo "STOP - sftp missing"; exit 1; }
  cat > /tmp/ssm557-sftp.py
  echo "4f04daa2cd756a50a74933d309c6b733319287a1252c38cc0438206e83935c41  /tmp/ssm557-sftp.py" | sha256sum -c -
' < ./prepare_ssm_poc.py &&
"${PROOF[@]}" all "${TARGET[@]}" --isolated-vpc --jupyter
```

Expect `/tmp/ssm557-sftp.py: OK` before preflight. If it fails, stop and check the script revision.
If a run failed after preparation and the same instance is still online, retry only
`"${PROOF[@]}" smoke "${TARGET[@]}"`. The saved state selects JupyterLab and the instance caches
verified chunks. A changed script needs a fresh copy and its own recorded digest.

#### What the script runs

| Stage | Operations and evidence |
|---|---|
| `preflight` | Check Python, boto3, bridge version, OpenSSH tools, `ss`, both free local ports and absence of the AWS tools. Compare the STS caller account to the expected ID. |
| `prepare` | Build the JupyterLab and ipykernel bundle locally. Create a disposable CloudFormation network, instance profile, role with `AmazonSSMManagedInstanceCore` and ED25519 key. Launch a private `t3.small` with IMDSv2 required. Check tags, instance group membership and zero inbound rules. Wait for SSM `Online` and console host fingerprints. |
| `smoke` → `forward` | Start two concurrent `AWS-StartPortForwardingSession` sessions with `SessionManager.start_port_forward`. Verify both listeners with `ss` and check the reported KMS flags. Guard executables record any attempted CLI or plugin use in the child process. |
| SSH on `127.0.0.1:10022` → `22` | Compare `ssh-keyscan` SHA-256 fingerprints to EC2 console output. Store matching keys under an account, Region and instance alias. Run `hostname` and five concurrent `true` commands. Require an explicit host-key verification error for the wrong key. |
| SFTP on the SSH forward | Send up to 2 MiB per chunk, one chunk at a time, with [8 KiB writes](https://man.openbsd.org/sftp.1) and two outstanding requests. Retry a failed chunk once with one outstanding request. Verify every chunk and the complete archive with SHA-256 before extraction. |
| JupyterLab on `127.0.0.1:49494` → `49494` | Start a token-authenticated loopback server over SSH. Fetch `/api/status` and `/lab`, check the page configuration, create a Python kernel, read it alongside another SSH command, then delete it. Stop the server through its controlling SSH session. |
| Shutdown | Send SIGINT and SIGTERM in separate runs. Occupy port 49494 to force partial startup failure. Check child exit codes, released listeners, active SSM sessions and the guard log. |

The disposable VPC uses one private subnet, private DNS and two interface endpoints for `ssm` and
`ssmmessages`. Only the endpoint group accepts TCP/443 from the instance group. The VPC has no NAT
or internet gateway. The proof container downloads the packages. A separate `--subnet-id` run needs
an approved subnet with HTTPS connectivity to the SSM services.
[SSM connectivity](https://docs.aws.amazon.com/systems-manager/latest/userguide/setup-create-vpc.html)
· [PrivateLink charges](https://aws.amazon.com/privatelink/pricing/).

### 3. Check the result

The successful run printed `44 passed, 0 failed`, including the following lines. Chunk counts can
change when package versions change. The deliberate occupied-port error and child exit code 2
are expected. The overall command must exit 0.

```text
[PASS] both forwards ready
[PASS] port 10022 bound to loopback only - 127.0.0.1:10022
[PASS] port 49494 bound to loopback only - 127.0.0.1:49494
[PASS] host key verified against EC2 console fingerprints - 3/3 scanned keys match
[PASS] JupyterLab bundle verified and extracted
[PASS] authenticated JupyterLab page via 127.0.0.1:49494
[PASS] JupyterLab page and Python kernel create/read/delete during verified SSH - server SSH exit code 0
[PASS] end of smoke: local ports released
[PASS] end of smoke: no active SSM sessions
[PASS] AWS CLI / Session Manager plugin never invoked
```

Check the saved resource IDs and `active sessions: []` with the same container and Region.
Store only sanitized results. Omit account identifiers, session IDs, tokens, private keys and raw logs
from public evidence.

```bash
"${PROOF[@]}" status "${TARGET[@]}"
```

If the stack fails, check **CloudFormation → Stacks → Events** for the first failed resource.
During boot, the script polls at roughly 15-second intervals. Distinguish an inactive agent,
missing SSM registration, missing fingerprints and endpoint DNS or TLS errors. A boot probe is a
single observation. The readiness check requires both registration and fingerprints.

### 4. Corroborate the result in the AWS Console

Use the same account and Region. The following checks are separate from the automated summary.

| Console location | Expected evidence |
|---|---|
| EC2 → Instances → Security and Networking | One private instance with the experiment tag, expected instance profile and only the recorded security group. The instance group has no inbound rules. |
| EC2 → Instances → Storage | Note the volume and interface IDs for cleanup. Check that the root volume is deleted on termination. |
| EC2 → Instances → Get system log | The SSH fingerprint block matches the values reported by `status`. |
| Systems Manager → Fleet Manager | The managed node is online. Record the SSM Agent version. |
| Systems Manager → Session Manager → Session history | The test sessions ended. They can still be visible in history. Read the Region's KMS preferences without editing them. |
| CloudTrail → Event history | Match `StartSession` and `TerminateSession` to the expected principal, instance and time. Confirm the standard port-forwarding document on the start events. Allow for event delivery delay. |

[EC2 console output](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/troubleshoot-unreachable-instance.html)
· [Session history](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-view-history.html)
· [CloudTrail for Systems Manager](https://docs.aws.amazon.com/systems-manager/latest/userguide/monitoring-cloudtrail-logs.html).

For a manual SSH check, run `"${PROOF[@]}" forward "${TARGET[@]}"`, wait for `READY`
and use the strict SSH command printed by `status` in a second shell **inside the same container**.
Stop the forward with Ctrl-C before running another check. JupyterLab runs only during the automated
test. Without `--jupyter`, the script exercises an HTTP stand-in with ten requests instead.
That mode cannot reproduce the live JupyterLab result.

### 5. Finish the comparison and record the evidence

After the bridge smoke test, install the comparison client in the disposable container and repeat
the traffic checks on the same instance. The install step uses a separate Docker exec without the
proof process's MFA variables.

```bash
"${DOCKER_LIMA[@]}" exec ai-lab-ssm-557 python -m pip install pyssm-client==0.2.1 &&
"${PROOF[@]}" compare "${TARGET[@]}"
```

The script starts one `pyssm port-forward` process per port and checks listener binding, SSH, the chosen
Jupyter or HTTP service, SIGINT and session cleanup. It filters client logs to avoid exposing stream URLs.
Record whether cached chunks were reused. A cache hit skips the upload for that chunk.
Capture any failed stage. The CLI has no equivalent of the bridge's `is_encrypted` flag.

The clean container intentionally excludes profile files. Use the existing approved developer
or CI environment for the following provider checks. Never copy a profile into the proof container.
[AI-Lab constructs a boto3 session with a selected profile and Region](../../exasol/ds/sandbox/lib/aws_access/aws_access.py).
An earlier expired-token preflight failed before forwarding and provides no evidence about active sessions.

* Repeat the forwarding checks for the expected credential providers, including the supported
  assumed-role or MFA workflow. Compare the observed caller identity in CloudTrail with preflight.
* With approved short-lived credentials, test one established forward across expiry and one new
  connection or session after expiry. Record what works and the failure behavior. Keep valid
  test-account credentials available for cleanup. A profile resolved from environment-sourced
  credentials uses the fixed snapshot described below.
* Review each published version's TLS certificate verification, token handling, and diagnostics.
  Keep TLS verification enabled. Record source references and sanitized observations. A successful
  connection alone does not prove that certificate verification rejects an invalid certificate.
* Apply the [KMS validation](#kms-compatibility) to the actual account configuration. Record the session document,
  account policy, agent version, negotiated result, and any blocker.

Record client versions, platform, timestamp, sanitized results and selection rationale in this handoff.
Record any comparison failure with the stage and sanitized error.
If neither client meets the requirements, record the blocker on #557 and revisit scope.

### 6. Clean up and verify deletion

Stop JupyterLab and any forwarding processes first. Use the original test identity, expected account,
and Region. Run this step after failures as well as after a passing test.

```bash
"${PROOF[@]}" cleanup "${TARGET[@]}" &&
"${PROOF[@]}" status "${TARGET[@]}"
```

Expect `cleanup finished`, exit status **0**, and `no state - nothing prepared` from `status`. If
cleanup returns nonzero, retain the state file and local key, fix the reported error, and rerun
`cleanup`. It can resume after partial deletion. If an AWS resource may have been created before
its ID was recorded locally, use the Console to locate it by the experiment tag, owner and run time.
Only remove a leftover after matching it to this run.

Verify deletion against the recorded IDs. An empty local state alone cannot establish AWS deletion.

| Console location | Expected result after cleanup |
|---|---|
| Systems Manager → Session Manager | No active sessions for the experiment instance. The completed sessions can still appear in history. |
| EC2 → Instances | The recorded instance is terminated or no longer listed. A stopped instance still needs cleanup. |
| EC2 → Volumes, Network Interfaces, Security Groups, Key Pairs | The recorded volume, ENI, security group and key pair are gone. If a volume or ENI remains, confirm ownership and attachment state before removing it with the test account's usual procedure. |
| IAM → Roles | The recorded experiment role is gone. For the instance profile, check the matching `DeleteInstanceProfile` CloudTrail event in `us-east-1` or ask an IAM administrator to confirm it is absent. [CloudTrail global service events](https://docs.aws.amazon.com/awscloudtrail/latest/userguide/cloudtrail-concepts.html#cloudtrail-concepts-global-service-events). |

For an isolated run, confirm the recorded CloudFormation stack reached `DELETE_COMPLETE` and
the interface endpoints disappeared in **VPC → Endpoints**. Record the cleanup exit status and
Console results alongside the test evidence.

## Tagging

The experiment requests tags at creation time for the following resources.

| Resource | Created by | Tagged via |
|---|---|---|
| IAM role | `iam.create_role` | `Tags=` (re-applied with `iam.tag_role` if the role already exists) |
| Instance profile | `iam.create_instance_profile` | `Tags=` (re-applied with `iam.tag_instance_profile` if it already exists) |
| Key pair | `ec2.create_key_pair` | `TagSpecifications` `key-pair` |
| Security group in an existing VPC | `ec2.create_security_group` | `TagSpecifications` `security-group` |
| Optional private network, security groups and endpoints | `cloudformation.create_stack` | Stack and resource `Tags` |
| EC2 instance, root volume, network interface | `ec2.run_instances` | `TagSpecifications` `instance`, `volume`, `network-interface` |

The tags include `exasol:project=DataScienceSandbox`, `exasol:experiment=ai-lab-557-ssm-forwarding`,
`exasol:owner=<IAM user or role session name>` and `Name=ai-lab-ssm-poc-<owner>`.
`verify_tags` reads the experiment tag back for the role, profile, key pair, instance group,
instance, attached volumes and network interfaces. It does not enumerate every stack resource.

The bridge sets the session reason to `ai-lab #557 ssm poc`. Use the session events and caller
identity in CloudTrail to correlate the run.

State and the private key are kept in `~/.ai-lab-ssm-poc` (mode 0700), never in the repository.
Credentials and session tokens are not printed.

## Required permissions of the caller

The following inventory covers the experiment's setup, verification and teardown paths.
It is broader than the runtime caller policy for #558. Scope each permission to the applicable resources.

`sts:GetCallerIdentity`, `ssm:GetParameter`, `ssm:DescribeInstanceInformation`, `ssm:DescribeSessions`,
`ssm:StartSession` (instance + `AWS-StartPortForwardingSession`), `ssm:TerminateSession`, `ssmmessages:OpenDataChannel` for the caller's data channel
(see [AWS session policy examples](https://docs.aws.amazon.com/systems-manager/latest/userguide/getting-started-restrict-access-quickstart.html)),
`ec2:RunInstances`, `ec2:StartInstances` (to restart a saved instance), `ec2:TerminateInstances`,
`ec2:DescribeInstances`, `ec2:DescribeImages`, `ec2:DescribeTags`, `ec2:DescribeKeyPairs`,
`ec2:DescribeSecurityGroups`, `ec2:DescribeSubnets`, `ec2:DescribeVpcs`, `ec2:CreateTags`, `ec2:GetConsoleOutput`,
`ec2:CreateKeyPair`, `ec2:DeleteKeyPair`, `ec2:CreateSecurityGroup`, `ec2:DeleteSecurityGroup`,
`iam:CreateRole`, `iam:DeleteRole`, `iam:AttachRolePolicy`, `iam:DetachRolePolicy`, `iam:TagRole`,
`iam:CreateInstanceProfile`, `iam:DeleteInstanceProfile`, `iam:GetInstanceProfile`, `iam:TagInstanceProfile`,
`iam:ListRoleTags`, `iam:ListInstanceProfileTags`,
`iam:AddRoleToInstanceProfile`, `iam:RemoveRoleFromInstanceProfile`, `iam:PassRole`.

The optional `--isolated-vpc` path also needs CloudFormation stack creation, description, event
inspection and deletion. CloudFormation uses the caller's permissions to create, tag, configure and
delete the test VPC, subnet, security groups, endpoint ingress rule and two interface endpoints.
The alternative `--subnet-id` path uses existing network connectivity.

### Profile handling

With `--profile` or `AWS_PROFILE`, the forwarding process clears inherited access keys so the Rust SDK uses the
selected profile. For a profile that assumes a role using `credential_source = Environment`, boto3 first resolves
the selected role and passes its temporary credentials to the bridge. Those credentials are fixed for the life of
that forwarding process. With no selected profile, the process keeps the inherited credentials.
