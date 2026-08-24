from __future__ import annotations

import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from gvisor_checkpoint import helper
from gvisor_checkpoint.controller import (
    LATEST_PREFIX,
    RECOVERY_REQUEST_ANNOTATION,
    CheckpointController,
    _parse_helper_result,
)
from gvisor_sandbox import GPU, SandboxPlatform, SandboxSpec


class CheckpointPlatformTests(unittest.TestCase):
    def test_checkpoint_request_is_namespaced_and_server_derived(self) -> None:
        platform = SandboxPlatform(namespace="tenant-a")
        apps = MagicMock()
        custom = MagicMock()
        custom.create_namespaced_custom_object.side_effect = lambda *args: args[-1]
        with (
            patch.object(platform, "_apps_api", return_value=apps),
            patch.object(platform, "_custom_api", return_value=custom),
            patch("gvisor_sandbox.platform.uuid.uuid4", return_value=SimpleNamespace(hex="abcdef123456")),
        ):
            request = platform.request_checkpoint("demo", stop=True)

        self.assertEqual(request["metadata"]["namespace"], "tenant-a")
        self.assertEqual(request["metadata"]["name"], "demo-abcdef1234")
        self.assertEqual(request["spec"], {"sandbox": "demo", "operation": "checkpoint", "stopAfterCheckpoint": True})

    def test_latest_checkpoint_exposes_only_controller_annotations(self) -> None:
        platform = SandboxPlatform(namespace="tenant-a")
        deployment = SimpleNamespace(
            metadata=SimpleNamespace(
                annotations={
                    "sandbox.gvisor.dev/checkpoint-s3Key": "checkpoints/a",
                    "untrusted.example/value": "ignored",
                }
            )
        )
        apps = MagicMock()
        apps.read_namespaced_deployment.return_value = deployment
        with patch.object(platform, "_apps_api", return_value=apps):
            self.assertEqual(platform.latest_checkpoint("demo"), {"s3Key": "checkpoints/a"})

    def test_gpu_sandbox_injects_pinned_cuda_checkpoint_helper(self) -> None:
        platform = SandboxPlatform(
            namespace="tenant-a",
            checkpoint_restore_enabled=True,
            checkpoint_helper_image="registry.example/checkpoint@sha256:abc",
        )
        deployment = platform._deployment(
            "gpu-demo",
            SandboxSpec(gpu=GPU.from_type("nvidia-l4")),
            replicas=1,
        )

        annotations = deployment.spec.template.metadata.annotations
        self.assertEqual(annotations["karpenter.sh/do-not-disrupt"], "true")
        cpu_features = set(annotations["dev.gvisor.internal.cpufeatures"].split(","))
        self.assertIn("avx2", cpu_features)
        self.assertNotIn("mpx", cpu_features)
        # Linux exposes these /proc/cpuinfo aliases on some EC2 shapes, but
        # runsc rejects them as annotation values and exits before pod startup.
        self.assertTrue(cpu_features.isdisjoint({"constant_tsc", "rep_good", "nopl", "cpuid"}))
        self.assertEqual(
            annotations["dev.gvisor.internal.checkpoint.cuda-checkpoint-path"],
            "/opt/gvisor-checkpoint/cuda-checkpoint",
        )
        self.assertFalse(deployment.spec.template.spec.init_containers)
        helper_volume = next(
            item
            for item in deployment.spec.template.spec.volumes
            if item.name == "gvisor-checkpoint-tools"
        )
        self.assertEqual(helper_volume.config_map.name, "gvisor-cuda-checkpoint-707fa7f54136")
        self.assertEqual(helper_volume.config_map.items[0].key, "cuda-checkpoint")
        self.assertEqual(helper_volume.config_map.items[0].mode, 0o555)
        mount = next(
            item
            for item in deployment.spec.template.spec.containers[0].volume_mounts
            if item.name == "gvisor-checkpoint-tools"
        )
        self.assertTrue(mount.read_only)

    def test_gpu_checkpoint_requires_valid_helper_config_map(self) -> None:
        platform = SandboxPlatform(
            namespace="tenant-a",
            checkpoint_restore_enabled=True,
            checkpoint_helper_config_map="",
        )
        with self.assertRaisesRegex(ValueError, "ConfigMap"):
            platform._deployment(
                "gpu-demo",
                SandboxSpec(gpu=GPU.from_type("nvidia-l4")),
                replicas=1,
            )


class CheckpointHelperTests(unittest.TestCase):
    def test_safe_extract_rejects_path_traversal(self) -> None:
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w") as archive:
            member = tarfile.TarInfo("checkpoint/../../escape")
            member.size = 1
            archive.addfile(member, io.BytesIO(b"x"))
        data.seek(0)
        with (
            tempfile.TemporaryDirectory() as destination,
            tarfile.open(fileobj=data, mode="r:") as archive,
            self.assertRaisesRegex(ValueError, "path traversal"),
        ):
            helper._extract_kubelet_checkpoint(archive, Path(destination))

    def test_safe_extract_rejects_links(self) -> None:
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w") as archive:
            member = tarfile.TarInfo("checkpoint/link")
            member.type = tarfile.SYMTYPE
            member.linkname = "/etc/passwd"
            archive.addfile(member)
        data.seek(0)
        with (
            tempfile.TemporaryDirectory() as destination,
            tarfile.open(fileobj=data, mode="r:") as archive,
            self.assertRaisesRegex(ValueError, "unsupported link"),
        ):
            helper._extract_kubelet_checkpoint(archive, Path(destination))

    def test_extracts_only_runsc_checkpoint_directory(self) -> None:
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w") as archive:
            checkpoint = tarfile.TarInfo("checkpoint/checkpoint.img")
            checkpoint.size = 5
            archive.addfile(checkpoint, io.BytesIO(b"state"))
            ignored = tarfile.TarInfo("status.dump")
            ignored.size = 7
            archive.addfile(ignored, io.BytesIO(b"ignored"))
        data.seek(0)
        with tempfile.TemporaryDirectory() as destination, tarfile.open(fileobj=data, mode="r:") as archive:
            root = helper._extract_kubelet_checkpoint(archive, Path(destination))
            self.assertEqual((Path(destination) / root / "checkpoint.img").read_bytes(), b"state")
            self.assertFalse((Path(destination) / root / "status.dump").exists())


class CheckpointControllerTests(unittest.TestCase):
    def test_periodic_checkpoint_skips_pod_whose_spot_node_disappeared(self) -> None:
        class NotFound(Exception):
            status = 404

        controller = CheckpointController.__new__(CheckpointController)
        deployment = SimpleNamespace(
            metadata=SimpleNamespace(namespace="tenant-a", name="demo"),
            spec=SimpleNamespace(replicas=1),
        )
        pod = SimpleNamespace(
            metadata=SimpleNamespace(deletion_timestamp=None),
            spec=SimpleNamespace(node_name="deleted-spot-node"),
        )
        controller.apps = MagicMock()
        controller.apps.list_deployment_for_all_namespaces.return_value.items = [deployment]
        controller.core = MagicMock()
        controller.core.list_namespaced_pod.return_value.items = [pod]
        controller.core.read_node.side_effect = NotFound()
        controller.custom = MagicMock()

        controller._schedule_periodic_checkpoints()

        controller.custom.list_namespaced_custom_object.assert_not_called()

    def test_helper_log_mapping_fallback_is_literal_only(self) -> None:
        self.assertEqual(
            _parse_helper_result("{'sha256': 'abc', 'size': 42}"),
            {"sha256": "abc", "size": 42},
        )

    def test_kubelet_checkpoint_uses_kubernetes_36_response_map(self) -> None:
        calls: list[dict[str, object]] = []

        class Kubernetes36Client:
            def call_api(
                self,
                resource_path,
                method,
                *,
                response_types_map=None,
                **kwargs,
            ):
                calls.append(
                    {
                        "resource_path": resource_path,
                        "method": method,
                        "response_types_map": response_types_map,
                        **kwargs,
                    }
                )
                return "/var/lib/criu-dumps/runsc-test"

        controller = CheckpointController.__new__(CheckpointController)
        controller.api_client = Kubernetes36Client()

        result = controller._kubelet_checkpoint("node-a", "tenant-a", "pod-a")

        self.assertEqual(result, "/var/lib/criu-dumps/runsc-test")
        self.assertEqual(calls[0]["response_types_map"], {"200": "str", "default": "str"})
        self.assertEqual(
            calls[0]["path_params"],
            {"node": "node-a", "namespace": "tenant-a", "pod": "pod-a"},
        )

    def test_workspace_zone_is_derived_from_bound_pv(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.core = MagicMock()
        controller.core.read_namespaced_persistent_volume_claim.return_value = SimpleNamespace(
            spec=SimpleNamespace(volume_name="pv-a")
        )
        expression = SimpleNamespace(
            key="topology.kubernetes.io/zone", operator="In", values=["us-east-1b"]
        )
        controller.core.read_persistent_volume.return_value = SimpleNamespace(
            spec=SimpleNamespace(
                node_affinity=SimpleNamespace(
                    required=SimpleNamespace(
                        node_selector_terms=[SimpleNamespace(match_expressions=[expression])]
                    )
                )
            )
        )
        deployment = SimpleNamespace(
            spec=SimpleNamespace(
                template=SimpleNamespace(
                    spec=SimpleNamespace(
                        volumes=[
                            SimpleNamespace(
                                persistent_volume_claim=SimpleNamespace(claim_name="workspace")
                            )
                        ]
                    )
                )
            )
        )

        self.assertEqual(controller._workspace_zone(deployment, "tenant-a"), "us-east-1b")

    def test_unmanaged_deployment_is_rejected(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.apps = MagicMock()
        controller.apps.read_namespaced_deployment.return_value = SimpleNamespace(
            metadata=SimpleNamespace(labels={})
        )
        with self.assertRaises(PermissionError):
            controller._managed_deployment("tenant-a", "not-a-sandbox")

    def test_spot_event_creates_idempotent_resume_request(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(
            interruption_queue_url="https://sqs.example/interruptions"
        )
        controller.sqs = MagicMock()
        controller._heartbeat = MagicMock()
        controller.api_client = MagicMock()
        controller.api_client.sanitize_for_serialization.side_effect = lambda value: value
        event = {
            "id": "event-1",
            "detail-type": "EC2 Spot Instance Interruption Warning",
            "detail": {"instance-id": "i-0123abcdef"},
        }
        controller.sqs.receive_message.return_value = {
            "Messages": [{"Body": json.dumps(event), "ReceiptHandle": "receipt"}]
        }
        controller.core = MagicMock()
        controller.core.list_node.return_value.items = [
            SimpleNamespace(
                metadata=SimpleNamespace(name="node-a"),
                spec=SimpleNamespace(provider_id="aws:///us-east-1a/i-0123abcdef", taints=[]),
            )
        ]
        controller.core.list_pod_for_all_namespaces.return_value.items = [
            SimpleNamespace(
                metadata=SimpleNamespace(
                    name="demo-pod",
                    namespace="tenant-a",
                    deletion_timestamp=None,
                    labels={"sandbox.platform/name": "demo"},
                )
            )
        ]
        controller.custom = MagicMock()

        controller._drain_interruption_events()

        body = controller.custom.create_namespaced_custom_object.call_args.args[-1]
        self.assertEqual(body["spec"]["sandbox"], "demo")
        self.assertTrue(body["spec"]["stopAfterCheckpoint"])
        self.assertTrue(body["spec"]["resumeAfterCheckpoint"])
        self.assertTrue(body["spec"]["reason"].startswith("spot-"))
        node_patch = controller.core.patch_node.call_args.args[1]
        self.assertEqual(
            node_patch["spec"]["taints"],
            [{"key": "sandbox.gvisor.dev/spot-interruption", "value": "ce36863f51b6", "effect": "NoSchedule"}],
        )
        controller.sqs.delete_message.assert_called_once()

    def test_spot_checkpoint_reuses_last_durable_ebs_snapshot(self) -> None:
        annotations = {
            f"{LATEST_PREFIX}ebsSnapshotId": "snap-0123abc",
            f"{LATEST_PREFIX}ebsSnapshotCopies": '{"us-west-2":"snap-0456def"}',
        }
        self.assertEqual(
            CheckpointController._previous_snapshot_metadata(annotations),
            {
                "ebsSnapshotId": "snap-0123abc",
                "ebsSnapshotCopies": '{"us-west-2":"snap-0456def"}',
            },
        )

    def test_running_request_reuses_its_durable_checkpoint_metadata(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.apps = MagicMock()
        key = "checkpoints/tenant-a/demo/request-uid.tar"
        controller.apps.read_namespaced_deployment.return_value = SimpleNamespace(
            metadata=SimpleNamespace(
                labels={"sandbox.platform/managed": "true", "sandbox.platform/kind": "sandbox"},
                annotations={
                    f"{LATEST_PREFIX}s3Bucket": "bucket-a",
                    f"{LATEST_PREFIX}s3Key": key,
                    f"{LATEST_PREFIX}sha256": "a" * 64,
                    f"{LATEST_PREFIX}runtimeRelease": "20260817.0",
                    f"{LATEST_PREFIX}restoreFormat": "directory-v1",
                    f"{LATEST_PREFIX}image": "python:3.12-slim",
                },
            )
        )

        result = controller._checkpoint_metadata_for_request(
            {
                "metadata": {"namespace": "tenant-a", "uid": "request-uid"},
                "spec": {"sandbox": "demo"},
            }
        )

        self.assertIsNotNone(result)
        self.assertEqual(result["s3Key"], key)

    def test_restore_destination_replaces_stale_active_node(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.apps = MagicMock()

        controller._set_active_node("tenant-a", "demo", "node-b")

        controller.apps.patch_namespaced_deployment.assert_called_once_with(
                    "demo",
                    "tenant-a",
                    {
                        "metadata": {
                            "annotations": {
                                "sandbox.gvisor.dev/active-node": "node-b",
                                RECOVERY_REQUEST_ANNOTATION: None,
                            }
                        }
                    },
                )

    def test_missing_node_creates_one_deterministic_recovery_request(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.apps = MagicMock()
        controller.core = MagicMock()
        controller.custom = MagicMock()
        deployment = SimpleNamespace(
            metadata=SimpleNamespace(
                name="demo",
                namespace="tenant-a",
                annotations={
                    "sandbox.gvisor.dev/active-node": "node-gone",
                    f"{LATEST_PREFIX}s3Key": "checkpoints/tenant-a/demo/checkpoint.tar",
                },
            ),
            spec=SimpleNamespace(
                replicas=1,
                template=SimpleNamespace(spec=SimpleNamespace(node_name="node-gone")),
            ),
        )
        controller.apps.list_deployment_for_all_namespaces.return_value.items = [deployment]
        not_found = RuntimeError("node missing")
        not_found.status = 404  # type: ignore[attr-defined]
        controller.core.read_node.side_effect = not_found

        controller._recover_missing_nodes()

        request = controller.custom.create_namespaced_custom_object.call_args.args[-1]
        self.assertEqual(request["metadata"]["name"], "demo-recovery-0d4e8301fc")
        self.assertEqual(request["spec"]["reason"], "source-node-lost")
        guard = controller.apps.patch_namespaced_deployment.call_args.args[2]
        self.assertEqual(
            guard["metadata"]["annotations"][RECOVERY_REQUEST_ANNOTATION],
            request["metadata"]["name"],
        )
        controller.apps.patch_namespaced_deployment_scale.assert_called_once_with(
            "demo", "tenant-a", {"spec": {"replicas": 0}}
        )

    def test_missing_node_recovery_guard_prevents_retry_loop(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.apps = MagicMock()
        controller.core = MagicMock()
        controller.custom = MagicMock()
        controller.apps.list_deployment_for_all_namespaces.return_value.items = [
            SimpleNamespace(
                metadata=SimpleNamespace(
                    name="demo",
                    namespace="tenant-a",
                    annotations={
                        "sandbox.gvisor.dev/active-node": "node-gone",
                        f"{LATEST_PREFIX}s3Key": "checkpoints/demo.tar",
                        RECOVERY_REQUEST_ANNOTATION: "demo-recovery-existing",
                    },
                ),
                spec=SimpleNamespace(
                    replicas=1,
                    template=SimpleNamespace(spec=SimpleNamespace(node_name="node-gone")),
                ),
            )
        ]

        controller._recover_missing_nodes()

        controller.core.read_node.assert_not_called()
        controller.custom.create_namespaced_custom_object.assert_not_called()

    def test_cross_az_helper_excludes_source_zone(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(
            bucket="checkpoint-bucket",
            helper_namespace="gvisor-checkpoint-system",
            service_account="checkpoint-controller",
            image="registry.example/checkpoint@sha256:abc",
        )
        controller.core = MagicMock()
        controller._wait_helper = MagicMock(
            return_value=SimpleNamespace(
                status=SimpleNamespace(phase="Succeeded"),
                spec=SimpleNamespace(node_name="node-c"),
            )
        )
        controller.core.read_namespaced_pod_log.return_value = json.dumps(
            {"hostPath": "/var/lib/criu-dumps/checkpoint-a", "sha256": "a" * 64}
        )
        deployment = SimpleNamespace(
            spec=SimpleNamespace(
                template=SimpleNamespace(
                    spec=SimpleNamespace(
                        node_selector={"sandbox.gvisor.dev/profile": "cpu"},
                        containers=[SimpleNamespace(resources=None)],
                    )
                )
            )
        )

        result = controller._run_helper(
            "download",
            None,
            "tenant-a",
            "demo",
            key="checkpoints/demo.tar",
            sha256="a" * 64,
            deployment=deployment,
            runtime_release="20260817.0",
            excluded_zone="us-east-1a",
            capacity_type="on-demand",
            timeout=17,
        )

        helper = controller.core.create_namespaced_pod.call_args.args[1]
        requirement = (
            helper.spec.affinity.node_affinity.required_during_scheduling_ignored_during_execution
            .node_selector_terms[0]
            .match_expressions[0]
        )
        self.assertEqual(requirement.key, "topology.kubernetes.io/zone")
        self.assertEqual(requirement.operator, "NotIn")
        self.assertEqual(requirement.values, ["us-east-1a"])
        self.assertEqual(helper.spec.node_selector["karpenter.sh/capacity-type"], "on-demand")
        controller._wait_helper.assert_called_once_with(helper.metadata.name, 17)
        self.assertEqual(result["nodeName"], "node-c")

    def test_restore_node_reservation_prevents_karpenter_disruption(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(
            helper_namespace="gvisor-checkpoint-system",
            image="registry.example/checkpoint@sha256:abc",
        )
        controller.core = MagicMock()

        name = controller._reserve_restore_node("node-c")

        reservation = controller.core.create_namespaced_pod.call_args.args[1]
        self.assertEqual(name, reservation.metadata.name)
        self.assertEqual(reservation.spec.node_name, "node-c")
        self.assertEqual(
            reservation.metadata.annotations["karpenter.sh/do-not-disrupt"], "true"
        )
        self.assertFalse(reservation.spec.automount_service_account_token)

    def test_workspace_migration_restores_snapshot_in_destination_zone(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(restore_timeout_seconds=900)
        controller.core = MagicMock()
        controller.apps = MagicMock()
        controller.ec2 = MagicMock()
        controller._heartbeat = MagicMock()
        controller._wait_snapshot_completed = MagicMock()
        controller._wait_volume_available = MagicMock()
        source_pvc = SimpleNamespace(
            metadata=SimpleNamespace(
                labels={
                    "gvisor-sandbox/owner": "tenant-1",
                    "gvisor-sandbox/storage": "default",
                    "gvisor-sandbox/kind": "user-storage",
                }
            ),
            spec=SimpleNamespace(
                access_modes=["ReadWriteOnce"],
                storage_class_name="gp3",
                volume_mode="Filesystem",
            )
        )
        binding = {
            "pvcName": "workspace-a",
            "pvc": source_pvc,
            "volumeId": "vol-0123abc",
            "zone": "us-east-1a",
            "fsType": "ext4",
        }
        controller._workspace_binding = MagicMock(return_value=binding)
        controller.ec2.describe_volumes.return_value = {
            "Volumes": [
                {"VolumeType": "gp3", "Size": 8, "Iops": 3000, "Throughput": 125}
            ]
        }
        controller.ec2.create_volume.return_value = {"VolumeId": "vol-0456def"}
        controller.core.read_namespaced_persistent_volume_claim.return_value = SimpleNamespace(
            status=SimpleNamespace(phase="Bound")
        )
        consumer = SimpleNamespace(
            metadata=SimpleNamespace(name="demo"),
            spec=SimpleNamespace(
                template=SimpleNamespace(
                    spec=SimpleNamespace(
                        volumes=[
                            SimpleNamespace(
                                name="workspace",
                                persistent_volume_claim=SimpleNamespace(
                                    claim_name="workspace-a"
                                ),
                            )
                        ]
                    )
                )
            ),
        )
        controller.apps.list_namespaced_deployment.return_value.items = [consumer]

        result = controller._migrate_workspace(
            SimpleNamespace(),
            "tenant-a",
            "demo",
            "us-east-1c",
            "snap-0123abc",
            "request-uid",
        )

        create_volume = controller.ec2.create_volume.call_args.kwargs
        self.assertEqual(create_volume["AvailabilityZone"], "us-east-1c")
        self.assertEqual(create_volume["SnapshotId"], "snap-0123abc")
        self.assertEqual(create_volume["VolumeType"], "gp3")
        pv = controller.core.create_persistent_volume.call_args.args[0]
        self.assertEqual(pv["spec"]["csi"]["volumeHandle"], "vol-0456def")
        self.assertEqual(
            pv["spec"]["nodeAffinity"]["required"]["nodeSelectorTerms"][0]
            ["matchExpressions"][0]["values"],
            ["us-east-1c"],
        )
        deployment_patch = controller.apps.patch_namespaced_deployment.call_args.args[2]
        pvc = controller.core.create_namespaced_persistent_volume_claim.call_args.args[1]
        self.assertEqual(pvc["metadata"]["labels"]["gvisor-sandbox/storage"], "default")
        self.assertEqual(pvc["metadata"]["labels"]["sandbox.gvisor.dev/migrated"], "true")
        replacement = deployment_patch["spec"]["template"]["spec"]["volumes"][0]
        self.assertEqual(replacement["persistentVolumeClaim"]["claimName"], result["newPvcName"])
        self.assertEqual(result["newVolumeId"], "vol-0456def")


if __name__ == "__main__":
    unittest.main()
