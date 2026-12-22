resource "google_monitoring_alert_policy" "queue_age" {
  display_name          = "ed-arch processor queue age"
  combiner              = "OR"
  notification_channels = var.alert_notification_channels

  documentation {
    content   = "The oldest unacked message of ${google_pubsub_subscription.processor.name} is older than ${var.queue_age_alert_seconds} s: the processor is down, stuck or retrying messages it cannot store (for example of a project that does not exist yet). Check the processor's logs."
    mime_type = "text/markdown"
  }

  conditions {
    display_name = "oldest unacked message older than ${var.queue_age_alert_seconds} s"

    condition_threshold {
      filter          = "resource.type = \"pubsub_subscription\" AND resource.labels.subscription_id = \"${google_pubsub_subscription.processor.name}\" AND metric.type = \"pubsub.googleapis.com/subscription/oldest_unacked_message_age\""
      comparison      = "COMPARISON_GT"
      threshold_value = var.queue_age_alert_seconds
      duration        = "0s"

      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_MAX"
      }
    }
  }

  depends_on = [google_project_service.required]
}

resource "google_monitoring_alert_policy" "dead_letters" {
  display_name          = "ed-arch processor dead letters"
  combiner              = "OR"
  notification_channels = var.alert_notification_channels

  documentation {
    content   = "${google_pubsub_subscription.dead_letter.name} holds messages the processor failed ${var.pubsub_max_delivery_attempts} times. Fix the cause, then republish them to ${google_pubsub_topic.receipts.name}."
    mime_type = "text/markdown"
  }

  conditions {
    display_name = "dead-lettered messages waiting"

    condition_threshold {
      filter          = "resource.type = \"pubsub_subscription\" AND resource.labels.subscription_id = \"${google_pubsub_subscription.dead_letter.name}\" AND metric.type = \"pubsub.googleapis.com/subscription/num_undelivered_messages\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"

      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_MAX"
      }
    }
  }

  depends_on = [google_project_service.required]
}
