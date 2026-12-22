locals {
  proxy_port        = 5432
  proxy_health_port = 9090
  database_url      = "postgresql+psycopg://${urlencode(coalesce(local.base.processor_database_user, "none"))}@127.0.0.1:${local.proxy_port}/${coalesce(local.base.database_name, "none")}"
}

resource "google_cloud_run_v2_worker_pool" "processor" {
  name                = "ed-arch-processor"
  location            = var.region
  description         = "Pulls the receipts subscription, stores the events in Postgres and marks each receipt processed in Firestore."
  deletion_protection = false

  scaling {
    scaling_mode          = "MANUAL"
    manual_instance_count = var.processor_instances
  }

  template {
    service_account = local.base.processor_service_account

    containers {
      name       = "processor"
      image      = "${local.registry}/processor:${var.image_tag}"
      depends_on = ["cloud-sql-proxy"]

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
        name  = "DATABASE_URL"
        value = local.database_url
      }
      env {
        name  = "IDENTIFIER_KEYS_SOURCE"
        value = "env"
      }
      env {
        name = "IDENTIFIER_ENCRYPTION_KEYRING"
        value_source {
          secret_key_ref {
            secret  = local.base.secret_ids.identifier_encryption_keyring
            version = "latest"
          }
        }
      }
      env {
        name = "IDENTIFIER_BLIND_INDEX_KEYRING"
        value_source {
          secret_key_ref {
            secret  = local.base.secret_ids.identifier_blind_index_keyring
            version = "latest"
          }
        }
      }
      env {
        name  = "PROCESSOR_HEALTH_PORT"
        value = "8000"
      }
      env {
        name  = "LOG_LEVEL"
        value = var.log_level
      }

      liveness_probe {
        http_get {
          path = "/health"
          port = 8000
        }
      }
    }

    containers {
      name  = "cloud-sql-proxy"
      image = var.cloud_sql_proxy_image
      args = [
        "--auto-iam-authn",
        "--address=127.0.0.1",
        "--port=${local.proxy_port}",
        "--health-check",
        "--http-address=0.0.0.0",
        "--http-port=${local.proxy_health_port}",
        "--structured-logs",
        "--exit-zero-on-sigterm",
        "--max-sigterm-delay=8s",
        coalesce(local.base.cloud_sql_connection_name, "none"),
      ]

      resources {
        limits = {
          cpu    = "1"
          memory = "256Mi"
        }
      }

      startup_probe {
        period_seconds    = 2
        failure_threshold = 30
        http_get {
          path = "/startup"
          port = local.proxy_health_port
        }
      }
    }
  }

  lifecycle {
    precondition {
      condition     = local.base.cloud_sql_connection_name != null
      error_message = "infra/gcp was applied with cloud_sql = null, so there is no Postgres for the processor; apply it with the default cloud_sql = {} first."
    }
  }
}
