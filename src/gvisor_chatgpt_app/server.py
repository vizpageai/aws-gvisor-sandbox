from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import html
import json
import logging
import math
import mimetypes
import os
import re
import secrets
import shlex
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Literal, ParamSpec, TypeVar

import jwt
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from mcp.server.auth.middleware.auth_context import auth_context_var, get_access_token
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import AnyHttpUrl, TypeAdapter
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response, StreamingResponse

from gvisor_sandbox import (
    GPU,
    CommandStillRunning,
    ComputeResources,
    DatabaseProxy,
    EBSBlockStorage,
    EphemeralWorkspace,
    SandboxPlatform,
    SandboxSpec,
    SecurityProfile,
)

from . import email_prefs
from . import images as sandbox_images
from .app_exposure import (
    APP_PAUSED_ANNOTATION,
    APP_SIZES,
    PublicApp,
    PublicAppResources,
    PublicAppStore,
    app_rate_microusd_hour,
    authorize_app_size,
    deployments_enabled,
    preview_expiration,
    previews_enabled,
    safe_app_name,
    safe_health_path,
    safe_public_port,
    safe_source_path,
    scaling_enabled,
    validate_release_archive,
)
from .app_exposure import (
    feature_enabled as public_apps_enabled,
)
from .billing import (
    PLANS,
    BillingStore,
    Plan,
    billing_enabled,
    billing_interval,
    credit_cents,
    credit_line_item,
    hourly_rate_microusd,
    launch_offer_coupon,
    launch_offer_public,
    max_sandbox_cpu,
    process_stripe_event,
    stripe_client_module,
    subscription_price_id,
)
from .billing import (
    plan as billing_plan,
)
from .control_plane import (
    Action,
    AutomationKind,
    ControlPlaneStore,
    ShutdownPolicy,
    StartupPolicy,
    build_automation,
    issue_capability_token,
    safe_name,
    verify_capability_token,
)
from .database import (
    TenantDatabase,
    database_enabled,
    load_tenant_database,
    provision_tenant_database,
)
from .database_gateway import (
    GatewayAccess,
    database_gateway_enabled,
    gateway_access,
    reconcile_database_gateway,
)
from .database_gateway_migration import cleanup_retired_legacy_gateways
from .request_guard import DistributedRequestGuard, operation_is_write

LOGGER = logging.getLogger(__name__)

CUDA_CHECKPOINT_SHA256 = "707fa7f54136824d6c1d6dd724b9b1717610f831033c00d06da474de363a06db"
CUDA_CHECKPOINT_CONFIG_MAP = f"gvisor-cuda-checkpoint-{CUDA_CHECKPOINT_SHA256[:12]}"

APP_VERSION = "0.8.0"
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
DELETE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)
OPEN_WORLD_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
OVERWRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)
OPEN_WORLD_DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)

# These tools remain available to the website or private developer deployments,
# but are not eligible for the public ChatGPT/Codex plugin catalog. The public
# catalog must not initiate digital-service commerce or return authentication
# secrets such as capability tokens, device codes, and signed private URLs.
PUBLIC_PLUGIN_EXCLUDED_TOOLS = frozenset(
    {
        "list_subscription_plans",
        "create_subscription_checkout",
        "purchase_compute_credits",
        "create_billing_portal",
        "issue_sandbox_control_capability",
        "start_codex_device_login",
        "get_codex_login_status",
        "start_codex_session",
        "create_private_object_url",
        # Codex sign-in needs the device-login tools above, so a public Codex
        # sandbox would be a dead end for reviewers and users.
        "create_codex_sandbox",
        # Terminal sessions run on tmux, which only the Codex image ships; in
        # every public environment they would fail.
        "list_terminal_sessions",
        "start_terminal_session",
        "read_terminal_session",
        "write_terminal_session",
        "resize_terminal_session",
        "close_terminal_session",
    }
)
MAX_CODE_BYTES = 256_000
MAX_TEXT_BYTES = 1_000_000
MAX_OUTPUT_CHARS = 100_000
INTERNAL_SANDBOX_RE = re.compile(r"cgpt-([0-9a-f]{16}|[0-9a-f]{24})-([a-z0-9](?:[-a-z0-9]{0,28}[a-z0-9])?)")
BLENDER_IMAGE = "045064753427.dkr.ecr.us-east-1.amazonaws.com/gvisor-sandbox-blender@sha256:8a208964c25b9fa02aac9e8804b44858dd341e3109ff47e5a2f45a9f20bd11c5"
CPU_IMAGE_ALIASES = {
    "python": "docker.io/library/python@sha256:dd29372629eeba2dd003fd9e9d35a5b8236c44727875a0364254b5127af88e65",
    "node": "docker.io/library/node@sha256:3638d9a6fe4030bd716be989438248074489337ba3275657f93595428be4fc03",
    "cpp": "docker.io/library/gcc@sha256:3ae15afe768b06d0c0fe088d822ba5f8045c26630bdacc8d8e7713cf5d8e7289",
    "rust": "docker.io/library/rust@sha256:f75071363e7f4771769d4cf81b1b7b290e607f4d4459e8731f6abdcee9982dc8",
    "blender": BLENDER_IMAGE,
}
CPU_IMAGE_TAG_ALIASES = {
    "python:3.12-slim": "python",
    "node:24-slim": "node",
    "gcc:15.2.0": "cpp",
    "rust:1.91-slim": "rust",
}
DEFAULT_CPU_IMAGE = CPU_IMAGE_ALIASES["python"]
DEFAULT_GPU_IMAGE = "045064753427.dkr.ecr.us-east-1.amazonaws.com/gvisor-sandbox-environments@sha256:c0002fce939def52def3d00a8bf9c3e9cd0d26f1ae89b215db64c50123b5dd2c"
GPU_IMAGE_ALIASES = {
    "cuda": DEFAULT_GPU_IMAGE,
    "blender-gpu": BLENDER_IMAGE,
}
BLENDER_RENDER_GUIDANCE = (
    "Start renders longer than a minute in the background (nohup blender -b ... > render.log 2>&1 &) "
    "and poll the log, so a command timeout does not leave an orphaned render; stop any earlier "
    "render (pkill -f blender) before starting a new one, because concurrent renders share the CPU."
)
CPU_IMAGE_DESCRIPTIONS = {
    "python": "Python 3.12",
    "node": "Node.js 24",
    "cpp": "GCC C/C++ toolchain",
    "rust": "Rust toolchain",
    "blender": (
        "Blender headless modeling, export, CPU rendering, and external FFmpeg encoding. "
        "Use Cycles or Workbench for CPU renders; Eevee is not optimized "
        "for the headless CPU runtime. For the fastest warm start, use "
        "startup_class=instant, security_profile=restricted, memory_gib=2, "
        "and workspace_size_gib=4. " + BLENDER_RENDER_GUIDANCE
    ),
}
GPU_IMAGE_DESCRIPTIONS = {
    "cuda": "CUDA 12.8 development environment",
    "blender-gpu": (
        "Blender with an attached GPU for Cycles CUDA rendering. Cycles is preconfigured "
        "for the GPU: set scene.render.engine = 'CYCLES' and scene.cycles.device = 'GPU' "
        "(about 2-3x faster than the CPU). " + BLENDER_RENDER_GUIDANCE
    ),
}
DEFAULT_CODEX_IMAGE = "045064753427.dkr.ecr.us-east-1.amazonaws.com/gvisor-sandbox-environments@sha256:ca7ee2bcd059fbeac67d706502611a1a1754f5668973b2b2e0f6e3a04bb1350f"
TENANT_RESOURCES_VERSION = "20261222.1"
NEUTRAL_POOL_NAMESPACE_DEFAULT = "gvisor-instant-pool"
LEGACY_PROVIDER_ENVIRONMENT = (
    "AWS_REGION",
    "AWS_DEFAULT_REGION",
    "SANDBOX_S3_BUCKET",
    "SANDBOX_S3_PREFIX",
    "SANDBOX_S3_URI",
    "SANDBOX_ARTIFACT_S3_PREFIX",
)
ON_DEMAND_NODE_SELECTOR = {"karpenter.sh/capacity-type": "on-demand"}
_TENANT_RECORD_CACHE: ContextVar[tuple[str, str, float, dict[str, str]] | None] = ContextVar(
    "gvisor_tenant_record_cache", default=None
)
_NEUTRAL_POOL_RECONCILE_LOCK = threading.Lock()


@dataclass(frozen=True)
class GPUProfile:
    """Public GPU capability mapped to a private Karpenter instance choice."""

    type: str
    model: str
    memory_gb: int
    gpu_fraction: str
    selector_key: str
    selector_value: str
    runtime_supported: bool = True
    unavailable_reason: str | None = None

    def public(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "model": self.model,
            "memory_gb": self.memory_gb,
            "gpu_fraction": self.gpu_fraction,
        }


GPU_PROFILES = {
    profile.type: profile
    for profile in (
        GPUProfile("t4-16gb", "NVIDIA T4", 16, "1", "karpenter.k8s.aws/instance-family", "g4dn"),
        GPUProfile("a10g-24gb", "NVIDIA A10G", 24, "1", "karpenter.k8s.aws/instance-family", "g5"),
        GPUProfile("l4-24gb", "NVIDIA L4", 24, "1", "karpenter.k8s.aws/instance-family", "g6"),
        GPUProfile(
            "l4-3gb",
            "NVIDIA L4",
            3,
            "1/8",
            "karpenter.k8s.aws/instance-family",
            "g6f",
        ),
        GPUProfile(
            "blackwell-32gb",
            "NVIDIA RTX PRO 4500 Blackwell Server Edition",
            32,
            "1",
            "karpenter.k8s.aws/instance-family",
            "g7",
        ),
        GPUProfile(
            "blackwell-96gb",
            "NVIDIA RTX PRO 6000 Blackwell Server Edition",
            96,
            "1",
            "karpenter.k8s.aws/instance-family",
            "g7e",
        ),
    )
}
GPUType = Literal[
    "t4-16gb",
    "a10g-24gb",
    "l4-24gb",
    "l4-3gb",
    "blackwell-32gb",
    "blackwell-96gb",
]
TERMINAL_KEYS = {
    "enter": "Enter",
    "tab": "Tab",
    "escape": "Escape",
    "backspace": "BSpace",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "ctrl-c": "C-c",
    "ctrl-d": "C-d",
    "ctrl-z": "C-z",
}
P = ParamSpec("P")
R = TypeVar("R")
# The event loop serving the current tool call. Tools run in a worker thread,
# so progress notifications must be scheduled back onto this loop.
_TOOL_EVENT_LOOP: ContextVar[asyncio.AbstractEventLoop | None] = ContextVar("tool_event_loop", default=None)


def _offload(function: Callable[P, R]) -> Callable[P, Awaitable[R]]:
    """Run a blocking tool without blocking FastMCP's asyncio event loop.

    asyncio.to_thread copies the request context into the worker, so the OAuth
    access token remains available to tenant and scope enforcement helpers.
    """

    @functools.wraps(function)
    async def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        def guarded_call() -> R:
            try:
                _enforce_request_guard(function.__name__)
                return function(*args, **kwargs)
            except Exception:
                # Log the tool name and traceback, never arguments: commands,
                # source code, paths, and tenant data may be sensitive.
                LOGGER.exception("MCP tool %s failed", function.__name__)
                raise

        loop_token = _TOOL_EVENT_LOOP.set(asyncio.get_running_loop())
        try:
            return await asyncio.to_thread(guarded_call)
        finally:
            _TOOL_EVENT_LOOP.reset(loop_token)

    return wrapped


class JwtTokenVerifier(TokenVerifier):
    """Verify OAuth access tokens against an OIDC issuer's JWKS."""

    def __init__(self, issuer: str, audience: str, jwks_url: str | None = None) -> None:
        self.issuer = issuer.rstrip("/")
        self.audience = audience
        self.jwks = jwt.PyJWKClient(jwks_url or f"{self.issuer}/.well-known/jwks.json")

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            signing_key = self.jwks.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                signing_key.key,
                algorithms=["RS256", "ES256"],
                audience=self.audience,
                issuer=self.issuer,
            )
            subject = str(claims["sub"])
            raw_scope = claims.get("scope", "")
            scopes = raw_scope.split() if isinstance(raw_scope, str) else list(raw_scope)
            return AccessToken(
                token=token,
                client_id=str(claims.get("client_id", claims.get("azp", "chatgpt"))),
                scopes=scopes,
                expires_at=claims.get("exp"),
                resource=self.audience,
                subject=subject,
                claims=claims,
            )
        except (KeyError, jwt.PyJWTError):
            return None


class DevelopmentTokenVerifier(TokenVerifier):
    """Single-user verifier for local development only."""

    def __init__(self, token: str) -> None:
        self.token = token

    async def verify_token(self, token: str) -> AccessToken | None:
        if token != self.token:
            return None
        return AccessToken(
            token=token,
            client_id="local-development",
            scopes=["sandbox:read", "sandbox:write"],
            subject="local-development-user",
        )


def _identity() -> tuple[str, str, str]:
    token = get_access_token()
    if token is None or not token.subject:
        raise PermissionError("Authenticated user identity is required")
    issuer = str((token.claims or {}).get("iss", "development"))
    identity_hash = hashlib.sha256(f"{issuer}\0{token.subject}".encode()).hexdigest()
    return issuer, token.subject, identity_hash


def _remember_tenant_record(identity_hash: str, record: dict[str, str]) -> dict[str, str]:
    """Cache repeated registry reads within one short MCP request window."""

    ttl = max(0.0, float(os.getenv("GVISOR_APP_TENANT_RECORD_CACHE_SECONDS", "0")))
    if ttl > 0:
        _TENANT_RECORD_CACHE.set(
            (
                identity_hash,
                os.getenv("GVISOR_APP_USER_TABLE", ""),
                time.monotonic() + ttl,
                dict(record),
            )
        )
    return record


def _tenant_record() -> dict[str, str]:
    _, _, identity_hash = _identity()
    table_name = os.getenv("GVISOR_APP_USER_TABLE")
    cached = _TENANT_RECORD_CACHE.get()
    if (
        cached is not None
        and cached[0] == identity_hash
        and cached[1] == (table_name or "")
        and cached[2] >= time.monotonic()
    ):
        return dict(cached[3])
    legacy_id = identity_hash[:16]
    if not table_name:
        return _remember_tenant_record(
            identity_hash,
            {
                "identity_hash": identity_hash,
                "tenant_id": legacy_id,
                "namespace": os.getenv("GVISOR_APP_NAMESPACE", "default"),
                "status": "active",
                "default_storage": "default",
            },
        )

    import boto3
    from botocore.exceptions import ClientError

    table = boto3.resource("dynamodb", region_name=os.getenv("AWS_REGION", "us-east-1")).Table(table_name)
    existing = table.get_item(Key={"identity_hash": identity_hash}, ConsistentRead=True).get("Item")
    if existing:
        if existing.get("status") != "active":
            raise PermissionError("user account is not active")
        return _remember_tenant_record(identity_hash, {key: str(value) for key, value in existing.items()})

    # Preserve the original S3 prefix when data already exists, but migrate the
    # user out of the shared application namespace. All other identities receive
    # a collision-resistant random tenant ID.
    legacy = False
    bucket = os.getenv("GVISOR_APP_S3_BUCKET")
    if bucket:
        legacy = bool(
            _s3_client().list_objects_v2(Bucket=bucket, Prefix=f"users/{legacy_id}/", MaxKeys=1).get("Contents")
        )
    tenant_id = legacy_id if legacy else secrets.token_hex(12)
    item = {
        "identity_hash": identity_hash,
        "tenant_id": tenant_id,
        "namespace": f"tenant-{tenant_id}",
        "status": "active",
        "default_storage": "default",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        table.put_item(Item=item, ConditionExpression="attribute_not_exists(identity_hash)")
        return _remember_tenant_record(identity_hash, item)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        winner = table.get_item(Key={"identity_hash": identity_hash}, ConsistentRead=True)["Item"]
        return _remember_tenant_record(identity_hash, {key: str(value) for key, value in winner.items()})


def _tenant_id() -> str:
    return _tenant_record()["tenant_id"]


def _tenant_namespace() -> str:
    return _tenant_record()["namespace"]


def _tenant_table():
    import boto3

    table_name = os.environ["GVISOR_APP_USER_TABLE"]
    return boto3.resource("dynamodb", region_name=os.getenv("AWS_REGION", "us-east-1")).Table(table_name)


def _billing_store() -> BillingStore:
    return BillingStore(_tenant_table())


def _effective_plan(record: dict[str, str] | None = None) -> Plan:
    if not billing_enabled():
        return PLANS["advanced"]
    return _billing_store().effective_plan(record or _tenant_record())


def _billing_labels(selected: Plan, rate_microusd_hour: int) -> dict[str, str]:
    if not billing_enabled():
        return {}
    return {
        "gvisor-sandbox/billing": "true",
        "gvisor-sandbox/billing-plan": selected.name,
        "gvisor-sandbox/rate-microusd-hour": str(rate_microusd_hour),
        "gvisor-sandbox/billing-started": str(int(time.time())),
    }


def _plan_ttl(selected: Plan, configured: int) -> int | None:
    if selected.max_run_seconds is None:
        return None
    return min(configured, selected.max_run_seconds)


def _public_app_replica_ceiling() -> int:
    maximum = int(os.getenv("GVISOR_APP_PUBLIC_APP_MAX_REPLICAS", "10"))
    if not 1 <= maximum <= 20:
        raise RuntimeError("public application replica limit must be between 1 and 20")
    return maximum


def _clear_app_pause(platform: SandboxPlatform, deployment: str) -> None:
    """Let the app router wake an app again once its owner has acted on it."""

    try:
        platform._apps_api().patch_namespaced_deployment(
            deployment, platform.namespace, {"metadata": {"annotations": {APP_PAUSED_ANNOTATION: None}}}
        )
    except Exception as exc:
        if getattr(exc, "status", None) != 404:
            raise


def _active_sandbox_count(exclude_alias: str | None = None) -> int:
    prefix = f"cgpt-{_tenant_id()}-"
    count = 0
    platforms = [_platform()]
    if _neutral_pool_enabled():
        platforms.append(_neutral_platform())
    seen: set[str] = set()
    for platform in platforms:
        try:
            statuses = platform.list()
        except Exception as exc:
            if getattr(exc, "status", None) == 404:
                continue
            raise
        for status in statuses:
            if not status.name.startswith(prefix) or status.name in seen:
                continue
            seen.add(status.name)
            if exclude_alias and status.name == _sandbox_name(exclude_alias):
                continue
            if not status.stopped:
                count += 1
    return count


def _authorize_sandbox_creation(record: dict[str, str], alias: str, *, instant: bool, gpu: bool) -> Plan:
    if not billing_enabled():
        return PLANS["advanced"]
    selected = _effective_plan(record)
    _billing_store().require_credit(record)
    if instant and not selected.instant:
        raise PermissionError("instant sandboxes are not included in this account; use startup_class=durable")
    if gpu and not selected.gpu:
        raise PermissionError("GPU sandboxes are not included in this account")
    if _active_sandbox_count(exclude_alias=alias) >= selected.concurrent_sandboxes:
        raise PermissionError(
            f"this account can run {selected.concurrent_sandboxes} sandbox(es) at a time; "
            "stop or delete one before creating another"
        )
    return selected


def _stripe_customer(record: dict[str, str]) -> str:
    existing = record.get("stripe_customer_id")
    if existing:
        return existing
    stripe = stripe_client_module()
    customer = stripe.Customer.create(
        metadata={
            "service": "sandbox",
            "identity_hash": record["identity_hash"],
            "tenant_id": record["tenant_id"],
        },
        idempotency_key=f"sandbox-customer-{record['identity_hash']}",
    )
    from botocore.exceptions import ClientError

    try:
        _tenant_table().update_item(
            Key={"identity_hash": record["identity_hash"]},
            UpdateExpression="SET stripe_customer_id=:customer",
            ConditionExpression="attribute_not_exists(stripe_customer_id)",
            ExpressionAttributeValues={":customer": str(customer["id"])},
        )
        return str(customer["id"])
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        current = _tenant_table().get_item(Key={"identity_hash": record["identity_hash"]}, ConsistentRead=True)["Item"]
        return str(current["stripe_customer_id"])


def _ensure_tenant_database(record: dict[str, str]) -> TenantDatabase | None:
    """Provision one tenant database using a conditional lease so retries and replicas are safe."""

    if not database_enabled():
        return None
    if not os.getenv("GVISOR_APP_USER_TABLE") or record.get("namespace") == os.getenv(
        "GVISOR_APP_NAMESPACE", "default"
    ):
        raise RuntimeError("tenant PostgreSQL requires the durable multi-tenant registry and dedicated namespaces")
    if record.get("database_status") == "active" and record.get("database_secret_arn"):
        return load_tenant_database(record["tenant_id"], record["database_secret_arn"])

    from botocore.exceptions import ClientError

    table = _tenant_table()
    operation = secrets.token_hex(16)
    now_epoch = int(time.time())
    now = datetime.now(timezone.utc).isoformat()
    try:
        table.update_item(
            Key={"identity_hash": record["identity_hash"]},
            UpdateExpression=(
                "SET database_status = :provisioning, database_operation = :operation, "
                "database_lease_expires_at = :lease, database_updated_at = :now REMOVE database_error"
            ),
            ConditionExpression=(
                "attribute_not_exists(database_status) OR database_status = :failed "
                "OR database_lease_expires_at < :epoch"
            ),
            ExpressionAttributeValues={
                ":provisioning": "provisioning",
                ":failed": "failed",
                ":operation": operation,
                ":lease": now_epoch + int(os.getenv("GVISOR_APP_DATABASE_PROVISION_LEASE_SECONDS", "120")),
                ":epoch": now_epoch,
                ":now": now,
            },
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        for _ in range(int(os.getenv("GVISOR_APP_DATABASE_PROVISION_WAIT_SECONDS", "60")) * 2):
            current = table.get_item(Key={"identity_hash": record["identity_hash"]}, ConsistentRead=True).get(
                "Item", {}
            )
            if current.get("database_status") == "active" and current.get("database_secret_arn"):
                return load_tenant_database(record["tenant_id"], str(current["database_secret_arn"]))
            if current.get("database_status") == "failed":
                raise RuntimeError("tenant database provisioning failed; retry registration") from None
            time.sleep(0.5)
        raise TimeoutError("tenant database provisioning is still in progress; retry shortly") from None

    try:
        database = provision_tenant_database(record["tenant_id"])
        table.update_item(
            Key={"identity_hash": record["identity_hash"]},
            UpdateExpression=(
                "SET database_status = :active, database_name = :database, "
                "database_secret_arn = :secret, database_cell = :cell, database_updated_at = :now "
                "REMOVE database_operation, database_lease_expires_at, database_error"
            ),
            ConditionExpression="database_operation = :operation",
            ExpressionAttributeValues={
                ":active": "active",
                ":database": database.database_name,
                ":secret": database.secret_arn,
                ":cell": os.getenv("GVISOR_APP_DATABASE_CELL_ID", "primary"),
                ":now": datetime.now(timezone.utc).isoformat(),
                ":operation": operation,
            },
        )
        return database
    except Exception as exc:
        table.update_item(
            Key={"identity_hash": record["identity_hash"]},
            UpdateExpression=(
                "SET database_status = :failed, database_error = :error, database_updated_at = :now "
                "REMOVE database_operation, database_lease_expires_at"
            ),
            ConditionExpression="database_operation = :operation",
            ExpressionAttributeValues={
                ":failed": "failed",
                ":error": type(exc).__name__,
                ":now": datetime.now(timezone.utc).isoformat(),
                ":operation": operation,
            },
        )
        raise


def _database_access(record: dict[str, str]) -> GatewayAccess | None:
    if not database_enabled():
        return None
    if not database_gateway_enabled():
        raise RuntimeError("direct sandbox-to-database access is forbidden; enable the database gateway")
    if record.get("database_status") != "active":
        raise RuntimeError("tenant database is not active")
    return gateway_access(record["tenant_id"])


def _database_environment(record: dict[str, str]) -> dict[str, str]:
    access = _database_access(record)
    return access.environment() if access is not None else {}


def _database_proxy(record: dict[str, str], *, dynamic: bool = False):
    access = _database_access(record)
    return (
        access.proxy(
            dynamic=dynamic,
            tls_secret_namespace=record["namespace"] if dynamic else None,
        )
        if access is not None
        else None
    )


def _require_scope(scope: str) -> None:
    token = get_access_token()
    if token is None or scope not in token.scopes:
        raise PermissionError(f"OAuth scope {scope!r} is required")


def _read_scope() -> str:
    return os.getenv("GVISOR_APP_READ_SCOPE", "sandbox:read")


def _write_scope() -> str:
    return os.getenv("GVISOR_APP_WRITE_SCOPE", "sandbox:write")


_DASHBOARD_SESSION_COOKIE = "vizpage_sandbox_session"
_DASHBOARD_OAUTH_COOKIE = "vizpage_sandbox_oauth"
_DASHBOARD_AFTER_LOGIN_COOKIE = "atl_after_login"
_SUBSCRIBE_PLANS = ("personal", "builder", "advanced")
_SUBSCRIBE_INTERVALS = ("month", "year")


def _after_login_destination(value: str | None) -> str:
    """Where to send someone after sign-in, from the cookie set before it.

    Only fixed, validated destinations are possible, so the cookie cannot be
    used to redirect anywhere else.
    """

    if value == "credits":
        return "/dashboard#credits"
    if value and value.startswith("subscribe:"):
        parts = value.split(":")
        if len(parts) == 3 and parts[1] in _SUBSCRIBE_PLANS and parts[2] in _SUBSCRIBE_INTERVALS:
            return f"/dashboard/subscribe?plan={parts[1]}&interval={parts[2]}"
    return "/dashboard"


def _dashboard_fernet() -> Fernet:
    secret = os.getenv("GVISOR_APP_DASHBOARD_SESSION_SECRET", "").encode()
    if len(secret) < 32:
        raise RuntimeError("GVISOR_APP_DASHBOARD_SESSION_SECRET must contain at least 32 bytes")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret).digest()))


def _dashboard_seal(payload: dict[str, Any]) -> str:
    return _dashboard_fernet().encrypt(json.dumps(payload, separators=(",", ":")).encode()).decode()


def _dashboard_open(value: str | None, *, ttl: int | None = None) -> dict[str, Any] | None:
    if not value:
        return None
    try:
        decoded = _dashboard_fernet().decrypt(value.encode(), ttl=ttl)
        payload = json.loads(decoded)
        return payload if isinstance(payload, dict) else None
    except (InvalidToken, UnicodeDecodeError, json.JSONDecodeError):
        return None


_FONT_ASSETS = frozenset({"inter-latin.woff2", "newsreader-latin.woff2", "newsreader-italic-latin.woff2"})
# Landing-page use-case backgrounds (Unsplash License photos, credited on the page).
_PHOTO_ASSETS = frozenset(
    f"use-{key}.webp" for key in ("apps", "models", "research", "studio", "science", "agents")
)


def _dashboard_asset(name: str) -> bytes:
    if (
        name not in {"dashboard.css", "dashboard.js", "site.js", "field.js", "atl-sandbox-logo.svg"}
        and name not in {f"fonts/{font}" for font in _FONT_ASSETS}
        and name not in {f"photos/{photo}" for photo in _PHOTO_ASSETS}
    ):
        raise KeyError(name)
    return (Path(__file__).with_name("static") / name).read_bytes()


def _dashboard_headers(*, html_response: bool = False) -> dict[str, str]:
    headers = {
        "Cache-Control": "no-store",
        "Referrer-Policy": "same-origin",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    }
    if html_response:
        headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self' data:; font-src 'self'; "
            "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        )
    return headers


_ASSET_VERSION = "20261222-billing"


def _page_head(title: str, description: str = "", *, script: str | tuple[str, ...] | None = None) -> str:
    meta = f'<meta name="description" content="{html.escape(description)}">' if description else ""
    scripts = (script,) if isinstance(script, str) else (script or ())
    js = "".join(f'<script src="/assets/{name}?v={_ASSET_VERSION}" defer></script>' for name in scripts)
    return (
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light dark">'
        f"<title>{html.escape(title)}</title>{meta}"
        f'<link rel="icon" href="/assets/atl-sandbox-logo.svg?v={_ASSET_VERSION}" type="image/svg+xml">'
        f'<link rel="preload" href="/assets/fonts/inter-latin.woff2" as="font" type="font/woff2" crossorigin>'
        f'<link rel="stylesheet" href="/assets/dashboard.css?v={_ASSET_VERSION}">{js}</head><body>\n'
    )


def _promo_bar() -> str:
    offer = launch_offer_public()
    if not offer:
        return ""
    return (
        '<div class="promo-bar" role="region" aria-label="Launch offer"><div class="shell promo-inner">'
        '<span class="promo-tag">Launch offer</span>'
        f'<span class="promo-text">{offer["monthly_percent_off"]}% off monthly plans, or '
        f'{offer["yearly_saving_vs_monthly_percent"]}% off your first year. '
        f'Ends {_offer_deadline_label(offer["ends_at"])}.</span>'
        '<a class="promo-link" href="/#pricing">See pricing <span aria-hidden="true">→</span></a>'
        "</div></div>\n"
    )


def _site_header(*, dashboard: bool = False, bordered: bool = False) -> str:
    if dashboard:
        links = (
            '<a href="/support" class="hide-sm">Support</a>'
            '<a class="button secondary small" href="/dashboard/logout">Sign out</a>'
        )
    else:
        links = (
            '<a href="/#use-cases" class="hide-sm">Use cases</a>'
            '<a href="/#platform" class="hide-sm">Platform</a>'
            '<a href="/#pricing" class="hide-sm">Pricing</a>'
            '<a href="/docs" class="hide-sm">Docs</a>'
            '<a href="/dashboard/login" class="text-link">Sign in</a>'
            '<a class="button small" href="/dashboard/login">Get started</a>'
        )
    border = " bordered" if bordered else ""
    return (
        ("" if dashboard else _promo_bar())
        + f'<header class="site-header{border}"><div class="shell nav">'
        '<a class="brand" href="/" aria-label="ATL Sandbox home">'
        f'<img class="mark" src="/assets/atl-sandbox-logo.svg?v={_ASSET_VERSION}" alt="" width="28" height="28">'
        'ATL Sandbox<span class="by hide-sm">by VizPageAI</span></a>'
        f'<nav class="navlinks" aria-label="Main">{links}</nav></div></header>\n'
    )


_VIZPAGE_MARK = (
    '<svg viewBox="0 0 1024 1024" aria-hidden="true"><path class="vmark" d="M225 190L512 790M790 310L512 790" '
    'fill="none" stroke-width="150" stroke-linecap="round"/><circle cx="890" cy="137" r="70" fill="#F43D32"/></svg>'
)

_CLAUDE_ICON = (
    '<svg class="claude-i" viewBox="0 0 24 24" aria-hidden="true"><path d="m4.7144 15.9555 4.7174-2.6471.079-.2307-.079-.1275h-.2307l-.7893-.0486-2.6956-.0729-2.3375-.0971-2.2646-.1214-.5707-.1215-.5343-.7042.0546-.3522.4797-.3218.686.0608 1.5179.1032 2.2767.1578 1.6514.0972 2.4468.255h.3886l.0546-.1579-.1336-.0971-.1032-.0972L6.973 9.8356l-2.55-1.6879-1.3356-.9714-.7225-.4918-.3643-.4614-.1578-1.0078.6557-.7225.8803.0607.2246.0607.8925.686 1.9064 1.4754 2.4893 1.8336.3643.3035.1457-.1032.0182-.0728-.164-.2733-1.3539-2.4467-1.445-2.4893-.6435-1.032-.17-.6194c-.0607-.255-.1032-.4674-.1032-.7285L6.287.1335 6.6997 0l.9957.1336.419.3642.6192 1.4147 1.0018 2.2282 1.5543 3.0296.4553.8985.2429.8318.091.255h.1579v-.1457l.1275-1.706.2368-2.0947.2307-2.6957.0789-.7589.3764-.9107.7468-.4918.5828.2793.4797.686-.0668.4433-.2853 1.8517-.5586 2.9021-.3643 1.9429h.2125l.2429-.2429.9835-1.3053 1.6514-2.0643.7286-.8196.85-.9046.5464-.4311h1.0321l.759 1.1293-.34 1.1657-1.0625 1.3478-.8804 1.1414-1.2628 1.7-.7893 1.36.0729.1093.1882-.0183 2.8535-.607 1.5421-.2794 1.8396-.3157.8318.3886.091.3946-.3278.8075-1.967.4857-2.3072.4614-3.4364.8136-.0425.0304.0486.0607 1.5482.1457.6618.0364h1.621l3.0175.2247.7892.522.4736.6376-.079.4857-1.2142.6193-1.6393-.3886-3.825-.9107-1.3113-.3279h-.1822v.1093l1.0929 1.0686 2.0035 1.8092 2.5075 2.3314.1275.5768-.3218.4554-.34-.0486-2.2039-1.6575-.85-.7468-1.9246-1.621h-.1275v.17l.4432.6496 2.3436 3.5214.1214 1.0807-.17.3521-.6071.2125-.6679-.1214-1.3721-1.9246L14.38 17.959l-1.1414-1.9428-.1397.079-.674 7.2552-.3156.3703-.7286.2793-.6071-.4614-.3218-.7468.3218-1.4753.3886-1.9246.3157-1.53.2853-1.9004.17-.6314-.0121-.0425-.1397.0182-1.4328 1.9672-2.1796 2.9446-1.7243 1.8456-.4128.164-.7164-.3704.0667-.6618.4008-.5889 2.386-3.0357 1.4389-1.882.929-1.0868-.0062-.1579h-.0546l-6.3385 4.1164-1.1293.1457-.4857-.4554.0608-.7467.2307-.2429 1.9064-1.3114Z"/></svg>'
)

_CHATGPT_ICON = (
    '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M22.2819 9.8211a5.9847 5.9847 0 0 0-.5157-4.9108 6.0462 6.0462 0 0 0-6.5098-2.9A6.0651 6.0651 0 0 0 4.9807 4.1818a5.9847 5.9847 0 0 0-3.9977 2.9 6.0462 6.0462 0 0 0 .7427 7.0966 5.98 5.98 0 0 0 .511 4.9107 6.051 6.051 0 0 0 6.5146 2.9001A5.9847 5.9847 0 0 0 13.2599 24a6.0557 6.0557 0 0 0 5.7718-4.2058 5.9894 5.9894 0 0 0 3.9977-2.9001 6.0557 6.0557 0 0 0-.7475-7.0729zm-9.022 12.6081a4.4755 4.4755 0 0 1-2.8764-1.0408l.1419-.0804 4.7783-2.7582a.7948.7948 0 0 0 .3927-.6813v-6.7369l2.02 1.1686a.071.071 0 0 1 .038.052v5.5826a4.504 4.504 0 0 1-4.4945 4.4944zm-9.6607-4.1254a4.4708 4.4708 0 0 1-.5346-3.0137l.142.0852 4.783 2.7582a.7712.7712 0 0 0 .7806 0l5.8428-3.3685v2.3324a.0804.0804 0 0 1-.0332.0615L9.74 19.9502a4.4992 4.4992 0 0 1-6.1408-1.6464zM2.3408 7.8956a4.485 4.485 0 0 1 2.3655-1.9728V11.6a.7664.7664 0 0 0 .3879.6765l5.8144 3.3543-2.0201 1.1685a.0757.0757 0 0 1-.071 0l-4.8303-2.7865A4.504 4.504 0 0 1 2.3408 7.872zm16.5963 3.8558L13.1038 8.364 15.1192 7.2a.0757.0757 0 0 1 .071 0l4.8303 2.7913a4.4944 4.4944 0 0 1-.6765 8.1042v-5.6772a.79.79 0 0 0-.407-.667zm2.0107-3.0231l-.142-.0852-4.7735-2.7818a.7759.7759 0 0 0-.7854 0L9.409 9.2297V6.8974a.0662.0662 0 0 1 .0284-.0615l4.8303-2.7866a4.4992 4.4992 0 0 1 6.6802 4.66zM8.3065 12.863l-2.02-1.1638a.0804.0804 0 0 1-.038-.0567V6.0742a4.4992 4.4992 0 0 1 7.3757-3.4537l-.142.0805L8.704 5.459a.7948.7948 0 0 0-.3927.6813zm1.0976-2.3654l2.602-1.4998 2.6069 1.4998v2.9994l-2.5974 1.4997-2.6067-1.4997Z"/></svg>'
)


def _site_footer() -> str:
    company = "https://www.vizpageai.com"
    return (
        '<footer class="site-footer"><div class="shell">'
        '<div class="cols">'
        f'<div><a class="vlogo" href="{company}/">{_VIZPAGE_MARK}VizPageAI</a>'
        '<p class="mission">ATL Sandbox is built by VizPageAI: the compute AI agents need, isolated by default.</p></div>'
        '<div><h4>Product</h4><ul><li><a href="/#use-cases">Use cases</a></li><li><a href="/#platform">Platform</a></li>'
        '<li><a href="/#pricing">Pricing</a></li><li><a href="/docs">Docs</a></li><li><a href="/dashboard/login">Dashboard</a></li></ul></div>'
        f'<div><h4>Company</h4><ul><li><a href="{company}/">VizPageAI</a></li>'
        f'<li><a href="{company}/news/introducing-atl-sandbox">Introducing ATL Sandbox</a></li>'
        '<li><a href="/support">Support</a></li></ul></div>'
        '<div><h4>Legal</h4><ul><li><a href="/privacy">Privacy</a></li><li><a href="/terms">Terms</a></li>'
        '<li><a href="/acceptable-use">Acceptable use</a></li></ul></div>'
        '</div>'
        '<div class="legal"><span>© 2026 VizPageAI. ATL Sandbox is a VizPageAI product.</span>'
        '<span>Works with ChatGPT and Claude</span></div>'
        '</div></footer>\n'
        "</body></html>"
    )


_ICONS = {
    "compute": '<path d="M4 7h16M4 12h16M4 17h10"/><rect x="2.5" y="3.5" width="19" height="17" rx="3"/>',
    "gpu": '<rect x="4" y="6" width="16" height="12" rx="2"/><path d="M8 10h3v4H8zM14 10h2M14 14h2M7 3v3M12 3v3M17 3v3M7 18v3M12 18v3M17 18v3"/>',
    "storage": '<ellipse cx="12" cy="6" rx="8" ry="3"/><path d="M4 6v6c0 1.7 3.6 3 8 3s8-1.3 8-3V6M4 12v6c0 1.7 3.6 3 8 3s8-1.3 8-3v-6"/>',
    "database": '<path d="M12 3l8 4.5v9L12 21l-8-4.5v-9z"/><path d="M12 12l8-4.5M12 12v9M12 12L4 7.5"/>',
    "publish": '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c2.5 2.6 3.8 5.6 3.8 9s-1.3 6.4-3.8 9c-2.5-2.6-3.8-5.6-3.8-9S9.5 5.6 12 3z"/>',
    "schedule": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
}


def _icon(name: str) -> str:
    return (
        '<span class="icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        f'stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">{_ICONS[name]}</svg></span>'
    )


def _offer_deadline_label(ends_at: int) -> str:
    """The last day of an offer that ends at midnight US Pacific time, e.g. 'January 4'."""

    last = datetime.fromtimestamp(ends_at - 1, timezone(timedelta(hours=-8)))
    return f"{last:%B} {last.day}"


def _landing_html() -> str:
    features = [
        ("compute", "Run real code", "Python, Node, C++, Rust and Blender environments, or any public container image in developer mode."),
        ("gpu", "Attach a GPU", "NVIDIA GPUs for CUDA, model inference and Cycles rendering, from fractional slices that start in seconds to full cards."),
        ("storage", "Keep your work", "Choose disposable speed or encrypted persistent workspaces, plus private object storage for artifacts."),
        ("database", "A database included", "Every account gets its own PostgreSQL database, reachable only from your sandboxes."),
        ("publish", "Share what you build", "Publish static sites and expose web apps on a public URL when you are ready to show them."),
        ("schedule", "Automate it", "Schedule recurring jobs and one-off runs, then check results whenever you come back."),
    ]
    cards = "".join(
        f'<article class="card">{_icon(icon)}<h3>{title}</h3><p>{text}</p></article>'
        for icon, title, text in features
    )
    plans = [
        ("free", "Free", "$0.80 compute credit", "10 small CPU hours", ["1 concurrent sandbox", "1-hour maximum run", "1 GB object storage", "250 MB PostgreSQL", "Public static site"], False),
        ("personal", "Personal", "$7 compute credit", "87.5 small CPU hours", ["3 concurrent sandboxes", "Instant and durable compute", "GPU access and 5 schedules", "8 GB workspace and 10 GB object storage", "2 GB PostgreSQL", "12-hour maximum run"], True),
        ("builder", "Builder", "$20 compute credit", "250 small CPU hours", ["10 concurrent sandboxes", "GPU access and 25 schedules", "25 GB workspace and 50 GB object storage", "5 GB PostgreSQL", "5 published sites", "24-hour maximum run"], False),
        ("advanced", "Advanced", "$35 compute credit", "437.5 small CPU hours", ["20 concurrent sandboxes", "Unlimited single-run duration", "Unlimited schedules", "50 GB workspace and 100 GB object storage", "20 GB PostgreSQL", "20 published sites"], False),
    ]
    offer = launch_offer_public()

    def _usd(value: float) -> str:
        return f"${value:,.2f}".replace(".00", "")

    def _price_block(key: str) -> str:
        """Both billing intervals are rendered; the page switch shows one."""

        if key == "free":
            return (
                '<p class="price-line"><strong>$0</strong><span>/month</span></p>'
                '<p class="price-sub">Free forever, no card needed</p>'
            )
        selected = PLANS[key]  # type: ignore[index]
        monthly = selected.monthly_price_cents / 100
        yearly = selected.yearly_price_cents / 100
        if offer:
            deal = offer["prices"][key]
            month_html = (
                f'<p class="price-line"><strong>{_usd(deal["monthly_usd"])}</strong><s>{_usd(monthly)}</s><span>/month</span></p>'
                f'<p class="price-sub">For your first {offer["monthly_discount_months"]} months, then {_usd(monthly)}/month</p>'
            )
            year_html = (
                f'<p class="price-line"><strong>{_usd(deal["first_year_usd"])}</strong><s>{_usd(monthly * 12)}</s><span>/first year</span></p>'
                f'<p class="price-sub">About {_usd(round(deal["first_year_usd"] / 12, 2))}/month, then {_usd(yearly)}/year</p>'
            )
        else:
            month_html = (
                f'<p class="price-line"><strong>{_usd(monthly)}</strong><span>/month</span></p>'
                '<p class="price-sub">Billed monthly, cancel any time</p>'
            )
            year_html = (
                f'<p class="price-line"><strong>{_usd(yearly)}</strong><s>{_usd(monthly * 12)}</s><span>/year</span></p>'
                f'<p class="price-sub">About {_usd(round(yearly / 12, 2))}/month, 2 months free</p>'
            )
        return f'<div class="when-month">{month_html}</div><div class="when-year">{year_html}</div>'

    def _action(key: str, name: str, featured: bool) -> str:
        style = "button" if featured else "button secondary"
        if key == "free":
            return f'<a class="{style} price-action" href="/dashboard/login">Start free</a>'
        return (
            f'<a class="{style} price-action" data-plan-link href="/dashboard/subscribe?plan={key}&amp;interval=month" '
            f'data-month="/dashboard/subscribe?plan={key}&amp;interval=month" '
            f'data-year="/dashboard/subscribe?plan={key}&amp;interval=year">Choose {name}</a>'
        )

    price_cards = "".join(
        f'<article class="price-card{" featured" if featured else ""}">'
        + ('<div class="popular">Most popular</div>' if featured else "")
        + f'<div class="price-top"><span class="plan-name">{name}</span>{_price_block(key)}</div>'
        f'<div class="credit">{credit} every month <span>{hours}</span></div>'
        f'<ul>{"".join(f"<li>{item}</li>" for item in items)}</ul>'
        f"{_action(key, name, featured)}</article>"
        for key, name, credit, hours, items, featured in plans
    )
    interval_switch = (
        '<div class="interval-switch" role="radiogroup" aria-label="Billing period" data-interval-switch>'
        '<button type="button" role="radio" aria-checked="true" data-interval="month">Monthly</button>'
        '<button type="button" role="radio" aria-checked="false" data-interval="year">Annual '
        f'<span class="save">{"Save 40%" if offer else "2 months free"}</span></button></div>'
    )
    offer_band = ""
    if offer:
        offer_band = (
            '<p class="offer-note"><strong>Launch offer until '
            f'{_offer_deadline_label(offer["ends_at"])}.</strong> Applied automatically at checkout on your '
            "first subscription.</p>"
        )
    use_cases = [
        (
            "apps", "App Builder", "an app builder",
            "Build, run and ship full-stack apps.",
            "Your assistant writes the code, runs and tests it in a sandbox with its own PostgreSQL database, "
            "then publishes a static site or deploys the app on a public URL.",
            ["Build a booking app for my studio with a Postgres backend and put it online.",
             "Turn this spreadsheet into a dashboard I can share with my team."],
            ["Node", "Python", "PostgreSQL", "Static sites", "Public URLs"],
            "studio-booking",
            [("", "create sandbox · node · durable workspace"), ("", "npm install && npm test"),
             ("out", "24 tests passed"), ("", "migrate database · 6 tables"),
             ("ok", "Deployed · public URL ready"), ("go", "Shared the link with you")],
        ),
        (
            "models", "AI Model Server", "an AI model server",
            "Serve open models on your own GPU.",
            "Start an NVIDIA GPU sandbox, from a 3 GB L4 slice to a 96 GB RTX PRO 6000 Blackwell, load an "
            "open-weight model, and put an inference endpoint in front of it.",
            ["Serve a 7B open model on an L4 and give me an endpoint I can call.",
             "Benchmark three embedding models on my documents and pick the fastest."],
            ["CUDA", "L4", "A10G", "RTX PRO Blackwell", "Endpoints"],
            "model-server",
            [("", "create gpu sandbox · l4-24gb · cuda"), ("", "download open weights · 14.2 GB"),
             ("", "start inference server on :8000"), ("out", "warm-up · 38 tokens/s"),
             ("ok", "Endpoint online"), ("go", "Sent you the URL and a sample request")],
        ),
        (
            "research", "Research Lab", "a research lab",
            "Turn questions into reproducible analysis.",
            "Pull in data, run Python analysis end to end, keep datasets in object storage and PostgreSQL, "
            "and schedule the study to run again whenever new data lands.",
            ["Analyze these 40 CSV files and tell me which region grew fastest.",
             "Re-run this survey analysis every Monday and save the report."],
            ["Python", "pandas", "Object storage", "PostgreSQL", "Schedules"],
            "growth-study",
            [("", "create sandbox · python"), ("", "load 40 files · 1.2M rows"),
             ("", "clean, join and model growth"), ("out", "West +31% · North +11% · East +8%"),
             ("ok", "Saved charts/growth.png and report.md"), ("go", "Scheduled weekly · Mon 08:00")],
        ),
        (
            "studio", "Design & 3D Studio", "a design & 3D studio",
            "Render, model and design in the cloud.",
            "Blender comes ready on CPU, or with CUDA on a GPU. Your assistant can script scenes, render Cycles "
            "frames and hand back images, animations and assets.",
            ["Render my .blend scene at 4K on a GPU and send me the frames.",
             "Make twelve product shots of this model on different backgrounds."],
            ["Blender", "Cycles", "CUDA", "Image & video", "Asset storage"],
            "product-shots",
            [("", "create gpu sandbox · blender-gpu"), ("", "open scene.blend · 12 cameras"),
             ("", "render Cycles · 3840×2160"), ("out", "12 / 12 frames · 3m 04s"),
             ("ok", "Saved renders/product-shots.zip"), ("go", "Preview ready in the chat")],
        ),
        (
            "science", "Scientific Computing Lab", "a scientific computing lab",
            "Compile, simulate and crunch numbers.",
            "C++, Rust, Python and CUDA toolchains for simulations, solvers and parameter sweeps. Durable "
            "workspaces keep results between runs, and the Advanced plan removes the run-time limit.",
            ["Run a Monte Carlo sweep over these 200 parameter sets on a GPU.",
             "Profile this C++ solver and make it faster without changing the results."],
            ["C++", "Rust", "CUDA", "Long runs", "Durable workspaces"],
            "sweep-200",
            [("", "create gpu sandbox · cuda · durable"), ("", "g++ -O3 -fopenmp solver.cpp"),
             ("", "sweep 200 parameter sets"), ("out", "p95 error 0.4% · 2.7× faster"),
             ("ok", "Results saved to /workspace/results"), ("go", "Summary table in the chat")],
        ),
        (
            "agents", "AI Agent Factory", "an AI agent factory",
            "Run agents that keep working after the chat ends.",
            "Give each agent its own isolated sandbox, run it on a schedule or as a background job, keep its "
            "state in storage and a database, and check the run history any time.",
            ["Every morning at 8, run my research agent and save its brief.",
             "Start five workers in parallel to process this queue of files."],
            ["Isolated sandboxes", "Schedules", "Background jobs", "Run history"],
            "morning-brief",
            [("", "create automation · daily 08:00"), ("", "run agent in its own sandbox"),
             ("out", "read 18 sources · wrote brief.md"), ("", "store state in PostgreSQL"),
             ("ok", "Run 42 succeeded · 3m 12s"), ("go", "Next run tomorrow 08:00")],
        ),
    ]
    photo_credits = {
        "apps": "Fotis Fotopoulos",
        "models": "Domaintechnik",
        "research": "Chidera Faustina Okeke",
        "studio": "Kumpan Electric",
        "science": "Evgeni Tcherkasski",
        "agents": "Simon Kadula",
    }
    turn_photos = "".join(
        f'<div class="turn-photo p-{key}{" is-active" if i == 0 else ""}" data-turn-photo></div>'
        for i, (key, *_rest) in enumerate(use_cases)
    )
    turn_tabs = "".join(
        f'<button type="button" role="tab" class="turn-tab" id="turn-tab-{key}" aria-controls="turn-panel-{key}" '
        f'aria-selected="{"true" if i == 0 else "false"}" tabindex="{0 if i == 0 else -1}">{html.escape(name)}</button>'
        for i, (key, name, *_rest) in enumerate(use_cases)
    )
    turn_words = "".join(
        f'<span class="turn-word{" is-active" if i == 0 else ""}" data-turn-word>{html.escape(phrase)}.</span>'
        for i, (_key, _name, phrase, *_rest) in enumerate(use_cases)
    )

    def console_line(kind: str, text: str) -> str:
        mark = {"ok": "✓", "go": "→", "out": "·"}.get(kind, "$")
        cls = f' class="{kind}"' if kind else ""
        return f"<li{cls}><b>{mark}</b><span>{html.escape(text)}</span></li>"

    turn_panels = "".join(
        f'<div class="turn-panel" role="tabpanel" id="turn-panel-{key}" aria-labelledby="turn-tab-{key}"'
        f'{"" if i == 0 else " hidden"}>'
        f'<div><h3>{html.escape(headline)}</h3><p class="desc">{html.escape(desc)}</p>'
        '<p class="try">Try asking</p>'
        f'<ul class="prompts">{"".join(f"<li>“{html.escape(prompt)}”</li>" for prompt in prompts)}</ul>'
        f'<div class="chips">{"".join(f"<span>{html.escape(chip)}</span>" for chip in chips)}</div></div>'
        f'<div class="console" aria-label="Example run"><div class="console-head"><i></i><i></i><i></i>'
        f'<span>ATL Sandbox · {html.escape(job)}</span></div>'
        f'<ol>{"".join(console_line(kind, text) for kind, text in lines)}</ol></div>'
        f'<p class="turn-credit">Photo: {html.escape(photo_credits[key])} / Unsplash</p>'
        "</div>"
        for i, (key, _name, _phrase, headline, desc, prompts, chips, job, lines) in enumerate(use_cases)
    )
    return (
        _page_head(
            "ATL Sandbox — a real workspace for your AI agent",
            "Turn ChatGPT and Claude into an app builder, AI model server, research lab, 3D studio, scientific "
            "computing lab or agent factory, with isolated cloud sandboxes, GPUs, storage and databases.",
            script=("field.js", "site.js"),
        )
        + _site_header()
        + f"""<main>
<section class="shell hero v2">
<span class="kicker"><span class="dot"></span>ATL Sandbox · Works with ChatGPT and Claude</span>
<h1>Give your AI agent a <em>real</em> computer.</h1>
<div class="hero-sub">
<p class="lede">ATL Sandbox gives your assistant isolated cloud computers with GPUs, storage, a database and hosting, so it can build, run and ship real work from the conversation you are already having.</p>
<div class="actions"><a class="button accent" href="/dashboard/login">Get started free</a><a class="button secondary" href="/docs#connect">{_CLAUDE_ICON}Add to Claude</a><a class="button secondary" href="/docs#connect">{_CHATGPT_ICON}Add to ChatGPT</a></div>
</div>
<div class="proof"><span>Isolated per account</span><span>CPU and NVIDIA GPUs</span><span>Persistent workspaces</span><span>Prepaid, no overages</span></div>
</section>

<section id="use-cases" class="shell" aria-labelledby="turn-title">
<div class="turn" data-turn data-tone="0">
<div class="turn-photos" aria-hidden="true">{turn_photos}</div>
<canvas class="field" data-seed="23" aria-hidden="true"></canvas>
<div class="turn-in">
<p class="label">One connector. Six kinds of work.</p>
<h2 id="turn-title">Turn your ChatGPT / Claude into <span class="turn-words">{turn_words}</span></h2>
<div class="turn-tabs" role="tablist" aria-label="Use cases">{turn_tabs}</div>
{turn_panels}
</div>
</div>
</section>

<section class="section demo-section"><div class="shell">
<div class="section-head"><span class="eyebrow">See it work</span><h2>From a sentence to a finished result.</h2><p>Pick an example to replay a sample conversation. Your assistant creates the right sandbox, runs the work and hands back the artifact.</p></div>
<div class="demo-picker" role="group" aria-label="Try an example">
<button type="button" class="demo-pick active" aria-pressed="true" data-demo-pick="render">Render on a GPU</button>
<button type="button" class="demo-pick" aria-pressed="false" data-demo-pick="analyze">Analyze a spreadsheet</button>
<button type="button" class="demo-pick" aria-pressed="false" data-demo-pick="site">Build and publish a site</button>
<button type="button" class="demo-pick" aria-pressed="false" data-demo-pick="schedule">Schedule a daily job</button>
</div>
<div class="demo-window" data-demo>
<div class="demo-head"><span class="demo-app"><img src="/assets/atl-sandbox-logo.svg?v={_ASSET_VERSION}" alt="" width="22" height="22">ATL Sandbox <span class="demo-status">Connected</span></span><button type="button" class="demo-replay" data-demo-replay aria-label="Replay the example">Replay</button></div>
<div class="demo-chat" data-demo-chat aria-label="Example conversation" aria-live="polite">
<div class="bubble user">Render my Blender scene on a GPU and send me the frames.</div>
<div class="work-steps"><div class="work-step done"><span class="step-icon"></span><span>Create GPU sandbox · blender-gpu</span></div><div class="work-step done"><span class="step-icon"></span><span>Render frames 1–48 on CUDA</span></div><div class="work-step done"><span class="step-icon"></span><span>Save frames to your storage</span></div></div>
<div class="bubble agent"><strong>Done.</strong> All 48 frames rendered on the GPU in about three minutes and are saved in your storage.</div>
<figure class="artifact"><figcaption class="artifact-head"><strong>renders/frames.zip</strong><span>48 frames · 1920×1080 · CUDA</span></figcaption><div class="frames"><div class="frame"><span class="ball"></span><span class="label">#01</span></div><div class="frame"><span class="ball"></span><span class="label">#16</span></div><div class="frame"><span class="ball"></span><span class="label">#32</span></div><div class="frame"><span class="ball"></span><span class="label">#48</span></div></div></figure>
</div>
</div>
</div></section>

<section id="platform" class="section"><div class="shell">
<div class="section-head"><span class="eyebrow">Platform</span><h2>Everything your agent <em>needs</em>.</h2><p>One account gives your assistant compute, storage, a database and a way to share results, with limits you control.</p></div>
<div class="grid3">{cards}</div>
</div></section>

<section id="how-it-works" class="section"><div class="shell">
<div class="section-head"><span class="eyebrow">How it works</span><h2>Connect once. Ask in plain language.</h2><p>No servers to set up and no keys to paste. Your assistant does the work through a secure, signed-in connection.</p></div>
<div class="steps">
<div class="step"><h3>Connect once</h3><p>Add ATL Sandbox in ChatGPT or Claude and sign in. Your account, plan and files follow you everywhere.</p></div>
<div class="step"><h3>Ask in plain language</h3><p>"Train this model", "build my site", "render frame 12". The assistant creates the right sandbox and runs it.</p></div>
<div class="step"><h3>Keep what matters</h3><p>Results land in your workspace or storage. Check usage and files any time from your dashboard.</p></div>
</div>
</div></section>

<section class="section"><div class="shell split">
<div><span class="eyebrow">Security</span><h2 class="space-top">Isolation by default, not as an add-on.</h2><p class="lede space-top">Agents run code you did not write. ATL Sandbox is designed so that code can only touch what belongs to you.</p></div>
<ul class="checklist">
<li><span><strong>Kernel-level sandboxing.</strong> Every sandbox runs behind its own user-space kernel, separate from the host and from other accounts.</span></li>
<li><span><strong>Private by account.</strong> Compute, storage and databases are scoped to your sign-in; tools cannot reach another account.</span></li>
<li><span><strong>Encrypted storage.</strong> Persistent workspaces and object storage are encrypted at rest.</span></li>
<li><span><strong>No secrets in the chat.</strong> Infrastructure credentials never enter the conversation or your browser.</span></li>
</ul>
</div></section>

<section id="pricing" class="section pricing-section"><div class="shell">
<div class="section-head"><span class="eyebrow">Pricing</span><h2>Start free. Add power when you need it.</h2><p>Compute is prepaid with no surprise overages. Small CPU usage is $0.08 per hour; GPU and larger CPU profiles use credit at current service rates.</p></div>
<div class="pricing-controls">{interval_switch}{offer_band}</div>
<div class="pricing-grid" data-pricing data-interval="month">{price_cards}</div>
<div class="credit-band"><div><span class="eyebrow">Compute credits</span><h3>Need more compute? Add credits any time.</h3><p>Top up on any plan, including Free. Packs never expire and are used after your plan&#39;s monthly credit.</p></div><div class="credit-packs"><a class="credit-pack" href="/dashboard/credits"><strong>$5</strong><span>about 62 hours of a small sandbox</span></a><a class="credit-pack featured" href="/dashboard/credits"><strong>$10</strong><span>about 125 hours of a small sandbox</span></a><a class="credit-pack" href="/dashboard/credits"><strong>$25</strong><span>about 312 hours of a small sandbox</span></a><a class="credit-pack" href="/dashboard/credits"><strong>Custom</strong><span>any amount from $1 to $1,000</span></a></div></div>
<p class="pricing-note">Annual plans are paid once a year and still receive their compute credit every month. Credits are metered in 60-second increments. Purchased credit, any amount from $1 to $1,000, does not expire. Advanced removes the run-duration limit; compute still stops when available credit is exhausted.</p>
<div class="cta-band"><h2>Your agent is ready when you are.</h2><div class="actions"><a class="button accent" href="/dashboard/login">Create your free account</a><a class="button secondary" href="/support">Talk to us</a></div></div>
</div></section>
</main>
"""
        + _site_footer()
    )


def _dashboard_html() -> str:
    return (
        _page_head("Your sandboxes — ATL Sandbox", script="dashboard.js")
        + _site_header(dashboard=True, bordered=True)
        + """<main class="shell">
<div class="dash-title"><div><span class="eyebrow">Dashboard</span><h1>Your sandboxes</h1></div><p>Compute, storage and billing for your signed-in account. Infrastructure credentials and account identifiers never enter the browser.</p></div>
<section class="stats"><div class="stat"><span>Sandboxes</span><strong id="sandbox-count">—</strong></div><div class="stat"><span>Persistent volumes</span><strong id="storage-count">—</strong></div><div class="stat"><span>Current plan</span><strong id="plan-name">—</strong></div><div class="stat stat-credit"><span>Credit remaining</span><strong id="credit-remaining">—</strong><a class="button accent stat-action" id="add-credits-stat" href="#credits">Add credits</a></div></section>
<div class="tabs" role="tablist"><button class="tab active" data-panel="sandboxes-panel">Sandboxes</button><button class="tab" data-panel="billing-panel">Billing &amp; credits</button><button class="tab" data-panel="ebs-panel">Persistent storage</button><button class="tab" data-panel="s3-panel">Object files</button></div>
<section id="sandboxes-panel" class="panel active"><div class="toolbar"><div><h2>Compute</h2><p class="lede">Sandboxes created from ChatGPT, Claude, or scheduled jobs.</p></div></div><div class="table-wrap"><table><thead><tr><th>Name</th><th>State</th><th>Storage profile</th><th>Accelerator</th></tr></thead><tbody id="sandbox-rows"><tr><td colspan="4" class="empty">Loading sandboxes…</td></tr></tbody></table></div></section>
<section id="billing-panel" class="panel"><div class="toolbar"><div><h2>Billing and credits</h2><p class="lede">Prepaid and predictable. Compute stops when credit runs out; there are never overage charges.</p></div></div><p id="billing-notice" class="billing-notice" role="status" hidden></p><div class="sub-overview"><article class="sub-card"><div class="sub-head"><div><span class="eyebrow">Your plan</span><h3 class="sub-plan"><span id="billing-plan">—</span><span id="billing-badge" class="pill">Loading</span></h3><p id="billing-status" class="sub-meta">Loading subscription…</p></div><div class="sub-actions"><button id="manage-subscription" class="button" type="button" hidden>Manage billing</button><a id="upgrade-link" class="button accent" href="#plans" hidden>Upgrade</a></div></div><ul id="plan-perks" class="perks" aria-label="Plan includes"></ul><p id="sub-foot" class="sub-foot">Payments are handled by Stripe. ATL never sees your card.</p></article><article class="usage-card"><div class="usage-head"><span class="eyebrow">Compute credit</span><span id="billing-period" class="sub-meta"></span></div><p class="usage-total"><strong id="billing-remaining">—</strong><span>remaining</span></p><div class="usage-track" role="meter" aria-label="Compute credit used" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0"><span id="usage-fill"></span></div><dl class="usage-legend"><div><dt>Used this period</dt><dd id="billing-used">—</dd></div><div><dt>Plan credit left</dt><dd id="billing-included">—</dd></div><div><dt>Purchased credit</dt><dd id="billing-purchased">—</dd></div></dl><p id="billing-message" class="usage-note"></p></article></div><section id="plans" class="plan-picker" tabindex="-1" hidden><div class="plan-picker-head"><div><h3>Choose a plan</h3><p class="lede">Annual plans are paid once a year and still receive compute credit every month.</p></div><div class="interval-switch" role="radiogroup" aria-label="Billing period" data-dash-interval><button type="button" role="radio" aria-checked="true" data-interval="month">Monthly</button><button type="button" role="radio" aria-checked="false" data-interval="year">Annual <span class="save" id="annual-save">2 months free</span></button></div></div><p id="launch-offer" class="offer-note" hidden></p><div class="plan-options"><article class="plan-option" data-plan="personal"><h4>Personal</h4><p class="price-line"><strong data-price>$10</strong><s data-was hidden></s><span data-per>/month</span></p><p class="price-sub" data-sub>Billed monthly, cancel any time</p><p class="plan-credit">$7 compute credit every month</p><ul><li>3 concurrent sandboxes</li><li>GPU access and 5 schedules</li><li>12-hour maximum run</li></ul><button class="button secondary subscribe-plan" type="button" data-plan="personal">Choose Personal</button></article><article class="plan-option featured" data-plan="builder"><span class="popular">Most popular</span><h4>Builder</h4><p class="price-line"><strong data-price>$25</strong><s data-was hidden></s><span data-per>/month</span></p><p class="price-sub" data-sub>Billed monthly, cancel any time</p><p class="plan-credit">$20 compute credit every month</p><ul><li>10 concurrent sandboxes</li><li>GPU access and 25 schedules</li><li>5 published sites</li></ul><button class="button subscribe-plan" type="button" data-plan="builder">Choose Builder</button></article><article class="plan-option" data-plan="advanced"><h4>Advanced</h4><p class="price-line"><strong data-price>$40</strong><s data-was hidden></s><span data-per>/month</span></p><p class="price-sub" data-sub>Billed monthly, cancel any time</p><p class="plan-credit">$35 compute credit every month</p><ul><li>20 concurrent sandboxes</li><li>Unlimited run duration</li><li>Unlimited schedules</li></ul><button class="button secondary subscribe-plan" type="button" data-plan="advanced">Choose Advanced</button></article></div><details class="promo-entry"><summary>Have a promo code?</summary><div class="promo-row"><label class="visually-hidden" for="promotion-code">Promo code</label><input id="promotion-code" maxlength="80" autocomplete="off" autocapitalize="characters" spellcheck="false" placeholder="Enter code, then choose a plan"></div><p class="credit-hint">A promo code replaces the launch offer. Codes can&#39;t be combined.</p></details><p id="checkout-message" class="credit-message" role="status" aria-live="polite"></p></section><div id="credits" class="credit-card" tabindex="-1"><div><span class="eyebrow">Add credits</span><h3>Top up compute credit</h3><p class="lede">Works on every plan, including Free. Packs never expire and are used after your plan&#39;s monthly credit. Secure checkout by Stripe.</p></div><div class="credit-packs"><button class="credit-pack buy-credit" data-amount="5"><strong>$5</strong><span>about 62 hours of a small sandbox</span></button><button class="credit-pack buy-credit featured" data-amount="10"><strong>$10</strong><span>about 125 hours of a small sandbox</span></button><button class="credit-pack buy-credit" data-amount="25"><strong>$25</strong><span>about 312 hours of a small sandbox</span></button></div><form id="credit-custom" class="credit-custom" novalidate><label for="credit-amount">Or enter any amount</label><div class="credit-custom-row"><div class="amount-field"><span aria-hidden="true">$</span><input id="credit-amount" name="amount" type="number" inputmode="decimal" min="1" max="1000" step="0.01" placeholder="e.g. 50" aria-describedby="credit-amount-hint"></div><button class="button accent" type="submit">Add credit</button></div><p id="credit-amount-hint" class="credit-hint">$1 to $1,000.</p></form><p id="credit-message" class="credit-message" role="status" aria-live="polite"></p></div></section>
<section id="ebs-panel" class="panel"><div class="toolbar"><div><h2>Persistent workspaces</h2><p class="lede">Volumes are visible only through sandboxes that currently own the attachment.</p></div></div><div class="table-wrap"><table><thead><tr><th>Storage</th><th>Size</th><th>State</th><th>Attached sandbox</th></tr></thead><tbody id="storage-rows"><tr><td colspan="4" class="empty">Loading storage…</td></tr></tbody></table></div><div class="toolbar spaced"><div><h2>Read workspace text</h2><p class="lede">Preview a text file from a running sandbox with persistent storage.</p></div><div class="controls"><select id="workspace-sandbox" aria-label="Sandbox"><option value="">Select a sandbox</option></select><input id="workspace-path" value="README.md" aria-label="Workspace path"><button id="workspace-open" class="button">Open</button></div></div><pre id="workspace-viewer" class="viewer">Choose a running sandbox and enter a relative path inside /workspace.</pre></section>
<section id="s3-panel" class="panel"><div class="toolbar"><div><h2>Object files</h2><p class="lede">Private files saved by your sandboxes and assistant.</p></div><div class="controls"><input id="s3-prefix" placeholder="Optional prefix" aria-label="Object prefix"><button id="s3-refresh" class="button">Browse</button></div></div><div class="table-wrap"><table><thead><tr><th>Path</th><th>Size</th><th>Modified</th></tr></thead><tbody id="s3-rows"><tr><td colspan="3" class="empty">Loading files…</td></tr></tbody></table></div><pre id="s3-viewer" class="viewer">Select a UTF-8 text object to preview up to 1 MB.</pre></section>
</main>
"""
        + _site_footer()
    )


def _document_html(title: str, updated: str, content: str, support: str) -> str:
    """Render a policy or support page from plain paragraphs.

    A paragraph that opens with a short label sentence ("What we collect.")
    shows that label in bold.
    """

    paragraphs = []
    for block in re.split(r"\n\s*\n", content.strip()):
        text = " ".join(block.split())
        label = re.match(r"^([A-Z][A-Za-z ,'-]{2,40}\.)\s+(.*)$", text)
        if label and len(label.group(1).split()) <= 5:
            paragraphs.append(f"<p><strong>{html.escape(label.group(1))}</strong> {html.escape(label.group(2))}</p>")
        else:
            paragraphs.append(f"<p>{html.escape(text)}</p>")
    email = html.escape(support)
    return (
        _page_head(f"{title} — ATL Sandbox")
        + _site_header(bordered=True)
        + f'<main class="shell doc"><span class="eyebrow">ATL Sandbox</span><h1>{html.escape(title)}</h1>'
        f'<p class="meta">Last updated: {html.escape(updated)}</p><div class="body">{"".join(paragraphs)}</div>'
        f'<p class="contact">Contact: <a href="mailto:{email}">{email}</a></p></main>\n'
        + _site_footer()
    )


_DOCS_SECTIONS: list[tuple[str, str, str]] = [
    (
        "overview",
        "What ATL Sandbox does",
        """<p>ATL Sandbox gives ChatGPT and Claude isolated cloud computers for your account. Your assistant
can create a sandbox, run code and shell commands in it, attach a GPU, keep files, use a private PostgreSQL
database, publish what it builds, and schedule jobs, all from the conversation.</p>
<p>Every sandbox runs behind its own user-space kernel and only reaches the compute, storage, and database
that belong to your signed-in account.</p>""",
    ),
    (
        "connect",
        "Connect your assistant",
        """<h3>ChatGPT</h3>
<ol><li>In ChatGPT, open the apps directory and search for <strong>ATL Sandbox</strong>.</li>
<li>Select <strong>Connect</strong>.</li>
<li>Sign in or create an ATL account on the ATL sign-in page.</li></ol>
<h3>Claude</h3>
<ol><li>In Claude, open <strong>Settings → Connectors</strong> and browse the directory for
<strong>ATL Sandbox</strong>.</li>
<li>Select <strong>Connect</strong>.</li>
<li>Sign in or create an ATL account on the ATL sign-in page.</li></ol>
<p>If the listing is not available to you yet, add a custom connector with the server URL
<code>https://atl.vizpageai.com/mcp</code>. The same account works in ChatGPT, Claude, and the
<a href="/dashboard/login">web dashboard</a>.</p>""",
    ),
    (
        "examples",
        "Things to ask",
        """<ul><li>“Create a Python sandbox and analyze this CSV. Which region grew fastest?”</li>
<li>“Render my Blender scene on a GPU and save the frames to my storage.”</li>
<li>“Build a landing page for my bakery and publish it.”</li>
<li>“Every morning at 8, run report.py and save the result.”</li>
<li>“Start a Node sandbox, write a small API, and run its tests.”</li></ul>
<p>Your assistant picks the right tools, and usually asks you to confirm before it changes or deletes
anything.</p>""",
    ),
    (
        "sandboxes",
        "Sandboxes and environments",
        """<p>Ready-made environments: <strong>python</strong>, <strong>node</strong>, <strong>cpp</strong>
(GCC), <strong>rust</strong>, and <strong>blender</strong> on CPU, plus <strong>cuda</strong> and
<strong>blender-gpu</strong> with a GPU. Official Docker images such as <code>python:3.13-slim</code>
also work. With the developer security profile, any public linux/amd64 container image that includes
<code>/bin/sh</code> can be used.</p>
<ul><li><strong>Instant</strong> sandboxes start in seconds on a disposable workspace. Stopping one
discards its files.</li>
<li><strong>Durable</strong> sandboxes keep an encrypted persistent workspace across stops and starts.</li></ul>""",
    ),
    (
        "gpu",
        "GPUs",
        """<p>GPU sandboxes provide NVIDIA GPUs for CUDA, model inference, and Blender Cycles rendering. The
<code>l4-3gb</code> slice starts in seconds; full GPUs can take a few minutes while capacity is added.
Blender GPU sandboxes come preconfigured for CUDA rendering.</p>""",
    ),
    (
        "storage",
        "Files, storage, and databases",
        """<ul><li><strong>Workspace</strong>: files inside a sandbox under <code>/workspace</code>.</li>
<li><strong>Object storage</strong>: private files for your account that outlive any sandbox. Your
assistant can save workspace files there and read them back.</li>
<li><strong>PostgreSQL</strong>: every account has its own database, reachable only from your
sandboxes.</li></ul>
<p>You can browse sandboxes, storage, and files in the <a href="/dashboard/login">dashboard</a>.</p>""",
    ),
    (
        "publish",
        "Publishing and automations",
        """<p>Your assistant can publish a static website from a sandbox, expose a running web app on a
temporary public link, or deploy it as a separate app. Published content is visible to anyone with the
link, so only publish what you mean to share.</p>
<p>Automations run a command in one of your sandboxes on a schedule (for example daily at 08:00) or
once as a job, and keep a run history you can check later.</p>""",
    ),
    (
        "plans",
        "Plans, credit, and limits",
        """<p>Compute is prepaid and metered every 60 seconds. When an account's credit reaches zero, running
compute stops; there are no overage charges. Plans and credit packs are managed in the
<a href="/dashboard/login">dashboard</a>, and plan details are on the <a href="/#pricing">pricing
page</a>.</p>
<p>The Free plan includes one concurrent sandbox with a one-hour run limit. Instant sandboxes, GPUs,
persistent workspaces, and schedules are included in paid plans.</p>""",
    ),
    (
        "security",
        "Security and privacy",
        """<ul><li>Each sandbox is isolated from the host and from other accounts.</li>
<li>Storage and databases are scoped to your sign-in, and persistent storage is encrypted at rest.</li>
<li>Infrastructure credentials never enter the conversation or your browser.</li>
<li>Do not paste passwords, API keys, or payment details into the conversation or into sandboxes.</li></ul>
<p>Read the <a href="/privacy">Privacy Policy</a>, <a href="/terms">Terms</a>, and
<a href="/acceptable-use">Acceptable Use Policy</a>.</p>""",
    ),
    (
        "troubleshooting",
        "Troubleshooting",
        """<ul><li><strong>The sandbox is still starting.</strong> First starts and GPU sandboxes can take a
little longer; your assistant checks again until it is ready.</li>
<li><strong>“The sandbox failed to start.”</strong> A custom image must be linux/amd64 and include
<code>/bin/sh</code>; distroless and scratch images cannot run.</li>
<li><strong>“Not included in this account.”</strong> The feature needs a paid plan; see the
dashboard.</li>
<li><strong>“No compute credit left.”</strong> Add credit or wait for your plan's next monthly
credit.</li></ul>""",
    ),
]


def _docs_html(support: str) -> str:
    toc = "".join(f'<li><a href="#{anchor}">{html.escape(title)}</a></li>' for anchor, title, _ in _DOCS_SECTIONS)
    sections = "".join(
        f'<section id="{anchor}" class="doc-section"><h2>{html.escape(title)}</h2>{body}</section>'
        for anchor, title, body in _DOCS_SECTIONS
    )
    email = html.escape(support)
    return (
        _page_head(
            "Documentation — ATL Sandbox",
            "How to connect ATL Sandbox to ChatGPT and Claude and use sandboxes, GPUs, storage, and publishing.",
        )
        + _site_header(bordered=True)
        + '<main class="shell doc docs"><span class="eyebrow">Documentation</span><h1>Using ATL Sandbox</h1>'
        '<p class="meta">Connect ATL Sandbox to ChatGPT or Claude, then ask for what you need in plain language.</p>'
        f'<nav class="doc-toc" aria-label="On this page"><ol>{toc}</ol></nav>{sections}'
        f'<p class="contact">Questions or problems: <a href="mailto:{email}">{email}</a> · '
        '<a href="/support">Support</a></p></main>\n'
        + _site_footer()
    )


def _notice_html(title: str, message: str) -> str:
    return (
        _page_head(f"{title} — ATL Sandbox")
        + _site_header(bordered=True)
        + f'<main class="shell notice"><h1>{html.escape(title)}</h1><p>{html.escape(message)}</p>'
        '<div class="actions"><a class="button" href="/dashboard">Open your dashboard</a>'
        '<a class="button secondary" href="/">Back to home</a></div></main>\n'
        + _site_footer()
    )

def _cognito_url(path: str) -> str:
    domain = os.environ["GVISOR_APP_COGNITO_DOMAIN"].strip().removesuffix("/")
    if not domain.startswith("https://"):
        domain = f"https://{domain}"
    return f"{domain}/{path.lstrip('/')}"


def _oauth_metadata_issuer() -> str:
    issuer = os.environ["GVISOR_APP_OAUTH_METADATA_ISSUER"].strip().rstrip("/")
    if not issuer.startswith("https://"):
        raise RuntimeError("GVISOR_APP_OAUTH_METADATA_ISSUER must be an HTTPS URL")
    return f"{issuer}/"


def _allowed_client_redirect(redirect_uri: str) -> bool:
    """OAuth redirect URIs of the assistant clients ATL serves: ChatGPT and the hosted Claude apps.

    Claude Code's loopback redirects are not accepted: their ports vary per
    session and the Cognito client can only register exact callback URLs.
    """

    parsed = urllib.parse.urlsplit(redirect_uri)
    if parsed.scheme != "https" or parsed.query or parsed.fragment or parsed.port is not None:
        return False
    if parsed.hostname == "chatgpt.com":
        return (
            parsed.path == "/connector_platform_oauth_redirect"
            or re.fullmatch(r"/connector/oauth/[A-Za-z0-9_-]+", parsed.path) is not None
        )
    return parsed.hostname == "claude.ai" and parsed.path == "/api/mcp/auth_callback"


@functools.lru_cache(maxsize=2)
def _oidc_signing_material(private_key_pem: str) -> tuple[ec.EllipticCurvePrivateKey, str, dict[str, Any]]:
    loaded = serialization.load_pem_private_key(private_key_pem.encode(), password=None)
    if not isinstance(loaded, ec.EllipticCurvePrivateKey) or not isinstance(loaded.curve, ec.SECP256R1):
        raise RuntimeError("ATL OIDC signing key must be an unencrypted P-256 EC private key")
    public_der = loaded.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    key_id = hashlib.sha256(public_der).hexdigest()[:24]
    public_jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(loaded.public_key()))
    public_jwk.update({"kid": key_id, "use": "sig", "alg": "ES256"})
    return loaded, key_id, public_jwk


def _oidc_signer() -> tuple[ec.EllipticCurvePrivateKey, str, dict[str, Any]]:
    private_key_pem = os.getenv("GVISOR_APP_OIDC_SIGNING_PRIVATE_KEY", "")
    if not private_key_pem:
        raise RuntimeError("GVISOR_APP_OIDC_SIGNING_PRIVATE_KEY is required for OpenID support")
    return _oidc_signing_material(private_key_pem)


@functools.lru_cache(maxsize=4)
def _oidc_upstream_jwks(jwks_url: str) -> jwt.PyJWKClient:
    return jwt.PyJWKClient(jwks_url)


def _broker_id_token(upstream_token: str) -> str:
    token_issuer = os.environ["GVISOR_APP_OAUTH_ISSUER"].rstrip("/")
    client_id = os.environ["GVISOR_APP_COGNITO_CLIENT_ID"]
    jwks_url = os.getenv("GVISOR_APP_JWKS_URL", f"{token_issuer}/.well-known/jwks.json")
    signing_key = _oidc_upstream_jwks(jwks_url).get_signing_key_from_jwt(upstream_token)
    claims = jwt.decode(
        upstream_token,
        signing_key.key,
        algorithms=["RS256", "ES256"],
        audience=client_id,
        issuer=token_issuer,
    )
    if claims.get("token_use") != "id" or not claims.get("sub"):
        raise RuntimeError("Cognito returned an invalid ID token")
    claims["iss"] = _oauth_metadata_issuer()
    private_key, key_id, _ = _oidc_signer()
    return jwt.encode(claims, private_key, algorithm="ES256", headers={"kid": key_id, "typ": "JWT"})


def _exchange_chatgpt_code(parameters: dict[str, str]) -> tuple[int, dict[str, Any]]:
    body = urllib.parse.urlencode(parameters).encode()
    request = urllib.request.Request(
        _cognito_url("oauth2/token"),
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            status = int(response.status)
            payload = json.loads(response.read(64_000))
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        try:
            payload = json.loads(exc.read(64_000))
        except json.JSONDecodeError:
            payload = {"error": "temporarily_unavailable"}
    except (urllib.error.URLError, json.JSONDecodeError) as exc:
        raise RuntimeError("Cognito token exchange failed") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("Cognito returned an invalid token response")
    if status < 400:
        if not isinstance(payload.get("access_token"), str):
            raise RuntimeError("Cognito did not return an access token")
        if isinstance(payload.get("id_token"), str):
            payload["id_token"] = _broker_id_token(str(payload["id_token"]))
    return status, payload


def _exchange_dashboard_code(code: str, verifier: str) -> dict[str, Any]:
    body = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "client_id": os.environ["GVISOR_APP_COGNITO_CLIENT_ID"],
            "redirect_uri": os.environ["GVISOR_APP_DASHBOARD_CALLBACK_URL"],
            "code": code,
            "code_verifier": verifier,
            "resource": os.environ["GVISOR_APP_RESOURCE_URL"],
        }
    ).encode()
    request = urllib.request.Request(
        _cognito_url("oauth2/token"),
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read(64_000))
    except (urllib.error.URLError, json.JSONDecodeError) as exc:
        raise RuntimeError("Cognito token exchange failed") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("access_token"), str):
        raise RuntimeError("Cognito did not return an access token")
    return payload


def _automation_store() -> ControlPlaneStore:
    if not os.getenv("GVISOR_APP_AUTOMATION_TABLE"):
        raise RuntimeError("sandbox automation is not enabled")
    return ControlPlaneStore.from_environment()


@functools.lru_cache(maxsize=1)
def _public_app_store() -> PublicAppStore:
    if not os.getenv("GVISOR_APP_PUBLIC_APP_TABLE") and not os.getenv("GVISOR_APP_AUTOMATION_TABLE"):
        raise RuntimeError("public application storage is not configured")
    return PublicAppStore.from_environment()


@functools.lru_cache(maxsize=1)
def _request_guard() -> DistributedRequestGuard | None:
    table_name = os.getenv("GVISOR_APP_AUTOMATION_TABLE")
    enabled = os.getenv("GVISOR_APP_DISTRIBUTED_GUARD_ENABLED", "true").lower()
    if not table_name or enabled not in {"1", "true", "yes"}:
        return None
    import boto3

    table = boto3.resource("dynamodb", region_name=os.getenv("AWS_REGION", "us-east-1")).Table(table_name)
    return DistributedRequestGuard(table)


def _enforce_request_guard(operation: str) -> None:
    guard = _request_guard()
    if guard is None:
        return
    _, _, identity_hash = _identity()
    guard.enforce(identity_hash, operation, write=operation_is_write(operation))


def _capability_secret() -> bytes:
    value = os.getenv("GVISOR_APP_CAPABILITY_SIGNING_SECRET", "")
    if len(value.encode()) < 32:
        raise RuntimeError("GVISOR_APP_CAPABILITY_SIGNING_SECRET must contain at least 32 bytes")
    return value.encode()


def _assert_owned_sandbox(alias: str) -> str:
    alias = _safe_alias(alias)
    _sandbox_platform(alias).status(_sandbox_name(alias))
    return alias


def _cancel_tenant_run(store: ControlPlaneStore, tenant_id: str, run_id: str) -> dict[str, Any]:
    run = store.cancel_run(tenant_id, run_id)
    if run.get("status") != "running":
        return run
    clean_run_id = safe_name(run_id, "run_id")
    sandbox = _safe_alias(str(run["sandbox"]))
    platform = _sandbox_platform_for_tenant(tenant_id, sandbox)
    script = (
        f"test ! -f /tmp/gvisor-automation-{clean_run_id}.pid || kill $(cat /tmp/gvisor-automation-{clean_run_id}.pid)"
    )
    platform.sandbox(f"cgpt-{tenant_id}-{sandbox}").run(["sh", "-c", script], timeout_seconds=15)
    store.update_run(tenant_id, run_id, "canceled", finished_at=datetime.now(timezone.utc).isoformat())
    return store.get_run(tenant_id, run_id)


def _create_automation(
    *,
    tenant_id: str,
    name: str,
    kind: AutomationKind,
    sandbox: str,
    action: Action,
    command: list[str] | None,
    schedule: str | None,
    timezone_name: str,
    interval_seconds: int | None,
    timeout_seconds: int,
    startup_policy: StartupPolicy = "require-running",
    shutdown_policy: ShutdownPolicy = "leave-running",
    startup_timeout_seconds: int = 600,
    max_attempts: int | None = None,
    retry_backoff_seconds: int = 5,
) -> dict[str, Any]:
    store = _automation_store()
    maximum = int(os.getenv("GVISOR_APP_MAX_AUTOMATIONS_PER_TENANT", "50"))
    if billing_enabled():
        account = _billing_store().tenant_account(tenant_id)
        selected = _billing_store().effective_plan(account)
        if selected.schedules == 0:
            raise PermissionError("scheduled tasks require Personal or higher")
        if selected.schedules is not None:
            maximum = min(maximum, selected.schedules)
    automation = build_automation(
        tenant_id=tenant_id,
        name=name,
        kind=kind,
        sandbox=sandbox,
        action=action,
        command=command,
        schedule=schedule,
        timezone_name=timezone_name,
        interval_seconds=interval_seconds,
        timeout_seconds=timeout_seconds,
        startup_policy=startup_policy,
        shutdown_policy=shutdown_policy,
        startup_timeout_seconds=startup_timeout_seconds,
        max_attempts=(3 if kind in {"SandboxSchedule", "SandboxJob"} and action == "exec" else 1)
        if max_attempts is None
        else max_attempts,
        retry_backoff_seconds=retry_backoff_seconds,
    )
    if kind == "SandboxJob":
        retained_limit = min(100, int(os.getenv("GVISOR_APP_MAX_RETAINED_JOBS_PER_TENANT", "100")))
        if len(store.list_jobs(tenant_id)) >= retained_limit:
            raise PermissionError(
                f"retained job limit ({retained_limit}) reached; delete completed jobs before submitting another"
            )
        return store.put(automation).public()
    return store.put(automation, max_count=maximum).public()


def _safe_alias(alias: str) -> str:
    normalized = alias.strip().lower()
    if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,28}[a-z0-9])?", normalized):
        raise ValueError("sandbox must be 1-30 lowercase letters, numbers, or hyphens")
    return normalized


def _sandbox_name(alias: str) -> str:
    return f"cgpt-{_tenant_id()}-{_safe_alias(alias)}"


def _workspace_path(path: str) -> str:
    candidate = PurePosixPath(path.strip())
    if candidate.is_absolute():
        try:
            relative = candidate.relative_to("/workspace")
        except ValueError as exc:
            raise ValueError("path must stay within /workspace") from exc
    else:
        relative = candidate
    if len(relative.parts) >= 2 and relative.parts[0] == ".codex" and relative.parts[1].startswith("auth.json"):
        raise PermissionError("Codex credentials cannot be accessed through MCP file or artifact tools")
    resolved = PurePosixPath("/workspace") / relative
    if ".." in relative.parts or not str(resolved).startswith("/workspace/"):
        raise ValueError("path must stay within /workspace")
    return str(resolved)


def _command_in_workspace(directory: str, argv: list[str]) -> list[str]:
    """Run an argv command from an already validated workspace directory."""

    return ["sh", "-c", f"cd -- {shlex.quote(directory)} && exec {shlex.join(argv)}"]


def _production_start_command(source_path: str, argv: list[str]) -> list[str]:
    """Rebase development source paths onto the flattened production release root."""

    if source_path == "/workspace":
        return list(argv)
    source = re.compile(re.escape(source_path.rstrip("/")) + r"(?=/|$)")
    return [source.sub("/workspace", value) for value in argv]


def _s3_prefix(alias: str) -> str:
    return f"users/{_tenant_id()}/sandboxes/{_safe_alias(alias)}"


def _user_s3_prefix() -> str:
    return f"users/{_tenant_id()}/home"


def _internal_s3_prefix(sandbox_name: str) -> str:
    match = INTERNAL_SANDBOX_RE.fullmatch(sandbox_name)
    if match is None:
        raise ValueError("invalid internal sandbox name")
    return f"users/{match.group(1)}/sandboxes/{match.group(2)}"


def _internal_user_s3_prefix(sandbox_name: str) -> str:
    match = INTERNAL_SANDBOX_RE.fullmatch(sandbox_name)
    if match is None:
        raise ValueError("invalid internal sandbox name")
    return f"users/{match.group(1)}/home"


def _artifact_prefix(prefix: str) -> str:
    candidate = PurePosixPath(prefix)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError("prefix must be a relative path without traversal")
    return "" if str(candidate) == "." else str(candidate)


def _storage_secret() -> bytes:
    secret = os.getenv("GVISOR_APP_STORAGE_SIGNING_SECRET", "")
    if len(secret.encode()) < 32:
        raise RuntimeError("GVISOR_APP_STORAGE_SIGNING_SECRET must contain at least 32 bytes")
    return secret.encode()


def _storage_token(sandbox_name: str) -> str:
    match = INTERNAL_SANDBOX_RE.fullmatch(sandbox_name)
    if match is None:
        raise ValueError("invalid internal sandbox name")
    ttl = int(os.getenv("GVISOR_APP_STORAGE_TOKEN_TTL_SECONDS", "86400"))
    if not 300 <= ttl <= 86400:
        raise RuntimeError("storage token TTL must be between 300 and 86400 seconds")
    now = int(time.time())
    return jwt.encode(
        {
            "iss": "gvisor-chatgpt-storage",
            "aud": "sandbox-storage",
            "sub": sandbox_name,
            "tenant": match.group(1),
            "scope": "home objects",
            "iat": now,
            "exp": now + ttl,
            "jti": secrets.token_hex(16),
        },
        _storage_secret(),
        algorithm="HS256",
    )


def _storage_request_allowed(sandbox_name: str, authorization: str | None) -> bool:
    if not authorization or not authorization.startswith("Bearer "):
        return False
    token = authorization.removeprefix("Bearer ").strip()
    try:
        claims = jwt.decode(
            token,
            _storage_secret(),
            algorithms=["HS256"],
            audience="sandbox-storage",
            issuer="gvisor-chatgpt-storage",
            options={"require": ["exp", "iat", "iss", "aud", "sub", "tenant", "jti"]},
        )
        match = INTERNAL_SANDBOX_RE.fullmatch(sandbox_name)
        return bool(
            match is not None
            and claims.get("sub") == sandbox_name
            and claims.get("tenant") == match.group(1)
            and claims.get("scope") == "home objects"
        )
    except (jwt.PyJWTError, RuntimeError, ValueError):
        return False


def _artifact_download_url(
    sandbox: str,
    artifact_key: str,
    *,
    expires_seconds: int,
) -> str:
    """Issue a short-lived S3 URL for exactly one tenant-scoped artifact."""

    if not 60 <= expires_seconds <= 3600:
        raise ValueError("expires_seconds must be between 60 and 3600")
    relative_key = _artifact_prefix(artifact_key)
    if not relative_key:
        raise ValueError("artifact_key must name an object")
    bucket = os.environ["GVISOR_APP_S3_BUCKET"]
    key = f"{_s3_prefix(sandbox)}/{relative_key}"
    filename = urllib.parse.quote(PurePosixPath(relative_key).name, safe="")
    return _s3_client().generate_presigned_url(
        "get_object",
        Params={
            "Bucket": bucket,
            "Key": key,
            "ResponseContentDisposition": f"attachment; filename*=UTF-8''{filename}",
        },
        ExpiresIn=expires_seconds,
    )


def _artifact_tool_result(
    *,
    sandbox: str,
    artifact_key: str,
    size: int,
    content_type: str,
    expires_seconds: int,
) -> CallToolResult:
    url = _artifact_download_url(sandbox, artifact_key, expires_seconds=expires_seconds)
    filename = PurePosixPath(artifact_key).name
    return CallToolResult(
        content=[
            TextContent(
                type="text",
                text=(
                    f"{filename} is ready ({size} bytes, {content_type}). "
                    f"Give the user this temporary S3 download link, which expires in {expires_seconds} seconds: {url}"
                ),
            )
        ]
    )


def _sandbox_s3_env(alias: str) -> dict[str, str]:
    return _sandbox_s3_env_for_tenant(_tenant_id(), alias)


def _sandbox_s3_env_for_tenant(tenant_id: str, alias: str) -> dict[str, str]:
    bucket = os.getenv("GVISOR_APP_S3_BUCKET")
    if not bucket:
        return {}
    if not re.fullmatch(r"[0-9a-f]{16}|[0-9a-f]{24}", tenant_id):
        raise ValueError("invalid tenant identifier")
    alias = _safe_alias(alias)
    internal_name = f"cgpt-{tenant_id}-{alias}"
    endpoint = os.getenv(
        "GVISOR_APP_SANDBOX_STORAGE_ENDPOINT",
        "http://atl-sandbox-storage:8000/storage/v1",
    ).rstrip("/")
    proxy = os.getenv(
        "GVISOR_APP_SANDBOX_EGRESS_PROXY",
        "http://atl-sandbox-egress.default.svc.cluster.local:3128",
    )
    no_proxy = "127.0.0.1,localhost,atl-sandbox-storage.default.svc.cluster.local"
    return {
        "SANDBOX_STORAGE_ENDPOINT": f"{endpoint}/{internal_name}/home",
        "SANDBOX_ARTIFACT_STORAGE_ENDPOINT": f"{endpoint}/{internal_name}/objects",
        "SANDBOX_STORAGE_TOKEN": _storage_token(internal_name),
        "HTTP_PROXY": proxy,
        "HTTPS_PROXY": proxy,
        "http_proxy": proxy,
        "https_proxy": proxy,
        "NO_PROXY": no_proxy,
        "no_proxy": no_proxy,
    }


def _s3_client():
    import boto3

    return boto3.client("s3", region_name=os.getenv("AWS_REGION", "us-east-1"))


def _put_encryption() -> dict[str, str]:
    kms_key = os.getenv("GVISOR_APP_S3_KMS_KEY_ID")
    if kms_key:
        return {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": kms_key}
    return {"ServerSideEncryption": "AES256"}


def _content_type(path: str, requested: str | None = None) -> str:
    value = requested or mimetypes.guess_type(path)[0] or "application/octet-stream"
    if not 1 <= len(value) <= 200 or "\r" in value or "\n" in value:
        raise ValueError("content_type is invalid")
    return value


def _public_site_prefix(site: str, release: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{16}", release):
        raise ValueError("release must be a 16-character hexadecimal identifier")
    return f"sites/{_tenant_id()}/{_safe_alias(site)}/{release}"


def _image_catalog() -> dict[str, sandbox_images.CatalogEntry]:
    """Built-in environment aliases plus operator entries from GVISOR_APP_IMAGE_CATALOG."""

    builtin = [
        sandbox_images.CatalogEntry(alias, image, CPU_IMAGE_DESCRIPTIONS.get(alias, ""), cpu=True, gpu=False)
        for alias, image in CPU_IMAGE_ALIASES.items()
    ] + [
        sandbox_images.CatalogEntry(alias, image, GPU_IMAGE_DESCRIPTIONS.get(alias, ""), cpu=False, gpu=True)
        for alias, image in GPU_IMAGE_ALIASES.items()
    ]
    return sandbox_images.load_catalog(builtin)


def _exact_allowed_images(variable: str, defaults: list[str]) -> set[str]:
    return {value.strip() for value in os.getenv(variable, ",".join(defaults)).split(",") if value.strip()}


def _developer_public_images_enabled() -> bool:
    return os.getenv("GVISOR_APP_DEVELOPER_PUBLIC_IMAGES", "false").lower() in {"1", "true", "yes"}


def _public_images_allowed(security_profile: str) -> bool:
    """Developer-mode sandboxes may run any public image when the operator allows it.

    The restricted profile keeps the catalog and trusted sources: it is the
    default for ChatGPT, and the profile users pick when they have no reason
    to bring their own image.
    """

    return security_profile == "developer" and _developer_public_images_enabled()


def _listed_trusted_sources() -> list[str]:
    """Trusted sources safe to show users: private ECR patterns name the AWS account."""

    return [source for source in sandbox_images.trusted_sources() if ".dkr.ecr." not in source]


def _image_choice_error(exc: Exception, *, gpu: bool, any_public: bool = False) -> ValueError:
    aliases = [entry.alias for entry in _image_catalog().values() if (entry.gpu if gpu else entry.cpu)]
    if any_public:
        return ValueError(
            f"{exc}. Use an environment alias ({', '.join(aliases)}) or a public linux/amd64 container "
            "image; call list_sandbox_environments for details."
        )
    sources = ", ".join(_listed_trusted_sources()) or "none"
    hint = (
        " Any other public image is accepted with security_profile=developer."
        if _developer_public_images_enabled()
        else ""
    )
    return ValueError(
        f"{exc}. Use an environment alias ({', '.join(aliases)}) or an image from a trusted source "
        f"({sources}); call list_sandbox_environments for details.{hint}"
    )


def _resolve_custom_image(image: str, *, gpu: bool, any_public: bool) -> str:
    try:
        if any_public:
            return sandbox_images.resolve_public(image).image
        return sandbox_images.resolve_trusted(image).image
    except sandbox_images.ImageNotAllowed as exc:
        raise _image_choice_error(exc, gpu=gpu, any_public=any_public) from None


def _allowed_image(image: str, *, any_public: bool = False) -> str:
    """Resolve a CPU image choice to a pinned reference, or refuse it."""

    requested = image.strip().lower()
    alias = CPU_IMAGE_TAG_ALIASES.get(requested, requested)
    entry = _image_catalog().get(alias)
    if entry is not None and entry.cpu:
        return entry.image
    if image.strip() in _exact_allowed_images("GVISOR_APP_ALLOWED_IMAGES", list(CPU_IMAGE_ALIASES.values())):
        return image.strip()
    return _resolve_custom_image(image, gpu=False, any_public=any_public)


def _allowed_gpu_image(image: str, *, any_public: bool = False) -> str:
    """Resolve a GPU image choice to a pinned reference, or refuse it."""

    requested = image.strip().lower()
    entry = _image_catalog().get(requested)
    if entry is not None and entry.gpu:
        return entry.image
    if image.strip() in _exact_allowed_images("GVISOR_APP_ALLOWED_GPU_IMAGES", list(GPU_IMAGE_ALIASES.values())):
        return image.strip()
    return _resolve_custom_image(image, gpu=True, any_public=any_public)


def _catalog_gpu_image(image: str) -> bool:
    return any(entry.gpu and entry.image == image for entry in _image_catalog().values())


SandboxCPU = Literal[1, 2, 4, 8, 16, 32, 64]


def _sandbox_cpu_request(selected: Plan, image: str, cpu: int | None) -> str:
    """Return the CPU reservation for a new CPU sandbox, enforcing the plan's ceiling."""

    if cpu is None:
        return _cpu_request_for_image(image)
    if cpu not in (1, 2, 4, 8, 16, 32, 64):
        raise ValueError("cpu must be 1, 2, 4, 8, 16, 32 or 64")
    limit = max_sandbox_cpu(selected)
    if cpu > limit:
        hint = "" if selected.name == "advanced" else "; the Advanced plan allows up to 64"
        raise PermissionError(f"this account allows at most {limit} vCPU per sandbox{hint}")
    return str(cpu)


def _billable_cpu(cpu_request: str) -> int:
    """Whole vCPUs billed for a CPU reservation such as "500m" or "16"."""

    value = cpu_request.strip()
    cores = int(value[:-1]) / 1000 if value.endswith("m") else float(value)
    return max(1, math.ceil(cores))


def _cpu_request_for_image(image: str) -> str:
    """Give render workloads a usable baseline without changing other pools.

    Only catalog aliases and exact references are compared, so this never
    contacts a registry; image validation happens in _allowed_image.
    """

    requested = image.strip().lower()
    entry = _image_catalog().get(CPU_IMAGE_TAG_ALIASES.get(requested, requested))
    resolved = entry.image if entry is not None and entry.cpu else image.strip()
    if resolved == BLENDER_IMAGE:
        return os.getenv("GVISOR_APP_BLENDER_CPU_REQUEST", "1")
    return "500m"


def _enabled_gpu_profiles() -> dict[str, GPUProfile]:
    configured = os.getenv("GVISOR_APP_GPU_TYPES", ",".join(GPU_PROFILES)).split(",")
    enabled: dict[str, GPUProfile] = {}
    for value in configured:
        gpu_type = value.strip().lower()
        if not gpu_type:
            continue
        if gpu_type not in GPU_PROFILES:
            raise RuntimeError(f"GVISOR_APP_GPU_TYPES contains unknown GPU type {gpu_type!r}")
        enabled[gpu_type] = GPU_PROFILES[gpu_type]
    return enabled


def _gpu_profile(gpu_type: str) -> GPUProfile:
    profile = _enabled_gpu_profiles().get(gpu_type.strip().lower())
    if profile is None:
        choices = ", ".join(_enabled_gpu_profiles())
        raise ValueError(f"GPU type is not available; choose one of: {choices}")
    if not profile.runtime_supported:
        raise ValueError(f"GPU type {profile.type!r} is unavailable: {profile.unavailable_reason}")
    return profile


def _allowed_codex_image(image: str) -> str:
    allowed = {
        value.strip()
        for value in os.getenv("GVISOR_APP_ALLOWED_CODEX_IMAGES", DEFAULT_CODEX_IMAGE).split(",")
        if value.strip()
    }
    if image not in allowed:
        raise ValueError("Codex image is not allowed")
    return image


def _sandbox_storage(ebs_size_gib: int) -> EBSBlockStorage:
    if not 1 <= ebs_size_gib <= int(os.getenv("GVISOR_APP_MAX_EBS_GIB", "50")):
        raise ValueError("storage_size_gib is outside the configured limit")
    return EBSBlockStorage(
        size_gib=ebs_size_gib,
        storage_class_name=os.getenv("GVISOR_APP_STORAGE_CLASS", "gvisor-gp3-encrypted"),
    )


def _instant_workspace(size_gib: int) -> EphemeralWorkspace:
    """Build a bounded, PVC-free, intentionally disposable workspace."""

    maximum_size = int(os.getenv("GVISOR_APP_MAX_INSTANT_WORKSPACE_GIB", "20"))
    if not 1 <= size_gib <= maximum_size:
        raise ValueError(f"workspace_size_gib must be between 1 and {maximum_size}")
    return EphemeralWorkspace(size_gib=size_gib)


def _instant_node_selector() -> dict[str, str]:
    """Prefer Spot through Karpenter unless the operator forces On-Demand."""

    enabled = os.getenv("GVISOR_APP_INSTANT_SPOT_ENABLED", "false").strip().lower()
    if enabled in {"1", "true", "yes"}:
        # The Karpenter NodePools admit Spot and On-Demand. Leaving capacity
        # unconstrained lets Karpenter prefer Spot and fall back when EC2 has
        # no suitable Spot offering.
        return {}
    return dict(ON_DEMAND_NODE_SELECTOR)


def _sandbox_labels() -> dict[str, str]:
    tenant = _tenant_id()
    return {
        "gvisor-sandbox/owner": tenant,
        "gvisor-sandbox/tenant": tenant,
        "gvisor-sandbox/source": "chatgpt",
    }


def _instant_sandbox_spec(
    record: dict[str, str],
    alias: str,
    *,
    image: str,
    security_profile: Literal["restricted", "developer"],
    memory_gib: Literal[2, 4, 8, 16],
    workspace_size_gib: int,
    dynamic_database_proxy: bool = False,
    cpu: str | None = None,
) -> SandboxSpec:
    return SandboxSpec(
        image=_allowed_image(image, any_public=_public_images_allowed(security_profile)),
        security_profile=security_profile,
        resources=ComputeResources(
            cpu=cpu or _cpu_request_for_image(image),
            memory=f"{memory_gib}Gi",
            ephemeral_storage=f"{workspace_size_gib + 1}Gi",
        ),
        env={**_sandbox_s3_env(alias), **_database_environment(record)},
        database_proxy=_database_proxy(record, dynamic=dynamic_database_proxy),
        ephemeral_workspace=_instant_workspace(workspace_size_gib),
        node_selector=_instant_node_selector(),
        labels={
            **_sandbox_labels(),
            "gvisor-sandbox/startup-class": "instant",
            "gvisor-sandbox/storage": "disposable",
        },
        ttl_seconds=int(os.getenv("GVISOR_APP_SANDBOX_TTL", "86400")),
    )


def _instant_gpu_sandbox_spec(
    record: dict[str, str],
    alias: str,
    *,
    profile: GPUProfile,
    image: str,
    security_profile: Literal["restricted", "developer"],
    workspace_size_gib: int,
    dynamic_database_proxy: bool = False,
) -> SandboxSpec:
    """Build a disposable fractional-GPU sandbox suitable for warm pooling."""

    if profile.type != "l4-3gb":
        raise ValueError("instant GPU sandboxes currently support only l4-3gb")
    return SandboxSpec(
        image=_allowed_gpu_image(image, any_public=_public_images_allowed(security_profile)),
        security_profile=security_profile,
        gpu=GPU(
            type=profile.type,
            count=1,
            node_selector={profile.selector_key: profile.selector_value},
        ),
        resources=ComputeResources(
            cpu=os.getenv("GVISOR_APP_INSTANT_GPU_CPU_REQUEST", "1"),
            memory=os.getenv("GVISOR_APP_INSTANT_GPU_MEMORY_REQUEST", "4Gi"),
            ephemeral_storage=f"{workspace_size_gib + 1}Gi",
        ),
        env={
            **_sandbox_s3_env(alias),
            **_database_environment(record),
            "SANDBOX_GPU_MODEL": profile.model,
            "SANDBOX_GPU_MEMORY_GB": str(profile.memory_gb),
            "SANDBOX_GPU_FRACTION": profile.gpu_fraction,
            # G6f vGPU initialization maps device memory through an RM ioctl
            # guarded by gVisor's graphics capability. This is intentionally
            # scoped to the disposable fractional-GPU profile.
            "NVIDIA_DRIVER_CAPABILITIES": "compute,utility,graphics",
        },
        database_proxy=_database_proxy(record, dynamic=dynamic_database_proxy),
        ephemeral_workspace=_instant_workspace(workspace_size_gib),
        node_selector=_instant_node_selector(),
        labels={
            **_sandbox_labels(),
            "gvisor-sandbox/accelerator": "nvidia",
            "gvisor-sandbox/gpu-type": profile.type,
            "gvisor-sandbox/startup-class": "instant",
            "gvisor-sandbox/storage": "disposable",
        },
        ttl_seconds=int(os.getenv("GVISOR_APP_GPU_SANDBOX_TTL", "7200")),
    )


def _replenish_instant_pool(platform: SandboxPlatform, spec: SandboxSpec) -> None:
    count = int(os.getenv("GVISOR_APP_INSTANT_WARM_POOL_PER_TENANT", "0"))
    if count <= 0:
        return
    idle_seconds = int(os.getenv("GVISOR_APP_INSTANT_WARM_POOL_IDLE_SECONDS", "900"))

    def reconcile() -> None:
        try:
            platform.ensure_disposable_pool(spec, count=count, idle_seconds=idle_seconds)
        except Exception:
            LOGGER.exception("failed to replenish tenant instant warm pool")

    threading.Thread(
        target=reconcile,
        name=f"instant-pool-{platform.namespace}",
        daemon=True,
    ).start()


def _neutral_pool_enabled() -> bool:
    return os.getenv("GVISOR_APP_NEUTRAL_POOL_ENABLED", "false").lower() in {
        "1",
        "true",
        "yes",
    }


def _neutral_pool_eligible(
    *,
    image: str,
    security_profile: str,
    memory_gib: int,
    workspace_size_gib: int,
) -> bool:
    if not _neutral_pool_enabled():
        return False
    aliases = {
        value.strip()
        for value in os.getenv("GVISOR_APP_NEUTRAL_POOL_IMAGES", "python,node").split(",")
        if value.strip()
    }
    catalog = _image_catalog()

    def cpu_catalog_image(value: str) -> str:
        alias = CPU_IMAGE_TAG_ALIASES.get(value.strip().lower(), value.strip().lower())
        entry = catalog.get(alias)
        return entry.image if entry is not None and entry.cpu else value.strip()

    # Only catalog aliases are pooled; an arbitrary trusted image is never
    # resolved here, so eligibility checks make no registry requests.
    resolved = cpu_catalog_image(image)
    eligible_images = {cpu_catalog_image(value) for value in aliases}
    return (
        resolved in eligible_images and security_profile == "restricted" and memory_gib == 2 and workspace_size_gib == 4
    )


def _neutral_pool_spec(spec: SandboxSpec) -> SandboxSpec:
    proxy = spec.database_proxy
    if proxy is not None:
        proxy = DatabaseProxy(image=proxy.image, dynamic=True)
    return replace(
        spec,
        env={},
        labels={
            "gvisor-sandbox/startup-class": "instant",
            "gvisor-sandbox/storage": "disposable",
        },
        database_proxy=proxy,
        ttl_seconds=None,
    )


def _replenish_neutral_pool(platform: SandboxPlatform, spec: SandboxSpec) -> None:
    if spec.gpu is not None:
        count_env = (
            "GVISOR_APP_INSTANT_GPU_DEVELOPER_POOL_SIZE"
            if spec.security_profile == SecurityProfile.DEVELOPER
            else "GVISOR_APP_INSTANT_GPU_POOL_SIZE"
        )
        count = int(os.getenv(count_env, "0" if spec.security_profile == SecurityProfile.DEVELOPER else "1"))
        idle_env = "GVISOR_APP_INSTANT_GPU_POOL_IDLE_SECONDS"
    else:
        count = int(os.getenv("GVISOR_APP_NEUTRAL_POOL_SIZE", "4"))
        idle_env = "GVISOR_APP_NEUTRAL_POOL_IDLE_SECONDS"
    if count <= 0:
        return
    idle_seconds = int(os.getenv(idle_env, "900"))
    pool_spec = _neutral_pool_spec(spec)

    def reconcile() -> None:
        try:
            with _NEUTRAL_POOL_RECONCILE_LOCK:
                platform.ensure_disposable_pool(
                    pool_spec,
                    count=count,
                    idle_seconds=idle_seconds,
                    tenant_neutral=True,
                )
        except Exception:
            LOGGER.exception("failed to replenish tenant-neutral instant pool")

    threading.Thread(
        target=reconcile,
        name=f"neutral-pool-{platform.namespace}",
        daemon=True,
    ).start()


def _bootstrap_neutral_pool() -> set[str]:
    """Seed reviewed common profiles without constructing any tenant identity.

    Returns the warm keys of the seeded profiles, which stay warm indefinitely;
    any other profile's warm Pod is a per-request refill that must expire.
    """

    if not _neutral_pool_enabled() or not os.getenv("KUBERNETES_SERVICE_HOST"):
        return set()
    aliases = [
        value.strip()
        for value in os.getenv("GVISOR_APP_NEUTRAL_POOL_IMAGES", "python,node").split(",")
        if value.strip()
    ]
    proxy = None
    if database_enabled():
        if not database_gateway_enabled():
            raise RuntimeError("tenant-neutral pool requires the secure database gateway")
        proxy = DatabaseProxy(image=os.environ["GVISOR_APP_DATABASE_GATEWAY_IMAGE"], dynamic=True)
    platform = _neutral_platform()
    seeded: set[str] = set()
    for image in aliases:
        spec = SandboxSpec(
            image=_allowed_image(image),
            security_profile="restricted",
            resources=ComputeResources(
                cpu=_cpu_request_for_image(image),
                memory="2Gi",
                ephemeral_storage="5Gi",
            ),
            database_proxy=proxy,
            ephemeral_workspace=EphemeralWorkspace(size_gib=4),
            node_selector=_instant_node_selector(),
            labels={
                "gvisor-sandbox/startup-class": "instant",
                "gvisor-sandbox/storage": "disposable",
            },
        )
        seeded.add(platform.disposable_pool_key(_neutral_pool_spec(spec), tenant_neutral=True))
        _replenish_neutral_pool(platform, spec)

    if (
        os.getenv("GVISOR_APP_GPU_ENABLED", "false").lower() in {"1", "true", "yes"}
        and os.getenv("GVISOR_APP_INSTANT_GPU_POOL_ENABLED", "false").lower() in {"1", "true", "yes"}
        and "l4-3gb" in _enabled_gpu_profiles()
    ):
        profile = _gpu_profile("l4-3gb")
        for security_profile in ("restricted", "developer"):
            spec = SandboxSpec(
                image=_allowed_gpu_image(os.getenv("GVISOR_APP_INSTANT_GPU_IMAGE", DEFAULT_GPU_IMAGE)),
                gpu=GPU(
                    type=profile.type,
                    count=1,
                    node_selector={profile.selector_key: profile.selector_value},
                ),
                security_profile=security_profile,
                resources=ComputeResources(
                    cpu=os.getenv("GVISOR_APP_INSTANT_GPU_CPU_REQUEST", "1"),
                    memory=os.getenv("GVISOR_APP_INSTANT_GPU_MEMORY_REQUEST", "4Gi"),
                    ephemeral_storage="5Gi",
                ),
                database_proxy=proxy,
                ephemeral_workspace=EphemeralWorkspace(size_gib=4),
                node_selector=_instant_node_selector(),
                labels={
                    "gvisor-sandbox/accelerator": "nvidia",
                    "gvisor-sandbox/gpu-type": profile.type,
                    "gvisor-sandbox/startup-class": "instant",
                    "gvisor-sandbox/storage": "disposable",
                },
            )
            seeded.add(platform.disposable_pool_key(_neutral_pool_spec(spec), tenant_neutral=True))
            _replenish_neutral_pool(platform, spec)
    return seeded


def _start_neutral_pool_reconciler() -> None:
    """Continuously repair forcefully disrupted or otherwise missing warm slots."""

    if not _neutral_pool_enabled() or not os.getenv("KUBERNETES_SERVICE_HOST"):
        return
    interval = int(os.getenv("GVISOR_APP_NEUTRAL_POOL_RECONCILE_SECONDS", "10"))
    if not 5 <= interval <= 300:
        raise ValueError("GVISOR_APP_NEUTRAL_POOL_RECONCILE_SECONDS must be between 5 and 300")

    def reconcile_forever() -> None:
        while True:
            time.sleep(interval)
            try:
                seeded = _bootstrap_neutral_pool()
                # A request for any other profile leaves a refill Pod behind;
                # on g6f that holds a whole GPU node. Expire it once idle.
                for name in _neutral_platform().expire_idle_warm_pods(keep_keys=seeded):
                    LOGGER.info("expired idle warm Pod %s", name)
            except Exception:
                LOGGER.exception("tenant-neutral pool reconciliation failed")

    threading.Thread(
        target=reconcile_forever,
        name="neutral-pool-reconciler",
        daemon=True,
    ).start()


def _start_legacy_gateway_reaper() -> None:
    """Retire migration-only gateways in this existing control-plane process."""

    if not database_gateway_enabled() or not os.getenv("KUBERNETES_SERVICE_HOST"):
        return
    interval = int(os.getenv("GVISOR_APP_DATABASE_GATEWAY_REAPER_SECONDS", "60"))
    if not 30 <= interval <= 3600:
        raise ValueError("GVISOR_APP_DATABASE_GATEWAY_REAPER_SECONDS must be between 30 and 3600")

    def reap_forever() -> None:
        while True:
            time.sleep(interval)
            try:
                expired = _neutral_platform().cleanup_expired(delete_storage=False)
                for sandbox_name in expired:
                    LOGGER.info("deleted expired disposable sandbox %s", sandbox_name)
                results = cleanup_retired_legacy_gateways()
                for tenant_id, status in results.items():
                    if status == "deleted":
                        LOGGER.info("deleted retired database gateway for tenant %s", tenant_id)
                    elif status.startswith("failed:"):
                        LOGGER.error(
                            "failed to delete retired database gateway for tenant %s: %s",
                            tenant_id,
                            status,
                        )
            except Exception:
                LOGGER.exception("legacy database gateway reconciliation failed")

    threading.Thread(
        target=reap_forever,
        name="legacy-database-gateway-reaper",
        daemon=True,
    ).start()


def _meter_running_sandboxes_once(now: int | None = None) -> int:
    """Charge running managed Pods and stop them when prepaid credit is exhausted."""

    if not billing_enabled():
        return 0
    from kubernetes import client, config

    if os.getenv("KUBERNETES_SERVICE_HOST"):
        config.load_incluster_config()
    else:
        config.load_kube_config()
    core = client.CoreV1Api()
    apps = client.AppsV1Api()
    through = ((now or int(time.time())) // 60) * 60
    pods = core.list_pod_for_all_namespaces(
        label_selector="sandbox.platform/managed=true,gvisor-sandbox/billing=true"
    ).items
    processed = 0
    store = _billing_store()
    grouped: dict[tuple[str, str, str, str], list[Any]] = {}
    for pod in pods:
        if pod.metadata.deletion_timestamp is not None or pod.status.phase != "Running":
            continue
        labels = dict(pod.metadata.labels or {})
        tenant = labels.get("gvisor-sandbox/owner")
        sandbox = labels.get("sandbox.platform/name")
        rate = labels.get("gvisor-sandbox/rate-microusd-hour")
        plan_name = labels.get("gvisor-sandbox/billing-plan", "free")
        if not tenant or not sandbox or not rate:
            continue
        grouped.setdefault((tenant, sandbox, rate, plan_name), []).append(pod)

    for (tenant, sandbox, rate, plan_name), replicas in grouped.items():
        pod = min(
            replicas,
            key=lambda candidate: (
                candidate.status.start_time or candidate.metadata.creation_timestamp
            ).timestamp()
            if (candidate.status.start_time or candidate.metadata.creation_timestamp) is not None
            else float("inf"),
        )
        started_at = pod.status.start_time or pod.metadata.creation_timestamp
        if started_at is None:
            continue
        pod_labels = dict(pod.metadata.labels or {})
        app_copy = pod_labels.get("gvisor-sandbox/public-app-kind") == "deployment"
        if app_copy:
            # App copies sleep and wake; billing starts at the current wake so
            # the time a copy spent asleep is never charged.
            started = int(started_at.timestamp())
        else:
            started = int(pod_labels.get("gvisor-sandbox/billing-started", int(started_at.timestamp())))
        selected = billing_plan(plan_name)
        expires = started + selected.max_run_seconds if selected.max_run_seconds is not None else None
        bill_through = min(through, expires) if expires is not None else through
        try:
            funded = store.consume(tenant, sandbox, started, bill_through, int(rate) * len(replicas))
        except Exception:
            LOGGER.exception("Could not meter sandbox %s; leaving it running", sandbox)
            continue
        processed += len(replicas)
        if funded and (expires is None or through < expires):
            continue
        try:
            if app_copy and not funded:
                # Keep the app router from waking it again until the owner acts.
                apps.patch_namespaced_deployment(
                    sandbox,
                    pod.metadata.namespace,
                    {"metadata": {"annotations": {APP_PAUSED_ANNOTATION: "credit"}}},
                )
            apps.patch_namespaced_deployment_scale(sandbox, pod.metadata.namespace, {"spec": {"replicas": 0}})
        except Exception as exc:
            if getattr(exc, "status", None) != 404:
                LOGGER.warning("Could not scale exhausted sandbox %s: %s", sandbox, exc)
        for replica in replicas:
            core.delete_namespaced_pod(replica.metadata.name, replica.metadata.namespace, grace_period_seconds=30)
        reason = "maximum session duration" if funded else "prepaid compute credit exhaustion"
        LOGGER.info("Stopped sandbox %s because of %s", sandbox, reason)
    return processed


def _start_billing_meter() -> None:
    if not billing_enabled():
        return

    def meter_forever() -> None:
        interval = max(30, int(os.getenv("GVISOR_APP_BILLING_METER_SECONDS", "60")))
        while True:
            try:
                _meter_running_sandboxes_once()
            except Exception:
                LOGGER.exception("sandbox billing meter failed")
            time.sleep(interval)

    threading.Thread(
        target=meter_forever,
        name="sandbox-billing-meter",
        daemon=True,
    ).start()


@functools.lru_cache(maxsize=1024)
def _platform_for_namespace(
    namespace: str,
    service_account: str | None,
    checkpoint_restore_enabled: bool,
    checkpoint_helper_image: str | None,
    checkpoint_helper_config_map: str,
) -> SandboxPlatform:
    """Reuse thread-safe Kubernetes API pools without crossing tenant namespaces."""

    return SandboxPlatform(
        namespace=namespace,
        service_account_name=service_account,
        gpu_node_selector={},
        checkpoint_restore_enabled=checkpoint_restore_enabled,
        checkpoint_helper_image=checkpoint_helper_image,
        checkpoint_helper_config_map=checkpoint_helper_config_map,
        disposable_gpu_priority_class=os.getenv("GVISOR_APP_GPU_SANDBOX_PRIORITY_CLASS") or None,
    )


def _platform() -> SandboxPlatform:
    return _platform_for_namespace(
        _tenant_namespace(),
        os.getenv("GVISOR_APP_SANDBOX_SERVICE_ACCOUNT") or None,
        os.getenv("GVISOR_APP_CHECKPOINT_RESTORE", "false").lower() == "true",
        os.getenv("GVISOR_APP_CHECKPOINT_HELPER_IMAGE") or None,
        os.getenv("GVISOR_APP_CUDA_CHECKPOINT_CONFIG_MAP", CUDA_CHECKPOINT_CONFIG_MAP),
    )


def _neutral_platform() -> SandboxPlatform:
    return _platform_for_namespace(
        os.getenv("GVISOR_APP_NEUTRAL_POOL_NAMESPACE", NEUTRAL_POOL_NAMESPACE_DEFAULT),
        None,
        False,
        None,
        CUDA_CHECKPOINT_CONFIG_MAP,
    )


def _sandbox_platform_for_tenant(tenant_id: str, alias: str) -> SandboxPlatform:
    internal_name = f"cgpt-{tenant_id}-{_safe_alias(alias)}"
    tenant = _platform_for_namespace(
        f"tenant-{tenant_id}",
        os.getenv("GVISOR_APP_SANDBOX_SERVICE_ACCOUNT") or None,
        os.getenv("GVISOR_APP_CHECKPOINT_RESTORE", "false").lower() == "true",
        os.getenv("GVISOR_APP_CHECKPOINT_HELPER_IMAGE") or None,
        os.getenv("GVISOR_APP_CUDA_CHECKPOINT_CONFIG_MAP", CUDA_CHECKPOINT_CONFIG_MAP),
    )
    try:
        tenant._apps_api().read_namespaced_deployment(internal_name, tenant.namespace)
        return tenant
    except Exception as exc:
        if getattr(exc, "status", None) != 404:
            raise
    if not _neutral_pool_enabled():
        # Preserve the Kubernetes API's normal not-found response.
        tenant._apps_api().read_namespaced_deployment(internal_name, tenant.namespace)
    neutral = _neutral_platform()
    deployment = neutral._apps_api().read_namespaced_deployment(internal_name, neutral.namespace)
    owner = (deployment.metadata.labels or {}).get("gvisor-sandbox/owner")
    if owner != tenant_id:
        raise PermissionError("sandbox ownership metadata does not match the authenticated tenant")
    return neutral


def _sandbox_platform(alias: str) -> SandboxPlatform:
    tenant_id = _tenant_id()
    internal_name = _sandbox_name(alias)
    tenant = _platform()
    try:
        tenant._apps_api().read_namespaced_deployment(internal_name, tenant.namespace)
        return tenant
    except Exception as exc:
        if getattr(exc, "status", None) != 404:
            raise
    if not _neutral_pool_enabled():
        tenant._apps_api().read_namespaced_deployment(internal_name, tenant.namespace)
    neutral = _neutral_platform()
    deployment = neutral._apps_api().read_namespaced_deployment(internal_name, neutral.namespace)
    owner = (deployment.metadata.labels or {}).get("gvisor-sandbox/owner")
    if owner != tenant_id:
        raise PermissionError("sandbox ownership metadata does not match the authenticated tenant")
    return neutral


def _acquire_neutral_quota(alias: str) -> str | None:
    """Acquire one expiring tenant sandbox slot without a cross-request race."""

    maximum = int(os.getenv("GVISOR_APP_TENANT_MAX_SANDBOXES", "5"))
    if not 1 <= maximum <= 50:
        raise RuntimeError("tenant sandbox quota must be between 1 and 50")
    table_name = os.getenv("GVISOR_APP_USER_TABLE")
    tenant = _tenant_id()
    if not table_name:
        deployments = (
            _neutral_platform()
            ._apps_api()
            .list_namespaced_deployment(
                _neutral_platform().namespace,
                label_selector=(f"sandbox.platform/managed=true,gvisor-sandbox/owner={tenant}"),
            )
        )
        if len(deployments.items) >= maximum:
            raise PermissionError("tenant concurrent sandbox quota is exhausted")
        return None

    from botocore.exceptions import ClientError

    table = _tenant_table()
    now = int(time.time())
    expires = now + int(os.getenv("GVISOR_APP_SANDBOX_TTL", "86400")) + 300
    for index in range(maximum):
        slot = str(index)
        key = f"neutral-slot#{tenant}#{slot}"
        try:
            table.put_item(
                Item={
                    "identity_hash": key,
                    "record_type": "neutral_sandbox_slot",
                    "tenant_id": tenant,
                    "sandbox": alias,
                    "expires_at": expires,
                },
                ConditionExpression=("attribute_not_exists(identity_hash) OR expires_at < :now"),
                ExpressionAttributeValues={":now": now},
            )
            return slot
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
    raise PermissionError("tenant concurrent sandbox quota is exhausted")


def _release_neutral_quota(alias: str, slot: str | None) -> None:
    if slot is None or not os.getenv("GVISOR_APP_USER_TABLE"):
        return
    from botocore.exceptions import ClientError

    key = f"neutral-slot#{_tenant_id()}#{slot}"
    try:
        _tenant_table().delete_item(
            Key={"identity_hash": key},
            ConditionExpression="sandbox = :sandbox",
            ExpressionAttributeValues={":sandbox": alias},
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise


def _api_create(call: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
    try:
        call(*args, **kwargs)
    except Exception as exc:
        if getattr(exc, "status", None) != 409:
            raise


def _api_reconcile(create: Callable[[], Any], patch: Callable[[], Any]) -> None:
    """Create a Kubernetes policy object or patch the existing object."""
    try:
        create()
    except Exception as exc:
        if getattr(exc, "status", None) != 409:
            raise
        patch()


def _tenant_resources_are_current(record: dict[str, str]) -> bool:
    selected = _effective_plan(record)
    if (
        record.get("tenant_resources_status") != "active"
        or record.get("tenant_resources_version") != TENANT_RESOURCES_VERSION
        or record.get("tenant_resources_plan") != selected.name
    ):
        return False
    return not database_enabled() or (
        record.get("database_status") == "active" and bool(record.get("database_secret_arn"))
    )


def _mark_tenant_resources_current(record: dict[str, str]) -> dict[str, str]:
    """Publish reconciled infrastructure state for fast, idempotent creates."""

    now = datetime.now(timezone.utc).isoformat()
    selected = _effective_plan(record)
    updated = {
        **record,
        "tenant_resources_status": "active",
        "tenant_resources_version": TENANT_RESOURCES_VERSION,
        "tenant_resources_plan": selected.name,
        "tenant_resources_updated_at": now,
    }
    if os.getenv("GVISOR_APP_USER_TABLE"):
        _tenant_table().update_item(
            Key={"identity_hash": record["identity_hash"]},
            UpdateExpression=(
                "SET tenant_resources_status = :active, "
                "tenant_resources_version = :version, tenant_resources_plan = :plan, "
                "tenant_resources_updated_at = :now"
            ),
            ConditionExpression="#status = :active",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":active": "active",
                ":version": TENANT_RESOURCES_VERSION,
                ":plan": selected.name,
                ":now": now,
            },
        )
    return _remember_tenant_record(record.get("identity_hash", record["tenant_id"]), updated)


def _tenant_resource_quota(selected: Plan) -> dict[str, str]:
    """Return plan-aware safety limits; these are ceilings, not reservations."""

    defaults = {
        # CPU ceilings leave room for the plan's largest sandbox (16 vCPU, or
        # 64 on Advanced) plus sidecars and a few small sandboxes.
        "free": ("2", "1", "8Gi", "18", "18", "8Gi", "16Gi"),
        "personal": ("5", "5", "100Gi", "36", "36", "32Gi", "64Gi"),
        "builder": ("15", "10", "250Gi", "52", "52", "96Gi", "192Gi"),
        "advanced": ("25", "20", "500Gi", "79", "79", "160Gi", "320Gi"),
    }
    pods, volumes, storage, cpu_requests, cpu_limits, memory_requests, memory_limits = defaults[selected.name]
    prefix = f"GVISOR_APP_{selected.name.upper()}_TENANT_"
    return {
        "pods": os.getenv(f"{prefix}MAX_PODS", pods),
        "persistentvolumeclaims": os.getenv(f"{prefix}MAX_VOLUMES", volumes),
        "requests.storage": os.getenv(f"{prefix}MAX_STORAGE", storage),
        "requests.cpu": os.getenv(f"{prefix}CPU_REQUEST_QUOTA", cpu_requests),
        "limits.cpu": os.getenv(f"{prefix}CPU_LIMIT_QUOTA", cpu_limits),
        "requests.memory": os.getenv(f"{prefix}MEMORY_REQUEST_QUOTA", memory_requests),
        "limits.memory": os.getenv(f"{prefix}MEMORY_LIMIT_QUOTA", memory_limits),
    }


def _require_tenant_pod_capacity(platform: SandboxPlatform, *, pods: int = 1) -> None:
    """Fail before packaging when the namespace cannot admit another workload."""

    try:
        quota = platform._core_api().read_namespaced_resource_quota("tenant-quota", platform.namespace)
    except Exception as exc:
        if getattr(exc, "status", None) == 404:
            return
        raise
    hard = (quota.status.hard or {}).get("pods") if quota.status else None
    used = (quota.status.used or {}).get("pods") if quota.status else None
    if hard is None or used is None:
        return
    available = int(str(hard)) - int(str(used))
    if available < pods:
        raise PermissionError(
            f"tenant compute quota has no free pod slots (used {used} of {hard}); "
            "stop a sandbox or delete an old deployment and retry"
        )


def _ensure_tenant_resources(
    default_size_gib: int | None = None,
    *,
    provision_default_storage: bool = True,
) -> dict[str, str]:
    """Idempotently provision namespace policy and the user's default EBS claim."""
    from kubernetes import client, config

    record = _tenant_record()
    if _tenant_resources_are_current(record):
        return record
    namespace = record["namespace"]
    selected = _effective_plan(record)
    if os.getenv("KUBERNETES_SERVICE_HOST"):
        config.load_incluster_config()
    else:
        config.load_kube_config()
    core = client.CoreV1Api()
    apps = client.AppsV1Api()
    networking = client.NetworkingV1Api()
    policy_api = client.PolicyV1Api()
    if namespace != os.getenv("GVISOR_APP_NAMESPACE", "default"):
        labels = {
            "gvisor-sandbox/tenant": record["tenant_id"],
            "pod-security.kubernetes.io/enforce": "baseline",
            "pod-security.kubernetes.io/audit": "restricted",
            "pod-security.kubernetes.io/warn": "restricted",
        }
        namespace_body = client.V1Namespace(metadata=client.V1ObjectMeta(name=namespace, labels=labels))
        _api_reconcile(
            lambda: core.create_namespace(namespace_body),
            lambda: core.patch_namespace(namespace, namespace_body),
        )
        quota = client.V1ResourceQuota(
            metadata=client.V1ObjectMeta(name="tenant-quota", namespace=namespace),
            spec=client.V1ResourceQuotaSpec(
                hard=_tenant_resource_quota(selected)
            ),
        )
        _api_reconcile(
            lambda: core.create_namespaced_resource_quota(namespace, quota),
            lambda: core.patch_namespaced_resource_quota("tenant-quota", namespace, quota),
        )
        limits = client.V1LimitRange(
            metadata=client.V1ObjectMeta(name="tenant-limits", namespace=namespace),
            spec=client.V1LimitRangeSpec(
                limits=[
                    # default and defaultRequest are identical so a container
                    # that omits resources is still admitted as Guaranteed,
                    # keeping its oom_score_adj independent of the node it
                    # lands on and therefore restorable from a checkpoint.
                    client.V1LimitRangeItem(
                        type="Container",
                        default={"cpu": "500m", "memory": "2Gi"},
                        default_request={"cpu": "500m", "memory": "2Gi"},
                        # Large enough for a 64 vCPU Advanced sandbox and a
                        # 16 vCPU / 32 GiB app copy; plans cap sizes below this.
                        max={"cpu": "64", "memory": "32Gi"},
                    )
                ]
            ),
        )
        _api_reconcile(
            lambda: core.create_namespaced_limit_range(namespace, limits),
            lambda: core.patch_namespaced_limit_range("tenant-limits", namespace, limits),
        )
        egress_rules = [
            client.V1NetworkPolicyEgressRule(
                to=[
                    client.V1NetworkPolicyPeer(
                        namespace_selector=client.V1LabelSelector(
                            match_labels={"kubernetes.io/metadata.name": "kube-system"}
                        ),
                        pod_selector=client.V1LabelSelector(match_labels={"k8s-app": "kube-dns"}),
                    ),
                    # EKS VPC CNI can evaluate the pre-DNAT ClusterIP;
                    # explicitly allow the kube-dns service address too.
                    client.V1NetworkPolicyPeer(
                        ip_block=client.V1IPBlock(cidr=os.getenv("GVISOR_APP_DNS_SERVICE_CIDR", "172.20.0.10/32"))
                    ),
                ],
                ports=[
                    client.V1NetworkPolicyPort(port=53, protocol="UDP"),
                    client.V1NetworkPolicyPort(port=53, protocol="TCP"),
                ],
            ),
            client.V1NetworkPolicyEgressRule(
                to=[
                    client.V1NetworkPolicyPeer(
                        namespace_selector=client.V1LabelSelector(
                            match_labels={"kubernetes.io/metadata.name": "default"}
                        ),
                        pod_selector=client.V1LabelSelector(match_labels={"app": "gvisor-chatgpt-app"}),
                    )
                ],
                ports=[client.V1NetworkPolicyPort(port=8000, protocol="TCP")],
            ),
            client.V1NetworkPolicyEgressRule(
                to=[
                    client.V1NetworkPolicyPeer(
                        namespace_selector=client.V1LabelSelector(
                            match_labels={"kubernetes.io/metadata.name": "default"}
                        ),
                        pod_selector=client.V1LabelSelector(match_labels={"app": "gvisor-egress-proxy"}),
                    )
                ],
                ports=[client.V1NetworkPolicyPort(port=3128, protocol="TCP")],
            ),
        ]
        if database_enabled():
            if not database_gateway_enabled():
                raise RuntimeError("secure database gateway must be enabled before tenant databases")
            gateway_namespace = os.getenv("GVISOR_APP_DATABASE_GATEWAY_NAMESPACE", "gvisor-database-gateway")
            egress_rules.append(
                client.V1NetworkPolicyEgressRule(
                    to=[
                        client.V1NetworkPolicyPeer(
                            namespace_selector=client.V1LabelSelector(
                                match_labels={"kubernetes.io/metadata.name": gateway_namespace}
                            ),
                            pod_selector=client.V1LabelSelector(
                                match_labels={
                                    "sandbox.gvisor.dev/database-gateway": "true",
                                    "sandbox.gvisor.dev/gateway-scope": "shared",
                                }
                            ),
                        ),
                        # Kept only for an interruption-free migration from
                        # tenant-pinned gateways. The migration command removes
                        # this peer after no old standalone sandbox remains.
                        client.V1NetworkPolicyPeer(
                            namespace_selector=client.V1LabelSelector(
                                match_labels={"kubernetes.io/metadata.name": gateway_namespace}
                            ),
                            pod_selector=client.V1LabelSelector(
                                match_labels={
                                    "sandbox.gvisor.dev/database-gateway": "true",
                                    "gvisor-sandbox/tenant": record["tenant_id"],
                                }
                            ),
                        ),
                    ],
                    ports=[client.V1NetworkPolicyPort(port=5432, protocol="TCP")],
                )
            )
        policy = client.V1NetworkPolicy(
            metadata=client.V1ObjectMeta(name="tenant-default-isolation", namespace=namespace),
            spec=client.V1NetworkPolicySpec(
                pod_selector=client.V1LabelSelector(match_labels={"sandbox.platform/managed": "true"}),
                policy_types=["Ingress", "Egress"],
                ingress=[],
                egress=egress_rules,
            ),
        )
        _api_reconcile(
            lambda: networking.create_namespaced_network_policy(namespace, policy),
            lambda: networking.patch_namespaced_network_policy("tenant-default-isolation", namespace, policy),
        )

    if os.getenv("GVISOR_APP_CHECKPOINT_RESTORE", "false").lower() == "true":
        helper_path = Path(os.getenv("GVISOR_APP_CUDA_CHECKPOINT_PATH", "/usr/local/bin/cuda-checkpoint"))
        helper = helper_path.read_bytes()
        actual_digest = hashlib.sha256(helper).hexdigest()
        expected_digest = os.getenv("GVISOR_APP_CUDA_CHECKPOINT_SHA256", CUDA_CHECKPOINT_SHA256)
        if actual_digest != expected_digest:
            raise RuntimeError(f"cuda-checkpoint digest mismatch: expected {expected_digest}, got {actual_digest}")
        config_map_name = os.getenv("GVISOR_APP_CUDA_CHECKPOINT_CONFIG_MAP", CUDA_CHECKPOINT_CONFIG_MAP)
        config_map = client.V1ConfigMap(
            metadata=client.V1ObjectMeta(
                name=config_map_name,
                namespace=namespace,
                labels={"app.kubernetes.io/managed-by": "gvisor-chatgpt-app"},
            ),
            binary_data={"cuda-checkpoint": base64.b64encode(helper).decode("ascii")},
            immutable=True,
        )
        try:
            core.create_namespaced_config_map(namespace, config_map)
        except Exception as exc:
            if getattr(exc, "status", None) != 409:
                raise
            existing = core.read_namespaced_config_map(config_map_name, namespace)
            if (existing.binary_data or {}).get("cuda-checkpoint") != config_map.binary_data["cuda-checkpoint"]:
                raise RuntimeError(f"immutable CUDA checkpoint ConfigMap {config_map_name} has wrong content") from exc

    if provision_default_storage:
        _ensure_user_storage(
            "default",
            default_size_gib or int(os.getenv("GVISOR_APP_DEFAULT_EBS_GIB", "8")),
            provision_tenant=False,
        )
    database = _ensure_tenant_database(record)
    if database is not None:
        access = reconcile_database_gateway(
            core,
            apps,
            networking,
            policy_api,
            namespace,
            database,
        )
        record = {
            **record,
            "database_status": "active",
            "database_name": database.database_name,
            "database_secret_arn": database.secret_arn,
        }
        platform = _platform()
        deployments = apps.list_namespaced_deployment(
            namespace,
            label_selector=(f"sandbox.platform/managed=true,gvisor-sandbox/owner={record['tenant_id']}"),
        )
        for deployment in deployments.items:
            platform.configure_database_proxy(
                deployment.metadata.name,
                access.proxy(),
                access.environment(),
            )
        legacy_secret = os.getenv("GVISOR_APP_DATABASE_K8S_SECRET", "tenant-postgres")
        try:
            core.delete_namespaced_secret(legacy_secret, namespace)
        except Exception as exc:
            if getattr(exc, "status", None) != 404:
                raise
    return _mark_tenant_resources_current(record)


def _storage_alias(storage: str) -> str:
    return _safe_alias(storage)


def _storage_pvc_name(storage: str) -> str:
    return f"storage-{_storage_alias(storage)}"


def _user_storage_claims(storage: str) -> list[Any]:
    platform = _platform()
    alias = _storage_alias(storage)
    return list(
        platform._core_api()
        .list_namespaced_persistent_volume_claim(
            platform.namespace,
            label_selector=(
                f"gvisor-sandbox/owner={_tenant_id()},gvisor-sandbox/storage={alias},gvisor-sandbox/kind=user-storage"
            ),
        )
        .items
    )


def _storage_claim_is_terminating(claim: Any) -> bool:
    return getattr(claim.metadata, "deletion_timestamp", None) is not None


def _find_user_storage_claim(storage: str) -> Any | None:
    """Resolve a usable PVC, excluding claims Kubernetes is already deleting."""

    alias = _storage_alias(storage)
    claims = [claim for claim in _user_storage_claims(alias) if not _storage_claim_is_terminating(claim)]
    migrated = [claim for claim in claims if (claim.metadata.labels or {}).get("sandbox.gvisor.dev/migrated") == "true"]
    if len(migrated) > 1:
        raise RuntimeError(f"storage {alias!r} has multiple migrated PVCs")
    if migrated:
        return migrated[0]
    expected = _storage_pvc_name(alias)
    exact = [claim for claim in claims if claim.metadata.name == expected]
    if exact:
        return exact[0]
    if len(claims) > 1:
        raise RuntimeError(f"storage {alias!r} has multiple PVCs")
    return claims[0] if claims else None


def _wait_for_user_storage_slot(storage: str, deadline: float) -> Any | None:
    """Wait until storage is usable or all of its terminating claims are gone."""

    alias = _storage_alias(storage)
    while True:
        existing = _find_user_storage_claim(alias)
        if existing is not None:
            return existing
        terminating = [claim for claim in _user_storage_claims(alias) if _storage_claim_is_terminating(claim)]
        if not terminating:
            return None
        if time.monotonic() >= deadline:
            names = ", ".join(sorted(claim.metadata.name for claim in terminating))
            raise RuntimeError(f"storage {alias!r} is still being deleted ({names}); retry sandbox creation shortly")
        time.sleep(0.25)


def _ensure_user_storage(storage: str, size_gib: int, *, provision_tenant: bool = True) -> EBSBlockStorage:
    from kubernetes import client

    if provision_tenant:
        _ensure_tenant_resources()
    if not 1 <= size_gib <= int(os.getenv("GVISOR_APP_MAX_EBS_GIB", "50")):
        raise ValueError("size_gib is outside the configured per-volume limit")
    platform = _platform()
    alias = _storage_alias(storage)
    timeout_seconds = max(0.0, float(os.getenv("GVISOR_APP_STORAGE_RECONCILE_TIMEOUT_SECONDS", "20")))
    deadline = time.monotonic() + timeout_seconds
    existing = _wait_for_user_storage_slot(alias, deadline)
    pvc_name = existing.metadata.name if existing is not None else _storage_pvc_name(storage)
    claim = client.V1PersistentVolumeClaim(
        metadata=client.V1ObjectMeta(
            name=pvc_name,
            namespace=platform.namespace,
            labels={
                "gvisor-sandbox/owner": _tenant_id(),
                "gvisor-sandbox/storage": alias,
                "gvisor-sandbox/kind": "user-storage",
            },
        ),
        spec=client.V1PersistentVolumeClaimSpec(
            access_modes=["ReadWriteOncePod"],
            storage_class_name=os.getenv("GVISOR_APP_STORAGE_CLASS", "gvisor-gp3-encrypted"),
            resources=client.V1VolumeResourceRequirements(requests={"storage": f"{size_gib}Gi"}),
        ),
    )
    if existing is None:
        while existing is None:
            _api_create(
                platform._core_api().create_namespaced_persistent_volume_claim,
                platform.namespace,
                claim,
            )
            try:
                candidate = platform._core_api().read_namespaced_persistent_volume_claim(pvc_name, platform.namespace)
            except Exception as exc:
                if getattr(exc, "status", None) != 404:
                    raise
                candidate = None
            if candidate is not None and not _storage_claim_is_terminating(candidate):
                labels = candidate.metadata.labels or {}
                if (
                    labels.get("gvisor-sandbox/owner") != _tenant_id()
                    or labels.get("gvisor-sandbox/storage") != alias
                    or labels.get("gvisor-sandbox/kind") != "user-storage"
                ):
                    raise RuntimeError(f"PVC {pvc_name!r} exists but is not authenticated tenant storage {alias!r}")
                existing = candidate
                break
            existing = _wait_for_user_storage_slot(alias, deadline)
    requested = str(existing.spec.resources.requests["storage"])
    existing_size = int(requested.removesuffix("Gi"))
    return EBSBlockStorage(
        size_gib=existing_size,
        storage_class_name=existing.spec.storage_class_name,
        pvc_name=pvc_name,
        access_mode="ReadWriteOncePod",
    )


def _existing_user_storage(storage: str) -> EBSBlockStorage:
    pvc = _find_user_storage_claim(storage)
    if pvc is None:
        terminating = [claim for claim in _user_storage_claims(storage) if _storage_claim_is_terminating(claim)]
        if terminating:
            raise RuntimeError(f"storage {_storage_alias(storage)!r} is being deleted; retry after deletion completes")
        raise KeyError(f"storage {_storage_alias(storage)!r} does not exist")
    requested = str(pvc.spec.resources.requests["storage"])
    return EBSBlockStorage(
        size_gib=int(requested.removesuffix("Gi")),
        storage_class_name=pvc.spec.storage_class_name,
        pvc_name=pvc.metadata.name,
        access_mode="ReadWriteOncePod",
    )


def _assert_storage_available(storage: EBSBlockStorage, *, exclude: str | None = None) -> None:
    consumers = _platform().storage_consumers(storage.pvc_name or "", exclude=exclude)
    if consumers:
        raise RuntimeError(
        "persistent storage is already attached to an active sandbox; stop it first: " + ", ".join(consumers)
        )


_STAGE_MESSAGES = {
    "queued": "The sandbox is queued to start.",
    "waiting_for_capacity": "Waiting for compute capacity; a new machine may be starting.",
    "starting_environment": "Capacity is assigned; the environment image is loading.",
    "starting": "The environment is starting.",
    "migrating": (
        "The sandbox is being saved and moved to new capacity, with its running processes preserved. "
        "This happens automatically; do not start or restart it."
    ),
    "ready": "The sandbox is ready.",
    "stopped": "The sandbox is stopped.",
    "error": (
        "The sandbox failed to start. A custom image must be a linux/amd64 container image that "
        "includes /bin/sh; distroless and scratch images cannot run as a sandbox."
    ),
}
_KEEP_WAITING = (
    "The sandbox is still starting, which is normal. Call wait_for_sandbox with this sandbox again; it returns "
    "ready=true as soon as the sandbox can run commands, and the user's original request can continue then."
)


def _ready_wait_seconds() -> float:
    """Longest a single tool call blocks on startup; must stay under client timeouts."""

    return min(55.0, max(0.0, float(os.getenv("GVISOR_APP_READY_WAIT_SECONDS", "40"))))


def _expected_ready_seconds(status: Any, *, migrating: bool = False) -> int:
    gpu = getattr(status, "gpu", None) is not None
    persistent = getattr(status, "workspace_type", None) == "ebs"
    if migrating:
        return 900 if gpu else 240
    if gpu:
        return 600 if persistent else 180
    return 90 if persistent else 30


def _report_tool_progress(progress: float, total: float | None, message: str) -> None:
    """Best-effort MCP progress notification from a worker thread.

    Sent only when the client asked for progress (a progressToken); clients that
    support it can show it and keep a long call alive. Never fails the tool.
    """

    loop = _TOOL_EVENT_LOOP.get()
    if loop is None:
        return
    try:
        from mcp.server.lowlevel.server import request_ctx

        context = request_ctx.get()
    except LookupError:
        return
    token = context.meta.progressToken if context.meta else None
    if token is None:
        return
    try:
        asyncio.run_coroutine_threadsafe(
            context.session.send_progress_notification(
                progress_token=token,
                progress=progress,
                total=total,
                message=message,
                related_request_id=context.request_id,
            ),
            loop,
        ).result(timeout=2)
    except Exception:
        LOGGER.debug("could not send tool progress", exc_info=True)


def _startup_stage(platform: Any, internal_name: str) -> tuple[str, int | None]:
    """Best-effort startup stage; describing progress must never fail a tool."""

    try:
        stage, age = platform.startup_progress(internal_name)
    except Exception:
        LOGGER.debug("could not read sandbox startup stage", exc_info=True)
        return "starting", None
    if stage not in _STAGE_MESSAGES:
        return "starting", None
    return stage, age if isinstance(age, int) else None


def _await_sandbox_ready(
    platform: Any,
    internal_name: str,
    alias: str,
    *,
    wait_seconds: float | None = None,
    read_status: Callable[[], Any] | None = None,
    first_status: Any = None,
) -> dict[str, Any]:
    """Wait a bounded time for readiness and tell the model exactly what to do next.

    Every call stays short enough for chat clients' tool timeouts. A sandbox that
    is still starting returns a stage and an explicit next_action instead of a
    bare Pending, which models otherwise treat as the end of the task.
    """

    started = time.monotonic()
    deadline = started + (_ready_wait_seconds() if wait_seconds is None else wait_seconds)
    while True:
        if first_status is not None:
            status, first_status = first_status, None
        else:
            status = read_status() if read_status is not None else platform.status(internal_name)
        stage, age = ("ready", None) if status.ready else _startup_stage(platform, internal_name)
        if status.stopped and stage not in {"stopped", "migrating"}:
            stage = "stopped"
        if stage in {"ready", "stopped", "error"} or time.monotonic() >= deadline:
            break
        expected = _expected_ready_seconds(status, migrating=stage == "migrating")
        _report_tool_progress(float(age or 0), float(max(expected, age or 0)), _STAGE_MESSAGES[stage])
        time.sleep(1)
    payload = _status_payload(status, alias)
    payload["stage"] = stage
    payload["stage_message"] = _STAGE_MESSAGES[stage]
    if stage == "ready":
        payload["next_action"] = "Ready. Continue the user's request with run_python or run_command."
    elif stage == "stopped":
        payload["next_action"] = "The sandbox is stopped. Call start_sandbox if the user wants to use it."
    elif stage == "error":
        payload["next_action"] = (
            "Startup failed. Tell the user, then delete_sandbox and create it again if they want to retry."
        )
    else:
        payload["starting_for_seconds"] = age
        payload["expected_ready_seconds"] = _expected_ready_seconds(status, migrating=stage == "migrating")
        payload["next_action"] = _KEEP_WAITING
    return payload


def _await_handle_ready(handle: Any, alias: str) -> dict[str, Any]:
    return _await_sandbox_ready(handle.platform, handle.name, alias, read_status=handle.status)


def _starting_command_payload(readiness: dict[str, Any], tool: str) -> dict[str, Any]:
    """The run tools' answer while a sandbox is still starting: nothing was run."""

    return {
        "status": "starting",
        "ready": False,
        "stage": readiness.get("stage"),
        "stage_message": readiness.get("stage_message"),
        "expected_ready_seconds": readiness.get("expected_ready_seconds"),
        "output": "",
        "truncated": False,
        "next_action": (
            f"Nothing was run yet because the sandbox is still starting. Call {tool} again with the same "
            "arguments now (or wait_for_sandbox first); do not end your turn."
            if readiness.get("stage") not in {"stopped", "error"}
            else readiness.get("next_action")
        ),
    }


def _status_payload(status: Any, alias: str) -> dict[str, Any]:
    # Build the public contract from an allowlist. SandboxStatus also contains
    # trusted placement fields (namespace, node, runtime class, and private
    # image URI) which must never cross the tenant-facing API boundary.
    raw_gpu = asdict(status.gpu) if status.gpu is not None else None
    data: dict[str, Any] = {
        "sandbox": alias,
        "phase": status.phase,
        "ready": status.ready,
        "stopped": status.stopped,
        "security_profile": getattr(status.security_profile, "value", str(status.security_profile)),
    }
    if status.workspace_type is not None:
        data["storage"] = {
            "type": "persistent" if status.workspace_type == "ebs" else "disposable",
            "size_gib": status.workspace_size_gib,
        }
    if raw_gpu:
        profile = GPU_PROFILES.get(raw_gpu["type"])
        data["gpu"] = (
            {**profile.public(), "count": raw_gpu["count"]}
            if profile
            else {"type": raw_gpu["type"], "count": raw_gpu["count"]}
        )
    return data


def _existing_sandbox_payload(alias: str) -> dict[str, Any] | None:
    """Make create retries idempotent across tenant and neutral namespaces."""

    try:
        platform = _sandbox_platform(alias)
    except Exception as exc:
        if getattr(exc, "status", None) == 404:
            return None
        raise
    status = platform.status(_sandbox_name(alias))
    if not isinstance(getattr(status, "phase", None), str):
        return None
    payload = _status_payload(status, alias)
    payload["already_exists"] = True
    return payload


def _terminal_payload(status: Any, output: str | None = None) -> dict[str, Any]:
    data = asdict(status)
    if output is not None:
        data["output"] = output[:MAX_OUTPUT_CHARS]
        data["truncated"] = len(output) > MAX_OUTPUT_CHARS
    return data


def _prepare_codex(handle: Any) -> str:
    script = (
        "umask 077; mkdir -p /workspace/.codex; chmod 700 /workspace/.codex; "
        "touch /workspace/.codex/config.toml; chmod 600 /workspace/.codex/config.toml; "
        "grep -q '^cli_auth_credentials_store[[:space:]]*=' /workspace/.codex/config.toml || "
        "printf '\\ncli_auth_credentials_store = \"file\"\\n' >> /workspace/.codex/config.toml"
    )
    prepared = handle.run(["sh", "-c", script], timeout_seconds=30)
    if not prepared.ok:
        raise RuntimeError(prepared.output)
    version = handle.run(["codex", "--version"], timeout_seconds=30)
    if not version.ok:
        raise RuntimeError("Codex is not installed in this sandbox; create a codex sandbox first")
    return version.output.strip()


def _auth() -> tuple[TokenVerifier, AuthSettings]:
    resource = os.environ["GVISOR_APP_RESOURCE_URL"].rstrip("/")
    issuer = os.getenv("GVISOR_APP_OAUTH_ISSUER")
    metadata_issuer = os.getenv("GVISOR_APP_OAUTH_METADATA_ISSUER", "").rstrip("/")
    audience = os.getenv("GVISOR_APP_OAUTH_AUDIENCE", resource)
    dev_token = os.getenv("GVISOR_APP_DEV_TOKEN")
    if issuer:
        verifier: TokenVerifier = JwtTokenVerifier(issuer, audience, os.getenv("GVISOR_APP_JWKS_URL"))
        issuer_url = metadata_issuer or issuer
    elif dev_token:
        verifier = DevelopmentTokenVerifier(dev_token)
        issuer_url = metadata_issuer or resource
    else:
        raise RuntimeError("Set GVISOR_APP_OAUTH_ISSUER or GVISOR_APP_DEV_TOKEN")
    settings = AuthSettings(
        issuer_url=TypeAdapter(AnyHttpUrl).validate_python(issuer_url),
        resource_server_url=TypeAdapter(AnyHttpUrl).validate_python(resource),
        required_scopes=["openid", "email", _read_scope(), _write_scope()],
    )
    return verifier, settings


def create_app() -> FastMCP:
    verifier, auth = _auth()
    if os.getenv("GVISOR_APP_OAUTH_METADATA_ISSUER"):
        # Fail closed at startup rather than advertise an OpenID issuer whose
        # JWKS or ID-token signing path is unavailable.
        _oidc_signer()
    read_auth = {"securitySchemes": [{"type": "oauth2", "scopes": [_read_scope()]}]}
    write_auth = {"securitySchemes": [{"type": "oauth2", "scopes": [_read_scope(), _write_scope()]}]}
    app = FastMCP(
        "ATL Sandbox",
        instructions=(
            "ATL Sandbox runs code and keeps files in isolated cloud sandboxes that belong to the signed-in "
            "user. Create and start tools wait briefly and usually return a ready sandbox. When ready is false "
            "the sandbox is still starting, which is normal and can take up to 10 minutes for a GPU; "
            "wait_for_sandbox reports progress and returns ready=true once the sandbox can run commands, and "
            "each result's next_action describes the next step. "
            "Automation tools handle cron schedules and desired-state control. "
            "download_workspace_artifact returns a generated file from a relative or absolute /workspace path. "
            "Sandboxes and files are not meant for API keys or other credentials. "
            "Persistent storage is deleted only through delete_persistent_storage with an exact confirmation."
        ),
        token_verifier=verifier,
        auth=auth,
        host=os.getenv("GVISOR_APP_HOST", "0.0.0.0"),
        port=int(os.getenv("GVISOR_APP_PORT", "8000")),
        stateless_http=True,
        json_response=True,
    )

    def storage_error(message: str, status_code: int) -> JSONResponse:
        return JSONResponse({"error": message}, status_code=status_code)

    def policy_response(title: str, content: str) -> Response:
        support = os.getenv("GVISOR_APP_SUPPORT_EMAIL", "support@vizpageai.com")
        page = _document_html(title.removeprefix("ATL Sandbox ").strip() or title, "October 5, 2026", content, support)
        return Response(
            page,
            media_type="text/html",
            headers={**_dashboard_headers(html_response=True), "Cache-Control": "public, max-age=3600"},
        )

    def dashboard_sandboxes() -> list[dict[str, Any]]:
        prefix = f"cgpt-{_tenant_id()}-"
        sandboxes: list[dict[str, Any]] = []
        platforms = [_platform()]
        if _neutral_pool_enabled():
            platforms.append(_neutral_platform())
        seen: set[str] = set()
        for platform in platforms:
            try:
                statuses = platform.list()
            except Exception as exc:
                if getattr(exc, "status", None) == 404:
                    continue
                raise
            for status in statuses:
                if status.name.startswith(prefix) and status.name not in seen:
                    sandboxes.append(_status_payload(status, status.name.removeprefix(prefix)))
                    seen.add(status.name)
        return sandboxes

    def dashboard_ebs_storage() -> list[dict[str, Any]]:
        platform = _platform()
        sandbox_prefix = f"cgpt-{_tenant_id()}-"
        try:
            claims = platform._core_api().list_namespaced_persistent_volume_claim(
                platform.namespace,
                label_selector=f"gvisor-sandbox/owner={_tenant_id()},gvisor-sandbox/kind=user-storage",
            )
        except Exception as exc:
            if getattr(exc, "status", None) == 404:
                return []
            raise
        items = []
        for claim in claims.items:
            consumers = platform.storage_consumers(claim.metadata.name)
            items.append(
                {
                    "storage": (claim.metadata.labels or {}).get("gvisor-sandbox/storage"),
                    "size": str(claim.spec.resources.requests["storage"]),
                    "phase": claim.status.phase,
                    "active_sandboxes": [
                        name.removeprefix(sandbox_prefix) for name in consumers if name.startswith(sandbox_prefix)
                    ],
                }
            )
        return items

    def dashboard_s3_objects(prefix: str) -> dict[str, Any]:
        clean = _artifact_prefix(prefix)
        base = _user_s3_prefix()
        response = _s3_client().list_objects_v2(
            Bucket=os.environ["GVISOR_APP_S3_BUCKET"], Prefix=f"{base}/{clean}", MaxKeys=100
        )
        return {
            "objects": [
                {
                    "path": item["Key"].removeprefix(f"{base}/"),
                    "bytes": item["Size"],
                    "modified": item["LastModified"].isoformat(),
                }
                for item in response.get("Contents", [])
                if item["Key"] != f"{base}/"
            ],
            "truncated": bool(response.get("IsTruncated", False)),
        }

    def dashboard_s3_text(path: str) -> dict[str, Any]:
        relative = _artifact_prefix(path)
        if not relative:
            raise ValueError("path must name an object")
        response = _s3_client().get_object(
            Bucket=os.environ["GVISOR_APP_S3_BUCKET"], Key=f"{_user_s3_prefix()}/{relative}"
        )
        content = response["Body"].read(MAX_TEXT_BYTES + 1)
        if len(content) > MAX_TEXT_BYTES:
            raise ValueError("object exceeds 1 MB text-read limit")
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("object is not UTF-8 text and cannot be previewed") from exc
        return {"path": relative, "content": text, "bytes": len(content)}

    def dashboard_workspace_text(sandbox: str, path: str) -> dict[str, Any]:
        alias = _assert_owned_sandbox(sandbox)
        remote_path = _workspace_path(path)
        content = _sandbox_platform(alias).sandbox(_sandbox_name(alias)).get_text(remote_path)
        if len(content.encode()) > MAX_TEXT_BYTES:
            raise ValueError("file exceeds 1 MB text-read limit")
        return {"sandbox": alias, "path": remote_path, "content": content}

    def create_credit_session(amount_usd: object) -> dict[str, Any]:
        amount_cents = credit_cents(amount_usd)
        record = _tenant_record()
        customer = _stripe_customer(record)
        stripe = stripe_client_module()
        metadata = {
            "service": "sandbox",
            "kind": "compute_credit",
            "identity_hash": record["identity_hash"],
            "credit_cents": str(amount_cents),
        }
        session = stripe.checkout.Session.create(
            mode="payment",
            customer=customer,
            client_reference_id=record["identity_hash"],
            line_items=[credit_line_item(amount_cents)],
            metadata=metadata,
            payment_intent_data={"metadata": metadata},
            success_url=os.environ["GVISOR_APP_BILLING_SUCCESS_URL"],
            cancel_url=os.environ["GVISOR_APP_BILLING_CANCEL_URL"],
            idempotency_key=(
                f"sandbox-credit-checkout-{record['identity_hash']}-{amount_cents}c-{int(time.time()) // 300}"
            ),
        )
        return {
            "credit_usd": amount_cents / 100,
            "checkout_url": str(session["url"]),
            "expires_at": session.get("expires_at"),
            "credit_added_only_after_signed_webhook": True,
        }

    def create_subscription_session(
        selected_name: str, promotion_code: str = "", interval: str = "month"
    ) -> dict[str, Any]:
        record = _tenant_record()
        selected = billing_plan(selected_name)
        cadence = billing_interval(interval)
        if selected.name == "free":
            raise ValueError("free does not use Stripe Checkout")
        if record.get("stripe_subscription_id") and record.get("billing_subscription_status") in {
            "active",
            "trialing",
            "past_due",
        }:
            raise PermissionError("an existing subscription must be changed in the billing portal")
        customer = _stripe_customer(record)
        normalized_code = promotion_code.strip().upper()
        # At most one discount per checkout, always chosen by this server.
        # Customers cannot type codes into Stripe Checkout, so a code from
        # another product on the same Stripe account can never be applied,
        # and the launch offer cannot be combined with a promotion code.
        checkout_discount: dict[str, Any] = {}
        offer_key = "standard"
        if normalized_code:
            configured_code = os.environ.get("GVISOR_APP_STRIPE_ADVANCED_PROMOTION_CODE", "").strip().upper()
            configured_id = os.environ.get("GVISOR_APP_STRIPE_ADVANCED_PROMOTION_CODE_ID", "").strip()
            if (
                selected.name != "advanced"
                or cadence != "month"
                or not configured_code
                or not secrets.compare_digest(normalized_code, configured_code)
                or not configured_id.startswith("promo_")
            ):
                raise ValueError("promotion code is not valid for this plan")
            checkout_discount = {"discounts": [{"promotion_code": configured_id}]}
            offer_key = hashlib.sha256(normalized_code.encode()).hexdigest()[:12]
        elif not record.get("stripe_subscription_id"):
            # The launch offer is for a customer's first ATL subscription only.
            coupon = launch_offer_coupon(cadence)
            if coupon:
                checkout_discount = {"discounts": [{"coupon": coupon}]}
                offer_key = "launch"
        price_id = subscription_price_id(selected.name, cadence)
        session = stripe_client_module().checkout.Session.create(
            mode="subscription",
            customer=customer,
            client_reference_id=record["identity_hash"],
            line_items=[{"price": price_id, "quantity": 1}],
            metadata={
                "service": "sandbox",
                "kind": "subscription",
                "identity_hash": record["identity_hash"],
                "plan": selected.name,
                "billing_interval": cadence,
                "offer": offer_key if offer_key == "launch" else "",
            },
            subscription_data={
                "metadata": {
                    "service": "sandbox",
                    "identity_hash": record["identity_hash"],
                    "plan": selected.name,
                    "billing_interval": cadence,
                }
            },
            success_url=os.environ["GVISOR_APP_BILLING_SUCCESS_URL"],
            cancel_url=os.environ["GVISOR_APP_BILLING_CANCEL_URL"],
            **checkout_discount,
            idempotency_key=(
                f"sandbox-subscription-checkout-{record['identity_hash']}-{selected.name}-{cadence}-"
                f"{offer_key}-{datetime.now(timezone.utc).strftime('%Y%m%d')}"
            ),
        )
        return {
            "plan": selected.name,
            "billing_interval": cadence,
            "launch_offer_applied": offer_key == "launch",
            "checkout_url": str(session["url"]),
            "expires_at": session.get("expires_at"),
            "fulfilled_only_after_signed_webhook": True,
        }

    def create_portal_session() -> dict[str, Any]:
        record = _tenant_record()
        customer = record.get("stripe_customer_id")
        if not customer:
            raise PermissionError("choose a paid plan before opening subscription management")
        session = stripe_client_module().billing_portal.Session.create(
            customer=customer,
            configuration=os.environ["GVISOR_APP_STRIPE_PORTAL_CONFIGURATION_ID"],
            return_url=os.environ["GVISOR_APP_BILLING_PORTAL_RETURN_URL"],
        )
        return {"portal_url": str(session["url"])}

    def dashboard_write_is_same_origin(request: Request) -> bool:
        configured = urllib.parse.urlsplit(os.environ["GVISOR_APP_RESOURCE_URL"])
        expected = f"{configured.scheme}://{configured.netloc}"
        origin = request.headers.get("origin", "").rstrip("/")
        content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        return origin == expected and content_type == "application/json"

    async def dashboard_access(request: Request) -> AccessToken | None:
        session = _dashboard_open(request.cookies.get(_DASHBOARD_SESSION_COOKIE))
        if session is None or not isinstance(session.get("access_token"), str):
            return None
        access = await verifier.verify_token(session["access_token"])
        if access is None or _read_scope() not in access.scopes:
            return None
        return access

    async def dashboard_call(request: Request, function: Callable[[], dict[str, Any]]) -> JSONResponse:
        access = await dashboard_access(request)
        if access is None:
            return JSONResponse({"error": "authentication required"}, status_code=401, headers=_dashboard_headers())
        context = auth_context_var.set(AuthenticatedUser(access))
        try:
            return JSONResponse(await asyncio.to_thread(function), headers=_dashboard_headers())
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403, headers=_dashboard_headers())
        except (KeyError, FileNotFoundError):
            return JSONResponse(
                {"error": "the requested item was not found"}, status_code=404, headers=_dashboard_headers()
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400, headers=_dashboard_headers())
        except Exception:
            LOGGER.exception("Dashboard read operation failed")
            return JSONResponse(
                {"error": "the dashboard request failed"}, status_code=500, headers=_dashboard_headers()
            )
        finally:
            auth_context_var.reset(context)

    @app.custom_route("/", methods=["GET"], name="product-home", include_in_schema=False)
    async def product_home(_: Request) -> Response:
        return Response(_landing_html(), media_type="text/html", headers=_dashboard_headers(html_response=True))

    @app.custom_route("/assets/dashboard.css", methods=["GET"], name="dashboard-css", include_in_schema=False)
    async def dashboard_css(_: Request) -> Response:
        return Response(
            _dashboard_asset("dashboard.css"),
            media_type="text/css",
            headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"},
        )

    @app.custom_route("/assets/dashboard.js", methods=["GET"], name="dashboard-js", include_in_schema=False)
    async def dashboard_js(_: Request) -> Response:
        return Response(
            _dashboard_asset("dashboard.js"),
            media_type="application/javascript",
            headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"},
        )

    @app.custom_route("/assets/site.js", methods=["GET"], name="site-js", include_in_schema=False)
    async def site_js(_: Request) -> Response:
        return Response(
            _dashboard_asset("site.js"),
            media_type="application/javascript",
            headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"},
        )

    @app.custom_route("/assets/field.js", methods=["GET"], name="field-js", include_in_schema=False)
    async def field_js(_: Request) -> Response:
        return Response(
            _dashboard_asset("field.js"),
            media_type="application/javascript",
            headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"},
        )

    @app.custom_route("/assets/fonts/{name}", methods=["GET"], name="site-font", include_in_schema=False)
    async def site_font(request: Request) -> Response:
        name = request.path_params["name"]
        if name not in _FONT_ASSETS:
            return Response("Not found", status_code=404, media_type="text/plain")
        return Response(
            _dashboard_asset(f"fonts/{name}"),
            media_type="font/woff2",
            headers={"Cache-Control": "public, max-age=31536000, immutable", "X-Content-Type-Options": "nosniff"},
        )

    @app.custom_route("/assets/photos/{name}", methods=["GET"], name="site-photo", include_in_schema=False)
    async def site_photo(request: Request) -> Response:
        name = request.path_params["name"]
        if name not in _PHOTO_ASSETS:
            return Response("Not found", status_code=404, media_type="text/plain")
        return Response(
            _dashboard_asset(f"photos/{name}"),
            media_type="image/webp",
            headers={"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"},
        )

    @app.custom_route("/assets/atl-sandbox-logo.svg", methods=["GET"], name="atl-logo", include_in_schema=False)
    async def atl_logo(_: Request) -> Response:
        return Response(
            _dashboard_asset("atl-sandbox-logo.svg"),
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"},
        )

    @app.custom_route(
        "/.well-known/openid-configuration",
        methods=["GET"],
        name="openid-configuration",
        include_in_schema=False,
    )
    @app.custom_route(
        "/.well-known/oauth-authorization-server/",
        methods=["GET"],
        name="oauth-authorization-server-metadata-slash",
        include_in_schema=False,
    )
    @app.custom_route(
        "/.well-known/oauth-authorization-server",
        methods=["GET"],
        name="oauth-authorization-server-metadata",
        include_in_schema=False,
    )
    async def oauth_authorization_server_metadata(_: Request) -> Response:
        configured_issuer = os.getenv("GVISOR_APP_OAUTH_METADATA_ISSUER", "")
        token_issuer = os.getenv("GVISOR_APP_OAUTH_ISSUER", "").rstrip("/")
        if not configured_issuer or not token_issuer:
            return Response(status_code=404, headers={"Cache-Control": "no-store"})
        issuer = _oauth_metadata_issuer()
        return JSONResponse(
            {
                "issuer": issuer,
                "authorization_endpoint": f"{issuer}login",
                "token_endpoint": f"{issuer}oauth/token",
                "registration_endpoint": f"{issuer}oauth/register",
                "userinfo_endpoint": _cognito_url("oauth2/userInfo"),
                "revocation_endpoint": _cognito_url("oauth2/revoke"),
                "jwks_uri": f"{issuer}oauth/jwks.json",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "scopes_supported": ["openid", "email", "profile", _read_scope(), _write_scope()],
                "token_endpoint_auth_methods_supported": ["none"],
                # Retain the singular compatibility field while clients move to RFC 8414's plural field.
                "token_endpoint_auth_method": "none",
                "code_challenge_methods_supported": ["S256"],
                "id_token_signing_alg_values_supported": ["ES256"],
                "subject_types_supported": ["public"],
                "claims_supported": ["sub", "iss", "aud", "exp", "iat", "auth_time", "nonce", "email", "email_verified"],
            },
            headers={"Cache-Control": "public, max-age=300", "X-Content-Type-Options": "nosniff"},
        )

    @app.custom_route("/oauth/jwks.json", methods=["GET"], name="oauth-jwks", include_in_schema=False)
    async def oauth_jwks(_: Request) -> Response:
        try:
            _, _, public_jwk = _oidc_signer()
        except (KeyError, RuntimeError, ValueError):
            return Response(status_code=503, headers={"Cache-Control": "no-store"})
        return JSONResponse(
            {"keys": [public_jwk]},
            headers={"Cache-Control": "public, max-age=300", "X-Content-Type-Options": "nosniff"},
        )

    @app.custom_route("/oauth/register", methods=["POST"], name="oauth-register", include_in_schema=False)
    async def oauth_register(request: Request) -> Response:
        """RFC 7591 dynamic client registration for the existing public client.

        ChatGPT's plugin portal and Claude register themselves instead of taking
        a pre-configured client ID. Every registration receives the one public
        Cognito client: nothing is stored, no secret is issued, and the
        redirect allowlist that /login and /oauth/token enforce is checked here
        too, so registration grants no capability beyond the existing client.
        """

        headers = {"Cache-Control": "no-store", "Pragma": "no-cache", "X-Content-Type-Options": "nosniff"}

        metadata: Any = None

        def rejected(error: str, description: str) -> JSONResponse:
            # Registration metadata holds no secrets; log the fields that decide
            # acceptance so client incompatibilities can be diagnosed.
            summary = (
                {
                    key: metadata.get(key)
                    for key in ("redirect_uris", "token_endpoint_auth_method", "grant_types", "response_types", "scope")
                }
                if isinstance(metadata, dict)
                else None
            )
            LOGGER.warning("Rejected OAuth client registration (%s): %s", description, json.dumps(summary)[:2000])
            return JSONResponse({"error": error, "error_description": description}, status_code=400, headers=headers)

        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            return rejected("invalid_client_metadata", "registration requests must be application/json")
        body = await request.body()
        if len(body) > 16_384:
            return rejected("invalid_client_metadata", "registration request is too large")
        try:
            metadata = json.loads(body)
        except (UnicodeDecodeError, ValueError):
            return rejected("invalid_client_metadata", "registration request is not valid JSON")
        if not isinstance(metadata, dict):
            return rejected("invalid_client_metadata", "registration request must be a JSON object")
        redirect_uris = metadata.get("redirect_uris")
        if (
            not isinstance(redirect_uris, list)
            or not 1 <= len(redirect_uris) <= 10
            or not all(isinstance(uri, str) for uri in redirect_uris)
        ):
            return rejected("invalid_redirect_uri", "redirect_uris must list one to ten redirect URIs")
        if not all(_allowed_client_redirect(uri) for uri in redirect_uris):
            return rejected("invalid_redirect_uri", "a redirect URI is not allowed for this server")
        if metadata.get("token_endpoint_auth_method", "none") != "none":
            return rejected("invalid_client_metadata", "only public clients (token_endpoint_auth_method none) are supported")
        grant_types = metadata.get("grant_types", ["authorization_code"])
        if not isinstance(grant_types, list) or not set(grant_types) <= {"authorization_code", "refresh_token"}:
            return rejected("invalid_client_metadata", "only authorization_code and refresh_token grants are supported")
        response_types = metadata.get("response_types", ["code"])
        if not isinstance(response_types, list) or set(response_types) != {"code"}:
            return rejected("invalid_client_metadata", "only the code response type is supported")
        registration: dict[str, Any] = {
            "client_id": os.environ["GVISOR_APP_COGNITO_CLIENT_ID"],
            "client_id_issued_at": int(time.time()),
            "redirect_uris": redirect_uris,
            "token_endpoint_auth_method": "none",
            "grant_types": sorted(set(grant_types) | {"authorization_code"}),
            "response_types": ["code"],
        }
        client_name = metadata.get("client_name")
        if isinstance(client_name, str) and client_name.strip():
            registration["client_name"] = client_name.strip()[:200]
        scope = metadata.get("scope")
        if isinstance(scope, str):
            allowed_scopes = {"openid", "email", "profile", _read_scope(), _write_scope()}
            granted = [item for item in scope.split() if item in allowed_scopes]
            if granted:
                registration["scope"] = " ".join(granted)
        return JSONResponse(registration, status_code=201, headers=headers)

    @app.custom_route("/oauth/token", methods=["POST"], name="oauth-token", include_in_schema=False)
    async def oauth_token(request: Request) -> Response:
        headers = {"Cache-Control": "no-store", "Pragma": "no-cache", "X-Content-Type-Options": "nosniff"}
        if request.headers.get("authorization"):
            return JSONResponse({"error": "invalid_client"}, status_code=401, headers=headers)
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
            return JSONResponse({"error": "invalid_request"}, status_code=400, headers=headers)
        body = await request.body()
        if len(body) > 16_384:
            return JSONResponse({"error": "invalid_request"}, status_code=400, headers=headers)
        try:
            parsed = urllib.parse.parse_qs(body.decode("ascii"), keep_blank_values=True, strict_parsing=True)
        except (UnicodeDecodeError, ValueError):
            return JSONResponse({"error": "invalid_request"}, status_code=400, headers=headers)
        if any(len(values) != 1 for values in parsed.values()):
            return JSONResponse({"error": "invalid_request"}, status_code=400, headers=headers)
        values = {name: items[0] for name, items in parsed.items()}
        allowed_names = {
            "grant_type",
            "client_id",
            "redirect_uri",
            "code",
            "code_verifier",
            "refresh_token",
            "resource",
            "scope",
        }
        if not set(values).issubset(allowed_names):
            return JSONResponse({"error": "invalid_request"}, status_code=400, headers=headers)
        client_id = os.environ["GVISOR_APP_COGNITO_CLIENT_ID"]
        resource = os.environ["GVISOR_APP_RESOURCE_URL"].rstrip("/")
        if values.get("client_id") != client_id or values.get("resource") != resource:
            return JSONResponse({"error": "invalid_client"}, status_code=401, headers=headers)
        grant_type = values.get("grant_type")
        if grant_type == "authorization_code":
            verifier_value = values.get("code_verifier", "")
            if (
                not values.get("code")
                or not _allowed_client_redirect(values.get("redirect_uri", ""))
                or re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier_value) is None
            ):
                return JSONResponse({"error": "invalid_request"}, status_code=400, headers=headers)
        elif grant_type == "refresh_token":
            if not values.get("refresh_token"):
                return JSONResponse({"error": "invalid_request"}, status_code=400, headers=headers)
        else:
            return JSONResponse({"error": "unsupported_grant_type"}, status_code=400, headers=headers)
        if "scope" in values:
            requested_scopes = set(values["scope"].split())
            allowed_scopes = {"openid", "email", "profile", _read_scope(), _write_scope()}
            if not requested_scopes.issubset(allowed_scopes):
                return JSONResponse({"error": "invalid_scope"}, status_code=400, headers=headers)
        try:
            status, payload = await asyncio.to_thread(_exchange_chatgpt_code, values)
        except (RuntimeError, jwt.PyJWTError):
            LOGGER.exception("ATL OIDC token exchange failed")
            return JSONResponse({"error": "temporarily_unavailable"}, status_code=503, headers=headers)
        return JSONResponse(payload, status_code=status, headers=headers)

    @app.custom_route("/login", methods=["GET"], name="oauth-login", include_in_schema=False)
    async def oauth_login(request: Request) -> Response:
        params = request.query_params
        if not params:
            return RedirectResponse("/dashboard/login", status_code=303)
        client_id = os.environ["GVISOR_APP_COGNITO_CLIENT_ID"]
        resource = os.environ["GVISOR_APP_RESOURCE_URL"].rstrip("/")
        redirect_uri = params.get("redirect_uri", "")
        allowed_redirect = _allowed_client_redirect(redirect_uri)
        scope = params.get("scope", "")
        requested_scopes = set(scope.split())
        allowed_scopes = {"openid", "email", "profile", _read_scope(), _write_scope()}
        challenge = params.get("code_challenge", "")
        valid = (
            params.get("client_id") == client_id
            and params.get("response_type") == "code"
            and params.get("resource") == resource
            and params.get("code_challenge_method") == "S256"
            and re.fullmatch(r"[A-Za-z0-9_-]{43,128}", challenge) is not None
            and bool(params.get("state"))
            and len(params.get("state", "")) <= 2048
            and allowed_redirect
            and bool(requested_scopes.intersection({_read_scope(), _write_scope()}))
            and requested_scopes.issubset(allowed_scopes)
        )
        if not valid:
            return JSONResponse(
                {"error": "invalid_request", "error_description": "Invalid ATL OAuth authorization request"},
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )
        forwarded_names = (
            "client_id",
            "response_type",
            "redirect_uri",
            "scope",
            "resource",
            "state",
            "code_challenge",
            "code_challenge_method",
            "nonce",
            "prompt",
            "login_hint",
            "ui_locales",
        )
        forwarded = {name: params[name] for name in forwarded_names if name in params}
        return RedirectResponse(
            f"{_cognito_url('oauth2/authorize')}?{urllib.parse.urlencode(forwarded)}",
            status_code=302,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    @app.custom_route("/dashboard/login", methods=["GET"], name="dashboard-login", include_in_schema=False)
    async def dashboard_login(_: Request) -> Response:
        state = secrets.token_urlsafe(32)
        code_verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest()).decode().rstrip("=")
        query = urllib.parse.urlencode(
            {
                "client_id": os.environ["GVISOR_APP_COGNITO_CLIENT_ID"],
                "response_type": "code",
                "redirect_uri": os.environ["GVISOR_APP_DASHBOARD_CALLBACK_URL"],
                "scope": f"openid email profile {_read_scope()}",
                "resource": os.environ["GVISOR_APP_RESOURCE_URL"],
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        response = RedirectResponse(f"{_cognito_url('oauth2/authorize')}?{query}", status_code=302)
        response.set_cookie(
            _DASHBOARD_OAUTH_COOKIE,
            _dashboard_seal({"state": state, "code_verifier": code_verifier}),
            max_age=600,
            secure=True,
            httponly=True,
            samesite="lax",
            path="/dashboard/callback",
        )
        return response

    @app.custom_route("/dashboard/callback", methods=["GET"], name="dashboard-callback", include_in_schema=False)
    async def dashboard_callback(request: Request) -> Response:
        pending = _dashboard_open(request.cookies.get(_DASHBOARD_OAUTH_COOKIE), ttl=600)
        state = request.query_params.get("state")
        code = request.query_params.get("code")
        if (
            pending is None
            or not isinstance(state, str)
            or not secrets.compare_digest(str(pending.get("state", "")), state)
            or not isinstance(code, str)
        ):
            return Response("Invalid or expired sign-in response.", status_code=400, headers=_dashboard_headers())
        token_payload = await asyncio.to_thread(_exchange_dashboard_code, code, str(pending["code_verifier"]))
        access_token = str(token_payload["access_token"])
        access = await verifier.verify_token(access_token)
        if access is None or _read_scope() not in access.scopes:
            return Response("The sign-in token is not authorized for this dashboard.", status_code=403)
        max_age = min(3600, max(60, int(token_payload.get("expires_in", 3600))))
        destination = _after_login_destination(request.cookies.get(_DASHBOARD_AFTER_LOGIN_COOKIE))
        response = RedirectResponse(destination, status_code=303)
        response.delete_cookie(_DASHBOARD_OAUTH_COOKIE, path="/dashboard/callback")
        response.delete_cookie(_DASHBOARD_AFTER_LOGIN_COOKIE, path="/dashboard")
        response.set_cookie(
            _DASHBOARD_SESSION_COOKIE,
            _dashboard_seal({"access_token": access_token}),
            max_age=max_age,
            secure=True,
            httponly=True,
            samesite="lax",
            path="/dashboard",
        )
        return response

    @app.custom_route("/dashboard/logout", methods=["GET"], name="dashboard-logout", include_in_schema=False)
    async def dashboard_logout(_: Request) -> Response:
        logout_uri = os.getenv("GVISOR_APP_DASHBOARD_LOGOUT_URL", "https://atl.vizpageai.com/")
        query = urllib.parse.urlencode(
            {"client_id": os.environ["GVISOR_APP_COGNITO_CLIENT_ID"], "logout_uri": logout_uri}
        )
        response = RedirectResponse(f"{_cognito_url('logout')}?{query}", status_code=302)
        response.delete_cookie(_DASHBOARD_SESSION_COOKIE, path="/dashboard")
        return response

    @app.custom_route("/dashboard/subscribe", methods=["GET"], name="dashboard-subscribe", include_in_schema=False)
    async def dashboard_subscribe(request: Request) -> Response:
        """Go from a pricing card straight to Stripe Checkout, signing in first when needed."""
        selected = request.query_params.get("plan", "")
        cadence = request.query_params.get("interval", "month")
        if selected not in _SUBSCRIBE_PLANS or cadence not in _SUBSCRIBE_INTERVALS:
            return RedirectResponse("/#pricing", status_code=303)
        access = await dashboard_access(request)
        if access is None:
            response = RedirectResponse("/dashboard/login", status_code=303)
            response.set_cookie(
                _DASHBOARD_AFTER_LOGIN_COOKIE,
                f"subscribe:{selected}:{cadence}",
                max_age=900,
                secure=True,
                httponly=True,
                samesite="lax",
                path="/dashboard",
            )
            return response
        if not billing_enabled():
            return RedirectResponse("/dashboard#billing", status_code=303)
        context = auth_context_var.set(AuthenticatedUser(access))
        try:
            session = await asyncio.to_thread(create_subscription_session, selected, "", cadence)
        except PermissionError:
            # Already subscribed: plan changes happen in the billing portal.
            return RedirectResponse("/dashboard?notice=subscribed#billing", status_code=303)
        except ValueError:
            return RedirectResponse("/dashboard?notice=checkout#billing", status_code=303)
        finally:
            auth_context_var.reset(context)
        url = str(session.get("checkout_url", ""))
        if not url.startswith("https://checkout.stripe.com/"):
            LOGGER.error("Stripe returned an unexpected checkout URL")
            return RedirectResponse("/dashboard?notice=checkout#billing", status_code=303)
        return RedirectResponse(url, status_code=303)

    @app.custom_route("/dashboard/credits", methods=["GET"], name="dashboard-credits", include_in_schema=False)
    async def dashboard_credits(request: Request) -> Response:
        """Open the Add credits card, signing in first when needed."""
        if await dashboard_access(request) is not None:
            return RedirectResponse("/dashboard#credits", status_code=303)
        response = RedirectResponse("/dashboard/login", status_code=303)
        response.set_cookie(
            _DASHBOARD_AFTER_LOGIN_COOKIE,
            "credits",
            max_age=900,
            secure=True,
            httponly=True,
            samesite="lax",
            path="/dashboard",
        )
        return response

    @app.custom_route("/dashboard", methods=["GET"], name="dashboard", include_in_schema=False)
    async def dashboard(request: Request) -> Response:
        if await dashboard_access(request) is None:
            return RedirectResponse("/dashboard/login", status_code=303)
        return Response(_dashboard_html(), media_type="text/html", headers=_dashboard_headers(html_response=True))

    @app.custom_route("/dashboard/api/overview", methods=["GET"], name="dashboard-overview", include_in_schema=False)
    async def dashboard_overview(request: Request) -> Response:
        def payload() -> dict[str, Any]:
            record = _tenant_record()
            account = _billing_store().public_account(record) if billing_enabled() else {"plan": "advanced"}
            offer = launch_offer_public() if billing_enabled() else None
            if offer and record.get("stripe_subscription_id"):
                offer = None
            return {
                "sandboxes": dashboard_sandboxes(),
                "storage": dashboard_ebs_storage(),
                "account": account,
                "launch_offer": offer,
            }

        return await dashboard_call(request, payload)

    @app.custom_route(
        "/dashboard/api/billing/checkout",
        methods=["POST"],
        name="dashboard-billing-checkout",
        include_in_schema=False,
    )
    async def dashboard_billing_checkout(request: Request) -> Response:
        if not dashboard_write_is_same_origin(request):
            return JSONResponse(
                {"error": "same-origin JSON request required"},
                status_code=403,
                headers=_dashboard_headers(),
            )
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            body = None
        if (
            not isinstance(body, dict)
            or not set(body).issubset({"plan", "promotion_code", "billing_interval"})
            or set(body) == set()
            or body.get("plan")
            not in {
                "personal",
                "builder",
                "advanced",
            }
            or not isinstance(body.get("promotion_code", ""), str)
            or len(body.get("promotion_code", "")) > 80
            or body.get("billing_interval", "month") not in {"month", "year"}
        ):
            return JSONResponse(
                {"error": "plan must be personal, builder, or advanced, billed by month or year"},
                status_code=400,
                headers=_dashboard_headers(),
            )
        return await dashboard_call(
            request,
            lambda: create_subscription_session(
                str(body["plan"]), str(body.get("promotion_code", "")), str(body.get("billing_interval", "month"))
            ),
        )

    @app.custom_route(
        "/dashboard/api/billing/credits",
        methods=["POST"],
        name="dashboard-billing-credits",
        include_in_schema=False,
    )
    async def dashboard_billing_credits(request: Request) -> Response:
        if not dashboard_write_is_same_origin(request):
            return JSONResponse(
                {"error": "same-origin JSON request required"},
                status_code=403,
                headers=_dashboard_headers(),
            )
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            body = None
        amount = body.get("amount_usd") if isinstance(body, dict) and set(body) == {"amount_usd"} else None
        try:
            if isinstance(amount, str):
                raise ValueError("amount_usd must be a number")
            credit_cents(amount)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400, headers=_dashboard_headers())
        return await dashboard_call(request, lambda: create_credit_session(amount))

    @app.custom_route(
        "/dashboard/api/billing/portal",
        methods=["POST"],
        name="dashboard-billing-portal",
        include_in_schema=False,
    )
    async def dashboard_billing_portal(request: Request) -> Response:
        if not dashboard_write_is_same_origin(request):
            return JSONResponse(
                {"error": "same-origin JSON request required"},
                status_code=403,
                headers=_dashboard_headers(),
            )
        return await dashboard_call(request, create_portal_session)

    @app.custom_route("/dashboard/api/s3", methods=["GET"], name="dashboard-s3", include_in_schema=False)
    async def dashboard_s3(request: Request) -> Response:
        prefix = request.query_params.get("prefix", "")
        return await dashboard_call(request, lambda: dashboard_s3_objects(prefix))

    @app.custom_route("/dashboard/api/s3/text", methods=["GET"], name="dashboard-s3-text", include_in_schema=False)
    async def dashboard_s3_preview(request: Request) -> Response:
        path = request.query_params.get("path", "")
        return await dashboard_call(request, lambda: dashboard_s3_text(path))

    @app.custom_route(
        "/dashboard/api/workspace/text",
        methods=["GET"],
        name="dashboard-workspace-text",
        include_in_schema=False,
    )
    async def dashboard_workspace_preview(request: Request) -> Response:
        sandbox = request.query_params.get("sandbox", "")
        path = request.query_params.get("path", "")
        return await dashboard_call(request, lambda: dashboard_workspace_text(sandbox, path))

    @app.custom_route("/health", methods=["GET"], name="health", include_in_schema=False)
    async def health(_: Request) -> Response:
        return JSONResponse({"status": "ok", "version": APP_VERSION})

    @app.custom_route(
        "/.well-known/openai-apps-challenge",
        methods=["GET"],
        name="openai-domain-verification",
        include_in_schema=False,
    )
    async def openai_domain_verification(_: Request) -> Response:
        token = os.getenv("GVISOR_APP_OPENAI_DOMAIN_VERIFICATION_TOKEN", "")
        if not token:
            return Response(status_code=404, headers={"Cache-Control": "no-store"})
        if token != token.strip() or any(character in token for character in "\r\n") or len(token) > 2048:
            LOGGER.error("Invalid OpenAI domain verification token configuration")
            return Response(status_code=500, headers={"Cache-Control": "no-store"})
        return Response(
            token,
            media_type="text/plain",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.custom_route("/ready", methods=["GET"], name="ready", include_in_schema=False)
    async def ready(_: Request) -> Response:
        required = ("GVISOR_APP_RESOURCE_URL", "GVISOR_APP_S3_BUCKET", "GVISOR_APP_USER_TABLE")
        missing = [name for name in required if not os.getenv(name)]
        if missing:
            return JSONResponse({"status": "not-ready", "missing": missing}, status_code=503)
        return JSONResponse({"status": "ready", "version": APP_VERSION})

    @app.custom_route("/privacy", methods=["GET"], name="privacy", include_in_schema=False)
    async def privacy(_: Request) -> Response:
        return policy_response(
            "ATL Sandbox Privacy Policy",
            """
What we collect. When you sign in we receive your email address and an account identifier; we do not receive
your name, contacts, location, or assistant conversation history. We also process subscription and usage
records, sandbox configuration, the tool requests you make, logs, and content you choose to store. Our load
balancer and security logs record each request's IP address, time, path, and user agent.

Why. We use this data only to authenticate you, run and secure your sandboxes, meter usage, prevent abuse, and
provide support. We do not use it for advertising or profiling, and we do not sell personal information.

Where it is stored. Sandbox files may be stored in encrypted persistent workspaces, private object storage,
account records, and PostgreSQL resources assigned to your account.

Who receives it. Amazon Web Services hosts the service and handles sign-in. Stripe processes payments; ATL
Sandbox does not store complete payment-card details. When you use ATL Sandbox through an AI assistant such as
ChatGPT or Claude, the assistant sends us your tool requests and receives the results, and its own privacy
policy governs what it does with them. Code you run in a sandbox can reach the public internet as you direct it.
We otherwise share data only to comply with law, prevent abuse, and protect users.

Retention and your choices. Control-plane logs are retained for 14 days; access, security, and audit logs are
retained for up to 90 days; job and run history is retained for 30 days. Workspace backups expire after 7 days and
database backups after 14 days. Account records and user-created workspace, database, and object content remain
until the account owner deletes them or requests deletion. After deletion, residual backup copies expire within
14 days, while billing records may be retained where law requires. You can delete sandboxes, storage, and
objects yourself at any time, and you may request access, export, correction, or account deletion using the
contact below. Do not submit payment-card data, health information, government identifiers,
passwords, API keys, authentication tokens, or other access credentials. Public website publishing intentionally
makes selected artifacts available to anyone.
""",
        )

    @app.custom_route("/terms", methods=["GET"], name="terms", include_in_schema=False)
    async def terms(_: Request) -> Response:
        return policy_response(
            "ATL Sandbox Terms of Service",
            """
You must be at least 13 years old, and if you are under 18 you need a parent's or guardian's permission. You
must be legally able to accept these terms and are responsible for code, data, agents, and websites run under
your account. The service is provided with resource, runtime, and usage limits and may stop workloads when limits,
credits, or safety controls are reached. Spot-backed workloads may be interrupted and experimental checkpoint
features do not guarantee preservation of live process or GPU state.

You retain rights to your content and grant ATL Sandbox only the permission needed to host, process, secure, and
deliver it. You must have rights to uploaded content and must not use the service unlawfully or contrary to the
Acceptable Use Policy. Availability is not guaranteed. To the extent permitted by law, the service is provided
without implied warranties and liability is limited to amounts paid for the service during the prior three months.
""",
        )

    @app.custom_route("/acceptable-use", methods=["GET"], name="acceptable-use", include_in_schema=False)
    async def acceptable_use(_: Request) -> Response:
        return policy_response(
            "ATL Sandbox Acceptable Use Policy",
            """
Do not use the service for malware, credential theft, unauthorized access or scanning, denial of service, spam,
cryptocurrency mining, evasion of security controls, exploitation, illegal content, privacy violations, or harm to
people or systems. Do not attempt to reach cloud metadata, private platform services, other tenants, or the private
control plane. Do not submit payment-card data, protected health information, government identifiers, passwords,
API keys, authentication tokens, one-time codes, or other access credentials through plugin tools.
We may block traffic, suspend workloads, preserve evidence, and terminate accounts to prevent abuse or comply with
law. Report suspected abuse or security vulnerabilities using the contact below.
""",
        )

    @app.custom_route("/docs", methods=["GET"], name="docs", include_in_schema=False)
    async def docs(_: Request) -> Response:
        support = os.getenv("GVISOR_APP_SUPPORT_EMAIL", "support@vizpageai.com")
        return Response(
            _docs_html(support),
            media_type="text/html",
            headers={**_dashboard_headers(html_response=True), "Cache-Control": "public, max-age=3600"},
        )

    @app.custom_route("/support", methods=["GET"], name="support", include_in_schema=False)
    async def support(_: Request) -> Response:
        return policy_response(
            "ATL Sandbox Support",
            """
Contact us for account access, billing, privacy, deletion, security, abuse, or service reliability issues. Include
the sandbox name and approximate event time, but never send passwords, access tokens, private keys, or payment-card
details. Security and abuse reports are prioritized. Response times are best effort until a paid support SLA is
explicitly included in your subscription.
""",
        )

    @app.custom_route(
        "/billing/success",
        methods=["GET"],
        name="billing-checkout-success",
        include_in_schema=False,
    )
    async def billing_checkout_success(_: Request) -> Response:
        return Response(
            _notice_html(
                "Payment received",
                "Thank you. Your plan or credit is applied as soon as the payment is confirmed, usually within a "
                "minute. You can return to ChatGPT or Claude and keep working.",
            ),
            media_type="text/html",
            headers=_dashboard_headers(html_response=True),
        )

    def _unsubscribe_form(sid: str, signature: str) -> str:
        return (
            _page_head("Unsubscribe — ATL Sandbox")
            + _site_header(bordered=True)
            + '<main class="shell notice"><h1>Unsubscribe from ATL Sandbox emails</h1>'
            "<p>Stop receiving news and offers from ATL Sandbox. You will still get messages you need to use "
            "your account, such as sign-in codes and receipts.</p>"
            '<form method="post" action="/email/unsubscribe" class="actions">'
            f'<input type="hidden" name="u" value="{html.escape(sid)}">'
            f'<input type="hidden" name="t" value="{html.escape(signature)}">'
            '<button class="button" type="submit">Unsubscribe</button>'
            '<a class="button secondary" href="/">Keep me subscribed</a></form></main>\n'
            + _site_footer()
        )

    @app.custom_route(
        "/email/unsubscribe",
        methods=["GET", "POST"],
        name="email-unsubscribe",
        include_in_schema=False,
    )
    async def email_unsubscribe(request: Request) -> Response:
        headers = _dashboard_headers(html_response=True)
        if request.method == "GET":
            # Showing a button, rather than unsubscribing on GET, keeps link
            # scanners in mail filters from unsubscribing people.
            sid = request.query_params.get("u", "")
            signature = request.query_params.get("t", "")
            if not email_prefs.verify(sid, signature):
                return Response(
                    _notice_html("Link not valid", "This unsubscribe link is incomplete or has been changed."),
                    status_code=400, media_type="text/html", headers=headers,
                )
            return Response(_unsubscribe_form(sid, signature), media_type="text/html", headers=headers)
        # POST: the confirmation form above, or a one-click unsubscribe from
        # the mail client (RFC 8058), which posts to the List-Unsubscribe URL
        # with u and t in its query string.
        raw = await request.body()
        form = urllib.parse.parse_qs(raw[:2048].decode("utf-8", "replace")) if raw else {}
        sid = (form.get("u") or [request.query_params.get("u", "")])[0]
        signature = (form.get("t") or [request.query_params.get("t", "")])[0]
        if not email_prefs.verify(sid, signature):
            return Response(
                _notice_html("Link not valid", "This unsubscribe link is incomplete or has been changed."),
                status_code=400, media_type="text/html", headers=headers,
            )
        await asyncio.to_thread(email_prefs.record_opt_out, _tenant_table(), sid)
        return Response(
            _notice_html(
                "You are unsubscribed",
                "You will no longer receive news or offers from ATL Sandbox. Account messages, such as sign-in "
                "codes and receipts, still arrive.",
            ),
            media_type="text/html",
            headers=headers,
        )

    @app.custom_route(
        "/billing/cancel",
        methods=["GET"],
        name="billing-checkout-cancel",
        include_in_schema=False,
    )
    async def billing_checkout_cancel(_: Request) -> Response:
        return Response(
            _notice_html("Checkout canceled", "No plan or credit changes were made."),
            media_type="text/html",
            headers=_dashboard_headers(html_response=True),
        )

    @app.custom_route(
        "/billing/v1/stripe/webhook",
        methods=["POST"],
        name="stripe-billing-webhook",
        include_in_schema=False,
    )
    async def stripe_billing_webhook(request: Request) -> Response:
        if not billing_enabled():
            return storage_error("billing is disabled", 404)
        payload = await request.body()
        if len(payload) > 1_000_000:
            return storage_error("webhook payload is too large", 413)
        signature = request.headers.get("stripe-signature")
        if not signature:
            return storage_error("missing Stripe signature", 400)
        try:
            stripe = stripe_client_module()
            try:
                event = stripe.Webhook.construct_event(
                    payload,
                    signature,
                    os.environ["STRIPE_WEBHOOK_SECRET"],
                )
            except (ValueError, stripe.error.SignatureVerificationError):
                return storage_error("invalid Stripe webhook", 400)
            applied = await asyncio.to_thread(process_stripe_event, _billing_store(), event)
            return JSONResponse({"received": True, "applied": applied})
        except (KeyError, ValueError) as exc:
            LOGGER.warning("Rejected Stripe webhook: %s", exc)
            return storage_error("invalid Stripe webhook", 400)
        except Exception:
            LOGGER.exception("Stripe webhook processing failed")
            return storage_error("webhook processing failed", 500)

    def authorize_storage(request: Request) -> tuple[str, str, str] | JSONResponse:
        sandbox_name = request.path_params["sandbox"]
        if not _storage_request_allowed(sandbox_name, request.headers.get("authorization")):
            return storage_error("invalid sandbox storage token", 401)
        storage_scope = request.path_params["storage_scope"]
        if storage_scope == "home":
            return sandbox_name, _internal_user_s3_prefix(sandbox_name), storage_scope
        if storage_scope == "objects":
            return sandbox_name, _internal_s3_prefix(sandbox_name), storage_scope
        return storage_error("unknown storage scope", 404)

    @app.custom_route(
        "/storage/v1/{sandbox}/{storage_scope}",
        methods=["GET"],
        name="sandbox-storage-list",
        include_in_schema=False,
    )
    async def sandbox_storage_list(request: Request) -> Response:
        """List objects through a credential-free, sandbox-prefix-scoped gateway."""
        authorized = authorize_storage(request)
        if isinstance(authorized, JSONResponse):
            return authorized
        _, base, _ = authorized
        try:
            prefix = _artifact_prefix(request.query_params.get("prefix", ""))
        except ValueError as exc:
            return storage_error(str(exc), 400)
        full_prefix = f"{base}/{prefix}"
        response = await asyncio.to_thread(
            _s3_client().list_objects_v2,
            Bucket=os.environ["GVISOR_APP_S3_BUCKET"],
            Prefix=full_prefix,
            MaxKeys=100,
        )
        objects = [
            {
                "key": item["Key"].removeprefix(f"{base}/"),
                "bytes": item["Size"],
                "modified": item["LastModified"].isoformat(),
            }
            for item in response.get("Contents", [])
        ]
        return JSONResponse({"objects": objects, "truncated": response.get("IsTruncated", False)})

    @app.custom_route(
        "/storage/v1/{sandbox}/{storage_scope}/{artifact_path:path}",
        methods=["GET", "HEAD", "PUT"],
        name="sandbox-storage-object",
        include_in_schema=False,
    )
    async def sandbox_storage_object(request: Request) -> Response:
        """Read or write one object while enforcing the token's sandbox prefix."""
        authorized = authorize_storage(request)
        if isinstance(authorized, JSONResponse):
            return authorized
        _, base, storage_scope = authorized
        try:
            relative_key = _artifact_prefix(request.path_params["artifact_path"])
        except ValueError as exc:
            return storage_error(str(exc), 400)
        if not relative_key:
            return storage_error("artifact path must name an object", 400)
        bucket = os.environ["GVISOR_APP_S3_BUCKET"]
        key = f"{base}/{relative_key}"
        client = _s3_client()
        max_bytes = int(os.getenv("GVISOR_APP_MAX_S3_ARTIFACT_BYTES", "10000000"))
        if storage_scope == "home" and re.fullmatch(
            r"apps/[a-z0-9](?:[-a-z0-9]{0,38}[a-z0-9])?/releases/[0-9a-f]{64}\.tar\.gz",
            relative_key,
        ):
            max_bytes = max(
                max_bytes,
                int(os.getenv("GVISOR_APP_PUBLIC_APP_RELEASE_MAX_BYTES", "52428800")),
            )

        if request.method == "PUT":
            content_length = request.headers.get("content-length")
            try:
                declared_length = int(content_length) if content_length is not None else None
            except ValueError:
                return storage_error("Content-Length must be an integer", 400)
            if declared_length is not None and (declared_length < 0 or declared_length > max_bytes):
                return storage_error(f"artifact exceeds configured {max_bytes}-byte limit", 413)
            content_type = _content_type(relative_key, request.headers.get("content-type"))
            part_size = 8 * 1024**2
            content = bytearray()
            total = 0
            upload_id: str | None = None
            parts: list[dict[str, Any]] = []
            try:
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"artifact exceeds configured {max_bytes}-byte limit")
                    content.extend(chunk)
                    while len(content) >= part_size:
                        if upload_id is None:
                            upload = await asyncio.to_thread(
                                client.create_multipart_upload,
                                Bucket=bucket,
                                Key=key,
                                ContentType=content_type,
                                **_put_encryption(),
                            )
                            upload_id = upload["UploadId"]
                        payload = bytes(content[:part_size])
                        del content[:part_size]
                        response = await asyncio.to_thread(
                            client.upload_part,
                            Bucket=bucket,
                            Key=key,
                            UploadId=upload_id,
                            PartNumber=len(parts) + 1,
                            Body=payload,
                        )
                        parts.append({"PartNumber": len(parts) + 1, "ETag": response["ETag"]})
                if declared_length is not None and declared_length != total:
                    raise ValueError("request body does not match Content-Length")
                if upload_id is None:
                    await asyncio.to_thread(
                        client.put_object,
                        Bucket=bucket,
                        Key=key,
                        Body=bytes(content),
                        ContentType=content_type,
                        **_put_encryption(),
                    )
                else:
                    if content:
                        response = await asyncio.to_thread(
                            client.upload_part,
                            Bucket=bucket,
                            Key=key,
                            UploadId=upload_id,
                            PartNumber=len(parts) + 1,
                            Body=bytes(content),
                        )
                        parts.append({"PartNumber": len(parts) + 1, "ETag": response["ETag"]})
                    await asyncio.to_thread(
                        client.complete_multipart_upload,
                        Bucket=bucket,
                        Key=key,
                        UploadId=upload_id,
                        MultipartUpload={"Parts": parts},
                    )
            except ValueError as exc:
                if upload_id is not None:
                    await asyncio.to_thread(
                        client.abort_multipart_upload,
                        Bucket=bucket,
                        Key=key,
                        UploadId=upload_id,
                    )
                return storage_error(str(exc), 413)
            except Exception:
                if upload_id is not None:
                    await asyncio.to_thread(
                        client.abort_multipart_upload,
                        Bucket=bucket,
                        Key=key,
                        UploadId=upload_id,
                    )
                raise
            return JSONResponse({"key": relative_key, "bytes": total, "content_type": content_type})

        try:
            response = await asyncio.to_thread(client.get_object, Bucket=bucket, Key=key)
        except client.exceptions.NoSuchKey:
            return storage_error("object not found", 404)
        if response.get("ContentLength", 0) > max_bytes:
            return storage_error(f"artifact exceeds configured {max_bytes}-byte download limit", 413)
        headers = {
            "content-length": str(response.get("ContentLength", 0)),
            "etag": response.get("ETag", ""),
        }
        if request.method == "HEAD":
            return Response(status_code=200, media_type=response.get("ContentType"), headers=headers)
        body = response["Body"]

        async def stream_object():
            try:
                while chunk := await asyncio.to_thread(body.read, 1024 * 1024):
                    yield chunk
            finally:
                await asyncio.to_thread(body.close)

        return StreamingResponse(
            stream_object(),
            media_type=response.get("ContentType"),
            headers=headers,
        )

    def authorize_control(request: Request, capability: str) -> dict[str, Any] | JSONResponse:
        authorization = request.headers.get("authorization", "")
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return storage_error("sandbox capability token is required", 401)
        try:
            return verify_capability_token(_capability_secret(), token, capability)
        except PermissionError as exc:
            return storage_error(str(exc), 403)

    @app.custom_route(
        "/control/v1/automations",
        methods=["GET", "POST"],
        name="sandbox-virtual-control-plane",
        include_in_schema=False,
    )
    async def sandbox_automations(request: Request) -> Response:
        """Capability-scoped virtual API; it never proxies arbitrary Kubernetes objects."""
        capability = "schedule.read" if request.method == "GET" else "schedule.create"
        identity = authorize_control(request, capability)
        if isinstance(identity, JSONResponse):
            return identity
        tenant = str(identity["tenant"])
        bound_sandbox = str(identity["sandbox"])
        store = _automation_store()
        if request.method == "GET":
            resources = [
                item.public() for item in await asyncio.to_thread(store.list, tenant) if item.sandbox == bound_sandbox
            ]
            return JSONResponse({"items": resources})
        try:
            body = await request.json()
            if not isinstance(body, dict) or set(body) - {"apiVersion", "kind", "metadata", "spec"}:
                raise ValueError("only apiVersion, kind, metadata, and spec are accepted")
            if body.get("apiVersion") != "sandbox.vizpageai.com/v1alpha1":
                raise ValueError("unsupported apiVersion")
            if body.get("kind") not in {"SandboxSchedule", "SandboxController"}:
                raise ValueError("kind must be SandboxSchedule or SandboxController")
            metadata = body.get("metadata") or {}
            spec = body.get("spec") or {}
            if not isinstance(metadata, dict) or set(metadata) != {"name"}:
                raise ValueError("metadata must contain only name")
            accepted = {
                "sandbox",
                "action",
                "command",
                "schedule",
                "timezone",
                "reconcileEverySeconds",
                "timeoutSeconds",
                "startupPolicy",
                "shutdownPolicy",
                "startupTimeoutSeconds",
                "maxAttempts",
                "retryBackoffSeconds",
            }
            if not isinstance(spec, dict) or set(spec) - accepted:
                raise ValueError("spec contains unsupported fields")
            if spec.get("sandbox", bound_sandbox) != bound_sandbox:
                raise PermissionError("capability token is bound to a different sandbox")
            resource = await asyncio.to_thread(
                _create_automation,
                tenant_id=tenant,
                name=str(metadata["name"]),
                kind=body["kind"],
                sandbox=bound_sandbox,
                action=spec.get("action", "exec"),
                command=spec.get("command"),
                schedule=spec.get("schedule"),
                timezone_name=spec.get("timezone", "UTC"),
                interval_seconds=spec.get("reconcileEverySeconds"),
                timeout_seconds=int(spec.get("timeoutSeconds", 300)),
                startup_policy=spec.get("startupPolicy", "require-running"),
                shutdown_policy=spec.get("shutdownPolicy", "leave-running"),
                startup_timeout_seconds=int(spec.get("startupTimeoutSeconds", 600)),
                max_attempts=int(spec["maxAttempts"]) if "maxAttempts" in spec else None,
                retry_backoff_seconds=int(spec.get("retryBackoffSeconds", 5)),
            )
            return JSONResponse(resource, status_code=201)
        except PermissionError as exc:
            return storage_error(str(exc), 403)
        except (KeyError, TypeError, ValueError) as exc:
            return storage_error(str(exc), 400)

    @app.custom_route(
        "/control/v1/runs",
        methods=["GET"],
        name="sandbox-virtual-control-plane-runs",
        include_in_schema=False,
    )
    async def sandbox_runs(request: Request) -> Response:
        identity = authorize_control(request, "run.read")
        if isinstance(identity, JSONResponse):
            return identity
        items = await asyncio.to_thread(_automation_store().list_runs, str(identity["tenant"]), 50)
        return JSONResponse({"items": [item for item in items if item["sandbox"] == identity["sandbox"]]})

    @app.custom_route(
        "/control/v1/runs/{run_id}",
        methods=["GET", "DELETE"],
        name="sandbox-virtual-control-plane-run",
        include_in_schema=False,
    )
    async def sandbox_run_resource(request: Request) -> Response:
        required = "run.read" if request.method == "GET" else "run.cancel"
        identity = authorize_control(request, required)
        if isinstance(identity, JSONResponse):
            return identity
        tenant = str(identity["tenant"])
        run_id = request.path_params["run_id"]
        store = _automation_store()
        try:
            run = await asyncio.to_thread(store.get_run, tenant, run_id)
            if run["sandbox"] != identity["sandbox"]:
                raise PermissionError("capability token is bound to a different sandbox")
            if request.method == "DELETE":
                run = await asyncio.to_thread(_cancel_tenant_run, store, tenant, run_id)
            return JSONResponse(run)
        except PermissionError as exc:
            return storage_error(str(exc), 403)
        except KeyError as exc:
            return storage_error(str(exc), 404)

    @app.custom_route(
        "/control/v1/automations/{name}",
        methods=["GET", "PATCH", "DELETE"],
        name="sandbox-virtual-control-plane-resource",
        include_in_schema=False,
    )
    async def sandbox_automation_resource(request: Request) -> Response:
        required = {
            "GET": "schedule.read",
            "PATCH": "schedule.update",
            "DELETE": "schedule.delete",
        }[request.method]
        identity = authorize_control(request, required)
        if isinstance(identity, JSONResponse):
            return identity
        tenant = str(identity["tenant"])
        store = _automation_store()
        try:
            current = await asyncio.to_thread(store.get, tenant, request.path_params["name"])
            if current.sandbox != identity["sandbox"]:
                raise PermissionError("capability token is bound to a different sandbox")
            if request.method == "GET":
                return JSONResponse(current.public())
            if request.method == "DELETE":
                await asyncio.to_thread(store.delete, tenant, current.name)
                return JSONResponse({"name": current.name, "deleted": True})
            body = await request.json()
            if not isinstance(body, dict) or set(body) != {"enabled"} or not isinstance(body["enabled"], bool):
                raise ValueError("PATCH body must contain only the boolean enabled field")
            updated = await asyncio.to_thread(store.set_enabled, tenant, current.name, body["enabled"])
            return JSONResponse(updated.public())
        except PermissionError as exc:
            return storage_error(str(exc), 403)
        except KeyError as exc:
            return storage_error(str(exc), 404)
        except (TypeError, ValueError) as exc:
            return storage_error(str(exc), 400)

    @app.tool(title="List subscription plans", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def list_subscription_plans() -> dict[str, Any]:
        """List consumer sandbox plans, included credit, limits, and current compute rates."""
        _require_scope(_read_scope())
        return {
            "plans": [item.public() for item in PLANS.values()],
            "compute_rates": {
                "cpu_small_1vcpu_2gib_usd_hour": 0.08,
                "cpu_medium_2vcpu_4gib_usd_hour": 0.16,
                "cpu_large_4vcpu_8gib_usd_hour": 0.32,
                "l4_3gb_usd_hour": 0.35,
                "billing_increment_seconds": 60,
            },
            "credit_packs_usd": sorted([5, 10, 25]),
            "custom_credit_usd": {"minimum": 1, "maximum": 1000},
            "billing_intervals": ["month", "year"],
            "launch_offer": launch_offer_public(),
            "overage_enabled_by_default": False,
        }

    @app.tool(title="Get billing account", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def get_billing_account() -> dict[str, Any]:
        """Return this authenticated user's plan, limits, and prepaid compute balance."""
        _require_scope(_read_scope())
        if not billing_enabled():
            return {"enabled": False, "message": "billing is not enabled for this deployment"}
        account = _billing_store().public_account(_tenant_record())
        # Plan prices are shown on the website only, never inside the assistant.
        account["plan"] = {
            key: value
            for key, value in account["plan"].items()
            if key not in {"monthly_price_usd", "yearly_price_usd"}
        }
        return {"enabled": True, **account}

    @app.tool(title="Subscribe to sandbox plan", annotations=WRITE, meta=write_auth, structured_output=True)
    @_offload
    def create_subscription_checkout(
        selected_plan: Literal["personal", "builder", "advanced"],
        billing_interval: Literal["month", "year"] = "month",
    ) -> dict[str, Any]:
        """Create a Stripe-hosted checkout URL for a paid sandbox plan, billed monthly or yearly."""
        _require_scope(_write_scope())
        return create_subscription_session(selected_plan, interval=billing_interval)

    @app.tool(title="Purchase compute credits", annotations=WRITE, meta=write_auth, structured_output=True)
    @_offload
    def purchase_compute_credits(amount_usd: float) -> dict[str, Any]:
        """Create a Stripe-hosted checkout URL for non-expiring prepaid compute credit.

        amount_usd is any amount from 1 to 1000 US dollars, to the cent (for example 5, 10, 25 or 42.50).
        """
        _require_scope(_write_scope())
        return create_credit_session(amount_usd)

    @app.tool(title="Open billing portal", annotations=WRITE, meta=write_auth, structured_output=True)
    @_offload
    def create_billing_portal() -> dict[str, Any]:
        """Create a short-lived Stripe portal URL for subscription and payment management."""
        _require_scope(_write_scope())
        return create_portal_session()

    @app.tool(title="Register user storage", annotations=WRITE, meta=write_auth, structured_output=True)
    @_offload
    def register_user(default_storage_size_gib: int = 8) -> dict[str, Any]:
        """Register the authenticated user and provision isolated workspace and object storage."""
        _require_scope(_write_scope())
        initial = _tenant_record()
        selected = _effective_plan(initial)
        record = _ensure_tenant_resources(
            default_storage_size_gib,
            provision_default_storage=selected.ebs_gib > 0,
        )
        volume = (
            _ensure_user_storage("default", min(default_storage_size_gib, selected.ebs_gib))
            if selected.ebs_gib > 0
            else None
        )
        pool_spec = _instant_sandbox_spec(
            record,
            "warm-default",
            image="python",
            security_profile="restricted",
            memory_gib=2,
            workspace_size_gib=4,
            dynamic_database_proxy=_neutral_pool_enabled(),
        )
        if _neutral_pool_enabled():
            _replenish_neutral_pool(_neutral_platform(), pool_spec)
        else:
            _replenish_instant_pool(_platform(), pool_spec)
        return {
            "registered": True,
            "plan": selected.name,
            "default_storage": "default" if volume else None,
            "default_storage_size_gib": volume.size_gib if volume else 0,
            "object_storage": "ready",
            "database": {
                "enabled": database_enabled(),
                "status": record.get("database_status", "disabled"),
                "connection": "passwordless loopback DATABASE_URL via tenant-bound mTLS identity and shared gateway"
                if database_enabled()
                else None,
            },
            "isolation": "tenant-isolated compute, storage, network, and database access",
            "instant_warm_pool": "provisioning",
        }

    @app.tool(title="Get user database", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def get_user_database() -> dict[str, Any]:
        """Return the authenticated tenant's PostgreSQL status without exposing database credentials."""
        _require_scope(_read_scope())
        record = _tenant_record()
        return {
            "enabled": database_enabled(),
            "status": record.get("database_status", "not-provisioned" if database_enabled() else "disabled"),
            "engine": "PostgreSQL" if database_enabled() else None,
            "available_in_sandboxes_as": "passwordless loopback DATABASE_URL"
            if record.get("database_status") == "active"
            else None,
        }

    @app.tool(title="Create persistent storage", annotations=WRITE, meta=write_auth, structured_output=True)
    @_offload
    def create_persistent_storage(storage: str, size_gib: int = 8) -> dict[str, Any]:
        """Create encrypted persistent storage owned by the authenticated user."""
        _require_scope(_write_scope())
        selected = _effective_plan()
        if selected.ebs_gib == 0:
            raise PermissionError("persistent storage requires Personal or higher")
        if size_gib > selected.ebs_gib:
            raise PermissionError(f"{selected.name} includes at most {selected.ebs_gib} GiB of durable workspace")
        volume = _ensure_user_storage(storage, size_gib)
        return {
            "storage": _storage_alias(storage),
            "size_gib": volume.size_gib,
            "mount_path": volume.mount_path,
        }

    @app.tool(title="List persistent storage", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def list_persistent_storage() -> dict[str, Any]:
        """List only the authenticated user's persistent storage and attachment state."""
        _require_scope(_read_scope())
        _ensure_tenant_resources()
        return {"storage": dashboard_ebs_storage()}

    @app.tool(title="Delete persistent storage", annotations=DELETE, meta=write_auth, structured_output=True)
    @_offload
    def delete_persistent_storage(storage: str, confirm_storage: str) -> dict[str, Any]:
        """Permanently delete named persistent storage after exact confirmation; default storage cannot be deleted."""
        _require_scope(_write_scope())
        alias = _storage_alias(storage)
        if alias == "default":
            raise PermissionError("default storage cannot be deleted")
        if confirm_storage != alias:
            raise ValueError("confirm_storage must exactly match storage")
        platform = _platform()
        claim = _find_user_storage_claim(alias)
        if claim is None:
            raise KeyError(f"storage {alias!r} does not exist")
        pvc_name = claim.metadata.name
        consumers = platform.storage_consumers(pvc_name, active_only=False)
        if consumers:
            raise RuntimeError(
                "storage is referenced by sandboxes; delete those sandboxes first: " + ", ".join(consumers)
            )
        platform._core_api().delete_namespaced_persistent_volume_claim(pvc_name, platform.namespace)
        return {"storage": alias, "deleted": True, "recoverable": False}

    @app.tool(title="Write object storage text", annotations=OVERWRITE, meta=write_auth, structured_output=True)
    @_offload
    def write_object_storage_text(path: str, content: str, content_type: str | None = None) -> dict[str, Any]:
        """Create or overwrite UTF-8 content in the user's private object directory. Never include credentials."""
        _require_scope(_write_scope())
        relative = _artifact_prefix(path)
        if not relative:
            raise ValueError("path must name an object")
        encoded = content.encode()
        if len(encoded) > MAX_TEXT_BYTES:
            raise ValueError("content exceeds 1 MB")
        media_type = _content_type(relative, content_type)
        bucket = os.environ["GVISOR_APP_S3_BUCKET"]
        _s3_client().put_object(
            Bucket=bucket,
            Key=f"{_user_s3_prefix()}/{relative}",
            Body=encoded,
            ContentType=media_type,
            **_put_encryption(),
        )
        return {"path": relative, "bytes": len(encoded), "content_type": media_type}

    @app.tool(title="List object storage", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def list_object_storage(prefix: str = "") -> dict[str, Any]:
        """List the authenticated user's private object directory."""
        _require_scope(_read_scope())
        return dashboard_s3_objects(prefix)

    @app.tool(title="Read object storage text", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def read_object_storage_text(path: str) -> dict[str, Any]:
        """Read a bounded UTF-8 object from the authenticated user's private object directory."""
        _require_scope(_read_scope())
        return dashboard_s3_text(path)

    @app.tool(title="Issue sandbox control capability", annotations=WRITE, meta=write_auth, structured_output=True)
    @_offload
    def issue_sandbox_control_capability(
        sandbox: str,
        capabilities: list[
            Literal["schedule.create", "schedule.read", "schedule.update", "schedule.delete", "run.read", "run.cancel"]
        ],
        expires_seconds: int = 900,
    ) -> dict[str, Any]:
        """Issue a short-lived virtual-API capability bound to this tenant and one owned sandbox.

        This is an application token, not an infrastructure credential.
        """
        _require_scope(_write_scope())
        alias = _assert_owned_sandbox(sandbox)
        token = issue_capability_token(
            _capability_secret(),
            tenant_id=_tenant_id(),
            sandbox=alias,
            capabilities=list(capabilities),
            expires_seconds=expires_seconds,
        )
        return {
            "token": token,
            "token_type": "Bearer",
            "expires_seconds": expires_seconds,
            "sandbox": alias,
            "capabilities": sorted(capabilities),
            "endpoint": f"{os.environ['GVISOR_APP_RESOURCE_URL'].removesuffix('/mcp')}/control/v1",
            "contains_infrastructure_credentials": False,
        }

    # Scheduled runs execute arbitrary commands and instant runs discard their runtime.
    @app.tool(title="Create sandbox automation", annotations=OPEN_WORLD_DESTRUCTIVE, meta=write_auth, structured_output=True)
    @_offload
    def create_sandbox_automation(
        name: str,
        kind: Literal["SandboxSchedule", "SandboxController"],
        sandbox: str,
        action: Action = "exec",
        command: list[str] | None = None,
        schedule: str | None = None,
        timezone_name: str = "UTC",
        reconcile_every_seconds: int | None = None,
        timeout_seconds: int = 300,
        startup_policy: StartupPolicy = "require-running",
        shutdown_policy: ShutdownPolicy = "leave-running",
        startup_timeout_seconds: int = 600,
        max_attempts: int | None = None,
        retry_backoff_seconds: int = 5,
    ) -> dict[str, Any]:
        """Create a restricted SandboxSchedule or desired-state SandboxController.

        Exec schedules may start a stopped sandbox, wait for readiness, and clean it up after the run.
        Durable sandboxes retain persistent storage; instant sandboxes delete their disposable runtime. Instant
        exec schedules retry infrastructure failures in a fresh sandbox up to max_attempts. Nonzero command exits
        are application results and are not retried.
        Infrastructure placement, identity, storage, network, and security fields are not accepted.
        """
        _require_scope(_write_scope())
        if kind == "SandboxJob":
            raise ValueError("use submit_sandbox_job for one-shot jobs")
        alias = _assert_owned_sandbox(sandbox)
        return _create_automation(
            tenant_id=_tenant_id(),
            name=name,
            kind=kind,
            sandbox=alias,
            action=action,
            command=command,
            schedule=schedule,
            timezone_name=timezone_name,
            interval_seconds=reconcile_every_seconds,
            timeout_seconds=timeout_seconds,
            startup_policy=startup_policy,
            shutdown_policy=shutdown_policy,
            startup_timeout_seconds=startup_timeout_seconds,
            max_attempts=max_attempts,
            retry_backoff_seconds=retry_backoff_seconds,
        )

    @app.tool(title="Submit sandbox job", annotations=OPEN_WORLD_DESTRUCTIVE, meta=write_auth, structured_output=True)
    @_offload
    def submit_sandbox_job(
        name: str,
        sandbox: str,
        command: list[str],
        timeout_seconds: int = 300,
        startup_timeout_seconds: int = 600,
        max_attempts: int = 3,
        retry_backoff_seconds: int = 5,
    ) -> dict[str, Any]:
        """Submit an immediate one-shot command against an instant sandbox.

        The worker starts a fresh disposable Pod, executes asynchronously, retries only infrastructure
        failures, and deletes the Pod after completion. Poll list_automation_runs for output and status.
        """

        _require_scope(_write_scope())
        alias = _assert_owned_sandbox(sandbox)
        platform = _sandbox_platform(alias)
        spec = platform.sandbox_spec(_sandbox_name(alias))
        if spec.ephemeral_workspace is None or spec.labels.get("gvisor-sandbox/startup-class") != "instant":
            raise ValueError("SandboxJob requires an instant sandbox")
        return _create_automation(
            tenant_id=_tenant_id(),
            name=name,
            kind="SandboxJob",
            sandbox=alias,
            action="exec",
            command=command,
            schedule=None,
            timezone_name="UTC",
            interval_seconds=None,
            timeout_seconds=timeout_seconds,
            startup_policy="start-if-stopped",
            shutdown_policy="stop-after-run",
            startup_timeout_seconds=startup_timeout_seconds,
            max_attempts=max_attempts,
            retry_backoff_seconds=retry_backoff_seconds,
        )

    @app.tool(title="List sandbox jobs", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def list_sandbox_jobs(sandbox: str | None = None) -> dict[str, Any]:
        """List the authenticated tenant's retained one-shot job records."""

        _require_scope(_read_scope())
        alias = _assert_owned_sandbox(sandbox) if sandbox is not None else None
        jobs = _automation_store().list_jobs(_tenant_id())
        return {"jobs": [job.public() for job in jobs if alias is None or job.sandbox == alias]}

    @app.tool(title="Cancel queued sandbox job", annotations=DELETE, meta=write_auth, structured_output=True)
    @_offload
    def cancel_sandbox_job(name: str) -> dict[str, Any]:
        """Prevent a queued one-shot job from starting; cancel a running attempt by run ID instead."""

        _require_scope(_write_scope())
        _automation_store().cancel_job(_tenant_id(), name)
        return {"name": safe_name(name), "status": "canceled"}

    @app.tool(title="Delete completed sandbox job", annotations=DELETE, meta=write_auth, structured_output=True)
    @_offload
    def delete_sandbox_job(name: str) -> dict[str, Any]:
        """Delete a terminal one-shot job record; associated run history expires independently."""

        _require_scope(_write_scope())
        _automation_store().delete_job(_tenant_id(), name)
        return {"name": safe_name(name), "deleted": True}

    @app.tool(title="List sandbox automations", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def list_sandbox_automations(sandbox: str | None = None) -> dict[str, Any]:
        """List only the authenticated tenant's virtual schedules and controllers."""
        _require_scope(_read_scope())
        alias = _assert_owned_sandbox(sandbox) if sandbox is not None else None
        items = _automation_store().list(_tenant_id())
        return {"automations": [item.public() for item in items if alias is None or item.sandbox == alias]}

    @app.tool(title="Set sandbox automation state", annotations=WRITE, meta=write_auth, structured_output=True)
    @_offload
    def set_sandbox_automation_enabled(name: str, enabled: bool) -> dict[str, Any]:
        """Pause or resume one tenant-owned automation using optimistic concurrency."""
        _require_scope(_write_scope())
        return _automation_store().set_enabled(_tenant_id(), name, enabled).public()

    @app.tool(title="Delete sandbox automation", annotations=DELETE, meta=write_auth, structured_output=True)
    @_offload
    def delete_sandbox_automation(name: str) -> dict[str, Any]:
        """Delete one tenant-owned virtual automation without deleting its sandbox."""
        _require_scope(_write_scope())
        _automation_store().delete(_tenant_id(), name)
        return {"name": name, "deleted": True, "sandbox_deleted": False}

    @app.tool(title="List automation runs", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def list_automation_runs(limit: int = 50) -> dict[str, Any]:
        """List bounded execution history for the authenticated tenant."""
        _require_scope(_read_scope())
        return {"runs": _automation_store().list_runs(_tenant_id(), limit)}

    @app.tool(title="Get automation run", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def get_automation_run(run_id: str) -> dict[str, Any]:
        """Read one tenant-owned automation run and its bounded output."""
        _require_scope(_read_scope())
        return _automation_store().get_run(_tenant_id(), run_id)

    @app.tool(title="Cancel automation run", annotations=DELETE, meta=write_auth, structured_output=True)
    @_offload
    def cancel_automation_run(run_id: str) -> dict[str, Any]:
        """Request cancellation and terminate a running scheduled command on a best-effort basis."""
        _require_scope(_write_scope())
        return _cancel_tenant_run(_automation_store(), _tenant_id(), run_id)

    @app.tool(title="List sandboxes", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def list_sandboxes() -> dict[str, Any]:
        """List this user's ATL sandboxes and their lifecycle state."""
        _require_scope(_read_scope())
        return {"sandboxes": dashboard_sandboxes()}

    @app.tool(title="Get sandbox status", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def get_sandbox(sandbox: str) -> dict[str, Any]:
        """Inspect one sandbox without waiting. To wait for startup, call wait_for_sandbox instead."""
        _require_scope(_read_scope())
        alias = _safe_alias(sandbox)
        return _await_sandbox_ready(_sandbox_platform(alias), _sandbox_name(alias), alias, wait_seconds=0)

    @app.tool(title="Wait for sandbox", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def wait_for_sandbox(sandbox: str) -> dict[str, Any]:
        """Wait up to about 40 seconds for a starting sandbox to become ready.

        Use this after create or start returns ready=false. While the sandbox is still starting it returns
        ready=false with a next_action, and calling it again continues waiting. A GPU sandbox can take up to
        10 minutes to start, which is expected rather than a failure.
        """
        _require_scope(_read_scope())
        alias = _safe_alias(sandbox)
        return _await_sandbox_ready(_sandbox_platform(alias), _sandbox_name(alias), alias)

    @app.tool(title="List available GPU types", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def list_gpu_types() -> dict[str, Any]:
        """List GPU models and memory sizes available for new GPU sandboxes.

        The response intentionally describes GPU capabilities without exposing backing infrastructure.
        """
        _require_scope(_read_scope())
        profiles = _enabled_gpu_profiles()
        default_type = os.getenv("GVISOR_APP_DEFAULT_GPU_TYPE", "t4-16gb").strip().lower()
        if default_type not in profiles:
            raise RuntimeError("GVISOR_APP_DEFAULT_GPU_TYPE must be present in GVISOR_APP_GPU_TYPES")
        enabled = os.getenv("GVISOR_APP_GPU_ENABLED", "false").lower() in {"1", "true", "yes"}
        return {
            "enabled": enabled,
            "default": default_type,
            "gpu_types": [
                {
                    **profile.public(),
                    "available": enabled and profile.runtime_supported,
                    **({"unavailable_reason": profile.unavailable_reason} if not profile.runtime_supported else {}),
                }
                for profile in profiles.values()
            ],
        }

    @app.tool(title="List sandbox environments", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def list_sandbox_environments() -> dict[str, Any]:
        """List environment aliases and the image sources accepted by sandbox creation.

        Pass an alias, or any image reference from a trusted source (for example "python:3.13-slim" or
        "mathworks/matlab:r2026b"), as image to create_sandbox or create_gpu_sandbox. When
        developer_public_images is true, security_profile=developer also accepts any public image.
        """

        _require_scope(_read_scope())
        catalog = _image_catalog().values()
        sources = _listed_trusted_sources()
        return {
            "cpu": [{"image": entry.alias, "description": entry.description} for entry in catalog if entry.cpu],
            "gpu": [{"image": entry.alias, "description": entry.description} for entry in catalog if entry.gpu],
            "custom_images_allowed": bool(sources) or _developer_public_images_enabled(),
            "trusted_image_sources": sources,
            "developer_public_images": _developer_public_images_enabled(),
            "custom_image_rules": (
                "Any image whose repository matches a trusted source may be passed as image, with a tag or "
                "@sha256 digest; tags are pinned to a digest when the sandbox is created. The image must be "
                "linux/amd64, include /bin/sh, and be at most "
                f"{sandbox_images.max_image_bytes() // 1024**3} GiB compressed. Its ENTRYPOINT is not run: "
                "start programs with run_command. Large images take longer to start the first time."
                + (
                    " With security_profile=developer, any image a public registry serves anonymously over "
                    "HTTPS is accepted under the same rules (for example ghcr.io/owner/tool:1 or "
                    "ollama/ollama). Models and other non-container OCI artifacts are refused."
                    if _developer_public_images_enabled()
                    else ""
                )
            ),
            "selection": "Pass an alias or a trusted image reference to create_sandbox or create_gpu_sandbox.",
        }

    # Open-world: images can be pulled from third-party registries.
    @app.tool(title="Create sandbox", annotations=OPEN_WORLD_WRITE, meta=write_auth, structured_output=True)
    @_offload
    def create_sandbox(
        sandbox: str,
        image: str = "python",
        security_profile: Literal["restricted", "developer"] = "restricted",
        storage_size_gib: int = 8,
        memory_gib: Literal[2, 4, 8, 16] = 2,
        storage: str = "default",
        startup_class: Literal["durable", "instant"] = "durable",
        workspace_size_gib: int = 4,
        start: bool = True,
        cpu: SandboxCPU | None = None,
    ) -> dict[str, Any]:
        """Create a CPU sandbox using an administrator-approved environment image.

        Leave cpu unset for a small sandbox (half a vCPU, or one for Blender). Set cpu to reserve 1, 2, 4, 8 or
        16 vCPU for compute-heavy work; the Advanced plan also allows 32 or 64. Larger sandboxes are billed per
        vCPU-hour, may take a few minutes to start while capacity is added, and never use the warm pool.

        Call list_sandbox_environments, then set image to an advertised CPU alias. Use restricted by default, or developer to permit apt-get
        with a limited capability set; when developer_public_images is listed as true, developer also accepts
        any public container image. Runtime system-package installs are ephemeral. Set memory_gib to reserve more
        memory; it is a fixed reservation, not a burst ceiling. startup_class=durable keeps the current encrypted
        persistent workspace. startup_class=instant uses a disposable workspace on platform-selected capacity,
        with no persistent attachment, checkpoint, automatic object save, or automatic restart after infrastructure
        loss. Scheduled jobs can recreate it and retry infrastructure failures. Use the provided tenant-scoped
        object storage gateway explicitly for any files that must survive.
        Creation waits briefly; if ready is false, call wait_for_sandbox until it is true.
        """
        _require_scope(_write_scope())
        alias = _safe_alias(sandbox)
        existing = _existing_sandbox_payload(alias)
        if existing is not None:
            return existing
        instant = startup_class == "instant"
        record = _tenant_record()
        selected = _authorize_sandbox_creation(record, alias, instant=instant, gpu=False)
        cpu_request = _sandbox_cpu_request(selected, image, cpu)
        rate = hourly_rate_microusd(cpu=_billable_cpu(cpu_request), memory_gib=memory_gib)
        if instant and _storage_alias(storage) != "default":
            raise ValueError("named persistent storage cannot be attached to an instant sandbox")
        if not instant and selected.ebs_gib == 0 and _storage_alias(storage) != "default":
            raise PermissionError("named persistent storage is not included in this account")
        if not instant and selected.ebs_gib > 0 and storage_size_gib > selected.ebs_gib:
            raise PermissionError(f"this account includes at most {selected.ebs_gib} GiB of durable workspace")
        internal_name = _sandbox_name(alias)
        neutral_eligible = instant and cpu is None and _neutral_pool_eligible(
            image=image,
            security_profile=security_profile,
            memory_gib=memory_gib,
            workspace_size_gib=workspace_size_gib,
        )

        # Pool members can only be claimed after the tenant database and policy
        # resources are known current. The neutral pool itself contains no
        # tenant identity; a successful atomic claim activates tenant mTLS and
        # short-lived environment capabilities before user commands can run.
        if instant and start and _tenant_resources_are_current(record):
            spec = _instant_sandbox_spec(
                record,
                alias,
                image=image,
                security_profile=security_profile,
                memory_gib=memory_gib,
                workspace_size_gib=workspace_size_gib,
                dynamic_database_proxy=neutral_eligible,
                cpu=cpu_request,
            )
            spec = replace(
                spec,
                labels={**spec.labels, **_billing_labels(selected, rate)},
                ttl_seconds=_plan_ttl(selected, spec.ttl_seconds or 86400),
            )
            platform = _neutral_platform() if neutral_eligible else _platform()
            quota_slot = _acquire_neutral_quota(alias) if neutral_eligible else None
            if quota_slot is not None:
                spec = replace(
                    spec,
                    labels={
                        **spec.labels,
                        "gvisor-sandbox/quota-slot": quota_slot,
                    },
                )
            try:
                handle = platform.claim_disposable(
                    internal_name,
                    spec,
                    tenant_neutral=neutral_eligible,
                )
            except Exception:
                if neutral_eligible:
                    _release_neutral_quota(alias, quota_slot)
                raise
            if handle is not None:
                if neutral_eligible:
                    _replenish_neutral_pool(platform, spec)
                else:
                    _replenish_instant_pool(platform, spec)
                return _await_handle_ready(handle, alias)
            if neutral_eligible:
                _release_neutral_quota(alias, quota_slot)

        record = _ensure_tenant_resources(provision_default_storage=not instant and selected.ebs_gib > 0)
        if instant:
            spec = _instant_sandbox_spec(
                record,
                alias,
                image=image,
                security_profile=security_profile,
                memory_gib=memory_gib,
                workspace_size_gib=workspace_size_gib,
                cpu=cpu_request,
            )
            spec = replace(
                spec,
                labels={**spec.labels, **_billing_labels(selected, rate)},
                ttl_seconds=_plan_ttl(selected, spec.ttl_seconds or 86400),
            )
        elif selected.ebs_gib == 0:
            spec = SandboxSpec(
                image=_allowed_image(image, any_public=_public_images_allowed(security_profile)),
                security_profile=security_profile,
                resources=ComputeResources(
                    cpu=cpu_request,
                    memory=f"{memory_gib}Gi",
                    ephemeral_storage="4Gi",
                ),
                env={**_sandbox_s3_env(alias), **_database_environment(record)},
                database_proxy=_database_proxy(record),
                ephemeral_workspace=_instant_workspace(workspace_size_gib),
                labels={
                    **_sandbox_labels(),
                    **_billing_labels(selected, rate),
                    "gvisor-sandbox/startup-class": "durable",
                    "gvisor-sandbox/storage": "ephemeral",
                },
                ttl_seconds=_plan_ttl(selected, int(os.getenv("GVISOR_APP_SANDBOX_TTL", "86400"))),
            )
        else:
            environment = {**_sandbox_s3_env(alias), **_database_environment(record)}
            volume = (
                _ensure_user_storage("default", storage_size_gib)
                if _storage_alias(storage) == "default"
                else _existing_user_storage(storage)
            )
            if start:
                _assert_storage_available(volume)
            spec = SandboxSpec(
                image=_allowed_image(image, any_public=_public_images_allowed(security_profile)),
                security_profile=security_profile,
                resources=ComputeResources(
                    cpu=cpu_request,
                    memory=f"{memory_gib}Gi",
                    ephemeral_storage="4Gi",
                ),
                env=environment,
                database_proxy=_database_proxy(record),
                ebs=volume,
                labels={
                    **_sandbox_labels(),
                    **_billing_labels(selected, rate),
                    "gvisor-sandbox/startup-class": startup_class,
                    "gvisor-sandbox/storage": _storage_alias(storage),
                },
                ttl_seconds=_plan_ttl(selected, int(os.getenv("GVISOR_APP_SANDBOX_TTL", "86400"))),
            )
        platform = _platform()
        handle = platform.create(internal_name, spec, start=start, wait=False)
        if instant:
            if neutral_eligible:
                neutral_spec = replace(
                    spec,
                    database_proxy=_database_proxy(record, dynamic=True),
                )
                _replenish_neutral_pool(_neutral_platform(), neutral_spec)
            else:
                _replenish_instant_pool(platform, spec)
        return _await_handle_ready(handle, alias)

    @app.tool(title="Create Codex sandbox", annotations=WRITE, meta=write_auth, structured_output=True)
    @_offload
    def create_codex_sandbox(
        sandbox: str,
        security_profile: Literal["restricted", "developer"] = "restricted",
        storage_size_gib: int = 20,
        memory_gib: Literal[2, 4, 8, 16] = 4,
        storage: str = "default",
        start: bool = True,
    ) -> dict[str, Any]:
        """Create a Codex CLI and tmux-ready ATL sandbox with encrypted persistent workspace storage.

        The restricted profile is safest. Select developer only when Codex must install Debian system packages.
        CODEX_HOME is stored under /workspace so device-login credentials survive a pod restart.
        Set memory_gib to reserve more memory; it is a fixed reservation, not a burst ceiling.
        """
        _require_scope(_write_scope())
        alias = _safe_alias(sandbox)
        existing = _existing_sandbox_payload(alias)
        if existing is not None:
            return existing
        internal_name = _sandbox_name(alias)
        image = _allowed_codex_image(os.getenv("GVISOR_APP_CODEX_IMAGE", DEFAULT_CODEX_IMAGE))
        initial = _tenant_record()
        selected = _authorize_sandbox_creation(initial, alias, instant=False, gpu=False)
        if selected.ebs_gib == 0:
            raise PermissionError("Codex sandboxes require Personal or higher persistent storage")
        if storage_size_gib > selected.ebs_gib:
            raise PermissionError(f"{selected.name} includes at most {selected.ebs_gib} GiB of durable workspace")
        record = _ensure_tenant_resources()
        volume = (
            _ensure_user_storage("default", storage_size_gib)
            if _storage_alias(storage) == "default"
            else _existing_user_storage(storage)
        )
        if start:
            _assert_storage_available(volume)
        spec = SandboxSpec(
            image=image,
            security_profile=security_profile,
            resources=ComputeResources(cpu="1", memory=f"{memory_gib}Gi"),
            env={
                **_sandbox_s3_env(alias),
                **_database_environment(record),
                "CODEX_HOME": "/workspace/.codex",
                "HOME": "/workspace",
                "TERM": "xterm-256color",
                "COLORTERM": "truecolor",
            },
            database_proxy=_database_proxy(record),
            ebs=volume,
            labels={
                **_sandbox_labels(),
                **_billing_labels(selected, hourly_rate_microusd(memory_gib=memory_gib)),
                "gvisor-sandbox/environment": "codex",
                "gvisor-sandbox/storage": _storage_alias(storage),
            },
            ttl_seconds=_plan_ttl(selected, int(os.getenv("GVISOR_APP_SANDBOX_TTL", "86400"))),
        )
        handle = _platform().create(internal_name, spec, start=start, wait=False)
        return _await_handle_ready(handle, alias)

    @app.tool(title="Create GPU sandbox", annotations=OPEN_WORLD_WRITE, meta=write_auth, structured_output=True)
    @_offload
    def create_gpu_sandbox(
        sandbox: str,
        gpu_type: GPUType = "t4-16gb",
        image: str = "cuda",
        security_profile: Literal["restricted", "developer"] = "restricted",
        storage_size_gib: int = 20,
        storage: str = "default",
        startup_class: Literal["durable", "instant"] = "durable",
        workspace_size_gib: int = 4,
        start: bool = True,
    ) -> dict[str, Any]:
        """Create an isolated one-GPU ATL sandbox.

        Call list_gpu_types and list_sandbox_environments first, then select gpu_type and a GPU image alias. This waits briefly,
        but GPU capacity can take several minutes to schedule when autoscaling starts from
        zero. If ready is false, keep calling wait_for_sandbox until it is true, then use run_python to verify torch.cuda or run_command with
        nvidia-smi. Use security_profile=developer when apt-get must install system packages; it adds only the
        package-manager capability set, and accepts any public image when developer_public_images is true. l4-3gb requires startup_class=instant and uses disposable storage with no
        checkpoint, automatic save, or restart after capacity loss. Lower-cost interruptible capacity is preferred
        with standard-capacity fallback.
        """
        _require_scope(_write_scope())
        if os.getenv("GVISOR_APP_GPU_ENABLED", "false").lower() not in {"1", "true", "yes"}:
            raise PermissionError("GPU sandbox creation is disabled by the service administrator")
        profile = _gpu_profile(gpu_type)
        alias = _safe_alias(sandbox)
        instant = startup_class == "instant"
        record = _tenant_record()
        selected = _authorize_sandbox_creation(record, alias, instant=instant, gpu=True)
        rate = hourly_rate_microusd(gpu_type=profile.type)
        if profile.type == "l4-3gb" and not instant:
            raise ValueError("l4-3gb is available only with startup_class=instant")
        if instant and profile.type != "l4-3gb":
            raise ValueError("instant GPU sandboxes currently support only l4-3gb")
        if instant and _storage_alias(storage) != "default":
            raise ValueError("named persistent storage cannot be attached to an instant GPU sandbox")
        if not instant and storage_size_gib > selected.ebs_gib:
            raise PermissionError(f"{selected.name} includes at most {selected.ebs_gib} GiB of durable workspace")
        existing = _existing_sandbox_payload(alias)
        if existing is not None:
            return existing

        instant_pool = (
            instant
            and _neutral_pool_enabled()
            and os.getenv("GVISOR_APP_INSTANT_GPU_POOL_ENABLED", "false").lower() in {"1", "true", "yes"}
        )
        if instant and start and instant_pool and _tenant_resources_are_current(record):
            spec = _instant_gpu_sandbox_spec(
                record,
                alias,
                profile=profile,
                image=image,
                security_profile=security_profile,
                workspace_size_gib=workspace_size_gib,
                dynamic_database_proxy=True,
            )
            spec = replace(
                spec,
                labels={**spec.labels, **_billing_labels(selected, rate)},
                ttl_seconds=_plan_ttl(selected, spec.ttl_seconds or 7200),
            )
            platform = _neutral_platform()
            quota_slot = _acquire_neutral_quota(alias)
            if quota_slot is not None:
                spec = replace(
                    spec,
                    labels={
                        **spec.labels,
                        "gvisor-sandbox/quota-slot": quota_slot,
                    },
                )
            try:
                handle = platform.claim_disposable(_sandbox_name(alias), spec, tenant_neutral=True)
            except Exception:
                _release_neutral_quota(alias, quota_slot)
                raise
            if handle is not None:
                _replenish_neutral_pool(platform, spec)
                return _await_handle_ready(handle, alias)
            _release_neutral_quota(alias, quota_slot)

        record = _ensure_tenant_resources(provision_default_storage=not instant)
        if instant:
            spec = _instant_gpu_sandbox_spec(
                record,
                alias,
                profile=profile,
                image=image,
                security_profile=security_profile,
                workspace_size_gib=workspace_size_gib,
            )
            spec = replace(
                spec,
                labels={**spec.labels, **_billing_labels(selected, rate)},
                ttl_seconds=_plan_ttl(selected, spec.ttl_seconds or 7200),
            )
            platform = _platform()
            handle = platform.create(_sandbox_name(alias), spec, start=start, wait=False)
            if instant_pool and start:
                # No ready warm Pod matched this profile. An idle one for another
                # profile may still hold the node's only GPU; free it rather than
                # let Karpenter launch a fresh - and on g6f often Spot - node. The
                # tenant Pod is created first so it is already queued, ahead of
                # the pool's refill, when the device is released.
                try:
                    if platform.disposable_pod_unschedulable(_sandbox_name(alias)):
                        _neutral_platform().reclaim_idle_warm_capacity(spec)
                except Exception:
                    LOGGER.warning("could not reclaim idle warm GPU capacity", exc_info=True)
            # Refill only catalog images: a warm Pod of a one-off custom image
            # would hold a whole GPU node until it idles out.
            if instant_pool and _catalog_gpu_image(spec.image):
                _replenish_neutral_pool(
                    _neutral_platform(),
                    replace(spec, database_proxy=_database_proxy(record, dynamic=True)),
                )
            return _await_handle_ready(handle, alias)

        volume = (
            _ensure_user_storage("default", storage_size_gib)
            if _storage_alias(storage) == "default"
            else _existing_user_storage(storage)
        )
        if start:
            _assert_storage_available(volume)
        spec = SandboxSpec(
            image=_allowed_gpu_image(image, any_public=_public_images_allowed(security_profile)),
            security_profile=security_profile,
            gpu=GPU(
                type=profile.type,
                count=1,
                node_selector={profile.selector_key: profile.selector_value},
            ),
            env={
                **_sandbox_s3_env(alias),
                **_database_environment(record),
                "SANDBOX_GPU_MODEL": profile.model,
                "SANDBOX_GPU_MEMORY_GB": str(profile.memory_gb),
                "SANDBOX_GPU_FRACTION": profile.gpu_fraction,
            },
            database_proxy=_database_proxy(record),
            resources=ComputeResources(
                cpu=os.getenv("GVISOR_APP_GPU_CPU_REQUEST", "2"),
                memory=os.getenv("GVISOR_APP_GPU_MEMORY_REQUEST", "8Gi"),
                ephemeral_storage=os.getenv("GVISOR_APP_GPU_EPHEMERAL_STORAGE", "20Gi"),
            ),
            ebs=volume,
            labels={
                **_sandbox_labels(),
                **_billing_labels(selected, rate),
                "gvisor-sandbox/accelerator": "nvidia",
                "gvisor-sandbox/gpu-type": profile.type,
                "gvisor-sandbox/storage": _storage_alias(storage),
            },
            ttl_seconds=_plan_ttl(selected, int(os.getenv("GVISOR_APP_GPU_SANDBOX_TTL", "7200"))),
        )
        handle = _platform().create(
            _sandbox_name(alias),
            spec,
            start=start,
            wait=False,
        )
        return _await_handle_ready(handle, alias)

    @app.tool(title="Start sandbox", annotations=WRITE, meta=write_auth, structured_output=True)
    @_offload
    def start_sandbox(sandbox: str) -> dict[str, Any]:
        """Start a stopped sandbox, waiting briefly for it. If ready is false, call wait_for_sandbox until it is."""
        _require_scope(_write_scope())
        alias = _safe_alias(sandbox)
        platform = _sandbox_platform(alias)
        internal_name = _sandbox_name(alias)
        spec = platform.sandbox_spec(internal_name)
        record = _tenant_record()
        selected = _authorize_sandbox_creation(
            record,
            alias,
            instant=spec.ephemeral_workspace is not None
            and spec.labels.get("gvisor-sandbox/startup-class") == "instant",
            gpu=spec.gpu is not None,
        )
        if spec.ebs is not None and selected.ebs_gib == 0:
            raise PermissionError("persistent sandboxes are not included in this account")
        if (
            platform.namespace == os.getenv("GVISOR_APP_NEUTRAL_POOL_NAMESPACE", NEUTRAL_POOL_NAMESPACE_DEFAULT)
            and spec.ephemeral_workspace is not None
        ):
            current = platform.status(internal_name)
            if current.stopped:
                raise ValueError(
                    "a stopped instant sandbox is disposable; delete and create it again to claim a pristine slot"
                )
            return _await_sandbox_ready(platform, internal_name, alias)
        current = platform.status(internal_name)
        if not current.stopped:
            # Start is idempotent. In particular, do not reconcile and replace a
            # live Deployment or enqueue another restore when ChatGPT retries a
            # request whose previous response was lost.
            return _await_sandbox_ready(platform, internal_name, alias)
        if billing_enabled():
            if (
                spec.labels.get("gvisor-sandbox/billing") != "true"
                or "gvisor-sandbox/rate-microusd-hour" not in spec.labels
            ):
                raise PermissionError(
                    "this legacy sandbox predates usage billing; delete and recreate it before starting"
                )
            rate = int(spec.labels["gvisor-sandbox/rate-microusd-hour"])
            configured_ttl = int(
                os.getenv(
                    "GVISOR_APP_GPU_SANDBOX_TTL" if spec.gpu is not None else "GVISOR_APP_SANDBOX_TTL",
                    "7200" if spec.gpu is not None else "86400",
                )
            )
            platform.update_runtime_policy(
                internal_name,
                _billing_labels(selected, rate),
                ttl_seconds=_plan_ttl(selected, configured_ttl),
            )
            # Continue with the policy that was just durably stored. This is
            # important for checkpoint restore, which rebuilds from SandboxSpec.
            spec = platform.sandbox_spec(internal_name)
        checkpoint_restore = os.getenv("GVISOR_APP_CHECKPOINT_RESTORE", "false").lower() == "true"
        # Read controller-owned state before tenant/database reconciliation can
        # mutate the Deployment. A known checkpoint must always take the
        # restore path (and fail visibly there) rather than silently cold-start.
        checkpoint = (
            platform.latest_checkpoint(internal_name)
            if checkpoint_restore and spec.ephemeral_workspace is None
            else None
        )
        record = _ensure_tenant_resources(provision_default_storage=spec.ephemeral_workspace is None)
        if spec.ebs is not None:
            _assert_storage_available(spec.ebs, exclude=internal_name)
        platform.update_env(
            internal_name,
            _sandbox_s3_env(alias),
            remove=LEGACY_PROVIDER_ENVIRONMENT,
        )
        if database_enabled():
            access = _database_access(record)
            if access is None:
                raise RuntimeError("database gateway access is unavailable")
            platform.configure_database_proxy(
                internal_name,
                access.proxy(),
                access.environment(),
            )
        if checkpoint is not None:
            required = {"s3Bucket", "s3Key", "sha256", "runtimeRelease", "restoreFormat", "image"}
            missing = sorted(required.difference(checkpoint))
            if missing or checkpoint.get("workspaceSnapshotRequired") == "true":
                detail = ", ".join(missing) if missing else "workspace snapshot"
                raise RuntimeError(
                    f"latest checkpoint is not ready for restore ({detail}); poll the checkpoint operation"
                )
            request = platform.request_restore(internal_name)
            return {
                "sandbox": alias,
                "phase": "RestoreRequested",
                "checkpoint_request": request["metadata"]["name"],
                "poll_with": "get_checkpoint_operation",
            }
        started = platform.start(internal_name, wait=False)
        return _await_sandbox_ready(platform, internal_name, alias, first_status=started)

    # Destructive: a running sandbox restarts, ending its processes; an instant sandbox loses its workspace.
    @app.tool(title="Attach sandbox object storage", annotations=DELETE, meta=write_auth, structured_output=True)
    @_offload
    def attach_sandbox_object_storage(sandbox: str) -> dict[str, Any]:
        """Give an existing sandbox access to the user's private object storage.

        Adds the storage gateway address and an expiring, storage-only token to the sandbox environment
        (SANDBOX_STORAGE_ENDPOINT and SANDBOX_STORAGE_TOKEN). A running sandbox restarts once to pick them up,
        which ends its running processes; an instant sandbox also loses the files in its disposable workspace.
        No cloud or infrastructure credentials are placed in the sandbox.
        """
        _require_scope(_write_scope())
        alias = _safe_alias(sandbox)
        env = _sandbox_s3_env(alias)
        platform = _sandbox_platform(alias)
        internal_name = _sandbox_name(alias)
        spec = platform.sandbox_spec(internal_name)
        if (
            platform.namespace == os.getenv("GVISOR_APP_NEUTRAL_POOL_NAMESPACE", NEUTRAL_POOL_NAMESPACE_DEFAULT)
            and spec.ephemeral_workspace is not None
        ):
            return {
                "sandbox": alias,
                "attached": True,
                "storage": "object",
                "endpoint_variable": "SANDBOX_STORAGE_ENDPOINT",
                "token_variable": "SANDBOX_STORAGE_TOKEN",
                "running_sandbox_restarts": False,
            }
        platform.update_env(internal_name, env, remove=LEGACY_PROVIDER_ENVIRONMENT)
        return {
            "sandbox": alias,
            "attached": True,
            "storage": "object",
            "endpoint_variable": "SANDBOX_STORAGE_ENDPOINT",
            "token_variable": "SANDBOX_STORAGE_TOKEN",
            "running_sandbox_restarts": True,
        }

    # Destructive: stopping an instant sandbox discards its disposable workspace.
    @app.tool(title="Stop sandbox", annotations=DELETE, meta=write_auth, structured_output=True)
    @_offload
    def stop_sandbox(sandbox: str) -> dict[str, Any]:
        """Stop compute. Instant workspace data is intentionally discarded."""
        _require_scope(_write_scope())
        alias = _safe_alias(sandbox)
        platform = _sandbox_platform(alias)
        internal_name = _sandbox_name(alias)
        spec = platform.sandbox_spec(internal_name)
        if spec.ephemeral_workspace is not None:
            return _status_payload(platform.stop(internal_name, wait=False), alias)
        if os.getenv("GVISOR_APP_CHECKPOINT_RESTORE", "false").lower() == "true":
            request = platform.request_checkpoint(internal_name, stop=True)
            return {
                "sandbox": alias,
                "phase": "CheckpointRequested",
                "checkpoint_request": request["metadata"]["name"],
                "poll_with": "get_checkpoint_operation",
            }
        return _status_payload(platform.stop(internal_name, wait=False), alias)

    @app.tool(title="Get checkpoint operation", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def get_checkpoint_operation(request: str) -> dict[str, Any]:
        """Poll an asynchronous checkpoint or restore request until phase is Completed or Failed."""
        _require_scope(_read_scope())
        operation = _platform().checkpoint_status(request)
        status = dict(operation.get("status", {"phase": "Pending"}))
        # The controller result contains trusted placement, artifact, runtime,
        # and driver fingerprints. Publish only stable, provider-neutral fields.
        result = status.get("result")
        if isinstance(result, dict):
            public_result: dict[str, Any] = {}
            if "size" in result:
                public_result["size"] = result["size"]
            if "sha256" in result:
                public_result["sha256"] = result["sha256"]
            if "recoveryMode" in result:
                public_result["recovery_mode"] = result["recoveryMode"]
            if "workspaceRecovery" in result:
                public_result["workspace_restored"] = True
            if "runtimeMigration" in result:
                public_result["runtime_migrated"] = True
            status["result"] = public_result
        if status.get("phase") == "Failed":
            status["message"] = "Checkpoint operation failed; contact support with the request ID"
        elif status.get("phase") == "Completed":
            status["message"] = "Checkpoint operation completed"
        return {
            "request": operation["metadata"]["name"],
            "sandbox": operation["spec"]["sandbox"].removeprefix(f"u-{_tenant_id()}-"),
            "operation": operation["spec"]["operation"],
            **status,
        }

    @app.tool(title="Run Python code", annotations=OPEN_WORLD_DESTRUCTIVE, meta=write_auth, structured_output=True)
    @_offload
    def run_python(sandbox: str, code: str, timeout_seconds: int = 300) -> dict[str, Any]:
        """Run Python. Long commands return a request_id that can be polled with get_command_result."""
        _require_scope(_write_scope())
        if len(code.encode()) > MAX_CODE_BYTES:
            raise ValueError("code exceeds 256 KB")
        if not 1 <= timeout_seconds <= int(os.getenv("GVISOR_APP_MAX_RUN_SECONDS", "900")):
            raise ValueError("timeout_seconds is outside the configured limit")
        platform = _sandbox_platform(sandbox)
        readiness = _await_sandbox_ready(platform, _sandbox_name(sandbox), sandbox)
        if not readiness["ready"]:
            return _starting_command_payload(readiness, "run_python")
        try:
            result = platform.sandbox(_sandbox_name(sandbox)).run_python(
                code, timeout_seconds=timeout_seconds
            )
        except CommandStillRunning as exc:
            return {
                "status": "running",
                "request_id": exc.request_id,
                "output": "",
                "truncated": False,
            }
        output = result.output
        truncated = len(output) > MAX_OUTPUT_CHARS
        return {
            "status": "completed",
            "exit_code": result.exit_code,
            "output": output[:MAX_OUTPUT_CHARS],
            "truncated": truncated,
        }

    @app.tool(title="Run command", annotations=OPEN_WORLD_DESTRUCTIVE, meta=write_auth, structured_output=True)
    @_offload
    def run_command(sandbox: str, argv: list[str], timeout_seconds: int = 300) -> dict[str, Any]:
        """Run a command. Long commands return a request_id that can be polled with get_command_result."""
        _require_scope(_write_scope())
        if not argv or len(argv) > 128 or any(len(item) > 8192 for item in argv):
            raise ValueError("argv must contain 1-128 bounded arguments")
        platform = _sandbox_platform(sandbox)
        readiness = _await_sandbox_ready(platform, _sandbox_name(sandbox), sandbox)
        if not readiness["ready"]:
            return _starting_command_payload(readiness, "run_command")
        try:
            result = platform.sandbox(_sandbox_name(sandbox)).run(
                argv, timeout_seconds=timeout_seconds
            )
        except CommandStillRunning as exc:
            return {
                "status": "running",
                "request_id": exc.request_id,
                "output": "",
                "truncated": False,
            }
        output = result.output
        return {
            "status": "completed",
            "exit_code": result.exit_code,
            "output": output[:MAX_OUTPUT_CHARS],
            "truncated": len(output) > MAX_OUTPUT_CHARS,
        }

    @app.tool(title="Get command result", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def get_command_result(sandbox: str, request_id: str) -> dict[str, Any]:
        """Poll a long-running run_command or run_python request without replaying it."""
        _require_scope(_read_scope())
        result = _sandbox_platform(sandbox).sandbox(_sandbox_name(sandbox)).command_result(request_id)
        if result is None:
            return {"status": "running", "request_id": request_id}
        output = result.output
        return {
            "status": "completed",
            "request_id": request_id,
            "exit_code": result.exit_code,
            "output": output[:MAX_OUTPUT_CHARS],
            "truncated": len(output) > MAX_OUTPUT_CHARS,
        }

    @app.tool(title="List terminal sessions", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def list_terminal_sessions(sandbox: str) -> dict[str, Any]:
        """List durable interactive PTY sessions currently running inside one sandbox."""
        _require_scope(_read_scope())
        handle = _sandbox_platform(sandbox).sandbox(_sandbox_name(sandbox))
        return {"terminals": [asdict(item) for item in handle.list_terminals()]}

    @app.tool(title="Start terminal session", annotations=OPEN_WORLD_DESTRUCTIVE, meta=write_auth, structured_output=True)
    @_offload
    def start_terminal_session(
        sandbox: str,
        terminal: str,
        argv: list[str],
        columns: int = 120,
        rows: int = 30,
    ) -> dict[str, Any]:
        """Start a durable tmux-backed PTY command. Never enter passwords, API keys, tokens, or other credentials."""
        _require_scope(_write_scope())
        if not argv or len(argv) > 128 or any(len(item) > 8192 for item in argv):
            raise ValueError("argv must contain 1-128 bounded arguments")
        handle = _sandbox_platform(sandbox).sandbox(_sandbox_name(sandbox))
        status = handle.start_terminal(
            terminal,
            argv,
            columns=columns,
            rows=rows,
            max_sessions=int(os.getenv("GVISOR_APP_MAX_TERMINALS", "4")),
        )
        time.sleep(0.2)
        return _terminal_payload(status, handle.read_terminal(terminal, lines=200))

    @app.tool(title="Read terminal session", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def read_terminal_session(sandbox: str, terminal: str, lines: int = 500) -> dict[str, Any]:
        """Read the current screen and bounded scrollback from a durable interactive terminal."""
        _require_scope(_read_scope())
        handle = _sandbox_platform(sandbox).sandbox(_sandbox_name(sandbox))
        return _terminal_payload(handle.terminal_status(terminal), handle.read_terminal(terminal, lines=lines))

    @app.tool(title="Write terminal session", annotations=OPEN_WORLD_DESTRUCTIVE, meta=write_auth, structured_output=True)
    @_offload
    def write_terminal_session(
        sandbox: str,
        terminal: str,
        text: str = "",
        press_enter: bool = False,
        key: Literal[
            "enter",
            "tab",
            "escape",
            "backspace",
            "up",
            "down",
            "left",
            "right",
            "ctrl-c",
            "ctrl-d",
            "ctrl-z",
        ]
        | None = None,
    ) -> dict[str, Any]:
        """Send text or one control key to a PTY. Never send passwords, API keys, tokens, or other credentials."""
        _require_scope(_write_scope())
        if key == "enter" and press_enter:
            raise ValueError("choose key=enter or press_enter, not both")
        handle = _sandbox_platform(sandbox).sandbox(_sandbox_name(sandbox))
        status = handle.write_terminal(
            terminal,
            text,
            press_enter=press_enter,
            key=None if key is None else TERMINAL_KEYS[key],
        )
        time.sleep(0.1)
        return _terminal_payload(status, handle.read_terminal(terminal, lines=500))

    @app.tool(title="Resize terminal session", annotations=WRITE, meta=write_auth, structured_output=True)
    @_offload
    def resize_terminal_session(sandbox: str, terminal: str, columns: int, rows: int) -> dict[str, Any]:
        """Resize a terminal PTY for full-screen programs such as Codex, editors, and debuggers."""
        _require_scope(_write_scope())
        handle = _sandbox_platform(sandbox).sandbox(_sandbox_name(sandbox))
        return _terminal_payload(handle.resize_terminal(terminal, columns=columns, rows=rows))

    @app.tool(title="Close terminal session", annotations=DELETE, meta=write_auth, structured_output=True)
    @_offload
    def close_terminal_session(sandbox: str, terminal: str) -> dict[str, Any]:
        """Interrupt the foreground process, capture final output, and remove one terminal session."""
        _require_scope(_write_scope())
        output = _sandbox_platform(sandbox).sandbox(_sandbox_name(sandbox)).close_terminal(terminal)
        return {
            "terminal": terminal,
            "closed": True,
            "output": output[:MAX_OUTPUT_CHARS],
            "truncated": len(output) > MAX_OUTPUT_CHARS,
        }

    @app.tool(title="Start Codex device login", annotations=OPEN_WORLD_WRITE, meta=write_auth, structured_output=True)
    @_offload
    def start_codex_device_login(sandbox: str, terminal: str = "codex-login") -> dict[str, Any]:
        """Start the official headless Codex device-code login and return its browser URL and one-time code.

        Never ask the user for an API key or auth.json. After the user completes the browser flow, read this terminal
        again and then call get_codex_login_status.
        """
        _require_scope(_write_scope())
        handle = _sandbox_platform(sandbox).sandbox(_sandbox_name(sandbox))
        version = _prepare_codex(handle)
        status = handle.start_terminal(
            terminal,
            ["codex", "login", "--device-auth"],
            max_sessions=int(os.getenv("GVISOR_APP_MAX_TERMINALS", "4")),
        )
        output = ""
        for _ in range(20):
            time.sleep(0.25)
            output = handle.read_terminal(terminal, lines=200)
            if "http://" in output or "https://" in output or "device code" in output.lower():
                break
        return {
            **_terminal_payload(status, output),
            "codex_version": version,
            "credential_storage": "/workspace/.codex/auth.json (persistent storage; blocked from MCP file tools)",
        }

    @app.tool(title="Get Codex login status", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def get_codex_login_status(sandbox: str) -> dict[str, Any]:
        """Check whether Codex has a valid cached login without returning credentials."""
        _require_scope(_read_scope())
        result = (
            _sandbox_platform(sandbox)
            .sandbox(_sandbox_name(sandbox))
            .run(["codex", "login", "status"], timeout_seconds=30)
        )
        return {
            "authenticated": result.ok,
            "output": result.output[:MAX_OUTPUT_CHARS],
            "truncated": len(result.output) > MAX_OUTPUT_CHARS,
        }

    @app.tool(title="Start interactive Codex", annotations=OPEN_WORLD_DESTRUCTIVE, meta=write_auth, structured_output=True)
    @_offload
    def start_codex_session(sandbox: str, terminal: str = "codex") -> dict[str, Any]:
        """Start Codex in a durable PTY after device login; use terminal read/write tools to interact with it."""
        _require_scope(_write_scope())
        handle = _sandbox_platform(sandbox).sandbox(_sandbox_name(sandbox))
        version = _prepare_codex(handle)
        auth_status = handle.run(["codex", "login", "status"], timeout_seconds=30)
        if not auth_status.ok:
            raise PermissionError("Codex is not authenticated; run start_codex_device_login first")
        status = handle.start_terminal(
            terminal,
            ["codex"],
            max_sessions=int(os.getenv("GVISOR_APP_MAX_TERMINALS", "4")),
        )
        time.sleep(0.5)
        return {**_terminal_payload(status, handle.read_terminal(terminal, lines=500)), "codex_version": version}

    @app.tool(title="Write workspace file", annotations=OVERWRITE, meta=write_auth, structured_output=True)
    @_offload
    def write_workspace_file(sandbox: str, path: str, content: str) -> dict[str, Any]:
        """Create or overwrite a UTF-8 artifact in the user's workspace. Never include credentials."""
        _require_scope(_write_scope())
        if len(content.encode()) > MAX_TEXT_BYTES:
            raise ValueError("content exceeds 1 MB")
        remote_path = _workspace_path(path)
        _sandbox_platform(sandbox).sandbox(_sandbox_name(sandbox)).put_text(remote_path, content)
        return {"path": remote_path, "bytes": len(content.encode())}

    @app.tool(title="Read workspace file", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def read_workspace_file(sandbox: str, path: str) -> dict[str, Any]:
        """Read a UTF-8 artifact from the user's persistent workspace."""
        _require_scope(_read_scope())
        return dashboard_workspace_text(sandbox, path)

    @app.tool(title="List object artifacts", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def list_object_artifacts(sandbox: str, prefix: str = "") -> dict[str, Any]:
        """List this sandbox's artifacts in tenant-scoped object storage."""
        _require_scope(_read_scope())
        bucket = os.environ["GVISOR_APP_S3_BUCKET"]
        base = _s3_prefix(sandbox)
        clean = _artifact_prefix(prefix)
        response = _s3_client().list_objects_v2(Bucket=bucket, Prefix=f"{base}/{clean}", MaxKeys=100)
        artifacts = [
            {"key": item["Key"].removeprefix(f"{base}/"), "bytes": item["Size"], "modified": item["LastModified"]}
            for item in response.get("Contents", [])
        ]
        return {"artifacts": artifacts, "truncated": response.get("IsTruncated", False)}

    @app.tool(title="Save workspace file to object storage", annotations=OVERWRITE, meta=write_auth, structured_output=False)
    @_offload
    def save_workspace_file_to_object_storage(
        sandbox: str, workspace_path: str, artifact_key: str
    ) -> CallToolResult:
        """Copy a bounded non-secret file to object storage and return it to the conversation.

        workspace_path may be relative to /workspace or an absolute /workspace path. The returned temporary,
        read-only file reference avoids requiring a second download tool call. Never copy credentials or tokens.
        """
        _require_scope(_write_scope())
        remote_path = _workspace_path(workspace_path)
        content = _sandbox_platform(sandbox).sandbox(_sandbox_name(sandbox)).get_bytes(remote_path)
        max_bytes = int(os.getenv("GVISOR_APP_MAX_S3_ARTIFACT_BYTES", "10000000"))
        if len(content) > max_bytes:
            raise ValueError(f"artifact exceeds configured {max_bytes}-byte limit")
        relative_key = _artifact_prefix(artifact_key)
        if not relative_key:
            raise ValueError("artifact_key must name an object")
        bucket = os.environ["GVISOR_APP_S3_BUCKET"]
        key = f"{_s3_prefix(sandbox)}/{relative_key}"
        content_type = _content_type(relative_key)
        client = _s3_client()
        client.put_object(
            Bucket=bucket,
            Key=key,
            Body=content,
            ContentType=content_type,
            **_put_encryption(),
        )
        expires_seconds = 900
        return _artifact_tool_result(
            sandbox=sandbox,
            artifact_key=relative_key,
            size=len(content),
            content_type=content_type,
            expires_seconds=expires_seconds,
        )

    @app.tool(
        title="Download workspace artifact",
        annotations=OVERWRITE,
        meta=write_auth,
        structured_output=False,
    )
    @_offload
    def download_workspace_artifact(
        sandbox: str,
        workspace_path: str,
        artifact_key: str = "",
        expires_seconds: int = 900,
    ) -> CallToolResult:
        """Return a workspace file as a downloadable file in one operation.

        Use this when the user asks to receive a generated file. workspace_path may be relative to /workspace or an
        absolute /workspace path. The file is copied to tenant-isolated object storage and exposed through a temporary,
        read-only reference; sandbox credentials and raw base64 are never returned.
        """
        _require_scope(_write_scope())
        if not 60 <= expires_seconds <= 3600:
            raise ValueError("expires_seconds must be between 60 and 3600")
        remote_path = _workspace_path(workspace_path)
        content = _sandbox_platform(sandbox).sandbox(_sandbox_name(sandbox)).get_bytes(remote_path)
        max_bytes = int(os.getenv("GVISOR_APP_MAX_S3_ARTIFACT_BYTES", "10000000"))
        if len(content) > max_bytes:
            raise ValueError(f"artifact exceeds configured {max_bytes}-byte limit")
        requested_key = artifact_key.strip() or PurePosixPath(remote_path).name
        relative_key = _artifact_prefix(requested_key)
        if not relative_key:
            raise ValueError("artifact_key must name an object")
        bucket = os.environ["GVISOR_APP_S3_BUCKET"]
        key = f"{_s3_prefix(sandbox)}/{relative_key}"
        content_type = _content_type(relative_key)
        client = _s3_client()
        client.put_object(
            Bucket=bucket,
            Key=key,
            Body=content,
            ContentType=content_type,
            **_put_encryption(),
        )
        return _artifact_tool_result(
            sandbox=sandbox,
            artifact_key=relative_key,
            size=len(content),
            content_type=content_type,
            expires_seconds=expires_seconds,
        )

    @app.tool(title="Write object text artifact", annotations=OVERWRITE, meta=write_auth, structured_output=True)
    @_offload
    def write_object_text_artifact(
        sandbox: str,
        artifact_key: str,
        content: str,
        content_type: str | None = None,
    ) -> CallToolResult:
        """Write non-secret UTF-8 text to tenant-scoped storage. Never include credentials or tokens."""
        _require_scope(_write_scope())
        encoded = content.encode("utf-8")
        if len(encoded) > MAX_TEXT_BYTES:
            raise ValueError("content exceeds 1 MB")
        relative_key = _artifact_prefix(artifact_key)
        if not relative_key:
            raise ValueError("artifact_key must name an object")
        media_type = _content_type(relative_key, content_type)
        bucket = os.environ["GVISOR_APP_S3_BUCKET"]
        _s3_client().put_object(
            Bucket=bucket,
            Key=f"{_s3_prefix(sandbox)}/{relative_key}",
            Body=encoded,
            ContentType=media_type,
            **_put_encryption(),
        )
        return {"artifact_key": relative_key, "bytes": len(encoded), "content_type": media_type}

    @app.tool(title="Read object text artifact", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def read_object_text_artifact(sandbox: str, artifact_key: str) -> dict[str, Any]:
        """Read a UTF-8 artifact from this user's server-enforced object directory."""
        _require_scope(_read_scope())
        relative_key = _artifact_prefix(artifact_key)
        if not relative_key:
            raise ValueError("artifact_key must name an object")
        bucket = os.environ["GVISOR_APP_S3_BUCKET"]
        key = f"{_s3_prefix(sandbox)}/{relative_key}"
        response = _s3_client().get_object(Bucket=bucket, Key=key)
        content = response["Body"].read(MAX_TEXT_BYTES + 1)
        if len(content) > MAX_TEXT_BYTES:
            raise ValueError("artifact exceeds 1 MB text-read limit")
        return {
            "artifact_key": relative_key,
            "content": content.decode("utf-8"),
            "bytes": len(content),
            "content_type": response.get("ContentType"),
        }

    @app.tool(title="Create private object URL", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def create_private_object_url(sandbox: str, artifact_key: str, expires_seconds: int = 900) -> dict[str, Any]:
        """Create an expiring private HTTPS URL for one tenant-scoped object.

        Use a self-contained HTML file for a private website preview; unsigned relative assets cannot be loaded by
        a single signed URL. Publish a static website when a site contains multiple files.
        """
        _require_scope(_read_scope())
        if not 60 <= expires_seconds <= 3600:
            raise ValueError("expires_seconds must be between 60 and 3600")
        relative_key = _artifact_prefix(artifact_key)
        if not relative_key:
            raise ValueError("artifact_key must name an object")
        bucket = os.environ["GVISOR_APP_S3_BUCKET"]
        key = f"{_s3_prefix(sandbox)}/{relative_key}"
        client = _s3_client()
        client.head_object(Bucket=bucket, Key=key)
        url = client.generate_presigned_url(
            "get_object",
            Params={"Bucket": bucket, "Key": key, "ResponseContentDisposition": "inline"},
            ExpiresIn=expires_seconds,
        )
        return {"artifact_key": relative_key, "url": url, "expires_seconds": expires_seconds, "private": True}

    @app.tool(title="Download object artifact", annotations=READ_ONLY, meta=read_auth, structured_output=False)
    @_offload
    def download_object_artifact(
        sandbox: str,
        artifact_key: str,
        expires_seconds: int = 900,
    ) -> dict[str, Any]:
        """Return one tenant-scoped object as an MCP file reference the conversation can download.

        Use this after list_object_artifacts or save_workspace_file_to_object_storage when the user asks to receive
        a generated file in the conversation. The reference grants temporary read-only access to exactly one object.
        """
        _require_scope(_read_scope())
        if not 60 <= expires_seconds <= 3600:
            raise ValueError("expires_seconds must be between 60 and 3600")
        relative_key = _artifact_prefix(artifact_key)
        if not relative_key:
            raise ValueError("artifact_key must name an object")
        bucket = os.environ["GVISOR_APP_S3_BUCKET"]
        key = f"{_s3_prefix(sandbox)}/{relative_key}"
        client = _s3_client()
        metadata = client.head_object(Bucket=bucket, Key=key)
        content_type = metadata.get("ContentType") or _content_type(relative_key)
        size = int(metadata.get("ContentLength", 0))
        return _artifact_tool_result(
            sandbox=sandbox,
            artifact_key=relative_key,
            size=size,
            content_type=content_type,
            expires_seconds=expires_seconds,
        )

    @app.tool(title="Publish static website", annotations=OPEN_WORLD_WRITE, meta=write_auth, structured_output=True)
    @_offload
    def publish_static_website(sandbox: str, source_prefix: str, site: str) -> dict[str, Any]:
        """Publish an object directory as an immutable public static website release.

        The source must contain index.html. Publishing copies only this tenant's bounded source directory to a
        separate private origin. Returned URLs always include index.html.
        """
        _require_scope(_write_scope())
        clean_prefix = _artifact_prefix(source_prefix).rstrip("/")
        if not clean_prefix:
            raise ValueError("source_prefix must name a directory")
        site_alias = _safe_alias(site)
        selected = _effective_plan()
        source_bucket = os.environ["GVISOR_APP_S3_BUCKET"]
        public_bucket = os.environ["GVISOR_APP_PUBLIC_SITE_BUCKET"]
        cloudfront_domain = os.environ["GVISOR_APP_CLOUDFRONT_DOMAIN"].strip().rstrip("/")
        source_base = f"{_s3_prefix(sandbox)}/{clean_prefix}/"
        client = _s3_client()
        site_root = f"sites/{_tenant_id()}/"
        existing_sites = client.list_objects_v2(
            Bucket=public_bucket,
            Prefix=site_root,
            Delimiter="/",
            MaxKeys=selected.published_sites + 1,
        ).get("CommonPrefixes", [])
        aliases = {item["Prefix"].removeprefix(site_root).rstrip("/") for item in existing_sites}
        if site_alias not in aliases and len(aliases) >= selected.published_sites:
            raise PermissionError(f"{selected.name} permits {selected.published_sites} published site(s)")
        max_objects = int(os.getenv("GVISOR_APP_MAX_SITE_OBJECTS", "200"))
        max_bytes = int(os.getenv("GVISOR_APP_MAX_SITE_BYTES", "50000000"))
        response = client.list_objects_v2(Bucket=source_bucket, Prefix=source_base, MaxKeys=max_objects + 1)
        objects = response.get("Contents", [])
        if response.get("IsTruncated") or len(objects) > max_objects:
            raise ValueError(f"site exceeds configured {max_objects}-object limit")
        total_bytes = sum(item["Size"] for item in objects)
        if total_bytes > max_bytes:
            raise ValueError(f"site exceeds configured {max_bytes}-byte limit")
        relative_objects = [(item, item["Key"].removeprefix(source_base)) for item in objects]
        if not any(relative == "index.html" for _, relative in relative_objects):
            raise ValueError("source_prefix must contain index.html")
        manifest = "\n".join(f"{relative}\0{item['ETag']}\0{item['Size']}" for item, relative in relative_objects)
        release = hashlib.sha256(manifest.encode()).hexdigest()[:16]
        destination_base = _public_site_prefix(site_alias, release)
        for item, relative in relative_objects:
            client.copy_object(
                Bucket=public_bucket,
                Key=f"{destination_base}/{relative}",
                CopySource={"Bucket": source_bucket, "Key": item["Key"]},
                ContentType=_content_type(relative),
                CacheControl="public,max-age=31536000,immutable",
                MetadataDirective="REPLACE",
                ServerSideEncryption="AES256",
            )
        url = f"https://{cloudfront_domain}/{destination_base}/index.html"
        return {
            "site": site_alias,
            "release": release,
            "url": url,
            "public": True,
            "objects": len(relative_objects),
            "bytes": total_bytes,
        }

    def cleanup_public_routes_for_sandbox(alias: str) -> None:
        if not public_apps_enabled():
            return
        store = _public_app_store()
        for item in store.list(_tenant_id()):
            if item.sandbox != alias:
                continue
            PublicAppResources.from_platform(_platform()).delete(item)
            store.delete(_tenant_id(), item.name)

    if public_apps_enabled():

        def app_hostname(name: str, public_id: str) -> str:
            suffix = os.getenv("GVISOR_APP_PUBLIC_APP_DOMAIN", "apps.vizpageai.com").strip(". ").lower()
            if not re.fullmatch(
                r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?(?:\.[a-z0-9](?:[-a-z0-9]*[a-z0-9])?)+",
                suffix,
            ):
                raise RuntimeError("GVISOR_APP_PUBLIC_APP_DOMAIN is invalid")
            return f"{name}-{public_id}.{suffix}"

        def remove_app_resources(item: PublicApp) -> None:
            PublicAppResources.from_platform(_platform()).delete(item)

        def wait_for_public_app_health(item: PublicApp) -> None:
            timeout = int(os.getenv("GVISOR_APP_PUBLIC_APP_HEALTH_TIMEOUT_SECONDS", "30"))
            if not 5 <= timeout <= 300:
                raise RuntimeError("public app health timeout must be between 5 and 300 seconds")
            deadline = time.monotonic() + timeout
            url = f"http://127.0.0.1:{item.port}{item.health_path}"
            command = (
                "set -eu; "
                f"url={shlex.quote(url)}; export url; "
                "if command -v python >/dev/null 2>&1; then "
                "python -c 'import os,urllib.request; "
                "r=urllib.request.urlopen(os.environ[\"url\"],timeout=5); "
                "raise SystemExit(0 if 200 <= r.status < 400 else 1)'; "
                "elif command -v node >/dev/null 2>&1; then "
                "node -e 'fetch(process.env.url).then(r=>process.exit(r.status>=200&&r.status<400?0:1))"
                ".catch(()=>process.exit(1))'; "
                "elif command -v curl >/dev/null 2>&1; then curl -fsS --max-time 5 \"$url\" >/dev/null; "
                "elif command -v wget >/dev/null 2>&1; then wget -q -T 5 -O /dev/null \"$url\"; "
                "else echo 'application image needs python, node, curl, or wget for health checks' >&2; exit 1; fi"
            )
            last_error = "health endpoint did not respond"
            while time.monotonic() < deadline:
                try:
                    success_marker = f"__PUBLIC_APP_HEALTH_{secrets.token_hex(16)}__"
                    output = _platform().sandbox(item.internal_sandbox).exec(
                        ["sh", "-c", f"if ( {command} ); then printf %s {shlex.quote(success_marker)}; fi"],
                        timeout_seconds=min(10, max(1, int(deadline - time.monotonic()))),
                    )
                    if success_marker in output:
                        return
                    last_error = output[-1000:] or "health endpoint returned a failure status"
                except (RuntimeError, TimeoutError) as exc:
                    last_error = str(exc)
                time.sleep(0.5)
            raise RuntimeError(f"public app failed its health check: {last_error}")

        @app.tool(title="List public sandbox apps", annotations=READ_ONLY, meta=read_auth, structured_output=True)
        @_offload
        def list_public_apps() -> dict[str, Any]:
            """List temporary previews and production copies owned by the authenticated user."""
            _require_scope(_read_scope())
            return {"apps": [item.public() for item in _public_app_store().list(_tenant_id())]}

        if previews_enabled():

            @app.tool(title="Expose sandbox app", annotations=OPEN_WORLD_WRITE, meta=write_auth, structured_output=True)
            @_offload
            def expose_sandbox_app(
                sandbox: str,
                port: int,
                app_name: str,
                health_path: str = "/",
                expires_seconds: int = 3600,
            ) -> dict[str, Any]:
                """Temporarily expose one port of a running sandbox through a random public HTTPS hostname."""
                _require_scope(_write_scope())
                alias = _assert_owned_sandbox(sandbox)
                name = safe_app_name(app_name)
                selected_port = safe_public_port(port)
                selected_health_path = safe_health_path(health_path)
                platform = _sandbox_platform(alias)
                status = platform.status(_sandbox_name(alias))
                if not status.ready:
                    raise RuntimeError("sandbox must be running and ready before it can be exposed")
                store = _public_app_store()
                try:
                    existing = store.get(_tenant_id(), name)
                except KeyError:
                    existing = None
                if existing is not None:
                    if existing.kind != "preview" or existing.sandbox != alias or existing.port != selected_port:
                        raise ValueError("app name is already used by another public app")
                    PublicAppResources.from_platform(platform).apply(existing)
                    wait_for_public_app_health(existing)
                    return existing.public()
                public_id = secrets.token_hex(8)
                item = PublicApp(
                    tenant_id=_tenant_id(),
                    name=name,
                    kind="preview",
                    sandbox=alias,
                    internal_sandbox=_sandbox_name(alias),
                    namespace=platform.namespace,
                    public_id=public_id,
                    port=selected_port,
                    health_path=selected_health_path,
                    hostname=app_hostname(name, public_id),
                    expires_at=preview_expiration(expires_seconds),
                )
                created = store.create(item)
                try:
                    PublicAppResources.from_platform(platform).apply(created)
                    wait_for_public_app_health(created)
                except Exception:
                    PublicAppResources.from_platform(platform).delete(created)
                    store.delete(_tenant_id(), name)
                    raise
                return created.public()

            @app.tool(title="Disable sandbox app exposure", annotations=DELETE, meta=write_auth, structured_output=True)
            @_offload
            def disable_sandbox_app(app_name: str) -> dict[str, Any]:
                """Remove a temporary public route without stopping or modifying the development sandbox."""
                _require_scope(_write_scope())
                item = _public_app_store().get(_tenant_id(), app_name)
                if item.kind != "preview":
                    raise ValueError("deployed applications must be removed with delete_deployed_app")
                remove_app_resources(item)
                _public_app_store().delete(_tenant_id(), item.name)
                return {"name": item.name, "disabled": True, "sandbox_deleted": False}

        if deployments_enabled():

            # Destructive: build_command runs in the source sandbox. Open-world: the app is public.
            @app.tool(
                title="Deploy sandbox app", annotations=OPEN_WORLD_DESTRUCTIVE, meta=write_auth, structured_output=True
            )
            @_offload
            def deploy_sandbox_app(
                source_sandbox: str,
                app_name: str,
                start_command: list[str],
                port: int,
                source_path: str = "/workspace",
                build_command: list[str] | None = None,
                build_path: str | None = None,
                health_path: str = "/",
                cpu: float = 0.1,
                always_on: bool = False,
                autoscale: bool = False,
                max_replicas: int = 3,
            ) -> dict[str, Any]:
                """Publish an app from a sandbox as a production copy on a public URL that anyone can open.

                Size: cpu is the vCPU reserved and billed per copy: 0.1 (default, 256 MiB), 0.25 (512 MiB),
                0.5 (1 GiB) or 1 (2 GiB) on every plan; 2, 4, 8 or 16 (2 GiB per vCPU) on the Advanced plan
                only. Copies under 1 vCPU may burst to 1 vCPU / 2 GiB when spare capacity allows, at no extra
                charge. Copies are billed per second at the reserved vCPU rate only while running.

                By default the app sleeps after 15 minutes without requests and wakes on the next request
                (the first request waits a few seconds). Set always_on=true to keep one copy running. Set
                autoscale=true to add copies under CPU load, up to max_replicas. Change these later with
                configure_deployed_app.

                Optionally runs build_command in the source sandbox first (it can change files there), packages
                source_path, and starts the app in a separate restricted sandbox. Remove the public deployment with
                delete_deployed_app. build_command runs from build_path, which defaults to source_path. Set build_path=/workspace when a
                build creates source_path as its output directory. Each production replica downloads the immutable
                release from tenant-isolated object storage into its disposable /workspace.
                """
                _require_scope(_write_scope())
                source_alias = _assert_owned_sandbox(source_sandbox)
                name = safe_app_name(app_name)
                selected_port = safe_public_port(port)
                selected_health_path = safe_health_path(health_path)
                selected_source_path = safe_source_path(source_path)
                selected_build_path = safe_source_path(build_path or source_path)
                if not start_command or len(start_command) > 32:
                    raise ValueError("start_command must contain 1-32 arguments")
                if any(not value or len(value) > 4096 or "\x00" in value for value in start_command):
                    raise ValueError("start_command contains an invalid argument")
                if build_command is not None and (
                    not build_command
                    or len(build_command) > 32
                    or any(not value or len(value) > 4096 or "\x00" in value for value in build_command)
                ):
                    raise ValueError("build_command must contain 1-32 valid arguments")
                size_key = authorize_app_size(cpu, _effective_plan(_tenant_record()).name)
                app_size = APP_SIZES[size_key]
                replica_ceiling = _public_app_replica_ceiling()
                if autoscale and not 2 <= int(max_replicas) <= replica_ceiling:
                    raise ValueError(f"max_replicas must be between 2 and {replica_ceiling} when autoscale is on")
                store = _public_app_store()
                try:
                    store.get(_tenant_id(), name)
                except KeyError:
                    pass
                else:
                    raise ValueError("app name is already deployed")

                source_platform = _sandbox_platform(source_alias)
                source_internal = _sandbox_name(source_alias)
                source_status = source_platform.status(source_internal)
                if not source_status.ready:
                    raise RuntimeError("source sandbox must be running and ready")
                source_spec = source_platform.sandbox_spec(source_internal)
                if source_spec.labels.get("gvisor-sandbox/startup-class") == "instant":
                    raise ValueError("production deployment requires a durable development sandbox")
                if source_spec.gpu is not None:
                    raise ValueError("GPU application deployment is not enabled in the initial public-app module")
                target_record = _ensure_tenant_resources(provision_default_storage=False)
                _require_tenant_pod_capacity(_platform(), pods=1)
                source_handle = source_platform.sandbox(source_internal)
                if build_command:
                    build = source_handle.run(
                        _command_in_workspace(selected_build_path, build_command),
                        timeout_seconds=1800,
                    )
                    if not build.ok:
                        raise RuntimeError(f"application build failed: {build.output[-4000:]}")

                maximum = int(os.getenv("GVISOR_APP_PUBLIC_APP_RELEASE_MAX_BYTES", "52428800"))
                maximum_files = int(os.getenv("GVISOR_APP_PUBLIC_APP_RELEASE_MAX_FILES", "10000"))
                archive_path = f"/tmp/gvisor-app-{secrets.token_hex(8)}.tar.gz"
                excludes = (
                    "--exclude=.git --exclude=.env --exclude=.env.* --exclude=.aws "
                    "--exclude=.ssh --exclude=.codex/auth.json --exclude=.claude.json "
                    "--exclude=node_modules/.cache --exclude=__pycache__"
                )
                package = source_handle.run(
                    [
                        "sh",
                        "-c",
                        (
                            f"set -eu; test -d {shlex.quote(selected_source_path)}; "
                            f"tar --one-file-system -C {shlex.quote(selected_source_path)} {excludes} "
                            f"-czf {shlex.quote(archive_path)} .; "
                            f"size=$(wc -c < {shlex.quote(archive_path)}); "
                            f'[ "$size" -le {maximum} ]'
                        ),
                    ],
                    timeout_seconds=1800,
                )
                if not package.ok:
                    source_handle.run(["rm", "-f", archive_path], timeout_seconds=30)
                    raise RuntimeError("application release packaging failed or exceeded the configured limit")
                try:
                    archive = source_handle.get_bytes(archive_path, timeout_seconds=600)
                finally:
                    source_handle.run(["rm", "-f", archive_path], timeout_seconds=30)
                validate_release_archive(archive, maximum_bytes=maximum, maximum_files=maximum_files)
                release = hashlib.sha256(archive).hexdigest()
                release_key = f"{_user_s3_prefix()}/apps/{name}/releases/{release}.tar.gz"
                _s3_client().put_object(
                    Bucket=os.environ["GVISOR_APP_S3_BUCKET"],
                    Key=release_key,
                    Body=archive,
                    ContentType="application/gzip",
                    Metadata={"sha256": release, "source-sandbox": source_alias},
                    **_put_encryption(),
                )

                public_id = secrets.token_hex(8)
                production_alias = f"app-{public_id[:12]}"
                production_internal = _sandbox_name(production_alias)
                record = _tenant_record()
                selected = _authorize_sandbox_creation(record, production_alias, instant=False, gpu=False)
                workspace_gib = int(os.getenv("GVISOR_APP_PUBLIC_APP_WORKSPACE_GIB", "4"))
                if not 1 <= workspace_gib <= 20:
                    raise RuntimeError("production application workspace must be between 1 and 20 GiB")
                production_start_command = _production_start_command(selected_source_path, start_command)
                encoded_start_command = base64.b64encode(
                    f"exec {shlex.join(production_start_command)}".encode()
                ).decode()
                production_spec = SandboxSpec(
                    image=source_spec.image,
                    security_profile=SecurityProfile.RESTRICTED,
                    env={
                        **_sandbox_s3_env(production_alias),
                        **_database_environment(_ensure_tenant_resources()),
                        "PORT": str(selected_port),
                        "VIZPAGE_APP_NAME": name,
                        "VIZPAGE_APP_RELEASE": release,
                        "VIZPAGE_APP_RELEASE_PATH": f"apps/{name}/releases/{release}.tar.gz",
                        "VIZPAGE_APP_RELEASE_SHA256": release,
                        "VIZPAGE_APP_START_COMMAND_B64": encoded_start_command,
                        "VIZPAGE_APP_HEALTH_PORT": str(selected_port),
                        "VIZPAGE_APP_HEALTH_PATH": selected_health_path,
                    },
                    database_proxy=_database_proxy(target_record),
                    ephemeral_workspace=EphemeralWorkspace(size_gib=workspace_gib),
                    resources=ComputeResources(
                        cpu=app_size.cpu,
                        memory=app_size.memory,
                        ephemeral_storage=f"{workspace_gib + 1}Gi",
                        burst_cpu=app_size.burst_cpu,
                        burst_memory=app_size.burst_memory,
                    ),
                    node_selector=dict(source_spec.node_selector),
                    labels={
                        **_sandbox_labels(),
                        **_billing_labels(selected, app_rate_microusd_hour(size_key)),
                        "gvisor-sandbox/startup-class": "application",
                        "gvisor-sandbox/storage": "ephemeral",
                        "gvisor-sandbox/public-app": public_id,
                        "gvisor-sandbox/public-app-kind": "deployment",
                        "gvisor-sandbox/public-app-replicas": "1",
                    },
                    ttl_seconds=_plan_ttl(selected, int(os.getenv("GVISOR_APP_SANDBOX_TTL", "86400"))),
                )
                platform = _platform()
                reservation_token = secrets.token_hex(16)
                reservation_lease = int(os.getenv("GVISOR_APP_PUBLIC_APP_DEPLOYMENT_LEASE_SECONDS", "900"))
                if not store.reserve_deployment(
                    _tenant_id(),
                    name,
                    reservation_token,
                    lease_seconds=reservation_lease,
                ):
                    duplicate_wait = int(os.getenv("GVISOR_APP_PUBLIC_APP_DUPLICATE_WAIT_SECONDS", "660"))
                    return store.wait_for_deployment(
                        _tenant_id(),
                        name,
                        timeout_seconds=duplicate_wait,
                    ).public()
                created_sandbox = False
                created_record = False
                created_resources = False
                item = PublicApp(
                    tenant_id=_tenant_id(),
                    name=name,
                    kind="deployment",
                    sandbox=production_alias,
                    internal_sandbox=production_internal,
                    namespace=platform.namespace,
                    public_id=public_id,
                    port=selected_port,
                    health_path=selected_health_path,
                    hostname=app_hostname(name, public_id),
                    source_sandbox=source_alias,
                    release_key=release_key,
                    start_command=production_start_command,
                    storage=None,
                    replicas=1,
                    size=size_key,
                    always_on=bool(always_on),
                    autoscale=bool(autoscale),
                    min_replicas=1,
                    max_replicas=int(max_replicas) if autoscale else 1,
                )
                try:
                    # A previous owner can finish between the initial name check
                    # and this reservation acquisition. Treat this request as an
                    # idempotent retry rather than launching duplicate compute.
                    try:
                        return store.get(_tenant_id(), name).public()
                    except KeyError:
                        pass
                    platform.create_replicated(
                        production_internal,
                        production_spec,
                        replicas=1,
                        wait=True,
                        timeout_seconds=600,
                    )
                    created_sandbox = True
                    # Do not publish a ready app record until both its route and
                    # application health check are ready. Concurrent callers wait
                    # on the reservation instead of observing a half-ready app.
                    created_resources = True
                    PublicAppResources.from_platform(platform).apply(item)
                    wait_for_public_app_health(item)
                    stored = store.create(item)
                    created_record = True
                    return stored.public()
                except Exception:
                    if created_resources:
                        remove_app_resources(item)
                    if created_record:
                        store.delete(_tenant_id(), name)
                    if created_sandbox:
                        platform.delete(production_internal, delete_storage=False)
                    raise
                finally:
                    store.release_deployment(_tenant_id(), name, reservation_token)

            if scaling_enabled():

                @app.tool(
                    title="Scale deployed app",
                    annotations=OPEN_WORLD_WRITE,
                    meta=write_auth,
                    structured_output=True,
                )
                @_offload
                def scale_deployed_app(app_name: str, replicas: int) -> dict[str, Any]:
                    """Set the number of identical EBS-free production replicas serving an application."""
                    _require_scope(_write_scope())
                    item = _public_app_store().get(_tenant_id(), app_name)
                    if item.kind != "deployment":
                        raise ValueError("temporary sandbox previews cannot be scaled")
                    maximum = _public_app_replica_ceiling()
                    desired = int(replicas)
                    if not 1 <= desired <= maximum:
                        raise ValueError(f"replicas must be between 1 and {maximum}")

                    record = _tenant_record()
                    selected = _effective_plan(record)
                    if billing_enabled():
                        _billing_store().require_credit(record)
                    other_replicas = sum(
                        max(0, public_app.replicas - 1)
                        for public_app in _public_app_store().list(_tenant_id())
                        if public_app.kind == "deployment" and public_app.name != item.name
                    )
                    active_slots = _active_sandbox_count(exclude_alias=item.sandbox) + other_replicas
                    if active_slots + desired > selected.concurrent_sandboxes:
                        raise PermissionError(
                            f"{selected.name} permits {selected.concurrent_sandboxes} concurrent compute replicas"
                        )

                    store = _public_app_store()
                    updated = store.update_replicas(
                        _tenant_id(),
                        item.name,
                        desired,
                        expected_replicas=item.replicas,
                    )
                    platform = _platform()
                    if updated.routed:
                        # A fixed count replaces autoscaling; sleeping still follows always_on.
                        updated = store.update_settings(
                            _tenant_id(),
                            item.name,
                            always_on=updated.always_on,
                            autoscale=False,
                            min_replicas=desired,
                            max_replicas=desired,
                            replicas=desired,
                        )
                        PublicAppResources.from_platform(platform).apply(updated)
                        _clear_app_pause(platform, item.internal_sandbox)
                    try:
                        platform.scale_replicated(item.internal_sandbox, desired, wait=True, timeout_seconds=600)
                    except Exception:
                        try:
                            store.update_replicas(
                                _tenant_id(),
                                item.name,
                                item.replicas,
                                expected_replicas=desired,
                            )
                        except Exception:
                            LOGGER.exception("failed to roll back application desired replica count")
                        raise
                    return updated.public()

            if scaling_enabled():

                @app.tool(
                    title="Configure deployed app",
                    annotations=OPEN_WORLD_WRITE,
                    meta=write_auth,
                    structured_output=True,
                )
                @_offload
                def configure_deployed_app(
                    app_name: str,
                    always_on: bool | None = None,
                    autoscale: bool | None = None,
                    min_replicas: int | None = None,
                    max_replicas: int | None = None,
                ) -> dict[str, Any]:
                    """Change whether a deployed app sleeps when idle and whether it autoscales.

                    always_on=false (the default for new apps) lets the app sleep after 15 minutes without
                    requests and wake on the next one; always_on=true keeps min_replicas copies running.
                    autoscale=true adds copies under CPU load between min_replicas and max_replicas.
                    Omitted settings keep their current values. To change the vCPU size, redeploy the app.
                    """
                    _require_scope(_write_scope())
                    store = _public_app_store()
                    item = store.get(_tenant_id(), app_name)
                    if item.kind != "deployment":
                        raise ValueError("temporary sandbox previews cannot be configured")
                    if not item.routed:
                        raise ValueError("this app was published before sleep and autoscale settings; redeploy it first")
                    new_always_on = item.always_on if always_on is None else bool(always_on)
                    new_autoscale = item.autoscale if autoscale is None else bool(autoscale)
                    new_min = int(min_replicas) if min_replicas is not None else item.min_replicas
                    ceiling = _public_app_replica_ceiling()
                    if new_autoscale:
                        default_max = item.max_replicas if item.autoscale else max(3, new_min + 1)
                        new_max = int(max_replicas) if max_replicas is not None else default_max
                        if not 1 <= new_min < new_max <= ceiling:
                            raise ValueError(
                                f"autoscale needs 1 <= min_replicas < max_replicas <= {ceiling}"
                            )
                        fixed = new_min
                    else:
                        if max_replicas is not None:
                            raise ValueError("max_replicas applies only when autoscale is on")
                        fixed = new_min if min_replicas is not None else (item.replicas if not item.autoscale else item.min_replicas)
                        if not 1 <= fixed <= ceiling:
                            raise ValueError(f"min_replicas must be between 1 and {ceiling}")
                        new_min = new_max = fixed

                    record = _tenant_record()
                    selected = _effective_plan(record)
                    if billing_enabled():
                        _billing_store().require_credit(record)
                    other_replicas = sum(
                        max(0, public_app.replicas - 1)
                        for public_app in store.list(_tenant_id())
                        if public_app.kind == "deployment" and public_app.name != item.name
                    )
                    active_slots = _active_sandbox_count(exclude_alias=item.sandbox) + other_replicas
                    if active_slots + new_max > selected.concurrent_sandboxes:
                        raise PermissionError(
                            f"{selected.name} permits {selected.concurrent_sandboxes} concurrent compute replicas"
                        )

                    updated = store.update_settings(
                        _tenant_id(),
                        item.name,
                        always_on=new_always_on,
                        autoscale=new_autoscale,
                        min_replicas=new_min,
                        max_replicas=new_max,
                        replicas=fixed,
                    )
                    platform = _platform()
                    PublicAppResources.from_platform(platform).apply(updated)
                    _clear_app_pause(platform, item.internal_sandbox)
                    scale = platform._apps_api().read_namespaced_deployment_scale(
                        item.internal_sandbox, platform.namespace
                    )
                    current = int(scale.spec.replicas or 0)
                    # Running copies move to the new fixed count; a sleeping app stays
                    # asleep unless it must now be always on.
                    if (current > 0 and not new_autoscale and current != fixed) or (current == 0 and new_always_on):
                        platform.scale_replicated(item.internal_sandbox, fixed, wait=False)
                    return updated.public()

            @app.tool(title="Delete deployed app", annotations=DELETE, meta=write_auth, structured_output=True)
            @_offload
            def delete_deployed_app(app_name: str) -> dict[str, Any]:
                """Delete a production copy and its private route without modifying the development sandbox."""
                _require_scope(_write_scope())
                item = _public_app_store().get(_tenant_id(), app_name)
                if item.kind != "deployment":
                    raise ValueError("temporary previews must be removed with disable_sandbox_app")
                remove_app_resources(item)
                platform = _platform()
                try:
                    platform.delete(item.internal_sandbox, delete_storage=False)
                except Exception as exc:
                    if getattr(exc, "status", None) != 404:
                        raise
                persistent_volume_deleted = False
                if item.storage:
                    try:
                        volume = _existing_user_storage(item.storage)
                        platform._core_api().delete_namespaced_persistent_volume_claim(
                            volume.pvc_name, platform.namespace
                        )
                        persistent_volume_deleted = True
                    except Exception as exc:
                        if getattr(exc, "status", None) != 404:
                            raise
                _public_app_store().delete(_tenant_id(), item.name)
                return {
                    "name": item.name,
                    "deleted": True,
                    "development_sandbox_deleted": False,
                    "release_retained": True,
                    "persistent_volume_deleted": persistent_volume_deleted,
                }

    @app.tool(title="Delete sandbox", annotations=DELETE, meta=write_auth, structured_output=True)
    @_offload
    def delete_sandbox(sandbox: str) -> dict[str, Any]:
        """Delete sandbox compute. Instant workspace data is discarded with its Pod."""
        _require_scope(_write_scope())
        alias = _safe_alias(sandbox)
        platform = _sandbox_platform(alias)
        internal_name = _sandbox_name(alias)
        spec = platform.sandbox_spec(internal_name)
        cleanup_public_routes_for_sandbox(alias)
        platform.delete(internal_name, delete_storage=False)
        if platform.namespace == os.getenv("GVISOR_APP_NEUTRAL_POOL_NAMESPACE", NEUTRAL_POOL_NAMESPACE_DEFAULT):
            _release_neutral_quota(alias, spec.labels.get("gvisor-sandbox/quota-slot"))
        return {"sandbox": alias, "compute_deleted": True, "storage_deleted": False}

    @app.tool(title="Delete sandbox and retain storage", annotations=DELETE, meta=write_auth, structured_output=True)
    @_offload
    def delete_sandbox_keep_storage(sandbox: str, confirm_sandbox: str) -> dict[str, Any]:
        """Delete sandbox compute after confirmation while retaining independently managed persistent and object storage.

        Sandboxes can share named tenant storage, including the default workspace. Delete non-default storage only
        with delete_persistent_storage after all sandbox references have been removed. Default storage is never deleted.
        """
        _require_scope(_write_scope())
        alias = _safe_alias(sandbox)
        if confirm_sandbox != alias:
            raise ValueError("confirm_sandbox must exactly match sandbox")
        platform = _sandbox_platform(alias)
        internal_name = _sandbox_name(alias)
        spec = platform.sandbox_spec(internal_name)
        cleanup_public_routes_for_sandbox(alias)
        platform.delete(internal_name, delete_storage=False)
        if platform.namespace == os.getenv("GVISOR_APP_NEUTRAL_POOL_NAMESPACE", NEUTRAL_POOL_NAMESPACE_DEFAULT):
            _release_neutral_quota(alias, spec.labels.get("gvisor-sandbox/quota-slot"))
        return {
            "sandbox": alias,
            "compute_deleted": True,
            "persistent_storage_deleted": False,
            "storage_retained": True,
            "object_storage_deleted": False,
        }

    if os.getenv("GVISOR_APP_MCP_PUBLICATION_MODE", "true").lower() in {"1", "true", "yes"}:
        for tool_name in PUBLIC_PLUGIN_EXCLUDED_TOOLS:
            app.remove_tool(tool_name)

    # Claude's directory reads the listing name from annotations.title, not the tool-level title.
    for tool in app._tool_manager.list_tools():
        if tool.title and tool.annotations is not None and not tool.annotations.title:
            tool.annotations = tool.annotations.model_copy(update={"title": tool.title})

    _bootstrap_neutral_pool()
    _start_neutral_pool_reconciler()
    _start_legacy_gateway_reaper()
    return app


def main() -> None:
    app = create_app()
    _start_billing_meter()
    if previews_enabled():

        def reap_public_app_previews() -> None:
            interval = max(
                30, int(os.getenv("GVISOR_APP_PUBLIC_APP_REAPER_SECONDS", "60"))
            )
            while True:
                time.sleep(interval)
                try:
                    store = _public_app_store()
                    now = int(time.time())
                    for item in store.expired(now):
                        if not store.claim_expired(item, now):
                            continue
                        platform = SandboxPlatform(namespace=item.namespace)
                        PublicAppResources.from_platform(platform).delete(item)
                        store.delete(item.tenant_id, item.name)
                except Exception:
                    LOGGER.exception("public app preview reaper failed")

        threading.Thread(
            target=reap_public_app_previews,
            name="public-app-preview-reaper",
            daemon=True,
        ).start()
    if os.getenv("GVISOR_APP_AUTOMATION_WORKER_ENABLED", "false").lower() == "true":
        from .automation_worker import main as automation_worker_main

        threading.Thread(
            target=automation_worker_main,
            name="sandbox-automation-worker",
            daemon=True,
        ).start()
    app.run(transport="streamable-http")


if __name__ == "__main__":
    main()
