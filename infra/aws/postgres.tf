module "rds_postgres" {
  source = "./modules/rds_postgres"
  count  = var.rds_postgres == null ? 0 : 1

  identifier            = var.rds_postgres.identifier
  engine_version        = var.rds_postgres.engine_version
  instance_class        = var.rds_postgres.instance_class
  allocated_storage     = var.rds_postgres.allocated_storage
  backup_retention_days = var.rds_postgres.backup_retention_days
  database_name         = var.rds_postgres.database_name
  master_username       = var.rds_postgres.master_username
  deletion_protection   = var.rds_postgres.deletion_protection
  subnet_ids            = local.database_subnet_ids
  security_group_ids    = [aws_security_group.postgres.id]
}

locals {
  create_database_users_sql = var.rds_postgres == null ? null : <<-SQL
    DO $$
    BEGIN
      IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '${var.rds_postgres.migrator_username}') THEN
        CREATE ROLE ${var.rds_postgres.migrator_username} LOGIN;
      END IF;
      IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '${var.rds_postgres.processor_username}') THEN
        CREATE ROLE ${var.rds_postgres.processor_username} LOGIN;
      END IF;
    END
    $$;
    GRANT rds_iam TO ${var.rds_postgres.migrator_username}, ${var.rds_postgres.processor_username};
    GRANT CONNECT ON DATABASE ${var.rds_postgres.database_name} TO ${var.rds_postgres.migrator_username}, ${var.rds_postgres.processor_username};
    GRANT USAGE, CREATE ON SCHEMA public TO ${var.rds_postgres.migrator_username};
  SQL
}

resource "aws_ecs_task_definition" "db_users" {
  count = var.rds_postgres == null ? 0 : 1

  family                   = "ed-arch-db-users"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = aws_iam_role.db_users_execution.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  container_definitions = jsonencode([
    {
      name      = "psql"
      image     = var.postgres_client_image
      essential = true
      command   = ["psql", "--no-psqlrc", "--set", "ON_ERROR_STOP=1", "--command", local.create_database_users_sql]
      environment = [
        { name = "PGHOST", value = module.rds_postgres[0].address },
        { name = "PGPORT", value = tostring(module.rds_postgres[0].port) },
        { name = "PGDATABASE", value = module.rds_postgres[0].database_name },
        { name = "PGUSER", value = module.rds_postgres[0].master_username },
        { name = "PGSSLMODE", value = "require" },
      ]
      secrets = [
        { name = "PGPASSWORD", valueFrom = "${module.rds_postgres[0].master_user_secret_arn}:password::" },
      ]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.services["db_users"].name
          awslogs-region        = var.region
          awslogs-stream-prefix = "db-users"
        }
      }
    }
  ])
}
