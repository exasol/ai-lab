# Handoff: #557 – Evaluate plugin-free SSM forwarding packages

| | |
|---|---|
| Issue | [#557](https://github.com/exasol/ai-lab/issues/557) (part of [#556](https://github.com/exasol/ai-lab/issues/556), epic PI-7800) |
| Branch / PR | `skyglass/feature/558-provision-ec2-for-ssm` / [#562](https://github.com/exasol/ai-lab/pull/562) (closes #557) |
| Status | Desk research done, **preliminary selection: aws-ssm-bridge 0.6.0**. AWS end-to-end proof **not yet run**. |
| Date | 2026-12-15 |

## TL;DR

* **aws-ssm-bridge 0.6.0 is the preliminary choice** because it exposes a library-level port-forwarding API
  and has a public source repository.
* KMS compatibility with the required account configuration remains part of #557's AWS proof.
* The choice is **not final** until `prepare_ssm_poc.py all` passes against real AWS (#557 acceptance criteria).
* Biggest open risks for aws-ssm-bridge: **platform coverage of its wheels** and **AWS profile handling**
  (no `profile` parameter; relies on the default credential chain / `AWS_PROFILE`).

## How the research was done

* Both packages were downloaded from PyPI into an isolated directory and inspected **without importing or
  executing them**: metadata, wheel tags, type stubs (aws-ssm-bridge) and source code (pyssm-client).
* PyPI JSON API for versions and upload dates; GitHub API for the aws-ssm-bridge repository.
* No AWS calls have been made yet.

## Comparison

| Criterion | pyssm-client 0.2.1 | aws-ssm-bridge 0.6.0 |
|---|---|---|
| License | Apache-2.0 | MIT |
| Python | `>=3.12` | `>=3.8`, abi3 wheels (works with 3.12) |
| Implementation | pure Python (boto3, click, websockets) | Rust core with Python bindings; OpenSSL bundled; no Python dependencies; CycloneDX SBOM in the wheel |
| Artifacts | `py3-none-any` wheel + sdist | wheels: `manylinux_2_39_x86_64`, `macosx_11_0_arm64`, `win_amd64`; sdist (needs Rust >= 1.94.1) |
| **Client handling of KMS negotiation when requested by the agent** | Rejects the request in `communicator/message_handlers.py` | Implements the handshake and reports its result via `Session.is_encrypted` |
| Port forwarding API | Only inside the CLI layer: `cli/coordinator.py` `SessionManagerPlugin.run_port_forward_session()`, which installs its own signal handlers and runs one listener per process | Library API: `SessionManager.start_port_forward(target, remote_port, reason)`, `PortForwarder.bind("127.0.0.1:<port>")`, `forward(session)`, `stop()`, `Session.terminate()` (idempotent), async context managers |
| Concurrent connections | via smux | smux-multiplexed, `max_connections` per forwarder (default 100) |
| Bind address | `127.0.0.1` hard-coded (`cli/port_forward.py:64`) – good, but not configurable | caller chooses address in `PortForwarder.bind` – we pass `127.0.0.1` |
| Session document | builds `AWS-StartPortForwardingSession` parameters itself; `--document-name` option | `start_port_forward` uses the standard document; `start_session(target, document_name, parameters)` allows a custom, port-restricted document (relevant for #558) |
| AWS credentials | boto3 → `--aws-profile` of AI-Lab works directly | Rust AWS SDK default chain; **no profile parameter** → set `AWS_PROFILE`/`AWS_REGION` in the environment (to be verified, incl. assumed roles and MFA) |
| Audit | – | `reason` is passed to StartSession (recorded in CloudTrail) |
| Errors | generic | typed: `SsmAwsError`, `SsmProtocolError`, `SsmTransportError`, `SsmClosedError`, `SsmCryptoError`, `SsmTimeoutError` |
| Logging | Python logging | `configure_logging(level)` to stderr; `RUST_LOG` overrides – must make sure debug output contains no tokens |
| Releases | 0.1.0 (2025-09), 0.1.1 (2025-09), 0.2.0 (2026-03), **0.2.1 uploaded 2026-12-15 21:32 UTC** | 6 releases 0.1.0–0.6.0, last 2026-09-19 |
| Maintenance / provenance | **no source repository or project URLs on PyPI**, no author field → hard to review | GitHub `hupe1980/aws-ssm-bridge`: created 2026-01, last push 2026-09, 0 open issues, 7 stars, single maintainer; `unsafe` forbidden; claims verification against SSM Agent 3.3.3572.0 |

## Why aws-ssm-bridge

1. **A library API** for two concurrent forwards, explicit loopback binding and explicit session
   termination. pyssm-client would require using its CLI coordinator internals or forking it – close to the
   "custom Session Manager protocol implementation" rabbit hole the epic excludes.
2. **Reviewable provenance**: public repository, SBOM, typed errors, `reason` for CloudTrail attribution.
   pyssm-client has no linked source and a release published on the same day as this evaluation.

## KMS compatibility

AWS lists three session types for additional KMS encryption and omits `Port`. The upstream SSM Agent's
`isEncryptionEnabled` explicitly disables the KMS handshake for the `Port` plugin even when a KMS key ID is set.
The clients' different KMS capabilities therefore do not distinguish them for the standard port-forwarding
session in the agent implementation reviewed. [AWS KMS session settings](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-preferences-enable-encryption.html),
[SSM Agent encryption check](https://github.com/aws/amazon-ssm-agent/blob/mainline/agent/session/plugins/sessionplugin/sessionplugin.go#L110-L115).

Issue #557 still requires testing both clients with the intended port-forwarding document and account settings.
Record whether forwarding succeeds and whether a KMS handshake occurs. If the account requires additional KMS
encryption for port forwarding, record the gap and confirm the requirement before selecting a package.

## Risks and open points (must be answered before the selection is final)

| Risk | Detail | Mitigation / next action |
|---|---|---|
| Platform coverage | No wheels for **Linux arm64** and **macOS x86_64**. Linux wheel needs **glibc >= 2.39** (Ubuntu 24.04+, Fedora 40+); Ubuntu 22.04, Debian 12, RHEL 9 fall back to the sdist and need Rust >= 1.94.1. | Ask the team which developer platforms must be supported (not documented in `doc/`). If needed, request additional wheels upstream or document the Rust requirement. |
| AWS profile handling | No `profile` argument; AI-Lab passes `--aws-profile` to boto3 today. | Verify `AWS_PROFILE` with plain keys, `role_arn` profiles and MFA-based temporary credentials. In #559 set the environment only for the forwarding component. |
| Bus factor / adoption | Single maintainer, young project, low adoption. | Pin exact version, review the diff on each upgrade, keep the wrapper in #559 thin so the package can be replaced. |
| Credential expiry | Unknown behaviour of open forwards when temporary credentials expire. | Manual test (see the [experiment README](../../test/aws/experiments/ssm_forwarding_557/README.md)). |
| Hard kill | After `kill -9` the SSM session stays until timeout. | Document; `cleanup`/session timeout settings in #558. |
| Secret redaction | Debug logging of the Rust core not yet reviewed. | Run with `configure_logging("debug")` and grep for tokens. |
| Host-key fingerprints | Trusted first use relies on `-----BEGIN SSH HOST KEY FINGERPRINTS-----` in the EC2 console output (cloud-init on Ubuntu). | Verified by `prepare`/`smoke`; if missing on the AI-Lab source AMI, an alternative is needed for #560. |
| CI permissions | CI/release IAM roles in `doc/developer_guide/aws.md` have no IAM actions; an instance role in the CloudFormation template will fail there. | Part of #558: add IAM permissions or reference a pre-created instance profile (only `iam:PassRole`). |

## Experiment files

* [`prepare_ssm_poc.py`](../../test/aws/experiments/ssm_forwarding_557/prepare_ssm_poc.py) – preflight, prepare (IAM role/profile, key pair, **security group without inbound rules**,
  Ubuntu 24.04 instance with an HTTP stand-in for Jupyter on instance-local 127.0.0.1:49494, SSM readiness,
  host-key fingerprints), `forward`, `smoke`, `status`, `cleanup`.
* [Experiment README](../../test/aws/experiments/ssm_forwarding_557/README.md) – setup, usage, required caller permissions, manual tests.
* Static checks only so far: `ruff` clean, compiles, `--help` works, the SSH fingerprint calculation matches
  `ssh-keygen -lf`. The aws-ssm-bridge calls are written against its type stubs and are **not yet exercised**.

## Next steps

1. Clarify the required developer platforms with the team.
2. From the [experiment directory](../../test/aws/experiments/ssm_forwarding_557), run in a clean Python 3.12 venv (no AWS CLI, no plugin):
   `python prepare_ssm_poc.py all --profile <profile> --region eu-central-1`; fix the script if the
   aws-ssm-bridge API behaves differently from its stubs.
3. Manual tests: port forwarding with the required KMS account settings for both clients, credential expiry,
   `kill -9`, assumed-role/MFA profile, and debug-log redaction.
4. `python prepare_ssm_poc.py cleanup ...` – the instance costs money while it runs.
5. Write the final evaluation (this table + measured results) to `doc/developer_guide/` and comment the decision on #557.
6. If aws-ssm-bridge fails a hard requirement: document the blocker on #557 and revisit scope with the team.
   **Do not** start a custom Session Manager protocol implementation.

## Inputs for the following issues

* **#558**: instance profile with `AmazonSSMManagedInstanceCore`; readiness via
  `ssm:DescribeInstanceInformation` (`PingStatus == Online`); caller policy: `ssm:StartSession` on tagged
  instances + document, `ssm:TerminateSession` on own sessions; consider a custom document restricted to ports 22
  and 49494 (usable through `start_session(document_name=..., parameters=...)`); IAM permissions for CI.
* **#559**: wrap `SessionManager` / `PortForwarder` / `Session.terminate`; pattern in `run_forwards()` of
  `prepare_ssm_poc.py` (bind before starting the session, signal handlers, terminate in `finally`).
* **#560**: inventory `ansible_host=127.0.0.1 ansible_port=10022` and
  `ansible_ssh_common_args='-o HostKeyAlias=ai-lab-<account>-<region>-<instance-id> -o UserKnownHostsFile=<file> -o StrictHostKeyChecking=yes'`;
  trusted first use = compare `ssh-keyscan` through the tunnel with the console fingerprints, see `enroll_host_key()`.
