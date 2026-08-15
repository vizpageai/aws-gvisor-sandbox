from __future__ import annotations

import asyncio
import functools
import hashlib
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from pathlib import PurePosixPath
from typing import Any, Literal, ParamSpec, TypeVar

import jwt
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import AnyHttpUrl, TypeAdapter

from gvisor_sandbox import GPU, ComputeResources, EBSBlockStorage, SandboxPlatform, SandboxSpec

APP_VERSION = "0.5.0"
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
DELETE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)
MAX_CODE_BYTES = 256_000
MAX_TEXT_BYTES = 1_000_000
MAX_OUTPUT_CHARS = 100_000
CPU_IMAGE_ALIASES = {
    "python": "docker.io/library/python@sha256:dd29372629eeba2dd003fd9e9d35a5b8236c44727875a0364254b5127af88e65",
    "node": "docker.io/library/node@sha256:3638d9a6fe4030bd716be989438248074489337ba3275657f93595428be4fc03",
    "cpp": "docker.io/library/gcc@sha256:3ae15afe768b06d0c0fe088d822ba5f8045c26630bdacc8d8e7713cf5d8e7289",
    "rust": "docker.io/library/rust@sha256:f75071363e7f4771769d4cf81b1b7b290e607f4d4459e8731f6abdcee9982dc8",
}
CPU_IMAGE_TAG_ALIASES = {
    "python:3.12-slim": "python",
    "node:24-slim": "node",
    "gcc:15.2.0": "cpp",
    "rust:1.91-slim": "rust",
}
DEFAULT_CPU_IMAGE = CPU_IMAGE_ALIASES["python"]
DEFAULT_GPU_IMAGE = "045064753427.dkr.ecr.us-east-1.amazonaws.com/gvisor-sandbox-environments@sha256:c0002fce939def52def3d00a8bf9c3e9cd0d26f1ae89b215db64c50123b5dd2c"
P = ParamSpec("P")
R = TypeVar("R")


def _offload(function: Callable[P, R]) -> Callable[P, Awaitable[R]]:
    """Run a blocking tool without blocking FastMCP's asyncio event loop.

    asyncio.to_thread copies the request context into the worker, so the OAuth
    access token remains available to tenant and scope enforcement helpers.
    """

    @functools.wraps(function)
    async def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        return await asyncio.to_thread(function, *args, **kwargs)

    return wrapped


class JwtTokenVerifier(TokenVerifier):
    """Verify OAuth access tokens against an OIDC issuer's JWKS."""

    def __init__(self, issuer: str, audience: str, jwks_url: str | None = None) -> None:
        self.issuer = issuer.rstrip("/")
        self.audience = audience
        self.jwks = jwt.PyJWKClient(jwks_url or f"{self.issuer}/.well-known/jwks.json")

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            signing_key = self.jwks.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                signing_key.key,
                algorithms=["RS256", "ES256"],
                audience=self.audience,
                issuer=self.issuer,
            )
            subject = str(claims["sub"])
            raw_scope = claims.get("scope", "")
            scopes = raw_scope.split() if isinstance(raw_scope, str) else list(raw_scope)
            return AccessToken(
                token=token,
                client_id=str(claims.get("client_id", claims.get("azp", "chatgpt"))),
                scopes=scopes,
                expires_at=claims.get("exp"),
                resource=self.audience,
                subject=subject,
                claims=claims,
            )
        except (KeyError, jwt.PyJWTError):
            return None


class DevelopmentTokenVerifier(TokenVerifier):
    """Single-user verifier for local development only."""

    def __init__(self, token: str) -> None:
        self.token = token

    async def verify_token(self, token: str) -> AccessToken | None:
        if token != self.token:
            return None
        return AccessToken(
            token=token,
            client_id="local-development",
            scopes=["sandbox:read", "sandbox:write"],
            subject="local-development-user",
        )


def _tenant_id() -> str:
    token = get_access_token()
    if token is None or not token.subject:
        raise PermissionError("Authenticated user identity is required")
    issuer = str((token.claims or {}).get("iss", "development"))
    return hashlib.sha256(f"{issuer}\0{token.subject}".encode()).hexdigest()[:16]


def _require_scope(scope: str) -> None:
    token = get_access_token()
    if token is None or scope not in token.scopes:
        raise PermissionError(f"OAuth scope {scope!r} is required")


def _read_scope() -> str:
    return os.getenv("GVISOR_APP_READ_SCOPE", "sandbox:read")


def _write_scope() -> str:
    return os.getenv("GVISOR_APP_WRITE_SCOPE", "sandbox:write")


def _safe_alias(alias: str) -> str:
    normalized = alias.strip().lower()
    if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,28}[a-z0-9])?", normalized):
        raise ValueError("sandbox must be 1-30 lowercase letters, numbers, or hyphens")
    return normalized


def _sandbox_name(alias: str) -> str:
    return f"cgpt-{_tenant_id()}-{_safe_alias(alias)}"


def _workspace_path(path: str) -> str:
    candidate = PurePosixPath("/workspace") / path.lstrip("/")
    if ".." in candidate.parts or not str(candidate).startswith("/workspace/"):
        raise ValueError("path must stay within /workspace")
    return str(candidate)


def _s3_prefix(alias: str) -> str:
    return f"users/{_tenant_id()}/sandboxes/{_safe_alias(alias)}"


def _artifact_prefix(prefix: str) -> str:
    candidate = PurePosixPath(prefix)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError("prefix must be a relative path without traversal")
    return "" if str(candidate) == "." else str(candidate)


def _allowed_image(image: str) -> str:
    requested = image.strip().lower()
    alias = CPU_IMAGE_TAG_ALIASES.get(requested, requested)
    resolved = CPU_IMAGE_ALIASES.get(alias, image.strip())
    allowed = {
        value.strip()
        for value in os.getenv("GVISOR_APP_ALLOWED_IMAGES", ",".join(CPU_IMAGE_ALIASES.values())).split(",")
        if value.strip()
    }
    if resolved not in allowed:
        raise ValueError(f"image is not allowed; choose one of: {', '.join(CPU_IMAGE_ALIASES)}")
    return resolved


def _allowed_gpu_image(image: str) -> str:
    allowed = {
        value.strip()
        for value in os.getenv(
            "GVISOR_APP_ALLOWED_GPU_IMAGES",
            DEFAULT_GPU_IMAGE,
        ).split(",")
        if value.strip()
    }
    if image not in allowed:
        raise ValueError(f"GPU image is not allowed; choose one of: {', '.join(sorted(allowed))}")
    return image


def _sandbox_storage(ebs_size_gib: int) -> EBSBlockStorage:
    if not 1 <= ebs_size_gib <= int(os.getenv("GVISOR_APP_MAX_EBS_GIB", "50")):
        raise ValueError("ebs_size_gib is outside the configured limit")
    return EBSBlockStorage(
        size_gib=ebs_size_gib,
        storage_class_name=os.getenv("GVISOR_APP_STORAGE_CLASS", "gp2"),
    )


def _sandbox_labels() -> dict[str, str]:
    return {"gvisor-sandbox/owner": _tenant_id(), "gvisor-sandbox/source": "chatgpt"}


def _platform() -> SandboxPlatform:
    service_account = os.getenv("GVISOR_APP_SANDBOX_SERVICE_ACCOUNT") or None
    return SandboxPlatform(
        namespace=os.getenv("GVISOR_APP_NAMESPACE", "default"),
        service_account_name=service_account,
        gpu_node_selector={"accelerator": os.getenv("GVISOR_APP_GPU_LABEL", "nvidia-gpu")},
    )


def _status_payload(status: Any, alias: str) -> dict[str, Any]:
    data = asdict(status)
    data["sandbox"] = alias
    data.pop("name", None)
    return data


def _auth() -> tuple[TokenVerifier, AuthSettings]:
    resource = os.environ["GVISOR_APP_RESOURCE_URL"].rstrip("/")
    issuer = os.getenv("GVISOR_APP_OAUTH_ISSUER")
    audience = os.getenv("GVISOR_APP_OAUTH_AUDIENCE", resource)
    dev_token = os.getenv("GVISOR_APP_DEV_TOKEN")
    if issuer:
        verifier: TokenVerifier = JwtTokenVerifier(issuer, audience, os.getenv("GVISOR_APP_JWKS_URL"))
        issuer_url = issuer
    elif dev_token:
        verifier = DevelopmentTokenVerifier(dev_token)
        issuer_url = resource
    else:
        raise RuntimeError("Set GVISOR_APP_OAUTH_ISSUER or GVISOR_APP_DEV_TOKEN")
    settings = AuthSettings(
        issuer_url=TypeAdapter(AnyHttpUrl).validate_python(issuer_url),
        resource_server_url=TypeAdapter(AnyHttpUrl).validate_python(resource),
        required_scopes=[_read_scope(), _write_scope()],
    )
    return verifier, settings


def create_app() -> FastMCP:
    verifier, auth = _auth()
    read_auth = {"securitySchemes": [{"type": "oauth2", "scopes": [_read_scope()]}]}
    write_auth = {
        "securitySchemes": [{"type": "oauth2", "scopes": [_read_scope(), _write_scope()]}]
    }
    app = FastMCP(
        "AWS gVisor Sandbox",
        instructions=(
            "Use these tools when the user asks to run generated code or retain artifacts in their AWS sandbox. "
            "Create and lifecycle tools return promptly while Kubernetes completes work in the background. "
            "Poll get_sandbox until ready is true before running code. "
            "Never delete persistent storage unless explicitly requested."
        ),
        token_verifier=verifier,
        auth=auth,
        host=os.getenv("GVISOR_APP_HOST", "0.0.0.0"),
        port=int(os.getenv("GVISOR_APP_PORT", "8000")),
        stateless_http=True,
        json_response=True,
    )

    @app.tool(title="List sandboxes", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def list_sandboxes() -> dict[str, Any]:
        """List this user's AWS gVisor sandboxes and their lifecycle state."""
        _require_scope(_read_scope())
        prefix = f"cgpt-{_tenant_id()}-"
        sandboxes = []
        for status in _platform().list():
            if status.name.startswith(prefix):
                sandboxes.append(_status_payload(status, status.name.removeprefix(prefix)))
        return {"sandboxes": sandboxes}

    @app.tool(title="Get sandbox status", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def get_sandbox(sandbox: str) -> dict[str, Any]:
        """Inspect one sandbox. Poll this after create/start until ready is true before running code."""
        _require_scope(_read_scope())
        return _status_payload(_platform().status(_sandbox_name(sandbox)), _safe_alias(sandbox))

    @app.tool(title="Create sandbox", annotations=WRITE, meta=write_auth, structured_output=True)
    @_offload
    def create_sandbox(
        sandbox: str,
        image: str = "python",
        security_profile: Literal["restricted", "developer"] = "restricted",
        ebs_size_gib: int = 8,
        start: bool = True,
    ) -> dict[str, Any]:
        """Create a CPU sandbox using one official language container from Docker Hub.

        Set image to python (default), node, cpp, or rust. Use restricted by default, or developer to permit apt-get
        with a limited capability set. Runtime system-package installs are ephemeral. Creation returns promptly;
        poll get_sandbox until ready is true.
        """
        _require_scope(_write_scope())
        alias = _safe_alias(sandbox)
        spec = SandboxSpec(
            image=_allowed_image(image),
            security_profile=security_profile,
            ebs=_sandbox_storage(ebs_size_gib),
            labels=_sandbox_labels(),
            ttl_seconds=int(os.getenv("GVISOR_APP_SANDBOX_TTL", "86400")),
        )
        handle = _platform().create(
            _sandbox_name(alias), spec, start=start, wait=False
        )
        return _status_payload(handle.status(), alias)

    @app.tool(title="Create GPU sandbox", annotations=WRITE, meta=write_auth, structured_output=True)
    @_offload
    def create_gpu_sandbox(
        sandbox: str,
        image: str = DEFAULT_GPU_IMAGE,
        ebs_size_gib: int = 20,
        start: bool = True,
    ) -> dict[str, Any]:
        """Create a one-GPU sandbox isolated by gVisor nvproxy, with persistent EBS storage.

        This returns promptly because GPU capacity can take several minutes to schedule when the autoscaling GPU
        node group starts from zero. Poll get_sandbox until ready is true, then use run_python to verify torch.cuda
        or run_command with nvidia-smi.
        """
        _require_scope(_write_scope())
        if os.getenv("GVISOR_APP_GPU_ENABLED", "false").lower() not in {"1", "true", "yes"}:
            raise PermissionError("GPU sandbox creation is disabled by the service administrator")
        alias = _safe_alias(sandbox)
        spec = SandboxSpec(
            image=_allowed_gpu_image(image),
            gpu=GPU.from_type(os.getenv("GVISOR_APP_GPU_TYPE", "nvidia-gpu"), count=1),
            resources=ComputeResources(
                cpu=os.getenv("GVISOR_APP_GPU_CPU_REQUEST", "2"),
                memory=os.getenv("GVISOR_APP_GPU_MEMORY_REQUEST", "8Gi"),
                ephemeral_storage=os.getenv("GVISOR_APP_GPU_EPHEMERAL_STORAGE", "20Gi"),
                cpu_limit=os.getenv("GVISOR_APP_GPU_CPU_LIMIT", "4"),
                memory_limit=os.getenv("GVISOR_APP_GPU_MEMORY_LIMIT", "12Gi"),
            ),
            ebs=_sandbox_storage(ebs_size_gib),
            labels={**_sandbox_labels(), "gvisor-sandbox/accelerator": "nvidia"},
            ttl_seconds=int(os.getenv("GVISOR_APP_GPU_SANDBOX_TTL", "7200")),
        )
        handle = _platform().create(
            _sandbox_name(alias),
            spec,
            start=start,
            wait=False,
        )
        return _status_payload(handle.status(), alias)

    @app.tool(title="Start sandbox", annotations=WRITE, meta=write_auth, structured_output=True)
    @_offload
    def start_sandbox(sandbox: str) -> dict[str, Any]:
        """Begin starting a sandbox and return promptly. Poll get_sandbox until ready is true."""
        _require_scope(_write_scope())
        alias = _safe_alias(sandbox)
        status = _platform().start(_sandbox_name(alias), wait=False)
        return _status_payload(status, alias)

    @app.tool(title="Stop sandbox", annotations=WRITE, meta=write_auth, structured_output=True)
    @_offload
    def stop_sandbox(sandbox: str) -> dict[str, Any]:
        """Begin stopping sandbox compute and return promptly while preserving EBS and S3 data."""
        _require_scope(_write_scope())
        alias = _safe_alias(sandbox)
        return _status_payload(_platform().stop(_sandbox_name(alias), wait=False), alias)

    @app.tool(title="Run Python code", annotations=WRITE, meta=write_auth, structured_output=True)
    @_offload
    def run_python(sandbox: str, code: str, timeout_seconds: int = 300) -> dict[str, Any]:
        """Run AI-generated Python inside the user's gVisor sandbox and return bounded stdout, stderr, and exit status."""
        _require_scope(_write_scope())
        if len(code.encode()) > MAX_CODE_BYTES:
            raise ValueError("code exceeds 256 KB")
        if not 1 <= timeout_seconds <= int(os.getenv("GVISOR_APP_MAX_RUN_SECONDS", "900")):
            raise ValueError("timeout_seconds is outside the configured limit")
        result = _platform().sandbox(_sandbox_name(sandbox)).run_python(code, timeout_seconds=timeout_seconds)
        output = result.output
        truncated = len(output) > MAX_OUTPUT_CHARS
        return {"exit_code": result.exit_code, "output": output[:MAX_OUTPUT_CHARS], "truncated": truncated}

    @app.tool(title="Run command", annotations=WRITE, meta=write_auth, structured_output=True)
    @_offload
    def run_command(sandbox: str, argv: list[str], timeout_seconds: int = 300) -> dict[str, Any]:
        """Run an argument-vector command without a shell inside the user's gVisor sandbox."""
        _require_scope(_write_scope())
        if not argv or len(argv) > 128 or any(len(item) > 8192 for item in argv):
            raise ValueError("argv must contain 1-128 bounded arguments")
        result = _platform().sandbox(_sandbox_name(sandbox)).run(argv, timeout_seconds=timeout_seconds)
        output = result.output
        return {
            "exit_code": result.exit_code,
            "output": output[:MAX_OUTPUT_CHARS],
            "truncated": len(output) > MAX_OUTPUT_CHARS,
        }

    @app.tool(title="Write workspace file", annotations=WRITE, meta=write_auth, structured_output=True)
    @_offload
    def write_workspace_file(sandbox: str, path: str, content: str) -> dict[str, Any]:
        """Write a UTF-8 artifact into the user's persistent EBS workspace."""
        _require_scope(_write_scope())
        if len(content.encode()) > MAX_TEXT_BYTES:
            raise ValueError("content exceeds 1 MB")
        remote_path = _workspace_path(path)
        _platform().sandbox(_sandbox_name(sandbox)).put_text(remote_path, content)
        return {"path": remote_path, "bytes": len(content.encode())}

    @app.tool(title="Read workspace file", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def read_workspace_file(sandbox: str, path: str) -> dict[str, Any]:
        """Read a UTF-8 artifact from the user's persistent EBS workspace."""
        _require_scope(_read_scope())
        remote_path = _workspace_path(path)
        content = _platform().sandbox(_sandbox_name(sandbox)).get_text(remote_path)
        if len(content.encode()) > MAX_TEXT_BYTES:
            raise ValueError("file exceeds 1 MB; store large artifacts in S3")
        return {"path": remote_path, "content": content}

    @app.tool(title="List S3 artifacts", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def list_s3_artifacts(sandbox: str, prefix: str = "") -> dict[str, Any]:
        """List this sandbox's artifacts in the tenant-scoped S3 prefix."""
        _require_scope(_read_scope())
        import boto3

        bucket = os.environ["GVISOR_APP_S3_BUCKET"]
        base = _s3_prefix(sandbox)
        clean = _artifact_prefix(prefix)
        response = boto3.client("s3", region_name=os.getenv("AWS_REGION", "us-east-1")).list_objects_v2(
            Bucket=bucket, Prefix=f"{base}/{clean}".rstrip("/"), MaxKeys=100
        )
        artifacts = [
            {"key": item["Key"].removeprefix(f"{base}/"), "bytes": item["Size"], "modified": item["LastModified"]}
            for item in response.get("Contents", [])
        ]
        return {"bucket": bucket, "prefix": base, "artifacts": artifacts, "truncated": response.get("IsTruncated", False)}

    @app.tool(title="Save workspace file to S3", annotations=WRITE, meta=write_auth, structured_output=True)
    @_offload
    def save_workspace_file_to_s3(sandbox: str, workspace_path: str, artifact_key: str) -> dict[str, Any]:
        """Copy a bounded workspace file to this user's server-enforced S3 artifact prefix."""
        _require_scope(_write_scope())
        import boto3

        remote_path = _workspace_path(workspace_path)
        content = _platform().sandbox(_sandbox_name(sandbox)).get_bytes(remote_path)
        max_bytes = int(os.getenv("GVISOR_APP_MAX_S3_ARTIFACT_BYTES", "10000000"))
        if len(content) > max_bytes:
            raise ValueError(f"artifact exceeds configured {max_bytes}-byte limit")
        relative_key = _artifact_prefix(artifact_key)
        if not relative_key:
            raise ValueError("artifact_key must name an object")
        bucket = os.environ["GVISOR_APP_S3_BUCKET"]
        key = f"{_s3_prefix(sandbox)}/{relative_key}"
        boto3.client("s3", region_name=os.getenv("AWS_REGION", "us-east-1")).put_object(
            Bucket=bucket,
            Key=key,
            Body=content,
            ServerSideEncryption="aws:kms" if os.getenv("GVISOR_APP_S3_KMS_KEY_ID") else "AES256",
            **(
                {"SSEKMSKeyId": os.environ["GVISOR_APP_S3_KMS_KEY_ID"]}
                if os.getenv("GVISOR_APP_S3_KMS_KEY_ID")
                else {}
            ),
        )
        return {"artifact_key": relative_key, "bytes": len(content), "bucket": bucket}

    @app.tool(title="Read S3 text artifact", annotations=READ_ONLY, meta=read_auth, structured_output=True)
    @_offload
    def read_s3_text_artifact(sandbox: str, artifact_key: str) -> dict[str, Any]:
        """Read a UTF-8 S3 artifact from this user's server-enforced prefix."""
        _require_scope(_read_scope())
        import boto3

        relative_key = _artifact_prefix(artifact_key)
        if not relative_key:
            raise ValueError("artifact_key must name an object")
        bucket = os.environ["GVISOR_APP_S3_BUCKET"]
        key = f"{_s3_prefix(sandbox)}/{relative_key}"
        response = boto3.client("s3", region_name=os.getenv("AWS_REGION", "us-east-1")).get_object(
            Bucket=bucket, Key=key
        )
        content = response["Body"].read(MAX_TEXT_BYTES + 1)
        if len(content) > MAX_TEXT_BYTES:
            raise ValueError("artifact exceeds 1 MB text-read limit")
        return {"artifact_key": relative_key, "content": content.decode("utf-8"), "bytes": len(content)}

    @app.tool(title="Delete sandbox", annotations=WRITE, meta=write_auth, structured_output=True)
    @_offload
    def delete_sandbox(sandbox: str) -> dict[str, Any]:
        """Delete sandbox compute but retain its EBS PVC and S3 artifacts."""
        _require_scope(_write_scope())
        _platform().delete(_sandbox_name(sandbox), delete_storage=False)
        return {"sandbox": _safe_alias(sandbox), "compute_deleted": True, "storage_deleted": False}

    @app.tool(title="Delete sandbox and EBS", annotations=DELETE, meta=write_auth, structured_output=True)
    @_offload
    def delete_sandbox_storage(sandbox: str, confirm_sandbox: str) -> dict[str, Any]:
        """Permanently delete sandbox compute and EBS workspace. Use only after explicit user confirmation. S3 is retained."""
        _require_scope(_write_scope())
        alias = _safe_alias(sandbox)
        if confirm_sandbox != alias:
            raise ValueError("confirm_sandbox must exactly match sandbox")
        _platform().delete(_sandbox_name(alias), delete_storage=True)
        return {"sandbox": alias, "compute_deleted": True, "ebs_deleted": True, "s3_deleted": False}

    return app


def main() -> None:
    create_app().run(transport="streamable-http")


if __name__ == "__main__":
    main()
