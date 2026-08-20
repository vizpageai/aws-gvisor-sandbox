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
  default     = ["m7i.large", "m7a.large", "m6i.large", "m6a.large", "m5.large", "m5a.large"]

  validation {
    condition     = length(var.gvisor_node_instance_types) >= 3
    error_message = "Provide at least three CPU instance types so Karpenter has enough Spot capacity diversity."
  }
}

variable "gvisor_max_size" {
  description = "Maximum number of nodes in the CPU Karpenter NodePool."
  type        = number
  default     = 4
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
  default     = "20260803.0"

  validation {
    condition     = can(regex("^(latest|[0-9]{8}\\.[0-9]+)$", var.gvisor_release_version))
    error_message = "Use latest or a dated gVisor release such as 20260803.0."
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
    "g4dn.xlarge", "g4dn.2xlarge",
    "g5.xlarge", "g5.2xlarge",
    "g6.xlarge", "g6.2xlarge",
    "g7.2xlarge", "g7.4xlarge", "g7.8xlarge",
    "g7e.2xlarge", "g7e.4xlarge", "g7e.8xlarge",
    "g6f.large", "g6f.xlarge", "g6f.2xlarge", "g6f.4xlarge",
  ]
}

variable "gpu_max_size" {
  description = "Maximum number of nodes in the GPU Karpenter NodePool."
  type        = number
  default     = 1
}

variable "gpu_spot_node_instance_types" {
  description = "Additional GPU types used by Karpenter to diversify Spot capacity and provide On-Demand fallback."
  type        = list(string)
  default = [
    "g4dn.xlarge", "g4dn.2xlarge",
    "g5.xlarge", "g5.2xlarge",
    "g6.xlarge", "g6.2xlarge",
    "g7.2xlarge", "g7.4xlarge", "g7.8xlarge",
    "g7e.2xlarge", "g7e.4xlarge", "g7e.8xlarge",
    "g6f.large", "g6f.xlarge", "g6f.2xlarge", "g6f.4xlarge",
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
    condition     = !var.enable_chatgpt_static_sites || (var.chatgpt_artifact_bucket_name != null && var.chatgpt_artifact_bucket_name != "")
    error_message = "chatgpt_artifact_bucket_name is required when enable_chatgpt_static_sites is true."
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
