output "connection_name" {
  description = "Instance connection name, PROJECT:REGION:INSTANCE, for the Cloud SQL connectors and Auth Proxy."
  value       = google_sql_database_instance.postgres.connection_name
}

output "instance_name" {
  description = "Name of the instance, for the database users created next to it."
  value       = google_sql_database_instance.postgres.name
}

output "database_name" {
  description = "Name of the database the migrations run against and the processor connects to."
  value       = google_sql_database.edarch.name
}
