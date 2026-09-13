from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import tarfile
import tempfile
from pathlib import Path

import boto3

HOST_ROOT = Path("/checkpoint-host")
RUNTIME_BIN_ROOT = Path("/runtime-bin")
NVIDIA_DRIVER_ROOT = Path("/nvidia-driver")
DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[-a-z0-9]*[a-z0-9])?$")


def _safe_kubelet_checkpoint(pod: str, namespace: str) -> Path:
    if not DNS_LABEL_RE.fullmatch(pod) or not DNS_LABEL_RE.fullmatch(namespace):
        raise ValueError("invalid pod or namespace")
    candidates = list(HOST_ROOT.glob(f"checkpoint-{pod}_{namespace}-sandbox-*.tar"))
    regular = []
    for candidate in candidates:
        info = candidate.lstat()
        if stat.S_ISREG(info.st_mode) and candidate.resolve().parent == HOST_ROOT.resolve():
            regular.append((info.st_mtime_ns, candidate))
    if not regular:
        raise ValueError("kubelet checkpoint archive was not found")
    return max(regular)[1]


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_kubelet_archive(path: Path) -> None:
    found_checkpoint = False
    with tarfile.open(path, mode="r:*") as archive:
        for member in archive:
            parts = Path(member.name).parts
            if not parts or Path(member.name).is_absolute() or ".." in parts:
                raise ValueError("checkpoint archive attempts path traversal")
            if member.issym() or member.islnk() or member.isdev():
                raise ValueError("checkpoint archive contains an unsupported link or device")
            if parts == ("checkpoint", "checkpoint.img") and member.isfile():
                found_checkpoint = True
    if not found_checkpoint:
        raise ValueError("kubelet checkpoint archive is missing checkpoint/checkpoint.img")


def upload(bucket: str, key: str, pod: str, namespace: str, max_bytes: int) -> None:
    source = _safe_kubelet_checkpoint(pod, namespace)
    size = source.stat().st_size
    if size > max_bytes:
        raise ValueError(f"checkpoint archive is {size} bytes; limit is {max_bytes}")
    _validate_kubelet_archive(source)
    sha256 = _digest(source)
    s3 = boto3.client("s3")
    s3.upload_file(
        str(source),
        bucket,
        key,
        ExtraArgs={
            "ServerSideEncryption": "AES256",
            "Metadata": {"sha256": sha256, "checkpoint-format": "gvisor-kubelet-v1"},
        },
    )
    head = s3.head_object(Bucket=bucket, Key=key)
    result = {
        "bucket": bucket,
        "key": key,
        "sha256": sha256,
        "size": size,
        "sourceFile": source.name,
        "versionId": head.get("VersionId", ""),
    }
    driver_version = _nvidia_driver_version()
    if driver_version:
        result["nvidiaDriverVersion"] = driver_version
    print(json.dumps(result), flush=True)


def _extract_kubelet_checkpoint(archive: tarfile.TarFile, destination: Path) -> str:
    root = f"runsc-restore-{os.urandom(12).hex()}"
    output_root = destination / root
    output_root.mkdir(mode=0o700)
    found_checkpoint = False
    try:
        for member in archive:
            parts = Path(member.name).parts
            if not parts or Path(member.name).is_absolute() or ".." in parts:
                raise ValueError("checkpoint archive attempts path traversal")
            if member.issym() or member.islnk() or member.isdev():
                raise ValueError("checkpoint archive contains an unsupported link or device")
            if parts[0] != "checkpoint" or len(parts) == 1:
                continue
            relative = Path(*parts[1:])
            target = (output_root / relative).resolve()
            if output_root.resolve() not in target.parents:
                raise ValueError("checkpoint archive attempts path traversal")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True, mode=0o700)
                continue
            if not member.isfile():
                raise ValueError("checkpoint archive contains an unsupported member")
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            source = archive.extractfile(member)
            if source is None:
                raise ValueError("checkpoint archive member could not be read")
            with target.open("xb") as output:
                shutil.copyfileobj(source, output)
            target.chmod(0o600)
            if relative == Path("checkpoint.img"):
                found_checkpoint = True
        if not found_checkpoint:
            raise ValueError("restored checkpoint is missing checkpoint/checkpoint.img")
    except Exception:
        shutil.rmtree(output_root)
        raise
    return root


def _runtime_release_digest() -> str:
    """Derive this node's gVisor runtime identity from the installed binaries.

    Karpenter stamps ``sandbox.gvisor.dev/runtime-release`` from its NodePool
    template, so the label is present whether or not the node actually
    installed the patched runtime. Hashing the binaries here reproduces the
    same digest Terraform computes, which makes restore compatibility depend
    on what is really on disk instead of on an advertised label.
    """

    bundle_marker = RUNTIME_BIN_ROOT / "gvisor-bin" / ".bundle-sha256"
    try:
        bundle_sha256 = bundle_marker.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        bundle_sha256 = ""
    if bundle_sha256:
        if not re.fullmatch(r"[0-9a-f]{64}", bundle_sha256):
            raise ValueError("installed gVisor bundle marker is not a SHA-256 digest")
        return bundle_sha256[:12]

    # Compatibility fallback for nodes installed before gVisor split its
    # runtime into independently executed sidecars. New checkpoint-capable
    # nodes always carry the immutable full-bundle marker above.
    shim = _digest(RUNTIME_BIN_ROOT / "containerd-shim-runsc-v1")
    runsc = _digest(RUNTIME_BIN_ROOT / "runsc")
    return hashlib.sha256(f"{shim}:{runsc}".encode()).hexdigest()[:12]


def _nvidia_driver_version() -> str:
    """Read the exact host NVIDIA driver ABI without executing host binaries."""

    candidates = (
        NVIDIA_DRIVER_ROOT / "proc/driver/nvidia/version",
        NVIDIA_DRIVER_ROOT / "version",
    )
    for candidate in candidates:
        try:
            value = candidate.read_text(encoding="utf-8", errors="replace")
        except (FileNotFoundError, IsADirectoryError, PermissionError):
            continue
        match = re.search(r"\b(\d{3}\.\d+\.\d+)\b", value)
        if match:
            return match.group(1)
    return ""


def download(bucket: str, key: str, expected_sha256: str) -> None:
    with tempfile.NamedTemporaryFile(suffix=".tar") as archive_file:
        boto3.client("s3").download_file(bucket, key, archive_file.name)
        actual = _digest(Path(archive_file.name))
        if actual != expected_sha256:
            raise ValueError(f"checkpoint digest mismatch: got {actual}, expected {expected_sha256}")
        with tarfile.open(archive_file.name, mode="r:*") as archive:
            directory = _extract_kubelet_checkpoint(archive, HOST_ROOT)
    result = {
        "hostPath": f"/var/lib/criu-dumps/{directory}",
        "sha256": actual,
        "runtimeDigest": _runtime_release_digest(),
    }
    driver_version = _nvidia_driver_version()
    if driver_version:
        result["nvidiaDriverVersion"] = driver_version
    print(
        json.dumps(result),
        flush=True,
    )


def delete(filename: str) -> None:
    if (
        not filename.startswith("checkpoint-")
        or not filename.endswith(".tar")
        or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.:+-" for char in filename)
    ):
        raise ValueError("invalid kubelet checkpoint filename")
    path = HOST_ROOT / filename
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or path.resolve().parent != HOST_ROOT.resolve():
        raise ValueError("checkpoint cleanup target is not a regular file")
    path.unlink()
    print(json.dumps({"deleted": filename}), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="operation", required=True)
    upload_parser = subparsers.add_parser("upload")
    upload_parser.add_argument("--bucket", required=True)
    upload_parser.add_argument("--key", required=True)
    upload_parser.add_argument("--pod", required=True)
    upload_parser.add_argument("--namespace", required=True)
    upload_parser.add_argument("--max-bytes", type=int, default=int(os.getenv("CHECKPOINT_MAX_BYTES", str(20 * 1024**3))))
    download_parser = subparsers.add_parser("download")
    download_parser.add_argument("--bucket", required=True)
    download_parser.add_argument("--key", required=True)
    download_parser.add_argument("--sha256", required=True)
    delete_parser = subparsers.add_parser("delete")
    delete_parser.add_argument("--file", required=True)
    args = parser.parse_args()
    if args.operation == "upload":
        upload(args.bucket, args.key, args.pod, args.namespace, args.max_bytes)
    elif args.operation == "download":
        download(args.bucket, args.key, args.sha256)
    else:
        delete(args.file)


if __name__ == "__main__":
    main()
