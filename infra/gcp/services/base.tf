data "terraform_remote_state" "base" {
  backend = "gcs"

  config = {
    bucket = var.state_bucket
    prefix = "ed-arch/base"
  }
}

locals {
  base     = data.terraform_remote_state.base.outputs
  registry = local.base.artifact_registry_url
}
