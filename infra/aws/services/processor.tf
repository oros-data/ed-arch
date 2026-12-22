locals {
  processor_database_url = "postgresql+psycopg://${urlencode(coalesce(local.base.processor_database_user, "none"))}@${local.db_host}:${local.db_port}/${local.db_name}?sslmode=verify-full"
  processor_health_check = ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"]
}

resource "aws_ecs_task_definition" "processor" {
  family                   = "ed-arch-processor"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.task_cpu
  memory                   = var.task_memory_mb
  execution_role_arn       = local.base.ecs_execution_role_arn
  task_role_arn            = local.base.processor_role_arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  container_definitions = jsonencode([
    {
      name      = "processor"
      image     = local.images.processor
      essential = true
      environment = concat(local.receipts_environment, [
        { name = "SQS_QUEUE_URL", value = local.base.sqs_queue_url },
        { name = "DATABASE_AUTH", value = "aws-iam" },
        { name = "DATABASE_URL", value = local.processor_database_url },
        { name = "IDENTIFIER_KEYS_SOURCE", value = "env" },
        { name = "PROCESSOR_HEALTH_PORT", value = "8000" },
      ])
      secrets = local.identifier_key_secrets
      healthCheck = {
        command     = local.processor_health_check
        interval    = 30
        timeout     = 5
        retries     = 3
        startPeriod = 30
      }
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = local.base.log_groups.processor
          awslogs-region        = var.region
          awslogs-stream-prefix = "processor"
        }
      }
    }
  ])

  lifecycle {
    precondition {
      condition     = local.has_db
      error_message = "infra/aws was applied with rds_postgres = null, so there is no Postgres for the processor; apply it with the default rds_postgres = {} first."
    }
  }
}

resource "aws_ecs_service" "processor" {
  name                               = "ed-arch-processor"
  cluster                            = local.base.ecs_cluster_arn
  task_definition                    = aws_ecs_task_definition.processor.arn
  desired_count                      = var.processor_desired_count
  launch_type                        = "FARGATE"
  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200
  propagate_tags                     = "SERVICE"
  wait_for_steady_state              = false

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = local.task_subnet
    security_groups  = local.base.processor_security_group_ids
    assign_public_ip = local.base.task_assign_public_ip
  }
}
