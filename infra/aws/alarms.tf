resource "aws_cloudwatch_metric_alarm" "queue_age" {
  alarm_name          = "ed-arch-processor-queue-age"
  alarm_description   = "The oldest message of ${aws_sqs_queue.processor.name} is older than ${var.queue_age_alarm_seconds} s: the processor is down, stuck or retrying messages it cannot store (for example of a project that does not exist yet). Check the processor's logs."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateAgeOfOldestMessage"
  dimensions          = { QueueName = aws_sqs_queue.processor.name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = var.queue_age_alarm_seconds
  treat_missing_data  = "notBreaching"
  alarm_actions       = var.alarm_notification_arns
  ok_actions          = var.alarm_notification_arns
}

resource "aws_cloudwatch_metric_alarm" "dead_letter_depth" {
  alarm_name          = "ed-arch-processor-dead-letters"
  alarm_description   = "${aws_sqs_queue.processor_dead_letter.name} holds messages the processor failed ${var.sqs_max_receive_count} times. Fix the cause, then move them back with an SQS redrive to ${aws_sqs_queue.processor.name}."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.processor_dead_letter.name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = var.alarm_notification_arns
  ok_actions          = var.alarm_notification_arns
}
