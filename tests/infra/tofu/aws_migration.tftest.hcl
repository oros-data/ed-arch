mock_provider "aws" {
  mock_resource "aws_ecs_task_definition" {
    defaults = { arn = "arn:aws:ecs:xx-test-1:123456789012:task-definition/ed-arch-migrator:1" }
  }
}

variables {
  account_id   = "123456789012"
  region       = "xx-test-1"
  state_bucket = "test-bucket"
  image_digest = "sha256:3333333333333333333333333333333333333333333333333333333333333333"
}

override_data {
  target = data.terraform_remote_state.base
  values = {
    outputs = {
      migrator_role_arn       = "arn:aws:iam::123456789012:role/ed-arch-migrator"
      ecs_execution_role_arn  = "arn:aws:iam::123456789012:role/ed-arch-ecs-execution"
      rds_postgres_address    = "db.example.com"
      rds_postgres_port       = 5432
      database_name           = "edarch"
      processor_database_user = "edarch_processor"
      migrator_database_user  = "edarch_migrator"
      ecr_repository_urls = {
        migrator = "123456789012.dkr.ecr.xx-test-1.amazonaws.com/ed-arch/migrator"
      }
      log_groups = {
        migrator = "/ecs/ed-arch-migrator"
      }
    }
  }
}

run "migration_runs_the_pinned_image_as_the_migrator" {
  command = plan

  assert {
    condition = jsonencode({
      task_role      = aws_ecs_task_definition.migrator.task_role_arn
      execution_role = aws_ecs_task_definition.migrator.execution_role_arn
      image          = jsondecode(aws_ecs_task_definition.migrator.container_definitions)[0].image
      environment    = { for variable in jsondecode(aws_ecs_task_definition.migrator.container_definitions)[0].environment : variable.name => variable.value }
      }) == jsonencode({
      task_role      = "arn:aws:iam::123456789012:role/ed-arch-migrator"
      execution_role = "arn:aws:iam::123456789012:role/ed-arch-ecs-execution"
      image          = "123456789012.dkr.ecr.xx-test-1.amazonaws.com/ed-arch/migrator@sha256:3333333333333333333333333333333333333333333333333333333333333333"
      environment = {
        AWS_REGION    = "xx-test-1"
        DATABASE_AUTH = "aws-iam"
        DATABASE_URL  = "postgresql+psycopg://edarch_migrator@db.example.com:5432/edarch?sslmode=verify-full"
        LOG_LEVEL     = "INFO"
      }
    })
    error_message = "The migration must run the migrator image pinned by digest, as ed-arch-migrator, logging in to RDS with an IAM token over verify-full TLS."
  }
}

run "image_digest_is_validated" {
  command = plan

  variables {
    image_digest = "latest"
  }

  expect_failures = [var.image_digest]
}
