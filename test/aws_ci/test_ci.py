import os
import time

from datetime import datetime

import paramiko
import pytest

import fabric
import requests

from invoke import Responder

from exasol.ds.sandbox.lib.asset_id import AssetId
from exasol.ds.sandbox.lib.aws_access.aws_access import AwsAccess
from exasol.ds.sandbox.lib.aws_access.ssm_port_forwarding import (
    JUPYTER_PORT,
    LOCALHOST,
    SSH_PORT,
    SsmPortForwarding,
    wait_for_ssm_online,
)
from exasol.ds.sandbox.lib.config import default_config_object, AI_LAB_VERSION
from exasol.ds.sandbox.lib.run_create_vm import run_create_vm
from exasol.ds.sandbox.lib.setup_ec2.run_setup_ec2 import run_lifecycle_for_ec2, \
    EC2StackLifecycleContextManager

import string
import random
from dataclasses import dataclass

from exasol.ds.sandbox.lib.tags import DEFAULT_TAG_KEY


def generate_random_password(length) -> str:
    return ''.join(random.sample(string.ascii_letters, length))


@dataclass(frozen=True)
class Ec2Access:
    """
    The EC2 instance has no public IP address. SSH and JupyterLab are
    reachable on localhost through SSM port forwarding.
    """
    ssh_port: int
    jupyter_port: int
    password: str
    old_password: str

    def connection(self, password: str) -> fabric.Connection:
        return fabric.Connection(LOCALHOST, port=self.ssh_port, user='ubuntu',
                                 connect_kwargs={"password": password})


def change_password(port: int, user: str, curr_pass: str, new_password: str) -> None:
    with fabric.Connection(LOCALHOST, port=port, user=user,
                           connect_kwargs={"password": curr_pass}) as con:
        prompts = ((r"Current password: ", f"{curr_pass}\n"),
                   (r"New password: ", f"{new_password}\n"),
                   (r"Retype new password: ", f"{new_password}\n"))
        responders = [Responder(pattern=prompt, response=response) for prompt, response in prompts]
        res = con.run("uname",
                      watchers=responders,
                      pty=True)
        assert res.ok


def _create_asset_id():
    timestamp = datetime.now().strftime("%Y-%m-%d-%H-%M-%S")
    return AssetId(
        f"ci-test-{AI_LAB_VERSION}-{timestamp}",
        stack_prefix="stack",
        ami_prefix="ami",
    )


@pytest.fixture(scope="session")
def new_ec2_from_ami(test_ec2_instance_type):
    """
    Start the EC2 instance, run all setup, export the AMI, then start
    another EC2 instance, based on the new AMI, then change the password
    (which is expired), and finally return that EC2 name together with the new
    temporary password.
    """
    # Create default_password (the one burned into the AMI) and the new password
    # (which will be set during first login)
    # We use different sizes of both in order to avoid equality of both!
    default_password = generate_random_password(length=12)
    new_password = generate_random_password(length=14)
    # both passwords differ in length, so it can't happen that both are equal.
    # However, just as a safeguard check for inequality.
    assert default_password != new_password
    aws_access = AwsAccess(aws_profile=None)
    user_name = os.getenv("AWS_USER_NAME")
    asset_id = _create_asset_id()
    run_create_vm(
        aws_access=aws_access,
        ec2_instance_type=test_ec2_instance_type,
        ec2_source_ami=None,
        ec2_key_file=None,
        ec2_key_name=None,
        default_password=default_password,
        vm_image_formats=tuple(),
        asset_id=asset_id,
        configuration=default_config_object,
        user_name=user_name,
        make_ami_public=False,
    )

    # Use the ami_name to find the AMI id (alternatively we could use the tag here)
    amis = aws_access.list_amis(filters=[{'Name': 'name', 'Values': [asset_id.ami_name]}])
    assert len(amis) == 1
    ami = amis[0]

    lifecycle_generator = run_lifecycle_for_ec2(
        aws_access=aws_access,
        ec2_instance_type=test_ec2_instance_type,
        ec2_key_file=None,
        ec2_key_name=None,
        asset_id=asset_id,
        ami_id=ami.id,
        user_name=user_name,
    )

    try:
        with EC2StackLifecycleContextManager(lifecycle_generator, default_config_object) as ec2_data:
            ec2_instance, key_file_location = ec2_data
            assert ec2_instance.is_running

            status = aws_access.get_instance_status(ec2_instance.id)
            while status.initializing:
                time.sleep(10)
                status = aws_access.get_instance_status(ec2_instance.id)
            assert status.ok
            wait_for_ssm_online(aws_access, ec2_instance.id)
            with SsmPortForwarding(aws_access, ec2_instance.id, SSH_PORT) as ssh_port, \
                    SsmPortForwarding(aws_access, ec2_instance.id, JUPYTER_PORT) as jupyter_port:
                time.sleep(10)
                change_password(port=ssh_port, user='ubuntu',
                                curr_pass=default_password, new_password=new_password)
                yield Ec2Access(ssh_port, jupyter_port, new_password, default_password)
    finally:
        # Cleanup: We need to unregister the AMI and the snapshot
        # (the rest was removed automatically by deleting the cloudformation stack)
        aws_access.deregister_ami(ami.id)
        # Find snapshot by the tag
        snapshots = aws_access.list_snapshots(filters=[{'Name': f'tag:{DEFAULT_TAG_KEY}',
                                                        'Values': [asset_id.tag_value]}])
        assert len(snapshots) == 1
        aws_access.remove_snapshot(snapshots[0].id)


@pytest.mark.skipif(os.environ.get('DSS_RUN_CI_TEST') != 'true',
                    reason="CI test need to be activated by env variable DSS_RUN_CI_TEST")
def test_jupyter_with_ec2_based_on_new_ami(new_ec2_from_ami):
    """
    This test validates that Jupyterlab is correctly working on the EC-2 instance, which was launched from the
    newly created AMI.
    """
    ec2 = new_ec2_from_ami
    http_conn = requests.get(f"http://{LOCALHOST}:{ec2.jupyter_port}/lab")
    assert http_conn.status_code == 200


@pytest.mark.skipif(os.environ.get('DSS_RUN_CI_TEST') != 'true',
                    reason="CI test need to be activated by env variable DSS_RUN_CI_TEST")
def test_password_changed_on_new_ami(new_ec2_from_ami):
    """
    This test validates that the password has been changed by trying to login via ssh using the old password
    (which must fail) and by using the new password (which must succeed).
    """
    ec2 = new_ec2_from_ami
    with pytest.raises(paramiko.ssh_exception.AuthenticationException):
        with ec2.connection(ec2.old_password) as con:
            con.run("uname")

    with ec2.connection(ec2.password) as con:
        con.run("uname")


@pytest.mark.skipif(os.environ.get('DSS_RUN_CI_TEST') != 'true',
                    reason="CI test need to be activated by env variable DSS_RUN_CI_TEST")
def test_jupyter_password_message_shown(new_ec2_from_ami):
    """
    This test validates that the motd password message for Jupyterlab is working as expected.
    """
    ec2 = new_ec2_from_ami

    motd_message_watermark = "/bin/jupyter server password"

    # 1. Initially the jupyter password message is expected to appear in the welcome message
    with ec2.connection(ec2.password) as con:
        result = con.run("cat /var/run/motd.dynamic")
        assert result.ok
        assert motd_message_watermark in result.stdout

    # 2. Now we create a new password for jupyterlab
    random_jupyter_password = generate_random_password(12)
    with ec2.connection(ec2.password) as con:
        prompts = ((r"Enter password: ", f"{random_jupyter_password}\n"),
                   (r"Verify password: ", f"{random_jupyter_password}\n"))
        responders = [Responder(pattern=prompt, response=response) for prompt, response in prompts]
        res = con.run("sudo --login --user=jupyter ./jupyterenv/bin/jupyter server password",
                      watchers=responders,
                      pty=True)
        assert res.ok

    # 3. On the next login, the update message for the Jupyter password must not appear!
    with ec2.connection(ec2.password) as con:
        result = con.run("cat /var/run/motd.dynamic")
        assert result.ok
        assert motd_message_watermark not in result.stdout
