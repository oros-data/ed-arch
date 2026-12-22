resource "google_firestore_database" "default" {
  name                    = "(default)"
  location_id             = coalesce(var.firestore_location, var.region)
  type                    = "FIRESTORE_NATIVE"
  delete_protection_state = "DELETE_PROTECTION_ENABLED"
  deletion_policy         = "ABANDON"

  depends_on = [google_project_service.required]
}

resource "google_project_iam_custom_role" "receipt_writer" {
  role_id     = "edArchReceiptWriter"
  title       = "ed-arch receipt writer"
  description = "Create Firestore documents, what the receiver needs to store a receipt; it cannot read, overwrite or delete them."
  permissions = ["datastore.entities.create"]

  depends_on = [google_project_service.required]
}

resource "google_project_iam_custom_role" "receipt_updater" {
  role_id     = "edArchReceiptUpdater"
  title       = "ed-arch receipt updater"
  description = "Read and update Firestore documents, what the processor needs to mark a receipt processed; it cannot create or delete them."
  permissions = ["datastore.entities.get", "datastore.entities.update"]

  depends_on = [google_project_service.required]
}

resource "google_project_iam_custom_role" "receipt_reader" {
  role_id     = "edArchReceiptReader"
  title       = "ed-arch receipt reader"
  description = "Read and list Firestore documents, what the scheduled jobs need to find receipts left received; it cannot write or delete them."
  permissions = ["datastore.entities.get", "datastore.entities.list"]

  depends_on = [google_project_service.required]
}

resource "google_project_iam_custom_role" "receipt_reprocessor" {
  role_id     = "edArchReceiptReprocessor"
  title       = "ed-arch receipt reprocessor"
  description = "Query, read and update Firestore documents, what the reprocessor needs to find receipts by status and move them back to received; it cannot create or delete them."
  permissions = ["datastore.entities.get", "datastore.entities.list", "datastore.entities.update"]

  depends_on = [google_project_service.required]
}

locals {
  receipt_list_indexes = {
    status                = ["status", "received_at"]
    project_status        = ["project", "status", "received_at"]
    source_status         = ["source", "status", "received_at"]
    project_source_status = ["project", "source", "status", "received_at"]
  }
}

resource "google_firestore_index" "receipts_by_status" {
  for_each = local.receipt_list_indexes

  database    = google_firestore_database.default.name
  collection  = var.firestore_collection
  query_scope = "COLLECTION"

  dynamic "fields" {
    for_each = each.value

    content {
      field_path = fields.value
      order      = "ASCENDING"
    }
  }
}

resource "google_firestore_document" "reprocessor_checkpoints" {
  database    = google_firestore_database.default.name
  collection  = "${var.firestore_collection}-reprocessor"
  document_id = "checkpoints"
  fields      = jsonencode({ checkpoints = { mapValue = { fields = {} } } })

  lifecycle {
    ignore_changes = [fields]
  }
}

locals {
  firestore_database_condition = "resource.name == \"projects/${var.project_id}/databases/${google_firestore_database.default.name}\""
}

resource "google_project_iam_member" "receiver_firestore" {
  project = var.project_id
  role    = google_project_iam_custom_role.receipt_writer.id
  member  = google_service_account.receiver.member

  condition {
    title      = "ed-arch-firestore-default-database"
    expression = local.firestore_database_condition
  }
}

resource "google_project_iam_member" "processor_firestore" {
  project = var.project_id
  role    = google_project_iam_custom_role.receipt_updater.id
  member  = google_service_account.processor.member

  condition {
    title      = "ed-arch-firestore-default-database"
    expression = local.firestore_database_condition
  }
}

resource "google_project_iam_member" "scheduled_firestore" {
  project = var.project_id
  role    = google_project_iam_custom_role.receipt_reader.id
  member  = google_service_account.scheduled.member

  condition {
    title      = "ed-arch-firestore-default-database"
    expression = local.firestore_database_condition
  }
}

resource "google_project_iam_member" "reprocessor_firestore" {
  project = var.project_id
  role    = google_project_iam_custom_role.receipt_reprocessor.id
  member  = google_service_account.reprocessor.member

  condition {
    title      = "ed-arch-firestore-default-database"
    expression = local.firestore_database_condition
  }
}
