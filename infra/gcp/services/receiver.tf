resource "google_cloud_run_v2_service" "receiver" {
  name                 = "ed-arch-receiver"
  location             = var.region
  description          = "Receives events over HTTPS, stores each receipt in Firestore and publishes it to the receipts topic."
  ingress              = "INGRESS_TRAFFIC_ALL"
  invoker_iam_disabled = true
  deletion_protection  = false

  template {
    service_account = local.base.receiver_service_account

    scaling {
      min_instance_count = 0
      max_instance_count = var.receiver_max_instances
    }

    containers {
      name  = "receiver"
      image = "${local.registry}/receiver:${var.image_tag}"

      ports {
        container_port = 8000
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
        cpu_idle = true
      }

      env {
        name  = "SECRET_STORE"
        value = "gcp-secret-manager"
      }
      env {
        name  = "SECRET_MANAGER_PROJECT_ID"
        value = var.project_id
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
        name  = "PUBSUB_PROJECT_ID"
        value = var.project_id
      }
      env {
        name  = "PUBSUB_TOPIC"
        value = local.base.pubsub_topic_name
      }
      env {
        name  = "LOG_LEVEL"
        value = var.log_level
      }

      startup_probe {
        http_get {
          path = "/health"
          port = 8000
        }
      }

      liveness_probe {
        http_get {
          path = "/health"
          port = 8000
        }
      }
    }
  }
}
