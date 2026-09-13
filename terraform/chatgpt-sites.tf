locals {
  chatgpt_static_site_bucket_name = var.chatgpt_static_site_bucket_name != null ? var.chatgpt_static_site_bucket_name : "${var.name}-${data.aws_caller_identity.current.account_id}-${var.region}-chatgpt-sites"
}

resource "aws_s3_bucket" "chatgpt_static_sites" {
  count = var.enable_chatgpt_static_sites ? 1 : 0

  bucket = local.chatgpt_static_site_bucket_name
  tags   = local.tags
}

resource "aws_s3_bucket_ownership_controls" "chatgpt_static_sites" {
  count = var.enable_chatgpt_static_sites ? 1 : 0

  bucket = aws_s3_bucket.chatgpt_static_sites[0].id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "chatgpt_static_sites" {
  count = var.enable_chatgpt_static_sites ? 1 : 0

  bucket                  = aws_s3_bucket.chatgpt_static_sites[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "chatgpt_static_sites" {
  count = var.enable_chatgpt_static_sites ? 1 : 0

  bucket = aws_s3_bucket.chatgpt_static_sites[0].id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "chatgpt_static_sites" {
  count = var.enable_chatgpt_static_sites ? 1 : 0

  bucket = aws_s3_bucket.chatgpt_static_sites[0].id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_cloudfront_origin_access_control" "chatgpt_static_sites" {
  count = var.enable_chatgpt_static_sites ? 1 : 0

  name                              = "${var.name}-chatgpt-static-sites"
  description                       = "Read-only access to explicitly published ChatGPT static-site releases"
  origin_access_control_origin_type = "s3"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}

data "aws_cloudfront_cache_policy" "caching_optimized" {
  count = var.enable_chatgpt_static_sites ? 1 : 0
  name  = "Managed-CachingOptimized"
}

data "aws_cloudfront_response_headers_policy" "security_headers" {
  count = var.enable_chatgpt_static_sites ? 1 : 0
  name  = "Managed-SecurityHeadersPolicy"
}

resource "aws_cloudfront_distribution" "chatgpt_static_sites" {
  count = var.enable_chatgpt_static_sites ? 1 : 0

  enabled         = true
  is_ipv6_enabled = true
  comment         = "Public releases explicitly published from ${var.name} ChatGPT sandboxes"
  price_class     = "PriceClass_100"

  origin {
    domain_name              = aws_s3_bucket.chatgpt_static_sites[0].bucket_regional_domain_name
    origin_id                = "chatgpt-static-sites-s3"
    origin_access_control_id = aws_cloudfront_origin_access_control.chatgpt_static_sites[0].id

    s3_origin_config {
      origin_access_identity = ""
    }
  }

  default_cache_behavior {
    target_origin_id           = "chatgpt-static-sites-s3"
    viewer_protocol_policy     = "redirect-to-https"
    allowed_methods            = ["GET", "HEAD", "OPTIONS"]
    cached_methods             = ["GET", "HEAD", "OPTIONS"]
    compress                   = true
    cache_policy_id            = data.aws_cloudfront_cache_policy.caching_optimized[0].id
    response_headers_policy_id = data.aws_cloudfront_response_headers_policy.security_headers[0].id
  }

  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }

  viewer_certificate {
    cloudfront_default_certificate = true
  }

  # CloudFront normalizes the empty OAI required for OAC-only S3 origins to
  # null. The provider models origins as a set, so it cannot ignore only that
  # nested value; ignore the immutable origin block to prevent endless no-op
  # distribution updates. OAC and bucket-policy resources remain managed.
  lifecycle {
    ignore_changes = [origin]
  }

  tags = local.tags
}

data "aws_iam_policy_document" "chatgpt_static_site_bucket" {
  count = var.enable_chatgpt_static_sites ? 1 : 0

  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]
    resources = [
      aws_s3_bucket.chatgpt_static_sites[0].arn,
      "${aws_s3_bucket.chatgpt_static_sites[0].arn}/*",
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

  statement {
    sid       = "AllowCloudFrontReadOnly"
    effect    = "Allow"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.chatgpt_static_sites[0].arn}/sites/*"]
    principals {
      type        = "Service"
      identifiers = ["cloudfront.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "AWS:SourceArn"
      values   = [aws_cloudfront_distribution.chatgpt_static_sites[0].arn]
    }
  }
}

resource "aws_s3_bucket_policy" "chatgpt_static_sites" {
  count = var.enable_chatgpt_static_sites ? 1 : 0

  bucket = aws_s3_bucket.chatgpt_static_sites[0].id
  policy = data.aws_iam_policy_document.chatgpt_static_site_bucket[0].json
}

data "aws_iam_policy_document" "chatgpt_static_site_publisher" {
  count = var.enable_chatgpt_static_sites ? 1 : 0

  statement {
    sid       = "ListPrivateSiteSources"
    effect    = "Allow"
    actions   = ["s3:ListBucket"]
    resources = ["arn:aws:s3:::${var.chatgpt_artifact_bucket_name}"]
    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["users/*"]
    }
  }

  statement {
    sid       = "ReadPrivateSiteSources"
    effect    = "Allow"
    actions   = ["s3:GetObject"]
    resources = ["arn:aws:s3:::${var.chatgpt_artifact_bucket_name}/users/*"]
  }

  statement {
    sid       = "WriteImmutableSiteReleases"
    effect    = "Allow"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.chatgpt_static_sites[0].arn}/sites/*"]
  }
}

resource "aws_iam_role_policy" "chatgpt_static_site_publisher" {
  count = var.enable_chatgpt_static_sites ? 1 : 0

  name   = "${var.name}-chatgpt-static-site-publisher"
  role   = var.chatgpt_app_iam_role_name
  policy = data.aws_iam_policy_document.chatgpt_static_site_publisher[0].json
}
