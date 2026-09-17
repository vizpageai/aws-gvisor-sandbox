from __future__ import annotations

import base64
import builtins
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter  # type: ignore[import-untyped]

AutomationKind = Literal["SandboxSchedule", "SandboxController", "SandboxJob"]
Action = Literal["exec", "start", "stop"]
StartupPolicy = Literal["require-running", "start-if-stopped"]
ShutdownPolicy = Literal["leave-running", "stop-after-run"]
NAME_RE = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,62}[a-z0-9])?")
ALLOWED_CAPABILITIES = frozenset(
    {
        "schedule.create",
        "schedule.read",
        "schedule.update",
        "schedule.delete",
        "run.read",
        "run.cancel",
    }
)


def safe_name(value: str, field: str = "name") -> str:
    normalized = value.strip().lower()
    if not NAME_RE.fullmatch(normalized):
        raise ValueError(f"{field} must be 1-64 lowercase letters, numbers, or hyphens")
    return normalized


def validate_argv(argv: list[str]) -> list[str]:
    if not argv or len(argv) > 128 or any(not isinstance(arg, str) or len(arg) > 8192 for arg in argv):
        raise ValueError("command must contain 1-128 bounded string arguments")
    if sum(len(arg.encode()) for arg in argv) > 64 * 1024:
        raise ValueError("command exceeds 64 KiB")
    return argv


def next_cron_time(expression: str, timezone_name: str, after: int | None = None) -> int:
    if len(expression) > 128 or not croniter.is_valid(expression):
        raise ValueError("schedule must be a valid five-field cron expression")
    try:
        zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError("timezone must be an IANA timezone name") from exc
    base = datetime.fromtimestamp(after or int(time.time()), tz=timezone.utc).astimezone(zone)
    return int(croniter(expression, base).get_next(datetime).timestamp())


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def _b64decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def issue_capability_token(
    secret: bytes,
    *,
    tenant_id: str,
    sandbox: str,
    capabilities: list[str],
    expires_seconds: int,
) -> str:
    requested = set(capabilities)
    if not requested or not requested <= ALLOWED_CAPABILITIES:
        raise ValueError("one or more capabilities are not allowed")
    if not 60 <= expires_seconds <= 3600:
        raise ValueError("capability token lifetime must be between 60 and 3600 seconds")
    now = int(time.time())
    payload = {
        "v": 1,
        "sub": f"sandbox:{sandbox}",
        "tenant": tenant_id,
        "sandbox": sandbox,
        "cap": sorted(requested),
        "iat": now,
        "exp": now + expires_seconds,
        "jti": secrets.token_hex(16),
    }
    encoded = _b64encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    signature = _b64encode(hmac.new(secret, f"cap-v1.{encoded}".encode(), hashlib.sha256).digest())
    return f"cap-v1.{encoded}.{signature}"


def verify_capability_token(secret: bytes, token: str, capability: str) -> dict[str, Any]:
    try:
        prefix, encoded, signature = token.split(".")
        expected = _b64encode(hmac.new(secret, f"{prefix}.{encoded}".encode(), hashlib.sha256).digest())
        if prefix != "cap-v1" or not hmac.compare_digest(signature, expected):
            raise ValueError
        payload = json.loads(_b64decode(encoded))
        if payload.get("v") != 1 or int(payload["exp"]) < int(time.time()):
            raise ValueError
        if capability not in payload.get("cap", []):
            raise PermissionError(f"capability {capability!r} is required")
        safe_name(str(payload["sandbox"]), "sandbox")
        if not re.fullmatch(r"[0-9a-f]{16}|[0-9a-f]{24}", str(payload["tenant"])):
            raise ValueError
        return payload
    except PermissionError:
        raise
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise PermissionError("invalid or expired sandbox capability token") from exc


def dispatch_partition(tenant_id: str, shards: int = 16) -> str:
    return f"due-{int(hashlib.sha256(tenant_id.encode()).hexdigest()[:8], 16) % shards:02d}"


@dataclass(frozen=True)
class Automation:
    tenant_id: str
    name: str
    kind: AutomationKind
    sandbox: str
    action: Action
    command: list[str]
    enabled: bool
    schedule: str | None
    timezone: str
    interval_seconds: int | None
    timeout_seconds: int
    startup_policy: StartupPolicy
    shutdown_policy: ShutdownPolicy
    startup_timeout_seconds: int
    max_attempts: int
    retry_backoff_seconds: int
    job_status: str | None
    next_run: int
    version: int

    def public(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "apiVersion": "sandbox.vizpageai.com/v1alpha1",
            "kind": self.kind,
            "metadata": {"name": self.name, "version": self.version},
            "spec": {
                "sandbox": self.sandbox,
                "action": self.action,
                "enabled": self.enabled,
                "timeoutSeconds": self.timeout_seconds,
            },
            "status": {"nextRunAt": datetime.fromtimestamp(self.next_run, timezone.utc).isoformat()},
        }
        if self.kind == "SandboxJob":
            result["status"]["phase"] = self.job_status or "queued"
        if self.command:
            result["spec"]["command"] = self.command
        if self.kind == "SandboxSchedule":
            result["spec"].update(
                {
                    "schedule": self.schedule,
                    "timezone": self.timezone,
                    "startupPolicy": self.startup_policy,
                    "shutdownPolicy": self.shutdown_policy,
                    "startupTimeoutSeconds": self.startup_timeout_seconds,
                    "maxAttempts": self.max_attempts,
                    "retryBackoffSeconds": self.retry_backoff_seconds,
                }
            )
        elif self.kind == "SandboxController":
            result["spec"]["reconcileEverySeconds"] = self.interval_seconds
        else:
            result["spec"].update(
                {
                    "startupPolicy": self.startup_policy,
                    "shutdownPolicy": self.shutdown_policy,
                    "startupTimeoutSeconds": self.startup_timeout_seconds,
                    "maxAttempts": self.max_attempts,
                    "retryBackoffSeconds": self.retry_backoff_seconds,
                }
            )
        return result


class ControlPlaneStore:
    """Tenant-keyed desired state with a sharded due-time index and conditional leases."""

    def __init__(self, table: Any, transaction_client: Any | None = None) -> None:
        self.table = table
        # DynamoDB resources install a high-level serializer on their attached
        # client. Re-serializing TransactWriteItems values turns numeric
        # expression operands into maps and breaks quota arithmetic.
        self.transaction_client = transaction_client or table.meta.client

    @classmethod
    def from_environment(cls) -> ControlPlaneStore:
        import boto3

        name = os.environ["GVISOR_APP_AUTOMATION_TABLE"]
        region = os.getenv("AWS_REGION", "us-east-1")
        table = boto3.resource("dynamodb", region_name=region).Table(name)
        return cls(table, boto3.client("dynamodb", region_name=region))

    def put(
        self,
        automation: Automation,
        *,
        create_only: bool = True,
        max_count: int | None = None,
    ) -> Automation:
        now = datetime.now(timezone.utc).isoformat()
        job = automation.kind == "SandboxJob"
        item = {
            "tenant_id": automation.tenant_id,
            "resource_key": f"{'JOB' if job else 'AUTOMATION'}#{automation.name}",
            "resource_type": "job" if job else "automation",
            "name": automation.name,
            "kind": automation.kind,
            "sandbox": automation.sandbox,
            "action": automation.action,
            "command": automation.command,
            "enabled": automation.enabled,
            "schedule": automation.schedule or "",
            "timezone": automation.timezone,
            "interval_seconds": automation.interval_seconds or 0,
            "timeout_seconds": automation.timeout_seconds,
            "startup_policy": automation.startup_policy,
            "shutdown_policy": automation.shutdown_policy,
            "startup_timeout_seconds": automation.startup_timeout_seconds,
            "max_attempts": automation.max_attempts,
            "retry_backoff_seconds": automation.retry_backoff_seconds,
            "next_run": automation.next_run,
            "dispatch_partition": dispatch_partition(automation.tenant_id),
            "version": automation.version,
            "created_at": now,
            "updated_at": now,
        }
        if job:
            item["job_status"] = "queued"
            item["expires_at"] = int(time.time()) + int(os.getenv("GVISOR_APP_JOB_RETENTION_SECONDS", "2592000"))
        if max_count is not None:
            self._transact_create(item, max_count)
        else:
            kwargs: dict[str, Any] = {"Item": item}
            if create_only:
                kwargs["ConditionExpression"] = "attribute_not_exists(resource_key)"
            self.table.put_item(**kwargs)
        return automation

    def _transact_create(self, item: dict[str, Any], max_count: int) -> None:
        from boto3.dynamodb.types import TypeSerializer
        from botocore.exceptions import ClientError

        serializer = TypeSerializer()
        encode = lambda value: serializer.serialize(value)  # noqa: E731
        try:
            self.transaction_client.transact_write_items(
                TransactItems=[
                    {
                        "Update": {
                            "TableName": self.table.name,
                            "Key": {
                                "tenant_id": encode(item["tenant_id"]),
                                "resource_key": encode("META#quota"),
                            },
                            "UpdateExpression": "SET automation_count=if_not_exists(automation_count,:zero)+:one",
                            "ConditionExpression": (
                                "attribute_not_exists(automation_count) OR automation_count < :maximum"
                            ),
                            "ExpressionAttributeValues": {
                                ":zero": encode(0),
                                ":one": encode(1),
                                ":maximum": encode(max_count),
                            },
                        }
                    },
                    {
                        "Put": {
                            "TableName": self.table.name,
                            "Item": {key: encode(value) for key, value in item.items()},
                            "ConditionExpression": "attribute_not_exists(resource_key)",
                        }
                    },
                ]
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "TransactionCanceledException":
                raise PermissionError("automation quota reached or resource name already exists") from exc
            raise

    def get(self, tenant_id: str, name: str) -> Automation:
        item = self.table.get_item(
            Key={"tenant_id": tenant_id, "resource_key": f"AUTOMATION#{safe_name(name)}"},
            ConsistentRead=True,
        ).get("Item")
        if not item:
            raise KeyError(f"automation {name!r} does not exist")
        return self._automation(item)

    def list(self, tenant_id: str) -> builtins.list[Automation]:
        response = self.table.query(
            KeyConditionExpression="tenant_id = :tenant AND begins_with(resource_key, :prefix)",
            ExpressionAttributeValues={":tenant": tenant_id, ":prefix": "AUTOMATION#"},
            ConsistentRead=True,
        )
        return [self._automation(item) for item in response.get("Items", [])]

    def set_enabled(self, tenant_id: str, name: str, enabled: bool) -> Automation:
        current = self.get(tenant_id, name)
        next_run = self._next(current, int(time.time()))
        update = "SET enabled=:enabled, next_run=:next, version=:version, updated_at=:now"
        values: dict[str, Any] = {
            ":enabled": enabled,
            ":next": next_run,
            ":version": current.version + 1,
            ":previous": current.version,
            ":now": datetime.now(timezone.utc).isoformat(),
        }
        if enabled:
            update += ", dispatch_partition=:partition"
            values[":partition"] = dispatch_partition(tenant_id)
        else:
            update += " REMOVE dispatch_partition"
        self.table.update_item(
            Key={"tenant_id": tenant_id, "resource_key": f"AUTOMATION#{current.name}"},
            UpdateExpression=update,
            ConditionExpression="version=:previous",
            ExpressionAttributeValues=values,
        )
        return self.get(tenant_id, name)

    def delete(self, tenant_id: str, name: str) -> None:
        from boto3.dynamodb.types import TypeSerializer

        serializer = TypeSerializer()
        encode = lambda value: serializer.serialize(value)  # noqa: E731
        self.transaction_client.transact_write_items(
            TransactItems=[
                {
                    "Delete": {
                        "TableName": self.table.name,
                        "Key": {
                            "tenant_id": encode(tenant_id),
                            "resource_key": encode(f"AUTOMATION#{safe_name(name)}"),
                        },
                        "ConditionExpression": "attribute_exists(resource_key)",
                    }
                },
                {
                    "Update": {
                        "TableName": self.table.name,
                        "Key": {"tenant_id": encode(tenant_id), "resource_key": encode("META#quota")},
                        "UpdateExpression": "ADD automation_count :minus_one",
                        "ConditionExpression": "automation_count > :zero",
                        "ExpressionAttributeValues": {":minus_one": encode(-1), ":zero": encode(0)},
                    }
                },
            ]
        )

    def due(self, now: int, *, shards: int = 16, limit: int = 25) -> builtins.list[dict[str, Any]]:
        items: builtins.list[dict[str, Any]] = []
        for shard in range(shards):
            response = self.table.query(
                IndexName="due-index",
                KeyConditionExpression="dispatch_partition = :partition AND next_run <= :now",
                FilterExpression="enabled = :enabled AND (resource_type = :automation OR resource_type = :job)",
                ExpressionAttributeValues={
                    ":partition": f"due-{shard:02d}",
                    ":now": now,
                    ":enabled": True,
                    ":automation": "automation",
                    ":job": "job",
                },
                Limit=max(1, limit - len(items)),
            )
            items.extend(response.get("Items", []))
            if len(items) >= limit:
                break
        return items[:limit]

    def claim(self, item: dict[str, Any], worker: str, now: int, lease_seconds: int = 60) -> dict[str, Any] | None:
        from botocore.exceptions import ClientError

        run_id = secrets.token_hex(12)
        is_job = item.get("resource_type") == "job"
        update_expression = (
            "SET lease_owner=:worker, lease_expires=:lease, last_run_id=:run, "
            "next_run=:next, updated_at=:updated"
        )
        values: dict[str, Any] = {
            ":worker": worker,
            ":lease": now + lease_seconds,
            ":run": run_id,
            ":next": now + lease_seconds if is_job else self._next(self._automation(item), now),
            ":updated": datetime.now(timezone.utc).isoformat(),
            ":enabled": True,
            ":expected": item["next_run"],
            ":now": now,
        }
        if is_job:
            update_expression += ", job_status=:running"
            values[":running"] = "running"
        try:
            self.table.update_item(
                Key={"tenant_id": item["tenant_id"], "resource_key": item["resource_key"]},
                UpdateExpression=update_expression,
                ConditionExpression=(
                    "enabled=:enabled AND next_run=:expected AND "
                    "(attribute_not_exists(lease_expires) OR lease_expires < :now)"
                ),
                ExpressionAttributeValues=values,
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return None
            raise
        return {**item, "run_id": run_id, "lease_owner": worker}

    def finish_job(self, item: dict[str, Any], status: str) -> None:
        """Remove a terminal one-shot job from dispatch while retaining audit state."""

        self.table.update_item(
            Key={"tenant_id": item["tenant_id"], "resource_key": item["resource_key"]},
            UpdateExpression=(
                "SET enabled=:disabled, job_status=:status, updated_at=:updated "
                "REMOVE dispatch_partition"
            ),
            ConditionExpression="lease_owner=:worker AND last_run_id=:run",
            ExpressionAttributeValues={
                ":disabled": False,
                ":status": status,
                ":updated": datetime.now(timezone.utc).isoformat(),
                ":worker": item["lease_owner"],
                ":run": item["run_id"],
            },
        )

    def get_job(self, tenant_id: str, name: str) -> Automation:
        item = self.table.get_item(
            Key={"tenant_id": tenant_id, "resource_key": f"JOB#{safe_name(name)}"},
            ConsistentRead=True,
        ).get("Item")
        if not item:
            raise KeyError(f"job {name!r} does not exist")
        return self._automation(item)

    def list_jobs(self, tenant_id: str) -> builtins.list[Automation]:
        response = self.table.query(
            KeyConditionExpression="tenant_id = :tenant AND begins_with(resource_key, :prefix)",
            ExpressionAttributeValues={":tenant": tenant_id, ":prefix": "JOB#"},
            ScanIndexForward=False,
            Limit=100,
        )
        return [self._automation(item) for item in response.get("Items", [])]

    def cancel_job(self, tenant_id: str, name: str) -> None:
        self.table.update_item(
            Key={"tenant_id": tenant_id, "resource_key": f"JOB#{safe_name(name)}"},
            UpdateExpression=(
                "SET enabled=:disabled, job_status=:status, updated_at=:updated "
                "REMOVE dispatch_partition"
            ),
            ConditionExpression="attribute_exists(resource_key) AND attribute_not_exists(lease_owner)",
            ExpressionAttributeValues={
                ":disabled": False,
                ":status": "canceled",
                ":updated": datetime.now(timezone.utc).isoformat(),
            },
        )

    def delete_job(self, tenant_id: str, name: str) -> None:
        self.table.delete_item(
            Key={"tenant_id": tenant_id, "resource_key": f"JOB#{safe_name(name)}"},
            ConditionExpression="enabled=:disabled AND attribute_not_exists(lease_owner)",
            ExpressionAttributeValues={":disabled": False},
        )

    def release_claim(self, item: dict[str, Any]) -> None:
        """Release a completed generation; a crashed worker instead relies on the bounded lease."""
        self.table.update_item(
            Key={"tenant_id": item["tenant_id"], "resource_key": item["resource_key"]},
            UpdateExpression="REMOVE lease_owner, lease_expires",
            ConditionExpression="lease_owner=:worker AND last_run_id=:run",
            ExpressionAttributeValues={":worker": item["lease_owner"], ":run": item["run_id"]},
        )

    def put_run(self, item: dict[str, Any], status: str, **details: Any) -> None:
        now = datetime.now(timezone.utc).isoformat()
        run_id = str(item["run_id"])
        self.table.put_item(
            Item={
                "tenant_id": item["tenant_id"],
                "resource_key": f"RUN#{run_id}",
                "resource_type": "run",
                "run_id": run_id,
                "automation": item["name"],
                "sandbox": item["sandbox"],
                "status": status,
                "cancel_requested": False,
                "created_at": now,
                "updated_at": now,
                "expires_at": int(time.time()) + int(os.getenv("GVISOR_APP_RUN_RETENTION_SECONDS", "2592000")),
                **details,
            },
            ConditionExpression="attribute_not_exists(resource_key)",
        )

    def update_run(self, tenant_id: str, run_id: str, status: str, **details: Any) -> None:
        names = {"#status": "status"}
        values: dict[str, Any] = {":status": status, ":now": datetime.now(timezone.utc).isoformat()}
        assignments = ["#status=:status", "updated_at=:now"]
        for index, (key, value) in enumerate(details.items()):
            names[f"#k{index}"] = key
            values[f":v{index}"] = value
            assignments.append(f"#k{index}=:v{index}")
        self.table.update_item(
            Key={"tenant_id": tenant_id, "resource_key": f"RUN#{safe_name(run_id, 'run_id')}"},
            UpdateExpression="SET " + ", ".join(assignments),
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
            ConditionExpression="attribute_exists(resource_key)",
        )

    def list_runs(self, tenant_id: str, limit: int = 50) -> builtins.list[dict[str, Any]]:
        response = self.table.query(
            KeyConditionExpression="tenant_id = :tenant AND begins_with(resource_key, :prefix)",
            ExpressionAttributeValues={":tenant": tenant_id, ":prefix": "RUN#"},
            ScanIndexForward=False,
            Limit=min(max(limit, 1), 100),
        )
        return [self._public_run(item) for item in response.get("Items", [])]

    def get_run(self, tenant_id: str, run_id: str) -> dict[str, Any]:
        item = self.table.get_item(
            Key={"tenant_id": tenant_id, "resource_key": f"RUN#{safe_name(run_id, 'run_id')}"},
            ConsistentRead=True,
        ).get("Item")
        if not item:
            raise KeyError(f"run {run_id!r} does not exist")
        return self._public_run(item)

    def cancel_run(self, tenant_id: str, run_id: str) -> dict[str, Any]:
        self.table.update_item(
            Key={"tenant_id": tenant_id, "resource_key": f"RUN#{safe_name(run_id, 'run_id')}"},
            UpdateExpression="SET cancel_requested=:cancel, updated_at=:now",
            ConditionExpression="attribute_exists(resource_key)",
            ExpressionAttributeValues={":cancel": True, ":now": datetime.now(timezone.utc).isoformat()},
        )
        return self.get_run(tenant_id, run_id)

    def acquire_sandbox_lifecycle(
        self,
        tenant_id: str,
        sandbox: str,
        run_id: str,
        lease_seconds: int,
    ) -> bool:
        """Serialize start/stop-managed runs so one cannot stop another."""

        from botocore.exceptions import ClientError

        now = int(time.time())
        try:
            self.table.update_item(
                Key={
                    "tenant_id": tenant_id,
                    "resource_key": f"LIFECYCLE#{safe_name(sandbox, 'sandbox')}",
                },
                UpdateExpression=(
                    "SET resource_type=:type, sandbox=:sandbox, lease_owner=:owner, "
                    "lease_expires=:expires, expires_at=:ttl"
                ),
                ConditionExpression=(
                    "attribute_not_exists(lease_owner) OR lease_expires < :now"
                ),
                ExpressionAttributeValues={
                    ":type": "sandbox_lifecycle",
                    ":sandbox": sandbox,
                    ":owner": run_id,
                    ":expires": now + lease_seconds,
                    ":ttl": now + lease_seconds + 86400,
                    ":now": now,
                },
            )
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    def release_sandbox_lifecycle(self, tenant_id: str, sandbox: str, run_id: str) -> None:
        self.table.delete_item(
            Key={
                "tenant_id": tenant_id,
                "resource_key": f"LIFECYCLE#{safe_name(sandbox, 'sandbox')}",
            },
            ConditionExpression="lease_owner=:owner",
            ExpressionAttributeValues={":owner": run_id},
        )

    @staticmethod
    def _next(automation: Automation, now: int) -> int:
        if automation.kind == "SandboxSchedule":
            return next_cron_time(automation.schedule or "", automation.timezone, now)
        return now + int(automation.interval_seconds or 60)

    @staticmethod
    def _automation(item: dict[str, Any]) -> Automation:
        return Automation(
            tenant_id=str(item["tenant_id"]),
            name=str(item["name"]),
            kind=str(item["kind"]),  # type: ignore[arg-type]
            sandbox=str(item["sandbox"]),
            action=str(item["action"]),  # type: ignore[arg-type]
            command=[str(value) for value in item.get("command", [])],
            enabled=bool(item.get("enabled", True)),
            schedule=str(item.get("schedule") or "") or None,
            timezone=str(item.get("timezone") or "UTC"),
            interval_seconds=int(item.get("interval_seconds") or 0) or None,
            timeout_seconds=int(item.get("timeout_seconds") or 300),
            startup_policy=str(item.get("startup_policy") or "require-running"),  # type: ignore[arg-type]
            shutdown_policy=str(item.get("shutdown_policy") or "leave-running"),  # type: ignore[arg-type]
            startup_timeout_seconds=int(item.get("startup_timeout_seconds") or 600),
            max_attempts=int(
                item.get("max_attempts")
                or (3 if item.get("kind") == "SandboxSchedule" and item.get("action") == "exec" else 1)
            ),
            retry_backoff_seconds=int(item.get("retry_backoff_seconds") or 5),
            job_status=str(item.get("job_status") or "") or None,
            next_run=int(item["next_run"]),
            version=int(item.get("version") or 1),
        )

    @staticmethod
    def _public_run(item: dict[str, Any]) -> dict[str, Any]:
        allowed = {
            "run_id", "automation", "sandbox", "status", "cancel_requested", "created_at", "updated_at",
            "started_at", "finished_at", "exit_code", "output", "error",
            "sandbox_started", "sandbox_stopped",
            "attempt", "max_attempts", "retry_in_seconds", "attempt_errors",
        }
        return {
            key: int(item[key]) if isinstance(item[key], Decimal) else item[key]
            for key in allowed
            if key in item
        }


def build_automation(
    *,
    tenant_id: str,
    name: str,
    kind: AutomationKind,
    sandbox: str,
    action: Action,
    command: list[str] | None = None,
    schedule: str | None = None,
    timezone_name: str = "UTC",
    interval_seconds: int | None = None,
    timeout_seconds: int = 300,
    startup_policy: StartupPolicy = "require-running",
    shutdown_policy: ShutdownPolicy = "leave-running",
    startup_timeout_seconds: int = 600,
    max_attempts: int = 1,
    retry_backoff_seconds: int = 5,
) -> Automation:
    name = safe_name(name)
    sandbox = safe_name(sandbox, "sandbox")
    if action == "exec":
        command = validate_argv(command or [])
    elif command:
        raise ValueError("command is only valid for the exec action")
    if not 1 <= timeout_seconds <= int(os.getenv("GVISOR_APP_MAX_RUN_SECONDS", "900")):
        raise ValueError("timeoutSeconds is outside the configured limit")
    if startup_policy not in {"require-running", "start-if-stopped"}:
        raise ValueError("startupPolicy must be require-running or start-if-stopped")
    if shutdown_policy not in {"leave-running", "stop-after-run"}:
        raise ValueError("shutdownPolicy must be leave-running or stop-after-run")
    if shutdown_policy == "stop-after-run" and startup_policy != "start-if-stopped":
        raise ValueError("stop-after-run requires startupPolicy=start-if-stopped")
    maximum_startup = int(os.getenv("GVISOR_APP_MAX_STARTUP_TIMEOUT_SECONDS", "1800"))
    if not 30 <= startup_timeout_seconds <= maximum_startup:
        raise ValueError(
            f"startupTimeoutSeconds must be between 30 and {maximum_startup}"
        )
    maximum_attempts = int(os.getenv("GVISOR_APP_MAX_JOB_ATTEMPTS", "5"))
    if not 1 <= max_attempts <= maximum_attempts:
        raise ValueError(f"maxAttempts must be between 1 and {maximum_attempts}")
    maximum_backoff = int(os.getenv("GVISOR_APP_MAX_JOB_RETRY_BACKOFF_SECONDS", "300"))
    if not 1 <= retry_backoff_seconds <= maximum_backoff:
        raise ValueError(f"retryBackoffSeconds must be between 1 and {maximum_backoff}")
    if (max_attempts != 1 or retry_backoff_seconds != 5) and (
        kind not in {"SandboxSchedule", "SandboxJob"} or action != "exec"
    ):
        raise ValueError("retry policy is only valid for SandboxSchedule or SandboxJob exec actions")
    now = int(time.time())
    if kind == "SandboxSchedule":
        if interval_seconds is not None:
            raise ValueError("reconcileEverySeconds is only valid for SandboxController")
        next_run = next_cron_time(schedule or "", timezone_name, now)
    elif kind == "SandboxController":
        if startup_policy != "require-running" or shutdown_policy != "leave-running":
            raise ValueError("lifecycle policies are only valid for SandboxSchedule")
        if schedule is not None:
            raise ValueError("schedule is only valid for SandboxSchedule")
        minimum = int(os.getenv("GVISOR_APP_MIN_RECONCILE_SECONDS", "30"))
        maximum = int(os.getenv("GVISOR_APP_MAX_RECONCILE_SECONDS", "3600"))
        if interval_seconds is None or not minimum <= interval_seconds <= maximum:
            raise ValueError(f"reconcileEverySeconds must be between {minimum} and {maximum}")
        next_run = now
    else:
        if action != "exec":
            raise ValueError("SandboxJob supports only the exec action")
        if schedule is not None or interval_seconds is not None:
            raise ValueError("SandboxJob starts immediately and does not accept a schedule")
        if startup_policy != "start-if-stopped" or shutdown_policy != "stop-after-run":
            raise ValueError("SandboxJob requires start-if-stopped and stop-after-run")
        next_run = now
    return Automation(
        tenant_id=tenant_id,
        name=name,
        kind=kind,
        sandbox=sandbox,
        action=action,
        command=command or [],
        enabled=True,
        schedule=schedule,
        timezone=timezone_name,
        interval_seconds=interval_seconds,
        timeout_seconds=timeout_seconds,
        startup_policy=startup_policy,
        shutdown_policy=shutdown_policy,
        startup_timeout_seconds=startup_timeout_seconds,
        max_attempts=max_attempts,
        retry_backoff_seconds=retry_backoff_seconds,
        job_status="queued" if kind == "SandboxJob" else None,
        next_run=next_run,
        version=1,
    )
