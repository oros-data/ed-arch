variable "project_id" {
  description = "Id of the Google Cloud project the instance is created in."
  type        = string
}

variable "region" {
  description = "Region of the instance."
  type        = string
}

variable "instance_name" {
  description = "Name of the Cloud SQL instance."
  type        = string
}

variable "database_version" {
  description = "Cloud SQL Postgres version; local development runs Postgres 18."
  type        = string
}

variable "tier" {
  description = "Machine tier of the instance."
  type        = string
}

variable "edition" {
  description = "Cloud SQL edition; the tier must be valid for it (db-custom-* tiers need ENTERPRISE)."
  type        = string
}

variable "database_name" {
  description = "Name of the database the migrations run against."
  type        = string
}

variable "deletion_protection" {
  description = "Whether OpenTofu and the Cloud SQL API refuse to delete the instance."
  type        = bool
}
