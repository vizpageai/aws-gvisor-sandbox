from __future__ import annotations

import base64
import hashlib
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from gvisor_sandbox import (
    GPU,
    CommandResult,
    CommandStillRunning,
    ComputeResources,
    DatabaseProxy,
    EBSBlockStorage,
    EphemeralWorkspace,
    RuntimeMode,
    S3ObjectStorage,
    SandboxPlatform,
    SandboxSpec,
    SecretEnvVar,
    SecurityProfile,
    UnsupportedConfiguration,
)
from gvisor_sandbox.cli import _key_values
from gvisor_sandbox.client import GvisorSandbox
from gvisor_sandbox.platform import (
    EXPIRES_ANNOTATION,
    PROCESS_SUPERVISOR_ANNOTATION,
    PROCESS_SUPERVISOR_DIGEST_ANNOTATION,
    PROCESS_SUPERVISOR_ROOT,
    PROCESS_SUPERVISOR_SCRIPTS,
    PROCESS_SUPERVISOR_SHA256,
    PROCESS_SUPERVISOR_VERSION,
    PUBLIC_APP_REPLICAS_LABEL,
    SPEC_ANNOTATION,
    SandboxHandle,
)


class _ApiError(Exception):
    """Kubernetes ApiException stand-in; the platform reads only .status."""

    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


class PlatformResourceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.platform = SandboxPlatform(namespace="sandboxes")

    def test_published_process_supervisor_versions_are_immutable(self) -> None:
        self.assertEqual(PROCESS_SUPERVISOR_VERSION, "v3")
        self.assertEqual(
            hashlib.sha256(PROCESS_SUPERVISOR_SCRIPTS["v1"].encode()).hexdigest(),
            "d5dbe31caf7bb703210edacb805276d39b2b8b9bcacdfd329fe24e004ab7bb02",
        )
        self.assertEqual(
            hashlib.sha256(PROCESS_SUPERVISOR_SCRIPTS["v2"].encode()).hexdigest(),
            "fc118e3400c059539ba73f3409475822ea4ae2023782b836489746bef3476dfa",
        )
        self.assertEqual(
            hashlib.sha256(PROCESS_SUPERVISOR_SCRIPTS["v3"].encode()).hexdigest(),
            "34def95c204810404ca02f40ed3211a5fa11b3bdd168c28a1df1f72d6492c263",
        )

    def test_every_container_is_guaranteed_qos(self) -> None:
        # Burstable containers get an oom_score_adj derived from the node's
        # memory capacity, which differs across instance types and makes a
        # gVisor checkpoint unrestorable elsewhere. Requests must equal limits
        # for cpu and memory on every container, sidecars included.
        spec = SandboxSpec(
            resources=ComputeResources(cpu="1", memory="8Gi"),
            database_proxy=DatabaseProxy(
                image="registry.example/socat@sha256:abc",
                upstream_host="db.example.svc.cluster.local",
                tls_secret_name="tenant-db-tls",
            ),
        )
        deployment = self.platform._deployment("guaranteed-agent", spec, replicas=1)
        containers = deployment.spec.template.spec.containers
        self.assertGreater(len(containers), 1, "expected the database sidecar to be injected")
        for container in containers:
            resources = container.resources
            for key in ("cpu", "memory"):
                self.assertEqual(
                    resources.requests[key],
                    resources.limits[key],
                    f"{container.name}.{key} must be a fixed reservation",
                )

    def test_burst_ceilings_raise_only_the_limits(self) -> None:
        spec = SandboxSpec(
            resources=ComputeResources(cpu="100m", memory="256Mi", burst_cpu="1", burst_memory="2Gi")
        )
        sandbox = self.platform._deployment("app-copy", spec, replicas=1).spec.template.spec.containers[0]
        self.assertEqual(sandbox.resources.requests["cpu"], "100m")
        self.assertEqual(sandbox.resources.requests["memory"], "256Mi")
        self.assertEqual(sandbox.resources.limits["cpu"], "1")
        self.assertEqual(sandbox.resources.limits["memory"], "2Gi")

    def test_legacy_stored_limits_do_not_become_burst_ceilings(self) -> None:
        import json

        from gvisor_sandbox.platform import SPEC_ANNOTATION

        payload = self.platform._spec_payload(SandboxSpec())
        payload["resources"].update({"cpu_limit": "2", "memory_limit": "4Gi"})
        restored = self.platform._stored_spec({SPEC_ANNOTATION: json.dumps(payload)})
        self.assertIsNone(restored.resources.burst_cpu)
        self.assertIsNone(restored.resources.burst_memory)

    def test_cpu_auto_runtime_uses_gvisor(self) -> None:
        deployment = self.platform._deployment("cpu-agent", SandboxSpec(), replicas=1)
        pod_spec = deployment.spec.template.spec
        self.assertEqual(pod_spec.runtime_class_name, "gvisor")
        self.assertEqual(pod_spec.restart_policy, "Always")
        self.assertEqual(pod_spec.node_selector, {"runtime.gvisor.dev/enabled": "true"})
        self.assertEqual(pod_spec.containers[0].resources.limits["cpu"], "500m")
        self.assertEqual(pod_spec.containers[0].resources.limits["memory"], "2Gi")
        self.assertEqual(pod_spec.containers[0].resources.limits["ephemeral-storage"], "4Gi")
        self.assertFalse(pod_spec.automount_service_account_token)
        self.assertFalse(pod_spec.enable_service_links)
        self.assertEqual(pod_spec.termination_grace_period_seconds, 10)
        self.assertEqual(pod_spec.containers[0].security_context.capabilities.drop, ["ALL"])
        self.assertIsNone(pod_spec.containers[0].security_context.capabilities.add)
        warm = pod_spec.affinity.pod_affinity.preferred_during_scheduling_ignored_during_execution[0]
        self.assertEqual(warm.weight, 100)
        self.assertEqual(warm.pod_affinity_term.namespaces, ["gvisor-warm-system"])
        self.assertEqual(
            warm.pod_affinity_term.label_selector.match_labels,
            {"app": "gvisor-warm-cache"},
        )
        self.assertEqual(warm.pod_affinity_term.topology_key, "kubernetes.io/hostname")

    def test_replicated_application_uses_ephemeral_storage_and_health_readiness(self) -> None:
        spec = SandboxSpec(
            ephemeral_workspace=EphemeralWorkspace(size_gib=4),
            env={
                "VIZPAGE_APP_HEALTH_PORT": "3000",
                "VIZPAGE_APP_HEALTH_PATH": "/health",
            },
            labels={"gvisor-sandbox/public-app-kind": "deployment"},
        )
        deployment = self.platform._deployment("web-app", spec, replicas=3)
        self.assertEqual(deployment.spec.replicas, 3)
        pod_spec = deployment.spec.template.spec
        self.assertIsNone(pod_spec.volumes[0].persistent_volume_claim)
        self.assertEqual(pod_spec.volumes[0].empty_dir.size_limit, "4Gi")
        probe = pod_spec.containers[0].readiness_probe
        self.assertEqual(probe.http_get.port, 3000)
        self.assertEqual(probe.http_get.path, "/health")
        self.assertIsNotNone(pod_spec.affinity.pod_anti_affinity)
        self.assertEqual(pod_spec.topology_spread_constraints[0].topology_key, "topology.kubernetes.io/zone")

    def test_create_replicated_rejects_ebs_and_creates_requested_deployment(self) -> None:
        apps = MagicMock()
        spec = SandboxSpec(ephemeral_workspace=EphemeralWorkspace())
        with (
            patch.object(self.platform, "_apps_api", return_value=apps),
            patch.object(self.platform, "_validate_service_account"),
            patch.object(self.platform, "_wait_for_replicas") as wait,
        ):
            self.platform.create_replicated("web-app", spec, replicas=3)
        deployment = apps.create_namespaced_deployment.call_args.kwargs["body"]
        self.assertEqual(deployment.spec.replicas, 3)
        wait.assert_called_once_with("web-app", 3, 600)

        with self.assertRaisesRegex(ValueError, "cannot use EBS"):
            self.platform.create_replicated(
                "web-app",
                SandboxSpec(ebs=EBSBlockStorage(pvc_name="workspace")),
            )

    def test_create_replicated_rolls_back_when_readiness_fails(self) -> None:
        apps = MagicMock()
        spec = SandboxSpec(ephemeral_workspace=EphemeralWorkspace())
        with (
            patch.object(self.platform, "_apps_api", return_value=apps),
            patch.object(self.platform, "_validate_service_account"),
            patch.object(self.platform, "_wait_for_replicas", side_effect=TimeoutError("not ready")),
            self.assertRaisesRegex(TimeoutError, "not ready"),
        ):
            self.platform.create_replicated("web-app", spec)

        apps.delete_namespaced_deployment.assert_called_once_with("web-app", "sandboxes")

    def test_scale_replicated_persists_public_application_replica_intent(self) -> None:
        apps = MagicMock()
        spec = SandboxSpec(
            ephemeral_workspace=EphemeralWorkspace(),
            labels={"gvisor-sandbox/public-app-kind": "deployment", PUBLIC_APP_REPLICAS_LABEL: "1"},
        )
        with (
            patch.object(self.platform, "_apps_api", return_value=apps),
            patch.object(self.platform, "sandbox_spec", return_value=spec),
            patch.object(self.platform, "_wait_for_replicas") as wait,
        ):
            self.platform.scale_replicated("web-app", 3)

        body = apps.patch_namespaced_deployment.call_args.args[2]
        self.assertEqual(body["spec"]["replicas"], 3)
        stored = self.platform._stored_spec(body["metadata"]["annotations"])
        self.assertEqual(stored.labels[PUBLIC_APP_REPLICAS_LABEL], "3")
        wait.assert_called_once_with("web-app", 3, 600)

    def test_developer_profile_adds_only_package_manager_capabilities(self) -> None:
        deployment = self.platform._deployment(
            "developer-agent", SandboxSpec(security_profile="developer"), replicas=1
        )
        capabilities = deployment.spec.template.spec.containers[0].security_context.capabilities
        self.assertEqual(capabilities.drop, ["ALL"])
        self.assertEqual(
            capabilities.add,
            ["CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "SETGID", "SETUID", "SETFCAP"],
        )

    def test_job_has_server_side_deadline(self) -> None:
        job = self.platform._job(
            "bounded-job",
            SandboxSpec(),
            ["python", "-c", "print('ok')"],
            3600,
            active_deadline_seconds=300,
        )
        self.assertEqual(job.spec.active_deadline_seconds, 300)
        self.assertEqual(job.spec.ttl_seconds_after_finished, 3600)

    def test_gpu_auto_runtime_uses_gvisor_nvproxy(self) -> None:
        spec = SandboxSpec(gpu=GPU.from_type("nvidia-gpu"))
        deployment = self.platform._deployment("gpu-agent", spec, replicas=1)
        pod_spec = deployment.spec.template.spec
        resources = pod_spec.containers[0].resources
        self.assertEqual(pod_spec.runtime_class_name, "gvisor-nvproxy")
        self.assertEqual(pod_spec.node_selector["accelerator"], "nvidia-gpu")
        self.assertEqual(resources.requests["nvidia.com/gpu"], "1")
        self.assertEqual(resources.limits["nvidia.com/gpu"], "1")
        self.assertEqual(pod_spec.tolerations[0].key, "nvidia.com/gpu")
        self.assertEqual(pod_spec.tolerations[0].operator, "Exists")
        self.assertIsNone(pod_spec.tolerations[0].value)
        self.assertEqual(pod_spec.tolerations[0].effect, "NoSchedule")
        self.assertIsNone(pod_spec.affinity)

    def test_gpu_with_gvisor_is_rejected(self) -> None:
        with self.assertRaises(UnsupportedConfiguration):
            SandboxSpec(runtime=RuntimeMode.GVISOR, gpu=GPU.from_type("nvidia-l4"))

    def test_explicit_gvisor_nvproxy_requires_gpu(self) -> None:
        with self.assertRaises(UnsupportedConfiguration):
            SandboxSpec(runtime=RuntimeMode.GVISOR_NVPROXY)

    def test_explicit_gvisor_nvproxy_uses_gpu_runtime(self) -> None:
        spec = SandboxSpec(runtime=RuntimeMode.GVISOR_NVPROXY, gpu=GPU.from_type("nvidia-l4"))
        deployment = self.platform._deployment("gpu-agent", spec, replicas=1)
        self.assertEqual(deployment.spec.template.spec.runtime_class_name, "gvisor-nvproxy")

    def test_explicit_native_gpu_is_compatibility_fallback(self) -> None:
        spec = SandboxSpec(runtime=RuntimeMode.NATIVE, gpu=GPU.from_type("nvidia-l4"))
        deployment = self.platform._deployment("gpu-agent", spec, replicas=1)
        self.assertIsNone(deployment.spec.template.spec.runtime_class_name)

    def test_legacy_client_defaults_gpu_to_nvproxy(self) -> None:
        client = GvisorSandbox()
        self.assertEqual(client._runtime_class(GPU.from_type("nvidia-l4")), "gvisor-nvproxy")
        self.assertEqual(client._runtime_class(None), "gvisor")

    def test_s3_and_ebs_are_connected_to_container(self) -> None:
        spec = SandboxSpec(
            s3=S3ObjectStorage.from_uri("s3://agent-data/team-a", region="us-east-1"),
            ebs=EBSBlockStorage(size_gib=20, mount_path="/work"),
        )
        deployment = self.platform._deployment("stored-agent", spec, replicas=1)
        container = deployment.spec.template.spec.containers[0]
        env = {item.name: item.value for item in container.env}
        self.assertEqual(env["SANDBOX_S3_URI"], "s3://agent-data/team-a")
        self.assertEqual(env["SANDBOX_WORKSPACE"], "/work")
        self.assertEqual(container.volume_mounts[0].mount_path, "/work")

    def test_instant_workspace_is_an_ownerless_disposable_pod(self) -> None:
        workspace = EphemeralWorkspace(size_gib=4)
        self.platform.checkpoint_restore_enabled = True
        deployment = self.platform._deployment(
            "instant-agent",
            SandboxSpec(
                image="python@sha256:test",
                ephemeral_workspace=workspace,
                resources=ComputeResources(ephemeral_storage="5Gi"),
            ),
            replicas=0,
        )
        disposable = self.platform._disposable_pod(
            "instant-agent",
            SandboxSpec(
                image="python@sha256:test",
                ephemeral_workspace=workspace,
                resources=ComputeResources(ephemeral_storage="5Gi"),
            ),
        )

        pod = disposable.spec
        volume = next(item for item in pod.volumes if item.name == "workspace")
        self.assertIsNotNone(volume.empty_dir)
        self.assertEqual(volume.empty_dir.size_limit, "4Gi")
        self.assertIsNone(volume.persistent_volume_claim)
        self.assertIsNone(pod.init_containers)
        self.assertEqual([item.name for item in pod.containers], ["sandbox"])
        self.assertEqual(pod.containers[0].working_dir, "/workspace")
        self.assertEqual(pod.restart_policy, "Never")
        self.assertEqual(pod.termination_grace_period_seconds, 10)
        self.assertIsNone(disposable.metadata.owner_references)
        self.assertEqual(deployment.spec.replicas, 0)
        self.assertNotIn("karpenter.sh/do-not-disrupt", deployment.metadata.annotations)

    def test_instant_gpu_does_not_mount_checkpoint_helper(self) -> None:
        self.platform.checkpoint_restore_enabled = True
        spec = SandboxSpec(
            image="gpu@sha256:test",
            gpu=GPU(
                type="l4-3gb",
                count=1,
                node_selector={"karpenter.k8s.aws/instance-family": "g6f"},
            ),
            ephemeral_workspace=EphemeralWorkspace(size_gib=4),
        )

        pod = self.platform._disposable_pod("instant-gpu", spec)

        self.assertEqual(pod.spec.runtime_class_name, "gvisor-nvproxy")
        self.assertFalse(
            any(volume.name == "gvisor-checkpoint-tools" for volume in pod.spec.volumes)
        )
        self.assertNotIn(
            "dev.gvisor.internal.cuda-checkpoint-path",
            pod.metadata.annotations,
        )

    def test_tenant_warm_pool_has_no_session_environment(self) -> None:
        core = MagicMock()
        core.list_namespaced_pod.return_value.items = []
        spec = SandboxSpec(
            image="python@sha256:test",
            env={"SANDBOX_STORAGE_TOKEN": "tenant-secret"},
            ephemeral_workspace=EphemeralWorkspace(),
            labels={"gvisor-sandbox/owner": "tenant-a"},
        )
        with patch.object(self.platform, "_core_api", return_value=core):
            slots = self.platform.ensure_disposable_pool(spec)

        self.assertEqual(len(slots), 1)
        pod = core.create_namespaced_pod.call_args.args[1]
        self.assertEqual(pod.metadata.labels["sandbox.platform/kind"], "warm")
        self.assertEqual(pod.metadata.labels["gvisor-sandbox/owner"], "tenant-a")
        env = {item.name: item.value for item in pod.spec.containers[0].env}
        self.assertNotIn("SANDBOX_STORAGE_TOKEN", env)
        self.assertEqual(env["SANDBOX_WARM_POOL_IDLE_SECONDS"], "900")
        self.assertEqual(pod.spec.restart_policy, "Never")

    def _gpu_reclaim_fixture(self, pods):
        spec = SandboxSpec(
            image="blender@sha256:test",
            gpu=GPU(type="l4-3gb", count=1, node_selector={"karpenter.k8s.aws/instance-family": "g6f"}),
            resources=ComputeResources(cpu="1", memory="4Gi"),
            ephemeral_workspace=EphemeralWorkspace(),
        )
        core = MagicMock()
        core.list_namespaced_pod.return_value.items = pods
        # The app's service account cannot read Nodes; reclaim must not need to.
        core.read_node.side_effect = _ApiError(403)
        return spec, core

    @staticmethod
    def _idle_warm(name, node, *, created="2026-09-23T19:00:00Z", version="1", ready=True, deleting=None,
                   cpu="1", memory="4Gi", gpu="1", family="g6f"):
        return SimpleNamespace(
            metadata=SimpleNamespace(name=name, deletion_timestamp=deleting, resource_version=version,
                                     creation_timestamp=created),
            spec=SimpleNamespace(
                node_name=node,
                node_selector={"karpenter.k8s.aws/instance-family": family},
                containers=[SimpleNamespace(
                    name="sandbox",
                    resources=SimpleNamespace(requests={"cpu": cpu, "memory": memory, "nvidia.com/gpu": gpu}),
                )],
            ),
            status=SimpleNamespace(
                phase="Running" if ready else "Pending",
                conditions=[SimpleNamespace(type="Ready", status="True" if ready else "False")],
            ),
        )

    def test_reclaim_frees_the_oldest_idle_warm_gpu_without_reading_nodes(self) -> None:
        """An idle warm Pod holds a g6f node's only GPU at tenant priority, so a
        request without a warm match used to launch a fresh (Spot) node."""

        newer = self._idle_warm("warm-new", "node-new", created="2026-09-23T19:00:00Z", version="4")
        older = self._idle_warm("warm-old", "node-old", created="2026-09-22T19:00:00Z", version="7")
        spec, core = self._gpu_reclaim_fixture([newer, older])
        with patch.object(self.platform, "_core_api", return_value=core):
            freed = self.platform.reclaim_idle_warm_capacity(spec)

        self.assertEqual(freed, "node-old")
        core.delete_namespaced_pod.assert_called_once_with(
            "warm-old", "sandboxes",
            body={"gracePeriodSeconds": 0, "preconditions": {"resourceVersion": "7"}},
        )
        core.read_node.assert_not_called()
        selector = core.list_namespaced_pod.call_args.kwargs["label_selector"]
        self.assertIn("sandbox.platform/neutral-pool=true", selector)

    def test_reclaim_skips_warm_pods_that_cannot_host_the_request(self) -> None:
        pods = [
            self._idle_warm("warm-starting", "n1", ready=False),
            self._idle_warm("warm-deleting", "n2", deleting="2026-09-23T20:00:00Z"),
            self._idle_warm("warm-small", "n3", memory="2Gi"),
            self._idle_warm("warm-other-gpu", "n4", family="g6"),
        ]
        spec, core = self._gpu_reclaim_fixture(pods)
        with patch.object(self.platform, "_core_api", return_value=core):
            self.assertIsNone(self.platform.reclaim_idle_warm_capacity(spec))
        core.delete_namespaced_pod.assert_not_called()

    def test_reclaim_yields_to_a_concurrent_claim(self) -> None:
        """A claim relabels the Pod, changing its resourceVersion; never delete it."""

        first = self._idle_warm("warm-a", "na", created="2026-09-23T18:00:00Z", version="1")
        second = self._idle_warm("warm-b", "nb", created="2026-09-23T19:00:00Z", version="2")
        spec, core = self._gpu_reclaim_fixture([first, second])
        core.delete_namespaced_pod.side_effect = [_ApiError(409), None]
        with patch.object(self.platform, "_core_api", return_value=core):
            self.assertEqual(self.platform.reclaim_idle_warm_capacity(spec), "nb")
        self.assertEqual(core.delete_namespaced_pod.call_count, 2)

    def test_reclaim_is_a_no_op_for_cpu_sandboxes(self) -> None:
        core = MagicMock()
        spec = SandboxSpec(image="python@sha256:test", ephemeral_workspace=EphemeralWorkspace())
        with patch.object(self.platform, "_core_api", return_value=core):
            self.assertIsNone(self.platform.reclaim_idle_warm_capacity(spec))
        core.list_namespaced_pod.assert_not_called()

    def test_expire_idle_warm_pods_keeps_seeded_and_young_profiles(self) -> None:
        from datetime import datetime, timezone

        now = datetime(2026, 9, 24, 2, 0, tzinfo=timezone.utc)

        def warm(name, key, created, *, phase="Running", idle="900", version="1"):
            return SimpleNamespace(
                metadata=SimpleNamespace(
                    name=name, labels={"sandbox.platform/warm-key": key}, deletion_timestamp=None,
                    creation_timestamp=datetime.fromisoformat(created), resource_version=version,
                ),
                spec=SimpleNamespace(containers=[SimpleNamespace(
                    name="sandbox",
                    env=[SimpleNamespace(name="SANDBOX_WARM_POOL_IDLE_SECONDS", value=idle)],
                )]),
                status=SimpleNamespace(phase=phase),
            )

        pods = [
            warm("seeded-old", "cuda", "2026-09-23T20:00:00+00:00"),
            warm("refill-old", "blender", "2026-09-24T01:40:00+00:00", version="7"),
            warm("refill-young", "blender6", "2026-09-24T01:50:00+00:00"),
            warm("refill-failed", "blender8", "2026-09-24T01:59:00+00:00", phase="Failed", version="3"),
            warm("refill-no-timer", "other", "2026-09-23T00:00:00+00:00", idle="0"),
        ]
        core = MagicMock()
        core.list_namespaced_pod.return_value.items = pods
        with patch.object(self.platform, "_core_api", return_value=core):
            expired = self.platform.expire_idle_warm_pods(keep_keys={"cuda"}, now=now)

        self.assertEqual(expired, ["refill-old", "refill-failed"])
        core.delete_namespaced_pod.assert_any_call(
            "refill-old", "sandboxes",
            body={"gracePeriodSeconds": 0, "preconditions": {"resourceVersion": "7"}},
        )
        self.assertIn("sandbox.platform/neutral-pool=true", core.list_namespaced_pod.call_args.kwargs["label_selector"])

    def test_expire_idle_warm_pods_yields_to_a_concurrent_claim(self) -> None:
        from datetime import datetime, timezone

        pod = SimpleNamespace(
            metadata=SimpleNamespace(name="warm-a", labels={"sandbox.platform/warm-key": "x"},
                                     deletion_timestamp=None, resource_version="1",
                                     creation_timestamp=datetime(2026, 9, 1, tzinfo=timezone.utc)),
            spec=SimpleNamespace(containers=[SimpleNamespace(
                name="sandbox", env=[SimpleNamespace(name="SANDBOX_WARM_POOL_IDLE_SECONDS", value="900")])]),
            status=SimpleNamespace(phase="Running"),
        )
        core = MagicMock()
        core.list_namespaced_pod.return_value.items = [pod]
        core.delete_namespaced_pod.side_effect = _ApiError(409)
        with patch.object(self.platform, "_core_api", return_value=core):
            self.assertEqual(self.platform.expire_idle_warm_pods(keep_keys=set()), [])

    def test_startup_progress_classifies_without_exposing_placement(self) -> None:
        from datetime import datetime, timedelta, timezone

        created = datetime.now(timezone.utc) - timedelta(seconds=30)

        def pod(*, node=None, phase="Pending", waiting=None, running=False, ready=False, terminated=False):
            state = SimpleNamespace(
                waiting=SimpleNamespace(reason=waiting) if waiting else None,
                running=SimpleNamespace() if running else None,
                terminated=SimpleNamespace(exit_code=128) if terminated else None,
            )
            return SimpleNamespace(
                metadata=SimpleNamespace(creation_timestamp=created),
                spec=SimpleNamespace(node_name=node),
                status=SimpleNamespace(phase=phase, init_container_statuses=[],
                                       container_statuses=[SimpleNamespace(state=state)] if (waiting or running or terminated) else []),
                _ready=ready,
            )

        cases = [
            (pod(), "waiting_for_capacity"),
            (pod(node="n1", waiting="ContainerCreating"), "starting_environment"),
            (pod(node="n1", waiting="ImagePullBackOff"), "error"),
            (pod(node="n1", phase="Running", running=True), "starting"),
            (pod(node="n1", phase="Running", running=True, ready=True), "ready"),
            (pod(node="n1", phase="Failed"), "error"),
            # An image without /bin/sh: the sandbox exits while its sidecar keeps the Pod Running.
            (pod(node="n1", phase="Running", terminated=True), "error"),
        ]
        for current, expected in cases:
            with (
                self.subTest(expected=expected),
                patch.object(self.platform, "_sandbox_pod", return_value=current),
                patch.object(self.platform, "_pod_ready", side_effect=lambda p: p._ready),
            ):
                stage, age = self.platform.startup_progress("sandbox-a")
            self.assertEqual(stage, expected)
            self.assertGreaterEqual(age, 29)

    def test_a_sandbox_being_checkpointed_or_restored_is_migrating_not_stopped(self) -> None:
        custom = MagicMock()
        custom.list_namespaced_custom_object.return_value = {"items": [
            {"spec": {"sandbox": "other"}, "status": {"phase": "Running"}},
            {"spec": {"sandbox": "sandbox-a"}, "status": {"phase": "Completed"}},
            {"spec": {"sandbox": "sandbox-a", "reason": "spot-EC2 Instance Rebalance Recommendation"},
             "status": {"phase": "Running"}},
        ]}
        with (
            patch.object(self.platform, "_sandbox_pod", return_value=None),
            patch.object(self.platform, "_custom_api", return_value=custom),
        ):
            self.assertEqual(self.platform.startup_progress("sandbox-a"), ("migrating", None))
        custom.list_namespaced_custom_object.return_value = {"items": [
            {"spec": {"sandbox": "sandbox-a"}, "status": {"phase": "Completed"}},
        ]}
        durable = SimpleNamespace(metadata=SimpleNamespace(annotations={}), spec=SimpleNamespace(replicas=0))
        apps = MagicMock()
        apps.read_namespaced_deployment.return_value = durable
        with (
            patch.object(self.platform, "_sandbox_pod", return_value=None),
            patch.object(self.platform, "_custom_api", return_value=custom),
            patch.object(self.platform, "_apps_api", return_value=apps),
            patch.object(self.platform, "_stored_spec", return_value=SandboxSpec()),
        ):
            self.assertEqual(self.platform.startup_progress("sandbox-a"), ("stopped", None))

    def test_startup_progress_without_a_pod(self) -> None:
        durable = SimpleNamespace(metadata=SimpleNamespace(annotations={}), spec=SimpleNamespace(replicas=1))
        apps = MagicMock()
        apps.read_namespaced_deployment.return_value = durable
        with (
            patch.object(self.platform, "_sandbox_pod", return_value=None),
            patch.object(self.platform, "_apps_api", return_value=apps),
            patch.object(self.platform, "_stored_spec", return_value=SandboxSpec()),
        ):
            self.assertEqual(self.platform.startup_progress("sandbox-a"), ("queued", None))
            durable.spec.replicas = 0
            self.assertEqual(self.platform.startup_progress("sandbox-a"), ("stopped", None))

    def test_unschedulable_reports_only_a_scheduler_rejection(self) -> None:
        def pod(node=None, reason=None):
            conditions = [SimpleNamespace(type="PodScheduled", status="False", reason=reason)] if reason else []
            return SimpleNamespace(spec=SimpleNamespace(node_name=node), status=SimpleNamespace(conditions=conditions))

        for current, expected in (
            (pod(reason="Unschedulable"), True),
            (pod(node="node-a"), False),
            (pod(), False),
            (None, False),
        ):
            with self.subTest(current=current), patch.object(self.platform, "_sandbox_pod", return_value=current):
                self.assertIs(self.platform.disposable_pod_unschedulable("sandbox-a", timeout_seconds=0), expected)

    def test_disposable_gpu_pods_queue_ahead_of_warm_refills(self) -> None:
        platform = SandboxPlatform(namespace="sandboxes", disposable_gpu_priority_class="gvisor-sandbox-first")
        gpu = SandboxSpec(
            image="blender@sha256:test",
            gpu=GPU(type="l4-3gb", count=1),
            ephemeral_workspace=EphemeralWorkspace(),
        )
        cpu = SandboxSpec(image="python@sha256:test", ephemeral_workspace=EphemeralWorkspace())

        self.assertEqual(platform._disposable_pod("tenant", gpu).spec.priority_class_name, "gvisor-sandbox-first")
        self.assertIsNone(platform._disposable_pod("warm", gpu, warm=True).spec.priority_class_name)
        self.assertIsNone(platform._disposable_pod("tenant-cpu", cpu).spec.priority_class_name)

    def test_warm_pool_prunes_surplus_with_claim_safe_precondition(self) -> None:
        spec = SandboxSpec(
            image="python@sha256:test",
            ephemeral_workspace=EphemeralWorkspace(),
        )
        def warm(name: str, created: str, version: str) -> SimpleNamespace:
            return SimpleNamespace(
                metadata=SimpleNamespace(
                    name=name,
                    creation_timestamp=created,
                    deletion_timestamp=None,
                    resource_version=version,
                ),
                status=SimpleNamespace(phase="Running"),
            )

        retained = warm("warm-oldest", "2026-09-01T00:00:00Z", "7")
        surplus = warm("warm-surplus", "2026-09-01T00:01:00Z", "8")
        core = MagicMock()
        core.list_namespaced_pod.return_value.items = [surplus, retained]
        with patch.object(self.platform, "_core_api", return_value=core):
            slots = self.platform.ensure_disposable_pool(spec, count=1)

        self.assertEqual(slots, ["warm-oldest"])
        core.create_namespaced_pod.assert_not_called()
        core.delete_namespaced_pod.assert_called_once_with(
            "warm-surplus",
            "sandboxes",
            body={
                "gracePeriodSeconds": 0,
                "preconditions": {"resourceVersion": "8"},
            },
        )

    def test_warm_pool_converges_cross_replica_creation_race(self) -> None:
        spec = SandboxSpec(
            image="python@sha256:test",
            ephemeral_workspace=EphemeralWorkspace(),
        )
        key = self.platform.disposable_pool_key(spec)
        retained = SimpleNamespace(
            metadata=SimpleNamespace(
                name="warm-rival",
                creation_timestamp="2026-09-01T00:00:00Z",
                deletion_timestamp=None,
                resource_version="10",
            ),
            status=SimpleNamespace(phase="Running"),
        )
        created = SimpleNamespace(
            metadata=SimpleNamespace(
                name=f"warm-{key[:8]}-00000000",
                creation_timestamp="2026-09-01T00:00:01Z",
                deletion_timestamp=None,
                resource_version="11",
            ),
            status=SimpleNamespace(phase="Pending"),
        )
        core = MagicMock()
        core.list_namespaced_pod.side_effect = [
            SimpleNamespace(items=[]),
            SimpleNamespace(items=[created, retained]),
        ]
        fake_uuid = SimpleNamespace(hex="00000000ffffffff")
        with (
            patch.object(self.platform, "_core_api", return_value=core),
            patch("gvisor_sandbox.platform.uuid.uuid4", return_value=fake_uuid),
        ):
            slots = self.platform.ensure_disposable_pool(spec, count=1)

        self.assertEqual(slots, ["warm-rival"])
        pod = core.create_namespaced_pod.call_args.args[1]
        self.assertEqual(pod.metadata.name, created.metadata.name)
        core.delete_namespaced_pod.assert_called_once_with(
            created.metadata.name,
            "sandboxes",
            body={
                "gracePeriodSeconds": 0,
                "preconditions": {"resourceVersion": "11"},
            },
        )

    def test_claim_warm_pod_atomically_relabels_activates_and_records(self) -> None:
        spec = SandboxSpec(
            image="python@sha256:test",
            env={"SANDBOX_STORAGE_TOKEN": "tenant-secret"},
            ephemeral_workspace=EphemeralWorkspace(),
            labels={"gvisor-sandbox/owner": "tenant-a"},
        )
        key = self.platform.disposable_pool_key(spec)
        pod = self.platform._disposable_pod("warm-slot", spec)
        pod.metadata.resource_version = "7"
        pod.metadata.creation_timestamp = "2026-09-01T00:00:00Z"
        pod.metadata.labels["sandbox.platform/warm-pool"] = "true"
        pod.metadata.labels["sandbox.platform/warm-key"] = key
        pod.status = SimpleNamespace(
            phase="Running",
            conditions=[SimpleNamespace(type="Ready", status="True")]
        )
        core = MagicMock()
        core.list_namespaced_pod.return_value.items = [pod]
        apps = MagicMock()
        exec_client = MagicMock()
        with (
            patch.object(self.platform, "_core_api", return_value=core),
            patch.object(self.platform, "_isolated_exec_api", return_value=(core, exec_client)),
            patch.object(self.platform, "_apps_api", return_value=apps),
            patch("gvisor_sandbox.platform.stream") as exec_stream,
        ):
            handle = self.platform.claim_disposable("claimed", spec)

        self.assertIsNotNone(handle)
        labels = core.patch_namespaced_pod.call_args.args[2]["metadata"]["labels"]
        self.assertIsNone(labels["sandbox.platform/warm-pool"])
        self.assertEqual(labels["sandbox.platform/name"], "claimed")
        exec_stream.assert_called_once()
        deployment = apps.create_namespaced_deployment.call_args.args[1]
        self.assertEqual(deployment.spec.replicas, 0)

    def test_neutral_pool_strips_tenant_identity_and_uses_dormant_proxy(self) -> None:
        core = MagicMock()
        core.list_namespaced_pod.return_value.items = []
        spec = SandboxSpec(
            image="python@sha256:test",
            env={"SANDBOX_STORAGE_TOKEN": "tenant-secret"},
            ephemeral_workspace=EphemeralWorkspace(),
            labels={
                "gvisor-sandbox/owner": "tenant-a",
                "gvisor-sandbox/tenant": "tenant-a",
            },
            database_proxy=DatabaseProxy(
                image="gateway@sha256:test",
                upstream_host="tenant-a.gateway.svc.cluster.local",
                tls_secret_name="database-client",
                tls_secret_namespace="tenant-a",
                dynamic=True,
            ),
        )
        with patch.object(self.platform, "_core_api", return_value=core):
            self.platform.ensure_disposable_pool(spec, tenant_neutral=True)

        pod = core.create_namespaced_pod.call_args.args[1]
        self.assertNotIn("gvisor-sandbox/owner", pod.metadata.labels)
        self.assertNotIn("gvisor-sandbox/tenant", pod.metadata.labels)
        self.assertEqual(pod.metadata.labels["sandbox.platform/neutral-pool"], "true")
        self.assertNotIn("karpenter.sh/do-not-disrupt", pod.metadata.annotations or {})
        env = {item.name: item.value for item in pod.spec.containers[0].env}
        self.assertNotIn("SANDBOX_STORAGE_TOKEN", env)
        proxy = next(item for item in pod.spec.containers if item.name == "database-sidecar")
        self.assertEqual(proxy.command, ["/bin/sh", "-c"])
        self.assertEqual(proxy.volume_mounts[0].name, "database-proxy-runtime")
        volume = next(item for item in pod.spec.volumes if item.name == "database-proxy-runtime")
        self.assertIsNotNone(volume.empty_dir)
        self.assertIsNone(volume.secret)

    def test_neutral_pool_key_ignores_tenant_database_identity(self) -> None:
        def spec(tenant: str) -> SandboxSpec:
            return SandboxSpec(
                image="python@sha256:test",
                ephemeral_workspace=EphemeralWorkspace(),
                database_proxy=DatabaseProxy(
                    image="gateway@sha256:test",
                    upstream_host=f"{tenant}.gateway.svc.cluster.local",
                    tls_secret_name="database-client",
                    tls_secret_namespace=tenant,
                    dynamic=True,
                ),
            )

        self.assertEqual(
            self.platform.disposable_pool_key(spec("tenant-a"), tenant_neutral=True),
            self.platform.disposable_pool_key(spec("tenant-b"), tenant_neutral=True),
        )

    def test_neutral_claim_loads_mtls_only_into_sidecar_after_atomic_claim(self) -> None:
        spec = SandboxSpec(
            image="python@sha256:test",
            env={"SANDBOX_STORAGE_TOKEN": "tenant-secret"},
            ephemeral_workspace=EphemeralWorkspace(),
            labels={
                "gvisor-sandbox/owner": "tenant-a",
                "gvisor-sandbox/tenant": "tenant-a",
            },
            database_proxy=DatabaseProxy(
                image="gateway@sha256:test",
                upstream_host="tenant-a.gateway.svc.cluster.local",
                tls_secret_name="database-client",
                tls_secret_namespace="tenant-a",
                dynamic=True,
            ),
        )
        key = self.platform.disposable_pool_key(spec, tenant_neutral=True)
        pool_spec = SandboxSpec(
            image=spec.image,
            ephemeral_workspace=spec.ephemeral_workspace,
            database_proxy=DatabaseProxy(image="gateway@sha256:test", dynamic=True),
        )
        pod = self.platform._disposable_pod("warm-slot", pool_spec)
        pod.metadata.resource_version = "9"
        pod.metadata.creation_timestamp = "2026-09-01T00:00:00Z"
        pod.metadata.labels["sandbox.platform/warm-pool"] = "true"
        pod.metadata.labels["sandbox.platform/warm-key"] = key
        pod.status = SimpleNamespace(
            phase="Running",
            conditions=[SimpleNamespace(type="Ready", status="True")],
        )
        core = MagicMock()
        core.list_namespaced_pod.return_value.items = [pod]
        core.read_namespaced_secret.return_value.data = {
            name: base64.b64encode(name.encode()).decode()
            for name in ("ca.crt", "client.crt", "client.key")
        }
        apps = MagicMock()
        exec_client = MagicMock()
        with (
            patch.object(self.platform, "_core_api", return_value=core),
            patch.object(self.platform, "_isolated_exec_api", return_value=(core, exec_client)),
            patch.object(self.platform, "_apps_api", return_value=apps),
            patch("gvisor_sandbox.platform.stream") as exec_stream,
        ):
            handle = self.platform.claim_disposable(
                "claimed", spec, tenant_neutral=True
            )

        self.assertIsNotNone(handle)
        core.read_namespaced_secret.assert_called_once_with(
            "database-client", "tenant-a"
        )
        self.assertEqual(exec_stream.call_count, 2)
        database_command = " ".join(
            exec_stream.call_args_list[0].kwargs["command"]
        )
        self.assertNotIn(base64.b64encode(b"client.key").decode(), database_command)
        exec_stream.return_value.write_stdin.assert_called_once()
        self.assertTrue(exec_stream.call_args_list[0].kwargs["stdin"])
        self.assertFalse(exec_stream.call_args_list[0].kwargs["_preload_content"])
        labels = core.patch_namespaced_pod.call_args.args[2]["metadata"]["labels"]
        self.assertEqual(labels["sandbox.platform/claimed"], "true")
        self.assertEqual(labels["gvisor-sandbox/owner"], "tenant-a")
        self.assertEqual(labels["gvisor-sandbox/tenant"], "tenant-a")

    def test_sandbox_rejects_ebs_and_ephemeral_workspace_together(self) -> None:
        with self.assertRaises(UnsupportedConfiguration):
            SandboxSpec(
                ebs=EBSBlockStorage(),
                ephemeral_workspace=EphemeralWorkspace(),
            )

    def test_pvc_uses_single_pod_access_mode(self) -> None:
        core = MagicMock()
        storage = EBSBlockStorage(pvc_name="storage-default", access_mode="ReadWriteOncePod")
        with patch.object(self.platform, "_core_api", return_value=core):
            self.platform._ensure_pvc("stored-agent", storage)

        pvc = core.create_namespaced_persistent_volume_claim.call_args.args[1]
        self.assertEqual(pvc.spec.access_modes, ["ReadWriteOncePod"])

    def test_storage_consumers_only_returns_active_mounts(self) -> None:
        active = self.platform._deployment(
            "active", SandboxSpec(ebs=EBSBlockStorage(pvc_name="storage-default")), replicas=1
        )
        stopped = self.platform._deployment(
            "stopped", SandboxSpec(ebs=EBSBlockStorage(pvc_name="storage-default")), replicas=0
        )
        apps = MagicMock()
        apps.list_namespaced_deployment.return_value.items = [active, stopped]
        with patch.object(self.platform, "_apps_api", return_value=apps):
            self.assertEqual(self.platform.storage_consumers("storage-default"), ["active"])
            self.assertEqual(
                self.platform.storage_consumers("storage-default", active_only=False),
                ["active", "stopped"],
            )

    def test_spec_annotation_round_trips(self) -> None:
        original = SandboxSpec(
            runtime="native",
            security_profile="developer",
            gpu=GPU.from_type("nvidia-tesla-t4"),
            s3=S3ObjectStorage.from_uri("s3://bucket/prefix"),
            ebs=EBSBlockStorage(size_gib=12),
            env={"AGENT": "1"},
            secret_env={"DATABASE_URL": SecretEnvVar("tenant-postgres", "database-url")},
            database_proxy=DatabaseProxy(
                image="gateway@sha256:test",
                upstream_host="tenant.gateway.svc.cluster.local",
                tls_secret_name="gateway-client-tls",
            ),
        )
        restored = self.platform._stored_spec(self.platform._annotations(original))
        self.assertEqual(restored, original)
        self.assertEqual(restored.security_profile, SecurityProfile.DEVELOPER)

    def test_ephemeral_workspace_annotation_round_trips(self) -> None:
        original = SandboxSpec(
            ephemeral_workspace=EphemeralWorkspace(size_gib=7)
        )
        restored = self.platform._stored_spec(self.platform._annotations(original))
        self.assertEqual(restored, original)

    def test_stored_spec_reads_pre_guaranteed_qos_sandboxes(self) -> None:
        # Sandboxes created before the Guaranteed-QoS change persisted
        # cpu_limit/memory_limit. Listing must still read them instead of
        # failing with an unexpected-keyword TypeError.
        import json

        from gvisor_sandbox.platform import SPEC_ANNOTATION

        legacy = {
            "image": "python:3.12-slim",
            "runtime": "auto",
            "security_profile": "restricted",
            "resources": {
                "cpu": "500m",
                "memory": "1Gi",
                "ephemeral_storage": "4Gi",
                "cpu_limit": "2",
                "memory_limit": "2Gi",
            },
            "node_selector": {},
            "env": {},
            "labels": {},
        }
        restored = self.platform._stored_spec({SPEC_ANNOTATION: json.dumps(legacy)})
        self.assertEqual(restored.resources.cpu, "500m")
        self.assertEqual(restored.resources.memory, "1Gi")
        self.assertEqual(restored.resources.ephemeral_storage, "4Gi")

    def test_secret_environment_uses_value_from_and_never_stores_secret_value(self) -> None:
        spec = SandboxSpec(
            secret_env={"DATABASE_URL": SecretEnvVar("tenant-postgres", "database-url")}
        )
        deployment = self.platform._deployment("database-agent", spec, replicas=1)
        item = next(item for item in deployment.spec.template.spec.containers[0].env if item.name == "DATABASE_URL")
        self.assertIsNone(item.value)
        self.assertEqual(item.value_from.secret_key_ref.name, "tenant-postgres")
        annotation = deployment.metadata.annotations["sandbox.platform/spec"]
        self.assertIn("tenant-postgres", annotation)
        self.assertNotIn("postgresql://", annotation)

    def test_database_proxy_is_sidecar_only_and_passwordless(self) -> None:
        spec = SandboxSpec(
            env={
                "PGHOST": "127.0.0.1",
                "PGDATABASE": "sandbox",
                "PGUSER": "sandbox",
            },
            database_proxy=DatabaseProxy(
                image="gateway@sha256:test",
                upstream_host="tenant.gateway.svc.cluster.local",
                tls_secret_name="gateway-client-tls",
            ),
        )
        deployment = self.platform._deployment("database-agent", spec, replicas=1)
        pod = deployment.spec.template.spec
        self.assertFalse(pod.automount_service_account_token)
        self.assertEqual([container.name for container in pod.containers], ["sandbox", "database-sidecar"])
        sandbox, sidecar = pod.containers
        self.assertFalse(sandbox.volume_mounts)
        self.assertEqual(sidecar.volume_mounts[0].name, "database-proxy-tls")
        self.assertIn("OPENSSL:tenant.gateway.svc.cluster.local:5432", sidecar.args[1])
        self.assertIn("snihost=tenant.gateway.svc.cluster.local", sidecar.args[1])
        self.assertIn("cn=tenant.gateway.svc.cluster.local", sidecar.args[1])
        self.assertNotIn("servername=", sidecar.args[1])
        env = {item.name: item.value for item in sandbox.env}
        self.assertNotIn("PGPASSWORD", env)
        self.assertNotIn("DATABASE_URL", env)

    def test_database_proxy_replacement_preserves_checkpoint_restore_state(self) -> None:
        deployment = self.platform._deployment(
            "database-agent",
            SandboxSpec(
                env={"PGHOST": "127.0.0.1"},
                ebs=EBSBlockStorage(pvc_name="storage-original"),
            ),
            replicas=0,
        )
        deployment.metadata.annotations.update(
            {
                "sandbox.gvisor.dev/checkpoint-s3Key": "checkpoints/tenant/sandbox/id.tar",
                "sandbox.gvisor.dev/checkpoint-sha256": "a" * 64,
                "sandbox.gvisor.dev/active-node": "worker-a",
            }
        )
        deployment.spec.template.metadata.annotations[
            "dev.gvisor.internal.restore.host-image-path"
        ] = "/var/lib/criu-dumps/runsc-restore-test"
        deployment.spec.template.spec.node_name = "worker-a"
        workspace = next(
            volume
            for volume in deployment.spec.template.spec.volumes
            if volume.name == "workspace"
        )
        workspace.persistent_volume_claim.claim_name = "storage-migrated"
        deployment.metadata.resource_version = "42"
        apps = MagicMock()
        apps.read_namespaced_deployment.return_value = deployment
        proxy = DatabaseProxy(
            image="gateway@sha256:test",
            upstream_host="tenant.gateway.svc.cluster.local",
            tls_secret_name="gateway-client-tls",
        )

        with patch.object(self.platform, "_apps_api", return_value=apps):
            self.platform.configure_database_proxy(
                "database-agent",
                proxy,
                {"PGHOST": "127.0.0.1", "PGUSER": "sandbox"},
            )

        rendered = apps.replace_namespaced_deployment.call_args.args[2]
        self.assertEqual(
            rendered.metadata.annotations["sandbox.gvisor.dev/checkpoint-s3Key"],
            "checkpoints/tenant/sandbox/id.tar",
        )
        self.assertEqual(
            rendered.metadata.annotations["sandbox.gvisor.dev/checkpoint-sha256"],
            "a" * 64,
        )
        self.assertEqual(
            rendered.metadata.annotations["sandbox.gvisor.dev/active-node"],
            "worker-a",
        )
        self.assertEqual(
            rendered.spec.template.metadata.annotations[
                "dev.gvisor.internal.restore.host-image-path"
            ],
            "/var/lib/criu-dumps/runsc-restore-test",
        )
        self.assertEqual(rendered.spec.template.spec.node_name, "worker-a")
        workspace = next(
            volume for volume in rendered.spec.template.spec.volumes if volume.name == "workspace"
        )
        self.assertEqual(workspace.persistent_volume_claim.claim_name, "storage-migrated")
        self.assertEqual(rendered.metadata.resource_version, "42")
        stored = self.platform._stored_spec(rendered.metadata.annotations)
        self.assertEqual(stored.database_proxy, proxy)

    def test_database_proxy_retries_optimistic_concurrency_conflict(self) -> None:
        first = self.platform._deployment(
            "database-agent", SandboxSpec(env={"PGHOST": "127.0.0.1"}), replicas=0
        )
        first.metadata.resource_version = "42"
        second = deepcopy(first)
        second.metadata.resource_version = "43"
        second.metadata.annotations["sandbox.gvisor.dev/checkpoint-sourceNode"] = "worker-new"
        conflict = Exception("the object has been modified")
        conflict.status = 409  # type: ignore[attr-defined]
        apps = MagicMock()
        apps.read_namespaced_deployment.side_effect = [first, second]
        apps.replace_namespaced_deployment.side_effect = [conflict, None]
        proxy = DatabaseProxy(
            image="gateway@sha256:test",
            upstream_host="tenant.gateway.svc.cluster.local",
            tls_secret_name="gateway-client-tls",
        )

        with (
            patch.object(self.platform, "_apps_api", return_value=apps),
            patch("gvisor_sandbox.platform.time.sleep") as sleep,
        ):
            self.platform.configure_database_proxy(
                "database-agent", proxy, {"PGHOST": "127.0.0.1", "PGUSER": "sandbox"}
            )

        self.assertEqual(apps.read_namespaced_deployment.call_count, 2)
        self.assertEqual(apps.replace_namespaced_deployment.call_count, 2)
        replacement = apps.replace_namespaced_deployment.call_args.args[2]
        self.assertEqual(replacement.metadata.resource_version, "43")
        self.assertEqual(
            replacement.metadata.annotations["sandbox.gvisor.dev/checkpoint-sourceNode"],
            "worker-new",
        )
        sleep.assert_called_once_with(0.02)

    def test_database_proxy_replacement_keeps_rendered_supervisor_identity(self) -> None:
        deployment = self.platform._deployment("database-agent", SandboxSpec(), replicas=1)
        deployment.metadata.resource_version = "42"
        deployment.metadata.annotations[PROCESS_SUPERVISOR_ANNOTATION] = "v2"
        deployment.metadata.annotations[PROCESS_SUPERVISOR_DIGEST_ANNOTATION] = "f" * 64
        deployment.spec.template.metadata.annotations[PROCESS_SUPERVISOR_ANNOTATION] = "v2"
        deployment.spec.template.metadata.annotations[PROCESS_SUPERVISOR_DIGEST_ANNOTATION] = "f" * 64
        apps = MagicMock()
        apps.read_namespaced_deployment.return_value = deployment
        proxy = DatabaseProxy(
            image="gateway@sha256:test",
            upstream_host="tenant.gateway.svc.cluster.local",
            tls_secret_name="gateway-client-tls",
        )

        with patch.object(self.platform, "_apps_api", return_value=apps):
            self.platform.configure_database_proxy(
                "database-agent", proxy, {"PGHOST": "127.0.0.1"}
            )

        rendered = apps.replace_namespaced_deployment.call_args.args[2]
        for supervisor_annotations in (
            rendered.metadata.annotations,
            rendered.spec.template.metadata.annotations,
        ):
            self.assertEqual(supervisor_annotations[PROCESS_SUPERVISOR_ANNOTATION], "v3")
            self.assertEqual(
                supervisor_annotations[PROCESS_SUPERVISOR_DIGEST_ANNOTATION],
                PROCESS_SUPERVISOR_SHA256,
            )

    def test_database_proxy_replacement_restores_public_application_replica_intent(self) -> None:
        deployment = self.platform._deployment(
            "web-app",
            SandboxSpec(
                ephemeral_workspace=EphemeralWorkspace(),
                labels={
                    "gvisor-sandbox/public-app-kind": "deployment",
                    PUBLIC_APP_REPLICAS_LABEL: "3",
                },
            ),
            replicas=1,
        )
        deployment.metadata.resource_version = "42"
        apps = MagicMock()
        apps.read_namespaced_deployment.return_value = deployment
        proxy = DatabaseProxy(
            image="gateway@sha256:test",
            upstream_host="tenant.gateway.svc.cluster.local",
            tls_secret_name="gateway-client-tls",
        )

        with patch.object(self.platform, "_apps_api", return_value=apps):
            self.platform.configure_database_proxy("web-app", proxy, {"PGHOST": "127.0.0.1"})

        rendered = apps.replace_namespaced_deployment.call_args.args[2]
        self.assertEqual(rendered.spec.replicas, 3)

    def test_checkpointed_sandbox_opts_in_to_preserving_detached_exec_processes(self) -> None:
        self.platform.checkpoint_restore_enabled = True

        deployment = self.platform._deployment("agent", SandboxSpec(), replicas=1)

        self.assertEqual(
            deployment.spec.template.metadata.annotations[
                "dev.gvisor.internal.restore.preserve-exec-processes"
            ],
            "true",
        )
        self.assertEqual(
            deployment.spec.template.metadata.annotations[PROCESS_SUPERVISOR_ANNOTATION],
            PROCESS_SUPERVISOR_VERSION,
        )
        self.assertEqual(
            deployment.spec.template.metadata.annotations[
                PROCESS_SUPERVISOR_DIGEST_ANNOTATION
            ],
            PROCESS_SUPERVISOR_SHA256,
        )
        self.assertIn(PROCESS_SUPERVISOR_ROOT, deployment.spec.template.spec.containers[0].command[2])

    def test_update_env_persists_spec_and_rolls_pod_template(self) -> None:
        deployment = self.platform._deployment("stored-agent", SandboxSpec(env={"OLD": "1"}), replicas=0)
        apps = MagicMock()
        apps.read_namespaced_deployment.return_value = deployment
        with patch.object(self.platform, "_apps_api", return_value=apps):
            self.platform.update_env(
                "stored-agent",
                {"SANDBOX_STORAGE_TOKEN": "scoped", "NEW": "2"},
                remove=("OLD",),
            )

        body = apps.patch_namespaced_deployment.call_args.args[2]
        stored = self.platform._stored_spec(body["metadata"]["annotations"])
        self.assertNotIn("OLD", stored.env)
        self.assertEqual(stored.env["NEW"], "2")
        env = {item["name"]: item["value"] for item in body["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertNotIn("OLD", env)
        self.assertEqual(env["SANDBOX_STORAGE_TOKEN"], "scoped")

    def test_update_runtime_policy_persists_labels_and_resets_expiration(self) -> None:
        deployment = self.platform._deployment(
            "stored-agent",
            SandboxSpec(
                labels={"gvisor-sandbox/billing-plan": "personal"},
                ttl_seconds=60,
            ),
            replicas=0,
        )
        apps = MagicMock()
        apps.read_namespaced_deployment.return_value = deployment
        with patch.object(self.platform, "_apps_api", return_value=apps):
            self.platform.update_runtime_policy(
                "stored-agent",
                {
                    "gvisor-sandbox/billing-plan": "builder",
                    "gvisor-sandbox/billing-started": "123",
                },
                ttl_seconds=3600,
            )

        body = apps.patch_namespaced_deployment.call_args.args[2]
        stored = self.platform._stored_spec(
            {
                SPEC_ANNOTATION: body["metadata"]["annotations"][SPEC_ANNOTATION]
            }
        )
        self.assertEqual(stored.labels["gvisor-sandbox/billing-plan"], "builder")
        self.assertEqual(stored.labels["gvisor-sandbox/billing-started"], "123")
        self.assertEqual(stored.ttl_seconds, 3600)
        self.assertIsNotNone(body["metadata"]["annotations"][EXPIRES_ANNOTATION])
        self.assertEqual(
            body["spec"]["template"]["metadata"]["labels"][
                "gvisor-sandbox/billing-plan"
            ],
            "builder",
        )

    def test_update_node_selector_persists_operator_capacity_policy(self) -> None:
        deployment = self.platform._deployment(
            "stored-agent",
            SandboxSpec(
                ephemeral_workspace=EphemeralWorkspace(),
                node_selector={"karpenter.sh/capacity-type": "on-demand"},
            ),
            replicas=0,
        )
        apps = MagicMock()
        apps.read_namespaced_deployment.return_value = deployment
        with patch.object(self.platform, "_apps_api", return_value=apps):
            self.platform.update_node_selector("stored-agent", {})

        body = apps.patch_namespaced_deployment.call_args.args[2]
        stored = self.platform._stored_spec(body["metadata"]["annotations"])
        self.assertEqual(stored.node_selector, {})
        self.assertEqual(
            body["spec"]["template"]["spec"]["nodeSelector"],
            {"runtime.gvisor.dev/enabled": "true"},
        )

    def test_reserved_labels_cannot_be_overridden(self) -> None:
        labels = self.platform._labels("safe", "sandbox", {"sandbox.platform/name": "bad"})
        self.assertEqual(labels["sandbox.platform/name"], "safe")

    def test_service_account_defaults_only_for_s3(self) -> None:
        self.assertIsNone(self.platform._service_account(SandboxSpec()))
        s3_spec = SandboxSpec(s3=S3ObjectStorage.from_uri("s3://agent-data"))
        self.assertEqual(self.platform._service_account(s3_spec), "gvisor-sandbox")

    def test_create_wait_uses_pod_watch_without_polling_delay(self) -> None:
        ready_pod = SimpleNamespace(
            metadata=SimpleNamespace(deletion_timestamp=None),
            status=SimpleNamespace(
                phase="Running",
                conditions=[SimpleNamespace(type="Ready", status="True")],
            ),
        )
        core = MagicMock()
        watcher = MagicMock()
        watcher.stream.return_value = [{"object": ready_pod}]
        with (
            patch.object(self.platform, "_sandbox_pod", return_value=None),
            patch.object(self.platform, "_core_api", return_value=core),
            patch("kubernetes.watch.Watch", return_value=watcher),
        ):
            self.platform._wait_for_sandbox("fast-agent", 30)

        watcher.stream.assert_called_once()
        args, kwargs = watcher.stream.call_args
        self.assertEqual(args, (core.list_namespaced_pod,))
        self.assertEqual(kwargs["namespace"], "sandboxes")
        self.assertEqual(
            kwargs["label_selector"],
            "sandbox.platform/name=fast-agent,sandbox.platform/kind=sandbox",
        )
        self.assertIn(kwargs["timeout_seconds"], {29, 30})
        watcher.stop.assert_called_once_with()

    def test_bytes_logs_are_decoded(self) -> None:
        self.assertEqual(self.platform._normalize_text(b"job output\n"), "job output\n")
        self.assertEqual(self.platform._normalize_text("b'job output\\n'"), "job output\n")


class AgentHandleTests(unittest.TestCase):
    def test_exec_uses_an_isolated_api_client(self) -> None:
        platform = SandboxPlatform(namespace="sandboxes")
        shared_core = MagicMock()
        configuration = object()
        shared_core.api_client.configuration = configuration
        exec_client = MagicMock()
        exec_core = MagicMock()
        pod = SimpleNamespace(metadata=SimpleNamespace(name="agent-pod"))
        handle = SandboxHandle(platform, "agent")

        with (
            patch.object(platform, "_core_api", return_value=shared_core),
            patch("kubernetes.client.ApiClient", return_value=exec_client) as client_factory,
            patch("kubernetes.client.CoreV1Api", return_value=exec_core) as core_factory,
            patch("gvisor_sandbox.platform.stream", return_value="ok") as stream_mock,
        ):
            output = handle._exec_in_pod(pod, ["printf", "ok"], timeout_seconds=30)

        self.assertEqual(output, "ok")
        client_factory.assert_called_once_with(configuration=configuration)
        core_factory.assert_called_once_with(exec_client)
        self.assertIs(stream_mock.call_args.args[0], exec_core.connect_get_namespaced_pod_exec)
        self.assertIsNot(stream_mock.call_args.args[0], shared_core.connect_get_namespaced_pod_exec)
        exec_client.close.assert_called_once_with()

    def test_run_returns_output_and_exit_code(self) -> None:
        pod = SimpleNamespace(metadata=SimpleNamespace(annotations={}))
        platform = SimpleNamespace(_ready_sandbox_pod=MagicMock(return_value=pod))
        handle = SandboxHandle(platform, "agent")
        with (
            patch("gvisor_sandbox.platform.uuid.uuid4", return_value=SimpleNamespace(hex="abc")),
            patch.object(
                handle,
                "_exec_in_pod",
                return_value="hello\n__SANDBOX_EXIT_abc__7\n",
            ) as exec_mock,
        ):
            result = handle.run(["sh", "-c", "exit 7"])
        self.assertEqual(exec_mock.call_args.args[1][:2], ["sh", "-c"])
        self.assertEqual(result.output, "hello")
        self.assertEqual(result.exit_code, 7)
        self.assertFalse(result.ok)

    def test_run_dispatches_durable_process_through_pid_one_supervisor(self) -> None:
        pod = SimpleNamespace(
            metadata=SimpleNamespace(
                annotations={PROCESS_SUPERVISOR_ANNOTATION: PROCESS_SUPERVISOR_VERSION}
            )
        )
        platform = SimpleNamespace(_ready_sandbox_pod=MagicMock(return_value=pod))
        handle = SandboxHandle(platform, "agent")
        ids = [SimpleNamespace(hex="marker"), SimpleNamespace(hex="request")]
        with (
            patch("gvisor_sandbox.platform.uuid.uuid4", side_effect=ids),
            patch.object(
                handle,
                "_exec_in_pod",
                return_value="done\n__SANDBOX_EXIT_marker__0\n",
            ) as exec_mock,
        ):
            result = handle.run(["python", "worker.py"])

        client = exec_mock.call_args_list[0].args[1]
        self.assertEqual(client[:2], ["sh", "-c"])
        self.assertIn(f"{PROCESS_SUPERVISOR_ROOT}/requests/request", client[2])
        self.assertIn(f"{PROCESS_SUPERVISOR_ROOT}/queue", client[2])
        self.assertIn("python worker.py", client[2])
        self.assertEqual(result, CommandResult(output="done", exit_code=0))

    def test_run_returns_pollable_request_when_supervised_command_outlives_exec(self) -> None:
        pod = SimpleNamespace(
            metadata=SimpleNamespace(
                annotations={PROCESS_SUPERVISOR_ANNOTATION: PROCESS_SUPERVISOR_VERSION}
            )
        )
        platform = SimpleNamespace(_ready_sandbox_pod=MagicMock(return_value=pod))
        handle = SandboxHandle(platform, "agent")
        ids = [SimpleNamespace(hex="marker"), SimpleNamespace(hex="a" * 32)]
        with (
            patch("gvisor_sandbox.platform.uuid.uuid4", side_effect=ids),
            patch.object(handle, "_exec_in_pod", return_value="partial output"),
            patch.object(handle, "command_result", return_value=None) as result_mock,
            self.assertRaises(CommandStillRunning) as raised,
        ):
            handle.run(["blender", "-b", "scene.blend"], timeout_seconds=300)

        self.assertEqual(raised.exception.request_id, "a" * 32)
        result_mock.assert_called_once_with("a" * 32, timeout_seconds=30)

    def test_command_result_reads_completed_supervisor_request_idempotently(self) -> None:
        pod = SimpleNamespace(metadata=SimpleNamespace(annotations={}))
        platform = SimpleNamespace(_ready_sandbox_pod=MagicMock(return_value=pod))
        handle = SandboxHandle(platform, "agent")
        ids = [
            SimpleNamespace(hex="1" * 32),
            SimpleNamespace(hex="2" * 32),
            SimpleNamespace(hex="3" * 32),
        ]
        output = "rendered\n__SANDBOX_RESULT_" + "1" * 32 + "__0\n"
        with (
            patch("gvisor_sandbox.platform.uuid.uuid4", side_effect=ids),
            patch.object(handle, "_exec_in_pod", return_value=output) as exec_mock,
        ):
            result = handle.command_result("a" * 32)

        self.assertEqual(result, CommandResult(output="rendered", exit_code=0))
        self.assertNotIn("rm -rf", exec_mock.call_args.args[1][2])

    def test_start_terminal_uses_detached_tmux_pty_and_bounded_history(self) -> None:
        handle = SandboxHandle(SimpleNamespace(), "agent")
        no_server = CommandResult(
            output="error connecting to /tmp/tmux-0/gvisor-mcp (No such file or directory)", exit_code=1
        )
        status = "gvs-codex|1700000000|codex|120|30"
        responses = [
            CommandResult(output="tmux 3.4", exit_code=0),
            no_server,
            no_server,
            CommandResult(output="", exit_code=0),
            CommandResult(output="", exit_code=0),
            CommandResult(output=status, exit_code=0),
            CommandResult(output="", exit_code=0),
            CommandResult(output="", exit_code=0),
            CommandResult(output="", exit_code=0),
            CommandResult(output=status, exit_code=0),
        ]
        with patch.object(handle, "run", side_effect=responses) as run_mock:
            terminal = handle.start_terminal("codex", ["codex", "login", "--device-auth"])

        self.assertEqual(terminal.terminal, "codex")
        new_session = run_mock.call_args_list[3].args[0]
        self.assertIn("new-session", new_session)
        self.assertIn("-d", new_session)
        self.assertEqual(new_session[-1], "sh")
        history = run_mock.call_args_list[4].args[0]
        self.assertEqual(history[-4:], ["-t", "gvs-codex", "history-limit", "5000"])
        set_buffer = run_mock.call_args_list[6].args[0]
        self.assertEqual(set_buffer[-2:], ["--", "codex login --device-auth"])

    def test_terminal_input_is_passed_as_a_literal_tmux_buffer(self) -> None:
        handle = SandboxHandle(SimpleNamespace(), "agent")
        status = "gvs-shell|1700000000|sh|120|30"
        responses = [
            CommandResult(output=status, exit_code=0),
            CommandResult(output="", exit_code=0),
            CommandResult(output="", exit_code=0),
            CommandResult(output="", exit_code=0),
            CommandResult(output=status, exit_code=0),
        ]
        literal = "$(touch /tmp/not-executed); hello"
        with patch.object(handle, "run", side_effect=responses) as run_mock:
            handle.write_terminal("shell", literal, press_enter=True)

        set_buffer = run_mock.call_args_list[1].args[0]
        self.assertEqual(set_buffer[-2:], ["--", literal])
        self.assertIn("paste-buffer", run_mock.call_args_list[2].args[0])
        self.assertEqual(run_mock.call_args_list[3].args[0][-1], "Enter")

    def test_workspace_transfer_does_not_require_python(self) -> None:
        handle = SandboxHandle(SimpleNamespace(), "agent")
        with patch.object(handle, "run", return_value=CommandResult(output="", exit_code=0)) as run_mock:
            handle.put_bytes("/workspace/file.bin", b"hello")
        command = run_mock.call_args.args[0]
        self.assertEqual(command[:2], ["sh", "-c"])
        self.assertIn("base64 -d", command[2])

    def test_workspace_download_accepts_wrapped_base64_output(self) -> None:
        handle = SandboxHandle(SimpleNamespace(), "agent")
        content = bytes(range(256))
        encoded = base64.b64encode(content).decode("ascii")
        wrapped = "\r\n".join(encoded[index : index + 76] for index in range(0, len(encoded), 76)) + "\n"
        with patch.object(handle, "run", return_value=CommandResult(output=wrapped, exit_code=0)):
            self.assertEqual(handle.get_bytes("/workspace/file.bin"), content)

    def test_workspace_download_rejects_non_base64_output(self) -> None:
        handle = SandboxHandle(SimpleNamespace(), "agent")
        with (
            patch.object(handle, "run", return_value=CommandResult(output="warning: denied\n", exit_code=0)),
            self.assertRaises(ValueError),
        ):
            handle.get_bytes("/workspace/file.bin")


class CliParsingTests(unittest.TestCase):
    def test_key_values(self) -> None:
        self.assertEqual(_key_values(["A=1", "B=two=parts"]), {"A": "1", "B": "two=parts"})

    def test_invalid_key_value(self) -> None:
        with self.assertRaises(ValueError):
            _key_values(["missing-value"])


if __name__ == "__main__":
    unittest.main()
