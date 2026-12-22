mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{}" }
  }

  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:xx-test-1:123456789012:receipts" }
  }

  mock_resource "aws_db_instance" {
    defaults = { master_user_secret = [{ secret_arn = "arn:aws:secretsmanager:xx-test-1:123456789012:secret:master", kms_key_id = "k", secret_status = "active" }] }
  }
}

variables {
  account_id = "123456789012"
  region     = "xx-test-1"
}

override_data {
  target = data.aws_availability_zones.available
  values = { names = ["xx-test-1a", "xx-test-1b", "xx-test-1c"] }
}

override_resource {
  target = aws_iam_role.receiver
  values = { arn = "arn:aws:iam::123456789012:role/receiver", id = "receiver" }
}

override_resource {
  target = aws_iam_role.processor
  values = { arn = "arn:aws:iam::123456789012:role/processor", id = "processor" }
}

override_resource {
  target = aws_iam_role.scheduled
  values = { arn = "arn:aws:iam::123456789012:role/scheduled", id = "scheduled" }
}

override_resource {
  target = aws_iam_role.migrator
  values = { arn = "arn:aws:iam::123456789012:role/migrator", id = "migrator" }
}

override_resource {
  target = aws_iam_role.scheduler
  values = { arn = "arn:aws:iam::123456789012:role/scheduler", id = "scheduler" }
}

override_resource {
  target = aws_iam_role.ecs_execution
  values = { arn = "arn:aws:iam::123456789012:role/ecs_execution", id = "ecs_execution" }
}

override_resource {
  target = aws_iam_role.db_users_execution
  values = { arn = "arn:aws:iam::123456789012:role/db_users_execution", id = "db_users_execution" }
}

run "iam" {
  command = plan

  assert {
    condition = jsonencode({
      for name, role in {
        receiver           = aws_iam_role.receiver
        processor          = aws_iam_role.processor
        scheduled          = aws_iam_role.scheduled
        migrator           = aws_iam_role.migrator
        scheduler          = aws_iam_role.scheduler
        ecs_execution      = aws_iam_role.ecs_execution
        db_users_execution = aws_iam_role.db_users_execution
      } : name => role.name
      }) == jsonencode({
      receiver           = "ed-arch-receiver"
      processor          = "ed-arch-processor"
      scheduled          = "ed-arch-scheduled"
      migrator           = "ed-arch-migrator"
      scheduler          = "ed-arch-scheduler"
      ecs_execution      = "ed-arch-ecs-execution"
      db_users_execution = "ed-arch-db-users-execution"
    })
    error_message = "The IAM roles are not named ed-arch-<identity>."
  }

  assert {
    condition = jsonencode({
      for name, doc in {
        lambda        = data.aws_iam_policy_document.assume_lambda
        ecs_task      = data.aws_iam_policy_document.assume_ecs_task
        ecs_execution = data.aws_iam_policy_document.assume_ecs_execution
        scheduler     = data.aws_iam_policy_document.assume_scheduler
        } : name => {
        actions    = one(doc.statement).actions
        principals = [for p in one(doc.statement).principals : { type = p.type, identifiers = p.identifiers }]
        conditions = { for c in one(doc.statement).condition : c.variable => { test = c.test, values = c.values } }
      }
      }) == jsonencode({
      lambda = {
        actions    = ["sts:AssumeRole"]
        principals = [{ type = "Service", identifiers = ["lambda.amazonaws.com"] }]
        conditions = {}
      }
      ecs_task = {
        actions    = ["sts:AssumeRole"]
        principals = [{ type = "Service", identifiers = ["ecs-tasks.amazonaws.com"] }]
        conditions = {
          "aws:SourceAccount" = { test = "StringEquals", values = ["123456789012"] }
          "aws:SourceArn"     = { test = "ArnLike", values = ["arn:aws:ecs:xx-test-1:123456789012:*"] }
        }
      }
      ecs_execution = {
        actions    = ["sts:AssumeRole"]
        principals = [{ type = "Service", identifiers = ["ecs-tasks.amazonaws.com"] }]
        conditions = {}
      }
      scheduler = {
        actions    = ["sts:AssumeRole"]
        principals = [{ type = "Service", identifiers = ["scheduler.amazonaws.com"] }]
        conditions = {
          "aws:SourceAccount" = { test = "StringEquals", values = ["123456789012"] }
          "aws:SourceArn"     = { test = "ArnEquals", values = [aws_scheduler_schedule_group.tasks.arn] }
        }
      }
    })
    error_message = "A trust policy does not name exactly its service principal with the confused deputy conditions that service documents."
  }

  assert {
    condition = jsonencode({
      for statement in data.aws_iam_policy_document.scheduled.statement :
      statement.sid => { actions = sort(statement.actions), resources = sort(statement.resources) }
      }) == jsonencode({
      PublishReceipts = { actions = ["sns:Publish"], resources = [aws_sns_topic.receipts.arn] }
      ReadReceipts    = { actions = ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"], resources = [aws_dynamodb_table.receipts.arn] }
    })
    error_message = "ed-arch-scheduled must only publish to the receipts topic and read the receipts table, on exact ARNs."
  }

  assert {
    condition = length(setintersection(
      toset(flatten([for s in data.aws_iam_policy_document.processor.statement : s.actions])),
      toset(["sns:Publish", "dynamodb:Query", "dynamodb:Scan"]),
    )) == 0
    error_message = "ed-arch-processor must not be widened with what the scheduled tasks need."
  }

  assert {
    condition = jsonencode({
      for statement in data.aws_iam_policy_document.scheduler.statement : statement.sid => {
        actions   = sort(statement.actions)
        resources = sort(statement.resources)
      }
      }["PassTaskRoles"]) == jsonencode({
      actions   = ["iam:PassRole"]
      resources = sort([aws_iam_role.scheduled.arn, aws_iam_role.reprocessor.arn, aws_iam_role.ecs_execution.arn])
    })
    error_message = "ed-arch-scheduler must pass only the scheduled, reprocessor and execution roles."
  }

  assert {
    condition = jsonencode({
      for statement in data.aws_iam_policy_document.reprocessor.statement :
      statement.sid => { actions = sort(statement.actions), resources = sort(statement.resources) }
      }) == jsonencode({
      PublishReceipts       = { actions = ["sns:Publish"], resources = [aws_sns_topic.receipts.arn] }
      QueryReceiptsByStatus = { actions = ["dynamodb:Query"], resources = ["${aws_dynamodb_table.receipts.arn}/index/status-received_at"] }
      UpdateReceipts        = { actions = ["dynamodb:UpdateItem"], resources = [aws_dynamodb_table.receipts.arn] }
      KeepCheckpoints       = { actions = ["dynamodb:DeleteItem", "dynamodb:GetItem", "dynamodb:UpdateItem"], resources = [aws_dynamodb_table.reprocessor_checkpoints.arn] }
    })
    error_message = "ed-arch-reprocessor must only publish, query the status index, update receipts and keep its checkpoints, on exact ARNs; it never reads a receipt body or scans the table."
  }

  assert {
    condition     = toset([for s in data.aws_iam_policy_document.ecs_execution.statement : s.sid]) == toset(["GetRegistryToken", "PullTaskImages", "WriteTaskLogs", "InjectIdentifierKeys"])
    error_message = "ed-arch-ecs-execution gained or lost a statement."
  }

  assert {
    condition = toset(flatten([
      for s in data.aws_iam_policy_document.ecs_execution.statement : s.resources if s.sid == "WriteTaskLogs"
    ])) == toset([for name in ["processor", "migrator", "scheduled", "reprocessor"] : "${aws_cloudwatch_log_group.services[name].arn}:*"])
    error_message = "ed-arch-ecs-execution must write the logs of the processor, migrator, scheduled and reprocessor tasks."
  }

  assert {
    condition     = output.receiver_function_name == "ed-arch-receiver"
    error_message = "The receiver function must be named like the Cloud Run receiver service."
  }

  assert {
    condition = alltrue([
      for role in [
        aws_iam_role.receiver,
        aws_iam_role.processor,
        aws_iam_role.scheduled,
        aws_iam_role.reprocessor,
        aws_iam_role.migrator,
        aws_iam_role.scheduler,
        aws_iam_role.ecs_execution,
        aws_iam_role.db_users_execution,
      ] : role.permissions_boundary == "arn:aws:iam::123456789012:policy/ed-arch-workload-boundary"
    ])
    error_message = "Every ed-arch role must carry the workload permissions boundary, or the deploy role cannot create it."
  }
}

run "receipt_index_projects_only_the_listed_fields" {
  command = plan

  assert {
    condition = [
      for index in aws_dynamodb_table.receipts.global_secondary_index : index.projection_type if index.name == "status-received_at"
    ] == ["INCLUDE"]
    error_message = "the status-received_at index must project INCLUDE, never ALL"
  }

  assert {
    condition = [
      for index in aws_dynamodb_table.receipts.global_secondary_index : index.non_key_attributes if index.name == "status-received_at"
    ] == [toset(["project", "source", "dedup_key", "error_type", "republish_count", "republished_at", "publish_failure_count", "dead_reason", "store_version"])]
    error_message = "the status-received_at index must project the reprocessor's listed fields and not the body"
  }
}
