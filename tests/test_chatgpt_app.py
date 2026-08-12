from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from mcp.server.auth.provider import AccessToken

from gvisor_chatgpt_app import server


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
            self.assertEqual(server._allowed_image("python:3.12-slim"), "python:3.12-slim")
            with self.assertRaises(ValueError):
                server._allowed_image("untrusted/image:latest")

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
