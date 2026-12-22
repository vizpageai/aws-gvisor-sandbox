from __future__ import annotations

import asyncio
import inspect
import json
import os
import threading
import time
import unittest
import urllib.parse
from unittest.mock import MagicMock, patch

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from mcp.server.auth.provider import AccessToken
from mcp.server.fastmcp.exceptions import ToolError
from starlette.testclient import TestClient

from gvisor_chatgpt_app import server
from gvisor_sandbox import GPU, EBSBlockStorage, EphemeralWorkspace, SandboxSpec, SandboxStatus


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
    def test_registered_tenant_uses_random_id_and_dedicated_namespace(self, get_token) -> None:
        get_token.return_value = self.token
        table = MagicMock()
        table.get_item.return_value = {}
        dynamodb = MagicMock()
        dynamodb.Table.return_value = table
        with (
            patch.dict(os.environ, {"GVISOR_APP_USER_TABLE": "users"}, clear=True),
            patch("boto3.resource", return_value=dynamodb),
            patch("secrets.token_hex", return_value="a" * 24),
        ):
            record = server._tenant_record()

        self.assertEqual(record["tenant_id"], "a" * 24)
        self.assertEqual(record["namespace"], f"tenant-{'a' * 24}")
        stored = table.put_item.call_args.kwargs["Item"]
        self.assertNotIn("user-123", repr(stored))
        self.assertNotIn("https://identity.example", repr(stored))

    @patch("gvisor_chatgpt_app.server.get_access_token")
    def test_existing_s3_user_keeps_prefix_but_moves_to_tenant_namespace(self, get_token) -> None:
        get_token.return_value = self.token
        table = MagicMock()
        table.get_item.return_value = {}
        dynamodb = MagicMock()
        dynamodb.Table.return_value = table
        s3 = MagicMock()
        s3.list_objects_v2.return_value = {"Contents": [{"Key": "legacy"}]}
        with (
            patch.dict(
                os.environ,
                {"GVISOR_APP_USER_TABLE": "users", "GVISOR_APP_S3_BUCKET": "artifacts"},
                clear=True,
            ),
            patch("boto3.resource", return_value=dynamodb),
            patch.object(server, "_s3_client", return_value=s3),
        ):
            record = server._tenant_record()

        self.assertEqual(record["tenant_id"], "c2adeaed6ed66c8b")
        self.assertEqual(record["namespace"], "tenant-c2adeaed6ed66c8b")

    @patch("gvisor_chatgpt_app.server.get_access_token")
    def test_tenant_registry_is_briefly_cached_per_authenticated_identity(self, get_token) -> None:
        get_token.return_value = self.token
        table = MagicMock()
        table.get_item.return_value = {
            "Item": {
                "identity_hash": "identity",
                "tenant_id": "a" * 24,
                "namespace": f"tenant-{'a' * 24}",
                "status": "active",
            }
        }
        dynamodb = MagicMock()
        dynamodb.Table.return_value = table
        server._TENANT_RECORD_CACHE.set(None)
        try:
            with (
                patch.dict(
                    os.environ,
                    {
                        "GVISOR_APP_USER_TABLE": "users",
                        "GVISOR_APP_TENANT_RECORD_CACHE_SECONDS": "2",
                    },
                    clear=True,
                ),
                patch("boto3.resource", return_value=dynamodb),
            ):
                first = server._tenant_record()
                second = server._tenant_record()
        finally:
            server._TENANT_RECORD_CACHE.set(None)

        self.assertEqual(first, second)
        table.get_item.assert_called_once()

    @patch("gvisor_chatgpt_app.server.get_access_token")
    def test_s3_prefix_is_tenant_scoped(self, get_token) -> None:
        get_token.return_value = self.token
        self.assertRegex(server._s3_prefix("demo"), r"^users/[0-9a-f]{16}/sandboxes/demo$")

    def test_internal_sandbox_prefix_and_gateway_tokens_are_scoped(self) -> None:
        first = "cgpt-0123456789abcdef-demo"
        second = "cgpt-0123456789abcdef-other"
        with patch.dict(os.environ, {"GVISOR_APP_STORAGE_SIGNING_SECRET": "s" * 32}):
            token = server._storage_token(first)
            self.assertEqual(server._internal_s3_prefix(first), "users/0123456789abcdef/sandboxes/demo")
            self.assertTrue(server._storage_request_allowed(first, f"Bearer {token}"))
            self.assertFalse(server._storage_request_allowed(second, f"Bearer {token}"))
            self.assertFalse(server._storage_request_allowed(first, None))
        with self.assertRaises(ValueError):
            server._internal_s3_prefix("unscoped-sandbox")

    def test_storage_capability_is_signed_scoped_and_expires(self) -> None:
        sandbox = "cgpt-0123456789abcdef-demo"
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_STORAGE_SIGNING_SECRET": "s" * 32,
                    "GVISOR_APP_STORAGE_TOKEN_TTL_SECONDS": "900",
                },
                clear=True,
            ),
            patch.object(server.time, "time", return_value=1_800_000_000),
        ):
            token = server._storage_token(sandbox)
            claims = server.jwt.decode(
                token,
                options={"verify_signature": False},
                algorithms=["HS256"],
            )

        self.assertEqual(claims["sub"], sandbox)
        self.assertEqual(claims["tenant"], "0123456789abcdef")
        self.assertEqual(claims["exp"] - claims["iat"], 900)
        self.assertIn("jti", claims)

    def test_neutral_quota_uses_an_expiring_atomic_slot(self) -> None:
        table = MagicMock()
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_USER_TABLE": "users",
                    "GVISOR_APP_TENANT_MAX_SANDBOXES": "5",
                },
                clear=True,
            ),
            patch.object(server, "_tenant_id", return_value="a" * 24),
            patch.object(server, "_tenant_table", return_value=table),
        ):
            slot = server._acquire_neutral_quota("demo")
            server._release_neutral_quota("demo", slot)

        self.assertEqual(slot, "0")
        put = table.put_item.call_args.kwargs
        self.assertEqual(put["Item"]["record_type"], "neutral_sandbox_slot")
        self.assertEqual(put["Item"]["sandbox"], "demo")
        self.assertIn("expires_at < :now", put["ConditionExpression"])
        delete = table.delete_item.call_args.kwargs
        self.assertEqual(delete["ConditionExpression"], "sandbox = :sandbox")

    def test_internal_user_home_prefix_is_tenant_scoped(self) -> None:
        self.assertEqual(
            server._internal_user_s3_prefix("cgpt-0123456789abcdef-demo"),
            "users/0123456789abcdef/home",
        )

    def test_user_storage_resolves_cross_az_replacement_pvc(self) -> None:
        original = MagicMock()
        original.metadata.name = "storage-default"
        original.metadata.deletion_timestamp = None
        original.metadata.labels = {
            "gvisor-sandbox/owner": "tenant-a",
            "gvisor-sandbox/storage": "default",
            "gvisor-sandbox/kind": "user-storage",
        }
        migrated = MagicMock()
        migrated.metadata.name = "sandbox-xaz-123"
        migrated.metadata.deletion_timestamp = None
        migrated.metadata.labels = {
            **original.metadata.labels,
            "sandbox.gvisor.dev/migrated": "true",
        }
        core = MagicMock()
        core.list_namespaced_persistent_volume_claim.return_value.items = [original, migrated]
        platform = MagicMock(namespace="tenant-a")
        platform._core_api.return_value = core

        with (
            patch.object(server, "_platform", return_value=platform),
            patch.object(server, "_tenant_id", return_value="tenant-a"),
        ):
            resolved = server._find_user_storage_claim("default")

        self.assertIs(resolved, migrated)
        selector = core.list_namespaced_persistent_volume_claim.call_args.kwargs[
            "label_selector"
        ]
        self.assertIn("gvisor-sandbox/owner=tenant-a", selector)

    def test_ensure_user_storage_waits_for_terminating_claim_then_recreates(self) -> None:
        terminating = MagicMock()
        terminating.metadata.name = "storage-default"
        terminating.metadata.deletion_timestamp = "2026-08-26T00:00:00Z"
        terminating.metadata.labels = {
            "gvisor-sandbox/owner": "tenant-a",
            "gvisor-sandbox/storage": "default",
            "gvisor-sandbox/kind": "user-storage",
        }
        fresh = MagicMock()
        fresh.metadata.name = "storage-default"
        fresh.metadata.deletion_timestamp = None
        fresh.metadata.labels = dict(terminating.metadata.labels)
        fresh.spec.resources.requests = {"storage": "8Gi"}
        fresh.spec.storage_class_name = "gvisor-gp3-encrypted"
        core = MagicMock()
        core.list_namespaced_persistent_volume_claim.side_effect = [
            MagicMock(items=[terminating]),
            MagicMock(items=[terminating]),
            MagicMock(items=[]),
            MagicMock(items=[]),
        ]
        core.read_namespaced_persistent_volume_claim.return_value = fresh
        platform = MagicMock(namespace="tenant-a")
        platform._core_api.return_value = core

        with (
            patch.object(server, "_platform", return_value=platform),
            patch.object(server, "_tenant_id", return_value="tenant-a"),
            patch.object(server.time, "monotonic", return_value=1.0),
            patch.object(server.time, "sleep"),
        ):
            volume = server._ensure_user_storage("default", 8, provision_tenant=False)

        self.assertEqual(volume.pvc_name, "storage-default")
        core.create_namespaced_persistent_volume_claim.assert_called_once()

    def test_ensure_user_storage_reports_claim_still_terminating(self) -> None:
        terminating = MagicMock()
        terminating.metadata.name = "storage-default"
        terminating.metadata.deletion_timestamp = "2026-08-26T00:00:00Z"
        core = MagicMock()
        core.list_namespaced_persistent_volume_claim.return_value.items = [terminating]
        platform = MagicMock(namespace="tenant-a")
        platform._core_api.return_value = core

        with (
            patch.object(server, "_platform", return_value=platform),
            patch.object(server, "_tenant_id", return_value="tenant-a"),
            patch.object(server.time, "monotonic", side_effect=[1.0, 22.0]),
            patch.dict(
                os.environ,
                {"GVISOR_APP_STORAGE_RECONCILE_TIMEOUT_SECONDS": "20"},
                clear=True,
            ),
            self.assertRaisesRegex(RuntimeError, "still being deleted.*retry"),
        ):
            server._ensure_user_storage("default", 8, provision_tenant=False)

    def test_tenant_policy_allows_eks_dns_service_ip(self) -> None:
        core = MagicMock()
        networking = MagicMock()
        with (
            patch.object(
                server,
                "_tenant_record",
                return_value={"tenant_id": "a" * 24, "namespace": f"tenant-{'a' * 24}"},
            ),
            patch.object(server, "_ensure_user_storage"),
            patch("kubernetes.config.load_kube_config"),
            patch("kubernetes.client.CoreV1Api", return_value=core),
            patch("kubernetes.client.NetworkingV1Api", return_value=networking),
            patch.dict(os.environ, {"GVISOR_APP_DNS_SERVICE_CIDR": "172.20.0.10/32"}, clear=True),
        ):
            server._ensure_tenant_resources()

        policy = networking.create_namespaced_network_policy.call_args.args[1]
        dns_peers = policy.spec.egress[0].to
        self.assertEqual(dns_peers[1].ip_block.cidr, "172.20.0.10/32")
        self.assertEqual(policy.spec.ingress, [])

    def test_current_tenant_infrastructure_skips_expensive_reconciliation(self) -> None:
        record = {
            "identity_hash": "identity",
            "tenant_id": "a" * 24,
            "namespace": f"tenant-{'a' * 24}",
            "status": "active",
            "tenant_resources_status": "active",
            "tenant_resources_version": server.TENANT_RESOURCES_VERSION,
            "tenant_resources_plan": "advanced",
        }
        with (
            patch.object(server, "_tenant_record", return_value=record),
            patch.object(server, "_ensure_user_storage") as ensure_storage,
            patch("kubernetes.config.load_kube_config") as load_config,
            patch.dict(os.environ, {}, clear=True),
        ):
            resolved = server._ensure_tenant_resources()

        self.assertEqual(resolved, record)
        ensure_storage.assert_not_called()
        load_config.assert_not_called()

    def test_sandbox_cpu_ceiling_is_16_except_advanced(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            for name in ("free", "personal", "builder"):
                self.assertEqual(server.max_sandbox_cpu(server.PLANS[name]), 16)
                self.assertEqual(server._sandbox_cpu_request(server.PLANS[name], "python", 16), "16")
                with self.assertRaisesRegex(PermissionError, "Advanced plan allows up to 64"):
                    server._sandbox_cpu_request(server.PLANS[name], "python", 32)
            self.assertEqual(server.max_sandbox_cpu(server.PLANS["advanced"]), 64)
            self.assertEqual(server._sandbox_cpu_request(server.PLANS["advanced"], "python", 64), "64")
            self.assertEqual(server._sandbox_cpu_request(server.PLANS["advanced"], "python", None), "500m")
            with self.assertRaises(ValueError):
                server._sandbox_cpu_request(server.PLANS["advanced"], "python", 3)

    def test_billable_cpu_rounds_reservations_up_to_whole_vcpus(self) -> None:
        self.assertEqual(server._billable_cpu("500m"), 1)
        self.assertEqual(server._billable_cpu("1"), 1)
        self.assertEqual(server._billable_cpu("16"), 16)
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(server.hourly_rate_microusd(cpu=16, memory_gib=2), 16 * 80_000)
            self.assertEqual(server.hourly_rate_microusd(cpu=1, memory_gib=16), 8 * 80_000)

    def test_tenant_cpu_quota_admits_the_largest_sandbox_with_sidecars(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            for name, plan in server.PLANS.items():
                quota = server._tenant_resource_quota(plan)
                largest = server.max_sandbox_cpu(plan) + 1
                self.assertGreaterEqual(float(quota["requests.cpu"]), largest, name)
                self.assertGreaterEqual(float(quota["limits.cpu"]), largest, name)
                # No account may hold 80 vCPU or more at once.
                self.assertLess(float(quota["requests.cpu"]), 80, name)
                self.assertLess(float(quota["limits.cpu"]), 80, name)

    def test_advanced_tenant_quota_matches_plan_concurrency(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            quota = server._tenant_resource_quota(server.PLANS["advanced"])

        self.assertEqual(quota["pods"], "25")
        self.assertEqual(quota["persistentvolumeclaims"], "20")
        self.assertEqual(quota["requests.storage"], "500Gi")
        self.assertGreaterEqual(int(quota["pods"]), server.PLANS["advanced"].concurrent_sandboxes)

    def test_tenant_pod_capacity_fails_before_deployment(self) -> None:
        platform = MagicMock()
        quota = MagicMock()
        quota.status.hard = {"pods": "25"}
        quota.status.used = {"pods": "25"}
        platform._core_api.return_value.read_namespaced_resource_quota.return_value = quota
        platform.namespace = "tenant-a"

        with self.assertRaisesRegex(PermissionError, "used 25 of 25"):
            server._require_tenant_pod_capacity(platform)

    def test_kubernetes_client_pool_is_cached_per_tenant_namespace(self) -> None:
        server._platform_for_namespace.cache_clear()
        try:
            with (
                patch.object(server, "_tenant_namespace", return_value="tenant-a"),
                patch.dict(
                    os.environ,
                    {
                        "GVISOR_APP_CHECKPOINT_RESTORE": "true",
                        "GVISOR_APP_CHECKPOINT_HELPER_IMAGE": "helper@sha256:test",
                    },
                    clear=True,
                ),
            ):
                first = server._platform()
                second = server._platform()
        finally:
            server._platform_for_namespace.cache_clear()

        self.assertIs(first, second)
        self.assertEqual(first.namespace, "tenant-a")

        with patch.object(server, "_tenant_namespace", return_value="tenant-b"):
            third = server._platform()
        self.assertIsNot(first, third)
        server._platform_for_namespace.cache_clear()

    def test_tenant_policy_allows_only_shared_trusted_database_gateway(self) -> None:
        core = MagicMock()
        apps = MagicMock()
        apps.list_namespaced_deployment.return_value.items = []
        networking = MagicMock()
        policy_api = MagicMock()
        database_result = MagicMock(
            tenant_id="a" * 24,
            database_name=f"tenant_{'a' * 24}",
            role_name=f"tenant_{'a' * 24}",
            secret_arn="arn:secret",
            url=f"postgresql://user:password@database.internal:5432/tenant_{'a' * 24}",
        )
        with (
            patch.object(
                server,
                "_tenant_record",
                return_value={"identity_hash": "i", "tenant_id": "a" * 24, "namespace": f"tenant-{'a' * 24}"},
            ),
            patch.object(server, "_ensure_user_storage"),
            patch.object(server, "_ensure_tenant_database", return_value=database_result),
            patch.object(
                server,
                "reconcile_database_gateway",
                return_value=MagicMock(environment=MagicMock(return_value={}), proxy=MagicMock(return_value=MagicMock())),
            ),
            patch.object(server, "_platform"),
            patch("kubernetes.config.load_kube_config"),
            patch("kubernetes.client.CoreV1Api", return_value=core),
            patch("kubernetes.client.AppsV1Api", return_value=apps),
            patch("kubernetes.client.NetworkingV1Api", return_value=networking),
            patch("kubernetes.client.PolicyV1Api", return_value=policy_api),
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_DATABASE_ENABLED": "true",
                    "GVISOR_APP_DATABASE_GATEWAY_ENABLED": "true",
                    "GVISOR_APP_DATABASE_GATEWAY_IMAGE": "gateway@sha256:test",
                    "GVISOR_APP_DATABASE_VPC_CIDR": "10.42.0.0/16",
                },
                clear=True,
            ),
        ):
            server._ensure_tenant_resources()

        policy = networking.create_namespaced_network_policy.call_args.args[1]
        database_rule = policy.spec.egress[-1]
        peer, legacy_peer = database_rule.to
        self.assertEqual(
            peer.namespace_selector.match_labels["kubernetes.io/metadata.name"],
            "gvisor-database-gateway",
        )
        self.assertEqual(
            peer.pod_selector.match_labels,
            {
                "sandbox.gvisor.dev/database-gateway": "true",
                "sandbox.gvisor.dev/gateway-scope": "shared",
            },
        )
        self.assertEqual(legacy_peer.pod_selector.match_labels["gvisor-sandbox/tenant"], "a" * 24)
        self.assertEqual(database_rule.ports[0].port, 5432)
        core.delete_namespaced_secret.assert_called_once_with(
            "tenant-postgres", f"tenant-{'a' * 24}"
        )

    @patch("gvisor_chatgpt_app.server.get_access_token")
    def test_sandbox_storage_environment_is_provider_neutral(self, get_token) -> None:
        get_token.return_value = self.token
        with patch.dict(
            os.environ,
            {
                "GVISOR_APP_S3_BUCKET": "artifacts",
                "GVISOR_APP_STORAGE_SIGNING_SECRET": "s" * 32,
                "GVISOR_APP_SANDBOX_STORAGE_ENDPOINT": "http://storage/storage/v1",
            },
            clear=True,
        ):
            env = server._sandbox_s3_env("demo")
        self.assertIn("/cgpt-c2adeaed6ed66c8b-demo/home", env["SANDBOX_STORAGE_ENDPOINT"])
        self.assertIn("/cgpt-c2adeaed6ed66c8b-demo/objects", env["SANDBOX_ARTIFACT_STORAGE_ENDPOINT"])
        self.assertIn("SANDBOX_STORAGE_TOKEN", env)
        # JWT signatures are random base64url and can coincidentally contain a
        # provider-name substring; inspect only the user-visible configuration.
        public_environment = str({key: value for key, value in env.items() if key != "SANDBOX_STORAGE_TOKEN"}).lower()
        for private_term in ("aws", "amazon", "gvisor", "ec2", "s3"):
            self.assertNotIn(private_term, public_environment)

    def test_workspace_path_blocks_traversal(self) -> None:
        self.assertEqual(server._workspace_path("reports/result.txt"), "/workspace/reports/result.txt")
        self.assertEqual(server._workspace_path("/workspace/reports/result.txt"), "/workspace/reports/result.txt")
        with self.assertRaisesRegex(ValueError, "stay within /workspace"):
            server._workspace_path("/etc/passwd")
        with self.assertRaises(ValueError):
            server._workspace_path("../secret")
        with self.assertRaises(PermissionError):
            server._workspace_path(".codex/auth.json")
        with self.assertRaises(PermissionError):
            server._workspace_path(".codex/auth.json.tmp")

    def test_deployment_build_runs_from_selected_workspace_directory(self) -> None:
        command = server._command_in_workspace(
            "/workspace/my app",
            ["python", "-m", "pip", "install", "-r", "requirements.txt"],
        )

        self.assertEqual(command[:2], ["sh", "-c"])
        self.assertIn("cd -- '/workspace/my app'", command[2])
        self.assertIn("exec python -m pip install -r requirements.txt", command[2])

    def test_deployment_start_command_is_rebased_to_release_root(self) -> None:
        self.assertEqual(
            server._production_start_command(
                "/workspace/aurora-flask",
                ["python", "/workspace/aurora-flask/app.py"],
            ),
            ["python", "/workspace/app.py"],
        )
        self.assertEqual(
            server._production_start_command(
                "/workspace/aurora-flask",
                ["sh", "-c", "python /workspace/aurora-flask/app.py --name aurora-flask"],
            ),
            ["sh", "-c", "python /workspace/app.py --name aurora-flask"],
        )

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

    def test_content_types_are_inferred_and_headers_are_validated(self) -> None:
        self.assertEqual(server._content_type("site/index.html"), "text/html")
        self.assertEqual(server._content_type("asset.unknown-extension"), "application/octet-stream")
        with self.assertRaises(ValueError):
            server._content_type("index.html", "text/html\r\nX-Evil: true")

    def test_public_policy_and_support_pages_are_available_without_auth(self) -> None:
        with patch.dict(
            os.environ,
            {
                "GVISOR_APP_RESOURCE_URL": "https://sandbox.example/mcp",
                "GVISOR_APP_DEV_TOKEN": "secret",
                "GVISOR_APP_SUPPORT_EMAIL": "help@example.com",
            },
            clear=True,
        ):
            app = server.create_app()
            with TestClient(app.streamable_http_app()) as client:
                for path in ("/privacy", "/terms", "/acceptable-use", "/support"):
                    with self.subTest(path=path):
                        response = client.get(path)
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
                        self.assertIn("help@example.com", response.text)
                privacy = client.get("/privacy")
                self.assertIn("retained for 14 days", privacy.text)
                self.assertIn("retained for up to 90 days", privacy.text)
                self.assertIn("job and run history is retained for 30 days", privacy.text)

    def test_publication_assets_and_domain_challenge(self) -> None:
        base = {
            "GVISOR_APP_RESOURCE_URL": "https://atl.example/mcp",
            "GVISOR_APP_DEV_TOKEN": "secret",
        }
        with patch.dict(os.environ, base, clear=True):
            app = server.create_app()
            with TestClient(app.streamable_http_app()) as client:
                missing = client.get("/.well-known/openai-apps-challenge")
                logo = client.get("/assets/atl-sandbox-logo.svg")
            self.assertEqual(missing.status_code, 404)
            self.assertEqual(logo.status_code, 200)
            self.assertEqual(logo.headers["content-type"], "image/svg+xml")
            self.assertIn("ATL Sandbox", logo.text)

        token = "openai-domain-verification-example_123"
        with patch.dict(
            os.environ,
            {**base, "GVISOR_APP_OPENAI_DOMAIN_VERIFICATION_TOKEN": token},
            clear=True,
        ):
            app = server.create_app()
            with TestClient(app.streamable_http_app()) as client:
                response = client.get("/.well-known/openai-apps-challenge")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.text, token)
            self.assertEqual(response.headers["cache-control"], "no-store")

    def test_dynamic_client_registration_returns_the_public_client_for_allowed_redirects(self) -> None:
        oidc_key_pem = (
            ec.generate_private_key(ec.SECP256R1())
            .private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
            .decode()
        )
        environment = {
            "GVISOR_APP_OIDC_SIGNING_PRIVATE_KEY": oidc_key_pem,
            "GVISOR_APP_RESOURCE_URL": "https://atl.example/mcp",
            "GVISOR_APP_DEV_TOKEN": "secret",
            "GVISOR_APP_OAUTH_METADATA_ISSUER": "https://atl.example",
            "GVISOR_APP_OAUTH_ISSUER": "https://identity.example/pool",
            "GVISOR_APP_COGNITO_DOMAIN": "https://login.example.com",
            "GVISOR_APP_COGNITO_CLIENT_ID": "public-client",
            "GVISOR_APP_READ_SCOPE": "https://atl.example/mcp/read",
            "GVISOR_APP_WRITE_SCOPE": "https://atl.example/mcp/write",
        }
        callback = "https://chatgpt.com/connector/oauth/qzGZj6OCLH0A"
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(server, "JwtTokenVerifier", return_value=MagicMock()),
        ):
            app = server.create_app()
            with TestClient(app.streamable_http_app(), base_url="https://atl.example") as client:
                metadata = client.get("/.well-known/oauth-authorization-server").json()
                ok = client.post(
                    "/oauth/register",
                    json={
                        "client_name": "ChatGPT",
                        "redirect_uris": [callback],
                        "grant_types": ["authorization_code", "refresh_token"],
                        "response_types": ["code"],
                        "token_endpoint_auth_method": "none",
                        "scope": "openid https://atl.example/mcp/read admin",
                    },
                )
                rejected = {
                    "redirect": client.post("/oauth/register", json={"redirect_uris": ["https://attacker.example/cb"]}),
                    "confidential": client.post(
                        "/oauth/register",
                        json={"redirect_uris": [callback], "token_endpoint_auth_method": "client_secret_basic"},
                    ),
                    "grant": client.post(
                        "/oauth/register", json={"redirect_uris": [callback], "grant_types": ["client_credentials"]}
                    ),
                    "missing": client.post("/oauth/register", json={"client_name": "x"}),
                    "form": client.post("/oauth/register", data={"redirect_uris": callback}),
                    "loopback": client.post(
                        "/oauth/register", json={"redirect_uris": ["http://localhost:3118/callback"]}
                    ),
                }
                claude = client.post(
                    "/oauth/register",
                    json={"client_name": "Claude", "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]},
                )

        self.assertEqual(metadata["registration_endpoint"], "https://atl.example/oauth/register")
        self.assertEqual(ok.status_code, 201)
        registration = ok.json()
        self.assertEqual(registration["client_id"], "public-client")
        self.assertNotIn("client_secret", registration)
        self.assertEqual(registration["token_endpoint_auth_method"], "none")
        self.assertEqual(registration["redirect_uris"], [callback])
        self.assertEqual(registration["scope"], "openid https://atl.example/mcp/read")
        self.assertEqual(ok.headers["cache-control"], "no-store")
        self.assertEqual(rejected["redirect"].json()["error"], "invalid_redirect_uri")
        for name in ("confidential", "grant", "form"):
            with self.subTest(name=name):
                self.assertEqual(rejected[name].status_code, 400)
                self.assertEqual(rejected[name].json()["error"], "invalid_client_metadata")
        self.assertEqual(rejected["missing"].json()["error"], "invalid_redirect_uri")
        # Hosted Claude apps register with their fixed callback; Claude Code's loopback ports are refused.
        self.assertEqual(claude.status_code, 201)
        self.assertEqual(claude.json()["client_id"], "public-client")
        self.assertEqual(rejected["loopback"].json()["error"], "invalid_redirect_uri")

    def test_atl_oauth_metadata_advertises_pkce_and_login_forwards_safely(self) -> None:
        oidc_key = ec.generate_private_key(ec.SECP256R1())
        oidc_key_pem = oidc_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
        environment = {
            "GVISOR_APP_RESOURCE_URL": "https://atl.example/mcp",
            "GVISOR_APP_DEV_TOKEN": "secret",
            "GVISOR_APP_OAUTH_METADATA_ISSUER": "https://atl.example",
            "GVISOR_APP_OAUTH_ISSUER": "https://identity.example/pool",
            "GVISOR_APP_COGNITO_DOMAIN": "https://login.example.com",
            "GVISOR_APP_COGNITO_CLIENT_ID": "public-client",
            "GVISOR_APP_OIDC_SIGNING_PRIVATE_KEY": oidc_key_pem,
            "GVISOR_APP_READ_SCOPE": "https://atl.example/mcp/read",
            "GVISOR_APP_WRITE_SCOPE": "https://atl.example/mcp/write",
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(server, "JwtTokenVerifier", return_value=MagicMock()),
        ):
            app = server.create_app()
            with TestClient(app.streamable_http_app(), base_url="https://atl.example") as client:
                metadata = client.get("/.well-known/oauth-authorization-server")
                oidc_metadata = client.get("/.well-known/openid-configuration")
                jwks = client.get("/oauth/jwks.json")
                protected = client.get("/.well-known/oauth-protected-resource/mcp")
                bare_login = client.get("/login", follow_redirects=False)
                login = client.get(
                    "/login",
                    params={
                        "client_id": "public-client",
                        "response_type": "code",
                        "redirect_uri": "https://chatgpt.com/connector/oauth/qzGZj6OCLH0A",
                        "scope": (
                            "openid email profile https://atl.example/mcp/read "
                            "https://atl.example/mcp/write"
                        ),
                        "resource": "https://atl.example/mcp",
                        "state": "review-state",
                        "code_challenge": "A" * 43,
                        "code_challenge_method": "S256",
                    },
                    follow_redirects=False,
                )
                mcp_only_login = client.get(
                    "/login",
                    params={
                        "client_id": "public-client",
                        "response_type": "code",
                        "redirect_uri": "https://chatgpt.com/connector/oauth/qzGZj6OCLH0A",
                        "scope": "https://atl.example/mcp/read https://atl.example/mcp/write",
                        "resource": "https://atl.example/mcp",
                        "state": "review-state",
                        "code_challenge": "A" * 43,
                        "code_challenge_method": "S256",
                    },
                    follow_redirects=False,
                )
                invalid = client.get(
                    "/login",
                    params={
                        "client_id": "public-client",
                        "response_type": "code",
                        "redirect_uri": "https://attacker.example/callback",
                        "scope": "openid email",
                        "resource": "https://atl.example/mcp",
                        "state": "review-state",
                        "code_challenge": "A" * 43,
                        "code_challenge_method": "S256",
                    },
                    follow_redirects=False,
                )

        self.assertEqual(metadata.status_code, 200)
        self.assertEqual(metadata.json()["issuer"], "https://atl.example/")
        self.assertEqual(metadata.json()["authorization_endpoint"], "https://atl.example/login")
        self.assertEqual(metadata.json()["token_endpoint"], "https://atl.example/oauth/token")
        self.assertEqual(metadata.json()["jwks_uri"], "https://atl.example/oauth/jwks.json")
        self.assertEqual(metadata.json()["code_challenge_methods_supported"], ["S256"])
        self.assertEqual(metadata.json()["token_endpoint_auth_methods_supported"], ["none"])
        self.assertEqual(metadata.json()["id_token_signing_alg_values_supported"], ["ES256"])
        self.assertEqual(oidc_metadata.json(), metadata.json())
        self.assertEqual(jwks.status_code, 200)
        self.assertEqual(jwks.json()["keys"][0]["alg"], "ES256")
        self.assertEqual(protected.status_code, 200)
        self.assertEqual(protected.json()["authorization_servers"], ["https://atl.example/"])
        self.assertEqual(
            protected.json()["scopes_supported"],
            ["openid", "email", "https://atl.example/mcp/read", "https://atl.example/mcp/write"],
        )
        self.assertEqual(bare_login.status_code, 303)
        self.assertEqual(bare_login.headers["location"], "/dashboard/login")
        self.assertEqual(login.status_code, 302)
        target = urllib.parse.urlparse(login.headers["location"])
        self.assertEqual(f"{target.scheme}://{target.netloc}{target.path}", "https://login.example.com/oauth2/authorize")
        forwarded = urllib.parse.parse_qs(target.query)
        self.assertEqual(forwarded["code_challenge_method"], ["S256"])
        self.assertEqual(forwarded["resource"], ["https://atl.example/mcp"])
        self.assertEqual(mcp_only_login.status_code, 302)
        self.assertEqual(invalid.status_code, 400)

    def test_atl_oidc_broker_resigns_cognito_id_token_and_preserves_access_token(self) -> None:
        oidc_key = ec.generate_private_key(ec.SECP256R1())
        oidc_key_pem = oidc_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
        cognito_key = ec.generate_private_key(ec.SECP256R1())
        now = int(time.time())
        upstream_id_token = jwt.encode(
            {
                "iss": "https://identity.example/pool",
                "aud": "public-client",
                "sub": "user-123",
                "token_use": "id",
                "email": "user@example.com",
                "email_verified": True,
                "nonce": "request-nonce",
                "iat": now,
                "exp": now + 3600,
            },
            cognito_key,
            algorithm="ES256",
            headers={"kid": "cognito-key"},
        )
        response = MagicMock()
        response.status = 200
        response.read.return_value = json.dumps(
            {
                "access_token": "cognito-access-token",
                "id_token": upstream_id_token,
                "token_type": "Bearer",
                "expires_in": 3600,
            }
        ).encode()
        response.__enter__.return_value = response
        upstream_jwks = MagicMock()
        upstream_jwks.get_signing_key_from_jwt.return_value = MagicMock(key=cognito_key.public_key())
        environment = {
            "GVISOR_APP_RESOURCE_URL": "https://atl.example/mcp",
            "GVISOR_APP_OAUTH_METADATA_ISSUER": "https://atl.example",
            "GVISOR_APP_OAUTH_ISSUER": "https://identity.example/pool",
            "GVISOR_APP_COGNITO_DOMAIN": "https://login.example.com",
            "GVISOR_APP_COGNITO_CLIENT_ID": "public-client",
            "GVISOR_APP_OIDC_SIGNING_PRIVATE_KEY": oidc_key_pem,
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(server.urllib.request, "urlopen", return_value=response),
            patch.object(server, "_oidc_upstream_jwks", return_value=upstream_jwks),
        ):
            status, payload = server._exchange_chatgpt_code(
                {
                    "grant_type": "authorization_code",
                    "client_id": "public-client",
                    "redirect_uri": "https://chatgpt.com/connector/oauth/callback",
                    "code": "one-time-code",
                    "code_verifier": "A" * 43,
                    "resource": "https://atl.example/mcp",
                }
            )

        self.assertEqual(status, 200)
        self.assertEqual(payload["access_token"], "cognito-access-token")
        claims = jwt.decode(
            payload["id_token"],
            oidc_key.public_key(),
            algorithms=["ES256"],
            audience="public-client",
            issuer="https://atl.example/",
        )
        self.assertEqual(claims["sub"], "user-123")
        self.assertEqual(claims["email"], "user@example.com")
        self.assertEqual(claims["nonce"], "request-nonce")

    def test_publication_mode_removes_ineligible_tools_and_marks_destructive_actions(self) -> None:
        environment = {
            "GVISOR_APP_RESOURCE_URL": "https://atl.example/mcp",
            "GVISOR_APP_DEV_TOKEN": "secret",
        }
        with patch.dict(os.environ, environment, clear=True):
            app = server.create_app()
            tools = asyncio.run(app.list_tools())

        by_name = {tool.name: tool for tool in tools}
        self.assertTrue(server.PUBLIC_PLUGIN_EXCLUDED_TOOLS.isdisjoint(by_name))
        self.assertIn("download_object_artifact", by_name)
        self.assertIn("download_workspace_artifact", by_name)
        self.assertIn("publish_static_website", by_name)
        for name in (
            "run_python",
            "run_command",
            "write_workspace_file",
            "write_object_storage_text",
            "save_workspace_file_to_object_storage",
            "download_workspace_artifact",
            "write_object_text_artifact",
            "cancel_automation_run",
            "stop_sandbox",
        ):
            with self.subTest(name=name):
                self.assertFalse(by_name[name].annotations.readOnlyHint)
                self.assertTrue(by_name[name].annotations.destructiveHint)
        for tool in tools:
            with self.subTest(tool=tool.name):
                annotations = tool.annotations
                self.assertIsNotNone(annotations)
                for hint in (annotations.readOnlyHint, annotations.destructiveHint, annotations.openWorldHint):
                    self.assertIsInstance(hint, bool)
                self.assertEqual(annotations.title, tool.title)
                self.assertTrue((tool.description or "").strip())
                self.assertNotRegex(tool.description, r"(?i)\b(upgrade|purchase|buy|checkout|pricing)\b")

        with patch.dict(
            os.environ,
            {**environment, "GVISOR_APP_MCP_PUBLICATION_MODE": "false"},
            clear=True,
        ):
            private_app = server.create_app()
            private_names = {tool.name for tool in asyncio.run(private_app.list_tools())}
        self.assertTrue(server.PUBLIC_PLUGIN_EXCLUDED_TOOLS.issubset(private_names))

    def test_private_catalog_keeps_complete_product_surface(self) -> None:
        environment = {
            "GVISOR_APP_RESOURCE_URL": "https://atl.example/mcp",
            "GVISOR_APP_DEV_TOKEN": "secret",
            "GVISOR_APP_MCP_PUBLICATION_MODE": "false",
            "GVISOR_APP_PUBLIC_APPS_ENABLED": "true",
            "GVISOR_APP_PUBLIC_APP_PREVIEWS_ENABLED": "true",
            "GVISOR_APP_PUBLIC_APP_DEPLOYMENTS_ENABLED": "true",
            "GVISOR_APP_PUBLIC_APP_SCALING_ENABLED": "true",
        }
        with patch.dict(os.environ, environment, clear=True):
            names = {tool.name for tool in server.create_app()._tool_manager.list_tools()}

        expected = {
            "register_user",
            "list_sandboxes",
            "get_sandbox",
            "create_sandbox",
            "create_gpu_sandbox",
            "start_sandbox",
            "stop_sandbox",
            "delete_sandbox",
            "list_gpu_types",
            "list_sandbox_environments",
            "run_python",
            "run_command",
            "get_command_result",
            "start_terminal_session",
            "read_terminal_session",
            "write_terminal_session",
            "read_workspace_file",
            "write_workspace_file",
            "list_object_artifacts",
            "save_workspace_file_to_object_storage",
            "download_workspace_artifact",
            "download_object_artifact",
            "publish_static_website",
            "create_sandbox_automation",
            "submit_sandbox_job",
            "list_sandbox_jobs",
            "list_automation_runs",
            "get_user_database",
            "get_billing_account",
            "purchase_compute_credits",
            "create_codex_sandbox",
            "start_codex_device_login",
            "list_public_apps",
            "expose_sandbox_app",
            "deploy_sandbox_app",
            "scale_deployed_app",
            "configure_deployed_app",
            "delete_deployed_app",
        }
        self.assertEqual(expected.difference(names), set())

    def test_add_credits_is_offered_on_the_landing_page_and_dashboard(self) -> None:
        with patch.dict(
            os.environ,
            {
                "GVISOR_APP_RESOURCE_URL": "https://sandbox.example/mcp",
                "GVISOR_APP_DEV_TOKEN": "secret",
                "GVISOR_APP_DASHBOARD_SESSION_SECRET": "d" * 32,
            },
            clear=True,
        ):
            app = server.create_app()
            with TestClient(app.streamable_http_app(), base_url="https://sandbox.example") as client:
                home = client.get("/")
                credits = client.get("/dashboard/credits", follow_redirects=False)
            dashboard = server._dashboard_html()

        self.assertIn('class="credit-band"', home.text)
        self.assertEqual(home.text.count('href="/dashboard/credits"'), 4)
        self.assertIn('id="credit-amount"', dashboard)
        # Signed-out visitors sign in first and are remembered for the credits card.
        self.assertEqual(credits.status_code, 303)
        self.assertEqual(credits.headers["location"], "/dashboard/login")
        cookie = credits.headers["set-cookie"]
        self.assertIn("atl_after_login=credits", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("Path=/dashboard", cookie)
        self.assertIn('id="add-credits-stat"', dashboard)
        self.assertIn('id="credits"', dashboard)
        for amount in (5, 10, 25):
            self.assertIn('class="credit-pack buy-credit', dashboard)
            self.assertIn(f'data-amount="{amount}"', dashboard)
        # The credits card lives in the billing panel, after the plan overview.
        panel = dashboard[dashboard.index('id="billing-panel"'):dashboard.index('id="ebs-panel"')]
        self.assertIn('id="credits"', panel)
        self.assertLess(panel.index('class="sub-overview"'), panel.index('id="credits"'))

    def test_product_home_is_public_but_dashboard_data_requires_login(self) -> None:
        with patch.dict(
            os.environ,
            {
                "GVISOR_APP_RESOURCE_URL": "https://sandbox.example/mcp",
                "GVISOR_APP_DEV_TOKEN": "secret",
                "GVISOR_APP_DASHBOARD_SESSION_SECRET": "d" * 32,
            },
            clear=True,
        ):
            app = server.create_app()
            with TestClient(app.streamable_http_app(), base_url="https://sandbox.example") as client:
                home = client.get("/")
                dashboard = client.get("/dashboard", follow_redirects=False)
                api = client.get("/dashboard/api/overview")
                font = client.get("/assets/fonts/inter-latin.woff2")
                missing_font = client.get("/assets/fonts/..%2Fdashboard.js")
                privacy = client.get("/privacy")
                field = client.get("/assets/field.js")
                photos = [client.get(f"/assets/photos/use-{key}.webp")
                          for key in ("apps", "models", "research", "studio", "science", "agents")]
                missing_photo = client.get("/assets/photos/..%2Fdashboard.css")

        for photo in photos:
            self.assertEqual(photo.status_code, 200)
            self.assertEqual(photo.headers["content-type"], "image/webp")
            self.assertEqual(photo.content[8:12], b"WEBP")
        self.assertEqual(missing_photo.status_code, 404)
        self.assertEqual(home.status_code, 200)
        self.assertIn("Give your AI agent", home.text)
        self.assertIn('id="pricing"', home.text)
        self.assertIn("$0.80 compute credit", home.text)
        self.assertIn("$7 compute credit", home.text)
        self.assertIn("$20 compute credit", home.text)
        self.assertIn("$35 compute credit", home.text)
        self.assertIn("Unlimited single-run duration", home.text)
        self.assertIn('data-panel="billing-panel"', server._dashboard_html())
        self.assertIn("Manage billing", server._dashboard_html())
        self.assertIn("default-src 'none'", home.headers["content-security-policy"])
        self.assertIn("font-src 'self'", home.headers["content-security-policy"])
        self.assertEqual(field.status_code, 200)
        self.assertIn("javascript", field.headers["content-type"])
        self.assertEqual(font.status_code, 200)
        self.assertEqual(font.headers["content-type"], "font/woff2")
        self.assertEqual(font.content[:4], b"wOF2")
        self.assertEqual(missing_font.status_code, 404)
        self.assertTrue(privacy.headers["content-type"].startswith("text/html"))
        self.assertIn("frame-ancestors 'none'", privacy.headers["content-security-policy"])
        self.assertEqual(dashboard.status_code, 303)
        self.assertEqual(dashboard.headers["location"], "/dashboard/login")
        self.assertEqual(api.status_code, 401)
        self.assertEqual(api.json(), {"error": "authentication required"})

    def test_dashboard_login_uses_authorization_code_pkce_and_secure_cookie(self) -> None:
        with patch.dict(
            os.environ,
            {
                "GVISOR_APP_RESOURCE_URL": "https://sandbox.example/mcp",
                "GVISOR_APP_DEV_TOKEN": "secret",
                "GVISOR_APP_DASHBOARD_SESSION_SECRET": "d" * 32,
                "GVISOR_APP_COGNITO_DOMAIN": "login.example.com",
                "GVISOR_APP_COGNITO_CLIENT_ID": "public-client",
                "GVISOR_APP_DASHBOARD_CALLBACK_URL": "https://sandbox.example/dashboard/callback",
            },
            clear=True,
        ):
            app = server.create_app()
            with TestClient(app.streamable_http_app(), base_url="https://sandbox.example") as client:
                response = client.get("/dashboard/login", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        location = response.headers["location"]
        self.assertTrue(location.startswith("https://login.example.com/oauth2/authorize?"))
        query = urllib.parse.parse_qs(urllib.parse.urlparse(location).query)
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertIn("code_challenge", query)
        self.assertNotIn("client_secret", query)
        cookie = response.headers["set-cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("Secure", cookie)
        self.assertIn("SameSite=lax", cookie)

    def test_dashboard_session_is_encrypted_and_tenant_data_uses_verified_token(self) -> None:
        platform = MagicMock(namespace="tenant-test")
        platform.list.return_value = []
        claim = MagicMock()
        claim.metadata.name = "storage-default"
        claim.metadata.labels = {"gvisor-sandbox/storage": "default"}
        claim.spec.resources.requests = {"storage": "8Gi"}
        claim.spec.access_modes = ["ReadWriteOncePod"]
        claim.status.phase = "Bound"
        platform._core_api.return_value.list_namespaced_persistent_volume_claim.return_value.items = [claim]
        platform.storage_consumers.return_value = [f"cgpt-{'a' * 24}-demo"]
        record = {"tenant_id": "a" * 24, "namespace": "tenant-" + "a" * 24, "status": "active"}
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example/mcp",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_DASHBOARD_SESSION_SECRET": "d" * 32,
                },
                clear=True,
            ),
            patch.object(server, "_tenant_record", return_value=record),
            patch.object(server, "_platform", return_value=platform),
        ):
            sealed = server._dashboard_seal({"access_token": "secret"})
            self.assertNotIn("secret", sealed)
            app = server.create_app()
            with TestClient(app.streamable_http_app(), base_url="https://sandbox.example") as client:
                client.cookies.set(server._DASHBOARD_SESSION_COOKIE, sealed, path="/dashboard")
                response = client.get("/dashboard/api/overview")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["sandboxes"], [])
        self.assertEqual(response.json()["storage"][0]["active_sandboxes"], ["demo"])
        self.assertNotIn("tenant_id", response.text)
        self.assertNotIn("a" * 24, response.text)

    def test_dashboard_billing_portal_requires_same_origin_and_uses_authenticated_customer(self) -> None:
        record = {
            "identity_hash": "identity",
            "tenant_id": "a" * 24,
            "namespace": "tenant-" + "a" * 24,
            "stripe_customer_id": "cus_live",
        }
        stripe = MagicMock()
        stripe.billing_portal.Session.create.return_value = {
            "url": "https://billing.stripe.com/session/live"
        }
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example/mcp",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_DASHBOARD_SESSION_SECRET": "d" * 32,
                    "GVISOR_APP_BILLING_ENABLED": "true",
                    "GVISOR_APP_STRIPE_PORTAL_CONFIGURATION_ID": "bpc_live",
                    "GVISOR_APP_BILLING_PORTAL_RETURN_URL": "https://sandbox.example/billing/success",
                    "STRIPE_SECRET_KEY": "rk_live_secret",
                },
                clear=True,
            ),
            patch.object(server, "_tenant_record", return_value=record),
            patch.object(server, "stripe_client_module", return_value=stripe),
        ):
            app = server.create_app()
            sealed = server._dashboard_seal({"access_token": "secret"})
            with TestClient(app.streamable_http_app(), base_url="https://sandbox.example") as client:
                client.cookies.set(server._DASHBOARD_SESSION_COOKIE, sealed, path="/dashboard")
                rejected = client.post("/dashboard/api/billing/portal", json={})
                response = client.post(
                    "/dashboard/api/billing/portal",
                    json={},
                    headers={"Origin": "https://sandbox.example"},
                )

        self.assertEqual(rejected.status_code, 403)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["portal_url"],
            "https://billing.stripe.com/session/live",
        )
        stripe.billing_portal.Session.create.assert_called_once_with(
            customer="cus_live",
            configuration="bpc_live",
            return_url="https://sandbox.example/billing/success",
        )

    def test_dashboard_advanced_promotion_is_preapplied_server_side(self) -> None:
        record = {
            "identity_hash": "identity",
            "tenant_id": "a" * 24,
            "namespace": "tenant-" + "a" * 24,
            "stripe_customer_id": "cus_live",
        }
        stripe = MagicMock()
        stripe.checkout.Session.create.return_value = {
            "url": "https://checkout.stripe.com/live",
            "expires_at": 123,
        }
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example/mcp",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_DASHBOARD_SESSION_SECRET": "d" * 32,
                    "GVISOR_APP_BILLING_ENABLED": "true",
                    "GVISOR_APP_STRIPE_ADVANCED_PRICE_ID": "price_advanced",
                    "GVISOR_APP_STRIPE_ADVANCED_PROMOTION_CODE": "ADVANCED-FREE",
                    "GVISOR_APP_STRIPE_ADVANCED_PROMOTION_CODE_ID": "promo_advanced",
                    "GVISOR_APP_BILLING_SUCCESS_URL": "https://sandbox.example/billing/success",
                    "GVISOR_APP_BILLING_CANCEL_URL": "https://sandbox.example/billing/cancel",
                    "STRIPE_SECRET_KEY": "rk_live_secret",
                },
                clear=True,
            ),
            patch.object(server, "_tenant_record", return_value=record),
            patch.object(server, "stripe_client_module", return_value=stripe),
        ):
            app = server.create_app()
            sealed = server._dashboard_seal({"access_token": "secret"})
            with TestClient(app.streamable_http_app(), base_url="https://sandbox.example") as client:
                client.cookies.set(server._DASHBOARD_SESSION_COOKIE, sealed, path="/dashboard")
                response = client.post(
                    "/dashboard/api/billing/checkout",
                    json={"plan": "advanced", "promotion_code": " advanced-free "},
                    headers={"Origin": "https://sandbox.example"},
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["checkout_url"], "https://checkout.stripe.com/live")
        checkout = stripe.checkout.Session.create.call_args.kwargs
        self.assertEqual(checkout["discounts"], [{"promotion_code": "promo_advanced"}])
        self.assertNotIn("allow_promotion_codes", checkout)
        self.assertIn("-advanced-", checkout["idempotency_key"])

    def test_dashboard_promotion_code_is_rejected_for_other_plans(self) -> None:
        record = {
            "identity_hash": "identity",
            "tenant_id": "a" * 24,
            "namespace": "tenant-" + "a" * 24,
            "stripe_customer_id": "cus_live",
        }
        stripe = MagicMock()
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example/mcp",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_DASHBOARD_SESSION_SECRET": "d" * 32,
                    "GVISOR_APP_BILLING_ENABLED": "true",
                    "GVISOR_APP_STRIPE_PERSONAL_PRICE_ID": "price_personal",
                    "GVISOR_APP_STRIPE_ADVANCED_PROMOTION_CODE": "ADVANCED-FREE",
                    "GVISOR_APP_STRIPE_ADVANCED_PROMOTION_CODE_ID": "promo_advanced",
                    "GVISOR_APP_BILLING_SUCCESS_URL": "https://sandbox.example/billing/success",
                    "GVISOR_APP_BILLING_CANCEL_URL": "https://sandbox.example/billing/cancel",
                    "STRIPE_SECRET_KEY": "rk_live_secret",
                },
                clear=True,
            ),
            patch.object(server, "_tenant_record", return_value=record),
            patch.object(server, "stripe_client_module", return_value=stripe),
        ):
            app = server.create_app()
            sealed = server._dashboard_seal({"access_token": "secret"})
            with TestClient(app.streamable_http_app(), base_url="https://sandbox.example") as client:
                client.cookies.set(server._DASHBOARD_SESSION_COOKIE, sealed, path="/dashboard")
                response = client.post(
                    "/dashboard/api/billing/checkout",
                    json={"plan": "personal", "promotion_code": "ADVANCED-FREE"},
                    headers={"Origin": "https://sandbox.example"},
                )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "promotion code is not valid for this plan")
        stripe.checkout.Session.create.assert_not_called()

    def test_after_login_destination_only_allows_known_targets(self) -> None:
        self.assertEqual(server._after_login_destination(None), "/dashboard")
        self.assertEqual(server._after_login_destination("credits"), "/dashboard#credits")
        self.assertEqual(
            server._after_login_destination("subscribe:builder:year"),
            "/dashboard/subscribe?plan=builder&interval=year",
        )
        for bad in ("subscribe:free:month", "subscribe:builder:week", "subscribe:builder", "https://evil.example", "subscribe:builder:year:x"):
            self.assertEqual(server._after_login_destination(bad), "/dashboard", bad)

    def _subscribe(self, path, *, signed_in, stripe=None, record_extra=None):
        record = {
            "identity_hash": "identity",
            "tenant_id": "a" * 24,
            "namespace": "tenant-" + "a" * 24,
            "stripe_customer_id": "cus_live",
            **(record_extra or {}),
        }
        if stripe is None:
            stripe = MagicMock()
            stripe.checkout.Session.create.return_value = {"url": "https://checkout.stripe.com/c/pay/cs_live_1", "expires_at": 1}
        env = {
            "GVISOR_APP_RESOURCE_URL": "https://sandbox.example/mcp",
            "GVISOR_APP_DEV_TOKEN": "secret",
            "GVISOR_APP_DASHBOARD_SESSION_SECRET": "d" * 32,
            "GVISOR_APP_BILLING_ENABLED": "true",
            "GVISOR_APP_STRIPE_BUILDER_PRICE_ID": "price_builder_month",
            "GVISOR_APP_STRIPE_BUILDER_YEARLY_PRICE_ID": "price_builder_year",
            "GVISOR_APP_BILLING_SUCCESS_URL": "https://sandbox.example/billing/success",
            "GVISOR_APP_BILLING_CANCEL_URL": "https://sandbox.example/billing/cancel",
            "STRIPE_SECRET_KEY": "rk_live_secret",
        }
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(server, "_tenant_record", return_value=record),
            patch.object(server, "stripe_client_module", return_value=stripe),
        ):
            app = server.create_app()
            with TestClient(app.streamable_http_app(), base_url="https://sandbox.example") as client:
                if signed_in:
                    client.cookies.set(
                        server._DASHBOARD_SESSION_COOKIE, server._dashboard_seal({"access_token": "secret"}), path="/dashboard"
                    )
                response = client.get(path, follow_redirects=False)
        return response, stripe

    def test_pricing_link_goes_straight_to_checkout_when_signed_in(self) -> None:
        response, stripe = self._subscribe("/dashboard/subscribe?plan=builder&interval=year", signed_in=True)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "https://checkout.stripe.com/c/pay/cs_live_1")
        checkout = stripe.checkout.Session.create.call_args.kwargs
        self.assertEqual(checkout["line_items"], [{"price": "price_builder_year", "quantity": 1}])

    def test_pricing_link_remembers_the_plan_through_sign_in(self) -> None:
        response, stripe = self._subscribe("/dashboard/subscribe?plan=builder&interval=month", signed_in=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/dashboard/login")
        cookie = response.headers["set-cookie"]
        self.assertIn("atl_after_login=", cookie)
        self.assertIn("subscribe:builder:month", cookie)
        self.assertIn("HttpOnly", cookie)
        stripe.checkout.Session.create.assert_not_called()

    def test_pricing_link_rejects_bad_plans_and_existing_subscribers(self) -> None:
        response, stripe = self._subscribe("/dashboard/subscribe?plan=free&interval=month", signed_in=True)
        self.assertEqual(response.headers["location"], "/#pricing")
        stripe.checkout.Session.create.assert_not_called()
        response, stripe = self._subscribe(
            "/dashboard/subscribe?plan=builder", signed_in=True,
            record_extra={"stripe_subscription_id": "sub_1", "billing_subscription_status": "active"},
        )
        self.assertEqual(response.headers["location"], "/dashboard?notice=subscribed#billing")
        stripe.checkout.Session.create.assert_not_called()

    def test_pricing_link_never_redirects_off_stripe(self) -> None:
        stripe = MagicMock()
        stripe.checkout.Session.create.return_value = {"url": "https://evil.example/pay", "expires_at": 1}
        response, _ = self._subscribe("/dashboard/subscribe?plan=builder", signed_in=True, stripe=stripe)
        self.assertEqual(response.headers["location"], "/dashboard?notice=checkout#billing")

    def _launch_checkout(self, body, *, record_extra=None, now=1_799_000_000, extra_env=None):
        record = {
            "identity_hash": "identity",
            "tenant_id": "a" * 24,
            "namespace": "tenant-" + "a" * 24,
            "stripe_customer_id": "cus_live",
            **(record_extra or {}),
        }
        stripe = MagicMock()
        stripe.checkout.Session.create.return_value = {"url": "https://checkout.stripe.com/live", "expires_at": 1}
        env = {
            "GVISOR_APP_RESOURCE_URL": "https://sandbox.example/mcp",
            "GVISOR_APP_DEV_TOKEN": "secret",
            "GVISOR_APP_DASHBOARD_SESSION_SECRET": "d" * 32,
            "GVISOR_APP_BILLING_ENABLED": "true",
            "GVISOR_APP_STRIPE_PERSONAL_PRICE_ID": "price_personal_month",
            "GVISOR_APP_STRIPE_PERSONAL_YEARLY_PRICE_ID": "price_personal_year",
            "GVISOR_APP_STRIPE_ADVANCED_PRICE_ID": "price_advanced_month",
            "GVISOR_APP_STRIPE_ADVANCED_YEARLY_PRICE_ID": "price_advanced_year",
            "GVISOR_APP_STRIPE_ADVANCED_PROMOTION_CODE": "ADVANCED-FREE",
            "GVISOR_APP_STRIPE_ADVANCED_PROMOTION_CODE_ID": "promo_advanced",
            "GVISOR_APP_LAUNCH_OFFER_ENDS_AT": "1799136000",
            "GVISOR_APP_LAUNCH_OFFER_MONTHLY_COUPON_ID": "launch-monthly",
            "GVISOR_APP_LAUNCH_OFFER_YEARLY_COUPON_ID": "launch-yearly",
            "GVISOR_APP_BILLING_SUCCESS_URL": "https://sandbox.example/billing/success",
            "GVISOR_APP_BILLING_CANCEL_URL": "https://sandbox.example/billing/cancel",
            "STRIPE_SECRET_KEY": "rk_live_secret",
            **(extra_env or {}),
        }
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(server, "_tenant_record", return_value=record),
            patch.object(server, "stripe_client_module", return_value=stripe),
            patch("gvisor_chatgpt_app.billing.time.time", return_value=now),
        ):
            app = server.create_app()
            sealed = server._dashboard_seal({"access_token": "secret"})
            with TestClient(app.streamable_http_app(), base_url="https://sandbox.example") as client:
                client.cookies.set(server._DASHBOARD_SESSION_COOKIE, sealed, path="/dashboard")
                response = client.post(
                    "/dashboard/api/billing/checkout", json=body, headers={"Origin": "https://sandbox.example"}
                )
        call = stripe.checkout.Session.create.call_args
        return response, (call.kwargs if call else None)

    def test_annual_checkout_applies_the_yearly_launch_coupon_only(self) -> None:
        response, checkout = self._launch_checkout({"plan": "personal", "billing_interval": "year"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["launch_offer_applied"])
        self.assertEqual(checkout["line_items"], [{"price": "price_personal_year", "quantity": 1}])
        self.assertEqual(checkout["discounts"], [{"coupon": "launch-yearly"}])
        self.assertNotIn("allow_promotion_codes", checkout)
        self.assertEqual(checkout["subscription_data"]["metadata"]["billing_interval"], "year")

    def test_monthly_checkout_applies_the_monthly_launch_coupon(self) -> None:
        _, checkout = self._launch_checkout({"plan": "personal"})
        self.assertEqual(checkout["line_items"][0]["price"], "price_personal_month")
        self.assertEqual(checkout["discounts"], [{"coupon": "launch-monthly"}])

    def test_launch_offer_is_for_a_first_subscription_only(self) -> None:
        _, checkout = self._launch_checkout(
            {"plan": "personal"}, record_extra={"stripe_subscription_id": "sub_old", "billing_subscription_status": "canceled"}
        )
        self.assertNotIn("discounts", checkout)
        self.assertNotIn("allow_promotion_codes", checkout)

    def test_launch_offer_ends_at_the_deadline(self) -> None:
        response, checkout = self._launch_checkout({"plan": "personal", "billing_interval": "year"}, now=1_799_136_000)
        self.assertFalse(response.json()["launch_offer_applied"])
        self.assertNotIn("discounts", checkout)
        self.assertNotIn("allow_promotion_codes", checkout)

    def test_promotion_code_replaces_the_launch_offer_and_never_stacks(self) -> None:
        _, checkout = self._launch_checkout({"plan": "advanced", "promotion_code": "advanced-free"})
        self.assertEqual(checkout["discounts"], [{"promotion_code": "promo_advanced"}])
        response, checkout = self._launch_checkout(
            {"plan": "advanced", "promotion_code": "advanced-free", "billing_interval": "year"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertIsNone(checkout)

    def test_checkout_rejects_unknown_billing_interval(self) -> None:
        for interval in ("week", 12, None, "YEAR"):
            response, checkout = self._launch_checkout({"plan": "personal", "billing_interval": interval})
            self.assertEqual(response.status_code, 400, interval)
            self.assertIsNone(checkout)

    def test_dashboard_sells_credit_packs_without_the_mcp_tool(self) -> None:
        record = {
            "identity_hash": "identity",
            "tenant_id": "a" * 24,
            "namespace": "tenant-" + "a" * 24,
            "stripe_customer_id": "cus_live",
        }
        stripe = MagicMock()
        stripe.checkout.Session.create.return_value = {"url": "https://checkout.stripe.com/credit", "expires_at": 1}
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example/mcp",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_DASHBOARD_SESSION_SECRET": "d" * 32,
                    "GVISOR_APP_BILLING_ENABLED": "true",
                    "GVISOR_APP_STRIPE_CREDIT_10_PRICE_ID": "price_credit_10",
                    "GVISOR_APP_STRIPE_CREDIT_PRODUCT_ID": "prod_credit",
                    "GVISOR_APP_BILLING_SUCCESS_URL": "https://sandbox.example/billing/success",
                    "GVISOR_APP_BILLING_CANCEL_URL": "https://sandbox.example/billing/cancel",
                    "STRIPE_SECRET_KEY": "rk_live_secret",
                },
                clear=True,
            ),
            patch.object(server, "_tenant_record", return_value=record),
            patch.object(server, "stripe_client_module", return_value=stripe),
        ):
            app = server.create_app()
            # Publication mode (the default) hides the MCP credit tool...
            self.assertNotIn("purchase_compute_credits", {tool.name for tool in asyncio.run(app.list_tools())})
            sealed = server._dashboard_seal({"access_token": "secret"})
            with TestClient(app.streamable_http_app(), base_url="https://sandbox.example") as client:
                client.cookies.set(server._DASHBOARD_SESSION_COOKIE, sealed, path="/dashboard")
                origin = {"Origin": "https://sandbox.example"}
                rejected = [
                    client.post("/dashboard/api/billing/credits", json=body, headers=origin).status_code
                    for body in (
                        {"amount_usd": 0.99},
                        {"amount_usd": 1000.01},
                        {"amount_usd": 12.345},
                        {"amount_usd": "10"},
                        {"amount_usd": True},
                        {"amount_usd": 10, "extra": 1},
                        {},
                    )
                ]
                cross_site = client.post(
                    "/dashboard/api/billing/credits",
                    json={"amount_usd": 10},
                    headers={"Origin": "https://evil.example"},
                )
                # ...so the website is where credit is bought.
                response = client.post("/dashboard/api/billing/credits", json={"amount_usd": 10}, headers=origin)
                pack_checkout = stripe.checkout.Session.create.call_args.kwargs
                custom = client.post("/dashboard/api/billing/credits", json={"amount_usd": 42.5}, headers=origin)
                custom_checkout = stripe.checkout.Session.create.call_args.kwargs

        self.assertEqual(rejected, [400] * 7)
        self.assertEqual(cross_site.status_code, 403)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["checkout_url"], "https://checkout.stripe.com/credit")
        checkout = pack_checkout
        self.assertEqual(stripe.checkout.Session.create.call_count, 2)
        self.assertEqual(checkout["line_items"], [{"price": "price_credit_10", "quantity": 1}])
        # Any other amount is priced inline on the same credit product.
        self.assertEqual(custom.status_code, 200)
        self.assertEqual(custom.json()["credit_usd"], 42.5)
        self.assertEqual(
            custom_checkout["line_items"],
            [{"price_data": {"currency": "usd", "unit_amount": 4250, "product": "prod_credit"}, "quantity": 1}],
        )
        self.assertEqual(custom_checkout["metadata"]["credit_cents"], "4250")
        self.assertEqual(checkout["metadata"]["credit_cents"], "1000")
        self.assertEqual(checkout["metadata"]["kind"], "compute_credit")

    def test_dashboard_s3_preview_is_bounded_to_authenticated_home_prefix(self) -> None:
        s3 = MagicMock()
        s3.get_object.return_value = {"Body": MagicMock()}
        s3.get_object.return_value["Body"].read.return_value = b"hello"
        record = {"tenant_id": "a" * 24, "namespace": "tenant-" + "a" * 24, "status": "active"}
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example/mcp",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_DASHBOARD_SESSION_SECRET": "d" * 32,
                    "GVISOR_APP_S3_BUCKET": "artifacts",
                },
                clear=True,
            ),
            patch.object(server, "_tenant_record", return_value=record),
            patch.object(server, "_s3_client", return_value=s3),
        ):
            app = server.create_app()
            sealed = server._dashboard_seal({"access_token": "secret"})
            with TestClient(app.streamable_http_app(), base_url="https://sandbox.example") as client:
                client.cookies.set(server._DASHBOARD_SESSION_COOKIE, sealed, path="/dashboard")
                response = client.get("/dashboard/api/s3/text", params={"path": "notes/readme.txt"})
                traversal = client.get("/dashboard/api/s3/text", params={"path": "../victim/secret"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["content"], "hello")
        self.assertEqual(
            s3.get_object.call_args.kwargs["Key"],
            f"users/{'a' * 24}/home/notes/readme.txt",
        )
        self.assertEqual(traversal.status_code, 400)

    def test_sandbox_gateway_put_is_token_and_prefix_scoped(self) -> None:
        s3 = MagicMock()
        sandbox_name = "cgpt-0123456789abcdef-demo"
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example/mcp",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_S3_BUCKET": "artifacts",
                    "GVISOR_APP_STORAGE_SIGNING_SECRET": "s" * 32,
                },
                clear=True,
            ),
            patch.object(server, "_s3_client", return_value=s3),
        ):
            app = server.create_app()
            token = server._storage_token(sandbox_name)
            with TestClient(app.streamable_http_app()) as client:
                unauthorized = client.put(
                    f"/storage/v1/{sandbox_name}/objects/site/index.html",
                    content=b"denied",
                )
                uploaded = client.put(
                    f"/storage/v1/{sandbox_name}/objects/site/index.html",
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "text/html"},
                    content=b"<h1>Hello</h1>",
                )

        self.assertEqual(unauthorized.status_code, 401)
        self.assertEqual(uploaded.status_code, 200)
        self.assertEqual(
            s3.put_object.call_args.kwargs["Key"],
            "users/0123456789abcdef/sandboxes/demo/site/index.html",
        )
        self.assertNotIn("AWS_ACCESS_KEY_ID", s3.put_object.call_args.kwargs)

    def test_private_artifact_download_is_a_tenant_scoped_s3_url(self) -> None:
        s3 = MagicMock()
        s3.generate_presigned_url.return_value = "https://artifacts.example/flowers.png?signature=temporary"
        tenant = {
            "tenant_id": "a" * 24,
            "namespace": "tenant-" + "a" * 24,
            "status": "active",
        }
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_RESOURCE_URL": "https://atl.example/mcp",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_S3_BUCKET": "artifacts",
                },
                clear=True,
            ),
            patch.object(server, "_tenant_record", return_value=tenant),
            patch.object(server, "_s3_client", return_value=s3),
        ):
            url = server._artifact_download_url(
                "demo",
                "render/flowers.png",
                expires_seconds=300,
            )

        self.assertEqual(url, "https://artifacts.example/flowers.png?signature=temporary")
        self.assertEqual(
            s3.generate_presigned_url.call_args.kwargs["Params"]["Key"],
            f"users/{'a' * 24}/sandboxes/demo/render/flowers.png",
        )
        self.assertEqual(s3.generate_presigned_url.call_args.kwargs["ExpiresIn"], 300)
        self.assertIn("attachment", s3.generate_presigned_url.call_args.kwargs["Params"]["ResponseContentDisposition"])

    def test_explicit_s3_gateway_streams_large_artifact_as_multipart(self) -> None:
        s3 = MagicMock()
        s3.create_multipart_upload.return_value = {"UploadId": "upload-1"}
        s3.upload_part.return_value = {"ETag": '"part"'}
        sandbox_name = "cgpt-0123456789abcdef-demo"
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example/mcp",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_S3_BUCKET": "artifacts",
                    "GVISOR_APP_STORAGE_SIGNING_SECRET": "s" * 32,
                    "GVISOR_APP_MAX_S3_ARTIFACT_BYTES": str(9 * 1024**2),
                },
                clear=True,
            ),
            patch.object(server, "_s3_client", return_value=s3),
        ):
            app = server.create_app()
            token = server._storage_token(sandbox_name)
            with TestClient(app.streamable_http_app()) as client:
                response = client.put(
                    f"/storage/v1/{sandbox_name}/objects/manual/workspace.tar.gz",
                    headers={"Authorization": f"Bearer {token}"},
                    content=b"x" * (8 * 1024**2 + 1),
                )

        self.assertEqual(response.status_code, 200)
        s3.create_multipart_upload.assert_called_once()
        self.assertEqual(s3.upload_part.call_count, 2)
        s3.complete_multipart_upload.assert_called_once()
        s3.put_object.assert_not_called()

    def test_image_allowlist(self) -> None:
        with patch.dict(os.environ, {"GVISOR_APP_ALLOWED_IMAGES": "python:3.12-slim,python:3.13-slim"}):
            self.assertEqual(server._allowed_image("python:3.13-slim"), "python:3.13-slim")
            with self.assertRaises(ValueError):
                server._allowed_image("untrusted/image:latest")

    def test_cpu_environment_aliases_resolve_to_digest_pinned_images(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            for alias, image in server.CPU_IMAGE_ALIASES.items():
                with self.subTest(alias=alias):
                    self.assertIn("@sha256:", image)
                    self.assertEqual(server._allowed_image(alias), image)

            for alias in ("python", "node", "cpp", "rust"):
                self.assertIn("docker.io/library/", server.CPU_IMAGE_ALIASES[alias])

            self.assertEqual(server._allowed_image("node:24-slim"), server.CPU_IMAGE_ALIASES["node"])
            self.assertEqual(server._allowed_image("blender"), server.BLENDER_IMAGE)

    def test_blender_cpu_request_has_render_baseline(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(server._cpu_request_for_image("python"), "500m")
            self.assertEqual(server._cpu_request_for_image("blender"), "1")
        with patch.dict(os.environ, {"GVISOR_APP_BLENDER_CPU_REQUEST": "2"}, clear=True):
            self.assertEqual(server._cpu_request_for_image("blender"), "2")

    def test_blender_neutral_pool_profile_matches_claim_resources(self) -> None:
        # A real platform: disposable_pool_key is pure, and a mock would make
        # the seeded-key assertion below pass vacuously.
        platform = server.SandboxPlatform(namespace="gvisor-instant-pool")
        with (
            patch.dict(
                os.environ,
                {
                    "KUBERNETES_SERVICE_HOST": "kubernetes.default.svc",
                    "GVISOR_APP_NEUTRAL_POOL_ENABLED": "true",
                    "GVISOR_APP_NEUTRAL_POOL_IMAGES": "blender",
                },
                clear=True,
            ),
            patch.object(server, "database_enabled", return_value=False),
            patch.object(server, "_neutral_platform", return_value=platform),
            patch.object(server, "_replenish_neutral_pool") as replenish,
        ):
            self.assertTrue(
                server._neutral_pool_eligible(
                    image="blender",
                    security_profile="restricted",
                    memory_gib=2,
                    workspace_size_gib=4,
                )
            )
            seeded = server._bootstrap_neutral_pool()

        spec = replenish.call_args.args[1]
        # The reconciler must never expire a seeded profile: its key has to be
        # the one ensure_disposable_pool labels the Pods with.
        platform = replenish.call_args.args[0]
        self.assertIn(
            platform.disposable_pool_key(server._neutral_pool_spec(spec), tenant_neutral=True),
            seeded,
        )
        self.assertEqual(spec.image, server.BLENDER_IMAGE)
        self.assertEqual(spec.resources.cpu, "1")
        self.assertEqual(spec.resources.memory, "2Gi")
        self.assertEqual(spec.ephemeral_workspace.size_gib, 4)

    def test_gpu_image_allowlist(self) -> None:
        image = "pytorch/pytorch:2.7.1-cuda12.8-cudnn9-runtime"
        with patch.dict(os.environ, {"GVISOR_APP_ALLOWED_GPU_IMAGES": image}):
            self.assertEqual(server._allowed_gpu_image(image), image)
            with self.assertRaises(ValueError):
                server._allowed_gpu_image("untrusted/gpu:latest")

        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(server._allowed_gpu_image("cuda"), server.DEFAULT_GPU_IMAGE)
            self.assertEqual(server._allowed_gpu_image("blender-gpu"), server.BLENDER_IMAGE)

    def test_gpu_catalog_exposes_capabilities_without_instance_types(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            profiles = server._enabled_gpu_profiles()

        self.assertEqual(profiles["l4-24gb"].memory_gb, 24)
        self.assertEqual(profiles["l4-24gb"].gpu_fraction, "1")
        self.assertEqual(profiles["l4-3gb"].memory_gb, 3)
        self.assertEqual(profiles["l4-3gb"].gpu_fraction, "1/8")
        self.assertEqual(profiles["l4-3gb"].selector_value, "g6f")
        self.assertNotIn("l4-6gb", profiles)
        self.assertNotIn("l4-12gb", profiles)
        self.assertEqual(profiles["blackwell-32gb"].memory_gb, 32)
        self.assertEqual(profiles["blackwell-96gb"].memory_gb, 96)
        for profile in profiles.values():
            self.assertNotIn("instance", profile.public())

    def test_gpu_status_hides_private_scheduling_selector(self) -> None:
        status = SandboxStatus(
            name="internal",
            namespace="tenant-test",
            phase="Running",
            ready=True,
            node_name="node",
            runtime_class_name="gvisor-nvproxy",
            image="gpu",
            gpu=GPU(
                type="l4-24gb",
                node_selector={"karpenter.k8s.aws/instance-family": "g6"},
            ),
        )

        payload = server._status_payload(status, "gpu-test")

        self.assertEqual(payload["gpu"]["model"], "NVIDIA L4")
        self.assertEqual(payload["gpu"]["memory_gb"], 24)
        self.assertNotIn("node_selector", payload["gpu"])
        self.assertNotIn("instance", str(payload))
        self.assertNotIn("namespace", payload)
        self.assertNotIn("node_name", payload)
        self.assertNotIn("runtime_class_name", payload)
        self.assertNotIn("image", payload)
        self.assertNotIn("gvisor", str(payload).lower())

    def test_landing_turns_assistant_into_six_use_cases(self) -> None:
        page = server._landing_html()

        self.assertIn("Turn your ChatGPT / Claude into", page)
        for name in ("App Builder", "AI Model Server", "Research Lab", "Design &amp; 3D Studio",
                     "Scientific Computing Lab", "AI Agent Factory"):
            self.assertIn(f">{name}</button>", page)
        self.assertEqual(page.count('role="tabpanel"'), 6)
        self.assertEqual(page.count('aria-selected="true"'), 1)
        self.assertIn('src="/assets/field.js?v=', page)
        self.assertEqual(page.count("data-turn-photo"), 6)
        self.assertEqual(page.count('class="turn-credit"'), 6)
        self.assertNotIn("style=", page)
        self.assertNotIn("<script>", page)

    def test_public_pages_use_atl_brand_without_infrastructure_provider_names(self) -> None:
        pages = server._landing_html() + server._dashboard_html()

        self.assertIn("ATL Sandbox", pages)
        for private_term in ("VizPageAI Sandbox", "AWS", "Amazon", "gVisor", "EC2"):
            self.assertNotIn(private_term.lower(), pages.lower())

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
    def setUp(self) -> None:
        # Tool calls wait briefly for readiness; these fakes never become
        # ready, so do not spend that budget in unit tests.
        patcher = patch.object(server, "_ready_wait_seconds", return_value=0)
        patcher.start()
        self.addCleanup(patcher.stop)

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

    async def test_public_tool_schema_hides_infrastructure_provider_details(self) -> None:
        with patch.dict(
            os.environ,
            {"GVISOR_APP_RESOURCE_URL": "https://sandbox.example", "GVISOR_APP_DEV_TOKEN": "secret"},
            clear=True,
        ):
            app = server.create_app()

        schema = "\n".join(
            f"{tool.name} {tool.title} {tool.description} {tool.parameters}"
            for tool in app._tool_manager.list_tools()
        ).lower()
        for private_term in ("amazonaws.com", "gvisor", "aws ", " ebs", "s3", "node_name", "runtime_class"):
            with self.subTest(private_term=private_term):
                self.assertNotIn(private_term, schema)

    async def test_lifecycle_tools_do_not_wait_for_kubernetes(self) -> None:
        platform = MagicMock()
        platform.claim_disposable.return_value = None
        platform.create.return_value.status.return_value = self._status()
        platform.sandbox_spec.return_value = SandboxSpec()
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
            patch.object(server, "_ensure_tenant_resources"),
            patch.object(server, "_ensure_user_storage", return_value=EBSBlockStorage(pvc_name="storage-default")),
            patch.object(server, "_assert_storage_available"),
        ):
            app = server.create_app()
            await app.call_tool("create_sandbox", {"sandbox": "test", "security_profile": "developer"})
            await app.call_tool("start_sandbox", {"sandbox": "test"})
            await app.call_tool("stop_sandbox", {"sandbox": "test"})

        self.assertFalse(platform.create.call_args.kwargs["wait"])
        self.assertEqual(platform.create.call_args.args[1].security_profile.value, "developer")
        self.assertFalse(platform.start.call_args.kwargs["wait"])
        self.assertFalse(platform.stop.call_args.kwargs["wait"])

    async def test_checkpoint_operation_hides_internal_gpu_placement(self) -> None:
        platform = MagicMock()
        platform.checkpoint_status.return_value = {
            "metadata": {"name": "checkpoint-request"},
            "spec": {
                "sandbox": "u-0123456789abcdef-demo",
                "operation": "checkpoint",
            },
            "status": {
                "phase": "Completed",
                "result": {
                    "size": 1234,
                    "gpuCompatibility": (
                        '{"driverVersion":"590.48.01",'
                        '"nodeSelector":{"karpenter.k8s.aws/instance-family":"g4dn"}}'
                    ),
                },
            },
        }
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
            patch.object(server, "_tenant_id", return_value="0123456789abcdef"),
            patch.object(server, "_platform", return_value=platform),
        ):
            app = server.create_app()
            response = await app.call_tool(
                "get_checkpoint_operation", {"request": "checkpoint-request"}
            )

        self.assertEqual(response[1]["result"], {"size": 1234})

    async def test_start_running_sandbox_is_idempotent(self) -> None:
        platform = MagicMock()
        platform.namespace = "tenant-0123456789abcdef"
        platform.sandbox_spec.return_value = SandboxSpec()
        platform.status.return_value = self._status(phase="Running", ready=True)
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
            patch.object(server, "_tenant_id", return_value="0123456789abcdef"),
            patch.object(server, "_sandbox_platform", return_value=platform),
        ):
            app = server.create_app()
            response = await app.call_tool("start_sandbox", {"sandbox": "demo"})

        self.assertTrue(response[1]["ready"])
        platform.latest_checkpoint.assert_not_called()
        platform.update_env.assert_not_called()
        platform.configure_database_proxy.assert_not_called()
        platform.request_restore.assert_not_called()
        platform.start.assert_not_called()

    async def test_start_sandbox_preserves_checkpoint_and_requests_restore(self) -> None:
        platform = MagicMock()
        platform.sandbox_spec.return_value = SandboxSpec()
        events: list[str] = []
        platform.latest_checkpoint.side_effect = lambda _name: events.append("checkpoint") or {
            "s3Bucket": "checkpoints",
            "s3Key": "checkpoints/tenant/sandbox/id.tar",
            "sha256": "a" * 64,
            "runtimeRelease": "20260817.0",
            "restoreFormat": "directory-v1",
            "image": "python@sha256:test",
        }
        platform.update_env.side_effect = lambda *_args, **_kwargs: events.append("environment")
        platform.request_restore.side_effect = lambda _name: events.append("restore") or {
            "metadata": {"name": "restore-request"}
        }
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
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_CHECKPOINT_RESTORE": "true",
                },
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=token),
            patch.object(server, "_tenant_id", return_value="0123456789abcdef"),
            patch.object(server, "_platform", return_value=platform),
            patch.object(
                server,
                "_ensure_tenant_resources",
                side_effect=lambda **_kwargs: events.append("tenant") or {},
            ),
        ):
            app = server.create_app()
            result = await app.call_tool("start_sandbox", {"sandbox": "test"})

        self.assertEqual(events, ["checkpoint", "tenant", "environment", "restore"])
        self.assertEqual(result[1]["phase"], "RestoreRequested")
        self.assertEqual(result[1]["checkpoint_request"], "restore-request")
        platform.start.assert_not_called()

    async def test_start_instant_sandbox_never_uses_process_checkpoint(self) -> None:
        platform = MagicMock()
        platform.sandbox_spec.return_value = SandboxSpec(
            ephemeral_workspace=EphemeralWorkspace()
        )
        platform.start.return_value = self._status()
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
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_CHECKPOINT_RESTORE": "true",
                },
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=token),
            patch.object(server, "_tenant_id", return_value="0123456789abcdef"),
            patch.object(server, "_platform", return_value=platform),
            patch.object(server, "_ensure_tenant_resources", return_value={}),
        ):
            app = server.create_app()
            await app.call_tool("start_sandbox", {"sandbox": "fast"})

        platform.latest_checkpoint.assert_not_called()
        platform.request_restore.assert_not_called()
        platform.start.assert_called_once_with("cgpt-0123456789abcdef-fast", wait=False)

    async def test_new_sandbox_automatically_receives_scoped_s3_gateway(self) -> None:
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
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_S3_BUCKET": "artifacts",
                    "GVISOR_APP_STORAGE_SIGNING_SECRET": "s" * 32,
                },
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=token),
            patch.object(server, "_platform", return_value=platform),
            patch.object(server, "_ensure_tenant_resources"),
            patch.object(server, "_ensure_user_storage", return_value=EBSBlockStorage(pvc_name="storage-default")),
            patch.object(server, "_assert_storage_available"),
        ):
            app = server.create_app()
            await app.call_tool("create_sandbox", {"sandbox": "stored"})

        env = platform.create.call_args.args[1].env
        self.assertIn("/home", env["SANDBOX_STORAGE_ENDPOINT"])
        self.assertIn("/objects", env["SANDBOX_ARTIFACT_STORAGE_ENDPOINT"])
        self.assertIn("SANDBOX_STORAGE_TOKEN", env)

    def _cpu_token(self) -> AccessToken:
        return AccessToken(
            token="secret",
            client_id="chatgpt",
            scopes=["sandbox:read", "sandbox:write"],
            subject="user-123",
            claims={"iss": "https://identity.example"},
        )

    async def _create_with(self, arguments: dict, plan: str) -> MagicMock:
        platform = MagicMock()
        platform.claim_disposable.return_value = None
        platform.create.return_value.status.return_value = self._status()
        with (
            patch.dict(
                os.environ,
                {"GVISOR_APP_RESOURCE_URL": "https://sandbox.example", "GVISOR_APP_DEV_TOKEN": "secret"},
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=self._cpu_token()),
            patch.object(server, "_platform", return_value=platform),
            patch.object(server, "_authorize_sandbox_creation", return_value=server.PLANS[plan]),
            patch.object(server, "_ensure_tenant_resources", return_value={}),
            patch.object(server, "_ensure_user_storage", return_value=EBSBlockStorage(pvc_name="storage-default")),
            patch.object(server, "_assert_storage_available"),
            patch.object(server, "billing_enabled", return_value=True),
            patch.object(server, "_tenant_resources_are_current", return_value=False),
        ):
            app = server.create_app()
            await app.call_tool("create_sandbox", arguments)
        return platform

    async def test_create_sandbox_reserves_and_bills_requested_cpu(self) -> None:
        platform = await self._create_with({"sandbox": "hpc", "cpu": 16}, "personal")
        spec = platform.create.call_args.args[1]
        self.assertEqual(spec.resources.cpu, "16")
        self.assertEqual(spec.labels["gvisor-sandbox/rate-microusd-hour"], str(16 * 80_000))

    async def test_advanced_plan_can_create_a_64_vcpu_sandbox(self) -> None:
        platform = await self._create_with({"sandbox": "big", "cpu": 64, "memory_gib": 16}, "advanced")
        self.assertEqual(platform.create.call_args.args[1].resources.cpu, "64")

    async def test_cpu_above_plan_ceiling_is_refused_before_anything_is_created(self) -> None:
        with self.assertRaisesRegex(Exception, "at most 16 vCPU"):
            await self._create_with({"sandbox": "big", "cpu": 64}, "builder")

    async def test_instant_sandbox_with_cpu_bypasses_the_small_warm_pool(self) -> None:
        with patch.object(server, "_neutral_pool_eligible", return_value=True) as eligible:
            platform = await self._create_with(
                {"sandbox": "fast", "startup_class": "instant", "cpu": 8}, "advanced"
            )
        eligible.assert_not_called()
        self.assertEqual(platform.create.call_args.args[1].resources.cpu, "8")

    async def test_default_sandbox_keeps_half_a_vcpu(self) -> None:
        platform = await self._create_with({"sandbox": "small"}, "personal")
        spec = platform.create.call_args.args[1]
        self.assertEqual(spec.resources.cpu, "500m")
        self.assertEqual(spec.labels["gvisor-sandbox/rate-microusd-hour"], str(80_000))

    async def test_create_sandbox_schema_offers_cpu_choices(self) -> None:
        with patch.dict(
            os.environ,
            {"GVISOR_APP_RESOURCE_URL": "https://sandbox.example", "GVISOR_APP_DEV_TOKEN": "secret"},
            clear=True,
        ):
            app = server.create_app()
            tools = {tool.name: tool for tool in await app.list_tools()}
        schema = json.dumps(tools["create_sandbox"].inputSchema)
        self.assertIn('"cpu"', schema)
        for value in (1, 2, 4, 8, 16, 32, 64):
            self.assertIn(str(value), schema)

    async def test_instant_sandbox_skips_ebs_and_is_disposable(self) -> None:
        platform = MagicMock()
        platform.claim_disposable.return_value = None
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
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_S3_BUCKET": "artifacts",
                    "GVISOR_APP_STORAGE_SIGNING_SECRET": "s" * 32,
                },
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=token),
            patch.object(server, "_platform", return_value=platform),
            patch.object(server, "_ensure_tenant_resources", return_value={}),
            patch.object(server, "_ensure_user_storage") as ensure_storage,
        ):
            app = server.create_app()
            await app.call_tool(
                "create_sandbox",
                {"sandbox": "fast", "startup_class": "instant", "workspace_size_gib": 3},
            )

        spec = platform.create.call_args.args[1]
        self.assertIsNone(spec.ebs)
        self.assertIsInstance(spec.ephemeral_workspace, EphemeralWorkspace)
        self.assertEqual(spec.ephemeral_workspace.size_gib, 3)
        self.assertEqual(spec.resources.ephemeral_storage, "4Gi")
        self.assertEqual(spec.labels["gvisor-sandbox/storage"], "disposable")
        self.assertEqual(
            spec.node_selector,
            {"karpenter.sh/capacity-type": "on-demand"},
        )
        self.assertNotIn("SANDBOX_WORKSPACE_STORAGE_ENDPOINT", spec.env)
        ensure_storage.assert_not_called()
        self.assertFalse(platform.create.call_args.kwargs["wait"])

    def test_instant_spot_switch_removes_or_restores_capacity_constraint(self) -> None:
        with patch.dict(os.environ, {"GVISOR_APP_INSTANT_SPOT_ENABLED": "true"}, clear=True):
            self.assertEqual(server._instant_node_selector(), {})
        with patch.dict(os.environ, {"GVISOR_APP_INSTANT_SPOT_ENABLED": "false"}, clear=True):
            self.assertEqual(
                server._instant_node_selector(),
                {"karpenter.sh/capacity-type": "on-demand"},
            )

    async def test_instant_warm_claim_skips_tenant_reconciliation(self) -> None:
        platform = MagicMock()
        platform.claim_disposable.return_value.status.return_value = self._status()
        token = AccessToken(
            token="secret",
            client_id="chatgpt",
            scopes=["sandbox:read", "sandbox:write"],
            subject="user-123",
            claims={"iss": "https://identity.example"},
        )
        record = {
            "identity_hash": "1" * 64,
            "tenant_id": "2" * 24,
            "namespace": "tenant-" + "2" * 24,
            "status": "active",
            "tenant_resources_status": "active",
            "tenant_resources_version": server.TENANT_RESOURCES_VERSION,
            "tenant_resources_plan": "advanced",
        }
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                },
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=token),
            patch.object(server, "_tenant_record", return_value=record),
            patch.object(server, "_platform", return_value=platform),
            patch.object(server, "_ensure_tenant_resources") as ensure_resources,
            patch.object(server, "_replenish_instant_pool") as replenish,
        ):
            app = server.create_app()
            await app.call_tool(
                "create_sandbox",
                {"sandbox": "fast", "startup_class": "instant"},
            )

        ensure_resources.assert_not_called()
        platform.create.assert_not_called()
        platform.claim_disposable.assert_called_once()
        claimed_spec = platform.claim_disposable.call_args.args[1]
        self.assertEqual(
            claimed_spec.node_selector,
            {"karpenter.sh/capacity-type": "on-demand"},
        )
        replenish.assert_called_once()

    async def test_neutral_warm_claim_is_one_time_and_skips_tenant_reconciliation(self) -> None:
        tenant_platform = MagicMock()
        neutral_platform = MagicMock()
        neutral_platform.claim_disposable.return_value.status.return_value = self._status()
        token = AccessToken(
            token="secret",
            client_id="chatgpt",
            scopes=["sandbox:read", "sandbox:write"],
            subject="user-123",
            claims={"iss": "https://identity.example"},
        )
        record = {
            "identity_hash": "1" * 64,
            "tenant_id": "2" * 24,
            "namespace": "tenant-" + "2" * 24,
            "status": "active",
            "tenant_resources_status": "active",
            "tenant_resources_version": server.TENANT_RESOURCES_VERSION,
            "tenant_resources_plan": "advanced",
        }
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_NEUTRAL_POOL_ENABLED": "true",
                },
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=token),
            patch.object(server, "_tenant_record", return_value=record),
            patch.object(server, "_platform", return_value=tenant_platform),
            patch.object(server, "_neutral_platform", return_value=neutral_platform),
            patch.object(server, "_ensure_tenant_resources") as ensure_resources,
            patch.object(server, "_replenish_neutral_pool") as replenish,
        ):
            app = server.create_app()
            await app.call_tool(
                "create_sandbox",
                {"sandbox": "fast", "startup_class": "instant"},
            )

        ensure_resources.assert_not_called()
        tenant_platform.create.assert_not_called()
        neutral_platform.claim_disposable.assert_called_once()
        self.assertTrue(
            neutral_platform.claim_disposable.call_args.kwargs["tenant_neutral"]
        )
        claimed_spec = neutral_platform.claim_disposable.call_args.args[1]
        self.assertEqual(claimed_spec.labels["gvisor-sandbox/owner"], "2" * 24)
        self.assertEqual(
            claimed_spec.node_selector,
            {"karpenter.sh/capacity-type": "on-demand"},
        )
        replenish.assert_called_once_with(neutral_platform, claimed_spec)

    async def test_stopping_instant_sandbox_discards_without_snapshot(self) -> None:
        platform = MagicMock()
        platform.sandbox_spec.return_value = SandboxSpec(
            ephemeral_workspace=EphemeralWorkspace()
        )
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
            patch.object(server, "_tenant_id", return_value="0123456789abcdef"),
        ):
            app = server.create_app()
            await app.call_tool("stop_sandbox", {"sandbox": "fast"})

        platform.stop.assert_called_once_with("cgpt-0123456789abcdef-fast", wait=False)

    async def test_gpu_sandbox_selects_public_gpu_capability(self) -> None:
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
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_GPU_ENABLED": "true",
                },
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=token),
            patch.object(server, "_platform", return_value=platform),
            patch.object(server, "_ensure_tenant_resources"),
            patch.object(server, "_ensure_user_storage", return_value=EBSBlockStorage(pvc_name="storage-default")),
            patch.object(server, "_assert_storage_available"),
        ):
            app = server.create_app()
            catalog = await app.call_tool("list_gpu_types", {})
            await app.call_tool("create_gpu_sandbox", {"sandbox": "gpu-test", "gpu_type": "l4-24gb"})

        catalog_by_type = {item["type"]: item for item in catalog[1]["gpu_types"]}
        self.assertTrue(catalog_by_type["l4-24gb"]["available"])
        self.assertTrue(catalog_by_type["l4-3gb"]["available"])
        self.assertEqual(catalog_by_type["l4-3gb"]["memory_gb"], 3)
        self.assertEqual(catalog_by_type["l4-3gb"]["gpu_fraction"], "1/8")
        self.assertNotIn("l4-6gb", catalog_by_type)
        self.assertNotIn("l4-12gb", catalog_by_type)
        self.assertNotIn("instance", str(catalog[1]))
        spec = platform.create.call_args.args[1]
        self.assertEqual(spec.gpu.type, "l4-24gb")
        self.assertEqual(
            spec.gpu.node_selector,
            {"karpenter.k8s.aws/instance-family": "g6"},
        )
        self.assertEqual(spec.env["SANDBOX_GPU_MEMORY_GB"], "24")

    async def test_create_retry_returns_existing_sandbox_without_duplicate_compute(self) -> None:
        platform = MagicMock()
        platform.status.return_value = self._status()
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
            patch.object(server, "_sandbox_platform", return_value=platform),
        ):
            app = server.create_app()
            result = await app.call_tool("create_sandbox", {"sandbox": "existing"})

        self.assertTrue(result[1]["already_exists"])
        platform.create.assert_not_called()

    async def test_blackwell_gpu_uses_diversified_instance_family(self) -> None:
        token = AccessToken(
            token="secret",
            client_id="chatgpt",
            scopes=["sandbox:read", "sandbox:write"],
            subject="user-123",
            claims={"iss": "https://identity.example"},
        )
        platform = MagicMock()
        platform.list_sandboxes.return_value = []
        platform.create.return_value.status.return_value = SandboxStatus(
            name="internal",
            namespace="tenant-test",
            phase="Pending",
            ready=False,
            node_name=None,
            runtime_class_name="gvisor-nvproxy",
            image="gpu",
        )
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_GPU_ENABLED": "true",
                },
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=token),
            patch.object(server, "_platform", return_value=platform),
            patch.object(server, "_ensure_tenant_resources"),
            patch.object(server, "_ensure_user_storage", return_value=EBSBlockStorage(pvc_name="storage-default")),
            patch.object(server, "_assert_storage_available"),
        ):
            app = server.create_app()
            await app.call_tool("create_gpu_sandbox", {"sandbox": "blackwell", "gpu_type": "blackwell-96gb"})

        spec = platform.create.call_args.args[1]
        self.assertEqual(spec.gpu.node_selector, {"karpenter.k8s.aws/instance-family": "g7e"})
        self.assertEqual(spec.gpu.count, 1)
        self.assertEqual(spec.env["SANDBOX_GPU_MEMORY_GB"], "96")

    async def test_gpu_sandbox_rejects_unsupported_fractional_vgpu_type(self) -> None:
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
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_GPU_ENABLED": "true",
                },
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=token),
        ):
            app = server.create_app()
            with self.assertRaisesRegex(ToolError, "Input should be.*l4-24gb"):
                await app.call_tool("create_gpu_sandbox", {"sandbox": "gpu-test", "gpu_type": "l4-6gb"})

    async def _instant_gpu_claim_miss(self, *, reclaim_error: Exception | None = None, unschedulable: bool = True):
        calls: list[str] = []
        tenant_platform = MagicMock()
        tenant_platform.disposable_pod_unschedulable.side_effect = (
            lambda *a, **k: calls.append("unschedulable?") or unschedulable
        )
        tenant_platform.create.side_effect = lambda *a, **k: calls.append("create") or MagicMock(
            status=MagicMock(return_value=self._status())
        )
        neutral_platform = MagicMock()
        neutral_platform.claim_disposable.return_value = None
        neutral_platform.reclaim_idle_warm_capacity.side_effect = (
            reclaim_error if reclaim_error else (lambda *a, **k: calls.append("reclaim") or "node-od")
        )
        token = AccessToken(
            token="secret",
            client_id="chatgpt",
            scopes=["sandbox:read", "sandbox:write"],
            subject="user-123",
            claims={"iss": "https://identity.example"},
        )
        record = {
            "identity_hash": "1" * 64,
            "tenant_id": "2" * 24,
            "namespace": "tenant-" + "2" * 24,
            "status": "active",
            "tenant_resources_status": "active",
            "tenant_resources_version": server.TENANT_RESOURCES_VERSION,
            "tenant_resources_plan": "advanced",
        }
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_GPU_ENABLED": "true",
                    "GVISOR_APP_NEUTRAL_POOL_ENABLED": "true",
                    "GVISOR_APP_INSTANT_GPU_POOL_ENABLED": "true",
                },
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=token),
            patch.object(server, "_tenant_record", return_value=record),
            patch.object(server, "_platform", return_value=tenant_platform),
            patch.object(server, "_neutral_platform", return_value=neutral_platform),
            patch.object(server, "_ensure_tenant_resources", return_value=record),
            patch.object(server, "_acquire_neutral_quota", return_value=None),
            patch.object(server, "_replenish_neutral_pool"),
        ):
            app = server.create_app()
            await app.call_tool(
                "create_gpu_sandbox",
                {"sandbox": "blender-gpu", "gpu_type": "l4-3gb", "startup_class": "instant", "workspace_size_gib": 4},
            )
        return calls, tenant_platform, neutral_platform

    async def test_instant_gpu_claim_miss_reclaims_idle_warm_gpu_after_queueing(self) -> None:
        """A missed claim must not strand the request behind an idle warm Pod that
        holds the only GPU on an existing g6f node. The tenant Pod is created
        first so it is already queued when the device is released; otherwise
        the pool's own refill would take it."""

        calls, tenant_platform, neutral_platform = await self._instant_gpu_claim_miss()

        self.assertEqual(calls, ["create", "unschedulable?", "reclaim"])
        reclaimed_spec = neutral_platform.reclaim_idle_warm_capacity.call_args.args[0]
        created_spec = tenant_platform.create.call_args.args[1]
        self.assertEqual(reclaimed_spec.gpu, created_spec.gpu)
        self.assertEqual(reclaimed_spec.resources, created_spec.resources)

    async def test_instant_gpu_still_starts_when_reclaim_fails(self) -> None:
        calls, tenant_platform, _ = await self._instant_gpu_claim_miss(reclaim_error=RuntimeError("api down"))

        self.assertEqual(calls, ["create", "unschedulable?"])
        tenant_platform.create.assert_called_once()

    async def test_instant_gpu_that_fits_keeps_the_warm_pool(self) -> None:
        calls, _, neutral_platform = await self._instant_gpu_claim_miss(unschedulable=False)

        self.assertEqual(calls, ["create", "unschedulable?"])
        neutral_platform.reclaim_idle_warm_capacity.assert_not_called()

    async def test_instant_g6f_gpu_is_disposable_and_skips_ebs(self) -> None:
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
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_GPU_ENABLED": "true",
                },
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=token),
            patch.object(server, "_platform", return_value=platform),
            patch.object(server, "_ensure_tenant_resources", return_value={}),
            patch.object(server, "_ensure_user_storage") as ensure_storage,
        ):
            app = server.create_app()
            await app.call_tool(
                "create_gpu_sandbox",
                {
                    "sandbox": "gpu-fast",
                    "gpu_type": "l4-3gb",
                    "startup_class": "instant",
                    "security_profile": "developer",
                    "workspace_size_gib": 4,
                },
            )

        spec = platform.create.call_args.args[1]
        self.assertIsNone(spec.ebs)
        self.assertEqual(spec.gpu.type, "l4-3gb")
        self.assertEqual(
            spec.gpu.node_selector,
            {"karpenter.k8s.aws/instance-family": "g6f"},
        )
        self.assertEqual(spec.resources.cpu, "1")
        self.assertEqual(spec.resources.memory, "4Gi")
        self.assertEqual(spec.security_profile.value, "developer")
        self.assertEqual(spec.labels["gvisor-sandbox/startup-class"], "instant")
        self.assertEqual(spec.labels["gvisor-sandbox/storage"], "disposable")
        self.assertEqual(spec.env["SANDBOX_GPU_MEMORY_GB"], "3")
        self.assertEqual(
            spec.env["NVIDIA_DRIVER_CAPABILITIES"],
            "compute,utility,graphics",
        )
        ensure_storage.assert_not_called()

    async def test_instant_g6f_gpu_has_tenant_database_s3_and_scheduler_identity(self) -> None:
        platform = MagicMock()
        platform.create.return_value.status.return_value = self._status()
        token = AccessToken(
            token="secret",
            client_id="chatgpt",
            scopes=["sandbox:read", "sandbox:write"],
            subject="user-123",
            claims={"iss": "https://identity.example"},
        )
        tenant = "2" * 24
        record = {
            "tenant_id": tenant,
            "namespace": f"tenant-{tenant}",
            "database_status": "active",
        }
        proxy = MagicMock(name="tenant_database_proxy")
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_GPU_ENABLED": "true",
                    "GVISOR_APP_S3_BUCKET": "artifacts",
                    "GVISOR_APP_STORAGE_SIGNING_SECRET": "s" * 32,
                },
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=token),
            patch.object(server, "_tenant_record", return_value=record),
            patch.object(server, "_platform", return_value=platform),
            patch.object(server, "_ensure_tenant_resources", return_value=record),
            patch.object(server, "_database_environment", return_value={"PGHOST": "127.0.0.1"}),
            patch.object(server, "_database_proxy", return_value=proxy),
        ):
            app = server.create_app()
            await app.call_tool(
                "create_gpu_sandbox",
                {
                    "sandbox": "gpu-product",
                    "gpu_type": "l4-3gb",
                    "startup_class": "instant",
                },
            )

        spec = platform.create.call_args.args[1]
        self.assertIs(spec.database_proxy, proxy)
        self.assertEqual(spec.env["PGHOST"], "127.0.0.1")
        self.assertIn(f"cgpt-{tenant}-gpu-product/home", spec.env["SANDBOX_STORAGE_ENDPOINT"])
        self.assertIn("SANDBOX_STORAGE_TOKEN", spec.env)
        self.assertEqual(spec.labels["gvisor-sandbox/owner"], tenant)
        # The virtual scheduler locates all sandbox types through this stable
        # tenant-owned deployment identity; GPU sandboxes need no special API.
        self.assertEqual(platform.create.call_args.args[0], f"cgpt-{tenant}-gpu-product")

    def test_developer_gpu_pool_has_an_independent_configured_size(self) -> None:
        platform = MagicMock()
        spec = SandboxSpec(
            gpu=GPU(type="l4-3gb"),
            security_profile="developer",
            ephemeral_workspace=EphemeralWorkspace(size_gib=4),
        )
        with (
            patch.dict(
                os.environ,
                {"GVISOR_APP_INSTANT_GPU_DEVELOPER_POOL_SIZE": "2"},
                clear=True,
            ),
            patch.object(server.threading, "Thread") as thread,
        ):
            server._replenish_neutral_pool(platform, spec)
            thread.call_args.kwargs["target"]()

        platform.ensure_disposable_pool.assert_called_once()
        pooled_spec = platform.ensure_disposable_pool.call_args.args[0]
        self.assertEqual(pooled_spec.security_profile.value, "developer")
        self.assertEqual(
            pooled_spec.labels["gvisor-sandbox/startup-class"], "instant"
        )
        self.assertEqual(platform.ensure_disposable_pool.call_args.kwargs["count"], 2)
        self.assertEqual(
            platform.ensure_disposable_pool.call_args.kwargs["idle_seconds"], 900
        )
        self.assertTrue(
            platform.ensure_disposable_pool.call_args.kwargs["tenant_neutral"]
        )

    async def test_developer_gpu_request_claims_only_developer_neutral_slot(self) -> None:
        tenant_platform = MagicMock()
        neutral_platform = MagicMock()
        neutral_platform.claim_disposable.return_value.status.return_value = self._status()
        token = AccessToken(
            token="secret",
            client_id="chatgpt",
            scopes=["sandbox:read", "sandbox:write"],
            subject="user-123",
            claims={"iss": "https://identity.example"},
        )
        record = {
            "tenant_id": "2" * 24,
            "namespace": "tenant-" + "2" * 24,
        }
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_GPU_ENABLED": "true",
                    "GVISOR_APP_NEUTRAL_POOL_ENABLED": "true",
                    "GVISOR_APP_INSTANT_GPU_POOL_ENABLED": "true",
                },
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=token),
            patch.object(server, "_tenant_record", return_value=record),
            patch.object(server, "_tenant_resources_are_current", return_value=True),
            patch.object(server, "_platform", return_value=tenant_platform),
            patch.object(server, "_neutral_platform", return_value=neutral_platform),
            patch.object(server, "_ensure_tenant_resources") as ensure_resources,
            patch.object(server, "_replenish_neutral_pool") as replenish,
        ):
            app = server.create_app()
            await app.call_tool(
                "create_gpu_sandbox",
                {
                    "sandbox": "gpu-dev-fast",
                    "gpu_type": "l4-3gb",
                    "startup_class": "instant",
                    "security_profile": "developer",
                },
            )

        ensure_resources.assert_not_called()
        tenant_platform.create.assert_not_called()
        neutral_platform.claim_disposable.assert_called_once()
        claimed_spec = neutral_platform.claim_disposable.call_args.args[1]
        self.assertEqual(claimed_spec.security_profile.value, "developer")
        self.assertTrue(
            neutral_platform.claim_disposable.call_args.kwargs["tenant_neutral"]
        )
        replenish.assert_called_once_with(neutral_platform, claimed_spec)

    async def test_fractional_g6f_gpu_rejects_durable_storage(self) -> None:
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
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_GPU_ENABLED": "true",
                },
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=token),
        ):
            app = server.create_app()
            with self.assertRaisesRegex(ToolError, "startup_class=instant"):
                await app.call_tool(
                    "create_gpu_sandbox",
                    {"sandbox": "gpu-test", "gpu_type": "l4-3gb"},
                )

    async def test_chatgpt_can_write_sign_and_publish_s3_site(self) -> None:
        token = AccessToken(
            token="secret",
            client_id="chatgpt",
            scopes=["sandbox:read", "sandbox:write"],
            subject="user-123",
            claims={"iss": "https://identity.example"},
        )
        s3 = MagicMock()
        s3.generate_presigned_url.return_value = "https://signed.example/index.html"
        s3.head_object.return_value = {"ContentLength": 20, "ContentType": "text/html"}
        s3.list_objects_v2.return_value = {
            "Contents": [
                {"Key": "users/c2adeaed6ed66c8b/sandboxes/demo/site/index.html", "ETag": '"a"', "Size": 20},
                {"Key": "users/c2adeaed6ed66c8b/sandboxes/demo/site/app.js", "ETag": '"b"', "Size": 10},
            ],
            "IsTruncated": False,
        }
        platform = MagicMock()
        platform.sandbox.return_value.get_bytes.return_value = b"workspace artifact"
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_S3_BUCKET": "private-artifacts",
                    "GVISOR_APP_PUBLIC_SITE_BUCKET": "public-origin",
                    "GVISOR_APP_CLOUDFRONT_DOMAIN": "sites.example.cloudfront.net",
                    "GVISOR_APP_STORAGE_SIGNING_SECRET": "s" * 32,
                    "GVISOR_APP_MCP_PUBLICATION_MODE": "false",
                },
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=token),
            patch.object(server, "_s3_client", return_value=s3),
            patch.object(server, "_sandbox_platform", return_value=platform),
        ):
            app = server.create_app()
            await app.call_tool(
                "write_object_text_artifact",
                {"sandbox": "demo", "artifact_key": "site/index.html", "content": "<h1>Hello</h1>"},
            )
            await app.call_tool(
                "create_private_object_url",
                {"sandbox": "demo", "artifact_key": "site/index.html", "expires_seconds": 300},
            )
            download = await app.call_tool(
                "download_object_artifact",
                {"sandbox": "demo", "artifact_key": "site/index.html", "expires_seconds": 300},
            )
            workspace_download = await app.call_tool(
                "download_workspace_artifact",
                {"sandbox": "demo", "workspace_path": "/workspace/result.png", "expires_seconds": 300},
            )
            saved_workspace = await app.call_tool(
                "save_workspace_file_to_object_storage",
                {
                    "sandbox": "demo",
                    "workspace_path": "/workspace/flowers.png",
                    "artifact_key": "blender/flowers/flowers.png",
                },
            )
            await app.call_tool(
                "publish_static_website",
                {"sandbox": "demo", "source_prefix": "site", "site": "demo-site"},
            )

        put = s3.put_object.call_args_list[0].kwargs
        self.assertEqual(put["Bucket"], "private-artifacts")
        self.assertEqual(put["ContentType"], "text/html")
        self.assertIsNone(download.structuredContent)
        self.assertEqual(download.content[0].type, "text")
        self.assertIn("https://signed.example/index.html", download.content[0].text)
        self.assertIn("temporary S3 download link", download.content[0].text)
        self.assertEqual(platform.sandbox.return_value.get_bytes.call_count, 2)
        platform.sandbox.return_value.get_bytes.assert_any_call("/workspace/result.png")
        platform.sandbox.return_value.get_bytes.assert_any_call("/workspace/flowers.png")
        self.assertIsNone(workspace_download.structuredContent)
        self.assertIn("https://signed.example/index.html", workspace_download.content[0].text)
        self.assertIsNone(saved_workspace.structuredContent)
        self.assertEqual(saved_workspace.content[0].type, "text")
        self.assertIn("flowers.png is ready", saved_workspace.content[0].text)
        self.assertIn("https://signed.example/index.html", saved_workspace.content[0].text)
        workspace_put = [
            call.kwargs for call in s3.put_object.call_args_list if call.kwargs["Key"].endswith("/result.png")
        ]
        self.assertEqual(len(workspace_put), 1)
        self.assertEqual(workspace_put[0]["Body"], b"workspace artifact")
        self.assertEqual(s3.copy_object.call_count, 2)
        for call in s3.copy_object.call_args_list:
            self.assertEqual(call.kwargs["Bucket"], "public-origin")
            self.assertRegex(call.kwargs["Key"], r"^sites/c2adeaed6ed66c8b/demo-site/[0-9a-f]{16}/")

    async def test_empty_s3_list_prefix_is_slash_delimited(self) -> None:
        token = AccessToken(
            token="secret",
            client_id="chatgpt",
            scopes=["sandbox:read", "sandbox:write"],
            subject="user-123",
            claims={"iss": "https://identity.example"},
        )
        s3 = MagicMock()
        s3.list_objects_v2.return_value = {"Contents": []}
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_S3_BUCKET": "artifacts",
                },
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=token),
            patch.object(server, "_s3_client", return_value=s3),
        ):
            app = server.create_app()
            await app.call_tool("list_object_artifacts", {"sandbox": "demo"})

        self.assertRegex(s3.list_objects_v2.call_args.kwargs["Prefix"], r"/sandboxes/demo/$")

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
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                    "GVISOR_APP_MCP_PUBLICATION_MODE": "false",
                },
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=token),
            patch.object(server, "_platform", return_value=platform),
            patch.object(server, "_ensure_tenant_resources"),
            patch.object(server, "_ensure_user_storage", return_value=EBSBlockStorage(pvc_name="storage-default")),
            patch.object(server, "_assert_storage_available"),
        ):
            app = server.create_app()
            await app.call_tool("create_codex_sandbox", {"sandbox": "codex"})

        spec = platform.create.call_args.args[1]
        self.assertEqual(spec.env["CODEX_HOME"], "/workspace/.codex")
        self.assertEqual(spec.env["HOME"], "/workspace")
        self.assertEqual(spec.security_profile.value, "restricted")
        self.assertEqual(spec.ebs.pvc_name, "storage-default")
        self.assertFalse(platform.create.call_args.kwargs["wait"])

    async def test_delete_sandbox_storage_never_deletes_shared_pvc(self) -> None:
        platform = MagicMock()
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
                {
                    "GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
                    "GVISOR_APP_DEV_TOKEN": "secret",
                },
                clear=True,
            ),
            patch.object(server, "get_access_token", return_value=token),
            patch.object(server, "_platform", return_value=platform),
            patch.object(server, "_tenant_id", return_value="0123456789abcdef"),
        ):
            app = server.create_app()
            result = await app.call_tool(
                "delete_sandbox_keep_storage",
                {"sandbox": "demo", "confirm_sandbox": "demo"},
            )

        platform.delete.assert_called_once_with(
            "cgpt-0123456789abcdef-demo", delete_storage=False
        )
        self.assertFalse(result[1]["persistent_storage_deleted"])
        self.assertTrue(result[1]["storage_retained"])


class _FakeClock:
    """Deterministic time for the bounded readiness wait."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _readiness_status(*, ready: bool = False, phase: str = "Pending", gpu: GPU | None = None) -> SandboxStatus:
    return SandboxStatus(
        name="internal",
        namespace="tenant",
        phase=phase,
        ready=ready,
        node_name=None,
        runtime_class_name="gvisor",
        image="python@sha256:test",
        gpu=gpu,
        workspace_type="ephemeral",
        workspace_size_gib=4,
    )


class SandboxReadinessTests(unittest.TestCase):
    def _platform(self, statuses, stage=("waiting_for_capacity", 12)):
        platform = MagicMock()
        platform.status.side_effect = statuses
        platform.startup_progress.return_value = stage
        return platform

    def test_returns_as_soon_as_the_sandbox_is_ready(self) -> None:
        clock = _FakeClock()
        platform = self._platform([_readiness_status(), _readiness_status(), _readiness_status(ready=True, phase="Running")])
        with patch.object(server, "time", clock), patch.object(server, "_ready_wait_seconds", return_value=40):
            payload = server._await_sandbox_ready(platform, "internal", "demo")

        self.assertTrue(payload["ready"])
        self.assertEqual(payload["stage"], "ready")
        self.assertIn("run_python", payload["next_action"])
        self.assertEqual(clock.now, 2)

    def test_still_starting_tells_the_model_to_keep_waiting(self) -> None:
        """A bare Pending made models end the turn; the payload must say what to do next."""

        clock = _FakeClock()
        gpu = GPU(type="l4-3gb", count=1)
        platform = self._platform(lambda _name: _readiness_status(gpu=gpu))
        with patch.object(server, "time", clock), patch.object(server, "_ready_wait_seconds", return_value=40):
            payload = server._await_sandbox_ready(platform, "internal", "demo")

        self.assertFalse(payload["ready"])
        self.assertEqual(clock.now, 40)
        self.assertEqual(payload["stage"], "waiting_for_capacity")
        self.assertEqual(payload["starting_for_seconds"], 12)
        self.assertEqual(payload["expected_ready_seconds"], 180)
        self.assertIn("wait_for_sandbox", payload["next_action"])
        self.assertIn("call wait_for_sandbox with this sandbox again", payload["next_action"].lower())
        # Placement never reaches the tenant.
        self.assertNotIn("node_name", payload)

    def test_migration_is_reported_as_keep_waiting_not_stopped(self) -> None:
        """During an automatic Spot move the Deployment is scaled to zero; telling
        the model to call start_sandbox would fight the controller."""

        clock = _FakeClock()
        stopped = SandboxStatus(name="internal", namespace="tenant", phase="Stopped", ready=False, node_name=None,
                                runtime_class_name="gvisor", image="python@sha256:test", workspace_type="ebs",
                                workspace_size_gib=8, stopped=True)
        platform = self._platform(lambda _name: stopped, stage=("migrating", None))
        with patch.object(server, "time", clock), patch.object(server, "_ready_wait_seconds", return_value=40):
            payload = server._await_sandbox_ready(platform, "internal", "demo")

        self.assertEqual(payload["stage"], "migrating")
        self.assertEqual(clock.now, 40)
        self.assertEqual(payload["expected_ready_seconds"], 240)
        self.assertIn("wait_for_sandbox", payload["next_action"])
        self.assertNotIn("start_sandbox", payload["next_action"])
        command = server._starting_command_payload(payload, "run_command")
        self.assertIn("Call run_command again", command["next_action"])

    def test_startup_failure_returns_immediately(self) -> None:
        clock = _FakeClock()
        platform = self._platform(lambda _name: _readiness_status(), stage=("error", 30))
        with patch.object(server, "time", clock), patch.object(server, "_ready_wait_seconds", return_value=40):
            payload = server._await_sandbox_ready(platform, "internal", "demo")

        self.assertEqual(payload["stage"], "error")
        self.assertEqual(clock.now, 0)
        self.assertIn("delete_sandbox", payload["next_action"])

    def test_stage_lookup_failures_never_fail_the_tool(self) -> None:
        platform = self._platform(lambda _name: _readiness_status())
        platform.startup_progress.side_effect = RuntimeError("api down")
        payload = server._await_sandbox_ready(platform, "internal", "demo", wait_seconds=0)
        self.assertEqual(payload["stage"], "starting")

    def test_wait_budget_stays_under_client_tool_timeouts(self) -> None:
        with patch.dict(os.environ, {"GVISOR_APP_READY_WAIT_SECONDS": "600"}):
            self.assertEqual(server._ready_wait_seconds(), 55)
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(server._ready_wait_seconds(), 40)

    def test_run_tools_do_not_dispatch_into_a_starting_sandbox(self) -> None:
        payload = server._starting_command_payload(
            {"ready": False, "stage": "starting_environment", "stage_message": "loading", "expected_ready_seconds": 30},
            "run_command",
        )
        self.assertEqual(payload["status"], "starting")
        self.assertIn("Call run_command again with the same arguments", payload["next_action"])
        self.assertIn("Nothing was run yet", payload["next_action"])


class SandboxReadinessToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_command_waits_then_reports_starting_without_running(self) -> None:
        platform = MagicMock()
        platform.status.return_value = _readiness_status()
        platform.startup_progress.return_value = ("starting_environment", 20)
        token = AccessToken(token="secret", client_id="chatgpt", scopes=["sandbox:read", "sandbox:write"],
                            subject="user-123", claims={"iss": "https://identity.example"})
        with (
            patch.dict(os.environ, {"GVISOR_APP_RESOURCE_URL": "https://sandbox.example",
                                    "GVISOR_APP_DEV_TOKEN": "secret"}, clear=True),
            patch.object(server, "get_access_token", return_value=token),
            patch.object(server, "_sandbox_platform", return_value=platform),
            patch.object(server, "_ready_wait_seconds", return_value=0),
        ):
            app = server.create_app()
            names = {tool.name for tool in await app.list_tools()}
            result = await app.call_tool("run_command", {"sandbox": "demo", "argv": ["echo", "hi"]})

        self.assertIn("wait_for_sandbox", names)
        payload = result[1] if isinstance(result, tuple) else result
        self.assertEqual(payload["status"], "starting")
        platform.sandbox.assert_not_called()

    async def test_progress_is_reported_from_the_worker_thread(self) -> None:
        from mcp.server.lowlevel.server import request_ctx

        session = MagicMock()
        sent = asyncio.Event()

        async def send_progress_notification(**kwargs):
            session.kwargs = kwargs
            sent.set()

        session.send_progress_notification = send_progress_notification
        context = MagicMock(meta=MagicMock(progressToken="tok-1"), session=session, request_id="req-9")
        ctx_token = request_ctx.set(context)
        loop_token = server._TOOL_EVENT_LOOP.set(asyncio.get_running_loop())
        try:
            await asyncio.to_thread(server._report_tool_progress, 12.0, 180.0, "Waiting for compute capacity")
        finally:
            server._TOOL_EVENT_LOOP.reset(loop_token)
            request_ctx.reset(ctx_token)

        self.assertTrue(sent.is_set())
        self.assertEqual(session.kwargs["progress_token"], "tok-1")
        self.assertEqual(session.kwargs["related_request_id"], "req-9")
        self.assertEqual(session.kwargs["message"], "Waiting for compute capacity")
