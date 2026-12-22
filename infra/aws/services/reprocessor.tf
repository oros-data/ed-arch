locals {
  reprocessor_environment = concat(local.receipts_environment, [
    { name = "DYNAMODB_CHECKPOINT_TABLE", value = local.base.dynamodb_checkpoint_table },
    { name = "SNS_TOPIC_ARN", value = local.base.sns_topic_arn },
    ], [
    for name, value in var.reprocessor_settings : { name = name, value = value }
  ])
}

resource "aws_ecs_task_definition" "reprocessor" {
  family                   = "ed-arch-reprocessor"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.task_cpu
  memory                   = var.task_memory_mb
  execution_role_arn       = local.base.ecs_execution_role_arn
  task_role_arn            = local.base.reprocessor_role_arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  container_definitions = jsonencode([
    {
      name        = "reprocessor"
      image       = local.images.reprocessor
      essential   = true
      environment = local.reprocessor_environment
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = local.base.log_groups.reprocessor
          awslogs-region        = var.region
          awslogs-stream-prefix = "reprocessor"
        }
      }
    }
  ])
}

resource "aws_scheduler_schedule" "reprocessor" {
  count = var.reprocessor_schedule_expression == null ? 0 : 1

  name                         = "ed-arch-reprocessor"
  group_name                   = local.base.schedule_group
  schedule_expression          = var.reprocessor_schedule_expression
  schedule_expression_timezone = "UTC"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = local.base.ecs_cluster_arn
    role_arn = local.base.scheduler_role_arn

    ecs_parameters {
      task_definition_arn = aws_ecs_task_definition.reprocessor.arn
      launch_type         = "FARGATE"

      network_configuration {
        subnets          = local.task_subnet
        security_groups  = local.base.scheduled_security_group_ids
        assign_public_ip = local.base.task_assign_public_ip
      }
    }

    retry_policy {
      maximum_retry_attempts = 0
    }
  }
}
