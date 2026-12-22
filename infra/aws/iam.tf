locals {
  workload_boundary_arn = "arn:aws:iam::${var.account_id}:policy/ed-arch-workload-boundary"
  rds_user_arn_prefix   = var.rds_postgres == null ? null : "arn:aws:rds-db:${var.region}:${var.account_id}:dbuser:${module.rds_postgres[0].resource_id}"
  keyring_secret_arns = [
    aws_secretsmanager_secret.service["identifier_encryption_keyring"].arn,
    aws_secretsmanager_secret.service["identifier_blind_index_keyring"].arn,
  ]
}

data "aws_iam_policy_document" "assume_lambda" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "assume_ecs_task" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.account_id]
    }

    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:aws:ecs:${var.region}:${var.account_id}:*"]
    }
  }
}

data "aws_iam_policy_document" "assume_ecs_execution" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "assume_scheduler" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.account_id]
    }

    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_scheduler_schedule_group.tasks.arn]
    }
  }
}

resource "aws_iam_role" "receiver" {
  name                 = "ed-arch-receiver"
  description          = "Runs the receiver Lambda function: puts receipt items in DynamoDB, publishes to the receipts topic and writes its logs."
  assume_role_policy   = data.aws_iam_policy_document.assume_lambda.json
  permissions_boundary = local.workload_boundary_arn
}

resource "aws_iam_role" "processor" {
  name                 = "ed-arch-processor"
  description          = "Runs the processor ECS tasks: receives from the receipts queue, reads and updates receipt items in DynamoDB and logs in to Postgres as its own user."
  assume_role_policy   = data.aws_iam_policy_document.assume_ecs_task.json
  permissions_boundary = local.workload_boundary_arn
}

resource "aws_iam_role" "scheduled" {
  name                 = "ed-arch-scheduled"
  description          = "Runs the scheduled ECS tasks: republishes receipts to the receipts topic and reads the receipt items; no Postgres access."
  assume_role_policy   = data.aws_iam_policy_document.assume_ecs_task.json
  permissions_boundary = local.workload_boundary_arn
}

resource "aws_iam_role" "migrator" {
  name                 = "ed-arch-migrator"
  description          = "Runs the migration ECS task: logs in to Postgres as the migration user, which owns the tables; nothing else."
  assume_role_policy   = data.aws_iam_policy_document.assume_ecs_task.json
  permissions_boundary = local.workload_boundary_arn
}

resource "aws_iam_role" "ecs_execution" {
  name                 = "ed-arch-ecs-execution"
  description          = "Used by ECS, not by the code, to start the processor, migration, scheduled and reprocessor tasks: pulls their images, writes their logs and injects the two key rings."
  assume_role_policy   = data.aws_iam_policy_document.assume_ecs_execution.json
  permissions_boundary = local.workload_boundary_arn
}

resource "aws_iam_role" "db_users_execution" {
  name                 = "ed-arch-db-users-execution"
  description          = "Used by ECS, not by the code, to start the one-off task that creates the Postgres users: writes its logs and injects the RDS master password."
  assume_role_policy   = data.aws_iam_policy_document.assume_ecs_execution.json
  permissions_boundary = local.workload_boundary_arn
}

resource "aws_iam_role" "scheduler" {
  name                 = "ed-arch-scheduler"
  description          = "Used by EventBridge Scheduler to start the scheduled and reprocessor ECS tasks of the ed-arch schedule group."
  assume_role_policy   = data.aws_iam_policy_document.assume_scheduler.json
  permissions_boundary = local.workload_boundary_arn
}

resource "aws_iam_role" "reprocessor" {
  name                 = "ed-arch-reprocessor"
  description          = "Runs the reprocessor task: queries receipts by status in DynamoDB, updates them, keeps its checkpoints and publishes to the receipts topic."
  assume_role_policy   = data.aws_iam_policy_document.assume_ecs_task.json
  permissions_boundary = local.workload_boundary_arn
}

data "aws_iam_policy_document" "receiver" {
  statement {
    sid       = "PublishReceipts"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.receipts.arn]
  }

  statement {
    sid       = "PutReceipts"
    actions   = ["dynamodb:PutItem"]
    resources = [aws_dynamodb_table.receipts.arn]
  }

  statement {
    sid       = "ReadSenderTokens"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = ["arn:aws:secretsmanager:${var.region}:${var.account_id}:secret:${var.sender_token_secret_prefix}*"]
  }

  statement {
    sid       = "WriteLogs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.services["receiver"].arn}:*"]
  }
}

data "aws_iam_policy_document" "processor" {
  statement {
    sid = "ConsumeReceipts"
    actions = [
      "sqs:ChangeMessageVisibility",
      "sqs:DeleteMessage",
      "sqs:GetQueueAttributes",
      "sqs:GetQueueUrl",
      "sqs:ReceiveMessage",
    ]
    resources = [aws_sqs_queue.processor.arn]
  }

  statement {
    sid       = "ReadAndUpdateReceipts"
    actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.receipts.arn]
  }

  statement {
    sid       = "ReadIdentifierKeys"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = local.keyring_secret_arns
  }

  dynamic "statement" {
    for_each = var.rds_postgres == null ? [] : [var.rds_postgres.processor_username]

    content {
      sid       = "ConnectAsProcessorUser"
      actions   = ["rds-db:connect"]
      resources = ["${local.rds_user_arn_prefix}/${statement.value}"]
    }
  }
}

data "aws_iam_policy_document" "scheduled" {
  statement {
    sid       = "PublishReceipts"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.receipts.arn]
  }

  statement {
    sid       = "ReadReceipts"
    actions   = ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"]
    resources = [aws_dynamodb_table.receipts.arn]
  }
}

data "aws_iam_policy_document" "reprocessor" {
  statement {
    sid       = "PublishReceipts"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.receipts.arn]
  }

  statement {
    sid       = "QueryReceiptsByStatus"
    actions   = ["dynamodb:Query"]
    resources = ["${aws_dynamodb_table.receipts.arn}/index/status-received_at"]
  }

  statement {
    sid       = "UpdateReceipts"
    actions   = ["dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.receipts.arn]
  }

  statement {
    sid       = "KeepCheckpoints"
    actions   = ["dynamodb:DeleteItem", "dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.reprocessor_checkpoints.arn]
  }
}

data "aws_iam_policy_document" "migrator" {
  count = var.rds_postgres == null ? 0 : 1

  statement {
    sid       = "ConnectAsMigratorUser"
    actions   = ["rds-db:connect"]
    resources = ["${local.rds_user_arn_prefix}/${var.rds_postgres.migrator_username}"]
  }
}

data "aws_iam_policy_document" "ecs_execution" {
  statement {
    sid       = "GetRegistryToken"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }

  statement {
    sid = "PullTaskImages"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:BatchGetImage",
      "ecr:GetDownloadUrlForLayer",
    ]
    resources = [
      aws_ecr_repository.images["processor"].arn,
      aws_ecr_repository.images["migrator"].arn,
      aws_ecr_repository.images["reprocessor"].arn,
    ]
  }

  statement {
    sid     = "WriteTaskLogs"
    actions = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = [
      for name in ["processor", "migrator", "scheduled", "reprocessor"] : "${aws_cloudwatch_log_group.services[name].arn}:*"
    ]
  }

  statement {
    sid       = "InjectIdentifierKeys"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = local.keyring_secret_arns
  }
}

data "aws_iam_policy_document" "db_users_execution" {
  statement {
    sid       = "WriteTaskLogs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.services["db_users"].arn}:*"]
  }

  dynamic "statement" {
    for_each = var.rds_postgres == null ? [] : [module.rds_postgres[0].master_user_secret_arn]

    content {
      sid       = "InjectMasterPassword"
      actions   = ["secretsmanager:GetSecretValue"]
      resources = [statement.value]
    }
  }
}

data "aws_iam_policy_document" "scheduler" {
  statement {
    sid       = "RunScheduledTasks"
    actions   = ["ecs:RunTask"]
    resources = ["arn:aws:ecs:${var.region}:${var.account_id}:task-definition/ed-arch-scheduled-*"]

    condition {
      test     = "ArnEquals"
      variable = "ecs:cluster"
      values   = [aws_ecs_cluster.main.arn]
    }
  }

  statement {
    sid       = "RunTheReprocessor"
    actions   = ["ecs:RunTask"]
    resources = ["arn:aws:ecs:${var.region}:${var.account_id}:task-definition/ed-arch-reprocessor:*"]

    condition {
      test     = "ArnEquals"
      variable = "ecs:cluster"
      values   = [aws_ecs_cluster.main.arn]
    }
  }

  statement {
    sid       = "PassTaskRoles"
    actions   = ["iam:PassRole"]
    resources = [aws_iam_role.scheduled.arn, aws_iam_role.reprocessor.arn, aws_iam_role.ecs_execution.arn]

    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["ecs-tasks.amazonaws.com"]
    }
  }
}

locals {
  role_policies = merge(
    {
      receiver           = { role = aws_iam_role.receiver.id, policy = data.aws_iam_policy_document.receiver.json }
      processor          = { role = aws_iam_role.processor.id, policy = data.aws_iam_policy_document.processor.json }
      ecs_execution      = { role = aws_iam_role.ecs_execution.id, policy = data.aws_iam_policy_document.ecs_execution.json }
      db_users_execution = { role = aws_iam_role.db_users_execution.id, policy = data.aws_iam_policy_document.db_users_execution.json }
      reprocessor        = { role = aws_iam_role.reprocessor.id, policy = data.aws_iam_policy_document.reprocessor.json }
      scheduled          = { role = aws_iam_role.scheduled.id, policy = data.aws_iam_policy_document.scheduled.json }
      scheduler          = { role = aws_iam_role.scheduler.id, policy = data.aws_iam_policy_document.scheduler.json }
    },
    var.rds_postgres == null ? {} : {
      migrator = { role = aws_iam_role.migrator.id, policy = data.aws_iam_policy_document.migrator[0].json }
    },
  )
}

resource "aws_iam_role_policy" "roles" {
  for_each = local.role_policies

  name   = each.value.role
  role   = each.value.role
  policy = each.value.policy
}
