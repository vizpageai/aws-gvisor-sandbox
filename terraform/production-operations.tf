locals {
  production_operations_enabled = var.enable_production_operations
  audit_bucket_name             = "${var.name}-${data.aws_caller_identity.current.account_id}-${var.region}-audit"
}

# EKS Fargate forwards stdout/stderr without another DaemonSet or always-on
# collector. Retention is deliberately short to bound CloudWatch storage cost.
resource "aws_cloudwatch_log_group" "fargate" {
  count = local.production_operations_enabled ? 1 : 0

  name              = "/aws/eks/${var.name}/fargate"
  retention_in_days = var.fargate_log_retention_days
  tags              = local.tags
}

resource "kubernetes_namespace_v1" "aws_observability" {
  count = local.production_operations_enabled ? 1 : 0

  metadata {
    name = "aws-observability"
    labels = {
      aws-observability = "enabled"
    }
  }
}

resource "kubernetes_config_map_v1" "aws_logging" {
  count = local.production_operations_enabled ? 1 : 0

  metadata {
    name      = "aws-logging"
    namespace = kubernetes_namespace_v1.aws_observability[0].metadata[0].name
  }

  data = {
    flb_log_cw     = "false"
    "output.conf"  = <<-EOT
      [OUTPUT]
          Name cloudwatch_logs
          Match kube.*
          region ${var.region}
          log_group_name ${aws_cloudwatch_log_group.fargate[0].name}
          log_stream_prefix fargate-
          auto_create_group false
    EOT
    "filters.conf" = <<-EOT
      [FILTER]
          Name parser
          Match *
          Key_Name log
          Parser crio
      [FILTER]
          Name kubernetes
          Match kube.*
          Merge_Log On
          Keep_Log Off
          Buffer_Size 0
          Kube_Meta_Cache_TTL 300s
    EOT
    "parsers.conf" = <<-EOT
      [PARSER]
          Name crio
          Format Regex
          Regex ^(?<time>[^ ]+) (?<stream>stdout|stderr) (?<logtag>P|F) (?<log>.*)$
          Time_Key time
          Time_Format %Y-%m-%dT%H:%M:%S.%L%z
    EOT
  }
}

data "aws_iam_policy_document" "fargate_logging" {
  count = local.production_operations_enabled ? 1 : 0

  statement {
    sid       = "WriteFargateLogs"
    effect    = "Allow"
    actions   = ["logs:CreateLogStream", "logs:DescribeLogStreams", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.fargate[0].arn}:*"]
  }
}

resource "aws_iam_role_policy" "checkpoint_fargate_logging" {
  count = local.production_operations_enabled && var.enable_checkpoint_restore ? 1 : 0

  name   = "${var.name}-fargate-logging"
  role   = module.checkpoint_control_fargate[0].iam_role_name
  policy = data.aws_iam_policy_document.fargate_logging[0].json
}

resource "aws_iam_role_policy" "database_gateway_fargate_logging" {
  count = local.production_operations_enabled && var.enable_aurora_tenant_databases ? 1 : 0

  name   = "${var.name}-fargate-logging"
  role   = module.database_gateway_fargate[0].iam_role_name
  policy = data.aws_iam_policy_document.fargate_logging[0].json
}

resource "aws_iam_role_policy" "karpenter_fargate_logging" {
  count = local.production_operations_enabled && var.enable_karpenter ? 1 : 0

  name   = "${var.name}-fargate-logging"
  role   = module.karpenter_fargate[0].iam_role_name
  policy = data.aws_iam_policy_document.fargate_logging[0].json
}

resource "aws_sns_topic" "operations" {
  count = local.production_operations_enabled ? 1 : 0

  name = "${var.name}-operations"
  tags = local.tags
}

resource "aws_sns_topic_subscription" "operations_email" {
  count = local.production_operations_enabled && var.operations_alert_email != null ? 1 : 0

  topic_arn = aws_sns_topic.operations[0].arn
  protocol  = "email"
  endpoint  = var.operations_alert_email
}

# One management-event trail is free of CloudTrail event-ingestion charges.
# The only ongoing cost here is the small, lifecycle-bounded S3 footprint.
resource "aws_s3_bucket" "audit" {
  count = local.production_operations_enabled ? 1 : 0

  bucket = local.audit_bucket_name
  tags   = local.tags
}

resource "aws_s3_bucket_public_access_block" "audit" {
  count = local.production_operations_enabled ? 1 : 0

  bucket                  = aws_s3_bucket.audit[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "audit" {
  count = local.production_operations_enabled ? 1 : 0

  bucket = aws_s3_bucket.audit[0].id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "audit" {
  count = local.production_operations_enabled ? 1 : 0

  bucket = aws_s3_bucket.audit[0].id
  versioning_configuration { status = "Enabled" }
}

resource "aws_s3_bucket_lifecycle_configuration" "audit" {
  count = local.production_operations_enabled ? 1 : 0

  bucket = aws_s3_bucket.audit[0].id
  rule {
    id     = "expire-audit-logs"
    status = "Enabled"
    filter {}
    expiration { days = 90 }
    noncurrent_version_expiration { noncurrent_days = 7 }
  }

  depends_on = [aws_s3_bucket_versioning.audit]
}

data "aws_iam_policy_document" "audit_bucket" {
  count = local.production_operations_enabled ? 1 : 0

  statement {
    sid       = "AWSCloudTrailAclCheck"
    effect    = "Allow"
    actions   = ["s3:GetBucketAcl"]
    resources = [aws_s3_bucket.audit[0].arn]
    principals {
      type        = "Service"
      identifiers = ["cloudtrail.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceArn"
      values   = ["arn:${data.aws_partition.current.partition}:cloudtrail:${var.region}:${data.aws_caller_identity.current.account_id}:trail/${var.name}-management"]
    }
  }

  statement {
    sid       = "AWSCloudTrailWrite"
    effect    = "Allow"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.audit[0].arn}/AWSLogs/${data.aws_caller_identity.current.account_id}/*"]
    principals {
      type        = "Service"
      identifiers = ["cloudtrail.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "s3:x-amz-acl"
      values   = ["bucket-owner-full-control"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceArn"
      values   = ["arn:${data.aws_partition.current.partition}:cloudtrail:${var.region}:${data.aws_caller_identity.current.account_id}:trail/${var.name}-management"]
    }
  }

  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.audit[0].arn, "${aws_s3_bucket.audit[0].arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "audit" {
  count = local.production_operations_enabled ? 1 : 0

  bucket = aws_s3_bucket.audit[0].id
  policy = data.aws_iam_policy_document.audit_bucket[0].json
}

resource "aws_cloudtrail" "management" {
  count = local.production_operations_enabled ? 1 : 0

  name                          = "${var.name}-management"
  s3_bucket_name                = aws_s3_bucket.audit[0].id
  include_global_service_events = true
  is_multi_region_trail         = true
  enable_log_file_validation    = true

  event_selector {
    read_write_type           = "All"
    include_management_events = true
  }

  depends_on = [aws_s3_bucket_policy.audit]
  tags       = local.tags
}

# Back up only explicitly managed durable workspaces. Instant sandboxes do not
# carry this tag and therefore do not create snapshots or backup charges.
data "aws_iam_policy_document" "backup_assume_role" {
  count = local.production_operations_enabled && var.enable_ebs_csi ? 1 : 0

  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["backup.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "backup" {
  count = local.production_operations_enabled && var.enable_ebs_csi ? 1 : 0

  name               = "${var.name}-durable-ebs-backup"
  assume_role_policy = data.aws_iam_policy_document.backup_assume_role[0].json
  tags               = local.tags
}

resource "aws_iam_role_policy_attachment" "backup" {
  count = local.production_operations_enabled && var.enable_ebs_csi ? 1 : 0

  role       = aws_iam_role.backup[0].name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/service-role/AWSBackupServiceRolePolicyForBackup"
}

resource "aws_iam_role_policy_attachment" "backup_restore" {
  count = local.production_operations_enabled && var.enable_ebs_csi ? 1 : 0

  role       = aws_iam_role.backup[0].name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/service-role/AWSBackupServiceRolePolicyForRestores"
}

resource "aws_backup_vault" "durable_ebs" {
  count = local.production_operations_enabled && var.enable_ebs_csi ? 1 : 0

  name = "${var.name}-durable-ebs"
  tags = local.tags
}

resource "aws_backup_plan" "durable_ebs" {
  count = local.production_operations_enabled && var.enable_ebs_csi ? 1 : 0

  name = "${var.name}-durable-ebs-daily"
  rule {
    rule_name         = "daily"
    target_vault_name = aws_backup_vault.durable_ebs[0].name
    schedule          = "cron(0 5 ? * * *)"
    start_window      = 60
    completion_window = 180
    lifecycle { delete_after = var.durable_ebs_backup_retention_days }
  }
  tags = local.tags
}

resource "aws_backup_selection" "durable_ebs" {
  count = local.production_operations_enabled && var.enable_ebs_csi ? 1 : 0

  name         = "${var.name}-managed-durable-ebs"
  plan_id      = aws_backup_plan.durable_ebs[0].id
  iam_role_arn = aws_iam_role.backup[0].arn
  resources    = ["arn:${data.aws_partition.current.partition}:ec2:${var.region}:${data.aws_caller_identity.current.account_id}:volume/*"]

  selection_tag {
    type  = "STRINGEQUALS"
    key   = "sandbox.gvisor.dev/managed"
    value = "true"
  }

  depends_on = [aws_iam_role_policy_attachment.backup]
}
