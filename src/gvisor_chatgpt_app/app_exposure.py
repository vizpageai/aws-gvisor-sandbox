from __future__ import annotations

import builtins
import hashlib
import io
import os
import re
import tarfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any, Literal

from gvisor_sandbox.platform import KIND_LABEL, NAME_LABEL

AppKind = Literal["preview", "deployment"]
APP_RESOURCE_PREFIX = "APP#"
APP_DEPLOYMENT_RESERVATION_PREFIX = "APP_DEPLOYMENT#"
SAFE_APP_RE = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,22}[a-z0-9])?")
PUBLIC_ID_RE = re.compile(r"[a-f0-9]{16}")
RESERVED_PORTS = {2375, 2376, 5432}

# Published app copies are routed through the shared app router, which wakes a
# sleeping copy on the first request and puts it back to sleep when idle.
ROUTED_LABEL = "sandbox.gvisor.dev/app-routed"
PUBLIC_APP_LABEL = "sandbox.gvisor.dev/public-app"
ROUTE_HOSTNAME_ANNOTATION = "sandbox.gvisor.dev/app-hostname"
ROUTE_DEPLOYMENT_ANNOTATION = "sandbox.gvisor.dev/app-deployment"
ROUTE_ALWAYS_ON_ANNOTATION = "sandbox.gvisor.dev/app-always-on"
ROUTE_MIN_REPLICAS_ANNOTATION = "sandbox.gvisor.dev/app-min-replicas"
ROUTE_IDLE_SECONDS_ANNOTATION = "sandbox.gvisor.dev/app-idle-seconds"
ROUTE_LAST_REQUEST_ANNOTATION = "sandbox.gvisor.dev/app-last-request"
# Set on the app's Deployment when billing stopped it; the router will not wake
# a paused app until its owner changes its settings or scale.
APP_PAUSED_ANNOTATION = "sandbox.gvisor.dev/app-paused"


@dataclass(frozen=True)
class AppSize:
    """A reserved app copy size; small sizes may burst to 1 vCPU / 2 GiB."""

    cpu: str
    memory: str
    vcpu: float
    burst_cpu: str | None = None
    burst_memory: str | None = None


APP_SIZES: dict[str, AppSize] = {
    "0.1": AppSize("100m", "256Mi", 0.1, "1", "2Gi"),
    "0.25": AppSize("250m", "512Mi", 0.25, "1", "2Gi"),
    "0.5": AppSize("500m", "1Gi", 0.5, "1", "2Gi"),
    "1": AppSize("1", "2Gi", 1.0),
    "2": AppSize("2", "4Gi", 2.0),
    "4": AppSize("4", "8Gi", 4.0),
    "8": AppSize("8", "16Gi", 8.0),
    "16": AppSize("16", "32Gi", 16.0),
}
DEFAULT_APP_SIZE = "0.1"


def app_size_key(cpu: float | str) -> str:
    """Normalize a requested vCPU amount to an APP_SIZES key."""

    try:
        value = float(cpu)
    except (TypeError, ValueError):
        raise ValueError("cpu must be a number") from None
    for key, size in APP_SIZES.items():
        if abs(size.vcpu - value) < 1e-9:
            return key
    raise ValueError("cpu must be one of " + ", ".join(APP_SIZES))


def max_app_vcpu(plan_name: str) -> float:
    """Every plan may reserve up to 1 vCPU per copy; Advanced up to 16."""

    default = "16" if plan_name == "advanced" else "1"
    value = float(os.getenv(f"GVISOR_APP_{plan_name.upper()}_MAX_APP_CPU", default))
    if not 0.1 <= value <= 16:
        raise ValueError("maximum app vCPU must be between 0.1 and 16")
    return value


def authorize_app_size(cpu: float | str, plan_name: str) -> str:
    key = app_size_key(cpu)
    limit = max_app_vcpu(plan_name)
    if APP_SIZES[key].vcpu > limit:
        hint = "" if plan_name == "advanced" else "; the Advanced plan allows up to 16"
        raise PermissionError(f"this account allows at most {limit:g} vCPU per app copy{hint}")
    return key


def app_rate_microusd_hour(size_key: str) -> int:
    """Per-copy price: the reserved vCPU, pro-rata, at the small vCPU-hour rate."""

    per_vcpu = int(os.getenv("GVISOR_APP_CPU_SMALL_RATE_MICROUSD_HOUR", "80000"))
    return max(1, round(APP_SIZES[size_key].vcpu * per_vcpu))


def app_idle_seconds() -> int:
    value = int(os.getenv("GVISOR_APP_PUBLIC_APP_IDLE_SECONDS", "900"))
    if not 60 <= value <= 86400:
        raise RuntimeError("public app idle timeout must be between 60 and 86400 seconds")
    return value
SENSITIVE_RELEASE_NAMES = {
    ".env",
    ".npmrc",
    ".pypirc",
    "auth.json",
    "credentials",
    "id_dsa",
    "id_ed25519",
    "id_rsa",
}


def feature_enabled() -> bool:
    return os.getenv("GVISOR_APP_PUBLIC_APPS_ENABLED", "false").lower() in {"1", "true", "yes"}


def previews_enabled() -> bool:
    return feature_enabled() and os.getenv("GVISOR_APP_PUBLIC_APP_PREVIEWS_ENABLED", "false").lower() in {
        "1",
        "true",
        "yes",
    }


def deployments_enabled() -> bool:
    return feature_enabled() and os.getenv("GVISOR_APP_PUBLIC_APP_DEPLOYMENTS_ENABLED", "false").lower() in {
        "1",
        "true",
        "yes",
    }


def scaling_enabled() -> bool:
    return deployments_enabled() and os.getenv("GVISOR_APP_PUBLIC_APP_SCALING_ENABLED", "false").lower() in {
        "1",
        "true",
        "yes",
    }


def safe_app_name(value: str) -> str:
    normalized = value.strip().lower()
    if not SAFE_APP_RE.fullmatch(normalized):
        raise ValueError("app name must be 1-24 lowercase letters, numbers, or hyphens")
    return normalized


def safe_public_port(value: int) -> int:
    port = int(value)
    if not 1024 <= port <= 49151 or port in RESERVED_PORTS:
        raise ValueError("public port must be 1024-49151 and cannot be a reserved platform port")
    return port


def safe_health_path(value: str) -> str:
    if not value.startswith("/") or len(value) > 256 or any(ord(character) < 32 for character in value):
        raise ValueError("health path must be an absolute path of at most 256 characters")
    if "?" in value or "#" in value:
        raise ValueError("health path cannot contain a query string or fragment")
    return value


def safe_source_path(value: str) -> str:
    normalized = "/" + value.strip().lstrip("/")
    normalized = normalized.rstrip("/") or "/workspace"
    if normalized != "/workspace" and not normalized.startswith("/workspace/"):
        raise ValueError("source path must stay within /workspace")
    if any(part in {"", ".", ".."} for part in normalized.removeprefix("/").split("/")):
        raise ValueError("source path must be normalized without traversal")
    return normalized


def validate_release_archive(content: bytes, *, maximum_bytes: int, maximum_files: int) -> None:
    if not content or len(content) > maximum_bytes:
        raise ValueError(f"application release must be 1-{maximum_bytes} bytes")
    total = 0
    count = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(content), mode="r:gz") as archive:
            for member in archive:
                count += 1
                if count > maximum_files:
                    raise ValueError(f"application release exceeds {maximum_files} files")
                if member.name in {".", "./"}:
                    continue
                path = member.name.removeprefix("./")
                parts = [part for part in path.split("/") if part]
                if member.name.startswith("/") or any(part in {".", ".."} for part in parts):
                    raise ValueError("application release contains an unsafe path")
                if member.islnk() or member.isdev():
                    raise ValueError("application release cannot contain hard links or device files")
                if member.issym():
                    link = PurePosixPath(member.linkname)
                    if link.is_absolute():
                        raise ValueError("application release contains an unsafe symbolic link")
                    resolved: list[str] = []
                    for part in PurePosixPath(path).parent.joinpath(link).parts:
                        if part in {"", "."}:
                            continue
                        if part == "..":
                            if not resolved:
                                raise ValueError("application release contains an unsafe symbolic link")
                            resolved.pop()
                        else:
                            resolved.append(part)
                    if not resolved:
                        raise ValueError("application release contains an unsafe symbolic link")
                lowered = [part.lower() for part in parts]
                if any(part in SENSITIVE_RELEASE_NAMES or part.startswith(".env.") for part in lowered):
                    raise ValueError("application release contains a blocked credential file")
                if member.isfile():
                    total += member.size
                    if total > maximum_bytes * 4:
                        raise ValueError("application release expands beyond the configured limit")
    except (tarfile.TarError, OSError) as exc:
        raise ValueError("application release is not a valid gzip tar archive") from exc


@dataclass(frozen=True)
class PublicApp:
    tenant_id: str
    name: str
    kind: AppKind
    sandbox: str
    internal_sandbox: str
    namespace: str
    public_id: str
    port: int
    health_path: str
    hostname: str
    status: str = "ready"
    source_sandbox: str | None = None
    release_key: str | None = None
    start_command: builtins.list[str] | None = None
    storage: str | None = None
    replicas: int = 1
    expires_at: int | None = None
    created_at: str = ""
    # Empty size marks a copy published before sizes existed: it keeps its
    # original fixed size, dedicated route and always-on behaviour.
    size: str = ""
    always_on: bool = True
    autoscale: bool = False
    min_replicas: int = 1
    max_replicas: int = 1

    @property
    def routed(self) -> bool:
        return self.kind == "deployment" and bool(self.size)

    @property
    def resource_name(self) -> str:
        if not PUBLIC_ID_RE.fullmatch(self.public_id):
            raise ValueError("public app ID is invalid")
        return f"gvs-app-{self.public_id}"

    def public(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "name": self.name,
            "kind": self.kind,
            "sandbox": self.sandbox,
            "port": self.port,
            "health_path": self.health_path,
            "url": f"https://{self.hostname}",
            "status": self.status,
            "replicas": self.replicas,
            "expires_at": self.expires_at,
            "created_at": self.created_at,
        }
        if self.source_sandbox:
            result["source_sandbox"] = self.source_sandbox
        if self.release_key:
            result["release"] = self.release_key.rsplit("/", 1)[-1].removesuffix(".tar.gz")
        if self.routed:
            size = APP_SIZES[self.size]
            result.update(
                {
                    "cpu": size.vcpu,
                    "memory": size.memory,
                    "burst": {"cpu": size.burst_cpu, "memory": size.burst_memory} if size.burst_cpu else None,
                    "always_on": self.always_on,
                    "sleeps_after_idle_minutes": None if self.always_on else app_idle_seconds() // 60,
                    "autoscale": self.autoscale,
                    "min_replicas": self.min_replicas,
                    "max_replicas": self.max_replicas if self.autoscale else self.replicas,
                    "price_per_copy_hour_usd": app_rate_microusd_hour(self.size) / 1_000_000,
                }
            )
        return result


class PublicAppStore:
    """Tenant-keyed public-app registrations in the existing control-plane table."""

    def __init__(self, table: Any) -> None:
        self.table = table

    @classmethod
    def from_environment(cls) -> PublicAppStore:
        import boto3

        name = os.getenv("GVISOR_APP_PUBLIC_APP_TABLE") or os.environ["GVISOR_APP_AUTOMATION_TABLE"]
        table = boto3.resource("dynamodb", region_name=os.getenv("AWS_REGION", "us-east-1")).Table(name)
        return cls(table)

    def create(self, app: PublicApp) -> PublicApp:
        maximum = int(os.getenv("GVISOR_APP_PUBLIC_APP_MAX_PER_TENANT", "3"))
        if not 1 <= maximum <= 50:
            raise RuntimeError("public app quota must be between 1 and 50")
        if len(self.list(app.tenant_id)) >= maximum:
            raise PermissionError(f"public app quota reached ({maximum})")
        item = {
            "tenant_id": app.tenant_id,
            "resource_key": f"{APP_RESOURCE_PREFIX}{safe_app_name(app.name)}",
            "resource_type": "public_app",
            "name": app.name,
            "kind": app.kind,
            "sandbox": app.sandbox,
            "internal_sandbox": app.internal_sandbox,
            "namespace": app.namespace,
            "public_id": app.public_id,
            "port": app.port,
            "health_path": app.health_path,
            "hostname": app.hostname,
            "status": app.status,
            "source_sandbox": app.source_sandbox or "",
            "release_key": app.release_key or "",
            "start_command": app.start_command or [],
            "storage": app.storage or "",
            "replicas": app.replicas,
            "size": app.size,
            "always_on": app.always_on,
            "autoscale": app.autoscale,
            "min_replicas": app.min_replicas,
            "max_replicas": app.max_replicas,
            "expires_at": app.expires_at or 0,
            "created_at": app.created_at or datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if app.kind == "preview" and app.expires_at:
            shard = int(hashlib.sha256(app.tenant_id.encode()).hexdigest(), 16) % 16
            item["dispatch_partition"] = f"due-{shard:02d}"
            item["next_run"] = app.expires_at
        self.table.put_item(Item=item, ConditionExpression="attribute_not_exists(resource_key)")
        return self.get(app.tenant_id, app.name)

    def reserve_deployment(
        self,
        tenant_id: str,
        name: str,
        owner_token: str,
        *,
        lease_seconds: int = 900,
    ) -> bool:
        """Acquire a short-lived, tenant-scoped app deployment reservation.

        The separate key keeps incomplete deployments out of the public app
        listing.  An expired reservation can be replaced immediately; DynamoDB
        TTL deletion is intentionally not required for crash recovery.
        """

        from botocore.exceptions import ClientError

        if not owner_token or len(owner_token) > 128:
            raise ValueError("deployment reservation owner token is invalid")
        if not 60 <= lease_seconds <= 3600:
            raise ValueError("deployment reservation lease must be between 60 and 3600 seconds")
        normalized = safe_app_name(name)
        now = int(time.time())
        try:
            self.table.put_item(
                Item={
                    "tenant_id": tenant_id,
                    "resource_key": f"{APP_DEPLOYMENT_RESERVATION_PREFIX}{normalized}",
                    "resource_type": "public_app_deployment_reservation",
                    "name": normalized,
                    "owner_token": owner_token,
                    "lease_expires": now + lease_seconds,
                    "expires_at": now + lease_seconds,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
                ConditionExpression="attribute_not_exists(resource_key) OR lease_expires < :now",
                ExpressionAttributeValues={":now": now},
            )
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    def wait_for_deployment(self, tenant_id: str, name: str, *, timeout_seconds: int = 660) -> PublicApp:
        """Wait for the owner of an active reservation to publish the app record."""

        if not 1 <= timeout_seconds <= 3600:
            raise ValueError("deployment wait timeout must be between 1 and 3600 seconds")
        normalized = safe_app_name(name)
        reservation_key = f"{APP_DEPLOYMENT_RESERVATION_PREFIX}{normalized}"
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            try:
                return self.get(tenant_id, normalized)
            except KeyError:
                reservation = self.table.get_item(
                    Key={"tenant_id": tenant_id, "resource_key": reservation_key},
                    ConsistentRead=True,
                ).get("Item")
                if not reservation or int(reservation.get("lease_expires") or 0) < int(time.time()):
                    raise RuntimeError("the concurrent application deployment failed; retry the deployment") from None
                time.sleep(0.5)
        raise TimeoutError("the concurrent application deployment is still in progress")

    def release_deployment(self, tenant_id: str, name: str, owner_token: str) -> None:
        """Release a reservation without deleting a newer owner's replacement lease."""

        from botocore.exceptions import ClientError

        try:
            self.table.delete_item(
                Key={
                    "tenant_id": tenant_id,
                    "resource_key": f"{APP_DEPLOYMENT_RESERVATION_PREFIX}{safe_app_name(name)}",
                },
                ConditionExpression="owner_token = :owner",
                ExpressionAttributeValues={":owner": owner_token},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise

    def get(self, tenant_id: str, name: str) -> PublicApp:
        item = self.table.get_item(
            Key={"tenant_id": tenant_id, "resource_key": f"{APP_RESOURCE_PREFIX}{safe_app_name(name)}"},
            ConsistentRead=True,
        ).get("Item")
        if not item:
            raise KeyError(f"public app {name!r} does not exist")
        return self._app(item)

    def list(self, tenant_id: str) -> builtins.list[PublicApp]:
        response = self.table.query(
            KeyConditionExpression="tenant_id = :tenant AND begins_with(resource_key, :prefix)",
            ExpressionAttributeValues={":tenant": tenant_id, ":prefix": APP_RESOURCE_PREFIX},
            ConsistentRead=True,
        )
        return [self._app(item) for item in response.get("Items", [])]

    def delete(self, tenant_id: str, name: str) -> PublicApp:
        app = self.get(tenant_id, name)
        self.table.delete_item(
            Key={"tenant_id": tenant_id, "resource_key": f"{APP_RESOURCE_PREFIX}{app.name}"},
            ConditionExpression="attribute_exists(resource_key)",
        )
        return app

    def update_replicas(
        self,
        tenant_id: str,
        name: str,
        replicas: int,
        *,
        expected_replicas: int,
    ) -> PublicApp:
        if replicas < 1:
            raise ValueError("application replicas must be at least 1")
        self.table.update_item(
            Key={"tenant_id": tenant_id, "resource_key": f"{APP_RESOURCE_PREFIX}{safe_app_name(name)}"},
            UpdateExpression="SET #replicas=:replicas, updated_at=:updated",
            ConditionExpression=(
                "attribute_exists(resource_key) AND #kind=:deployment AND "
                "(#replicas=:expected OR (attribute_not_exists(#replicas) AND :expected=:one))"
            ),
            ExpressionAttributeNames={"#kind": "kind", "#replicas": "replicas"},
            ExpressionAttributeValues={
                ":replicas": replicas,
                ":expected": expected_replicas,
                ":one": 1,
                ":updated": datetime.now(timezone.utc).isoformat(),
                ":deployment": "deployment",
            },
        )
        return self.get(tenant_id, name)

    def update_settings(
        self,
        tenant_id: str,
        name: str,
        *,
        always_on: bool,
        autoscale: bool,
        min_replicas: int,
        max_replicas: int,
        replicas: int,
    ) -> PublicApp:
        if not 1 <= min_replicas <= max_replicas or replicas < 1:
            raise ValueError("replica settings are invalid")
        self.table.update_item(
            Key={"tenant_id": tenant_id, "resource_key": f"{APP_RESOURCE_PREFIX}{safe_app_name(name)}"},
            UpdateExpression=(
                "SET always_on=:always_on, autoscale=:autoscale, min_replicas=:min, "
                "max_replicas=:max, #replicas=:replicas, updated_at=:updated"
            ),
            ConditionExpression="attribute_exists(resource_key) AND #kind=:deployment",
            ExpressionAttributeNames={"#kind": "kind", "#replicas": "replicas"},
            ExpressionAttributeValues={
                ":always_on": always_on,
                ":autoscale": autoscale,
                ":min": min_replicas,
                ":max": max_replicas,
                ":replicas": replicas,
                ":updated": datetime.now(timezone.utc).isoformat(),
                ":deployment": "deployment",
            },
        )
        return self.get(tenant_id, name)

    def expired(self, now: int, *, shards: int = 16, limit: int = 50) -> builtins.list[PublicApp]:
        items: builtins.list[PublicApp] = []
        for shard in range(shards):
            response = self.table.query(
                IndexName="due-index",
                KeyConditionExpression="dispatch_partition = :partition AND next_run <= :now",
                FilterExpression="resource_type = :type",
                ExpressionAttributeValues={
                    ":partition": f"due-{shard:02d}",
                    ":now": now,
                    ":type": "public_app",
                },
                Limit=max(1, limit - len(items)),
            )
            items.extend(self._app(item) for item in response.get("Items", []))
            if len(items) >= limit:
                break
        return items[:limit]

    def claim_expired(self, app: PublicApp, now: int) -> bool:
        from botocore.exceptions import ClientError

        try:
            self.table.update_item(
                Key={"tenant_id": app.tenant_id, "resource_key": f"{APP_RESOURCE_PREFIX}{app.name}"},
                UpdateExpression="SET cleanup_lease_expires=:lease",
                ConditionExpression=(
                    "expires_at <= :now AND (attribute_not_exists(cleanup_lease_expires) "
                    "OR cleanup_lease_expires < :now)"
                ),
                ExpressionAttributeValues={":lease": now + 300, ":now": now},
            )
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    @staticmethod
    def _app(item: dict[str, Any]) -> PublicApp:
        return PublicApp(
            tenant_id=str(item["tenant_id"]),
            name=str(item["name"]),
            kind=str(item["kind"]),  # type: ignore[arg-type]
            sandbox=str(item["sandbox"]),
            internal_sandbox=str(item["internal_sandbox"]),
            namespace=str(item["namespace"]),
            public_id=str(item["public_id"]),
            port=int(item["port"]),
            health_path=str(item.get("health_path") or "/"),
            hostname=str(item["hostname"]),
            status=str(item.get("status") or "ready"),
            source_sandbox=str(item.get("source_sandbox") or "") or None,
            release_key=str(item.get("release_key") or "") or None,
            start_command=[str(value) for value in item.get("start_command", [])] or None,
            storage=str(item.get("storage") or "") or None,
            replicas=int(item.get("replicas") or 1),
            expires_at=int(item.get("expires_at") or 0) or None,
            created_at=str(item.get("created_at") or ""),
            size=str(item.get("size") or ""),
            always_on=bool(item.get("always_on", True)),
            autoscale=bool(item.get("autoscale", False)),
            min_replicas=int(item.get("min_replicas") or 1),
            max_replicas=int(item.get("max_replicas") or 1),
        )


class PublicAppResources:
    """Controller-owned Service, Ingress, and ingress-only NetworkPolicy."""

    def __init__(self, core: Any, networking: Any, autoscaling: Any | None = None) -> None:
        self.core = core
        self.networking = networking
        self._autoscaling = autoscaling

    @property
    def autoscaling(self) -> Any:
        if self._autoscaling is None:
            from kubernetes import client

            self._autoscaling = client.AutoscalingV2Api()
        return self._autoscaling

    @classmethod
    def from_platform(cls, platform: Any) -> PublicAppResources:
        from kubernetes import client

        return cls(platform._core_api(), client.NetworkingV1Api())

    @staticmethod
    def _reconcile(create: Any, patch: Any) -> None:
        try:
            create()
        except Exception as exc:
            if getattr(exc, "status", None) != 409:
                raise
            patch()

    def apply(self, app: PublicApp) -> None:
        from kubernetes import client

        labels = {
            "app.kubernetes.io/managed-by": "gvisor-chatgpt-app",
            PUBLIC_APP_LABEL: app.public_id,
        }
        service_labels = dict(labels)
        service_annotations: dict[str, str] = {}
        if app.routed:
            service_labels[ROUTED_LABEL] = "true"
            service_annotations = {
                ROUTE_HOSTNAME_ANNOTATION: app.hostname,
                ROUTE_DEPLOYMENT_ANNOTATION: app.internal_sandbox,
                ROUTE_ALWAYS_ON_ANNOTATION: "true" if app.always_on else "false",
                ROUTE_MIN_REPLICAS_ANNOTATION: str(app.min_replicas if app.autoscale else app.replicas),
                ROUTE_IDLE_SECONDS_ANNOTATION: str(app_idle_seconds()),
                # Any settings change counts as activity, so it never sleeps at once.
                ROUTE_LAST_REQUEST_ANNOTATION: str(int(time.time())),
            }
        service = client.V1Service(
            metadata=client.V1ObjectMeta(
                name=app.resource_name,
                namespace=app.namespace,
                labels=service_labels,
                annotations=service_annotations or None,
            ),
            spec=client.V1ServiceSpec(
                type="ClusterIP",
                selector={NAME_LABEL: app.internal_sandbox, KIND_LABEL: "sandbox"},
                ports=[client.V1ServicePort(name="http", port=app.port, target_port=app.port, protocol="TCP")],
            ),
        )
        self._reconcile(
            lambda: self.core.create_namespaced_service(app.namespace, service),
            lambda: self.core.patch_namespaced_service(app.resource_name, app.namespace, service),
        )

        cidrs = [
            value.strip() for value in os.getenv("GVISOR_APP_PUBLIC_APP_INGRESS_CIDRS", "").split(",") if value.strip()
        ]
        if not cidrs:
            raise RuntimeError("GVISOR_APP_PUBLIC_APP_INGRESS_CIDRS must identify the ALB source subnets")
        peers = [client.V1NetworkPolicyPeer(ip_block=client.V1IPBlock(cidr=cidr)) for cidr in cidrs]
        policy = client.V1NetworkPolicy(
            metadata=client.V1ObjectMeta(name=app.resource_name, namespace=app.namespace, labels=labels),
            spec=client.V1NetworkPolicySpec(
                pod_selector=client.V1LabelSelector(
                    match_labels={NAME_LABEL: app.internal_sandbox, KIND_LABEL: "sandbox"}
                ),
                policy_types=["Ingress"],
                ingress=[
                    client.V1NetworkPolicyIngressRule(
                        _from=peers,
                        ports=[client.V1NetworkPolicyPort(port=app.port, protocol="TCP")],
                    )
                ],
            ),
        )
        self._reconcile(
            lambda: self.networking.create_namespaced_network_policy(app.namespace, policy),
            lambda: self.networking.patch_namespaced_network_policy(app.resource_name, app.namespace, policy),
        )

        if app.routed:
            # The shared wildcard route reaches this Service through the app
            # router, so a routed copy needs no load-balancer rule of its own.
            self.apply_autoscaler(app)
            return

        annotations = {
            "alb.ingress.kubernetes.io/group.name": os.getenv("GVISOR_APP_PUBLIC_APP_ALB_GROUP", "gvisor-public"),
            "alb.ingress.kubernetes.io/scheme": "internet-facing",
            "alb.ingress.kubernetes.io/target-type": "ip",
            "alb.ingress.kubernetes.io/listen-ports": '[{"HTTPS":443}]',
            "alb.ingress.kubernetes.io/healthcheck-path": app.health_path,
            "alb.ingress.kubernetes.io/success-codes": "200-399",
        }
        certificate = os.getenv("GVISOR_APP_PUBLIC_APP_CERTIFICATE_ARN", "").strip()
        if certificate:
            annotations["alb.ingress.kubernetes.io/certificate-arn"] = certificate
        ingress = client.V1Ingress(
            metadata=client.V1ObjectMeta(
                name=app.resource_name,
                namespace=app.namespace,
                labels=labels,
                annotations=annotations,
            ),
            spec=client.V1IngressSpec(
                ingress_class_name="alb",
                rules=[
                    client.V1IngressRule(
                        host=app.hostname,
                        http=client.V1HTTPIngressRuleValue(
                            paths=[
                                client.V1HTTPIngressPath(
                                    path="/",
                                    path_type="Prefix",
                                    backend=client.V1IngressBackend(
                                        service=client.V1IngressServiceBackend(
                                            name=app.resource_name,
                                            port=client.V1ServiceBackendPort(number=app.port),
                                        )
                                    ),
                                )
                            ]
                        ),
                    )
                ],
            ),
        )
        self._reconcile(
            lambda: self.networking.create_namespaced_ingress(app.namespace, ingress),
            lambda: self.networking.patch_namespaced_ingress(app.resource_name, app.namespace, ingress),
        )

    def apply_autoscaler(self, app: PublicApp) -> None:
        """Create, update or remove the app's CPU autoscaler to match its settings."""

        from kubernetes import client

        if not app.autoscale:
            self.delete_autoscaler(app)
            return
        target = int(os.getenv("GVISOR_APP_PUBLIC_APP_AUTOSCALE_CPU_PERCENT", "70"))
        if not 10 <= target <= 1000:
            raise RuntimeError("app autoscale CPU target must be between 10 and 1000 percent")
        autoscaler = client.V2HorizontalPodAutoscaler(
            metadata=client.V1ObjectMeta(
                name=app.resource_name,
                namespace=app.namespace,
                labels={"app.kubernetes.io/managed-by": "gvisor-chatgpt-app", PUBLIC_APP_LABEL: app.public_id},
            ),
            spec=client.V2HorizontalPodAutoscalerSpec(
                scale_target_ref=client.V2CrossVersionObjectReference(
                    api_version="apps/v1", kind="Deployment", name=app.internal_sandbox
                ),
                min_replicas=app.min_replicas,
                max_replicas=app.max_replicas,
                metrics=[
                    client.V2MetricSpec(
                        type="Resource",
                        resource=client.V2ResourceMetricSource(
                            name="cpu",
                            target=client.V2MetricTarget(type="Utilization", average_utilization=target),
                        ),
                    )
                ],
            ),
        )
        self._reconcile(
            lambda: self.autoscaling.create_namespaced_horizontal_pod_autoscaler(app.namespace, autoscaler),
            lambda: self.autoscaling.patch_namespaced_horizontal_pod_autoscaler(
                app.resource_name, app.namespace, autoscaler
            ),
        )

    def delete_autoscaler(self, app: PublicApp) -> None:
        try:
            self.autoscaling.delete_namespaced_horizontal_pod_autoscaler(app.resource_name, app.namespace)
        except Exception as exc:
            if getattr(exc, "status", None) != 404:
                raise

    def delete(self, app: PublicApp) -> None:
        if app.routed:
            self.delete_autoscaler(app)
        operations = (
            lambda: self.networking.delete_namespaced_ingress(app.resource_name, app.namespace),
            lambda: self.networking.delete_namespaced_network_policy(app.resource_name, app.namespace),
            lambda: self.core.delete_namespaced_service(app.resource_name, app.namespace),
        )
        failures: list[Exception] = []
        for operation in operations:
            try:
                operation()
            except Exception as exc:
                if getattr(exc, "status", None) != 404:
                    failures.append(exc)
        if failures:
            raise failures[0]


def preview_expiration(seconds: int) -> int:
    maximum = int(os.getenv("GVISOR_APP_PUBLIC_APP_PREVIEW_MAX_SECONDS", "86400"))
    if not 300 <= seconds <= maximum <= 604800:
        raise ValueError(f"preview expiration must be between 300 and {maximum} seconds")
    return int(time.time()) + seconds
