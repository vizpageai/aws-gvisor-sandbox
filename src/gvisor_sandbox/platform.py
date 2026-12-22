from __future__ import annotations

import ast
import base64
import builtins
import contextlib
import hashlib
import json
import logging
import re
import shlex
import time
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, fields, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, cast

from kubernetes.stream import stream
from kubernetes.utils.quantity import parse_quantity

from .types import (
    GPU,
    CommandResult,
    CommandStillRunning,
    ComputeResources,
    DatabaseProxy,
    EBSBlockStorage,
    EphemeralWorkspace,
    RunResult,
    RuntimeMode,
    S3ObjectStorage,
    SandboxSpec,
    SandboxStatus,
    SchedulingError,
    SecretEnvVar,
    SecurityProfile,
    TerminalStatus,
)

LOGGER = logging.getLogger(__name__)

MANAGED_LABEL = "sandbox.platform/managed"
NAME_LABEL = "sandbox.platform/name"
KIND_LABEL = "sandbox.platform/kind"
SPEC_ANNOTATION = "sandbox.platform/spec"
EXPIRES_ANNOTATION = "sandbox.platform/expires-at"
CHECKPOINT_GROUP = "sandbox.gvisor.dev"
CHECKPOINT_VERSION = "v1alpha1"
CHECKPOINT_PLURAL = "sandboxcheckpoints"
DEVELOPER_CAPABILITIES = ["CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "SETGID", "SETUID", "SETFCAP"]
TERMINAL_KEY_NAMES = {"Enter", "Tab", "Escape", "BSpace", "Up", "Down", "Left", "Right", "C-c", "C-d", "C-z"}
TMUX_SOCKET_NAME = "gvisor-mcp"
KARPENTER_PROTECTION_ANNOTATION = "karpenter.sh/do-not-disrupt"
CUDA_CHECKPOINT_PATH_ANNOTATION = "dev.gvisor.internal.checkpoint.cuda-checkpoint-path"
CUDA_CHECKPOINT_SEQUENTIAL_ANNOTATION = "dev.gvisor.internal.checkpoint.cuda-checkpoint-sequential"
CUDA_CHECKPOINT_MOUNT = "/opt/gvisor-checkpoint"
CUDA_CHECKPOINT_CONFIG_MAP = "gvisor-cuda-checkpoint-707fa7f54136"
CPU_FEATURES_ANNOTATION = "dev.gvisor.internal.cpufeatures"
PRESERVE_EXEC_PROCESSES_ANNOTATION = "dev.gvisor.internal.restore.preserve-exec-processes"
PROCESS_SUPERVISOR_ANNOTATION = "sandbox.platform/process-supervisor"
PROCESS_SUPERVISOR_DIGEST_ANNOTATION = "sandbox.platform/process-supervisor-sha256"
# Published supervisor versions are immutable because runsc validates the
# container command byte-for-byte during checkpoint restore.
PROCESS_SUPERVISOR_VERSION = "v3"
PROCESS_SUPERVISOR_ROOT = "/tmp/.gvisor-process-supervisor"
PUBLIC_APP_REPLICAS_LABEL = "gvisor-sandbox/public-app-replicas"
WARM_POOL_LABEL = "sandbox.platform/warm-pool"
WARM_POOL_KEY_LABEL = "sandbox.platform/warm-key"
NEUTRAL_POOL_LABEL = "sandbox.platform/neutral-pool"
CLAIMED_LABEL = "sandbox.platform/claimed"
WARM_CACHE_LABEL = "gvisor-warm-cache"
WARM_CACHE_NAMESPACE = "gvisor-warm-system"
PROCESS_SUPERVISOR_V1_SCRIPT = f"""
set -eu
root={PROCESS_SUPERVISOR_ROOT}
requests="$root/requests"
queue="$root/queue"
session_env="$root/session-env"
umask 077
mkdir -p "$requests"
rm -f "$queue"
mkfifo "$queue"
trap 'exit 0' TERM INT
case "${{SANDBOX_WARM_POOL_IDLE_SECONDS:-0}}" in
  ''|*[!0-9]*) exit 64 ;;
  0) ;;
  *)
    (sleep "$SANDBOX_WARM_POOL_IDLE_SECONDS"; [ -f "$root/activated" ] || kill "$$") &
    ;;
esac
while :; do
  request_id=''
  IFS= read -r request_id < "$queue" || continue
  case "$request_id" in
    ''|*[!a-f0-9]*) continue ;;
  esac
  request="$requests/$request_id"
  [ -f "$request/command" ] || continue
  (
    set +e
    if [ -f "$session_env" ]; then
      set -a
      . "$session_env"
      set +a
    fi
    sh "$request/command" > "$request/output.pending" 2>&1
    code=$?
    mv "$request/output.pending" "$request/output"
    printf '%s\n' "$code" > "$request/status.pending"
    mv "$request/status.pending" "$request/status"
  ) &
done
""".strip()
PROCESS_SUPERVISOR_V3_SCRIPT = f"""
set -eu
root={PROCESS_SUPERVISOR_ROOT}
requests="$root/requests"
queue="$root/queue"
session_env="$root/session-env"
umask 077
mkdir -p "$requests"
rm -f "$queue"
mkfifo "$queue"
trap 'exit 0' TERM INT
case "${{SANDBOX_WARM_POOL_IDLE_SECONDS:-0}}" in
  ''|*[!0-9]*) exit 64 ;;
  0) ;;
  *)
    (sleep "$SANDBOX_WARM_POOL_IDLE_SECONDS"; [ -f "$root/activated" ] || kill "$$") &
    ;;
esac
case "${{VIZPAGE_APP_START_COMMAND_B64:-}}" in
  '') ;;
  *)
    (
      workspace="${{SANDBOX_WORKSPACE:-/workspace}}"
      marker="$workspace/.vizpage-release-${{VIZPAGE_APP_RELEASE:-missing}}.ready"
      if [ -n "${{VIZPAGE_APP_RELEASE_PATH:-}}" ] && [ ! -f "$marker" ]; then
        archive="$root/app-release.tar.gz"
        url="${{SANDBOX_STORAGE_ENDPOINT%/}}/$VIZPAGE_APP_RELEASE_PATH"
        export archive url
        until (
          rm -f "$archive"
          if command -v python >/dev/null 2>&1; then
            python -c 'import os,shutil,urllib.request; r=urllib.request.Request(os.environ["url"],headers={{"Authorization":"Bearer "+os.environ["SANDBOX_STORAGE_TOKEN"]}}); f=urllib.request.urlopen(r,timeout=300); o=open(os.environ["archive"],"wb"); shutil.copyfileobj(f,o); o.close(); f.close()'
            python -c 'import hashlib,os,sys; p=os.environ["archive"]; expected=os.environ["VIZPAGE_APP_RELEASE_SHA256"]; actual=hashlib.sha256(open(p,"rb").read()).hexdigest(); sys.exit(0 if actual == expected else 1)'
          elif command -v node >/dev/null 2>&1; then
            node -e 'const fs=require("fs"),crypto=require("crypto"); fetch(process.env.url,{{headers:{{authorization:"Bearer "+process.env.SANDBOX_STORAGE_TOKEN}}}}).then(async r=>{{if(!r.ok)throw Error(`HTTP ${{r.status}}`); const b=Buffer.from(await r.arrayBuffer()); if(crypto.createHash("sha256").update(b).digest("hex")!==process.env.VIZPAGE_APP_RELEASE_SHA256)throw Error("release digest mismatch"); fs.writeFileSync(process.env.archive,b)}}).catch(e=>{{console.error(e);process.exit(1)}})'
          else
            echo 'production image needs python or node for secure release download' >&2
            exit 1
          fi
        ); do
          echo 'application release download failed; retrying' >&2
          sleep 2
        done
        tar -xzf "$archive" -C "$workspace"
        rm -f "$archive"
        if [ -f "$workspace/requirements.txt" ] && command -v python >/dev/null 2>&1; then
          deps="$workspace/.vizpage-deps"
          rm -rf "$deps"
          mkdir -p "$deps"
          python -m pip install --disable-pip-version-check --no-input --no-cache-dir \
            --target "$deps" -r "$workspace/requirements.txt"
        fi
        touch "$marker"
      fi
      while [ ! -f "$marker" ]; do sleep 0.1; done
      printf '%s' "$VIZPAGE_APP_START_COMMAND_B64" | base64 -d > "$root/app-start"
      chmod 0700 "$root/app-start"
      while [ -f "$marker" ]; do
        (
          cd "${{SANDBOX_WORKSPACE:-/workspace}}"
          workspace="${{SANDBOX_WORKSPACE:-/workspace}}"
          if [ -f "$workspace/.venv/bin/activate" ]; then
            . "$workspace/.venv/bin/activate"
          fi
          export PYTHONPATH="$workspace/.vizpage-deps:$workspace/.venv${{PYTHONPATH:+:$PYTHONPATH}}"
          sh "$root/app-start"
        ) >> "${{SANDBOX_WORKSPACE:-/workspace}}/.vizpage-app.log" 2>&1 &
        app_pid=$!
        printf '%s\n' "$app_pid" > "${{SANDBOX_WORKSPACE:-/workspace}}/.vizpage-app.pid"
        wait "$app_pid" || true
        [ -f "$marker" ] && sleep 2
      done
    ) &
    ;;
esac
while :; do
  request_id=''
  IFS= read -r request_id < "$queue" || continue
  case "$request_id" in
    ''|*[!a-f0-9]*) continue ;;
  esac
  request="$requests/$request_id"
  [ -f "$request/command" ] || continue
  (
    set +e
    if [ -f "$session_env" ]; then
      set -a
      . "$session_env"
      set +a
    fi
    sh "$request/command" > "$request/output.pending" 2>&1
    code=$?
    mv "$request/output.pending" "$request/output"
    printf '%s\n' "$code" > "$request/status.pending"
    mv "$request/status.pending" "$request/status"
  ) &
done
""".strip()
# v2 is immutable checkpoint ABI. v3 adds production-application dependency
# activation without changing the durable command protocol. Keep these exact
# removals covered by digest tests so an ordinary application change can never
# silently rewrite a published checkpoint supervisor again.
PROCESS_SUPERVISOR_V2_SCRIPT = PROCESS_SUPERVISOR_V3_SCRIPT.replace(
    """        if [ -f "$workspace/requirements.txt" ] && command -v python >/dev/null 2>&1; then
          deps="$workspace/.vizpage-deps"
          rm -rf "$deps"
          mkdir -p "$deps"
          python -m pip install --disable-pip-version-check --no-input --no-cache-dir             --target "$deps" -r "$workspace/requirements.txt"
        fi
""",
    "",
).replace(
    """          workspace="${SANDBOX_WORKSPACE:-/workspace}"
          if [ -f "$workspace/.venv/bin/activate" ]; then
            . "$workspace/.venv/bin/activate"
          fi
          export PYTHONPATH="$workspace/.vizpage-deps:$workspace/.venv${PYTHONPATH:+:$PYTHONPATH}"
""",
    "",
)
PROCESS_SUPERVISOR_SCRIPTS = {
    "v1": PROCESS_SUPERVISOR_V1_SCRIPT,
    "v2": PROCESS_SUPERVISOR_V2_SCRIPT,
    "v3": PROCESS_SUPERVISOR_V3_SCRIPT,
}
PROCESS_SUPERVISOR_SCRIPT = PROCESS_SUPERVISOR_SCRIPTS[PROCESS_SUPERVISOR_VERSION]
PROCESS_SUPERVISOR_SHA256 = hashlib.sha256(PROCESS_SUPERVISOR_SCRIPT.encode()).hexdigest()
# Common x86-64-v2/AVX2 features across the allowed current-generation AWS
# CPU and GPU shapes. Hiding host-specific extensions makes gVisor checkpoints
# portable between diversified Spot offerings.
PORTABLE_AMD64_CPU_FEATURES = ",".join(
    (
        "fpu",
        "vme",
        "de",
        "pse",
        "tsc",
        "msr",
        "pae",
        "mce",
        "cx8",
        "apic",
        "sep",
        "mtrr",
        "pge",
        "mca",
        "cmov",
        "pat",
        "pse36",
        "clflush",
        "mmx",
        "fxsr",
        "sse",
        "sse2",
        "syscall",
        "nx",
        "rdtscp",
        "lm",
        "pni",
        "cx16",
        "sse4_1",
        "sse4_2",
        "popcnt",
        "aes",
        "xsave",
        "avx",
        "f16c",
        "rdrand",
        "hypervisor",
        "lahf_lm",
        "abm",
        "fsgsbase",
        "bmi1",
        "avx2",
        "smep",
        "bmi2",
        "xsaveopt",
    )
)


class SandboxPlatform:
    """Kubernetes control plane for CPU/GPU sandboxes and agent jobs.

    Reusable sandboxes are Deployments that can be scaled between zero and one.
    Jobs use the Kubernetes Job controller and can run synchronously or remain
    detached for long-running work. EBS state is held in a PVC, while S3 access
    is exposed through environment metadata and the sandbox service account.
    """

    def __init__(
        self,
        *,
        namespace: str = "default",
        kube_context: str | None = None,
        cpu_node_selector: Mapping[str, str] | None = None,
        gpu_node_selector: Mapping[str, str] | None = None,
        service_account_name: str | None = None,
        checkpoint_restore_enabled: bool = False,
        checkpoint_helper_image: str | None = None,
        checkpoint_helper_config_map: str = CUDA_CHECKPOINT_CONFIG_MAP,
        warm_cache_namespace: str | None = WARM_CACHE_NAMESPACE,
        disposable_gpu_priority_class: str | None = None,
    ) -> None:
        self.namespace = namespace
        self.kube_context = kube_context
        self.cpu_node_selector = dict(cpu_node_selector or {"runtime.gvisor.dev/enabled": "true"})
        self.gpu_node_selector = dict(gpu_node_selector or {})
        self.service_account_name = service_account_name
        self.checkpoint_restore_enabled = checkpoint_restore_enabled
        self.checkpoint_helper_image = checkpoint_helper_image
        self.checkpoint_helper_config_map = checkpoint_helper_config_map
        self.warm_cache_namespace = warm_cache_namespace
        # Orders a tenant's disposable GPU Pod ahead of pending warm-pool refills
        # for the same scarce device. It must use preemptionPolicy Never: warm
        # Pods keep their priority once claimed, so a preempting class would
        # evict sandboxes that tenants are using.
        self.disposable_gpu_priority_class = disposable_gpu_priority_class
        self._core = None
        self._apps = None
        self._batch = None
        self._custom = None

    def create(
        self,
        name: str,
        spec: SandboxSpec | None = None,
        *,
        start: bool = True,
        wait: bool = True,
        timeout_seconds: int = 600,
    ) -> SandboxHandle:
        """Create a reusable sandbox and optionally wait for it to be ready."""

        spec = spec or SandboxSpec()
        name = self._validate_name(name)
        _, apps, _ = self._apis()
        self._validate_service_account(spec)
        if spec.ebs is not None:
            self._ensure_pvc(name, spec.ebs)

        disposable = spec.ephemeral_workspace is not None
        deployment = self._deployment(name, spec, replicas=0 if disposable else (1 if start else 0))
        try:
            apps.create_namespaced_deployment(namespace=self.namespace, body=deployment)
        except Exception as exc:
            if self._status_code(exc) == 409:
                raise ValueError(f"Sandbox {name!r} already exists") from exc
            raise
        if disposable and start:
            try:
                self._create_disposable_pod(name, spec)
            except Exception:
                apps.delete_namespaced_deployment(name, self.namespace)
                raise

        handle = SandboxHandle(self, name)
        if start and wait:
            self._wait_for_sandbox(name, timeout_seconds)
        return handle

    def create_replicated(
        self,
        name: str,
        spec: SandboxSpec,
        *,
        replicas: int = 1,
        wait: bool = True,
        timeout_seconds: int = 600,
    ) -> SandboxHandle:
        """Create a controller-owned set of identical disposable sandboxes.

        Replicated workloads must use node-local ephemeral workspaces. Durable
        EBS sandboxes retain their single-writer, single-replica semantics.
        """

        if spec.ephemeral_workspace is None or spec.ebs is not None:
            raise ValueError("replicated sandboxes require an ephemeral workspace and cannot use EBS")
        if not 1 <= replicas <= 20:
            raise ValueError("replicas must be between 1 and 20")
        name = self._validate_name(name)
        self._validate_service_account(spec)
        deployment = self._deployment(name, spec, replicas=replicas)
        try:
            self._apps_api().create_namespaced_deployment(namespace=self.namespace, body=deployment)
        except Exception as exc:
            if self._status_code(exc) == 409:
                raise ValueError(f"Sandbox {name!r} already exists") from exc
            raise
        if wait:
            try:
                self._wait_for_replicas(name, replicas, timeout_seconds)
            except Exception:
                # Creation is transactional from the caller's perspective. A
                # Deployment that never becomes ready must not remain behind
                # consuming tenant pod quota or being billed indefinitely.
                try:
                    self._apps_api().delete_namespaced_deployment(name, self.namespace)
                except Exception as cleanup_exc:
                    if self._status_code(cleanup_exc) != 404:
                        LOGGER.exception("failed to roll back replicated sandbox %s", name)
                raise
        return SandboxHandle(self, name)

    def scale_replicated(
        self,
        name: str,
        replicas: int,
        *,
        wait: bool = True,
        timeout_seconds: int = 600,
    ) -> None:
        """Scale a controller-owned ephemeral workload and optionally await availability."""

        if not 1 <= replicas <= 20:
            raise ValueError("replicas must be between 1 and 20")
        name = self._validate_name(name)
        spec = self.sandbox_spec(name)
        if spec.ephemeral_workspace is None or spec.ebs is not None:
            raise ValueError("only replicated ephemeral workloads can be scaled")
        if spec.labels.get("gvisor-sandbox/public-app-kind") == "deployment":
            spec = replace(spec, labels={**spec.labels, PUBLIC_APP_REPLICAS_LABEL: str(replicas)})
            self._apps_api().patch_namespaced_deployment(
                name,
                self.namespace,
                {
                    "metadata": {
                        "annotations": {
                            SPEC_ANNOTATION: json.dumps(self._spec_payload(spec), separators=(",", ":"))
                        }
                    },
                    "spec": {"replicas": replicas},
                },
            )
        else:
            self._scale(name, replicas)
        if wait:
            self._wait_for_replicas(name, replicas, timeout_seconds)

    def sandbox(self, name: str) -> SandboxHandle:
        """Connect to an existing named sandbox without changing it."""

        self._apps_api().read_namespaced_deployment(self._validate_name(name), self.namespace)
        return SandboxHandle(self, name)

    def disposable_pool_key(self, spec: SandboxSpec, *, tenant_neutral: bool = False) -> str:
        """Hash immutable Pod characteristics while excluding per-session state."""

        if spec.ephemeral_workspace is None:
            raise ValueError("only disposable sandboxes can use the warm pool")
        proxy = spec.database_proxy
        if tenant_neutral and proxy is not None:
            proxy = DatabaseProxy(image=proxy.image, dynamic=True)
        template = replace(
            spec,
            env={},
            labels={},
            database_proxy=proxy,
            ttl_seconds=None,
        )
        payload = json.dumps(self._spec_payload(template), sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(payload).hexdigest()[:20]

    def ensure_disposable_pool(
        self,
        spec: SandboxSpec,
        *,
        count: int = 1,
        idle_seconds: int = 900,
        tenant_neutral: bool = False,
    ) -> builtins.list[str]:
        """Maintain ready-or-starting pristine Pods for one exact tenant profile."""

        if spec.ephemeral_workspace is None:
            raise ValueError("warm pool entries require an ephemeral workspace")
        if not 0 <= count <= 10:
            raise ValueError("warm pool count must be between 0 and 10")
        if not 60 <= idle_seconds <= 3600:
            raise ValueError("warm pool idle timeout must be between 60 and 3600 seconds")
        key = self.disposable_pool_key(spec, tenant_neutral=tenant_neutral)
        selector = f"{WARM_POOL_LABEL}=true,{WARM_POOL_KEY_LABEL}={key}"
        core = self._core_api()
        pods = core.list_namespaced_pod(self.namespace, label_selector=selector).items
        active = [
            pod
            for pod in pods
            if pod.metadata.deletion_timestamp is None and pod.status.phase in {"Pending", "Running"}
        ]

        def delete_if_unchanged(pod: Any) -> None:
            """Delete only while the Pod is still the warm candidate we listed."""

            try:
                core.delete_namespaced_pod(
                    pod.metadata.name,
                    self.namespace,
                    body={
                        "gracePeriodSeconds": 0,
                        "preconditions": {
                            "resourceVersion": pod.metadata.resource_version,
                        },
                    },
                )
            except Exception as exc:
                # A concurrent claim changes resourceVersion. It owns the Pod now.
                if self._status_code(exc) != 409:
                    raise

        for pod in pods:
            if pod not in active and pod.metadata.deletion_timestamp is None:
                delete_if_unchanged(pod)

        # Multiple API replicas may reconcile the same pool. Retain a stable set
        # and remove old random-name surplus Pods left by earlier deployments.
        active.sort(
            key=lambda pod: (
                str(pod.metadata.creation_timestamp or ""),
                pod.metadata.name,
            )
        )
        for pod in active[count:]:
            delete_if_unchanged(pod)
        active = active[:count]
        created = [pod.metadata.name for pod in active]
        proxy = spec.database_proxy
        if tenant_neutral and proxy is not None:
            proxy = DatabaseProxy(image=proxy.image, dynamic=True)
        pool_spec = replace(
            spec,
            env={"SANDBOX_WARM_POOL_IDLE_SECONDS": str(idle_seconds)},
            labels=(
                {
                    "gvisor-sandbox/source": "neutral-warm-pool",
                    NEUTRAL_POOL_LABEL: "true",
                }
                if tenant_neutral
                else {
                    **spec.labels,
                    "gvisor-sandbox/source": "tenant-warm-pool",
                }
            ),
            database_proxy=proxy,
            ttl_seconds=None,
        )
        created_any = False
        for _ in range(max(0, count - len(active))):
            # A claimed Pod retains its original Kubernetes name, so warm names
            # must remain unique. Cross-replica races are converged below.
            slot = f"warm-{key[:8]}-{uuid.uuid4().hex[:8]}"
            pod = self._disposable_pod(slot, pool_spec, warm=True)
            pod.metadata.labels[KIND_LABEL] = "warm"
            pod.metadata.labels[WARM_POOL_LABEL] = "true"
            pod.metadata.labels[WARM_POOL_KEY_LABEL] = key
            core.create_namespaced_pod(self.namespace, pod)
            created.append(slot)

            created_any = True

        if created_any:
            # Every racing reconciler performs this linearizable re-list after
            # its own create. The last creator therefore observes all surplus
            # Pods, and every replica chooses the same stable retained set.
            current = core.list_namespaced_pod(self.namespace, label_selector=selector).items
            current_active = sorted(
                (
                    pod
                    for pod in current
                    if pod.metadata.deletion_timestamp is None and pod.status.phase in {"Pending", "Running"}
                ),
                key=lambda pod: (
                    str(pod.metadata.creation_timestamp or ""),
                    pod.metadata.name,
                ),
            )
            for pod in current_active[count:]:
                delete_if_unchanged(pod)
            if current_active:
                created = [pod.metadata.name for pod in current_active[:count]]
        return created

    def expire_idle_warm_pods(
        self,
        *,
        keep_keys: Collection[str],
        now: datetime | None = None,
    ) -> builtins.list[str]:
        """Delete tenant-neutral warm Pods of unseeded profiles once idle.

        Every claim or miss refills the pool for that exact profile, so each
        distinct request leaves a warm Pod behind - on g6f, a whole GPU node.
        Seeded profiles (``keep_keys``) stay warm by design. The in-Pod idle
        timer cannot enforce this: it signals a PID 1 blocked opening the
        supervisor FIFO, and the restarted open never lets the trap run.

        A Pod's idle budget is its own SANDBOX_WARM_POOL_IDLE_SECONDS, counted
        from creation; claimed Pods have already lost the warm label. Deletion
        is conditional on the listed resourceVersion, so a concurrent claim
        always wins.
        """

        now = now or datetime.now(timezone.utc)
        keep = set(keep_keys)
        core = self._core_api()
        pods = core.list_namespaced_pod(
            self.namespace,
            label_selector=f"{WARM_POOL_LABEL}=true,{NEUTRAL_POOL_LABEL}=true",
        ).items
        expired: builtins.list[str] = []
        for pod in pods:
            labels = pod.metadata.labels or {}
            if labels.get(WARM_POOL_KEY_LABEL) in keep or pod.metadata.deletion_timestamp is not None:
                continue
            terminal = (pod.status.phase if pod.status else None) in {"Succeeded", "Failed"}
            sandbox = next((c for c in pod.spec.containers or [] if c.name == "sandbox"), None)
            env = {item.name: item.value for item in (sandbox.env or [])} if sandbox else {}
            try:
                idle_seconds = int(env.get("SANDBOX_WARM_POOL_IDLE_SECONDS") or 0)
            except ValueError:
                idle_seconds = 0
            created = pod.metadata.creation_timestamp
            idle = idle_seconds > 0 and created is not None and now - created >= timedelta(seconds=idle_seconds)
            if not (terminal or idle):
                continue
            try:
                core.delete_namespaced_pod(
                    pod.metadata.name,
                    self.namespace,
                    body={
                        "gracePeriodSeconds": 0,
                        "preconditions": {"resourceVersion": pod.metadata.resource_version},
                    },
                )
            except Exception as exc:
                # 409: claimed since listing. 404: already gone.
                if self._status_code(exc) in {404, 409}:
                    continue
                raise
            expired.append(pod.metadata.name)
        return expired

    def disposable_pod_unschedulable(self, name: str, *, timeout_seconds: float = 5) -> bool:
        """Return True once the scheduler reports a disposable Pod cannot fit.

        False when it was placed, or when the scheduler has not decided within
        the timeout, so callers never free capacity a request did not need.
        """

        name = self._validate_name(name)
        deadline = time.monotonic() + timeout_seconds
        while True:
            pod = self._sandbox_pod(name, require=False)
            if pod is not None:
                if pod.spec.node_name:
                    return False
                for condition in (pod.status.conditions if pod.status else None) or []:
                    if (
                        condition.type == "PodScheduled"
                        and condition.status == "False"
                        and condition.reason == "Unschedulable"
                    ):
                        return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.25)

    def reclaim_idle_warm_capacity(self, spec: SandboxSpec) -> str | None:
        """Free the GPU held by one idle tenant-neutral warm Pod for ``spec``.

        A fractional GPU node exposes a single device, and an idle warm Pod holds
        it at the same priority as a tenant sandbox, so it is never preempted. A
        request whose profile had no ready warm match therefore could not use the
        existing node and made Karpenter launch another, usually on Spot - which,
        for g6f, has been reclaimed within minutes and taken the non-checkpointable
        instant sandbox with it. Deleting an idle warm Pod lets the request start
        on capacity that is already running; the pool refills in the background.

        Call it only after the tenant Pod exists and is unschedulable. The pool
        reconciler recreates the deleted warm Pod within seconds, so the tenant
        Pod must already be queued - under ``disposable_gpu_priority_class`` -
        to win the freed device over that refill and any older pending one.

        Compatibility is read from the warm Pod itself, not its Node: the Pod was
        scheduled under its nodeSelector, so a selector that includes the
        request's placement proves the Node satisfies it. This keeps the app's
        service account without cluster-wide Node access.

        Returns the freed node, or None when nothing compatible is idle.
        """

        if spec.gpu is None:
            return None
        core = self._core_api()
        pods = core.list_namespaced_pod(
            self.namespace,
            label_selector=f"{WARM_POOL_LABEL}=true,{NEUTRAL_POOL_LABEL}=true",
        ).items
        wanted = {
            "cpu": parse_quantity(spec.resources.cpu),
            "memory": parse_quantity(spec.resources.memory),
            spec.gpu.resource_name: parse_quantity(str(spec.gpu.count)),
        }
        placement = {**(spec.node_selector or {}), **(spec.gpu.node_selector or {})}
        candidates: list[tuple[str, Any]] = []
        for pod in pods:
            if pod.metadata.deletion_timestamp is not None or not self._pod_ready(pod) or not pod.spec.node_name:
                continue
            sandbox = next((c for c in pod.spec.containers or [] if c.name == "sandbox"), None)
            requests = (sandbox.resources.requests or {}) if sandbox and sandbox.resources else {}
            # The freed Pod must hold at least what the request needs, or the
            # request would still be unschedulable after it is gone.
            if any(parse_quantity(str(requests.get(resource, "0"))) < amount for resource, amount in wanted.items()):
                continue
            selector = pod.spec.node_selector or {}
            if any(selector.get(key) != value for key, value in placement.items()):
                continue
            candidates.append((str(pod.metadata.creation_timestamp), pod))
        # Oldest first: a Node that has held a warm Pod longest is the least
        # likely to be a Spot instance about to be reclaimed.
        for _, pod in sorted(candidates, key=lambda item: item[0]):
            try:
                core.delete_namespaced_pod(
                    pod.metadata.name,
                    self.namespace,
                    body={
                        "gracePeriodSeconds": 0,
                        "preconditions": {"resourceVersion": pod.metadata.resource_version},
                    },
                )
            except Exception as exc:
                # 409: a concurrent claim changed it and now owns it. 404: gone.
                if self._status_code(exc) in {404, 409}:
                    continue
                raise
            return pod.spec.node_name
        return None

    def claim_disposable(
        self,
        name: str,
        spec: SandboxSpec,
        *,
        tenant_neutral: bool = False,
    ) -> SandboxHandle | None:
        """Atomically claim and activate one ready tenant-local warm Pod."""

        name = self._validate_name(name)
        if spec.ephemeral_workspace is None:
            raise ValueError("only disposable sandboxes can claim a warm Pod")
        key = self.disposable_pool_key(spec, tenant_neutral=tenant_neutral)
        selector = f"{WARM_POOL_LABEL}=true,{WARM_POOL_KEY_LABEL}={key}"
        core = self._core_api()
        candidates = core.list_namespaced_pod(self.namespace, label_selector=selector).items
        candidates = sorted(
            (pod for pod in candidates if pod.metadata.deletion_timestamp is None and self._pod_ready(pod)),
            key=lambda pod: pod.metadata.creation_timestamp,
        )
        for pod in candidates:
            labels: dict[str, str | None] = {
                WARM_POOL_LABEL: None,
                WARM_POOL_KEY_LABEL: None,
                NEUTRAL_POOL_LABEL: None,
                CLAIMED_LABEL: "true",
                **self._labels(name, "sandbox", spec.labels),
            }
            try:
                core.patch_namespaced_pod(
                    pod.metadata.name,
                    self.namespace,
                    {
                        "metadata": {
                            "resourceVersion": pod.metadata.resource_version,
                            "labels": labels,
                        }
                    },
                )
            except Exception as exc:
                if self._status_code(exc) == 409:
                    continue
                raise
            try:
                if tenant_neutral and spec.database_proxy is not None:
                    self._activate_database_proxy(pod.metadata.name, spec.database_proxy)
                self._activate_disposable_pod(pod.metadata.name, spec.env)
                deployment = self._deployment(name, spec, replicas=0)
                self._apps_api().create_namespaced_deployment(self.namespace, deployment)
            except Exception:
                core.delete_namespaced_pod(pod.metadata.name, self.namespace, grace_period_seconds=0)
                raise
            return SandboxHandle(self, name)
        return None

    def _activate_database_proxy(self, pod_name: str, proxy: DatabaseProxy) -> None:
        """Load one tenant mTLS identity into a dormant sidecar after claim."""

        if not proxy.dynamic:
            raise ValueError("tenant-neutral claims require a dynamic database proxy")
        if not proxy.upstream_host or not proxy.tls_secret_name or not proxy.tls_secret_namespace:
            raise ValueError("dynamic database proxy activation requires a tenant TLS source")
        if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9.]*[a-z0-9])?", proxy.upstream_host):
            raise ValueError("database proxy upstream host is invalid")
        secret = self._core_api().read_namespaced_secret(proxy.tls_secret_name, proxy.tls_secret_namespace)
        encoded = dict(secret.data or {})
        required = {"ca.crt", "client.crt", "client.key"}
        if not required.issubset(encoded):
            raise RuntimeError("tenant database client identity is incomplete")
        ordered = [
            ("ca.crt", encoded["ca.crt"]),
            ("client.crt", encoded["client.crt"]),
            ("client.key", encoded["client.key"]),
            ("upstream-host", base64.b64encode(proxy.upstream_host.encode()).decode()),
            ("upstream-port", base64.b64encode(str(proxy.upstream_port).encode()).decode()),
        ]
        payload = "\n".join(value for _, value in ordered) + "\n"
        names = " ".join(shlex.quote(name) for name, _ in ordered)
        command = (
            "set -eu; umask 077; mkdir -p /run/database-proxy; "
            f"for name in {names}; do IFS= read -r value; "
            'printf \'%s\' "$value" | base64 -d > "/run/database-proxy/$name"; '
            "done; touch /run/database-proxy/ready"
        )
        # Secret bytes travel on the exec stdin channel. They never appear in
        # the command query string where Kubernetes audit logs could retain
        # them as request metadata.
        exec_api, exec_client = self._isolated_exec_api()
        websocket = None
        try:
            websocket = stream(
                exec_api.connect_get_namespaced_pod_exec,
                pod_name,
                self.namespace,
                container="database-sidecar",
                command=["/bin/sh", "-c", command],
                stderr=True,
                stdin=True,
                stdout=True,
                tty=False,
                _request_timeout=10,
                _preload_content=False,
            )
            websocket.write_stdin(payload)
            websocket.run_forever(timeout=10)
            return_code = websocket.returncode
            if isinstance(return_code, int) and return_code != 0:
                raise RuntimeError("database sidecar identity activation failed")
        finally:
            if websocket is not None:
                websocket.close()
            exec_client.close()

    def _activate_disposable_pod(self, pod_name: str, environment: Mapping[str, str]) -> None:
        for key in environment:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                raise ValueError(f"invalid environment variable name {key!r}")
        lines = [f"{key}={shlex.quote(value)}" for key, value in sorted(environment.items())]
        content = "\n".join(lines) + "\n"
        command = (
            f"set -eu; root={shlex.quote(PROCESS_SUPERVISOR_ROOT)}; "
            "umask 077; "
            f"printf '%s' {shlex.quote(content)} > \"$root/session-env.pending\"; "
            'mv "$root/session-env.pending" "$root/session-env"; '
            'touch "$root/activated"'
        )
        exec_api, exec_client = self._isolated_exec_api()
        try:
            stream(
                exec_api.connect_get_namespaced_pod_exec,
                pod_name,
                self.namespace,
                container="sandbox",
                command=["sh", "-c", command],
                stderr=True,
                stdin=False,
                stdout=True,
                tty=False,
                _request_timeout=10,
            )
        finally:
            exec_client.close()

    def update_env(
        self,
        name: str,
        values: Mapping[str, str],
        *,
        remove: Sequence[str] = (),
    ) -> SandboxHandle:
        """Update a reusable sandbox's durable environment and pod template."""

        name = self._validate_name(name)
        apps = self._apps_api()
        deployment = apps.read_namespaced_deployment(name, self.namespace)
        annotations = dict(deployment.metadata.annotations or {})
        spec = self._stored_spec(annotations)
        restart_disposable = spec.ephemeral_workspace is not None and self._sandbox_pod(name, require=False) is not None
        for key in remove:
            spec.env.pop(key, None)
        spec.env.update(values)
        annotations[SPEC_ANNOTATION] = json.dumps(self._spec_payload(spec), separators=(",", ":"))
        current_env = {
            item.name: item.value
            for item in (deployment.spec.template.spec.containers[0].env or [])
            if item.value is not None
        }
        for key in remove:
            current_env.pop(key, None)
        current_env.update(values)
        env_items = [{"name": key, "value": value} for key, value in sorted(current_env.items())]
        env_items.extend(self._secret_env_payload(spec.secret_env))
        body = {
            "metadata": {"annotations": annotations},
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "sandbox",
                                "env": env_items,
                            }
                        ]
                    }
                }
            },
        }
        apps.patch_namespaced_deployment(name, self.namespace, body)
        if restart_disposable:
            self.stop(name, wait=True)
            self.start(name, wait=False)
        return SandboxHandle(self, name)

    def update_runtime_policy(
        self,
        name: str,
        labels: Mapping[str, str],
        *,
        ttl_seconds: int | None,
    ) -> SandboxHandle:
        """Persist controller-owned labels and reset a stopped sandbox's run TTL.

        This deliberately patches only metadata. Checkpoint/restore annotations,
        live PVC substitutions, and controller-selected node placement therefore
        remain untouched.
        """

        name = self._validate_name(name)
        apps = self._apps_api()
        deployment = apps.read_namespaced_deployment(name, self.namespace)
        annotations = dict(deployment.metadata.annotations or {})
        spec = self._stored_spec(annotations)
        spec = replace(
            spec,
            labels={**spec.labels, **labels},
            ttl_seconds=ttl_seconds,
        )
        annotations_patch: dict[str, str | None] = {
            SPEC_ANNOTATION: json.dumps(self._spec_payload(spec), separators=(",", ":")),
            EXPIRES_ANNOTATION: None,
        }
        if ttl_seconds:
            expires = datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)
            annotations_patch[EXPIRES_ANNOTATION] = expires.isoformat()
        rendered_labels = self._labels(name, "sandbox", spec.labels)
        apps.patch_namespaced_deployment(
            name,
            self.namespace,
            {
                "metadata": {
                    "annotations": annotations_patch,
                    "labels": rendered_labels,
                },
                "spec": {
                    "template": {
                        "metadata": {
                            "annotations": {EXPIRES_ANNOTATION: annotations_patch[EXPIRES_ANNOTATION]},
                            "labels": rendered_labels,
                        }
                    }
                },
            },
        )
        return SandboxHandle(self, name)

    def update_node_selector(self, name: str, node_selector: Mapping[str, str]) -> SandboxHandle:
        """Persist controller-selected placement for the next sandbox Pod."""

        name = self._validate_name(name)
        apps = self._apps_api()
        deployment = apps.read_namespaced_deployment(name, self.namespace)
        annotations = dict(deployment.metadata.annotations or {})
        spec = self._stored_spec(annotations)
        spec = replace(spec, node_selector=dict(node_selector))
        annotations[SPEC_ANNOTATION] = json.dumps(self._spec_payload(spec), separators=(",", ":"))
        apps.patch_namespaced_deployment(
            name,
            self.namespace,
            {
                "metadata": {"annotations": annotations},
                "spec": {
                    "template": {
                        "spec": {"nodeSelector": self._node_selector(spec) or None}
                    }
                },
            },
        )
        return SandboxHandle(self, name)

    def update_secret_env(self, name: str, values: Mapping[str, SecretEnvVar]) -> SandboxHandle:
        """Attach durable Kubernetes Secret references without reading or copying their values."""

        name = self._validate_name(name)
        apps = self._apps_api()
        deployment = apps.read_namespaced_deployment(name, self.namespace)
        annotations = dict(deployment.metadata.annotations or {})
        spec = self._stored_spec(annotations)
        spec.secret_env.update(values)
        annotations[SPEC_ANNOTATION] = json.dumps(self._spec_payload(spec), separators=(",", ":"))
        literal_env = {
            item.name: item.value
            for item in (deployment.spec.template.spec.containers[0].env or [])
            if item.value is not None
        }
        env_items = [{"name": key, "value": value} for key, value in sorted(literal_env.items())]
        env_items.extend(self._secret_env_payload(spec.secret_env))
        apps.patch_namespaced_deployment(
            name,
            self.namespace,
            {
                "metadata": {"annotations": annotations},
                "spec": {"template": {"spec": {"containers": [{"name": "sandbox", "env": env_items}]}}},
            },
        )
        return SandboxHandle(self, name)

    def configure_database_proxy(
        self,
        name: str,
        proxy: DatabaseProxy,
        env: Mapping[str, str],
        *,
        legacy_secret_names: builtins.set[str] | None = None,
    ) -> SandboxHandle:
        """Atomically remove database passwords and install the mTLS sidecar path."""

        name = self._validate_name(name)
        apps = self._apps_api()
        blocked = legacy_secret_names or {
            "DATABASE_URL",
            "PGHOST",
            "PGPORT",
            "PGDATABASE",
            "PGUSER",
            "PGPASSWORD",
            "PGSSLMODE",
        }
        # A full replacement is intentional: strategic-merge patch can retain a
        # legacy valueFrom next to a new literal environment value. Deployment
        # status updates also advance resourceVersion, though, so re-read and
        # rebuild the complete object after bounded optimistic conflicts.
        for attempt in range(7):
            deployment = apps.read_namespaced_deployment(name, self.namespace)
            stored = self._stored_spec(dict(deployment.metadata.annotations or {}))
            updated_env = dict(stored.env)
            updated_env.update(env)
            updated_secrets = {key: value for key, value in stored.secret_env.items() if key not in blocked}
            spec = replace(
                stored,
                env=updated_env,
                secret_env=updated_secrets,
                database_proxy=proxy,
            )
            replicas = deployment.spec.replicas or 0
            if stored.labels.get("gvisor-sandbox/public-app-kind") == "deployment":
                desired = stored.labels.get(PUBLIC_APP_REPLICAS_LABEL)
                if desired is not None:
                    replicas = int(desired)
                    if not 1 <= replicas <= 20:
                        raise RuntimeError("stored public application replica count is invalid")
            rendered = self._deployment(name, spec, replicas=replicas)
            # Checkpoint and restore state is owned by the trusted controller and
            # lives outside SandboxSpec. Re-rendering a Deployment must not erase
            # that state, otherwise start_sandbox silently falls back to a cold
            # scale-up after a successful checkpoint. Preserve all existing
            # metadata while replacing only the durable platform spec annotation.
            rendered_annotations = dict(rendered.metadata.annotations or {})
            spec_annotation = rendered_annotations[SPEC_ANNOTATION]
            rendered_annotations.update(deployment.metadata.annotations or {})
            rendered_annotations[SPEC_ANNOTATION] = spec_annotation
            # The rendered command and its immutable identity are one unit.
            # Preserve checkpoint-controller metadata, but never overlay an old
            # supervisor identity onto a newly rendered command.
            for key in (PROCESS_SUPERVISOR_ANNOTATION, PROCESS_SUPERVISOR_DIGEST_ANNOTATION):
                rendered_annotations[key] = (rendered.metadata.annotations or {})[key]
            rendered.metadata.annotations = rendered_annotations

            # A restore in progress pins the replacement pod to the node where the
            # verified image was staged and passes its trusted host path through a
            # pod annotation. Database credential reconciliation must preserve both
            # fields or it can roll the sandbox into an ordinary cold pod.
            rendered_template_annotations = dict(rendered.spec.template.metadata.annotations or {})
            rendered_supervisor_annotations = {
                key: rendered_template_annotations[key]
                for key in (PROCESS_SUPERVISOR_ANNOTATION, PROCESS_SUPERVISOR_DIGEST_ANNOTATION)
            }
            rendered_template_annotations.update(deployment.spec.template.metadata.annotations or {})
            rendered_template_annotations.update(rendered_supervisor_annotations)
            rendered.spec.template.metadata.annotations = rendered_template_annotations
            rendered.spec.template.spec.node_name = deployment.spec.template.spec.node_name

            # Cross-AZ recovery can replace the workspace PVC while leaving the
            # durable SandboxSpec pointed at its original claim. Keep the live PVC
            # bindings by volume name so an unrelated database reconciliation
            # cannot roll a restored sandbox back to an unavailable AZ-local EBS
            # volume. Non-PVC volumes still come from the newly rendered spec.
            existing_pvc_volumes = {
                volume.name: volume
                for volume in (deployment.spec.template.spec.volumes or [])
                if volume.persistent_volume_claim is not None
            }
            rendered.spec.template.spec.volumes = [
                existing_pvc_volumes.get(volume.name, volume) if volume.persistent_volume_claim is not None else volume
                for volume in (rendered.spec.template.spec.volumes or [])
            ] or None
            rendered.metadata.resource_version = deployment.metadata.resource_version
            try:
                apps.replace_namespaced_deployment(name, self.namespace, rendered)
                return SandboxHandle(self, name)
            except Exception as exc:
                if self._status_code(exc) != 409 or attempt == 6:
                    raise
                time.sleep(min(0.02 * (2**attempt), 0.5))
        raise AssertionError("unreachable optimistic-concurrency retry state")

    def storage_consumers(
        self, pvc_name: str, *, exclude: str | None = None, active_only: bool = True
    ) -> builtins.list[str]:
        """Return active managed sandboxes whose pod templates mount a PVC."""

        consumers: builtins.list[str] = []
        deployments = self._apps_api().list_namespaced_deployment(
            self.namespace, label_selector=f"{MANAGED_LABEL}=true,{KIND_LABEL}=sandbox"
        )
        for deployment in deployments.items:
            if deployment.metadata.name == exclude or (active_only and (deployment.spec.replicas or 0) == 0):
                continue
            volumes = deployment.spec.template.spec.volumes or []
            if any(
                volume.persistent_volume_claim is not None and volume.persistent_volume_claim.claim_name == pvc_name
                for volume in volumes
            ):
                consumers.append(deployment.metadata.name)
        return consumers

    def list(self) -> list[SandboxStatus]:
        deployments = self._apps_api().list_namespaced_deployment(
            self.namespace,
            label_selector=f"{MANAGED_LABEL}=true,{KIND_LABEL}=sandbox",
        )
        return [self.status(item.metadata.name) for item in deployments.items]

    def status(self, name: str) -> SandboxStatus:
        name = self._validate_name(name)
        deployment = self._apps_api().read_namespaced_deployment(name, self.namespace)
        pod = self._sandbox_pod(name, require=False)
        stored_spec = self._stored_spec(deployment.metadata.annotations or {})
        stopped = pod is None if stored_spec.ephemeral_workspace is not None else (deployment.spec.replicas or 0) == 0
        return SandboxStatus(
            name=name,
            namespace=self.namespace,
            phase="Stopped" if stopped else (pod.status.phase if pod is not None else "Pending"),
            ready=False if pod is None else self._pod_ready(pod),
            node_name=None if pod is None else pod.spec.node_name,
            runtime_class_name=self._runtime_class(stored_spec),
            image=stored_spec.image,
            security_profile=SecurityProfile(stored_spec.security_profile),
            s3=stored_spec.s3,
            ebs=stored_spec.ebs,
            workspace_type=(
                "ephemeral"
                if stored_spec.ephemeral_workspace is not None
                else "ebs"
                if stored_spec.ebs is not None
                else None
            ),
            workspace_size_gib=(
                stored_spec.ephemeral_workspace.size_gib
                if stored_spec.ephemeral_workspace is not None
                else stored_spec.ebs.size_gib
                if stored_spec.ebs is not None
                else None
            ),
            gpu=stored_spec.gpu,
            stopped=stopped,
        )

    def startup_progress(self, name: str) -> tuple[str, int | None]:
        """Classify how far a sandbox has got towards ready, and for how long.

        Returns (stage, seconds since the Pod was created). Stages are coarse on
        purpose - they reach tenants and must not describe placement:
        ready, migrating, stopped, queued, waiting_for_capacity,
        starting_environment, starting, or error.
        """

        name = self._validate_name(name)
        pod = self._sandbox_pod(name, require=False)
        if (pod is None or not self._pod_ready(pod)) and self._checkpoint_in_progress(name):
            # A checkpoint or restore - including an automatic Spot migration -
            # stops the Deployment first. That is not a stopped sandbox: the
            # controller brings it back with its processes, so callers must wait
            # rather than start it themselves.
            return "migrating", None
        if pod is None:
            deployment = self._apps_api().read_namespaced_deployment(name, self.namespace)
            spec = self._stored_spec(deployment.metadata.annotations or {})
            if spec.ephemeral_workspace is not None or (deployment.spec.replicas or 0) == 0:
                return "stopped", None
            return "queued", None
        created = pod.metadata.creation_timestamp
        age = int((datetime.now(timezone.utc) - created).total_seconds()) if created is not None else None
        if self._pod_ready(pod):
            return "ready", age
        status = pod.status
        if status is not None and status.phase == "Failed":
            return "error", age
        if not pod.spec.node_name:
            return "waiting_for_capacity", age
        failing = {"ErrImagePull", "ImagePullBackOff", "CreateContainerError", "CreateContainerConfigError",
                   "CrashLoopBackOff", "InvalidImageName", "RunContainerError"}
        statuses = [*(status.init_container_statuses or []), *(status.container_statuses or [])] if status else []
        for container in statuses:
            waiting = container.state.waiting if container.state else None
            if waiting is not None and waiting.reason in failing:
                return "error", age
        # Disposable Pods never restart their containers, so a main container
        # that has already exited (an image without /bin/sh fails this way) can
        # never become ready while its sidecar keeps the Pod Running.
        if any(container.state and container.state.terminated for container in (status.container_statuses or [])):
            return "error", age
        if any(container.state and container.state.running for container in (status.container_statuses or [])):
            return "starting", age
        return "starting_environment", age

    def _checkpoint_in_progress(self, name: str) -> bool:
        try:
            items = self._custom_api().list_namespaced_custom_object(
                CHECKPOINT_GROUP, CHECKPOINT_VERSION, self.namespace, CHECKPOINT_PLURAL
            ).get("items", [])
        except Exception:
            # Stage reporting is best-effort; an unreadable request list must
            # not turn a status call into an error.
            return False
        return any(
            (item.get("spec") or {}).get("sandbox") == name
            and (item.get("status") or {}).get("phase", "Pending") in {"Pending", "Running"}
            for item in items
        )

    def sandbox_spec(self, name: str) -> SandboxSpec:
        deployment = self._apps_api().read_namespaced_deployment(self._validate_name(name), self.namespace)
        return self._stored_spec(deployment.metadata.annotations or {})

    def start(self, name: str, *, wait: bool = True, timeout_seconds: int = 600) -> SandboxStatus:
        name = self._validate_name(name)
        spec = self.sandbox_spec(name)
        if spec.labels.get("gvisor-sandbox/public-app-kind") == "deployment":
            raise ValueError("application replicas must be managed with the public application API")
        if spec.ephemeral_workspace is not None:
            if self._sandbox_pod(name, require=False) is None:
                self._create_disposable_pod(name, spec)
        else:
            self._scale(name, 1)
        if wait:
            self._wait_for_sandbox(name, timeout_seconds)
        return self.status(name)

    def stop(self, name: str, *, wait: bool = True, timeout_seconds: int = 300) -> SandboxStatus:
        name = self._validate_name(name)
        spec = self.sandbox_spec(name)
        if spec.labels.get("gvisor-sandbox/public-app-kind") == "deployment":
            raise ValueError("application replicas must be managed with the public application API")
        if spec.ephemeral_workspace is not None:
            pod = self._sandbox_pod(name, require=False)
            if pod is not None:
                self._core_api().delete_namespaced_pod(pod.metadata.name, self.namespace)
        else:
            self._scale(name, 0)
        if wait:
            deadline = time.monotonic() + timeout_seconds
            while time.monotonic() < deadline:
                if self._sandbox_pod(name, require=False) is None:
                    break
                time.sleep(1)
            else:
                raise TimeoutError(f"Sandbox {name} did not stop within {timeout_seconds}s")
        return self.status(name)

    def request_checkpoint(self, name: str, *, stop: bool = True) -> dict:
        """Request an asynchronous, controller-managed process checkpoint.

        The checkpoint controller owns node-proxy and host-path privileges; the
        caller receives only a namespaced custom resource and never a host path.
        """

        name = self._validate_name(name)
        self._apps_api().read_namespaced_deployment(name, self.namespace)
        request_name = f"{name}-{uuid.uuid4().hex[:10]}"
        body = {
            "apiVersion": f"{CHECKPOINT_GROUP}/{CHECKPOINT_VERSION}",
            "kind": "SandboxCheckpoint",
            "metadata": {"name": request_name, "namespace": self.namespace},
            "spec": {"sandbox": name, "operation": "checkpoint", "stopAfterCheckpoint": stop},
        }
        return self._custom_api().create_namespaced_custom_object(
            CHECKPOINT_GROUP, CHECKPOINT_VERSION, self.namespace, CHECKPOINT_PLURAL, body
        )

    def request_restore(self, name: str) -> dict:
        """Request restoration of the latest verified checkpoint for a sandbox."""

        name = self._validate_name(name)
        deployment = self._apps_api().read_namespaced_deployment(name, self.namespace)
        annotations = deployment.metadata.annotations or {}
        checkpoint_key = annotations.get("sandbox.gvisor.dev/checkpoint-s3Key", "")
        checkpoint_sha = annotations.get("sandbox.gvisor.dev/checkpoint-sha256", "")
        if not checkpoint_key or not re.fullmatch(r"[0-9a-f]{64}", checkpoint_sha):
            raise ValueError("sandbox has no verified checkpoint to restore")

        # All callers restoring the same checkpoint walk the same deterministic
        # request-name chain. A concurrent call therefore receives the existing
        # in-flight request instead of creating a competing restore. A terminal
        # request contributes its UID to the next link, allowing an explicit
        # retry without deleting audit history or needing broader RBAC.
        custom = self._custom_api()
        seed = f"{self.namespace}:{name}:{checkpoint_key}:{checkpoint_sha}"
        for _attempt in range(16):
            token = hashlib.sha256(seed.encode()).hexdigest()[:10]
            request_name = f"{name[:44].rstrip('-')}-restore-{token}"
            body = {
                "apiVersion": f"{CHECKPOINT_GROUP}/{CHECKPOINT_VERSION}",
                "kind": "SandboxCheckpoint",
                "metadata": {"name": request_name, "namespace": self.namespace},
                "spec": {"sandbox": name, "operation": "restore"},
            }
            try:
                return custom.create_namespaced_custom_object(
                    CHECKPOINT_GROUP,
                    CHECKPOINT_VERSION,
                    self.namespace,
                    CHECKPOINT_PLURAL,
                    body,
                )
            except Exception as exc:
                if self._status_code(exc) != 409:
                    raise
            existing = custom.get_namespaced_custom_object(
                CHECKPOINT_GROUP,
                CHECKPOINT_VERSION,
                self.namespace,
                CHECKPOINT_PLURAL,
                request_name,
            )
            spec = existing.get("spec", {})
            if spec.get("sandbox") != name or spec.get("operation") != "restore":
                raise RuntimeError("deterministic restore request name collision")
            if existing.get("status", {}).get("phase", "Pending") not in {"Completed", "Failed"}:
                return existing
            uid = existing.get("metadata", {}).get("uid")
            if not uid:
                raise RuntimeError("terminal restore request has no UID")
            seed = f"{seed}:{uid}"
        raise RuntimeError("too many restore attempts exist for this checkpoint")

    def checkpoint_status(self, request_name: str) -> dict:
        """Read one tenant-scoped checkpoint request."""

        return self._custom_api().get_namespaced_custom_object(
            CHECKPOINT_GROUP,
            CHECKPOINT_VERSION,
            self.namespace,
            CHECKPOINT_PLURAL,
            self._validate_name(request_name),
        )

    def latest_checkpoint(self, name: str) -> dict[str, str] | None:
        """Return controller-owned checkpoint metadata, if one exists."""

        deployment = self._apps_api().read_namespaced_deployment(self._validate_name(name), self.namespace)
        prefix = "sandbox.gvisor.dev/checkpoint-"
        values = {
            key.removeprefix(prefix): value
            for key, value in (deployment.metadata.annotations or {}).items()
            if key.startswith(prefix)
        }
        return values or None

    def delete(self, name: str, *, delete_storage: bool = False) -> None:
        name = self._validate_name(name)
        apps = self._apps_api()
        annotations: dict[str, str] = {}
        try:
            deployment = apps.read_namespaced_deployment(name, self.namespace)
            annotations = deployment.metadata.annotations or {}
            spec = self._stored_spec(annotations)
            if spec.ephemeral_workspace is not None:
                pod = self._sandbox_pod(name, require=False)
                if pod is not None:
                    self._core_api().delete_namespaced_pod(pod.metadata.name, self.namespace, grace_period_seconds=0)
            apps.delete_namespaced_deployment(name, self.namespace)
        except Exception as exc:
            if self._status_code(exc) != 404:
                raise

        if delete_storage:
            storage_spec = self._stored_spec(annotations) if annotations else None
            pvc_name = (
                self._pvc_name(name, storage_spec.ebs) if storage_spec and storage_spec.ebs else f"{name}-workspace"
            )
            try:
                self._core_api().delete_namespaced_persistent_volume_claim(pvc_name, self.namespace)
            except Exception as exc:
                if self._status_code(exc) != 404:
                    raise

    def submit_python(
        self,
        code: str,
        *,
        name: str | None = None,
        spec: SandboxSpec | None = None,
        wait: bool = True,
        timeout_seconds: int = 3600,
        ttl_seconds_after_finished: int | None = None,
    ) -> JobHandle | RunResult:
        encoded = base64.b64encode(code.encode("utf-8")).decode("ascii")
        command = [
            "python",
            "-c",
            f"import base64; exec(compile(base64.b64decode('{encoded}'), '<sandbox-job>', 'exec'))",
        ]
        return self.submit_command(
            command,
            name=name,
            spec=spec,
            wait=wait,
            timeout_seconds=timeout_seconds,
            ttl_seconds_after_finished=ttl_seconds_after_finished,
        )

    def submit_command(
        self,
        command: Sequence[str],
        *,
        name: str | None = None,
        spec: SandboxSpec | None = None,
        wait: bool = True,
        timeout_seconds: int = 3600,
        ttl_seconds_after_finished: int | None = None,
    ) -> JobHandle | RunResult:
        spec = spec or SandboxSpec()
        name = self._validate_name(name or f"sandbox-job-{uuid.uuid4().hex[:10]}")
        self._validate_service_account(spec)
        if spec.ebs is not None:
            self._ensure_pvc(name, spec.ebs)
        job = self._job(
            name,
            spec,
            list(command),
            ttl_seconds_after_finished,
            active_deadline_seconds=timeout_seconds,
        )
        try:
            self._batch_api().create_namespaced_job(self.namespace, job)
        except Exception as exc:
            if self._status_code(exc) == 409:
                raise ValueError(f"Job {name!r} already exists") from exc
            raise
        handle = JobHandle(self, name)
        return handle.wait(timeout_seconds=timeout_seconds) if wait else handle

    def job(self, name: str) -> JobHandle:
        self._batch_api().read_namespaced_job(self._validate_name(name), self.namespace)
        return JobHandle(self, name)

    def list_jobs(self) -> builtins.list[str]:
        jobs = self._batch_api().list_namespaced_job(
            self.namespace,
            label_selector=f"{MANAGED_LABEL}=true,{KIND_LABEL}=job",
        )
        return [item.metadata.name for item in jobs.items]

    def cleanup_expired(self, *, delete_storage: bool = False) -> builtins.list[str]:
        """Delete platform resources whose configured wall-clock TTL elapsed."""

        now = datetime.now(timezone.utc)
        removed: builtins.list[str] = []
        deployments = self._apps_api().list_namespaced_deployment(
            self.namespace, label_selector=f"{MANAGED_LABEL}=true,{KIND_LABEL}=sandbox"
        )
        for item in deployments.items:
            if self._is_expired(item.metadata.annotations or {}, now):
                self.delete(item.metadata.name, delete_storage=delete_storage)
                removed.append(item.metadata.name)

        jobs = self._batch_api().list_namespaced_job(
            self.namespace, label_selector=f"{MANAGED_LABEL}=true,{KIND_LABEL}=job"
        )
        for item in jobs.items:
            if self._is_expired(item.metadata.annotations or {}, now):
                JobHandle(self, item.metadata.name).delete(delete_storage=delete_storage)
                removed.append(item.metadata.name)
        return removed

    def _deployment(self, name: str, spec: SandboxSpec, *, replicas: int):
        from kubernetes import client

        labels = self._labels(name, "sandbox", spec.labels)
        annotations = self._annotations(spec)
        if self.checkpoint_restore_enabled and spec.ephemeral_workspace is None:
            annotations[KARPENTER_PROTECTION_ANNOTATION] = "true"
            annotations[CPU_FEATURES_ANNOTATION] = PORTABLE_AMD64_CPU_FEATURES
            # Managed terminals and background commands are detached from the
            # original containerd exec caller. The patched runtime can safely
            # retain those processes and rebuild their control-plane entries
            # when the sandbox is restored.
            annotations[PRESERVE_EXEC_PROCESSES_ANNOTATION] = "true"
        # Durable commands must be forked by PID 1. Kubernetes/containerd exec
        # sessions depend on host-side callers and cannot be resumed reliably
        # from a gVisor checkpoint after those callers disappear.
        annotations[PROCESS_SUPERVISOR_ANNOTATION] = PROCESS_SUPERVISOR_VERSION
        annotations[PROCESS_SUPERVISOR_DIGEST_ANNOTATION] = PROCESS_SUPERVISOR_SHA256
        if self.checkpoint_restore_enabled and spec.gpu is not None and spec.ephemeral_workspace is None:
            if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9.]*[a-z0-9])?", self.checkpoint_helper_config_map):
                raise ValueError("GPU checkpointing requires a valid immutable helper ConfigMap name")
            annotations[CUDA_CHECKPOINT_PATH_ANNOTATION] = f"{CUDA_CHECKPOINT_MOUNT}/cuda-checkpoint"
            # Serialize cuda-checkpoint operations. This is a little slower for
            # workloads with several CUDA processes, but avoids concurrent GPU
            # state copies exhausting host memory and is required by NVIDIA's
            # CUDA IPC/job checkpoint flow.
            annotations[CUDA_CHECKPOINT_SEQUENTIAL_ANNOTATION] = "true"
        template = client.V1PodTemplateSpec(
            metadata=client.V1ObjectMeta(labels=labels, annotations=annotations),
            spec=self._pod_spec(name, spec, restart_policy="Always"),
        )
        return client.V1Deployment(
            api_version="apps/v1",
            kind="Deployment",
            metadata=client.V1ObjectMeta(name=name, namespace=self.namespace, labels=labels, annotations=annotations),
            spec=client.V1DeploymentSpec(
                replicas=replicas,
                selector=client.V1LabelSelector(match_labels={NAME_LABEL: name, KIND_LABEL: "sandbox"}),
                strategy=client.V1DeploymentStrategy(type="Recreate"),
                template=template,
            ),
        )

    def _disposable_pod(self, name: str, spec: SandboxSpec, *, warm: bool = False):
        """Render one ownerless Pod that Kubernetes will never recreate."""

        from kubernetes import client

        deployment = self._deployment(name, spec, replicas=0)
        template = deployment.spec.template
        pod_spec = self._pod_spec(name, spec, restart_policy="Never")
        if spec.gpu is not None and not warm and self.disposable_gpu_priority_class:
            pod_spec.priority_class_name = self.disposable_gpu_priority_class
        return client.V1Pod(
            api_version="v1",
            kind="Pod",
            metadata=client.V1ObjectMeta(
                name=name,
                namespace=self.namespace,
                labels=template.metadata.labels,
                annotations=template.metadata.annotations,
            ),
            spec=pod_spec,
        )

    def _create_disposable_pod(self, name: str, spec: SandboxSpec, *, timeout_seconds: int = 30) -> None:
        """Create one fixed-name Pod, waiting out a preceding Pod's deletion."""

        deadline = time.monotonic() + timeout_seconds
        while True:
            try:
                self._core_api().create_namespaced_pod(self.namespace, self._disposable_pod(name, spec))
                return
            except Exception as exc:
                if self._status_code(exc) != 409:
                    raise
                existing = self._sandbox_pod(name, require=False)
                if existing is not None:
                    # A concurrent idempotent start already created it.
                    return
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Previous disposable Pod {name!r} did not finish deleting") from exc
                time.sleep(0.1)

    def _job(
        self,
        name: str,
        spec: SandboxSpec,
        command: builtins.list[str],
        ttl_seconds_after_finished: int | None,
        *,
        active_deadline_seconds: int,
    ):
        from kubernetes import client

        labels = self._labels(name, "job", spec.labels)
        annotations = self._annotations(spec)
        return client.V1Job(
            api_version="batch/v1",
            kind="Job",
            metadata=client.V1ObjectMeta(name=name, namespace=self.namespace, labels=labels, annotations=annotations),
            spec=client.V1JobSpec(
                active_deadline_seconds=active_deadline_seconds,
                backoff_limit=0,
                ttl_seconds_after_finished=ttl_seconds_after_finished,
                template=client.V1PodTemplateSpec(
                    metadata=client.V1ObjectMeta(labels=labels, annotations=annotations),
                    spec=self._pod_spec(name, spec, command=command, restart_policy="Never"),
                ),
            ),
        )

    def _pod_spec(
        self,
        name: str,
        spec: SandboxSpec,
        *,
        command: builtins.list[str] | None = None,
        restart_policy: str = "Never",
    ):
        from kubernetes import client

        env = dict(spec.env)
        if spec.s3 is not None:
            env.setdefault("SANDBOX_S3_BUCKET", spec.s3.bucket)
            env.setdefault("SANDBOX_S3_PREFIX", spec.s3.prefix)
            env.setdefault("SANDBOX_S3_URI", spec.s3.uri)
            if spec.s3.region:
                env.setdefault("AWS_REGION", spec.s3.region)
                env.setdefault("AWS_DEFAULT_REGION", spec.s3.region)
        if spec.ebs is not None:
            env.setdefault("SANDBOX_WORKSPACE", spec.ebs.mount_path)
        if spec.ephemeral_workspace is not None:
            env.setdefault("SANDBOX_WORKSPACE", spec.ephemeral_workspace.mount_path)

        # Requests and limits must stay identical: a Guaranteed pod's
        # oom_score_adj is a constant, so a checkpoint stays restorable on a
        # node whose memory capacity differs from where it was taken.
        requests = {"cpu": spec.resources.cpu, "memory": spec.resources.memory}
        limits: dict[str, str] = dict(requests)
        if spec.resources.burst_cpu:
            limits["cpu"] = spec.resources.burst_cpu
        if spec.resources.burst_memory:
            limits["memory"] = spec.resources.burst_memory
        if spec.resources.ephemeral_storage:
            requests["ephemeral-storage"] = spec.resources.ephemeral_storage
            limits["ephemeral-storage"] = spec.resources.ephemeral_storage
        if spec.gpu is not None:
            requests[spec.gpu.resource_name] = str(spec.gpu.count)
            limits[spec.gpu.resource_name] = str(spec.gpu.count)
            env.setdefault("SANDBOX_GPU_TYPE", spec.gpu.type)

        readiness_probe = None
        if env.get("VIZPAGE_APP_HEALTH_PORT"):
            try:
                health_port = int(env["VIZPAGE_APP_HEALTH_PORT"])
            except ValueError as exc:
                raise ValueError("application health port must be an integer") from exc
            if not 1 <= health_port <= 65535:
                raise ValueError("application health port must be valid")
            health_path = env.get("VIZPAGE_APP_HEALTH_PATH", "/")
            if not health_path.startswith("/"):
                raise ValueError("application health path must be absolute")
            readiness_probe = client.V1Probe(
                http_get=client.V1HTTPGetAction(path=health_path, port=health_port, scheme="HTTP"),
                initial_delay_seconds=1,
                period_seconds=2,
                timeout_seconds=2,
                failure_threshold=15,
            )

        tolerations = None
        if spec.gpu is not None:
            tolerations = [
                client.V1Toleration(
                    key="nvidia.com/gpu",
                    operator="Exists",
                    effect="NoSchedule",
                )
            ]

        mounts = []
        volumes = []
        init_containers = None
        if spec.ebs is not None:
            mounts.append(client.V1VolumeMount(name="workspace", mount_path=spec.ebs.mount_path))
            volumes.append(
                client.V1Volume(
                    name="workspace",
                    persistent_volume_claim=client.V1PersistentVolumeClaimVolumeSource(
                        claim_name=self._pvc_name(name, spec.ebs)
                    ),
                )
            )
        if spec.ephemeral_workspace is not None:
            workspace = spec.ephemeral_workspace
            mounts.append(client.V1VolumeMount(name="workspace", mount_path=workspace.mount_path))
            volumes.append(
                client.V1Volume(
                    name="workspace",
                    empty_dir=client.V1EmptyDirVolumeSource(size_limit=f"{workspace.size_gib}Gi"),
                )
            )

        if self.checkpoint_restore_enabled and spec.gpu is not None and spec.ephemeral_workspace is None:
            mounts.append(
                client.V1VolumeMount(
                    name="gvisor-checkpoint-tools",
                    mount_path=CUDA_CHECKPOINT_MOUNT,
                    read_only=True,
                )
            )
            volumes.append(
                client.V1Volume(
                    name="gvisor-checkpoint-tools",
                    config_map=client.V1ConfigMapVolumeSource(
                        name=self.checkpoint_helper_config_map,
                        default_mode=0o555,
                        items=[
                            client.V1KeyToPath(
                                key="cuda-checkpoint",
                                path="cuda-checkpoint",
                                mode=0o555,
                            )
                        ],
                    ),
                )
            )

        container = client.V1Container(
            name="sandbox",
            image=spec.image,
            command=command or ["sh", "-c", PROCESS_SUPERVISOR_SCRIPT],
            env=[
                *[client.V1EnvVar(name=key, value=value) for key, value in sorted(env.items())],
                *[
                    client.V1EnvVar(
                        name=name,
                        value_from=client.V1EnvVarSource(
                            secret_key_ref=client.V1SecretKeySelector(
                                name=reference.secret_name,
                                key=reference.key,
                                optional=reference.optional,
                            )
                        ),
                    )
                    for name, reference in sorted(spec.secret_env.items())
                ],
            ],
            resources=client.V1ResourceRequirements(requests=requests, limits=limits or None),
            readiness_probe=readiness_probe,
            volume_mounts=mounts or None,
            working_dir=spec.working_dir
            or (spec.ebs.mount_path if spec.ebs else None)
            or (spec.ephemeral_workspace.mount_path if spec.ephemeral_workspace else None),
            security_context=client.V1SecurityContext(
                allow_privilege_escalation=False,
                capabilities=client.V1Capabilities(
                    drop=["ALL"],
                    add=DEVELOPER_CAPABILITIES if spec.security_profile == SecurityProfile.DEVELOPER else None,
                ),
            ),
        )
        containers = [container]
        if spec.database_proxy is not None:
            proxy = spec.database_proxy
            proxy_mount = "/var/run/gvisor-database-tls"
            if proxy.dynamic:
                proxy_mount = "/run/database-proxy"
                volumes.append(
                    client.V1Volume(
                        name="database-proxy-runtime",
                        empty_dir=client.V1EmptyDirVolumeSource(medium="Memory", size_limit="1Mi"),
                    )
                )
                proxy_command = ["/bin/sh", "-c"]
                proxy_args = [
                    'set -eu; root=/run/database-proxy; mkdir -p "$root"; '
                    'while [ ! -f "$root/ready" ]; do sleep 0.05; done; '
                    'host=$(cat "$root/upstream-host"); port=$(cat "$root/upstream-port"); '
                    "exec /usr/bin/socat TCP4-LISTEN:5432,bind=127.0.0.1,fork,reuseaddr "
                    "OPENSSL:${host}:${port},verify=1,cafile=$root/ca.crt,cert=$root/client.crt,"
                    "key=$root/client.key,snihost=${host},cn=${host},min-version=TLS1.3"
                ]
                proxy_volume_mounts = [
                    client.V1VolumeMount(
                        name="database-proxy-runtime",
                        mount_path=proxy_mount,
                    )
                ]
            else:
                volumes.append(
                    client.V1Volume(
                        name="database-proxy-tls",
                        secret=client.V1SecretVolumeSource(
                            secret_name=proxy.tls_secret_name,
                            # This volume is mounted only in the sidecar's mount namespace.
                            # World-readable mode lets the fixed non-root UID read it without
                            # changing the sandbox container's filesystem group.
                            default_mode=0o444,
                        ),
                    )
                )
                proxy_command = ["/usr/bin/socat"]
                proxy_args = [
                    "TCP4-LISTEN:5432,bind=127.0.0.1,fork,reuseaddr",
                    (
                        f"OPENSSL:{proxy.upstream_host}:{proxy.upstream_port},verify=1,"
                        f"cafile={proxy_mount}/ca.crt,cert={proxy_mount}/client.crt,"
                        f"key={proxy_mount}/client.key,snihost={proxy.upstream_host},"
                        f"cn={proxy.upstream_host},min-version=TLS1.3"
                    ),
                ]
                proxy_volume_mounts = [
                    client.V1VolumeMount(
                        name="database-proxy-tls",
                        mount_path=proxy_mount,
                        read_only=True,
                    )
                ]
            containers.append(
                client.V1Container(
                    name="database-sidecar",
                    image=proxy.image,
                    command=proxy_command,
                    args=proxy_args,
                    # Identical to the requests: one Burstable container would
                    # put the whole pod in the Burstable QoS class and make the
                    # sandbox's oom_score_adj node-dependent again.
                    resources=client.V1ResourceRequirements(
                        requests={"cpu": "100m", "memory": "128Mi"},
                        limits={"cpu": "100m", "memory": "128Mi"},
                    ),
                    volume_mounts=proxy_volume_mounts,
                    security_context=client.V1SecurityContext(
                        allow_privilege_escalation=False,
                        capabilities=client.V1Capabilities(drop=["ALL"]),
                        read_only_root_filesystem=True,
                        run_as_non_root=True,
                        run_as_user=65532,
                        run_as_group=65532,
                    ),
                )
            )
        pod_affinity = None
        if spec.gpu is None and self.warm_cache_namespace:
            pod_affinity = client.V1PodAffinity(
                preferred_during_scheduling_ignored_during_execution=[
                    client.V1WeightedPodAffinityTerm(
                        weight=100,
                        pod_affinity_term=client.V1PodAffinityTerm(
                            label_selector=client.V1LabelSelector(match_labels={"app": WARM_CACHE_LABEL}),
                            namespaces=[self.warm_cache_namespace],
                            topology_key="kubernetes.io/hostname",
                        ),
                    )
                ]
            )
        pod_anti_affinity = None
        topology_spread_constraints = None
        if spec.labels.get("gvisor-sandbox/public-app-kind") == "deployment":
            app_selector = client.V1LabelSelector(match_labels={NAME_LABEL: name, KIND_LABEL: "sandbox"})
            pod_anti_affinity = client.V1PodAntiAffinity(
                preferred_during_scheduling_ignored_during_execution=[
                    client.V1WeightedPodAffinityTerm(
                        weight=100,
                        pod_affinity_term=client.V1PodAffinityTerm(
                            label_selector=app_selector,
                            topology_key="kubernetes.io/hostname",
                        ),
                    )
                ]
            )
            topology_spread_constraints = [
                client.V1TopologySpreadConstraint(
                    max_skew=1,
                    topology_key="topology.kubernetes.io/zone",
                    when_unsatisfiable="ScheduleAnyway",
                    label_selector=app_selector,
                )
            ]
        affinity = (
            client.V1Affinity(pod_affinity=pod_affinity, pod_anti_affinity=pod_anti_affinity)
            if pod_affinity is not None or pod_anti_affinity is not None
            else None
        )
        return client.V1PodSpec(
            automount_service_account_token=False,
            enable_service_links=False,
            restart_policy=restart_policy,
            runtime_class_name=self._runtime_class(spec),
            node_selector=self._node_selector(spec) or None,
            service_account_name=self._service_account(spec),
            containers=containers,
            init_containers=init_containers,
            affinity=affinity,
            topology_spread_constraints=topology_spread_constraints,
            tolerations=tolerations,
            volumes=volumes or None,
            security_context=client.V1PodSecurityContext(
                fs_group=65532,
                fs_group_change_policy="OnRootMismatch",
                seccomp_profile=client.V1SeccompProfile(type="RuntimeDefault"),
            ),
            termination_grace_period_seconds=10,
        )

    def _ensure_pvc(self, name: str, storage: EBSBlockStorage) -> None:
        from kubernetes import client

        pvc_name = self._pvc_name(name, storage)
        pvc = client.V1PersistentVolumeClaim(
            api_version="v1",
            kind="PersistentVolumeClaim",
            metadata=client.V1ObjectMeta(
                name=pvc_name,
                namespace=self.namespace,
                labels={MANAGED_LABEL: "true", NAME_LABEL: name, KIND_LABEL: "storage"},
            ),
            spec=client.V1PersistentVolumeClaimSpec(
                access_modes=[storage.access_mode],
                storage_class_name=storage.storage_class_name,
                resources=client.V1VolumeResourceRequirements(requests={"storage": f"{storage.size_gib}Gi"}),
            ),
        )
        try:
            self._core_api().create_namespaced_persistent_volume_claim(self.namespace, pvc)
        except Exception as exc:
            if self._status_code(exc) != 409:
                raise

    def _validate_service_account(self, spec: SandboxSpec) -> None:
        service_account = self._service_account(spec)
        if service_account is None:
            return
        try:
            self._core_api().read_namespaced_service_account(service_account, self.namespace)
        except Exception as exc:
            if self._status_code(exc) == 404:
                raise ValueError(
                    f"Service account {self.namespace}/{service_account} does not exist. "
                    "Create it (and attach IRSA for S3), or select an existing account with --service-account."
                ) from exc
            raise

    def _service_account(self, spec: SandboxSpec) -> str | None:
        return spec.service_account_name or self.service_account_name or ("gvisor-sandbox" if spec.s3 else None)

    def _wait_for_sandbox(self, name: str, timeout_seconds: int) -> None:
        deadline = time.monotonic() + timeout_seconds
        selector = f"{NAME_LABEL}={name},{KIND_LABEL}=sandbox"

        # A one-second polling loop was visible in the interactive startup path:
        # an already-ready gVisor pod could sit idle until the next poll. Watch the
        # pod stream instead. This also replaces one list request per second per
        # concurrent create with a single API-server watch connection.
        pod = self._sandbox_pod(name, require=False)
        if pod is not None and self._pod_ready(pod):
            return
        watcher = None
        try:
            from kubernetes import watch

            watcher = watch.Watch()
            remaining = max(1, int(deadline - time.monotonic()))
            for event in watcher.stream(
                self._core_api().list_namespaced_pod,
                namespace=self.namespace,
                label_selector=selector,
                timeout_seconds=remaining,
            ):
                pod = event.get("object") if isinstance(event, dict) else None
                if pod is not None and pod.metadata.deletion_timestamp is None and self._pod_ready(pod):
                    return
                if time.monotonic() >= deadline:
                    break
        except Exception:
            # A watch can be closed during API-server rotation or an idle proxy
            # timeout. Finish with a bounded low-frequency fallback instead of
            # failing an otherwise healthy sandbox creation.
            pass
        finally:
            if watcher is not None:
                watcher.stop()

        while time.monotonic() < deadline:
            pod = self._sandbox_pod(name, require=False)
            if pod is not None and self._pod_ready(pod):
                return
            time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))

        pod = self._sandbox_pod(name, require=False)
        if pod is not None and self._pod_ready(pod):
            return
        message = f"Sandbox {name} did not become ready within {timeout_seconds}s"
        last_error = None
        if pod is not None:
            last_error = self._scheduling_error(pod.metadata.name)
        if last_error:
            raise SchedulingError(f"{message}; last scheduling error: {last_error}")
        raise TimeoutError(message)

    def _wait_for_replicas(self, name: str, replicas: int, timeout_seconds: int) -> None:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            deployment = self._apps_api().read_namespaced_deployment(name, self.namespace)
            status = deployment.status
            if (
                (status.observed_generation or 0) >= (deployment.metadata.generation or 0)
                and (status.replicas or 0) == replicas
                and (status.updated_replicas or 0) >= replicas
                and (status.available_replicas or 0) >= replicas
                and (status.unavailable_replicas or 0) == 0
            ):
                return
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
        raise TimeoutError(f"Sandbox {name} did not reach {replicas} available replica(s) within {timeout_seconds}s")

    def _scale(self, name: str, replicas: int) -> None:
        self._apps_api().patch_namespaced_deployment_scale(
            self._validate_name(name), self.namespace, {"spec": {"replicas": replicas}}
        )

    def _sandbox_pod(self, name: str, *, require: bool):
        pods = (
            self._core_api()
            .list_namespaced_pod(self.namespace, label_selector=f"{NAME_LABEL}={name},{KIND_LABEL}=sandbox")
            .items
        )
        active = [pod for pod in pods if pod.metadata.deletion_timestamp is None]
        pod = active[0] if active else None
        if pod is None and require:
            raise RuntimeError(f"Sandbox {name!r} is stopped or has no active pod")
        return pod

    def _ready_sandbox_pod(self, name: str, timeout_seconds: int):
        """Wait through scheduling or Spot recovery before starting new work.

        This wait happens before command dispatch. Commands that were already
        running are never replayed automatically because doing so could repeat
        non-idempotent side effects.
        """

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            pod = self._sandbox_pod(name, require=False)
            if pod is not None and self._pod_ready(pod):
                return pod
            deployment = self._apps_api().read_namespaced_deployment(name, self.namespace)
            stored_spec = self._stored_spec(deployment.metadata.annotations or {})
            if stored_spec.ephemeral_workspace is None and (deployment.spec.replicas or 0) == 0:
                raise RuntimeError(f"Sandbox {name!r} is stopped")
            time.sleep(1)
        raise TimeoutError(f"Sandbox {name!r} did not become ready before command dispatch")

    def _job_pod(self, name: str, *, require: bool = True):
        pods = self._core_api().list_namespaced_pod(self.namespace, label_selector=f"job-name={name}").items
        pod = pods[0] if pods else None
        if pod is None and require:
            raise RuntimeError(f"Job {name!r} has no pod yet")
        return pod

    def _scheduling_error(self, pod_name: str) -> str | None:
        try:
            events = self._core_api().list_namespaced_event(
                self.namespace,
                field_selector=f"involvedObject.name={pod_name},involvedObject.kind=Pod",
            )
        except Exception:
            return None
        messages = [event.message for event in events.items if event.reason == "FailedScheduling" and event.message]
        return messages[-1] if messages else None

    def _node_selector(self, spec: SandboxSpec) -> dict[str, str]:
        selector: dict[str, str] = {}
        if self._runtime_class(spec) == "gvisor":
            selector.update(self.cpu_node_selector)
        if spec.gpu is not None:
            selector.update(self.gpu_node_selector)
            selector.update(spec.gpu.node_selector)
        selector.update(spec.node_selector)
        return selector

    @staticmethod
    def _runtime_class(spec: SandboxSpec) -> str | None:
        if spec.runtime == RuntimeMode.AUTO:
            return "gvisor-nvproxy" if spec.gpu is not None else "gvisor"
        if spec.runtime == RuntimeMode.GVISOR:
            return "gvisor"
        if spec.runtime == RuntimeMode.GVISOR_NVPROXY:
            return "gvisor-nvproxy"
        return None

    def _annotations(self, spec: SandboxSpec) -> dict[str, str]:
        annotations = {SPEC_ANNOTATION: json.dumps(self._spec_payload(spec), separators=(",", ":"))}
        if spec.ttl_seconds:
            expires = datetime.now(timezone.utc) + timedelta(seconds=spec.ttl_seconds)
            annotations[EXPIRES_ANNOTATION] = expires.isoformat()
        return annotations

    @staticmethod
    def _labels(name: str, kind: str, extra: Mapping[str, str]) -> dict[str, str]:
        labels = dict(extra)
        labels.update({MANAGED_LABEL: "true", NAME_LABEL: name, KIND_LABEL: kind, "app": "sandbox-platform"})
        return labels

    @staticmethod
    def _spec_payload(spec: SandboxSpec) -> dict:
        payload = asdict(spec)
        payload["runtime"] = RuntimeMode(spec.runtime).value
        payload["security_profile"] = SecurityProfile(spec.security_profile).value
        return payload

    @staticmethod
    def _secret_env_payload(secret_env: Mapping[str, SecretEnvVar]) -> builtins.list[dict]:
        return [
            {
                "name": name,
                "valueFrom": {
                    "secretKeyRef": {
                        "name": reference.secret_name,
                        "key": reference.key,
                        "optional": reference.optional,
                    }
                },
            }
            for name, reference in sorted(secret_env.items())
        ]

    @staticmethod
    def _stored_spec(annotations: Mapping[str, str]) -> SandboxSpec:
        raw = json.loads(annotations[SPEC_ANNOTATION])
        # Sandboxes created before sandboxes became Guaranteed QoS persisted
        # cpu_limit and memory_limit. Those fields no longer exist, so drop any
        # key the dataclass does not define instead of failing to read an
        # existing sandbox. Burst ceilings deliberately use different names
        # (burst_cpu, burst_memory) so those legacy values are never revived.
        stored_resources = raw.pop("resources")
        known = {field.name for field in fields(ComputeResources)}
        raw["resources"] = ComputeResources(**{key: value for key, value in stored_resources.items() if key in known})
        if raw.get("gpu"):
            raw["gpu"] = GPU(**raw["gpu"])
        if raw.get("s3"):
            raw["s3"] = S3ObjectStorage(**raw["s3"])
        if raw.get("ebs"):
            raw["ebs"] = EBSBlockStorage(**raw["ebs"])
        if raw.get("ephemeral_workspace"):
            raw["ephemeral_workspace"] = EphemeralWorkspace(**raw["ephemeral_workspace"])
        if raw.get("database_proxy"):
            raw["database_proxy"] = DatabaseProxy(**raw["database_proxy"])
        raw["secret_env"] = {name: SecretEnvVar(**reference) for name, reference in raw.get("secret_env", {}).items()}
        return SandboxSpec(**raw)

    @staticmethod
    def _pvc_name(name: str, storage: EBSBlockStorage) -> str:
        return storage.pvc_name or f"{name}-workspace"

    @staticmethod
    def _pod_ready(pod) -> bool:
        return pod.status.phase == "Running" and any(
            condition.type == "Ready" and condition.status == "True" for condition in (pod.status.conditions or [])
        )

    @staticmethod
    def _exit_code(pod) -> int | None:
        for status in pod.status.container_statuses or []:
            terminated = status.state.terminated if status.state else None
            if terminated is not None:
                return terminated.exit_code
        return None

    @staticmethod
    def _normalize_text(value) -> str:
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
        text = str(value)
        if text.startswith(("b'", 'b"')):
            try:
                parsed = ast.literal_eval(text)
            except (SyntaxError, ValueError):
                return text
            if isinstance(parsed, bytes):
                return parsed.decode("utf-8", errors="replace")
        return text

    @staticmethod
    def _is_expired(annotations: Mapping[str, str], now: datetime) -> bool:
        raw = annotations.get(EXPIRES_ANNOTATION)
        return bool(raw and datetime.fromisoformat(raw) <= now)

    @staticmethod
    def _validate_name(name: str) -> str:
        normalized = name.strip().lower()
        if len(normalized) > 63 or not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?", normalized):
            raise ValueError("Names must be valid Kubernetes DNS labels (lowercase letters, numbers, and hyphens)")
        return normalized

    @staticmethod
    def _status_code(exc: Exception) -> int | None:
        return getattr(exc, "status", None)

    def _apis(self):
        if self._core is None:
            from kubernetes import client, config
            from kubernetes.config.config_exception import ConfigException

            try:
                config.load_incluster_config()
            except ConfigException:
                config.load_kube_config(context=self.kube_context)
            self._core = client.CoreV1Api()
            self._apps = client.AppsV1Api()
            self._batch = client.BatchV1Api()
        return self._core, self._apps, self._batch

    def _core_api(self):
        return self._apis()[0]

    def _isolated_exec_api(self):
        """Create a CoreV1Api whose request method is safe for one exec stream.

        kubernetes.stream.stream temporarily replaces ``api_client.request``.
        Reusing the platform's shared client therefore corrupts concurrent
        ordinary API calls (for example status while a long render is running).
        """
        from kubernetes import client

        api_client = client.ApiClient(configuration=self._core_api().api_client.configuration)
        return client.CoreV1Api(api_client), api_client

    def _apps_api(self):
        return self._apis()[1]

    def _batch_api(self):
        return self._apis()[2]

    def _custom_api(self):
        self._apis()
        if self._custom is None:
            from kubernetes import client

            self._custom = client.CustomObjectsApi()
        return self._custom


class SandboxHandle:
    """Agent-friendly connection to one reusable sandbox."""

    def __init__(self, platform: SandboxPlatform, name: str) -> None:
        self.platform = platform
        self.name = name

    def status(self) -> SandboxStatus:
        return self.platform.status(self.name)

    def start(self, *, wait: bool = True, timeout_seconds: int = 600) -> SandboxStatus:
        return self.platform.start(self.name, wait=wait, timeout_seconds=timeout_seconds)

    def stop(self, *, wait: bool = True, timeout_seconds: int = 300) -> SandboxStatus:
        return self.platform.stop(self.name, wait=wait, timeout_seconds=timeout_seconds)

    def delete(self, *, delete_storage: bool = False) -> None:
        self.platform.delete(self.name, delete_storage=delete_storage)

    def exec(self, command: Sequence[str], *, timeout_seconds: int = 300) -> str:
        pod = self.platform._ready_sandbox_pod(self.name, timeout_seconds)
        return self._exec_in_pod(pod, command, timeout_seconds=timeout_seconds)

    def _exec_in_pod(self, pod: object, command: Sequence[str], *, timeout_seconds: int) -> str:
        exec_api, exec_client = self.platform._isolated_exec_api()
        try:
            return stream(
                exec_api.connect_get_namespaced_pod_exec,
                cast(Any, pod).metadata.name,
                self.platform.namespace,
                container="sandbox",
                command=list(command),
                stderr=True,
                stdin=False,
                stdout=True,
                tty=False,
                _request_timeout=timeout_seconds,
            )
        finally:
            exec_client.close()

    def run(self, command: Sequence[str], *, timeout_seconds: int = 300) -> CommandResult:
        marker = f"__SANDBOX_EXIT_{uuid.uuid4().hex}__"
        shell_command = shlex.join(list(command))
        pod = self.platform._ready_sandbox_pod(self.name, timeout_seconds)
        annotations = pod.metadata.annotations or {}
        request_id: str | None = None
        if annotations.get(PROCESS_SUPERVISOR_ANNOTATION) in PROCESS_SUPERVISOR_SCRIPTS:
            request_id = uuid.uuid4().hex
            request = f"{PROCESS_SUPERVISOR_ROOT}/requests/{request_id}"
            client = (
                "set -eu; umask 077; "
                f'request={shlex.quote(request)}; mkdir -- "$request"; '
                f"printf '%s\\n' {shlex.quote(shell_command)} > \"$request/command\"; "
                f"printf '%s\\n' {shlex.quote(request_id)} > "
                f"{shlex.quote(PROCESS_SUPERVISOR_ROOT + '/queue')}; "
                'while [ ! -f "$request/status" ]; do sleep 0.05; done; '
                'cat "$request/output"; code=$(cat "$request/status"); '
                f"printf '\\n{marker}%s\\n' \"$code\""
            )
            try:
                output = self._exec_in_pod(
                    pod,
                    ["sh", "-c", client],
                    timeout_seconds=timeout_seconds,
                )
            except Exception as exec_error:
                # A Kubernetes exec WebSocket can expire while PID 1's
                # supervisor intentionally keeps the child alive. Recover the
                # durable result when it raced the timeout, otherwise return a
                # pollable request instead of inviting callers to replay work.
                try:
                    result = self.command_result(request_id, timeout_seconds=min(timeout_seconds, 30))
                except Exception:
                    raise exec_error from None
                if result is None:
                    raise CommandStillRunning(request_id) from exec_error
                return result
        else:
            # Compatibility for sandboxes created before the supervisor rollout.
            output = self._exec_in_pod(
                pod,
                ["sh", "-c", f"{shell_command}; code=$?; printf '\\n{marker}%s\\n' \"$code\""],
                timeout_seconds=timeout_seconds,
            )
        before, separator, after = output.rpartition(marker)
        if not separator:
            if request_id is None:
                raise RuntimeError("Sandbox command ended without an exit-code marker")
            result = self.command_result(request_id, timeout_seconds=min(timeout_seconds, 30))
            if result is None:
                raise CommandStillRunning(request_id)
            return result
        result = CommandResult(output=before.rstrip("\r\n"), exit_code=int(after.strip()))
        if annotations.get(PROCESS_SUPERVISOR_ANNOTATION) in PROCESS_SUPERVISOR_SCRIPTS:
            # Result delivery must not fail merely because best-effort cleanup
            # lost its short Kubernetes exec connection.
            with contextlib.suppress(Exception):
                self._exec_in_pod(
                    pod,
                    ["sh", "-c", f"rm -rf -- {shlex.quote(request)}"],
                    timeout_seconds=min(timeout_seconds, 30),
                )
        return result

    def command_result(self, request_id: str, *, timeout_seconds: int = 30) -> CommandResult | None:
        """Return a completed supervised command, or None while it runs."""
        if not re.fullmatch(r"[a-f0-9]{32}", request_id):
            raise ValueError("request_id must be the 32-character identifier returned by run")
        pod = self.platform._ready_sandbox_pod(self.name, timeout_seconds)
        request = f"{PROCESS_SUPERVISOR_ROOT}/requests/{request_id}"
        marker = f"__SANDBOX_RESULT_{uuid.uuid4().hex}__"
        pending = f"__SANDBOX_PENDING_{uuid.uuid4().hex}__"
        missing = f"__SANDBOX_MISSING_{uuid.uuid4().hex}__"
        client = (
            "set -eu; "
            f"request={shlex.quote(request)}; "
            'if [ -f "$request/status" ]; then '
            'cat "$request/output"; code=$(cat "$request/status"); '
            f"printf '\\n{marker}%s\\n' \"$code\"; "
            'elif [ -d "$request" ]; then '
            f"printf '%s\\n' {shlex.quote(pending)}; "
            f"else printf '%s\\n' {shlex.quote(missing)}; fi"
        )
        output = self._exec_in_pod(pod, ["sh", "-c", client], timeout_seconds=timeout_seconds)
        if pending in output:
            return None
        if missing in output:
            raise RuntimeError("sandbox command result is no longer available")
        before, separator, after = output.rpartition(marker)
        if not separator:
            raise RuntimeError("sandbox command result did not include an exit-code marker")
        return CommandResult(output=before.rstrip("\r\n"), exit_code=int(after.strip()))

    def run_python(self, code: str, *, timeout_seconds: int = 300) -> CommandResult:
        encoded = base64.b64encode(code.encode("utf-8")).decode("ascii")
        return self.run(
            ["python", "-c", f"import base64; exec(compile(base64.b64decode('{encoded}'), '<agent>', 'exec'))"],
            timeout_seconds=timeout_seconds,
        )

    @staticmethod
    def _terminal_name(terminal: str) -> str:
        normalized = terminal.strip().lower()
        if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,28}[a-z0-9])?", normalized):
            raise ValueError("terminal must be 1-30 lowercase letters, numbers, or hyphens")
        return f"gvs-{normalized}"

    @staticmethod
    def _terminal_status(output: str) -> TerminalStatus:
        fields = output.rstrip("\r\n").split("|", 4)
        if len(fields) != 5:
            raise RuntimeError(f"unexpected tmux status output: {output!r}")
        name, created, command, columns, rows = fields
        return TerminalStatus(
            terminal=name.removeprefix("gvs-"),
            created_at=int(created),
            current_command=command,
            columns=int(columns),
            rows=int(rows),
        )

    @staticmethod
    def _tmux(*arguments: str) -> list[str]:
        return ["tmux", "-L", TMUX_SOCKET_NAME, *arguments]

    def list_terminals(self, *, timeout_seconds: int = 30) -> list[TerminalStatus]:
        result = self.run(
            self._tmux(
                "list-sessions",
                "-F",
                "#{session_name}|#{session_created}|#{pane_current_command}|#{window_width}|#{window_height}",
            ),
            timeout_seconds=timeout_seconds,
        )
        if not result.ok:
            empty_server_messages = (
                "no server running",
                "no sessions",
                "error connecting",
                "no such file or directory",
            )
            if any(message in result.output.lower() for message in empty_server_messages):
                return []
            raise RuntimeError(result.output)
        return [self._terminal_status(line) for line in result.output.splitlines() if line.startswith("gvs-")]

    def terminal_status(self, terminal: str, *, timeout_seconds: int = 30) -> TerminalStatus:
        name = self._terminal_name(terminal)
        result = self.run(
            self._tmux(
                "display-message",
                "-p",
                "-t",
                name,
                "#{session_name}|#{session_created}|#{pane_current_command}|#{window_width}|#{window_height}",
            ),
            timeout_seconds=timeout_seconds,
        )
        if not result.ok:
            raise KeyError(f"terminal {terminal!r} is not running")
        return self._terminal_status(result.output)

    def start_terminal(
        self,
        terminal: str,
        command: Sequence[str],
        *,
        working_dir: str = "/workspace",
        columns: int = 120,
        rows: int = 30,
        history_lines: int = 5000,
        max_sessions: int = 4,
        timeout_seconds: int = 30,
    ) -> TerminalStatus:
        name = self._terminal_name(terminal)
        if not command:
            raise ValueError("terminal command cannot be empty")
        if not PurePosixPath(working_dir).is_absolute():
            raise ValueError("terminal working_dir must be absolute")
        if not 40 <= columns <= 300 or not 10 <= rows <= 120:
            raise ValueError("terminal size is outside the supported range")
        if not 100 <= history_lines <= 20_000:
            raise ValueError("terminal history_lines is outside the supported range")
        probe = self.run(["tmux", "-V"], timeout_seconds=timeout_seconds)
        if not probe.ok:
            raise RuntimeError("tmux is not installed in this sandbox; use the codex environment")
        if any(item.terminal == terminal.strip().lower() for item in self.list_terminals()):
            raise ValueError(f"terminal {terminal!r} already exists")
        if len(self.list_terminals()) >= max_sessions:
            raise ValueError(f"sandbox already has the maximum of {max_sessions} terminal sessions")
        result = self.run(
            self._tmux(
                "new-session",
                "-d",
                "-s",
                name,
                "-x",
                str(columns),
                "-y",
                str(rows),
                "-c",
                working_dir,
                "sh",
            ),
            timeout_seconds=timeout_seconds,
        )
        if not result.ok:
            raise RuntimeError(result.output)
        history = self.run(
            self._tmux("set-option", "-w", "-t", name, "history-limit", str(history_lines)),
            timeout_seconds=timeout_seconds,
        )
        if not history.ok:
            self.run(self._tmux("kill-session", "-t", name), timeout_seconds=timeout_seconds)
            raise RuntimeError(history.output)
        initial = self.terminal_status(terminal, timeout_seconds=timeout_seconds)
        self._paste_terminal_text(name, shlex.join(list(command)), timeout_seconds=timeout_seconds)
        sent = self.run(self._tmux("send-keys", "-t", name, "Enter"), timeout_seconds=timeout_seconds)
        if not sent.ok:
            raise RuntimeError(sent.output)
        try:
            return self.terminal_status(terminal, timeout_seconds=timeout_seconds)
        except KeyError:
            return replace(initial, current_command="", running=False)

    def read_terminal(self, terminal: str, *, lines: int = 500, timeout_seconds: int = 30) -> str:
        name = self._terminal_name(terminal)
        if not 1 <= lines <= 2000:
            raise ValueError("lines must be between 1 and 2000")
        result = self.run(
            self._tmux("capture-pane", "-p", "-J", "-t", name, "-S", f"-{lines}"),
            timeout_seconds=timeout_seconds,
        )
        if not result.ok:
            raise KeyError(f"terminal {terminal!r} is not running")
        return result.output

    def write_terminal(
        self,
        terminal: str,
        text: str = "",
        *,
        press_enter: bool = False,
        key: str | None = None,
        timeout_seconds: int = 30,
    ) -> TerminalStatus:
        name = self._terminal_name(terminal)
        if len(text.encode("utf-8")) > 65_536:
            raise ValueError("terminal input exceeds 64 KiB")
        if key is not None and key not in TERMINAL_KEY_NAMES:
            raise ValueError(f"unsupported terminal key; choose one of: {', '.join(sorted(TERMINAL_KEY_NAMES))}")
        previous = self.terminal_status(terminal, timeout_seconds=timeout_seconds)
        if text:
            self._paste_terminal_text(name, text, timeout_seconds=timeout_seconds)
        keys = [item for item in (key, "Enter" if press_enter else None) if item is not None]
        if keys:
            sent = self.run(self._tmux("send-keys", "-t", name, *keys), timeout_seconds=timeout_seconds)
            if not sent.ok:
                raise RuntimeError(sent.output)
        try:
            return self.terminal_status(terminal, timeout_seconds=timeout_seconds)
        except KeyError:
            return replace(previous, current_command="", running=False)

    def _paste_terminal_text(self, name: str, text: str, *, timeout_seconds: int) -> None:
        buffer_name = f"input-{uuid.uuid4().hex}"
        buffered = self.run(
            self._tmux("set-buffer", "-b", buffer_name, "--", text),
            timeout_seconds=timeout_seconds,
        )
        if not buffered.ok:
            raise RuntimeError(buffered.output)
        pasted = self.run(
            self._tmux("paste-buffer", "-d", "-b", buffer_name, "-t", name),
            timeout_seconds=timeout_seconds,
        )
        if not pasted.ok:
            raise RuntimeError(pasted.output)

    def resize_terminal(self, terminal: str, *, columns: int, rows: int, timeout_seconds: int = 30) -> TerminalStatus:
        name = self._terminal_name(terminal)
        if not 40 <= columns <= 300 or not 10 <= rows <= 120:
            raise ValueError("terminal size is outside the supported range")
        result = self.run(
            self._tmux("resize-window", "-t", name, "-x", str(columns), "-y", str(rows)),
            timeout_seconds=timeout_seconds,
        )
        if not result.ok:
            raise KeyError(f"terminal {terminal!r} is not running")
        return self.terminal_status(terminal, timeout_seconds=timeout_seconds)

    def close_terminal(self, terminal: str, *, timeout_seconds: int = 30) -> str:
        name = self._terminal_name(terminal)
        output = self.read_terminal(terminal, timeout_seconds=timeout_seconds)
        self.run(self._tmux("send-keys", "-t", name, "C-c"), timeout_seconds=timeout_seconds)
        time.sleep(0.1)
        result = self.run(self._tmux("kill-session", "-t", name), timeout_seconds=timeout_seconds)
        if not result.ok:
            raise RuntimeError(result.output)
        return output

    def put_bytes(self, path: str, content: bytes, *, timeout_seconds: int = 300) -> None:
        encoded = base64.b64encode(content).decode("ascii")
        parent = str(PurePosixPath(path).parent)
        script = (
            f"umask 077; mkdir -p -- {shlex.quote(parent)}; "
            f"printf %s {shlex.quote(encoded)} | base64 -d > {shlex.quote(path)}"
        )
        result = self.run(["sh", "-c", script], timeout_seconds=timeout_seconds)
        if not result.ok:
            raise RuntimeError(result.output)

    def get_bytes(self, path: str, *, timeout_seconds: int = 300) -> bytes:
        result = self.run(
            ["sh", "-c", f"base64 < {shlex.quote(path)}"],
            timeout_seconds=timeout_seconds,
        )
        if not result.ok:
            raise RuntimeError(result.output)
        # POSIX base64 implementations commonly wrap output at 76 columns.
        # Remove ASCII whitespace introduced by wrapping, then retain strict
        # validation so warnings or other unexpected command output still fail.
        encoded = result.output.translate({ord(character): None for character in " \t\r\n\v\f"})
        return base64.b64decode(encoded, validate=True)

    def put_text(self, path: str, content: str, *, timeout_seconds: int = 300) -> None:
        self.put_bytes(path, content.encode("utf-8"), timeout_seconds=timeout_seconds)

    def get_text(self, path: str, *, timeout_seconds: int = 300) -> str:
        return self.get_bytes(path, timeout_seconds=timeout_seconds).decode("utf-8")

    def upload_file(self, local_path: str | Path, remote_path: str, *, timeout_seconds: int = 300) -> None:
        self.put_bytes(remote_path, Path(local_path).read_bytes(), timeout_seconds=timeout_seconds)

    def download_file(self, remote_path: str, local_path: str | Path, *, timeout_seconds: int = 300) -> Path:
        destination = Path(local_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.get_bytes(remote_path, timeout_seconds=timeout_seconds))
        return destination


class JobHandle:
    """Connection to a submitted short or long-running Kubernetes Job."""

    def __init__(self, platform: SandboxPlatform, name: str) -> None:
        self.platform = platform
        self.name = name

    def status(self) -> str:
        job = self.platform._batch_api().read_namespaced_job(self.name, self.platform.namespace)
        if job.status.succeeded:
            return "Succeeded"
        if job.status.failed:
            return "Failed"
        if job.status.active:
            return "Running"
        return "Pending"

    def logs(self) -> str:
        pod = self.platform._job_pod(self.name)
        return self.platform._normalize_text(
            self.platform._core_api().read_namespaced_pod_log(pod.metadata.name, self.platform.namespace)
        )

    def wait(self, *, timeout_seconds: int = 3600) -> RunResult:
        deadline = time.monotonic() + timeout_seconds
        last_error: str | None = None
        while time.monotonic() < deadline:
            phase = self.status()
            pod = self.platform._job_pod(self.name, require=False)
            if phase in {"Succeeded", "Failed"} and pod is not None:
                return RunResult(
                    name=self.name,
                    namespace=self.platform.namespace,
                    phase=phase,
                    exit_code=self.platform._exit_code(pod),
                    logs=self.logs(),
                    node_name=pod.spec.node_name,
                    runtime_class_name=pod.spec.runtime_class_name,
                    image=pod.spec.containers[0].image,
                    gpu=self.platform._stored_spec(
                        self.platform._batch_api()
                        .read_namespaced_job(self.name, self.platform.namespace)
                        .metadata.annotations
                    ).gpu,
                )
            if pod is not None:
                last_error = self.platform._scheduling_error(pod.metadata.name) or last_error
            time.sleep(1)
        message = f"Job {self.name} did not finish within {timeout_seconds}s"
        if last_error:
            raise SchedulingError(f"{message}; last scheduling error: {last_error}")
        raise TimeoutError(message)

    def delete(self, *, delete_storage: bool = False) -> None:
        annotations: dict[str, str] = {}
        try:
            job = self.platform._batch_api().read_namespaced_job(self.name, self.platform.namespace)
            annotations = job.metadata.annotations or {}
            self.platform._batch_api().delete_namespaced_job(
                self.name,
                self.platform.namespace,
                propagation_policy="Background",
            )
        except Exception as exc:
            if self.platform._status_code(exc) != 404:
                raise
        if delete_storage and annotations:
            spec = self.platform._stored_spec(annotations)
            if spec.ebs:
                pvc_name = self.platform._pvc_name(self.name, spec.ebs)
                try:
                    self.platform._core_api().delete_namespaced_persistent_volume_claim(
                        pvc_name, self.platform.namespace
                    )
                except Exception as exc:
                    if self.platform._status_code(exc) != 404:
                        raise
