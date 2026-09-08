# gVisor Sandbox on AWS EKS

Run reusable AI-agent sandboxes and batch jobs on Amazon EKS. CPU workloads use
gVisor (`runsc`) for an additional userspace-kernel isolation boundary. GPU
workloads run on autoscaled Ubuntu NVIDIA nodes through gVisor's
`nvproxy`, which exposes an allowlisted NVIDIA driver interface without giving
the container the host kernel ABI.

> [!IMPORTANT]
> gVisor materially reduces the host attack surface; it is not a perfect
> security boundary. GPU jobs still reach the host NVIDIA kernel driver through
> nvproxy. Read the [security policy](SECURITY.md) before accepting hostile or
> multi-tenant workloads.

## Highlights

- Kubernetes 1.36 on Canonical Ubuntu 24.04 LTS worker nodes.
- CPU sandboxes isolated with a pinned, checksum-verified gVisor release.
- NVIDIA A10G, T4, or L4 GPU workloads isolated with gVisor nvproxy, GPU Operator, and
  scale-from-zero.
- Karpenter-managed CPU and GPU capacity prefers diversified Spot offerings and
  automatically falls back to On-Demand when Spot is unavailable.
- Reusable sandboxes, synchronous jobs, and detached jobs from one Python API
  and CLI.
- Optional persistent EBS workspaces and IRSA-authorized S3 object storage.
- A tenant-scoped virtual scheduler/controller API that never exposes Kubernetes credentials.
- Restricted EKS endpoint, private workers, encrypted storage, control-plane
  and VPC flow logs, network policy, seccomp, and restricted pod privileges.
- Terraform lockfile, automated acceptance tests, CI, Dependabot, and PyPI
  Trusted Publishing workflow.

## Architecture

```mermaid
flowchart LR
    U[CLI or Python SDK] --> E[EKS API]
    E --> C[CPU sandbox or job]
    E --> G[GPU sandbox or job]
    C --> R[gVisor runsc\nUbuntu CPU node]
    G --> N[gVisor nvproxy\nUbuntu GPU node]
    A[Karpenter on Fargate] --> R
    A --> N
    C --> S[(S3 objects)]
    C --> B[(EBS workspace)]
    G --> S
    G --> B
```

Karpenter itself runs on EKS Fargate, so it remains available when all EC2
workers have scaled to zero. CPU and GPU NodePools permit both Spot and
On-Demand capacity; Karpenter prefers Spot and uses On-Demand when compatible
Spot offerings are unavailable. Runtime `auto` selects `gvisor` for CPU and
`gvisor-nvproxy` for GPU. Native GPU execution is opt-in with
`--runtime native` and is only appropriate for trusted compatibility jobs.

## Quick start

Prerequisites: AWS CLI v2, Terraform, kubectl, Python 3.10+, an AWS role allowed
to create EKS/VPC/IAM/EC2 resources, and regional G-instance quota.

```powershell
aws login
.\scripts\deploy.ps1
```

For a non-interactive Terraform approval:

```powershell
.\scripts\deploy.ps1 -AutoApprove
```

Linux or macOS:

```bash
aws login
bash scripts/deploy.sh
```

The deployment helper restricts the EKS public endpoint to your current `/32`,
applies Terraform, configures kubeconfig, installs the package, and runs
self-cleaning CPU/gVisor, EBS, S3/IRSA, Karpenter, and CUDA acceptance tests.
It creates billable AWS resources and can take tens of minutes.

Create a CPU sandbox:

```powershell
gvisor-sandbox create my-agent --ebs-size 8
gvisor-sandbox exec my-agent -- python --version
```

Create an autoscaled NVIDIA GPU sandbox:

```powershell
gvisor-sandbox create gpu-agent `
  --gpu-type nvidia-gpu `
  --image pytorch/pytorch:2.7.1-cuda12.8-cudnn9-runtime `
  --cpu 2 --memory 8Gi --timeout 2400

gvisor-sandbox exec gpu-agent -- `
  python -c "import torch; print(torch.cuda.get_device_name(0))"
```

## Documentation

- [User guide](docs/user-guide.md): installation, deployment, CLI, Python API,
  GPU autoscaling, storage, lifecycle, costs, and troubleshooting.
- [Operations runbook](docs/operations.md): acceptance, monitoring, backups,
  upgrades, and incident response.
- [Security policy](SECURITY.md): supported versions, vulnerability reporting,
  and trust boundaries.
- [Contributing](CONTRIBUTING.md): development checks and pull-request rules.
- [Release guide](docs/releasing.md): build, tag, PyPI, and GitHub release steps.
- [Changelog](CHANGELOG.md): version history.
- [ChatGPT App](docs/chatgpt-app.md): connect ChatGPT to tenant-scoped AWS
  gVisor execution with persistent EBS and S3 artifacts.
- [Checkpoint/restore](docs/checkpoint-restore.md): feature-gated process
  checkpoints, EBS snapshots, Spot recovery, and the upstream shim status.
- [Tenant PostgreSQL databases](docs/tenant-databases.md): Aurora Serverless v2,
  passwordless per-tenant provisioning, mTLS gateways, and sandbox integration.
- [Consumer subscriptions](docs/subscriptions.md): Stripe subscriptions,
  prepaid compute credits, plan enforcement, and fail-closed usage metering.

## Install only the client

```bash
python -m pip install .
gvisor-sandbox --help
```

The client requires a compatible Kubernetes cluster. Installing the package
does not create AWS infrastructure; use the Terraform deployment first.

## Development

```bash
python -m pip install -e ".[dev]"
ruff check .
mypy src
pytest --cov=gvisor_sandbox --cov-fail-under=35
terraform -chdir=terraform fmt -check -recursive
terraform -chdir=terraform init -backend=false -lockfile=readonly
terraform -chdir=terraform validate
```

## Project status

Version 0.8.0 is a release candidate. Local lint, typing, tests, Terraform
validation, and package checks are automated. Maintainers must run the AWS
acceptance test in a clean or explicitly approved test account before each
release. The ChatGPT app provisions per-user namespaces, quotas, network
policies, encrypted EBS, S3 prefixes, and optional isolated Aurora PostgreSQL
databases. AWS account or cluster isolation is still required when a shared
cluster is not an acceptable trust boundary.

## License

MIT License. See [LICENSE](LICENSE).
