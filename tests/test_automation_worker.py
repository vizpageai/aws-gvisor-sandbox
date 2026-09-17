from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

from gvisor_chatgpt_app import automation_worker


def test_scheduler_executes_in_tenant_instant_gpu_sandbox() -> None:
    tenant = "a" * 24
    item = {
        "tenant_id": tenant,
        "run_id": "run-1",
        "sandbox": "gpu-product",
        "gpu_type": "l4-3gb",
        "action": "exec",
        "command": ["python", "-c", "print('gpu')"],
        "timeout_seconds": 30,
    }
    store = MagicMock()
    store.get_run.return_value = {}
    store.acquire_sandbox_lifecycle.return_value = True
    platform = MagicMock()
    platform.status.return_value = SimpleNamespace(stopped=False, ready=True)
    platform.sandbox_spec.return_value = SimpleNamespace(ephemeral_workspace=object())
    platform.sandbox.return_value.run.return_value = SimpleNamespace(
        output="gpu\n", exit_code=0
    )

    with patch.object(automation_worker, "_platform", return_value=platform):
        automation_worker.execute(store, item)

    platform.status.assert_called_once_with(f"cgpt-{tenant}-gpu-product")
    platform.sandbox.assert_called_once_with(f"cgpt-{tenant}-gpu-product")
    platform.sandbox.return_value.run.assert_called_once()
    store.update_run.assert_called_once_with(
        tenant,
        "run-1",
        "succeeded",
        exit_code=0,
        output="gpu\n",
        finished_at=ANY,
        sandbox_started=False,
        sandbox_stopped=False,
    )


def test_scheduler_starts_waits_executes_and_stops_durable_sandbox() -> None:
    tenant = "b" * 24
    item = {
        "tenant_id": tenant,
        "run_id": "run-lifecycle",
        "sandbox": "nightly",
        "action": "exec",
        "command": ["python", "/workspace/job.py"],
        "timeout_seconds": 300,
        "startup_policy": "start-if-stopped",
        "shutdown_policy": "stop-after-run",
        "startup_timeout_seconds": 900,
    }
    store = MagicMock()
    store.get_run.return_value = {}
    store.acquire_sandbox_lifecycle.return_value = True
    platform = MagicMock()
    platform.status.return_value = SimpleNamespace(stopped=True, ready=False)
    platform.sandbox_spec.return_value = SimpleNamespace(ephemeral_workspace=None)
    platform.sandbox.return_value.run.return_value = SimpleNamespace(output="done\n", exit_code=0)

    with (
        patch.object(automation_worker, "_platform", return_value=platform),
        patch.object(automation_worker, "_prepare_start") as prepare,
        patch.object(automation_worker, "_wait_ready") as wait_ready,
    ):
        automation_worker.execute(store, item)

    prepare.assert_called_once_with(platform, tenant, "nightly", f"cgpt-{tenant}-nightly")
    platform.start.assert_called_once_with(f"cgpt-{tenant}-nightly", wait=False)
    wait_ready.assert_called_once()
    assert wait_ready.call_args.args[:5] == (
        store,
        platform,
        tenant,
        "run-lifecycle",
        f"cgpt-{tenant}-nightly",
    )
    assert 1 <= wait_ready.call_args.args[5] <= 900
    platform.stop.assert_called_once_with(
        f"cgpt-{tenant}-nightly", wait=True, timeout_seconds=300
    )
    self_call = store.update_run.call_args
    assert self_call.args[:3] == (tenant, "run-lifecycle", "succeeded")
    assert self_call.kwargs["sandbox_started"] is True
    assert self_call.kwargs["sandbox_stopped"] is True


def test_scheduler_stops_started_sandbox_after_command_failure() -> None:
    tenant = "c" * 24
    item = {
        "tenant_id": tenant,
        "run_id": "run-failure",
        "sandbox": "nightly",
        "action": "exec",
        "command": ["false"],
        "startup_policy": "start-if-stopped",
        "shutdown_policy": "stop-after-run",
    }
    store = MagicMock()
    store.get_run.return_value = {}
    store.acquire_sandbox_lifecycle.return_value = True
    platform = MagicMock()
    platform.status.return_value = SimpleNamespace(stopped=True, ready=False)
    platform.sandbox_spec.return_value = SimpleNamespace(ephemeral_workspace=None)
    platform.sandbox.return_value.run.side_effect = RuntimeError("exec transport failed")

    with (
        patch.object(automation_worker, "_platform", return_value=platform),
        patch.object(automation_worker, "_prepare_start"),
        patch.object(automation_worker, "_wait_ready"),
    ):
        automation_worker.execute(store, item)

    platform.stop.assert_called_once()
    assert store.update_run.call_args.args[:3] == (tenant, "run-failure", "failed")
    assert store.update_run.call_args.kwargs["sandbox_stopped"] is True


def test_scheduler_recreates_and_deletes_instant_runtime_after_run() -> None:
    tenant = "e" * 24
    item = {
        "tenant_id": tenant,
        "run_id": "run-instant",
        "sandbox": "disposable",
        "action": "exec",
        "command": ["python", "-c", "print('done')"],
        "startup_policy": "start-if-stopped",
        "shutdown_policy": "stop-after-run",
        "startup_timeout_seconds": 120,
    }
    store = MagicMock()
    store.get_run.return_value = {}
    store.acquire_sandbox_lifecycle.return_value = True
    platform = MagicMock()
    platform.status.return_value = SimpleNamespace(stopped=True, ready=False)
    platform.sandbox_spec.return_value = SimpleNamespace(ephemeral_workspace=object())
    platform.sandbox.return_value.run.return_value = SimpleNamespace(output="done\n", exit_code=0)

    with (
        patch.object(automation_worker, "_platform", return_value=platform),
        patch.object(automation_worker, "_prepare_start"),
        patch.object(automation_worker, "_activate_started_instant") as activate,
        patch.object(automation_worker, "_wait_ready"),
    ):
        automation_worker.execute(store, item)

    internal_name = f"cgpt-{tenant}-disposable"
    platform.start.assert_called_once_with(internal_name, wait=False)
    activate.assert_called_once()
    platform.sandbox.return_value.run.assert_called_once()
    platform.stop.assert_called_once_with(internal_name, wait=True, timeout_seconds=300)
    assert store.update_run.call_args.args[:3] == (tenant, "run-instant", "succeeded")
    assert store.update_run.call_args.kwargs["sandbox_started"] is True
    assert store.update_run.call_args.kwargs["sandbox_stopped"] is True


def test_scheduler_retries_infrastructure_failure_in_fresh_instant_pod() -> None:
    tenant = "9" * 24
    item = {
        "tenant_id": tenant,
        "run_id": "run-spot-retry",
        "sandbox": "disposable",
        "action": "exec",
        "command": ["python", "job.py"],
        "startup_policy": "start-if-stopped",
        "shutdown_policy": "stop-after-run",
        "startup_timeout_seconds": 120,
        "max_attempts": 3,
        "retry_backoff_seconds": 5,
    }
    store = MagicMock()
    store.get_run.return_value = {}
    store.acquire_sandbox_lifecycle.return_value = True
    platform = MagicMock()
    platform.status.return_value = SimpleNamespace(stopped=True, ready=False)
    platform.sandbox_spec.return_value = SimpleNamespace(ephemeral_workspace=object())
    platform.sandbox.return_value.run.side_effect = [
        RuntimeError("pod disappeared during exec"),
        SimpleNamespace(output="done\n", exit_code=0),
    ]

    with (
        patch.object(automation_worker, "_platform", return_value=platform),
        patch.object(automation_worker, "_prepare_start"),
        patch.object(automation_worker, "_activate_started_instant"),
        patch.object(automation_worker, "_wait_ready"),
        patch.object(automation_worker, "_wait_retry_backoff") as backoff,
    ):
        automation_worker.execute(store, item)

    internal_name = f"cgpt-{tenant}-disposable"
    assert platform.start.call_count == 2
    assert platform.sandbox.return_value.run.call_count == 2
    assert platform.stop.call_count == 2  # recreate before retry, delete after success
    platform.stop.assert_called_with(internal_name, wait=True, timeout_seconds=300)
    backoff.assert_called_once_with(store, tenant, "run-spot-retry", 5)
    assert store.update_run.call_args.args[:3] == (tenant, "run-spot-retry", "succeeded")
    assert store.update_run.call_args.kwargs["attempt"] == 2
    assert store.update_run.call_args.kwargs["max_attempts"] == 3
    assert len(store.update_run.call_args.kwargs["attempt_errors"]) == 1


def test_reconciler_completes_one_shot_job_after_terminal_run() -> None:
    store = MagicMock()
    due = {
        "tenant_id": "8" * 24,
        "resource_key": "JOB#once",
        "resource_type": "job",
        "kind": "SandboxJob",
        "name": "once",
        "sandbox": "instant",
        "action": "exec",
        "timeout_seconds": 30,
        "max_attempts": 3,
    }
    claimed = {**due, "run_id": "run-once", "lease_owner": "worker"}
    store.due.return_value = [due]
    store.claim.return_value = claimed

    with patch.object(automation_worker, "execute", return_value="succeeded"):
        assert automation_worker.reconcile_once(store, "worker") == 1

    store.finish_job.assert_called_once_with(claimed, "succeeded")
    store.release_claim.assert_called_once_with(claimed)


def test_scheduler_deletes_preexisting_instant_runtime_after_run() -> None:
    tenant = "f" * 24
    item = {
        "tenant_id": tenant,
        "run_id": "run-instant-existing",
        "sandbox": "disposable",
        "action": "exec",
        "command": ["true"],
        "startup_policy": "start-if-stopped",
        "shutdown_policy": "stop-after-run",
    }
    store = MagicMock()
    store.get_run.return_value = {}
    store.acquire_sandbox_lifecycle.return_value = True
    platform = MagicMock()
    platform.status.return_value = SimpleNamespace(stopped=False, ready=True)
    platform.sandbox_spec.return_value = SimpleNamespace(ephemeral_workspace=object())
    platform.sandbox.return_value.run.return_value = SimpleNamespace(output="", exit_code=0)

    with patch.object(automation_worker, "_platform", return_value=platform):
        automation_worker.execute(store, item)

    internal_name = f"cgpt-{tenant}-disposable"
    platform.start.assert_not_called()
    platform.stop.assert_called_once_with(internal_name, wait=True, timeout_seconds=300)
    assert store.update_run.call_args.kwargs["sandbox_started"] is False
    assert store.update_run.call_args.kwargs["sandbox_stopped"] is True


def test_concurrent_auto_stop_job_does_not_touch_busy_sandbox() -> None:
    tenant = "d" * 24
    item = {
        "tenant_id": tenant,
        "run_id": "run-busy",
        "sandbox": "shared",
        "action": "exec",
        "command": ["true"],
        "startup_policy": "start-if-stopped",
        "shutdown_policy": "stop-after-run",
    }
    store = MagicMock()
    store.acquire_sandbox_lifecycle.return_value = False

    with patch.object(automation_worker, "_platform") as get_platform:
        automation_worker.execute(store, item)

    get_platform.assert_not_called()
    assert store.update_run.call_args.args[:3] == (tenant, "run-busy", "failed")
    assert "another automatic-lifecycle job" in store.update_run.call_args.kwargs["error"]
