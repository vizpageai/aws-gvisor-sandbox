from __future__ import annotations

import base64
import hashlib
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

from gvisor_sandbox import DatabaseProxy

from .database import (
    DatabaseGatewayAuth,
    TenantDatabase,
    database_connect_timeout,
    database_identifiers,
    ensure_database_gateway_auth,
)

GATEWAY_LABEL = "sandbox.gvisor.dev/database-gateway"
GATEWAY_SCOPE_LABEL = "sandbox.gvisor.dev/gateway-scope"
TENANT_LABEL = "gvisor-sandbox/tenant"
SHARED_GATEWAY_NAME = "database-gateway"
CA_SECRET_NAME = "database-gateway-ca"
SERVER_TLS_SECRET_NAME = "database-gateway-server-tls"
CONFIG_SECRET_NAME = "database-gateway-config"


@dataclass(frozen=True)
class GatewayAccess:
    host: str
    port: int
    database: str
    username: str
    client_tls_secret: str
    proxy_image: str

    @property
    def database_url(self) -> str:
        return (
            f"postgresql://{self.username}@127.0.0.1:5432/{self.database}"
            f"?sslmode=disable&connect_timeout={database_connect_timeout()}&application_name=gvisor_sandbox"
        )

    def environment(self) -> dict[str, str]:
        return {
            "DATABASE_URL": self.database_url,
            "PGHOST": "127.0.0.1",
            "PGPORT": "5432",
            "PGDATABASE": self.database,
            "PGUSER": self.username,
            "PGCONNECT_TIMEOUT": str(database_connect_timeout()),
            # The sidecar encrypts and mutually authenticates the network hop.
            # Only its private in-pod loopback hop is intentionally plaintext.
            "PGSSLMODE": "disable",
        }

    def proxy(self, *, dynamic: bool = False, tls_secret_namespace: str | None = None) -> DatabaseProxy:
        return DatabaseProxy(
            image=self.proxy_image,
            upstream_host=self.host,
            upstream_port=self.port,
            tls_secret_name=self.client_tls_secret,
            dynamic=dynamic,
            tls_secret_namespace=tls_secret_namespace,
        )


def database_gateway_enabled() -> bool:
    return os.getenv("GVISOR_APP_DATABASE_GATEWAY_ENABLED", "false").lower() in {"1", "true", "yes"}


def _safe_tenant(tenant_id: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{16,40}", tenant_id):
        raise ValueError("tenant_id must be an internal lowercase hexadecimal identifier")
    return tenant_id


def _gateway_namespace() -> str:
    return os.getenv("GVISOR_APP_DATABASE_GATEWAY_NAMESPACE", "gvisor-database-gateway")


def _gateway_host() -> str:
    return f"{SHARED_GATEWAY_NAME}.{_gateway_namespace()}.svc.cluster.local"


def gateway_access(tenant_id: str) -> GatewayAccess:
    tenant = _safe_tenant(tenant_id)
    database, role = database_identifiers(tenant)
    return GatewayAccess(
        host=_gateway_host(),
        port=5432,
        database=database,
        username=role,
        client_tls_secret="database-gateway-client-tls",
        proxy_image=os.environ["GVISOR_APP_DATABASE_GATEWAY_IMAGE"],
    )


def _reconcile(create: Callable[[], Any], patch: Callable[[], Any]) -> None:
    try:
        create()
    except Exception as exc:
        if getattr(exc, "status", None) != 409:
            raise
        patch()


def _secret_data(core: Any, namespace: str, name: str) -> dict[str, str] | None:
    try:
        secret = core.read_namespaced_secret(name, namespace)
    except Exception as exc:
        if getattr(exc, "status", None) == 404:
            return None
        raise
    decoded: dict[str, str] = {}
    try:
        for key, value in (secret.data or {}).items():
            if not isinstance(value, str) or not value:
                return None
            decoded[key] = base64.b64decode(value, validate=True).decode("utf-8")
    except (TypeError, ValueError, UnicodeDecodeError):
        return None
    return decoded


def _new_ca() -> dict[str, str]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    now = datetime.now(timezone.utc)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "gVisor shared database gateway CA")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_encipherment=False,
                key_cert_sign=True,
                key_agreement=False,
                content_commitment=False,
                data_encipherment=False,
                encipher_only=False,
                decipher_only=False,
                crl_sign=True,
            ),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )
    return {
        "ca.crt": certificate.public_bytes(serialization.Encoding.PEM).decode(),
        "ca.key": key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode(),
    }


def _valid_ca(bundle: dict[str, str] | None) -> bool:
    if bundle is None or not {"ca.crt", "ca.key"}.issubset(bundle):
        return False
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        certificate = x509.load_pem_x509_certificate(bundle["ca.crt"].encode())
        key = serialization.load_pem_private_key(bundle["ca.key"].encode(), password=None)
        certificate_key = certificate.public_key()
        if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(
            certificate_key, ec.EllipticCurvePublicKey
        ):
            return False
        return (
            certificate.not_valid_after_utc > datetime.now(timezone.utc) + timedelta(days=365)
            and certificate_key.public_numbers() == key.public_key().public_numbers()
        )
    except (TypeError, ValueError):
        return False


def _issue_certificate(
    ca_bundle: dict[str, str],
    common_name: str,
    *,
    server: bool,
    dns_names: list[str] | None = None,
) -> dict[str, str]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    ca = x509.load_pem_x509_certificate(ca_bundle["ca.crt"].encode())
    ca_key = serialization.load_pem_private_key(ca_bundle["ca.key"].encode(), password=None)
    if not isinstance(ca_key, ec.EllipticCurvePrivateKey):
        raise ValueError("database gateway CA key must be an elliptic-curve private key")
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]))
        .issuer_name(ca.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage(
                [ExtendedKeyUsageOID.SERVER_AUTH if server else ExtendedKeyUsageOID.CLIENT_AUTH]
            ),
            critical=True,
        )
    )
    if dns_names:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(name) for name in dns_names]), critical=False
        )
    certificate = builder.sign(ca_key, hashes.SHA256())
    prefix = "server" if server else "client"
    return {
        "ca.crt": ca_bundle["ca.crt"],
        f"{prefix}.crt": certificate.public_bytes(serialization.Encoding.PEM).decode(),
        f"{prefix}.key": key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode(),
        "fingerprint": certificate.fingerprint(hashes.SHA256()).hex(),
    }


def _valid_leaf(
    bundle: dict[str, str] | None,
    ca_bundle: dict[str, str],
    common_name: str,
    *,
    server: bool,
    dns_name: str | None = None,
) -> bool:
    prefix = "server" if server else "client"
    if bundle is None or not {"ca.crt", f"{prefix}.crt", f"{prefix}.key"}.issubset(bundle):
        return False
    try:
        from cryptography import x509
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

        if bundle["ca.crt"] != ca_bundle["ca.crt"]:
            return False
        ca = x509.load_pem_x509_certificate(ca_bundle["ca.crt"].encode())
        certificate = x509.load_pem_x509_certificate(bundle[f"{prefix}.crt"].encode())
        private_key = serialization.load_pem_private_key(bundle[f"{prefix}.key"].encode(), password=None)
        ca_public_key = ca.public_key()
        certificate_public_key = certificate.public_key()
        if not isinstance(ca_public_key, ec.EllipticCurvePublicKey):
            return False
        if not isinstance(certificate_public_key, ec.EllipticCurvePublicKey) or not isinstance(
            private_key, ec.EllipticCurvePrivateKey
        ):
            return False
        if certificate_public_key.public_numbers() != private_key.public_key().public_numbers():
            return False
        names = certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        if len(names) != 1 or names[0].value != common_name:
            return False
        if certificate.not_valid_after_utc <= datetime.now(timezone.utc) + timedelta(days=30):
            return False
        usage = certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        expected_usage = ExtendedKeyUsageOID.SERVER_AUTH if server else ExtendedKeyUsageOID.CLIENT_AUTH
        if expected_usage not in usage:
            return False
        if dns_name is not None:
            sans = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            if dns_name not in sans.get_values_for_type(x509.DNSName):
                return False
        signature_hash = certificate.signature_hash_algorithm
        if signature_hash is None:
            return False
        ca_public_key.verify(
            certificate.signature,
            certificate.tbs_certificate_bytes,
            ec.ECDSA(signature_hash),
        )
        return True
    except (InvalidSignature, TypeError, ValueError, x509.ExtensionNotFound):
        return False


def _certificate_fingerprint(pem: str) -> str:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes

    return x509.load_pem_x509_certificate(pem.encode()).fingerprint(hashes.SHA256()).hex()


def _pgbouncer_config(database: TenantDatabase, auth: DatabaseGatewayAuth) -> str:
    parsed = urlsplit(database.url)
    if not parsed.hostname:
        raise ValueError("tenant database URL has no backend hostname")
    max_clients = int(os.getenv("GVISOR_APP_DATABASE_GATEWAY_MAX_CLIENTS", "1000"))
    pool_size = int(os.getenv("GVISOR_APP_DATABASE_GATEWAY_POOL_SIZE", "10"))
    server_connect_timeout = int(
        os.getenv("GVISOR_APP_DATABASE_GATEWAY_SERVER_CONNECT_TIMEOUT", "90")
    )
    server_login_retry = int(os.getenv("GVISOR_APP_DATABASE_GATEWAY_SERVER_LOGIN_RETRY", "1"))
    query_wait_timeout = int(os.getenv("GVISOR_APP_DATABASE_GATEWAY_QUERY_WAIT_TIMEOUT", "120"))
    if not 1 <= pool_size <= max_clients <= 10000:
        raise ValueError("database gateway pool/client limits are invalid")
    if not (
        10 <= server_connect_timeout <= 300
        and 1 <= server_login_retry <= 60
        and server_connect_timeout <= query_wait_timeout <= 600
    ):
        raise ValueError("database gateway resume timeouts are invalid")
    if auth.username != "gvisor_gateway_auth":
        raise ValueError("database gateway auth role is not the fixed least-privilege role")
    return f"""[databases]
* = host={parsed.hostname} port={parsed.port or 5432} auth_user={auth.username}

[pgbouncer]
listen_addr = 0.0.0.0
listen_port = 5432
unix_socket_dir =
pidfile =
auth_type = cert
auth_file = /etc/pgbouncer/userlist.txt
auth_user = {auth.username}
auth_query = SELECT uname, phash FROM gvisor_gateway.user_lookup($1)
client_tls_sslmode = verify-full
client_tls_ca_file = /var/run/gateway-tls/ca.crt
client_tls_cert_file = /var/run/gateway-tls/server.crt
client_tls_key_file = /var/run/gateway-tls/server.key
client_tls_protocols = tlsv1.3
server_tls_sslmode = verify-full
server_tls_ca_file = /etc/ssl/certs/aws-rds-global-bundle.pem
server_tls_protocols = tlsv1.2,tlsv1.3
pool_mode = transaction
max_client_conn = {max_clients}
default_pool_size = {pool_size}
min_pool_size = 0
reserve_pool_size = 2
reserve_pool_timeout = 3
max_db_connections = {pool_size}
max_user_connections = {pool_size}
max_prepared_statements = 100
server_reset_query = DISCARD ALL
server_reset_query_always = 1
server_check_query = select 1
server_check_delay = 30
server_connect_timeout = {server_connect_timeout}
server_login_retry = {server_login_retry}
server_idle_timeout = 60
query_timeout = 65
query_wait_timeout = {query_wait_timeout}
client_idle_timeout = 900
idle_transaction_timeout = 70
log_connections = 1
log_disconnections = 1
application_name_add_host = 1
ignore_startup_parameters = extra_float_digits,options
"""


def _userlist(auth: DatabaseGatewayAuth) -> str:
    if any(character in auth.password for character in '\r\n"'):
        raise ValueError("database gateway auth password is not safe for the PgBouncer auth file")
    return f'"{auth.username}" "{auth.password}"\n'


def reconcile_database_gateway(
    core: Any,
    apps: Any,
    networking: Any,
    policy_api: Any,
    tenant_namespace: str,
    database: TenantDatabase,
) -> GatewayAccess:
    """Reconcile one HA shared gateway plus a tenant-bound client identity."""

    if not database_gateway_enabled():
        raise RuntimeError("secure database gateway is disabled")
    from kubernetes import client

    access = gateway_access(database.tenant_id)
    if access.database != database.database_name or access.username != database.role_name:
        raise RuntimeError("gateway access does not match the provisioned tenant database")
    auth = ensure_database_gateway_auth(database)
    gateway_namespace = _gateway_namespace()
    common_labels = {
        "app": SHARED_GATEWAY_NAME,
        GATEWAY_LABEL: "true",
        "app.kubernetes.io/managed-by": "gvisor-chatgpt-app",
        GATEWAY_SCOPE_LABEL: "shared",
    }
    shared_selector = {GATEWAY_LABEL: "true", GATEWAY_SCOPE_LABEL: "shared"}
    namespace_body = client.V1Namespace(
        metadata=client.V1ObjectMeta(
            name=gateway_namespace,
            labels={
                "kubernetes.io/metadata.name": gateway_namespace,
                "pod-security.kubernetes.io/enforce": "restricted",
                "pod-security.kubernetes.io/audit": "restricted",
                "pod-security.kubernetes.io/warn": "restricted",
            },
        )
    )
    _reconcile(lambda: core.create_namespace(namespace_body), lambda: core.patch_namespace(gateway_namespace, namespace_body))

    ca_bundle = _secret_data(core, gateway_namespace, CA_SECRET_NAME)
    if not _valid_ca(ca_bundle):
        ca_bundle = _new_ca()
    assert ca_bundle is not None
    ca_secret = client.V1Secret(
        metadata=client.V1ObjectMeta(
            name=CA_SECRET_NAME,
            namespace=gateway_namespace,
            labels={**common_labels, "sandbox.gvisor.dev/purpose": "offline-client-ca"},
        ),
        type="Opaque",
        string_data=ca_bundle,
    )
    _reconcile(
        lambda: core.create_namespaced_secret(gateway_namespace, ca_secret),
        lambda: core.patch_namespaced_secret(CA_SECRET_NAME, gateway_namespace, ca_secret),
    )

    server_bundle = _secret_data(core, gateway_namespace, SERVER_TLS_SECRET_NAME)
    if not _valid_leaf(server_bundle, ca_bundle, SHARED_GATEWAY_NAME, server=True, dns_name=access.host):
        server_bundle = _issue_certificate(
            ca_bundle, SHARED_GATEWAY_NAME, server=True, dns_names=[access.host, SHARED_GATEWAY_NAME]
        )
    assert server_bundle is not None
    server_secret = client.V1Secret(
        metadata=client.V1ObjectMeta(
            name=SERVER_TLS_SECRET_NAME,
            namespace=gateway_namespace,
            labels={**common_labels, "sandbox.gvisor.dev/purpose": "server-tls"},
        ),
        # PgBouncer uses explicit server.crt/server.key paths rather than the
        # tls.crt/tls.key names required by Kubernetes' built-in TLS type.
        type="Opaque",
        string_data={key: server_bundle[key] for key in ("ca.crt", "server.crt", "server.key")},
    )
    _reconcile(
        lambda: core.create_namespaced_secret(gateway_namespace, server_secret),
        lambda: core.patch_namespaced_secret(SERVER_TLS_SECRET_NAME, gateway_namespace, server_secret),
    )

    client_bundle = _secret_data(core, tenant_namespace, access.client_tls_secret)
    if not _valid_leaf(client_bundle, ca_bundle, database.role_name, server=False):
        client_bundle = _issue_certificate(ca_bundle, database.role_name, server=False)
    assert client_bundle is not None
    client_secret = client.V1Secret(
        metadata=client.V1ObjectMeta(
            name=access.client_tls_secret,
            namespace=tenant_namespace,
            labels={
                "app.kubernetes.io/managed-by": "gvisor-chatgpt-app",
                TENANT_LABEL: database.tenant_id,
                "sandbox.gvisor.dev/purpose": "database-gateway-client",
            },
        ),
        type="Opaque",
        string_data={key: client_bundle[key] for key in ("ca.crt", "client.crt", "client.key")},
    )
    _reconcile(
        lambda: core.create_namespaced_secret(tenant_namespace, client_secret),
        lambda: core.patch_namespaced_secret(access.client_tls_secret, tenant_namespace, client_secret),
    )

    config = _pgbouncer_config(database, auth)
    userlist = _userlist(auth)
    config_digest = hashlib.sha256((config + userlist).encode()).hexdigest()
    config_secret = client.V1Secret(
        metadata=client.V1ObjectMeta(name=CONFIG_SECRET_NAME, namespace=gateway_namespace, labels=common_labels),
        type="Opaque",
        string_data={"pgbouncer.ini": config, "userlist.txt": userlist},
    )
    _reconcile(
        lambda: core.create_namespaced_secret(gateway_namespace, config_secret),
        lambda: core.patch_namespaced_secret(CONFIG_SECRET_NAME, gateway_namespace, config_secret),
    )

    replicas = int(os.getenv("GVISOR_APP_DATABASE_GATEWAY_REPLICAS", "2"))
    if not 2 <= replicas <= 5:
        raise ValueError("production database gateway replicas must be between 2 and 5")
    deployment = client.V1Deployment(
        metadata=client.V1ObjectMeta(name=SHARED_GATEWAY_NAME, namespace=gateway_namespace, labels=common_labels),
        spec=client.V1DeploymentSpec(
            replicas=replicas,
            selector=client.V1LabelSelector(match_labels=shared_selector),
            strategy=client.V1DeploymentStrategy(
                type="RollingUpdate",
                rolling_update=client.V1RollingUpdateDeployment(max_surge=1, max_unavailable=0),
            ),
            template=client.V1PodTemplateSpec(
                metadata=client.V1ObjectMeta(
                    labels=common_labels,
                    annotations={
                        "sandbox.gvisor.dev/tls-fingerprint": _certificate_fingerprint(server_bundle["server.crt"]),
                        "sandbox.gvisor.dev/config-sha256": config_digest,
                    },
                ),
                spec=client.V1PodSpec(
                    automount_service_account_token=False,
                    enable_service_links=False,
                    termination_grace_period_seconds=30,
                    security_context=client.V1PodSecurityContext(
                        run_as_non_root=True,
                        run_as_user=65532,
                        run_as_group=65532,
                        fs_group=65532,
                        seccomp_profile=client.V1SeccompProfile(type="RuntimeDefault"),
                    ),
                    topology_spread_constraints=[
                        client.V1TopologySpreadConstraint(
                            max_skew=1,
                            topology_key="topology.kubernetes.io/zone",
                            when_unsatisfiable="ScheduleAnyway",
                            label_selector=client.V1LabelSelector(match_labels=shared_selector),
                        )
                    ],
                    containers=[
                        client.V1Container(
                            name="pgbouncer",
                            image=access.proxy_image,
                            args=["/etc/pgbouncer/pgbouncer.ini"],
                            ports=[client.V1ContainerPort(name="postgres", container_port=5432)],
                            resources=client.V1ResourceRequirements(
                                requests={"cpu": "100m", "memory": "64Mi"},
                                limits={"cpu": "500m", "memory": "256Mi"},
                            ),
                            readiness_probe=client.V1Probe(
                                tcp_socket=client.V1TCPSocketAction(port=5432), period_seconds=5, failure_threshold=3
                            ),
                            liveness_probe=client.V1Probe(
                                tcp_socket=client.V1TCPSocketAction(port=5432),
                                initial_delay_seconds=10,
                                period_seconds=10,
                                failure_threshold=3,
                            ),
                            security_context=client.V1SecurityContext(
                                allow_privilege_escalation=False,
                                capabilities=client.V1Capabilities(drop=["ALL"]),
                                read_only_root_filesystem=True,
                                run_as_non_root=True,
                                run_as_user=65532,
                                run_as_group=65532,
                            ),
                            volume_mounts=[
                                client.V1VolumeMount(name="config", mount_path="/etc/pgbouncer", read_only=True),
                                client.V1VolumeMount(name="tls", mount_path="/var/run/gateway-tls", read_only=True),
                                client.V1VolumeMount(name="tmp", mount_path="/tmp"),
                            ],
                        )
                    ],
                    volumes=[
                        client.V1Volume(
                            name="config",
                            secret=client.V1SecretVolumeSource(secret_name=CONFIG_SECRET_NAME, default_mode=0o440),
                        ),
                        client.V1Volume(
                            name="tls",
                            secret=client.V1SecretVolumeSource(secret_name=SERVER_TLS_SECRET_NAME, default_mode=0o440),
                        ),
                        client.V1Volume(name="tmp", empty_dir=client.V1EmptyDirVolumeSource(size_limit="32Mi")),
                    ],
                ),
            ),
        ),
    )
    _reconcile(
        lambda: apps.create_namespaced_deployment(gateway_namespace, deployment),
        lambda: apps.patch_namespaced_deployment(SHARED_GATEWAY_NAME, gateway_namespace, deployment),
    )

    service = client.V1Service(
        metadata=client.V1ObjectMeta(name=SHARED_GATEWAY_NAME, namespace=gateway_namespace, labels=common_labels),
        spec=client.V1ServiceSpec(
            type="ClusterIP",
            selector=shared_selector,
            ports=[client.V1ServicePort(name="postgres", port=5432, target_port=5432, protocol="TCP")],
        ),
    )
    _reconcile(
        lambda: core.create_namespaced_service(gateway_namespace, service),
        lambda: core.patch_namespaced_service(SHARED_GATEWAY_NAME, gateway_namespace, service),
    )

    tenant_namespaces = client.V1LabelSelector(
        match_expressions=[client.V1LabelSelectorRequirement(key=TENANT_LABEL, operator="Exists")]
    )
    gateway_policy = client.V1NetworkPolicy(
        metadata=client.V1ObjectMeta(name=SHARED_GATEWAY_NAME, namespace=gateway_namespace, labels=common_labels),
        spec=client.V1NetworkPolicySpec(
            pod_selector=client.V1LabelSelector(match_labels=shared_selector),
            policy_types=["Ingress", "Egress"],
            ingress=[
                client.V1NetworkPolicyIngressRule(
                    _from=[
                        client.V1NetworkPolicyPeer(
                            namespace_selector=tenant_namespaces,
                            pod_selector=client.V1LabelSelector(
                                match_labels={"sandbox.platform/managed": "true"}
                            ),
                        ),
                        client.V1NetworkPolicyPeer(
                            namespace_selector=client.V1LabelSelector(
                                match_labels={
                                    "kubernetes.io/metadata.name": os.getenv(
                                        "GVISOR_APP_NEUTRAL_POOL_NAMESPACE", "gvisor-instant-pool"
                                    )
                                }
                            ),
                            pod_selector=client.V1LabelSelector(
                                match_labels={
                                    "sandbox.platform/managed": "true",
                                    "sandbox.platform/claimed": "true",
                                }
                            ),
                        ),
                    ],
                    ports=[client.V1NetworkPolicyPort(port=5432, protocol="TCP")],
                )
            ],
            egress=[
                client.V1NetworkPolicyEgressRule(
                    to=[
                        client.V1NetworkPolicyPeer(
                            namespace_selector=client.V1LabelSelector(
                                match_labels={"kubernetes.io/metadata.name": "kube-system"}
                            ),
                            pod_selector=client.V1LabelSelector(match_labels={"k8s-app": "kube-dns"}),
                        )
                    ],
                    ports=[
                        client.V1NetworkPolicyPort(port=53, protocol="UDP"),
                        client.V1NetworkPolicyPort(port=53, protocol="TCP"),
                    ],
                ),
                client.V1NetworkPolicyEgressRule(
                    to=[
                        client.V1NetworkPolicyPeer(
                            ip_block=client.V1IPBlock(cidr=os.environ["GVISOR_APP_DATABASE_VPC_CIDR"])
                        )
                    ],
                    ports=[client.V1NetworkPolicyPort(port=5432, protocol="TCP")],
                ),
            ],
        ),
    )
    _reconcile(
        lambda: networking.create_namespaced_network_policy(gateway_namespace, gateway_policy),
        lambda: networking.patch_namespaced_network_policy(SHARED_GATEWAY_NAME, gateway_namespace, gateway_policy),
    )

    disruption_budget = client.V1PodDisruptionBudget(
        metadata=client.V1ObjectMeta(name=SHARED_GATEWAY_NAME, namespace=gateway_namespace, labels=common_labels),
        spec=client.V1PodDisruptionBudgetSpec(
            min_available=1,
            selector=client.V1LabelSelector(match_labels=shared_selector),
        ),
    )
    _reconcile(
        lambda: policy_api.create_namespaced_pod_disruption_budget(gateway_namespace, disruption_budget),
        lambda: policy_api.patch_namespaced_pod_disruption_budget(
            SHARED_GATEWAY_NAME, gateway_namespace, disruption_budget
        ),
    )
    return access


def delete_legacy_tenant_gateway(
    core: Any,
    apps: Any,
    networking: Any,
    policy_api: Any,
    tenant_id: str,
) -> None:
    """Remove obsolete per-tenant compute after its sandbox rollout migration."""

    name = f"tenant-{_safe_tenant(tenant_id)}"
    namespace = _gateway_namespace()

    def delete(call: Callable[[], Any]) -> None:
        try:
            call()
        except Exception as exc:
            if getattr(exc, "status", None) != 404:
                raise

    delete(lambda: apps.delete_namespaced_deployment(name, namespace))
    delete(lambda: core.delete_namespaced_service(name, namespace))
    delete(lambda: networking.delete_namespaced_network_policy(name, namespace))
    delete(lambda: policy_api.delete_namespaced_pod_disruption_budget(name, namespace))
    delete(lambda: core.delete_namespaced_secret(f"{name}-config", namespace))
    delete(lambda: core.delete_namespaced_secret(f"{name}-pki", namespace))
