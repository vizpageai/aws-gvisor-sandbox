locals {
  karpenter_namespace = "karpenter"
}

module "karpenter_fargate" {
  count = var.enable_karpenter ? 1 : 0

  source  = "terraform-aws-modules/eks/aws//modules/fargate-profile"
  version = "20.37.2"

  cluster_name = module.eks.cluster_name
  name         = "${var.name}-karpenter"
  subnet_ids   = module.vpc.private_subnets
  selectors = [{
    namespace = local.karpenter_namespace
  }]

  tags = local.tags
}

module "karpenter" {
  count = var.enable_karpenter ? 1 : 0

  source  = "terraform-aws-modules/eks/aws//modules/karpenter"
  version = "20.37.2"

  cluster_name          = module.eks.cluster_name
  namespace             = local.karpenter_namespace
  enable_v1_permissions = true
  iam_policy_statements = [{
    sid       = "AllowInstanceProfileGarbageCollection"
    actions   = ["iam:ListInstanceProfiles"]
    resources = ["*"]
  }]

  enable_pod_identity             = false
  create_pod_identity_association = false
  enable_irsa                     = true
  irsa_oidc_provider_arn          = module.eks.oidc_provider_arn
  irsa_namespace_service_accounts = ["${local.karpenter_namespace}:karpenter"]

  node_iam_role_name              = "${var.name}-karpenter-node"
  node_iam_role_use_name_prefix   = false
  node_iam_role_attach_cni_policy = true

  enable_spot_termination = true
  queue_name              = "${var.name}-karpenter"

  tags = local.tags
}

resource "helm_release" "karpenter_crd" {
  count = var.enable_karpenter ? 1 : 0

  name             = "karpenter-crd"
  namespace        = local.karpenter_namespace
  create_namespace = true
  repository       = "oci://public.ecr.aws/karpenter"
  chart            = "karpenter-crd"
  version          = var.karpenter_version
  wait             = true
  timeout          = 600

  depends_on = [module.eks]
}

resource "helm_release" "karpenter" {
  count = var.enable_karpenter ? 1 : 0

  name       = "karpenter"
  namespace  = local.karpenter_namespace
  repository = "oci://public.ecr.aws/karpenter"
  chart      = "karpenter"
  version    = var.karpenter_version
  wait       = true
  timeout    = 900

  values = [yamlencode({
    replicas = 2
    settings = {
      clusterName       = module.eks.cluster_name
      interruptionQueue = module.karpenter[0].queue_name
    }
    serviceAccount = {
      annotations = {
        "eks.amazonaws.com/role-arn" = module.karpenter[0].iam_role_arn
      }
    }
    controller = {
      resources = {
        requests = { cpu = "500m", memory = "512Mi" }
        limits   = { cpu = "1", memory = "1Gi" }
      }
    }
    nodeSelector = {
      "eks.amazonaws.com/compute-type" = "fargate"
    }
  })]

  depends_on = [
    helm_release.karpenter_crd,
    module.karpenter_fargate,
    module.karpenter,
  ]
}

resource "helm_release" "karpenter_resources" {
  count = var.enable_karpenter ? 1 : 0

  name      = "gvisor-karpenter-resources"
  namespace = local.karpenter_namespace
  chart     = "${path.module}/charts/karpenter-resources"
  wait      = true
  timeout   = 600

  values = [yamlencode({
    clusterName     = module.eks.cluster_name
    nodeRole        = module.karpenter[0].node_iam_role_name
    amiID           = data.aws_ami.ubuntu_eks.id
    rootDeviceName  = data.aws_ami.ubuntu_eks.root_device_name
    subnetIDs       = module.vpc.private_subnets
    securityGroupID = module.eks.node_security_group_id
    tags            = local.tags
    cpu = {
      instanceTypes = var.gvisor_node_instance_types
      maxNodes      = var.gvisor_max_size
      userData = templatefile("${path.module}/templates/gvisor-node-user-data.sh.tftpl", {
        cluster_name           = module.eks.cluster_name
        cluster_endpoint       = module.eks.cluster_endpoint
        cluster_ca             = module.eks.cluster_certificate_authority_data
        gvisor_release_channel = var.gvisor_release_channel
        gvisor_release_version = var.gvisor_release_version
      })
    }
    gpu = {
      enabled       = var.enable_gpu_node_group
      instanceTypes = distinct(concat(var.gpu_node_instance_types, var.gpu_spot_node_instance_types))
      maxNodes      = var.gpu_max_size
      accelerator   = var.gpu_accelerator_label
      userData = templatefile("${path.module}/templates/ubuntu-node-user-data.sh.tftpl", {
        cluster_name           = module.eks.cluster_name
        cluster_endpoint       = module.eks.cluster_endpoint
        cluster_ca             = module.eks.cluster_certificate_authority_data
        gvisor_release_channel = var.gvisor_release_channel
        gvisor_release_version = var.gvisor_release_version
        gpu_driver_version     = var.gpu_driver_version
      })
    }
  })]

  depends_on = [helm_release.karpenter]
}
