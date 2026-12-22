module "cloud_sql" {
  source = "./modules/cloud_sql"
  count  = var.cloud_sql == null ? 0 : 1

  project_id          = var.project_id
  region              = var.region
  instance_name       = var.cloud_sql.instance_name
  database_version    = var.cloud_sql.database_version
  tier                = var.cloud_sql.tier
  edition             = var.cloud_sql.edition
  database_name       = var.cloud_sql.database_name
  deletion_protection = var.cloud_sql.deletion_protection
}

locals {
  postgres_identities = var.cloud_sql == null ? {} : {
    processor = google_service_account.processor
    migrator  = google_service_account.migrator
  }
  postgres_identity_roles = {
    for pair in setproduct(keys(local.postgres_identities), ["roles/cloudsql.client", "roles/cloudsql.instanceUser"]) :
    "${pair[0]} ${pair[1]}" => { identity = pair[0], role = pair[1] }
  }
}

resource "google_project_iam_member" "postgres_identities" {
  for_each = local.postgres_identity_roles

  project = var.project_id
  role    = each.value.role
  member  = local.postgres_identities[each.value.identity].member
}

resource "google_sql_user" "processor" {
  count = var.cloud_sql == null ? 0 : 1

  instance = module.cloud_sql[0].instance_name
  name     = trimsuffix(google_service_account.processor.email, ".gserviceaccount.com")
  type     = "CLOUD_IAM_SERVICE_ACCOUNT"
}

resource "google_sql_user" "migrator" {
  count = var.cloud_sql == null ? 0 : 1

  instance       = module.cloud_sql[0].instance_name
  name           = trimsuffix(google_service_account.migrator.email, ".gserviceaccount.com")
  type           = "CLOUD_IAM_SERVICE_ACCOUNT"
  database_roles = ["cloudsqlsuperuser"]
}
