data "terraform_remote_state" "base" {
  backend = "s3"

  config = {
    bucket = var.state_bucket
    key    = "ed-arch/base/terraform.tfstate"
    region = var.region
  }
}

locals {
  base = data.terraform_remote_state.base.outputs
  images = {
    for name, digest in var.image_digests : name => "${local.base.ecr_repository_urls[name]}@${digest}"
  }
  has_db      = local.base.rds_postgres_address != null
  db_host     = coalesce(local.base.rds_postgres_address, "none")
  db_port     = coalesce(local.base.rds_postgres_port, 5432)
  db_name     = coalesce(local.base.database_name, "none")
  task_subnet = local.base.task_subnet_ids

  receipts_environment = [
    { name = "RECEIPT_STORE", value = "dynamodb" },
    { name = "DYNAMODB_TABLE", value = local.base.dynamodb_table },
    { name = "MESSAGING", value = "aws" },
    { name = "AWS_REGION", value = var.region },
    { name = "LOG_LEVEL", value = var.log_level },
  ]

  identifier_key_secrets = [
    { name = "IDENTIFIER_ENCRYPTION_KEYRING", valueFrom = local.base.secret_arns.identifier_encryption_keyring },
    { name = "IDENTIFIER_BLIND_INDEX_KEYRING", valueFrom = local.base.secret_arns.identifier_blind_index_keyring },
  ]
}
