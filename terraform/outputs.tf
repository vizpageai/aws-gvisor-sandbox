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

output "gvisor_node_group_name" {
  description = "Managed node group configured with runsc."
  value       = aws_eks_node_group.gvisor.node_group_name
}

output "gpu_node_group_name" {
  description = "On-Demand managed GPU node group used as the gVisor nvproxy fallback."
  value       = try(aws_eks_node_group.gpu[0].node_group_name, null)
}

output "gpu_spot_node_group_name" {
  description = "Preferred Spot managed GPU node group configured for gVisor nvproxy workloads."
  value       = try(aws_eks_node_group.gpu_spot[0].node_group_name, null)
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

output "cluster_autoscaler_enabled" {
  description = "Whether the in-cluster AWS Cluster Autoscaler is installed."
  value       = var.enable_cluster_autoscaler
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
