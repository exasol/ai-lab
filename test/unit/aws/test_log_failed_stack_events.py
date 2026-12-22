from unittest.mock import MagicMock

from exasol.ds.sandbox.lib.aws_access.aws_access import AwsAccess


def test_log_failed_stack_events(caplog):
    client = MagicMock()
    client.describe_stack_events.return_value = {"StackEvents": [
        {"LogicalResourceId": "Vpc", "ResourceType": "AWS::EC2::VPC",
         "ResourceStatus": "CREATE_FAILED", "ResourceStatusReason": "AccessDenied"},
        {"LogicalResourceId": "Subnet", "ResourceType": "AWS::EC2::Subnet",
         "ResourceStatus": "CREATE_COMPLETE"},
    ]}
    AwsAccess._log_failed_stack_events(client, "my-stack")
    assert "Vpc (AWS::EC2::VPC) CREATE_FAILED: AccessDenied" in caplog.text
    assert "Subnet" not in caplog.text


def test_log_failed_stack_events_without_permission(caplog):
    client = MagicMock()
    client.describe_stack_events.side_effect = RuntimeError("denied")
    AwsAccess._log_failed_stack_events(client, "my-stack")
    assert "Could not read the events of stack my-stack: denied" in caplog.text
