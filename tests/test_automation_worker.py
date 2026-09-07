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
    platform = MagicMock()
    platform.status.return_value = SimpleNamespace(stopped=False, ready=True)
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
    )
