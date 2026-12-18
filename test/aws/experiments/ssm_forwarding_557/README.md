# Experiment: plugin-free SSM port forwarding (#557)

Experiment for [#557](https://github.com/exasol/ai-lab/issues/557), part of [#556](https://github.com/exasol/ai-lab/issues/556).
It prepares a throw-away AWS setup and smoke-tests [aws-ssm-bridge](https://github.com/hupe1980/aws-ssm-bridge)
without the AWS CLI or the Session Manager plugin.

This is not part of the pytest suite and not shipped with AI-Lab.

## Setup

Use a separate Python 3.12 venv. The AWS CLI and `session-manager-plugin` may be installed; `smoke` proves they are not used:

```shell
python3.12 -m venv ~/venvs/ssm-poc
source ~/venvs/ssm-poc/bin/activate
pip install boto3 aws-ssm-bridge==0.6.0
# optional, for the manual comparison only:
pip install pyssm-client==0.2.1
```

AWS credentials: see [Executing Tests Involving AWS Resources](../../../../doc/developer_guide/testing.md#executing-tests-involving-aws-resources),
using a profile for the AI-Lab test account and region `eu-central-1`.

## Usage

```shell
cd test/aws/experiments/ssm_forwarding_557
python prepare_ssm_poc.py all     --profile <profile> --region eu-central-1   # preflight + prepare + smoke
python prepare_ssm_poc.py forward --profile <profile> --region eu-central-1   # keep forwards open for manual tests
python prepare_ssm_poc.py status  --profile <profile> --region eu-central-1   # resources, SSM status, ssh command
python prepare_ssm_poc.py cleanup --profile <profile> --region eu-central-1   # delete everything again
```

| Command | What it does |
|---|---|
| `preflight` | Python version, packages installed, AWS CLI / plugin presence (informational), ports 10022/49494 free, AWS credentials valid |
| `prepare` | IAM role and instance profile with `AmazonSSMManagedInstanceCore`, ed25519 key pair, security group **without inbound rules**, Ubuntu 24.04 instance (IMDSv2) with an HTTP stand-in for Jupyter on instance-local `127.0.0.1:49494`; waits until the node is SSM `Online` and reads the SSH host key fingerprints from the EC2 console output |
| `forward` | `127.0.0.1:10022 -> 22` and `127.0.0.1:49494 -> 49494` until Ctrl-C or SIGTERM |
| `smoke` | runs `forward` as a child process and checks: both `Port` sessions report `encrypted=False`, loopback-only listeners, host key matches the console fingerprints (trusted first use), SSH with a per-instance `HostKeyAlias`, 5 concurrent SSH sessions, a wrong host key is rejected, 10 HTTP requests on 49494, cleanup after SIGINT and SIGTERM, clear error and cleanup after a local port conflict, and that fake `aws` / `session-manager-plugin` commands placed first on the PATH are never invoked |
| `cleanup` | terminates sessions and the instance, deletes the security group, key pair, instance profile and role |

## Tagging

Every resource-creating call tags the resource at creation time:

| Resource | Created by | Tagged via |
|---|---|---|
| IAM role | `iam.create_role` | `Tags=` (re-applied with `iam.tag_role` if the role already exists) |
| Instance profile | `iam.create_instance_profile` | `Tags=` (re-applied with `iam.tag_instance_profile` if it already exists) |
| Key pair | `ec2.create_key_pair` | `TagSpecifications` `key-pair` |
| Security group | `ec2.create_security_group` | `TagSpecifications` `security-group` |
| EC2 instance, root volume, network interface | `ec2.run_instances` | `TagSpecifications` `instance`, `volume`, `network-interface` |

Tags: `exasol:project=DataScienceSandbox`, `exasol:experiment=ai-lab-557-ssm-forwarding`,
`exasol:owner=<IAM user or role session name>`, `Name=ai-lab-ssm-poc-<owner>`.
`prepare` reads the tags back from AWS and fails the check "all created resources tagged" if one is missing.

SSM sessions cannot be tagged; they carry the reason `ai-lab #557 ssm poc`, which CloudTrail records with the
caller identity.

State and the private key are kept in `~/.ai-lab-ssm-poc` (mode 0700), never in the repository.
Credentials and session tokens are not printed.

## Required permissions of the caller

`sts:GetCallerIdentity`, `ssm:GetParameter`, `ssm:DescribeInstanceInformation`, `ssm:DescribeSessions`,
`ssm:StartSession` (instance + `AWS-StartPortForwardingSession`), `ssm:TerminateSession`,
`ec2:RunInstances`, `ec2:StartInstances` (to restart a saved instance), `ec2:TerminateInstances`,
`ec2:Describe*`, `ec2:CreateTags`, `ec2:GetConsoleOutput`,
`ec2:CreateKeyPair`, `ec2:DeleteKeyPair`, `ec2:CreateSecurityGroup`, `ec2:DeleteSecurityGroup`,
`iam:CreateRole`, `iam:DeleteRole`, `iam:AttachRolePolicy`, `iam:DetachRolePolicy`, `iam:TagRole`,
`iam:CreateInstanceProfile`, `iam:DeleteInstanceProfile`, `iam:GetInstanceProfile`, `iam:TagInstanceProfile`,
`iam:ListRoleTags`, `iam:ListInstanceProfileTags`,
`iam:AddRoleToInstanceProfile`, `iam:RemoveRoleFromInstanceProfile`, `iam:PassRole`.

With `--profile` or `AWS_PROFILE`, the forwarding process clears inherited access keys so the Rust SDK uses the
selected profile. For a profile that assumes a role using `credential_source = Environment`, boto3 first resolves
the selected role and passes its temporary credentials to the bridge. Those credentials are fixed for the life of
that forwarding process. With no selected profile, the process keeps the inherited credentials.

## Not automated (do manually and record in the evaluation)

* KMS compatibility for port forwarding: use the test account's existing Session Manager preferences and exercise
  both clients with the intended session document. Record the document, agent version, whether forwarding succeeds,
  and the `encrypted` value from aws-ssm-bridge's `FORWARD` lines. `smoke` checks that both standard `Port` sessions
  report `encrypted=False` because the agent skips the additional KMS handshake for them. See the
  [KMS evaluation notes](../../../../doc/design/ssm_forwarding_557_handoff.md#kms-compatibility).
* Credential expiry: use short-lived credentials (e.g. 15 min) and keep `forward` running longer.
* `kill -9` of `forward`: record which sessions remain (they end only by SSM timeout or `cleanup`).
* Same scenario with pyssm-client (`pyssm port-forward --help`) for the comparison.

If the evaluation needs a positive KMS control, use a dedicated `Standard_Stream` session document configured
with a test key. Verify that the client reports `encrypted=True` and can exchange session data. The caller needs
[`kms:GenerateDataKey`](https://docs.aws.amazon.com/systems-manager/latest/userguide/getting-started-restrict-access-quickstart.html),
and the instance role needs [`kms:Decrypt`](https://docs.aws.amazon.com/systems-manager/latest/userguide/getting-started-create-iam-instance-profile.html).
Scope both permissions to the test key and ensure its key policy permits the access. The caller permissions
above and the experiment's `AmazonSSMManagedInstanceCore` instance role do not grant these KMS actions.

**Shared settings warning.** Changes to the default Session Manager preferences can affect other users in the
AWS account and Region. Use a dedicated test session document and leave the default preferences in place.
[AWS Session Manager preferences](https://docs.aws.amazon.com/systems-manager/latest/userguide/getting-started-create-preferences-cli.html).
