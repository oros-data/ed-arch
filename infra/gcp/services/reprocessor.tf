locals {
  reprocessor_environment = merge(
    {
      RECEIPT_STORE                 = "firestore"
      MESSAGING                     = "pubsub"
      FIRESTORE_PROJECT_ID          = var.project_id
      FIRESTORE_COLLECTION          = var.firestore_collection
      FIRESTORE_CHECKPOINT_DOCUMENT = local.base.firestore_checkpoint_document
      PUBSUB_PROJECT_ID             = var.project_id
      PUBSUB_TOPIC                  = local.base.pubsub_topic_name
      LOG_LEVEL                     = var.log_level
    },
    var.reprocessor_settings,
  )
}

resource "google_cloud_run_v2_job" "reprocessor" {
  name                = "ed-arch-reprocessor"
  location            = var.region
  deletion_protection = false

  template {
    task_count = 1

    template {
      service_account = local.base.reprocessor_service_account
      max_retries     = 0
      timeout         = "${var.reprocessor_timeout_seconds}s"

      containers {
        name  = "reprocessor"
        image = "${local.registry}/reprocessor:${var.image_tag}"

        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }

        dynamic "env" {
          for_each = local.reprocessor_environment

          content {
            name  = env.key
            value = env.value
          }
        }
      }
    }
  }
}

resource "google_cloud_run_v2_job_iam_member" "scheduler_runs_reprocessor" {
  name     = google_cloud_run_v2_job.reprocessor.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${local.base.scheduler_service_account}"
}

resource "google_cloud_scheduler_job" "reprocessor" {
  count = var.reprocessor_schedule == null ? 0 : 1

  name      = "ed-arch-reprocessor"
  region    = var.region
  schedule  = var.reprocessor_schedule
  time_zone = "Etc/UTC"

  retry_config {
    retry_count = 0
  }

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/${google_cloud_run_v2_job.reprocessor.id}:run"

    oauth_token {
      service_account_email = local.base.scheduler_service_account
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }

  depends_on = [google_cloud_run_v2_job_iam_member.scheduler_runs_reprocessor]
}
