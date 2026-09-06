from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from kubernetes import client

from gvisor_chatgpt_app import database_gateway_migration as migration


class DatabaseGatewayMigrationTests(unittest.TestCase):
    def _objects(self):
        tenant = "a" * 24
        record = {
            "tenant_id": tenant,
            "namespace": f"tenant-{tenant}",
            "database_secret_arn": "arn:tenant-secret",
        }
        core = MagicMock()
        core.list_namespaced_pod.return_value.items = []
        apps = MagicMock()
        apps.list_namespaced_deployment.return_value.items = [
            MagicMock(metadata=MagicMock(name=f"cgpt-{tenant}-demo"))
        ]
        apps.read_namespaced_deployment.return_value = SimpleNamespace(
            spec=SimpleNamespace(replicas=0),
            metadata=SimpleNamespace(generation=1),
            status=SimpleNamespace(
                observed_generation=1,
                updated_replicas=0,
                available_replicas=0,
                unavailable_replicas=0,
            ),
        )
        networking = MagicMock()
        peer = client.V1NetworkPolicyPeer(
            namespace_selector=client.V1LabelSelector(
                match_labels={"kubernetes.io/metadata.name": "gvisor-database-gateway"}
            ),
            pod_selector=client.V1LabelSelector(
                match_labels={
                    "sandbox.gvisor.dev/database-gateway": "true",
                    "gvisor-sandbox/tenant": tenant,
                }
            ),
        )
        networking.read_namespaced_network_policy.return_value = SimpleNamespace(
            spec=SimpleNamespace(egress=[client.V1NetworkPolicyEgressRule(to=[peer])])
        )
        return tenant, record, core, apps, networking, MagicMock(), peer

    def test_completed_migration_retargets_policy_rolls_sandboxes_and_deletes_legacy(self) -> None:
        tenant, record, core, apps, networking, policy_api, peer = self._objects()
        access = MagicMock()
        access.environment.return_value = {"PGUSER": f"tenant_{tenant}"}
        platform = MagicMock()
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(migration, "load_tenant_database", return_value=MagicMock()),
            patch.object(migration, "reconcile_database_gateway", return_value=access),
            patch.object(migration, "SandboxPlatform", return_value=platform) as platform_class,
            patch.object(migration, "delete_legacy_tenant_gateway") as cleanup,
        ):
            status = migration.migrate_record(
                record,
                core=core,
                apps=apps,
                networking=networking,
                policy_api=policy_api,
            )

        self.assertEqual(status, "completed")
        self.assertEqual(peer.pod_selector.match_labels["gvisor-sandbox/tenant"], tenant)
        self.assertEqual(networking.patch_namespaced_network_policy.call_count, 2)
        final_egress = networking.patch_namespaced_network_policy.call_args.args[2]["spec"]["egress"]
        self.assertEqual(
            final_egress[0].to[0].pod_selector.match_labels,
            {
                "sandbox.gvisor.dev/database-gateway": "true",
                "sandbox.gvisor.dev/gateway-scope": "shared",
            },
        )
        platform.configure_database_proxy.assert_called_once()
        self.assertEqual(
            platform_class.call_args.kwargs["checkpoint_helper_config_map"],
            migration.CUDA_CHECKPOINT_CONFIG_MAP,
        )
        cleanup.assert_called_once_with(core, apps, networking, policy_api, tenant)

    def test_running_standalone_sandbox_defers_legacy_cleanup(self) -> None:
        tenant, record, core, apps, networking, policy_api, _ = self._objects()
        standalone = MagicMock(
            metadata=MagicMock(
                owner_references=[],
                annotations={
                    "sandbox.platform/spec": '{"database_proxy":{"upstream_host":"tenant-old.gvisor-database-gateway.svc.cluster.local"}}'
                },
            )
        )
        core.list_namespaced_pod.side_effect = [
            MagicMock(items=[standalone]),
            MagicMock(items=[]),
        ]
        access = MagicMock()
        access.environment.return_value = {}
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(migration, "load_tenant_database", return_value=MagicMock()),
            patch.object(migration, "reconcile_database_gateway", return_value=access),
            patch.object(migration, "SandboxPlatform", return_value=MagicMock()),
            patch.object(migration, "delete_legacy_tenant_gateway") as cleanup,
        ):
            status = migration.migrate_record(
                record,
                core=core,
                apps=apps,
                networking=networking,
                policy_api=policy_api,
            )

        self.assertEqual(status, "shared-ready-legacy-retained-for-running-disposable-sandbox")
        retained_egress = networking.patch_namespaced_network_policy.call_args.args[2]["spec"]["egress"]
        self.assertEqual(len(retained_egress[0].to), 2)
        apps.patch_namespaced_deployment.assert_called_once_with(
            f"tenant-{tenant}",
            "gvisor-database-gateway",
            {
                "metadata": {
                    "annotations": {migration.MIGRATION_READY_ANNOTATION: "true"}
                }
            },
        )
        cleanup.assert_not_called()

    def test_shared_gateway_standalone_does_not_retain_legacy_compute(self) -> None:
        tenant, record, core, apps, networking, policy_api, _ = self._objects()
        standalone = MagicMock(
            metadata=MagicMock(
                owner_references=[],
                annotations={
                    "sandbox.platform/spec": '{"database_proxy":{"upstream_host":"database-gateway.gvisor-database-gateway.svc.cluster.local"}}'
                },
            )
        )
        core.list_namespaced_pod.side_effect = [
            MagicMock(items=[standalone]),
            MagicMock(items=[]),
        ]
        access = MagicMock()
        access.environment.return_value = {}
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(migration, "load_tenant_database", return_value=MagicMock()),
            patch.object(migration, "reconcile_database_gateway", return_value=access),
            patch.object(migration, "SandboxPlatform", return_value=MagicMock()),
            patch.object(migration, "delete_legacy_tenant_gateway") as cleanup,
        ):
            status = migration.migrate_record(
                record,
                core=core,
                apps=apps,
                networking=networking,
                policy_api=policy_api,
            )

        self.assertEqual(status, "completed")
        cleanup.assert_called_once_with(core, apps, networking, policy_api, tenant)

    def test_reaper_deletes_only_marked_legacy_gateway_without_clients(self) -> None:
        tenant, _, core, apps, networking, policy_api, _ = self._objects()
        apps.list_namespaced_deployment.return_value.items = [
            SimpleNamespace(
                metadata=SimpleNamespace(
                    name=f"tenant-{tenant}",
                    annotations={migration.MIGRATION_READY_ANNOTATION: "true"},
                )
            )
        ]
        core.list_namespaced_pod.return_value.items = []
        with patch.object(migration, "delete_legacy_tenant_gateway") as cleanup:
            results = migration.cleanup_retired_legacy_gateways(
                core=core,
                apps=apps,
                networking=networking,
                policy_api=policy_api,
            )

        self.assertEqual(results, {tenant: "deleted"})
        cleanup.assert_called_once_with(core, apps, networking, policy_api, tenant)
        final_egress = networking.patch_namespaced_network_policy.call_args.args[2]["spec"]["egress"]
        self.assertEqual(
            final_egress[0].to[0].pod_selector.match_labels,
            {
                "sandbox.gvisor.dev/database-gateway": "true",
                "sandbox.gvisor.dev/gateway-scope": "shared",
            },
        )


if __name__ == "__main__":
    unittest.main()
