from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from botocore.exceptions import ClientError


@dataclass(frozen=True)
class TenantDatabase:
    tenant_id: str
    database_name: str
    role_name: str
    secret_arn: str
    url: str


@dataclass(frozen=True)
class DatabaseGatewayAuth:
    """Credential used only by trusted PgBouncer pods for auth_query."""

    username: str
    password: str
    secret_arn: str


def database_enabled() -> bool:
    return os.getenv("GVISOR_APP_DATABASE_ENABLED", "false").lower() in {"1", "true", "yes"}


def database_connect_timeout() -> int:
    """Return a timeout long enough for an auto-paused Aurora cell to resume."""

    timeout = int(os.getenv("GVISOR_APP_DATABASE_CONNECT_TIMEOUT", "150"))
    if not 30 <= timeout <= 600:
        raise ValueError("database connect timeout must be between 30 and 600 seconds")
    return timeout


def database_identifiers(tenant_id: str) -> tuple[str, str]:
    if not tenant_id or any(character not in "0123456789abcdef" for character in tenant_id):
        raise ValueError("tenant_id must be lowercase hexadecimal")
    suffix = tenant_id[:40]
    return f"tenant_{suffix}", f"tenant_{suffix}"


def credential_store() -> str:
    """Where new tenant credentials are kept: Parameter Store (default) or Secrets Manager.

    One Secrets Manager secret per tenant costs $0.40 a month, which grows with
    every free sign-up. Standard SecureString parameters are free, encrypted
    with the same customer-managed KMS key, and scoped by the same IAM prefix.
    """

    store = os.getenv("GVISOR_APP_DATABASE_CREDENTIAL_STORE", "ssm").strip().lower()
    if store not in {"ssm", "secretsmanager"}:
        raise ValueError("GVISOR_APP_DATABASE_CREDENTIAL_STORE must be ssm or secretsmanager")
    return store


def _secret_name(tenant_id: str) -> str:
    prefix = os.getenv("GVISOR_APP_DATABASE_SECRET_PREFIX", "gvisor/tenants").strip("/")
    return f"{prefix}/{tenant_id}/postgres"


def _parameter_name(tenant_id: str) -> str:
    return "/" + _secret_name(tenant_id)


def _is_parameter_reference(reference: str) -> bool:
    return reference.startswith("arn:") and ":ssm:" in reference and ":parameter/" in reference


def _aws_client(service: str) -> Any:
    import boto3

    return boto3.client(service, region_name=os.getenv("AWS_REGION", "us-east-1"))


def _error_code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


def _load_json_parameter(client: Any, name: str) -> tuple[str, dict[str, Any]]:
    response = client.get_parameter(Name=name, WithDecryption=True)
    parameter = response["Parameter"]
    value = json.loads(parameter["Value"])
    if not isinstance(value, dict):
        raise RuntimeError("database credential parameter must contain a JSON object")
    return str(parameter["ARN"]), value


def _legacy_tenant_secret(client: Any | None, tenant_id: str) -> dict[str, Any] | None:
    """Return a tenant's pre-Parameter Store credential, if one is still readable."""

    if client is None:
        return None
    try:
        return _load_json_secret(client, _secret_name(tenant_id))
    except ClientError as exc:
        if _error_code(exc) in {"ResourceNotFoundException", "InvalidRequestException", "AccessDeniedException"}:
            return None
        raise


def _tenant_parameter(
    client: Any,
    tenant_id: str,
    database_name: str,
    role_name: str,
    *,
    legacy_secrets_client: Any | None = None,
) -> tuple[str, dict[str, Any]]:
    name = _parameter_name(tenant_id)
    try:
        return _load_json_parameter(client, name)
    except ClientError as exc:
        if _error_code(exc) != "ParameterNotFound":
            raise

    # Keep the password of a tenant provisioned before the move, so its
    # existing role, gateway entry and running sandboxes keep working.
    payload = _legacy_tenant_secret(legacy_secrets_client, tenant_id)
    if payload is not None:
        if payload.get("tenant_id") != tenant_id or payload.get("dbname") != database_name:
            raise RuntimeError("legacy tenant database secret does not match the tenant")
    else:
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
        "Value": json.dumps(payload, separators=(",", ":")),
        "Type": "SecureString",
        "Tier": "Standard",
        "Tags": [
            {"Key": "sandbox.gvisor.dev/tenant", "Value": tenant_id},
            {"Key": "sandbox.gvisor.dev/purpose", "Value": "tenant-postgres"},
        ],
    }
    kms_key_id = os.getenv("GVISOR_APP_DATABASE_SECRET_KMS_KEY_ID")
    if kms_key_id:
        arguments["KeyId"] = kms_key_id
    try:
        client.put_parameter(**arguments)
    except ClientError as exc:
        if _error_code(exc) != "ParameterAlreadyExists":
            raise
    # Read back: returns the ARN, and the winner's value if another replica raced us.
    return _load_json_parameter(client, name)


def _gateway_secret_name() -> str:
    prefix = os.getenv("GVISOR_APP_DATABASE_SECRET_PREFIX", "gvisor/tenants").strip("/")
    return f"{prefix}/_gateway/pgbouncer-auth"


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


def _gateway_secret(client: Any) -> DatabaseGatewayAuth:
    """Get or create the single least-privilege PgBouncer lookup credential."""

    name = _gateway_secret_name()
    username = "gvisor_gateway_auth"
    try:
        description = client.describe_secret(SecretId=name)
        payload = _load_json_secret(client, name)
        if payload.get("username") != username or not payload.get("password"):
            raise RuntimeError("database gateway authentication secret is malformed")
        return DatabaseGatewayAuth(username, str(payload["password"]), description["ARN"])
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
            raise

    payload = {
        "username": username,
        "password": secrets.token_urlsafe(48),
        "version": 1,
    }
    arguments: dict[str, Any] = {
        "Name": name,
        "Description": "Restricted authentication-query credential for the shared PostgreSQL gateway",
        "SecretString": json.dumps(payload, separators=(",", ":")),
        "Tags": [
            {"Key": "sandbox.gvisor.dev/purpose", "Value": "shared-postgres-gateway-auth"},
        ],
    }
    kms_key_id = os.getenv("GVISOR_APP_DATABASE_SECRET_KMS_KEY_ID")
    if kms_key_id:
        arguments["KmsKeyId"] = kms_key_id
    try:
        created = client.create_secret(**arguments)
        return DatabaseGatewayAuth(username, payload["password"], created["ARN"])
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ResourceExistsException":
            raise
        description = client.describe_secret(SecretId=name)
        existing = _load_json_secret(client, name)
        if existing.get("username") != username or not existing.get("password"):
            raise RuntimeError("database gateway authentication secret is malformed") from exc
        return DatabaseGatewayAuth(username, str(existing["password"]), description["ARN"])


def ensure_database_gateway_auth(
    database: TenantDatabase,
    *,
    secrets_client: Any | None = None,
) -> DatabaseGatewayAuth:
    """Install the shared gateway's restricted auth_query path for one tenant.

    The tenant password is kept in a protected table in that tenant's database.
    Only a SECURITY DEFINER function, executable by the shared lookup role, can
    return it, and only when the certificate-bound role name matches the single
    row.  Tenant roles cannot read the table or execute the function.
    """

    import boto3
    import psycopg
    from psycopg import sql

    expected_database, expected_role = database_identifiers(database.tenant_id)
    if database.database_name != expected_database or database.role_name != expected_role:
        raise RuntimeError("tenant database identity does not match its internal tenant ID")
    parsed = urlsplit(database.url)
    tenant_password = unquote(parsed.password or "")
    if not tenant_password:
        raise RuntimeError("tenant database credential is unavailable to the trusted controller")

    client = secrets_client or boto3.client("secretsmanager", region_name=os.getenv("AWS_REGION", "us-east-1"))
    gateway = _gateway_secret(client)
    auth_connection_limit = int(os.getenv("GVISOR_APP_DATABASE_GATEWAY_AUTH_CONNECTION_LIMIT", "100"))
    if not 10 <= auth_connection_limit <= 1000:
        raise ValueError("database gateway auth connection limit must be between 10 and 1000")
    admin_secret = _load_json_secret(client, os.environ["GVISOR_APP_DATABASE_ADMIN_SECRET_ARN"])
    connection_options = {
        "host": os.environ["GVISOR_APP_DATABASE_HOST"],
        "port": int(os.getenv("GVISOR_APP_DATABASE_PORT", "5432")),
        "user": admin_secret["username"],
        "password": admin_secret["password"],
        "sslmode": os.getenv("GVISOR_APP_DATABASE_SSLMODE", "require"),
        "connect_timeout": database_connect_timeout(),
        "autocommit": True,
    }

    # Role membership and database CONNECT are cluster-wide operations.
    with psycopg.connect(
        **connection_options,
        dbname=os.getenv("GVISOR_APP_DATABASE_ADMIN_DATABASE", "postgres"),
    ) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock(hashtext('gvisor-shared-database-gateway'))")
        cursor.execute(
            """
            SELECT r.rolcanlogin, r.rolinherit, r.rolsuper, r.rolcreatedb,
                   r.rolcreaterole, r.rolreplication, r.rolbypassrls,
                   EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member = r.oid)
            FROM pg_roles r
            WHERE r.rolname = %s
            """,
            (gateway.username,),
        )
        existing_role = cursor.fetchone()
        if existing_role is None:
            cursor.execute(
                sql.SQL(
                    "CREATE ROLE {} LOGIN NOINHERIT NOCREATEDB NOCREATEROLE PASSWORD {}"
                ).format(sql.Identifier(gateway.username), sql.Literal(gateway.password))
            )
        else:
            # Aurora's rds_superuser is deliberately not a PostgreSQL superuser,
            # so it cannot issue ALTER ROLE ... NOSUPERUSER/NOREPLICATION even
            # when those flags are already false. Verify immutable dangerous
            # attributes and memberships, then alter only attributes CREATEROLE
            # administrators are permitted to manage.
            if any(bool(value) for value in existing_role[2:]):
                raise RuntimeError("database gateway authentication role has elevated privileges")
            cursor.execute(
                sql.SQL("ALTER ROLE {} WITH LOGIN NOINHERIT NOCREATEDB NOCREATEROLE PASSWORD {}").format(
                    sql.Identifier(gateway.username), sql.Literal(gateway.password)
                )
            )
        cursor.execute(
            sql.SQL("ALTER ROLE {} SET statement_timeout = '5s'").format(sql.Identifier(gateway.username))
        )
        cursor.execute(
            sql.SQL("ALTER ROLE {} CONNECTION LIMIT {}").format(
                sql.Identifier(gateway.username), sql.Literal(auth_connection_limit)
            )
        )
        cursor.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(database.database_name), sql.Identifier(gateway.username)
            )
        )
        cursor.execute("SELECT pg_advisory_unlock(hashtext('gvisor-shared-database-gateway'))")

    # The gateway role can call exactly one function in each tenant database.
    # It cannot SELECT the credential table, create objects, or assume roles.
    with psycopg.connect(
        **connection_options,
        dbname=database.database_name,
    ) as connection, connection.cursor() as cursor:
        cursor.execute("CREATE SCHEMA IF NOT EXISTS gvisor_gateway")
        cursor.execute("REVOKE ALL ON SCHEMA gvisor_gateway FROM PUBLIC")
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS gvisor_gateway.credentials (
                role_name text PRIMARY KEY,
                database_name text NOT NULL,
                password text NOT NULL,
                tenant_id text NOT NULL UNIQUE,
                updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                CHECK (role_name = database_name),
                CHECK (role_name ~ '^tenant_[0-9a-f]{16,40}$')
            )
            """
        )
        cursor.execute("REVOKE ALL ON gvisor_gateway.credentials FROM PUBLIC")
        cursor.execute(
            sql.SQL("REVOKE ALL ON gvisor_gateway.credentials FROM {}").format(
                sql.Identifier(gateway.username)
            )
        )
        cursor.execute(
            """
            INSERT INTO gvisor_gateway.credentials
                (role_name, database_name, password, tenant_id, updated_at)
            VALUES (%s, %s, %s, %s, clock_timestamp())
            ON CONFLICT (role_name) DO UPDATE SET
                database_name = EXCLUDED.database_name,
                password = EXCLUDED.password,
                tenant_id = EXCLUDED.tenant_id,
                updated_at = clock_timestamp()
            """,
            (database.role_name, database.database_name, tenant_password, database.tenant_id),
        )
        cursor.execute(
            """
            CREATE OR REPLACE FUNCTION gvisor_gateway.user_lookup(
                i_username text, OUT uname text, OUT phash text
            ) RETURNS record
            LANGUAGE sql
            SECURITY DEFINER
            SET search_path = pg_catalog, pg_temp
            AS $function$
                SELECT role_name, password
                FROM gvisor_gateway.credentials
                WHERE role_name = i_username
                  AND database_name = i_username
                  AND role_name ~ '^tenant_[0-9a-f]{16,40}$'
            $function$
            """
        )
        cursor.execute(
            "REVOKE ALL ON FUNCTION gvisor_gateway.user_lookup(text) FROM PUBLIC"
        )
        cursor.execute(
            sql.SQL("GRANT USAGE ON SCHEMA gvisor_gateway TO {}").format(
                sql.Identifier(gateway.username)
            )
        )
        cursor.execute(
            sql.SQL("GRANT EXECUTE ON FUNCTION gvisor_gateway.user_lookup(text) TO {}").format(
                sql.Identifier(gateway.username)
            )
        )
    return gateway


def _connection_url(host: str, port: int, database_name: str, username: str, password: str) -> str:
    user = quote(username, safe="")
    credential = quote(password, safe="")
    database = quote(database_name, safe="")
    return (
        f"postgresql://{user}:{credential}@{host}:{port}/{database}"
        f"?sslmode=require&connect_timeout={database_connect_timeout()}&application_name=gvisor_sandbox"
    )


def provision_tenant_database(
    tenant_id: str,
    *,
    secrets_client: Any | None = None,
    ssm_client: Any | None = None,
) -> TenantDatabase:
    """Idempotently create one restricted PostgreSQL database and credential for a tenant."""

    if not database_enabled():
        raise RuntimeError("tenant PostgreSQL is disabled")
    import psycopg
    from psycopg import sql

    database_name, role_name = database_identifiers(tenant_id)
    client = secrets_client or _aws_client("secretsmanager")
    if credential_store() == "ssm":
        secret_arn, tenant_secret = _tenant_parameter(
            ssm_client or _aws_client("ssm"),
            tenant_id,
            database_name,
            role_name,
            legacy_secrets_client=client,
        )
    else:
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
        "connect_timeout": database_connect_timeout(),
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


def load_tenant_database(
    tenant_id: str,
    secret_arn: str,
    *,
    secrets_client: Any | None = None,
    ssm_client: Any | None = None,
) -> TenantDatabase:
    """Load an already-provisioned tenant credential without using the database administrator.

    ``secret_arn`` is the stored credential reference: a Parameter Store ARN for
    current tenants, or a Secrets Manager ARN or name for tenants recorded
    before the move. A legacy reference whose secret has since been migrated
    and deleted falls back to the tenant's parameter.
    """

    database_name, role_name = database_identifiers(tenant_id)
    if _is_parameter_reference(secret_arn):
        secret_arn, payload = _load_json_parameter(ssm_client or _aws_client("ssm"), secret_arn)
    else:
        try:
            payload = _load_json_secret(secrets_client or _aws_client("secretsmanager"), secret_arn)
        except ClientError as exc:
            if _error_code(exc) not in {"ResourceNotFoundException", "InvalidRequestException"}:
                raise
            secret_arn, payload = _load_json_parameter(ssm_client or _aws_client("ssm"), _parameter_name(tenant_id))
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
