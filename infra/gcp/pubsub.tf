resource "google_pubsub_topic" "receipts" {
  name = var.pubsub_topic

  depends_on = [google_project_service.required]
}

resource "google_pubsub_subscription" "processor" {
  name  = var.pubsub_subscription
  topic = google_pubsub_topic.receipts.id

  retry_policy {
    minimum_backoff = "${var.pubsub_retry_min_backoff_seconds}s"
    maximum_backoff = "${var.pubsub_retry_max_backoff_seconds}s"
  }

  expiration_policy {
    ttl = ""
  }

  dead_letter_policy {
    dead_letter_topic     = google_pubsub_topic.dead_letter.id
    max_delivery_attempts = var.pubsub_max_delivery_attempts
  }
}

resource "google_pubsub_topic" "dead_letter" {
  name = var.pubsub_dead_letter_topic

  depends_on = [google_project_service.required]
}

resource "google_pubsub_subscription" "dead_letter" {
  name                       = var.pubsub_dead_letter_topic
  topic                      = google_pubsub_topic.dead_letter.id
  message_retention_duration = "1209600s"

  expiration_policy {
    ttl = ""
  }
}

locals {
  pubsub_service_agent = "serviceAccount:service-${data.google_project.current.number}@gcp-sa-pubsub.iam.gserviceaccount.com"
}

resource "google_pubsub_topic_iam_member" "service_agent_dead_letter_publisher" {
  topic  = google_pubsub_topic.dead_letter.id
  role   = "roles/pubsub.publisher"
  member = local.pubsub_service_agent
}

resource "google_pubsub_subscription_iam_member" "service_agent_processor_subscriber" {
  subscription = google_pubsub_subscription.processor.id
  role         = "roles/pubsub.subscriber"
  member       = local.pubsub_service_agent
}

resource "google_pubsub_topic_iam_member" "receiver_publisher" {
  topic  = google_pubsub_topic.receipts.id
  role   = "roles/pubsub.publisher"
  member = google_service_account.receiver.member
}

resource "google_pubsub_topic_iam_member" "reprocessor_publisher" {
  topic  = google_pubsub_topic.receipts.id
  role   = "roles/pubsub.publisher"
  member = google_service_account.reprocessor.member
}

resource "google_pubsub_subscription_iam_member" "processor_subscriber" {
  subscription = google_pubsub_subscription.processor.id
  role         = "roles/pubsub.subscriber"
  member       = google_service_account.processor.member
}

resource "google_pubsub_topic_iam_member" "scheduled_publisher" {
  topic  = google_pubsub_topic.receipts.id
  role   = "roles/pubsub.publisher"
  member = google_service_account.scheduled.member
}
