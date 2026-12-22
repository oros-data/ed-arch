output "migrator_task_definition_arn" {
  description = "Task definition of the migration, run with infra/aws/deploy/run_task.sh before infra/aws/services is applied; the smoke test runs migrator.smoke from it too."
  value       = aws_ecs_task_definition.migrator.arn
}

output "image" {
  description = "Image the migration task runs, pinned by digest."
  value       = local.migrator_image
}
