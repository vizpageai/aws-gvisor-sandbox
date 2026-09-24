resource "aws_dynamodb_table" "chatgpt_users" {
  count = var.enable_chatgpt_multi_tenancy ? 1 : 0

  name         = var.chatgpt_user_table_name
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "identity_hash"

  attribute {
    name = "identity_hash"
    type = "S"
  }

  attribute {
    name = "tenant_id"
    type = "S"
  }

  global_secondary_index {
    name            = "tenant-id-index"
    hash_key        = "tenant_id"
    projection_type = "ALL"
  }

  server_side_encryption {
    enabled = true
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }

  point_in_time_recovery {
    enabled = true
  }

  deletion_protection_enabled = true
  tags                        = local.tags
}

resource "aws_dynamodb_table" "sandbox_automations" {
  count = var.enable_sandbox_automation ? 1 : 0

  name         = var.sandbox_automation_table_name
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "tenant_id"
  range_key    = "resource_key"

  attribute {
    name = "tenant_id"
    type = "S"
  }
  attribute {
    name = "resource_key"
    type = "S"
  }
  attribute {
    name = "dispatch_partition"
    type = "S"
  }
  attribute {
    name = "next_run"
    type = "N"
  }

  global_secondary_index {
    name            = "due-index"
    hash_key        = "dispatch_partition"
    range_key       = "next_run"
    projection_type = "ALL"
  }
  ttl {
    attribute_name = "expires_at"
    enabled        = true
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
      "dynamodb:DeleteItem",
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:Query",
      "dynamodb:TransactWriteItems",
      "dynamodb:UpdateItem",
    ]
    resources = [
      aws_dynamodb_table.chatgpt_users[0].arn,
      "${aws_dynamodb_table.chatgpt_users[0].arn}/index/tenant-id-index",
    ]
  }
}

resource "aws_iam_role_policy" "chatgpt_user_registry" {
  count = var.enable_chatgpt_multi_tenancy ? 1 : 0

  name   = "${var.name}-chatgpt-user-registry"
  role   = var.chatgpt_app_iam_role_name
  policy = data.aws_iam_policy_document.chatgpt_user_registry[0].json
}

data "aws_iam_policy_document" "sandbox_automations" {
  count = var.enable_sandbox_automation ? 1 : 0

  statement {
    sid    = "UseTenantAutomationControlPlane"
    effect = "Allow"
    actions = [
      "dynamodb:DeleteItem", "dynamodb:DescribeTable", "dynamodb:GetItem",
      "dynamodb:PutItem", "dynamodb:Query", "dynamodb:UpdateItem",
      "dynamodb:TransactWriteItems",
    ]
    resources = [
      aws_dynamodb_table.sandbox_automations[0].arn,
      "${aws_dynamodb_table.sandbox_automations[0].arn}/index/due-index",
    ]
  }
}

resource "aws_iam_role_policy" "sandbox_automations" {
  count = var.enable_sandbox_automation ? 1 : 0

  name   = "${var.name}-sandbox-automations"
  role   = var.chatgpt_app_iam_role_name
  policy = data.aws_iam_policy_document.sandbox_automations[0].json
}

# Sandbox creation pins a trusted image tag to its digest before any Pod is
# created. For first-party images that lookup is ecr:DescribeImages, limited to
# the sandbox image repositories; it grants no pull, push, or layer access.
data "aws_iam_policy_document" "chatgpt_sandbox_images" {
  count = var.enable_chatgpt_multi_tenancy ? 1 : 0

  statement {
    sid       = "ResolveSandboxImageDigests"
    effect    = "Allow"
    actions   = ["ecr:DescribeImages"]
    resources = ["arn:${data.aws_partition.current.partition}:ecr:${var.region}:${data.aws_caller_identity.current.account_id}:repository/${var.sandbox_image_repository_prefix}*"]
  }
}

resource "aws_iam_role_policy" "chatgpt_sandbox_images" {
  count = var.enable_chatgpt_multi_tenancy ? 1 : 0

  name   = "${var.name}-chatgpt-sandbox-images"
  role   = var.chatgpt_app_iam_role_name
  policy = data.aws_iam_policy_document.chatgpt_sandbox_images[0].json
}
