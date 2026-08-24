resource "aws_dynamodb_table" "chatgpt_users" {
  count = var.enable_chatgpt_multi_tenancy ? 1 : 0

  name         = var.chatgpt_user_table_name
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "identity_hash"

  attribute {
    name = "identity_hash"
    type = "S"
  }

  server_side_encryption {
    enabled = true
  }

  point_in_time_recovery {
    enabled = true
  }

  deletion_protection_enabled = true
  tags                        = local.tags
}

data "aws_iam_policy_document" "chatgpt_user_registry" {
  count = var.enable_chatgpt_multi_tenancy ? 1 : 0

  statement {
    sid    = "UseUserRegistry"
    effect = "Allow"
    actions = [
      "dynamodb:DescribeTable",
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
    ]
    resources = [aws_dynamodb_table.chatgpt_users[0].arn]
  }
}

resource "aws_iam_role_policy" "chatgpt_user_registry" {
  count = var.enable_chatgpt_multi_tenancy ? 1 : 0

  name   = "${var.name}-chatgpt-user-registry"
  role   = var.chatgpt_app_iam_role_name
  policy = data.aws_iam_policy_document.chatgpt_user_registry[0].json
}
