variable "account_id" {
  description = "Id of the AWS account, the same one infra/aws was applied to."
  type        = string

  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must be an AWS account id: exactly 12 digits."
  }
}

variable "region" {
  description = "AWS region, the same one infra/aws was applied with; it has no default."
  type        = string

  validation {
    condition     = can(regex("^[a-z]{2}(-[a-z]+)+-[0-9]$", var.region))
    error_message = "region is not set or is not an AWS region code (for example two letters, a direction and a number); set it with -var region=...."
  }
}

variable "state_bucket" {
  description = "S3 bucket holding the OpenTofu state of infra/aws (key ed-arch/base/terraform.tfstate), read for the repository, roles, log group and database."
  type        = string
}

variable "image_digest" {
  description = "Digest (sha256:...) of the migrator image pushed for this commit by infra/aws/deploy/push_images.sh; the task definition names the image by it, so the migration runs exactly what was built."
  type        = string

  validation {
    condition     = can(regex("^sha256:[0-9a-f]{64}$", var.image_digest))
    error_message = "image_digest must be an image digest: sha256: followed by 64 lowercase hex characters."
  }
}

variable "task_cpu" {
  description = "CPU units of the migration task (1024 = 1 vCPU); it must be a Fargate size that allows task_memory_mb."
  type        = number
  default     = 512
}

variable "task_memory_mb" {
  description = "Memory in MiB of the migration task; it must be valid for task_cpu on Fargate (for 512 CPU units: 1024 to 4096)."
  type        = number
  default     = 1024
}

variable "log_level" {
  description = "LOG_LEVEL of the migration task."
  type        = string
  default     = "INFO"
}
