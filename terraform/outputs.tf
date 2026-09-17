output "region" {
  description = "AWS region."
  value       = var.region
}

output "cluster_name" {
  description = "EKS cluster name."
  value       = module.eks.cluster_name
}

output "cluster_endpoint" {
  description = "EKS API endpoint."
  value       = module.eks.cluster_endpoint
}

output "gvisor_node_pool_name" {
  description = "Mixed Spot/On-Demand Karpenter NodePool configured with runsc."
  value       = var.enable_karpenter ? "gvisor-cpu" : null
}

output "gpu_node_pool_name" {
  description = "Mixed Spot/On-Demand Karpenter GPU NodePool configured with gVisor nvproxy."
  value       = var.enable_karpenter && var.enable_gpu_node_group ? "gvisor-gpu" : null
}

output "karpenter_interruption_queue_name" {
  description = "SQS queue used for native Spot interruption handling."
  value       = var.enable_karpenter ? module.karpenter[0].queue_name : null
}

output "gpu_runtime_class_name" {
  description = "Kubernetes RuntimeClass for gVisor-isolated NVIDIA GPU workloads."
  value       = try(kubernetes_runtime_class_v1.gvisor_nvproxy[0].metadata[0].name, null)
}

output "ubuntu_eks_ami_id" {
  description = "Canonical Ubuntu EKS AMI used by CPU and GPU node launch templates."
  value       = data.aws_ami.ubuntu_eks.id
}

output "gpu_operator_enabled" {
  description = "Whether NVIDIA GPU Operator is installed."
  value       = var.enable_gpu_node_group
}

output "karpenter_enabled" {
  description = "Whether Karpenter is installed as the exclusive node capacity manager."
  value       = var.enable_karpenter
}

output "runtime_class_name" {
  description = "Kubernetes RuntimeClass for gVisor workloads."
  value       = kubernetes_runtime_class_v1.gvisor.metadata[0].name
}

output "sandbox_service_account_name" {
  description = "Kubernetes service account used by AWS sandbox sessions."
  value       = kubernetes_service_account_v1.sandbox.metadata[0].name
}

output "sandbox_s3_bucket_name" {
  description = "S3 bucket used for sandbox object storage."
  value       = try(aws_s3_bucket.sandbox_objects[0].bucket, null)
}

output "sandbox_block_storage_class" {
  description = "StorageClass used for EBS-backed sandbox PVCs."
  value       = var.enable_ebs_csi ? kubernetes_storage_class_v1.gp3[0].metadata[0].name : null
}

output "chatgpt_static_site_bucket_name" {
  description = "Private S3 origin bucket containing explicitly published immutable site releases."
  value       = var.enable_chatgpt_static_sites ? aws_s3_bucket.chatgpt_static_sites[0].bucket : null
}

output "chatgpt_static_site_cloudfront_domain" {
  description = "CloudFront domain serving public ChatGPT static-site releases."
  value       = var.enable_chatgpt_static_sites ? aws_cloudfront_distribution.chatgpt_static_sites[0].domain_name : null
}

output "chatgpt_user_table_name" {
  description = "DynamoDB table storing opaque OAuth-to-tenant registrations."
  value       = var.enable_chatgpt_multi_tenancy ? aws_dynamodb_table.chatgpt_users[0].name : null
}

output "sandbox_automation_table_name" {
  description = "DynamoDB source of truth for tenant virtual schedules and controllers."
  value       = var.enable_sandbox_automation ? aws_dynamodb_table.sandbox_automations[0].name : null
}

output "aurora_tenant_database_endpoint" {
  description = "Private writer endpoint for tenant PostgreSQL databases."
  value       = var.enable_aurora_tenant_databases ? aws_rds_cluster.tenant_database[0].endpoint : null
}

output "aurora_tenant_database_admin_secret_arn" {
  description = "Secrets Manager ARN for the Aurora administrator used only by the trusted tenant provisioner."
  value       = var.enable_aurora_tenant_databases ? aws_rds_cluster.tenant_database[0].master_user_secret[0].secret_arn : null
  sensitive   = true
}

output "aurora_tenant_database_kms_key_arn" {
  description = "KMS key used for tenant PostgreSQL data and credentials."
  value       = var.enable_aurora_tenant_databases ? aws_kms_key.tenant_database[0].arn : null
}

output "aurora_tenant_database_secret_prefix" {
  description = "Secrets Manager name prefix for restricted tenant database credentials."
  value       = var.enable_aurora_tenant_databases ? local.tenant_database_secret_prefix : null
}

output "database_gateway_ecr_repository_url" {
  description = "Immutable ECR repository for the trusted PgBouncer gateway and mTLS sidecar image."
  value       = var.enable_aurora_tenant_databases ? aws_ecr_repository.database_gateway[0].repository_url : null
}

output "database_gateway_namespace" {
  description = "Trusted Fargate namespace used by the shared HA PostgreSQL gateway."
  value       = var.enable_aurora_tenant_databases ? local.database_gateway_namespace : null
}

output "vpc_cidr" {
  description = "VPC CIDR used by tenant NetworkPolicies for database-only private egress."
  value       = module.vpc.vpc_cidr_block
}

output "mcp_alb_hostname" {
  description = "ALB hostname used by both the MCP and ATL Sandbox website CNAME records."
  value       = try(kubernetes_ingress_v1.mcp[0].status[0].load_balancer[0].ingress[0].hostname, null)
}

output "mcp_waf_arn" {
  description = "Regional WAF web ACL protecting the MCP ALB."
  value       = try(aws_wafv2_web_acl.mcp[0].arn, null)
}

output "operations_sns_topic_arn" {
  description = "SNS topic used by actionable production alarms."
  value       = try(aws_sns_topic.operations[0].arn, null)
}
