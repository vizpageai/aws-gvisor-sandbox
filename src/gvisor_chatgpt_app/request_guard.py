from __future__ import annotations

import hashlib
import os
import time
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class GuardLimits:
    read_per_minute: int = 240
    write_per_minute: int = 60

    @classmethod
    def from_environment(cls) -> GuardLimits:
        return cls(
            read_per_minute=max(1, int(os.getenv("GVISOR_APP_READ_REQUESTS_PER_MINUTE", "240"))),
            write_per_minute=max(1, int(os.getenv("GVISOR_APP_WRITE_REQUESTS_PER_MINUTE", "60"))),
        )


class DistributedRequestGuard:
    """DynamoDB-backed fixed-window guard shared by every MCP replica."""

    def __init__(self, table: Any, limits: GuardLimits | None = None) -> None:
        self.table = table
        self.limits = limits or GuardLimits.from_environment()

    def enforce(self, identity_hash: str, operation: str, *, write: bool) -> None:
        from botocore.exceptions import ClientError

        now = int(time.time())
        window = now // 60
        category = "write" if write else "read"
        maximum = self.limits.write_per_minute if write else self.limits.read_per_minute
        subject = hashlib.sha256(identity_hash.encode()).hexdigest()[:32]
        try:
            self.table.update_item(
                Key={
                    "tenant_id": f"GUARD#{subject}",
                    "resource_key": f"RATE#{category}#{window}",
                },
                UpdateExpression="SET expires_at=:expires, operation_sample=:operation ADD request_count :one",
                ConditionExpression="attribute_not_exists(request_count) OR request_count < :maximum",
                ExpressionAttributeValues={
                    ":expires": now + 180,
                    ":operation": operation[:128],
                    ":one": 1,
                    ":maximum": maximum,
                },
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                raise PermissionError(
                    f"{category} request rate exceeded; retry after the current minute"
                ) from exc
            raise


def operation_is_write(name: str) -> bool:
    return not name.startswith(("get_", "list_", "read_"))
