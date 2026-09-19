from __future__ import annotations

import os
import unittest
from unittest.mock import MagicMock, patch

from cryptography import x509
from cryptography.x509.oid import NameOID

from gvisor_chatgpt_app import database_gateway
from gvisor_chatgpt_app.database import DatabaseGatewayAuth, TenantDatabase


class MissingResource(Exception):
    status = 404


class DatabaseGatewayTests(unittest.TestCase):
    def _database(self, tenant: str = "a" * 24) -> TenantDatabase:
        return TenantDatabase(
            tenant_id=tenant,
            database_name=f"tenant_{tenant}",
            role_name=f"tenant_{tenant}",
            secret_arn="arn:secret",
            url=f"postgresql://tenant_{tenant}:secret-value@aurora.internal:5432/tenant_{tenant}",
        )

    def test_sandbox_access_is_loopback_tenant_bound_and_contains_no_password(self) -> None:
        tenant = "a" * 24
        with patch.dict(
            os.environ,
            {"GVISOR_APP_DATABASE_GATEWAY_IMAGE": "gateway@sha256:test"},
            clear=True,
        ):
            access = database_gateway.gateway_access(tenant)

        environment = access.environment()
        self.assertEqual(access.host, "database-gateway.gvisor-database-gateway.svc.cluster.local")
        self.assertEqual(environment["PGHOST"], "127.0.0.1")
        self.assertEqual(environment["PGDATABASE"], f"tenant_{tenant}")
        self.assertEqual(environment["PGUSER"], f"tenant_{tenant}")
        self.assertEqual(environment["PGSSLMODE"], "disable")
        self.assertEqual(environment["PGCONNECT_TIMEOUT"], "150")
        self.assertIn("connect_timeout=150", environment["DATABASE_URL"])
        self.assertNotIn("PGPASSWORD", environment)
        self.assertNotIn("password", environment["DATABASE_URL"].lower())
        self.assertEqual(access.proxy().tls_secret_name, "database-gateway-client-tls")

    def test_secret_data_treats_null_or_invalid_values_as_missing(self) -> None:
        core = MagicMock()
        core.read_namespaced_secret.return_value.data = {"client.crt": None}
        self.assertIsNone(database_gateway._secret_data(core, "tenant-test", "tls"))

        core.read_namespaced_secret.return_value.data = {"client.crt": "not base64"}
        self.assertIsNone(database_gateway._secret_data(core, "tenant-test", "tls"))

    def test_shared_certificate_identity_and_gateway_config_enforce_tenant_role(self) -> None:
        tenant = "a" * 24
        role = f"tenant_{tenant}"
        host = "database-gateway.gvisor-database-gateway.svc.cluster.local"
        ca = database_gateway._new_ca()
        server_bundle = database_gateway._issue_certificate(
            ca, database_gateway.SHARED_GATEWAY_NAME, server=True, dns_names=[host]
        )
        client_bundle = database_gateway._issue_certificate(ca, role, server=False)
        server = x509.load_pem_x509_certificate(server_bundle["server.crt"].encode())
        client = x509.load_pem_x509_certificate(client_bundle["client.crt"].encode())
        self.assertEqual(server.issuer, client.issuer)
        names = server.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        self.assertIn(host, names.get_values_for_type(x509.DNSName))
        common_name = client.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        self.assertEqual(common_name[0].value, role)

        config = database_gateway._pgbouncer_config(
            self._database(tenant),
            DatabaseGatewayAuth("gvisor_gateway_auth", "gateway-secret", "arn:gateway"),
        )
        self.assertIn("* = host=aurora.internal port=5432 auth_user=gvisor_gateway_auth", config)
        self.assertIn("auth_type = cert", config)
        self.assertIn("auth_query = SELECT uname, phash FROM gvisor_gateway.user_lookup($1)", config)
        self.assertIn("client_tls_sslmode = verify-full", config)
        self.assertIn("client_tls_protocols = tlsv1.3", config)
        self.assertIn("server_tls_sslmode = verify-full", config)
        self.assertIn("pool_mode = transaction", config)
        self.assertIn("max_db_connections = 10", config)
        self.assertIn("server_connect_timeout = 90", config)
        self.assertIn("server_login_retry = 1", config)
        self.assertIn("query_wait_timeout = 120", config)
        self.assertNotIn("secret-value", config)
        self.assertNotIn(f"tenant_{tenant}", config)

    def test_gateway_resume_timeouts_are_bounded(self) -> None:
        auth = DatabaseGatewayAuth("gvisor_gateway_auth", "gateway-secret", "arn:gateway")
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_DATABASE_GATEWAY_SERVER_CONNECT_TIMEOUT": "90",
                    "GVISOR_APP_DATABASE_GATEWAY_SERVER_LOGIN_RETRY": "2",
                    "GVISOR_APP_DATABASE_GATEWAY_QUERY_WAIT_TIMEOUT": "150",
                },
                clear=True,
            ),
        ):
            config = database_gateway._pgbouncer_config(self._database(), auth)
        self.assertIn("server_connect_timeout = 90", config)
        self.assertIn("server_login_retry = 2", config)
        self.assertIn("query_wait_timeout = 150", config)

        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_DATABASE_GATEWAY_SERVER_CONNECT_TIMEOUT": "90",
                    "GVISOR_APP_DATABASE_GATEWAY_QUERY_WAIT_TIMEOUT": "30",
                },
                clear=True,
            ),
            self.assertRaisesRegex(ValueError, "resume timeouts"),
        ):
            database_gateway._pgbouncer_config(self._database(), auth)

    def test_reconcile_creates_one_shared_deployment_and_tenant_client_secret(self) -> None:
        core = MagicMock()
        core.read_namespaced_secret.side_effect = MissingResource()
        apps = MagicMock()
        networking = MagicMock()
        policy_api = MagicMock()
        auth = DatabaseGatewayAuth("gvisor_gateway_auth", "gateway-secret", "arn:gateway")
        tenant = "a" * 24
        ca_bundle = {"ca.crt": "shared-ca", "ca.key": "shared-ca-key"}
        server_bundle = {
            "ca.crt": "shared-ca",
            "server.crt": "server-certificate",
            "server.key": "server-key",
        }
        client_bundle = {
            "ca.crt": "shared-ca",
            "client.crt": f"client-for-tenant_{tenant}",
            "client.key": "client-key",
        }
        with (
            patch.dict(
                os.environ,
                {
                    "GVISOR_APP_DATABASE_GATEWAY_ENABLED": "true",
                    "GVISOR_APP_DATABASE_GATEWAY_IMAGE": "gateway@sha256:test",
                    "GVISOR_APP_DATABASE_VPC_CIDR": "10.42.0.0/16",
                },
                clear=True,
            ),
            patch.object(database_gateway, "ensure_database_gateway_auth", return_value=auth),
            patch.object(database_gateway, "_new_ca", return_value=ca_bundle),
            patch.object(
                database_gateway,
                "_issue_certificate",
                side_effect=[server_bundle, client_bundle],
            ),
            patch.object(database_gateway, "_certificate_fingerprint", return_value="fingerprint"),
        ):
            access = database_gateway.reconcile_database_gateway(
                core,
                apps,
                networking,
                policy_api,
                f"tenant-{tenant}",
                self._database(tenant),
            )

        self.assertEqual(access.username, f"tenant_{tenant}")
        deployment = apps.create_namespaced_deployment.call_args.args[1]
        self.assertEqual(deployment.metadata.name, database_gateway.SHARED_GATEWAY_NAME)
        self.assertNotIn(database_gateway.TENANT_LABEL, deployment.metadata.labels)
        self.assertEqual(deployment.spec.replicas, 2)
        self.assertEqual(
            deployment.spec.selector.match_labels,
            {
                database_gateway.GATEWAY_LABEL: "true",
                database_gateway.GATEWAY_SCOPE_LABEL: "shared",
            },
        )
        mounted_secret_names = {
            volume.secret.secret_name
            for volume in deployment.spec.template.spec.volumes
            if volume.secret is not None
        }
        self.assertEqual(
            mounted_secret_names,
            {database_gateway.CONFIG_SECRET_NAME, database_gateway.SERVER_TLS_SECRET_NAME},
        )
        self.assertNotIn(database_gateway.CA_SECRET_NAME, mounted_secret_names)
        client_secrets = [
            call.args[1]
            for call in core.create_namespaced_secret.call_args_list
            if call.args[0] == f"tenant-{tenant}"
        ]
        self.assertEqual(len(client_secrets), 1)
        self.assertEqual(client_secrets[0].string_data["client.crt"], f"client-for-tenant_{tenant}")

    def test_legacy_cleanup_targets_only_authenticated_tenant_resources(self) -> None:
        core = MagicMock()
        apps = MagicMock()
        networking = MagicMock()
        policy_api = MagicMock()
        tenant = "a" * 24
        with patch.dict(os.environ, {}, clear=True):
            database_gateway.delete_legacy_tenant_gateway(
                core, apps, networking, policy_api, tenant
            )
        name = f"tenant-{tenant}"
        namespace = "gvisor-database-gateway"
        apps.delete_namespaced_deployment.assert_called_once_with(name, namespace)
        core.delete_namespaced_service.assert_called_once_with(name, namespace)
        core.delete_namespaced_secret.assert_any_call(f"{name}-config", namespace)
        core.delete_namespaced_secret.assert_any_call(f"{name}-pki", namespace)

    def test_gateway_rejects_user_supplied_identifiers(self) -> None:
        with (
            patch.dict(os.environ, {"GVISOR_APP_DATABASE_GATEWAY_IMAGE": "gateway"}, clear=True),
            self.assertRaises(ValueError),
        ):
            database_gateway.gateway_access("../../another-tenant")


if __name__ == "__main__":
    unittest.main()
