module "load_balancer_controller_irsa" {
  count = var.enable_production_alb ? 1 : 0

  source  = "terraform-aws-modules/iam/aws//modules/iam-role-for-service-accounts-eks"
  version = "~> 5.0"

  role_name                              = "${var.name}-aws-load-balancer-controller"
  attach_load_balancer_controller_policy = true

  oidc_providers = {
    main = {
      provider_arn               = module.eks.oidc_provider_arn
      namespace_service_accounts = ["default:aws-load-balancer-controller"]
    }
  }

  tags = local.tags
}

# The trusted HTTP egress proxy runs on Fargate, whose pod ENIs use the EKS
# primary security group. Permit only proxy traffic from sandbox worker nodes;
# tenant and proxy NetworkPolicies remain the per-pod authorization boundary.
resource "aws_vpc_security_group_ingress_rule" "egress_proxy_from_sandbox_nodes" {
  count = var.enable_production_alb ? 1 : 0

  security_group_id            = module.eks.cluster_primary_security_group_id
  referenced_security_group_id = module.eks.node_security_group_id
  description                  = "Restricted sandbox HTTP proxy from worker nodes"
  ip_protocol                  = "tcp"
  from_port                    = 3128
  to_port                      = 3128

  tags = local.tags
}

resource "kubernetes_service_account_v1" "load_balancer_controller" {
  count = var.enable_production_alb ? 1 : 0

  metadata {
    name      = "aws-load-balancer-controller"
    namespace = "default"
    annotations = {
      "eks.amazonaws.com/role-arn" = module.load_balancer_controller_irsa[0].iam_role_arn
    }
  }
}

resource "helm_release" "load_balancer_controller" {
  count = var.enable_production_alb ? 1 : 0

  name       = "aws-load-balancer-controller"
  namespace  = "default"
  repository = "https://aws.github.io/eks-charts"
  chart      = "aws-load-balancer-controller"
  version    = "1.14.0"

  values = [yamlencode({
    clusterName  = module.eks.cluster_name
    region       = var.region
    vpcId        = module.vpc.vpc_id
    replicaCount = 2
    serviceAccount = {
      create = false
      name   = kubernetes_service_account_v1.load_balancer_controller[0].metadata[0].name
    }
    podLabels = {
      "sandbox.gvisor.dev/control-plane" = "true"
    }
    enableServiceMutatorWebhook = false
    resources = {
      requests = { cpu = "100m", memory = "256Mi" }
      limits   = { cpu = "1", memory = "512Mi" }
    }
  })]

  depends_on = [module.load_balancer_controller_irsa]
}

resource "aws_s3_bucket" "alb_access_logs" {
  count = var.enable_production_alb ? 1 : 0

  bucket = "${var.name}-${data.aws_caller_identity.current.account_id}-${var.region}-alb-logs"
  tags   = local.tags
}

resource "aws_s3_bucket_public_access_block" "alb_access_logs" {
  count = var.enable_production_alb ? 1 : 0

  bucket                  = aws_s3_bucket.alb_access_logs[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "alb_access_logs" {
  count = var.enable_production_alb ? 1 : 0

  bucket = aws_s3_bucket.alb_access_logs[0].id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "alb_access_logs" {
  count = var.enable_production_alb ? 1 : 0

  bucket = aws_s3_bucket.alb_access_logs[0].id
  rule {
    id     = "expire"
    status = "Enabled"
    filter {}
    expiration { days = var.alb_access_log_retention_days }
  }
}

data "aws_iam_policy_document" "alb_access_logs" {
  count = var.enable_production_alb ? 1 : 0

  statement {
    sid     = "AllowALBLogDelivery"
    effect  = "Allow"
    actions = ["s3:PutObject"]
    resources = [
      "${aws_s3_bucket.alb_access_logs[0].arn}/AWSLogs/${data.aws_caller_identity.current.account_id}/*"
    ]
    principals {
      type        = "Service"
      identifiers = ["logdelivery.elasticloadbalancing.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "s3:x-amz-acl"
      values   = ["bucket-owner-full-control"]
    }
  }

  statement {
    sid       = "AllowALBLogDeliveryAclCheck"
    effect    = "Allow"
    actions   = ["s3:GetBucketAcl"]
    resources = [aws_s3_bucket.alb_access_logs[0].arn]
    principals {
      type        = "Service"
      identifiers = ["logdelivery.elasticloadbalancing.amazonaws.com"]
    }
  }

  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]
    resources = [
      aws_s3_bucket.alb_access_logs[0].arn,
      "${aws_s3_bucket.alb_access_logs[0].arn}/*",
    ]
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

resource "aws_s3_bucket_policy" "alb_access_logs" {
  count = var.enable_production_alb ? 1 : 0

  bucket = aws_s3_bucket.alb_access_logs[0].id
  policy = data.aws_iam_policy_document.alb_access_logs[0].json
}

resource "aws_wafv2_web_acl" "mcp" {
  count = var.enable_production_alb ? 1 : 0

  name  = "${var.name}-mcp"
  scope = "REGIONAL"

  default_action {
    allow {}
  }

  rule {
    name     = "per-ip-rate-limit"
    priority = 0
    action {
      block {}
    }
    statement {
      rate_based_statement {
        aggregate_key_type = "IP"
        limit              = var.alb_waf_requests_per_five_minutes
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "${var.name}-mcp-rate-limit"
      sampled_requests_enabled   = true
    }
  }

  rule {
    name     = "aws-common-rule-set"
    priority = 10
    override_action {
      none {}
    }
    statement {
      managed_rule_group_statement {
        name        = "AWSManagedRulesCommonRuleSet"
        vendor_name = "AWS"

        rule_action_override {
          action_to_use {
            count {}
          }
          name = "CrossSiteScripting_BODY"
        }
        rule_action_override {
          action_to_use {
            count {}
          }
          name = "EC2MetaDataSSRF_BODY"
        }
        rule_action_override {
          action_to_use {
            count {}
          }
          name = "GenericLFI_BODY"
        }
        rule_action_override {
          action_to_use {
            count {}
          }
          name = "GenericRFI_BODY"
        }
        rule_action_override {
          action_to_use {
            count {}
          }
          name = "SizeRestrictions_BODY"
        }
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "${var.name}-mcp-common"
      sampled_requests_enabled   = true
    }
  }

  rule {
    name     = "aws-known-bad-inputs"
    priority = 20
    override_action {
      none {}
    }
    statement {
      managed_rule_group_statement {
        name        = "AWSManagedRulesKnownBadInputsRuleSet"
        vendor_name = "AWS"
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "${var.name}-mcp-known-bad-inputs"
      sampled_requests_enabled   = true
    }
  }

  visibility_config {
    cloudwatch_metrics_enabled = true
    metric_name                = "${var.name}-mcp"
    sampled_requests_enabled   = true
  }

  tags = local.tags
}

resource "aws_cloudwatch_log_group" "waf" {
  count = var.enable_production_alb ? 1 : 0

  name              = "aws-waf-logs-${var.name}-mcp"
  retention_in_days = var.alb_access_log_retention_days
  tags              = local.tags
}

resource "aws_wafv2_web_acl_logging_configuration" "mcp" {
  count = var.enable_production_alb ? 1 : 0

  resource_arn            = aws_wafv2_web_acl.mcp[0].arn
  log_destination_configs = [aws_cloudwatch_log_group.waf[0].arn]

  redacted_fields {
    single_header {
      name = "authorization"
    }
  }
  redacted_fields {
    single_header {
      name = "cookie"
    }
  }
}

resource "kubernetes_ingress_v1" "mcp" {
  count = var.enable_production_alb ? 1 : 0

  metadata {
    name      = "gvisor-chatgpt-edge"
    namespace = "default"
    annotations = {
      "alb.ingress.kubernetes.io/scheme"       = "internet-facing"
      "alb.ingress.kubernetes.io/group.name"   = "gvisor-public"
      "alb.ingress.kubernetes.io/target-type"  = "ip"
      "alb.ingress.kubernetes.io/listen-ports" = jsonencode([{ HTTPS = 443 }])
      "alb.ingress.kubernetes.io/certificate-arn" = join(",", compact([
        var.chatgpt_mcp_certificate_arn,
        var.atl_sandbox_certificate_arn,
        var.enable_public_sandbox_apps ? var.public_sandbox_app_certificate_arn : null,
      ]))
      "alb.ingress.kubernetes.io/ssl-policy"                   = "ELBSecurityPolicy-TLS13-1-2-2021-06"
      "alb.ingress.kubernetes.io/healthcheck-path"             = "/health"
      "alb.ingress.kubernetes.io/healthcheck-interval-seconds" = "10"
      "alb.ingress.kubernetes.io/success-codes"                = "200"
      "alb.ingress.kubernetes.io/wafv2-acl-arn"                = aws_wafv2_web_acl.mcp[0].arn
      "alb.ingress.kubernetes.io/load-balancer-attributes" = join(",", [
        "access_logs.s3.enabled=true",
        "access_logs.s3.bucket=${aws_s3_bucket.alb_access_logs[0].bucket}",
        "deletion_protection.enabled=true",
        "idle_timeout.timeout_seconds=3600",
        "routing.http.drop_invalid_header_fields.enabled=true",
        "routing.http2.enabled=true",
      ])
      "alb.ingress.kubernetes.io/target-group-attributes" = "deregistration_delay.timeout_seconds=30"
      "alb.ingress.kubernetes.io/tags"                    = "Project=${var.name},Environment=production"
    }
  }

  spec {
    ingress_class_name = "alb"
    rule {
      host = var.chatgpt_mcp_hostname
      http {
        path {
          path      = "/"
          path_type = "Prefix"
          backend {
            service {
              name = "gvisor-chatgpt-edge"
              port {
                number = 8080
              }
            }
          }
        }
      }
    }
    rule {
      host = var.atl_sandbox_hostname
      http {
        path {
          path      = "/"
          path_type = "Prefix"
          backend {
            service {
              name = "gvisor-chatgpt-edge"
              port {
                number = 8080
              }
            }
          }
        }
      }
    }
  }

  depends_on = [
    helm_release.load_balancer_controller,
    aws_s3_bucket_policy.alb_access_logs,
  ]
}
