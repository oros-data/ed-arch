variable "account_id" {
  description = "Id of the AWS account everything is created in. The account must already exist; nothing else is assumed to exist in it. The provider refuses to run with credentials of any other account."
  type        = string

  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must be an AWS account id: exactly 12 digits."
  }
}

variable "region" {
  description = "AWS region every resource is created in, chosen by whoever deploys. It has no default: set it in terraform.tfvars or with -var region=.... It is independent of any Google Cloud region."
  type        = string

  validation {
    condition     = can(regex("^[a-z]{2}(-[a-z]+)+-[0-9]$", var.region))
    error_message = "region is not set or is not an AWS region code (for example two letters, a direction and a number); set it in terraform.tfvars or with -var region=...."
  }
}

variable "sns_topic" {
  description = "SNS topic the receiver publishes receipt messages to, the counterpart of the Pub/Sub topic; same default as PUBSUB_TOPIC in compose (events)."
  type        = string
  default     = "events"
}

variable "sqs_queue" {
  description = "SQS queue subscribed to the topic that the processor receives from, the counterpart of the Pub/Sub subscription; same default as PUBSUB_SUBSCRIPTION in compose (processer)."
  type        = string
  default     = "processer"
}

variable "sqs_visibility_timeout_seconds" {
  description = "Seconds a received message stays hidden before SQS delivers it again when the processor neither deletes it nor changes its visibility. SQS has no exponential redelivery policy like Pub/Sub; the processor may grow this per message with ChangeMessageVisibility."
  type        = number
  default     = 30

  validation {
    condition     = var.sqs_visibility_timeout_seconds >= 0 && var.sqs_visibility_timeout_seconds <= 43200 && floor(var.sqs_visibility_timeout_seconds) == var.sqs_visibility_timeout_seconds
    error_message = "sqs_visibility_timeout_seconds must be whole seconds from 0 to 43200."
  }
}

variable "sqs_dead_letter_queue" {
  description = "SQS queue a message moves to after sqs_max_receive_count receives without being deleted, the counterpart of the Pub/Sub dead-letter topic; same default as pubsub_dead_letter_topic of infra/gcp."
  type        = string
  default     = "processer-dead-letter"
}

variable "sqs_max_receive_count" {
  description = "Receives of one message before SQS moves it to the dead-letter queue, the counterpart of max_delivery_attempts of the Pub/Sub subscription (pubsub_max_delivery_attempts of infra/gcp, same default). It is high on purpose: a message nacked because its project does not exist yet must keep being retried until an operator adds the project."
  type        = number
  default     = 100

  validation {
    condition     = var.sqs_max_receive_count >= 5 && var.sqs_max_receive_count <= 1000 && floor(var.sqs_max_receive_count) == var.sqs_max_receive_count
    error_message = "sqs_max_receive_count must be a whole number from 5 to 1000."
  }
}

variable "queue_age_alarm_seconds" {
  description = "Age in seconds of the oldest message of the processor's queue above which an alarm fires (the processor is down, stuck or retrying); same default as queue_age_alert_seconds of infra/gcp."
  type        = number
  default     = 3600

  validation {
    condition     = var.queue_age_alarm_seconds >= 60 && floor(var.queue_age_alarm_seconds) == var.queue_age_alarm_seconds
    error_message = "queue_age_alarm_seconds must be whole seconds, at least 60."
  }
}

variable "alarm_notification_arns" {
  description = "ARNs (for example an SNS topic with an email subscription) the CloudWatch alarms notify when they fire and when they recover. Empty creates the alarms without notifications; their state is still visible in CloudWatch."
  type        = list(string)
  default     = []
}

variable "log_retention_days" {
  description = "Days the CloudWatch log groups of the receiver, the processor and the one-off tasks keep their log lines."
  type        = number
  default     = 30

  validation {
    condition     = contains([1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653], var.log_retention_days)
    error_message = "log_retention_days must be one of the values CloudWatch Logs accepts: 1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288 or 3653."
  }
}

variable "dynamodb_table" {
  description = "DynamoDB table that holds the raw receipts, the counterpart of the Firestore receipts collection; same default as FIRESTORE_COLLECTION in compose (receipts)."
  type        = string
  default     = "receipts"
}

variable "ecr_repository_prefix" {
  description = "Prefix of the ECR repositories; one repository per image is created as <prefix>/receiver, <prefix>/processor and <prefix>/migrator."
  type        = string
  default     = "ed-arch"
}

variable "sender_token_secret_prefix" {
  description = "Prefix of the sender token secrets, webhook-token--<project>--<source>, one per project and source, created by an operator; the receiver may read any secret with this prefix and no other. Must match TOKEN_SECRET_PREFIX in receiver/auth.py followed by --."
  type        = string
  default     = "webhook-token--"
}

variable "identifier_encryption_keyring_secret_name" {
  description = "Secrets Manager name of the key ring the processor encrypts identifiers with (processor/keys.py ENCRYPTION_KEYRING). Only the secret is created; its value is added outside OpenTofu."
  type        = string
  default     = "identifier_encryption_keyring"
}

variable "identifier_blind_index_keyring_secret_name" {
  description = "Secrets Manager name of the key ring the processor computes identifier blind indexes with (processor/keys.py BLIND_INDEX_KEYRING). Only the secret is created; its value is added outside OpenTofu."
  type        = string
  default     = "identifier_blind_index_keyring"
}

variable "smoke_token_secret_name" {
  description = "Secrets Manager name of the sender token the deploy smoke test sends with, webhook-token--<project>--<source> as the receiver reads it. Only the secret is created; its value is added outside OpenTofu."
  type        = string
  default     = "webhook-token--smoke--pixel"

  validation {
    condition     = startswith(var.smoke_token_secret_name, var.sender_token_secret_prefix)
    error_message = "smoke_token_secret_name must start with sender_token_secret_prefix, the only secrets the receiver may read."
  }
}

variable "network" {
  description = "Where the processor's tasks and Postgres run. By default (existing = null) a minimal VPC is created: vpc_cidr split over zone_count availability zones of the region, one public subnet per zone for the tasks (public IP, reaching the AWS APIs through an internet gateway, no NAT) and one private subnet per zone for Postgres (no route out). Set existing to use subnets you already have: task_subnet_ids for the tasks, database_subnet_ids (at least two zones) for Postgres, assign_public_ip true only for public subnets, and task_security_group_ids added to every task (for example one that reaches your VPC endpoints). Either way the security groups of the tasks and of Postgres are created here, so only the processor and the database tasks reach Postgres."
  type = object({
    vpc_cidr   = optional(string, "10.40.0.0/16")
    zone_count = optional(number, 2)
    existing = optional(object({
      vpc_id                  = string
      task_subnet_ids         = list(string)
      database_subnet_ids     = list(string)
      assign_public_ip        = bool
      task_security_group_ids = optional(list(string), [])
    }))
  })
  default = {}

  validation {
    condition     = can(cidrnetmask(var.network.vpc_cidr)) && tonumber(split("/", var.network.vpc_cidr)[1]) <= 24
    error_message = "network.vpc_cidr must be an IPv4 CIDR block of /24 or larger; it is split into 16 equal subnets."
  }

  validation {
    condition     = var.network.zone_count >= 2 && var.network.zone_count <= 6 && floor(var.network.zone_count) == var.network.zone_count
    error_message = "network.zone_count must be a whole number from 2 to 6; an RDS subnet group needs at least two availability zones."
  }

  validation {
    condition     = var.network.existing == null || (length(try(var.network.existing.task_subnet_ids, [])) >= 1 && length(try(var.network.existing.database_subnet_ids, [])) >= 2)
    error_message = "network.existing needs at least one task subnet and at least two database subnets in different availability zones."
  }
}

variable "postgres_client_image" {
  description = "Image of the one-off task that creates the two Postgres users (psql run as the RDS master user); the same Postgres version as the compose postgres service, from the ECR Public mirror of the Docker official images so no Docker Hub rate limit applies."
  type        = string
  default     = "public.ecr.aws/docker/library/postgres:18.6-alpine3.24"
}

variable "rds_postgres" {
  description = "RDS for PostgreSQL instance and database (modules/rds_postgres) the processor stores events in. Every field has a default; null creates no instance, no database users and no database tasks, and infra/aws/services then refuses to deploy. backup_retention_days is the days of automated backups (7 by default; an RDS free tier account refuses more than 1, see docs/deploy.md \"Postgres on AWS\"). engine_version is an exact minor version (major-only values such as 18 are refused) and minor upgrades are never automatic: change it here to upgrade. processor_username and migrator_username are the Postgres users the processor and the migrations log in as with IAM database authentication."
  type = object({
    identifier            = optional(string, "ed-arch")
    engine_version        = optional(string, "18.6")
    instance_class        = optional(string, "db.t4g.micro")
    allocated_storage     = optional(number, 20)
    backup_retention_days = optional(number, 7)
    database_name         = optional(string, "edarch")
    master_username       = optional(string, "edarch_admin")
    processor_username    = optional(string, "edarch_processor")
    migrator_username     = optional(string, "edarch_migrator")
    deletion_protection   = optional(bool, true)
  })
  default = {}

  validation {
    condition     = var.rds_postgres == null || can(regex("^[0-9]+\\.[0-9]+$", var.rds_postgres.engine_version))
    error_message = "rds_postgres.engine_version must be an exact RDS for PostgreSQL version such as 18.6, never a major version alone."
  }

  validation {
    condition = var.rds_postgres == null || alltrue([
      for name in [var.rds_postgres.processor_username, var.rds_postgres.migrator_username, var.rds_postgres.database_name] :
      can(regex("^[a-z_][a-z0-9_]{0,62}$", name))
    ])
    error_message = "rds_postgres.processor_username, migrator_username and database_name must be lowercase Postgres identifiers (letters, digits, underscores, not starting with a digit)."
  }
}
