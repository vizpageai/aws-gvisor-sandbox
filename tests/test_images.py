from __future__ import annotations

import hashlib
import json
import os
import unittest
from unittest.mock import MagicMock, patch

from gvisor_chatgpt_app import images, server

DIGEST = "sha256:" + "a" * 64
CHILD = "sha256:" + "b" * 64
ECR = "045064753427.dkr.ecr.us-east-1.amazonaws.com"


def _index(*platforms: tuple[str, str]) -> bytes:
    return json.dumps(
        {
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": [
                {"digest": CHILD, "platform": {"os": os_name, "architecture": arch}} for os_name, arch in platforms
            ],
        }
    ).encode()


def _manifest(*sizes: int) -> bytes:
    return json.dumps(
        {
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {"digest": "sha256:" + "c" * 64},
            "layers": [{"size": size} for size in sizes],
        }
    ).encode()


class ReferenceTests(unittest.TestCase):
    def test_docker_hub_names_are_normalized(self) -> None:
        cases = {
            "python": ("docker.io", "library/python", "latest", None),
            "python:3.13-slim": ("docker.io", "library/python", "3.13-slim", None),
            "mathworks/matlab:r2026b": ("docker.io", "mathworks/matlab", "r2026b", None),
            "index.docker.io/library/node:24": ("docker.io", "library/node", "24", None),
            f"{ECR}/gvisor-sandbox-blender@{DIGEST}": (ECR, "gvisor-sandbox-blender", None, DIGEST),
            "ghcr.io/org/tool:v1": ("ghcr.io", "org/tool", "v1", None),
        }
        for value, expected in cases.items():
            ref = images.parse_reference(value)
            self.assertEqual((ref.registry, ref.repository, ref.tag, ref.digest), expected, value)

    def test_malformed_references_are_rejected(self) -> None:
        for value in ("", "python:3 13", "UPPER/Case", "python@sha256:short", "a" * 600, "python:-bad"):
            with self.subTest(value=value), self.assertRaises(images.ImageNotAllowed):
                images.parse_reference(value)

    def test_trust_is_by_repository_pattern(self) -> None:
        sources = ("docker.io/library/*", f"{ECR}/gvisor-sandbox-*", "docker.io/mathworks/matlab")
        trusted = ("python:3.13", "mathworks/matlab:r2026b", f"{ECR}/gvisor-sandbox-codex:latest")
        untrusted = ("mathworks/other:1", "randomuser/miner", f"{ECR}/vizpage-api:latest", "evil.example/x")
        for value in trusted:
            self.assertTrue(images.is_trusted(images.parse_reference(value), sources), value)
        for value in untrusted:
            self.assertFalse(images.is_trusted(images.parse_reference(value), sources), value)


class CatalogTests(unittest.TestCase):
    def test_operator_entries_extend_the_catalog(self) -> None:
        extra = [{"alias": "codex", "image": f"{ECR}/gvisor-sandbox-codex@{DIGEST}", "description": "Codex CLI"}]
        with patch.dict(os.environ, {"GVISOR_APP_IMAGE_CATALOG": json.dumps(extra)}):
            catalog = images.load_catalog([images.CatalogEntry("python", "python@" + DIGEST, "Python")])
        self.assertEqual(set(catalog), {"python", "codex"})
        self.assertTrue(catalog["codex"].cpu)
        self.assertFalse(catalog["codex"].gpu)

    def test_catalog_images_must_be_pinned(self) -> None:
        extra = [{"alias": "codex", "image": f"{ECR}/gvisor-sandbox-codex:latest"}]
        with patch.dict(os.environ, {"GVISOR_APP_IMAGE_CATALOG": json.dumps(extra)}), self.assertRaises(ValueError):
            images.load_catalog([])


class ResolveTests(unittest.TestCase):
    def setUp(self) -> None:
        images._CACHE.clear()
        env = patch.dict(os.environ, {"GVISOR_APP_TRUSTED_IMAGE_SOURCES": "docker.io/*,public.ecr.aws/*"})
        env.start()
        self.addCleanup(env.stop)

    def _registry(self, responses):
        """Fake _RegistryClient.get keyed by (host, path)."""

        calls = []

        def get(client, path, *, accept, method="GET"):
            calls.append((client.host, path))
            value = responses.get((client.host, path))
            if value is None:
                raise images.ImageNotAllowed(f"{client.host}/{path} not found")
            return value

        return patch.object(images._RegistryClient, "get", get), calls

    def test_untrusted_images_never_reach_a_registry(self) -> None:
        fake, calls = self._registry({})
        with (
            fake,
            patch.dict(os.environ, {"GVISOR_APP_TRUSTED_IMAGE_SOURCES": "docker.io/library/*"}),
            self.assertRaises(images.ImageNotAllowed),
        ):
            images.resolve_trusted("evil.example.com/steal:latest")
        self.assertEqual(calls, [])

    def test_official_images_resolve_and_pull_from_ecr_public(self) -> None:
        index = _index(("linux", "arm64"), ("linux", "amd64"))
        fake, calls = self._registry(
            {
                ("public.ecr.aws", "manifests/3.13-slim"): (index, {"docker-content-digest": DIGEST}),
                ("public.ecr.aws", f"manifests/{CHILD}"): (_manifest(10, 20), {}),
            }
        )
        with fake:
            resolved = images.resolve_trusted("python:3.13-slim")
        self.assertEqual(resolved.image, f"public.ecr.aws/docker/library/python@{DIGEST}")
        self.assertEqual(resolved.size_bytes, 30)
        self.assertTrue(all(host == "public.ecr.aws" for host, _ in calls), calls)

    def test_digest_is_derived_when_the_registry_omits_it(self) -> None:
        index = _index(("linux", "amd64"))
        fake, _ = self._registry(
            {
                ("public.ecr.aws", "manifests/3.13-slim"): (index, {}),
                ("public.ecr.aws", f"manifests/{CHILD}"): (_manifest(1), {}),
            }
        )
        with fake:
            resolved = images.resolve_trusted("python:3.13-slim")
        self.assertTrue(resolved.image.endswith("@sha256:" + hashlib.sha256(index).hexdigest()))

    def test_official_image_missing_on_the_mirror_falls_back_to_docker_hub(self) -> None:
        fake, _ = self._registry(
            {
                ("registry-1.docker.io", "manifests/9"): (_index(("linux", "amd64")), {"docker-content-digest": DIGEST}),
                ("registry-1.docker.io", f"manifests/{CHILD}"): (_manifest(5), {}),
            }
        )
        with fake:
            resolved = images.resolve_trusted("python:9")
        self.assertEqual(resolved.image, f"docker.io/library/python@{DIGEST}")

    def test_images_without_linux_amd64_are_refused(self) -> None:
        fake, _ = self._registry(
            {("registry-1.docker.io", "manifests/1"): (_index(("linux", "arm64")), {"docker-content-digest": DIGEST})}
        )
        with fake, self.assertRaisesRegex(images.ImageNotAllowed, "linux/amd64"):
            images.resolve_trusted("vendor/tool:1")

    def test_oversized_images_are_refused(self) -> None:
        fake, _ = self._registry(
            {
                ("registry-1.docker.io", "manifests/1"): (_index(("linux", "amd64")), {"docker-content-digest": DIGEST}),
                ("registry-1.docker.io", f"manifests/{CHILD}"): (_manifest(3 * 1024**3), {}),
            }
        )
        with fake, patch.dict(os.environ, {"GVISOR_APP_MAX_IMAGE_GIB": "2"}), self.assertRaisesRegex(
            images.ImageNotAllowed, "limit is 2 GiB"
        ):
            images.resolve_trusted("vendor/big:1")

    def test_a_pinned_digest_must_match_what_the_registry_serves(self) -> None:
        other = "sha256:" + "d" * 64
        fake, _ = self._registry(
            {("registry-1.docker.io", f"manifests/{DIGEST}"): (_manifest(1), {"docker-content-digest": other})}
        )
        with fake, self.assertRaisesRegex(images.ImageNotAllowed, "different digest"):
            images.resolve_trusted(f"vendor/tool@{DIGEST}")

    def test_resolutions_are_cached(self) -> None:
        fake, calls = self._registry(
            {
                ("registry-1.docker.io", "manifests/1"): (_index(("linux", "amd64")), {"docker-content-digest": DIGEST}),
                ("registry-1.docker.io", f"manifests/{CHILD}"): (_manifest(1), {}),
            }
        )
        with fake:
            images.resolve_trusted("vendor/tool:1")
            images.resolve_trusted("vendor/tool:1")
        self.assertEqual(len(calls), 2)

    def test_private_ecr_uses_describe_images(self) -> None:
        ecr = MagicMock()
        ecr.describe_images.return_value = {"imageDetails": [{"imageDigest": DIGEST, "imageSizeInBytes": 42}]}
        with (
            patch.dict(os.environ, {"GVISOR_APP_TRUSTED_IMAGE_SOURCES": f"{ECR}/gvisor-sandbox-*"}),
            patch("boto3.client", return_value=ecr) as client,
        ):
            resolved = images.resolve_trusted(f"{ECR}/gvisor-sandbox-codex:latest")
        client.assert_called_once_with("ecr", region_name="us-east-1")
        ecr.describe_images.assert_called_once_with(
            registryId="045064753427", repositoryName="gvisor-sandbox-codex", imageIds=[{"imageTag": "latest"}]
        )
        self.assertEqual(resolved.image, f"{ECR}/gvisor-sandbox-codex@{DIGEST}")


class ServerImageChoiceTests(unittest.TestCase):
    def test_aliases_need_no_registry_lookup(self) -> None:
        with patch.object(images, "resolve_trusted") as resolve:
            self.assertEqual(server._allowed_image("python"), server.CPU_IMAGE_ALIASES["python"])
            self.assertEqual(server._allowed_gpu_image("cuda"), server.DEFAULT_GPU_IMAGE)
        resolve.assert_not_called()

    def test_trusted_references_are_pinned_for_cpu_and_gpu(self) -> None:
        pinned = images.ResolvedImage(f"docker.io/mathworks/matlab@{DIGEST}", 1)
        with patch.object(images, "resolve_trusted", return_value=pinned):
            self.assertEqual(server._allowed_image("mathworks/matlab:r2026b"), pinned.image)
            self.assertEqual(server._allowed_gpu_image("pytorch/pytorch:latest"), pinned.image)

    def test_refusal_explains_how_to_choose(self) -> None:
        with (
            patch.dict(os.environ, {"GVISOR_APP_TRUSTED_IMAGE_SOURCES": "docker.io/library/*"}),
            self.assertRaisesRegex(ValueError, "trusted source \\(docker.io/library/\\*\\)"),
        ):
            server._allowed_image("randomuser/miner:latest")

    def test_operator_catalog_alias_is_usable_and_listed(self) -> None:
        extra = [{"alias": "codex", "image": f"{ECR}/gvisor-sandbox-codex@{DIGEST}", "description": "Codex CLI"}]
        env = {
            "GVISOR_APP_IMAGE_CATALOG": json.dumps(extra),
            "GVISOR_APP_NEUTRAL_POOL_ENABLED": "true",
            "GVISOR_APP_NEUTRAL_POOL_IMAGES": "python,codex",
        }
        with patch.dict(os.environ, env), patch.object(images, "resolve_trusted") as resolve:
            self.assertEqual(server._allowed_image("codex"), f"{ECR}/gvisor-sandbox-codex@{DIGEST}")
            eligible = {"security_profile": "restricted", "memory_gib": 2, "workspace_size_gib": 4}
            # A catalog alias can be warm-pooled like the built-in ones...
            self.assertTrue(server._neutral_pool_eligible(image="codex", **eligible))
            # ...while an arbitrary trusted image is never pooled or resolved here.
            self.assertFalse(server._neutral_pool_eligible(image="python:3.13-slim", **eligible))
        resolve.assert_not_called()


class RegistryClientTests(unittest.TestCase):
    def test_token_is_never_forwarded_on_redirect(self) -> None:
        client = images._RegistryClient("registry-1.docker.io", "mathworks/matlab")
        client.token = "secret-token"
        seen = []

        class _Response:
            headers = {"Content-Type": "application/json"}

            def read(self, _limit):
                return b"{}"

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def urlopen(request, timeout):
            seen.append(request)
            return _Response()

        with patch("urllib.request.urlopen", urlopen):
            client.get("blobs/sha256:" + "c" * 64, accept="*/*")
        self.assertEqual(seen[0].unredirected_hdrs.get("Authorization"), "Bearer secret-token")
        self.assertNotIn("Authorization", seen[0].headers)

    def test_unexpected_registry_failures_become_clean_refusals(self) -> None:
        import urllib.error

        client = images._RegistryClient("registry-1.docker.io", "vendor/tool")
        error = urllib.error.HTTPError("https://x", 400, "Bad Request", {}, None)
        with patch("urllib.request.urlopen", side_effect=error), self.assertRaisesRegex(
            images.ImageNotAllowed, "could not verify"
        ):
            client.get("manifests/1", accept="*/*")
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")), self.assertRaisesRegex(
            images.ImageNotAllowed, "could not reach"
        ):
            client.get("manifests/1", accept="*/*")
