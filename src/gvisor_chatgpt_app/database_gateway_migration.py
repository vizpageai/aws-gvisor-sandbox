from __future__ import annotations

import argparse
import json
import os
import re
import time
from collections.abc import Mapping
from typing import Any

from gvisor_sandbox import SandboxPlatform
from gvisor_sandbox.platform import CUDA_CHECKPOINT_CONFIG_MAP

from .database import load_tenant_database
from .database_gateway import (
    GATEWAY_LABEL,
    GATEWAY_SCOPE_LABEL,
    TENANT_LABEL,
    delete_legacy_tenant_gateway,
    reconcile_database_gateway,
)

MIGRATION_READY_ANNOTATION = "sandbox.gvisor.dev/shared-gateway-migration-ready"


def _patch_tenant_egress(
    networking: Any,
    namespace: str,
    gateway_namespace: str,
    *,
    retain_legacy: bool,
) -> None:
    """Add shared egress first, then remove legacy egress after old clients exit."""

    from kubernetes import client

    name = "tenant-default-isolation"
    policy = networking.read_namespaced_network_policy(name, namespace)
    for rule in policy.spec.egress or []:
        database_peers = []
        for peer in rule.to or []:
            namespace_labels = getattr(getattr(peer, "namespace_selector", None), "match_labels", None) or {}
            pod_labels = getattr(getattr(peer, "pod_selector", None), "match_labels", None) or {}
            if (
                namespace_labels.get("kubernetes.io/metadata.name") == gateway_namespace
                and pod_labels.get(GATEWAY_LABEL) == "true"
            ):
                database_peers.append(peer)
        if not database_peers:
            continue
        non_database_peers = [peer for peer in (rule.to or []) if peer not in database_peers]
        shared = next(
            (
                peer
                for peer in database_peers
                if (peer.pod_selector.match_labels or {}).get(GATEWAY_SCOPE_LABEL) == "shared"
            ),
            None,
        )
        if shared is None:
            shared = client.V1NetworkPolicyPeer(
                namespace_selector=client.V1LabelSelector(
                    match_labels={"kubernetes.io/metadata.name": gateway_namespace}
                ),
                pod_selector=client.V1LabelSelector(
                    match_labels={GATEWAY_LABEL: "true", GATEWAY_SCOPE_LABEL: "shared"}
                ),
            )
        legacy = [
            peer
            for peer in database_peers
            if (peer.pod_selector.match_labels or {}).get(TENANT_LABEL)
        ]
        rule.to = [*non_database_peers, shared, *(legacy if retain_legacy else [])]
    networking.patch_namespaced_network_policy(
        name,
        namespace,
        {"spec": {"egress": policy.spec.egress}},
    )


def _wait_for_rollouts(apps: Any, namespace: str, deployments: list[str], timeout_seconds: int) -> None:
    deadline = time.monotonic() + timeout_seconds
    pending = set(deployments)
    while pending:
        for name in list(pending):
            deployment = apps.read_namespaced_deployment(name, namespace)
            desired = deployment.spec.replicas or 0
            status = deployment.status
            observed = status.observed_generation or 0
            generation = deployment.metadata.generation or 0
            if desired == 0 or (
                observed >= generation
                and (status.updated_replicas or 0) >= desired
                and (status.available_replicas or 0) >= desired
                and (status.unavailable_replicas or 0) == 0
            ):
                pending.remove(name)
        if not pending:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"sandbox database-proxy rollout timed out: {', '.join(sorted(pending))}")
        time.sleep(1)


def _has_legacy_standalone_clients(core: Any, namespace: str, tenant_id: str) -> bool:
    """Return true only for standalone clients that still target a legacy gateway.

    A claimed disposable Pod cannot be rolled like a Deployment, but newer Pods
    may already carry the shared gateway in their immutable serialized spec. Do
    not retain two Fargate replicas merely because such a migrated Pod exists.
    Malformed or missing metadata fails closed and retains the legacy gateway.
    """

    pods = core.list_namespaced_pod(
        namespace,
        label_selector=f"sandbox.platform/managed=true,{TENANT_LABEL}={tenant_id}",
    ).items
    expected_host = f"database-gateway.{os.getenv('GVISOR_APP_DATABASE_GATEWAY_NAMESPACE', 'gvisor-database-gateway')}.svc.cluster.local"
    for pod in pods:
        if any(reference.kind == "ReplicaSet" for reference in (pod.metadata.owner_references or [])):
            continue
        annotations = pod.metadata.annotations or {}
        serialized = annotations.get("sandbox.platform/spec") if isinstance(annotations, Mapping) else None
        if not isinstance(serialized, str):
            return True
        try:
            spec = json.loads(serialized)
        except (TypeError, ValueError):
            return True
        proxy = spec.get("database_proxy") if isinstance(spec, dict) else None
        if not isinstance(proxy, dict) or proxy.get("upstream_host") != expected_host:
            return True
    return False


def _mark_legacy_cleanup_ready(apps: Any, tenant_id: str) -> None:
    apps.patch_namespaced_deployment(
        f"tenant-{tenant_id}",
        os.getenv("GVISOR_APP_DATABASE_GATEWAY_NAMESPACE", "gvisor-database-gateway"),
        {"metadata": {"annotations": {MIGRATION_READY_ANNOTATION: "true"}}},
    )


def migrate_record(
    record: dict[str, Any],
    *,
    core: Any,
    apps: Any,
    networking: Any,
    policy_api: Any,
    rollout_timeout_seconds: int = 180,
) -> str:
    """Migrate one active tenant, deleting legacy compute only when no old client can remain."""

    tenant_id = str(record["tenant_id"])
    namespace = str(record["namespace"])
    database = load_tenant_database(tenant_id, str(record["database_secret_arn"]))
    access = reconcile_database_gateway(core, apps, networking, policy_api, namespace, database)
    gateway_namespace = os.getenv("GVISOR_APP_DATABASE_GATEWAY_NAMESPACE", "gvisor-database-gateway")
    _patch_tenant_egress(networking, namespace, gateway_namespace, retain_legacy=True)

    deployments = apps.list_namespaced_deployment(
        namespace,
        label_selector=f"sandbox.platform/managed=true,gvisor-sandbox/owner={tenant_id}",
    ).items
    platform = SandboxPlatform(
        namespace=namespace,
        service_account_name=os.getenv("GVISOR_APP_SANDBOX_SERVICE_ACCOUNT") or None,
        gpu_node_selector={},
        checkpoint_restore_enabled=os.getenv("GVISOR_APP_CHECKPOINT_RESTORE", "false").lower() == "true",
        checkpoint_helper_image=os.getenv("GVISOR_APP_CHECKPOINT_HELPER_IMAGE") or None,
        checkpoint_helper_config_map=os.getenv(
            "GVISOR_APP_CUDA_CHECKPOINT_CONFIG_MAP", CUDA_CHECKPOINT_CONFIG_MAP
        ),
    )
    names: list[str] = []
    for deployment in deployments:
        names.append(deployment.metadata.name)
        platform.configure_database_proxy(
            deployment.metadata.name,
            access.proxy(),
            access.environment(),
        )
    _wait_for_rollouts(apps, namespace, names, rollout_timeout_seconds)

    neutral_namespace = os.getenv("GVISOR_APP_NEUTRAL_POOL_NAMESPACE", "gvisor-instant-pool")
    old_standalone_client = _has_legacy_standalone_clients(core, namespace, tenant_id) or _has_legacy_standalone_clients(
        core, neutral_namespace, tenant_id
    )
    if old_standalone_client:
        _mark_legacy_cleanup_ready(apps, tenant_id)
        return "shared-ready-legacy-retained-for-running-disposable-sandbox"
    delete_legacy_tenant_gateway(core, apps, networking, policy_api, tenant_id)
    _patch_tenant_egress(networking, namespace, gateway_namespace, retain_legacy=False)
    return "completed"


def migrate_all(*, rollout_timeout_seconds: int = 180) -> dict[str, str]:
    """Migrate legacy gateways using only the MCP pod's existing IAM and RBAC."""

    from kubernetes import client, config

    if os.getenv("KUBERNETES_SERVICE_HOST"):
        config.load_incluster_config()
    else:
        config.load_kube_config()
    core = client.CoreV1Api()
    apps = client.AppsV1Api()
    networking = client.NetworkingV1Api()
    policy_api = client.PolicyV1Api()
    results: dict[str, str] = {}
    gateway_namespace = os.getenv("GVISOR_APP_DATABASE_GATEWAY_NAMESPACE", "gvisor-database-gateway")
    secret_prefix = os.getenv("GVISOR_APP_DATABASE_SECRET_PREFIX", "gvisor/tenants").strip("/")
    legacy = apps.list_namespaced_deployment(
        gateway_namespace,
        label_selector=f"{GATEWAY_LABEL}=true",
    ).items
    for deployment in legacy:
        match = re.fullmatch(r"tenant-([0-9a-f]{16,40})", deployment.metadata.name)
        if match is None:
            continue
        tenant_id = match.group(1)
        record = {
            "tenant_id": tenant_id,
            "namespace": f"tenant-{tenant_id}",
            "database_secret_arn": f"{secret_prefix}/{tenant_id}/postgres",
        }
        try:
            results[tenant_id] = migrate_record(
                record,
                core=core,
                apps=apps,
                networking=networking,
                policy_api=policy_api,
                rollout_timeout_seconds=rollout_timeout_seconds,
            )
        except Exception as exc:
            results[tenant_id] = f"failed:{type(exc).__name__}:{exc}"
    return results


def cleanup_retired_legacy_gateways(
    *,
    core: Any | None = None,
    apps: Any | None = None,
    networking: Any | None = None,
    policy_api: Any | None = None,
) -> dict[str, str]:
    """Delete migration-only gateways once their last old standalone client exits."""

    if core is None or apps is None or networking is None or policy_api is None:
        from kubernetes import client, config

        if os.getenv("KUBERNETES_SERVICE_HOST"):
            config.load_incluster_config()
        else:
            config.load_kube_config()
        core = client.CoreV1Api()
        apps = client.AppsV1Api()
        networking = client.NetworkingV1Api()
        policy_api = client.PolicyV1Api()

    results: dict[str, str] = {}
    gateway_namespace = os.getenv("GVISOR_APP_DATABASE_GATEWAY_NAMESPACE", "gvisor-database-gateway")
    neutral_namespace = os.getenv("GVISOR_APP_NEUTRAL_POOL_NAMESPACE", "gvisor-instant-pool")
    deployments = apps.list_namespaced_deployment(
        gateway_namespace,
        label_selector=f"{GATEWAY_LABEL}=true",
    ).items
    for deployment in deployments:
        match = re.fullmatch(r"tenant-([0-9a-f]{16,40})", deployment.metadata.name)
        if match is None:
            continue
        annotations = deployment.metadata.annotations or {}
        if annotations.get(MIGRATION_READY_ANNOTATION) != "true":
            continue
        tenant_id = match.group(1)
        namespace = f"tenant-{tenant_id}"
        try:
            if _has_legacy_standalone_clients(core, namespace, tenant_id) or _has_legacy_standalone_clients(
                core, neutral_namespace, tenant_id
            ):
                results[tenant_id] = "waiting-for-standalone-sandbox"
                continue
            delete_legacy_tenant_gateway(core, apps, networking, policy_api, tenant_id)
            try:
                _patch_tenant_egress(networking, namespace, gateway_namespace, retain_legacy=False)
            except Exception as exc:
                if getattr(exc, "status", None) != 404:
                    raise
            results[tenant_id] = "deleted"
        except Exception as exc:
            results[tenant_id] = f"failed:{type(exc).__name__}:{exc}"
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate tenant databases to the shared trusted PgBouncer gateway")
    parser.add_argument("--rollout-timeout-seconds", type=int, default=180)
    args = parser.parse_args()
    results = migrate_all(rollout_timeout_seconds=args.rollout_timeout_seconds)
    for tenant_id, status in sorted(results.items()):
        print(f"{tenant_id}\t{status}")
    if any(status.startswith("failed:") for status in results.values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
