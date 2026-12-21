variable "name" {
  description = "Base name for AWS and Kubernetes resources."
  type        = string
  default     = "gvisor-eks"
}

variable "region" {
  description = "AWS region."
  type        = string
  default     = "us-east-1"
}

variable "cluster_version" {
  description = "EKS Kubernetes control-plane and Ubuntu worker AMI version."
  type        = string
  default     = "1.36"
}

variable "ubuntu_release" {
  description = "Canonical Ubuntu LTS release used by CPU and GPU EKS worker nodes."
  type        = string
  default     = "24.04"

  validation {
    condition     = contains(["24.04"], var.ubuntu_release)
    error_message = "This platform currently validates Ubuntu 24.04 LTS worker images."
  }
}

variable "vpc_cidr" {
  description = "CIDR block for the VPC."
  type        = string
  default     = "10.42.0.0/16"
}

variable "cluster_endpoint_public_access_cidrs" {
  description = "IPv4 CIDRs allowed to reach the public EKS API endpoint. Use the deploy helper to supply the caller's current /32."
  type        = list(string)

  validation {
    condition = (
      length(var.cluster_endpoint_public_access_cidrs) > 0 &&
      !contains(var.cluster_endpoint_public_access_cidrs, "0.0.0.0/0")
    )
    error_message = "Provide at least one restricted CIDR; 0.0.0.0/0 is intentionally rejected."
  }
}

variable "high_availability_nat_gateway" {
  description = "Create one NAT gateway per Availability Zone. Disable only for lower-cost development deployments."
  type        = bool
  default     = true
}

variable "gvisor_node_instance_types" {
  description = "Diversified CPU instance types allowed by the mixed Spot/On-Demand gVisor Karpenter NodePool."
  type        = list(string)
  default     = ["c5.large", "c5a.large", "c6i.large", "c6a.large", "c7i.large", "c7a.large", "m5.large", "m5a.large", "m6i.large", "m6a.large", "m7i.large", "m7a.large", "r5.large", "r5a.large", "r6i.large", "r6a.large", "r7i.large", "r7a.large", "c6i.xlarge", "c6a.xlarge", "c7i.xlarge", "c7a.xlarge", "m6i.xlarge", "m6a.xlarge", "m7i.xlarge", "m7a.xlarge", "r6i.xlarge", "r6a.xlarge", "r7i.xlarge", "r7a.xlarge", "c6i.2xlarge", "c6a.2xlarge", "c7i.2xlarge", "c7a.2xlarge", "m6i.2xlarge", "m6a.2xlarge", "m7i.2xlarge", "m7a.2xlarge", "r6i.2xlarge", "r6a.2xlarge", "r7i.2xlarge", "r7a.2xlarge", "c6i.4xlarge", "c6a.4xlarge", "c7i.4xlarge", "c7a.4xlarge", "c6i.8xlarge", "c6a.8xlarge", "c7i.8xlarge", "c7a.8xlarge", "m6i.8xlarge", "m6a.8xlarge", "m7i.8xlarge", "m7a.8xlarge", "c6i.12xlarge", "c6a.12xlarge", "c7i.12xlarge", "c7a.12xlarge", "m6i.12xlarge", "m6a.12xlarge", "m7i.12xlarge", "m7a.12xlarge", "c6i.24xlarge", "c6a.24xlarge", "c7i.24xlarge", "c7a.24xlarge", "m6i.24xlarge", "m6a.24xlarge", "m7i.24xlarge", "m7a.24xlarge"]

  validation {
    condition     = length(var.gvisor_node_instance_types) >= 3
    error_message = "Provide at least three CPU instance types so Karpenter has enough Spot capacity diversity."
  }
}

variable "gvisor_max_size" {
  description = "Maximum number of nodes in the CPU Karpenter NodePool."
  type        = number
  default     = 8
}

variable "gvisor_warm_pool_replicas" {
  description = "Low-priority image-cache pods that deliberately retain ready CPU sandbox capacity."
  type        = number
  default     = 0

  validation {
    condition     = var.gvisor_warm_pool_replicas >= 0 && var.gvisor_warm_pool_replicas <= var.gvisor_max_size
    error_message = "gvisor_warm_pool_replicas must be between zero and gvisor_max_size."
  }
}

variable "gvisor_warm_pool_zone" {
  description = "Optional AZ for the warm CPU pool. Pin this to the default EBS workspace AZ for consistently fast attachment."
  type        = string
  default     = null
  nullable    = true

  validation {
    condition     = var.gvisor_warm_pool_zone == null || can(regex("^[a-z]{2}-[a-z]+-[0-9][a-z]$", var.gvisor_warm_pool_zone))
    error_message = "gvisor_warm_pool_zone must be null or an Availability Zone such as us-east-1b."
  }
}

variable "gvisor_warm_pool_reserve_cpu" {
  description = "Low-priority CPU headroom kept ready for latency-sensitive gVisor sandboxes."
  type        = string
  default     = "1500m"

  validation {
    condition     = can(regex("^[1-9][0-9]*(m)?$", var.gvisor_warm_pool_reserve_cpu))
    error_message = "Use a positive Kubernetes CPU quantity such as 1500m."
  }
}

variable "gvisor_warm_pool_reserve_memory" {
  description = "Low-priority memory headroom kept ready for latency-sensitive gVisor sandboxes."
  type        = string
  default     = "6Gi"

  validation {
    condition     = can(regex("^[1-9][0-9]*Gi$", var.gvisor_warm_pool_reserve_memory))
    error_message = "Use a positive whole-Gi Kubernetes memory quantity such as 6Gi."
  }
}

variable "gvisor_warm_pool_images" {
  description = "Immutable CPU sandbox images kept resident by each warm-pool pod."
  type        = list(string)
  default = [
    "docker.io/library/python@sha256:dd29372629eeba2dd003fd9e9d35a5b8236c44727875a0364254b5127af88e65",
    "docker.io/library/node@sha256:3638d9a6fe4030bd716be989438248074489337ba3275657f93595428be4fc03",
    "docker.io/library/gcc@sha256:3ae15afe768b06d0c0fe088d822ba5f8045c26630bdacc8d8e7713cf5d8e7289",
    "docker.io/library/rust@sha256:f75071363e7f4771769d4cf81b1b7b290e607f4d4459e8731f6abdcee9982dc8",
  ]

  validation {
    condition = (
      length(var.gvisor_warm_pool_images) > 0 &&
      alltrue([for image in var.gvisor_warm_pool_images : can(regex("@sha256:[0-9a-f]{64}$", image))])
    )
    error_message = "gvisor_warm_pool_images must contain one or more digest-pinned images."
  }
}

variable "gvisor_warm_pool_instance_types" {
  description = "Current-generation CPU shapes reserved for latency-sensitive warm sandbox capacity."
  type        = list(string)
  default     = ["m7i.large", "m7a.large", "m6i.large"]

  validation {
    condition     = length(var.gvisor_warm_pool_instance_types) >= 3
    error_message = "Provide at least three warm-pool instance types to preserve Karpenter Spot diversity."
  }
}

variable "gvisor_release_channel" {
  description = "gVisor release channel path segment used by the public release bucket."
  type        = string
  default     = "release"

  validation {
    condition     = contains(["release", "nightly", "master"], var.gvisor_release_channel)
    error_message = "Use one of: release, nightly, master."
  }
}

variable "gvisor_release_version" {
  description = "Pinned gVisor release directory. Set to latest only for development environments."
  type        = string
  default     = "20260817.0"

  validation {
    condition     = can(regex("^(latest|[0-9]{8}\\.[0-9]+)$", var.gvisor_release_version))
    error_message = "Use latest or a dated gVisor release such as 20260817.0."
  }
}

variable "containerd_version" {
  description = "Pinned upstream containerd patch release installed on sandbox workers."
  type        = string
  default     = "2.2.5"

  validation {
    condition     = can(regex("^[0-9]+\\.[0-9]+\\.[0-9]+$", var.containerd_version))
    error_message = "containerd_version must be a semantic version such as 2.2.5."
  }
}

variable "containerd_amd64_sha256" {
  description = "Official SHA-256 for the pinned containerd linux-amd64 archive."
  type        = string
  default     = "d4031557773a8e969d604b4ee809c64ed3c6cd024d38d521d93984fa17d37b89"

  validation {
    condition     = can(regex("^[0-9a-f]{64}$", var.containerd_amd64_sha256))
    error_message = "containerd_amd64_sha256 must contain exactly 64 lowercase hexadecimal characters."
  }
}

variable "enable_checkpoint_restore" {
  description = "Enable experimental Kubernetes restore support using a checksum-pinned custom gVisor shim and trusted controller."
  type        = bool
  default     = false
}

variable "checkpoint_restore_shim_s3_bucket" {
  description = "Private S3 bucket containing checksum-pinned platform gVisor artifacts."
  type        = string
  default     = null

  validation {
    condition     = !(var.enable_checkpoint_restore || var.enable_g6f_instant_gpu) || (var.checkpoint_restore_shim_s3_bucket != null && var.checkpoint_restore_shim_s3_bucket != "")
    error_message = "checkpoint_restore_shim_s3_bucket is required when checkpoint restore or G6f instant GPU support is enabled."
  }
}

variable "checkpoint_restore_shim_s3_key" {
  description = "Exact private S3 object key for the restore-capable shim."
  type        = string
  default     = null

  validation {
    condition     = !var.enable_checkpoint_restore || (var.checkpoint_restore_shim_s3_key != null && startswith(var.checkpoint_restore_shim_s3_key, "platform/gvisor/"))
    error_message = "checkpoint_restore_shim_s3_key must use the platform/gvisor/ prefix when checkpoint restore is enabled."
  }
}

variable "checkpoint_restore_shim_sha256" {
  description = "SHA-256 of the custom restore-capable shim."
  type        = string
  default     = null

  validation {
    condition     = !var.enable_checkpoint_restore || (var.checkpoint_restore_shim_sha256 != null && can(regex("^[0-9a-f]{64}$", var.checkpoint_restore_shim_sha256)))
    error_message = "checkpoint_restore_shim_sha256 must be a lowercase SHA-256 when checkpoint restore is enabled."
  }
}

variable "checkpoint_restore_runsc_s3_key" {
  description = "Exact private S3 object key for the restore-compatible runsc binary."
  type        = string
  default     = null

  validation {
    condition     = !var.enable_checkpoint_restore || (var.checkpoint_restore_runsc_s3_key != null && startswith(var.checkpoint_restore_runsc_s3_key, "platform/gvisor/"))
    error_message = "checkpoint_restore_runsc_s3_key must use the platform/gvisor/ prefix when checkpoint restore is enabled."
  }
}

variable "checkpoint_restore_runsc_sha256" {
  description = "SHA-256 of the custom restore-compatible runsc binary."
  type        = string
  default     = null

  validation {
    condition     = !var.enable_checkpoint_restore || (var.checkpoint_restore_runsc_sha256 != null && can(regex("^[0-9a-f]{64}$", var.checkpoint_restore_runsc_sha256)))
    error_message = "checkpoint_restore_runsc_sha256 must be a lowercase SHA-256 when checkpoint restore is enabled."
  }
}

variable "checkpoint_restore_bundle_s3_key" {
  description = "Exact private S3 object key for the complete restore-compatible gVisor release bundle."
  type        = string
  default     = null

  validation {
    condition     = !var.enable_checkpoint_restore || (var.checkpoint_restore_bundle_s3_key != null && startswith(var.checkpoint_restore_bundle_s3_key, "platform/gvisor/"))
    error_message = "checkpoint_restore_bundle_s3_key must use the platform/gvisor/ prefix when checkpoint restore is enabled."
  }
}

variable "checkpoint_restore_bundle_sha256" {
  description = "SHA-256 of the complete restore-compatible gVisor release bundle."
  type        = string
  default     = null

  validation {
    condition     = !var.enable_checkpoint_restore || (var.checkpoint_restore_bundle_sha256 != null && can(regex("^[0-9a-f]{64}$", var.checkpoint_restore_bundle_sha256)))
    error_message = "checkpoint_restore_bundle_sha256 must be a lowercase SHA-256 when checkpoint restore is enabled."
  }
}

variable "checkpoint_criu_bundle_s3_key" {
  description = "Exact private S3 object key for the offline CRIU package bundle used by checkpoint workers."
  type        = string
  default     = null

  validation {
    condition     = !var.enable_checkpoint_restore || (var.checkpoint_criu_bundle_s3_key != null && startswith(var.checkpoint_criu_bundle_s3_key, "platform/gvisor/"))
    error_message = "checkpoint_criu_bundle_s3_key must use the platform/gvisor/ prefix when checkpoint restore is enabled."
  }
}

variable "checkpoint_criu_bundle_sha256" {
  description = "SHA-256 of the offline CRIU dependency bundle used by checkpoint-enabled workers."
  type        = string
  default     = null

  validation {
    condition     = !var.enable_checkpoint_restore || (var.checkpoint_criu_bundle_sha256 != null && can(regex("^[0-9a-f]{64}$", var.checkpoint_criu_bundle_sha256)))
    error_message = "checkpoint_criu_bundle_sha256 must be a lowercase SHA-256 when checkpoint restore is enabled."
  }
}

variable "enable_smoke_test" {
  description = "Create a short-lived pod that runs with runtimeClassName gvisor. Enable only for deployment validation."
  type        = bool
  default     = false
}

variable "enable_gpu_node_group" {
  description = "Create a mixed-capacity GPU Karpenter NodePool with gVisor nvproxy support."
  type        = bool
  default     = true
}

variable "gpu_node_instance_types" {
  description = "EC2 instance types for the GPU node group. The defaults provide nvproxy-supported T4, A10G, L4, and Blackwell capacity options."
  type        = list(string)
  default = [
    "g4dn.2xlarge", "g4dn.4xlarge", "g4dn.8xlarge",
    "g5.2xlarge", "g5.4xlarge", "g5.8xlarge",
    "g6.2xlarge", "g6.4xlarge", "g6.8xlarge",
    "g7.4xlarge", "g7.8xlarge",
    "g7e.2xlarge", "g7e.4xlarge", "g7e.8xlarge",
  ]
}

variable "gpu_max_size" {
  description = "Maximum nodes per GPU Karpenter NodePool. Keep one slot above steady state for Spot replacement surge."
  type        = number
  default     = 3
}

variable "enable_g6f_instant_gpu" {
  description = "Create the pre-baked G6f fractional L4 instant pool after gVisor nvproxy CUDA validation on the pinned AWS GRID driver."
  type        = bool
  default     = false
}

variable "g6f_instant_gpu_instance_types" {
  description = "Private EC2 choices providing the public 3 GiB fractional L4 capability."
  type        = list(string)
  default     = ["g6f.large", "g6f.xlarge"]

  validation {
    condition = (
      length(var.g6f_instant_gpu_instance_types) > 0 &&
      alltrue([for instance_type in var.g6f_instant_gpu_instance_types : contains(["g6f.large", "g6f.xlarge"], instance_type)])
    )
    error_message = "g6f_instant_gpu_instance_types may contain only g6f.large and g6f.xlarge, which expose the 3 GiB profile."
  }
}

variable "g6f_instant_gpu_max_nodes" {
  description = "Maximum concurrent G6f instant GPU nodes, including a replacement warm slot."
  type        = number
  default     = 3

  validation {
    condition     = var.g6f_instant_gpu_max_nodes >= 1 && var.g6f_instant_gpu_max_nodes <= 20
    error_message = "g6f_instant_gpu_max_nodes must be between 1 and 20."
  }
}

variable "g6f_prebaked_ami_id" {
  description = "Immutable, pre-baked G6f node AMI containing the pinned GRID driver, gVisor nvproxy bundle, containerd, and warm sandbox images. Required when instant G6f is enabled so nodes never install drivers during boot."
  type        = string
  default     = null

  validation {
    condition = (
      !var.enable_g6f_instant_gpu ||
      (var.g6f_prebaked_ami_id != null && can(regex("^ami-[0-9a-f]{8,17}$", var.g6f_prebaked_ami_id)))
    )
    error_message = "g6f_prebaked_ami_id must be a valid AMI ID when G6f instant GPU support is enabled. Build it with scripts/build-g6f-ami.ps1 before applying Terraform."
  }
}

variable "g6f_nvproxy_bundle_s3_key" {
  description = "Exact private S3 object key for the complete reviewed G6f vGPU-capable gVisor release archive."
  type        = string
  default     = null

  validation {
    condition     = !var.enable_g6f_instant_gpu || (var.g6f_nvproxy_bundle_s3_key != null && startswith(var.g6f_nvproxy_bundle_s3_key, "platform/gvisor/"))
    error_message = "g6f_nvproxy_bundle_s3_key must use the platform/gvisor/ prefix when G6f instant GPU support is enabled."
  }
}

variable "g6f_nvproxy_bundle_sha256" {
  description = "SHA-256 of the complete reviewed G6f vGPU-capable gVisor release archive."
  type        = string
  default     = null

  validation {
    condition     = !var.enable_g6f_instant_gpu || (var.g6f_nvproxy_bundle_sha256 != null && can(regex("^[0-9a-f]{64}$", var.g6f_nvproxy_bundle_sha256)))
    error_message = "g6f_nvproxy_bundle_sha256 must be a lowercase SHA-256 when G6f instant GPU support is enabled."
  }
}

variable "gpu_spot_node_instance_types" {
  description = "Additional GPU types used by Karpenter to diversify Spot capacity and provide On-Demand fallback."
  type        = list(string)
  default = [
    "g4dn.2xlarge", "g4dn.4xlarge", "g4dn.8xlarge",
    "g5.2xlarge", "g5.4xlarge", "g5.8xlarge",
    "g6.2xlarge", "g6.4xlarge", "g6.8xlarge",
    "g7.4xlarge", "g7.8xlarge",
    "g7e.2xlarge", "g7e.4xlarge", "g7e.8xlarge",
  ]

  validation {
    condition     = length(var.gpu_spot_node_instance_types) > 1
    error_message = "gpu_spot_node_instance_types must contain at least two equivalent GPU instance types for Spot capacity diversification."
  }
}

variable "gpu_accelerator_label" {
  description = "Accelerator label applied to GPU nodes."
  type        = string
  default     = "nvidia-gpu"
}

variable "gpu_operator_chart_version" {
  description = "NVIDIA GPU Operator chart version used to install the driver, container toolkit, and device plugin on Ubuntu GPU nodes."
  type        = string
  default     = "v26.3.3"
}

variable "gpu_ubuntu_eks_ami_build" {
  description = "Exact Canonical Ubuntu EKS AMI build date validated with the pinned NVIDIA driver and gVisor nvproxy runtime."
  type        = string
  default     = "20260714"

  validation {
    condition     = can(regex("^[0-9]{8}$", var.gpu_ubuntu_eks_ami_build))
    error_message = "gpu_ubuntu_eks_ami_build must be an immutable YYYYMMDD Canonical image build."
  }
}

variable "gpu_driver_version" {
  description = "NVIDIA driver version pinned to an ABI supported by the selected gVisor nvproxy release."
  type        = string
  default     = "590.48.01"

  validation {
    condition     = can(regex("^[0-9]+\\.[0-9]+\\.[0-9]+$", var.gpu_driver_version))
    error_message = "gpu_driver_version must be an exact NVIDIA driver version such as 590.48.01."
  }
}

variable "enable_karpenter" {
  description = "Install Karpenter on Fargate and use it as the exclusive EC2 node capacity manager."
  type        = bool
  default     = true
}

variable "karpenter_version" {
  description = "Pinned stable Karpenter controller and CRD chart version."
  type        = string
  default     = "1.13.1"

  validation {
    condition     = can(regex("^[1-9][0-9]*\\.[0-9]+\\.[0-9]+$", var.karpenter_version))
    error_message = "karpenter_version must be a stable semantic version such as 1.13.1."
  }
}

variable "sandbox_namespace" {
  description = "Kubernetes namespace for reusable sandbox pods and storage."
  type        = string
  default     = "default"
}

variable "sandbox_service_account_name" {
  description = "Service account used by reusable AWS sandbox pods."
  type        = string
  default     = "gvisor-sandbox"
}

variable "enable_sandbox_s3" {
  description = "Create an S3 bucket and IAM permissions for sandbox object storage."
  type        = bool
  default     = true
}

variable "sandbox_s3_bucket_name" {
  description = "Optional explicit S3 bucket name for sandbox object storage. Defaults to a region/account-scoped name."
  type        = string
  default     = null
}

variable "enable_chatgpt_static_sites" {
  description = "Create a private S3 origin and CloudFront distribution for explicitly published ChatGPT static sites."
  type        = bool
  default     = false
}

variable "chatgpt_artifact_bucket_name" {
  description = "Existing private ChatGPT artifact bucket read by the MCP publisher. Required when static sites are enabled."
  type        = string
  default     = null

  validation {
    condition     = !(var.enable_chatgpt_static_sites || var.enable_checkpoint_restore) || (var.chatgpt_artifact_bucket_name != null && var.chatgpt_artifact_bucket_name != "")
    error_message = "chatgpt_artifact_bucket_name is required when static sites or checkpoint restore is enabled."
  }
}

variable "chatgpt_static_site_bucket_name" {
  description = "Optional dedicated private S3 origin bucket for public static-site releases."
  type        = string
  default     = null
}

variable "chatgpt_app_iam_role_name" {
  description = "Existing IAM role assumed by the ChatGPT MCP application."
  type        = string
  default     = "gvisor-chatgpt-app"
}

variable "enable_production_alb" {
  description = "Expose the credential-free MCP edge through an AWS ALB with modern TLS, WAF, and access logging."
  type        = bool
  default     = false
}

variable "chatgpt_mcp_hostname" {
  description = "Public DNS hostname routed to the production MCP ALB."
  type        = string
  default     = "sandbox.vizpageai.com"
}

variable "atl_sandbox_hostname" {
  description = "Canonical public hostname for the ATL Sandbox website and dashboard."
  type        = string
  default     = "atl.vizpageai.com"
}

variable "atl_sandbox_certificate_arn" {
  description = "ACM certificate ARN for the canonical ATL Sandbox website hostname."
  type        = string
  default     = null

  validation {
    condition = !var.enable_production_alb || (
      var.atl_sandbox_certificate_arn != null && startswith(var.atl_sandbox_certificate_arn, "arn:aws:acm:")
    )
    error_message = "atl_sandbox_certificate_arn must be set to an ACM certificate ARN when enable_production_alb is true."
  }
}

variable "chatgpt_mcp_certificate_arn" {
  description = "ACM certificate ARN used by the production MCP ALB HTTPS listener."
  type        = string
  default     = null

  validation {
    condition     = !var.enable_production_alb || (var.chatgpt_mcp_certificate_arn != null && startswith(var.chatgpt_mcp_certificate_arn, "arn:aws:acm:"))
    error_message = "chatgpt_mcp_certificate_arn must be set to an ACM certificate ARN when enable_production_alb is true."
  }
}

variable "enable_public_sandbox_apps" {
  description = "Allow the trusted MCP controller to join sandbox app routes to the shared production ALB."
  type        = bool
  default     = false
}

variable "public_sandbox_app_certificate_arn" {
  description = "Optional ACM wildcard certificate ARN for *.apps.vizpageai.com."
  type        = string
  default     = null

  validation {
    condition = !var.enable_public_sandbox_apps || (
      var.enable_production_alb &&
      var.public_sandbox_app_certificate_arn != null &&
      startswith(var.public_sandbox_app_certificate_arn, "arn:aws:acm:")
    )
    error_message = "public_sandbox_app_certificate_arn and enable_production_alb are required when public sandbox apps are enabled."
  }
}

variable "alb_waf_requests_per_five_minutes" {
  description = "Perimeter request ceiling per source IP over five minutes; tenant limits are enforced separately in DynamoDB."
  type        = number
  default     = 20000
}

variable "alb_access_log_retention_days" {
  description = "Retention for ALB access logs and WAF logs."
  type        = number
  default     = 90
}

variable "enable_production_operations" {
  description = "Enable bounded-retention Fargate logs, management-event auditing, and tagged durable-EBS backups."
  type        = bool
  default     = false
}

variable "fargate_log_retention_days" {
  description = "CloudWatch retention for trusted Fargate control-plane container logs."
  type        = number
  default     = 14
}

variable "durable_ebs_backup_retention_days" {
  description = "Retention for daily AWS Backup recovery points of platform-managed durable EBS workspaces."
  type        = number
  default     = 7

  validation {
    condition     = var.durable_ebs_backup_retention_days >= 1
    error_message = "durable_ebs_backup_retention_days must be at least one day."
  }
}


variable "enable_chatgpt_multi_tenancy" {
  description = "Create the durable ChatGPT user registry and least-privilege registry access for the MCP role."
  type        = bool
  default     = false
}

variable "chatgpt_user_table_name" {
  description = "DynamoDB table mapping OAuth identities to opaque tenant records."
  type        = string
  default     = "gvisor-chatgpt-users"
}

variable "enable_sandbox_automation" {
  description = "Create the tenant-scoped virtual scheduler/controller control plane."
  type        = bool
  default     = false

  validation {
    condition     = !var.enable_sandbox_automation || var.enable_chatgpt_multi_tenancy
    error_message = "enable_sandbox_automation requires enable_chatgpt_multi_tenancy."
  }
}

variable "sandbox_automation_table_name" {
  description = "DynamoDB table containing virtual automations and run history."
  type        = string
  default     = "gvisor-sandbox-automations"
}

variable "enable_aurora_tenant_databases" {
  description = "Create an encrypted Aurora PostgreSQL Serverless v2 cell and provision one logical database per ChatGPT tenant."
  type        = bool
  default     = false

  validation {
    condition     = !var.enable_aurora_tenant_databases || var.enable_chatgpt_multi_tenancy
    error_message = "enable_aurora_tenant_databases requires enable_chatgpt_multi_tenancy."
  }
}

variable "aurora_postgresql_engine_version" {
  description = "Pinned Aurora PostgreSQL 16 engine version. Update this deliberately with the parameter-group family; never rely on the changing AWS default."
  type        = string
  default     = "16.14"
  nullable    = false

  validation {
    condition     = startswith(var.aurora_postgresql_engine_version, "16.")
    error_message = "aurora_postgresql_engine_version must be a PostgreSQL 16 release."
  }
}

variable "aurora_serverless_min_acu" {
  description = "Minimum ACUs for each Aurora Serverless v2 writer or reader. Keep nonzero when using persistent pooled connections."
  type        = number
  default     = 0.5

  validation {
    condition     = var.aurora_serverless_min_acu >= 0 && var.aurora_serverless_min_acu <= 256
    error_message = "aurora_serverless_min_acu must be between 0 and 256."
  }
}

variable "aurora_serverless_max_acu" {
  description = "Maximum ACUs for each Aurora Serverless v2 writer or reader."
  type        = number
  default     = 8

  validation {
    condition     = var.aurora_serverless_max_acu >= 1 && var.aurora_serverless_max_acu <= 256 && var.aurora_serverless_max_acu >= var.aurora_serverless_min_acu
    error_message = "aurora_serverless_max_acu must be 1-256 and not less than the minimum."
  }
}

variable "aurora_serverless_auto_pause_seconds" {
  description = "Idle seconds before a zero-minimum Aurora Serverless v2 instance pauses. Used only when aurora_serverless_min_acu is zero."
  type        = number
  default     = 300

  validation {
    condition     = var.aurora_serverless_auto_pause_seconds >= 300 && var.aurora_serverless_auto_pause_seconds <= 86400
    error_message = "aurora_serverless_auto_pause_seconds must be between 300 and 86400."
  }
}

variable "aurora_serverless_reader_count" {
  description = "Cross-AZ Aurora Serverless v2 readers used as failover targets. Set to zero for a cost-optimized service that accepts instance-recreation time during writer failure."
  type        = number
  default     = 1

  validation {
    condition     = var.aurora_serverless_reader_count >= 0 && var.aurora_serverless_reader_count <= 2
    error_message = "aurora_serverless_reader_count must be between 0 and 2."
  }
}

variable "aurora_backup_retention_days" {
  description = "Aurora point-in-time recovery retention period."
  type        = number
  default     = 14

  validation {
    condition     = var.aurora_backup_retention_days >= 7 && var.aurora_backup_retention_days <= 35
    error_message = "aurora_backup_retention_days must be between 7 and 35."
  }
}

variable "aurora_deletion_protection" {
  description = "Protect the tenant Aurora cluster from accidental deletion."
  type        = bool
  default     = true
}

variable "aurora_performance_insights_enabled" {
  description = "Enable Performance Insights. AWS recommends a higher minimum ACU when this is enabled."
  type        = bool
  default     = false
}

variable "enable_ebs_csi" {
  description = "Install the AWS EBS CSI driver add-on and create a gp3 StorageClass for sandbox block storage."
  type        = bool
  default     = true
}

variable "sandbox_block_storage_class" {
  description = "StorageClass name used for AWS sandbox EBS-backed PVCs."
  type        = string
  default     = "gvisor-gp3-encrypted"
}

variable "tags" {
  description = "Additional tags applied to AWS resources."
  type        = map(string)
  default     = {}
}

variable "patched_containerd_s3_uri" {
  description = "Optional s3:// URI of a containerd build carrying the runsc rootfs-diff skip. Empty keeps the upstream release."
  type        = string
  default     = ""

  validation {
    condition     = var.patched_containerd_s3_uri == "" || can(regex("^s3://", var.patched_containerd_s3_uri))
    error_message = "patched_containerd_s3_uri must be empty or an s3:// URI."
  }
}

variable "patched_containerd_sha256" {
  description = "SHA-256 of patched_containerd_s3_uri. Required when that URI is set; a mismatch keeps the upstream release."
  type        = string
  default     = ""

  validation {
    condition     = var.patched_containerd_sha256 == "" || can(regex("^[0-9a-f]{64}$", var.patched_containerd_sha256))
    error_message = "patched_containerd_sha256 must be empty or a 64-character hex digest."
  }
}

variable "gpu_node_ami_id" {
  description = "Optional AMI for full-GPU nodes, built by scripts/build-gpu-node-ami.ps1 with the sandbox image already resident. Empty tracks the latest Ubuntu EKS AMI."
  type        = string
  default     = ""

  validation {
    condition     = var.gpu_node_ami_id == "" || can(regex("^ami-[0-9a-f]+$", var.gpu_node_ami_id))
    error_message = "gpu_node_ami_id must be empty or an ami-... identifier."
  }
}

variable "gpu_root_volume_gib" {
  description = "Root volume size for full-GPU nodes. A baked AMI needs room for the sandbox image on top of the OS."
  type        = number
  default     = 80

  validation {
    condition     = var.gpu_root_volume_gib >= 40 && var.gpu_root_volume_gib <= 400
    error_message = "gpu_root_volume_gib must be between 40 and 400."
  }
}

variable "gpu_root_volume_throughput" {
  description = "gp3 MiB/s for full-GPU root volumes. A baked AMI faults blocks in from its snapshot, so the gp3 default of 125 would replace the pull it removes."
  type        = number
  default     = 125

  validation {
    condition     = var.gpu_root_volume_throughput >= 125 && var.gpu_root_volume_throughput <= 1000
    error_message = "gp3 throughput must be between 125 and 1000 MiB/s."
  }
}

variable "gpu_root_volume_iops" {
  description = "gp3 IOPS for full-GPU root volumes."
  type        = number
  default     = 3000

  validation {
    condition     = var.gpu_root_volume_iops >= 3000 && var.gpu_root_volume_iops <= 16000
    error_message = "gp3 IOPS must be between 3000 and 16000."
  }
}

variable "cpu_node_ami_id" {
  description = "Optional pinned AMI for CPU gVisor nodes. Empty tracks the latest Ubuntu EKS AMI, which moves every CPU node to a new OS image on the next apply."
  type        = string
  default     = ""

  validation {
    condition     = var.cpu_node_ami_id == "" || can(regex("^ami-[0-9a-f]+$", var.cpu_node_ami_id))
    error_message = "cpu_node_ami_id must be empty or an ami-... identifier."
  }
}

variable "gvisor_warm_pool_sleep_image" {
  description = "Digest-pinned image with a statically linked /bin/busybox. Warm-cache containers run its sleep so cached images need no shell of their own."
  type        = string
  default     = "docker.io/library/busybox@sha256:3c6ae8008e2c2eedd141725c30b20d9c36b026eb796688f88205845ef17aa213"

  validation {
    condition     = can(regex("@sha256:[0-9a-f]{64}$", var.gvisor_warm_pool_sleep_image))
    error_message = "gvisor_warm_pool_sleep_image must be pinned by digest."
  }
}

variable "sandbox_image_repository_prefix" {
  description = "ECR repository name prefix of first-party sandbox images the app may resolve by tag."
  type        = string
  default     = "gvisor-sandbox-"

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9._/-]*$", var.sandbox_image_repository_prefix))
    error_message = "sandbox_image_repository_prefix must be a non-empty ECR repository name prefix."
  }
}
