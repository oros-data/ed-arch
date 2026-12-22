"""Checks that the deploy role can apply infra/aws and that the workload boundary lets each role do what its code path needs and nothing else.

The resource and data source types come from the resource blocks of every
.tf file under infra/aws (the base root, infra/aws/services,
infra/aws/migration and the rds_postgres module), and the names from those files, so a new resource type
or a renamed resource fails here until the bootstrap policies cover it. Each
type maps to the API calls OpenTofu makes to create, read, update and delete
it; every call must be allowed by the rendered deploy policies and denied by
none, with the request context the provider sends (the application tag on
create, the tag of an owned resource, the service a role is passed to).

Each role infra/aws creates maps to the calls its code path makes, as the
docs/deploy.md "Identities and trust" documents; the actions must be the ones the
role's own policy in iam.tf grants, the boundary must allow each of them to
that role, and nothing the boundary allows a role may be missing from its
code path. A role name the configuration does not create gets nothing.

A statement whose resource is every resource, or every resource of a type,
needs a stated reason here, which docs/deploy.md repeats.
"""

import re
from pathlib import Path

import pytest

from aws_bootstrap import (
    ACCOUNT,
    AWS,
    BOUNDARY_ARN,
    REGION,
    actions,
    deploy_policy,
    evaluate,
    policy,
    resources,
    run_bootstrap,
    statements,
)

NAME_PREFIX = "ed-arch"
TOPIC = "events"
QUEUE = "processer"
DEAD_LETTER_QUEUE = "processer-dead-letter"
TABLE = "receipts"
SENDER_TOKEN_PREFIX = "webhook-token--"
SECRETS = ["identifier_encryption_keyring", "identifier_blind_index_keyring", "webhook-token--smoke--pixel"]
ECR_PREFIX = "ed-arch"
RDS_IDENTIFIER = "ed-arch"
PROCESSOR_USER = "edarch_processor"
MIGRATOR_USER = "edarch_migrator"
SCHEDULED_TASK = "sweep"

TAGGED = {"aws:RequestTag/application": NAME_PREFIX, "aws:RequestTag/managed-by": "opentofu", "aws:TagKeys": ["application", "managed-by"]}
OWNED = {"aws:ResourceTag/application": NAME_PREFIX}
TRUSTED_SERVICE = {
    "assume_lambda": "lambda.amazonaws.com",
    "assume_ecs_task": "ecs-tasks.amazonaws.com",
    "assume_ecs_execution": "ecs-tasks.amazonaws.com",
    "assume_scheduler": "scheduler.amazonaws.com",
}

WILDCARD_REASONS = {
    ("deploy", "TopicSubscriptions"): "SNS authorizes GetSubscriptionAttributes, SetSubscriptionAttributes and Unsubscribe on no resource type, only on *",
    ("deploy", "TaskDefinitionsDeregister"): "ECS authorizes DeregisterTaskDefinition on no resource type, only on *",
    ("deploy", "ReadsAwsAcceptsOnlyOnEveryResource"): "EC2 Describe*, ecs:DescribeTaskDefinition, logs:DescribeLogGroups and kms:DescribeKey (the AWS managed keys) are authorized only on *; read-only and limited to the region",
    ("plan", "ReadsAwsAcceptsOnlyOnEveryResource"): "the same reads as the deploy role, plus sns:GetSubscriptionAttributes, which SNS authorizes only on *",
    ("deploy", "NetworkCreateVpcTagged"): "an EC2 id is assigned at creation, so a new VPC can only be named by the application tag it must be created with",
    ("deploy", "NetworkCreateTagged"): "an EC2 id is assigned at creation, so new subnets, gateways, route tables and security groups can only be named by the application tag they must be created with",
    ("deploy", "NetworkCreateRulesTagged"): "an EC2 id is assigned at creation, so a new security group rule can only be named by the application tag it must be created with",
    ("deploy", "NetworkTagOnCreate"): "tags can be written only by the create call itself (ec2:CreateAction), whose resource has no id yet",
    ("deploy", "NetworkSecurityGroupsInAnyVpc"): "with network.existing the security groups are created in a VPC of the user's, which carries no ed-arch tag",
    ("deploy", "NetworkChangeTagged"): "EC2 resources are named by id, so the network infra/aws owns is the network tagged application = ed-arch",
    ("deploy", "NetworkAdoptTheDefaultSecurityGroup"): "the default security group of the created VPC is made by AWS without tags, and infra/aws tags it before removing its rules",
    ("deploy", "PostgresReadBackByResourceId"): "hashicorp/aws reads aws_db_instance back by its DbiResourceId with a dbi-resource-id filter, which RDS authorizes on db:* only; read-only and limited to the account and region",
    ("plan", "PostgresReadBackByResourceId"): "the same read of aws_db_instance by DbiResourceId as the deploy role, which a plan's refresh makes",
    ("deploy", "RegistryToken"): "ECR authorizes GetAuthorizationToken only on *; the token alone pushes nothing the PushImages statement does not allow, and it is limited to the region",
    ("boundary", "TaskExecutionGetsTheRegistryToken"): "ECR authorizes GetAuthorizationToken only on *; the token alone pulls nothing the repository grants do not allow",
}


def arn(service: str, rest: str) -> str:
    """Return the ARN of a resource in the test account and region."""
    return "arn:aws:%s:%s:%s:%s" % (service, REGION, ACCOUNT, rest)


def role_arn(name: str) -> str:
    """Return the ARN of an IAM role of the test account."""
    return "arn:aws:iam::%s:role/%s" % (ACCOUNT, name)


def tf_text(*parts: str) -> str:
    """Return the text of every .tf file under infra/aws, or under the given subfolder."""
    return "\n".join(path.read_text() for path in sorted(AWS.joinpath(*parts).rglob("*.tf")))


def declared_types() -> set[str]:
    """Return every aws_ resource and data source type a resource block under infra/aws declares."""
    return set(re.findall(r'^(?:resource|data) "(aws_[a-z0-9_]+)"', tf_text(), re.MULTILINE))


def block(text: str, kind: str, type_: str, name: str) -> str:
    """Return the body of one block, up to the next top-level closing brace."""
    match = re.search(r'^%s "%s" "%s" \{\n(.*?)^\}' % (kind, type_, name), text, re.MULTILINE | re.DOTALL)
    assert match, "%s %s.%s is not declared" % (kind, type_, name)
    return match.group(1)


def attribute(body: str, name: str) -> str:
    """Return the quoted value of a top-level attribute of a block body."""
    match = re.search(r'^  %s\s*=\s*"([^"]+)"' % name, body, re.MULTILINE)
    assert match, "no %s in %s" % (name, body)
    return match.group(1)


def declared_roles() -> dict[str, dict[str, str]]:
    """Return each aws_iam_role of iam.tf by resource name: its role name and the service its trust policy names."""
    text = (AWS / "iam.tf").read_text()
    roles = {}
    for key in re.findall(r'^resource "aws_iam_role" "(\w+)"', text, re.MULTILINE):
        body = block(text, "resource", "aws_iam_role", key)
        trust = re.search(r"data\.aws_iam_policy_document\.(\w+)\.json", body)
        assert trust, key
        roles[key] = {"name": attribute(body, "name"), "service": TRUSTED_SERVICE[trust.group(1)]}
    return roles


def role_policy_actions(key: str) -> set[str]:
    """Return the actions the policy document iam.tf gives the role of that resource name."""
    body = block((AWS / "iam.tf").read_text(), "data", "aws_iam_policy_document", key)
    return {action for line in re.findall(r"actions\s*=\s*\[([^\]]*)\]", body) for action in re.findall(r'"([^"]+)"', line)}


def names() -> dict[str, object]:
    """Return the names infra/aws gives the resources the policies must reach, read from the .tf files."""
    base = tf_text()
    logs = (AWS / "logs.tf").read_text()
    function = re.search(r'receiver_function_name = "([^"]+)"', logs).group(1)
    log_groups = [value.replace("${local.receiver_function_name}", function) for value in re.findall(r'^\s+\w+\s+=\s+"(/[^"]+)"', logs, re.MULTILINE)]
    families = [
        attribute(block(base, "resource", "aws_ecs_task_definition", key), "family").replace("${each.key}", SCHEDULED_TASK)
        for key in re.findall(r'^resource "aws_ecs_task_definition" "(\w+)"', base, re.MULTILINE)
    ]
    images = re.search(r'images = toset\(\[([^\]]*)\]\)', (AWS / "ecr.tf").read_text()).group(1)
    default_group = block((AWS / "network.tf").read_text(), "resource", "aws_default_security_group", "main")
    return {
        "function": function,
        "log_groups": log_groups,
        "alarms": re.findall(r'alarm_name\s*=\s*"([^"]+)"', base),
        "cluster": attribute(block((AWS / "ecs.tf").read_text(), "resource", "aws_ecs_cluster", "main"), "name"),
        "schedule_group": attribute(block((AWS / "ecs.tf").read_text(), "resource", "aws_scheduler_schedule_group", "tasks"), "name"),
        "schedule": attribute(block(tf_text("services"), "resource", "aws_scheduler_schedule", "scheduled"), "name").replace("${each.key}", SCHEDULED_TASK),
        "service": attribute(block(tf_text("services"), "resource", "aws_ecs_service", "processor"), "name"),
        "families": families,
        "repositories": ["%s/%s" % (ECR_PREFIX, image) for image in re.findall(r'"([^"]+)"', images)],
        "default_group_name": re.search(r'Name = "([^"]+)"', default_group).group(1),
    }


def run_roles() -> dict[str, dict[str, str]]:
    """Return the roles of declared_roles that a resource under infra/aws runs as, read from aws_iam_role.<key>.arn outside iam.tf and outputs.tf or local.base.<key>_role_arn in infra/aws/services; a role no workload runs as yet, such as ed-arch-reprocessor, is never passed."""
    text = "\n".join(path.read_text() for path in sorted(AWS.rglob("*.tf")) if path.relative_to(AWS).as_posix() not in ("iam.tf", "outputs.tf"))
    used = set(re.findall(r"aws_iam_role\.(\w+)\.arn", text)) | set(re.findall(r"local\.base\.(\w+)_role_arn", text))
    return {key: role for key, role in declared_roles().items() if key in used}


def passes(service: str) -> list[tuple[str, str, dict]]:
    """Return the iam:PassRole calls that hand every role a workload runs as, trusted by a service, to that service."""
    return [
        ("iam:PassRole", role_arn(role["name"]), {"iam:PassedToService": service})
        for role in run_roles().values()
        if role["service"] == service
    ]


def created_by(action: str) -> dict[str, str]:
    """Return the request context of the tags an EC2 create call writes on what it creates."""
    return {"ec2:CreateAction": action}


def log_stream(group: str) -> str:
    """Return the ARN of a log stream of a log group of the test account and region."""
    return arn("logs", "log-group:%s:log-stream:task/0f0f" % group)


def calls(action_names: list[str], resource: str, context: dict | None = None) -> list[tuple[str, str, dict]]:
    """Return one call per action on the same resource with the same context."""
    return [(action, resource, context or {}) for action in action_names]


def deploy_needs() -> dict[str, list[tuple[str, str, dict]]]:
    """Map each resource and data source type of infra/aws to the calls OpenTofu makes to create, read, update and delete it."""
    n = names()
    topic = arn("sns", TOPIC)
    queues = [arn("sqs", QUEUE), arn("sqs", DEAD_LETTER_QUEUE)]
    table = arn("dynamodb", "table/%s" % TABLE)
    vpc, subnet, gateway, route_table = arn("ec2", "vpc/vpc-0a1"), arn("ec2", "subnet/subnet-0a1"), arn("ec2", "internet-gateway/igw-0a1"), arn("ec2", "route-table/rtb-0a1")
    group, rule = arn("ec2", "security-group/sg-0a1"), arn("ec2", "security-group-rule/sgr-0a1")
    default_group = arn("ec2", "security-group/sg-0d1")
    instance = arn("rds", "db:%s" % RDS_IDENTIFIER)
    parameter_group = arn("rds", "pg:%s-20260101000000000000000001" % RDS_IDENTIFIER)
    subnet_group = arn("rds", "subgrp:%s-20260101000000000000000001" % RDS_IDENTIFIER)
    return {
        "aws_sns_topic": calls(["sns:CreateTopic", "sns:GetTopicAttributes", "sns:SetTopicAttributes", "sns:ListTagsForResource", "sns:TagResource", "sns:UntagResource", "sns:DeleteTopic"], topic),
        "aws_sns_topic_subscription": [
            ("sns:Subscribe", topic, {"sns:Protocol": "sqs", "sns:Endpoint": queues[0]}),
            *calls(["sns:GetSubscriptionAttributes", "sns:SetSubscriptionAttributes", "sns:Unsubscribe"], topic + ":0f0f0f0f-0000-4000-8000-000000000001"),
        ],
        "aws_sqs_queue": [
            call
            for queue in queues
            for call in calls(["sqs:CreateQueue", "sqs:GetQueueAttributes", "sqs:GetQueueUrl", "sqs:ListQueueTags", "sqs:ListDeadLetterSourceQueues", "sqs:SetQueueAttributes", "sqs:TagQueue", "sqs:UntagQueue", "sqs:DeleteQueue"], queue)
        ],
        "aws_sqs_queue_policy": calls(["sqs:SetQueueAttributes", "sqs:GetQueueAttributes"], queues[0]),
        "aws_sqs_queue_redrive_allow_policy": calls(["sqs:SetQueueAttributes", "sqs:GetQueueAttributes"], queues[1]),
        "aws_dynamodb_table": [
            call
            for each_table in (table, "%s-reprocessor-checkpoints" % table)
            for call in calls(
                ["dynamodb:CreateTable", "dynamodb:DescribeTable", "dynamodb:DescribeContinuousBackups", "dynamodb:DescribeTimeToLive", "dynamodb:ListTagsOfResource", "dynamodb:TagResource", "dynamodb:UntagResource", "dynamodb:UpdateTable", "dynamodb:UpdateContinuousBackups", "dynamodb:DeleteTable"],
                each_table,
            )
        ],
        "aws_secretsmanager_secret": [
            call
            for secret in SECRETS
            for call in calls(["secretsmanager:CreateSecret", "secretsmanager:DescribeSecret", "secretsmanager:GetResourcePolicy", "secretsmanager:TagResource", "secretsmanager:UntagResource", "secretsmanager:UpdateSecret", "secretsmanager:DeleteSecret"], arn("secretsmanager", "secret:%s-AbC123" % secret))
        ],
        "aws_ecr_repository": [
            call
            for repository in n["repositories"]
            for call in calls(["ecr:CreateRepository", "ecr:DescribeRepositories", "ecr:ListTagsForResource", "ecr:PutImageScanningConfiguration", "ecr:PutImageTagMutability", "ecr:TagResource", "ecr:UntagResource", "ecr:DeleteRepository"], arn("ecr", "repository/%s" % repository))
        ],
        "aws_ecr_repository_policy": calls(["ecr:SetRepositoryPolicy", "ecr:GetRepositoryPolicy", "ecr:DeleteRepositoryPolicy"], arn("ecr", "repository/%s/receiver" % ECR_PREFIX)),
        "aws_cloudwatch_log_group": [
            ("logs:DescribeLogGroups", "*", {}),
            *[
                call
                for log_group in n["log_groups"]
                for call in calls(["logs:CreateLogGroup", "logs:PutRetentionPolicy", "logs:ListTagsForResource", "logs:TagResource", "logs:UntagResource", "logs:DeleteLogGroup"], arn("logs", "log-group:%s" % log_group))
            ],
        ],
        "aws_cloudwatch_metric_alarm": [
            call
            for alarm in n["alarms"]
            for call in [
                ("cloudwatch:PutMetricAlarm", arn("cloudwatch", "alarm:%s" % alarm), {"cloudwatch:AlarmActions": [arn("sns", "alerts")]}),
                ("cloudwatch:PutMetricAlarm", arn("cloudwatch", "alarm:%s" % alarm), {}),
                *calls(["cloudwatch:DescribeAlarms", "cloudwatch:ListTagsForResource", "cloudwatch:TagResource", "cloudwatch:UntagResource", "cloudwatch:DeleteAlarms"], arn("cloudwatch", "alarm:%s" % alarm)),
            ]
        ],
        "aws_ecs_cluster": [
            *calls(["ecs:CreateCluster", "ecs:DescribeClusters", "ecs:TagResource", "ecs:ListTagsForResource", "ecs:DeleteCluster"], arn("ecs", "cluster/%s" % n["cluster"])),
            ("iam:CreateServiceLinkedRole", "arn:aws:iam::%s:role/aws-service-role/ecs.amazonaws.com/AWSServiceRoleForECS" % ACCOUNT, {"iam:AWSServiceName": "ecs.amazonaws.com"}),
        ],
        "aws_ecs_task_definition": [
            *[
                call
                for family in n["families"]
                for call in calls(["ecs:RegisterTaskDefinition", "ecs:TagResource", "ecs:ListTagsForResource"], arn("ecs", "task-definition/%s:1" % family))
            ],
            ("ecs:DescribeTaskDefinition", "*", {}),
            ("ecs:DeregisterTaskDefinition", "*", {}),
            *passes("ecs-tasks.amazonaws.com"),
        ],
        "aws_ecs_service": calls(["ecs:CreateService", "ecs:DescribeServices", "ecs:UpdateService", "ecs:TagResource", "ecs:ListTagsForResource", "ecs:DeleteService"], arn("ecs", "service/%s/%s" % (n["cluster"], n["service"]))),
        "aws_lambda_function": [
            *calls(
                ["lambda:CreateFunction", "lambda:GetFunction", "lambda:GetFunctionConfiguration", "lambda:GetFunctionCodeSigningConfig", "lambda:ListVersionsByFunction", "lambda:ListTags", "lambda:UpdateFunctionCode", "lambda:UpdateFunctionConfiguration", "lambda:PutFunctionConcurrency", "lambda:DeleteFunctionConcurrency", "lambda:TagResource", "lambda:UntagResource", "lambda:DeleteFunction"],
                arn("lambda", "function:%s" % n["function"]),
            ),
            ("lambda:GetFunction", arn("lambda", "function:%s:1" % n["function"]), {}),
            *passes("lambda.amazonaws.com"),
        ],
        "aws_lambda_function_url": calls(["lambda:CreateFunctionUrlConfig", "lambda:GetFunctionUrlConfig", "lambda:UpdateFunctionUrlConfig", "lambda:DeleteFunctionUrlConfig"], arn("lambda", "function:%s" % n["function"])),
        "aws_lambda_permission": calls(["lambda:AddPermission", "lambda:GetPolicy", "lambda:RemovePermission"], arn("lambda", "function:%s" % n["function"])),
        "aws_scheduler_schedule_group": calls(["scheduler:CreateScheduleGroup", "scheduler:GetScheduleGroup", "scheduler:TagResource", "scheduler:ListTagsForResource", "scheduler:DeleteScheduleGroup"], arn("scheduler", "schedule-group/%s" % n["schedule_group"])),
        "aws_scheduler_schedule": [
            *calls(["scheduler:CreateSchedule", "scheduler:GetSchedule", "scheduler:UpdateSchedule", "scheduler:DeleteSchedule"], arn("scheduler", "schedule/%s/%s" % (n["schedule_group"], n["schedule"]))),
            *passes("scheduler.amazonaws.com"),
        ],
        "aws_iam_role": [
            call
            for role in declared_roles().values()
            for call in [
                ("iam:CreateRole", role_arn(role["name"]), {"iam:PermissionsBoundary": BOUNDARY_ARN}),
                *calls(["iam:GetRole", "iam:ListRolePolicies", "iam:ListAttachedRolePolicies", "iam:TagRole", "iam:UntagRole", "iam:UpdateAssumeRolePolicy", "iam:UpdateRole", "iam:DeleteRole"], role_arn(role["name"])),
            ]
        ],
        "aws_iam_role_policy": [
            call
            for role in declared_roles().values()
            for call in [
                ("iam:PutRolePolicy", role_arn(role["name"]), {"iam:PermissionsBoundary": BOUNDARY_ARN}),
                ("iam:DeleteRolePolicy", role_arn(role["name"]), {"iam:PermissionsBoundary": BOUNDARY_ARN}),
                ("iam:GetRolePolicy", role_arn(role["name"]), {}),
            ]
        ],
        "aws_vpc": [
            ("ec2:CreateVpc", vpc, TAGGED),
            ("ec2:CreateTags", vpc, {**TAGGED, **created_by("CreateVpc")}),
            *calls(["ec2:ModifyVpcAttribute", "ec2:DeleteVpc"], vpc, OWNED),
            *calls(["ec2:DescribeVpcs", "ec2:DescribeVpcAttribute", "ec2:DescribeNetworkAcls", "ec2:DescribeRouteTables", "ec2:DescribeSecurityGroups"], "*"),
        ],
        "aws_default_security_group": [
            ("ec2:CreateTags", default_group, {**TAGGED, "aws:RequestTag/Name": n["default_group_name"]}),
            *calls(["ec2:RevokeSecurityGroupEgress", "ec2:RevokeSecurityGroupIngress", "ec2:DeleteTags"], default_group, {**OWNED, "aws:ResourceTag/Name": n["default_group_name"]}),
            ("ec2:DescribeSecurityGroups", "*", {}),
        ],
        "aws_internet_gateway": [
            ("ec2:CreateInternetGateway", gateway, TAGGED),
            ("ec2:CreateTags", gateway, {**TAGGED, **created_by("CreateInternetGateway")}),
            *calls(["ec2:AttachInternetGateway", "ec2:DetachInternetGateway"], vpc, OWNED),
            *calls(["ec2:AttachInternetGateway", "ec2:DetachInternetGateway", "ec2:DeleteInternetGateway"], gateway, OWNED),
            ("ec2:DescribeInternetGateways", "*", {}),
        ],
        "aws_subnet": [
            ("ec2:CreateSubnet", subnet, TAGGED),
            ("ec2:CreateSubnet", vpc, {**TAGGED, **OWNED}),
            ("ec2:CreateTags", subnet, {**TAGGED, **created_by("CreateSubnet")}),
            *calls(["ec2:ModifySubnetAttribute", "ec2:DeleteSubnet"], subnet, OWNED),
            *calls(["ec2:DescribeSubnets", "ec2:DescribeNetworkInterfaces", "ec2:DescribeAvailabilityZones"], "*"),
        ],
        "aws_route_table": [
            ("ec2:CreateRouteTable", route_table, TAGGED),
            ("ec2:CreateRouteTable", vpc, {**TAGGED, **OWNED}),
            ("ec2:CreateTags", route_table, {**TAGGED, **created_by("CreateRouteTable")}),
            *calls(["ec2:CreateRoute", "ec2:ReplaceRoute", "ec2:DeleteRoute", "ec2:DeleteRouteTable"], route_table, OWNED),
            ("ec2:DescribeRouteTables", "*", {}),
        ],
        "aws_route_table_association": [
            *calls(["ec2:AssociateRouteTable", "ec2:DisassociateRouteTable"], route_table, OWNED),
            *calls(["ec2:AssociateRouteTable", "ec2:DisassociateRouteTable"], subnet, OWNED),
        ],
        "aws_security_group": [
            ("ec2:CreateSecurityGroup", group, TAGGED),
            ("ec2:CreateSecurityGroup", arn("ec2", "vpc/vpc-0e1"), TAGGED),
            ("ec2:CreateTags", group, {**TAGGED, **created_by("CreateSecurityGroup")}),
            *calls(["ec2:RevokeSecurityGroupEgress", "ec2:DeleteSecurityGroup", "ec2:CreateTags", "ec2:DeleteTags"], group, OWNED),
            *calls(["ec2:DescribeSecurityGroups", "ec2:DescribeNetworkInterfaces"], "*"),
        ],
        "aws_vpc_security_group_egress_rule": [
            ("ec2:AuthorizeSecurityGroupEgress", group, {**TAGGED, **OWNED}),
            ("ec2:AuthorizeSecurityGroupEgress", rule, TAGGED),
            ("ec2:CreateTags", rule, {**TAGGED, **created_by("AuthorizeSecurityGroupEgress")}),
            *calls(["ec2:RevokeSecurityGroupEgress", "ec2:ModifySecurityGroupRules", "ec2:UpdateSecurityGroupRuleDescriptionsEgress"], group, OWNED),
            ("ec2:DescribeSecurityGroupRules", "*", {}),
        ],
        "aws_vpc_security_group_ingress_rule": [
            ("ec2:AuthorizeSecurityGroupIngress", group, {**TAGGED, **OWNED}),
            ("ec2:AuthorizeSecurityGroupIngress", rule, TAGGED),
            ("ec2:CreateTags", rule, {**TAGGED, **created_by("AuthorizeSecurityGroupIngress")}),
            *calls(["ec2:RevokeSecurityGroupIngress", "ec2:ModifySecurityGroupRules", "ec2:UpdateSecurityGroupRuleDescriptionsIngress"], group, OWNED),
            ("ec2:DescribeSecurityGroupRules", "*", {}),
        ],
        "aws_db_parameter_group": calls(
            ["rds:CreateDBParameterGroup", "rds:ModifyDBParameterGroup", "rds:DescribeDBParameterGroups", "rds:DescribeDBParameters", "rds:AddTagsToResource", "rds:ListTagsForResource", "rds:RemoveTagsFromResource", "rds:DeleteDBParameterGroup"],
            parameter_group,
        ),
        "aws_db_subnet_group": calls(
            ["rds:CreateDBSubnetGroup", "rds:ModifyDBSubnetGroup", "rds:DescribeDBSubnetGroups", "rds:AddTagsToResource", "rds:ListTagsForResource", "rds:DeleteDBSubnetGroup"],
            subnet_group,
        ),
        "aws_db_instance": [
            *[
                ("rds:CreateDBInstance", resource, {"rds:ManageMasterUserPassword": "true"})
                for resource in [instance, parameter_group, subnet_group, arn("rds", "og:default:postgres-18")]
            ],
            ("rds:ModifyDBInstance", instance, {}),
            *calls(["rds:DescribeDBInstances", "rds:AddTagsToResource", "rds:ListTagsForResource", "rds:DeleteDBInstance"], instance),
            ("rds:DescribeDBInstances", arn("rds", "db:*"), {}),
            *calls(["rds:CreateDBSnapshot"], instance),
            ("rds:CreateDBSnapshot", arn("rds", "snapshot:%s-final-20260101000000" % RDS_IDENTIFIER), {}),
            *calls(["secretsmanager:CreateSecret", "secretsmanager:TagResource"], arn("secretsmanager", "secret:rds!db-0f0f0f0f-0000-4000-8000-000000000001-AbC123")),
            ("iam:CreateServiceLinkedRole", "arn:aws:iam::%s:role/aws-service-role/rds.amazonaws.com/AWSServiceRoleForRDS" % ACCOUNT, {"iam:AWSServiceName": "rds.amazonaws.com"}),
            ("kms:DescribeKey", "*", {}),
        ],
        "aws_availability_zones": [("ec2:DescribeAvailabilityZones", "*", {})],
        "aws_iam_policy_document": [],
    }


def role_code_paths() -> dict[str, list[tuple[str, str, dict]]]:
    """Map each role iam.tf creates, by resource name, to the calls its code path makes, as docs/deploy.md documents them."""
    receipts_table = arn("dynamodb", "table/%s" % TABLE)
    keyrings = [arn("secretsmanager", "secret:%s-AbC123" % secret) for secret in SECRETS[:2]]
    return {
        "receiver": [
            ("sns:Publish", arn("sns", TOPIC), {}),
            ("dynamodb:PutItem", receipts_table, {}),
            ("secretsmanager:GetSecretValue", arn("secretsmanager", "secret:%sacme--pixel-AbC123" % SENDER_TOKEN_PREFIX), {}),
            *calls(["logs:CreateLogStream", "logs:PutLogEvents"], log_stream("/aws/lambda/%s-receiver" % NAME_PREFIX)),
        ],
        "processor": [
            *calls(["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueAttributes", "sqs:GetQueueUrl"], arn("sqs", QUEUE)),
            *calls(["dynamodb:GetItem", "dynamodb:UpdateItem"], receipts_table),
            *[("secretsmanager:GetSecretValue", keyring, {}) for keyring in keyrings],
            ("rds-db:connect", arn("rds-db", "dbuser:db-ABCDEFGHIJKLMNOPQRSTUVWXYZ/%s" % PROCESSOR_USER), {}),
        ],
        "scheduled": [
            ("sns:Publish", arn("sns", TOPIC), {}),
            *calls(["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"], receipts_table),
        ],
        "migrator": [
            ("rds-db:connect", arn("rds-db", "dbuser:db-ABCDEFGHIJKLMNOPQRSTUVWXYZ/%s" % MIGRATOR_USER), {}),
        ],
        "ecs_execution": [
            ("ecr:GetAuthorizationToken", "*", {}),
            *[
                call
                for image in ("processor", "migrator", "reprocessor")
                for call in calls(["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"], arn("ecr", "repository/%s/%s" % (ECR_PREFIX, image)))
            ],
            *[
                call
                for task in ("processor", "migrator", "scheduled", "reprocessor")
                for call in calls(["logs:CreateLogStream", "logs:PutLogEvents"], log_stream("/ecs/%s-%s" % (NAME_PREFIX, task)))
            ],
            *[("secretsmanager:GetSecretValue", keyring, {}) for keyring in keyrings],
        ],
        "db_users_execution": [
            *calls(["logs:CreateLogStream", "logs:PutLogEvents"], log_stream("/ecs/%s-db-users" % NAME_PREFIX)),
            ("secretsmanager:GetSecretValue", arn("secretsmanager", "secret:rds!db-0f0f0f0f-0000-4000-8000-000000000001-AbC123"), {"aws:ResourceTag/aws:rds:primaryDBInstanceArn": arn("rds", "db:%s" % RDS_IDENTIFIER)}),
        ],
        "reprocessor": [
            ("sns:Publish", arn("sns", TOPIC), {}),
            ("dynamodb:Query", "%s/index/status-received_at" % receipts_table, {}),
            ("dynamodb:UpdateItem", receipts_table, {}),
            *calls(["dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"], "%s-reprocessor-checkpoints" % receipts_table),
        ],
        "scheduler": [
            ("ecs:RunTask", arn("ecs", "task-definition/%s-scheduled-%s:3" % (NAME_PREFIX, SCHEDULED_TASK)), {"ecs:cluster": arn("ecs", "cluster/%s" % NAME_PREFIX)}),
            ("ecs:RunTask", arn("ecs", "task-definition/%s-reprocessor:3" % NAME_PREFIX), {"ecs:cluster": arn("ecs", "cluster/%s" % NAME_PREFIX)}),
            *[
                ("iam:PassRole", role_arn("%s-%s" % (NAME_PREFIX, role)), {"iam:PassedToService": "ecs-tasks.amazonaws.com"})
                for role in ("scheduled", "reprocessor", "ecs-execution")
            ],
        ],
    }


@pytest.fixture(name="rendered", scope="module")
def rendered_policies(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Run the bootstrap once with the default names and return the folder of rendered policy documents."""
    result, _, files = run_bootstrap(tmp_path_factory.mktemp("bootstrap"))
    assert result.returncode == 0, result.stderr
    return files


def context(extra: dict) -> dict:
    """Return the request context of a call made in the test region."""
    return {"aws:RequestedRegion": REGION, **extra}


def test_every_declared_type_has_its_calls_listed() -> None:
    """Every resource and data source type under infra/aws is listed with the calls it needs, and nothing that is no longer declared is listed."""
    assert declared_types() == set(deploy_needs())


@pytest.mark.parametrize("resource_type", sorted(declared_types()))
def test_deploy_role_can_apply_every_declared_type(rendered: Path, resource_type: str) -> None:
    """The deploy policies allow, and do not deny, every call OpenTofu makes to create, read, update and delete each declared type."""
    document = deploy_policy(rendered)
    refused = [
        (action, resource, verdict)
        for action, resource, extra in deploy_needs()[resource_type]
        for verdict in [evaluate(document, action, resource, context(extra))]
        if verdict != "allow"
    ]
    assert not refused, "the deploy role cannot apply %s: %s" % (resource_type, refused)


def test_plan_role_can_read_the_database_back_by_its_resource_id(rendered: Path) -> None:
    """The plan role may make the read of aws_db_instance by DbiResourceId that a plan's refresh makes, which RDS authorizes on db:*; its lack failed the plan of every AWS pull request with a 403."""
    assert evaluate(policy(rendered, "plan-policy.json"), "rds:DescribeDBInstances", arn("rds", "db:*"), context({})) == "allow"


@pytest.mark.parametrize(
    "action, resource, extra",
    [
        ("secretsmanager:GetSecretValue", arn("secretsmanager", "secret:identifier_encryption_keyring-AbC123"), {}),
        ("secretsmanager:GetSecretValue", arn("secretsmanager", "secret:rds!db-0f0f-AbC123"), {}),
        ("dynamodb:GetItem", arn("dynamodb", "table/%s" % TABLE), {}),
        ("dynamodb:Scan", arn("dynamodb", "table/%s" % TABLE), {}),
        ("dynamodb:GetItem", arn("dynamodb", "table/%s-reprocessor-checkpoints" % TABLE), {}),
        ("sqs:ReceiveMessage", arn("sqs", QUEUE), {}),
        ("dynamodb:UpdateItem", arn("dynamodb", "table/%s" % TABLE), {}),
        ("dynamodb:Query", arn("dynamodb", "table/%s/index/status-received_at" % TABLE), {}),
        ("sns:Publish", arn("sns", "another"), {}),
        ("rds-db:connect", arn("rds-db", "dbuser:db-ABC/%s" % PROCESSOR_USER), {}),
        ("ecr:BatchGetImage", arn("ecr", "repository/%s/processor" % ECR_PREFIX), {}),
        ("logs:GetLogEvents", arn("logs", "log-group:/ecs/ed-arch-processor:log-stream:x"), {}),
        ("ecs:RunTask", arn("ecs", "task-definition/ed-arch-db-users:1"), {}),
        ("ecs:ExecuteCommand", arn("ecs", "task/ed-arch/0f0f"), {}),
        ("lambda:InvokeFunction", arn("lambda", "function:ed-arch-receiver"), {}),
        ("sts:AssumeRole", role_arn("ed-arch-processor"), {}),
        ("iam:PassRole", role_arn("ed-arch-processor"), {"iam:PassedToService": "lambda.amazonaws.com"}),
        ("iam:PassRole", role_arn("ed-arch-db-users-execution"), {"iam:PassedToService": "scheduler.amazonaws.com"}),
        ("iam:PassRole", role_arn("ed-arch-anything"), {"iam:PassedToService": "ecs-tasks.amazonaws.com"}),
        ("iam:CreateRole", role_arn("ed-arch-anything"), {}),
        ("iam:CreatePolicyVersion", "arn:aws:iam::%s:policy/ed-arch-deploy-data" % ACCOUNT, {}),
        ("rds:ModifyDBInstance", arn("rds", "db:%s" % RDS_IDENTIFIER), {"rds:ManageMasterUserPassword": "false"}),
        ("rds:CreateDBInstance", arn("rds", "db:%s" % RDS_IDENTIFIER), {}),
        ("rds:ModifyDBInstance", arn("rds", "db:another"), {}),
        ("rds:RestoreDBInstanceFromDBSnapshot", arn("rds", "db:%s" % RDS_IDENTIFIER), {}),
        ("rds:ModifyDBSnapshotAttribute", arn("rds", "snapshot:%s-final-1" % RDS_IDENTIFIER), {}),
        ("sns:Subscribe", arn("sns", TOPIC), {"sns:Protocol": "https", "sns:Endpoint": "https://example.com/"}),
        ("sns:Subscribe", arn("sns", TOPIC), {"sns:Protocol": "sqs", "sns:Endpoint": "arn:aws:sqs:%s:999988887777:theirs" % REGION}),
        ("cloudwatch:PutMetricAlarm", arn("cloudwatch", "alarm:ed-arch-x"), {"cloudwatch:AlarmActions": ["arn:aws:automate:%s:ec2:terminate" % REGION]}),
        ("ec2:CreateTags", arn("ec2", "security-group/sg-0e1"), {"aws:RequestTag/application": NAME_PREFIX, "aws:ResourceTag/application": "theirs"}),
        ("ec2:CreateTags", arn("ec2", "instance/i-0e1"), {"aws:RequestTag/application": NAME_PREFIX}),
        ("ec2:AuthorizeSecurityGroupIngress", arn("ec2", "security-group/sg-0e1"), {**TAGGED}),
        ("ec2:AuthorizeSecurityGroupIngress", arn("ec2", "security-group/sg-0d1"), {**TAGGED, **OWNED, "aws:ResourceTag/Name": "ed-arch-default-unused"}),
        ("ec2:CreateSubnet", arn("ec2", "vpc/vpc-0e1"), {**TAGGED}),
        ("ec2:DeleteVpc", arn("ec2", "vpc/vpc-0e1"), {}),
        ("ec2:RunInstances", arn("ec2", "instance/*"), {**TAGGED}),
        ("lambda:CreateFunction", arn("lambda", "function:another"), {}),
        ("ecs:CreateService", arn("ecs", "service/ed-arch/another"), {}),
        ("scheduler:CreateSchedule", arn("scheduler", "schedule/default/ed-arch-x"), {}),
        ("sqs:SetQueueAttributes", arn("sqs", "another"), {}),
        ("secretsmanager:DeleteSecret", arn("secretsmanager", "secret:webhook-token--acme--pixel-AbC123"), {}),
    ],
)
def test_deploy_role_cannot_reach_data_or_what_infra_aws_does_not_manage(rendered: Path, action: str, resource: str, extra: dict) -> None:
    """The deploy role reads no secret value, receipt, message, image layer or log line, changes no receipt and publishes to no other topic, assumes no role, passes a role only to its own service, keeps the RDS master password in Secrets Manager and changes nothing infra/aws does not declare."""
    assert evaluate(deploy_policy(rendered), action, resource, context(extra)) != "allow"


def deploy_workflow_calls() -> list[tuple[str, str, dict]]:
    """Return the calls .github/workflows/deploy-aws.yml makes besides applying the roots: push the images, run and watch the migration task, and store and publish the smoke test's receipt as the receiver would."""
    cluster = {"ecs:cluster": arn("ecs", "cluster/%s" % NAME_PREFIX)}
    return [
        ("ecr:GetAuthorizationToken", "*", {}),
        *[
            call
            for image in ("receiver", "processor", "reprocessor", "migrator")
            for call in calls(
                ["ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart", "ecr:CompleteLayerUpload", "ecr:PutImage", "ecr:DescribeImages"],
                arn("ecr", "repository/%s/%s" % (ECR_PREFIX, image)),
            )
        ],
        ("ecs:RunTask", arn("ecs", "task-definition/%s-migrator:7" % NAME_PREFIX), cluster),
        ("ecs:DescribeTasks", arn("ecs", "task/%s/0f0f0f0f0f0f4f0f8f0f0f0f0f0f0f0f" % NAME_PREFIX), cluster),
        *passes_to_ecs(["migrator", "ecs-execution"]),
        ("ecs:DescribeServices", arn("ecs", "service/%s/%s-processor" % (NAME_PREFIX, NAME_PREFIX)), {}),
        ("dynamodb:PutItem", arn("dynamodb", "table/%s" % TABLE), {}),
        ("sns:Publish", arn("sns", TOPIC), {}),
    ]


def passes_to_ecs(roles: list[str]) -> list[tuple[str, str, dict]]:
    """Return the iam:PassRole calls of an ECS RunTask that runs as these roles."""
    return [("iam:PassRole", role_arn("%s-%s" % (NAME_PREFIX, role)), {"iam:PassedToService": "ecs-tasks.amazonaws.com"}) for role in roles]


def test_deploy_role_can_run_the_deploy_workflow(rendered: Path) -> None:
    """The deploy policies allow every call the deploy workflow makes outside OpenTofu: push the four images, run the migration task, watch it and the processor's rollout, and send the smoke receipt."""
    document = deploy_policy(rendered)
    refused = [(action, resource) for action, resource, extra in deploy_workflow_calls() if evaluate(document, action, resource, context(extra)) != "allow"]
    assert not refused, refused


@pytest.mark.parametrize(
    "action, resource, extra",
    [
        ("ecs:RunTask", arn("ecs", "task-definition/ed-arch-migrator:7"), {"ecs:cluster": arn("ecs", "cluster/another")}),
        ("ecs:RunTask", arn("ecs", "task-definition/ed-arch-processor:7"), {"ecs:cluster": arn("ecs", "cluster/ed-arch")}),
        ("ecs:RunTask", arn("ecs", "task-definition/ed-arch-db-users:7"), {"ecs:cluster": arn("ecs", "cluster/ed-arch")}),
        ("ecs:DescribeTasks", arn("ecs", "task/another/0f0f"), {"ecs:cluster": arn("ecs", "cluster/another")}),
        ("ecs:StopTask", arn("ecs", "task/ed-arch/0f0f"), {"ecs:cluster": arn("ecs", "cluster/ed-arch")}),
        ("ecr:PutImage", arn("ecr", "repository/another"), {}),
        ("ecr:BatchDeleteImage", arn("ecr", "repository/ed-arch/processor"), {}),
        ("ecr:GetAuthorizationToken", "*", {"aws:RequestedRegion": "yy-other-1"}),
    ],
)
def test_deploy_role_runs_only_the_migration_and_pushes_only_its_images(rendered: Path, action: str, resource: str, extra: dict) -> None:
    """The deploy role runs no task but the migration, in no cluster but ed-arch, deletes no image and pushes to no repository outside the prefix."""
    assert evaluate(deploy_policy(rendered), action, resource, context(extra)) != "allow"


def test_deploy_role_passes_each_role_only_to_the_service_that_runs_it(rendered: Path) -> None:
    """Every iam:PassRole statement of the deploy role names the roles iam.tf creates that a workload runs as, each with exactly the service its trust policy names."""
    passed: dict[str, set[str]] = {}
    for statement in statements(deploy_policy(rendered)):
        if "iam:PassRole" in actions(statement):
            assert actions(statement) == ["iam:PassRole"], statement["Sid"]
            service = statement["Condition"]["StringEquals"]["iam:PassedToService"]
            for resource in resources(statement):
                passed.setdefault(resource, set()).add(service)
    assert passed == {role_arn(role["name"]): {role["service"]} for role in run_roles().values()}


def test_every_role_iam_tf_creates_has_a_documented_code_path() -> None:
    """The roles of iam.tf are exactly those with a code path here, and each code path makes exactly the calls the role's own policy in iam.tf grants."""
    roles = declared_roles()
    paths = role_code_paths()
    assert set(roles) == set(paths)
    for key in roles:
        assert {action for action, _, _ in paths[key]} == role_policy_actions(key), key


@pytest.mark.parametrize("key", sorted(role_code_paths()))
def test_boundary_allows_each_role_its_code_path_and_nothing_of_another(rendered: Path, key: str) -> None:
    """The boundary allows each call of a role's code path to that role, and refuses it every call of another role's code path that its own does not make."""
    boundary = policy(rendered, "workload-boundary.json")
    paths = role_code_paths()
    principal = {"aws:PrincipalArn": role_arn(declared_roles()[key]["name"])}
    for action, resource, extra in paths[key]:
        assert evaluate(boundary, action, resource, context({**principal, **extra})) == "allow", (key, action, resource)
    own = {(action, resource) for action, resource, _ in paths[key]}
    for other, calls_of_other in paths.items():
        for action, resource, extra in calls_of_other:
            if (action, resource) not in own:
                assert evaluate(boundary, action, resource, context({**principal, **extra})) != "allow", (key, "gets", other, action, resource)


def test_boundary_grants_a_role_only_actions_of_its_code_path(rendered: Path) -> None:
    """Every boundary statement is limited to named roles with aws:PrincipalArn, and every action it allows is one the code path of each of those roles makes."""
    roles = {role_arn(role["name"]): key for key, role in declared_roles().items()}
    paths = role_code_paths()
    for statement in statements(policy(rendered, "workload-boundary.json")):
        principals = statement["Condition"]["ArnEquals"]["aws:PrincipalArn"]
        for principal in [principals] if isinstance(principals, str) else principals:
            assert principal in roles, (statement["Sid"], principal)
            needed = {action for action, _, _ in paths[roles[principal]]}
            assert set(actions(statement)) <= needed, (statement["Sid"], principal, set(actions(statement)) - needed)


def test_boundary_gives_a_role_infra_aws_does_not_create_nothing(rendered: Path) -> None:
    """A role named ed-arch-* that iam.tf does not create, such as one the deploy role could add, is allowed none of the calls of any code path."""
    boundary = policy(rendered, "workload-boundary.json")
    stranger = {"aws:PrincipalArn": role_arn("ed-arch-anything")}
    for key, calls_of_role in role_code_paths().items():
        for action, resource, extra in calls_of_role:
            assert evaluate(boundary, action, resource, context({**stranger, **extra})) != "allow", (key, action)


def test_master_password_only_of_the_instance_infra_aws_creates(rendered: Path) -> None:
    """The database users task reads the RDS-managed secret of its own instance only, never that of another instance."""
    boundary = policy(rendered, "workload-boundary.json")
    principal = {"aws:PrincipalArn": role_arn("ed-arch-db-users-execution")}
    secret = arn("secretsmanager", "secret:rds!db-0f0f-AbC123")
    other = {"aws:ResourceTag/aws:rds:primaryDBInstanceArn": arn("rds", "db:another")}
    assert evaluate(boundary, "secretsmanager:GetSecretValue", secret, context({**principal, **other})) != "allow"
    assert evaluate(boundary, "secretsmanager:GetSecretValue", secret, context(principal)) != "allow"


def is_wildcard(resource: str) -> bool:
    """Whether a resource is every resource, or every resource of a service or of a resource type, rather than a name or a prefix."""
    return resource == "*" or re.fullmatch(r"arn:aws:[a-z0-9-]+:[^:]*:[0-9]*:(?:[a-z-]+[/:])?\*", resource) is not None


def test_every_wildcard_resource_has_a_stated_reason(rendered: Path) -> None:
    """Each allow statement whose resource is a wildcard has a reason in WILDCARD_REASONS, and every reason belongs to such a statement; a "*" is also limited to the region or, in the boundary, to one role."""
    documents = {"deploy": deploy_policy(rendered), "plan": policy(rendered, "plan-policy.json"), "boundary": policy(rendered, "workload-boundary.json")}
    found = set()
    for name, document in documents.items():
        for statement in statements(document):
            if any(is_wildcard(resource) for resource in resources(statement)):
                found.add((name, statement["Sid"]))
                if "*" in resources(statement):
                    condition = statement.get("Condition", {})
                    limited = condition.get("StringEquals", {}).get("aws:RequestedRegion") == REGION or "aws:PrincipalArn" in condition.get("ArnEquals", {})
                    assert limited, (name, statement["Sid"])
    assert found == set(WILDCARD_REASONS), "a wildcard resource needs a reason, and a stale reason must go: %s" % (found ^ set(WILDCARD_REASONS))
