locals {
  migrator_image        = "${local.base.ecr_repository_urls.migrator}@${var.image_digest}"
  migrator_database_url = "postgresql+psycopg://${urlencode(coalesce(local.base.migrator_database_user, "none"))}@${local.db_host}:${local.db_port}/${local.db_name}?sslmode=verify-full"
  migrate_command       = "alembic upgrade head && alembic check && python -m db.grants --role '${coalesce(local.base.processor_database_user, "none")}'"
}

resource "aws_ecs_task_definition" "migrator" {
  family                   = "ed-arch-migrator"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.task_cpu
  memory                   = var.task_memory_mb
  execution_role_arn       = local.base.ecs_execution_role_arn
  task_role_arn            = local.base.migrator_role_arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  container_definitions = jsonencode([
    {
      name      = "migrator"
      image     = local.migrator_image
      essential = true
      command   = ["sh", "-c", local.migrate_command]
      environment = [
        { name = "AWS_REGION", value = var.region },
        { name = "DATABASE_AUTH", value = "aws-iam" },
        { name = "DATABASE_URL", value = local.migrator_database_url },
        { name = "LOG_LEVEL", value = var.log_level },
      ]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = local.base.log_groups.migrator
          awslogs-region        = var.region
          awslogs-stream-prefix = "migrator"
        }
      }
    }
  ])

  lifecycle {
    precondition {
      condition     = local.has_db
      error_message = "infra/aws was applied with rds_postgres = null, so there is no Postgres to migrate; apply it with the default rds_postgres = {} first."
    }
  }
}
