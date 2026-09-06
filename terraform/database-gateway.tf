locals {
  database_gateway_namespace = "gvisor-database-gateway"
}

resource "aws_ecr_repository" "database_gateway" {
  count = var.enable_aurora_tenant_databases ? 1 : 0

  name                 = "gvisor-database-gateway"
  image_tag_mutability = "IMMUTABLE"

  encryption_configuration {
    encryption_type = "AES256"
  }

  image_scanning_configuration {
    scan_on_push = true
  }

  tags = local.tags
}

resource "aws_ecr_lifecycle_policy" "database_gateway" {
  count = var.enable_aurora_tenant_databases ? 1 : 0

  repository = aws_ecr_repository.database_gateway[0].name
  policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Retain the newest 20 immutable gateway images"
        selection = {
          tagStatus   = "any"
          countType   = "imageCountMoreThan"
          countNumber = 20
        }
        action = { type = "expire" }
      }
    ]
  })
}

module "database_gateway_fargate" {
  count = var.enable_aurora_tenant_databases ? 1 : 0

  source  = "terraform-aws-modules/eks/aws//modules/fargate-profile"
  version = "20.37.2"

  cluster_name = module.eks.cluster_name
  name         = "${var.name}-database-gateway"
  subnet_ids   = module.vpc.private_subnets
  selectors = [
    {
      namespace = local.database_gateway_namespace
      labels = {
        "sandbox.gvisor.dev/database-gateway" = "true"
      }
    },
  ]

  tags = local.tags
}

# Fargate pod ENIs use the EKS primary security group. Permit only PostgreSQL
# proxy traffic from worker nodes; untrusted pods still need their tenant-bound
# mTLS certificate and must pass both namespace NetworkPolicies.
resource "aws_vpc_security_group_ingress_rule" "database_gateway_from_sandbox_nodes" {
  count = var.enable_aurora_tenant_databases ? 1 : 0

  security_group_id            = module.eks.cluster_primary_security_group_id
  referenced_security_group_id = module.eks.node_security_group_id
  description                  = "Shared mTLS database gateway from sandbox nodes"
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432

  tags = local.tags
}
