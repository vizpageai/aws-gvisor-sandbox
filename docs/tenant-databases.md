# Tenant PostgreSQL databases

The ChatGPT sandbox service provisions one isolated logical PostgreSQL database for each authenticated tenant on encrypted Aurora PostgreSQL Serverless v2. The verified Cognito identity maps to the existing opaque `tenant_id`, which also owns the tenant's Kubernetes namespace, EBS, S3, and checkpoints.

## Security architecture

```text
untrusted gVisor sandbox
  PGHOST=127.0.0.1, no password
             |
             v
sidecar-only client certificate -> TLS 1.3 + mTLS
             |
             v
two-replica shared PgBouncer gateway on trusted EKS Fargate
             |
             v
verified TLS -> Aurora PostgreSQL tenant_<tenant_id>
```

Database and role names are derived only from the internal lowercase hexadecimal tenant ID. User input is never interpolated into SQL identifiers. Each role is `NOSUPERUSER`, `NOCREATEDB`, `NOCREATEROLE`, and `NOREPLICATION`, has a bounded connection limit, and receives statement, idle-transaction, and temporary-file limits. `PUBLIC` database access is revoked, and provisioning verifies a real connection using the restricted tenant role before marking the database active.

The untrusted container receives only passwordless loopback settings:

```text
DATABASE_URL=postgresql://tenant_<tenant_id>@127.0.0.1:5432/tenant_<tenant_id>?sslmode=disable&...
PGHOST=127.0.0.1
PGPORT=5432
PGDATABASE=tenant_<tenant_id>
PGUSER=tenant_<tenant_id>
PGSSLMODE=disable
```

`PGSSLMODE=disable` applies only to the in-pod loopback connection. The sidecar-to-gateway hop requires TLS 1.3, validates the gateway hostname, and presents a tenant-specific client certificate. The gateway-to-Aurora hop verifies the pinned AWS RDS CA and uses TLS 1.2 or newer.

The tenant database password exists in Secrets Manager and a protected table in its own database. Only a fixed, least-privilege PgBouncer lookup role can execute the `SECURITY DEFINER` lookup function; it cannot read the table directly. The shared gateway's own lookup password exists in one Secrets Manager secret and one Kubernetes Secret in the trusted gateway namespace. The sandbox does not receive either password, an Aurora endpoint, an AWS credential, a service-account token, or a mount containing the client certificate. Kubernetes container mount namespaces keep the client key sidecar-only.

Isolation is enforced in layers:

1. Verified OIDC issuer and subject resolve to a durable DynamoDB tenant record.
2. Each tenant receives a separate PostgreSQL database and restricted login role.
3. Tenant namespace NetworkPolicy permits port 5432 only to the shared trusted gateway.
4. Gateway NetworkPolicy accepts only managed pods from tenant namespaces or claimed neutral-pool pods.
5. Mutual TLS rejects direct connections, and PgBouncer takes the PostgreSQL username from the certificate CN rather than client input.
6. The auth lookup in a requested database returns a password only when its sole internal role matches that certificate-bound username; PostgreSQL also revokes `PUBLIC` access and permits the role to connect only to its own database.
7. Aurora's security group accepts PostgreSQL only from the trusted EKS Fargate security group; worker-node access is denied.
8. The two shared gateway replicas run non-root with a read-only root filesystem, dropped capabilities, no service-account token, a disruption budget, and topology spreading. The offline CA key is not mounted into either replica.

## Deployment

Enable the durable tenant registry and Aurora resources:

```hcl
enable_chatgpt_multi_tenancy   = true
enable_aurora_tenant_databases = true
aurora_serverless_min_acu      = 0
aurora_serverless_max_acu      = 8
aurora_serverless_auto_pause_seconds = 300
aurora_serverless_reader_count = 0
aurora_backup_retention_days   = 14
aurora_deletion_protection     = true
```

Apply Terraform, build and push `Dockerfile.database-gateway`, and set `GVISOR_APP_DATABASE_GATEWAY_IMAGE` to its immutable ECR digest. The dedicated `gvisor-eks-database-gateway` Fargate profile must be active before registration is reconciled. Build the MCP image, pin its digest in `examples/chatgpt_app_k8s.yaml`, and deploy the manifest.

The cost-optimized settings allow the writer to pause after five idle minutes and omit a continuously billed reader. Aurora storage remains multi-AZ, but writer failure can take longer to recover because no warm reader is available to promote. Set `aurora_serverless_reader_count = 1` and a nonzero minimum ACU when low failover latency is more important than idle cost.

Required runtime controls include:

```text
GVISOR_APP_DATABASE_ENABLED=true
GVISOR_APP_DATABASE_GATEWAY_ENABLED=true
GVISOR_APP_DATABASE_GATEWAY_REPLICAS=2
GVISOR_APP_DATABASE_GATEWAY_MAX_CLIENTS=1000
GVISOR_APP_DATABASE_GATEWAY_POOL_SIZE=10
GVISOR_APP_DATABASE_GATEWAY_AUTH_CONNECTION_LIMIT=100
GVISOR_APP_DATABASE_ROLE_CONNECTION_LIMIT=25
```

Registration is idempotent. A conditional DynamoDB provisioning lease prevents duplicate work, deterministic SQL and PostgreSQL advisory locks make retries safe, and certificate reconciliation reuses the shared CA and valid tenant certificates until their rotation windows. Existing managed sandboxes are atomically replaced with passwordless pod templates before the legacy `tenant-postgres` secret is deleted. During migration, keep a tenant's old gateway until its sandbox rollout is ready, then delete the old `tenant-<id>` Deployment, Service, NetworkPolicy, disruption budget, and config/PKI Secrets.

After deploying the shared-gateway release, run the migration from the trusted MCP pod:

```bash
kubectl exec deploy/gvisor-chatgpt-app -- gvisor-migrate-shared-database-gateway
```

The command discovers only legacy gateway Deployments in the trusted namespace (it does not need broad DynamoDB `Scan` permission), reconciles the shared gateway and certificate-bound database lookup, retargets each tenant NetworkPolicy, rolls durable sandbox Deployments, and waits for readiness before deleting legacy gateway resources. If an old standalone disposable sandbox is still running, it reports `shared-ready-legacy-retained-for-running-disposable-sandbox` and marks the gateway for retirement. A lightweight reaper thread in the existing MCP process deletes it and removes the transitional egress rule after the client exits; it creates no additional pod or worker service. This deliberate two-pass behavior avoids breaking an in-flight sandbox during migration.

## Verification

For a running sandbox, verify all of the following:

- the sandbox environment contains no `PGPASSWORD` and no password in `DATABASE_URL`;
- the sandbox container has no database Secret volume mount;
- the sidecar alone mounts `database-gateway-client-tls`;
- a query through `127.0.0.1` returns `tenant_<tenant_id>` for both `current_database()` and `current_user`;
- a TCP connection from the sandbox directly to the Aurora writer times out;
- Aurora's security group has no worker-node ingress rule on 5432; and
- exactly two shared gateway pods exist regardless of tenant count;
- a tenant certificate cannot authenticate as another tenant role or connect to another tenant database; and
- gateway logs show an mTLS client session and a verified TLS Aurora session.

## Operations

PostgreSQL remains external to EBS and gVisor checkpoints. Live database sockets do not survive pause, checkpoint, pod replacement, or AZ migration; applications must reconnect and retry transient failures. Monitor Aurora ACUs, connections, storage, replica lag, failed authentication, gateway saturation, and tenant provisioning failures. Rotate tenant credentials and PKI through the reconciler, preserve point-in-time recovery and deletion protection, and add database cells before connection or storage limits are approached.
