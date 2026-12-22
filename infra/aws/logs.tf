locals {
  receiver_function_name = "ed-arch-receiver"
  log_groups = {
    receiver    = "/aws/lambda/${local.receiver_function_name}"
    processor   = "/ecs/ed-arch-processor"
    migrator    = "/ecs/ed-arch-migrator"
    db_users    = "/ecs/ed-arch-db-users"
    scheduled   = "/ecs/ed-arch-scheduled"
    reprocessor = "/ecs/ed-arch-reprocessor"
  }
}

resource "aws_cloudwatch_log_group" "services" {
  for_each = local.log_groups

  name              = each.value
  retention_in_days = var.log_retention_days
}
