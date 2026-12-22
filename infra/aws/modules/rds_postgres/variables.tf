variable "identifier" {
  description = "Identifier of the RDS instance and prefix of its parameter group."
  type        = string
}

variable "engine_version" {
  description = "Exact RDS for PostgreSQL engine version (MAJOR.MINOR); local development runs Postgres 18, and the parameter group family follows its major version. Minor versions are never upgraded automatically, so the instance keeps this version until it is changed here."
  type        = string

  validation {
    condition     = can(regex("^[0-9]+\\.[0-9]+$", var.engine_version))
    error_message = "engine_version must be an exact MAJOR.MINOR version such as 18.6."
  }
}

variable "instance_class" {
  description = "Instance class of the RDS instance."
  type        = string
}

variable "allocated_storage" {
  description = "Allocated storage in GiB."
  type        = number
}

variable "backup_retention_days" {
  description = "Days RDS keeps automated backups (0 to 35); 0 disables automated backups and point-in-time recovery."
  type        = number

  validation {
    condition     = var.backup_retention_days >= 0 && var.backup_retention_days <= 35 && floor(var.backup_retention_days) == var.backup_retention_days
    error_message = "backup_retention_days must be a whole number from 0 to 35."
  }
}

variable "database_name" {
  description = "Name of the database the migrations run against."
  type        = string
}

variable "master_username" {
  description = "Master user name; RDS generates its password and keeps it in Secrets Manager, so OpenTofu never sees it."
  type        = string
}

variable "deletion_protection" {
  description = "Whether the RDS API refuses to delete the instance."
  type        = bool
}

variable "subnet_ids" {
  description = "Private subnets, in at least two availability zones, of the DB subnet group the instance runs in."
  type        = list(string)
}

variable "security_group_ids" {
  description = "Security groups of the instance; they decide who may reach Postgres."
  type        = list(string)
}
