# Database architecture implementation status

## Production implementation

The deployed service provides one isolated Aurora PostgreSQL database per authenticated tenant. It reuses the existing opaque `tenant_id` across Cognito identity mapping, DynamoDB, Kubernetes namespaces, EBS, S3, checkpoints, Secrets Manager, gateway PKI, PostgreSQL roles, and PostgreSQL databases.

Implemented controls:

- deterministic internal database and role identifiers;
- idempotent provisioning leases, advisory locking, retry recovery, and restricted-role connection verification;
- a separate restricted PostgreSQL role and database per authenticated tenant;
- role connection, statement, idle-transaction, and temporary-file limits;
- two tenant-pinned PgBouncer replicas on trusted EKS Fargate;
- tenant-specific mutual TLS from a sidecar-only certificate;
- verified TLS from PgBouncer to Aurora using the pinned AWS RDS CA;
- passwordless loopback variables in untrusted containers;
- no service-account token, database password, Aurora endpoint, or certificate mount in the sandbox container;
- namespace and pod-selector NetworkPolicies on both sides of the gateway;
- Aurora SG access only from trusted Fargate, with direct worker-node access removed;
- atomic migration of legacy Deployments followed by deletion of `tenant-postgres`; and
- gateway replica, connection-pool, disruption-budget, and container-hardening controls.

## Live verification (August 23, 2026)

The production test from an untrusted gVisor sandbox returned:

```text
current_database() = tenant_d5c996c06facd28f
current_user       = tenant_d5c996c06facd28f
password visible   = false
direct Aurora TCP  = blocked
```

Gateway logs confirmed TLS 1.3 mutual authentication from the tenant sidecar and TLS 1.3 to Aurora. The tenant's legacy password-bearing Kubernetes Secret was removed.

## Deliberate scope

The current isolation unit is an authenticated tenant, not a project. All sandboxes belonging to that tenant share its database. A future organization/project model should add project membership and per-project placement before changing this boundary. RDS Proxy, capacity-aware multi-cell placement, usage billing, suspend/delete workflows, database cloning, and database-aware checkpoint draining remain future work; none is required for the current passwordless per-tenant security boundary.
