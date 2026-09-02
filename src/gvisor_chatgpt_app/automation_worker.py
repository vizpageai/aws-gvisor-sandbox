from __future__ import annotations

import logging
import os
import shlex
import socket
import time
from datetime import datetime, timezone
from typing import Any

from gvisor_sandbox import SandboxPlatform

from .control_plane import ControlPlaneStore

LOGGER = logging.getLogger(__name__)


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


def execute(store: ControlPlaneStore, item: dict[str, Any]) -> None:
    tenant = str(item["tenant_id"])
    run_id = str(item["run_id"])
    sandbox = str(item["sandbox"])
    internal_name = f"cgpt-{tenant}-{sandbox}"
    now = datetime.now(timezone.utc).isoformat()
    store.put_run(item, "running", started_at=now)
    try:
        platform = _platform(item)
        status = platform.status(internal_name)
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
            if status.stopped or not status.ready:
                raise RuntimeError("sandbox must be running and ready before a scheduled command")
            pid_file = f"/tmp/gvisor-automation-{run_id}.pid"
            command = shlex.join([str(value) for value in item.get("command", [])])
            wrapper = f"umask 077; echo $$ > {shlex.quote(pid_file)}; exec {command}"
            result = platform.sandbox(internal_name).run(
                ["sh", "-c", wrapper],
                timeout_seconds=int(item.get("timeout_seconds") or 300),
            )
            output, exit_code = result.output, result.exit_code
        else:
            raise RuntimeError("unsupported internal automation action")
        current = store.get_run(tenant, run_id)
        if current.get("cancel_requested"):
            store.update_run(
                tenant,
                run_id,
                "canceled",
                output=output[: int(os.getenv("GVISOR_APP_AUTOMATION_MAX_OUTPUT_CHARS", "100000"))],
                finished_at=datetime.now(timezone.utc).isoformat(),
            )
            return
        store.update_run(
            tenant,
            run_id,
            "succeeded" if exit_code == 0 else "failed",
            exit_code=exit_code,
            output=output[: int(os.getenv("GVISOR_APP_AUTOMATION_MAX_OUTPUT_CHARS", "100000"))],
            finished_at=datetime.now(timezone.utc).isoformat(),
        )
    except Exception as exc:
        store.update_run(
            tenant,
            run_id,
            "failed",
            error=f"{type(exc).__name__}: {exc}"[:2048],
            finished_at=datetime.now(timezone.utc).isoformat(),
        )


def reconcile_once(store: ControlPlaneStore, worker: str) -> int:
    now = int(time.time())
    claimed = 0
    for due in store.due(now, limit=int(os.getenv("GVISOR_APP_AUTOMATION_BATCH_SIZE", "25"))):
        item = store.claim(
            due,
            worker,
            now,
            lease_seconds=int(due.get("timeout_seconds") or 300) + 60,
        )
        if item is None:
            continue
        claimed += 1
        try:
            execute(store, item)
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
