import subprocess
from unittest.mock import MagicMock

import pytest

from exasol.ds.sandbox.lib.aws_access.ssm_port_forwarding import (
    SsmPortForwarding,
    ssh_ansible_vars,
    wait_for_ssm_online,
)

MODULE = "exasol.ds.sandbox.lib.aws_access.ssm_port_forwarding"


def aws_access(profile=None, region=None):
    mock = MagicMock()
    mock.aws_profile = profile
    mock.region = region
    return mock


def test_command_without_profile_and_region():
    testee = SsmPortForwarding(aws_access(), "i-123", 22, local_port=10022)
    assert testee.command() == [
        "aws", "ssm", "start-session",
        "--target", "i-123",
        "--document-name", "AWS-StartPortForwardingSession",
        "--parameters", '{"portNumber": ["22"], "localPortNumber": ["10022"]}',
    ]


def test_command_with_profile_and_region():
    testee = SsmPortForwarding(aws_access("my-profile", "eu-central-1"), "i-123", 49494, local_port=1)
    assert testee.command()[-4:] == ["--profile", "my-profile", "--region", "eu-central-1"]


def test_ssh_ansible_vars():
    assert ssh_ansible_vars(10022) == {
        "ansible_host": "127.0.0.1",
        "ansible_port": 10022,
        "ansible_ssh_common_args":
            "-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null",
    }


def test_wait_for_ssm_online(monkeypatch):
    monkeypatch.setattr(f"{MODULE}.time.sleep", lambda _: None)
    aws = aws_access()
    aws.get_ssm_ping_status.side_effect = [None, "ConnectionLost", "Online"]
    wait_for_ssm_online(aws, "i-123")
    assert aws.get_ssm_ping_status.call_count == 3


def test_wait_for_ssm_online_timeout(monkeypatch):
    monkeypatch.setattr(f"{MODULE}.time.sleep", lambda _: None)
    aws = aws_access()
    aws.get_ssm_ping_status.return_value = None
    with pytest.raises(TimeoutError, match="i-123 did not come online in SSM"):
        wait_for_ssm_online(aws, "i-123", timeout=0)


def fake_process(lines, returncode=None):
    process = MagicMock()
    process.stdout = iter(line + "\n" for line in lines)
    process.poll.return_value = returncode
    process.returncode = returncode
    return process


@pytest.fixture
def tools_available(monkeypatch):
    monkeypatch.setattr(f"{MODULE}.shutil.which", lambda tool: f"/usr/bin/{tool}")


def test_forwarding_ready_and_session_terminated(monkeypatch, tools_available):
    process = fake_process([
        "Starting session with SessionId: botocore-session-1",
        "Port 10022 opened for sessionId botocore-session-1.",
        "Waiting for connections...",
    ])
    popen = MagicMock(return_value=process)
    monkeypatch.setattr(f"{MODULE}.subprocess.Popen", popen)
    aws = aws_access()
    with SsmPortForwarding(aws, "i-123", 22, local_port=10022) as port:
        assert port == 10022
    process.terminate.assert_called_once()
    aws.terminate_ssm_session.assert_called_once_with("botocore-session-1")


def test_forwarding_fails_when_process_ends(monkeypatch, tools_available):
    process = fake_process(["An error occurred (AccessDeniedException)"], returncode=255)
    monkeypatch.setattr(f"{MODULE}.subprocess.Popen", MagicMock(return_value=process))
    with pytest.raises(RuntimeError, match="(?s)ended with exit code 255.*AccessDeniedException"):
        SsmPortForwarding(aws_access(), "i-123", 22, local_port=10022).start()


def test_missing_session_manager_plugin(monkeypatch):
    monkeypatch.setattr(
        f"{MODULE}.shutil.which",
        lambda tool: None if tool == "session-manager-plugin" else "/usr/bin/aws")
    with pytest.raises(RuntimeError, match="requires session-manager-plugin"):
        SsmPortForwarding(aws_access(), "i-123", 22).start()
