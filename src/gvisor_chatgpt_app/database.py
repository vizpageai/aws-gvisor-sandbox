from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from botocore.exceptions import ClientError


@dataclass(frozen=True)
class TenantDatabase:
    tenant_id: str
    database_name: str
    role_name: str
    secret_arn: str
    url: str


def database_enabled() -> bool:
    return os.getenv("GVISOR_APP_DATABASE_ENABLED", "false").lower() in {"1", "true", "yes"}


def database_identifiers(tenant_id: str) -> tuple[str, str]:
    if not tenant_id or any(character not in "0123456789abcdef" for character in tenant_id):
        raise ValueError("tenant_id must be lowercase hexadecimal")
    suffix = tenant_id[:40]
    return f"tenant_{suffix}", f"tenant_{suffix}"


def _secret_name(tenant_id: str) -> str:
    prefix = os.getenv("GVISOR_APP_DATABASE_SECRET_PREFIX", "gvisor/tenants").strip("/")
    return f"{prefix}/{tenant_id}/postgres"


def _load_json_secret(client: Any, secret_id: str) -> dict[str, Any]:
    response = client.get_secret_value(SecretId=secret_id)
    value = json.loads(response["SecretString"])
    if not isinstance(value, dict):
        raise RuntimeError("database secret must contain a JSON object")
    return value


def _tenant_secret(client: Any, tenant_id: str, database_name: str, role_name: str) -> tuple[str, dict[str, Any]]:
    name = _secret_name(tenant_id)
    try:
        description = client.describe_secret(SecretId=name)
        return description["ARN"], _load_json_secret(client, name)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
            raise

    payload = {
        "username": role_name,
        "password": secrets.token_urlsafe(36),
        "dbname": database_name,
        "tenant_id": tenant_id,
        "version": 1,
    }
    arguments: dict[str, Any] = {
        "Name": name,
        "Description": f"Restricted PostgreSQL credential for tenant {tenant_id}",
        "SecretString": json.dumps(payload, separators=(",", ":")),
        "Tags": [
            {"Key": "sandbox.gvisor.dev/tenant", "Value": tenant_id},
            {"Key": "sandbox.gvisor.dev/purpose", "Value": "tenant-postgres"},
        ],
    }
    kms_key_id = os.getenv("GVISOR_APP_DATABASE_SECRET_KMS_KEY_ID")
    if kms_key_id:
        arguments["KmsKeyId"] = kms_key_id
    try:
        created = client.create_secret(**arguments)
        return created["ARN"], payload
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ResourceExistsException":
            raise
        description = client.describe_secret(SecretId=name)
        return description["ARN"], _load_json_secret(client, name)


def _connection_url(host: str, port: int, database_name: str, username: str, password: str) -> str:
    user = quote(username, safe="")
    credential = quote(password, safe="")
    database = quote(database_name, safe="")
    return (
        f"postgresql://{user}:{credential}@{host}:{port}/{database}"
        "?sslmode=require&connect_timeout=10&application_name=gvisor_sandbox"
    )


def provision_tenant_database(tenant_id: str, *, secrets_client: Any | None = None) -> TenantDatabase:
    """Idempotently create one restricted PostgreSQL database and credential for a tenant."""

    if not database_enabled():
        raise RuntimeError("tenant PostgreSQL is disabled")
    import boto3
    import psycopg
    from psycopg import sql

    database_name, role_name = database_identifiers(tenant_id)
    client = secrets_client or boto3.client("secretsmanager", region_name=os.getenv("AWS_REGION", "us-east-1"))
    secret_arn, tenant_secret = _tenant_secret(client, tenant_id, database_name, role_name)
    admin_secret = _load_json_secret(client, os.environ["GVISOR_APP_DATABASE_ADMIN_SECRET_ARN"])
    host = os.environ["GVISOR_APP_DATABASE_HOST"]
    port = int(os.getenv("GVISOR_APP_DATABASE_PORT", "5432"))
    admin_database = os.getenv("GVISOR_APP_DATABASE_ADMIN_DATABASE", "postgres")
    connection_options = {
        "host": host,
        "port": port,
        "dbname": admin_database,
        "user": admin_secret["username"],
        "password": admin_secret["password"],
        "sslmode": os.getenv("GVISOR_APP_DATABASE_SSLMODE", "require"),
        "connect_timeout": int(os.getenv("GVISOR_APP_DATABASE_CONNECT_TIMEOUT", "10")),
        "autocommit": True,
    }
    connection_limit = int(os.getenv("GVISOR_APP_DATABASE_ROLE_CONNECTION_LIMIT", "25"))
    if not 2 <= connection_limit <= 500:
        raise ValueError("tenant database role connection limit must be between 2 and 500")
    with psycopg.connect(**connection_options) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock(hashtext(%s))", (tenant_id,))
        for protected_database in ("postgres", os.getenv("GVISOR_APP_DATABASE_PLATFORM_DATABASE", "platform_control"), "template1"):
            cursor.execute(
                sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(sql.Identifier(protected_database))
            )
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role_name,))
        if cursor.fetchone() is None:
            cursor.execute(
                sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD {}").format(
                    sql.Identifier(role_name), sql.Literal(tenant_secret["password"])
                )
            )
        else:
            cursor.execute(
                sql.SQL("ALTER ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD {}").format(
                    sql.Identifier(role_name), sql.Literal(tenant_secret["password"])
                )
            )
        cursor.execute("SELECT 1 FROM pg_database WHERE datname = %s", (database_name,))
        if cursor.fetchone() is None:
            cursor.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8'").format(sql.Identifier(database_name))
            )
        cursor.execute(
            sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                sql.Identifier(database_name), sql.Identifier(str(admin_secret["username"]))
            )
        )
        cursor.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(database_name)))
        cursor.execute(
            sql.SQL("GRANT CONNECT, TEMPORARY ON DATABASE {} TO {}").format(
                sql.Identifier(database_name), sql.Identifier(role_name)
            )
        )
        cursor.execute(
            sql.SQL("ALTER ROLE {} SET statement_timeout = {}").format(
                sql.Identifier(role_name), sql.Literal(os.getenv("GVISOR_APP_DATABASE_STATEMENT_TIMEOUT", "60s"))
            )
        )
        cursor.execute(
            sql.SQL("ALTER ROLE {} SET idle_in_transaction_session_timeout = {}").format(
                sql.Identifier(role_name),
                sql.Literal(os.getenv("GVISOR_APP_DATABASE_IDLE_TRANSACTION_TIMEOUT", "60s")),
            )
        )
        cursor.execute(
            sql.SQL("ALTER ROLE {} SET temp_file_limit = {}").format(
                sql.Identifier(role_name), sql.Literal(os.getenv("GVISOR_APP_DATABASE_TEMP_FILE_LIMIT", "1GB"))
            )
        )
        cursor.execute(
            sql.SQL("ALTER ROLE {} CONNECTION LIMIT {}").format(
                sql.Identifier(role_name), sql.Literal(connection_limit)
            )
        )

    tenant_options = {**connection_options, "dbname": database_name}
    with psycopg.connect(**tenant_options) as connection, connection.cursor() as cursor:
        cursor.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
        cursor.execute(
            sql.SQL("GRANT USAGE, CREATE ON SCHEMA public TO {}").format(sql.Identifier(role_name))
        )

    restricted_options = {
        **tenant_options,
        "user": role_name,
        "password": tenant_secret["password"],
    }
    with psycopg.connect(**restricted_options) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT current_database(), current_user")
        identity = cursor.fetchone()
        if identity is None:
            raise RuntimeError("restricted tenant database connection returned no identity")
        current_database, current_user = identity
        if current_database != database_name or current_user != role_name:
            raise RuntimeError("restricted tenant database connection verification failed")

    url = _connection_url(host, port, database_name, role_name, tenant_secret["password"])
    return TenantDatabase(tenant_id, database_name, role_name, secret_arn, url)


def load_tenant_database(tenant_id: str, secret_arn: str, *, secrets_client: Any | None = None) -> TenantDatabase:
    """Load an already-provisioned tenant credential without using the database administrator."""

    import boto3

    database_name, role_name = database_identifiers(tenant_id)
    client = secrets_client or boto3.client("secretsmanager", region_name=os.getenv("AWS_REGION", "us-east-1"))
    payload = _load_json_secret(client, secret_arn)
    if payload.get("tenant_id") != tenant_id or payload.get("dbname") != database_name:
        raise RuntimeError("tenant database secret does not match the authenticated tenant")
    host = os.environ["GVISOR_APP_DATABASE_HOST"]
    port = int(os.getenv("GVISOR_APP_DATABASE_PORT", "5432"))
    return TenantDatabase(
        tenant_id,
        database_name,
        role_name,
        secret_arn,
        _connection_url(host, port, database_name, role_name, payload["password"]),
    )
