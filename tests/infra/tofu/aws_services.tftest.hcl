mock_provider "aws" {
  mock_resource "aws_ecs_task_definition" {
    defaults = { arn = "arn:aws:ecs:xx-test-1:123456789012:task-definition/ed-arch-scheduled-sweep:1" }
  }
}

variables {
  account_id   = "123456789012"
  region       = "xx-test-1"
  state_bucket = "test-bucket"
  image_digests = {
    receiver    = "sha256:1111111111111111111111111111111111111111111111111111111111111111"
    processor   = "sha256:2222222222222222222222222222222222222222222222222222222222222222"
    reprocessor = "sha256:3333333333333333333333333333333333333333333333333333333333333333"
  }
}

override_data {
  target = data.terraform_remote_state.base
  values = {
    outputs = {
      scheduled_role_arn           = "arn:aws:iam::123456789012:role/ed-arch-scheduled"
      reprocessor_role_arn         = "arn:aws:iam::123456789012:role/ed-arch-reprocessor"
      processor_role_arn           = "arn:aws:iam::123456789012:role/ed-arch-processor"
      migrator_role_arn            = "arn:aws:iam::123456789012:role/ed-arch-migrator"
      receiver_role_arn            = "arn:aws:iam::123456789012:role/ed-arch-receiver"
      ecs_execution_role_arn       = "arn:aws:iam::123456789012:role/ed-arch-ecs-execution"
      scheduler_role_arn           = "arn:aws:iam::123456789012:role/ed-arch-scheduler"
      ecs_cluster_arn              = "arn:aws:ecs:xx-test-1:123456789012:cluster/ed-arch"
      schedule_group               = "ed-arch"
      scheduled_security_group_ids = ["sg-scheduled"]
      processor_security_group_ids = ["sg-processor"]
      task_subnet_ids              = ["subnet-a"]
      task_assign_public_ip        = true
      sns_topic_arn                = "arn:aws:sns:xx-test-1:123456789012:events"
      sqs_queue_url                = "https://sqs.xx-test-1.amazonaws.com/123456789012/processer"
      dynamodb_table               = "receipts"
      dynamodb_checkpoint_table    = "receipts-reprocessor-checkpoints"
      receiver_function_name       = "ed-arch-receiver"
      rds_postgres_address         = "db.example.com"
      rds_postgres_port            = 5432
      database_name                = "edarch"
      processor_database_user      = "edarch_processor"
      migrator_database_user       = "edarch_migrator"
      ecr_repository_urls = {
        receiver    = "123456789012.dkr.ecr.xx-test-1.amazonaws.com/ed-arch-receiver"
        processor   = "123456789012.dkr.ecr.xx-test-1.amazonaws.com/ed-arch-processor"
        migrator    = "123456789012.dkr.ecr.xx-test-1.amazonaws.com/ed-arch-migrator"
        reprocessor = "123456789012.dkr.ecr.xx-test-1.amazonaws.com/ed-arch-reprocessor"
      }
      log_groups = {
        receiver    = "/aws/lambda/ed-arch-receiver"
        processor   = "/ecs/ed-arch-processor"
        migrator    = "/ecs/ed-arch-migrator"
        scheduled   = "/ecs/ed-arch-scheduled"
        reprocessor = "/ecs/ed-arch-reprocessor"
      }
      secret_arns = {
        identifier_encryption_keyring  = "arn:aws:secretsmanager:xx-test-1:123456789012:secret:a"
        identifier_blind_index_keyring = "arn:aws:secretsmanager:xx-test-1:123456789012:secret:b"
      }
    }
  }
}

run "images_are_pinned_by_digest" {
  command = plan

  variables {
    scheduled_tasks = {
      sweep = { schedule_expression = "rate(1 hour)", command = ["python", "-m", "processor.sweep"] }
    }
  }

  assert {
    condition = jsonencode({
      receiver  = aws_lambda_function.receiver.image_uri
      processor = jsondecode(aws_ecs_task_definition.processor.container_definitions)[0].image
      scheduled = jsondecode(aws_ecs_task_definition.scheduled["sweep"].container_definitions)[0].image
      }) == jsonencode({
      receiver  = "123456789012.dkr.ecr.xx-test-1.amazonaws.com/ed-arch-receiver@sha256:1111111111111111111111111111111111111111111111111111111111111111"
      processor = "123456789012.dkr.ecr.xx-test-1.amazonaws.com/ed-arch-processor@sha256:2222222222222222222222222222222222222222222222222222222222222222"
      scheduled = "123456789012.dkr.ecr.xx-test-1.amazonaws.com/ed-arch-processor@sha256:2222222222222222222222222222222222222222222222222222222222222222"
    })
    error_message = "The receiver, the processor and the scheduled tasks must name their image by the digest pushed for this commit, never by a tag."
  }
}

run "image_digests_are_validated" {
  command = plan

  variables {
    image_digests = {
      receiver    = "0123456789ab"
      processor   = "sha256:2222222222222222222222222222222222222222222222222222222222222222"
      reprocessor = "sha256:3333333333333333333333333333333333333333333333333333333333333333"
    }
  }

  expect_failures = [var.image_digests]
}

run "no_scheduled_tasks_by_default" {
  command = plan

  assert {
    condition     = length(var.scheduled_tasks) == 0 && length(aws_ecs_task_definition.scheduled) == 0 && length(aws_scheduler_schedule.scheduled) == 0
    error_message = "scheduled_tasks must be empty by default and create nothing."
  }
}

run "scheduled_task_runs_as_the_dedicated_role" {
  command = plan

  variables {
    scheduled_tasks = {
      sweep = { schedule_expression = "rate(1 hour)", command = ["python", "-m", "processor.sweep"] }
    }
  }

  assert {
    condition = jsonencode({
      task_role      = aws_ecs_task_definition.scheduled["sweep"].task_role_arn
      execution_role = aws_ecs_task_definition.scheduled["sweep"].execution_role_arn
      security       = aws_scheduler_schedule.scheduled["sweep"].target[0].ecs_parameters[0].network_configuration[0].security_groups
      subnets        = aws_scheduler_schedule.scheduled["sweep"].target[0].ecs_parameters[0].network_configuration[0].subnets
      scheduler_role = aws_scheduler_schedule.scheduled["sweep"].target[0].role_arn
      }) == jsonencode({
      task_role      = "arn:aws:iam::123456789012:role/ed-arch-scheduled"
      execution_role = "arn:aws:iam::123456789012:role/ed-arch-ecs-execution"
      security       = ["sg-scheduled"]
      subnets        = ["subnet-a"]
      scheduler_role = "arn:aws:iam::123456789012:role/ed-arch-scheduler"
    })
    error_message = "A scheduled task must run as ed-arch-scheduled in the scheduled security group, never as the processor or in its Postgres security group."
  }
}

run "scheduled_task_name_is_validated" {
  command = plan

  variables {
    scheduled_tasks = {
      Bad_Name = { schedule_expression = "rate(1 hour)", command = ["x"] }
    }
  }

  expect_failures = [var.scheduled_tasks]
}

run "reprocessor_task_runs_its_own_image_as_its_own_role_on_a_schedule" {
  command = plan

  assert {
    condition = {
      family         = aws_ecs_task_definition.reprocessor.family
      task_role      = aws_ecs_task_definition.reprocessor.task_role_arn
      execution_role = aws_ecs_task_definition.reprocessor.execution_role_arn
      image          = jsondecode(aws_ecs_task_definition.reprocessor.container_definitions)[0].image
      log_group      = jsondecode(aws_ecs_task_definition.reprocessor.container_definitions)[0].logConfiguration.options["awslogs-group"]
      schedule       = aws_scheduler_schedule.reprocessor[0].schedule_expression
      security       = aws_scheduler_schedule.reprocessor[0].target[0].ecs_parameters[0].network_configuration[0].security_groups
      scheduler_role = aws_scheduler_schedule.reprocessor[0].target[0].role_arn
      } == {
      family         = "ed-arch-reprocessor"
      task_role      = "arn:aws:iam::123456789012:role/ed-arch-reprocessor"
      execution_role = "arn:aws:iam::123456789012:role/ed-arch-ecs-execution"
      image          = "123456789012.dkr.ecr.xx-test-1.amazonaws.com/ed-arch-reprocessor@sha256:3333333333333333333333333333333333333333333333333333333333333333"
      log_group      = "/ecs/ed-arch-reprocessor"
      schedule       = "rate(15 minutes)"
      security       = toset(["sg-scheduled"])
      scheduler_role = "arn:aws:iam::123456789012:role/ed-arch-scheduler"
    }
    error_message = "The reprocessor must run the reprocessor image as ed-arch-reprocessor, log to its own group, and be started every 15 minutes by ed-arch-scheduler in the HTTPS-only security group."
  }

  assert {
    condition = {
      for entry in jsondecode(aws_ecs_task_definition.reprocessor.container_definitions)[0].environment : entry.name => entry.value
      if contains(["RECEIPT_STORE", "MESSAGING", "DYNAMODB_TABLE", "DYNAMODB_CHECKPOINT_TABLE", "SNS_TOPIC_ARN"], entry.name)
      } == {
      RECEIPT_STORE             = "dynamodb"
      MESSAGING                 = "aws"
      DYNAMODB_TABLE            = "receipts"
      DYNAMODB_CHECKPOINT_TABLE = "receipts-reprocessor-checkpoints"
      SNS_TOPIC_ARN             = "arn:aws:sns:xx-test-1:123456789012:events"
    }
    error_message = "The reprocessor must reach the receipts table, its checkpoint table and the receipts topic."
  }
}

run "reprocessor_settings_reach_the_task_and_the_schedule_can_be_left_out" {
  command = plan

  variables {
    reprocessor_settings            = { REPROCESSOR_PROJECT = "acme", REPROCESSOR_MAX_COUNT = "100" }
    reprocessor_schedule_expression = null
  }

  assert {
    condition = length(aws_scheduler_schedule.reprocessor) == 0 && contains(
      jsondecode(aws_ecs_task_definition.reprocessor.container_definitions)[0].environment,
      { name = "REPROCESSOR_PROJECT", value = "acme" }
    )
    error_message = "reprocessor_settings must become the task's environment, and a null schedule must create no schedule."
  }
}

run "reprocessor_settings_are_only_reprocessor_variables" {
  command = plan

  variables {
    reprocessor_settings = { DYNAMODB_TABLE = "other" }
  }

  expect_failures = [var.reprocessor_settings]
}
