locals {
  images = toset(["receiver", "processor", "reprocessor", "migrator"])
}

resource "aws_ecr_repository" "images" {
  for_each = local.images

  name                 = "${var.ecr_repository_prefix}/${each.value}"
  image_tag_mutability = "IMMUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }
}

data "aws_iam_policy_document" "receiver_image_pull" {
  statement {
    sid     = "LambdaPullsTheReceiverImage"
    actions = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }

    condition {
      test     = "StringLike"
      variable = "aws:SourceArn"
      values = [
        "arn:aws:lambda:${var.region}:${var.account_id}:function:${local.receiver_function_name}",
        "arn:aws:lambda:${var.region}:${var.account_id}:function:${local.receiver_function_name}:*",
      ]
    }
  }
}

resource "aws_ecr_repository_policy" "receiver" {
  repository = aws_ecr_repository.images["receiver"].name
  policy     = data.aws_iam_policy_document.receiver_image_pull.json
}
