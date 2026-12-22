locals {
  service_secrets = {
    identifier_encryption_keyring = {
      name        = var.identifier_encryption_keyring_secret_name
      description = "Key ring the ed-arch processor encrypts identifiers with; its value is added outside OpenTofu."
    }
    identifier_blind_index_keyring = {
      name        = var.identifier_blind_index_keyring_secret_name
      description = "Key ring the ed-arch processor computes identifier blind indexes with; its value is added outside OpenTofu."
    }
    smoke_token = {
      name        = var.smoke_token_secret_name
      description = "Sender token the deploy smoke test sends with; its value is added outside OpenTofu."
    }
  }
}

resource "aws_secretsmanager_secret" "service" {
  for_each = local.service_secrets

  name        = each.value.name
  description = each.value.description
}
