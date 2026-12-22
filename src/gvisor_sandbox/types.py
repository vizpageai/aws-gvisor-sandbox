from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class UnsupportedConfiguration(ValueError):
    """Raised when a requested sandbox configuration is not supported."""


class SchedulingError(TimeoutError):
    """Raised when Kubernetes cannot schedule a sandbox pod."""


class RuntimeMode(str, Enum):
    """Container runtime selection for a sandbox workload."""

    AUTO = "auto"
    GVISOR = "gvisor"
    GVISOR_NVPROXY = "gvisor-nvproxy"
    NATIVE = "native"


class SecurityProfile(str, Enum):
    """Container privilege profile for code running inside a sandbox."""

    RESTRICTED = "restricted"
    DEVELOPER = "developer"


@dataclass(frozen=True)
class GPU:
    """Kubernetes GPU resource declaration.

    The common NVIDIA device plugin resource is `nvidia.com/gpu`. The `type`
    field is kept as metadata for scheduling labels and logs; Kubernetes itself
    schedules GPU devices through the `resource_name` and `count`.
    """

    type: str
    count: int = 1
    resource_name: str = "nvidia.com/gpu"
    node_selector: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.count < 1:
            raise ValueError("GPU count must be at least 1")
        if "/" not in self.resource_name:
            raise ValueError("GPU resource_name must be a Kubernetes extended resource such as nvidia.com/gpu")

    @classmethod
    def from_type(cls, gpu_type: str, count: int = 1) -> GPU:
        normalized = gpu_type.strip().lower()
        if not normalized:
            raise ValueError("gpu_type cannot be empty")
        if "/" in normalized:
            return cls(type=normalized, count=count, resource_name=normalized)
        if normalized.startswith("nvidia"):
            return cls(
                type=normalized,
                count=count,
                resource_name="nvidia.com/gpu",
                node_selector={"accelerator": normalized},
            )
        raise ValueError(
            "Unknown GPU type. Use a Kubernetes extended resource such as "
            "'nvidia.com/gpu' or an NVIDIA type such as 'nvidia-l4'."
        )


@dataclass(frozen=True)
class S3ObjectStorage:
    """S3-backed object workspace metadata exposed to sandbox containers.

    This is the AWS equivalent of Azure Blob-backed shared sandbox storage. It
    is intentionally exposed as object storage metadata rather than a POSIX
    filesystem mount; use the AWS SDK/CLI or Mountpoint for Amazon S3 CSI if
    the workload needs file-like access.
    """

    bucket: str
    prefix: str = ""
    region: str | None = None

    @classmethod
    def from_uri(cls, uri: str, *, region: str | None = None) -> S3ObjectStorage:
        if not uri.startswith("s3://"):
            raise ValueError("S3 URI must start with s3://")
        path = uri[5:]
        bucket, _, prefix = path.partition("/")
        if not bucket:
            raise ValueError("S3 URI must include a bucket name")
        return cls(bucket=bucket, prefix=prefix.strip("/"), region=region)

    @property
    def uri(self) -> str:
        return f"s3://{self.bucket}/{self.prefix}" if self.prefix else f"s3://{self.bucket}"


@dataclass(frozen=True)
class EBSBlockStorage:
    """EBS-backed persistent block storage request for a sandbox.

    Kubernetes provisions this through a PersistentVolumeClaim, usually via the
    AWS EBS CSI driver and a gp3 StorageClass.
    """

    size_gib: int = 8
    storage_class_name: str = "gp3"
    mount_path: str = "/workspace"
    pvc_name: str | None = None
    access_mode: str = "ReadWriteOnce"

    def __post_init__(self) -> None:
        if self.size_gib < 1:
            raise ValueError("EBS block storage size must be at least 1 GiB")
        if not self.mount_path.startswith("/"):
            raise ValueError("EBS block storage mount_path must be absolute")
        if self.access_mode not in {"ReadWriteOnce", "ReadWriteOncePod"}:
            raise ValueError("EBS access_mode must be ReadWriteOnce or ReadWriteOncePod")


@dataclass(frozen=True)
class EphemeralWorkspace:
    """Bounded, disposable node-local workspace backed by ``emptyDir``."""

    size_gib: int = 4
    mount_path: str = "/workspace"

    def __post_init__(self) -> None:
        if not 1 <= self.size_gib <= 100:
            raise ValueError("ephemeral workspace size must be between 1 and 100 GiB")
        if not self.mount_path.startswith("/"):
            raise ValueError("ephemeral workspace mount_path must be absolute")


@dataclass(frozen=True)
class ComputeResources:
    """Fixed CPU, memory, and ephemeral disk reservations for a sandbox.

    Requests and limits are deliberately identical so every sandbox pod is in
    the Guaranteed QoS class. Kubernetes derives a Burstable container's
    ``oom_score_adj`` from the node's memory capacity, which differs between
    instance types; gVisor compares the OCI ``Process`` spec exactly when
    restoring a checkpoint, so a Burstable sandbox could not be restored onto a
    different instance type. Guaranteed pods get a constant ``-997`` instead.
    """

    cpu: str = "500m"
    memory: str = "2Gi"
    ephemeral_storage: str | None = "4Gi"
    # Optional burst ceilings. Leaving both unset keeps requests == limits
    # (Guaranteed). Setting them makes the pod Burstable, which is only safe
    # for workloads that are never checkpointed, such as published app copies.
    burst_cpu: str | None = None
    burst_memory: str | None = None


@dataclass(frozen=True)
class SecretEnvVar:
    """Reference one Kubernetes Secret key without persisting its value in a sandbox spec."""

    secret_name: str
    key: str
    optional: bool = False

    def __post_init__(self) -> None:
        if not self.secret_name or not self.key:
            raise ValueError("secret_name and key are required")


@dataclass(frozen=True)
class DatabaseProxy:
    """Passwordless loopback proxy backed by a sidecar-only mTLS identity."""

    image: str
    upstream_host: str = ""
    tls_secret_name: str = ""
    upstream_port: int = 5432
    dynamic: bool = False
    tls_secret_namespace: str | None = None

    def __post_init__(self) -> None:
        if not self.image:
            raise ValueError("database proxy image is required")
        if not self.dynamic and (not self.upstream_host or not self.tls_secret_name):
            raise ValueError("database proxy upstream host and TLS secret are required")
        if bool(self.upstream_host) != bool(self.tls_secret_name):
            raise ValueError("database proxy upstream host and TLS secret must be configured together")
        if self.tls_secret_namespace is not None and not self.dynamic:
            raise ValueError("a cross-namespace TLS source requires a dynamic database proxy")
        if not 1 <= self.upstream_port <= 65535:
            raise ValueError("database proxy upstream port must be valid")


@dataclass(frozen=True)
class SandboxSpec:
    """Portable definition for a reusable sandbox or Kubernetes job."""

    image: str = "python:3.12-slim"
    runtime: RuntimeMode | str = RuntimeMode.AUTO
    security_profile: SecurityProfile | str = SecurityProfile.RESTRICTED
    gpu: GPU | None = None
    resources: ComputeResources = field(default_factory=ComputeResources)
    node_selector: dict[str, str] = field(default_factory=dict)
    service_account_name: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    secret_env: dict[str, SecretEnvVar] = field(default_factory=dict)
    database_proxy: DatabaseProxy | None = None
    labels: dict[str, str] = field(default_factory=dict)
    s3: S3ObjectStorage | None = None
    ebs: EBSBlockStorage | None = None
    ephemeral_workspace: EphemeralWorkspace | None = None
    working_dir: str | None = None
    ttl_seconds: int | None = None

    def __post_init__(self) -> None:
        runtime = RuntimeMode(self.runtime)
        object.__setattr__(self, "runtime", runtime)
        object.__setattr__(self, "security_profile", SecurityProfile(self.security_profile))
        if runtime == RuntimeMode.GVISOR and self.gpu is not None:
            raise UnsupportedConfiguration(
                "runtime='gvisor' is CPU-only. Use runtime='auto' or "
                "runtime='gvisor-nvproxy' for an isolated GPU workload."
            )
        if runtime == RuntimeMode.GVISOR_NVPROXY and self.gpu is None:
            raise UnsupportedConfiguration("runtime='gvisor-nvproxy' requires a GPU request")
        if self.ebs is not None and self.ephemeral_workspace is not None:
            raise UnsupportedConfiguration("a sandbox cannot use EBS and an ephemeral workspace")
        if self.working_dir is not None and not self.working_dir.startswith("/"):
            raise ValueError("working_dir must be an absolute container path")
        if self.ttl_seconds is not None and self.ttl_seconds < 1:
            raise ValueError("ttl_seconds must be at least 1")


@dataclass(frozen=True)
class CommandResult:
    """Result from a command executed in a reusable sandbox."""

    output: str
    exit_code: int

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


class CommandStillRunning(TimeoutError):
    """A supervised command outlived its synchronous exec connection."""

    def __init__(self, request_id: str) -> None:
        self.request_id = request_id
        super().__init__(
            f"sandbox command is still running (request_id={request_id}); "
            "poll its result instead of replaying the command"
        )


@dataclass(frozen=True)
class TerminalStatus:
    """State for one durable PTY session hosted by tmux inside a sandbox."""

    terminal: str
    created_at: int
    current_command: str
    columns: int
    rows: int
    running: bool = True


@dataclass(frozen=True)
class SandboxStatus:
    name: str
    namespace: str
    phase: str
    ready: bool
    node_name: str | None
    runtime_class_name: str | None
    image: str
    security_profile: SecurityProfile = SecurityProfile.RESTRICTED
    s3: S3ObjectStorage | None = None
    ebs: EBSBlockStorage | None = None
    workspace_type: str | None = None
    workspace_size_gib: int | None = None
    gpu: GPU | None = None
    stopped: bool = False


@dataclass(frozen=True)
class RunResult:
    name: str
    namespace: str
    phase: str
    exit_code: int | None
    logs: str
    node_name: str | None
    runtime_class_name: str | None
    image: str
    gpu: GPU | None = None

    @property
    def ok(self) -> bool:
        return self.phase == "Succeeded" and self.exit_code == 0
