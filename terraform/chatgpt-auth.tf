# ATL sign-in: the Cognito custom domain and managed login branding.
#
# The user pool and app client predate this stack and stay unmanaged; they
# are referenced by ID. DNS for vizpageai.com is hosted on Cloudflare, so the
# two records this needs are published as outputs and added there by hand
# (DNS only, not proxied):
#   1. the ACM validation CNAME (atl_auth_certificate_validation_records)
#   2. auth -> the Cognito CloudFront target (atl_auth_dns_target)
# The app reads the domain from GVISOR_APP_COGNITO_DOMAIN in
# examples/chatgpt_app_k8s.yaml.

variable "manage_atl_sign_in" {
  description = "Manage the ATL sign-in custom domain, its certificate, and the managed login branding."
  type        = bool
  default     = false
}

variable "atl_auth_hostname" {
  description = "Custom domain that serves the Cognito sign-in pages."
  type        = string
  default     = "auth.vizpageai.com"
}

variable "atl_cognito_user_pool_id" {
  description = "Existing Cognito user pool behind ATL sign-in."
  type        = string
  default     = "us-east-1_hT4ArhIzL"
}

variable "atl_cognito_client_id" {
  description = "Existing Cognito app client used by ChatGPT, Claude, and the dashboard."
  type        = string
  default     = "61nhpole2i44khde5l7m6sslug"
}

variable "atl_sign_in_branding_python" {
  description = "Python interpreter (with boto3) that applies the sign-in branding script."
  type        = string
  default     = "python"
}

resource "aws_acm_certificate" "atl_auth" {
  count = var.manage_atl_sign_in ? 1 : 0

  domain_name       = var.atl_auth_hostname
  validation_method = "DNS"

  tags = {
    Name = "atl-auth-custom-domain"
  }

  lifecycle {
    create_before_destroy = true

    # Cognito custom domains are served through CloudFront, which only
    # accepts certificates from us-east-1.
    precondition {
      condition     = var.region == "us-east-1"
      error_message = "The Cognito custom domain certificate must be issued in us-east-1."
    }
  }
}

resource "aws_cognito_user_pool_domain" "atl_auth" {
  count = var.manage_atl_sign_in ? 1 : 0

  domain                = var.atl_auth_hostname
  user_pool_id          = var.atl_cognito_user_pool_id
  certificate_arn       = aws_acm_certificate.atl_auth[0].arn
  managed_login_version = 2
}

# AWS provider 5.x has no managed login branding resource, so the repository
# script applies it. It re-runs when the script, the logo, or the target
# pool/client changes.
resource "terraform_data" "atl_sign_in_branding" {
  count = var.manage_atl_sign_in ? 1 : 0

  triggers_replace = {
    script    = filesha256("${path.module}/../scripts/apply_login_branding.py")
    logo      = filesha256("${path.module}/../src/gvisor_chatgpt_app/static/atl-sandbox-logo.svg")
    user_pool = var.atl_cognito_user_pool_id
    client    = var.atl_cognito_client_id
    domain    = aws_cognito_user_pool_domain.atl_auth[0].domain
  }

  provisioner "local-exec" {
    command = "${var.atl_sign_in_branding_python} ${path.module}/../scripts/apply_login_branding.py"
    environment = {
      ATL_COGNITO_USER_POOL_ID = var.atl_cognito_user_pool_id
      ATL_COGNITO_CLIENT_ID    = var.atl_cognito_client_id
      AWS_REGION               = var.region
    }
  }
}

output "atl_auth_certificate_validation_records" {
  description = "Cloudflare (DNS only) records that validate the sign-in certificate."
  value = var.manage_atl_sign_in ? [
    for option in aws_acm_certificate.atl_auth[0].domain_validation_options : {
      type  = option.resource_record_type
      name  = option.resource_record_name
      value = option.resource_record_value
    }
  ] : []
}

output "atl_auth_dns_target" {
  description = "Cloudflare (DNS only) CNAME target for the sign-in hostname."
  value       = var.manage_atl_sign_in ? aws_cognito_user_pool_domain.atl_auth[0].cloudfront_distribution : null
}
