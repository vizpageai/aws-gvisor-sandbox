# Production readiness

The service is not ready for unrestricted public production yet. It is suitable for an invite-only beta, but several security and reliability items are launch blockers.

## Must fix before public launch

Implementation status (2026-09-09): items 1-4 are implemented and deployed. The
Cloudflare hostname now resolves to the ALB, the trusted controller is reachable only
through cluster-internal services, and the old Classic Load Balancer has been removed.

Cloudflare cutover record:

```text
Type: CNAME
Name: sandbox
Target: k8s-default-gvisorch-a45acfbc9f-1662703211.us-east-1.elb.amazonaws.com
Proxy status: DNS only
TTL: Auto
```

This is the active production edge record. Keep it DNS-only unless Cloudflare's MCP
streaming behavior and timeout limits are separately validated.

### 1. Separate the public MCP server from the privileged Kubernetes controller

Status: implemented as a credential-free, restricted public edge in front of the
private trusted controller. Controller ingress is limited to the edge and authorized
managed sandbox storage traffic.

- Kubernetes mutations and the existing automation worker remain in the private trusted controller.
- The public edge has no service-account token, Kubernetes RBAC, AWS IAM role, or arbitrary egress.
- Scheduled operations use the existing idempotent DynamoDB control-plane worker rather than another compute tier.
- See `examples/chatgpt_app_k8s.yaml`.

### 2. Replace the public Classic Load Balancer

Status: ALB deployed with TLS 1.2/1.3, WAF, encrypted access logs, HTTP health checks,
connection draining, cross-zone balancing, and deletion protection. DNS is cut over
and the old Classic Load Balancer is removed.

- `sandbox.vizpageai.com` rejects TLS 1.0/1.1 and uses the ALB TLS 1.2/1.3 policy.
- WAF, access logs, connection draining, cross-zone balancing, request limits, and HTTP health checks are enabled.
- `/health` and `/ready` are used by the edge and Kubernetes probes.
- Reference: [AWS load-balancer security policies](https://docs.aws.amazon.com/elasticloadbalancing/latest/classic/elb-ssl-security-policy.html).

### 3. Add production-scale API protection

Status: distributed identity-based read/write rate enforcement, atomic tenant sandbox
quota slots, idempotent lifecycle behavior, Stripe idempotency keys, and edge/WAF
backpressure are implemented. Broader plan-specific storage and billing enforcement
remains tracked under item 6.

- Use distributed rather than in-process rate limits.
- Require idempotency keys for create, start, stop, delete, and purchase operations.
- Add queue limits and backpressure.
- Enforce per-user concurrency, CPU, GPU, storage, database, S3, and egress quotas.
- Provide administrative and automated kill switches for abusive users.

### 4. Control sandbox internet egress

Status: new and existing managed tenant policies force HTTP/HTTPS through a trusted
Squid proxy. The proxy blocks private, link-local, metadata, unsafe-port, SMTP, and
known mining destinations; both sandbox and proxy paths are constrained by Kubernetes
NetworkPolicy.

- Block AWS metadata, private and link-local networks, SMTP, cluster services, Aurora, Secrets Manager, and internal control-plane endpoints.
- Add abuse detection for scanning, mining, malware, spam, and excessive bandwidth.
- Enforce restrictions outside the sandbox as well as through gVisor.

### 5. Prove recovery under real failures

Run repeated CPU and GPU tests covering:

- Spot interruption.
- Cross-AZ EBS restoration.
- Controller and node failure.
- Corrupted or missing checkpoint objects.
- Background-process restoration.
- CUDA-process and CUDA-state restoration.

The custom checkpoint-enabled `runsc` and containerd shim remain higher-risk, non-upstream components. Define RPO and RTO targets and perform automated backup restoration tests. Reference: [AWS Backup restore testing](https://docs.aws.amazon.com/aws-backup/latest/devguide/restore-testing.html).

### 6. Complete billing for live money

- Replace Stripe test products, prices, keys, and webhook endpoints with live resources.
- Handle failed payments, disputes, refunds, chargebacks, cancellation, tax, and receipt workflows.
- Enforce every advertised limit. `s3_gib` and `postgres_mib` appear in plan descriptions but are not fully enforced, and EBS requires aggregate per-tenant enforcement.
- Periodically reconcile Stripe events and compute-credit balances.

### 7. Implement the complete customer lifecycle

- Account suspension and reactivation.
- OAuth and workload-token revocation.
- Immediate compute shutdown upon suspension.
- Complete user-data export and permanent deletion across DynamoDB, EBS, S3, checkpoints, PostgreSQL, Secrets Manager, and logs.
- Document retention periods and deletion guarantees.

### 8. Add production observability

Status: the minimal-cost operational baseline is implemented and deployed. It uses the
built-in EKS Fargate log router with 14-day retention, a management-events-only
multi-Region CloudTrail with 90-day S3 retention, SNS delivery for the existing
checkpoint alarms, and seven daily recovery points for explicitly tagged durable EBS
workspaces. Instant/disposable sandboxes are excluded from backups. The alarm email
subscription has been created and is pending recipient confirmation.

Higher-cost managed detection products and always-on observability compute remain
disabled until usage or risk justifies them.

- Centralize application, Kubernetes, ALB/WAF, CloudTrail, and audit logs.
- Add metrics and alarms for MCP latency and errors, queue depth, sandbox startup, Karpenter failures, Spot interruptions, GPU availability, database health, billing failures, and spending anomalies.
- Enable GuardDuty and Security Hub where appropriate.
- Establish pager/on-call ownership and tested incident runbooks.

## ChatGPT publication requirements

Status: public privacy, terms, acceptable-use, and support endpoints and corrected MCP
tool annotations are implemented and deployed. The policies still require owner/legal review, the
support mailbox must exist, and the deployed connector must be refreshed before review.

- Keep the deployed `/privacy`, `/terms`, `/acceptable-use`, and `/support` pages available and have their content reviewed by the service owner/legal counsel.
- Complete OpenAI business or individual verification.
- Supply reliable review credentials that need no MFA, email verification, or additional setup.
- Correct MCP annotations:
  - Internet-capable execution should use `openWorldHint: true`.
  - `delete_sandbox` should be marked destructive.
  - Only strict reads should use `readOnlyHint: true`.
- Prepare test prompts and expected responses, run the plugin scan, and submit the production MCP domain.
- Treat schema, tool, and annotation changes as new reviewed versions.

Reference: [OpenAI remote MCP review requirements](https://developers.openai.com/plugins/deploy/app-review).

## Important deployment findings

- Terraform targets EKS 1.36, but the deployed EKS version still needs verification with a valid AWS CLI session.
- All warm-pool sizes are currently zero. This is appropriate while the service is inactive, but production requests will experience Karpenter and node cold starts until warm capacity is configured.
- CI includes linting, type checking, tests, Terraform validation, and package builds, but still needs:
  - Container vulnerability scanning.
  - SBOM and provenance generation.
  - Image signing and admission verification.
  - Deployment and canary automation.
  - Meaningful integration, load, and failure testing.
- The MCP production image now resolves through `requirements-chatgpt.lock`; update and review that lock deliberately with dependency upgrades.
- Static websites belonging to different tenants currently share a browser origin. Use tenant-specific hostnames or a deliberately isolated content domain with CSP and abuse/takedown controls.

The broader backlog remains in `todo.md`.
