resource "aws_ecs_task_definition" "scheduled" {
  for_each = var.scheduled_tasks

  family                   = "ed-arch-scheduled-${each.key}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.task_cpu
  memory                   = var.task_memory_mb
  execution_role_arn       = local.base.ecs_execution_role_arn
  task_role_arn            = local.base.scheduled_role_arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  container_definitions = jsonencode([
    {
      name      = each.key
      image     = local.images.processor
      essential = true
      command   = each.value.command
      environment = concat(local.receipts_environment, [
        { name = "SQS_QUEUE_URL", value = local.base.sqs_queue_url },
        { name = "SNS_TOPIC_ARN", value = local.base.sns_topic_arn },
      ])
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = local.base.log_groups.scheduled
          awslogs-region        = var.region
          awslogs-stream-prefix = each.key
        }
      }
    }
  ])
}

resource "aws_scheduler_schedule" "scheduled" {
  for_each = var.scheduled_tasks

  name                         = "ed-arch-${each.key}"
  group_name                   = local.base.schedule_group
  schedule_expression          = each.value.schedule_expression
  schedule_expression_timezone = "UTC"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = local.base.ecs_cluster_arn
    role_arn = local.base.scheduler_role_arn

    ecs_parameters {
      task_definition_arn = aws_ecs_task_definition.scheduled[each.key].arn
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
