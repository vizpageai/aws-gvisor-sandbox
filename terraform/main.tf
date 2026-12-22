locals {
  tags = merge(
    {
      Project = var.name
    },
    var.tags
  )
}

data "aws_availability_zones" "available" {
  state = "available"
}

data "aws_ssm_parameter" "ubuntu_eks_ami" {
  name = "/aws/service/canonical/ubuntu/eks/${var.ubuntu_release}/${var.cluster_version}/stable/current/amd64/hvm/ebs-gp3/ami-id"
}

data "aws_ami" "ubuntu_eks" {
  most_recent = true
  owners      = ["099720109477"] # Canonical in the standard AWS partition.

  filter {
    name   = "image-id"
    values = [data.aws_ssm_parameter.ubuntu_eks_ami.value]
  }
}

# GPU Operator compiles the pinned nvproxy-qualified driver against the node
# kernel. Pin GPU nodes to a tested Canonical EKS image build so a new `stable`
# AMI cannot silently introduce an incompatible kernel and strand GPU pods.
data "aws_ami" "ubuntu_eks_gpu" {
  most_recent = true
  owners      = ["099720109477"] # Canonical in the standard AWS partition.

  filter {
    name = "name"
    values = [
      "ubuntu-eks/k8s_${var.cluster_version}/images/hvm-ssd-gp3/ubuntu-noble-${var.ubuntu_release}-amd64-server-${var.gpu_ubuntu_eks_ami_build}",
    ]
  }

  filter {
    name   = "state"
    values = ["available"]
  }
}

module "vpc" {
  source  = "terraform-aws-modules/vpc/aws"
  version = "~> 5.0"

  name = var.name
  cidr = var.vpc_cidr

  azs             = slice(data.aws_availability_zones.available.names, 0, 3)
  private_subnets = [cidrsubnet(var.vpc_cidr, 4, 0), cidrsubnet(var.vpc_cidr, 4, 1), cidrsubnet(var.vpc_cidr, 4, 2)]
  public_subnets  = [cidrsubnet(var.vpc_cidr, 4, 8), cidrsubnet(var.vpc_cidr, 4, 9), cidrsubnet(var.vpc_cidr, 4, 10)]

  enable_nat_gateway     = true
  single_nat_gateway     = !var.high_availability_nat_gateway
  one_nat_gateway_per_az = var.high_availability_nat_gateway
  enable_dns_hostnames   = true
  enable_dns_support     = true

  enable_flow_log                                 = true
  create_flow_log_cloudwatch_iam_role             = true
  create_flow_log_cloudwatch_log_group            = true
  flow_log_cloudwatch_log_group_retention_in_days = 30
  flow_log_max_aggregation_interval               = 60
  flow_log_traffic_type                           = "REJECT"

  public_subnet_tags = {
    "kubernetes.io/role/elb" = "1"
  }

  private_subnet_tags = {
    "kubernetes.io/role/internal-elb" = "1"
  }

  tags = local.tags
}

# Keep high-volume S3 checkpoint, artifact, image-layer, and DynamoDB control
# traffic off the metered NAT gateway. Gateway endpoints have no hourly or
# per-byte processing charge and apply to every private subnet route table.
resource "aws_vpc_endpoint" "s3_gateway" {
  vpc_id            = module.vpc.vpc_id
  service_name      = "com.amazonaws.${var.region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = module.vpc.private_route_table_ids

  tags = merge(local.tags, { Name = "${var.name}-s3-gateway" })
}

resource "aws_vpc_endpoint" "dynamodb_gateway" {
  vpc_id            = module.vpc.vpc_id
  service_name      = "com.amazonaws.${var.region}.dynamodb"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = module.vpc.private_route_table_ids

  tags = merge(local.tags, { Name = "${var.name}-dynamodb-gateway" })
}

# Keep the EKS control plane, Fargate profiles, Aurora, and load-balancer subnet
# sets stable while allowing Karpenter workers to reach GPU capacity advertised
# in the remaining standard us-east-1 Availability Zones. The overflow subnets
# share the existing NAT route table, so this adds no NAT gateways.
resource "aws_subnet" "karpenter_gpu_overflow" {
  count = var.enable_karpenter && var.enable_gpu_node_group ? 3 : 0

  vpc_id                  = module.vpc.vpc_id
  availability_zone       = data.aws_availability_zones.available.names[count.index + 3]
  cidr_block              = cidrsubnet(var.vpc_cidr, 4, count.index + 3)
  map_public_ip_on_launch = false

  tags = merge(local.tags, {
    Name                                     = "${var.name}-gpu-overflow-${data.aws_availability_zones.available.names[count.index + 3]}"
    "kubernetes.io/cluster/${var.name}"      = "shared"
    "kubernetes.io/role/internal-elb"        = "1"
    "karpenter.sh/discovery"                 = var.name
    "sandbox.gvisor.dev/gpu-overflow-subnet" = "true"
  })
}

resource "aws_route_table_association" "karpenter_gpu_overflow" {
  count = length(aws_subnet.karpenter_gpu_overflow)

  subnet_id      = aws_subnet.karpenter_gpu_overflow[count.index].id
  route_table_id = module.vpc.private_route_table_ids[0]
}

module "eks" {
  source  = "terraform-aws-modules/eks/aws"
  version = "~> 20.0"

  cluster_name    = var.name
  cluster_version = var.cluster_version

  vpc_id     = module.vpc.vpc_id
  subnet_ids = module.vpc.private_subnets

  cluster_endpoint_private_access          = true
  cluster_endpoint_public_access           = true
  cluster_endpoint_public_access_cidrs     = var.cluster_endpoint_public_access_cidrs
  enable_cluster_creator_admin_permissions = true

  cluster_enabled_log_types              = ["api", "audit", "authenticator", "controllerManager", "scheduler"]
  cloudwatch_log_group_retention_in_days = 30

  # Pinned rather than most_recent: an unpinned addon upgrades cluster DNS and
  # networking as a side effect of any apply that touches the cluster, including
  # targeted applies, which pull module.eks in as a dependency. Bump deliberately.
  cluster_addons = {
    # Resource metrics for published app autoscaling.
    metrics-server = {
      addon_version = "v0.9.2-eksbuild.1"
    }
    coredns = {
      addon_version = "v1.14.3-eksbuild.16"
    }
    kube-proxy = {
      addon_version = "v1.36.0-eksbuild.21"
    }
    vpc-cni = {
      before_compute = true
      addon_version  = "v1.23.1-eksbuild.1"
      configuration_values = jsonencode({
        enableNetworkPolicy = "true"
      })
    }
  }

  # Karpenter controllers run on Fargate and use CoreDNS endpoints hosted on
  # EC2 worker ENIs. Permit DNS from the VPC without attaching the EKS cluster
  # security group to nodes, which breaks load-balancer SG discovery.
  node_security_group_additional_rules = {
    ingress_cluster_metrics_server = {
      description                   = "Control plane to metrics-server"
      protocol                      = "tcp"
      from_port                     = 10251
      to_port                       = 10251
      type                          = "ingress"
      source_cluster_security_group = true
    }
    ingress_cluster_dns_tcp = {
      description = "CoreDNS TCP from EKS Fargate pods"
      protocol    = "tcp"
      from_port   = 53
      to_port     = 53
      type        = "ingress"
      cidr_blocks = [module.vpc.vpc_cidr_block]
    }
    ingress_cluster_dns_udp = {
      description = "CoreDNS UDP from EKS Fargate pods"
      protocol    = "udp"
      from_port   = 53
      to_port     = 53
      type        = "ingress"
      cidr_blocks = [module.vpc.vpc_cidr_block]
    }
  }

  tags = local.tags
}

resource "kubernetes_runtime_class_v1" "gvisor" {
  metadata {
    name = "gvisor"
  }

  handler = "runsc"

  depends_on = [helm_release.karpenter_resources]
}

resource "kubernetes_runtime_class_v1" "gvisor_nvproxy" {
  count = var.enable_gpu_node_group ? 1 : 0

  metadata {
    name = "gvisor-nvproxy"
  }

  handler = "runsc-nvproxy"

  depends_on = [helm_release.karpenter_resources]
}

resource "kubernetes_pod_v1" "smoke" {
  count = var.enable_smoke_test ? 1 : 0

  metadata {
    name      = "gvisor-smoke"
    namespace = "default"
    labels = {
      app = "gvisor-smoke"
    }
  }

  spec {
    runtime_class_name = kubernetes_runtime_class_v1.gvisor.metadata[0].name
    restart_policy     = "Never"
    node_selector = {
      "runtime.gvisor.dev/enabled" = "true"
    }

    container {
      name  = "busybox"
      image = "busybox:1.36"
      # Keep the pod Running long enough for the provider to observe successful
      # scheduling; a command that exits immediately races the provider waiter.
      command = ["sh", "-c", "dmesg | head -n 20; sleep 30"]

      security_context {
        allow_privilege_escalation = false
        read_only_root_filesystem  = true

        capabilities {
          drop = ["ALL"]
        }
      }
    }

    automount_service_account_token = false
    enable_service_links            = false

    security_context {
      seccomp_profile {
        type = "RuntimeDefault"
      }
    }
  }

  depends_on = [kubernetes_runtime_class_v1.gvisor]
}

# The app router runs on Fargate with the EKS-managed cluster security group
# and forwards visitors to published app ports on the nodes. Tenant
# NetworkPolicies still admit only each app's own port.
resource "aws_security_group_rule" "app_router_to_app_ports" {
  description              = "Fargate app router to published app ports"
  type                     = "ingress"
  protocol                 = "tcp"
  from_port                = 1024
  to_port                  = 65535
  security_group_id        = module.eks.node_security_group_id
  source_security_group_id = module.eks.cluster_primary_security_group_id
}
