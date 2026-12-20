#!/usr/bin/env python3
"""Move tenant PostgreSQL credentials from Secrets Manager to Parameter Store.

Each tenant credential is copied unchanged (same password, so the tenant's
role, gateway entry and running sandboxes keep working) into a free Standard
SecureString parameter encrypted with the tenant-database KMS key. The user
record is then repointed with a conditional write. Old secrets are scheduled
for deletion only with --delete-legacy, after a recovery window.

Without --apply the script only reports what it would do. Run it after the app
version that reads Parameter Store is deployed: that version also falls back
to the parameter when a record still names a deleted secret.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

import boto3
from botocore.exceptions import ClientError


def _code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


def migrate(args: argparse.Namespace) -> int:
    session = boto3.session.Session(region_name=args.region)
    table = session.resource("dynamodb").Table(args.table)
    secrets = session.client("secretsmanager")
    ssm = session.client("ssm")
    prefix = args.prefix.strip("/")

    records: list[dict[str, Any]] = []
    scan: dict[str, Any] = {
        "ProjectionExpression": "identity_hash, tenant_id, database_secret_arn, database_status",
    }
    while True:
        page = table.scan(**scan)
        records.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            break
        scan["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    counts = {"migrated": 0, "already": 0, "skipped": 0, "failed": 0, "deleted": 0}
    for record in records:
        tenant_id = str(record.get("tenant_id") or "")
        old = str(record.get("database_secret_arn") or "")
        if not tenant_id or not old:
            counts["skipped"] += 1
            continue
        if old.startswith("arn:") and ":ssm:" in old:
            counts["already"] += 1
            continue
        name = f"/{prefix}/{tenant_id}/postgres"
        try:
            value = secrets.get_secret_value(SecretId=old)["SecretString"]
            payload = json.loads(value)
            if payload.get("tenant_id") != tenant_id or payload.get("dbname") != f"tenant_{tenant_id[:40]}":
                raise RuntimeError("secret does not belong to this tenant")
            if not args.apply:
                print(f"would migrate {tenant_id}: {old} -> {name}")
                counts["migrated"] += 1
                continue
            arguments: dict[str, Any] = {
                "Name": name,
                "Description": f"Restricted PostgreSQL credential for tenant {tenant_id}",
                "Value": json.dumps(payload, separators=(",", ":")),
                "Type": "SecureString",
                "Tier": "Standard",
                "KeyId": args.kms_key_id,
                "Tags": [
                    {"Key": "sandbox.gvisor.dev/tenant", "Value": tenant_id},
                    {"Key": "sandbox.gvisor.dev/purpose", "Value": "tenant-postgres"},
                ],
            }
            try:
                ssm.put_parameter(**arguments)
            except ClientError as exc:
                if _code(exc) != "ParameterAlreadyExists":
                    raise
            parameter = ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]
            if json.loads(parameter["Value"]).get("password") != payload.get("password"):
                raise RuntimeError("existing parameter holds a different password; not repointing")
            table.update_item(
                Key={"identity_hash": record["identity_hash"]},
                UpdateExpression="SET database_secret_arn = :new",
                ConditionExpression="database_secret_arn = :old",
                ExpressionAttributeValues={":new": parameter["ARN"], ":old": old},
            )
            counts["migrated"] += 1
            print(f"migrated {tenant_id}")
            if args.delete_legacy:
                secrets.delete_secret(SecretId=old, RecoveryWindowInDays=args.recovery_days)
                counts["deleted"] += 1
        except Exception as exc:  # report every tenant, keep going
            counts["failed"] += 1
            print(f"FAILED {tenant_id}: {exc}", file=sys.stderr)

    print(json.dumps(counts))
    return 1 if counts["failed"] else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--table", default="gvisor-chatgpt-users")
    parser.add_argument("--prefix", default="gvisor-eks/tenants")
    parser.add_argument("--kms-key-id", required=True)
    parser.add_argument("--apply", action="store_true", help="write parameters and repoint records")
    parser.add_argument("--delete-legacy", action="store_true", help="schedule migrated secrets for deletion")
    parser.add_argument("--recovery-days", type=int, default=7, choices=range(7, 31))
    args = parser.parse_args()
    if args.delete_legacy and not args.apply:
        parser.error("--delete-legacy requires --apply")
    return migrate(args)


if __name__ == "__main__":
    raise SystemExit(main())
