locals {
  karpenter_namespace = "karpenter"
  # AWS publishes the licensed GRID guest driver for G6f. Pin both its object
  # version and digest; a mutable latest/ URL is not acceptable on GPU nodes.
  g6f_grid_driver = {
    gvisor_version = "20260831.0"
    # AWS supports G6f only through GRID 19.5. GRID 19.6 installs but is outside
    # the documented G6f compatibility range and must not be used in production.
    version = "580.159.03"
    s3_uri  = "s3://ec2-linux-nvidia-drivers/grid-19.5/NVIDIA-Linux-x86_64-580.159.03-grid-aws.run"
    sha256  = "8ea16dc3c9034813a11bf52d8024f5466b48ab36cae6d91a7c95f8e77912e5dd"
  }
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

resource "aws_iam_role_policy" "checkpoint_restore_shim" {
  count = var.enable_karpenter && var.enable_checkpoint_restore ? 1 : 0

  name = "ReadPinnedGVisorRestoreShim"
  role = module.karpenter[0].node_iam_role_name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = ["s3:GetObject"]
      Resource = [
        "arn:aws:s3:::${var.checkpoint_restore_shim_s3_bucket}/${var.checkpoint_restore_shim_s3_key}",
        "arn:aws:s3:::${var.checkpoint_restore_shim_s3_bucket}/${var.checkpoint_restore_runsc_s3_key}",
        "arn:aws:s3:::${var.checkpoint_restore_shim_s3_bucket}/${var.checkpoint_restore_bundle_s3_key}",
        "arn:aws:s3:::${var.checkpoint_restore_shim_s3_bucket}/${var.checkpoint_criu_bundle_s3_key}",
      ]
    }]
  })
}

resource "aws_iam_role_policy" "patched_containerd" {
  count = var.enable_karpenter && var.patched_containerd_s3_uri != "" ? 1 : 0

  name = "ReadPinnedPatchedContainerd"
  role = module.karpenter[0].node_iam_role_name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["s3:GetObject"]
      Resource = ["arn:aws:s3:::${replace(var.patched_containerd_s3_uri, "s3://", "")}"]
    }]
  })
}

resource "aws_iam_role_policy" "g6f_grid_driver" {
  count = var.enable_karpenter && var.enable_gpu_node_group && var.enable_g6f_instant_gpu ? 1 : 0

  name = "ReadPinnedG6fGridDriver"
  role = module.karpenter[0].node_iam_role_name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = ["s3:GetObject"]
      Resource = [
        replace(local.g6f_grid_driver.s3_uri, "s3://", "arn:aws:s3:::"),
        "arn:aws:s3:::${var.checkpoint_restore_shim_s3_bucket}/${var.g6f_nvproxy_bundle_s3_key}",
      ]
    }]
  })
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
      featureGates = {
        nodeOverlay = true
      }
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
    clusterName             = module.eks.cluster_name
    nodeRole                = module.karpenter[0].node_iam_role_name
    amiID                   = var.cpu_node_ami_id != "" ? var.cpu_node_ami_id : data.aws_ami.ubuntu_eks.id
    gpuAmiID                = var.gpu_node_ami_id != "" ? var.gpu_node_ami_id : data.aws_ami.ubuntu_eks_gpu.id
    gpuRootVolumeGiB        = var.gpu_root_volume_gib
    gpuRootVolumeThroughput = var.gpu_root_volume_throughput
    gpuRootVolumeIops       = var.gpu_root_volume_iops
    fractionalAmiID         = var.g6f_prebaked_ami_id
    rootDeviceName          = data.aws_ami.ubuntu_eks.root_device_name
    gpuRootDeviceName       = data.aws_ami.ubuntu_eks_gpu.root_device_name
    subnetIDs               = module.vpc.private_subnets
    gpuSubnetIDs            = concat(module.vpc.private_subnets, aws_subnet.karpenter_gpu_overflow[*].id)
    securityGroupID         = module.eks.node_security_group_id
    tags                    = local.tags
    # Checkpoints are compatible with the exact patched runsc build, not merely
    # its upstream release. Including the reviewed binary digest in the node
    # label prevents an old checkpoint from being restored by a different local
    # patch revision while still downloading the pinned upstream release below.
    gvisorRelease           = var.enable_checkpoint_restore ? "${var.gvisor_release_version}-restore-${substr(var.checkpoint_restore_bundle_sha256, 0, 12)}" : var.gvisor_release_version
    fractionalGvisorRelease = "${local.g6f_grid_driver.gvisor_version}-vgpu-${substr(var.g6f_nvproxy_bundle_sha256 != null ? var.g6f_nvproxy_bundle_sha256 : sha256("disabled"), 0, 12)}"
    restoreEnabled          = var.enable_checkpoint_restore
    cpu = {
      instanceTypes = var.gvisor_node_instance_types
      maxNodes      = var.gvisor_max_size
      warmPool = {
        enabled       = var.gvisor_warm_pool_replicas > 0
        replicas      = var.gvisor_warm_pool_replicas
        namespace     = "gvisor-warm-system"
        zone          = var.gvisor_warm_pool_zone
        instanceTypes = var.gvisor_warm_pool_instance_types
        images        = var.gvisor_warm_pool_images
        sleepImage    = var.gvisor_warm_pool_sleep_image
        reserveCpu    = var.gvisor_warm_pool_reserve_cpu
        reserveMemory = var.gvisor_warm_pool_reserve_memory
      }
      userData = templatefile("${path.module}/templates/gvisor-node-user-data.sh.tftpl", {
        cluster_name              = module.eks.cluster_name
        cluster_endpoint          = module.eks.cluster_endpoint
        cluster_ca                = module.eks.cluster_certificate_authority_data
        gvisor_release_channel    = var.gvisor_release_channel
        gvisor_release_version    = var.gvisor_release_version
        containerd_version        = var.containerd_version
        containerd_sha256         = var.containerd_amd64_sha256
        restore_shim_s3_uri       = var.enable_checkpoint_restore ? "s3://${var.checkpoint_restore_shim_s3_bucket}/${var.checkpoint_restore_shim_s3_key}" : ""
        restore_shim_sha256       = var.enable_checkpoint_restore ? var.checkpoint_restore_shim_sha256 : ""
        restore_runsc_s3_uri      = var.enable_checkpoint_restore ? "s3://${var.checkpoint_restore_shim_s3_bucket}/${var.checkpoint_restore_runsc_s3_key}" : ""
        restore_runsc_sha256      = var.enable_checkpoint_restore ? var.checkpoint_restore_runsc_sha256 : ""
        custom_bundle_s3_uri      = var.enable_checkpoint_restore ? "s3://${var.checkpoint_restore_shim_s3_bucket}/${var.checkpoint_restore_bundle_s3_key}" : ""
        custom_bundle_sha256      = var.enable_checkpoint_restore ? var.checkpoint_restore_bundle_sha256 : ""
        nvproxy_capabilities      = "utility,compute"
        criu_bundle_s3_uri        = var.enable_checkpoint_restore ? "s3://${var.checkpoint_restore_shim_s3_bucket}/${var.checkpoint_criu_bundle_s3_key}" : ""
        criu_bundle_sha256        = var.enable_checkpoint_restore ? var.checkpoint_criu_bundle_sha256 : ""
        patched_containerd_s3_uri = var.patched_containerd_s3_uri
        patched_containerd_sha256 = var.patched_containerd_sha256
      })
    }
    gpu = {
      enabled                 = var.enable_gpu_node_group
      instanceTypes           = distinct(concat(var.gpu_node_instance_types, var.gpu_spot_node_instance_types))
      maxNodes                = var.gpu_max_size
      accelerator             = var.gpu_accelerator_label
      fractionalEnabled       = var.enable_gpu_node_group && var.enable_g6f_instant_gpu
      fractionalInstanceTypes = var.g6f_instant_gpu_instance_types
      fractionalMaxNodes      = var.g6f_instant_gpu_max_nodes
      userData = templatefile("${path.module}/templates/ubuntu-node-user-data.sh.tftpl", {
        cluster_name              = module.eks.cluster_name
        cluster_endpoint          = module.eks.cluster_endpoint
        cluster_ca                = module.eks.cluster_certificate_authority_data
        gvisor_release_channel    = var.gvisor_release_channel
        gvisor_release_version    = var.gvisor_release_version
        containerd_version        = var.containerd_version
        containerd_sha256         = var.containerd_amd64_sha256
        restore_shim_s3_uri       = var.enable_checkpoint_restore ? "s3://${var.checkpoint_restore_shim_s3_bucket}/${var.checkpoint_restore_shim_s3_key}" : ""
        restore_shim_sha256       = var.enable_checkpoint_restore ? var.checkpoint_restore_shim_sha256 : ""
        restore_runsc_s3_uri      = var.enable_checkpoint_restore ? "s3://${var.checkpoint_restore_shim_s3_bucket}/${var.checkpoint_restore_runsc_s3_key}" : ""
        restore_runsc_sha256      = var.enable_checkpoint_restore ? var.checkpoint_restore_runsc_sha256 : ""
        custom_bundle_s3_uri      = var.enable_checkpoint_restore ? "s3://${var.checkpoint_restore_shim_s3_bucket}/${var.checkpoint_restore_bundle_s3_key}" : ""
        custom_bundle_sha256      = var.enable_checkpoint_restore ? var.checkpoint_restore_bundle_sha256 : ""
        nvproxy_capabilities      = "utility,compute"
        criu_bundle_s3_uri        = var.enable_checkpoint_restore ? "s3://${var.checkpoint_restore_shim_s3_bucket}/${var.checkpoint_criu_bundle_s3_key}" : ""
        criu_bundle_sha256        = var.enable_checkpoint_restore ? var.checkpoint_criu_bundle_sha256 : ""
        gpu_driver_version        = var.gpu_driver_version
        grid_driver_s3_uri        = ""
        grid_driver_sha256        = ""
        patched_containerd_s3_uri = var.patched_containerd_s3_uri
        patched_containerd_sha256 = var.patched_containerd_sha256
      })
      fractionalUserData = templatefile("${path.module}/templates/g6f-node-user-data.sh.tftpl", {
        cluster_name            = module.eks.cluster_name
        cluster_endpoint        = module.eks.cluster_endpoint
        cluster_ca              = module.eks.cluster_certificate_authority_data
        expected_driver_version = local.g6f_grid_driver.version
        expected_bundle_sha256  = var.g6f_nvproxy_bundle_sha256
      })
    }
  })]

  depends_on = [
    helm_release.karpenter,
    aws_iam_role_policy.checkpoint_restore_shim,
    aws_iam_role_policy.g6f_grid_driver,
  ]
}
