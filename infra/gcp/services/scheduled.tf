resource "google_cloud_run_v2_job" "scheduled" {
  for_each = var.scheduled_tasks

  name                = "ed-arch-${each.key}"
  location            = var.region
  deletion_protection = false

  template {
    task_count = 1

    template {
      service_account = local.base.scheduled_service_account
      max_retries     = 0

      containers {
        name    = each.key
        image   = "${local.registry}/processor:${var.image_tag}"
        command = each.value.command

        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }

        env {
          name  = "PUBSUB_PROJECT_ID"
          value = var.project_id
        }
        env {
          name  = "PUBSUB_TOPIC"
          value = local.base.pubsub_topic_name
        }
        env {
          name  = "PUBSUB_SUBSCRIPTION"
          value = local.base.pubsub_subscription_name
        }
        env {
          name  = "FIRESTORE_PROJECT_ID"
          value = var.project_id
        }
        env {
          name  = "FIRESTORE_COLLECTION"
          value = var.firestore_collection
        }
        env {
          name  = "LOG_LEVEL"
          value = var.log_level
        }
      }
    }
  }
}

resource "google_cloud_run_v2_job_iam_member" "scheduler_runs" {
  for_each = var.scheduled_tasks

  name     = google_cloud_run_v2_job.scheduled[each.key].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${local.base.scheduler_service_account}"
}

resource "google_cloud_scheduler_job" "scheduled" {
  for_each = var.scheduled_tasks

  name      = "ed-arch-${each.key}"
  region    = var.region
  schedule  = each.value.schedule_expression
  time_zone = "Etc/UTC"

  retry_config {
    retry_count = 0
  }

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/${google_cloud_run_v2_job.scheduled[each.key].id}:run"

    oauth_token {
      service_account_email = local.base.scheduler_service_account
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }

  depends_on = [google_cloud_run_v2_job_iam_member.scheduler_runs]
}
