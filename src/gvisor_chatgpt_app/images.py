"""Sandbox image catalog, trusted image sources, and digest pinning.

Two ways to choose an image:

* A catalog alias ("python", "blender", ...). The catalog is the built-in set
  plus any entries an operator adds through GVISOR_APP_IMAGE_CATALOG, so a new
  first-party image needs a manifest change, not a code change.
* Any image reference whose repository matches a trusted source pattern from
  GVISOR_APP_TRUSTED_IMAGE_SOURCES (for example "docker.io/library/*").

Every accepted reference is pinned to an immutable digest before a sandbox is
created, so a sandbox - and any checkpoint restore of it - always runs exactly
the image that was vetted, whatever later happens to the tag.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

DOCKER_HUB = "docker.io"
ECR_PUBLIC_LIBRARY = "public.ecr.aws/docker/library"
DEFAULT_TRUSTED_SOURCES = ("docker.io/library/*", "public.ecr.aws/docker/library/*")
MANIFEST_ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
INDEX_TYPES = {
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
}
_ECR_HOST = re.compile(r"^(?P<account>\d{12})\.dkr\.ecr\.(?P<region>[a-z0-9-]+)\.amazonaws\.com$")
_HOST = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*(:[0-9]{1,5})?$")
_REPOSITORY = re.compile(r"^[a-z0-9]+([._-][a-z0-9]+)*(/[a-z0-9]+([._-][a-z0-9]+)*)*$")
_TAG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_DIGEST = re.compile(r"^sha256:[a-f0-9]{64}$")
_MAX_MANIFEST_BYTES = 4 * 1024 * 1024
_CACHE_SECONDS = 600


class ImageNotAllowed(ValueError):
    """The requested image is neither a catalog alias nor from a trusted source."""


@dataclass(frozen=True)
class ImageRef:
    registry: str
    repository: str
    tag: str | None = None
    digest: str | None = None

    @property
    def name(self) -> str:
        return f"{self.registry}/{self.repository}"

    def pinned(self, digest: str | None = None) -> str:
        return f"{self.name}@{digest or self.digest}"

    def __str__(self) -> str:
        if self.digest:
            return self.pinned()
        return f"{self.name}:{self.tag}"


@dataclass(frozen=True)
class CatalogEntry:
    alias: str
    image: str
    description: str
    cpu: bool = True
    gpu: bool = False


def parse_reference(value: str) -> ImageRef:
    """Normalize a Docker-style reference; bare names mean Docker Hub."""

    text = value.strip()
    if not text or len(text) > 512 or any(ch.isspace() for ch in text):
        raise ImageNotAllowed("image reference is empty or malformed")
    digest = None
    if "@" in text:
        text, digest = text.split("@", 1)
        if not _DIGEST.match(digest):
            raise ImageNotAllowed("image digest must be sha256:<64 hex characters>")
    tag = None
    slash = text.rfind("/")
    colon = text.rfind(":")
    if colon > slash:
        text, tag = text[:colon], text[colon + 1 :]
        if not _TAG.match(tag):
            raise ImageNotAllowed("image tag is malformed")
    first, _, rest = text.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        registry, repository = first.lower(), rest
    else:
        registry, repository = DOCKER_HUB, text
    if registry in {"index.docker.io", "registry-1.docker.io", "registry.hub.docker.com"}:
        registry = DOCKER_HUB
    if registry == DOCKER_HUB and "/" not in repository:
        repository = f"library/{repository}"
    if not _HOST.match(registry) or not _REPOSITORY.match(repository):
        raise ImageNotAllowed("image registry or repository name is malformed")
    if tag is None and digest is None:
        tag = "latest"
    return ImageRef(registry=registry, repository=repository, tag=tag, digest=digest)


def trusted_sources() -> tuple[str, ...]:
    configured = os.getenv("GVISOR_APP_TRUSTED_IMAGE_SOURCES")
    if configured is None:
        return DEFAULT_TRUSTED_SOURCES
    return tuple(item.strip().lower() for item in configured.split(",") if item.strip())


def is_trusted(ref: ImageRef, sources: tuple[str, ...] | None = None) -> bool:
    return any(fnmatch.fnmatchcase(ref.name, pattern) for pattern in (sources or trusted_sources()))


def load_catalog(builtin: list[CatalogEntry]) -> dict[str, CatalogEntry]:
    """Built-in aliases plus operator entries from GVISOR_APP_IMAGE_CATALOG.

    Each extra entry is {"alias", "image", "description", "cpu"?, "gpu"?}; its
    image must already be pinned by digest so the catalog stays reproducible.
    """

    catalog = {entry.alias: entry for entry in builtin}
    raw = os.getenv("GVISOR_APP_IMAGE_CATALOG", "").strip()
    if not raw:
        return catalog
    for item in json.loads(raw):
        alias = str(item["alias"]).strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", alias):
            raise ValueError(f"image catalog alias {alias!r} is malformed")
        image = str(item["image"]).strip()
        if parse_reference(image).digest is None:
            raise ValueError(f"image catalog entry {alias!r} must pin its image by digest")
        catalog[alias] = CatalogEntry(
            alias=alias,
            image=image,
            description=str(item.get("description", "")).strip()[:300],
            cpu=bool(item.get("cpu", True)),
            gpu=bool(item.get("gpu", False)),
        )
    return catalog


@dataclass(frozen=True)
class ResolvedImage:
    image: str
    size_bytes: int | None


_CACHE: dict[str, tuple[float, ResolvedImage]] = {}
_CACHE_LOCK = threading.Lock()


def max_image_bytes() -> int:
    return int(float(os.getenv("GVISOR_APP_MAX_IMAGE_GIB", "6")) * 1024**3)


def resolve_trusted(value: str) -> ResolvedImage:
    """Pin a trusted reference to a digest after checking platform and size.

    The trust check happens first, so no request ever reaches a registry the
    operator has not listed.
    """

    ref = parse_reference(value)
    if not is_trusted(ref):
        raise ImageNotAllowed(f"{ref.name} is not from a trusted image source")
    key = str(ref)
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached is not None and cached[0] > now:
            return cached[1]
    match = _ECR_HOST.match(ref.registry.split(":")[0])
    if match:
        resolved = _resolve_ecr(ref, match["account"], match["region"])
    elif ref.registry == DOCKER_HUB and ref.repository.startswith("library/"):
        # AWS mirrors the Docker Official Images byte-for-byte (same tags and
        # digests) on ECR Public. Resolving and pulling from there keeps both
        # this lookup and every node pull clear of Docker Hub's per-IP limit,
        # which all nodes share through one NAT address.
        mirror = ImageRef("public.ecr.aws", f"docker/{ref.repository}", tag=ref.tag, digest=ref.digest)
        try:
            resolved = _resolve_registry(mirror)
        except Exception:
            resolved = _resolve_registry(ref)
    else:
        resolved = _resolve_registry(ref)
    if resolved.size_bytes is not None and resolved.size_bytes > max_image_bytes():
        raise ImageNotAllowed(
            f"{ref.name} is {resolved.size_bytes / 1024**3:.1f} GiB compressed; the limit is "
            f"{max_image_bytes() / 1024**3:.0f} GiB"
        )
    with _CACHE_LOCK:
        _CACHE[key] = (now + _CACHE_SECONDS, resolved)
    return resolved


def _resolve_ecr(ref: ImageRef, account: str, region: str) -> ResolvedImage:
    import boto3
    from botocore.exceptions import ClientError

    image_id = {"imageDigest": ref.digest} if ref.digest else {"imageTag": ref.tag}
    try:
        detail = boto3.client("ecr", region_name=region).describe_images(
            registryId=account, repositoryName=ref.repository, imageIds=[image_id]
        )["imageDetails"][0]
    except ClientError as exc:
        raise ImageNotAllowed(f"{ref} was not found in its registry") from exc
    return ResolvedImage(ref.pinned(detail["imageDigest"]), detail.get("imageSizeInBytes"))


def _resolve_registry(ref: ImageRef) -> ResolvedImage:
    host = "registry-1.docker.io" if ref.registry == DOCKER_HUB else ref.registry
    client = _RegistryClient(host, ref.repository)
    body, headers = client.get(f"manifests/{ref.digest or ref.tag}", accept=MANIFEST_ACCEPT)
    # A manifest's digest is the sha256 of its exact bytes; some registries
    # (ECR Public on GET) omit the header, so derive it from the body.
    digest = headers.get("docker-content-digest") or f"sha256:{hashlib.sha256(body).hexdigest()}"
    if not digest or not _DIGEST.match(digest):
        raise ImageNotAllowed(f"{ref} did not return a content digest")
    if ref.digest and digest != ref.digest:
        raise ImageNotAllowed(f"{ref} returned a different digest than requested")
    manifest = json.loads(body)
    media_type = manifest.get("mediaType") or headers.get("content-type", "").split(";")[0]
    if media_type in INDEX_TYPES:
        platforms = [
            item
            for item in manifest.get("manifests", [])
            if (item.get("platform") or {}).get("os") == "linux"
            and (item.get("platform") or {}).get("architecture") == "amd64"
        ]
        if not platforms:
            raise ImageNotAllowed(f"{ref} has no linux/amd64 image")
        body, _ = client.get(f"manifests/{platforms[0]['digest']}", accept=MANIFEST_ACCEPT)
        manifest = json.loads(body)
    else:
        config = manifest.get("config") or {}
        config_body, _ = client.get(f"blobs/{config.get('digest')}", accept="*/*")
        config_json = json.loads(config_body)
        if (config_json.get("os"), config_json.get("architecture")) != ("linux", "amd64"):
            raise ImageNotAllowed(f"{ref} is not a linux/amd64 image")
    size = sum(int(layer.get("size", 0)) for layer in manifest.get("layers", []))
    pinned = ref.pinned(digest)
    return ResolvedImage(pinned, size or None)


class _RegistryClient:
    """Minimal anonymous OCI distribution client (bearer-token challenge)."""

    def __init__(self, host: str, repository: str) -> None:
        self.host = host
        self.repository = repository
        self.token: str | None = None

    def get(self, path: str, *, accept: str, method: str = "GET") -> tuple[bytes, dict[str, str]]:
        url = f"https://{self.host}/v2/{self.repository}/{path}"
        retries = 0
        for _attempt in range(6):
            request = urllib.request.Request(url, method=method, headers={"Accept": accept})
            if self.token:
                # Registries redirect blob reads to a CDN. The token is for the
                # registry only: never forward it, and signed CDN URLs reject it.
                request.add_unredirected_header("Authorization", f"Bearer {self.token}")
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    headers = {key.lower(): value for key, value in response.headers.items()}
                    body = response.read(_MAX_MANIFEST_BYTES + 1) if method == "GET" else b""
                    if len(body) > _MAX_MANIFEST_BYTES:
                        raise ImageNotAllowed("image manifest is too large")
                    return body, headers
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and self.token is None:
                    self.token = self._token(exc.headers.get("WWW-Authenticate", ""))
                    continue
                if (exc.code == 429 or exc.code >= 500) and retries < 3:
                    # Anonymous registry limits are per second (ECR Public) or
                    # per hour (Docker Hub); back off briefly, never for long.
                    retries += 1
                    try:
                        delay = float(exc.headers.get("Retry-After", ""))
                    except ValueError:
                        delay = float(2**retries)
                    time.sleep(min(5.0, max(0.5, delay)))
                    continue
                if exc.code in {401, 403, 404}:
                    raise ImageNotAllowed(f"{self.host}/{self.repository} was not found or is not public") from exc
                raise ImageNotAllowed(
                    f"could not verify {self.host}/{self.repository} (registry answered {exc.code}); try again"
                ) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise ImageNotAllowed(f"could not reach {self.host} to verify the image; try again") from exc
        raise ImageNotAllowed(f"{self.host}/{self.repository} refused anonymous access")

    def _token(self, challenge: str) -> str:
        if not challenge.lower().startswith("bearer "):
            raise ImageNotAllowed(f"{self.host} does not offer anonymous pulls")
        fields = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
        realm = fields.get("realm", "")
        if not realm.startswith("https://"):
            raise ImageNotAllowed(f"{self.host} offered an insecure token endpoint")
        query = {"service": fields.get("service", ""), "scope": f"repository:{self.repository}:pull"}
        if self.host == "public.ecr.aws":
            query["scope"] = f"aws:repository:{self.repository}:pull"
        with urllib.request.urlopen(f"{realm}?{urllib.parse.urlencode(query)}", timeout=10) as response:
            data = json.loads(response.read(64 * 1024))
        token = data.get("token") or data.get("access_token")
        if not token:
            raise ImageNotAllowed(f"{self.host} did not issue a pull token")
        return str(token)
