# Sandbox checkpoint and restore

The optional checkpoint controller preserves a gVisor sandbox's process state
in S3 and its persistent workspace in an EBS snapshot. A normal stop remains a
fast Deployment scale-to-zero when the feature is disabled. When enabled, the
ChatGPT `stop_sandbox` tool creates a `SandboxCheckpoint`; `start_sandbox`
restores the latest completed checkpoint and `get_checkpoint_operation` reports
asynchronous progress.

> [!CAUTION]
> Kubernetes-driven restore is based on the still-unmerged gVisor shim change
> in upstream PR 13326. It is disabled by default. The build keeps stable
> `runsc` 20260817.0 and builds the complete patched gVisor release bundle,
> including `runsc`, `containerd-shim-runsc-v1`, and the `gvisor-bin`
> sidecars. The bundle requires an immutable private S3 object plus SHA-256.
> Re-review the patch whenever gVisor,
> containerd, Kubernetes, or the NVIDIA driver changes. GPU restore also needs
> the checkpoint-compatible CUDA workload behavior documented by gVisor.

## Trust boundary

ChatGPT and sandbox service accounts can only create and read checkpoint custom
resources in their tenant namespace. They cannot call `nodes/proxy`, select a
host checkpoint path, access another tenant's checkpoint key, create snapshots,
or run privileged pods. A separate controller validates the target Deployment,
derives all S3 keys server-side, verifies SHA-256 on restore, and runs short
native helper pods in `gvisor-checkpoint-system`. Helpers mount only
`/var/lib/kubelet/checkpoints` while uploading or `/var/lib/criu-dumps` while
staging a restore, never the host root.

Kubelet archives reject traversal, links, devices, missing
`checkpoint/checkpoint.img`, oversized data, and digest mismatches. Restore
extracts only the gVisor checkpoint directory and ignores CRI metadata and
rootfs-diff entries. S3 objects are private and server-side encrypted. EBS
snapshots remain encrypted; cross-region copies are optional and require a
destination KMS key policy. Kubernetes RBAC and IAM are both required, so
either layer independently blocks tenant escalation.

## Build and enable

Build the reviewed shim on an x86-64 Docker host:

```powershell
.\scripts\build-gvisor-restore-shim.ps1
.\scripts\build-checkpoint-criu-bundle.ps1
aws s3 cp .\dist\gvisor-restore-shim\gvisor.tar.bz2 `
  s3://YOUR-PRIVATE-BUCKET/platform/gvisor/20260817.0/gvisor-restore-<sha256-prefix>.tar.bz2
aws s3 cp .\dist\checkpoint-criu-bundle\checkpoint-criu-3.16.1-noble-amd64.tar.gz `
  s3://YOUR-PRIVATE-BUCKET/platform/gvisor/20260817.0/checkpoint-criu-3.16.1-noble-amd64.tar.gz
```

Set these values in `terraform/terraform.tfvars`, then apply Terraform:

```hcl
enable_checkpoint_restore            = true
checkpoint_restore_shim_s3_bucket    = "YOUR-PRIVATE-BUCKET"
checkpoint_restore_bundle_s3_key     = "platform/gvisor/20260817.0/gvisor-restore-<sha256-prefix>.tar.bz2"
checkpoint_restore_bundle_sha256     = "GVISOR_BUNDLE_SHA256_FROM_BUILD"
checkpoint_criu_bundle_s3_key        = "platform/gvisor/20260817.0/checkpoint-criu-3.16.1-noble-amd64-<sha256-prefix>.tar.gz"
checkpoint_criu_bundle_sha256        = "BUNDLE_SHA256_FROM_BUILD"
chatgpt_artifact_bucket_name         = "YOUR-CHECKPOINT-BUCKET"
```

The Karpenter node label used for restore compatibility includes the reviewed
full-bundle SHA-256. A checkpoint therefore only schedules onto nodes
bootstrapped with the exact patched runtime that created it, even when several
platform revisions share the same upstream gVisor release.

Do not deploy only the launcher and shim. Current gVisor releases execute the
sandbox through separately installed `gvisor-bin` sidecars, including the
sentry that applies restore policy. Node bootstrap verifies and installs the
complete release bundle atomically and writes its digest marker only after all
binaries are in place. This follows the full-bundle layout described by the
[gVisor installation guide](https://gvisor.dev/docs/user_guide/install/).

Runtime migrations are fail-closed. During a reviewed bundle rollout, add only
the exact old-to-new identity pair to `CHECKPOINT_RUNTIME_MIGRATIONS` in the
controller deployment. The controller records the source and destination
identities on migrated operations; all unlisted runtime transitions remain
rejected. Remove the mapping after old recovery points have expired or been
replaced.

Sandbox process-supervisor versions are immutable for the same reason. Every
new checkpoint records the supervisor version, the script's SHA-256, and a
canonical SHA-256 of restore-sensitive Pod/container fields. Restore compares
these values with the stopped Deployment before downloading the S3 artifact or
provisioning capacity. Any change to container commands, arguments,
environment, security context, resources, or mounts requires a fresh
checkpoint. When supervisor behavior changes, retain the old script under its
published version and assign a new version to newly rendered sandboxes; never
edit a published script in place. Recovery points created before this metadata
was introduced are rejected early. Automatic Spot recovery then uses its
EBS-preserving cold-restart fallback instead of repeatedly staging an artifact
that runsc cannot restore.

New sandboxes use supervisor `v3`; the exact published `v1` and `v2` scripts
remain available for compatible recovery points. Roll out the controller first,
then the MCP app, with both helper-image settings pinned to the same image
digest. Re-rendering a database proxy must retain the newly rendered supervisor
version and digest, rather than overlaying annotations from the previous pod.

Restore staging requests the full sandbox resource footprint, including
sidecars, init containers, GPU resources, and runtime overhead. The restored
pod uses required node affinity so Kubernetes still checks resources and
taints before admitting it. A temporary, operation-specific `NoSchedule` taint
protects the source upload and destination handoff from competing warm-pool
placements; only the matching restored sandbox tolerates it. The singleton
controller removes reservations after each operation and recovers abandoned
reservations on restart. Run this controller as one replica with `Recreate`
strategy until leader election is implemented. Failed restores scale the
sandbox back to zero and retain its verified checkpoint for retry.

A restore compares the sandbox's current pod specification against a digest
recorded with the checkpoint, and refuses a changed specification rather than
restoring a process into an incompatible container. Container environment
values that the application re-mints on every render, such as the short-lived
`SANDBOX_STORAGE_TOKEN`, are excluded from that comparison: the digest records
whether the variable is present, not which token it carries. A restored process
keeps the environment captured in its checkpointed memory and never observes a
newly minted value, so comparing it only made an ordinary re-render between
checkpoint and restore look like tampering. Checkpoints recorded before this
exclusion are still accepted whenever their token has not been re-minted.

runsc and `cuda-checkpoint` pause the sandbox while saving it. A request that
is cancelled part-way never resumes it, and Kubernetes cannot express a paused
container, so the Pod keeps reporting Ready while every command hangs. A failed
checkpoint therefore always returns the sandbox to the state its request asked
for: a stop request completes the stop, which removes the paused container, and
a leave-running request recreates the Pod. The workspace volume is untouched
either way. Recovery failures are reported alongside the original error rather
than replacing it.

A full-GPU sandbox must run on a shape with enough host RAM to hold its dumped
GPU state. The `gpu_node_instance_types` and `gpu_spot_node_instance_types`
defaults therefore start at `2xlarge` and exclude every single-GPU `xlarge`
shape: on `g4dn.xlarge` a 16 GB T4 has only 16 GiB of host RAM to spill into,
and the checkpoint stalls long enough for the kubelet to cancel it. Keep
environment overrides in `terraform.tfvars` aligned with those defaults.

Stopping a sandbox before its upload waits for the kubelet to release the
pod's capacity, not merely for the deletion timestamp: a terminating pod keeps
its requests charged to the node, and the upload helper is pinned with
`nodeName`, so it is admitted by the kubelet rather than the scheduler and has
no placement retry of its own. Pinned helpers additionally retry a small number
of times when the kubelet answers `OutOfmemory` or `OutOfcpu`, which covers
capacity that is still being returned.

Checkpoint-enabled node bootstrap installs the complete checksum-pinned CRIU
3.16.1 dependency bundle from private S3, without waiting for APT mirrors. It
forwards only the portable CPU feature annotation plus
`dev.gvisor.internal.restore.*` and `dev.gvisor.internal.checkpoint.*` to the
gVisor shim. CRIU does not perform the gVisor checkpoint; the custom shim
delegates that operation to `runsc`.

Build and push a new `Dockerfile.chatgpt-app` image. The Dockerfile uses
digest-pinned, matching Chainguard Python builder and shellless runtime stages;
application dependencies and build tools do not enter the final base image.
Require a completed registry vulnerability scan with no critical or high
findings before promotion. Replace both controller image digests and the IRSA
role ARN in `examples/checkpoint_restore_k8s.yaml`, then apply it before rolling
workers. Apply `examples/chatgpt_app_k8s.yaml` after updating its app digest.

When checkpointing is enabled, the app verifies the packaged
`cuda-checkpoint` binary against its pinned SHA-256 and creates an immutable,
content-addressed ConfigMap in each tenant namespace. GPU sandboxes mount that
small binary read-only at `/opt/gvisor-checkpoint`; they do not use an init
container or copy the helper into the persistent workspace. This is required
for full-sandbox restore because an init container would add CRI subcontainers
and transient writable state to the checkpoint. A pre-existing ConfigMap with
the expected name but different content causes tenant provisioning to fail
closed.

## Acceptance test

Use a CPU sandbox with a deterministic in-memory counter. Capture its start
timestamp and counter, call `stop_sandbox`, and poll the returned request until
`Completed`. Confirm the Deployment is scaled to zero, the S3 object metadata
contains the reported SHA-256, and the EBS snapshot is completed. Call
`start_sandbox`, poll the restore operation and sandbox readiness, then confirm
the original timestamp is unchanged and the counter advanced.

Also test these failure cases before production rollout:

- replace or corrupt the S3 object and confirm restore fails closed;
- delete the source Spot node and confirm recovery stages the latest completed
  checkpoint on a compatible node in the EBS volume's availability zone;
- make that availability zone temporarily unschedulable and confirm recovery
  uses another enabled `us-east-1` AZ, creates a replacement EBS volume from
  the regional snapshot, and deletes the old volume only after readiness;
- request restore for another tenant's sandbox and confirm RBAC rejects it;
- restore with a different image, runsc, shim, CPU architecture, or GPU driver
  and confirm the compatibility policy rejects the rollout operationally;
- exhaust Spot capacity and confirm Karpenter schedules the helper and restored
  sandbox on allowed On-Demand capacity.

The latest completed checkpoint defines the recovery point. A Spot interruption
cannot preserve work performed after that checkpoint. Cross-region snapshot
copies do not move a running Karpenter node or EKS cluster; regional recovery
requires a separately provisioned compatible cluster and restoring a PVC from
the copied snapshot before process restore.

### End-to-end recovery check

`scripts/verify_recovery.py` runs the recovery paths against the live cluster.
It drives the real MCP tools as one tenant from a temporary clone of the app
Pod, never a serving replica (pass that
tenant's OAuth `--subject` and `--issuer`). Billing is off for these calls, so
the run needs no compute credit and is not metered. The script creates a
durable sandbox on its own 2 GiB storage and starts a ticker in it. The ticker
appends `pid seq time` to `/workspace/tick.log` twice a second. After each
scenario the script checks:

- the same PID is still writing;
- how long the ticker was frozen;
- that the sandbox moved to another node, except for stop-start.

| Scenario | Fault | Pass condition |
|---|---|---|
| `stop-start` | `stop_sandbox`, then `start_sandbox` | same PID, counter continues |
| `migrate` | source node cordoned, then a `spot-karpenter-disrupted` stop+resume request | new node, same PID |
| `spot` | AWS FIS `send-spot-instance-interruptions` on the sandbox's Spot node | rebalance or warning moves it to a new node with the same PID |
| `terminate` | a live checkpoint, then `ec2 terminate-instances` with no warning | durable restore on a new node with the same PID; memory and workspace rewind to that checkpoint |

```bash
python scripts/verify_recovery.py --subject <sub> --issuer <issuer-url> \
  --scenarios stop-start,migrate,spot,terminate --allow-ec2-faults \
  --checkpoint-bucket <checkpoint-bucket>
```

`spot` and `terminate` need `--allow-ec2-faults`. They refuse a node that
hosts any other sandbox. `spot` creates a temporary FIS role and template and
deletes them afterwards. At the end the script deletes the sandbox, its
storage, its checkpoint requests, its checkpoint EBS snapshots, and (with
`--checkpoint-bucket`) its S3 checkpoints. Pass `--keep` to inspect them
instead.

Reference run on 2026-11-12:

| Scenario | Downtime | Longest freeze |
|---|---|---|
| stop-start | 38s stop + 37s start | 93s (stopped in between) |
| migrate | 56s | 33s |
| spot | about 14s to react | 27s |
| terminate | 3m41s | memory rewound to the checkpoint |

When an instance ends abruptly its kubelet dies with it. The controller
confirms the end state with EC2 `DescribeInstances` (never from NotReady
alone) and adds the `node.kubernetes.io/out-of-service` taint, so the Pod is
force-deleted and its volume detaches immediately. Without the taint the
volume waits out the six-minute force-detach timeout.

## Instant sandbox boundary

Sandboxes labeled `gvisor-sandbox/startup-class=instant` are intentionally
excluded from runtime/EBS checkpoint requests, including periodic, Spot, and
Karpenter-disruption paths. They have no PVC, snapshot helper, or controller
that recreates their Pod. Spot interruption and eviction discard them without
restore. Durable CPU and GPU sandboxes continue to use the process-checkpoint
path described here.

## Production Spot behavior

The checkpoint controller and ChatGPT app run on an EKS Fargate profile, not on
the worker NodePools they manage. A dedicated EventBridge/SQS path delivers both
EC2 rebalance recommendations and two-minute Spot interruption warnings. The
queue has a dead-letter queue and the controller creates deterministic requests,
so duplicate AWS events do not duplicate recovery operations. Karpenter receives
the same AWS events through its own queue and launches replacement capacity in
parallel.

The public MCP Service's load balancer health-checks worker NodePorts, which
kube-proxy forwards to the app's Fargate ENI. The EKS cluster security group
therefore permits TCP/8000 only from the Karpenter node security group. Without
that narrow rule the pod and ClusterIP can be healthy while every load-balancer
target is `OutOfService`, producing a public 503.

Checkpoint-enabled sandboxes carry `karpenter.sh/do-not-disrupt`. On an AWS
interruption event the controller first applies a `NoSchedule` taint to the
source node, captures a final process checkpoint, scales the Deployment to zero,
and first stages the verified image on a compatible node in the EBS volume's
availability zone. EBS volumes are zonal: the original volume is attached only
when replacement capacity lands in that same AZ. If same-AZ capacity does not
arrive within the configured CPU or GPU bound, the controller excludes that AZ
and lets Karpenter evaluate every other AZ backed by the platform's six private
`us-east-1` worker subnets. The three overflow subnets are Karpenter-only and
share the existing NAT route, so enabling all regional AZs does not replace the
stable EKS, Fargate, Aurora, or load-balancer subnet sets or add NAT gateways.
It waits for the final regional EBS snapshot, creates and
statically binds an encrypted replacement volume in the selected AZ, and
atomically switches every stopped consumer of the workspace PVC. The old PVC
and the replacement PV both use `Retain` until the restored sandbox is Ready;
only then is the old PVC removed and the new PV returned to `Delete` lifecycle.

The S3 process checkpoint is staged on node-local storage. A small reservation
pod carrying `karpenter.sh/do-not-disrupt` pins that exact destination while the
snapshot is materialized, preventing consolidation from discarding the staged
memory image. The reservation is removed after success or failure. The source
taint prevents a helper or restored pod from returning to the interrupted node
without using hostname affinity that would block Karpenter provisioning. CPU
NodePools and each GPU NodePool allow both `spot` and `on-demand`. New sandboxes
and restore staging prefer diversified Spot offerings and allow Karpenter to
fall back to On-Demand when compatible Spot capacity is unavailable.
Disruption budgets permit one worker replacement at a time, and GPU pools allow
a temporary second node during recovery.

The interruption taint is not a permanent terminal state. Rebalance
recommendations can leave an EC2 Spot instance running indefinitely, so after
the sandbox and trusted checkpoint helpers leave, the controller deletes the
Karpenter-owned Node. Karpenter's finalizer drains remaining platform pods and
terminates the backing instance. This prevents stale taints from consuming all
otherwise-warm capacity and forcing every later sandbox through a cold node
launch. `CHECKPOINT_SPOT_RETIRE_GRACE_SECONDS` provides a short handoff window.

The same path retires a node whose runtime has wedged. When a sandbox Pod
stays Terminating for `CHECKPOINT_WEDGED_POD_SECONDS` (default 300) past its
grace period - a runsc sandbox that crashed mid-checkpoint once held its
ReadWriteOncePod workspace this way for 18 hours - the controller taints the
node with the interruption taint, checkpoints the other sandboxes off it, and
deletes the Node, so the replacement Pod gets its volume within the NodePool's
`terminationGracePeriod`.

Automatic recovery never leaves a sandbox stopped. A cold restart drops the
old node pin so node-loss recovery cannot rewind the new Pod, and a
`source-node-lost` restore that fails (for example because the workspace
changed after the checkpoint and an open file is gone) falls back to a cold
start on the current workspace. Running processes are lost; files are kept.

For latency-sensitive CPU creation, `gvisor_warm_pool_replicas` maintains a
low-priority cache workload with immutable sandbox images already present. The
warm pod can be preempted by normal sandboxes, and CPU sandbox scheduling only
prefers its node, so placement still falls back to ordinary Karpenter capacity.
Set `gvisor_warm_pool_zone` to the default workspace AZ to avoid a zonal EBS
mismatch on the common path. `gvisor_warm_pool_instance_types` keeps the
latency-sensitive worker on current-generation CPU shapes while the general
NodePool retains broader Spot diversity for cold or overflow capacity.

Both CPU and GPU NodePools must publish `runtime.gvisor.dev/enabled=true`;
the `gvisor` and `gvisor-nvproxy` RuntimeClasses inject that selector. Omitting
it from the GPU pool leaves GPU pods permanently pending even when EC2 capacity
and quota are available.

`CHECKPOINT_SAME_AZ_CPU_TIMEOUT_SECONDS` defaults to 180 seconds and the GPU
equivalent defaults to 600 seconds, reflecting cold NVIDIA bootstrap and image
pull time. These are preference windows, not total restore deadlines. A Spot
warning writes the process image to S3 before stopping, then starts a final
crash-consistent EBS snapshot after the pod is gone. The restore path waits for
that asynchronous snapshot if cross-AZ recovery is necessary.

Periodic recovery points bound loss when AWS cannot deliver a final warning:
ten minutes for CPU and fifteen minutes for GPU by default. The shipped manifest
sets both to `0`, which turns them off: the sandbox is frozen for the whole dump,
so a GPU sandbox would spend roughly 143 seconds of every interval unavailable.
Re-enable them once that freeze is small enough to absorb. The controller also
detects a missing active node and restores the latest durable point. EBS remains
the authoritative workspace and is reattached; S3 checkpoint objects use
version IDs and old versions/snapshots are removed after a replacement is
durable. If process checkpointing fails, Spot recovery restores the newest
durable checkpoint instead, and falls back to a cold container restart with EBS
and tenant S3 preserved only when no verified checkpoint exists or that restore
itself fails. A hard interruption warning seldom leaves time to save the live
sandbox - Karpenter consumes the same interruption event and terminates the
instance about a minute after tainting the node, measured at 52 seconds - so
without this the recovery discarded process state that the newest periodic
recovery point still held.

An EBS snapshot is regional and can create a volume in any AZ in its region;
an EBS volume itself can attach only within its own AZ. A true cross-region
recovery uses `CHECKPOINT_COPY_REGIONS`, a destination KMS key where required,
S3 replication or a copied process object, and a separately provisioned
compatible EKS cluster. It cannot be implemented by attaching the source EBS
volume to a node in another region.

The controller writes a progress heartbeat during reconciliation, AWS event
handling, and every long helper or pod wait. Its Kubernetes liveness probe
restarts the controller if that heartbeat is stale. Requests and helper names
are deterministic, so a restarted controller resumes an existing operation
instead of creating a second checkpoint or restore.

Run the controller with a 1 GiB memory request and 2 GiB limit. On EKS Fargate
that request currently selects a 2 GiB task after platform overhead; a smaller
request was insufficient during archive-heavy reconciliation. After a restored
pod becomes Ready, the controller updates the Deployment's active-node
annotation before completing the request. Missing-node reconciliation therefore
cannot mistake the old source node for the live destination and launch a
duplicate restore.

The Ubuntu worker bootstrap detects the Canonical EKS snap unit with
`systemctl cat snap.kubelet-eks.daemon.service` before falling back to the
standard `kubelet.service`. Avoid probing `systemctl list-unit-files` through a
short-circuiting pipeline under `pipefail`: SIGPIPE can select the wrong unit
and abort bootstrap before the NVIDIA integration service is enabled.

This design minimizes visible interruption but does not promise zero downtime.
An interactive connection or command in progress can disconnect, and commands
that may have produced side effects are never automatically replayed. Clients
wait through scheduling/recovery before dispatching a new command and reconnect
after the sandbox becomes Ready.

GPU process restore uses the gVisor release's NVIDIA `cuda-checkpoint`
integration. The helper binary and application image are commit- and
SHA-256-pinned, and the node's runsc, shim, architecture, GPU class, and NVIDIA
driver must remain compatible. New GPU recovery points record the extended GPU
resource, Karpenter GPU-family selector, GPU product label, and exact NVIDIA
driver version. Restore stages only after the destination device plugin
advertises that GPU resource and rejects a mismatch before starting runsc.
CUDA processes are checkpointed sequentially to avoid concurrent VRAM-to-host
copies exhausting node memory and to support NVIDIA's multi-process job flow.
CUDA workloads using Unified Virtual Memory or
CUDA IPC shareable memory cannot be checkpointed by NVIDIA's current helper;
those workloads take the safe cold-restart path. Maintain enough host RAM to
hold GPU state during checkpointing, which is why very small full-GPU instance
shapes are excluded from the internal allowlist.

`CHECKPOINT_CPU_TIMEOUT_SECONDS` defaults to 180 seconds and
`CHECKPOINT_GPU_TIMEOUT_SECONDS` defaults to 900 seconds. The controller keeps
the kubelet's `timeout` query parameter aligned with this operation deadline;
changing only the HTTP read timeout leaves the CRI default (normally 120
seconds) in effect and cancels large GPU/rootfs checkpoints prematurely. The
HTTP timeout includes a bounded 10-second response margin. The controller keeps
its liveness heartbeat fresh while the kubelet/runsc request is blocked.

Not every proactive migration shares a deadline. `CHECKPOINT_SPOT_TIMEOUT_SECONDS`
(75 seconds by default) applies only to EC2's two-minute Spot *interruption
warning*. A *rebalance recommendation* is advisory - EC2 need not terminate the
instance at all - and a Karpenter drain holds the Node until it is empty, so both
use the ordinary CPU/GPU budgets above. Capping those at the emergency budget cut
a GPU sandbox off mid-dump and cold-restarted it, discarding the very process
state the early warning exists to preserve.

A GPU sandbox stays frozen for the whole dump, and the freeze is dominated by
fixed cost rather than GPU state: the runtime diffs the entire container rootfs
while the sandbox is paused, so a ~9.6 GB CUDA image costs roughly 143 seconds
of freeze even when the resulting diff is a few megabytes. That does not fit
the 120-second interruption window, and an attempt that cannot finish freezes
the sandbox and still loses it. The controller therefore declines a live GPU
dump on an interruption warning and recovers the workspace with a cold restart
instead. Set `CHECKPOINT_SPOT_GPU_LIVE_CHECKPOINT=true` to re-enable the live
attempt once the dump fits the window.

Periodic requests revalidate Deployment scale, Pod UID, node assignment,
readiness, and the running sandbox container immediately before calling the
kubelet; a stale request for a stopped/replaced Pod is completed as skipped
instead of invoking runsc against a stopped container.

The implementation follows gVisor's documented lifecycle: checkpoint the
running sandbox with `runsc checkpoint`, create a new container with the same
top-level `runsc` configuration, and invoke `runsc restore`. GPU checkpointing
passes the pinned `cuda-checkpoint` helper only while saving; its configuration
is embedded in the checkpoint and restore needs no separate CUDA flag. The
pinned patch permits `Process.OOMScoreAdj` to change because Kubernetes derives
that value from destination-node capacity during cross-node restore; all other
process fields remain subject to gVisor's strict compatibility validation. See
the [gVisor checkpoint/restore guide](https://gvisor.dev/docs/user_guide/checkpoint_restore/).

Checkpoints capture the running gVisor sandbox process, including its restore
validator. A checkpoint created before the pinned OOM-score compatibility fix
cannot be made cross-node compatible merely by upgrading `runsc` on the
destination. Drain or cold-restart existing GPU sandboxes after a gVisor
runtime upgrade and create a fresh checkpoint before relying on migration.

Set both the EC2 On-Demand and Spot G/VT vCPU quotas high enough for the largest
active GPU node plus a replacement node. For example, a 32-vCPU source needs at
least 64 vCPUs of temporary quota for seamless same-size surge. A lower quota
can prevent fallback even when EC2 has capacity. Each public GPU class includes
several compatible single-GPU sizes so Karpenter can try multiple capacity
pools, but it cannot bypass account quotas.

GPU environment images are often several gigabytes. A cold node must bootstrap
the NVIDIA stack and pull that image before restore, so image transfer can
dominate recovery time. Keep production images small and pinned by digest, or
maintain deliberately sized warm capacity with the approved images pre-pulled.
Warm capacity trades additional cost for a substantially shorter recovery-time
objective; checkpointing alone does not remove image-pull latency.

Monitor queue age and DLQ depth, failed `SandboxCheckpoint` resources, controller
errors, Karpenter interruption metrics, restore duration, and recovery-point
age. Exercise CPU and every public GPU class with AWS Fault Injection Service
before a release and after changing EKS, gVisor, containerd, the CUDA helper, or
the NVIDIA driver.
