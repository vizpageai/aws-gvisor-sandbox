from __future__ import annotations

import asyncio
import inspect
import os
import threading
import unittest
from unittest.mock import MagicMock, patch

from mcp.server.auth.provider import AccessToken

from gvisor_chatgpt_app import server
from gvisor_sandbox import SandboxStatus


class ChatGptAppTests(unittest.TestCase):
    def setUp(self) -> None:
        self.token = AccessToken(
            token="secret",
            client_id="chatgpt",
            scopes=["sandbox:read", "sandbox:write"],
            subject="user-123",
            claims={"iss": "https://identity.example"},
        )

    @patch("gvisor_chatgpt_app.server.get_access_token")
    def test_tenant_names_are_opaque_and_stable(self, get_token) -> None:
        get_token.return_value = self.token
        name = server._sandbox_name("analysis")
        self.assertRegex(name, r"^cgpt-[0-9a-f]{16}-analysis$")
        self.assertNotIn("user-123", name)
        self.assertEqual(name, server._sandbox_name("analysis"))

    @patch("gvisor_chatgpt_app.server.get_access_token")
    def test_s3_prefix_is_tenant_scoped(self, get_token) -> None:
        get_token.return_value = self.token
        self.assertRegex(server._s3_prefix("demo"), r"^users/[0-9a-f]{16}/sandboxes/demo$")

    def test_workspace_path_blocks_traversal(self) -> None:
        self.assertEqual(server._workspace_path("reports/result.txt"), "/workspace/reports/result.txt")
        with self.assertRaises(ValueError):
            server._workspace_path("../secret")
        with self.assertRaises(PermissionError):
            server._workspace_path(".codex/auth.json")
        with self.assertRaises(PermissionError):
            server._workspace_path(".codex/auth.json.tmp")

    def test_alias_validation(self) -> None:
        self.assertEqual(server._safe_alias("valid-123"), "valid-123")
        self.assertEqual(server._safe_alias("Upper"), "upper")
        for invalid in ("../bad", "a" * 31, "bad_name"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                server._safe_alias(invalid)

    def test_s3_artifact_prefix_blocks_traversal(self) -> None:
        self.assertEqual(server._artifact_prefix("reports/2026"), "reports/2026")
        self.assertEqual(server._artifact_prefix(""), "")
        for invalid in ("../other-user", "/absolute"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                server._artifact_prefix(invalid)

    def test_image_allowlist(self) -> None:
        with patch.dict(os.environ, {"GVISOR_APP_ALLOWED_IMAGES": "python:3.12-slim,python:3.13-slim"}):
            self.assertEqual(server._allowed_image("python:3.13-slim"), "python:3.13-slim")
            with self.assertRaises(ValueError):
                server._allowed_image("untrusted/image:latest")

    def test_cpu_language_aliases_resolve_to_digest_pinned_official_images(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            for alias, image in server.CPU_IMAGE_ALIASES.items():
                with self.subTest(alias=alias):
                    self.assertIn("docker.io/library/", image)
                    self.assertIn("@sha256:", image)
                    self.assertEqual(server._allowed_image(alias), image)

            self.assertEqual(server._allowed_image("node:24-slim"), server.CPU_IMAGE_ALIASES["node"])

    def test_gpu_image_allowlist(self) -> None:
        image = "pytorch/pytorch:2.7.1-cuda12.8-cudnn9-runtime"
        with patch.dict(os.environ, {"GVISOR_APP_ALLOWED_GPU_IMAGES": image}):
            self.assertEqual(server._allowed_gpu_image(image), image)
            with self.assertRaises(ValueError):
                server._allowed_gpu_image("untrusted/gpu:latest")

    def test_codex_image_is_digest_pinned_and_separately_allowlisted(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertIn("gvisor-sandbox-environments@sha256:", server.DEFAULT_CODEX_IMAGE)
            self.assertEqual(server._allowed_codex_image(server.DEFAULT_CODEX_IMAGE), server.DEFAULT_CODEX_IMAGE)
            with self.assertRaises(ValueError):
                server._allowed_codex_image(server.CPU_IMAGE_ALIASES["node"])

    def test_sandbox_storage_limits_size(self) -> None:
        with patch.dict(os.environ, {"GVISOR_APP_MAX_EBS_GIB": "20", "GVISOR_APP_STORAGE_CLASS": "gp2"}):
            storage = server._sandbox_storage(20)
            self.assertEqual(storage.size_gib, 20)
            self.assertEqual(storage.storage_class_name, "gp2")
            with self.assertRaises(ValueError):
                server._sandbox_storage(21)

    @patch("gvisor_chatgpt_app.server.get_access_token")
    def test_scope_enforcement(self, get_token) -> None:
        get_token.return_value = AccessToken(
            token="read-only",
            client_id="chatgpt",
            scopes=["sandbox:read"],
            subject="user-123",
        )
        server._require_scope("sandbox:read")
        with self.assertRaises(PermissionError):
            server._require_scope("sandbox:write")

    def test_auth_requires_explicit_configuration(self) -> None:
        with (
            patch.dict(os.environ, {"GVISOR_APP_RESOURCE_URL": "https://sandbox.example"}, clear=True),
            self.assertRaises(RuntimeError),
        ):
            server._auth()

    def test_custom_oauth_scopes(self) -> None:
        with patch.dict(
            os.environ,
            {
                "GVISOR_APP_READ_SCOPE": "https://sandbox.example/read",
                "GVISOR_APP_WRITE_SCOPE": "https://sandbox.example/write",
            },
        ):
            self.assertEqual(server._read_scope(), "https://sandbox.example/read")
            self.assertEqual(server._write_scope(), "https://sandbox.example/write")


class ChatGptAppAsyncTests(unittest.IsolatedAsyncioTestCase):
    def _status(self, phase: str = "Pending", ready: bool = False) -> SandboxStatus:
        return SandboxStatus(
            name="internal-name",
            namespace="default",
            phase=phase,
            ready=ready,
            node_name=None,
            runtime_class_name="gvisor",
            image="python:3.12-slim",
        )

    async def test_offload_preserves_signature_and_uses_worker_thread(self) -> None:
        main_thread = threading.get_ident()

        def blocking(value: str, count: int = 1) -> tuple[str, int, int]:
            return value, count, threading.get_ident()

        wrapped = server._offload(blocking)

        self.assertTrue(inspect.iscoroutinefunction(wrapped))
        self.assertEqual(inspect.signature(wrapped), inspect.signature(blocking))
        value, count, worker_thread = await wrapped("ok", count=2)
        self.assertEqual((value, count), ("ok", 2))
        self.assertNotEqual(worker_thread, main_thread)

    async def test_offloaded_work_does_not_block_event_loop(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def blocking() -> str:
            started.set()
            if not release.wait(timeout=2):
                raise TimeoutError("test worker was not released")
            return "done"

        task = asyncio.create_task(server._offload(blocking)())
        for _ in range(100):
            if started.is_set():
                break
            await asyncio.sleep(0.001)
        self.assertTrue(started.is_set())

        # This coroutine can still run while the synchronous worker is paused.
        await asyncio.wait_for(asyncio.sleep(0), timeout=0.1)
        self.assertFalse(task.done())
        release.set()
        self.assertEqual(await task, "done")

    async def test_every_registered_tool_is_async(self) -> None:
        with patch.dict(
            os.environ,
            {"GVISOR_APP_RESOURCE_URL": "https://sandbox.example", "GVISOR_APP_DEV_TOKEN": "secret"},
            clear=True,
        ):
            app = server.create_app()

        for tool in app._tool_manager.list_tools():
            with self.subTest(tool=tool.name):
                self.assertTrue(tool.is_async)
                self.assertTrue(inspect.iscoroutinefunction(tool.fn))

    async def test_lifecycle_tools_do_not_wait_for_kubernetes(self) -> None:
        platform = MagicMock()
        platform.create.return_value.status.return_value = self._status()
        platform.start.return_value = self._status()
        platform.stop.return_value = self._status(phase="Stopped")
        token = AccessToken(
            token="secret",
            client_id="chatgpt",
            scopes=["sandbox:read", "sandbox:write"],
            subject="user-123",
            claims={"iss": "https://identity.example"},
        )

        with (
            patch.dict(
                os.environ,
                {"GVISOR_APP_RESOURCE_URL": "https://sandbox.example", "GVISOR_APP_DEV_TOKEN": "secret"},
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=token),
            patch.object(server, "_platform", return_value=platform),
        ):
            app = server.create_app()
            await app.call_tool("create_sandbox", {"sandbox": "test", "security_profile": "developer"})
            await app.call_tool("start_sandbox", {"sandbox": "test"})
            await app.call_tool("stop_sandbox", {"sandbox": "test"})

        self.assertFalse(platform.create.call_args.kwargs["wait"])
        self.assertEqual(platform.create.call_args.args[1].security_profile.value, "developer")
        self.assertFalse(platform.start.call_args.kwargs["wait"])
        self.assertFalse(platform.stop.call_args.kwargs["wait"])

    async def test_codex_sandbox_uses_persistent_codex_home(self) -> None:
        platform = MagicMock()
        platform.create.return_value.status.return_value = self._status()
        token = AccessToken(
            token="secret",
            client_id="chatgpt",
            scopes=["sandbox:read", "sandbox:write"],
            subject="user-123",
            claims={"iss": "https://identity.example"},
        )
        with (
            patch.dict(
                os.environ,
                {"GVISOR_APP_RESOURCE_URL": "https://sandbox.example", "GVISOR_APP_DEV_TOKEN": "secret"},
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=token),
            patch.object(server, "_platform", return_value=platform),
        ):
            app = server.create_app()
            await app.call_tool("create_codex_sandbox", {"sandbox": "codex"})

        spec = platform.create.call_args.args[1]
        self.assertEqual(spec.env["CODEX_HOME"], "/workspace/.codex")
        self.assertEqual(spec.env["HOME"], "/workspace")
        self.assertEqual(spec.security_profile.value, "restricted")
        self.assertRegex(spec.ebs.pvc_name, r"^cgpt-[0-9a-f]{16}-codex-codex$")
        self.assertFalse(platform.create.call_args.kwargs["wait"])
