output "receiver_url" {
  description = "HTTPS URL senders post events to, as <url><project>/<source> with the X-Webhook-Token header (the Function URL ends with a slash)."
  value       = aws_lambda_function_url.receiver.function_url
}

output "processor_service" {
  description = "Name of the processor's ECS service."
  value       = aws_ecs_service.processor.name
}

output "scheduled_task_definition_arns" {
  description = "Task definition of each scheduled task, by name."
  value       = { for name, task in aws_ecs_task_definition.scheduled : name => task.arn }
}

output "processor_task_definition_arn" {
  description = "Task definition the processor service runs, which infra/aws/deploy/wait_processor.sh waits for."
  value       = aws_ecs_task_definition.processor.arn
}

output "images" {
  description = "Image of the receiver and of the processor (and the scheduled tasks), pinned by digest."
  value       = local.images
}

output "reprocessor_task_definition_arn" {
  description = "Task definition of the reprocessor, which EventBridge Scheduler starts and an operator runs by hand with aws ecs run-task, overriding REPROCESSOR_* per run."
  value       = aws_ecs_task_definition.reprocessor.arn
}
