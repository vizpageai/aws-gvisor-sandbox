# Virtual sandbox control plane

The virtual control plane lets an authenticated user or agent schedule and reconcile the user's own sandboxes
without exposing EKS. Kubernetes is a private implementation detail.

## Security boundary

Users never receive a kubeconfig, Kubernetes service-account token, EKS IAM permission, or a Kubernetes API
endpoint. The public API accepts only `SandboxSchedule` and `SandboxController`. It does not deserialize arbitrary
Kubernetes resources and has no fields for images, service accounts, volumes, runtime classes, node selectors,
tolerations, host namespaces, capabilities, or security contexts.

OAuth-authenticated MCP tools derive `tenant_id` from the verified issuer and subject. The `/control/v1` API derives
tenant and sandbox ownership exclusively from an HMAC-authenticated, short-lived capability token. A request body
cannot select a tenant, and a capability for one sandbox cannot access another sandbox's resources.

The reconciliation loop runs inside the existing trusted MCP process and uses that service's internal controller
identity. It does not require another Deployment, Pod, or Fargate task. Sandbox Pods continue to set
`automountServiceAccountToken: false`.

## Resource model

`SandboxSchedule` runs an action on a five-field cron schedule:

```yaml
apiVersion: sandbox.vizpageai.com/v1alpha1
kind: SandboxSchedule
metadata:
  name: nightly-training
spec:
  sandbox: ml-dev
  schedule: "0 3 * * *"
  timezone: America/New_York
  action: exec
  command: [python, /workspace/train.py]
  timeoutSeconds: 900
  startupPolicy: start-if-stopped
  startupTimeoutSeconds: 900
  shutdownPolicy: stop-after-run
```

The default lifecycle remains `require-running` plus `leave-running`. For a
durable sandbox, `start-if-stopped` refreshes billing, S3, and database-gateway
configuration, starts the sandbox, and waits until it is ready before command
dispatch. `stop-after-run` stops it only when that run started it, including
after command failure or cancellation. It performs a clean batch shutdown, not
a process checkpoint; `/workspace` remains on EBS.

For an instant sandbox, the same policies recreate a fresh disposable runtime,
run the command, and delete the runtime Pod when the run finishes, fails, or is
canceled. The sandbox definition remains so a recurring schedule can create the
next fresh runtime. Instant `/workspace` data is never restored or uploaded;
write anything durable to the automatically connected S3 home or PostgreSQL
database. `stop-after-run` also deletes an instant runtime that was already
running when the scheduled run began.

Auto-stop runs for one sandbox are serialized with an expiring tenant-scoped
DynamoDB lease so one run cannot stop another. Use separate sandboxes for
concurrent auto-stop jobs. Do not run unrelated interactive work in an instant
sandbox configured for `stop-after-run`, because its runtime is intentionally
deleted when the scheduled command ends. Schedules that leave an already-running
sandbox running can execute concurrently and share that sandbox's resource limits.

`SandboxController` periodically reconciles desired state:

```yaml
apiVersion: sandbox.vizpageai.com/v1alpha1
kind: SandboxController
metadata:
  name: keep-worker-running
spec:
  sandbox: worker
  action: start
  reconcileEverySeconds: 60
```

Allowed actions are `exec`, `start`, and `stop`. Commands are argument vectors, not shell strings. Names, argument
count, total command bytes, timeouts, reconciliation frequency, automation count, run retention, and captured output
are bounded by service policy.

Desired state and run history live in a deletion-protected, point-in-time-recoverable DynamoDB table. A 16-shard
due-time GSI avoids one hot scheduler partition. Conditional leases ensure worker replicas cannot dispatch the same
due generation. Run records expire through DynamoDB TTL; automation resources do not expire.

## API

MCP exposes `create_sandbox_automation`, `list_sandbox_automations`,
`set_sandbox_automation_enabled`, `delete_sandbox_automation`, `list_automation_runs`, `get_automation_run`,
`cancel_automation_run`, and `issue_sandbox_control_capability`.

An HTTP agent first receives only its required capabilities for at most one hour, then uses:

```text
GET/POST          /control/v1/automations
GET/PATCH/DELETE  /control/v1/automations/{name}
GET               /control/v1/runs
GET/DELETE        /control/v1/runs/{run_id}
```

```bash
curl -X POST https://sandbox.vizpageai.com/control/v1/automations \
  -H "Authorization: Bearer $SANDBOX_CAPABILITY" \
  -H "Content-Type: application/json" \
  --data-binary @nightly.json
```

## Deployment

Apply Terraform to create `gvisor-sandbox-automations` and its narrow IAM policy. Generate a separate capability
secret; do not reuse OAuth, storage, or database secrets:

```bash
kubectl create secret generic gvisor-chatgpt-app-secrets \
  --from-literal=storage-signing-secret='existing-storage-secret' \
  --from-literal=capability-signing-secret="$(openssl rand -base64 48)" \
  --dry-run=client -o yaml | kubectl apply -f -
```

Build and publish the image, replace the MCP deployment digest in `examples/chatgpt_app_k8s.yaml`, and apply the
manifest. The existing MCP process runs the reconciliation thread when `GVISOR_APP_AUTOMATION_WORKER_ENABLED=true`.
Keep the signing secret stable across replicas; rotating it revokes all outstanding capabilities. Alert on worker
errors, DynamoDB throttles, due-item age, run failure rate, and tenant quota denials.

`stop` reconciliation scales compute to zero and does not create a checkpoint on every interval. Use
`stop_sandbox` when process checkpoint preservation is required.
