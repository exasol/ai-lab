import time
from typing import Optional, Tuple

import exasol.ansible as ansible
from exasol.ds.sandbox.lib.setup_ec2.ansible_execution import (
    DEFAULT_INSTALL_DEPENDENCIES_PLAYBOOK,
    DEFAULT_RESET_PASSWORD_PLAYBOOK,
    DEFAULT_REPOSITORIES,
)

from exasol.ds.sandbox.lib.asset_id import AssetId
from exasol.ds.sandbox.lib.aws_access.aws_access import AwsAccess
from exasol.ds.sandbox.lib.aws_access.ssm_port_forwarding import (
    SSH_PORT,
    SsmPortForwarding,
    ssh_ansible_vars,
    wait_for_ssm_online,
)
from exasol.ds.sandbox.lib.config import ConfigObject
from exasol.ds.sandbox.lib.export_vm.run_export_vm import export_vm
from exasol.ds.sandbox.lib.export_vm.run_make_ami_public import \
    run_make_ami_public
from exasol.ds.sandbox.lib.logging import LogType, get_status_logger
from exasol.ds.sandbox.lib.setup_ec2.run_install_dependencies import \
    run_install_dependencies
from exasol.ds.sandbox.lib.setup_ec2.run_reset_password import \
    run_reset_password
from exasol.ds.sandbox.lib.setup_ec2.run_setup_ec2 import (
    EC2StackLifecycleContextManager, run_lifecycle_for_ec2)
from exasol.ds.sandbox.lib.setup_ec2.source_ami import AmiFinder

LOG = get_status_logger(LogType.CREATE_VM)


def _with_vars(playbook: ansible.Playbook, extra_vars: dict) -> ansible.Playbook:
    return ansible.Playbook(playbook.file, {**playbook.vars, **extra_vars})


def run_create_vm(
    aws_access: AwsAccess,
    ec2_instance_type: str,
    ec2_source_ami: Optional[str],
    ec2_key_file: Optional[str],
    ec2_key_name: Optional[str],
    default_password: str,
    vm_image_formats: Tuple[str, ...],
    asset_id: AssetId,
    configuration: ConfigObject,
    user_name: Optional[str],
    make_ami_public: bool,
    playbook: ansible.Playbook = DEFAULT_INSTALL_DEPENDENCIES_PLAYBOOK,
    reset_password_playbook: ansible.Playbook = DEFAULT_RESET_PASSWORD_PLAYBOOK,
    ansible_repositories: tuple[ansible.Repository, ...] = DEFAULT_REPOSITORIES,
) -> None:
    """
    Runs setup of an EC2 instance and then installs all dependencies via Ansible,
    and finally exports the VM to the S3 Bucket (which must be already created
    by the stack "DATA-SCIENCE-SANDBOX-VM-Bucket").
    If anything goes wrong the cloudformation stack of the EC-2 instance will be removed.
    For debuging you can use the available debug commands.
    """
    source_ami = AmiFinder(aws_access, configuration.source_ami_filters).find(ec2_source_ami)
    LOG.info(f"Using source AMI: {source_ami.info}")
    execution_generator = run_lifecycle_for_ec2(
        aws_access=aws_access,
        ec2_instance_type=ec2_instance_type,
        ec2_key_file=ec2_key_file,
        ec2_key_name=ec2_key_name,
        asset_id=asset_id,
        ami_id=source_ami.id,
        user_name=user_name,
    )
    with EC2StackLifecycleContextManager(execution_generator, configuration) as ec2_data:
        ec2_instance, key_file_location = ec2_data
        if not ec2_instance.is_running:
            raise RuntimeError(
                f"Error during startup of EC2 instance '{ec2_instance.id}'. "
                f"Status is {ec2_instance.state_name}"
            )

        # The instance has no public IP address. Ansible connects through
        # SSM port forwarding.
        wait_for_ssm_online(aws_access, ec2_instance.id)
        with SsmPortForwarding(aws_access, ec2_instance.id, SSH_PORT) as ssh_port:
            # Wait for the EC-2 instance to become ready.
            time.sleep(configuration.time_to_wait_for_polling)

            host = ansible.Host(ec2_instance.id, key_file_location)
            ssh_vars = ssh_ansible_vars(ssh_port)
            run_install_dependencies(
                configuration,
                (host,),
                _with_vars(playbook, ssh_vars),
                ansible_repositories,
            )
            run_reset_password(
                default_password,
                (host,),
                _with_vars(reset_password_playbook, ssh_vars),
                ansible_repositories,
            )
        export_vm(
            aws_access,
            ec2_instance.id,
            vm_image_formats,
            asset_id,
            configuration,
        )

    if make_ami_public:
        run_make_ami_public(aws_access, asset_id)
