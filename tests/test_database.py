from __future__ import annotations

import json
import os
import unittest
from unittest.mock import MagicMock, patch

from gvisor_chatgpt_app import database


class TenantDatabaseTests(unittest.TestCase):
    def test_database_identifiers_are_deterministic_and_reject_untrusted_text(self) -> None:
        name, role = database.database_identifiers("a" * 24)
        self.assertEqual(name, f"tenant_{'a' * 24}")
        self.assertEqual(role, name)
        for invalid in ("", "tenant-a", "ABC", "../other"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                database.database_identifiers(invalid)

    def test_load_database_validates_secret_ownership_and_encodes_password(self) -> None:
        client = MagicMock()
        client.get_secret_value.return_value = {
            "SecretString": json.dumps(
                {
                    "tenant_id": "a" * 24,
                    "dbname": f"tenant_{'a' * 24}",
                    "username": f"tenant_{'a' * 24}",
                    "password": "unsafe:/?# password",
                }
            )
        }
        with patch.dict(
            os.environ,
            {"GVISOR_APP_DATABASE_HOST": "database.internal", "GVISOR_APP_DATABASE_PORT": "5432"},
            clear=True,
        ):
            result = database.load_tenant_database("a" * 24, "secret-arn", secrets_client=client)

        self.assertEqual(result.secret_arn, "secret-arn")
        self.assertIn("unsafe%3A%2F%3F%23%20password", result.url)
        self.assertNotIn("unsafe:/?# password", result.url)
        self.assertIn("connect_timeout=150", result.url)

    def test_database_connect_timeout_is_resume_safe_and_bounded(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(database.database_connect_timeout(), 150)
        with patch.dict(os.environ, {"GVISOR_APP_DATABASE_CONNECT_TIMEOUT": "180"}, clear=True):
            self.assertEqual(database.database_connect_timeout(), 180)
        for invalid in ("10", "601"):
            with (
                self.subTest(invalid=invalid),
                patch.dict(os.environ, {"GVISOR_APP_DATABASE_CONNECT_TIMEOUT": invalid}, clear=True),
                self.assertRaisesRegex(ValueError, "connect timeout"),
            ):
                database.database_connect_timeout()

    def test_load_database_rejects_cross_tenant_secret(self) -> None:
        client = MagicMock()
        client.get_secret_value.return_value = {
            "SecretString": json.dumps(
                {
                    "tenant_id": "b" * 24,
                    "dbname": f"tenant_{'b' * 24}",
                    "username": f"tenant_{'b' * 24}",
                    "password": "secret",
                }
            )
        }
        with (
            patch.dict(os.environ, {"GVISOR_APP_DATABASE_HOST": "database.internal"}, clear=True),
            self.assertRaises(RuntimeError),
        ):
            database.load_tenant_database("a" * 24, "secret-arn", secrets_client=client)

    def test_provisioning_is_idempotent_and_uses_separate_admin_and_tenant_connections(self) -> None:
        tenant_id = "a" * 24
        tenant_name = f"tenant_{tenant_id}"
        client = MagicMock()
        client.describe_secret.return_value = {"ARN": "tenant-secret-arn"}

        def get_secret(*, SecretId):
            if SecretId == "admin-secret-arn":
                value = {"username": "gvisor_admin", "password": "admin-password"}
            else:
                value = {
                    "tenant_id": tenant_id,
                    "dbname": tenant_name,
                    "username": tenant_name,
                    "password": "tenant-password",
                }
            return {"SecretString": json.dumps(value)}

        client.get_secret_value.side_effect = get_secret
        admin_cursor = MagicMock()
        admin_cursor.fetchone.side_effect = [None, None]
        admin_connection = MagicMock()
        admin_connection.__enter__.return_value = admin_connection
        admin_connection.cursor.return_value.__enter__.return_value = admin_cursor
        tenant_cursor = MagicMock()
        tenant_connection = MagicMock()
        tenant_connection.__enter__.return_value = tenant_connection
        tenant_connection.cursor.return_value.__enter__.return_value = tenant_cursor
        restricted_cursor = MagicMock()
        restricted_cursor.fetchone.return_value = (tenant_name, tenant_name)
        restricted_connection = MagicMock()
        restricted_connection.__enter__.return_value = restricted_connection
        restricted_connection.cursor.return_value.__enter__.return_value = restricted_cursor

        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_DATABASE_ENABLED": "true",
                    "GVISOR_APP_DATABASE_HOST": "database.internal",
                    "GVISOR_APP_DATABASE_ADMIN_SECRET_ARN": "admin-secret-arn",
                },
                clear=True,
            ),
            patch(
                "psycopg.connect",
                side_effect=[admin_connection, tenant_connection, restricted_connection],
            ) as connect,
        ):
            result = database.provision_tenant_database(tenant_id, secrets_client=client)

        self.assertEqual(result.database_name, tenant_name)
        self.assertEqual(result.secret_arn, "tenant-secret-arn")
        self.assertEqual(connect.call_count, 3)
        self.assertEqual(connect.call_args_list[0].kwargs["dbname"], "postgres")
        self.assertEqual(connect.call_args_list[1].kwargs["dbname"], tenant_name)
        self.assertEqual(connect.call_args_list[2].kwargs["user"], tenant_name)
        self.assertEqual(connect.call_args_list[2].kwargs["password"], "tenant-password")
        self.assertGreater(admin_cursor.execute.call_count, 8)
        self.assertEqual(tenant_cursor.execute.call_count, 2)
        restricted_cursor.execute.assert_called_once_with("SELECT current_database(), current_user")

    def test_shared_gateway_auth_is_least_privilege_and_tenant_scoped(self) -> None:
        tenant_id = "a" * 24
        tenant_name = f"tenant_{tenant_id}"
        tenant_database = database.TenantDatabase(
            tenant_id,
            tenant_name,
            tenant_name,
            "tenant-secret-arn",
            f"postgresql://{tenant_name}:tenant-password@database.internal:5432/{tenant_name}",
        )
        client = MagicMock()
        client.describe_secret.return_value = {"ARN": "gateway-secret-arn"}

        def get_secret(*, SecretId):
            if SecretId == "admin-secret-arn":
                value = {"username": "gvisor_admin", "password": "admin-password"}
            else:
                value = {"username": "gvisor_gateway_auth", "password": "gateway-password"}
            return {"SecretString": json.dumps(value)}

        client.get_secret_value.side_effect = get_secret
        cluster_cursor = MagicMock()
        cluster_cursor.fetchone.return_value = None
        cluster_connection = MagicMock()
        cluster_connection.__enter__.return_value = cluster_connection
        cluster_connection.cursor.return_value.__enter__.return_value = cluster_cursor
        tenant_cursor = MagicMock()
        tenant_connection = MagicMock()
        tenant_connection.__enter__.return_value = tenant_connection
        tenant_connection.cursor.return_value.__enter__.return_value = tenant_cursor

        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_DATABASE_HOST": "database.internal",
                    "GVISOR_APP_DATABASE_ADMIN_SECRET_ARN": "admin-secret-arn",
                },
                clear=True,
            ),
            patch("psycopg.connect", side_effect=[cluster_connection, tenant_connection]) as connect,
        ):
            auth = database.ensure_database_gateway_auth(tenant_database, secrets_client=client)

        self.assertEqual(auth.username, "gvisor_gateway_auth")
        self.assertEqual(auth.secret_arn, "gateway-secret-arn")
        self.assertEqual(connect.call_count, 2)
        self.assertEqual(connect.call_args_list[0].kwargs["dbname"], "postgres")
        self.assertEqual(connect.call_args_list[1].kwargs["dbname"], tenant_name)
        statements = [str(call.args[0]) for call in tenant_cursor.execute.call_args_list]
        self.assertTrue(any("SECURITY DEFINER" in statement for statement in statements))
        self.assertTrue(any("REVOKE ALL ON gvisor_gateway.credentials" in statement for statement in statements))
        self.assertTrue(any("REVOKE ALL ON FUNCTION" in statement for statement in statements))
        upsert = next(
            call
            for call in tenant_cursor.execute.call_args_list
            if "INSERT INTO gvisor_gateway.credentials" in str(call.args[0])
        )
        self.assertEqual(
            upsert.args[1],
            (tenant_name, tenant_name, "tenant-password", tenant_id),
        )

    def test_shared_gateway_auth_reconciles_existing_unprivileged_role_on_aurora(self) -> None:
        tenant_id = "b" * 24
        tenant_name = f"tenant_{tenant_id}"
        tenant_database = database.TenantDatabase(
            tenant_id,
            tenant_name,
            tenant_name,
            "tenant-secret-arn",
            f"postgresql://{tenant_name}:tenant-password@database.internal:5432/{tenant_name}",
        )
        client = MagicMock()
        client.describe_secret.return_value = {"ARN": "gateway-secret-arn"}
        client.get_secret_value.side_effect = lambda *, SecretId: {
            "SecretString": json.dumps(
                {"username": "gvisor_admin", "password": "admin-password"}
                if SecretId == "admin-secret-arn"
                else {"username": "gvisor_gateway_auth", "password": "gateway-password"}
            )
        }
        cluster_cursor = MagicMock()
        cluster_cursor.fetchone.return_value = (True, False, False, False, False, False, False, False)
        cluster_connection = MagicMock()
        cluster_connection.__enter__.return_value = cluster_connection
        cluster_connection.cursor.return_value.__enter__.return_value = cluster_cursor
        tenant_connection = MagicMock()
        tenant_connection.__enter__.return_value = tenant_connection
        tenant_connection.cursor.return_value.__enter__.return_value = MagicMock()

        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_DATABASE_HOST": "database.internal",
                    "GVISOR_APP_DATABASE_ADMIN_SECRET_ARN": "admin-secret-arn",
                },
                clear=True,
            ),
            patch("psycopg.connect", side_effect=[cluster_connection, tenant_connection]),
        ):
            database.ensure_database_gateway_auth(tenant_database, secrets_client=client)

        alter = next(
            str(call.args[0])
            for call in cluster_cursor.execute.call_args_list
            if "ALTER ROLE" in str(call.args[0]) and "PASSWORD" in str(call.args[0])
        )
        self.assertNotIn("NOSUPERUSER", alter)
        self.assertNotIn("NOREPLICATION", alter)
