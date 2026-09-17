from __future__ import annotations

import logging
import os
import shlex
import socket
import time
from datetime import datetime, timezone
from typing import Any

from gvisor_sandbox import SandboxPlatform

from .billing import BillingStore, billing_enabled
from .control_plane import ControlPlaneStore
from .database import database_enabled
from .database_gateway import database_gateway_enabled, gateway_access

LOGGER = logging.getLogger(__name__)


class RunCanceled(RuntimeError):
    pass


def _retryable_infrastructure_failure(exc: Exception, stage: str) -> bool:
    """Separate disposable-runtime failures from user-code and policy failures."""

    if isinstance(exc, (RunCanceled, PermissionError, ValueError)):
        return False
    # A command timeout has ambiguous side effects and may leave the command
    # alive until the disposable Pod is removed. Replaying it automatically
    # would be unsafe. Startup/scheduling timeouts are safe to retry.
    return not (stage == "command" and isinstance(exc, TimeoutError))


def _wait_retry_backoff(
    store: ControlPlaneStore,
    tenant: str,
    run_id: str,
    seconds: int,
) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if store.get_run(tenant, run_id).get("cancel_requested"):
            raise RunCanceled("scheduled run was canceled before its next attempt")
        time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))


def _execution_lease_seconds(item: dict[str, Any]) -> int:
    legacy_default = 3 if item.get("kind") in {"SandboxSchedule", "SandboxJob"} and item.get("action") == "exec" else 1
    attempts = max(1, int(item.get("max_attempts") or legacy_default))
    backoff = max(1, int(item.get("retry_backoff_seconds") or 5))
    return (
        attempts
        * (
            int(item.get("startup_timeout_seconds") or 600)
            + int(item.get("timeout_seconds") or 300)
            + 300
        )
        + sum(min(backoff * (2**index), 300) for index in range(attempts - 1))
        + 360
    )


def _platform(item: dict[str, Any]) -> SandboxPlatform:
    tenant = str(item["tenant_id"])
    internal_name = f"cgpt-{tenant}-{item['sandbox']}"
    platform = SandboxPlatform(
        namespace=f"tenant-{tenant}",
        service_account_name=os.getenv("GVISOR_APP_SANDBOX_SERVICE_ACCOUNT") or None,
        checkpoint_restore_enabled=os.getenv("GVISOR_APP_CHECKPOINT_RESTORE", "false").lower() == "true",
        checkpoint_helper_image=os.getenv("GVISOR_APP_CHECKPOINT_HELPER_IMAGE") or None,
    )
    try:
        platform._apps_api().read_namespaced_deployment(internal_name, platform.namespace)
        return platform
    except Exception as exc:
        if getattr(exc, "status", None) != 404:
            raise
    if os.getenv("GVISOR_APP_NEUTRAL_POOL_ENABLED", "false").lower() not in {
        "1",
        "true",
        "yes",
    }:
        platform._apps_api().read_namespaced_deployment(internal_name, platform.namespace)
    neutral = SandboxPlatform(
        namespace=os.getenv("GVISOR_APP_NEUTRAL_POOL_NAMESPACE", "gvisor-instant-pool")
    )
    deployment = neutral._apps_api().read_namespaced_deployment(
        internal_name, neutral.namespace
    )
    if (deployment.metadata.labels or {}).get("gvisor-sandbox/owner") != tenant:
        raise PermissionError("sandbox ownership metadata does not match automation tenant")
    return neutral


def _tenant_billing_store() -> BillingStore:
    import boto3

    table = boto3.resource(
        "dynamodb", region_name=os.getenv("AWS_REGION", "us-east-1")
    ).Table(os.environ["GVISOR_APP_USER_TABLE"])
    return BillingStore(table)


def _active_sandbox_count(tenant: str) -> int:
    prefix = f"cgpt-{tenant}-"
    namespaces = [f"tenant-{tenant}"]
    neutral = os.getenv("GVISOR_APP_NEUTRAL_POOL_NAMESPACE", "gvisor-instant-pool")
    if os.getenv("GVISOR_APP_NEUTRAL_POOL_ENABLED", "false").lower() in {"1", "true", "yes"}:
        namespaces.append(neutral)
    active: set[str] = set()
    for namespace in namespaces:
        platform = SandboxPlatform(namespace=namespace)
        try:
            for status in platform.list():
                if status.name.startswith(prefix) and not status.stopped:
                    active.add(status.name)
        except Exception as exc:
            if getattr(exc, "status", None) != 404:
                raise
    return len(active)


def _prepare_start(
    platform: SandboxPlatform,
    tenant: str,
    sandbox: str,
    internal_name: str,
) -> None:
    """Refresh trusted runtime policy and expiring connectivity before startup."""

    spec = platform.sandbox_spec(internal_name)
    if billing_enabled():
        billing = _tenant_billing_store()
        account = billing.tenant_account(tenant)
        selected = billing.effective_plan(account)
        billing.require_credit(account)
        if _active_sandbox_count(tenant) >= selected.concurrent_sandboxes:
            raise PermissionError(
                f"{selected.name} permits {selected.concurrent_sandboxes} concurrent sandbox(es)"
            )
        if spec.ebs is not None and selected.ebs_gib == 0:
            raise PermissionError("the current plan does not include persistent EBS sandboxes")
        if spec.ephemeral_workspace is not None and not selected.instant:
            raise PermissionError("the current plan does not include instant sandboxes")
        if spec.gpu is not None and not selected.gpu:
            raise PermissionError("the current plan does not include GPU sandboxes")
        if (
            spec.labels.get("gvisor-sandbox/billing") != "true"
            or "gvisor-sandbox/rate-microusd-hour" not in spec.labels
        ):
            raise PermissionError(
                "this legacy sandbox predates usage billing; delete and recreate it before scheduling"
            )
        from .server import _billing_labels, _plan_ttl

        configured_ttl = int(
            os.getenv(
                "GVISOR_APP_GPU_SANDBOX_TTL" if spec.gpu is not None else "GVISOR_APP_SANDBOX_TTL",
                "7200" if spec.gpu is not None else "86400",
            )
        )
        platform.update_runtime_policy(
            internal_name,
            _billing_labels(selected, int(spec.labels["gvisor-sandbox/rate-microusd-hour"])),
            ttl_seconds=_plan_ttl(selected, configured_ttl),
        )

    if spec.ephemeral_workspace is not None:
        # Apply the operator's current Spot/On-Demand switch even to instant
        # sandbox definitions created before the setting changed.
        from .server import _instant_node_selector

        platform.update_node_selector(internal_name, _instant_node_selector())

    from .server import _sandbox_s3_env_for_tenant

    platform.update_env(internal_name, _sandbox_s3_env_for_tenant(tenant, sandbox))
    if database_enabled():
        if not database_gateway_enabled():
            raise RuntimeError("database gateway is required for scheduled sandbox startup")
        access = gateway_access(tenant)
        proxy = (
            access.proxy(dynamic=True, tls_secret_namespace=f"tenant-{tenant}")
            if spec.ephemeral_workspace is not None
            else access.proxy()
        )
        platform.configure_database_proxy(
            internal_name,
            proxy,
            access.environment(),
        )


def _activate_started_instant(
    platform: SandboxPlatform,
    internal_name: str,
    timeout_seconds: int,
) -> None:
    """Activate tenant identity in a freshly recreated disposable Pod."""

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        pod = platform._sandbox_pod(internal_name, require=False)
        if pod is not None and pod.status.phase == "Running":
            spec = platform.sandbox_spec(internal_name)
            if spec.database_proxy is not None and spec.database_proxy.dynamic:
                platform._activate_database_proxy(pod.metadata.name, spec.database_proxy)
            platform._activate_disposable_pod(pod.metadata.name, spec.env)
            return
        time.sleep(0.25)
    raise TimeoutError(
        f"instant sandbox did not enter Running within {timeout_seconds}s for activation"
    )


def _wait_ready(
    store: ControlPlaneStore,
    platform: SandboxPlatform,
    tenant: str,
    run_id: str,
    internal_name: str,
    timeout_seconds: int,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if store.get_run(tenant, run_id).get("cancel_requested"):
            raise RunCanceled("scheduled run was canceled during sandbox startup")
        status = platform.status(internal_name)
        if status.ready:
            return
        time.sleep(2)
    raise TimeoutError(f"sandbox did not become ready within {timeout_seconds}s")


def execute(store: ControlPlaneStore, item: dict[str, Any]) -> str:
    tenant = str(item["tenant_id"])
    run_id = str(item["run_id"])
    sandbox = str(item["sandbox"])
    internal_name = f"cgpt-{tenant}-{sandbox}"
    now = datetime.now(timezone.utc).isoformat()
    store.put_run(item, "running", started_at=now)
    platform: SandboxPlatform | None = None
    started_sandbox = False
    stopped_sandbox = False
    instant_sandbox = False
    lifecycle_lease = False
    attempt = 0
    legacy_default_attempts = (
        3 if item.get("kind") in {"SandboxSchedule", "SandboxJob"} and item.get("action") == "exec" else 1
    )
    max_attempts = max(1, int(item.get("max_attempts") or legacy_default_attempts))
    retry_backoff = max(1, int(item.get("retry_backoff_seconds") or 5))
    attempt_errors: list[str] = []
    output = ""
    exit_code = 0
    failure: Exception | None = None
    try:
        if (
            str(item.get("action")) == "exec"
            and str(item.get("shutdown_policy") or "leave-running") == "stop-after-run"
        ):
            lease_seconds = _execution_lease_seconds(item)
            lifecycle_lease = store.acquire_sandbox_lifecycle(
                tenant, sandbox, run_id, lease_seconds
            )
            if not lifecycle_lease:
                raise RuntimeError(
                    "another automatic-lifecycle job is already using this sandbox; "
                    "use separate sandboxes for concurrent auto-stop jobs"
                )
        platform = _platform(item)
        status = platform.status(internal_name)
        instant_sandbox = platform.sandbox_spec(internal_name).ephemeral_workspace is not None
        action = str(item["action"])
        if action == "start":
            if status.stopped:
                platform.start(internal_name, wait=False)
            output, exit_code = "desired state is running", 0
        elif action == "stop":
            if not status.stopped:
                # Automations scale to zero without checkpointing. User-requested
                # stop remains the explicit checkpoint-preserving operation.
                platform.stop(internal_name, wait=False)
            output, exit_code = "desired state is stopped", 0
        elif action == "exec":
            startup_policy = str(item.get("startup_policy") or "require-running")
            startup_timeout = int(item.get("startup_timeout_seconds") or 600)
            # Retries are intentionally limited to instant sandboxes. Durable
            # sandboxes can contain in-memory or EBS state that makes blind
            # command replay unsafe.
            effective_attempts = max_attempts if instant_sandbox else 1
            for attempt in range(1, effective_attempts + 1):
                stage = "startup"
                try:
                    if attempt > 1:
                        # Removing the disposable Pod guarantees that a retry
                        # cannot accidentally continue in a damaged runtime.
                        platform.stop(internal_name, wait=True, timeout_seconds=300)
                        status = platform.status(internal_name)
                    startup_deadline = time.monotonic() + startup_timeout
                    if status.stopped:
                        if startup_policy != "start-if-stopped":
                            raise RuntimeError(
                                "sandbox must be running and ready before a scheduled command"
                            )
                        _prepare_start(platform, tenant, sandbox, internal_name)
                        started_sandbox = True
                        platform.start(internal_name, wait=False)
                        if instant_sandbox:
                            _activate_started_instant(
                                platform,
                                internal_name,
                                max(1, int(startup_deadline - time.monotonic())),
                            )
                    if started_sandbox or not status.ready or attempt > 1:
                        if startup_policy != "start-if-stopped":
                            raise RuntimeError(
                                "sandbox must be running and ready before a scheduled command"
                            )
                        _wait_ready(
                            store,
                            platform,
                            tenant,
                            run_id,
                            internal_name,
                            max(1, int(startup_deadline - time.monotonic())),
                        )
                    if effective_attempts > 1:
                        store.update_run(
                            tenant,
                            run_id,
                            "running",
                            attempt=attempt,
                            max_attempts=effective_attempts,
                        )
                    pid_file = f"/tmp/gvisor-automation-{run_id}.pid"
                    command = shlex.join([str(value) for value in item.get("command", [])])
                    stage = "command"
                    wrapper = (
                        "umask 077; "
                        f"export SANDBOX_JOB_ID={shlex.quote(run_id)} "
                        f"SANDBOX_JOB_ATTEMPT={attempt}; "
                        f"echo $$ > {shlex.quote(pid_file)}; exec {command}"
                    )
                    result = platform.sandbox(internal_name).run(
                        ["sh", "-c", wrapper],
                        timeout_seconds=int(item.get("timeout_seconds") or 300),
                    )
                    output, exit_code = result.output, result.exit_code
                    break
                except RunCanceled:
                    raise
                except Exception as exc:
                    if attempt >= effective_attempts or not _retryable_infrastructure_failure(exc, stage):
                        raise
                    message = f"attempt {attempt} {stage}: {type(exc).__name__}: {exc}"[:2048]
                    attempt_errors.append(message)
                    delay = min(retry_backoff * (2 ** (attempt - 1)), 300)
                    store.update_run(
                        tenant,
                        run_id,
                        "retrying",
                        attempt=attempt,
                        max_attempts=effective_attempts,
                        retry_in_seconds=delay,
                        error=message,
                    )
                    LOGGER.warning(
                        "retrying instant sandbox run %s attempt %s/%s after %s",
                        run_id,
                        attempt,
                        effective_attempts,
                        message,
                    )
                    _wait_retry_backoff(store, tenant, run_id, delay)
        else:
            raise RuntimeError("unsupported internal automation action")
    except RunCanceled as exc:
        failure = exc
    except Exception as exc:
        failure = exc
    finally:
        if (
            platform is not None
            and (started_sandbox or instant_sandbox)
            and str(item.get("shutdown_policy") or "leave-running") == "stop-after-run"
        ):
            try:
                platform.stop(internal_name, wait=True, timeout_seconds=300)
                stopped_sandbox = True
            except Exception as exc:
                LOGGER.exception("failed to stop scheduler-started sandbox %s", internal_name)
                if failure is None:
                    failure = RuntimeError(f"command completed but automatic shutdown failed: {exc}")
        if lifecycle_lease:
            try:
                store.release_sandbox_lifecycle(tenant, sandbox, run_id)
            except Exception:
                LOGGER.exception("failed to release sandbox lifecycle lease for %s", internal_name)

    details: dict[str, Any] = {
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "sandbox_started": started_sandbox,
        "sandbox_stopped": stopped_sandbox,
    }
    if max_attempts > 1 and instant_sandbox:
        details.update({"attempt": attempt or 1, "max_attempts": max_attempts})
    if attempt_errors:
        details["attempt_errors"] = attempt_errors
    if failure is not None:
        if isinstance(failure, RunCanceled):
            store.update_run(tenant, run_id, "canceled", error=str(failure)[:2048], **details)
            return "canceled"
        else:
            store.update_run(
                tenant,
                run_id,
                "failed",
                error=f"{type(failure).__name__}: {failure}"[:2048],
                **details,
            )
            return "failed"

    current = store.get_run(tenant, run_id)
    if current.get("cancel_requested"):
        store.update_run(
            tenant,
            run_id,
            "canceled",
            output=output[: int(os.getenv("GVISOR_APP_AUTOMATION_MAX_OUTPUT_CHARS", "100000"))],
            **details,
        )
        return "canceled"
    store.update_run(
        tenant,
        run_id,
        "succeeded" if exit_code == 0 else "failed",
        exit_code=exit_code,
        output=output[: int(os.getenv("GVISOR_APP_AUTOMATION_MAX_OUTPUT_CHARS", "100000"))],
        **details,
    )
    return "succeeded" if exit_code == 0 else "failed"


def reconcile_once(store: ControlPlaneStore, worker: str) -> int:
    now = int(time.time())
    claimed = 0
    for due in store.due(now, limit=int(os.getenv("GVISOR_APP_AUTOMATION_BATCH_SIZE", "25"))):
        item = store.claim(
            due,
            worker,
            now,
            lease_seconds=_execution_lease_seconds(due),
        )
        if item is None:
            continue
        claimed += 1
        try:
            status = execute(store, item)
            if item.get("resource_type") == "job":
                store.finish_job(item, status)
        except Exception:
            LOGGER.exception("automation dispatch failed before a run result could be recorded")
        finally:
            try:
                store.release_claim(item)
            except Exception:
                LOGGER.exception("automation lease release failed; the bounded lease will expire")
    return claimed


def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    store = ControlPlaneStore.from_environment()
    worker = f"{socket.gethostname()}-{os.getpid()}"
    interval = float(os.getenv("GVISOR_APP_AUTOMATION_POLL_SECONDS", "2"))
    while True:
        try:
            reconcile_once(store, worker)
        except Exception:
            LOGGER.exception("automation reconciliation cycle failed")
        time.sleep(interval)


if __name__ == "__main__":
    main()
