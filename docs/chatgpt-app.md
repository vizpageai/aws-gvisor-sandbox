# ATL Sandbox ChatGPT App

This project includes a headless ChatGPT App implemented as a streamable-HTTP
MCP server. It lets ChatGPT create a tenant-scoped sandbox, run generated code,
and retain artifacts in EBS or S3 rather than relying on ChatGPT's built-in
execution environment.

For tenant-scoped Kubernetes-style scheduling without Kubernetes access, see the
[virtual sandbox control plane](virtual-control-plane.md).

The app does not disable or replace OpenAI's internal tools globally. When a
conversation enables this app, its tool descriptions tell ChatGPT to use ATL
Sandbox for code execution and persistent artifacts.

## Product dashboard

The same service hosts the ATL Sandbox product landing page at
`https://atl.vizpageai.com/` and an authenticated dashboard at
`https://atl.vizpageai.com/dashboard`. Browser sign-in uses the existing Cognito public
client with Authorization Code and PKCE. Access tokens are kept in encrypted,
`HttpOnly`, `Secure`, `SameSite=Lax` cookies and are verified by the same JWT
verifier used by MCP before every dashboard API request.

The dashboard lists only sandboxes and EBS claims derived from the authenticated
tenant identity. It can browse and preview bounded UTF-8 objects in the user's
S3 home prefix. EBS content is read through a running tenant-owned sandbox, so
the dashboard never mounts a volume independently or receives Kubernetes or AWS
credentials. The Subscription tab displays the authenticated account's plan,
subscription status, billing period, metered compute usage, and remaining
included and purchased credit. It creates Checkout and customer-portal sessions
from server-controlled Stripe IDs. Billing POST routes require both the
encrypted session cookie and an exact same-origin JSON request; the browser
cannot supply tenant, customer, or price IDs. Configure `GVISOR_APP_COGNITO_DOMAIN`,
`GVISOR_APP_COGNITO_CLIENT_ID`, `GVISOR_APP_DASHBOARD_CALLBACK_URL`, and a
separate random `GVISOR_APP_DASHBOARD_SESSION_SECRET` of at least 32 bytes.

## Security model

- OAuth `issuer + subject` is hashed into a DynamoDB registry key. Registration
  assigns a collision-resistant random tenant ID without storing the raw OIDC
  subject or issuer.
- Each registered user gets a dedicated namespace with resource quotas,
  container limits, Pod Security labels, default-deny ingress, restricted
  egress, and a default encrypted EBS claim using `ReadWriteOncePod`.
- Kubernetes resource names and S3 prefixes are derived server-side; callers
  cannot supply another tenant's identifiers.
- CPU execution uses `RuntimeClass/gvisor`. The separate GPU creation tool
  requests exactly one NVIDIA device and uses `RuntimeClass/gvisor-nvproxy`.
- Durable sandboxes attach their default EBS claim at `/workspace` unless a
  named user volume is selected. `ReadWriteOncePod` intentionally permits only
  one running sandbox per volume; use named volumes for concurrent durable
  sandboxes. Instant sandboxes use no PVC.
- Every user also gets `s3://<bucket>/users/<tenant>/home`. S3 credentials stay
  out of untrusted workloads. A per-sandbox HMAC token grants gateway access to
  that user home and the sandbox artifact prefix only.
- Deleting compute retains user storage. Named EBS deletion is a separate
  destructive tool requiring exact confirmation; default EBS and S3 deletion
  are not exposed.
- Command execution accepts argv rather than a shell string. Python source,
  output, time, EBS size, and text artifact sizes are bounded.
- Interactive commands run in tenant-local tmux PTYs. The MCP service performs
  bounded attach/read/write operations, so MCP restarts do not own or sever the
  terminal process. Each sandbox is limited to four sessions by default.
- Codex uses device-code login and an EBS-backed `CODEX_HOME`. MCP file and S3
  artifact tools explicitly reject `.codex/auth.json`, preventing credential
  export through those interfaces.
- Sandbox images are restricted by `GVISOR_APP_ALLOWED_IMAGES`; production
  deployments should list only reviewed, digest-pinned images.
- GPU images use the separate `GVISOR_APP_ALLOWED_GPU_IMAGES` allowlist. GPU
  sandboxes default to a two-hour compute TTL and still require explicit stop
  or deletion to release their GPU allocation immediately.
- Every synchronous SDK operation runs outside the MCP event loop, so a long
  command cannot prevent health checks or other users' tool calls. Create and
  start return promptly; poll `get_sandbox` until ready. Durable stop is
  asynchronous when process checkpointing is enabled. Instant stop simply
  deletes the disposable Pod.

For mutually hostile tenants, deploy separate AWS accounts or clusters. gVisor
reduces kernel attack surface but is not an absolute security boundary.

### Instant workspaces

`create_sandbox` accepts `startup_class="instant"`. This path does not create
or attach a PVC: `/workspace` is a size-limited Kubernetes `emptyDir` on
storage already attached to the warm gVisor node. The existing `durable` class
remains the default and retains encrypted EBS behavior.

Instant Pods are deliberately ownerless and use `restartPolicy: Never` rather
than a one-replica Deployment. CPU instant Pods are pinned to On-Demand capacity.
The 3 GiB L4 instant profile uses its dedicated G6f NodePool, which prefers Spot
and falls back to On-Demand. Kubernetes cannot recreate an instant session after
eviction or node failure. Stopping and
explicitly starting a tenant-local instant sandbox creates a new empty Pod. A
stopped tenant-neutral sandbox must be deleted and created again so it receives
a fresh one-time-use pool slot. In both cases `/workspace`, processes,
installed packages, and open connections are discarded.

The normal credential-free S3 gateway variables are still injected with a
signed, expiring, sandbox-prefix-scoped capability. Code can
explicitly persist selected files through `SANDBOX_STORAGE_ENDPOINT` and
`SANDBOX_STORAGE_TOKEN`. Nothing automatically copies `/workspace` to S3.
Choose `durable` when automatic disk persistence, EBS, or process checkpointing
is required.

### Hybrid instant warm pool

Reviewed common profiles (`python` and `node`, restricted, 2 GiB memory and a
4 GiB workspace) use a shared tenant-neutral pool in the dedicated
`gvisor-instant-pool` namespace. The optional 3 GiB fractional L4 profile uses
the same tenant-neutral claim protocol but has a distinct GPU pool key and
one ready restricted G6f slot. The separate developer G6f pool remains disabled
by default. Other profiles retain the tenant-local pool fallback.
Durable EBS, Codex, full-GPU, and checkpointable sandboxes never use the neutral
pool.

Before claim, a neutral Pod has default-deny networking and contains no tenant
label, S3 capability, environment, database certificate, AWS credential, EBS
volume, or Kubernetes credential. The supervisor accepts no user command
because no logical Deployment exists. Claim uses the Pod resource version for
optimistic concurrency, attaches the authenticated tenant labels, acquires an
expiring DynamoDB quota lease, and then loads the tenant database client
certificate over exec stdin into sidecar-only tmpfs. Certificate bytes never
appear in exec command arguments or the sandbox container. Only after that
does activation install the expiring S3 capability and create the logical
Deployment record. A claimed Pod is destroyed after use and is never assigned
to another tenant.

The claimed-Pod NetworkPolicy permits DNS, the storage gateway, the internet
excluding private/link-local networks, and the database-gateway namespace.
The shared PgBouncer additionally requires a tenant certificate and derives the
PostgreSQL role from that certificate's CN. PostgreSQL database grants and the
per-database authentication lookup reject cross-tenant database selection, so
labels or client-supplied connection fields cannot select another tenant.

`GVISOR_APP_NEUTRAL_POOL_SIZE` controls ready slots per enabled exact profile;
the production manifest uses one ready Python slot, one ready Node slot, and
one ready Blender slot. The Blender slot uses the restricted profile, 2 GiB of
memory, and a 4 GiB disposable workspace; requests must use that exact profile
to receive the warm-start path.
Only eligible instant sandboxes can claim them; durable/EBS,
developer-profile, checkpointable, and GPU sandboxes do not use this pool. The
control plane continuously reconciles missing slots after a claim or node
failure. Idle neutral slots remain voluntarily evictable so Karpenter can
consolidate underused nodes. Unclaimed slots rotate after 15 minutes. Set
`GVISOR_APP_NEUTRAL_POOL_ENABLED=false` to return entirely to tenant-local
pooling. Keep `GVISOR_APP_INSTANT_WARM_POOL_PER_TENANT=0` in the shared-pool
deployment so registered users do not each incur an idle warm Pod.

The Karpenter warm-cache Pod has a negative priority and reserves real CPU and
memory on on-demand capacity. A sandbox preempts it immediately; its Pending
replacement causes Karpenter to restore headroom in the background. Its small
image-cache containers remain alongside the reservation so reviewed images are
already present on the warm node.

## Install and run locally

```powershell
python -m pip install -e ".[chatgpt-app]"
$env:GVISOR_APP_RESOURCE_URL = "http://127.0.0.1:8000"
$env:GVISOR_APP_DEV_TOKEN = "replace-with-a-long-random-development-token"
$env:GVISOR_APP_STORAGE_CLASS = "gvisor-gp3-encrypted"
$env:GVISOR_APP_S3_BUCKET = "your-sandbox-bucket"
$env:GVISOR_APP_USER_TABLE = "gvisor-chatgpt-users"
$env:GVISOR_APP_STORAGE_SIGNING_SECRET = "replace-with-at-least-32-random-bytes"
gvisor-chatgpt-app
```

The MCP URL is `http://127.0.0.1:8000/mcp`. Use MCP Inspector for local tool
testing. ChatGPT needs a public HTTPS URL or Secure MCP Tunnel in developer
mode; localhost is not directly reachable from ChatGPT.

## Production authentication

Configure an established OAuth 2.1/OIDC provider. The resource server validates
the JWT signature, issuer, audience, lifetime, and scopes on every request.

```text
GVISOR_APP_RESOURCE_URL=https://atl.vizpageai.com/mcp
GVISOR_APP_OAUTH_ISSUER=https://cognito-idp.us-east-1.amazonaws.com/us-east-1_hT4ArhIzL
GVISOR_APP_OAUTH_AUDIENCE=https://atl.vizpageai.com/mcp
GVISOR_APP_READ_SCOPE=https://atl.vizpageai.com/mcp/read
GVISOR_APP_WRITE_SCOPE=https://atl.vizpageai.com/mcp/write
```

Configure scopes `sandbox:read` and `sandbox:write`, and ensure the provider
supports the MCP OAuth resource indicator and PKCE requirements. Do not use
`GVISOR_APP_DEV_TOKEN` in production.

Providers such as Amazon Cognito namespace custom scopes with the resource
server identifier. Set `GVISOR_APP_READ_SCOPE` and `GVISOR_APP_WRITE_SCOPE` to
the exact strings placed in access tokens, for example
`https://atl.vizpageai.com/mcp/read` and `/mcp/write`.

## Deploy

Build and push the included container image, pin its ECR digest in
`examples/chatgpt_app_k8s.yaml`, and apply it:

```bash
docker build -f Dockerfile.chatgpt-app -t YOUR_REGISTRY/gvisor-chatgpt-app:0.8.0 .
docker push YOUR_REGISTRY/gvisor-chatgpt-app:0.8.0
kubectl apply -f examples/encrypted_gp3_storageclass.yaml
kubectl apply -f examples/chatgpt_app_k8s.yaml
```

The included service terminates HTTPS on a shared load balancer. The canonical
MCP/OAuth, website, and dashboard host is `atl.vizpageai.com`. The existing
`sandbox.vizpageai.com` hostname remains a temporary routing compatibility
alias for previously installed clients.
Both hostnames route to the same application through separate validated TLS
certificates.
The Cloudflare CNAME should be DNS-only so ACM remains the TLS endpoint.

Enable `enable_chatgpt_multi_tenancy`, apply `terraform/chatgpt-tenancy.tf`, and
set `GVISOR_APP_USER_TABLE` to its output. The MCP controller creates and
reconciles tenant namespaces, so its ClusterRole is intentionally privileged;
do not reuse its service account in sandbox pods. Attach an IRSA role limited
to the registry table and configured artifact/site buckets. Sandbox pods have
service-account token automount disabled and receive no AWS credentials.

To provision one isolated Aurora PostgreSQL Serverless v2 database per registered tenant, follow
[`tenant-databases.md`](tenant-databases.md). Database provisioning reuses the same opaque tenant ID as Kubernetes,
EBS, S3, and checkpoints; no user-supplied tenant identifier is trusted.

Production uses the `gvisor-gp3-encrypted` EBS CSI StorageClass. This is required
for Codex because its refreshable login cache lives under `/workspace/.codex`.
Existing unencrypted PVCs are not converted automatically. Registration creates
the user's `storage-default` claim on the encrypted class; named claims are
created with `create_persistent_storage`. Set `GVISOR_APP_SANDBOX_SERVICE_ACCOUNT` only
when a dedicated workload service account exists; generated-code pods do not
need Kubernetes or S3 credentials.

Create the production signing secret independently of the manifest:

```bash
kubectl create secret generic gvisor-chatgpt-app-secrets \
  --from-literal=storage-signing-secret="$(openssl rand -hex 32)"
```

## S3 storage and static websites

ChatGPT can use `write_object_storage_text`, `list_object_storage`, and
`read_object_storage_text` without first creating a sandbox. It can write sandbox
artifacts directly with `write_object_text_artifact`, copy a
workspace file with `save_workspace_file_to_object_storage`, list/read stored artifacts,
and return a stored file to ChatGPT with `download_object_artifact`.
`save_workspace_file_to_object_storage` now returns a temporary download reference in
the upload response, so older clients do not need a second tool call. Prefer
`download_workspace_artifact` when the file is still in `/workspace`: it accepts
either `result.png` or `/workspace/result.png`, copies the file into the tenant's
object prefix, and returns the download reference in one operation. Both download
tools, as well as the save tool, return a short-lived, read-only S3 URL for exactly
one tenant-scoped object as plain MCP text. ChatGPT should give that clickable link
to the user instead of attempting connector-side attachment conversion. Private
developer deployments can also expose
the lower-level `create_private_object_url` tool. A private URL signs only one
object, so a private HTML preview should inline its CSS, JavaScript, and images.
Multi-file sites should be explicitly published through CloudFront.

Every newly created sandbox receives these variables automatically:

- `SANDBOX_STORAGE_ENDPOINT` accesses the user's private home through the
  internal gateway.
- `SANDBOX_ARTIFACT_STORAGE_ENDPOINT` identifies the sandbox-specific artifact
  area.
- `SANDBOX_STORAGE_TOKEN` authorizes only that sandbox prefix.

The gateway supports bounded `PUT`, `GET`, `HEAD`, and listing without putting
AWS credentials in generated-code containers. For example:

```bash
curl -fsS -X PUT \
  -H "Authorization: Bearer $SANDBOX_STORAGE_TOKEN" \
  -H "Content-Type: text/html" \
  --data-binary @/workspace/site/index.html \
  "$SANDBOX_STORAGE_ENDPOINT/site/index.html"

curl -fsS \
  -H "Authorization: Bearer $SANDBOX_STORAGE_TOKEN" \
  "$SANDBOX_STORAGE_ENDPOINT?prefix=site/"
```

Use `attach_sandbox_object_storage` once for a sandbox created before this feature;
a running sandbox restarts to receive the variables. This is S3 object access,
not a POSIX filesystem mount.

`publish_static_website` requires `index.html` under the selected source
prefix. It creates an immutable release in a dedicated private origin bucket
and returns an HTTPS CloudFront URL ending in `/index.html`. The origin bucket
keeps public access blocked; only CloudFront OAC can read published objects.
Keep this distribution on a domain separate from OAuth and the MCP service,
because its pages contain user-generated active content.

Enable the Terraform resources with:

```text
enable_chatgpt_static_sites   = true
chatgpt_artifact_bucket_name = "your-private-chatgpt-artifact-bucket"
chatgpt_app_iam_role_name    = "gvisor-chatgpt-app"
```

Pass Terraform outputs into `GVISOR_APP_PUBLIC_SITE_BUCKET` and
`GVISOR_APP_CLOUDFRONT_DOMAIN`.

## Optional public sandbox applications

The library defaults the public-app module off, but the production manifest in
this repository explicitly enables temporary previews, production copies, and
scaling. Keep all four values in the deployed manifest so a later rollout does
not silently remove these MCP tools:

```text
GVISOR_APP_PUBLIC_APPS_ENABLED=true
GVISOR_APP_PUBLIC_APP_PREVIEWS_ENABLED=true
GVISOR_APP_PUBLIC_APP_DEPLOYMENTS_ENABLED=true
GVISOR_APP_PUBLIC_APP_SCALING_ENABLED=true
```

When enabled, `expose_sandbox_app` creates a temporary HTTPS route to one port
of an existing running sandbox. It creates only a private ClusterIP Service, an
ALB Ingress-group rule, and a port-scoped NetworkPolicy. The preview expires
automatically and disabling it does not stop or modify the sandbox.

`deploy_sandbox_app` is intentionally different: it runs an optional build in
the durable development sandbox, validates and stores an immutable workspace
archive in the tenant's S3 home, and creates a separate restricted production
deployment. Production replicas never use EBS: each replica receives a bounded
ephemeral workspace, verifies and extracts the same SHA-256-addressed S3
release at startup, and starts the declared command. The development sandbox
remains unchanged. Deleting the deployment removes its route and compute while
retaining the immutable S3 release for audit or rollback.

When the independent scaling switch is enabled, `scale_deployed_app` changes
the replica count without exposing Kubernetes. One ClusterIP Service balances
across all ready replicas, readiness probes keep starting replicas out of
traffic, replicas are preferentially spread across nodes and availability
zones, and Karpenter supplies node capacity. Replica counts are bounded by both
`GVISOR_APP_PUBLIC_APP_MAX_REPLICAS` and the user's plan-wide concurrent compute
limit. Every running replica consumes compute credit. Application state must
remain in PostgreSQL or S3 because replica filesystems are disposable.

Configure the shared ALB before enabling either subfeature:

```text
GVISOR_APP_PUBLIC_APP_DOMAIN=apps.vizpageai.com
GVISOR_APP_PUBLIC_APP_ALB_GROUP=gvisor-public
GVISOR_APP_PUBLIC_APP_CERTIFICATE_ARN=arn:aws:acm:us-east-1:...:certificate/...
GVISOR_APP_PUBLIC_APP_INGRESS_CIDRS=<comma-separated ALB subnet CIDRs>
```

The ALB source CIDRs must be explicit. Do not use `0.0.0.0/0`; the sandbox Pod
has no public IP and accepts its exposed port only from those ALB subnets. The
controller checks health over loopback from inside the owned sandbox instead
of opening an additional controller-to-tenant network path. Create one wildcard DNS record from
`*.apps.vizpageai.com` to the existing ALB. The master switch removes all MCP
tools when false, while existing sandbox creation and networking remain
unchanged.

Disable new operations first, then remove any previously created public routes:

```bash
kubectl delete ingress,service,networkpolicy -A \
  -l app.kubernetes.io/managed-by=gvisor-chatgpt-app,sandbox.gvisor.dev/public-app
```

This rollback does not delete development sandboxes. Production copies should
normally be removed first with `delete_deployed_app` so their compute is also
deleted.

## Asynchronous instant jobs

`SandboxSchedule` exec actions can start a stopped sandbox, execute a bounded
command in the background, and stop it afterward. Set `startupPolicy` to
`start-if-stopped` and `shutdownPolicy` to `stop-after-run`. For an instant
sandbox, infrastructure failures are retried in a newly created disposable Pod;
ordinary nonzero command exits and command timeouts are not replayed because the
command may have already produced external side effects. `maxAttempts` defaults
to 3 for scheduled exec actions and is operator-capped by
`GVISOR_APP_MAX_JOB_ATTEMPTS` (default 5). Retry backoff is exponential from
`retryBackoffSeconds` and capped at 300 seconds.

Each command receives `SANDBOX_JOB_ID` and `SANDBOX_JOB_ATTEMPT`. Execution is
at least once, so applications should use the job ID as an idempotency key and
write durable progress to tenant S3 or PostgreSQL. The instant `emptyDir`
workspace is deliberately discarded between attempts.

For immediate work, `submit_sandbox_job` creates a one-shot `SandboxJob`
against an existing instant sandbox definition. Submission returns after the
job is durably queued; the existing automation worker starts it asynchronously,
and the job is removed from the due index after success, application failure,
cancellation, or exhausted infrastructure retries. Use `list_sandbox_jobs` for
the retained job phase and `list_automation_runs`/`get_automation_run` for each
run's output. Jobs and run history expire through DynamoDB TTL after the
configured retention period.

Set `GVISOR_APP_INSTANT_SPOT_ENABLED=true` to leave instant capacity type
unconstrained. The mixed Karpenter NodePools then prefer Spot and fall back to
On-Demand when no suitable Spot offering is available. Set it to `false` to add
a hard `karpenter.sh/capacity-type=on-demand` selector to CPU and fractional-GPU
instant Pods and warm-pool members.

## GPU sandboxes

Set `GVISOR_APP_GPU_ENABLED=true` to expose GPU discovery and creation. Call
`list_gpu_types` to see public GPU model and memory, then
pass its `type` to `create_gpu_sandbox`. The service maps that capability to a
private Karpenter instance family; EC2 instance types are never returned to the
user. Family-based scheduling lets Karpenter diversify across compatible sizes,
Availability Zones, Spot, and On-Demand capacity. Requestable classes are T4
16 GB, A10G 24 GB, full L4 24 GB, RTX PRO 4500 Blackwell
32 GB, and RTX PRO 6000 Blackwell 96 GB. Only the single-GPU G7 and G7e sizes
are admitted to the full-GPU NodePool.

The `l4-3gb` capability uses AWS G6f with GRID 19.5 and the reviewed patched
gVisor `release-20260831.0` bundle described below. Live validation runs
NVIDIA's `vectorAdd` sample through `gvisor-nvproxy` on an L4-3Q slice. Never
use a native `runc` fallback for untrusted code. The implementation uses a
separate G6f NodePool, a disposable
`emptyDir`, and no checkpointing so it can be revalidated without redesign.

G6f nodes must use a pre-baked AMI. Run `scripts/build-g6f-ami.ps1` with the
pinned gVisor bundle, containerd digest, subnet, node instance profile, and
the digest-pinned GPU/database images. Set the resulting AMI ID as
`g6f_prebaked_ami_id` before enabling the pool. Terraform rejects an enabled
G6f pool without this AMI: installing kernel headers, GRID, gVisor, and the
9.6 GB CUDA image while a user waits adds minutes and makes Spot bootstrap
unreliable. Node user data now only verifies the immutable image, loads the
driver, joins EKS, and starts the host-integration service; it never installs
packages or reboots.

The MCP service maintains separate tenant-neutral `restricted` and `developer`
G6f warm Pods when `GVISOR_APP_INSTANT_GPU_DEVELOPER_POOL_SIZE` is nonzero. The
profiles cannot share a slot because Linux capabilities are immutable Pod
security context. A claim
atomically adds the authenticated tenant identity, tenant-scoped S3 gateway
token/endpoints, and passwordless mTLS database sidecar before activation.
The normal virtual scheduler/controller addresses the claimed GPU sandbox by
the same stable sandbox name used by CPU sandboxes. Users receive no AWS,
database, or Kubernetes credentials. Increase the pool size only after
measuring utilization because every ready slot consumes a billable G6f GPU.

The create call returns while Kubernetes and Karpenter continue in the
background. Poll `get_sandbox` until `ready` is `true`, use `run_python` or
`run_command`, then stop it promptly to release the billable GPU node while
preserving EBS and S3 data. GPU status responses expose the selected public
type and memory but omit internal node selectors and instance types.

Experimental instant request (staging validation only):

```text
Create GPU sandbox gpu-fast using l4-3gb, startup_class instant, and
security_profile developer. Wait until it is ready, run apt-get update, and run
nvidia-smi. I understand installed packages, workspace data, and process state
are discarded when the sandbox stops or its Spot node is interrupted.
```

The fractional L4 pool pins AWS-supported GRID 19.5 and a reviewed gVisor
`20260831.0` build containing `patches/gvisor-20260831-nvproxy-vgpu.patch`.
Build it with `scripts/build-gvisor-vgpu.ps1`, upload the resulting
`gvisor.tar.bz2` to the configured private platform-artifact prefix, and pin
its exact object key and SHA-256 with the `g6f_nvproxy_bundle_*` variables. The
complete bundle is required because runsc, the containerd shim, and split
sidecars all embed runtime code and must come from the same reviewed tree. The
patch proxies the GRID-only vGPU RM class while scrubbing the driver's host
debug-buffer pointer before returning data to an untrusted sandbox.

Example ChatGPT request:

```text
List the available GPU types. Create GPU sandbox gpu-test using l4-24gb, verify
that its runtime is gvisor-nvproxy, run PyTorch to print the CUDA device name
and multiply two CUDA matrices, then stop the sandbox while retaining storage.
```

## Curated language environments

Do not allow arbitrary Docker Hub repositories. Build the included curated
images into private ECR and add only their immutable digests to the MCP image
allowlists:

- `Dockerfile.sandbox-polyglot`: Python 3.12/pip, C/C++ via GCC/G++, Rust
  1.91/Cargo, and Node.js 24/npm.
- `Dockerfile.sandbox-cuda-devel`: the same language toolchains plus PyTorch,
  CUDA 12.8 development libraries, and `nvcc`; use only with
  `create_gpu_sandbox` and gVisor nvproxy.
- `Dockerfile.sandbox-codex`: Node.js, a version-pinned official Codex CLI,
  tmux, Git, OpenSSH client, curl, jq, and ripgrep. It remains a separate image
  rather than replacing the language-specific Docker Hub environments.

The production GPU tool defaults to the digest-pinned private ECR build of
`Dockerfile.sandbox-cuda-devel`, so CUDA source can be compiled with `nvcc`
without installing a compiler into each sandbox.

The production `create_sandbox` tool uses administrator-reviewed, digest-pinned
images. Call `list_sandbox_environments`, then select `python`, `node`, `cpp`,
`rust`, or `blender`; only the selected image is pulled for that sandbox. GPU
sandboxes accept the advertised `cuda` and `blender-gpu` aliases separately.
Arbitrary registry references remain rejected. The private polyglot build is
not in the production CPU allowlist.

The `blender` environment reserves one vCPU by default (override with
`GVISOR_APP_BLENDER_CPU_REQUEST`). It is intended for headless modeling,
imports/exports, Workbench renders, and Cycles CPU renders. Eevee depends on a
graphics context and is not an efficient CPU-only headless render path. Use
`blender-gpu` with Cycles CUDA for GPU rendering. Long animations should run as
an asynchronous scheduled job or terminal command and write frames to the
workspace or object storage instead of waiting in one MCP command response.
The curated Blender image includes the external `ffmpeg` encoder because the
upstream Blender build renders PNG sequences but does not enable Blender's
native FFmpeg output. Render lossless numbered PNG frames first, then encode
them with `ffmpeg`; upload the MP4 to ATL object storage before deleting an
instant sandbox.

CPU sandboxes default to the `restricted` security profile, which drops every
Linux capability. Select `developer` only when runtime system-package installation
is required. It restores `CHOWN`, `DAC_OVERRIDE`, `FOWNER`, `FSETID`, `SETGID`,
`SETUID`, and `SETFCAP` inside gVisor while retaining `allowPrivilegeEscalation: false`.
Packages installed into the container root filesystem are lost when the pod is recreated;
use a reviewed image or the EBS workspace for persistent dependencies.

All curated Dockerfiles pin their upstream image indexes by SHA-256 digest. The final
ECR images must also be referenced by digest in `GVISOR_APP_ALLOWED_IMAGES`
and the dedicated GPU/Codex allowlists. Language package installations made in
the container layer are ephemeral; install project dependencies under
`/workspace` when they must survive a stop/start cycle.

## Interactive Codex sessions

The production flow does not keep a Kubernetes exec WebSocket in MCP server
memory. Instead, tmux owns the PTY inside the user's sandbox. This permits
interactive input, control keys, resizing, full-screen applications, and
reattachment after an MCP rollout. Sessions end when the sandbox pod is stopped;
the workspace and Codex login cache remain on encrypted EBS.

Recommended ChatGPT workflow:

1. Call `create_codex_sandbox` with the default `restricted` profile, or choose
   `developer` only if Codex needs `apt-get`.
2. Poll `get_sandbox` until `ready` is true.
3. Call `start_codex_device_login`. It runs `codex login --device-auth` in a PTY
   and returns the official browser URL and one-time code.
4. The user opens the URL and completes the browser flow. ChatGPT must never ask
   for an API key, access token, or `auth.json` content.
5. Call `read_terminal_session` until login completes, then
   `get_codex_login_status`.
6. Call `start_codex_session`, followed by `write_terminal_session` and
   `read_terminal_session`. Use `resize_terminal_session` for full-screen UI and
   `close_terminal_session` when finished.

Terminal names are tenant-local and validated. Text input is limited to 64 KiB
per call, output is bounded, control keys are allowlisted, terminal count is
limited by `GVISOR_APP_MAX_TERMINALS`, and the sandbox TTL remains the ultimate
session lifetime. The design deliberately exposes no public SSH port and accepts
no shared OpenAI credential at the MCP boundary.

## Connect from ChatGPT

1. In ChatGPT, open **Settings → Security and login** and enable developer mode.
2. Open ChatGPT Plugins and add a connection.
3. Enter `https://atl.vizpageai.com/mcp`.
4. Complete OAuth linking and review the discovered tools.
5. Enable the app in a new conversation and ask: “Create sandbox `analysis`,
   run this Python code in ATL Sandbox, and save the output under
   `/workspace/results/`.”

Refresh the connection after changing tool schemas or metadata.
