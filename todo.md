# MCP production-readiness TODO

The MCP should remain a closed beta until the following production blockers are resolved. Consumer subscription packaging, test-mode Stripe checkout, and prepaid-credit enforcement are implemented; live-mode tax, legal, refund, and chargeback operations still require launch sign-off.

## Must fix before public launch

### 1. Repair GPU provisioning and recovery

- Run repeated GPU restore and Spot-interruption chaos tests after the OOM-score
  restore compatibility patch and missing-node reconciliation fix are deployed.
- Treat process restoration as experimental while it depends on the unmerged custom gVisor shim documented in `docs/checkpoint-restore.md`.
- Do not advertise GPU checkpointing or transparent Spot recovery until CPU and GPU interruption, cross-AZ restoration, and on-demand fallback pass repeated automated chaos tests.

### 2. Make the MCP control plane highly available

- Run at least two MCP replicas across Availability Zones.
- Add a PodDisruptionBudget, topology spreading, autoscaling, and safe rolling-deployment settings.
- Add HTTP readiness, liveness, and startup probes.
- Implement graceful shutdown and verify in-flight MCP requests survive deployments.
- Load-test the endpoint and storage gateway.

### 3. Replace and protect the public load balancer

The live endpoint currently uses a Classic Load Balancer with TLS 1.0/1.1 enabled, TCP-only health checks, disabled access logging, disabled connection draining, disabled cross-zone balancing, and no WAF or edge rate limiting.

- Move to an ALB or CloudFront-to-ALB architecture.
- Require TLS 1.2 or TLS 1.3.
- Enable HTTP health checks, access logs, connection draining, and cross-AZ availability.
- Add AWS WAF managed rules and rate-based rules.
- Restrict direct access to the origin when CloudFront is used.
- Decide whether Cloudflare will remain DNS-only or provide an additional controlled edge layer.

References:

- [AWS Classic Load Balancer TLS guidance](https://docs.aws.amazon.com/elasticloadbalancing/latest/classic/elb-ssl-security-policy.html)
- [Resources supported by AWS WAF](https://docs.aws.amazon.com/waf/latest/developerguide/how-aws-waf-works-resources.html)

### 4. Add production logging, detection, and alert delivery

- Configure the EKS Fargate `aws-logging` ConfigMap; current MCP and database-gateway pods report `LoggingDisabled`.
- Create a multi-Region CloudTrail trail with log validation.
- Enable GuardDuty, including appropriate runtime monitoring.
- Enable Security Hub and relevant security standards.
- Enable MCP, load-balancer, CloudFront, database-gateway, and checkpoint-controller logs.
- Emit structured, PII-redacted audit events with tenant-safe correlation IDs.
- Add metrics for authentication failures, request latency, errors, saturation, sandbox provisioning, GPU scheduling, checkpoint failures, database connections, and storage operations.
- Connect every actionable alarm to SNS or the chosen on-call system. Existing checkpoint alarms currently have no alarm actions.
- Establish dashboards, escalation policies, and an incident-response runbook.

Reference: [AWS GuardDuty Runtime Monitoring](https://docs.aws.amazon.com/guardduty/latest/ug/runtime-monitoring.html).

### 5. Reduce the internet-facing MCP's Kubernetes authority

The MCP service account currently has cluster-wide CRUD access to deployments, Secrets, pods, PVCs, services, and network policies, plus `pods/exec`.

- Separate the public MCP API from the trusted Kubernetes controller.
- Give the public process no Kubernetes credentials.
- Send validated, idempotent work through a durable authenticated queue.
- Give the internal controller the minimum required permissions.
- Avoid cluster-wide Secret read privileges.
- Add admission policies that enforce the required runtime class, digest-pinned approved images, tenant labels, resource limits, non-privileged execution, and prohibition of host namespaces and host mounts.
- Test that one tenant cannot create, inspect, exec into, or mutate another tenant's resources.

### 6. Harden arbitrary-code isolation and egress

- Route sandbox internet access through an authenticated egress proxy or DNS-aware firewall.
- Deny private networks, link-local services, cloud metadata, SMTP, known malware/mining destinations, and unauthorized scanning while preserving approved package installation.
- Record and alert on anomalous egress without logging sensitive payloads.
- Add explicit abuse controls and a fast tenant-wide compute kill switch.
- Define isolation tiers. Consider separate clusters/accounts or dedicated nodes for higher-risk and GPU workloads.
- Document that gVisor reduces host attack surface but does not make a shared Kubernetes cluster an absolute tenant boundary.

Reference: [AWS EKS tenant-isolation guidance](https://docs.aws.amazon.com/eks/latest/best-practices/tenant-isolation.html).

### 7. Complete sandbox storage-token lifecycle controls

Storage tokens are now signed JWT capabilities with tenant, sandbox, scope,
audience, expiry and a unique identifier. They are injected into sandbox
environment variables and serialized into deployment annotations.

- Support per-sandbox revocation and signing-key rotation.
- Stop serializing the bearer capability in the Deployment annotation; deliver
  it through a dedicated workload identity channel instead.
- Do not serialize credentials into Deployment annotations or other broadly readable metadata.
- Revoke access when a sandbox or user is stopped, deleted, or suspended.
- Audit token use and reject replay outside the token's intended sandbox and scope.

### 8. Implement complete user and data lifecycle management

Build idempotent, observable workflows to:

- Suspend and reactivate a user.
- Revoke OAuth sessions and sandbox storage credentials.
- Stop all user compute immediately.
- Export user data.
- Delete S3 objects, EBS volumes, snapshots, checkpoints, PostgreSQL database/role/secret, gateways, and Kubernetes resources.
- Apply documented retention periods and legal holds.
- Reconcile and retry partial or failed deletion operations.

Also require MFA or an equivalent strong authentication method before allowing arbitrary compute. Cognito advanced security is enabled, but MFA is currently off.

### 9. Deploy and test real backups

Aurora has encryption, deletion protection, cross-AZ instances, and 14-day backups; S3 is private and versioned. However, there is no AWS Backup plan or vault protecting EBS, no automated restore testing, and no S3 replication.

- Define and publish RPO and RTO targets.
- Protect EBS workspaces and relevant control-plane data with AWS Backup.
- Use protected backup vaults and appropriate retention rules.
- Decide whether cross-account or cross-Region copies are required.
- Add scheduled restore tests for EBS, Aurora, DynamoDB, and S3.
- Validate the restored application data, not only completion of the AWS restore job.
- Alert on missed backups and failed restore tests.

Reference: [AWS Backup restore testing](https://docs.aws.amazon.com/aws-backup/latest/devguide/restore-testing.html).

### 10. Complete ChatGPT publication requirements

The likely privacy, terms, and support URLs currently return 404, and no status site is configured.

- Publish a privacy policy, terms of service, acceptable-use policy, retention/deletion policy, and support contact.
- Establish abuse, public-content takedown, and security-reporting procedures.
- Complete OpenAI individual or business verification and confirm the required organization permissions.
- Prepare the plugin/app name, logo, descriptions, test prompts and responses, tool justifications, localization information, and review account/data.
- Correct MCP annotations. Internet-enabled code execution and public website publishing must not advertise `openWorldHint: false`; `delete_sandbox` must be marked destructive.
- Re-scan the deployed tools in the OpenAI submission portal and verify the imported schemas and annotations.
- Test authentication, error handling, retries, destructive confirmations, prompt injection, and cross-tenant access from ChatGPT.

References:

- [OpenAI MCP server review requirements](https://developers.openai.com/plugins/deploy/app-review)
- [OpenAI plugin guidelines](https://developers.openai.com/plugins/app-guidelines)
- [OpenAI plugin security and privacy guidance](https://developers.openai.com/plugins/guides/security-privacy)

## Complete before general availability

### API controls and abuse prevention

- Add distributed per-user, per-tool, and global request rate limits.
- Add idempotency keys for create, publish, stop, restore, and delete operations.
- Enforce global and tenant concurrency limits before creating Kubernetes resources.
- Add provisioning queues, backpressure, bounded retries, and circuit breakers.
- Add administrative suspension, quota override, and emergency kill-switch tooling.

### Testing and reliability

- Raise the CI coverage requirement substantially above the current 35 percent.
- Add real integration tests for OAuth, public MCP discovery, S3, EBS, PostgreSQL, Kubernetes isolation, and database credential non-exposure.
- Add hostile multi-tenant and prompt-injection tests.
- Add CPU/GPU Spot interruption and cross-AZ chaos tests.
- Add load and soak tests for expected concurrent users and sandboxes.
- Test deployment rollback, Aurora failover, NAT/AZ failure, expired credentials, unavailable Docker registries, and AWS API throttling.

### Software supply chain

- Stop disabling SBOM and build provenance.
- Lock application and build dependencies.
- Gate deployment on container and dependency vulnerability scans.
- Sign release images and verify signatures through admission policy.
- Mirror approved Docker Hub images into immutable, scanned ECR repositories.
- Pin Terraform modules, Kubernetes add-ons, base images, and deployment artifacts reproducibly.
- Create staging, canary, approval, rollback, and database-migration stages.

### Database operations

- Automate tenant credential rotation in the per-database lookup registry and shared gateway auth-secret rotation.
- Enable appropriate RDS Performance Insights or Database Insights and enhanced monitoring.
- Add alarms for capacity, connections, failover, latency, errors, storage, and Aurora Serverless scaling.
- Load-test the shared gateway architecture, including tenant fairness and saturation, and establish database-cell placement/migration procedures.
- Add limits for connections, query duration, temporary storage, and abusive queries.

### Networking and regional availability

- Replace the single-AZ NAT gateway with an AZ-resilient design or appropriate VPC endpoints.
- Verify private-subnet routing during an AZ failure.
- Decide whether a second Region is required and document the failover process.
- Test AWS service quotas for EC2 Spot, GPU families, EBS, Fargate, ENIs, load balancers, snapshots, and Aurora.

### Public static-site security

All tenant websites currently share one CloudFront origin and browser origin.

- Isolate tenants using controlled tenant-specific origins or subdomains.
- Apply an explicit CSP and stricter response headers.
- Add WAF, access logging, abuse detection, and takedown tooling.
- Add unpublish/delete operations and lifecycle retention.
- Prevent cross-tenant cookies, local storage, service workers, framing, and browser-origin confusion.
- Use a dedicated content domain that is never used for authentication or platform administration.

### Resource lifecycle and hygiene

- Remove legacy tenant sandboxes from the shared `default` namespace.
- Enforce tenant namespaces for every managed sandbox.
- Schedule sandbox, checkpoint, snapshot, public-release, gateway, and orphaned-resource garbage collection.
- Make cleanup idempotent and report failures through alerts.
- Document maintenance, incident response, disaster recovery, data recovery, and security disclosure procedures.

## Existing foundations to retain

- OAuth token validation with read/write scopes.
- Dedicated tenant namespaces with quotas and network policies.
- Digest-pinned image allowlists.
- gVisor CPU and nvproxy runtime integration.
- Private, versioned S3 buckets and encrypted EBS storage.
- Aurora encryption, deletion protection, backups, and cross-AZ instances.
- Passwordless sandbox access through the tenant PostgreSQL gateway.
- Current unit suite: 88 tests passing at the time of this audit.

## Recommended launch gate

Keep access invitation-only until every item in **Must fix before public launch** has an owner, acceptance test, operational runbook, and recorded successful production-like validation. Open general availability only after the remaining reliability, supply-chain, lifecycle, and abuse-prevention work has been exercised under realistic concurrent load.
