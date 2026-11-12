locals {
  checkpoint_controller_namespace = "gvisor-checkpoint-system"
  checkpoint_controller_sa        = "gvisor-checkpoint-controller"
}

module "checkpoint_control_fargate" {
  count = var.enable_checkpoint_restore ? 1 : 0

  source  = "terraform-aws-modules/eks/aws//modules/fargate-profile"
  version = "20.37.2"

  cluster_name = module.eks.cluster_name
  name         = "${var.name}-checkpoint-control"
  subnet_ids   = module.vpc.private_subnets
  selectors = [
    {
      namespace = local.checkpoint_controller_namespace
      labels = {
        "sandbox.gvisor.dev/control-plane" = "true"
      }
    },
    {
      namespace = "default"
      labels = {
        "sandbox.gvisor.dev/control-plane" = "true"
      }
    },
  ]

  tags = local.tags
}

# The legacy Service load balancer targets worker NodePorts. kube-proxy then
# SNATs and forwards that traffic to the ChatGPT app's Fargate ENI, whose EKS
# cluster security group otherwise accepts only same-group traffic.
resource "aws_vpc_security_group_ingress_rule" "chatgpt_fargate_from_nodes" {
  count = var.enable_checkpoint_restore ? 1 : 0

  security_group_id            = module.eks.cluster_primary_security_group_id
  referenced_security_group_id = module.eks.node_security_group_id
  description                  = "ChatGPT MCP from worker NodePort proxy"
  ip_protocol                  = "tcp"
  from_port                    = 8000
  to_port                      = 8000

  tags = local.tags
}

resource "aws_sqs_queue" "checkpoint_interruption_dlq" {
  count = var.enable_checkpoint_restore ? 1 : 0

  name                      = "${var.name}-checkpoint-interruptions-dlq"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
  tags                      = local.tags
}

resource "aws_sqs_queue" "checkpoint_interruptions" {
  count = var.enable_checkpoint_restore ? 1 : 0

  name                       = "${var.name}-checkpoint-interruptions"
  message_retention_seconds  = 86400
  visibility_timeout_seconds = 300
  receive_wait_time_seconds  = 0
  sqs_managed_sse_enabled    = true
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.checkpoint_interruption_dlq[0].arn
    maxReceiveCount     = 5
  })
  tags = local.tags
}

resource "aws_cloudwatch_event_rule" "checkpoint_spot_interruption" {
  count = var.enable_checkpoint_restore ? 1 : 0

  name = "${var.name}-checkpoint-spot-interruption"
  event_pattern = jsonencode({
    source      = ["aws.ec2"]
    detail-type = ["EC2 Spot Instance Interruption Warning"]
  })
  tags = local.tags
}

resource "aws_cloudwatch_event_rule" "checkpoint_rebalance" {
  count = var.enable_checkpoint_restore ? 1 : 0

  name = "${var.name}-checkpoint-rebalance"
  event_pattern = jsonencode({
    source      = ["aws.ec2"]
    detail-type = ["EC2 Instance Rebalance Recommendation"]
  })
  tags = local.tags
}

resource "aws_cloudwatch_event_target" "checkpoint_spot_interruption" {
  count = var.enable_checkpoint_restore ? 1 : 0

  rule = aws_cloudwatch_event_rule.checkpoint_spot_interruption[0].name
  arn  = aws_sqs_queue.checkpoint_interruptions[0].arn
}

resource "aws_cloudwatch_event_target" "checkpoint_rebalance" {
  count = var.enable_checkpoint_restore ? 1 : 0

  rule = aws_cloudwatch_event_rule.checkpoint_rebalance[0].name
  arn  = aws_sqs_queue.checkpoint_interruptions[0].arn
}

data "aws_iam_policy_document" "checkpoint_interruption_queue" {
  count = var.enable_checkpoint_restore ? 1 : 0

  statement {
    effect    = "Allow"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.checkpoint_interruptions[0].arn]
    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }
    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values = [
        aws_cloudwatch_event_rule.checkpoint_spot_interruption[0].arn,
        aws_cloudwatch_event_rule.checkpoint_rebalance[0].arn,
      ]
    }
  }
}

resource "aws_sqs_queue_policy" "checkpoint_interruptions" {
  count = var.enable_checkpoint_restore ? 1 : 0

  queue_url = aws_sqs_queue.checkpoint_interruptions[0].url
  policy    = data.aws_iam_policy_document.checkpoint_interruption_queue[0].json
}

resource "aws_cloudwatch_metric_alarm" "checkpoint_interruption_queue_age" {
  count = var.enable_checkpoint_restore ? 1 : 0

  alarm_name          = "${var.name}-checkpoint-interruption-queue-age"
  alarm_description   = "Checkpoint controller has not consumed a Spot interruption event within one minute."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateAgeOfOldestMessage"
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 60
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  # No notification target: the alarms stay visible in CloudWatch and can be
  # wired to a real channel later by setting alarm_actions here.
  alarm_actions = []
  dimensions = {
    QueueName = aws_sqs_queue.checkpoint_interruptions[0].name
  }
  tags = local.tags
}

resource "aws_cloudwatch_metric_alarm" "checkpoint_interruption_dlq" {
  count = var.enable_checkpoint_restore ? 1 : 0

  alarm_name          = "${var.name}-checkpoint-interruption-dlq"
  alarm_description   = "A Spot interruption event exhausted controller retries and entered the DLQ."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  # No notification target: the alarms stay visible in CloudWatch and can be
  # wired to a real channel later by setting alarm_actions here.
  alarm_actions = []
  dimensions = {
    QueueName = aws_sqs_queue.checkpoint_interruption_dlq[0].name
  }
  tags = local.tags
}

data "aws_iam_policy_document" "checkpoint_controller_assume_role" {
  count = var.enable_checkpoint_restore ? 1 : 0

  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [module.eks.oidc_provider_arn]
    }
    condition {
      test     = "StringEquals"
      variable = "${local.oidc_provider_url}:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "${local.oidc_provider_url}:sub"
      values   = ["system:serviceaccount:${local.checkpoint_controller_namespace}:${local.checkpoint_controller_sa}"]
    }
  }
}

resource "aws_iam_role" "checkpoint_controller" {
  count              = var.enable_checkpoint_restore ? 1 : 0
  name               = "${var.name}-checkpoint-controller"
  assume_role_policy = data.aws_iam_policy_document.checkpoint_controller_assume_role[0].json
  tags               = local.tags
}

data "aws_iam_policy_document" "checkpoint_controller" {
  count = var.enable_checkpoint_restore ? 1 : 0

  statement {
    sid       = "CheckpointObjectStorage"
    effect    = "Allow"
    actions   = ["s3:DeleteObject", "s3:DeleteObjectVersion", "s3:GetObject", "s3:GetObjectVersion", "s3:PutObject"]
    resources = ["arn:aws:s3:::${var.chatgpt_artifact_bucket_name}/checkpoints/*"]
  }
  statement {
    sid       = "ConsumeCheckpointInterruptionEvents"
    effect    = "Allow"
    actions   = ["sqs:DeleteMessage", "sqs:GetQueueAttributes", "sqs:ReceiveMessage"]
    resources = [aws_sqs_queue.checkpoint_interruptions[0].arn]
  }
  statement {
    sid       = "CheckpointObjectMetadata"
    effect    = "Allow"
    actions   = ["s3:ListBucket"]
    resources = ["arn:aws:s3:::${var.chatgpt_artifact_bucket_name}"]
    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["checkpoints/*"]
    }
  }
  statement {
    sid    = "ManageCheckpointSnapshots"
    effect = "Allow"
    actions = [
      "ec2:CopySnapshot",
      "ec2:CreateSnapshot",
      "ec2:CreateTags",
      "ec2:CreateVolume",
      "ec2:DeleteVolume",
      "ec2:DescribeSnapshots",
      "ec2:DescribeVolumes",
      "ec2:DeleteSnapshot",
    ]
    resources = ["*"]
  }
  statement {
    # Confirms a NotReady node's instance has ended before fencing it with
    # node.kubernetes.io/out-of-service; read-only, no resource-level scoping.
    sid       = "ConfirmLostNodes"
    effect    = "Allow"
    actions   = ["ec2:DescribeInstances"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "checkpoint_controller" {
  count  = var.enable_checkpoint_restore ? 1 : 0
  name   = "CheckpointController"
  role   = aws_iam_role.checkpoint_controller[0].name
  policy = data.aws_iam_policy_document.checkpoint_controller[0].json
}

output "checkpoint_controller_role_arn" {
  description = "IRSA role for the trusted checkpoint controller."
  value       = try(aws_iam_role.checkpoint_controller[0].arn, null)
}

output "checkpoint_interruption_queue_url" {
  description = "Dedicated Spot interruption queue consumed by the checkpoint controller."
  value       = try(aws_sqs_queue.checkpoint_interruptions[0].url, null)
}
