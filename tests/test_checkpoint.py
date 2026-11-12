from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from kubernetes import client

from gvisor_checkpoint import helper
from gvisor_checkpoint.controller import (
    ACTIVE_NODE_ANNOTATION,
    CHECKPOINT_RESERVATION_TAINT,
    LATEST_PREFIX,
    OUT_OF_SERVICE_TAINT,
    RECOVERY_REQUEST_ANNOTATION,
    SPOT_TAINT_KEY,
    WEDGED_RUNTIME_REASON,
    CheckpointController,
    ControllerConfig,
    _parse_helper_result,
)
from gvisor_sandbox import GPU, SandboxPlatform, SandboxSpec
from gvisor_sandbox.platform import PROCESS_SUPERVISOR_SCRIPTS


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

    def test_concurrent_restore_request_returns_existing_inflight_operation(self) -> None:
        platform = SandboxPlatform(namespace="tenant-a")
        deployment = SimpleNamespace(
            metadata=SimpleNamespace(
                annotations={
                    "sandbox.gvisor.dev/checkpoint-s3Key": "checkpoints/tenant-a/demo/id.tar",
                    "sandbox.gvisor.dev/checkpoint-sha256": "a" * 64,
                }
            )
        )
        apps = MagicMock()
        apps.read_namespaced_deployment.return_value = deployment
        conflict = Exception("already exists")
        conflict.status = 409  # type: ignore[attr-defined]
        existing = {
            "metadata": {"name": "existing", "uid": "request-uid"},
            "spec": {"sandbox": "demo", "operation": "restore"},
            "status": {"phase": "Running"},
        }
        custom = MagicMock()
        custom.create_namespaced_custom_object.side_effect = conflict
        custom.get_namespaced_custom_object.return_value = existing

        with (
            patch.object(platform, "_apps_api", return_value=apps),
            patch.object(platform, "_custom_api", return_value=custom),
        ):
            result = platform.request_restore("demo")

        self.assertIs(result, existing)
        custom.create_namespaced_custom_object.assert_called_once()
        custom.get_namespaced_custom_object.assert_called_once()

    def test_terminal_restore_request_advances_deterministic_retry_chain(self) -> None:
        platform = SandboxPlatform(namespace="tenant-a")
        deployment = SimpleNamespace(
            metadata=SimpleNamespace(
                annotations={
                    "sandbox.gvisor.dev/checkpoint-s3Key": "checkpoints/tenant-a/demo/id.tar",
                    "sandbox.gvisor.dev/checkpoint-sha256": "a" * 64,
                }
            )
        )
        apps = MagicMock()
        apps.read_namespaced_deployment.return_value = deployment
        conflict = Exception("already exists")
        conflict.status = 409  # type: ignore[attr-defined]
        custom = MagicMock()
        custom.create_namespaced_custom_object.side_effect = [
            conflict,
            {"metadata": {"name": "retry"}},
        ]
        custom.get_namespaced_custom_object.return_value = {
            "metadata": {"name": "completed", "uid": "completed-uid"},
            "spec": {"sandbox": "demo", "operation": "restore"},
            "status": {"phase": "Failed"},
        }

        with (
            patch.object(platform, "_apps_api", return_value=apps),
            patch.object(platform, "_custom_api", return_value=custom),
        ):
            platform.request_restore("demo")

        self.assertEqual(custom.create_namespaced_custom_object.call_count, 2)
        first = custom.create_namespaced_custom_object.call_args_list[0].args[-1]
        retry = custom.create_namespaced_custom_object.call_args_list[1].args[-1]
        self.assertNotEqual(first["metadata"]["name"], retry["metadata"]["name"])
        self.assertLessEqual(len(retry["metadata"]["name"]), 63)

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
        self.assertEqual(
            annotations["dev.gvisor.internal.checkpoint.cuda-checkpoint-sequential"],
            "true",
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
    def test_nvidia_driver_version_is_read_from_host_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            version = root / "proc" / "driver" / "nvidia" / "version"
            version.parent.mkdir(parents=True)
            version.write_text(
                "NVRM version: NVIDIA UNIX Open Kernel Module 590.48.01 Release Build",
                encoding="utf-8",
            )
            with patch.object(helper, "NVIDIA_DRIVER_ROOT", root):
                self.assertEqual(helper._nvidia_driver_version(), "590.48.01")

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
    @staticmethod
    def _add_restore_compatibility_metadata(
        controller: CheckpointController,
        deployment: SimpleNamespace,
        annotations: dict[str, str],
    ) -> None:
        template = deployment.spec.template
        if not hasattr(template, "metadata"):
            template.metadata = SimpleNamespace(annotations={})
        container = template.spec.containers[0]
        if not hasattr(container, "name"):
            container.name = "sandbox"
        if not hasattr(container, "command"):
            container.command = ["sh", "-c", PROCESS_SUPERVISOR_SCRIPTS["v2"]]
        supervisor_sha = CheckpointController._supervisor_identity(
            template.spec, template.metadata.annotations
        )[1]
        annotations.update(
            {
                f"{LATEST_PREFIX}podSpecSha256": controller._checkpoint_spec_digest(
                    template.spec
                ),
                f"{LATEST_PREFIX}supervisorVersion": "v2",
                f"{LATEST_PREFIX}supervisorSha256": supervisor_sha,
            }
        )

    @staticmethod
    def _gpu_deployment() -> SimpleNamespace:
        return SimpleNamespace(
            spec=SimpleNamespace(
                template=SimpleNamespace(
                    spec=SimpleNamespace(
                        node_selector={
                            "accelerator": "nvidia-gpu",
                            "karpenter.k8s.aws/instance-family": "g6",
                        },
                        containers=[
                            SimpleNamespace(
                                resources=SimpleNamespace(limits={"nvidia.com/gpu": "1"})
                            )
                        ],
                    )
                )
            )
        )

    def test_gpu_compatibility_requires_same_driver_and_type(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        deployment = self._gpu_deployment()
        expected = controller._gpu_compatibility(
            deployment,
            {"nvidia.com/gpu.product": "NVIDIA L4"},
            "590.48.01",
        )
        destination = SimpleNamespace(
            metadata=SimpleNamespace(labels={"nvidia.com/gpu.product": "NVIDIA L4"})
        )

        controller._verify_gpu_compatibility(
            deployment,
            expected,
            destination,
            {"nvidiaDriverVersion": "590.48.01"},
        )
        with self.assertRaisesRegex(RuntimeError, "driver"):
            controller._verify_gpu_compatibility(
                deployment,
                expected,
                destination,
                {"nvidiaDriverVersion": "580.95.05"},
            )
        deployment.spec.template.spec.node_selector[
            "karpenter.k8s.aws/instance-family"
        ] = "g5"
        with self.assertRaisesRegex(RuntimeError, "GPU type changed"):
            controller._verify_gpu_compatibility(
                deployment,
                expected,
                destination,
                {"nvidiaDriverVersion": "590.48.01"},
            )

    def test_restored_pod_is_thawed_once_as_soon_as_it_is_ready(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(restore_stabilization_seconds=10)
        controller._heartbeat = MagicMock()
        ready = SimpleNamespace(
            metadata=SimpleNamespace(uid="uid-1", name="pod-1", deletion_timestamp=None),
            status=SimpleNamespace(
                phase="Running",
                conditions=[SimpleNamespace(type="Ready", status="True")],
                container_statuses=[SimpleNamespace(restart_count=0, state=SimpleNamespace(terminated=None))],
            ),
        )
        controller.core = MagicMock()
        controller.core.list_namespaced_pod.return_value.items = [ready]
        clock = iter(range(0, 1000, 5))
        thawed = []
        with patch("gvisor_checkpoint.controller.time.monotonic", lambda: next(clock)), patch(
            "gvisor_checkpoint.controller.time.sleep"
        ):
            pod = controller._wait_pod_ready("ns", "sb", 600, on_first_ready=thawed.append)

        self.assertIs(pod, ready)
        # Thawed on the first Ready observation, before stabilization, exactly once.
        self.assertEqual(thawed, [ready])

    def test_restore_wait_requires_stable_ready_pod(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(restore_stabilization_seconds=10)
        controller._heartbeat = MagicMock()
        pod = SimpleNamespace(
            metadata=SimpleNamespace(
                name="restored-pod",
                uid="restored-uid",
                deletion_timestamp=None,
            ),
            status=SimpleNamespace(
                phase="Running",
                conditions=[SimpleNamespace(type="Ready", status="True")],
                container_statuses=[
                    SimpleNamespace(
                        restart_count=0,
                        state=SimpleNamespace(terminated=None, waiting=None),
                    )
                ],
            ),
        )
        controller.core = MagicMock()
        controller.core.list_namespaced_pod.return_value.items = [pod]

        with (
            patch(
                "gvisor_checkpoint.controller.time.monotonic",
                side_effect=[0, 0, 0, 5, 5, 11, 11],
            ),
            patch("gvisor_checkpoint.controller.time.sleep"),
        ):
            restored = controller._wait_pod_ready("tenant-a", "demo", 60)

        self.assertIs(restored, pod)
        self.assertEqual(controller.core.list_namespaced_pod.call_count, 3)

    def test_helper_gets_fresh_execution_deadline_after_node_assignment(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(
            helper_namespace="gvisor-checkpoint-system",
            helper_progress_grace_seconds=100,
        )
        controller._heartbeat = MagicMock()
        unscheduled = SimpleNamespace(
            status=SimpleNamespace(phase="Pending"),
            spec=SimpleNamespace(node_name=None),
        )
        scheduled = SimpleNamespace(
            status=SimpleNamespace(phase="Pending"),
            spec=SimpleNamespace(node_name="node-a"),
        )
        succeeded = SimpleNamespace(
            status=SimpleNamespace(phase="Succeeded"),
            spec=SimpleNamespace(node_name="node-a"),
        )
        controller.core = MagicMock()
        controller.core.read_namespaced_pod.side_effect = [
            unscheduled,
            scheduled,
            succeeded,
        ]

        with (
            patch("gvisor_checkpoint.controller.time.monotonic", side_effect=[0, 9, 10]),
            patch("gvisor_checkpoint.controller.time.sleep"),
        ):
            result = controller._wait_helper("download", timeout=10)

        self.assertIs(result, succeeded)

    def test_stopping_checkpoint_freezes_compute_before_artifact_upload(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(
            bucket="checkpoint-bucket",
            checkpoint_cpu_timeout_seconds=180,
            checkpoint_gpu_timeout_seconds=900,
            spot_checkpoint_timeout_seconds=75,
            freeze_before_stop=True,
        )
        events: list[str] = []
        deployment = SimpleNamespace(
            metadata=SimpleNamespace(annotations={}),
            spec=SimpleNamespace(replicas=1),
        )
        pod = SimpleNamespace(
            metadata=SimpleNamespace(
                name="demo-pod",
                uid="pod-uid",
                annotations={},
                deletion_timestamp=None,
            ),
            spec=SimpleNamespace(
                node_name="node-a",
                runtime_class_name="gvisor",
                containers=[
                    SimpleNamespace(
                        name="sandbox",
                        image="python@sha256:test",
                        resources=None,
                        command=["sh", "-c", PROCESS_SUPERVISOR_SCRIPTS["v2"]],
                    )
                ],
            ),
            status=SimpleNamespace(
                phase="Running",
                conditions=[SimpleNamespace(type="Ready", status="True")],
                container_statuses=[
                    SimpleNamespace(
                        name="sandbox",
                        ready=True,
                        state=SimpleNamespace(running=SimpleNamespace()),
                    )
                ],
            ),
        )
        controller.core = MagicMock()
        controller.core.list_namespaced_pod.return_value.items = [pod]
        controller.core.read_namespaced_pod.return_value = pod
        deployment.spec.template = SimpleNamespace(spec=pod.spec)
        controller.core.read_node.return_value = SimpleNamespace(
            metadata=SimpleNamespace(
                labels={
                    "sandbox.gvisor.dev/runtime-release": "20260817.0",
                    "sandbox.gvisor.dev/restore-format": "directory-v1",
                    "karpenter.k8s.aws/instance-cpu-manufacturer": "amd",
                    "karpenter.k8s.aws/instance-generation": "7",
                }
            )
        )
        controller._managed_deployment = MagicMock(return_value=deployment)
        controller._reserve_restore_node = MagicMock(
            side_effect=lambda _node, **kwargs: events.append(f"reserve-intent={bool(kwargs.get('stop_intent_uid'))}")
            or "reservation"
        )
        controller._wait_reservation_ready = MagicMock(
            side_effect=lambda *_a, **_k: events.append("marker-ready") or True
        )
        controller._kubelet_checkpoint = MagicMock(
            side_effect=lambda *_args, **_kwargs: events.append("checkpoint")
        )
        # Processes are frozen before the dump so nothing written between the
        # dump and the stop reaches the volume and replays after restore.
        controller._signal_sandbox = MagicMock(
            side_effect=lambda _ns, _pod, signal, **_kwargs: events.append(f"signal-{signal}")
        )
        controller._stop_sandbox = MagicMock(
            side_effect=lambda *_args: events.append("stop")
        )
        controller._run_helper = MagicMock(
            side_effect=lambda *_args, **_kwargs: events.append("upload")
            or {
                "sha256": "a" * 64,
                "size": 123,
                "sourceFile": "checkpoint-demo.tar",
            }
        )
        controller._release_restore_node = MagicMock(
            side_effect=lambda _name: events.append("release")
        )
        controller._snapshot_workspace = MagicMock(
            side_effect=lambda *_args, **_kwargs: events.append("snapshot") or {}
        )
        controller._patch_checkpoint_metadata = MagicMock()
        controller._cleanup_host_checkpoint = MagicMock()
        controller._delete_previous_checkpoint = MagicMock()
        request = {
            "metadata": {"namespace": "tenant-a", "uid": "request-a"},
            "spec": {
                "sandbox": "demo",
                "operation": "checkpoint",
                "stopAfterCheckpoint": True,
            },
        }

        controller._checkpoint(request)

        self.assertEqual(
            events,
            ["reserve-intent=True", "marker-ready", "signal-STOP", "checkpoint", "stop", "upload", "release", "snapshot"],
        )
        self.assertEqual(
            controller._kubelet_checkpoint.call_args.kwargs["timeout_seconds"],
            180,
        )
        self.assertEqual(controller._signal_sandbox.call_args.kwargs["thaw_after_seconds"], 300)
        metadata = controller._patch_checkpoint_metadata.call_args.args[-1]
        self.assertEqual((metadata["cpuManufacturer"], metadata["cpuGeneration"]), ("amd", "7"))
        self.assertEqual(metadata["frozenForCheckpoint"], "true")
        self.assertEqual(metadata["stopIntent"], "true")

    def test_stale_periodic_checkpoint_is_completed_without_calling_kubelet(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller._managed_deployment = MagicMock(
            return_value=SimpleNamespace(
                metadata=SimpleNamespace(labels={}, annotations={}),
                spec=SimpleNamespace(replicas=0),
            )
        )
        controller._kubelet_checkpoint = MagicMock()

        result = controller._checkpoint(
            {
                "metadata": {"namespace": "tenant-a", "uid": "periodic-a"},
                "spec": {
                    "sandbox": "demo",
                    "operation": "checkpoint",
                    "stopAfterCheckpoint": False,
                    "reason": "periodic-spot-recovery-point",
                },
            }
        )

        self.assertTrue(result["skipped"])
        controller._kubelet_checkpoint.assert_not_called()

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
            status=SimpleNamespace(
                phase="Running",
                conditions=[SimpleNamespace(type="Ready", status="True")],
                container_statuses=[
                    SimpleNamespace(
                        name="sandbox",
                        ready=True,
                        state=SimpleNamespace(running=SimpleNamespace()),
                    )
                ],
            ),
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
        self.assertEqual(calls[0]["query_params"], [("timeout", 180)])
        self.assertEqual(calls[0]["_request_timeout"], 190)
        self.assertEqual(
            calls[0]["path_params"],
            {"node": "node-a", "namespace": "tenant-a", "pod": "pod-a"},
        )

    def test_gpu_and_spot_checkpoint_deadlines_reach_kubelet_with_legacy_client(self) -> None:
        class LegacyClient:
            def call_api(self, path, method, *, response_type=None, **kwargs):
                return {"response_type": response_type, **kwargs}

        controller = CheckpointController.__new__(CheckpointController)
        controller.api_client = LegacyClient()
        for timeout in (900, 75):
            with self.subTest(timeout=timeout):
                result = controller._kubelet_checkpoint("gpu-node", "tenant", "gpu-pod", timeout_seconds=timeout)
                self.assertEqual(result["response_type"], "str")
                self.assertEqual(result["query_params"], [("timeout", timeout)])
                self.assertEqual(result["_request_timeout"], timeout + 10)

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
            interruption_queue_url="https://sqs.example/interruptions",
            interruption_poll_seconds=5,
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
        self.assertEqual(
            node_patch["metadata"]["annotations"]["sandbox.gvisor.dev/spot-interruption-type"],
            "EC2 Spot Instance Interruption Warning",
        )
        controller.sqs.delete_message.assert_called_once()

    def test_spot_event_discards_instant_sandbox_without_checkpoint(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(
            interruption_queue_url="https://sqs.example/interruptions",
            interruption_poll_seconds=5,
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
        controller.apps = MagicMock()
        controller.core.list_node.return_value.items = [
            SimpleNamespace(
                metadata=SimpleNamespace(name="node-a"),
                spec=SimpleNamespace(provider_id="aws:///us-east-1a/i-0123abcdef", taints=[]),
            )
        ]
        controller.core.list_pod_for_all_namespaces.return_value.items = [
            SimpleNamespace(
                metadata=SimpleNamespace(
                    name="instant-pod",
                    namespace="tenant-a",
                    deletion_timestamp=None,
                    labels={
                        "sandbox.platform/name": "instant",
                        "gvisor-sandbox/startup-class": "instant",
                    },
                )
            )
        ]
        controller.custom = MagicMock()

        controller._drain_interruption_events()

        controller.core.patch_node.assert_called_once()
        controller.apps.patch_namespaced_deployment_scale.assert_called_once_with(
            "instant", "tenant-a", {"spec": {"replicas": 0}}
        )
        controller.core.delete_namespaced_pod.assert_called_once_with(
            "instant-pod", "tenant-a", grace_period_seconds=0
        )
        controller.custom.create_namespaced_custom_object.assert_not_called()
        controller.sqs.delete_message.assert_called_once()

    def test_drained_interrupted_karpenter_node_is_retired(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(spot_retire_grace_seconds=30)
        interrupted = SimpleNamespace(
            metadata=SimpleNamespace(
                name="node-a",
                deletion_timestamp=None,
                labels={"karpenter.sh/nodepool": "gvisor-cpu"},
                annotations={
                    "sandbox.gvisor.dev/spot-interruption-at": "2026-08-28T12:00:00+00:00",
                    "sandbox.gvisor.dev/spot-interruption-type": "EC2 Instance Rebalance Recommendation",
                },
            ),
            spec=SimpleNamespace(
                taints=[
                    SimpleNamespace(
                        key="sandbox.gvisor.dev/spot-interruption",
                        value="event",
                        effect="NoSchedule",
                    )
                ]
            ),
        )
        controller.core = MagicMock()
        controller.core.list_node.return_value.items = [interrupted]
        controller.core.list_pod_for_all_namespaces.return_value.items = [
            SimpleNamespace(
                metadata=SimpleNamespace(
                    name="aws-node",
                    namespace="kube-system",
                    deletion_timestamp=None,
                    labels={"k8s-app": "aws-node"},
                )
            )
        ]

        with patch("gvisor_checkpoint.controller.datetime") as clock:
            clock.now.return_value = __import__("datetime").datetime.fromisoformat(
                "2026-08-28T12:01:00+00:00"
            )
            clock.fromisoformat.side_effect = __import__("datetime").datetime.fromisoformat
            controller._retire_interrupted_nodes()

        controller.core.delete_node.assert_called_once_with("node-a")

    def test_interrupted_node_waits_for_managed_sandbox(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(spot_retire_grace_seconds=0)
        interrupted = SimpleNamespace(
            metadata=SimpleNamespace(
                name="node-a",
                deletion_timestamp=None,
                labels={"karpenter.sh/nodepool": "gvisor-cpu"},
                annotations={
                    "sandbox.gvisor.dev/spot-interruption-at": "2026-08-28T12:00:00+00:00"
                },
            ),
            spec=SimpleNamespace(
                taints=[
                    SimpleNamespace(
                        key="sandbox.gvisor.dev/spot-interruption",
                        value="event",
                        effect="NoSchedule",
                    )
                ]
            ),
        )
        controller.core = MagicMock()
        controller.core.list_node.return_value.items = [interrupted]
        controller.core.list_pod_for_all_namespaces.return_value.items = [
            SimpleNamespace(
                metadata=SimpleNamespace(
                    name="sandbox-pod",
                    namespace="tenant-a",
                    deletion_timestamp=None,
                    labels={
                        "sandbox.platform/managed": "true",
                        "sandbox.platform/kind": "sandbox",
                    },
                )
            )
        ]

        controller._retire_interrupted_nodes()

        controller.core.delete_node.assert_not_called()

    def test_karpenter_disrupted_node_creates_proactive_resume_request(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.core = MagicMock()
        controller.core.list_node.return_value.items = [
            SimpleNamespace(
                metadata=SimpleNamespace(name="node-a"),
                spec=SimpleNamespace(
                    taints=[SimpleNamespace(key="karpenter.sh/disrupted", value="", effect="NoSchedule")]
                ),
            ),
            SimpleNamespace(
                metadata=SimpleNamespace(name="node-b"),
                spec=SimpleNamespace(taints=[]),
            ),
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

        controller._drain_karpenter_disruptions()

        controller.core.list_pod_for_all_namespaces.assert_called_once_with(
            field_selector="spec.nodeName=node-a",
            label_selector="sandbox.platform/managed=true,sandbox.platform/kind=sandbox",
        )
        body = controller.custom.create_namespaced_custom_object.call_args.args[-1]
        self.assertEqual(body["spec"]["sandbox"], "demo")
        self.assertTrue(body["spec"]["stopAfterCheckpoint"])
        self.assertTrue(body["spec"]["resumeAfterCheckpoint"])
        self.assertEqual(body["spec"]["reason"], "spot-karpenter-disrupted")

    def test_karpenter_disruption_drain_is_idempotent(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.core = MagicMock()
        controller.core.list_node.return_value.items = [
            SimpleNamespace(
                metadata=SimpleNamespace(name="node-a"),
                spec=SimpleNamespace(
                    taints=[SimpleNamespace(key="karpenter.sh/disrupted", value="", effect="NoSchedule")]
                ),
            ),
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
        conflict = Exception("already exists")
        conflict.status = 409
        controller.custom.create_namespaced_custom_object.side_effect = conflict

        controller._drain_karpenter_disruptions()

        controller.custom.create_namespaced_custom_object.assert_called_once()

    def test_karpenter_disruption_discards_instant_sandbox(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.core = MagicMock()
        controller.apps = MagicMock()
        controller.core.list_node.return_value.items = [
            SimpleNamespace(
                metadata=SimpleNamespace(name="node-a"),
                spec=SimpleNamespace(
                    taints=[SimpleNamespace(key="karpenter.sh/disrupted", value="", effect="NoSchedule")]
                ),
            )
        ]
        controller.core.list_pod_for_all_namespaces.return_value.items = [
            SimpleNamespace(
                metadata=SimpleNamespace(
                    name="instant-pod",
                    namespace="tenant-a",
                    deletion_timestamp=None,
                    labels={
                        "sandbox.platform/name": "instant",
                        "gvisor-sandbox/startup-class": "instant",
                    },
                )
            )
        ]
        controller.custom = MagicMock()

        controller._drain_karpenter_disruptions()

        controller.apps.patch_namespaced_deployment_scale.assert_called_once_with(
            "instant", "tenant-a", {"spec": {"replicas": 0}}
        )
        controller.core.delete_namespaced_pod.assert_called_once_with(
            "instant-pod", "tenant-a", grace_period_seconds=0
        )
        controller.custom.create_namespaced_custom_object.assert_not_called()

    def test_manual_runtime_checkpoint_rejects_instant_sandbox(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller._managed_deployment = MagicMock(
            return_value=SimpleNamespace(
                metadata=SimpleNamespace(
                    labels={"gvisor-sandbox/startup-class": "instant"}
                )
            )
        )
        request = {
            "metadata": {"namespace": "tenant-a"},
            "spec": {"sandbox": "instant", "operation": "checkpoint"},
        }

        with self.assertRaisesRegex(ValueError, "disposable"):
            controller._checkpoint(request)

    def test_guarded_recovery_releases_pin_to_deleted_node(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.apps = MagicMock()
        controller.core = MagicMock()
        controller.custom = MagicMock()
        missing = Exception("gone")
        missing.status = 404
        controller.core.read_node.side_effect = missing
        deployment = SimpleNamespace(
            metadata=SimpleNamespace(
                name="demo",
                namespace="tenant-a",
                annotations={
                    "sandbox.gvisor.dev/active-node": "node-gone",
                    RECOVERY_REQUEST_ANNOTATION: "demo-recovery-abc",
                    f"{LATEST_PREFIX}s3Key": "checkpoints/tenant-a/demo/checkpoint.tar",
                },
            ),
            spec=SimpleNamespace(
                replicas=1,
                template=SimpleNamespace(spec=SimpleNamespace(node_name="node-gone")),
            ),
        )
        controller.apps.list_deployment_for_all_namespaces.return_value.items = [deployment]

        controller._recover_missing_nodes()

        # Guard still holds: no second recovery request is created.
        controller.custom.create_namespaced_custom_object.assert_not_called()
        # The sandbox is unpinned and cold started on its workspace, not
        # stopped: stopping left it down with no error until someone noticed.
        controller.apps.patch_namespaced_deployment.assert_called_once_with(
            "demo",
            "tenant-a",
            {
                "metadata": {
                    "annotations": {
                        "sandbox.gvisor.dev/active-node": None,
                        RECOVERY_REQUEST_ANNOTATION: None,
                    }
                },
                "spec": {
                    "template": {
                        "metadata": {"annotations": {"dev.gvisor.internal.restore.host-image-path": None}},
                        "spec": {"nodeName": None, "affinity": None},
                    }
                },
            },
        )
        controller.apps.patch_namespaced_deployment_scale.assert_not_called()

    def test_restore_rejects_node_whose_installed_runtime_differs(self) -> None:
        # A node that bootstrapped without the patched runsc still carries the
        # NodePool's runtime-release label, so trust the binaries, not the label.
        with self.assertRaises(RuntimeError) as caught:
            CheckpointController._verify_runtime_release(
                {"runtimeDigest": "000000000000"},
                "20260817.0-restore-ac74b767c774",
                "node-a",
            )
        self.assertIn("incompatible runtime", str(caught.exception))

    def test_restore_requires_helper_to_report_runtime_digest(self) -> None:
        with self.assertRaises(RuntimeError) as caught:
            CheckpointController._verify_runtime_release(
                {}, "20260817.0-restore-ac74b767c774", "node-a"
            )
        self.assertIn("did not report", str(caught.exception))

    def test_restore_accepts_node_with_matching_installed_runtime(self) -> None:
        CheckpointController._verify_runtime_release(
            {"runtimeDigest": "ac74b767c774"},
            "20260817.0-restore-ac74b767c774",
            "node-a",
        )

    def test_checkpoint_spec_digest_detects_supervisor_command_drift(self) -> None:
        platform = SandboxPlatform(namespace="tenant-a")
        original = platform._deployment("demo", SandboxSpec(), replicas=1)
        changed = platform._deployment("demo", SandboxSpec(), replicas=1)

        original_digest = CheckpointController._checkpoint_spec_digest(
            original.spec.template.spec
        )
        changed.spec.template.spec.containers[0].command[2] += "\necho changed"

        self.assertNotEqual(
            original_digest,
            CheckpointController._checkpoint_spec_digest(changed.spec.template.spec),
        )

    def test_restore_can_select_an_immutable_older_supervisor(self) -> None:
        platform = SandboxPlatform(namespace="tenant-a")
        current = platform._deployment("demo", SandboxSpec(), replicas=0)
        checkpoint = platform._deployment("demo", SandboxSpec(), replicas=0)
        checkpoint.spec.template.spec.containers[0].command = [
            "sh",
            "-c",
            PROCESS_SUPERVISOR_SCRIPTS["v1"],
        ]
        old_script = PROCESS_SUPERVISOR_SCRIPTS["v1"]

        selected = CheckpointController._compatible_supervisor_script(
            current.spec.template.spec,
            "v1",
            hashlib.sha256(old_script.encode()).hexdigest(),
            CheckpointController._checkpoint_spec_digest(checkpoint.spec.template.spec),
        )

        self.assertEqual(selected, old_script)

    def test_checkpoint_canonicalizes_transitionally_mislabeled_supervisor(self) -> None:
        deployment = SandboxPlatform(namespace="tenant-a")._deployment(
            "demo", SandboxSpec(), replicas=1
        )
        annotations = deployment.spec.template.metadata.annotations
        annotations["sandbox.platform/process-supervisor"] = "v1"
        annotations.pop("sandbox.platform/process-supervisor-sha256")

        version, _ = CheckpointController._supervisor_identity(
            deployment.spec.template.spec, annotations
        )

        self.assertEqual(version, "v3")

    def test_restore_rejects_legacy_checkpoint_before_s3_or_helper(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(bucket="checkpoint-bucket")
        deployment = SandboxPlatform(namespace="tenant-a")._deployment(
            "demo", SandboxSpec(), replicas=0
        )
        deployment.metadata.annotations.update(
            {
                f"{LATEST_PREFIX}s3Bucket": "checkpoint-bucket",
                f"{LATEST_PREFIX}s3Key": "checkpoints/tenant-a/demo/legacy.tar",
                f"{LATEST_PREFIX}sha256": "a" * 64,
            }
        )
        controller._managed_deployment = MagicMock(return_value=deployment)
        controller.s3 = MagicMock()
        controller._run_helper = MagicMock()

        with self.assertRaisesRegex(RuntimeError, "predates pod-spec"):
            controller._restore(
                {
                    "metadata": {"namespace": "tenant-a", "uid": "restore-a"},
                    "spec": {"sandbox": "demo", "operation": "restore"},
                }
            )

        controller.s3.head_object.assert_not_called()
        controller._run_helper.assert_not_called()

    def test_helper_runtime_digest_matches_terraform_derivation(self) -> None:
        import hashlib

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "containerd-shim-runsc-v1").write_bytes(b"shim-binary")
            (root / "runsc").write_bytes(b"runsc-binary")
            shim = hashlib.sha256(b"shim-binary").hexdigest()
            runsc = hashlib.sha256(b"runsc-binary").hexdigest()
            expected = hashlib.sha256(f"{shim}:{runsc}".encode()).hexdigest()[:12]
            with patch.object(helper, "RUNTIME_BIN_ROOT", root):
                self.assertEqual(helper._runtime_release_digest(), expected)

    def test_helper_runtime_digest_uses_complete_bundle_marker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "gvisor-bin").mkdir()
            digest = "b" * 64
            (root / "gvisor-bin" / ".bundle-sha256").write_text(digest, encoding="ascii")
            with patch.object(helper, "RUNTIME_BIN_ROOT", root):
                self.assertEqual(helper._runtime_release_digest(), digest[:12])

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
                    f"{LATEST_PREFIX}podSpecSha256": "b" * 64,
                    f"{LATEST_PREFIX}supervisorVersion": "v2",
                    f"{LATEST_PREFIX}supervisorSha256": "c" * 64,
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
        missing = Exception("gone")
        missing.status = 404
        controller.core.read_node.side_effect = missing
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

        controller.custom.create_namespaced_custom_object.assert_not_called()
        # It is cold started unpinned rather than stopped with no error.
        controller.apps.patch_namespaced_deployment_scale.assert_not_called()
        released = controller.apps.patch_namespaced_deployment.call_args.args[2]
        self.assertIsNone(released["spec"]["template"]["spec"]["nodeName"])
        self.assertIsNone(released["metadata"]["annotations"][RECOVERY_REQUEST_ANNOTATION])

    def test_missing_node_does_not_rewind_a_sandbox_already_running_elsewhere(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.apps = MagicMock()
        controller.core = MagicMock()
        controller.custom = MagicMock()
        missing = Exception("gone")
        missing.status = 404  # type: ignore[attr-defined]
        controller.core.read_node.side_effect = missing
        controller.apps.list_deployment_for_all_namespaces.return_value.items = [
            SimpleNamespace(
                metadata=SimpleNamespace(
                    name="demo",
                    namespace="tenant-a",
                    annotations={
                        ACTIVE_NODE_ANNOTATION: "node-gone",
                        f"{LATEST_PREFIX}s3Key": "checkpoints/demo.tar",
                    },
                ),
                spec=SimpleNamespace(replicas=1, template=SimpleNamespace(spec=SimpleNamespace(node_name=None))),
            )
        ]
        running = SimpleNamespace(
            metadata=SimpleNamespace(deletion_timestamp=None),
            spec=SimpleNamespace(node_name="node-live"),
        )
        controller.core.list_namespaced_pod.return_value.items = [running]
        controller._pod_ready_for_checkpoint = MagicMock(return_value=True)
        controller._set_active_node = MagicMock()

        controller._recover_missing_nodes()

        controller.custom.create_namespaced_custom_object.assert_not_called()
        controller.apps.patch_namespaced_deployment_scale.assert_not_called()
        controller._set_active_node.assert_called_once_with("tenant-a", "demo", "node-live")

    def test_cross_az_helper_excludes_source_zone(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(
            bucket="checkpoint-bucket",
            helper_namespace="gvisor-checkpoint-system",
            service_account="checkpoint-controller",
            image="registry.example/checkpoint@sha256:abc",
            max_bytes=1024,
        )
        controller.core = MagicMock()
        controller._wait_helper = MagicMock(
            return_value=SimpleNamespace(
                status=SimpleNamespace(phase="Succeeded"),
                spec=SimpleNamespace(node_name="node-c"),
            )
        )
        controller.core.read_namespaced_pod_log.return_value = json.dumps(
            {
                "hostPath": "/var/lib/criu-dumps/checkpoint-a",
                "sha256": "a" * 64,
                "runtimeDigest": "ac74b767c774",
            }
        )
        deployment = SimpleNamespace(
            spec=SimpleNamespace(
                template=SimpleNamespace(
                    spec=SimpleNamespace(
                        node_selector={"sandbox.gvisor.dev/profile": "cpu"},
                        containers=[
                            SimpleNamespace(resources=client.V1ResourceRequirements(
                                requests={"cpu": "500m", "memory": "512Mi", "ephemeral-storage": "2Gi"},
                            )),
                            SimpleNamespace(resources=client.V1ResourceRequirements(
                                requests={"cpu": "250m", "memory": "128Mi"},
                            )),
                        ],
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
            runtime_release="20260817.0-restore-ac74b767c774",
            excluded_zone="us-east-1a",
            capacity_type="on-demand",
            timeout=17,
        )

        helper = controller.core.create_namespaced_pod.call_args.args[1]
        self.assertEqual(helper.spec.containers[0].resources.requests["cpu"], "0.760")
        self.assertEqual(helper.spec.containers[0].resources.requests["memory"], str(672 * 1024**2))
        self.assertEqual(helper.spec.containers[0].resources.requests["ephemeral-storage"], str(2 * 1024**3))
        self.assertEqual(helper.spec.containers[0].resources.limits["cpu"], "1")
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

    def test_gpu_restore_helper_is_pinned_to_gpu_type_and_reads_driver(self) -> None:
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
                spec=SimpleNamespace(node_name="gpu-node"),
            )
        )
        controller.core.read_namespaced_pod_log.return_value = json.dumps(
            {
                "hostPath": "/var/lib/criu-dumps/checkpoint-gpu",
                "sha256": "a" * 64,
                "runtimeDigest": "ac74b767c774",
                "nvidiaDriverVersion": "590.48.01",
            }
        )
        deployment = self._gpu_deployment()

        controller._run_helper(
            "download",
            None,
            "tenant-a",
            "gpu-demo",
            key="checkpoints/gpu.tar",
            sha256="a" * 64,
            deployment=deployment,
            runtime_release="20260817.0-restore-ac74b767c774",
        )

        pod = controller.core.create_namespaced_pod.call_args.args[1]
        self.assertEqual(
            pod.spec.node_selector["karpenter.k8s.aws/instance-family"],
            "g6",
        )
        self.assertTrue(any(item.key == "nvidia.com/gpu" for item in pod.spec.tolerations))
        self.assertEqual(pod.spec.containers[0].resources.requests["nvidia.com/gpu"], "1")
        self.assertEqual(pod.spec.containers[0].resources.limits["nvidia.com/gpu"], "1")
        driver_volume = next(item for item in pod.spec.volumes if item.name == "nvidia-driver")
        self.assertEqual(driver_volume.host_path.path, "/run/nvidia/driver")
        driver_mount = next(
            item for item in pod.spec.containers[0].volume_mounts if item.name == "nvidia-driver"
        )
        self.assertTrue(driver_mount.read_only)

    def test_failed_helper_without_container_logs_reports_pod_failure(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(
            bucket="checkpoint-bucket",
            helper_namespace="gvisor-checkpoint-system",
            service_account="checkpoint-controller",
            image="registry.example/checkpoint@sha256:abc",
            max_bytes=1024,
        )
        controller.core = MagicMock()
        controller._wait_helper = MagicMock(
            return_value=SimpleNamespace(
                status=SimpleNamespace(
                    phase="Failed",
                    reason="OutOfcpu",
                    message="node did not have enough CPU",
                ),
                spec=SimpleNamespace(node_name=None),
            )
        )
        controller.core.read_namespaced_pod_log.side_effect = RuntimeError(
            "container is not available"
        )

        with patch("gvisor_checkpoint.controller.time.sleep"), self.assertRaisesRegex(
            RuntimeError,
            "checkpoint helper failed: OutOfcpu: node did not have enough CPU",
        ):
            controller._run_helper(
                "upload",
                "node-a",
                "tenant-a",
                "demo",
                pod_name="demo-pod",
                key="checkpoints/demo.tar",
            )

        # A node-pinned helper retries kubelet admission rejection; every
        # attempt still removes its own pod.
        self.assertEqual(controller.core.delete_namespaced_pod.call_count, 3)

    def _restore_placement(self, reason: str | None, extra_annotations: dict | None = None) -> tuple[dict, dict]:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(
            bucket="checkpoint-bucket",
            same_az_cpu_timeout_seconds=180,
            same_az_gpu_timeout_seconds=600,
            restore_timeout_seconds=900,
            spot_recovery_capacity_type="on-demand",
        )
        annotations = {
            f"{LATEST_PREFIX}s3Bucket": "checkpoint-bucket",
            f"{LATEST_PREFIX}s3Key": "checkpoints/tenant-a/demo/checkpoint.tar",
            f"{LATEST_PREFIX}sha256": "a" * 64,
            f"{LATEST_PREFIX}image": "python@sha256:test",
            f"{LATEST_PREFIX}runtimeClass": "gvisor",
            f"{LATEST_PREFIX}runtimeRelease": "20260817.0",
            f"{LATEST_PREFIX}restoreFormat": "directory-v1",
            **(extra_annotations or {}),
        }
        deployment = SimpleNamespace(
            metadata=SimpleNamespace(annotations=annotations),
            spec=SimpleNamespace(
                replicas=0,
                template=SimpleNamespace(
                    spec=SimpleNamespace(
                        runtime_class_name="gvisor",
                        containers=[
                            SimpleNamespace(
                                image="python@sha256:test",
                                resources=None,
                            )
                        ],
                    )
                ),
            ),
        )
        controller._managed_deployment = MagicMock(return_value=deployment)
        self._add_restore_compatibility_metadata(controller, deployment, annotations)
        controller._workspace_binding = MagicMock(return_value={"zone": "us-east-1a"})
        controller._run_helper = MagicMock(
            side_effect=[
                TimeoutError("same-AZ capacity unavailable"),
                {"nodeName": "node-b", "hostPath": "/var/lib/criu-dumps/checkpoint"},
            ]
        )
        controller.s3 = MagicMock()
        controller.s3.head_object.return_value = {"Metadata": {"sha256": "a" * 64}}
        controller.core = MagicMock()
        controller.core.read_node.side_effect = RuntimeError("stop after placement assertions")

        with self.assertRaisesRegex(RuntimeError, "stop after placement assertions"):
            controller._restore(
                {
                    "metadata": {"namespace": "tenant-a", "uid": "restore-uid"},
                    "spec": {"sandbox": "demo", "operation": "restore", **({"reason": reason} if reason else {})},
                }
            )

        return (
            controller._run_helper.call_args_list[0].kwargs,
            controller._run_helper.call_args_list[1].kwargs,
        )

    def test_restore_allows_karpenter_spot_with_on_demand_fallback(self) -> None:
        same_az, cross_az = self._restore_placement(None)
        self.assertEqual(same_az["target_zone"], "us-east-1a")
        self.assertIsNone(same_az["capacity_type"])
        self.assertEqual(cross_az["excluded_zone"], "us-east-1a")
        self.assertIsNone(cross_az["capacity_type"])

    def test_spot_recovery_restores_onto_on_demand(self) -> None:
        """Warnings cluster in a durable sandbox's AZ: a Spot replacement was
        warned again within minutes, moving the sandbox three times in 7 min."""

        for reason in ("spot-EC2 Instance Rebalance Recommendation", "spot-EC2 Spot Instance Interruption Warning"):
            with self.subTest(reason=reason):
                same_az, cross_az = self._restore_placement(reason)
                self.assertEqual(same_az["capacity_type"], "on-demand")
                self.assertEqual(cross_az["capacity_type"], "on-demand")

    def test_restore_stays_on_the_checkpoints_cpu_generation(self) -> None:
        """A Zen 4 (c7a) checkpoint panicked in gVisor's fpu.AfterLoad on Zen 3 (c6a)."""

        same_az, cross_az = self._restore_placement(
            "spot-EC2 Instance Rebalance Recommendation",
            {f"{LATEST_PREFIX}cpuManufacturer": "amd", f"{LATEST_PREFIX}cpuGeneration": "7"},
        )
        expected = {
            "karpenter.k8s.aws/instance-cpu-manufacturer": "amd",
            "karpenter.k8s.aws/instance-generation": "7",
        }
        self.assertEqual(same_az["node_requirements"], expected)
        self.assertEqual(cross_az["node_requirements"], expected)
        # Checkpoints recorded before this metadata existed stay unconstrained.
        legacy, _ = self._restore_placement(None)
        self.assertEqual(legacy["node_requirements"], {})

    def test_cold_restart_clears_a_stuck_pod_before_waiting(self) -> None:
        """A Pod whose restore panicked took minutes to terminate; the last-resort
        path timed out waiting and left the template on the broken restore."""

        controller = self._cold_restart_controller()
        stuck = SimpleNamespace(metadata=SimpleNamespace(name="sandbox-pod-stuck"))
        controller.core.list_namespaced_pod.side_effect = [
            SimpleNamespace(items=[stuck]),
            SimpleNamespace(items=[]),
        ]
        order: list[str] = []
        controller.core.delete_namespaced_pod.side_effect = lambda *a, **k: order.append("force-delete")
        controller._wait_pod_gone = MagicMock(side_effect=lambda *a: order.append("wait-gone"))
        controller.apps.patch_namespaced_deployment.side_effect = lambda *a, **k: order.append("clear-restore")

        result = controller._cold_restart(
            {"metadata": {"namespace": "tenant-a"}, "spec": {"sandbox": "demo"}}, "restore panicked"
        )

        self.assertEqual(order, ["force-delete", "wait-gone", "clear-restore"])
        controller.core.delete_namespaced_pod.assert_called_once_with("sandbox-pod-stuck", "tenant-a", grace_period_seconds=0)
        self.assertEqual(result["recoveryMode"], "cold-restart")

    @staticmethod
    def _cold_restart_controller() -> CheckpointController:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(restore_timeout_seconds=600)
        controller.apps = MagicMock()
        controller.core = MagicMock()
        controller.core.list_namespaced_pod.return_value.items = []
        controller._heartbeat = MagicMock()
        controller._wait_pod_gone = MagicMock()
        controller._managed_deployment = MagicMock(
            return_value=SimpleNamespace(spec=SimpleNamespace(template=SimpleNamespace(spec=SimpleNamespace(volumes=[1]))))
        )
        controller._wait_pod_ready = MagicMock(
            return_value=SimpleNamespace(spec=SimpleNamespace(node_name="node-new"), metadata=SimpleNamespace(name="p"))
        )
        controller._finalize_pending_workspace_migration = MagicMock()
        controller._set_active_node = MagicMock()
        controller._quarantine_wedged_node = MagicMock()
        return controller

    def test_cold_restart_drops_the_old_node_pin(self) -> None:
        """A cold-restarted sandbox kept active-node on its old node; when that
        node was deleted, node-loss recovery stopped the healthy sandbox and
        tried to restore a checkpoint older than its workspace."""

        controller = self._cold_restart_controller()

        controller._cold_restart({"metadata": {"namespace": "tenant-a"}, "spec": {"sandbox": "demo"}}, "EOF")

        patch_body = controller.apps.patch_namespaced_deployment.call_args.args[2]
        self.assertEqual(
            patch_body["metadata"]["annotations"],
            {ACTIVE_NODE_ANNOTATION: None, RECOVERY_REQUEST_ANNOTATION: None},
        )
        controller._set_active_node.assert_called_once_with("tenant-a", "demo", "node-new")

    def test_cold_restart_retires_the_node_of_a_pod_that_will_not_terminate(self) -> None:
        """The incident Pod stayed Terminating for 18 hours and kept the
        ReadWriteOncePod workspace; waiting for the replacement was pointless."""

        controller = self._cold_restart_controller()
        stuck = SimpleNamespace(metadata=SimpleNamespace(name="sandbox-pod-stuck"))
        controller.core.list_namespaced_pod.return_value.items = [stuck]
        controller._wait_pod_gone.side_effect = TimeoutError("still there")

        with patch("gvisor_checkpoint.controller.time.monotonic", side_effect=[0, 0, 61]):
            result = controller._cold_restart(
                {"metadata": {"namespace": "tenant-a"}, "spec": {"sandbox": "demo"}}, "EOF"
            )

        controller._quarantine_wedged_node.assert_called_once_with(stuck)
        controller._wait_pod_ready.assert_not_called()
        controller.apps.patch_namespaced_deployment_scale.assert_called_with(
            "demo", "tenant-a", {"spec": {"replicas": 1}}
        )
        self.assertTrue(result["workspaceReleasePending"])

    @staticmethod
    def _wedged_pod(age_seconds: int) -> SimpleNamespace:
        from datetime import datetime, timedelta, timezone

        return SimpleNamespace(
            metadata=SimpleNamespace(
                name="sandbox-pod",
                namespace="tenant-a",
                uid="pod-uid",
                deletion_timestamp=datetime.now(timezone.utc) - timedelta(seconds=age_seconds),
            ),
            spec=SimpleNamespace(node_name="node-a"),
        )

    def test_pod_stuck_terminating_retires_its_node(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(wedged_pod_seconds=300)
        controller.core = MagicMock()
        controller.core.list_pod_for_all_namespaces.return_value.items = [self._wedged_pod(301)]
        controller.core.read_node.return_value = SimpleNamespace(
            metadata=SimpleNamespace(name="node-a", deletion_timestamp=None),
            spec=SimpleNamespace(taints=[], provider_id="aws:///us-east-1a/i-0c2a5ac5119ab22a2"),
        )
        controller._enqueue_interrupted_node = MagicMock()

        controller._retire_wedged_nodes()

        controller._enqueue_interrupted_node.assert_called_once_with(
            "i-0c2a5ac5119ab22a2", "wedged-pod-uid", WEDGED_RUNTIME_REASON
        )

    @staticmethod
    def _lost_node_controller(state: str | None, *, error_code: str | None = None) -> CheckpointController:
        controller = CheckpointController.__new__(CheckpointController)
        controller.core = MagicMock()
        controller.api_client = client.ApiClient()
        controller.ec2 = MagicMock()
        controller.core.read_node.return_value = SimpleNamespace(
            metadata=SimpleNamespace(name="node-a"),
            spec=SimpleNamespace(provider_id="aws:///us-east-1b/i-0abc123", taints=None),
        )
        if error_code:
            error = Exception(error_code)
            error.response = {"Error": {"Code": error_code}}  # type: ignore[attr-defined]
            controller.ec2.describe_instances.side_effect = error
        else:
            controller.ec2.describe_instances.return_value = {
                "Reservations": [{"Instances": [{"State": {"Name": state}}]}]
            }
        return controller

    def test_only_an_ended_instance_counts_as_a_lost_node(self) -> None:
        """A NotReady node can be partitioned with its sandbox still writing;
        fencing it would let two runtimes share one ReadWriteOncePod volume."""

        for state, expected in (
            ("terminated", True),
            ("shutting-down", True),
            ("running", False),
            ("stopped", False),
            ("pending", False),
        ):
            with self.subTest(state):
                self.assertIs(self._lost_node_controller(state)._node_lost("node-a"), expected)
        self.assertTrue(
            self._lost_node_controller(None, error_code="InvalidInstanceID.NotFound")._node_lost("node-a")
        )
        # Any doubt keeps the node: a permissions error must not fence it.
        self.assertFalse(
            self._lost_node_controller(None, error_code="UnauthorizedOperation")._node_lost("node-a")
        )
        missing = self._lost_node_controller("running")
        gone = Exception("gone")
        gone.status = 404  # type: ignore[attr-defined]
        missing.core.read_node.side_effect = gone
        self.assertTrue(missing._node_lost("node-a"))

    def test_fencing_adds_the_out_of_service_taint_once(self) -> None:
        controller = self._lost_node_controller("terminated")
        controller.core.read_node.return_value.spec.taints = [
            client.V1Taint(key="karpenter.sh/disrupted", effect="NoSchedule")
        ]

        controller._fence_lost_node("node-a")

        taints = controller.core.patch_node.call_args.args[1]["spec"]["taints"]
        self.assertEqual(taints[0]["key"], "karpenter.sh/disrupted")
        self.assertEqual(taints[-1], {"key": OUT_OF_SERVICE_TAINT, "value": "nodeshutdown", "effect": "NoExecute"})

        controller.core.patch_node.reset_mock()
        controller.core.read_node.return_value.spec.taints = [
            client.V1Taint(key=OUT_OF_SERVICE_TAINT, value="nodeshutdown", effect="NoExecute")
        ]
        controller._fence_lost_node("node-a")
        controller.core.patch_node.assert_not_called()

    def test_stopping_a_sandbox_on_a_terminated_node_does_not_wait_it_out(self) -> None:
        """The pod's kubelet died with the instance, so waiting for it to report
        stopped timed out and sent recovery to a cold restart."""

        controller = self._lost_node_controller("terminated")
        controller._heartbeat = MagicMock()
        stuck = SimpleNamespace(
            metadata=SimpleNamespace(name="sandbox-pod", namespace="tenant-a", deletion_timestamp="x"),
            spec=SimpleNamespace(node_name="node-a"),
            status=SimpleNamespace(phase="Running", container_statuses=None, init_container_statuses=None),
        )
        controller.core.list_namespaced_pod.return_value.items = [stuck]

        controller._wait_pod_gone("tenant-a", "demo", timeout=5)

        controller.core.patch_node.assert_called_once()
        controller.core.delete_namespaced_pod.assert_called_once_with(
            "sandbox-pod", "tenant-a", grace_period_seconds=0
        )
        controller.ec2.describe_instances.assert_called_once()

    def test_periodic_fencing_asks_ec2_only_about_not_ready_karpenter_nodes(self) -> None:
        controller = self._lost_node_controller("terminated")

        def node(name: str, ready: str, karpenter: bool = True) -> SimpleNamespace:
            return SimpleNamespace(
                metadata=SimpleNamespace(
                    name=name, labels={"karpenter.sh/nodepool": "gvisor-cpu"} if karpenter else {}
                ),
                spec=SimpleNamespace(taints=None),
                status=SimpleNamespace(conditions=[SimpleNamespace(type="Ready", status=ready)]),
            )

        controller.core.list_node.return_value.items = [
            node("healthy", "True"),
            node("fargate", "Unknown", karpenter=False),
            node("node-a", "Unknown"),
        ]

        controller._fence_lost_nodes()

        controller.ec2.describe_instances.assert_called_once()
        controller.core.patch_node.assert_called_once()
        self.assertEqual(controller.core.patch_node.call_args.args[0], "node-a")

    def test_recently_deleted_pod_or_already_retiring_node_is_left_alone(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(wedged_pod_seconds=300)
        controller.core = MagicMock()
        controller._enqueue_interrupted_node = MagicMock()

        controller.core.list_pod_for_all_namespaces.return_value.items = [self._wedged_pod(120)]
        controller._retire_wedged_nodes()
        controller.core.read_node.assert_not_called()

        controller.core.list_pod_for_all_namespaces.return_value.items = [self._wedged_pod(900)]
        controller.core.read_node.return_value = SimpleNamespace(
            metadata=SimpleNamespace(name="node-a", deletion_timestamp=None),
            spec=SimpleNamespace(
                taints=[SimpleNamespace(key=SPOT_TAINT_KEY)], provider_id="aws:///us-east-1a/i-0abc"
            ),
        )
        controller._retire_wedged_nodes()
        controller._enqueue_interrupted_node.assert_not_called()

    def test_spot_recovery_capacity_type_is_configurable(self) -> None:
        from gvisor_checkpoint.controller import _spot_recovery_capacity_type

        self.assertEqual(_spot_recovery_capacity_type("on-demand"), "on-demand")
        self.assertIsNone(_spot_recovery_capacity_type("any"))
        with self.assertRaises(ValueError):
            _spot_recovery_capacity_type("cheap")

    def test_restore_uses_only_explicit_allowlisted_runtime_migration(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(
            bucket="checkpoint-bucket",
            same_az_cpu_timeout_seconds=180,
            same_az_gpu_timeout_seconds=600,
            restore_timeout_seconds=900,
            runtime_migrations=(("runtime-old", "runtime-reviewed"),),
        )
        annotations = {
            f"{LATEST_PREFIX}s3Bucket": "checkpoint-bucket",
            f"{LATEST_PREFIX}s3Key": "checkpoints/tenant-a/demo/checkpoint.tar",
            f"{LATEST_PREFIX}sha256": "a" * 64,
            f"{LATEST_PREFIX}image": "python@sha256:test",
            f"{LATEST_PREFIX}runtimeClass": "gvisor",
            f"{LATEST_PREFIX}runtimeRelease": "runtime-old",
            f"{LATEST_PREFIX}restoreFormat": "directory-v1",
        }
        deployment = SimpleNamespace(
            metadata=SimpleNamespace(annotations=annotations),
            spec=SimpleNamespace(
                replicas=0,
                template=SimpleNamespace(
                    spec=SimpleNamespace(
                        runtime_class_name="gvisor",
                        containers=[SimpleNamespace(image="python@sha256:test", resources=None)],
                    )
                ),
            ),
        )
        controller._managed_deployment = MagicMock(return_value=deployment)
        self._add_restore_compatibility_metadata(controller, deployment, annotations)
        controller._workspace_binding = MagicMock(return_value=None)
        controller._run_helper = MagicMock(
            return_value={"nodeName": "node-a", "hostPath": "/var/lib/criu-dumps/checkpoint"}
        )
        controller.s3 = MagicMock()
        controller.s3.head_object.return_value = {"Metadata": {"sha256": "a" * 64}}
        controller.core = MagicMock()
        controller.core.read_node.side_effect = RuntimeError("stop after placement assertion")

        with self.assertRaisesRegex(RuntimeError, "stop after placement assertion"):
            controller._restore(
                {
                    "metadata": {"namespace": "tenant-a", "uid": "restore-uid"},
                    "spec": {"sandbox": "demo", "operation": "restore"},
                }
            )

        self.assertEqual(
            controller._run_helper.call_args.kwargs["runtime_release"],
            "runtime-reviewed",
        )

    def test_same_az_restore_also_reserves_the_staged_node(self) -> None:
        # The download helper exits before the sandbox pod is scheduled. Without
        # a reservation Karpenter reclaims the node as "Empty" and destroys the
        # checkpoint it just staged, so restore must hold it in every case.
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(
            bucket="checkpoint-bucket",
            same_az_cpu_timeout_seconds=180,
            same_az_gpu_timeout_seconds=600,
            restore_timeout_seconds=900,
        )
        annotations = {
            f"{LATEST_PREFIX}s3Bucket": "checkpoint-bucket",
            f"{LATEST_PREFIX}s3Key": "checkpoints/tenant-a/demo/checkpoint.tar",
            f"{LATEST_PREFIX}sha256": "a" * 64,
            f"{LATEST_PREFIX}image": "python@sha256:test",
            f"{LATEST_PREFIX}runtimeClass": "gvisor",
            f"{LATEST_PREFIX}runtimeRelease": "20260817.0-restore-ac74b767c774",
            f"{LATEST_PREFIX}restoreFormat": "directory-v1",
        }
        deployment = SimpleNamespace(
            metadata=SimpleNamespace(annotations=annotations),
            spec=SimpleNamespace(
                replicas=0,
                template=SimpleNamespace(
                    spec=SimpleNamespace(
                        runtime_class_name="gvisor",
                        containers=[SimpleNamespace(image="python@sha256:test", resources=None)],
                    )
                ),
            ),
        )
        controller._managed_deployment = MagicMock(return_value=deployment)
        self._add_restore_compatibility_metadata(controller, deployment, annotations)
        controller._workspace_binding = MagicMock(return_value={"zone": "us-east-1a"})
        controller._run_helper = MagicMock(
            return_value={"nodeName": "node-a", "hostPath": "/var/lib/criu-dumps/checkpoint"}
        )
        controller._reserve_restore_node = MagicMock(return_value="reservation-1")
        controller._release_restore_node = MagicMock()
        controller.s3 = MagicMock()
        controller.s3.head_object.return_value = {"Metadata": {"sha256": "a" * 64}}
        controller.core = MagicMock()
        # Same AZ as the workspace, so this is not a cross-AZ migration.
        controller.core.read_node.return_value = SimpleNamespace(
            metadata=SimpleNamespace(labels={"topology.kubernetes.io/zone": "us-east-1a"})
        )
        controller.apps = MagicMock()
        controller.apps.patch_namespaced_deployment.side_effect = RuntimeError("stop after reservation")

        with self.assertRaisesRegex(RuntimeError, "stop after reservation"):
            controller._restore(
                {
                    "metadata": {"namespace": "tenant-a", "uid": "restore-uid"},
                    "spec": {"sandbox": "demo", "operation": "restore"},
                }
            )

        controller._reserve_restore_node.assert_called_once_with("node-a")
        controller._release_restore_node.assert_called_once_with("reservation-1")
        restore_spec = controller.apps.patch_namespaced_deployment.call_args.args[2]["spec"]["template"]["spec"]
        self.assertIsNone(restore_spec["nodeName"])
        terms = restore_spec["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
        self.assertEqual(terms[0]["matchFields"][0]["values"], ["node-a"])
        controller.apps.patch_namespaced_deployment_scale.assert_called_once_with(
            "demo", "tenant-a", {"spec": {"replicas": 0}}
        )

    def test_wait_pod_gone_waits_for_kubelet_to_release_the_capacity(self) -> None:
        # A deletionTimestamp alone does not free the node: the upload helper is
        # pinned with nodeName and loses kubelet admission if we return early.
        controller = CheckpointController.__new__(CheckpointController)
        controller.core = MagicMock()
        controller._heartbeat = MagicMock()
        terminating = client.V1Pod(
            metadata=client.V1ObjectMeta(name="demo-1", deletion_timestamp="2026-09-20T14:00:00Z"),
            status=client.V1PodStatus(
                phase="Running",
                container_statuses=[client.V1ContainerStatus(
                    name="sandbox", image="x", image_id="", ready=False, restart_count=0,
                    state=client.V1ContainerState(running=client.V1ContainerStateRunning()),
                )],
            ),
        )
        released = client.V1Pod(
            metadata=client.V1ObjectMeta(name="demo-1", deletion_timestamp="2026-09-20T14:00:00Z"),
            status=client.V1PodStatus(
                phase="Running",
                container_statuses=[client.V1ContainerStatus(
                    name="sandbox", image="x", image_id="", ready=False, restart_count=0,
                    state=client.V1ContainerState(terminated=client.V1ContainerStateTerminated(exit_code=0)),
                )],
            ),
        )
        controller.core.list_namespaced_pod.side_effect = [
            SimpleNamespace(items=[terminating]),
            SimpleNamespace(items=[released]),
        ]
        with patch("gvisor_checkpoint.controller.time.sleep"):
            controller._wait_pod_gone("tenant-a", "demo", timeout=30)

        self.assertEqual(controller.core.list_namespaced_pod.call_count, 2)

    def test_wait_pod_gone_times_out_while_containers_still_run(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.core = MagicMock()
        controller._heartbeat = MagicMock()
        controller.core.list_namespaced_pod.return_value = SimpleNamespace(items=[client.V1Pod(
            metadata=client.V1ObjectMeta(name="demo-1", deletion_timestamp="2026-09-20T14:00:00Z"),
            status=client.V1PodStatus(
                phase="Running",
                container_statuses=[client.V1ContainerStatus(
                    name="sandbox", image="x", image_id="", ready=True, restart_count=0,
                    state=client.V1ContainerState(running=client.V1ContainerStateRunning()),
                )],
            ),
        )])
        with patch("gvisor_checkpoint.controller.time.sleep"), self.assertRaises(TimeoutError):
            controller._wait_pod_gone("tenant-a", "demo", timeout=0)

    def test_pinned_helper_retries_kubelet_admission_rejection(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.core = MagicMock()
        controller.settings = SimpleNamespace(
            helper_namespace="helpers",
            service_account="sa",
            image="helper:latest",
            bucket="bucket",
            max_bytes=1,
            helper_progress_grace_seconds=1,
        )
        controller._heartbeat = MagicMock()
        rejected = SimpleNamespace(
            status=SimpleNamespace(phase="Failed", reason="OutOfmemory", message="not enough memory"),
            spec=SimpleNamespace(node_name="node-a"),
        )
        succeeded = SimpleNamespace(
            status=SimpleNamespace(phase="Succeeded", reason=None, message=None),
            spec=SimpleNamespace(node_name="node-a"),
        )
        controller._wait_helper = MagicMock(side_effect=[rejected, succeeded])
        controller.core.read_namespaced_pod_log.side_effect = [
            Exception("no container logs"),
            json.dumps({"sha256": "a" * 64, "sizeBytes": 1}),
        ]
        with patch("gvisor_checkpoint.controller.time.sleep"):
            result = controller._run_helper("upload", "node-a", "tenant-a", "demo", pod_name="demo-1", key="k")

        self.assertEqual(result["nodeName"], "node-a")
        self.assertEqual(controller.core.create_namespaced_pod.call_count, 2)
        # Each attempt uses its own pod name and every one of them is removed,
        # including the pod the kubelet rejected.
        deleted = [call.args[0] for call in controller.core.delete_namespaced_pod.call_args_list]
        self.assertEqual(len(deleted), 2)
        self.assertEqual(len(set(deleted)), 2)
        self.assertTrue(deleted[1].startswith(deleted[0]))

    def test_unpinned_helper_does_not_retry_scheduler_failures(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.core = MagicMock()
        controller.settings = SimpleNamespace(
            helper_namespace="helpers",
            service_account="sa",
            image="helper:latest",
            bucket="bucket",
            max_bytes=1,
            helper_progress_grace_seconds=1,
        )
        controller._heartbeat = MagicMock()
        controller._wait_helper = MagicMock(return_value=SimpleNamespace(
            status=SimpleNamespace(phase="Failed", reason="OutOfcpu", message="nope"),
            spec=SimpleNamespace(node_name="node-a"),
        ))
        controller.core.read_namespaced_pod_log.side_effect = Exception("no container logs")
        with patch("gvisor_checkpoint.controller.time.sleep"), self.assertRaises(RuntimeError):
            controller._run_helper(
                "download",
                None,
                "tenant-a",
                "demo",
                key="k",
                sha256="b" * 64,
                runtime_release="20260817.0-restore-f2af95e72fd2",
                deployment=client.V1Deployment(spec=client.V1DeploymentSpec(
                    selector=client.V1LabelSelector(),
                    template=client.V1PodTemplateSpec(spec=client.V1PodSpec(containers=[
                        client.V1Container(name="sandbox", resources=client.V1ResourceRequirements(
                            requests={"cpu": "500m", "memory": "512Mi"},
                        )),
                    ])),
                )),
            )

        self.assertEqual(controller.core.create_namespaced_pod.call_count, 1)

    @staticmethod
    def _sandbox_spec_with_token(token: str) -> client.V1PodSpec:
        return client.V1PodSpec(
            service_account_name="sandbox",
            containers=[client.V1Container(
                name="sandbox",
                image="python@sha256:" + "d" * 64,
                command=["sh", "-c", "supervisor"],
                env=[
                    client.V1EnvVar(name="SANDBOX_WORKSPACE", value="/workspace"),
                    client.V1EnvVar(name="SANDBOX_STORAGE_TOKEN", value=token),
                ],
            )],
        )

    def test_rotated_storage_token_does_not_invalidate_the_checkpoint_digest(self) -> None:
        # The app re-mints SANDBOX_STORAGE_TOKEN on every render. A restored
        # process keeps the environment in its checkpointed memory, so the new
        # token must not make its own checkpoint unrestorable.
        before = self._sandbox_spec_with_token("jwt-minted-at-checkpoint")
        after = self._sandbox_spec_with_token("jwt-re-minted-before-restore")

        self.assertEqual(
            CheckpointController._checkpoint_spec_digest(before),
            CheckpointController._checkpoint_spec_digest(after),
        )
        self.assertNotEqual(
            CheckpointController._checkpoint_spec_digest(before, mask_volatile=False),
            CheckpointController._checkpoint_spec_digest(after, mask_volatile=False),
        )

    def test_other_environment_changes_still_block_restore(self) -> None:
        before = self._sandbox_spec_with_token("token")
        after = self._sandbox_spec_with_token("token")
        after.containers[0].env[0].value = "/different-workspace"

        self.assertNotEqual(
            CheckpointController._checkpoint_spec_digest(before),
            CheckpointController._checkpoint_spec_digest(after),
        )

    def test_removing_the_volatile_variable_still_blocks_restore(self) -> None:
        before = self._sandbox_spec_with_token("token")
        after = self._sandbox_spec_with_token("token")
        after.containers[0].env = [after.containers[0].env[0]]

        self.assertNotEqual(
            CheckpointController._checkpoint_spec_digest(before),
            CheckpointController._checkpoint_spec_digest(after),
        )

    def test_legacy_checkpoint_digest_is_still_accepted(self) -> None:
        # A checkpoint recorded before masking stores the literal token.
        spec = self._sandbox_spec_with_token("token")
        legacy = CheckpointController._checkpoint_spec_digest(spec, mask_volatile=False)

        self.assertTrue(CheckpointController._spec_digest_matches(spec, legacy))
        self.assertTrue(CheckpointController._spec_digest_matches(
            spec, CheckpointController._checkpoint_spec_digest(spec)
        ))
        self.assertFalse(CheckpointController._spec_digest_matches(spec, ""))
        self.assertFalse(CheckpointController._spec_digest_matches(spec, "f" * 64))

    def test_restore_accepts_a_template_whose_storage_token_was_re_minted(self) -> None:
        script = PROCESS_SUPERVISOR_SCRIPTS["v3"]
        supervisor_digest = hashlib.sha256(script.encode()).hexdigest()
        checkpointed = self._sandbox_spec_with_token("token-at-checkpoint")
        checkpointed.containers[0].command = ["sh", "-c", script]
        expected = CheckpointController._checkpoint_spec_digest(checkpointed)

        restored = self._sandbox_spec_with_token("token-re-minted-at-start")
        restored.containers[0].command = ["sh", "-c", script]

        self.assertIsNone(CheckpointController._compatible_supervisor_script(
            restored, "v3", supervisor_digest, expected
        ))

    @staticmethod
    def _failing_controller(spec: dict) -> CheckpointController:
        controller = CheckpointController.__new__(CheckpointController)
        controller.custom = MagicMock()
        controller.apps = MagicMock()
        controller.core = MagicMock()
        controller.settings = SimpleNamespace(poll_seconds=1)
        controller._cleanup_restore_reservations = MagicMock()
        controller._drain_interruption_events = MagicMock()
        controller._drain_karpenter_disruptions = MagicMock()
        controller._schedule_periodic_checkpoints = MagicMock()
        controller._recover_missing_nodes = MagicMock()
        controller._track_active_nodes = MagicMock()
        controller._retire_interrupted_nodes = MagicMock()
        controller._retire_wedged_nodes = MagicMock()
        controller._fence_lost_nodes = MagicMock()
        controller._gc_checkpoint_requests = MagicMock()
        controller._set_status = MagicMock()
        controller._checkpoint_metadata_for_request = MagicMock(return_value=None)
        controller._checkpoint = MagicMock(side_effect=RuntimeError("DeadlineExceeded"))
        controller._stop_sandbox = MagicMock()
        controller._cold_restart = MagicMock(return_value={})
        controller.custom.list_cluster_custom_object.return_value = {"items": [{
            "apiVersion": "sandbox.gvisor.dev/v1alpha1",
            "kind": "SandboxCheckpoint",
            "metadata": {"name": "req", "namespace": "tenant-a"},
            "spec": spec,
            "status": {"phase": "Pending"},
        }]}
        return controller

    def test_failed_user_stop_checkpoint_leaves_the_sandbox_stopped(self) -> None:
        # A cancelled checkpoint pauses the container; stopping removes it.
        controller = self._failing_controller(
            {"sandbox": "demo", "operation": "checkpoint", "stopAfterCheckpoint": True}
        )
        controller.reconcile_once()

        controller._stop_sandbox.assert_called_once_with("tenant-a", "demo")
        controller._cold_restart.assert_not_called()
        phase, message = controller._set_status.call_args.args[1:3]
        self.assertEqual(phase, "Failed")
        self.assertIn("sandbox stopped", message)

    def test_failed_leave_running_checkpoint_unfreezes_the_sandbox(self) -> None:
        controller = self._failing_controller(
            {"sandbox": "demo", "operation": "checkpoint", "stopAfterCheckpoint": False}
        )
        controller.reconcile_once()

        controller._cold_restart.assert_called_once()
        phase, message = controller._set_status.call_args.args[1:3]
        self.assertEqual(phase, "Failed")
        self.assertIn("sandbox restarted", message)

    def test_recovery_failure_is_reported_and_never_hidden(self) -> None:
        controller = self._failing_controller(
            {"sandbox": "demo", "operation": "checkpoint", "stopAfterCheckpoint": False}
        )
        controller._cold_restart.side_effect = RuntimeError("no capacity")
        controller.reconcile_once()

        phase, message = controller._set_status.call_args.args[1:3]
        self.assertEqual(phase, "Failed")
        self.assertIn("sandbox recovery failed", message)

    def test_spot_checkpoint_failure_still_cold_restarts(self) -> None:
        controller = self._failing_controller({
            "sandbox": "demo", "operation": "checkpoint",
            "stopAfterCheckpoint": True, "reason": "spot-EC2 Spot Instance Interruption Warning",
        })
        controller.reconcile_once()

        controller._cold_restart.assert_called_once()
        phase, message = controller._set_status.call_args.args[1:3]
        self.assertEqual(phase, "Completed")
        self.assertIn("restarted safely", message)

    def test_interruption_events_are_long_polled(self) -> None:
        """Short polling samples a subset of SQS hosts and can hide a lone
        interruption warning for minutes, against a two-minute deadline."""

        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(
            interruption_queue_url="https://sqs.example/q",
            interruption_poll_seconds=5,
        )
        controller.sqs = MagicMock()
        controller.sqs.receive_message.return_value = {}
        controller._heartbeat = MagicMock()

        controller._drain_interruption_events()

        kwargs = controller.sqs.receive_message.call_args.kwargs
        self.assertEqual(kwargs["WaitTimeSeconds"], 5)
        self.assertGreater(kwargs["WaitTimeSeconds"], 0)

    def test_interruption_poll_seconds_is_clamped(self) -> None:
        required = {
            "CHECKPOINT_S3_BUCKET": "checkpoint-bucket",
            "CHECKPOINT_HELPER_IMAGE": "registry.example/helper@sha256:abc",
        }
        for raw, expected in (("0", 1), ("5", 5), ("20", 20), ("600", 20), ("-3", 1)):
            with self.subTest(raw), patch.dict(
                os.environ, {**required, "CHECKPOINT_INTERRUPTION_POLL_SECONDS": raw}, clear=False
            ):
                self.assertEqual(ControllerConfig.from_env().interruption_poll_seconds, expected)

    def test_spot_failure_prefers_the_newest_durable_checkpoint(self) -> None:
        """A hard interruption seldom saves the live sandbox; do not discard the
        process state the last recovery point still holds."""

        controller = self._failing_controller({
            "sandbox": "demo", "operation": "checkpoint",
            "stopAfterCheckpoint": True, "reason": "spot-EC2 Spot Instance Interruption Warning",
        })
        controller._durable_checkpoint_available = MagicMock(return_value=True)
        controller._recover_to_durable_checkpoint = MagicMock(
            return_value={"recoveryMode": "durable-restore"}
        )
        controller.reconcile_once()

        controller._recover_to_durable_checkpoint.assert_called_once()
        controller._cold_restart.assert_not_called()
        phase, message = controller._set_status.call_args.args[1:3]
        self.assertEqual(phase, "Completed")
        self.assertIn("durable checkpoint", message)

    def test_spot_failure_cold_restarts_when_nothing_durable_exists(self) -> None:
        controller = self._failing_controller({
            "sandbox": "demo", "operation": "checkpoint",
            "stopAfterCheckpoint": True, "reason": "spot-EC2 Spot Instance Interruption Warning",
        })
        controller._durable_checkpoint_available = MagicMock(return_value=False)
        controller._recover_to_durable_checkpoint = MagicMock()
        controller.reconcile_once()

        controller._recover_to_durable_checkpoint.assert_not_called()
        controller._cold_restart.assert_called_once()
        self.assertEqual(controller._set_status.call_args.args[1], "Completed")

    def test_spot_failure_falls_back_to_cold_restart_when_the_restore_fails(self) -> None:
        controller = self._failing_controller({
            "sandbox": "demo", "operation": "checkpoint",
            "stopAfterCheckpoint": True, "reason": "spot-EC2 Spot Instance Interruption Warning",
        })
        controller._durable_checkpoint_available = MagicMock(return_value=True)
        controller._recover_to_durable_checkpoint = MagicMock(
            side_effect=RuntimeError("no capacity in zone")
        )
        controller.reconcile_once()

        controller._cold_restart.assert_called_once()
        phase, message = controller._set_status.call_args.args[1:3]
        self.assertEqual(phase, "Completed")
        self.assertIn("restarted safely", message)

    def test_durable_checkpoint_needs_a_verified_digest_for_this_bucket(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(bucket="checkpoint-bucket")
        cases = {
            "complete": ({"s3Bucket": "checkpoint-bucket", "s3Key": "k.tar", "sha256": "a" * 64}, True),
            "other bucket": ({"s3Bucket": "elsewhere", "s3Key": "k.tar", "sha256": "a" * 64}, False),
            "no key": ({"s3Bucket": "checkpoint-bucket", "sha256": "a" * 64}, False),
            "bad digest": ({"s3Bucket": "checkpoint-bucket", "s3Key": "k.tar", "sha256": "zz"}, False),
            "empty": ({}, False),
        }
        for label, (fields, expected) in cases.items():
            with self.subTest(label):
                annotations = {f"{LATEST_PREFIX}{k}": v for k, v in fields.items()}
                controller._managed_deployment = MagicMock(
                    return_value=SimpleNamespace(metadata=SimpleNamespace(annotations=annotations))
                )
                self.assertIs(controller._durable_checkpoint_available("tenant-a", "demo"), expected)

    def test_durable_checkpoint_is_absent_when_the_deployment_cannot_be_read(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(bucket="checkpoint-bucket")
        controller._managed_deployment = MagicMock(side_effect=PermissionError("not managed"))

        self.assertFalse(controller._durable_checkpoint_available("tenant-a", "demo"))

    def test_failed_node_loss_restore_cold_restarts_instead_of_stopping(self) -> None:
        """The incident checkpoint referenced a git temp pack the workspace no
        longer had, so its restore could never succeed; the sandbox stayed down."""

        controller = self._failing_controller(
            {"sandbox": "demo", "operation": "restore", "reason": "source-node-lost"}
        )
        controller._restore = MagicMock(
            side_effect=RuntimeError('failed to walk "mathlib/.git/objects/pack/tmp_pack_0UUxox"')
        )
        controller.reconcile_once()

        controller._cold_restart.assert_called_once()
        phase, message = controller._set_status.call_args.args[1:3]
        self.assertEqual(phase, "Completed")
        self.assertIn("restarted safely", message)

    def test_failed_restore_is_not_treated_as_a_frozen_checkpoint(self) -> None:
        controller = self._failing_controller({"sandbox": "demo", "operation": "restore"})
        controller._restore = MagicMock(side_effect=RuntimeError("incompatible"))
        controller.reconcile_once()

        controller._stop_sandbox.assert_not_called()
        controller._cold_restart.assert_not_called()
        self.assertEqual(controller._set_status.call_args.args[1], "Failed")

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
        taints = controller.core.patch_node.call_args.args[1]["spec"]["taints"]
        self.assertEqual(taints[-1], {"key": CHECKPOINT_RESERVATION_TAINT, "value": name, "effect": "NoSchedule"})

    def test_reservation_taint_preserves_other_taints_and_retries_conflicts(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.core = MagicMock()
        node = client.V1Node(
            metadata=client.V1ObjectMeta(name="node-a", resource_version="123"),
            spec=client.V1NodeSpec(taints=[
                client.V1Taint(key="nvidia.com/gpu", effect="NoSchedule", value="true"),
                client.V1Taint(key=CHECKPOINT_RESERVATION_TAINT, effect="NoSchedule", value="reservation-a"),
            ]),
        )
        controller.core.read_node.return_value = node
        controller.core.patch_node.side_effect = [client.ApiException(status=409), None]
        controller._update_reservation_taint("node-a", "reservation-a", add=False)
        self.assertEqual(controller.core.patch_node.call_count, 2)
        body = controller.core.patch_node.call_args.args[1]
        self.assertEqual(body["metadata"]["resourceVersion"], "123")
        self.assertEqual(body["spec"]["taints"], [{"key": "nvidia.com/gpu", "effect": "NoSchedule", "value": "true"}])

    def test_controller_restart_cleans_abandoned_capacity_reservations(self) -> None:
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(helper_namespace="helpers")
        controller.core = MagicMock()
        controller.core.list_namespaced_pod.return_value.items = [client.V1Pod(
            metadata=client.V1ObjectMeta(name="reservation-a"),
            spec=client.V1PodSpec(containers=[], node_name="node-a"),
            status=client.V1PodStatus(phase="Running"),
        )]
        controller.core.list_node.return_value.items = [client.V1Node(
            metadata=client.V1ObjectMeta(name="node-a"),
            spec=client.V1NodeSpec(taints=[client.V1Taint(key=CHECKPOINT_RESERVATION_TAINT, value="reservation-a", effect="NoSchedule")]),
        )]
        controller._update_reservation_taint = MagicMock()
        controller._release_restore_node = MagicMock()
        controller._cleanup_restore_reservations(all_reservations=True)
        controller._update_reservation_taint.assert_called_once_with("node-a", "reservation-a", add=False)
        controller._release_restore_node.assert_called_once_with("reservation-a")

    def test_restore_pin_replaces_old_node_and_preserves_scheduling_constraints(self) -> None:
        pod_spec = client.V1PodSpec(containers=[], affinity=client.V1Affinity(
            node_affinity=client.V1NodeAffinity(
                required_during_scheduling_ignored_during_execution=client.V1NodeSelector(
                    node_selector_terms=[client.V1NodeSelectorTerm(
                        match_expressions=[client.V1NodeSelectorRequirement(
                            key="accelerator", operator="In", values=["nvidia-l4"]
                        )],
                        match_fields=[client.V1NodeSelectorRequirement(
                            key="metadata.name", operator="In", values=["old-node"]
                        )],
                    )],
                ),
            ),
        ))
        affinity = CheckpointController._restore_node_affinity(pod_spec, "new-node")
        term = affinity["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"][0]
        self.assertEqual(term["matchFields"], [{"key": "metadata.name", "operator": "In", "values": ["new-node"]}])
        self.assertEqual(term["matchExpressions"][0]["values"], ["nvidia-l4"])
        self.assertEqual(pod_spec.affinity.node_affinity.required_during_scheduling_ignored_during_execution.node_selector_terms[0].match_fields[0].values, ["old-node"])

    def test_restore_footprint_accounts_for_init_sidecars_overhead_and_gpus(self) -> None:
        pod_spec = client.V1PodSpec(
            containers=[client.V1Container(name="sandbox", resources=client.V1ResourceRequirements(
                requests={"cpu": "2", "memory": "4Gi"}, limits={"nvidia.com/gpu": "1"},
            ))],
            init_containers=[
                client.V1Container(name="proxy", restart_policy="Always", resources=client.V1ResourceRequirements(
                    requests={"cpu": "100m", "memory": "64Mi"},
                )),
                client.V1Container(name="setup", resources=client.V1ResourceRequirements(
                    requests={"cpu": "4", "memory": "1Gi"},
                )),
            ],
            overhead={"cpu": "50m", "memory": "128Mi"},
        )
        requests = CheckpointController._pod_resource_requests(pod_spec)
        self.assertEqual(requests["cpu"], "4.150")
        self.assertEqual(requests["memory"], str(4 * 1024**3 + 192 * 1024**2))
        self.assertEqual(requests["nvidia.com/gpu"], "1")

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
        volume_tags = {
            item["Key"]: item["Value"]
            for item in create_volume["TagSpecifications"][0]["Tags"]
        }
        self.assertEqual(volume_tags["ebs.csi.aws.com/cluster"], "true")
        self.assertTrue(volume_tags["CSIVolumeName"].startswith("demo-xaz-"))
        self.assertEqual(volume_tags["sandbox.gvisor.dev/managed"], "true")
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


class SpotDeadlineBudgetTests(unittest.TestCase):
    """Only EC2's interruption warning may shorten a checkpoint's budget."""

    def _controller(self, *, gpu: bool, reason: str | None, allow_gpu_live: bool = False):
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(
            bucket="checkpoint-bucket",
            checkpoint_cpu_timeout_seconds=180,
            checkpoint_gpu_timeout_seconds=900,
            spot_checkpoint_timeout_seconds=75,
            spot_gpu_live_checkpoint=allow_gpu_live,
            freeze_before_stop=True,
        )
        resources = (
            client.V1ResourceRequirements(limits={"nvidia.com/gpu": "1"}) if gpu else None
        )
        annotations = (
            {"dev.gvisor.internal.checkpoint.cuda-checkpoint-path": "/opt/cuda-checkpoint"}
            if gpu
            else {}
        )
        deployment = SimpleNamespace(
            metadata=SimpleNamespace(annotations={}),
            spec=SimpleNamespace(replicas=1),
        )
        pod = SimpleNamespace(
            metadata=SimpleNamespace(
                name="demo-pod",
                uid="pod-uid",
                annotations=annotations,
                deletion_timestamp=None,
            ),
            spec=SimpleNamespace(
                node_name="node-a",
                runtime_class_name="gvisor",
                containers=[
                    SimpleNamespace(
                        name="sandbox",
                        image="python@sha256:test",
                        resources=resources,
                        command=["sh", "-c", PROCESS_SUPERVISOR_SCRIPTS["v2"]],
                    )
                ],
            ),
            status=SimpleNamespace(
                phase="Running",
                conditions=[SimpleNamespace(type="Ready", status="True")],
                container_statuses=[
                    SimpleNamespace(
                        name="sandbox",
                        ready=True,
                        state=SimpleNamespace(running=SimpleNamespace()),
                    )
                ],
            ),
        )
        deployment.spec.template = SimpleNamespace(spec=pod.spec)
        controller.core = MagicMock()
        controller.core.list_namespaced_pod.return_value.items = [pod]
        controller.core.read_namespaced_pod.return_value = pod
        controller.core.read_node.return_value = SimpleNamespace(
            metadata=SimpleNamespace(
                labels={
                    "sandbox.gvisor.dev/runtime-release": "20260817.0",
                    "sandbox.gvisor.dev/restore-format": "directory-v1",
                }
            )
        )
        controller._managed_deployment = MagicMock(return_value=deployment)
        controller._reserve_restore_node = MagicMock(return_value="reservation")
        controller._release_restore_node = MagicMock()
        controller._kubelet_checkpoint = MagicMock()
        controller._signal_sandbox = MagicMock()
        controller._stop_sandbox = MagicMock()
        controller._run_helper = MagicMock(
            return_value={
                "sha256": "a" * 64,
                "size": 123,
                "sourceFile": "checkpoint-demo.tar",
                "nvidiaDriverVersion": "590.48.01",
            }
        )
        controller._gpu_compatibility = MagicMock(return_value="{}")
        controller._snapshot_workspace = MagicMock(return_value={})
        controller._patch_checkpoint_metadata = MagicMock()
        controller._cleanup_host_checkpoint = MagicMock()
        controller._delete_previous_checkpoint = MagicMock()
        spec = {"sandbox": "demo", "operation": "checkpoint", "stopAfterCheckpoint": True}
        if reason is not None:
            spec["reason"] = reason
        request = {"metadata": {"namespace": "tenant-a", "uid": "request-a"}, "spec": spec}
        return controller, request

    def test_rebalance_recommendation_keeps_the_full_gpu_budget(self) -> None:
        """An advisory warning arrives early; capping it lost the state it exists to save."""

        controller, request = self._controller(
            gpu=True, reason="spot-EC2 Instance Rebalance Recommendation"
        )

        controller._checkpoint(request)

        self.assertEqual(
            controller._kubelet_checkpoint.call_args.kwargs["timeout_seconds"], 900
        )

    def test_karpenter_disruption_keeps_the_full_budget(self) -> None:
        controller, request = self._controller(gpu=False, reason="spot-karpenter-disrupted")

        controller._checkpoint(request)

        self.assertEqual(
            controller._kubelet_checkpoint.call_args.kwargs["timeout_seconds"], 180
        )

    def test_interruption_warning_keeps_the_emergency_budget_for_cpu(self) -> None:
        controller, request = self._controller(
            gpu=False, reason="spot-EC2 Spot Instance Interruption Warning"
        )

        controller._checkpoint(request)

        self.assertEqual(
            controller._kubelet_checkpoint.call_args.kwargs["timeout_seconds"], 75
        )

    def test_cpu_stop_checkpoint_freezes_processes_but_gpu_does_not(self) -> None:
        controller, request = self._controller(gpu=False, reason="spot-EC2 Instance Rebalance Recommendation")
        controller._checkpoint(request)
        controller._signal_sandbox.assert_called_once()
        self.assertEqual(controller._signal_sandbox.call_args.args[2], "STOP")

        controller, request = self._controller(
            gpu=True, reason="spot-EC2 Instance Rebalance Recommendation", allow_gpu_live=True
        )
        controller._checkpoint(request)
        controller._signal_sandbox.assert_not_called()

    def test_a_failed_dump_never_leaves_the_live_sandbox_frozen(self) -> None:
        controller, request = self._controller(gpu=False, reason="spot-EC2 Instance Rebalance Recommendation")
        controller._kubelet_checkpoint.side_effect = RuntimeError("dump failed")
        controller._thaw_quietly = MagicMock()

        with self.assertRaisesRegex(RuntimeError, "dump failed"):
            controller._checkpoint(request)

        controller._thaw_quietly.assert_called_once()
        controller._stop_sandbox.assert_not_called()

    def test_interruption_warning_never_freezes_a_gpu_sandbox_it_cannot_save(self) -> None:
        """A dump that cannot finish in the window costs the freeze and the sandbox."""

        controller, request = self._controller(
            gpu=True, reason="spot-EC2 Spot Instance Interruption Warning"
        )

        with self.assertRaises(RuntimeError) as caught:
            controller._checkpoint(request)

        self.assertIn("interruption window", str(caught.exception))
        controller._kubelet_checkpoint.assert_not_called()
        controller._reserve_restore_node.assert_not_called()
        controller._stop_sandbox.assert_not_called()

    def test_gpu_dump_inside_the_window_is_opt_in(self) -> None:
        controller, request = self._controller(
            gpu=True,
            reason="spot-EC2 Spot Instance Interruption Warning",
            allow_gpu_live=True,
        )

        controller._checkpoint(request)

        self.assertEqual(
            controller._kubelet_checkpoint.call_args.kwargs["timeout_seconds"], 75
        )


if __name__ == "__main__":
    unittest.main()


class DisruptionGuardTests(unittest.TestCase):
    """A FIS Spot interruption let Karpenter drain the node 35s after the warning,
    before the checkpoint finished; zero-eviction PDBs make that drain wait."""

    @staticmethod
    def _deployment(name: str, *, instant: bool = False):
        labels = {"gvisor-sandbox/startup-class": "instant"} if instant else {}
        return SimpleNamespace(metadata=SimpleNamespace(namespace="tenant-a", name=name, uid=f"uid-{name}", labels=labels))

    def _controller(self, deployments, guards):
        controller = CheckpointController.__new__(CheckpointController)
        controller.api_client = MagicMock()
        controller.apps = MagicMock()
        controller.apps.list_deployment_for_all_namespaces.return_value.items = deployments
        policy = MagicMock()
        policy.list_pod_disruption_budget_for_all_namespaces.return_value.items = guards
        return controller, policy

    def test_durable_sandboxes_get_an_owned_zero_eviction_guard(self) -> None:
        controller, policy = self._controller(
            [self._deployment("durable"), self._deployment("disposable", instant=True)], []
        )
        with patch("gvisor_checkpoint.controller.client.PolicyV1Api", return_value=policy):
            controller._ensure_disruption_guards(force=True)

        policy.create_namespaced_pod_disruption_budget.assert_called_once()
        namespace, body = policy.create_namespaced_pod_disruption_budget.call_args.args
        self.assertEqual(namespace, "tenant-a")
        self.assertEqual(body.spec.max_unavailable, 0)
        self.assertEqual(body.spec.selector.match_labels["sandbox.platform/name"], "durable")
        self.assertEqual(body.metadata.owner_references[0].uid, "uid-durable")
        policy.delete_namespaced_pod_disruption_budget.assert_not_called()

    def test_orphaned_guards_are_removed_and_existing_ones_kept(self) -> None:
        guard = lambda name: SimpleNamespace(  # noqa: E731
            metadata=SimpleNamespace(name=f"{name}-checkpoint-guard", namespace="tenant-a",
                                     labels={"sandbox.platform/name": name})
        )
        controller, policy = self._controller([self._deployment("kept")], [guard("kept"), guard("gone")])
        with patch("gvisor_checkpoint.controller.client.PolicyV1Api", return_value=policy):
            controller._ensure_disruption_guards(force=True)

        policy.create_namespaced_pod_disruption_budget.assert_not_called()
        policy.delete_namespaced_pod_disruption_budget.assert_called_once_with("gone-checkpoint-guard", "tenant-a")

    def test_guards_are_reconciled_at_most_once_a_minute(self) -> None:
        controller, policy = self._controller([], [])
        with patch("gvisor_checkpoint.controller.client.PolicyV1Api", return_value=policy):
            controller._ensure_disruption_guards()
            controller._ensure_disruption_guards()
        self.assertEqual(controller.apps.list_deployment_for_all_namespaces.call_count, 1)


class StopIntentReservationTests(unittest.TestCase):
    """A stopping checkpoint asks the patched shim to end the sandbox inside
    runsc (no --leave-running), closing the dump-to-stop replay window for CPU
    and GPU alike; freezing with SIGSTOP hung cuda-checkpoint for 15 minutes."""

    def _controller(self):
        controller = CheckpointController.__new__(CheckpointController)
        controller.settings = SimpleNamespace(helper_namespace="gvisor-checkpoint-system", image="helper@sha256:x")
        controller.core = MagicMock()
        controller._update_reservation_taint = MagicMock()
        return controller

    def test_stop_intent_reservation_writes_a_marker_and_reports_ready_on_it(self) -> None:
        controller = self._controller()
        uid = "035a951c-afcb-46c4-b366-17afe0a24a39"
        controller._reserve_restore_node("node-a", stop_intent_uid=uid)

        pod = controller.core.create_namespaced_pod.call_args.args[1]
        container = pod.spec.containers[0]
        self.assertEqual(pod.spec.volumes[0].host_path.path, "/run/gvisor-checkpoint/stop")
        probe = container.readiness_probe._exec.command
        self.assertEqual(probe[:2], ["python", "-c"])
        self.assertIn(f"/intent/{uid}", probe[2])
        compile(probe[2], "<probe>", "exec")
        self.assertIn(f"/intent/{uid}", container.command[2])
        compile(container.command[2], "<reservation>", "exec")
        # A grace period lets the marker be removed when the reservation ends.
        self.assertEqual(pod.spec.termination_grace_period_seconds, 5)

    def test_plain_reservation_is_unchanged(self) -> None:
        controller = self._controller()
        controller._reserve_restore_node("node-a")
        pod = controller.core.create_namespaced_pod.call_args.args[1]
        self.assertIsNone(pod.spec.volumes)
        self.assertEqual(pod.spec.termination_grace_period_seconds, 0)
        self.assertTrue(pod.spec.containers[0].security_context.run_as_non_root)

    def test_stop_intent_rejects_anything_but_a_pod_uid(self) -> None:
        with self.assertRaises(ValueError):
            self._controller()._reserve_restore_node("node-a", stop_intent_uid="../../etc/passwd")

    def test_an_unconfirmed_marker_never_blocks_the_checkpoint(self) -> None:
        controller = self._controller()
        controller.core.read_namespaced_pod.return_value = SimpleNamespace(
            status=SimpleNamespace(phase="Pending", conditions=[])
        )
        clock = iter(range(0, 1000))
        with patch("gvisor_checkpoint.controller.time.monotonic", lambda: next(clock)), patch(
            "gvisor_checkpoint.controller.time.sleep"
        ):
            self.assertFalse(controller._wait_reservation_ready("r", timeout_seconds=30))


class AlreadyHandledRequestTests(unittest.TestCase):
    """Duplicate Spot requests rewound a healthy sandbox three times: a
    checkpoint for a stopped sandbox and a restore for a running one each fell
    into the Spot fallback, which stops and restores the last recovery point."""

    def _controller(self, request, failure):
        from gvisor_checkpoint.controller import SandboxAlreadyHandled  # noqa: F401

        controller = CheckpointController.__new__(CheckpointController)
        controller._cleanup_restore_reservations = MagicMock()
        controller._ensure_disruption_guards = MagicMock()
        controller._drain_interruption_events = MagicMock()
        controller._drain_karpenter_disruptions = MagicMock()
        controller.custom = MagicMock()
        controller.custom.list_cluster_custom_object.return_value = {"items": [request]}
        controller._set_status = MagicMock()
        controller._checkpoint_metadata_for_request = MagicMock(return_value=None)
        controller._checkpoint = MagicMock(side_effect=failure)
        controller._restore = MagicMock(side_effect=failure)
        controller._durable_checkpoint_available = MagicMock(return_value=True)
        controller._recover_to_durable_checkpoint = MagicMock()
        controller._cold_restart = MagicMock()
        for name in ("_reconcile_periodic_checkpoints", "_retire_drained_interrupted_nodes", "_garbage_collect"):
            setattr(controller, name, MagicMock())
        return controller

    def test_duplicate_spot_requests_are_skipped_not_rewound(self) -> None:
        from gvisor_checkpoint.controller import SandboxAlreadyHandled

        for operation, message in (
            ("checkpoint", "sandbox is not running"),
            ("restore", "sandbox must be stopped before restore"),
        ):
            with self.subTest(operation=operation):
                request = {
                    "metadata": {"namespace": "tenant-a", "name": "req"},
                    "spec": {"sandbox": "demo", "operation": operation,
                             "reason": "spot-EC2 Instance Rebalance Recommendation"},
                }
                controller = self._controller(request, SandboxAlreadyHandled(message))
                with contextlib.suppress(Exception):
                    controller.reconcile_once()
                controller._recover_to_durable_checkpoint.assert_not_called()
                controller._cold_restart.assert_not_called()
                final = controller._set_status.call_args_list[-1].args
                self.assertEqual(final[1], "Completed")
                self.assertTrue(final[3]["skipped"])

    def test_a_genuinely_lost_sandbox_still_uses_the_fallback(self) -> None:
        request = {
            "metadata": {"namespace": "tenant-a", "name": "req"},
            "spec": {"sandbox": "demo", "operation": "checkpoint",
                     "reason": "spot-EC2 Spot Instance Interruption Warning"},
        }
        controller = self._controller(request, RuntimeError("sandbox pod changed or stopped before checkpoint"))
        with contextlib.suppress(Exception):
            controller.reconcile_once()
        controller._recover_to_durable_checkpoint.assert_called_once()
