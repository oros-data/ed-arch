locals {
  service_secrets = {
    identifier_encryption_keyring  = var.identifier_encryption_keyring_secret_id
    identifier_blind_index_keyring = var.identifier_blind_index_keyring_secret_id
    smoke_token                    = var.smoke_token_secret_id
  }
  sender_token_secret_names = "projects/${data.google_project.current.number}/secrets/${var.sender_token_secret_prefix}"
}

resource "google_secret_manager_secret" "service" {
  for_each = local.service_secrets

  secret_id = each.value

  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }

  depends_on = [google_project_service.required]
}

resource "google_project_iam_member" "receiver_sender_tokens" {
  project = var.project_id
  role    = "roles/secretmanager.secretAccessor"
  member  = google_service_account.receiver.member

  condition {
    title       = "ed-arch-sender-tokens"
    description = "Only the secrets named ${var.sender_token_secret_prefix}<project>--<source>; a missing one then reads as NotFound (401) instead of PermissionDenied (503)."
    expression  = "resource.name.startsWith(\"${local.sender_token_secret_names}\")"
  }
}

resource "google_secret_manager_secret_iam_member" "processor_keyrings" {
  for_each = toset(["identifier_encryption_keyring", "identifier_blind_index_keyring"])

  secret_id = google_secret_manager_secret.service[each.value].id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.processor.member
}

resource "google_secret_manager_secret_iam_member" "deployer_smoke_token" {
  count = local.deployer_member == null ? 0 : 1

  secret_id = google_secret_manager_secret.service["smoke_token"].id
  role      = "roles/secretmanager.secretAccessor"
  member    = local.deployer_member
}
