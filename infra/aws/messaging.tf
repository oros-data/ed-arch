resource "aws_sns_topic" "receipts" {
  name              = var.sns_topic
  kms_master_key_id = "alias/aws/sns"
}

locals {
  queue_retention_seconds       = 604800
  dead_letter_retention_seconds = 1209600
}

resource "aws_sqs_queue" "processor" {
  name                       = var.sqs_queue
  visibility_timeout_seconds = var.sqs_visibility_timeout_seconds
  message_retention_seconds  = local.queue_retention_seconds
  receive_wait_time_seconds  = 20
  sqs_managed_sse_enabled    = true

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.processor_dead_letter.arn
    maxReceiveCount     = var.sqs_max_receive_count
  })
}

resource "aws_sqs_queue" "processor_dead_letter" {
  name                      = var.sqs_dead_letter_queue
  message_retention_seconds = local.dead_letter_retention_seconds
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue_redrive_allow_policy" "processor_dead_letter" {
  queue_url = aws_sqs_queue.processor_dead_letter.id

  redrive_allow_policy = jsonencode({
    redrivePermission = "byQueue"
    sourceQueueArns   = [aws_sqs_queue.processor.arn]
  })
}

data "aws_iam_policy_document" "processor_queue" {
  statement {
    sid       = "AllowReceiptsTopic"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.processor.arn]

    principals {
      type        = "Service"
      identifiers = ["sns.amazonaws.com"]
    }

    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_sns_topic.receipts.arn]
    }
  }
}

resource "aws_sqs_queue_policy" "processor" {
  queue_url = aws_sqs_queue.processor.id
  policy    = data.aws_iam_policy_document.processor_queue.json
}

resource "aws_sns_topic_subscription" "processor" {
  topic_arn            = aws_sns_topic.receipts.arn
  protocol             = "sqs"
  endpoint             = aws_sqs_queue.processor.arn
  raw_message_delivery = true

  depends_on = [aws_sqs_queue_policy.processor]
}
