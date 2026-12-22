output "project_id" {
  description = "Id of the project everything is created in."
  value       = var.project_id
}

output "region" {
  description = "Region of the regional resources."
  value       = var.region
}

output "receiver_service_account" {
  description = "Email of the service account the receiver runs as."
  value       = google_service_account.receiver.email
}

output "processor_service_account" {
  description = "Email of the service account the processor runs as."
  value       = google_service_account.processor.email
}

output "scheduler_service_account" {
  description = "Email of the service account Cloud Scheduler starts the scheduled Cloud Run jobs as."
  value       = google_service_account.scheduler.email
}

output "scheduled_service_account" {
  description = "Email of the service account the scheduled Cloud Run jobs run as."
  value       = google_service_account.scheduled.email
}

output "reprocessor_service_account" {
  description = "Email of the service account the reprocessor job runs as."
  value       = google_service_account.reprocessor.email
}

output "migrator_service_account" {
  description = "Email of the service account the migrations and grants run as, through cloud-sql-proxy impersonation."
  value       = google_service_account.migrator.email
}

output "pubsub_topic" {
  description = "Full id of the receipts topic."
  value       = google_pubsub_topic.receipts.id
}

output "pubsub_topic_name" {
  description = "Short name of the receipts topic, as PUBSUB_TOPIC reads it."
  value       = google_pubsub_topic.receipts.name
}

output "pubsub_subscription" {
  description = "Full id of the processor's subscription."
  value       = google_pubsub_subscription.processor.id
}

output "pubsub_subscription_name" {
  description = "Short name of the processor's subscription, as PUBSUB_SUBSCRIPTION reads it."
  value       = google_pubsub_subscription.processor.name
}

output "pubsub_dead_letter_subscription" {
  description = "Full id of the subscription that keeps the dead-lettered messages."
  value       = google_pubsub_subscription.dead_letter.id
}

output "firestore_database" {
  description = "Name of the Firestore database the services use."
  value       = google_firestore_database.default.name
}

output "firestore_checkpoint_document" {
  description = "<collection>/<document> of the reprocessor's checkpoints, <firestore_collection>-reprocessor/checkpoints; the reprocessor job reads it from FIRESTORE_CHECKPOINT_DOCUMENT."
  value       = "${google_firestore_document.reprocessor_checkpoints.collection}/${google_firestore_document.reprocessor_checkpoints.document_id}"
}

output "secret_ids" {
  description = "Secret Manager ids created without any value; sender tokens other than the smoke test's are created by an operator."
  value       = { for key, secret in google_secret_manager_secret.service : key => secret.secret_id }
}

output "artifact_registry_url" {
  description = "Docker registry path images are pushed to, as REGION-docker.pkg.dev/PROJECT/REPOSITORY."
  value       = "${google_artifact_registry_repository.images.location}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}"
}

output "cloud_sql_connection_name" {
  description = "Connection name of the Cloud SQL instance, PROJECT:REGION:INSTANCE, null when var.cloud_sql is null."
  value       = var.cloud_sql == null ? null : module.cloud_sql[0].connection_name
}

output "database_name" {
  description = "Name of the Postgres database, null when var.cloud_sql is null."
  value       = var.cloud_sql == null ? null : module.cloud_sql[0].database_name
}

output "processor_database_user" {
  description = "Postgres user of the processor (its service account email without .gserviceaccount.com), null when var.cloud_sql is null."
  value       = var.cloud_sql == null ? null : google_sql_user.processor[0].name
}

output "migrator_database_user" {
  description = "Postgres user of the migration identity, null when var.cloud_sql is null."
  value       = var.cloud_sql == null ? null : google_sql_user.migrator[0].name
}

output "required_secret_ids" {
  description = "Comma-separated Secret Manager ids that must hold a value before the services are deployed (infra/gcp/deploy/verify_secrets.sh)."
  value       = join(",", [for secret in google_secret_manager_secret.service : secret.secret_id])
}

output "smoke_token_secret_id" {
  description = "Secret Manager id of the sender token the deploy smoke test sends with."
  value       = google_secret_manager_secret.service["smoke_token"].secret_id
}
