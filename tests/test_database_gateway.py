from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from cryptography import x509

from gvisor_chatgpt_app import database_gateway
from gvisor_chatgpt_app.database import TenantDatabase


class DatabaseGatewayTests(unittest.TestCase):
    def test_sandbox_access_is_loopback_and_contains_no_password(self) -> None:
        with patch.dict(
            os.environ,
            {"GVISOR_APP_DATABASE_GATEWAY_IMAGE": "gateway@sha256:test"},
            clear=True,
        ):
            access = database_gateway.gateway_access("a" * 24)

        environment = access.environment()
        self.assertEqual(environment["PGHOST"], "127.0.0.1")
        self.assertEqual(environment["PGUSER"], "sandbox")
        self.assertEqual(environment["PGSSLMODE"], "disable")
        self.assertNotIn("PGPASSWORD", environment)
        self.assertNotIn("password", environment["DATABASE_URL"].lower())
        self.assertEqual(access.proxy().tls_secret_name, "database-gateway-client-tls")

    def test_gateway_configuration_enforces_mutual_and_upstream_tls(self) -> None:
        tenant = "a" * 24
        host = f"tenant-{tenant}.gvisor-database-gateway.svc.cluster.local"
        bundle = database_gateway._certificate_bundle(tenant, host)
        server = x509.load_pem_x509_certificate(bundle["server.crt"].encode())
        client = x509.load_pem_x509_certificate(bundle["client.crt"].encode())
        self.assertEqual(server.issuer, client.issuer)
        names = server.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        self.assertIn(host, names.get_values_for_type(x509.DNSName))

        database = TenantDatabase(
            tenant_id=tenant,
            database_name=f"tenant_{tenant}",
            role_name=f"tenant_{tenant}",
            secret_arn="arn:secret",
            url=f"postgresql://tenant_{tenant}:secret-value@aurora.internal:5432/tenant_{tenant}",
        )
        config = database_gateway._pgbouncer_config(database, bundle)
        self.assertIn("auth_type = cert", config)
        self.assertIn("client_tls_sslmode = verify-full", config)
        self.assertIn("client_tls_protocols = tlsv1.3", config)
        self.assertIn("server_tls_sslmode = verify-full", config)
        self.assertIn("pool_mode = transaction", config)
        self.assertIn("max_db_connections = 10", config)
        self.assertIn("password=secret-value", config)

    def test_gateway_rejects_user_supplied_identifiers(self) -> None:
        with (
            patch.dict(os.environ, {"GVISOR_APP_DATABASE_GATEWAY_IMAGE": "gateway"}, clear=True),
            self.assertRaises(ValueError),
        ):
            database_gateway.gateway_access("../../another-tenant")


if __name__ == "__main__":
    unittest.main()
