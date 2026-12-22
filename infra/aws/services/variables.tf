variable "account_id" {
  description = "Id of the AWS account, the same one infra/aws was applied to."
  type        = string

  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must be an AWS account id: exactly 12 digits."
  }
}

variable "region" {
  description = "AWS region the services run in, the same one infra/aws was applied with; it has no default."
  type        = string

  validation {
    condition     = can(regex("^[a-z]{2}(-[a-z]+)+-[0-9]$", var.region))
    error_message = "region is not set or is not an AWS region code (for example two letters, a direction and a number); set it with -var region=...."
  }
}

variable "state_bucket" {
  description = "S3 bucket holding the OpenTofu state of infra/aws (key ed-arch/base/terraform.tfstate), read for the resources the services use."
  type        = string
}

variable "image_digests" {
  description = "Digest (sha256:...) of the receiver, processor and reprocessor images pushed for this commit by infra/aws/deploy/push_images.sh, which tags them with the commit sha; the function, the processor, the scheduled tasks and the reprocessor name their image by digest, so they run exactly what was built and a tag can never move under them."
  type = object({
    receiver    = string
    processor   = string
    reprocessor = string
  })

  validation {
    condition     = alltrue([for digest in values(var.image_digests) : can(regex("^sha256:[0-9a-f]{64}$", digest))])
    error_message = "image_digests.receiver, image_digests.processor and image_digests.reprocessor must be image digests: sha256: followed by 64 lowercase hex characters."
  }
}

variable "receiver_memory_mb" {
  description = "Memory of the receiver Lambda function in MB; Lambda gives CPU in proportion to it."
  type        = number
  default     = 512

  validation {
    condition     = var.receiver_memory_mb >= 128 && var.receiver_memory_mb <= 10240 && floor(var.receiver_memory_mb) == var.receiver_memory_mb
    error_message = "receiver_memory_mb must be a whole number from 128 to 10240."
  }
}

variable "receiver_timeout_seconds" {
  description = "Most seconds one receiver request may take before Lambda stops it."
  type        = number
  default     = 30

  validation {
    condition     = var.receiver_timeout_seconds >= 1 && var.receiver_timeout_seconds <= 900 && floor(var.receiver_timeout_seconds) == var.receiver_timeout_seconds
    error_message = "receiver_timeout_seconds must be whole seconds from 1 to 900."
  }
}

variable "receiver_reserved_concurrency" {
  description = "Most receiver requests Lambda runs at the same time, the counterpart of receiver_max_instances of infra/gcp/services. Null reserves nothing and lets the receiver use the account's unreserved concurrency; a number also takes that much away from every other function of the account, and AWS refuses it when fewer than 100 unreserved would be left."
  type        = number
  default     = null

  validation {
    condition     = var.receiver_reserved_concurrency == null ? true : var.receiver_reserved_concurrency >= 1 && floor(var.receiver_reserved_concurrency) == var.receiver_reserved_concurrency
    error_message = "receiver_reserved_concurrency must be null or a whole number of at least 1."
  }
}

variable "processor_desired_count" {
  description = "Processor tasks always running in the ECS service, the counterpart of processor_instances of infra/gcp/services. Each receives from the queue and holds PROCESSOR_CONCURRENCY Postgres connections."
  type        = number
  default     = 1

  validation {
    condition     = var.processor_desired_count >= 1 && floor(var.processor_desired_count) == var.processor_desired_count
    error_message = "processor_desired_count must be a whole number of at least 1, or messages wait in the queue."
  }
}

variable "task_cpu" {
  description = "CPU units of each processor and scheduled task (1024 = 1 vCPU); it must be a Fargate size that allows task_memory_mb."
  type        = number
  default     = 512
}

variable "task_memory_mb" {
  description = "Memory in MiB of each processor and scheduled task; it must be valid for task_cpu on Fargate (for 512 CPU units: 1024 to 4096)."
  type        = number
  default     = 1024
}

variable "scheduled_tasks" {
  description = "Tasks EventBridge Scheduler starts on a schedule, keyed by a short name, the counterpart of scheduled_tasks of infra/gcp/services. Each runs the processor image with command, as the dedicated ed-arch-scheduled role (publish to the receipts topic, read the table, no Postgres), in the processor's subnets with a security group that only allows HTTPS out, on schedule_expression (cron(...) or rate(...) in UTC). Empty by default: the receipt sweep that republishes receipts left in status received is the reprocessor, which has its own job (reprocessor.tf, its own image and identity), not an entry here."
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

variable "log_level" {
  description = "LOG_LEVEL of every service and task."
  type        = string
  default     = "INFO"
}

variable "reprocessor_schedule_expression" {
  description = "When EventBridge Scheduler starts the reprocessor task ed-arch-reprocessor, cron(...) or rate(...) in UTC, the counterpart of reprocessor_schedule of infra/gcp/services; null creates the task definition only, for runs started by hand. Keep it longer than REPROCESSOR_MAX_SECONDS (600 by default) so two runs do not overlap."
  type        = string
  default     = "rate(15 minutes)"
}

variable "reprocessor_settings" {
  description = "REPROCESSOR_* environment variables of the scheduled reprocessor task (reprocessor/republish.py load_settings), such as REPROCESSOR_MAX_COUNT; unset ones take the code's defaults. A run started by hand overrides them per run with aws ecs run-task --overrides (docs/reprocessor.md \"Running it in the cloud\"), the counterpart of infra/gcp/services reprocessor_settings."
  type        = map(string)
  default     = {}

  validation {
    condition     = alltrue([for name in keys(var.reprocessor_settings) : can(regex("^REPROCESSOR_[A-Z_]+$", name))])
    error_message = "reprocessor_settings keys must be REPROCESSOR_* variable names."
  }
}
