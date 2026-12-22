variable "project_id" {
  description = "Id of the Google Cloud project, the same one infra/gcp was applied to."
  type        = string
}

variable "region" {
  description = "Region the Cloud Run services run in, the same one infra/gcp was applied with. It has no default: set it with -var region=... or with the GCP_REGION repository variable."
  type        = string

  validation {
    condition     = can(regex("^[a-z]+-[a-z]+[0-9]+$", var.region))
    error_message = "region is not set or is not a Google Cloud region id (letters, a hyphen, letters and a number); set it with -var region=... or with the GCP_REGION repository variable, the same value infra/gcp was applied with."
  }
}

variable "state_bucket" {
  description = "Cloud Storage bucket holding the OpenTofu state of infra/gcp (prefix ed-arch/base), read for the resources the services use."
  type        = string
}

variable "image_tag" {
  description = "Tag of the receiver and processor images to run, the git short sha infra/gcp/deploy/push_images.sh pushed them with."
  type        = string

  validation {
    condition     = can(regex("^[0-9a-f]{7,40}$", var.image_tag))
    error_message = "image_tag must be a git commit sha (7 to 40 lowercase hex characters), the immutable tag push_images.sh uses."
  }
}

variable "firestore_collection" {
  description = "Firestore collection of the receipts; the services read it from FIRESTORE_COLLECTION (compose default receipts)."
  type        = string
  default     = "receipts"
}

variable "receiver_max_instances" {
  description = "Most receiver instances Cloud Run starts under load; it scales to zero when idle."
  type        = number
  default     = 4
}

variable "processor_instances" {
  description = "Processor instances always running in the worker pool. Each pulls from the subscription and holds PROCESSOR_CONCURRENCY Postgres connections."
  type        = number
  default     = 1

  validation {
    condition     = var.processor_instances >= 1 && floor(var.processor_instances) == var.processor_instances
    error_message = "processor_instances must be a whole number of at least 1, or messages wait in the subscription."
  }
}

variable "cloud_sql_proxy_image" {
  description = "Image of the Cloud SQL Auth Proxy that runs next to the processor and logs it in to Postgres with its service account."
  type        = string
  default     = "gcr.io/cloud-sql-connectors/cloud-sql-proxy:2.27.0"
}

variable "log_level" {
  description = "LOG_LEVEL of both services."
  type        = string
  default     = "INFO"
}

variable "scheduled_tasks" {
  description = "Jobs Cloud Scheduler starts on a schedule, keyed by a short name, the counterpart of scheduled_tasks of infra/aws/services. Each is a Cloud Run job ed-arch-<name> that runs the processor image with command, as the dedicated ed-arch-scheduled service account (publish to the receipts topic, read Firestore, no Postgres), on schedule_expression (unix cron, in UTC). It has no Postgres proxy: a job that needs Postgres adds one. Empty by default: the receipt sweep that republishes receipts left in status received is the reprocessor, which has its own job (reprocessor.tf, its own image and identity), not an entry here."
  type = map(object({
    schedule_expression = string
    command             = list(string)
  }))
  default = {}

  validation {
    condition     = alltrue([for name in keys(var.scheduled_tasks) : can(regex("^[a-z][a-z0-9-]{0,30}$", name))])
    error_message = "scheduled_tasks keys must be lowercase letters, digits and hyphens, starting with a letter, at most 31 characters."
  }
}

variable "reprocessor_schedule" {
  description = "When Cloud Scheduler starts the Cloud Run job ed-arch-reprocessor, as unix cron in UTC, the counterpart of reprocessor_schedule_expression of infra/aws/services; null creates the job only, for runs started by hand. Keep it longer than REPROCESSOR_MAX_SECONDS (600 by default) so two runs do not overlap."
  type        = string
  default     = "*/15 * * * *"
}

variable "reprocessor_settings" {
  description = "REPROCESSOR_* environment variables of the reprocessor job (reprocessor/republish.py load_settings), such as REPROCESSOR_MAX_COUNT; unset ones take the code's defaults. A run started by hand overrides them per run with gcloud run jobs execute --update-env-vars (docs/reprocessor.md \"Running it in the cloud\"), the counterpart of infra/aws/services reprocessor_settings."
  type        = map(string)
  default     = {}

  validation {
    condition     = alltrue([for name in keys(var.reprocessor_settings) : can(regex("^REPROCESSOR_[A-Z_]+$", name))])
    error_message = "reprocessor_settings keys must be REPROCESSOR_* variable names."
  }
}

variable "reprocessor_timeout_seconds" {
  description = "Most seconds Cloud Run lets one reprocessor run take before it stops it; keep it above REPROCESSOR_MAX_SECONDS (600 by default), after which the run stops by itself and saves where it left off."
  type        = number
  default     = 900

  validation {
    condition     = var.reprocessor_timeout_seconds >= 60 && var.reprocessor_timeout_seconds <= 86400 && floor(var.reprocessor_timeout_seconds) == var.reprocessor_timeout_seconds
    error_message = "reprocessor_timeout_seconds must be whole seconds from 60 to 86400."
  }
}
