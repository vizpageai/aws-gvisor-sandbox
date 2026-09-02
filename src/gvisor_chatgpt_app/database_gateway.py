from __future__ import annotations

import base64
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from gvisor_sandbox import DatabaseProxy

from .database import TenantDatabase

GATEWAY_LABEL = "sandbox.gvisor.dev/database-gateway"
TENANT_LABEL = "gvisor-sandbox/tenant"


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
            "?sslmode=disable&connect_timeout=10&application_name=gvisor_sandbox"
        )

    def environment(self) -> dict[str, str]:
        return {
            "DATABASE_URL": self.database_url,
            "PGHOST": "127.0.0.1",
            "PGPORT": "5432",
            "PGDATABASE": self.database,
            "PGUSER": self.username,
            # The sidecar already encrypts and mutually authenticates the
            # network hop. Disable only the in-pod loopback TLS negotiation.
            "PGSSLMODE": "disable",
        }

    def proxy(
        self,
        *,
        dynamic: bool = False,
        tls_secret_namespace: str | None = None,
    ) -> DatabaseProxy:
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


def gateway_access(tenant_id: str) -> GatewayAccess:
    tenant = _safe_tenant(tenant_id)
    namespace = os.getenv("GVISOR_APP_DATABASE_GATEWAY_NAMESPACE", "gvisor-database-gateway")
    service = f"tenant-{tenant}"
    image = os.environ["GVISOR_APP_DATABASE_GATEWAY_IMAGE"]
    return GatewayAccess(
        host=f"{service}.{namespace}.svc.cluster.local",
        port=5432,
        database="sandbox",
        username="sandbox",
        client_tls_secret="database-gateway-client-tls",
        proxy_image=image,
    )


def _reconcile(create: Callable[[], Any], patch: Callable[[], Any]) -> None:
    try:
        create()
    except Exception as exc:
        if getattr(exc, "status", None) != 409:
            raise
        patch()


def _certificate_bundle(tenant_id: str, server_host: str) -> dict[str, str]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID, ObjectIdentifier

    now = datetime.now(timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"gVisor database CA {tenant_id}")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1825))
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
        .sign(ca_key, hashes.SHA256())
    )

    def issue(common_name: str, usage: ObjectIdentifier, dns_names: list[str]) -> tuple[bytes, bytes, x509.Certificate]:
        key = ec.generate_private_key(ec.SECP256R1())
        builder = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]))
            .issuer_name(ca.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=365))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([usage]), critical=True)
        )
        if dns_names:
            builder = builder.add_extension(
                x509.SubjectAlternativeName([x509.DNSName(name) for name in dns_names]), critical=False
            )
        certificate = builder.sign(ca_key, hashes.SHA256())
        return (
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ),
            certificate.public_bytes(serialization.Encoding.PEM),
            certificate,
        )

    server_key, server_cert, certificate = issue(
        f"gateway-{tenant_id}",
        ExtendedKeyUsageOID.SERVER_AUTH,
        [server_host, server_host.split(".", 1)[0]],
    )
    client_key, client_cert, _ = issue("sandbox", ExtendedKeyUsageOID.CLIENT_AUTH, [])
    ca_cert = ca.public_bytes(serialization.Encoding.PEM)
    return {
        "ca.crt": ca_cert.decode(),
        "server.crt": server_cert.decode(),
        "server.key": server_key.decode(),
        "client.crt": client_cert.decode(),
        "client.key": client_key.decode(),
        "fingerprint": certificate.fingerprint(hashes.SHA256()).hex(),
    }


def _existing_bundle(core: Any, namespace: str, name: str) -> dict[str, str] | None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes

    try:
        secret = core.read_namespaced_secret(name, namespace)
    except Exception as exc:
        if getattr(exc, "status", None) == 404:
            return None
        raise
    decoded = {key: base64.b64decode(value).decode() for key, value in (secret.data or {}).items()}
    required = {"ca.crt", "server.crt", "server.key", "client.crt", "client.key"}
    if not required.issubset(decoded):
        return None
    certificate = x509.load_pem_x509_certificate(decoded["server.crt"].encode())
    expires = certificate.not_valid_after_utc
    if expires <= datetime.now(timezone.utc) + timedelta(days=30):
        return None
    decoded["fingerprint"] = certificate.fingerprint(hashes.SHA256()).hex()
    return decoded


def _pgbouncer_config(database: TenantDatabase, bundle: dict[str, str]) -> str:
    from urllib.parse import unquote, urlsplit

    parsed = urlsplit(database.url)
    password = unquote(parsed.password or "")
    if not password or any(character in password for character in "\r\n;'"):
        raise ValueError("tenant database password is not safe for PgBouncer configuration")
    max_clients = int(os.getenv("GVISOR_APP_DATABASE_GATEWAY_MAX_CLIENTS", "50"))
    pool_size = int(os.getenv("GVISOR_APP_DATABASE_GATEWAY_POOL_SIZE", "10"))
    if not 1 <= pool_size <= max_clients <= 1000:
        raise ValueError("database gateway pool/client limits are invalid")
    return f"""[databases]
sandbox = host={parsed.hostname} port={parsed.port or 5432} dbname={database.database_name} user={database.role_name} password={password}

[pgbouncer]
listen_addr = 0.0.0.0
listen_port = 5432
unix_socket_dir =
pidfile =
auth_type = cert
auth_file = /etc/pgbouncer/userlist.txt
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
server_connect_timeout = 10
query_timeout = 65
query_wait_timeout = 30
client_idle_timeout = 900
idle_transaction_timeout = 70
log_connections = 1
log_disconnections = 1
application_name_add_host = 1
ignore_startup_parameters = extra_float_digits,options
"""


def reconcile_database_gateway(
    core: Any,
    apps: Any,
    networking: Any,
    policy_api: Any,
    tenant_namespace: str,
    database: TenantDatabase,
) -> GatewayAccess:
    """Reconcile a tenant-pinned, mTLS-only PgBouncer gateway and client identity."""

    if not database_gateway_enabled():
        raise RuntimeError("secure database gateway is disabled")
    from kubernetes import client

    access = gateway_access(database.tenant_id)
    gateway_namespace = os.getenv("GVISOR_APP_DATABASE_GATEWAY_NAMESPACE", "gvisor-database-gateway")
    name = f"tenant-{_safe_tenant(database.tenant_id)}"
    common_labels = {
        "app": "database-gateway",
        GATEWAY_LABEL: "true",
        TENANT_LABEL: database.tenant_id,
        "app.kubernetes.io/managed-by": "gvisor-chatgpt-app",
    }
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
    _reconcile(
        lambda: core.create_namespace(namespace_body),
        lambda: core.patch_namespace(gateway_namespace, namespace_body),
    )

    pki_name = f"{name}-pki"
    bundle = _existing_bundle(core, gateway_namespace, pki_name) or _certificate_bundle(
        database.tenant_id, access.host
    )
    pki_secret = client.V1Secret(
        metadata=client.V1ObjectMeta(name=pki_name, namespace=gateway_namespace, labels=common_labels),
        type="Opaque",
        string_data={key: value for key, value in bundle.items() if key != "fingerprint"},
    )
    _reconcile(
        lambda: core.create_namespaced_secret(gateway_namespace, pki_secret),
        lambda: core.patch_namespaced_secret(pki_name, gateway_namespace, pki_secret),
    )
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
        string_data={key: bundle[key] for key in ("ca.crt", "client.crt", "client.key")},
    )
    _reconcile(
        lambda: core.create_namespaced_secret(tenant_namespace, client_secret),
        lambda: core.patch_namespaced_secret(access.client_tls_secret, tenant_namespace, client_secret),
    )

    config_name = f"{name}-config"
    config_secret = client.V1Secret(
        metadata=client.V1ObjectMeta(name=config_name, namespace=gateway_namespace, labels=common_labels),
        type="Opaque",
        string_data={
            "pgbouncer.ini": _pgbouncer_config(database, bundle),
            "userlist.txt": '"sandbox" ""\n',
        },
    )
    _reconcile(
        lambda: core.create_namespaced_secret(gateway_namespace, config_secret),
        lambda: core.patch_namespaced_secret(config_name, gateway_namespace, config_secret),
    )

    replicas = int(os.getenv("GVISOR_APP_DATABASE_GATEWAY_REPLICAS", "2"))
    if not 2 <= replicas <= 5:
        raise ValueError("production database gateway replicas must be between 2 and 5")
    deployment = client.V1Deployment(
        metadata=client.V1ObjectMeta(name=name, namespace=gateway_namespace, labels=common_labels),
        spec=client.V1DeploymentSpec(
            replicas=replicas,
            selector=client.V1LabelSelector(match_labels={GATEWAY_LABEL: "true", TENANT_LABEL: database.tenant_id}),
            strategy=client.V1DeploymentStrategy(
                type="RollingUpdate",
                rolling_update=client.V1RollingUpdateDeployment(max_surge=1, max_unavailable=0),
            ),
            template=client.V1PodTemplateSpec(
                metadata=client.V1ObjectMeta(
                    labels=common_labels,
                    annotations={"sandbox.gvisor.dev/tls-fingerprint": bundle["fingerprint"]},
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
                            label_selector=client.V1LabelSelector(
                                match_labels={GATEWAY_LABEL: "true", TENANT_LABEL: database.tenant_id}
                            ),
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
                                client.V1VolumeMount(
                                    name="config", mount_path="/etc/pgbouncer", read_only=True
                                ),
                                client.V1VolumeMount(
                                    name="tls", mount_path="/var/run/gateway-tls", read_only=True
                                ),
                                client.V1VolumeMount(name="tmp", mount_path="/tmp"),
                            ],
                        )
                    ],
                    volumes=[
                        client.V1Volume(
                            name="config",
                            secret=client.V1SecretVolumeSource(secret_name=config_name, default_mode=0o440),
                        ),
                        client.V1Volume(
                            name="tls",
                            secret=client.V1SecretVolumeSource(secret_name=pki_name, default_mode=0o440),
                        ),
                        client.V1Volume(name="tmp", empty_dir=client.V1EmptyDirVolumeSource(size_limit="32Mi")),
                    ],
                ),
            ),
        ),
    )
    _reconcile(
        lambda: apps.create_namespaced_deployment(gateway_namespace, deployment),
        lambda: apps.patch_namespaced_deployment(name, gateway_namespace, deployment),
    )

    service = client.V1Service(
        metadata=client.V1ObjectMeta(name=name, namespace=gateway_namespace, labels=common_labels),
        spec=client.V1ServiceSpec(
            type="ClusterIP",
            selector={GATEWAY_LABEL: "true", TENANT_LABEL: database.tenant_id},
            ports=[client.V1ServicePort(name="postgres", port=5432, target_port=5432, protocol="TCP")],
        ),
    )
    _reconcile(
        lambda: core.create_namespaced_service(gateway_namespace, service),
        lambda: core.patch_namespaced_service(name, gateway_namespace, service),
    )

    gateway_policy = client.V1NetworkPolicy(
        metadata=client.V1ObjectMeta(name=name, namespace=gateway_namespace, labels=common_labels),
        spec=client.V1NetworkPolicySpec(
            pod_selector=client.V1LabelSelector(
                match_labels={GATEWAY_LABEL: "true", TENANT_LABEL: database.tenant_id}
            ),
            policy_types=["Ingress", "Egress"],
            ingress=[
                client.V1NetworkPolicyIngressRule(
                    _from=[
                        client.V1NetworkPolicyPeer(
                            namespace_selector=client.V1LabelSelector(
                                match_labels={TENANT_LABEL: database.tenant_id}
                            ),
                            pod_selector=client.V1LabelSelector(
                                match_labels={"sandbox.platform/managed": "true"}
                            ),
                        ),
                        client.V1NetworkPolicyPeer(
                            namespace_selector=client.V1LabelSelector(
                                match_labels={
                                    "kubernetes.io/metadata.name": os.getenv(
                                        "GVISOR_APP_NEUTRAL_POOL_NAMESPACE",
                                        "gvisor-instant-pool",
                                    )
                                }
                            ),
                            pod_selector=client.V1LabelSelector(
                                match_labels={
                                    "sandbox.platform/managed": "true",
                                    "sandbox.platform/claimed": "true",
                                    TENANT_LABEL: database.tenant_id,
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
        lambda: networking.patch_namespaced_network_policy(name, gateway_namespace, gateway_policy),
    )

    disruption_budget = client.V1PodDisruptionBudget(
        metadata=client.V1ObjectMeta(name=name, namespace=gateway_namespace, labels=common_labels),
        spec=client.V1PodDisruptionBudgetSpec(
            min_available=1,
            selector=client.V1LabelSelector(
                match_labels={GATEWAY_LABEL: "true", TENANT_LABEL: database.tenant_id}
            ),
        ),
    )
    _reconcile(
        lambda: policy_api.create_namespaced_pod_disruption_budget(gateway_namespace, disruption_budget),
        lambda: policy_api.patch_namespaced_pod_disruption_budget(name, gateway_namespace, disruption_budget),
    )
    return access
