# ChatGPT App for AWS gVisor sandboxes

This project includes a headless ChatGPT App implemented as a streamable-HTTP
MCP server. It lets ChatGPT create a tenant-scoped sandbox, run generated code,
and retain artifacts in EBS or S3 rather than relying on ChatGPT's built-in
execution environment.

The app does not disable or replace OpenAI's internal tools globally. When a
conversation enables this app, its tool descriptions tell ChatGPT to use the
AWS gVisor tools for code execution and persistent artifacts.

## Security model

- OAuth `issuer + subject` is hashed into an opaque tenant ID.
- Kubernetes resource names and S3 prefixes are derived server-side; callers
  cannot supply another tenant's identifiers.
- CPU execution uses `RuntimeClass/gvisor`. The separate GPU creation tool
  requests exactly one NVIDIA device and uses `RuntimeClass/gvisor-nvproxy`.
- Every sandbox gets persistent EBS at `/workspace`. S3 credentials stay out of
  untrusted workloads; MCP persistence tools enforce the prefix
  `users/<tenant>/sandboxes/<sandbox>` before accessing S3.
- Deleting compute retains storage. EBS deletion is a separate destructive
  tool requiring an exact sandbox-name confirmation. S3 deletion is not
  exposed.
- Command execution accepts argv rather than a shell string. Python source,
  output, time, EBS size, and text artifact sizes are bounded.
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
$env:GVISOR_APP_STORAGE_CLASS = "gp2"
$env:GVISOR_APP_S3_BUCKET = "your-sandbox-bucket"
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
docker build -f Dockerfile.chatgpt-app -t YOUR_REGISTRY/gvisor-chatgpt-app:0.1.0 .
docker push YOUR_REGISTRY/gvisor-chatgpt-app:0.1.0
kubectl apply -f examples/chatgpt_app_k8s.yaml
```

The included service terminates HTTPS on an AWS load balancer with the ACM
certificate for `sandbox.vizpageai.com` and routes `/mcp` to the application.
The Cloudflare CNAME should be DNS-only so ACM remains the TLS endpoint.

The MCP service account can manage sandbox Deployments, pods, events, and PVCs
only in its namespace. Attach an IRSA role to the MCP service account that is
limited to the configured artifact bucket. Sandbox workload identities receive
no S3 credentials, preventing generated code from bypassing server-enforced
tenant prefixes. The repository's default shared sandbox IRSA role is suitable
for a single trusted tenant, not a public multi-tenant app.

`GVISOR_APP_STORAGE_CLASS` defaults to `gp2` for the current EKS deployment.
Set `GVISOR_APP_SANDBOX_SERVICE_ACCOUNT` only when a dedicated workload service
account exists; generated-code pods do not need Kubernetes or S3 credentials.

## GPU sandboxes

Set `GVISOR_APP_GPU_ENABLED=true` to expose `create_gpu_sandbox`. The tool
creates a one-GPU reusable sandbox through gVisor nvproxy and the configured
GPU selector (by default `accelerator=nvidia-gpu`). The create call returns
while Kubernetes and the node autoscaler continue in the background. Poll
`get_sandbox` until `ready` is `true`, use `run_python` or `run_command`, then
stop it promptly to release the billable GPU node while preserving EBS and S3
data.

Example ChatGPT request:

```text
Create GPU sandbox gpu-test, verify that its runtime is gvisor-nvproxy, run
PyTorch to print the CUDA device name and multiply two CUDA matrices, then stop
the sandbox while retaining storage.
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

Both Dockerfiles pin their upstream image indexes by SHA-256 digest. The final
ECR images must also be referenced by digest in `GVISOR_APP_ALLOWED_IMAGES`
and `GVISOR_APP_ALLOWED_GPU_IMAGES`. Language package installations made in
the container layer are ephemeral; install project dependencies under
`/workspace` when they must survive a stop/start cycle.

## Connect from ChatGPT

1. In ChatGPT, open **Settings → Security and login** and enable developer mode.
2. Open ChatGPT Plugins and add a connection.
3. Enter `https://sandbox.vizpageai.com/mcp`.
4. Complete OAuth linking and review the discovered tools.
5. Enable the app in a new conversation and ask: “Create sandbox `analysis`,
   run this Python code in my AWS gVisor sandbox, and save the output under
   `/workspace/results/`.”

Refresh the connection after changing tool schemas or metadata.
