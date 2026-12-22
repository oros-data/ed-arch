output "endpoint" {
  description = "Address and port of the instance, as HOST:PORT."
  value       = aws_db_instance.postgres.endpoint
}

output "address" {
  description = "Host name of the instance."
  value       = aws_db_instance.postgres.address
}

output "port" {
  description = "Port the instance listens on."
  value       = aws_db_instance.postgres.port
}

output "database_name" {
  description = "Name of the database the migrations run against and the processor connects to."
  value       = aws_db_instance.postgres.db_name
}

output "resource_id" {
  description = "DbiResourceId of the instance, the part of the rds-db:connect ARN (arn:aws:rds-db:REGION:ACCOUNT:dbuser:RESOURCE_ID/USER) that names it."
  value       = aws_db_instance.postgres.resource_id
}

output "master_username" {
  description = "Master user name, used only by the one-off task that creates the Postgres users."
  value       = aws_db_instance.postgres.username
}

output "master_user_secret_arn" {
  description = "ARN of the Secrets Manager secret RDS keeps the master user password in."
  value       = aws_db_instance.postgres.master_user_secret[0].secret_arn
}
