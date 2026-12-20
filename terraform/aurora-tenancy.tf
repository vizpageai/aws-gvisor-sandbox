locals {
  tenant_database_secret_prefix = "${var.name}/tenants"
}

data "aws_partition" "current" {}

resource "aws_kms_key" "tenant_database" {
  count = var.enable_aurora_tenant_databases ? 1 : 0

  description             = "Encryption key for ${var.name} tenant PostgreSQL data and credentials"
  deletion_window_in_days = 30
  enable_key_rotation     = true
  tags                    = local.tags
}

resource "aws_kms_alias" "tenant_database" {
  count = var.enable_aurora_tenant_databases ? 1 : 0

  name          = "alias/${var.name}-tenant-database"
  target_key_id = aws_kms_key.tenant_database[0].key_id
}

resource "aws_db_subnet_group" "tenant_database" {
  count = var.enable_aurora_tenant_databases ? 1 : 0

  name       = "${var.name}-tenant-database"
  subnet_ids = module.vpc.private_subnets
  tags       = local.tags
}

resource "aws_security_group" "tenant_database" {
  count = var.enable_aurora_tenant_databases ? 1 : 0

  name        = "${var.name}-tenant-database"
  description = "PostgreSQL access from the trusted MCP controller and isolated sandbox nodes"
  vpc_id      = module.vpc.vpc_id
  tags        = local.tags
}

resource "aws_vpc_security_group_ingress_rule" "tenant_database_from_fargate" {
  count = var.enable_aurora_tenant_databases ? 1 : 0

  security_group_id            = aws_security_group.tenant_database[0].id
  referenced_security_group_id = module.eks.cluster_primary_security_group_id
  description                  = "PostgreSQL only from trusted MCP and database gateway Fargate pods"
  from_port                    = 5432
  to_port                      = 5432
  ip_protocol                  = "tcp"
}

resource "aws_rds_cluster_parameter_group" "tenant_database" {
  count = var.enable_aurora_tenant_databases ? 1 : 0

  name        = "${var.name}-tenant-postgresql16"
  family      = "aurora-postgresql16"
  description = "TLS and audit baseline for multi-tenant sandbox PostgreSQL"

  parameter {
    name  = "rds.force_ssl"
    value = "1"
  }

  parameter {
    name  = "log_connections"
    value = "1"
  }

  parameter {
    name  = "log_disconnections"
    value = "1"
  }

  tags = local.tags
}

resource "aws_cloudwatch_log_group" "tenant_database_postgresql" {
  count = var.enable_aurora_tenant_databases ? 1 : 0

  name              = "/aws/rds/cluster/${var.name}-tenant-postgres/postgresql"
  retention_in_days = 30
  tags              = local.tags
}

resource "aws_rds_cluster" "tenant_database" {
  count = var.enable_aurora_tenant_databases ? 1 : 0

  cluster_identifier                  = "${var.name}-tenant-postgres"
  engine                              = "aurora-postgresql"
  engine_mode                         = "provisioned"
  engine_version                      = var.aurora_postgresql_engine_version
  database_name                       = "platform_control"
  master_username                     = "gvisor_admin"
  manage_master_user_password         = true
  master_user_secret_kms_key_id       = aws_kms_key.tenant_database[0].arn
  db_cluster_parameter_group_name     = aws_rds_cluster_parameter_group.tenant_database[0].name
  db_subnet_group_name                = aws_db_subnet_group.tenant_database[0].name
  vpc_security_group_ids              = [aws_security_group.tenant_database[0].id]
  storage_encrypted                   = true
  kms_key_id                          = aws_kms_key.tenant_database[0].arn
  backup_retention_period             = var.aurora_backup_retention_days
  preferred_backup_window             = "07:00-08:00"
  preferred_maintenance_window        = "sun:08:00-sun:09:00"
  enabled_cloudwatch_logs_exports     = ["postgresql"]
  iam_database_authentication_enabled = true
  deletion_protection                 = var.aurora_deletion_protection
  skip_final_snapshot                 = false
  final_snapshot_identifier           = "${var.name}-tenant-postgres-final"
  copy_tags_to_snapshot               = true

  serverlessv2_scaling_configuration {
    min_capacity             = var.aurora_serverless_min_acu
    max_capacity             = var.aurora_serverless_max_acu
    seconds_until_auto_pause = var.aurora_serverless_min_acu == 0 ? var.aurora_serverless_auto_pause_seconds : null
  }

  tags = local.tags

  depends_on = [aws_cloudwatch_log_group.tenant_database_postgresql]
}

resource "aws_rds_cluster_instance" "tenant_database_writer" {
  count = var.enable_aurora_tenant_databases ? 1 : 0

  identifier                   = "${var.name}-tenant-postgres-writer"
  cluster_identifier           = aws_rds_cluster.tenant_database[0].id
  instance_class               = "db.serverless"
  engine                       = aws_rds_cluster.tenant_database[0].engine
  engine_version               = aws_rds_cluster.tenant_database[0].engine_version
  db_subnet_group_name         = aws_db_subnet_group.tenant_database[0].name
  availability_zone            = module.vpc.azs[0]
  publicly_accessible          = false
  auto_minor_version_upgrade   = true
  performance_insights_enabled = var.aurora_performance_insights_enabled
  promotion_tier               = 0
  tags                         = local.tags
}

resource "aws_rds_cluster_instance" "tenant_database_reader" {
  count = var.enable_aurora_tenant_databases ? var.aurora_serverless_reader_count : 0

  identifier                   = "${var.name}-tenant-postgres-reader-${count.index + 1}"
  cluster_identifier           = aws_rds_cluster.tenant_database[0].id
  instance_class               = "db.serverless"
  engine                       = aws_rds_cluster.tenant_database[0].engine
  engine_version               = aws_rds_cluster.tenant_database[0].engine_version
  db_subnet_group_name         = aws_db_subnet_group.tenant_database[0].name
  availability_zone            = module.vpc.azs[(count.index + 1) % length(module.vpc.azs)]
  publicly_accessible          = false
  auto_minor_version_upgrade   = true
  performance_insights_enabled = var.aurora_performance_insights_enabled
  promotion_tier               = 1
  tags                         = local.tags

  depends_on = [aws_rds_cluster_instance.tenant_database_writer]
}

data "aws_iam_policy_document" "chatgpt_tenant_database" {
  count = var.enable_aurora_tenant_databases ? 1 : 0

  statement {
    sid    = "ReadAuroraAdministratorSecret"
    effect = "Allow"
    actions = [
      "secretsmanager:DescribeSecret",
      "secretsmanager:GetSecretValue",
    ]
    resources = [aws_rds_cluster.tenant_database[0].master_user_secret[0].secret_arn]
  }

  statement {
    sid    = "ManageTenantDatabaseCredentials"
    effect = "Allow"
    actions = [
      "secretsmanager:CreateSecret",
      "secretsmanager:DescribeSecret",
      "secretsmanager:GetSecretValue",
      "secretsmanager:PutSecretValue",
      "secretsmanager:TagResource",
    ]
    resources = [
      "arn:${data.aws_partition.current.partition}:secretsmanager:${var.region}:${data.aws_caller_identity.current.account_id}:secret:${local.tenant_database_secret_prefix}/*"
    ]
  }

  # Current store for tenant credentials: free Standard SecureString
  # parameters, encrypted with the same key. The Secrets Manager statement
  # above remains for tenants recorded before the move.
  statement {
    sid    = "ManageTenantDatabaseParameters"
    effect = "Allow"
    actions = [
      "ssm:AddTagsToResource",
      "ssm:GetParameter",
      "ssm:PutParameter",
    ]
    resources = [
      "arn:${data.aws_partition.current.partition}:ssm:${var.region}:${data.aws_caller_identity.current.account_id}:parameter/${local.tenant_database_secret_prefix}/*"
    ]
  }

  statement {
    sid    = "UseTenantDatabaseKey"
    effect = "Allow"
    actions = [
      "kms:Decrypt",
      "kms:DescribeKey",
      "kms:Encrypt",
      "kms:GenerateDataKey",
    ]
    resources = [aws_kms_key.tenant_database[0].arn]
  }
}

resource "aws_iam_role_policy" "chatgpt_tenant_database" {
  count = var.enable_aurora_tenant_databases ? 1 : 0

  name   = "${var.name}-tenant-database"
  role   = var.chatgpt_app_iam_role_name
  policy = data.aws_iam_policy_document.chatgpt_tenant_database[0].json
}
