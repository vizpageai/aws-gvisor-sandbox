# Database architecture implementation status

## Production implementation

The deployed service provides one isolated Aurora PostgreSQL database per authenticated tenant. It reuses the existing opaque `tenant_id` across Cognito identity mapping, DynamoDB, Kubernetes namespaces, EBS, S3, checkpoints, Secrets Manager, gateway PKI, PostgreSQL roles, and PostgreSQL databases.

Implemented controls:

- deterministic internal database and role identifiers;
- idempotent provisioning leases, advisory locking, retry recovery, and restricted-role connection verification;
- a separate restricted PostgreSQL role and database per authenticated tenant;
- role connection, statement, idle-transaction, and temporary-file limits;
- two shared PgBouncer replicas on trusted EKS Fargate, independent of tenant count;
- tenant-specific mutual TLS from a sidecar-only certificate whose CN fixes the PostgreSQL role;
- a least-privilege per-database `auth_query` function that returns only the matching tenant credential;
- verified TLS from PgBouncer to Aurora using the pinned AWS RDS CA;
- passwordless loopback variables in untrusted containers;
- no service-account token, database password, Aurora endpoint, or certificate mount in the sandbox container;
- namespace and pod-selector NetworkPolicies on both sides of the shared gateway;
- Aurora SG access only from trusted Fargate, with direct worker-node access removed;
- atomic migration of legacy Deployments followed by deletion of `tenant-postgres`; and
- gateway replica, connection-pool, disruption-budget, offline-CA, and container-hardening controls.

## Live verification (September 4, 2026)

The production test from an untrusted gVisor sandbox returned:

```text
current_database() = tenant_d5c996c06facd28f
current_user       = tenant_d5c996c06facd28f
password visible   = false
direct Aurora TCP  = blocked
```

An additional production probe mounted only the tenant client certificate and connected through the shared gateway. It returned the matching tenant database and role; an attempted connection to the `postgres` system database with the same identity was rejected. The shared Deployment had two ready replicas, its Service selected only `gateway-scope=shared`, and the offline CA key was absent from all mounted gateway volumes. The public MCP endpoint returned the expected unauthenticated `401`, and the deployed ECR image scan completed with no critical or high findings.

The one pre-release disposable sandbox remains on its legacy gateway until its TTL ends because replacing an active client's gateway would interrupt it. The migration command reports and marks this state explicitly; a lightweight reaper in the existing MCP process deletes that gateway automatically after the client exits. New tenants do not create per-tenant PgBouncer Deployments.

## Deliberate scope

The current isolation unit is an authenticated tenant, not a project. All sandboxes belonging to that tenant share its database. A future organization/project model should add project membership and per-project placement before changing this boundary. RDS Proxy, capacity-aware multi-cell placement, usage billing, suspend/delete workflows, database cloning, and database-aware checkpoint draining remain future work; none is required for the current passwordless per-tenant security boundary.
