"""
Access to EC2 instances without a public IP address through AWS Systems
Manager (SSM) port forwarding.

The instance must run the SSM agent and have an instance profile with
AmazonSSMManagedInstanceCore. The client needs the AWS CLI and the Session
Manager plugin.
"""
import json
import shutil
import socket
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional

from exasol.ds.sandbox.lib.aws_access.aws_access import AwsAccess
from exasol.ds.sandbox.lib.logging import LogType, get_status_logger

LOG = get_status_logger(LogType.SETUP)

LOCALHOST = "127.0.0.1"
SSH_PORT = 22
JUPYTER_PORT = 49494
PORT_FORWARDING_DOCUMENT = "AWS-StartPortForwardingSession"
_READY_MARKER = "Waiting for connections"
_SESSION_MARKER = "Starting session with SessionId:"


def wait_for_ssm_online(
    aws_access: AwsAccess,
    instance_id: str,
    timeout: float = 600.0,
    interval: float = 15.0,
) -> None:
    """
    Waits until the EC2 instance is registered with SSM and reports
    PingStatus "Online". Raises a TimeoutError otherwise.
    """
    LOG.info(f"Waiting for EC2 instance {instance_id} to register with SSM...")
    deadline = time.monotonic() + timeout
    status = None
    while True:
        status = aws_access.get_ssm_ping_status(instance_id)
        if status == "Online":
            LOG.info(f"EC2 instance {instance_id} is online in SSM.")
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"EC2 instance {instance_id} did not come online in SSM within"
                f" {timeout} seconds, last ping status: {status}")
        time.sleep(interval)


def find_free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOCALHOST, 0))
        return sock.getsockname()[1]


def ssh_ansible_vars(local_port: int) -> Dict[str, Any]:
    """
    Ansible connection variables for an SSH connection through a local port
    forwarding.  Each forwarding uses a new random local port and a new
    instance, so host keys are not stored.
    """
    return {
        "ansible_host": LOCALHOST,
        "ansible_port": local_port,
        "ansible_ssh_common_args":
            "-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null",
    }


class SsmPortForwarding:
    """
    Context manager forwarding a local port on 127.0.0.1 to a port of an EC2
    instance via "aws ssm start-session". Entering returns the local port.
    Leaving stops the forwarding and terminates the SSM session.
    """

    def __init__(
        self,
        aws_access: AwsAccess,
        instance_id: str,
        remote_port: int,
        local_port: Optional[int] = None,
        timeout: float = 120.0,
    ):
        self._aws_access = aws_access
        self._instance_id = instance_id
        self._remote_port = remote_port
        self._local_port = local_port
        self._timeout = timeout
        self._process: Optional[subprocess.Popen] = None
        self._reader: Optional[threading.Thread] = None
        self._output: List[str] = []
        self._ready = threading.Event()
        self.session_id: Optional[str] = None

    def command(self) -> List[str]:
        parameters = {
            "portNumber": [str(self._remote_port)],
            "localPortNumber": [str(self._local_port)],
        }
        cmd = [
            "aws", "ssm", "start-session",
            "--target", self._instance_id,
            "--document-name", PORT_FORWARDING_DOCUMENT,
            "--parameters", json.dumps(parameters),
        ]
        if self._aws_access.aws_profile is not None:
            cmd += ["--profile", self._aws_access.aws_profile]
        if self._aws_access.region is not None:
            cmd += ["--region", self._aws_access.region]
        return cmd

    @staticmethod
    def check_prerequisites() -> None:
        missing = [tool for tool in ("aws", "session-manager-plugin")
                   if shutil.which(tool) is None]
        if missing:
            raise RuntimeError(
                f"SSM port forwarding requires {' and '.join(missing)} on the PATH."
                " Install the AWS CLI and the Session Manager plugin, see"
                " https://docs.aws.amazon.com/systems-manager/latest/userguide/"
                "session-manager-working-with-install-plugin.html")

    def _read_output(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        for line in self._process.stdout:
            line = line.rstrip()
            self._output.append(line)
            LOG.debug(f"ssm port {self._remote_port}: {line}")
            if line.startswith(_SESSION_MARKER):
                self.session_id = line[len(_SESSION_MARKER):].strip().rstrip(".")
            if _READY_MARKER in line:
                self._ready.set()
        self._ready.set()

    def _failure(self, reason: str) -> RuntimeError:
        output = "\n".join(self._output)
        return RuntimeError(
            f"SSM port forwarding {self._local_port} -> {self._instance_id}:{self._remote_port}"
            f" {reason}. Output:\n{output}")

    def start(self) -> int:
        self.check_prerequisites()
        if self._local_port is None:
            self._local_port = find_free_local_port()
        LOG.info(f"Forwarding {LOCALHOST}:{self._local_port} to"
                 f" {self._instance_id}:{self._remote_port} via SSM")
        self._process = subprocess.Popen(
            self.command(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self._reader = threading.Thread(target=self._read_output, daemon=True)
        self._reader.start()
        if not self._ready.wait(self._timeout):
            self.stop()
            raise self._failure(f"was not ready within {self._timeout} seconds")
        if self._process.poll() is not None:
            self.stop()
            raise self._failure(f"ended with exit code {self._process.returncode}")
        return self._local_port

    def stop(self) -> None:
        if self._process is not None and self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()
        if self._reader is not None:
            self._reader.join(timeout=5)
        if self.session_id is not None:
            try:
                self._aws_access.terminate_ssm_session(self.session_id)
            except Exception as e:
                LOG.warning(f"Could not terminate SSM session {self.session_id}: {e}")
            self.session_id = None

    def __enter__(self) -> int:
        return self.start()

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.stop()
