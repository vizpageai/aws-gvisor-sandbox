from __future__ import annotations

import ast
import hashlib
import inspect
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import boto3
from kubernetes import client, config
from kubernetes.config.config_exception import ConfigException
from kubernetes.utils.quantity import parse_quantity

from gvisor_sandbox.platform import PROCESS_SUPERVISOR_SCRIPTS

GROUP = "sandbox.gvisor.dev"
VERSION = "v1alpha1"
PLURAL = "sandboxcheckpoints"
MANAGED_LABEL = "sandbox.platform/managed"
KIND_LABEL = "sandbox.platform/kind"
GUARD_LABEL = "sandbox.gvisor.dev/checkpoint-guard"
GUARD_SYNC_SECONDS = 60
STARTUP_CLASS_LABEL = "gvisor-sandbox/startup-class"
RESTORE_ANNOTATION = "dev.gvisor.internal.restore.host-image-path"
# gVisor saves the full host XSAVE/FPU state, whose layout differs across CPU
# microarchitectures even when the guest CPUID is masked to a portable set: a
# checkpoint from a Zen 4 (c7a) node panicked in fpu.AfterLoad on Zen 3 (c6a).
# Restores therefore stay within the source's manufacturer and generation,
# which Karpenter exposes as well-known node labels.
CPU_COMPATIBILITY_LABELS = (
    "karpenter.k8s.aws/instance-cpu-manufacturer",
    "karpenter.k8s.aws/instance-generation",
)
LATEST_PREFIX = "sandbox.gvisor.dev/checkpoint-"
ACTIVE_NODE_ANNOTATION = "sandbox.gvisor.dev/active-node"
RECOVERY_REQUEST_ANNOTATION = "sandbox.gvisor.dev/recovery-request"
ACTIVE_WORKSPACE_PVC_ANNOTATION = "sandbox.gvisor.dev/active-workspace-pvc"
PREVIOUS_WORKSPACE_PVC_ANNOTATION = "sandbox.gvisor.dev/previous-workspace-pvc"
MIGRATED_WORKSPACE_PV_ANNOTATION = "sandbox.gvisor.dev/migrated-workspace-pv"
SPOT_TAINT_KEY = "sandbox.gvisor.dev/spot-interruption"
SPOT_EVENT_TYPE_ANNOTATION = f"{SPOT_TAINT_KEY}-type"
KARPENTER_DISRUPTION_TAINT_KEY = "karpenter.sh/disrupted"
CHECKPOINT_RESERVATION_TAINT = "sandbox.gvisor.dev/checkpoint-reservation"
HELPER_ADMISSION_ATTEMPTS = 3
HELPER_ADMISSION_RETRY_SECONDS = 5
TERMINAL_PHASES = {"Completed", "Failed"}
# EC2 gives exactly one signal with a hard termination deadline: the two-minute
# interruption warning. A rebalance recommendation is advisory and usually
# arrives far earlier, and a Karpenter disruption never deletes the Node until
# it has fully drained. Only the first may shorten a checkpoint's budget.
SPOT_INTERRUPTION_REASON = "EC2 Spot Instance Interruption Warning"
SPOT_REBALANCE_REASON = "EC2 Instance Rebalance Recommendation"
SPOT_REASONS = {SPOT_INTERRUPTION_REASON, SPOT_REBALANCE_REASON}
# Not an EC2 signal: the controller raises it itself when a node's runtime can
# no longer tear a sandbox down, and retires the node through the same path.
WEDGED_RUNTIME_REASON = "Sandbox runtime unresponsive"
# Kubernetes non-graceful node shutdown: on a node with this taint, Pods are
# force-deleted and volumes detached at once instead of after the six-minute
# force-detach timeout. Only safe once the machine is known to be gone.
OUT_OF_SERVICE_TAINT = "node.kubernetes.io/out-of-service"
# A stopped instance keeps its EBS attachments and may come back, so only
# states that end the instance count as lost.
LOST_INSTANCE_STATES = frozenset({"shutting-down", "terminated"})
LOGGER = logging.getLogger("gvisor-checkpoint-controller")
HEARTBEAT_PATH = "/tmp/gvisor-checkpoint-controller.heartbeat"
PROCESS_SUPERVISOR_ANNOTATION = "sandbox.platform/process-supervisor"
PROCESS_SUPERVISOR_DIGEST_ANNOTATION = "sandbox.platform/process-supervisor-sha256"

# Fields that affect the OCI container specification validated by runsc during
# restore. Node placement and volume source identity are intentionally absent:
# a restore may move to another node/AZ and mount a replacement EBS volume.
CONTAINER_COMPATIBILITY_FIELDS = (
    "name",
    "image",
    "image_pull_policy",
    "command",
    "args",
    "working_dir",
    "env",
    "env_from",
    "security_context",
    "resources",
    "volume_mounts",
    "volume_devices",
    "stdin",
    "stdin_once",
    "tty",
    "lifecycle",
)
# The application re-mints these container environment values on every render
# (short-lived bearer tokens). A restored process never observes the new value:
# it keeps the environment captured in its checkpointed memory. Comparing them
# byte-for-byte fails every restore that follows an ordinary re-render, so the
# digest covers whether the variable is present, not which token it carries.
VOLATILE_ENV_NAMES = frozenset({"SANDBOX_STORAGE_TOKEN"})
VOLATILE_ENV_PLACEHOLDER = "<checkpoint-volatile-value>"

POD_COMPATIBILITY_FIELDS = (
    "runtime_class_name",
    "host_network",
    "host_pid",
    "host_ipc",
    "share_process_namespace",
    "security_context",
    "service_account_name",
    "automount_service_account_token",
)


def _parse_helper_result(logs: str) -> dict[str, Any]:
    line = logs.strip().splitlines()[-1]
    try:
        result = json.loads(line)
    except json.JSONDecodeError:
        # kubernetes-python 36 can deserialize a JSON-only log body and then
        # stringify the resulting mapping with single quotes. This is trusted
        # helper output; literal_eval accepts literals and never executes input.
        result = ast.literal_eval(line)
    if not isinstance(result, dict):
        raise RuntimeError("checkpoint helper returned a non-object result")
    return result


def _spot_recovery_capacity_type(value: str) -> str | None:
    value = value.strip().lower()
    if value == "any":
        return None
    if value not in {"spot", "on-demand"}:
        raise ValueError("CHECKPOINT_SPOT_RECOVERY_CAPACITY_TYPE must be on-demand, spot, or any")
    return value


class SandboxAlreadyHandled(RuntimeError):
    """The request targets a sandbox another operation (or the user) already moved.

    A checkpoint for a sandbox scaled to zero, or a restore for one already
    running, is a stale duplicate - two interruption events, or a user stop
    racing a Spot handoff. It must never trigger the Spot fallback, which stops
    the sandbox and rewinds it to its last recovery point: in testing that
    rewound a healthy, just-restored sandbox three times.
    """


@dataclass(frozen=True)
class ControllerConfig:
    bucket: str
    image: str
    service_account: str = "gvisor-checkpoint-controller"
    helper_namespace: str = "gvisor-checkpoint-system"
    poll_seconds: int = 5
    max_bytes: int = 20 * 1024**3
    snapshot_copy_regions: tuple[str, ...] = ()
    snapshot_kms_key_id: str | None = None
    interruption_queue_url: str | None = None
    periodic_cpu_seconds: int = 600
    periodic_gpu_seconds: int = 900
    checkpoint_cpu_timeout_seconds: int = 180
    checkpoint_gpu_timeout_seconds: int = 900
    spot_checkpoint_timeout_seconds: int = 75
    interruption_poll_seconds: int = 5
    spot_gpu_live_checkpoint: bool = False
    # Where a Spot-triggered recovery restores to. Spot warnings cluster: a
    # durable sandbox is pinned to its volume's AZ, and when that AZ's Spot
    # pools are being reclaimed every Spot replacement is warned again within
    # minutes, so the sandbox bounces from node to node. None means any.
    spot_recovery_capacity_type: str | None = "on-demand"
    # Freeze every sandbox process (SIGSTOP) before a checkpoint that stops the
    # sandbox, and thaw it (SIGCONT) once restored. The runtime checkpoints with
    # --leave-running, so without this, writes between the memory dump and the
    # stop reach the persistent volume while restore rewinds memory to the dump:
    # the work in that window was measured to run twice. GPU is excluded:
    # cuda-checkpoint hangs on a SIGSTOPped CUDA process (verified on g6/L4 on
    # 2026-09-25 - the dump blocked for the full 15-minute GPU timeout), so GPU
    # needs a runtime-level fix (checkpoint without --leave-running) instead.
    freeze_before_stop: bool = True
    restore_timeout_seconds: int = 900
    restore_stabilization_seconds: int = 10
    same_az_cpu_timeout_seconds: int = 180
    same_az_gpu_timeout_seconds: int = 600
    helper_progress_grace_seconds: int = 900
    spot_retire_grace_seconds: int = 30
    # How long a sandbox Pod may stay Terminating past its grace period before
    # its node is treated as wedged and retired.
    wedged_pod_seconds: int = 300
    request_retention_seconds: int = 86400
    runtime_migrations: tuple[tuple[str, str], ...] = ()

    @classmethod
    def from_env(cls) -> ControllerConfig:
        bucket = os.environ.get("CHECKPOINT_S3_BUCKET", "")
        image = os.environ.get("CHECKPOINT_HELPER_IMAGE", "")
        if not bucket or not image:
            raise RuntimeError("CHECKPOINT_S3_BUCKET and CHECKPOINT_HELPER_IMAGE are required")
        regions = tuple(filter(None, (item.strip() for item in os.getenv("CHECKPOINT_COPY_REGIONS", "").split(","))))
        migrations_value = os.getenv("CHECKPOINT_RUNTIME_MIGRATIONS", "{}").strip()
        try:
            migrations_object = json.loads(migrations_value)
        except json.JSONDecodeError as exc:
            raise RuntimeError("CHECKPOINT_RUNTIME_MIGRATIONS must be a JSON object") from exc
        if not isinstance(migrations_object, dict) or not all(
            isinstance(source, str) and isinstance(destination, str)
            for source, destination in migrations_object.items()
        ):
            raise RuntimeError("CHECKPOINT_RUNTIME_MIGRATIONS must map runtime release strings")
        migrations = tuple(sorted(migrations_object.items()))
        return cls(
            bucket=bucket,
            image=image,
            service_account=os.getenv("CHECKPOINT_SERVICE_ACCOUNT", "gvisor-checkpoint-controller"),
            helper_namespace=os.getenv("CHECKPOINT_HELPER_NAMESPACE", "gvisor-checkpoint-system"),
            poll_seconds=int(os.getenv("CHECKPOINT_POLL_SECONDS", "5")),
            max_bytes=int(os.getenv("CHECKPOINT_MAX_BYTES", str(20 * 1024**3))),
            snapshot_copy_regions=regions,
            snapshot_kms_key_id=os.getenv("CHECKPOINT_SNAPSHOT_KMS_KEY_ID") or None,
            interruption_queue_url=os.getenv("CHECKPOINT_INTERRUPTION_QUEUE_URL") or None,
            periodic_cpu_seconds=int(os.getenv("CHECKPOINT_PERIODIC_CPU_SECONDS", "600")),
            periodic_gpu_seconds=int(os.getenv("CHECKPOINT_PERIODIC_GPU_SECONDS", "900")),
            checkpoint_cpu_timeout_seconds=int(
                os.getenv("CHECKPOINT_CPU_TIMEOUT_SECONDS", "180")
            ),
            checkpoint_gpu_timeout_seconds=int(
                os.getenv("CHECKPOINT_GPU_TIMEOUT_SECONDS", "900")
            ),
            spot_checkpoint_timeout_seconds=int(
                os.getenv("CHECKPOINT_SPOT_TIMEOUT_SECONDS", "75")
            ),
            interruption_poll_seconds=max(
                1, min(20, int(os.getenv("CHECKPOINT_INTERRUPTION_POLL_SECONDS", "5")))
            ),
            spot_gpu_live_checkpoint=os.getenv(
                "CHECKPOINT_SPOT_GPU_LIVE_CHECKPOINT", "false"
            ).strip().lower()
            == "true",
            spot_recovery_capacity_type=_spot_recovery_capacity_type(
                os.getenv("CHECKPOINT_SPOT_RECOVERY_CAPACITY_TYPE", "on-demand")
            ),
            freeze_before_stop=os.getenv("CHECKPOINT_FREEZE_BEFORE_STOP", "true").strip().lower() == "true",
            restore_timeout_seconds=int(os.getenv("CHECKPOINT_RESTORE_TIMEOUT_SECONDS", "900")),
            restore_stabilization_seconds=int(
                os.getenv("CHECKPOINT_RESTORE_STABILIZATION_SECONDS", "10")
            ),
            same_az_cpu_timeout_seconds=int(os.getenv("CHECKPOINT_SAME_AZ_CPU_TIMEOUT_SECONDS", "180")),
            same_az_gpu_timeout_seconds=int(os.getenv("CHECKPOINT_SAME_AZ_GPU_TIMEOUT_SECONDS", "600")),
            helper_progress_grace_seconds=int(
                os.getenv("CHECKPOINT_HELPER_PROGRESS_GRACE_SECONDS", "900")
            ),
            spot_retire_grace_seconds=int(
                os.getenv("CHECKPOINT_SPOT_RETIRE_GRACE_SECONDS", "30")
            ),
            wedged_pod_seconds=int(os.getenv("CHECKPOINT_WEDGED_POD_SECONDS", "300")),
            request_retention_seconds=int(os.getenv("CHECKPOINT_REQUEST_RETENTION_SECONDS", "86400")),
            runtime_migrations=migrations,
        )


class CheckpointController:
    @staticmethod
    def _checkpoint_spec_digest(pod_spec: Any, *, mask_volatile: bool = True) -> str:
        """Return a stable digest of restore-sensitive pod/container fields."""

        api = client.ApiClient()

        def serialized(value: Any) -> Any:
            return api.sanitize_for_serialization(value)

        def masked(field: str, value: Any) -> Any:
            if field != "env" or not mask_volatile or not isinstance(value, list):
                return value
            return [
                {**entry, "value": VOLATILE_ENV_PLACEHOLDER}
                if isinstance(entry, dict)
                and entry.get("name") in VOLATILE_ENV_NAMES
                and "value" in entry
                else entry
                for entry in value
            ]

        payload = {
            field: serialized(getattr(pod_spec, field, None))
            for field in POD_COMPATIBILITY_FIELDS
        }
        # The API server defaults an omitted serviceAccountName to "default"
        # when creating a Pod from a Deployment template.
        payload["service_account_name"] = payload["service_account_name"] or "default"
        for field in ("init_containers", "containers", "ephemeral_containers"):
            containers = getattr(pod_spec, field, None) or []
            payload[field] = [
                {
                    item: masked(item, serialized(getattr(container, item, None)))
                    for item in CONTAINER_COMPATIBILITY_FIELDS
                }
                for container in containers
            ]
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    @staticmethod
    def _supervisor_identity(pod_spec: Any, annotations: dict[str, str]) -> tuple[str, str]:
        sandbox = next(
            (container for container in (pod_spec.containers or []) if container.name == "sandbox"),
            None,
        )
        command = list(getattr(sandbox, "command", None) or [])
        if len(command) != 3 or command[:2] != ["sh", "-c"]:
            raise RuntimeError("sandbox does not use a versioned process supervisor")
        actual = hashlib.sha256(command[2].encode()).hexdigest()
        declared = annotations.get(PROCESS_SUPERVISOR_DIGEST_ANNOTATION)
        if declared and declared != actual:
            raise RuntimeError("sandbox process-supervisor digest annotation is invalid")
        annotated_version = annotations.get(PROCESS_SUPERVISOR_ANNOTATION, "unversioned")
        registered = PROCESS_SUPERVISOR_SCRIPTS.get(annotated_version)
        if registered is not None and hashlib.sha256(registered.encode()).hexdigest() == actual:
            return annotated_version, actual
        matching_versions = [
            version
            for version, script in PROCESS_SUPERVISOR_SCRIPTS.items()
            if hashlib.sha256(script.encode()).hexdigest() == actual
        ]
        if len(matching_versions) == 1:
            # Correct checkpoints from the short transition where the app-aware
            # script was still annotated v1, before immutable IDs were enforced.
            return matching_versions[0], actual
        raise RuntimeError("sandbox uses an unknown process-supervisor implementation")

    @classmethod
    def _spec_digest_matches(cls, pod_spec: Any, expected: str) -> bool:
        """Accept a checkpoint whose digest predates volatile-value masking."""

        if not expected:
            return False
        if cls._checkpoint_spec_digest(pod_spec) == expected:
            return True
        # Checkpoints written before masking recorded the literal token. They
        # still restore whenever that token has not been re-minted since.
        return cls._checkpoint_spec_digest(pod_spec, mask_volatile=False) == expected

    @classmethod
    def _compatible_supervisor_script(
        cls,
        pod_spec: Any,
        expected_version: str,
        expected_supervisor_digest: str,
        expected_spec_digest: str,
    ) -> str | None:
        """Return an older immutable script when it alone restores compatibility."""

        current_container = next(
            (container for container in (pod_spec.containers or []) if container.name == "sandbox"),
            None,
        )
        current_command = list(getattr(current_container, "command", None) or [])
        current_supervisor_digest = (
            hashlib.sha256(current_command[2].encode()).hexdigest()
            if len(current_command) == 3 and current_command[:2] == ["sh", "-c"]
            else ""
        )
        if (
            cls._spec_digest_matches(pod_spec, expected_spec_digest)
            and current_supervisor_digest == expected_supervisor_digest
        ):
            return None

        script = PROCESS_SUPERVISOR_SCRIPTS.get(expected_version)
        if script is None or hashlib.sha256(script.encode()).hexdigest() != expected_supervisor_digest:
            matches = [
                candidate
                for candidate in PROCESS_SUPERVISOR_SCRIPTS.values()
                if hashlib.sha256(candidate.encode()).hexdigest() == expected_supervisor_digest
            ]
            script = matches[0] if len(matches) == 1 else None
        if script is None:
            raise RuntimeError(
                "checkpoint uses an unavailable process-supervisor version; create a fresh checkpoint"
            )
        candidate = deepcopy(pod_spec)
        sandbox = next(
            (container for container in (candidate.containers or []) if container.name == "sandbox"),
            None,
        )
        if sandbox is None:
            raise RuntimeError("sandbox container is missing from restore template")
        sandbox.command = ["sh", "-c", script]
        if not cls._spec_digest_matches(candidate, expected_spec_digest):
            raise RuntimeError(
                "sandbox pod specification changed after checkpoint; create a fresh checkpoint"
            )
        return script

    def __init__(self, settings: ControllerConfig) -> None:
        self.settings = settings
        try:
            config.load_incluster_config()
        except ConfigException:
            config.load_kube_config()
        self.api_client = client.ApiClient()
        self.core = client.CoreV1Api(self.api_client)
        self.apps = client.AppsV1Api(self.api_client)
        self.custom = client.CustomObjectsApi(self.api_client)
        self.ec2 = boto3.client("ec2")
        self.s3 = boto3.client("s3")
        self.sqs = boto3.client("sqs") if settings.interruption_queue_url else None
        self._heartbeat_lock = threading.Lock()

    def _heartbeat(self) -> None:
        """Publish reconciliation progress for the Kubernetes liveness probe."""

        with self._heartbeat_lock:
            now = time.time()
            try:
                os.utime(HEARTBEAT_PATH, (now, now))
            except FileNotFoundError:
                with open(HEARTBEAT_PATH, "a", encoding="utf-8"):
                    pass

    def run(self) -> None:
        # This controller is a singleton (Recreate deployment). Recover node
        # reservations left behind if the previous process died mid-operation.
        self._cleanup_restore_reservations(all_reservations=True)
        backoff = self.settings.poll_seconds
        while True:
            try:
                self._heartbeat()
                self.reconcile_once()
                self._heartbeat()
                backoff = self.settings.poll_seconds
            except Exception:
                LOGGER.exception("controller reconciliation failed")
                backoff = min(max(backoff * 2, self.settings.poll_seconds), 60)
            time.sleep(backoff)

    def reconcile_once(self) -> None:
        self._cleanup_restore_reservations()
        try:
            self._ensure_disruption_guards()
        except Exception:
            LOGGER.warning("could not reconcile sandbox disruption guards", exc_info=True)
        self._drain_interruption_events()
        self._drain_karpenter_disruptions()
        self._fence_lost_nodes()
        requests = self.custom.list_cluster_custom_object(GROUP, VERSION, PLURAL).get("items", [])
        for request in requests:
            phase = request.get("status", {}).get("phase", "Pending")
            if phase in TERMINAL_PHASES:
                continue
            try:
                self._set_status(request, "Running", "Request accepted")
                if request["spec"]["operation"] == "checkpoint":
                    result = self._checkpoint_metadata_for_request(request)
                    if result is None:
                        result = self._checkpoint(request)
                    elif request["spec"].get("stopAfterCheckpoint", True):
                        self._stop_sandbox(request["metadata"]["namespace"], request["spec"]["sandbox"])
                    if request["spec"].get("resumeAfterCheckpoint", False):
                        restored = self._restore(request)
                        result = {**result, **restored, "recoveryMode": "process-restore"}
                else:
                    result = self._restore(request)
                self._set_status(request, "Completed", "Operation completed", result)
            except SandboxAlreadyHandled as exc:
                self._set_status(
                    request,
                    "Completed",
                    f"Skipped: {exc}",
                    {"skipped": True, "skipReason": str(exc)},
                )
                LOGGER.info(
                    "skipped a request for a sandbox that was already handled",
                    extra={"namespace": request["metadata"]["namespace"], "sandbox": request["spec"]["sandbox"]},
                )
            except Exception as exc:
                reason = request.get("spec", {}).get("reason", "")
                if reason.startswith("spot-"):
                    namespace = request["metadata"]["namespace"]
                    sandbox = request["spec"]["sandbox"]
                    # A hard interruption rarely leaves time to save the live
                    # sandbox: Karpenter consumes the same interruption event and
                    # terminates the instance about a minute after tainting the
                    # node. Cold restarting then discards process state that the
                    # newest recovery point still holds, so prefer restoring it
                    # and keep the cold restart for when nothing durable exists.
                    if self._durable_checkpoint_available(namespace, sandbox):
                        try:
                            result = self._recover_to_durable_checkpoint(request, str(exc))
                            self._set_status(
                                request,
                                "Completed",
                                "Checkpoint failed; restored the newest durable checkpoint",
                                result,
                            )
                            LOGGER.warning(
                                "spot checkpoint failed; durable restore completed",
                                extra={"namespace": namespace, "sandbox": sandbox},
                            )
                            continue
                        except Exception:
                            LOGGER.warning(
                                "durable restore failed after a Spot checkpoint failure; cold restarting",
                                exc_info=True,
                            )
                    try:
                        result = self._cold_restart(request, str(exc))
                        self._set_status(request, "Completed", "Checkpoint failed; sandbox restarted safely", result)
                        LOGGER.warning(
                            "spot checkpoint failed; cold restart completed",
                            extra={"namespace": namespace, "sandbox": sandbox},
                        )
                        continue
                    except Exception as restart_exc:
                        exc = RuntimeError(f"checkpoint failed: {exc}; cold restart failed: {restart_exc}")
                elif reason == "source-node-lost":
                    # Nobody asked for this restore, so failing it must not
                    # leave the sandbox stopped. The newest process checkpoint
                    # is older than the workspace, which kept changing after it
                    # was taken; runsc refuses one whose open files are gone (a
                    # git temp pack, in the incident that stopped a sandbox for
                    # 18 hours). Start it fresh on the current workspace.
                    try:
                        result = self._cold_restart(request, str(exc))
                        self._set_status(request, "Completed", "Restore failed; sandbox restarted safely", result)
                        LOGGER.warning(
                            "node-loss restore failed; cold restart completed",
                            extra={"namespace": request["metadata"]["namespace"], "sandbox": request["spec"]["sandbox"]},
                        )
                        continue
                    except Exception as restart_exc:
                        exc = RuntimeError(f"restore failed: {exc}; cold restart failed: {restart_exc}")
                elif request.get("spec", {}).get("operation") == "checkpoint":
                    # An interrupted checkpoint can leave the sandbox's
                    # container paused, and nothing resumes it: the Pod still
                    # reports Ready while every command hangs forever. Put the
                    # sandbox back into the state the request asked for rather
                    # than leaving a frozen workload behind.
                    try:
                        recovery = self._recover_interrupted_checkpoint(request)
                    except Exception as recovery_exc:
                        exc = RuntimeError(f"checkpoint failed: {exc}; sandbox recovery failed: {recovery_exc}")
                    else:
                        self._set_status(
                            request, "Failed", f"{str(exc)[:1900]} (sandbox {recovery})"
                        )
                        LOGGER.exception("checkpoint request failed; sandbox %s", recovery)
                        continue
                self._set_status(request, "Failed", str(exc)[:2048])
                LOGGER.exception("checkpoint request failed")
        self._schedule_periodic_checkpoints()
        self._recover_missing_nodes()
        self._track_active_nodes()
        self._retire_wedged_nodes()
        self._retire_interrupted_nodes()
        self._gc_checkpoint_requests()

    def _managed_deployment(self, namespace: str, sandbox: str):
        deployment = self.apps.read_namespaced_deployment(sandbox, namespace)
        labels = deployment.metadata.labels or {}
        if labels.get(MANAGED_LABEL) != "true" or labels.get(KIND_LABEL) != "sandbox":
            raise PermissionError("target is not a managed sandbox deployment")
        return deployment

    def _drain_interruption_events(self) -> None:
        if self.sqs is None or not self.settings.interruption_queue_url:
            return
        self._heartbeat()
        response = self.sqs.receive_message(
            QueueUrl=self.settings.interruption_queue_url,
            MaxNumberOfMessages=10,
            # Long polling. Short polling samples a subset of SQS hosts, so a
            # lone interruption warning can go unseen for minutes - measured at
            # about three - against a deadline of two. Any value above zero
            # queries every host and returns as soon as the event lands.
            WaitTimeSeconds=self.settings.interruption_poll_seconds,
            VisibilityTimeout=300,
            AttributeNames=["ApproximateReceiveCount"],
        )
        self._heartbeat()
        for message in response.get("Messages", []):
            try:
                event = json.loads(message["Body"])
                detail_type = event.get("detail-type", "")
                instance_id = event.get("detail", {}).get("instance-id")
                if detail_type not in SPOT_REASONS or not re.fullmatch(r"i-[0-9a-f]+", instance_id or ""):
                    LOGGER.warning("discarding unsupported interruption event", extra={"detail_type": detail_type})
                else:
                    self._enqueue_interrupted_node(instance_id, event.get("id", ""), detail_type)
                self.sqs.delete_message(
                    QueueUrl=self.settings.interruption_queue_url,
                    ReceiptHandle=message["ReceiptHandle"],
                )
            except Exception:
                LOGGER.exception("failed to process interruption event; leaving it for retry")

    def _enqueue_interrupted_node(self, instance_id: str, event_id: str, detail_type: str) -> None:
        nodes = self.core.list_node().items
        node = next(
            (
                item
                for item in nodes
                if (item.spec.provider_id or "").rsplit("/", 1)[-1] == instance_id
            ),
            None,
        )
        if node is None:
            LOGGER.info("interruption event does not target a registered node", extra={"instance_id": instance_id})
            return
        self._taint_interrupted_node(node, event_id, detail_type)
        pods = self.core.list_pod_for_all_namespaces(
            field_selector=f"spec.nodeName={node.metadata.name}",
            label_selector=f"{MANAGED_LABEL}=true,{KIND_LABEL}=sandbox",
        ).items
        for pod in pods:
            if pod.metadata.deletion_timestamp is not None:
                continue
            if self._is_instant(pod):
                self._discard_instant(pod, f"spot-{detail_type}")
                continue
            sandbox = (pod.metadata.labels or {}).get("sandbox.platform/name")
            if not sandbox:
                continue
            token = hashlib.sha256(f"{instance_id}:{event_id}:{pod.metadata.namespace}:{sandbox}".encode()).hexdigest()[:10]
            name = f"{sandbox[:45].rstrip('-')}-spot-{token}"
            body = {
                "apiVersion": f"{GROUP}/{VERSION}",
                "kind": "SandboxCheckpoint",
                "metadata": {"name": name, "namespace": pod.metadata.namespace},
                "spec": {
                    "sandbox": sandbox,
                    "operation": "checkpoint",
                    "stopAfterCheckpoint": True,
                    "resumeAfterCheckpoint": True,
                    "reason": f"spot-{detail_type}",
                },
            }
            try:
                self.custom.create_namespaced_custom_object(
                    GROUP, VERSION, pod.metadata.namespace, PLURAL, body
                )
            except Exception as exc:
                if getattr(exc, "status", None) != 409:
                    raise
            LOGGER.warning(
                "queued proactive Spot recovery",
                extra={"instance_id": instance_id, "node": node.metadata.name, "sandbox": sandbox},
            )

    def _taint_interrupted_node(self, node: Any, event_id: str, detail_type: str) -> None:
        """Keep checkpoint helpers and replacement pods off a doomed node.

        A hostname ``NotIn`` affinity prevents Karpenter from provisioning a
        replacement. A NoSchedule taint has the same safety property for new
        pods while leaving the running sandbox available for its final
        checkpoint. Karpenter can then provision normally from the remaining
        well-known and custom selectors.
        """

        taints = [self.api_client.sanitize_for_serialization(item) for item in (node.spec.taints or [])]
        token = hashlib.sha256(event_id.encode()).hexdigest()[:12]
        desired = {"key": SPOT_TAINT_KEY, "value": token, "effect": "NoSchedule"}
        taints = [item for item in taints if item.get("key") != SPOT_TAINT_KEY]
        taints.append(desired)
        self.core.patch_node(
            node.metadata.name,
            {
                "metadata": {
                    "annotations": {
                        f"{SPOT_TAINT_KEY}-event": event_id[:128],
                        f"{SPOT_TAINT_KEY}-at": datetime.now(timezone.utc).isoformat(),
                        SPOT_EVENT_TYPE_ANNOTATION: detail_type[:128],
                    }
                },
                "spec": {"taints": taints},
            },
        )

    def _retire_interrupted_nodes(self) -> None:
        """Retire drained Spot nodes instead of leaving permanent dead capacity.

        Rebalance recommendations do not guarantee that EC2 terminates the
        instance. The interruption taint is intentionally permanent so no new
        tenant work lands on a risky node, but that means the controller must
        finish the lifecycle after checkpoint handoff. Deleting the Karpenter
        Node object invokes its termination finalizer, which drains remaining
        platform pods and terminates the backing instance safely.
        """

        now = datetime.now(timezone.utc)
        for node in self.core.list_node().items:
            if node.metadata.deletion_timestamp is not None:
                continue
            taints = node.spec.taints or []
            if not any(taint.key == SPOT_TAINT_KEY for taint in taints):
                continue
            labels = node.metadata.labels or {}
            if not labels.get("karpenter.sh/nodepool"):
                LOGGER.error(
                    "refusing to retire interrupted node not owned by Karpenter",
                    extra={"node": node.metadata.name},
                )
                continue
            interrupted_at = (node.metadata.annotations or {}).get(f"{SPOT_TAINT_KEY}-at", "")
            try:
                age = (now - datetime.fromisoformat(interrupted_at)).total_seconds()
            except (TypeError, ValueError):
                # Old taints without a trustworthy timestamp require operator
                # review instead of an unbounded or immediate node deletion.
                LOGGER.error(
                    "interrupted node has no valid retirement timestamp",
                    extra={"node": node.metadata.name},
                )
                continue
            if age < self.settings.spot_retire_grace_seconds:
                continue
            pods = self.core.list_pod_for_all_namespaces(
                field_selector=f"spec.nodeName={node.metadata.name}"
            ).items
            blockers = []
            for pod in pods:
                if pod.metadata.deletion_timestamp is not None:
                    continue
                pod_labels = pod.metadata.labels or {}
                managed_sandbox = (
                    pod_labels.get(MANAGED_LABEL) == "true"
                    and pod_labels.get(KIND_LABEL) == "sandbox"
                )
                checkpoint_helper = pod_labels.get("app") in {
                    "gvisor-checkpoint-helper",
                    "gvisor-checkpoint-reservation",
                }
                if managed_sandbox or checkpoint_helper:
                    blockers.append(f"{pod.metadata.namespace}/{pod.metadata.name}")
            if blockers:
                LOGGER.info(
                    "interrupted node retirement waits for checkpoint handoff",
                    extra={"node": node.metadata.name, "blockers": blockers},
                )
                continue
            LOGGER.warning(
                "retiring drained interrupted Karpenter node",
                extra={
                    "node": node.metadata.name,
                    "event_type": (node.metadata.annotations or {}).get(
                        SPOT_EVENT_TYPE_ANNOTATION, "unknown"
                    ),
                },
            )
            self.core.delete_node(node.metadata.name)

    def _retire_wedged_nodes(self) -> None:
        """Retire nodes whose runtime can no longer tear a sandbox down.

        A runsc sandbox that crashed mid-checkpoint left its Pod Terminating for
        18 hours: the kubelet's StopPodSandbox kept timing out, the Pod kept its
        ReadWriteOncePod workspace volume, and the replacement Pod waited in
        ContainerCreating behind it. Nothing on the node recovers from that, so
        hand the node to the Spot-interruption lifecycle: the taint keeps new
        work off, the other sandboxes there are checkpointed away, and
        ``_retire_interrupted_nodes`` deletes the Node, whose Karpenter
        finalizer terminates the instance within the NodePool's
        terminationGracePeriod and so releases the volume.
        """

        now = datetime.now(timezone.utc)
        pods = self.core.list_pod_for_all_namespaces(
            label_selector=f"{MANAGED_LABEL}=true,{KIND_LABEL}=sandbox"
        ).items
        for pod in pods:
            deleted_at = pod.metadata.deletion_timestamp
            if deleted_at is None or not pod.spec.node_name:
                continue
            # The deletion timestamp already includes the grace period.
            if (now - deleted_at).total_seconds() < self.settings.wedged_pod_seconds:
                continue
            try:
                self._quarantine_wedged_node(pod)
            except Exception:
                LOGGER.exception(
                    "could not retire the node of a stuck sandbox pod",
                    extra={"node": pod.spec.node_name, "pod": pod.metadata.name},
                )

    def _quarantine_wedged_node(self, pod: Any) -> None:
        try:
            node = self.core.read_node(pod.spec.node_name)
        except Exception as exc:
            if getattr(exc, "status", None) == 404:
                # Pod garbage collection removes Pods of a deleted node.
                return
            raise
        if node.metadata.deletion_timestamp is not None or any(
            taint.key == SPOT_TAINT_KEY for taint in node.spec.taints or []
        ):
            return
        instance_id = (node.spec.provider_id or "").rsplit("/", 1)[-1]
        if not re.fullmatch(r"i-[0-9a-f]+", instance_id):
            LOGGER.error(
                "sandbox pod is stuck terminating on a node with no EC2 instance id",
                extra={"node": node.metadata.name, "pod": pod.metadata.name},
            )
            return
        LOGGER.error(
            "sandbox pod is stuck terminating; retiring its node",
            extra={"node": node.metadata.name, "namespace": pod.metadata.namespace, "pod": pod.metadata.name},
        )
        self._enqueue_interrupted_node(instance_id, f"wedged-{pod.metadata.uid}", WEDGED_RUNTIME_REASON)

    def _drain_karpenter_disruptions(self) -> None:
        """Proactively migrate sandboxes off nodes Karpenter is voluntarily
        replacing (consolidation, drift, expiration).

        A restored sandbox's Deployment is pinned to its node via a
        required node affinity (see ``_restore``). Karpenter evicts pods on
        such a node on its own schedule, bypassing PodDisruptionBudgets, but
        never deletes the Node object until it is fully drained. Without this
        step, a pinned Deployment simply recreates its pod on the very same
        tainted node every time Karpenter evicts it, which both pods flap
        forever and prevents the node from ever finishing its drain. Moving
        the sandbox off proactively - the same way a genuine Spot
        interruption notice is handled - breaks that standoff.
        """

        nodes = self.core.list_node().items
        for node in nodes:
            taints = node.spec.taints or []
            if not any(taint.key == KARPENTER_DISRUPTION_TAINT_KEY for taint in taints):
                continue
            pods = self.core.list_pod_for_all_namespaces(
                field_selector=f"spec.nodeName={node.metadata.name}",
                label_selector=f"{MANAGED_LABEL}=true,{KIND_LABEL}=sandbox",
            ).items
            for pod in pods:
                if pod.metadata.deletion_timestamp is not None:
                    continue
                if self._is_instant(pod):
                    self._discard_instant(pod, "karpenter-disruption")
                    continue
                sandbox = (pod.metadata.labels or {}).get("sandbox.platform/name")
                if not sandbox:
                    continue
                token = hashlib.sha256(
                    f"{node.metadata.name}:{pod.metadata.namespace}:{sandbox}".encode()
                ).hexdigest()[:10]
                name = f"{sandbox[:45].rstrip('-')}-drain-{token}"
                body = {
                    "apiVersion": f"{GROUP}/{VERSION}",
                    "kind": "SandboxCheckpoint",
                    "metadata": {"name": name, "namespace": pod.metadata.namespace},
                    "spec": {
                        "sandbox": sandbox,
                        "operation": "checkpoint",
                        "stopAfterCheckpoint": True,
                        "resumeAfterCheckpoint": True,
                        "reason": "spot-karpenter-disrupted",
                    },
                }
                try:
                    self.custom.create_namespaced_custom_object(
                        GROUP, VERSION, pod.metadata.namespace, PLURAL, body
                    )
                except Exception as exc:
                    if getattr(exc, "status", None) != 409:
                        raise
                LOGGER.warning(
                    "queued proactive recovery off Karpenter-disrupted node",
                    extra={"node": node.metadata.name, "namespace": pod.metadata.namespace, "sandbox": sandbox},
                )

    def _schedule_periodic_checkpoints(self) -> None:
        deployments = self.apps.list_deployment_for_all_namespaces(
            label_selector=f"{MANAGED_LABEL}=true,{KIND_LABEL}=sandbox"
        ).items
        now = datetime.now(timezone.utc)
        for deployment in deployments:
            if (deployment.spec.replicas or 0) != 1:
                continue
            if self._is_instant(deployment):
                continue
            namespace = deployment.metadata.namespace
            sandbox = deployment.metadata.name
            pods = self.core.list_namespaced_pod(
                namespace,
                label_selector=f"sandbox.platform/name={sandbox},sandbox.platform/kind=sandbox",
            ).items
            active = [
                pod
                for pod in pods
                if pod.spec.node_name and self._pod_ready_for_checkpoint(pod)
            ]
            if len(active) != 1:
                continue
            pod = active[0]
            try:
                node = self.core.read_node(pod.spec.node_name)
            except Exception as exc:
                if getattr(exc, "status", None) != 404:
                    raise
                # A terminated Spot node can disappear between listing the pod
                # and reading its node. Do not abort the whole reconciliation;
                # _recover_missing_nodes runs next and owns recovery.
                LOGGER.info(
                    "skipping periodic checkpoint for pod on a deleted node",
                    extra={
                        "namespace": namespace,
                        "sandbox": sandbox,
                        "node": pod.spec.node_name,
                    },
                )
                continue
            if (node.metadata.labels or {}).get("karpenter.sh/capacity-type") != "spot":
                continue
            gpu = self._pod_uses_gpu(pod)
            interval = self.settings.periodic_gpu_seconds if gpu else self.settings.periodic_cpu_seconds
            if interval <= 0:
                continue
            annotations = deployment.metadata.annotations or {}
            if gpu and not (pod.metadata.annotations or {}).get(
                "dev.gvisor.internal.checkpoint.cuda-checkpoint-path"
            ):
                LOGGER.error("GPU Spot sandbox lacks cuda-checkpoint injection", extra={"sandbox": sandbox})
                continue
            last = deployment.metadata.creation_timestamp
            raw_last = annotations.get(f"{LATEST_PREFIX}createdAt")
            if raw_last:
                with suppress(ValueError):
                    last = datetime.fromisoformat(raw_last)
            if last is not None and (now - last).total_seconds() < interval:
                continue
            requests = self.custom.list_namespaced_custom_object(
                GROUP, VERSION, namespace, PLURAL
            ).get("items", [])
            if any(
                item.get("spec", {}).get("sandbox") == sandbox
                and item.get("status", {}).get("phase", "Pending") not in TERMINAL_PHASES
                for item in requests
            ):
                continue
            token = hashlib.sha256(f"periodic:{namespace}:{sandbox}:{int(now.timestamp()) // interval}".encode()).hexdigest()[:10]
            body = {
                "apiVersion": f"{GROUP}/{VERSION}",
                "kind": "SandboxCheckpoint",
                "metadata": {"name": f"{sandbox[:47].rstrip('-')}-periodic-{token}", "namespace": namespace},
                "spec": {
                    "sandbox": sandbox,
                    "operation": "checkpoint",
                    "stopAfterCheckpoint": False,
                    "resumeAfterCheckpoint": False,
                    "reason": "periodic-spot-recovery-point",
                },
            }
            try:
                self.custom.create_namespaced_custom_object(GROUP, VERSION, namespace, PLURAL, body)
            except Exception as exc:
                if getattr(exc, "status", None) != 409:
                    raise

    @staticmethod
    def _pod_uses_gpu(pod) -> bool:
        for container in pod.spec.containers or []:
            resources = container.resources
            limits = resources.limits if resources else None
            if limits and any(str(key).startswith("nvidia.com/") for key in limits):
                return True
        return False

    @staticmethod
    def _pod_ready_for_checkpoint(pod: Any) -> bool:
        if pod.metadata.deletion_timestamp is not None or pod.status.phase != "Running":
            return False
        if not any(
            condition.type == "Ready" and condition.status == "True"
            for condition in (pod.status.conditions or [])
        ):
            return False
        sandbox_status = next(
            (
                status
                for status in (pod.status.container_statuses or [])
                if status.name == "sandbox"
            ),
            None,
        )
        return bool(
            sandbox_status
            and sandbox_status.ready
            and sandbox_status.state
            and sandbox_status.state.running is not None
        )

    @staticmethod
    def _periodic_request(request: dict[str, Any]) -> bool:
        return request.get("spec", {}).get("reason") == "periodic-spot-recovery-point"

    @staticmethod
    def _spot_hard_deadline(reason: str) -> bool:
        """True only for the signal that carries EC2's two-minute guillotine.

        Every proactive migration reason starts with ``spot-``, but they do not
        share a deadline. A rebalance recommendation is advisory - EC2 need not
        terminate the instance at all - and a Karpenter disruption holds the
        Node until it has drained. Treating those like an interruption warning
        capped them at the emergency budget, so a GPU sandbox that had minutes
        of warning was cut off mid-dump and cold-restarted, losing the process
        state the early warning existed to save.
        """

        return reason == f"spot-{SPOT_INTERRUPTION_REASON}"

    def _unavailable_checkpoint(
        self,
        request: dict[str, Any],
        message: str,
        *,
        already_handled: bool = False,
    ) -> dict[str, Any]:
        if not self._periodic_request(request):
            raise (SandboxAlreadyHandled if already_handled else RuntimeError)(message)
        LOGGER.info(
            "skipping stale periodic checkpoint",
            extra={
                "namespace": request["metadata"]["namespace"],
                "sandbox": request["spec"]["sandbox"],
                "reason": message,
            },
        )
        return {"skipped": True, "skipReason": message}

    @staticmethod
    def _gpu_resources(resource: Any) -> dict[str, str]:
        result: dict[str, str] = {}
        for container in resource.spec.template.spec.containers or []:
            resources = container.resources
            limits = resources.limits if resources else None
            for key, value in (limits or {}).items():
                if str(key).startswith("nvidia.com/"):
                    result[str(key)] = str(value)
        return result

    @staticmethod
    def _gpu_node_selector(resource: Any) -> dict[str, str]:
        selector = resource.spec.template.spec.node_selector or {}
        keys = {
            "accelerator",
            "karpenter.k8s.aws/instance-family",
            "karpenter.k8s.aws/instance-gpu-manufacturer",
            "karpenter.k8s.aws/instance-gpu-name",
        }
        return {str(key): str(value) for key, value in selector.items() if str(key) in keys}

    def _gpu_compatibility(
        self,
        deployment: Any,
        node_labels: dict[str, str],
        driver_version: str,
    ) -> str:
        result: dict[str, Any] = {
            "resources": self._gpu_resources(deployment),
            "nodeSelector": self._gpu_node_selector(deployment),
            "driverVersion": driver_version,
        }
        product = node_labels.get("nvidia.com/gpu.product")
        if product:
            result["product"] = product
        return json.dumps(result, sort_keys=True, separators=(",", ":"))

    def _verify_gpu_compatibility(
        self,
        deployment: Any,
        expected_raw: str,
        destination_node: Any,
        staged: dict[str, Any],
    ) -> None:
        try:
            expected = json.loads(expected_raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError("GPU checkpoint has invalid compatibility metadata") from exc
        if not isinstance(expected, dict):
            raise RuntimeError("GPU checkpoint has invalid compatibility metadata")
        if expected.get("resources") != self._gpu_resources(deployment):
            raise RuntimeError("GPU allocation changed after checkpoint; refusing incompatible restore")
        if expected.get("nodeSelector") != self._gpu_node_selector(deployment):
            raise RuntimeError("GPU type changed after checkpoint; refusing incompatible restore")
        expected_driver = expected.get("driverVersion")
        observed_driver = staged.get("nvidiaDriverVersion")
        if not expected_driver or not observed_driver or expected_driver != observed_driver:
            raise RuntimeError(
                "restore GPU NVIDIA driver does not exactly match the checkpoint source"
            )
        expected_product = expected.get("product")
        observed_product = (destination_node.metadata.labels or {}).get("nvidia.com/gpu.product")
        if expected_product and observed_product and expected_product != observed_product:
            raise RuntimeError(
                f"restore GPU model {observed_product} does not match checkpoint source {expected_product}"
            )

    @staticmethod
    def _is_instant(resource: Any) -> bool:
        return (getattr(resource.metadata, "labels", None) or {}).get(STARTUP_CLASS_LABEL) == "instant"

    def _discard_instant(self, pod: Any, reason: str) -> None:
        """Terminate a disposable Pod without checkpointing or replacement."""

        self.apps.patch_namespaced_deployment_scale(
            (pod.metadata.labels or {})["sandbox.platform/name"],
            pod.metadata.namespace,
            {"spec": {"replicas": 0}},
        )
        self.core.delete_namespaced_pod(
            pod.metadata.name,
            pod.metadata.namespace,
            grace_period_seconds=0,
        )
        LOGGER.warning(
            "discarded instant sandbox",
            extra={
                "namespace": pod.metadata.namespace,
                "sandbox": (pod.metadata.labels or {}).get("sandbox.platform/name"),
                "reason": reason,
            },
        )

    def _checkpoint(self, request: dict[str, Any]) -> dict[str, Any]:
        namespace = request["metadata"]["namespace"]
        sandbox = request["spec"]["sandbox"]
        deployment = self._managed_deployment(namespace, sandbox)
        if self._is_instant(deployment):
            raise ValueError("instant sandboxes are disposable and do not support runtime checkpoints")
        if (deployment.spec.replicas or 0) != 1:
            return self._unavailable_checkpoint(request, "sandbox is not running", already_handled=True)
        previous = dict(deployment.metadata.annotations or {})
        pods = self.core.list_namespaced_pod(
            namespace, label_selector=f"sandbox.platform/name={sandbox},sandbox.platform/kind=sandbox"
        ).items
        pods = [pod for pod in pods if pod.metadata.deletion_timestamp is None]
        if len(pods) != 1 or not pods[0].spec.node_name:
            return self._unavailable_checkpoint(
                request, "sandbox must have exactly one scheduled pod"
            )
        pod = pods[0]
        if not self._pod_ready_for_checkpoint(pod):
            return self._unavailable_checkpoint(
                request, "sandbox pod is not Running and Ready"
            )
        source_node = self.core.read_node(pod.spec.node_name)
        if self._node_lost(pod.spec.node_name):
            # Karpenter reports a terminated instance before the Node goes
            # NotReady. Exec to its kubelet would only fail after the stop-intent
            # wait; fail now so recovery starts from the newest checkpoint.
            raise RuntimeError(
                f"source node {pod.spec.node_name} was terminated; its live state cannot be saved"
            )
        node_labels = source_node.metadata.labels or {}
        stop_after = request["spec"].get("stopAfterCheckpoint", True)
        gpu = self._pod_uses_gpu(pod)
        if gpu and not (pod.metadata.annotations or {}).get(
            "dev.gvisor.internal.checkpoint.cuda-checkpoint-path"
        ):
            raise RuntimeError("GPU sandbox lacks the pinned cuda-checkpoint helper")
        reason = request.get("spec", {}).get("reason", "")
        if self._spot_hard_deadline(reason):
            # EC2 will terminate the instance around two minutes from now, so a
            # dump that cannot finish is worse than none: it freezes the sandbox
            # and still loses it. A GPU dump is measured in minutes because the
            # runtime diffs the whole container rootfs while the sandbox is
            # paused, so refuse it up front and let the caller cold-restart with
            # the workspace intact instead of burning the window first.
            if gpu and not self.settings.spot_gpu_live_checkpoint:
                raise RuntimeError(
                    "GPU checkpoint cannot complete inside the EC2 Spot interruption window; "
                    "recovering the workspace instead of freezing the sandbox for a dump that "
                    "cannot finish (set CHECKPOINT_SPOT_GPU_LIVE_CHECKPOINT=true once the dump "
                    "fits the window)"
                )
            checkpoint_timeout = self.settings.spot_checkpoint_timeout_seconds
        elif gpu:
            checkpoint_timeout = self.settings.checkpoint_gpu_timeout_seconds
        else:
            checkpoint_timeout = self.settings.checkpoint_cpu_timeout_seconds
        # Re-read immediately before crossing the kubelet boundary. Deployment
        # scale-down and replacement races otherwise reach a stopped container
        # after the earlier list operation succeeded.
        current_pod = self.core.read_namespaced_pod(pod.metadata.name, namespace)
        if (
            current_pod.metadata.uid != pod.metadata.uid
            or current_pod.spec.node_name != pod.spec.node_name
            or not self._pod_ready_for_checkpoint(current_pod)
        ):
            return self._unavailable_checkpoint(
                request, "sandbox pod changed or stopped before checkpoint"
            )
        pod = current_pod
        source_spec_digest = self._checkpoint_spec_digest(pod.spec)
        template_spec_digest = self._checkpoint_spec_digest(deployment.spec.template.spec)
        if source_spec_digest != template_spec_digest:
            return self._unavailable_checkpoint(
                request, "sandbox pod specification drifted from its Deployment template"
            )
        supervisor_version, supervisor_sha256 = self._supervisor_identity(
            pod.spec, dict(pod.metadata.annotations or {})
        )
        # A stopped sandbox leaves its worker empty and eligible for immediate
        # Karpenter disruption. Reserve the source node before checkpointing so
        # the trusted uploader can retrieve the host artifact after compute is
        # scaled to zero.
        reservation = (
            self._reserve_restore_node(pod.spec.node_name, stop_intent_uid=str(pod.metadata.uid))
            if stop_after
            else None
        )
        stop_intent = bool(reservation) and self._wait_reservation_ready(reservation, timeout_seconds=30)
        frozen = stop_after and not gpu and self.settings.freeze_before_stop
        try:
            if frozen:
                self._signal_sandbox(namespace, pod.metadata.name, "STOP", thaw_after_seconds=checkpoint_timeout + 120)
            try:
                self._kubelet_checkpoint(
                    pod.spec.node_name,
                    namespace,
                    pod.metadata.name,
                    timeout_seconds=checkpoint_timeout,
                )
            except Exception:
                if frozen:
                    # The sandbox stays live after a failed dump; never leave it frozen.
                    self._thaw_quietly(namespace, pod.metadata.name)
                raise
            # The patched shim uses --leave-running so periodic recovery points
            # do not interrupt live sandboxes. For an explicit stop or Spot
            # handoff, stop immediately after the state file is committed before
            # image upload so EBS cannot drift while a large artifact is copied.
            if stop_after:
                self._stop_sandbox(namespace, sandbox)
            uid = request["metadata"]["uid"]
            key = f"checkpoints/{namespace}/{sandbox}/{uid}.tar"
            artifact = self._run_helper(
                "upload",
                pod.spec.node_name,
                namespace,
                sandbox,
                pod_name=pod.metadata.name,
                key=key,
                deployment=deployment,
            )
        finally:
            if reservation:
                self._release_restore_node(reservation)
        spot_recovery = reason.startswith("spot-")
        # Persist the process artifact before stopping a Spot sandbox so a
        # controller restart can resume the deterministic request. The marker
        # makes recovery finish a crash-consistent disk snapshot after the pod
        # is gone instead of pairing new process memory with an older workspace.
        snapshot = self._previous_snapshot_metadata(previous) if spot_recovery else {}
        metadata = {
            "s3Bucket": self.settings.bucket,
            "s3Key": key,
            "sha256": artifact["sha256"],
            "size": artifact["size"],
            "s3VersionId": artifact.get("versionId", ""),
            "sourceNode": pod.spec.node_name,
            "runtimeClass": pod.spec.runtime_class_name or "",
            "runtimeRelease": node_labels.get("sandbox.gvisor.dev/runtime-release", ""),
            "cpuManufacturer": node_labels.get(CPU_COMPATIBILITY_LABELS[0], ""),
            "cpuGeneration": node_labels.get(CPU_COMPATIBILITY_LABELS[1], ""),
            "restoreFormat": node_labels.get("sandbox.gvisor.dev/restore-format", ""),
            "image": pod.spec.containers[0].image,
            "podSpecSha256": source_spec_digest,
            "supervisorVersion": supervisor_version,
            "supervisorSha256": supervisor_sha256,
            "frozenForCheckpoint": "true" if frozen else "false",
            "stopIntent": "true" if stop_intent else "false",
            "createdAt": datetime.now(timezone.utc).isoformat(),
            **snapshot,
        }
        if gpu:
            driver_version = artifact.get("nvidiaDriverVersion", "")
            if not driver_version:
                raise RuntimeError("checkpoint helper could not verify the source NVIDIA driver")
            metadata["gpuCompatibility"] = self._gpu_compatibility(
                deployment,
                node_labels,
                driver_version,
            )
        if spot_recovery:
            metadata["workspaceSnapshotRequired"] = "true"
            self._patch_checkpoint_metadata(namespace, sandbox, metadata)
        snapshot = self._snapshot_workspace(
            deployment,
            namespace,
            sandbox,
            uid,
            wait=not spot_recovery,
        )
        metadata.update(snapshot)
        metadata.pop("workspaceSnapshotRequired", None)
        self._patch_checkpoint_metadata(
            namespace,
            sandbox,
            metadata,
            remove=("workspaceSnapshotRequired",),
        )
        self._cleanup_host_checkpoint(pod.spec.node_name, artifact["sourceFile"])
        # Keep the previous completed disk point until the asynchronous Spot
        # snapshot is known-good. A later completed checkpoint garbage-collects
        # it; the new process object can replace the old process object now.
        retained_snapshot = previous.get(f"{LATEST_PREFIX}ebsSnapshotId") if spot_recovery else snapshot.get("ebsSnapshotId")
        self._delete_previous_checkpoint(previous, key, retained_snapshot)
        return metadata

    def _patch_checkpoint_metadata(
        self,
        namespace: str,
        sandbox: str,
        metadata: dict[str, Any],
        *,
        remove: tuple[str, ...] = (),
    ) -> None:
        annotations: dict[str, Any] = {
            f"{LATEST_PREFIX}{key}": str(value)
            for key, value in metadata.items()
            if value not in (None, "")
        }
        annotations.update({f"{LATEST_PREFIX}{key}": None for key in remove})
        self.apps.patch_namespaced_deployment(
            sandbox,
            namespace,
            {"metadata": {"annotations": annotations}},
        )

    def _checkpoint_metadata_for_request(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """Recover a durable checkpoint written before controller interruption."""

        namespace = request["metadata"]["namespace"]
        sandbox = request["spec"]["sandbox"]
        deployment = self._managed_deployment(namespace, sandbox)
        annotations = deployment.metadata.annotations or {}
        expected_key = f"checkpoints/{namespace}/{sandbox}/{request['metadata']['uid']}.tar"
        if annotations.get(f"{LATEST_PREFIX}s3Key") != expected_key:
            return None
        metadata = {
            key.removeprefix(LATEST_PREFIX): value
            for key, value in annotations.items()
            if key.startswith(LATEST_PREFIX)
        }
        required = {
            "s3Bucket",
            "s3Key",
            "sha256",
            "runtimeRelease",
            "restoreFormat",
            "image",
            "podSpecSha256",
            "supervisorVersion",
            "supervisorSha256",
        }
        if not required.issubset(metadata):
            return None
        if metadata.get("workspaceSnapshotRequired") == "true":
            self._stop_sandbox(namespace, sandbox)
            snapshot = self._snapshot_workspace(
                deployment,
                namespace,
                sandbox,
                request["metadata"]["uid"],
                wait=False,
            )
            metadata.update(snapshot)
            metadata.pop("workspaceSnapshotRequired", None)
            self._patch_checkpoint_metadata(
                namespace,
                sandbox,
                metadata,
                remove=("workspaceSnapshotRequired",),
            )
        return metadata

    def _ensure_disruption_guards(self, *, force: bool = False) -> None:
        """Keep a zero-eviction PodDisruptionBudget on every durable sandbox.

        On a Spot interruption warning Karpenter drains and terminates the node
        at once - in a FIS test 35s after the warning, before a ~20s checkpoint
        could finish, so recovery fell back to an older recovery point. Drains
        use the eviction API, which honors PDBs, so Karpenter now waits (up to
        the NodePool terminationGracePeriod, or EC2's own reclaim) while this
        controller freezes, checkpoints, and stops the sandbox. Stopping deletes
        the Pod directly, which a PDB does not block. Each guard is owned by its
        Deployment and disappears with it.
        """

        now = time.monotonic()
        if not force and now < getattr(self, "_next_guard_sync", 0.0):
            return
        self._next_guard_sync = now + GUARD_SYNC_SECONDS
        policy = client.PolicyV1Api(self.api_client)
        wanted = {
            (item.metadata.namespace, item.metadata.name): item
            for item in self.apps.list_deployment_for_all_namespaces(
                label_selector=f"{MANAGED_LABEL}=true,{KIND_LABEL}=sandbox"
            ).items
            if not self._is_instant(item)
        }
        existing = {
            (item.metadata.namespace, (item.metadata.labels or {}).get("sandbox.platform/name")): item
            for item in policy.list_pod_disruption_budget_for_all_namespaces(
                label_selector=f"{GUARD_LABEL}=true"
            ).items
        }
        for (namespace, name), deployment in wanted.items():
            if (namespace, name) in existing:
                continue
            body = client.V1PodDisruptionBudget(
                metadata=client.V1ObjectMeta(
                    name=f"{name}-checkpoint-guard",
                    namespace=namespace,
                    labels={GUARD_LABEL: "true", "sandbox.platform/name": name},
                    owner_references=[
                        client.V1OwnerReference(
                            api_version="apps/v1",
                            kind="Deployment",
                            name=name,
                            uid=deployment.metadata.uid,
                        )
                    ],
                ),
                spec=client.V1PodDisruptionBudgetSpec(
                    max_unavailable=0,
                    selector=client.V1LabelSelector(
                        match_labels={"sandbox.platform/name": name, KIND_LABEL: "sandbox"}
                    ),
                ),
            )
            try:
                policy.create_namespaced_pod_disruption_budget(namespace, body)
                LOGGER.info("created sandbox disruption guard", extra={"namespace": namespace, "sandbox": name})
            except Exception as exc:
                if getattr(exc, "status", None) != 409:
                    raise
        for (namespace, name), guard in existing.items():
            if (namespace, name) not in wanted:
                try:
                    policy.delete_namespaced_pod_disruption_budget(guard.metadata.name, namespace)
                except Exception as exc:
                    if getattr(exc, "status", None) != 404:
                        raise

    def _signal_sandbox(
        self, namespace: str, pod_name: str, signal: str, *, thaw_after_seconds: int | None = None
    ) -> str:
        """Send SIGSTOP/SIGCONT to every process in the sandbox container.

        kill -1 reaches all processes in the container's PID namespace except
        PID 1 and the caller; the supervisor at PID 1 is idle while its children
        are stopped. Before stopping, a detached watchdog is started that thaws
        everything after thaw_after_seconds, so a controller crash between
        freeze and dump can never leave a live sandbox frozen.
        """

        if signal not in {"STOP", "CONT"}:
            raise ValueError("signal must be STOP or CONT")
        # Portable across shells: dash's kill rejects the -1 "all processes"
        # target, so walk /proc and signal every PID but 1 and this shell. Two
        # passes catch anything forked while the first pass was running.
        each = (
            'for d in /proc/[0-9]*; do p=${d#/proc/}; '
            '[ "$p" = 1 ] || [ "$p" = "$$" ] || kill -s %s "$p" 2>/dev/null; done; '
        )
        watchdog = ""
        if signal == "STOP" and thaw_after_seconds:
            # Started after the freeze, so it is not itself stopped.
            watchdog = (
                f"(setsid sh -c 'sleep {int(thaw_after_seconds)}; "
                + (each % "CONT").replace("'", "'\''").replace("$$", "$PPID")
                + "' </dev/null >/dev/null 2>&1 &) ; "
            )
        # Thaw twice as well: PTY proxies such as script(1) stop themselves again
        # when they notice a child that is still stopped, so resume once more
        # after every child has been continued.
        pause = "sleep 0.2; " if signal == "CONT" else ""
        script = (
            (each % signal)
            + pause
            + (each % signal)
            + watchdog
            + "n=0; for f in /proc/[0-9]*/stat; do { read -r _ _ st _ < \"$f\"; } 2>/dev/null || continue; "
            "case \"$st\" in T|t) n=$((n+1));; esac; done; echo \"stopped=$n\""
        )
        from kubernetes.stream import stream

        # stream() patches the API client it is given; keep it off the shared one.
        api = client.CoreV1Api(client.ApiClient())
        output = stream(
            api.connect_get_namespaced_pod_exec,
            pod_name,
            namespace,
            container="sandbox",
            command=["sh", "-c", script],
            stderr=True,
            stdin=False,
            stdout=True,
            tty=False,
            _request_timeout=20,
        )
        LOGGER.info(
            "signalled sandbox processes",
            extra={"namespace": namespace, "pod": pod_name, "signal": signal, "result": str(output).strip()[-64:]},
        )
        return str(output)

    def _thaw_quietly(self, namespace: str, pod_name: str) -> None:
        try:
            self._signal_sandbox(namespace, pod_name, "CONT")
        except Exception:
            LOGGER.warning("could not thaw sandbox processes", exc_info=True,
                           extra={"namespace": namespace, "pod": pod_name})

    def _stop_sandbox(self, namespace: str, sandbox: str) -> None:
        deployment = self._managed_deployment(namespace, sandbox)
        if (deployment.spec.replicas or 0) != 0:
            self.apps.patch_namespaced_deployment_scale(sandbox, namespace, {"spec": {"replicas": 0}})
        self._wait_pod_gone(namespace, sandbox)

    def _restore(self, request: dict[str, Any]) -> dict[str, Any]:
        namespace = request["metadata"]["namespace"]
        sandbox = request["spec"]["sandbox"]
        deployment = self._managed_deployment(namespace, sandbox)
        if (deployment.spec.replicas or 0) != 0:
            raise SandboxAlreadyHandled("sandbox must be stopped before restore")
        annotations = deployment.metadata.annotations or {}
        bucket = annotations.get(f"{LATEST_PREFIX}s3Bucket")
        key = annotations.get(f"{LATEST_PREFIX}s3Key")
        sha256 = annotations.get(f"{LATEST_PREFIX}sha256")
        if bucket != self.settings.bucket or not key or not sha256 or not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise RuntimeError("sandbox has no controller-verified checkpoint")
        expected_spec_digest = annotations.get(f"{LATEST_PREFIX}podSpecSha256", "")
        expected_supervisor_digest = annotations.get(f"{LATEST_PREFIX}supervisorSha256", "")
        expected_supervisor_version = annotations.get(f"{LATEST_PREFIX}supervisorVersion", "")
        if not re.fullmatch(r"[0-9a-f]{64}", expected_spec_digest) or not re.fullmatch(
            r"[0-9a-f]{64}", expected_supervisor_digest
        ):
            raise RuntimeError(
                "checkpoint predates pod-spec compatibility metadata; create a fresh checkpoint"
            )
        supervisor_script = self._compatible_supervisor_script(
            deployment.spec.template.spec,
            expected_supervisor_version,
            expected_supervisor_digest,
            expected_spec_digest,
        )
        head = self.s3.head_object(Bucket=bucket, Key=key)
        if head.get("Metadata", {}).get("sha256") != sha256:
            raise RuntimeError("S3 checkpoint metadata digest does not match")
        expected_image = annotations.get(f"{LATEST_PREFIX}image")
        current_image = deployment.spec.template.spec.containers[0].image
        expected_runtime = annotations.get(f"{LATEST_PREFIX}runtimeClass", "")
        current_runtime = deployment.spec.template.spec.runtime_class_name or ""
        source_runtime_release = annotations.get(f"{LATEST_PREFIX}runtimeRelease")
        restore_format = annotations.get(f"{LATEST_PREFIX}restoreFormat")
        if not expected_image or current_image != expected_image:
            raise RuntimeError("sandbox image changed after checkpoint; refusing incompatible restore")
        if current_runtime != expected_runtime:
            raise RuntimeError("sandbox runtime class changed after checkpoint; refusing incompatible restore")
        if not source_runtime_release or restore_format != "directory-v1":
            raise RuntimeError("checkpoint has no compatible gVisor runtime metadata")
        runtime_release = dict(getattr(self.settings, "runtime_migrations", ())).get(
            source_runtime_release,
            source_runtime_release,
        )
        workspace = self._workspace_binding(deployment, namespace)
        source_zone = workspace["zone"] if workspace else None
        gpu = self._deployment_uses_gpu(deployment)
        gpu_compatibility = annotations.get(f"{LATEST_PREFIX}gpuCompatibility", "")
        if gpu and not gpu_compatibility:
            raise RuntimeError(
                "GPU checkpoint predates hardware compatibility metadata; use a fresh checkpoint"
            )
        same_az_timeout = (
            self.settings.same_az_gpu_timeout_seconds
            if gpu
            else self.settings.same_az_cpu_timeout_seconds
        )
        # A Spot-triggered recovery restores off Spot so the next warning does
        # not immediately move the sandbox again. The restored pod is pinned to
        # the staged node, so this also decides where the sandbox then runs.
        capacity_type = (
            self.settings.spot_recovery_capacity_type
            if str(request.get("spec", {}).get("reason", "")).startswith("spot-")
            else None
        )
        cpu_compatibility = {
            label: value
            for label, value in (
                (CPU_COMPATIBILITY_LABELS[0], annotations.get(f"{LATEST_PREFIX}cpuManufacturer", "")),
                (CPU_COMPATIBILITY_LABELS[1], annotations.get(f"{LATEST_PREFIX}cpuGeneration", "")),
            )
            if value
        }
        try:
            staged = self._run_helper(
                "download",
                None,
                namespace,
                sandbox,
                key=key,
                sha256=sha256,
                deployment=deployment,
                runtime_release=runtime_release,
                target_zone=source_zone,
                capacity_type=capacity_type,
                node_requirements=cpu_compatibility,
                timeout=same_az_timeout,
            )
        except TimeoutError:
            if not source_zone:
                raise
            LOGGER.warning(
                "same-AZ restore capacity timed out; checking other regional AZs",
                extra={"namespace": namespace, "sandbox": sandbox, "source_zone": source_zone},
            )
            staged = self._run_helper(
                "download",
                None,
                namespace,
                sandbox,
                key=key,
                sha256=sha256,
                deployment=deployment,
                runtime_release=runtime_release,
                excluded_zone=source_zone,
                capacity_type=capacity_type,
                node_requirements=cpu_compatibility,
                timeout=self.settings.restore_timeout_seconds,
            )
        destination_node = self.core.read_node(staged["nodeName"])
        if gpu:
            self._verify_gpu_compatibility(
                deployment,
                gpu_compatibility,
                destination_node,
                staged,
            )
        destination_zone = (destination_node.metadata.labels or {}).get("topology.kubernetes.io/zone")
        cross_az = bool(workspace and destination_zone and destination_zone != source_zone)
        # The download helper exits before the sandbox pod is scheduled, so the
        # staged node is briefly empty and Karpenter reclaims it as "Empty",
        # destroying the checkpoint it just staged. Hold the node for the whole
        # restore, not only while a cross-AZ volume is materialized.
        reservation = self._reserve_restore_node(staged["nodeName"])
        migration = None
        try:
            if cross_az and destination_zone is not None:
                snapshot_id = annotations.get(f"{LATEST_PREFIX}ebsSnapshotId", "")
                migration = self._migrate_workspace(
                    deployment,
                    namespace,
                    sandbox,
                    destination_zone,
                    snapshot_id,
                    request["metadata"]["uid"],
                )
                deployment = self._managed_deployment(namespace, sandbox)
            patch: dict[str, Any] = {
                "spec": {
                    "template": {
                        "metadata": {"annotations": {RESTORE_ANNOTATION: staged["hostPath"]}},
                        "spec": {
                            # A direct nodeName bypasses scheduler admission:
                            # another pod can consume the staged node and cause
                            # an unbounded ReplicaSet/OutOfcpu recreation loop.
                            "nodeName": None,
                            "affinity": self._restore_node_affinity(
                                deployment.spec.template.spec, staged["nodeName"]
                            ),
                            "tolerations": [
                                client.ApiClient().sanitize_for_serialization(item)
                                for item in (getattr(deployment.spec.template.spec, "tolerations", None) or [])
                                if item.key != CHECKPOINT_RESERVATION_TAINT
                            ] + [{
                                "key": CHECKPOINT_RESERVATION_TAINT,
                                "operator": "Equal", "value": reservation,
                                "effect": "NoSchedule",
                            }],
                        },
                    }
                }
            }
            if supervisor_script is not None:
                patch["spec"]["template"]["metadata"]["annotations"].update(
                    {
                        PROCESS_SUPERVISOR_ANNOTATION: expected_supervisor_version,
                        PROCESS_SUPERVISOR_DIGEST_ANNOTATION: expected_supervisor_digest,
                    }
                )
                patch["spec"]["template"]["spec"]["containers"] = [
                    {
                        "name": "sandbox",
                        "command": ["sh", "-c", supervisor_script],
                    }
                ]
            self.apps.patch_namespaced_deployment(sandbox, namespace, patch)
            self.apps.patch_namespaced_deployment_scale(sandbox, namespace, {"spec": {"replicas": 1}})
            # Thaw as soon as the restored pod is Ready rather than after the
            # stabilization window, so freezing adds no downtime. SIGCONT is a
            # no-op for processes that were not stopped.
            pod = self._wait_pod_ready(
                namespace,
                sandbox,
                self.settings.restore_timeout_seconds,
                on_first_ready=lambda ready: self._thaw_quietly(namespace, ready.metadata.name),
            )
            if migration:
                self._finalize_workspace_migration(namespace, sandbox, migration)
            else:
                self._finalize_pending_workspace_migration(
                    self._managed_deployment(namespace, sandbox)
                )
            self._set_active_node(namespace, sandbox, staged["nodeName"])
        except Exception:
            # A failed runtime restore must not leave a ReplicaSet retrying
            # the same broken recovery forever. Keep the verified checkpoint
            # available for an explicit retry with the sandbox stopped.
            self.apps.patch_namespaced_deployment_scale(sandbox, namespace, {"spec": {"replicas": 0}})
            raise
        finally:
            if reservation:
                self._release_restore_node(reservation)
        result = {
            "restoredFrom": key,
            "sha256": sha256,
            "nodeName": staged["nodeName"],
            "podName": pod.metadata.name,
            "runtimeRelease": runtime_release,
        }
        if runtime_release != source_runtime_release:
            result["sourceRuntimeRelease"] = source_runtime_release
            result["runtimeMigration"] = "allowlisted"
        if migration:
            result.update(
                {
                    "workspaceRecovery": "snapshot-cross-az",
                    "sourceZone": source_zone,
                    "destinationZone": destination_zone,
                    "workspaceVolumeId": migration["newVolumeId"],
                }
            )
        else:
            result["workspaceRecovery"] = (
                "existing-volume-same-az" if workspace else "process-state-only"
            )
        return result

    @staticmethod
    def _restore_node_affinity(pod_spec: Any, node_name: str) -> dict[str, Any]:
        """Pin staging to an exact node while retaining scheduler admission."""

        affinity = client.ApiClient().sanitize_for_serialization(
            getattr(pod_spec, "affinity", None)
        ) or {}
        node_affinity = affinity.setdefault("nodeAffinity", {})
        required = node_affinity.setdefault("requiredDuringSchedulingIgnoredDuringExecution", {})
        terms = required.setdefault("nodeSelectorTerms", [{}])
        for term in terms:
            # Replace the previous restore pin when moving to another node.
            fields = [
                item for item in term.get("matchFields", [])
                if item.get("key") != "metadata.name"
            ]
            fields.append({"key": "metadata.name", "operator": "In", "values": [node_name]})
            term["matchFields"] = fields
        return affinity

    @staticmethod
    def _pod_resource_requests(pod_spec: Any) -> dict[str, str]:
        """Calculate the scheduling footprint, including init sidecars."""

        def requests(container: Any) -> dict[str, Any]:
            resources = getattr(container, "resources", None)
            values = dict(getattr(resources, "limits", None) or {})
            values.update(getattr(resources, "requests", None) or {})
            return {str(key): parse_quantity(str(value)) for key, value in values.items()}

        def add(target: dict[str, Any], values: dict[str, Any]) -> None:
            for key, value in values.items():
                target[key] = target.get(key, 0) + value

        totals: dict[str, Any] = {}
        for container in getattr(pod_spec, "containers", None) or []:
            add(totals, requests(container))
        sidecars: dict[str, Any] = {}
        init_peak: dict[str, Any] = {}
        for container in getattr(pod_spec, "init_containers", None) or []:
            values = requests(container)
            if getattr(container, "restart_policy", None) == "Always":
                add(sidecars, values)
                peak = dict(sidecars)
            else:
                peak = dict(sidecars)
                add(peak, values)
            for key, value in peak.items():
                init_peak[key] = max(init_peak.get(key, 0), value)
        add(totals, sidecars)
        for key, value in init_peak.items():
            totals[key] = max(totals.get(key, 0), value)
        for key, value in (getattr(pod_spec, "overhead", None) or {}).items():
            totals[key] = totals.get(key, 0) + parse_quantity(str(value))
        return {key: format(value, "f") for key, value in totals.items()}

    def _reserve_restore_node(self, node_name: str, *, stop_intent_uid: str | None = None) -> str:
        """Keep a staged checkpoint's node alive while its EBS volume is materialized.

        With stop_intent_uid, the reservation also writes the node-local marker
        the patched shim reads (``/run/gvisor-checkpoint/stop/<pod uid>``): that
        checkpoint then ends the sandbox inside runsc instead of leaving it
        running, so no write after the memory dump can replay on restore. The
        marker is removed when the reservation is released; the shim also
        consumes it and ignores any older than ten minutes.
        """

        name = f"checkpoint-reservation-{os.urandom(5).hex()}"
        command = ["python", "-c", "import time; time.sleep(7200)"]
        volumes = None
        mounts = None
        probe = None
        security = client.V1SecurityContext(
            allow_privilege_escalation=False,
            read_only_root_filesystem=True,
            run_as_non_root=True,
        )
        if stop_intent_uid:
            if not re.fullmatch(r"[0-9a-f-]{36}", stop_intent_uid):
                raise ValueError("stop intent requires a pod UID")
            marker = f"/intent/{stop_intent_uid}"
            command = [
                "python",
                "-c",
                "import os, signal, sys, time\n"
                f"marker = {marker!r}\n"
                "open(marker, 'w').close()\n"
                "def release(*_):\n"
                "    try:\n"
                "        os.remove(marker)\n"
                "    except OSError:\n"
                "        pass\n"
                "    sys.exit(0)\n"
                "signal.signal(signal.SIGTERM, release)\n"
                "time.sleep(7200)\n"
                "release()\n",
            ]
            volumes = [
                client.V1Volume(
                    name="stop-intent",
                    host_path=client.V1HostPathVolumeSource(path="/run/gvisor-checkpoint/stop", type="DirectoryOrCreate"),
                )
            ]
            mounts = [client.V1VolumeMount(name="stop-intent", mount_path="/intent")]
            # The helper image is distroless (no test(1)); probe with Python.
            probe = client.V1Probe(
                _exec=client.V1ExecAction(
                    command=["python", "-c", f"import os, sys; sys.exit(0 if os.path.exists({marker!r}) else 1)"]
                ),
                period_seconds=1,
                initial_delay_seconds=0,
            )
            # The host directory is root-owned; writing a marker needs root,
            # but nothing else about the reservation changes.
            security = client.V1SecurityContext(
                allow_privilege_escalation=False,
                read_only_root_filesystem=True,
                run_as_user=0,
                capabilities=client.V1Capabilities(drop=["ALL"], add=["DAC_OVERRIDE"]),
            )
        pod = client.V1Pod(
            metadata=client.V1ObjectMeta(
                name=name,
                namespace=self.settings.helper_namespace,
                labels={"app": "gvisor-checkpoint-reservation"},
                annotations={"karpenter.sh/do-not-disrupt": "true"},
            ),
            spec=client.V1PodSpec(
                automount_service_account_token=False,
                restart_policy="Never",
                node_name=node_name,
                termination_grace_period_seconds=5 if stop_intent_uid else 0,
                volumes=volumes,
                containers=[
                    client.V1Container(
                        name="reservation",
                        image=self.settings.image,
                        command=command,
                        resources=client.V1ResourceRequirements(
                            requests={"cpu": "10m", "memory": "32Mi"},
                            limits={"cpu": "100m", "memory": "64Mi"},
                        ),
                        security_context=security,
                        volume_mounts=mounts,
                        readiness_probe=probe,
                    )
                ],
            ),
        )
        self.core.create_namespaced_pod(self.settings.helper_namespace, pod)
        try:
            # Keep newly scheduled warm/user pods from taking the capacity
            # between stopping the source and uploading, or staging and
            # starting the restored pod. Existing workloads keep running.
            self._update_reservation_taint(node_name, name, add=True)
        except Exception:
            self.core.delete_namespaced_pod(name, self.settings.helper_namespace, grace_period_seconds=0)
            raise
        return name

    def _wait_reservation_ready(self, name: str, *, timeout_seconds: int) -> bool:
        """Wait (bounded) until the reservation has written its stop marker.

        Returns False on timeout: the checkpoint then proceeds exactly as before
        (leave-running plus the CPU freeze), never blocking a Spot handoff.
        """

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            try:
                pod = self.core.read_namespaced_pod(name, self.settings.helper_namespace)
            except Exception:
                return False
            if any(
                condition.type == "Ready" and condition.status == "True"
                for condition in (pod.status.conditions or [])
            ):
                return True
            if pod.status.phase in {"Failed", "Succeeded"}:
                return False
            time.sleep(0.5)
        LOGGER.warning("stop-intent marker not confirmed in time; checkpoint leaves the sandbox running")
        return False

    def _update_reservation_taint(self, node_name: str, reservation: str, *, add: bool) -> None:
        for attempt in range(5):
            try:
                node = self.core.read_node(node_name)
                taints = [
                    client.ApiClient().sanitize_for_serialization(taint)
                    for taint in node.spec.taints or []
                    if not (taint.key == CHECKPOINT_RESERVATION_TAINT and taint.value == reservation)
                ]
                if add:
                    taints.append({"key": CHECKPOINT_RESERVATION_TAINT, "value": reservation, "effect": "NoSchedule"})
                self.core.patch_node(node_name, {
                    "metadata": {"resourceVersion": node.metadata.resource_version},
                    "spec": {"taints": taints},
                })
                return
            except Exception as exc:
                if getattr(exc, "status", None) == 404 and not add:
                    return
                if getattr(exc, "status", None) != 409 or attempt == 4:
                    raise

    def _cleanup_restore_reservations(self, *, all_reservations: bool = False) -> None:
        pods = self.core.list_namespaced_pod(
            self.settings.helper_namespace, label_selector="app=gvisor-checkpoint-reservation"
        ).items
        live = {
            pod.metadata.name for pod in pods
            if not all_reservations and pod.metadata.deletion_timestamp is None
            and pod.status.phase not in {"Succeeded", "Failed"}
        }
        for node in self.core.list_node().items:
            for taint in node.spec.taints or []:
                if taint.key == CHECKPOINT_RESERVATION_TAINT and taint.value not in live:
                    self._update_reservation_taint(node.metadata.name, taint.value, add=False)
        for pod in pods:
            if pod.metadata.name not in live:
                self._release_restore_node(pod.metadata.name)

    def _release_restore_node(self, reservation: str) -> None:
        try:
            pod = self.core.read_namespaced_pod(reservation, self.settings.helper_namespace)
            if pod.spec.node_name:
                self._update_reservation_taint(pod.spec.node_name, reservation, add=False)
            self.core.delete_namespaced_pod(
                reservation,
                self.settings.helper_namespace,
                grace_period_seconds=0,
            )
        except Exception as exc:
            if getattr(exc, "status", None) != 404:
                LOGGER.warning("failed to remove restore-node reservation", exc_info=True)

    def _set_active_node(self, namespace: str, sandbox: str, node_name: str) -> None:
        """Publish the restore destination before node-loss reconciliation runs."""

        self.apps.patch_namespaced_deployment(
            sandbox,
            namespace,
            {
                "metadata": {
                    "annotations": {
                        ACTIVE_NODE_ANNOTATION: node_name,
                        RECOVERY_REQUEST_ANNOTATION: None,
                    }
                }
            },
        )

    def _kubelet_checkpoint(
        self,
        node: str,
        namespace: str,
        pod: str,
        *,
        timeout_seconds: int = 180,
    ) -> str:
        path = "/api/v1/nodes/{node}/proxy/checkpoint/{namespace}/{pod}/sandbox"
        kwargs: dict[str, Any] = {
            "path_params": {"node": node, "namespace": namespace, "pod": pod},
            # The kubelet/CRI deadline is independent of the HTTP client's
            # read timeout. Without this query parameter large GPU/rootfs
            # checkpoints are cancelled at the default CRI deadline (~120s),
            # even when the controller is configured to wait 900 seconds.
            "query_params": [("timeout", timeout_seconds)],
            "auth_settings": ["BearerToken"],
            "_return_http_data_only": True,
        }
        # kubernetes-python 36 renamed response_type to response_types_map.
        # Keep the controller compatible with both client generations because
        # the package's supported range also includes Kubernetes 30-35.
        parameters = inspect.signature(self.api_client.call_api).parameters
        if "response_types_map" in parameters:
            kwargs["response_types_map"] = {"200": "str", "default": "str"}
        else:
            kwargs["response_type"] = "str"
        # Let kubelet return its terminal result before the client cancels the
        # connection. This margin is bounded, including the shorter Spot path.
        kwargs["_request_timeout"] = timeout_seconds + 10
        stop_heartbeat = threading.Event()

        def keep_alive() -> None:
            while not stop_heartbeat.wait(20):
                self._heartbeat()

        heartbeat = threading.Thread(
            target=keep_alive,
            name="checkpoint-heartbeat",
            daemon=True,
        )
        heartbeat.start()
        try:
            return self.api_client.call_api(path, "POST", **kwargs)
        finally:
            stop_heartbeat.set()
            heartbeat.join(timeout=2)

    @staticmethod
    def _verify_runtime_release(result: dict[str, Any], runtime_release: str, node_name: str | None) -> None:
        """Reject a staging node whose installed runtime is not the checkpointed one.

        ``sandbox.gvisor.dev/runtime-release`` is a static Karpenter NodePool
        label, so a node that bootstrapped without the patched runsc/shim still
        advertises it. Restoring there fails deep inside gVisor with an opaque
        spec-validation error, so compare the digest the helper computed from
        the binaries on disk against the release the checkpoint was taken on.
        """

        expected = runtime_release.rsplit("-", 1)[-1]
        observed = result.get("runtimeDigest")
        if not observed:
            raise RuntimeError(
                f"restore helper on node {node_name} did not report an installed gVisor runtime digest"
            )
        if observed != expected:
            raise RuntimeError(
                f"node {node_name} advertises gVisor runtime release {runtime_release} but its installed "
                f"binaries hash to {observed}; refusing to restore onto an incompatible runtime"
            )

    def _run_helper(
        self,
        operation: str,
        node_name: str | None,
        namespace: str,
        sandbox: str,
        *,
        pod_name: str | None = None,
        key: str,
        sha256: str | None = None,
        deployment=None,
        runtime_release: str | None = None,
        target_zone: str | None = None,
        excluded_zone: str | None = None,
        capacity_type: str | None = None,
        node_requirements: Mapping[str, str] | None = None,
        timeout: int | None = None,
    ) -> dict[str, Any]:
        helper_name = f"checkpoint-{operation}-{os.urandom(5).hex()}"
        command = ["python", "-m", "gvisor_checkpoint.helper", operation, "--bucket", self.settings.bucket, "--key", key]
        if operation == "upload":
            command.extend(
                [
                    "--pod",
                    pod_name or "",
                    "--namespace",
                    namespace,
                    "--max-bytes",
                    str(self.settings.max_bytes),
                ]
            )
        else:
            command.extend(["--sha256", sha256 or ""])
        host_path = "/var/lib/kubelet/checkpoints" if operation == "upload" else "/var/lib/criu-dumps"
        volumes = [client.V1Volume(name="checkpoint-host", host_path=client.V1HostPathVolumeSource(path=host_path, type="DirectoryOrCreate"))]
        mounts = [client.V1VolumeMount(name="checkpoint-host", mount_path="/checkpoint-host")]
        if operation == "download":
            # Read-only so the helper can identify the runtime actually
            # installed on this node without being able to replace it.
            volumes.append(
                client.V1Volume(
                    name="runtime-bin",
                    host_path=client.V1HostPathVolumeSource(path="/usr/local/bin", type="Directory"),
                )
            )
            mounts.append(
                client.V1VolumeMount(name="runtime-bin", mount_path="/runtime-bin", read_only=True)
            )
        node_selector = None
        tolerations: list[Any] = []
        gpu = bool(deployment is not None and self._deployment_uses_gpu(deployment))
        if gpu:
            # The GPU Operator publishes the exact host driver under this root.
            # Reading its version file is safer than executing a host binary and
            # lets restore reject an ABI mismatch before starting runsc.
            volumes.append(
                client.V1Volume(
                    name="nvidia-driver",
                    host_path=client.V1HostPathVolumeSource(
                        path="/run/nvidia/driver",
                        type="Directory",
                    ),
                )
            )
            mounts.append(
                client.V1VolumeMount(
                    name="nvidia-driver",
                    mount_path="/nvidia-driver",
                    read_only=True,
                )
            )
        if not node_name:
            if not runtime_release:
                raise RuntimeError("restore helper requires a pinned gVisor runtime release")
            node_selector = dict(deployment.spec.template.spec.node_selector or {})
            node_selector["sandbox.gvisor.dev/runtime-release"] = runtime_release
            node_selector["sandbox.gvisor.dev/restore-format"] = "directory-v1"
            if node_requirements and not gpu:
                # GPU restores already match hardware through gpuCompatibility.
                node_selector.update(node_requirements)
            if capacity_type:
                if capacity_type not in {"spot", "on-demand"}:
                    raise ValueError("restore helper capacity type must be spot or on-demand")
                node_selector["karpenter.sh/capacity-type"] = capacity_type
            if target_zone:
                node_selector["topology.kubernetes.io/zone"] = target_zone
            if gpu:
                tolerations.append(
                    client.V1Toleration(key="nvidia.com/gpu", operator="Exists", effect="NoSchedule")
                )
        # Upload helpers must run on the sandbox's existing node because the
        # kubelet checkpoint archive is host-local. Keep the CPU reservation
        # below the platform's node headroom so a nearly full sandbox cannot
        # make its own recovery point unschedulable. The limit still permits a
        # burst while hashing/compressing the archive.
        helper_requests: dict[str, str] = {"cpu": "10m", "memory": "256Mi"}
        helper_limits: dict[str, str] = {"cpu": "1", "memory": "2Gi"}
        if operation == "download" and deployment is not None:
            # Select a node able to host the whole restored pod, not merely
            # the downloader. Include the small node-liveness reservation
            # that remains present until the restored pod is Ready.
            footprint = self._pod_resource_requests(deployment.spec.template.spec)
            for resource in footprint.keys() | helper_requests.keys():
                quantity = max(
                    parse_quantity(footprint.get(resource, "0")),
                    parse_quantity(helper_requests.get(resource, "0")),
                )
                if resource == "cpu":
                    quantity += parse_quantity("10m")
                elif resource == "memory":
                    quantity += parse_quantity("32Mi")
                helper_requests[resource] = format(quantity, "f")
                helper_limits[resource] = format(max(
                    quantity, parse_quantity(helper_limits.get(resource, "0"))
                ), "f")
        if gpu and operation == "download":
            # Requiring the device resource gates staging on a fully initialized
            # GPU Operator/device-plugin stack and avoids selecting a GPU node
            # whose only device is already allocated to another tenant.
            gpu_resources = self._gpu_resources(deployment)
            helper_requests.update(gpu_resources)
            helper_limits.update(gpu_resources)
        affinity = None
        if excluded_zone:
            affinity = client.V1Affinity(
                node_affinity=client.V1NodeAffinity(
                    required_during_scheduling_ignored_during_execution=client.V1NodeSelector(
                        node_selector_terms=[
                            client.V1NodeSelectorTerm(
                                match_expressions=[
                                    client.V1NodeSelectorRequirement(
                                        key="topology.kubernetes.io/zone",
                                        operator="NotIn",
                                        values=[excluded_zone],
                                    )
                                ]
                            )
                        ]
                    )
                )
            )
        pod = client.V1Pod(
            metadata=client.V1ObjectMeta(name=helper_name, namespace=self.settings.helper_namespace, labels={"app": "gvisor-checkpoint-helper"}),
            spec=client.V1PodSpec(
                automount_service_account_token=True,
                service_account_name=self.settings.service_account,
                restart_policy="Never",
                node_name=node_name,
                node_selector=node_selector,
                affinity=affinity,
                tolerations=tolerations or None,
                containers=[client.V1Container(
                    name="helper",
                    image=self.settings.image,
                    command=command,
                    security_context=client.V1SecurityContext(privileged=True, run_as_user=0),
                    volume_mounts=mounts,
                    resources=client.V1ResourceRequirements(
                        requests=helper_requests,
                        limits=helper_limits,
                    ),
                )],
                volumes=volumes,
            ),
        )
        # A node-pinned helper bypasses the scheduler, so a node that is briefly
        # full rejects it at kubelet admission (``OutOfmemory``/``OutOfcpu``)
        # with no retry of its own. The reservation taint blocks new placements;
        # a short retry covers capacity a terminating pod has yet to return.
        attempts = HELPER_ADMISSION_ATTEMPTS if node_name else 1
        for attempt in range(attempts):
            attempt_name = helper_name if attempt == 0 else f"{helper_name}-r{attempt}"
            pod.metadata.name = attempt_name
            self.core.create_namespaced_pod(self.settings.helper_namespace, pod)
            try:
                completed = self._wait_helper(attempt_name, timeout or 900)
                try:
                    logs = self.core.read_namespaced_pod_log(
                        attempt_name,
                        self.settings.helper_namespace,
                        container="helper",
                    )
                except Exception:
                    if completed.status.phase == "Succeeded":
                        raise
                    # A pod can fail admission or scheduling before Kubernetes
                    # creates its container, in which case the log endpoint
                    # returns 400 and would otherwise hide the useful pod reason.
                    reason = getattr(completed.status, "reason", None) or "Unknown"
                    message = getattr(completed.status, "message", None) or "no container logs available"
                    logs = f"{reason}: {message}"
                if completed.status.phase != "Succeeded":
                    rejected = str(getattr(completed.status, "reason", "") or "").startswith("OutOf")
                    if rejected and attempt + 1 < attempts:
                        LOGGER.warning(
                            "checkpoint helper %s rejected at admission: %s",
                            attempt_name,
                            logs[-200:],
                        )
                        time.sleep(HELPER_ADMISSION_RETRY_SECONDS)
                        continue
                    raise RuntimeError(f"checkpoint helper failed: {logs[-1500:]}")
                result = _parse_helper_result(logs)
                result["nodeName"] = completed.spec.node_name
                if operation == "download" and runtime_release:
                    self._verify_runtime_release(result, runtime_release, completed.spec.node_name)
                return result
            finally:
                self.core.delete_namespaced_pod(attempt_name, self.settings.helper_namespace, grace_period_seconds=0)
        raise RuntimeError("checkpoint helper failed: node admission rejected every attempt")

    def _workspace_zone(self, deployment, namespace: str) -> str | None:
        for volume in deployment.spec.template.spec.volumes or []:
            if not volume.persistent_volume_claim:
                continue
            pvc = self.core.read_namespaced_persistent_volume_claim(
                volume.persistent_volume_claim.claim_name, namespace
            )
            if not pvc.spec.volume_name:
                return None
            pv = self.core.read_persistent_volume(pvc.spec.volume_name)
            affinity = pv.spec.node_affinity
            terms = affinity.required.node_selector_terms if affinity and affinity.required else []
            for term in terms:
                for expression in term.match_expressions or []:
                    if (
                        expression.key in {"topology.kubernetes.io/zone", "topology.ebs.csi.aws.com/zone"}
                        and expression.operator == "In"
                        and len(expression.values or []) == 1
                    ):
                        return expression.values[0]
        return None

    @staticmethod
    def _deployment_uses_gpu(deployment: Any) -> bool:
        return any(
            container.resources
            and container.resources.limits
            and any(str(key).startswith("nvidia.com/") for key in container.resources.limits)
            for container in deployment.spec.template.spec.containers or []
        )

    def _workspace_binding(self, deployment: Any, namespace: str) -> dict[str, Any] | None:
        for volume in deployment.spec.template.spec.volumes or []:
            claim = getattr(volume, "persistent_volume_claim", None)
            if not claim:
                continue
            pvc = self.core.read_namespaced_persistent_volume_claim(claim.claim_name, namespace)
            if not pvc.spec.volume_name:
                raise RuntimeError("workspace PVC is not bound")
            pv = self.core.read_persistent_volume(pvc.spec.volume_name)
            csi = getattr(pv.spec, "csi", None)
            in_tree = getattr(pv.spec, "aws_elastic_block_store", None)
            volume_id = getattr(csi, "volume_handle", None) or getattr(in_tree, "volume_id", None)
            if not volume_id or not re.fullmatch(r"vol-[0-9a-f]+", volume_id):
                raise RuntimeError("workspace is not backed by an EBS volume")
            fs_type = getattr(csi, "fs_type", None) or getattr(in_tree, "fs_type", None) or "ext4"
            return {
                "templateVolumeName": volume.name,
                "pvcName": claim.claim_name,
                "pvc": pvc,
                "pv": pv,
                "volumeId": volume_id,
                "zone": self._workspace_zone(deployment, namespace),
                "fsType": fs_type,
            }
        return None

    def _wait_snapshot_completed(self, snapshot_id: str) -> None:
        deadline = time.monotonic() + max(self.settings.restore_timeout_seconds, 1800)
        while time.monotonic() < deadline:
            self._heartbeat()
            snapshots = self.ec2.describe_snapshots(SnapshotIds=[snapshot_id]).get("Snapshots", [])
            state = snapshots[0].get("State") if snapshots else None
            if state == "completed":
                return
            if state == "error":
                raise RuntimeError(f"workspace snapshot {snapshot_id} failed")
            time.sleep(10)
        raise TimeoutError(f"workspace snapshot {snapshot_id} did not complete")

    def _wait_volume_available(self, volume_id: str) -> None:
        deadline = time.monotonic() + max(self.settings.restore_timeout_seconds, 900)
        while time.monotonic() < deadline:
            self._heartbeat()
            volumes = self.ec2.describe_volumes(VolumeIds=[volume_id]).get("Volumes", [])
            state = volumes[0].get("State") if volumes else None
            if state == "available":
                return
            if state in {"error", "deleted"}:
                raise RuntimeError(f"replacement workspace volume {volume_id} entered state {state}")
            time.sleep(5)
        raise TimeoutError(f"replacement workspace volume {volume_id} did not become available")

    def _migrate_workspace(
        self,
        deployment: Any,
        namespace: str,
        sandbox: str,
        target_zone: str,
        snapshot_id: str,
        request_uid: str,
    ) -> dict[str, str]:
        if not re.fullmatch(r"[a-z]{2}-[a-z]+-\d[a-z]", target_zone):
            raise RuntimeError("restore destination has an invalid Availability Zone")
        if not re.fullmatch(r"snap-[0-9a-f]+", snapshot_id):
            raise RuntimeError("cross-AZ recovery requires a controller-created EBS snapshot")
        binding = self._workspace_binding(deployment, namespace)
        if not binding or binding["zone"] == target_zone:
            raise RuntimeError("workspace migration requires a different source and destination AZ")

        self._wait_snapshot_completed(snapshot_id)
        source = self.ec2.describe_volumes(VolumeIds=[binding["volumeId"]])["Volumes"][0]
        token = hashlib.sha256(f"{namespace}:{sandbox}:{request_uid}:{target_zone}".encode()).hexdigest()
        suffix = token[:10]
        namespace_hash = hashlib.sha256(namespace.encode()).hexdigest()[:8]
        pv_name = f"gvisor-xaz-{namespace_hash}-{sandbox[:31].rstrip('-')}-{suffix}".lower()
        pvc_name = f"{sandbox[:41].rstrip('-')}-xaz-{suffix}".lower()
        create_args: dict[str, Any] = {
            "AvailabilityZone": target_zone,
            "SnapshotId": snapshot_id,
            "VolumeType": source["VolumeType"],
            "Size": source["Size"],
            "ClientToken": token,
            "TagSpecifications": [
                {
                    "ResourceType": "volume",
                    "Tags": [
                        # AmazonEBSCSIDriverPolicy intentionally permits volume
                        # deletion only when one of the CSI ownership tags is
                        # present. Cross-AZ volumes are controller-created, so
                        # add the same ownership marker used by dynamic CSI
                        # volumes or the PV remains stuck in Released forever.
                        {"Key": "ebs.csi.aws.com/cluster", "Value": "true"},
                        {"Key": "CSIVolumeName", "Value": pvc_name},
                        {"Key": "sandbox.gvisor.dev/managed", "Value": "true"},
                        {"Key": "sandbox.gvisor.dev/namespace", "Value": namespace},
                        {"Key": "sandbox.gvisor.dev/sandbox", "Value": sandbox},
                        {"Key": "sandbox.gvisor.dev/migration", "Value": request_uid},
                    ],
                }
            ],
        }
        if source["VolumeType"] in {"gp3", "io1", "io2"} and source.get("Iops"):
            create_args["Iops"] = source["Iops"]
        if source["VolumeType"] == "gp3" and source.get("Throughput"):
            create_args["Throughput"] = source["Throughput"]
        new_volume_id = self.ec2.create_volume(**create_args)["VolumeId"]
        self._wait_volume_available(new_volume_id)

        capacity = f"{source['Size']}Gi"
        access_modes = list(binding["pvc"].spec.access_modes or ["ReadWriteOnce"])
        storage_class = binding["pvc"].spec.storage_class_name or ""
        volume_mode = binding["pvc"].spec.volume_mode or "Filesystem"
        pv_body = {
            "apiVersion": "v1",
            "kind": "PersistentVolume",
            "metadata": {
                "name": pv_name,
                "labels": {
                    MANAGED_LABEL: "true",
                    "sandbox.gvisor.dev/namespace": namespace,
                    "sandbox.gvisor.dev/sandbox": sandbox,
                },
                "annotations": {"pv.kubernetes.io/provisioned-by": "ebs.csi.aws.com"},
            },
            "spec": {
                "accessModes": access_modes,
                "capacity": {"storage": capacity},
                "csi": {
                    "driver": "ebs.csi.aws.com",
                    "fsType": binding["fsType"],
                    "volumeHandle": new_volume_id,
                },
                "nodeAffinity": {
                    "required": {
                        "nodeSelectorTerms": [
                            {
                                "matchExpressions": [
                                    {
                                        "key": "topology.kubernetes.io/zone",
                                        "operator": "In",
                                        "values": [target_zone],
                                    }
                                ]
                            }
                        ]
                    }
                },
                "persistentVolumeReclaimPolicy": "Retain",
                "storageClassName": storage_class,
                "volumeMode": volume_mode,
            },
        }
        try:
            self.core.create_persistent_volume(pv_body)
        except Exception as exc:
            if getattr(exc, "status", None) != 409:
                raise
            existing = self.core.read_persistent_volume(pv_name)
            if not existing.spec.csi or existing.spec.csi.volume_handle != new_volume_id:
                raise RuntimeError("cross-AZ PV name conflicts with another volume") from exc
        pvc_metadata = getattr(binding["pvc"], "metadata", None)
        pvc_labels = dict(getattr(pvc_metadata, "labels", {}) or {})
        pvc_labels.update(
            {
                MANAGED_LABEL: "true",
                "sandbox.gvisor.dev/sandbox": sandbox,
                "sandbox.gvisor.dev/migrated": "true",
            }
        )
        pvc_body = {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": {
                "name": pvc_name,
                "namespace": namespace,
                # Preserve the tenant/user-storage identity labels. The public
                # service resolves a migrated claim through these labels after
                # the original deterministic PVC name is retired.
                "labels": pvc_labels,
            },
            "spec": {
                "accessModes": access_modes,
                "resources": {"requests": {"storage": capacity}},
                "storageClassName": storage_class,
                "volumeMode": volume_mode,
                "volumeName": pv_name,
            },
        }
        try:
            self.core.create_namespaced_persistent_volume_claim(namespace, pvc_body)
        except Exception as exc:
            if getattr(exc, "status", None) != 409:
                raise
            existing = self.core.read_namespaced_persistent_volume_claim(pvc_name, namespace)
            if existing.spec.volume_name != pv_name:
                raise RuntimeError("cross-AZ PVC name conflicts with another PV") from exc
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            self._heartbeat()
            pvc = self.core.read_namespaced_persistent_volume_claim(pvc_name, namespace)
            if pvc.status.phase == "Bound":
                break
            time.sleep(2)
        else:
            raise TimeoutError(f"replacement workspace PVC {namespace}/{pvc_name} did not bind")

        consumers = self.apps.list_namespaced_deployment(
            namespace,
            label_selector=f"{MANAGED_LABEL}=true,{KIND_LABEL}=sandbox",
        ).items
        patched = 0
        for consumer in consumers:
            replacements = [
                {"name": item.name, "persistentVolumeClaim": {"claimName": pvc_name}}
                for item in consumer.spec.template.spec.volumes or []
                if item.persistent_volume_claim
                and item.persistent_volume_claim.claim_name == binding["pvcName"]
            ]
            if not replacements:
                continue
            self.apps.patch_namespaced_deployment(
                consumer.metadata.name,
                namespace,
                {
                    "metadata": {
                        "annotations": {
                            ACTIVE_WORKSPACE_PVC_ANNOTATION: pvc_name,
                            PREVIOUS_WORKSPACE_PVC_ANNOTATION: binding["pvcName"],
                            MIGRATED_WORKSPACE_PV_ANNOTATION: pv_name,
                        }
                    },
                    "spec": {"template": {"spec": {"volumes": replacements}}},
                },
            )
            patched += 1
        if not patched:
            raise RuntimeError("no managed sandbox consumes the workspace PVC selected for migration")
        return {
            "oldPvcName": binding["pvcName"],
            "newPvcName": pvc_name,
            "newPvName": pv_name,
            "newVolumeId": new_volume_id,
        }

    def _finalize_workspace_migration(
        self,
        namespace: str,
        sandbox: str,
        migration: dict[str, str],
    ) -> None:
        self.core.patch_persistent_volume(
            migration["newPvName"],
            {"spec": {"persistentVolumeReclaimPolicy": "Delete"}},
        )
        try:
            self.core.delete_namespaced_persistent_volume_claim(
                migration["oldPvcName"],
                namespace,
                grace_period_seconds=0,
            )
        except Exception as exc:
            if getattr(exc, "status", None) != 404:
                raise
        consumers = self.apps.list_namespaced_deployment(
            namespace,
            label_selector=f"{MANAGED_LABEL}=true,{KIND_LABEL}=sandbox",
        ).items
        for consumer in consumers:
            annotations = consumer.metadata.annotations or {}
            if annotations.get(PREVIOUS_WORKSPACE_PVC_ANNOTATION) != migration["oldPvcName"]:
                continue
            self.apps.patch_namespaced_deployment(
                consumer.metadata.name,
                namespace,
                {"metadata": {"annotations": {PREVIOUS_WORKSPACE_PVC_ANNOTATION: None}}},
            )

    def _finalize_pending_workspace_migration(self, deployment: Any) -> None:
        annotations = deployment.metadata.annotations or {}
        old_pvc = annotations.get(PREVIOUS_WORKSPACE_PVC_ANNOTATION)
        new_pv = annotations.get(MIGRATED_WORKSPACE_PV_ANNOTATION)
        if not old_pvc or not new_pv:
            return
        binding = self._workspace_binding(deployment, deployment.metadata.namespace)
        if not binding or binding["pv"].metadata.name != new_pv:
            raise RuntimeError("pending workspace migration annotations do not match the active PVC")
        self._finalize_workspace_migration(
            deployment.metadata.namespace,
            deployment.metadata.name,
            {
                "oldPvcName": old_pvc,
                "newPvcName": binding["pvcName"],
                "newPvName": new_pv,
                "newVolumeId": binding["volumeId"],
            },
        )

    def _wait_helper(self, name: str, timeout: int = 900):
        deadline = time.monotonic() + timeout
        progress_deadline: float | None = None
        while True:
            self._heartbeat()
            pod = self.core.read_namespaced_pod(name, self.settings.helper_namespace)
            if pod.status.phase in {"Succeeded", "Failed"}:
                return pod
            now = time.monotonic()
            # Provisioning a cold node can consume almost the entire placement
            # budget. Once Kubernetes has assigned a node, allow a separate,
            # bounded execution grace period instead of killing the helper as
            # its image pull or S3 transfer begins.
            if pod.spec.node_name and progress_deadline is None:
                progress_deadline = max(
                    deadline,
                    now + self.settings.helper_progress_grace_seconds,
                )
            effective_deadline = progress_deadline or deadline
            if now >= effective_deadline:
                break
            time.sleep(2)
        stage = "after node assignment" if progress_deadline is not None else "while scheduling"
        raise TimeoutError(f"checkpoint helper {name} timed out {stage}")

    def _wait_pod_ready(
        self,
        namespace: str,
        sandbox: str,
        timeout: int,
        on_first_ready: Callable[[Any], None] | None = None,
    ) -> Any:
        deadline = time.monotonic() + timeout
        ready_uid: str | None = None
        ready_since: float | None = None
        notified: set[str] = set()
        while time.monotonic() < deadline:
            self._heartbeat()
            pods = self.core.list_namespaced_pod(
                namespace,
                label_selector=f"sandbox.platform/name={sandbox},sandbox.platform/kind=sandbox",
            ).items
            active = [pod for pod in pods if pod.metadata.deletion_timestamp is None]
            for pod in active:
                if pod.status.phase == "Running" and any(
                    condition.type == "Ready" and condition.status == "True"
                    for condition in (pod.status.conditions or [])
                ):
                    statuses = pod.status.container_statuses or []
                    unhealthy = any(
                        status.restart_count
                        or (status.state and status.state.terminated is not None)
                        for status in statuses
                    )
                    uid = str(pod.metadata.uid or pod.metadata.name)
                    now = time.monotonic()
                    if on_first_ready is not None and not unhealthy and uid not in notified:
                        notified.add(uid)
                        on_first_ready(pod)
                    if unhealthy:
                        ready_uid = None
                        ready_since = None
                    elif uid != ready_uid:
                        ready_uid = uid
                        ready_since = now
                    elif ready_since is not None and (
                        now - ready_since >= self.settings.restore_stabilization_seconds
                    ):
                        # Do not report a transiently Ready replacement as a
                        # completed restore. Re-read it after a stabilization
                        # window so an immediate shim/runtime exit is surfaced.
                        return pod
                    continue
                if pod.status.phase == "Failed":
                    reason = getattr(pod.status, "reason", None) or "Unknown"
                    message = getattr(pod.status, "message", None) or ""
                    raise RuntimeError(
                        f"restored sandbox pod {pod.metadata.name} failed: {reason}: {message[:2048]}"
                    )
                for container_status in pod.status.container_statuses or []:
                    waiting = container_status.state.waiting if container_status.state else None
                    if waiting and waiting.reason in {
                        "CreateContainerError",
                        "RunContainerError",
                        "CrashLoopBackOff",
                        "InvalidImageName",
                        "ErrImagePull",
                        "ImagePullBackOff",
                    }:
                        detail = (waiting.message or waiting.reason)[:2048]
                        raise RuntimeError(f"recovered sandbox pod {pod.metadata.name} cannot start: {detail}")
            time.sleep(2)
        raise TimeoutError(f"sandbox {namespace}/{sandbox} did not become ready after recovery")

    def _recover_interrupted_checkpoint(self, request: dict[str, Any]) -> str:
        """Return a sandbox whose checkpoint failed to a usable state.

        runsc and cuda-checkpoint pause the sandbox while saving it. A
        cancelled request never resumes it, and Kubernetes cannot express a
        paused container, so the Pod keeps reporting Ready. Recreating the Pod
        is the only unfreeze available; the workspace volume is untouched.
        """

        namespace = request["metadata"]["namespace"]
        sandbox = request["spec"]["sandbox"]
        if request["spec"].get("stopAfterCheckpoint", True):
            # The caller asked for a stopped sandbox, and stopping removes the
            # paused container on its own.
            self._stop_sandbox(namespace, sandbox)
            return "stopped"
        self._cold_restart(request, "checkpoint interrupted")
        return "restarted"

    def _durable_checkpoint_available(self, namespace: str, sandbox: str) -> bool:
        """True when the sandbox still has a controller-verified checkpoint.

        Only the fields ``_restore`` itself insists on are checked, so a sandbox
        that would fail validation anyway is cold restarted rather than sent
        down a restore that cannot succeed.
        """

        try:
            annotations = self._managed_deployment(namespace, sandbox).metadata.annotations or {}
        except Exception:
            return False
        sha256 = annotations.get(f"{LATEST_PREFIX}sha256", "")
        return bool(
            annotations.get(f"{LATEST_PREFIX}s3Bucket") == self.settings.bucket
            and annotations.get(f"{LATEST_PREFIX}s3Key")
            and re.fullmatch(r"[0-9a-f]{64}", sha256)
        )

    def _recover_to_durable_checkpoint(
        self, request: dict[str, Any], checkpoint_error: str
    ) -> dict[str, Any]:
        """Restore the newest durable checkpoint after a Spot checkpoint failed.

        The sandbox is stopped first because ``_restore`` refuses to run against
        a live Deployment, and the source node is usually gone by now anyway.
        """

        namespace = request["metadata"]["namespace"]
        sandbox = request["spec"]["sandbox"]
        self._stop_sandbox(namespace, sandbox)
        result = self._restore(request)
        return {
            **result,
            "recoveryMode": "durable-restore",
            "checkpointError": checkpoint_error[:1024],
        }

    def _cold_restart(self, request: dict[str, Any], checkpoint_error: str) -> dict[str, Any]:
        namespace = request["metadata"]["namespace"]
        sandbox = request["spec"]["sandbox"]
        deployment = self._managed_deployment(namespace, sandbox)
        self.apps.patch_namespaced_deployment_scale(sandbox, namespace, {"spec": {"replicas": 0}})
        # A Pod whose runtime failed to restore can take minutes to terminate;
        # the last-resort path must not time out waiting for it and leave the
        # template still pointing at the broken restore. Nothing in it is worth
        # a graceful shutdown.
        for leftover in self.core.list_namespaced_pod(
            namespace, label_selector=f"sandbox.platform/name={sandbox},sandbox.platform/kind=sandbox"
        ).items:
            try:
                self.core.delete_namespaced_pod(leftover.metadata.name, namespace, grace_period_seconds=0)
            except Exception as delete_error:
                if getattr(delete_error, "status", None) != 404:
                    raise
        with suppress(TimeoutError):
            self._wait_pod_gone(namespace, sandbox)
        # Containers reporting terminated is not enough: a runtime that cannot
        # tear the sandbox down keeps the Pod, and its ReadWriteOncePod
        # workspace, indefinitely, so the replacement can never start.
        wedged = self._lingering_pods(namespace, sandbox, timeout=60)
        # Drop the node pin too. Left pointing at the old node, it made
        # _recover_missing_nodes stop this freshly started sandbox as soon as
        # that node went away and rewind it to a checkpoint older than its disk.
        self.apps.patch_namespaced_deployment(
            sandbox,
            namespace,
            {
                "metadata": {"annotations": {ACTIVE_NODE_ANNOTATION: None, RECOVERY_REQUEST_ANNOTATION: None}},
                "spec": {
                    "template": {
                        "metadata": {"annotations": {RESTORE_ANNOTATION: None}},
                        "spec": {"nodeName": None, "affinity": None},
                    }
                },
            },
        )
        self.apps.patch_namespaced_deployment_scale(sandbox, namespace, {"spec": {"replicas": 1}})
        result = {
            "recoveryMode": "cold-restart",
            "checkpointError": checkpoint_error[:1024],
            "persistentStoragePreserved": bool(deployment.spec.template.spec.volumes),
        }
        if wedged:
            # Waiting would only hold the controller until the restore timeout.
            # Retire the node now; the replacement starts once it is gone.
            for leftover in wedged:
                self._quarantine_wedged_node(leftover)
            return {**result, "workspaceReleasePending": True}
        pod = self._wait_pod_ready(namespace, sandbox, self.settings.restore_timeout_seconds)
        self._finalize_pending_workspace_migration(self._managed_deployment(namespace, sandbox))
        self._set_active_node(namespace, sandbox, pod.spec.node_name)
        return {**result, "nodeName": pod.spec.node_name, "podName": pod.metadata.name}

    def _lingering_pods(self, namespace: str, sandbox: str, timeout: int) -> list[Any]:
        """Return the sandbox Pods that still exist after ``timeout`` seconds."""

        deadline = time.monotonic() + timeout
        verdicts: dict[str, bool] = {}
        while True:
            self._heartbeat()
            pods = self.core.list_namespaced_pod(
                namespace, label_selector=f"sandbox.platform/name={sandbox},sandbox.platform/kind=sandbox"
            ).items
            # A Pod on a terminated machine is not a wedged runtime: fencing
            # releases it, and there is no node left to retire.
            pods = self._drop_pods_on_lost_nodes(list(pods), verdicts)
            if not pods or time.monotonic() >= deadline:
                return pods
            time.sleep(2)

    def _delete_previous_checkpoint(
        self,
        annotations: dict[str, str],
        current_key: str,
        current_snapshot: str | None,
    ) -> None:
        old_key = annotations.get(f"{LATEST_PREFIX}s3Key")
        old_version = annotations.get(f"{LATEST_PREFIX}s3VersionId")
        if old_key and old_key != current_key:
            kwargs: dict[str, str] = {"Bucket": self.settings.bucket, "Key": old_key}
            if old_version:
                kwargs["VersionId"] = old_version
            with suppress(Exception):
                self.s3.delete_object(**kwargs)
        old_snapshot = annotations.get(f"{LATEST_PREFIX}ebsSnapshotId")
        if old_snapshot and old_snapshot != current_snapshot and re.fullmatch(r"snap-[0-9a-f]+", old_snapshot):
            with suppress(Exception):
                self.ec2.delete_snapshot(SnapshotId=old_snapshot)
        with suppress(ValueError, TypeError):
            copies = json.loads(annotations.get(f"{LATEST_PREFIX}ebsSnapshotCopies", "{}"))
            for region, snapshot_id in copies.items():
                if re.fullmatch(r"[a-z]{2}-[a-z]+-\d", region) and re.fullmatch(r"snap-[0-9a-f]+", snapshot_id):
                    with suppress(Exception):
                        boto3.client("ec2", region_name=region).delete_snapshot(SnapshotId=snapshot_id)

    @staticmethod
    def _previous_snapshot_metadata(annotations: dict[str, str]) -> dict[str, str]:
        result: dict[str, str] = {}
        for key in ("ebsSnapshotId", "ebsSnapshotCopies"):
            value = annotations.get(f"{LATEST_PREFIX}{key}")
            if value:
                result[key] = value
        return result

    @staticmethod
    def _pod_capacity_released(pod: Any) -> bool:
        """True once the kubelet stops charging a pod's requests to its node."""

        status = getattr(pod, "status", None)
        if status is None:
            return False
        if status.phase in {"Succeeded", "Failed"}:
            return True
        if pod.metadata.deletion_timestamp is None:
            return False
        statuses = list(status.container_statuses or []) + list(
            status.init_container_statuses or []
        )
        if not statuses:
            return False
        return all(
            item.state is not None and item.state.terminated is not None
            for item in statuses
        )

    def _wait_pod_gone(self, namespace: str, sandbox: str, timeout: int = 180) -> None:
        # A deletion timestamp only marks the *start* of termination. The
        # kubelet keeps reserving the pod's requests until its containers have
        # actually stopped, and the upload helper is pinned with ``nodeName``,
        # so returning early loses kubelet admission (``OutOfmemory``) with no
        # scheduler retry. Wait for the capacity itself to come back.
        deadline = time.monotonic() + timeout
        verdicts: dict[str, bool] = {}
        while time.monotonic() < deadline:
            self._heartbeat()
            pods = self.core.list_namespaced_pod(namespace, label_selector=f"sandbox.platform/name={sandbox}").items
            pending = [pod for pod in pods if not self._pod_capacity_released(pod)]
            # A Pod on a terminated machine never reports stopped: no kubelet is
            # left to say so. Waiting it out sent a node-loss recovery to a cold
            # restart although a restorable checkpoint existed.
            if not self._drop_pods_on_lost_nodes(pending, verdicts):
                return
            time.sleep(1)
        raise TimeoutError("sandbox pod did not stop before checkpoint upload")

    def _node_lost(self, node_name: str) -> bool:
        """True only when the node's machine is confirmed gone.

        NotReady alone is not enough: a partitioned node may still be running
        the sandbox against its workspace, and fencing it would let two runtimes
        share one volume. EC2 is the authority on whether the instance exists.
        Any doubt, including an error asking, counts as not lost.
        """

        try:
            try:
                node = self.core.read_node(node_name)
            except Exception as exc:
                if getattr(exc, "status", None) == 404:
                    return True
                raise
            instance_id = (node.spec.provider_id or "").rsplit("/", 1)[-1]
            if not re.fullmatch(r"i-[0-9a-f]+", instance_id):
                return False
            try:
                reservations = self.ec2.describe_instances(InstanceIds=[instance_id])["Reservations"]
            except Exception as exc:
                if getattr(exc, "response", {}).get("Error", {}).get("Code") == "InvalidInstanceID.NotFound":
                    return True
                raise
            states = [item["State"]["Name"] for group in reservations for item in group["Instances"]]
            return bool(states) and all(state in LOST_INSTANCE_STATES for state in states)
        except Exception:
            LOGGER.warning("could not confirm whether a node is lost", exc_info=True, extra={"node": node_name})
            return False

    def _fence_lost_node(self, node_name: str) -> None:
        """Mark a node whose machine is gone out of service.

        Without it the attach/detach controller keeps the workspace volume on
        the dead node for its six-minute force-detach timeout, so the
        replacement Pod waits in ContainerCreating even after recovery has
        found it a new node.
        """

        try:
            node = self.core.read_node(node_name)
        except Exception as exc:
            if getattr(exc, "status", None) == 404:
                return
            raise
        taints = [self.api_client.sanitize_for_serialization(item) for item in (node.spec.taints or [])]
        if any(item.get("key") == OUT_OF_SERVICE_TAINT for item in taints):
            return
        taints.append({"key": OUT_OF_SERVICE_TAINT, "value": "nodeshutdown", "effect": "NoExecute"})
        self.core.patch_node(node_name, {"spec": {"taints": taints}})
        LOGGER.warning("fenced a terminated node out of service", extra={"node": node_name})

    def _drop_pods_on_lost_nodes(self, pods: list[Any], verdicts: dict[str, bool]) -> list[Any]:
        """Fence and force-delete Pods whose machine is gone; return the others."""

        remaining = []
        for pod in pods:
            node_name = getattr(getattr(pod, "spec", None), "node_name", None)
            if node_name and node_name not in verdicts:
                verdicts[node_name] = self._node_lost(node_name)
                if verdicts[node_name]:
                    try:
                        self._fence_lost_node(node_name)
                    except Exception:
                        LOGGER.warning("could not fence a lost node", exc_info=True, extra={"node": node_name})
            if node_name and verdicts[node_name]:
                with suppress(Exception):
                    self.core.delete_namespaced_pod(
                        pod.metadata.name, pod.metadata.namespace, grace_period_seconds=0
                    )
                continue
            remaining.append(pod)
        return remaining

    def _fence_lost_nodes(self) -> None:
        """Fence Karpenter nodes that went NotReady because their instance ended.

        Covers node loss with no request in flight, so the volume is free by the
        time node-loss recovery restores the sandbox elsewhere. EC2 is asked
        only about NotReady nodes.
        """

        try:
            nodes = self.core.list_node().items
        except Exception:
            LOGGER.warning("could not list nodes to fence lost ones", exc_info=True)
            return
        for node in nodes:
            if not (node.metadata.labels or {}).get("karpenter.sh/nodepool"):
                continue
            if any(taint.key == OUT_OF_SERVICE_TAINT for taint in node.spec.taints or []):
                continue
            ready = next((item for item in (node.status.conditions or []) if item.type == "Ready"), None)
            if ready is None or ready.status == "True":
                continue
            if self._node_lost(node.metadata.name):
                try:
                    self._fence_lost_node(node.metadata.name)
                except Exception:
                    LOGGER.warning("could not fence a lost node", exc_info=True, extra={"node": node.metadata.name})

    def _snapshot_workspace(
        self,
        deployment,
        namespace: str,
        sandbox: str,
        uid: str,
        *,
        wait: bool = True,
    ) -> dict[str, str]:
        claims = [volume.persistent_volume_claim.claim_name for volume in deployment.spec.template.spec.volumes or [] if volume.persistent_volume_claim]
        if not claims:
            return {}
        pvc = self.core.read_namespaced_persistent_volume_claim(claims[0], namespace)
        if not pvc.spec.volume_name:
            raise RuntimeError("workspace PVC is not bound")
        pv = self.core.read_persistent_volume(pvc.spec.volume_name)
        csi = getattr(pv.spec, "csi", None)
        in_tree = getattr(pv.spec, "aws_elastic_block_store", None)
        volume_id = getattr(csi, "volume_handle", None) or getattr(in_tree, "volume_id", None)
        if not volume_id or not re.fullmatch(r"vol-[0-9a-f]+", volume_id):
            raise RuntimeError("workspace is not backed by an EBS volume")
        response = self.ec2.create_snapshot(
            VolumeId=volume_id,
            Description=f"gVisor checkpoint {namespace}/{sandbox}/{uid}",
            TagSpecifications=[{"ResourceType": "snapshot", "Tags": [
                {"Key": "sandbox.gvisor.dev/namespace", "Value": namespace},
                {"Key": "sandbox.gvisor.dev/sandbox", "Value": sandbox},
                {"Key": "sandbox.gvisor.dev/checkpoint", "Value": uid},
            ]}],
        )
        snapshot_id = response["SnapshotId"]
        if not wait:
            return {"ebsSnapshotId": snapshot_id, "ebsSnapshotCopies": "{}"}
        # CopySnapshot requires a completed source. Waiting here also makes a
        # Completed custom resource mean that both process and disk artifacts
        # are durable, rather than merely accepted by EC2.
        self.ec2.get_waiter("snapshot_completed").wait(
            SnapshotIds=[snapshot_id], WaiterConfig={"Delay": 10, "MaxAttempts": 180}
        )
        copies: dict[str, str] = {}
        source_region = self.ec2.meta.region_name
        for region in self.settings.snapshot_copy_regions:
            if region == source_region:
                continue
            target = boto3.client("ec2", region_name=region)
            kwargs: dict[str, Any] = {
                "SourceRegion": source_region,
                "SourceSnapshotId": snapshot_id,
                "Description": f"Cross-region gVisor checkpoint {namespace}/{sandbox}/{uid}",
                "Encrypted": True,
            }
            if self.settings.snapshot_kms_key_id:
                kwargs["KmsKeyId"] = self.settings.snapshot_kms_key_id
            copy_id = target.copy_snapshot(**kwargs)["SnapshotId"]
            target.get_waiter("snapshot_completed").wait(
                SnapshotIds=[copy_id], WaiterConfig={"Delay": 15, "MaxAttempts": 240}
            )
            copies[region] = copy_id
        return {"ebsSnapshotId": snapshot_id, "ebsSnapshotCopies": json.dumps(copies, separators=(",", ":"))}

    def _cleanup_host_checkpoint(self, node: str, filename: str) -> None:
        # Cleanup is intentionally delegated to a short trusted helper. Failure
        # does not invalidate the durable S3 copy and is handled by node GC.
        with suppress(Exception):
            self._run_cleanup_helper(node, filename)

    def _run_cleanup_helper(self, node: str, filename: str) -> None:
        name = f"checkpoint-cleanup-{os.urandom(5).hex()}"
        pod = client.V1Pod(
            metadata=client.V1ObjectMeta(name=name, namespace=self.settings.helper_namespace),
            spec=client.V1PodSpec(
                restart_policy="Never", node_name=node, tolerations=[client.V1Toleration(operator="Exists")],
                containers=[client.V1Container(
                    name="helper", image=self.settings.image,
                    command=["python", "-m", "gvisor_checkpoint.helper", "delete", "--file", filename],
                    security_context=client.V1SecurityContext(privileged=True, run_as_user=0),
                    volume_mounts=[client.V1VolumeMount(name="checkpoint-host", mount_path="/checkpoint-host")],
                )],
                volumes=[client.V1Volume(name="checkpoint-host", host_path=client.V1HostPathVolumeSource(path="/var/lib/kubelet/checkpoints", type="Directory"))],
            ),
        )
        self.core.create_namespaced_pod(self.settings.helper_namespace, pod)
        try:
            self._wait_helper(name, 120)
        finally:
            self.core.delete_namespaced_pod(name, self.settings.helper_namespace, grace_period_seconds=0)

    def _release_lost_node_pin(self, deployment: Any) -> None:
        """Cold start a sandbox whose automatic recovery already failed.

        Stopping it instead left the sandbox down, with no error, until someone
        noticed. A cold start on the current workspace is one unpinned Pod, so
        it cannot loop: the cleared node annotation keeps _recover_missing_nodes
        away until _track_active_nodes records where the new Pod runs.
        """

        self.apps.patch_namespaced_deployment(
            deployment.metadata.name,
            deployment.metadata.namespace,
            {
                "metadata": {"annotations": {ACTIVE_NODE_ANNOTATION: None, RECOVERY_REQUEST_ANNOTATION: None}},
                "spec": {
                    "template": {
                        "metadata": {"annotations": {RESTORE_ANNOTATION: None}},
                        "spec": {"nodeName": None, "affinity": None},
                    }
                },
            },
        )
        LOGGER.warning(
            "automatic recovery failed for a sandbox on a deleted node; cold starting it",
            extra={"namespace": deployment.metadata.namespace, "sandbox": deployment.metadata.name},
        )

    def _running_elsewhere(self, deployment: Any, lost_node: str) -> bool:
        """True, after recording it, when the sandbox already runs on a live node.

        A Ready Pod is newer than any checkpoint, so restoring would rewind it.
        """

        namespace = deployment.metadata.namespace
        sandbox = deployment.metadata.name
        pods = self.core.list_namespaced_pod(
            namespace, label_selector=f"sandbox.platform/name={sandbox},sandbox.platform/kind=sandbox"
        ).items
        for pod in pods:
            if (
                pod.metadata.deletion_timestamp is None
                and pod.spec.node_name
                and pod.spec.node_name != lost_node
                and self._pod_ready_for_checkpoint(pod)
            ):
                self._set_active_node(namespace, sandbox, pod.spec.node_name)
                return True
        return False

    def _recover_missing_nodes(self) -> None:
        deployments = self.apps.list_deployment_for_all_namespaces(label_selector=f"{MANAGED_LABEL}=true,{KIND_LABEL}=sandbox").items
        for deployment in deployments:
            annotations = deployment.metadata.annotations or {}
            node = annotations.get(ACTIVE_NODE_ANNOTATION) or deployment.spec.template.spec.node_name
            if not node or not annotations.get(f"{LATEST_PREFIX}s3Key") or (deployment.spec.replicas or 0) != 1:
                continue
            try:
                self.core.read_node(node)
                continue
            except Exception as exc:
                if getattr(exc, "status", None) != 404:
                    continue
                if annotations.get(RECOVERY_REQUEST_ANNOTATION):
                    # A failed automatic recovery remains stopped for an
                    # explicit user/admin retry instead of creating an
                    # unbounded stream of GPU NodeClaims and restore requests.
                    # Success clears this guard in _set_active_node. The
                    # deployment is still pinned to the node that vanished, so
                    # release it here; otherwise the ReplicaSet recreates a pod
                    # against a deleted node forever and never schedules.
                    self._release_lost_node_pin(deployment)
                    continue
                if self._running_elsewhere(deployment, node):
                    continue
                recovery_token = hashlib.sha256(
                    f"{node}:{annotations[f'{LATEST_PREFIX}s3Key']}".encode()
                ).hexdigest()[:10]
                request_name = f"{deployment.metadata.name[:42]}-recovery-{recovery_token}"
                body = {
                    "apiVersion": f"{GROUP}/{VERSION}", "kind": "SandboxCheckpoint",
                    "metadata": {"name": request_name, "namespace": deployment.metadata.namespace},
                    "spec": {"sandbox": deployment.metadata.name, "operation": "restore", "reason": "source-node-lost"},
                }
                try:
                    self.custom.create_namespaced_custom_object(
                        GROUP, VERSION, deployment.metadata.namespace, PLURAL, body
                    )
                except Exception as create_exc:
                    if getattr(create_exc, "status", None) != 409:
                        raise
                self.apps.patch_namespaced_deployment(
                    deployment.metadata.name,
                    deployment.metadata.namespace,
                    {"metadata": {"annotations": {RECOVERY_REQUEST_ANNOTATION: request_name}}},
                )
                self.apps.patch_namespaced_deployment_scale(
                    deployment.metadata.name,
                    deployment.metadata.namespace,
                    {"spec": {"replicas": 0}},
                )

    def _track_active_nodes(self) -> None:
        deployments = self.apps.list_deployment_for_all_namespaces(
            label_selector=f"{MANAGED_LABEL}=true,{KIND_LABEL}=sandbox"
        ).items
        for deployment in deployments:
            if (deployment.spec.replicas or 0) != 1:
                continue
            namespace = deployment.metadata.namespace
            sandbox = deployment.metadata.name
            pods = self.core.list_namespaced_pod(
                namespace,
                label_selector=f"sandbox.platform/name={sandbox},sandbox.platform/kind=sandbox",
            ).items
            active = [pod for pod in pods if pod.metadata.deletion_timestamp is None and pod.spec.node_name]
            if len(active) != 1:
                continue
            node_name = active[0].spec.node_name
            try:
                self.core.read_node(node_name)
            except Exception:
                continue
            annotations = deployment.metadata.annotations or {}
            if annotations.get(ACTIVE_NODE_ANNOTATION) != node_name:
                self.apps.patch_namespaced_deployment(
                    sandbox,
                    namespace,
                    {"metadata": {"annotations": {ACTIVE_NODE_ANNOTATION: node_name}}},
                )

    def _gc_checkpoint_requests(self) -> None:
        cutoff = datetime.now(timezone.utc).timestamp() - self.settings.request_retention_seconds
        requests = self.custom.list_cluster_custom_object(GROUP, VERSION, PLURAL).get("items", [])
        for request in requests:
            status = request.get("status", {})
            if status.get("phase") not in TERMINAL_PHASES or not status.get("completedAt"):
                continue
            try:
                completed = datetime.fromisoformat(status["completedAt"]).timestamp()
            except (TypeError, ValueError):
                continue
            if completed < cutoff:
                self.custom.delete_namespaced_custom_object(
                    GROUP,
                    VERSION,
                    request["metadata"]["namespace"],
                    PLURAL,
                    request["metadata"]["name"],
                )

    def _set_status(self, request: dict[str, Any], phase: str, message: str, result: dict[str, Any] | None = None) -> None:
        status: dict[str, Any] = {"phase": phase, "message": message, "observedGeneration": request["metadata"].get("generation", 1)}
        if result is not None:
            status["result"] = result
        if phase in TERMINAL_PHASES:
            status["completedAt"] = datetime.now(timezone.utc).isoformat()
        self.custom.patch_namespaced_custom_object_status(
            GROUP, VERSION, request["metadata"]["namespace"], PLURAL, request["metadata"]["name"], {"status": status}
        )


def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    CheckpointController(ControllerConfig.from_env()).run()


if __name__ == "__main__":
    main()
