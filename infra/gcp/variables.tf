variable "project_id" {
  description = "Id of the Google Cloud project everything is created in. The project must already exist with billing linked; nothing else is assumed to exist in it."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.project_id))
    error_message = "project_id must be a Google Cloud project id: 6 to 30 lowercase letters, digits or hyphens, starting with a letter and not ending with a hyphen."
  }
}

variable "region" {
  description = "Google Cloud region, chosen by whoever deploys, for the regional resources (Artifact Registry, Secret Manager replicas, the Cloud SQL instance, the Cloud Run services). It has no default: set it in terraform.tfvars, with -var region=... or with the GCP_REGION repository variable. It is independent of any AWS region."
  type        = string

  validation {
    condition     = can(regex("^[a-z]+-[a-z]+[0-9]+$", var.region))
    error_message = "region is not set or is not a Google Cloud region id (letters, a hyphen, letters and a number); set it in terraform.tfvars, with -var region=... or with the GCP_REGION repository variable."
  }
}

variable "firestore_location" {
  description = "Firestore location id, a region or a multi-region listed by gcloud firestore locations list. Null uses var.region. It cannot be changed once the database exists."
  type        = string
  default     = null
}

variable "firestore_collection" {
  description = "Firestore collection of the receipts, the one the reprocessor's composite indexes are built on; the services read it from FIRESTORE_COLLECTION (compose default receipts). Keep it equal to firestore_collection of infra/gcp/services."
  type        = string
  default     = "receipts"
}

variable "pubsub_topic" {
  description = "Topic the receiver publishes receipt messages to; the services read it from PUBSUB_TOPIC (compose default events)."
  type        = string
  default     = "events"
}

variable "pubsub_subscription" {
  description = "Subscription the processor pulls from; the services read it from PUBSUB_SUBSCRIPTION (compose default processer)."
  type        = string
  default     = "processer"
}

variable "pubsub_retry_min_backoff_seconds" {
  description = "Minimum wait before a nacked message is redelivered, as PUBSUB_RETRY_MIN_BACKOFF_SECONDS does for the emulator."
  type        = number
  default     = 10

  validation {
    condition     = var.pubsub_retry_min_backoff_seconds >= 0 && var.pubsub_retry_min_backoff_seconds <= 600 && floor(var.pubsub_retry_min_backoff_seconds) == var.pubsub_retry_min_backoff_seconds
    error_message = "pubsub_retry_min_backoff_seconds must be whole seconds from 0 to 600."
  }
}

variable "pubsub_retry_max_backoff_seconds" {
  description = "Maximum wait before a nacked message is redelivered, reached by exponential backoff, as PUBSUB_RETRY_MAX_BACKOFF_SECONDS does for the emulator."
  type        = number
  default     = 600

  validation {
    condition     = var.pubsub_retry_max_backoff_seconds >= 0 && var.pubsub_retry_max_backoff_seconds <= 600 && floor(var.pubsub_retry_max_backoff_seconds) == var.pubsub_retry_max_backoff_seconds && var.pubsub_retry_max_backoff_seconds >= var.pubsub_retry_min_backoff_seconds
    error_message = "pubsub_retry_max_backoff_seconds must be whole seconds from 0 to 600 and not below pubsub_retry_min_backoff_seconds."
  }
}

variable "pubsub_dead_letter_topic" {
  description = "Topic, and the subscription on it that keeps its messages, a message moves to after pubsub_max_delivery_attempts deliveries without an ack; the counterpart of the SQS dead-letter queue (sqs_dead_letter_queue of infra/aws, same default)."
  type        = string
  default     = "processer-dead-letter"
}

variable "pubsub_max_delivery_attempts" {
  description = "Deliveries of one message before Pub/Sub moves it to the dead-letter topic, the counterpart of sqs_max_receive_count of infra/aws (same default). It is high on purpose: a message nacked because its project does not exist yet must keep being retried until an operator adds the project; 100 is the most Pub/Sub allows."
  type        = number
  default     = 100

  validation {
    condition     = var.pubsub_max_delivery_attempts >= 5 && var.pubsub_max_delivery_attempts <= 100 && floor(var.pubsub_max_delivery_attempts) == var.pubsub_max_delivery_attempts
    error_message = "pubsub_max_delivery_attempts must be a whole number from 5 to 100."
  }
}

variable "queue_age_alert_seconds" {
  description = "Age in seconds of the oldest unacked message of the processor's subscription above which an alert fires (the processor is down, stuck or retrying); same default as queue_age_alarm_seconds of infra/aws."
  type        = number
  default     = 3600

  validation {
    condition     = var.queue_age_alert_seconds >= 60 && floor(var.queue_age_alert_seconds) == var.queue_age_alert_seconds
    error_message = "queue_age_alert_seconds must be whole seconds, at least 60."
  }
}

variable "alert_notification_channels" {
  description = "Cloud Monitoring notification channel ids (projects/PROJECT/notificationChannels/ID) the alert policies notify. Empty creates the policies without notifications; their incidents are still listed in Cloud Monitoring."
  type        = list(string)
  default     = []
}

variable "artifact_registry_repository" {
  description = "Id of the Docker repository in Artifact Registry that holds the receiver and processor images."
  type        = string
  default     = "ed-arch"
}

variable "sender_token_secret_prefix" {
  description = "Prefix of the sender token secrets, webhook-token--<project>--<source>, one per project and source, created by an operator; the receiver may read any secret with this prefix and no other. Must match TOKEN_SECRET_PREFIX in receiver/auth.py followed by --."
  type        = string
  default     = "webhook-token--"
}

variable "identifier_encryption_keyring_secret_id" {
  description = "Secret Manager id of the key ring the processor encrypts identifiers with (processor/keys.py ENCRYPTION_KEYRING). Only the secret is created; its value is added outside OpenTofu."
  type        = string
  default     = "identifier_encryption_keyring"
}

variable "identifier_blind_index_keyring_secret_id" {
  description = "Secret Manager id of the key ring the processor computes identifier blind indexes with (processor/keys.py BLIND_INDEX_KEYRING). Only the secret is created; its value is added outside OpenTofu."
  type        = string
  default     = "identifier_blind_index_keyring"
}

variable "smoke_token_secret_id" {
  description = "Secret Manager id of the sender token the deploy smoke test sends with, webhook-token--<project>--<source> as the receiver reads it. Only the secret is created; its value is added outside OpenTofu."
  type        = string
  default     = "webhook-token--smoke--pixel"

  validation {
    condition     = startswith(var.smoke_token_secret_id, var.sender_token_secret_prefix)
    error_message = "smoke_token_secret_id must start with sender_token_secret_prefix, the only secrets the receiver may read."
  }
}

variable "cloud_sql" {
  description = "Cloud SQL for PostgreSQL instance and database (modules/cloud_sql) the processor stores events in. Every field has a default; null creates no instance and no database users, and the Cloud Run services in infra/gcp/services then cannot be deployed."
  type = object({
    instance_name       = optional(string, "ed-arch")
    database_version    = optional(string, "POSTGRES_18")
    tier                = optional(string, "db-custom-1-3840")
    edition             = optional(string, "ENTERPRISE")
    database_name       = optional(string, "edarch")
    deletion_protection = optional(bool, true)
  })
  default = {}
}

variable "deploy_service_account" {
  description = "Email of the service account the GitHub deploy workflow runs as (created by infra/gcp/bootstrap.sh). It is allowed to run the Cloud Run services as their service accounts, to impersonate the migration identity and to read the smoke test token. Null grants nothing, for applying by hand."
  type        = string
  default     = null
}

variable "migration_operators" {
  description = "IAM members (user:..., group:...) allowed to impersonate the migration identity, to run Alembic and the grants by hand."
  type        = list(string)
  default     = []
}
