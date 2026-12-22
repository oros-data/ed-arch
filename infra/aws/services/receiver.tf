resource "aws_lambda_function" "receiver" {
  function_name                  = local.base.receiver_function_name
  description                    = "Receives events over HTTPS, stores each receipt in DynamoDB and publishes it to the receipts topic."
  role                           = local.base.receiver_role_arn
  package_type                   = "Image"
  image_uri                      = local.images.receiver
  architectures                  = ["x86_64"]
  memory_size                    = var.receiver_memory_mb
  timeout                        = var.receiver_timeout_seconds
  reserved_concurrent_executions = coalesce(var.receiver_reserved_concurrency, -1)

  environment {
    variables = {
      AWS_LWA_PORT                 = "8000"
      AWS_LWA_READINESS_CHECK_PATH = "/health"
      SECRET_STORE                 = "aws-secrets-manager"
      RECEIPT_STORE                = "dynamodb"
      DYNAMODB_TABLE               = local.base.dynamodb_table
      MESSAGING                    = "aws"
      SNS_TOPIC_ARN                = local.base.sns_topic_arn
      LOG_LEVEL                    = var.log_level
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = local.base.log_groups.receiver
  }
}

resource "aws_lambda_function_url" "receiver" {
  function_name      = aws_lambda_function.receiver.function_name
  authorization_type = "NONE"
}

resource "aws_lambda_permission" "receiver_url" {
  statement_id           = "PublicFunctionUrl"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.receiver.function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "receiver_invoke_through_url" {
  statement_id             = "InvokeThroughFunctionUrl"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.receiver.function_name
  principal                = "*"
  invoked_via_function_url = true
}
