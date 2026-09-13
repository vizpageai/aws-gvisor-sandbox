from __future__ import annotations

import os
import unittest
from unittest.mock import MagicMock, patch

from starlette.testclient import TestClient

from gvisor_chatgpt_app import server
from gvisor_chatgpt_app.control_plane import (
    ControlPlaneStore,
    build_automation,
    dispatch_partition,
    issue_capability_token,
    next_cron_time,
    verify_capability_token,
)


class CapabilityTokenTests(unittest.TestCase):
    def test_token_is_tenant_sandbox_and_capability_bound(self) -> None:
        secret = b"a-production-secret-that-is-at-least-32-bytes"
        with patch("gvisor_chatgpt_app.control_plane.time.time", return_value=1_000):
            token = issue_capability_token(
                secret,
                tenant_id="a" * 24,
                sandbox="worker",
                capabilities=["schedule.create", "run.read"],
                expires_seconds=300,
            )
            claims = verify_capability_token(secret, token, "schedule.create")
        self.assertEqual(claims["tenant"], "a" * 24)
        self.assertEqual(claims["sandbox"], "worker")
        with self.assertRaises(PermissionError):
            verify_capability_token(secret, token, "schedule.delete")

    def test_token_rejects_tampering_expiration_and_wrong_secret(self) -> None:
        secret = b"a-production-secret-that-is-at-least-32-bytes"
        with patch("gvisor_chatgpt_app.control_plane.time.time", return_value=1_000):
            token = issue_capability_token(
                secret,
                tenant_id="b" * 24,
                sandbox="demo",
                capabilities=["schedule.read"],
                expires_seconds=60,
            )
        with self.assertRaises(PermissionError):
            verify_capability_token(b"different-secret-that-is-also-long-enough", token, "schedule.read")
        with (
            patch("gvisor_chatgpt_app.control_plane.time.time", return_value=1_061),
            self.assertRaises(PermissionError),
        ):
            verify_capability_token(secret, token, "schedule.read")


class AutomationValidationTests(unittest.TestCase):
    def test_schedule_is_declarative_and_does_not_accept_cluster_fields(self) -> None:
        automation = build_automation(
            tenant_id="c" * 24,
            name="nightly",
            kind="SandboxSchedule",
            sandbox="python",
            action="exec",
            command=["python", "/workspace/train.py"],
            schedule="0 3 * * *",
            timezone_name="America/New_York",
        )
        public = automation.public()
        self.assertEqual(public["kind"], "SandboxSchedule")
        self.assertEqual(public["spec"]["sandbox"], "python")
        self.assertEqual(public["spec"]["startupPolicy"], "require-running")
        self.assertEqual(public["spec"]["shutdownPolicy"], "leave-running")
        serialized = str(public)
        for forbidden in ("serviceAccount", "hostPath", "nodeSelector", "privileged", "kubeconfig"):
            self.assertNotIn(forbidden, serialized)

    def test_controller_interval_and_command_are_bounded(self) -> None:
        with self.assertRaises(ValueError):
            build_automation(
                tenant_id="d" * 24,
                name="fast",
                kind="SandboxController",
                sandbox="demo",
                action="start",
                interval_seconds=1,
            )
        with self.assertRaises(ValueError):
            build_automation(
                tenant_id="d" * 24,
                name="bad-command",
                kind="SandboxSchedule",
                sandbox="demo",
                action="exec",
                command=[],
                schedule="* * * * *",
            )

    def test_cron_timezone_and_dispatch_sharding_are_stable(self) -> None:
        self.assertGreater(next_cron_time("0 3 * * *", "UTC", 1_700_000_000), 1_700_000_000)
        self.assertEqual(dispatch_partition("tenant-a"), dispatch_partition("tenant-a"))
        self.assertRegex(dispatch_partition("tenant-a"), r"^due-(0[0-9]|1[0-5])$")

    def test_schedule_accepts_bounded_automatic_lifecycle(self) -> None:
        automation = build_automation(
            tenant_id="d" * 24,
            name="nightly-auto",
            kind="SandboxSchedule",
            sandbox="durable",
            action="exec",
            command=["python", "/workspace/job.py"],
            schedule="0 3 * * *",
            startup_policy="start-if-stopped",
            shutdown_policy="stop-after-run",
            startup_timeout_seconds=900,
        )

        self.assertEqual(automation.startup_policy, "start-if-stopped")
        self.assertEqual(automation.shutdown_policy, "stop-after-run")
        self.assertEqual(automation.public()["spec"]["startupTimeoutSeconds"], 900)

    def test_stop_after_run_requires_automatic_start(self) -> None:
        with self.assertRaisesRegex(ValueError, "requires startupPolicy"):
            build_automation(
                tenant_id="d" * 24,
                name="unsafe-stop",
                kind="SandboxSchedule",
                sandbox="durable",
                action="exec",
                command=["true"],
                schedule="0 3 * * *",
                shutdown_policy="stop-after-run",
            )


class StoreIsolationTests(unittest.TestCase):
    def test_reads_always_include_authenticated_tenant_partition(self) -> None:
        table = MagicMock()
        table.get_item.return_value = {}
        store = ControlPlaneStore(table)
        with self.assertRaises(KeyError):
            store.get("tenant-a", "nightly")
        self.assertEqual(
            table.get_item.call_args.kwargs["Key"],
            {"tenant_id": "tenant-a", "resource_key": "AUTOMATION#nightly"},
        )

    def test_pause_removes_resource_from_global_due_index(self) -> None:
        table = MagicMock()
        store = ControlPlaneStore(table)
        automation = build_automation(
            tenant_id="e" * 24,
            name="keeper",
            kind="SandboxController",
            sandbox="demo",
            action="start",
            interval_seconds=60,
        )
        with patch.object(store, "get", side_effect=[automation, automation]):
            store.set_enabled(automation.tenant_id, automation.name, False)
        update = table.update_item.call_args.kwargs
        self.assertIn("REMOVE dispatch_partition", update["UpdateExpression"])
        self.assertEqual(update["Key"]["tenant_id"], automation.tenant_id)

    def test_create_uses_atomic_per_tenant_quota(self) -> None:
        table = MagicMock()
        table.name = "automations"
        store = ControlPlaneStore(table)
        automation = build_automation(
            tenant_id="1" * 24,
            name="bounded",
            kind="SandboxController",
            sandbox="demo",
            action="start",
            interval_seconds=60,
        )
        store.put(automation, max_count=50)
        transaction = table.meta.client.transact_write_items.call_args.kwargs["TransactItems"]
        self.assertEqual(len(transaction), 2)
        self.assertEqual(transaction[0]["Update"]["TableName"], "automations")
        self.assertIn("automation_count < :maximum", transaction[0]["Update"]["ConditionExpression"])
        self.assertEqual(transaction[1]["Put"]["ConditionExpression"], "attribute_not_exists(resource_key)")

    def test_lifecycle_lease_is_tenant_and_sandbox_scoped(self) -> None:
        table = MagicMock()
        store = ControlPlaneStore(table)

        self.assertTrue(
            store.acquire_sandbox_lifecycle("tenant-a", "worker", "run-1", 900)
        )
        update = table.update_item.call_args.kwargs
        self.assertEqual(
            update["Key"],
            {"tenant_id": "tenant-a", "resource_key": "LIFECYCLE#worker"},
        )
        self.assertIn("lease_expires < :now", update["ConditionExpression"])

        store.release_sandbox_lifecycle("tenant-a", "worker", "run-1")
        delete = table.delete_item.call_args.kwargs
        self.assertEqual(delete["ExpressionAttributeValues"], {":owner": "run-1"})


class VirtualApiTests(unittest.TestCase):
    def test_api_rejects_kubernetes_kinds_and_cross_sandbox_requests(self) -> None:
        secret = "x" * 48
        tenant = "f" * 24
        token = issue_capability_token(
            secret.encode(),
            tenant_id=tenant,
            sandbox="owned",
            capabilities=["schedule.create"],
            expires_seconds=300,
        )
        store = MagicMock()
        store.list.return_value = []
        environment = {
            "GVISOR_APP_RESOURCE_URL": "https://sandbox.example/mcp",
            "GVISOR_APP_DEV_TOKEN": "oauth-secret",
            "GVISOR_APP_AUTOMATION_TABLE": "automations",
            "GVISOR_APP_CAPABILITY_SIGNING_SECRET": secret,
        }
        with patch.dict(os.environ, environment, clear=True), patch.object(
            server, "_automation_store", return_value=store
        ):
            app = server.create_app()
            with TestClient(app.streamable_http_app()) as client:
                kubernetes = client.post(
                    "/control/v1/automations",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "escape"}, "spec": {}},
                )
                cross_sandbox = client.post(
                    "/control/v1/automations",
                    headers={"Authorization": f"Bearer {token}"},
                    json={
                        "apiVersion": "sandbox.vizpageai.com/v1alpha1",
                        "kind": "SandboxController",
                        "metadata": {"name": "escape"},
                        "spec": {"sandbox": "victim", "action": "start", "reconcileEverySeconds": 60},
                    },
                )
        self.assertEqual(kubernetes.status_code, 400)
        self.assertEqual(cross_sandbox.status_code, 403)
        store.put.assert_not_called()


if __name__ == "__main__":
    unittest.main()
