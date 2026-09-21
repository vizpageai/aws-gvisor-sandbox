# Changelog

- Made GPU sandboxes survive Spot reclamation with their live CUDA state. The
  checkpoint deadline is now sent to kubelet, so a GPU dump is no longer
  cancelled at the CRI default of about 120 seconds, and only EC2's two-minute
  interruption warning shortens the budget - a rebalance recommendation and a
  Karpenter drain keep the full one, because they arrive with minutes to spare.
- Cut the GPU checkpoint freeze from 142.8s to 5.1s (total 214s to 70s) with
  `patches/containerd-2.2.5-runsc-skip-rootfs-diff.patch`. containerd held the
  sandbox paused while it walked the whole container image to build a rootfs
  diff that no gVisor restore reads; it already skips that work for runc. The
  build is installed on GPU nodes through `patched_containerd_s3_uri`, and the
  node bootstrap keeps the verified upstream release if the digest or version
  does not match.
- Fixed restore onto fresh GPU capacity, which had never succeeded: containerd
  cancelled the sandbox image pull after five minutes without progress while it
  unpacked a single multi-gigabyte layer, so every replacement node failed with
  "context canceled". GPU nodes now allow thirty minutes, and restore gets 1800s
  because provisioning had been consuming the old budget.
- Spot recovery now restores the newest durable checkpoint when a live
  checkpoint cannot finish, instead of cold restarting and discarding process
  state that the recovery point still held. Periodic recovery points are on
  again now that a GPU period costs one ~5s freeze rather than ~143s, which
  bounds how far a hard interruption can roll a sandbox back.

- Renamed the user-facing service to ATL Sandbox and replaced provider-specific
  storage/runtime terminology in the website and MCP schema. Tenant responses
  now use explicit allowlists so worker names, namespaces, runtime classes,
  private image locations, and checkpoint placement details remain internal.
  Sandbox storage access now uses ATL-neutral endpoint/token variables and
  removes legacy provider variables whenever an older sandbox is restarted.
- Added Free, Personal, Builder, and Advanced consumer subscriptions with
  Stripe-hosted checkout, signed/idempotent webhook fulfillment, prepaid credit
  packs, plan quotas, minute-level compute metering, and hard balance stops.
- Free sandboxes now use the Spot-preferred durable lifecycle without EBS;
  Advanced sandboxes can run without a forced session TTL while funded.

## 0.8.0 - Unreleased

- Added Spot-preferred instant CPU and fractional-GPU placement behind
  `GVISOR_APP_INSTANT_SPOT_ENABLED`, with an immediate On-Demand-only rollback
  switch. Scheduled instant exec actions now retry bounded infrastructure
  failures in fresh Pods with exponential backoff, attempt metadata, and
  at-least-once/idempotency guidance; application exits and timeouts are not
  replayed.
- Expanded the reviewed amd64 CPU Spot choices across C, M, and R families and
  added the smaller compatible full-GPU xlarge shapes. Karpenter can now make a
  price-capacity-optimized selection from at least ten CPU offerings while
  retaining On-Demand fallback; burstable T-family instances remain excluded.
- Made checkpoint restore fail-fast and upgrade-safe by publishing immutable
  process-supervisor versions and recording SHA-256 identities for both the
  supervisor script and restore-sensitive Pod/container specification. The
  controller now rejects incompatible or legacy recovery points before S3
  download, Karpenter provisioning, or EBS migration; Spot recovery retains
  its EBS-preserving cold-start fallback.
- Added a default-off public application module with temporary development
  previews and immutable production copies. Production replicas use bounded
  ephemeral workspaces instead of EBS, verify and restore their release from
  tenant S3, expose only one declared port through the shared ALB, and can be
  manually scaled within plan and operator limits while Karpenter supplies
  node capacity.
- Fixed interactive sandbox creation regressing from a warm-node start to a
  multi-minute cold launch after Spot rebalance recommendations. Interrupted
  nodes are now retired through Karpenter after sandbox/checkpoint helpers have
  moved instead of retaining an irreversible `NoSchedule` taint. A configurable
  low-priority warm cache keeps ready CPU capacity and every supported CPU
  environment image resident, and CPU sandboxes prefer that worker without
  making it mandatory. Create-to-ready waits now use the Kubernetes watch
  stream instead of adding up to one second of polling latency per sandbox.
  Versioned tenant infrastructure state avoids reapplying namespaces, quotas,
  policies, database gateways, and every existing sandbox Deployment during
  each create request; authenticated tenant registry reads are briefly cached
  by identity within the request path, and Kubernetes connection pools are
  reused with the authenticated tenant namespace as part of the cache key.
- Sandbox pods are now Guaranteed QoS: CPU and memory requests always equal
  their limits, and the default sandbox memory is a fixed 2Gi (selectable per
  sandbox via `memory_gib`, or `--memory` on the CLI). Burstable containers get
  an `oom_score_adj` derived from the node's memory capacity, which differs
  between instance types, so gVisor's exact OCI `Process` comparison refused to
  restore a checkpoint onto anything but an identically sized node. Guaranteed
  pods get a constant `-997` instead. `cpu_limit`/`memory_limit` are removed
  from `ComputeResources`, and the injected database sidecar is pinned too,
  since one Burstable container would put the whole pod back in Burstable.
  Checkpoints captured from Burstable pods before this change cannot be
  restored onto it; stop and recreate those sandboxes to re-checkpoint.
- Restore now holds its staged node for the whole operation instead of only
  during a cross-AZ volume migration. The download helper exits before the
  sandbox pod is scheduled, so the node was briefly empty and Karpenter
  reclaimed it as `Empty`, destroying the checkpoint it had just staged and
  leaving restores to retry against a fresh node indefinitely.
- Restore now verifies the gVisor runtime actually installed on the destination
  node instead of trusting `sandbox.gvisor.dev/runtime-release`. Karpenter
  stamps that label from its NodePool template, so a node that bootstrapped
  without the patched runsc still advertised it and restores sent there failed
  deep inside gVisor with an opaque OCI `Process`/`OOMScoreAdj` spec mismatch.
- A sandbox left pinned to a node that no longer exists is now unpinned and
  stopped rather than recreating a pod against the deleted node forever.
- Fixed a checkpoint-restore livelock where a sandbox pinned to a node by
  restore would be recreated on that same node forever once Karpenter began
  voluntarily disrupting it (drift, consolidation, expiration), starving the
  node instead of migrating off; the controller now proactively checkpoints
  and resumes sandboxes off `karpenter.sh/disrupted` nodes the same way it
  already does for genuine Spot interruption notices.
- Added a DynamoDB-backed virtual scheduler/controller API with tenant- and
  sandbox-bound capabilities, conditional dispatch leases, bounded run history,
  running within the existing trusted MCP process; users never receive Kubernetes access.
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

- Added `g7e.2xlarge` to the full-GPU Karpenter allowlist so one-GPU
  Blackwell 96 GB sandboxes can use the smallest compatible G7e capacity;
  the public sandbox API remains limited to one GPU.

- Add a discoverable, digest-pinned sandbox environment catalog with Blender
  CPU and GPU aliases backed by a private ECR mirror.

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
