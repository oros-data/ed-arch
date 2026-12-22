data "terraform_remote_state" "base" {
  backend = "s3"

  config = {
    bucket = var.state_bucket
    key    = "ed-arch/base/terraform.tfstate"
    region = var.region
  }
}

locals {
  base    = data.terraform_remote_state.base.outputs
  has_db  = local.base.rds_postgres_address != null
  db_host = coalesce(local.base.rds_postgres_address, "none")
  db_port = coalesce(local.base.rds_postgres_port, 5432)
  db_name = coalesce(local.base.database_name, "none")
}
