# Changelog

## 0.8.0 - Unreleased

- Added an encrypted Aurora PostgreSQL Serverless v2 cell with a cross-AZ
  failover reader and idempotent per-tenant logical database provisioning.
- Added a passwordless sandbox database path through tenant-specific mTLS
  sidecars and redundant PgBouncer gateways on trusted Fargate. Tenant database
  passwords remain outside untrusted containers, and direct Aurora access from
  worker nodes is denied by NetworkPolicy and security groups.
- Added GPU capability discovery and user selection by public model and memory
  for full T4, A10G, L4, and Blackwell GPUs without exposing EC2 instance types.
- Removed G6f fractional-vGPU capacity and profiles because its vGPU ABI is not
  supported by gVisor nvproxy.
- Made cross-node checkpoint restore tolerate Kubernetes-managed OOM score
  adjustments, and made interruption recovery continue when the source Spot
  node has already disappeared.
- Made checkpoint restore staging request On-Demand capacity explicitly so GPU
  recovery cannot loop on exhausted or unavailable Spot offerings.
- Added a durable OAuth identity registry, collision-resistant tenant IDs, and
  one Kubernetes namespace per registered user.
- Added per-tenant quotas, limits, Pod Security labels, default-deny ingress,
  restricted egress, and encrypted single-pod EBS volumes.
- Added default and named EBS storage plus a private S3 home directory for each
  user; new sandboxes attach both defaults automatically without AWS credentials.
- Replaced Cluster Autoscaler and fixed managed node groups with Karpenter 1.13,
  using diversified Spot capacity with automatic On-Demand fallback.
- Added mixed-capacity CPU and GPU NodePools, interruption handling, Fargate-hosted
  Karpenter controllers, and custom Ubuntu gVisor/nvproxy node bootstrap.
- Allowed VPC-scoped DNS traffic to Karpenter's worker security group so
  Fargate controllers retain DNS connectivity without attaching the EKS
  cluster security group to worker nodes.
- Added instance-profile garbage-collection permission and six diversified GPU
  instance choices for reliable Spot provisioning and On-Demand fallback.

## 0.7.0 - 2026-08-17

- Added direct tenant-scoped S3 text writes, expiring private object URLs,
  credential-free sandbox S3 gateway access, and immutable CloudFront static
  website publishing through a private OAC-protected origin.

## 0.6.0 - 2026-08-16

- Added encrypted, persistent Codex sandboxes with official device-code login.
- Added durable tmux-backed MCP terminal sessions with bounded read, write,
  resize, control-key, list, and close operations.
- Protected the Codex credential cache from MCP file and S3 artifact tools.
- Fixed workspace-to-S3 uploads for files whose POSIX base64 output wraps
  across multiple lines.

## 0.5.0 - 2026-08-15

- Run GPU sandboxes with gVisor nvproxy by default through a dedicated
  `gvisor-nvproxy` RuntimeClass.
- Install checksum-verified gVisor binaries on Ubuntu GPU nodes and pin the
  NVIDIA driver to an ABI supported by that gVisor release.
- Keep the native NVIDIA runtime as an explicit trusted-workload fallback.

This project follows Semantic Versioning.

## Unreleased

- Reorganized the README as a concise project landing page.
- Added an end-to-end user guide, safe teardown helpers, issue forms, a pull
  request template, and automated local documentation-link validation.
- Added an AWS CLI login-session credential bridge for Terraform deployment
  and upgrade scripts.

## 0.4.0 - 2026-08-06

- Added Kubernetes 1.36 and Canonical Ubuntu 24.04 worker support.
- Added NVIDIA GPU Operator and GPU scale-from-zero autoscaling.
- Added release automation, secure defaults, bounded jobs, and deployment
  verification.

## 0.3.0 - 2026-07-31

- Added the unified reusable CPU/GPU sandbox and Kubernetes Job API.
