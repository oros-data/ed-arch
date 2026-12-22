resource "google_service_account" "receiver" {
  account_id   = "ed-arch-receiver"
  display_name = "ed-arch receiver"
  description  = "Runs the receiver: creates receipt documents in Firestore and publishes to the receipts topic."

  depends_on = [google_project_service.required]
}

resource "google_service_account" "processor" {
  account_id   = "ed-arch-processor"
  display_name = "ed-arch processor"
  description  = "Runs the processor: pulls the receipts subscription, reads and updates receipt documents in Firestore and stores events in Postgres."

  depends_on = [google_project_service.required]
}

resource "google_service_account" "scheduler" {
  account_id   = "ed-arch-scheduler"
  display_name = "ed-arch scheduler"
  description  = "Used by Cloud Scheduler to start the scheduled Cloud Run jobs of infra/gcp/services; no code runs as it."

  depends_on = [google_project_service.required]
}

resource "google_service_account" "scheduled" {
  account_id   = "ed-arch-scheduled"
  display_name = "ed-arch scheduled"
  description  = "Runs the scheduled Cloud Run jobs of infra/gcp/services: publishes to the receipts topic and reads receipt documents; no Postgres access."

  depends_on = [google_project_service.required]
}

resource "google_service_account" "reprocessor" {
  account_id   = "ed-arch-reprocessor"
  display_name = "ed-arch reprocessor"
  description  = "Runs the reprocessor job: lists, reads and updates receipt documents in Firestore and publishes to the receipts topic."

  depends_on = [google_project_service.required]
}

resource "google_service_account" "migrator" {
  account_id   = "ed-arch-migrator"
  display_name = "ed-arch migrator"
  description  = "Runs the Alembic migrations and the processor's table grants in Postgres; no service runs as it."

  depends_on = [google_project_service.required]
}

locals {
  deployer_member = var.deploy_service_account == null ? null : "serviceAccount:${var.deploy_service_account}"
  runtime_service_accounts = {
    receiver    = google_service_account.receiver.name
    processor   = google_service_account.processor.name
    scheduler   = google_service_account.scheduler.name
    scheduled   = google_service_account.scheduled.name
    reprocessor = google_service_account.reprocessor.name
  }
  migrator_impersonators = toset(concat(
    var.migration_operators,
    local.deployer_member == null ? [] : [local.deployer_member],
  ))
}

resource "google_service_account_iam_member" "deployer_acts_as_runtime" {
  for_each = local.deployer_member == null ? {} : local.runtime_service_accounts

  service_account_id = each.value
  role               = "roles/iam.serviceAccountUser"
  member             = local.deployer_member
}

resource "google_service_account_iam_member" "migrator_impersonators" {
  for_each = local.migrator_impersonators

  service_account_id = google_service_account.migrator.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = each.value
}
