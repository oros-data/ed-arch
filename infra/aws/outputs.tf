output "account_id" {
  description = "Id of the account everything is created in."
  value       = var.account_id
}

output "region" {
  description = "Region of every resource."
  value       = var.region
}

output "receiver_role_arn" {
  description = "ARN of the IAM role the receiver Lambda function runs as."
  value       = aws_iam_role.receiver.arn
}

output "processor_role_arn" {
  description = "ARN of the IAM role the processor runs as."
  value       = aws_iam_role.processor.arn
}

output "scheduled_role_arn" {
  description = "ARN of the IAM role the scheduled tasks run as."
  value       = aws_iam_role.scheduled.arn
}

output "migrator_role_arn" {
  description = "ARN of the IAM role the migration task runs as."
  value       = aws_iam_role.migrator.arn
}

output "ecs_execution_role_arn" {
  description = "ARN of the role ECS starts the processor, migration, scheduled and reprocessor tasks with."
  value       = aws_iam_role.ecs_execution.arn
}

output "scheduler_role_arn" {
  description = "ARN of the role EventBridge Scheduler starts the scheduled and reprocessor tasks with."
  value       = aws_iam_role.scheduler.arn
}

output "schedule_group" {
  description = "Name of the EventBridge Scheduler schedule group of the scheduled tasks."
  value       = aws_scheduler_schedule_group.tasks.name
}

output "receiver_function_name" {
  description = "Name of the receiver Lambda function, which infra/aws/services creates; its log group and image pull policy already name it."
  value       = local.receiver_function_name
}

output "log_groups" {
  description = "CloudWatch log group names, per workload."
  value       = { for key, group in aws_cloudwatch_log_group.services : key => group.name }
}

output "ecs_cluster_arn" {
  description = "ARN of the ECS cluster the processor and the one-off tasks run in."
  value       = aws_ecs_cluster.main.arn
}

output "ecs_cluster_name" {
  description = "Name of the ECS cluster, for aws ecs run-task --cluster."
  value       = aws_ecs_cluster.main.name
}

output "task_subnet_ids" {
  description = "Subnets the ECS tasks run in."
  value       = local.task_subnet_ids
}

output "task_assign_public_ip" {
  description = "Whether the ECS tasks get a public IP (true in the created VPC, whose task subnets are public)."
  value       = local.assign_public_ip
}

output "processor_security_group_ids" {
  description = "Security groups of the processor."
  value       = concat([aws_security_group.processor.id], local.extra_task_security_ids)
}

output "scheduled_security_group_ids" {
  description = "Security groups of the scheduled tasks: HTTPS egress only, no Postgres."
  value       = concat([aws_security_group.scheduled.id], local.extra_task_security_ids)
}

output "database_task_security_group_ids" {
  description = "Security groups of the migration task and of the task that creates the Postgres users."
  value       = concat([aws_security_group.database_clients.id], local.extra_task_security_ids)
}

output "reprocessor_role_arn" {
  description = "ARN of the IAM role the reprocessor task runs as."
  value       = aws_iam_role.reprocessor.arn
}

output "sns_topic_arn" {
  description = "ARN of the receipts topic."
  value       = aws_sns_topic.receipts.arn
}

output "sqs_queue_url" {
  description = "URL of the processor's queue."
  value       = aws_sqs_queue.processor.id
}

output "sqs_dead_letter_queue_url" {
  description = "URL of the processor's dead-letter queue."
  value       = aws_sqs_queue.processor_dead_letter.id
}

output "dynamodb_checkpoint_table" {
  description = "Name of the DynamoDB table of the reprocessor's checkpoints, <dynamodb_table>-reprocessor-checkpoints; the reprocessor task reads it from DYNAMODB_CHECKPOINT_TABLE."
  value       = aws_dynamodb_table.reprocessor_checkpoints.name
}

output "dynamodb_table" {
  description = "Name of the DynamoDB table that holds the raw receipts."
  value       = aws_dynamodb_table.receipts.name
}

output "secret_arns" {
  description = "Secrets Manager ARNs created without any value; sender tokens other than the smoke test's are created by an operator."
  value       = { for key, secret in aws_secretsmanager_secret.service : key => secret.arn }
}

output "required_secret_names" {
  description = "Comma-separated Secrets Manager names that must hold a value before the services are deployed."
  value       = join(",", [for secret in aws_secretsmanager_secret.service : secret.name])
}

output "smoke_token_secret_name" {
  description = "Secrets Manager name of the sender token the deploy smoke test sends with."
  value       = aws_secretsmanager_secret.service["smoke_token"].name
}

output "ecr_repository_urls" {
  description = "ECR repository URL images are pushed to, per image."
  value       = { for image, repository in aws_ecr_repository.images : image => repository.repository_url }
}

output "ecr_registry_prefix" {
  description = "<registry host>/<ecr_repository_prefix>, under which each image's repository is <prefix>/<image>; infra/aws/deploy/push_images.sh pushes to it, as REGISTRY of infra/gcp/deploy/push_images.sh."
  value       = "${split("/", aws_ecr_repository.images["processor"].repository_url)[0]}/${var.ecr_repository_prefix}"
}

output "rds_postgres_endpoint" {
  description = "HOST:PORT of the RDS instance, null when var.rds_postgres is null."
  value       = var.rds_postgres == null ? null : module.rds_postgres[0].endpoint
}

output "rds_postgres_address" {
  description = "Host name of the RDS instance, null when var.rds_postgres is null."
  value       = var.rds_postgres == null ? null : module.rds_postgres[0].address
}

output "rds_postgres_port" {
  description = "Port of the RDS instance, null when var.rds_postgres is null."
  value       = var.rds_postgres == null ? null : module.rds_postgres[0].port
}

output "rds_postgres_resource_id" {
  description = "DbiResourceId of the RDS instance, as the rds-db:connect grants name it, null when var.rds_postgres is null."
  value       = var.rds_postgres == null ? null : module.rds_postgres[0].resource_id
}

output "rds_postgres_master_user_secret_arn" {
  description = "Secret holding the RDS instance's master password, null when var.rds_postgres is null."
  value       = var.rds_postgres == null ? null : module.rds_postgres[0].master_user_secret_arn
}

output "required_secret_arns" {
  description = "Comma-separated Secrets Manager ARNs that must hold a value before the services are deployed (infra/aws/deploy/verify_secrets.sh)."
  value       = join(",", [for secret in aws_secretsmanager_secret.service : secret.arn])
}

output "database_name" {
  description = "Name of the Postgres database, null when var.rds_postgres is null."
  value       = var.rds_postgres == null ? null : module.rds_postgres[0].database_name
}

output "processor_database_user" {
  description = "Postgres user of the processor, which logs in with an IAM token, null when var.rds_postgres is null."
  value       = var.rds_postgres == null ? null : var.rds_postgres.processor_username
}

output "migrator_database_user" {
  description = "Postgres user of the migrations, which logs in with an IAM token and owns the tables, null when var.rds_postgres is null."
  value       = var.rds_postgres == null ? null : var.rds_postgres.migrator_username
}

output "db_users_task_definition_arn" {
  description = "Task definition that creates the two Postgres users, run once with aws ecs run-task; null when var.rds_postgres is null."
  value       = var.rds_postgres == null ? null : aws_ecs_task_definition.db_users[0].arn
}
