locals {
  receipt_index_attributes = [
    "project",
    "source",
    "dedup_key",
    "error_type",
    "republish_count",
    "republished_at",
    "publish_failure_count",
    "dead_reason",
    "store_version",
  ]
  checkpoint_table = "${var.dynamodb_table}-reprocessor-checkpoints"
}

resource "aws_dynamodb_table" "receipts" {
  name                        = var.dynamodb_table
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "receipt_id"
  deletion_protection_enabled = true

  attribute {
    name = "receipt_id"
    type = "S"
  }

  attribute {
    name = "status"
    type = "S"
  }

  attribute {
    name = "received_at"
    type = "S"
  }

  global_secondary_index {
    name               = "status-received_at"
    projection_type    = "INCLUDE"
    non_key_attributes = local.receipt_index_attributes

    key_schema {
      attribute_name = "status"
      key_type       = "HASH"
    }

    key_schema {
      attribute_name = "received_at"
      key_type       = "RANGE"
    }
  }

  point_in_time_recovery {
    enabled = true
  }
}

resource "aws_dynamodb_table" "reprocessor_checkpoints" {
  name                        = local.checkpoint_table
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "checkpoint_id"
  deletion_protection_enabled = true

  attribute {
    name = "checkpoint_id"
    type = "S"
  }
}
