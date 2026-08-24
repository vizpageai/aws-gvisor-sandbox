# ChatGPT App for AWS gVisor sandboxes

This project includes a headless ChatGPT App implemented as a streamable-HTTP
MCP server. It lets ChatGPT create a tenant-scoped sandbox, run generated code,
and retain artifacts in EBS or S3 rather than relying on ChatGPT's built-in
execution environment.

The app does not disable or replace OpenAI's internal tools globally. When a
conversation enables this app, its tool descriptions tell ChatGPT to use the
AWS gVisor tools for code execution and persistent artifacts.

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
- A user's sandboxes attach their default EBS claim at `/workspace` unless a
  named user volume is selected. `ReadWriteOncePod` intentionally permits only
  one running sandbox per volume; use named volumes for concurrent sandboxes.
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
  command cannot prevent health checks or other users' tool calls. Create,
  start, and stop are asynchronous lifecycle requests: poll `get_sandbox`
  until the returned state reaches the requested condition.

For mutually hostile tenants, deploy separate AWS accounts or clusters. gVisor
reduces kernel attack surface but is not an absolute security boundary.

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
GVISOR_APP_RESOURCE_URL=https://sandbox.vizpageai.com/mcp
GVISOR_APP_OAUTH_ISSUER=https://cognito-idp.us-east-1.amazonaws.com/us-east-1_hT4ArhIzL
GVISOR_APP_OAUTH_AUDIENCE=https://sandbox.vizpageai.com/mcp
GVISOR_APP_READ_SCOPE=https://sandbox.vizpageai.com/mcp/read
GVISOR_APP_WRITE_SCOPE=https://sandbox.vizpageai.com/mcp/write
```

Configure scopes `sandbox:read` and `sandbox:write`, and ensure the provider
supports the MCP OAuth resource indicator and PKCE requirements. Do not use
`GVISOR_APP_DEV_TOKEN` in production.

Providers such as Amazon Cognito namespace custom scopes with the resource
server identifier. Set `GVISOR_APP_READ_SCOPE` and `GVISOR_APP_WRITE_SCOPE` to
the exact strings placed in access tokens, for example
`https://sandbox.vizpageai.com/mcp/read` and `/mcp/write`.

## Deploy

Build and push the included container image, pin its ECR digest in
`examples/chatgpt_app_k8s.yaml`, and apply it:

```bash
docker build -f Dockerfile.chatgpt-app -t YOUR_REGISTRY/gvisor-chatgpt-app:0.8.0 .
docker push YOUR_REGISTRY/gvisor-chatgpt-app:0.8.0
kubectl apply -f examples/encrypted_gp3_storageclass.yaml
kubectl apply -f examples/chatgpt_app_k8s.yaml
```

The included service terminates HTTPS on an AWS load balancer with the ACM
certificate for `sandbox.vizpageai.com` and routes `/mcp` to the application.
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
created with `create_ebs_storage`. Set `GVISOR_APP_SANDBOX_SERVICE_ACCOUNT` only
when a dedicated workload service account exists; generated-code pods do not
need Kubernetes or S3 credentials.

Create the production signing secret independently of the manifest:

```bash
kubectl create secret generic gvisor-chatgpt-app-secrets \
  --from-literal=storage-signing-secret="$(openssl rand -hex 32)"
```

## S3 storage and static websites

ChatGPT can use `write_user_s3_text`, `list_user_s3_home`, and
`read_user_s3_text` without first creating a sandbox. It can write sandbox
artifacts directly with `write_s3_text_artifact`, copy a
workspace file with `save_workspace_file_to_s3`, list/read stored artifacts,
and create an expiring URL for one private object with
`create_private_s3_url`. A private S3 URL signs only one object, so a private
HTML preview should inline its CSS, JavaScript, and images. Multi-file sites
should be explicitly published through CloudFront.

Every newly created sandbox receives these variables automatically:

- `SANDBOX_S3_URI` and `SANDBOX_S3_PREFIX` identify the user's private home.
- `SANDBOX_STORAGE_ENDPOINT` accesses that home through the internal gateway.
- `SANDBOX_ARTIFACT_S3_PREFIX` and `SANDBOX_ARTIFACT_STORAGE_ENDPOINT` identify
  the sandbox-specific artifact area.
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

Use `attach_sandbox_s3_storage` once for a sandbox created before this feature;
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

## GPU sandboxes

Set `GVISOR_APP_GPU_ENABLED=true` to expose GPU discovery and creation. Call
`list_gpu_types` to see public GPU model, memory, and fractional-GPU size, then
pass its `type` to `create_gpu_sandbox`. The service maps that capability to a
private Karpenter instance family; EC2 instance types are never returned to the
user. Family-based scheduling lets Karpenter diversify across compatible sizes,
Availability Zones, Spot, and On-Demand capacity. Requestable classes are T4
16 GB, A10G 24 GB, full L4 24 GB, RTX PRO 4500 Blackwell 32 GB, and RTX PRO
6000 Blackwell 96 GB. Only the single-GPU G7 and G7e sizes are admitted to the
NodePool. The catalog also reports G6f-backed fractional L4 profiles with 3,
6, or 12 GB as
unavailable: G6f requires the proprietary GRID vGPU driver, whose vGPU-only
allocation ABI is not currently supported by gVisor nvproxy. The Karpenter
capacity, pinned GRID bootstrap, and public catalog entries are retained so
the profiles can be enabled when upstream nvproxy adds that ABI without
exposing instance types or silently weakening sandbox isolation.

The create call returns while Kubernetes and Karpenter continue in the
background. Poll `get_sandbox` until `ready` is `true`, use `run_python` or
`run_command`, then stop it promptly to release the billable GPU node while
preserving EBS and S3 data. GPU status responses expose the selected public
type and memory but omit internal node selectors and instance types.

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

The production CPU `create_sandbox` tool uses separate digest-pinned official
Docker Hub images. Select `python`, `node`, `cpp`, or `rust`; only the selected
language image is pulled for that sandbox. The private polyglot build is not in
the production CPU allowlist.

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
3. Enter `https://sandbox.vizpageai.com/mcp`.
4. Complete OAuth linking and review the discovered tools.
5. Enable the app in a new conversation and ask: “Create sandbox `analysis`,
   run this Python code in my AWS gVisor sandbox, and save the output under
   `/workspace/results/`.”

Refresh the connection after changing tool schemas or metadata.
