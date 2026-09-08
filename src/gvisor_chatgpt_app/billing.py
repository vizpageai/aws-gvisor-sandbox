from __future__ import annotations

import math
import os
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Literal

PlanName = Literal["free", "personal", "builder", "advanced"]


@dataclass(frozen=True)
class Plan:
    name: PlanName
    monthly_price_cents: int
    included_credit_cents: int
    concurrent_sandboxes: int
    s3_gib: int
    ebs_gib: int
    postgres_mib: int
    schedules: int | None
    published_sites: int
    max_run_seconds: int | None
    instant: bool
    gpu: bool

    def public(self) -> dict[str, Any]:
        value = asdict(self)
        value["monthly_price_usd"] = self.monthly_price_cents / 100
        value["included_credit_usd"] = self.included_credit_cents / 100
        value["max_run_hours"] = (
            None if self.max_run_seconds is None else self.max_run_seconds // 3600
        )
        del value["monthly_price_cents"]
        del value["included_credit_cents"]
        del value["max_run_seconds"]
        return value


PLANS: dict[PlanName, Plan] = {
    "free": Plan("free", 0, 80, 1, 1, 0, 250, 0, 1, 3600, False, False),
    "personal": Plan("personal", 1000, 700, 3, 10, 8, 2048, 5, 1, 12 * 3600, True, True),
    "builder": Plan("builder", 2500, 2000, 10, 50, 25, 5120, 25, 5, 24 * 3600, True, True),
    "advanced": Plan("advanced", 4000, 3500, 20, 100, 50, 20480, None, 20, None, True, True),
}

SUBSCRIPTION_PRICE_ENV: dict[PlanName, str] = {
    "personal": "GVISOR_APP_STRIPE_PERSONAL_PRICE_ID",
    "builder": "GVISOR_APP_STRIPE_BUILDER_PRICE_ID",
    "advanced": "GVISOR_APP_STRIPE_ADVANCED_PRICE_ID",
}
CREDIT_PRICE_ENV = {
    5: "GVISOR_APP_STRIPE_CREDIT_5_PRICE_ID",
    10: "GVISOR_APP_STRIPE_CREDIT_10_PRICE_ID",
    25: "GVISOR_APP_STRIPE_CREDIT_25_PRICE_ID",
}
ACTIVE_SUBSCRIPTION_STATUSES = {"active", "trialing"}
MICRO_USD_PER_CENT = 10_000


def billing_enabled() -> bool:
    return os.getenv("GVISOR_APP_BILLING_ENABLED", "false").lower() in {"1", "true", "yes"}


def plan(name: str) -> Plan:
    try:
        return PLANS[name.lower()]  # type: ignore[index]
    except KeyError as exc:
        raise ValueError(f"unknown subscription plan {name!r}") from exc


def _month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


class BillingStore:
    """DynamoDB-backed entitlement and prepaid-credit authority.

    Stripe establishes payment state, but only signed, idempotently processed
    webhooks mutate entitlements or balances. Monetary values are integers in
    micro-USD so per-second metering never relies on floating point arithmetic.
    """

    def __init__(self, table: Any) -> None:
        self.table = table

    def ensure_account(self, tenant: dict[str, str]) -> dict[str, Any]:
        identity_hash = tenant["identity_hash"]
        current = self.table.get_item(
            Key={"identity_hash": identity_hash}, ConsistentRead=True
        ).get("Item", tenant)
        current_plan = str(current.get("billing_plan", "free"))
        if current_plan not in PLANS:
            current_plan = "free"
        if current_plan == "free" and current.get("billing_credit_period") != _month():
            self.table.update_item(
                Key={"identity_hash": identity_hash},
                UpdateExpression=(
                    "SET billing_plan=:plan, billing_subscription_status=:status, "
                    "billing_credit_period=:period, billing_included_microusd=:credit, "
                    "billing_purchased_microusd=if_not_exists(billing_purchased_microusd,:zero), "
                    "billing_version=if_not_exists(billing_version,:zero)+:one"
                ),
                ExpressionAttributeValues={
                    ":plan": "free",
                    ":status": "none",
                    ":period": _month(),
                    ":credit": PLANS["free"].included_credit_cents * MICRO_USD_PER_CENT,
                    ":zero": 0,
                    ":one": 1,
                },
            )
            current = self.table.get_item(
                Key={"identity_hash": identity_hash}, ConsistentRead=True
            ).get("Item", current)
        return current

    def public_account(self, tenant: dict[str, str]) -> dict[str, Any]:
        item = self.ensure_account(tenant)
        selected = plan(str(item.get("billing_plan", "free")))
        included = int(item.get("billing_included_microusd", 0))
        purchased = int(item.get("billing_purchased_microusd", 0))
        return {
            "plan": selected.public(),
            "subscription_status": str(item.get("billing_subscription_status", "none")),
            "included_credit_usd": round(included / 1_000_000, 6),
            "purchased_credit_usd": round(purchased / 1_000_000, 6),
            "available_credit_usd": round((included + purchased) / 1_000_000, 6),
            "credit_period": item.get("billing_credit_period"),
            "overage_enabled": False,
        }

    def effective_plan(self, tenant: dict[str, str]) -> Plan:
        if not billing_enabled():
            # Explicit opt-in prevents a partially configured billing rollout
            # from accidentally downgrading existing beta tenants.
            return PLANS["advanced"]
        item = self.ensure_account(tenant)
        return plan(str(item.get("billing_plan", "free")))

    def tenant_account(self, tenant_id: str) -> dict[str, Any]:
        from boto3.dynamodb.conditions import Key

        items = self.table.query(
            IndexName="tenant-id-index",
            KeyConditionExpression=Key("tenant_id").eq(tenant_id),
            Limit=1,
        ).get("Items", [])
        if not items:
            raise KeyError("billing tenant does not exist")
        return items[0]

    def require_credit(self, tenant: dict[str, str]) -> dict[str, Any]:
        account = self.ensure_account(tenant)
        available = int(account.get("billing_included_microusd", 0)) + int(
            account.get("billing_purchased_microusd", 0)
        )
        if available <= 0:
            raise PermissionError("compute credit is exhausted; purchase credit or wait for the next plan grant")
        return account

    def consume(
        self,
        tenant_id: str,
        sandbox: str,
        started: int,
        through: int,
        rate_microusd_hour: int,
    ) -> bool:
        """Idempotently meter one interval; return False when credit is exhausted."""

        if through <= started or rate_microusd_hour <= 0:
            return True
        from boto3.dynamodb.conditions import Key
        from botocore.exceptions import ClientError

        results = self.table.query(
            IndexName="tenant-id-index",
            KeyConditionExpression=Key("tenant_id").eq(tenant_id),
            Limit=1,
        ).get("Items", [])
        if not results:
            raise KeyError("billing tenant is not indexed yet")
        for _ in range(5):
            item = self.table.get_item(
                Key={"identity_hash": results[0]["identity_hash"]}, ConsistentRead=True
            ).get("Item", {})
            if "billing_metered_through" not in item:
                try:
                    self.table.update_item(
                        Key={"identity_hash": item["identity_hash"]},
                        UpdateExpression="SET billing_metered_through=:empty",
                        ConditionExpression="attribute_not_exists(billing_metered_through)",
                        ExpressionAttributeValues={":empty": {}},
                    )
                except ClientError as exc:
                    if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                        raise
                continue
            version = int(item.get("billing_version", 0))
            metered = dict(item.get("billing_metered_through", {}))
            previous = max(started, int(metered.get(sandbox, 0)))
            if previous >= through:
                return True
            amount_microusd = math.ceil((through - previous) * rate_microusd_hour / 3600)
            included = int(item.get("billing_included_microusd", 0))
            purchased = int(item.get("billing_purchased_microusd", 0))
            available = included + purchased
            charged = min(available, amount_microusd)
            from_included = min(included, charged)
            new_included = included - from_included
            new_purchased = purchased - (charged - from_included)
            try:
                self.table.update_item(
                    Key={"identity_hash": item["identity_hash"]},
                    UpdateExpression=(
                        "SET billing_included_microusd=:included, billing_purchased_microusd=:purchased, "
                        "billing_version=:next, billing_metered_through.#sandbox=:through"
                    ),
                    ConditionExpression="attribute_not_exists(billing_version) OR billing_version=:version",
                    ExpressionAttributeNames={"#sandbox": sandbox},
                    ExpressionAttributeValues={
                        ":included": new_included,
                        ":purchased": new_purchased,
                        ":next": version + 1,
                        ":version": version,
                        ":through": through,
                    },
                )
                return charged == amount_microusd
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
        raise RuntimeError("billing balance changed too frequently; retry metering")

    def _event_transaction(
        self,
        identity_hash: str,
        event_id: str,
        update_expression: str,
        values: dict[str, Any],
        names: dict[str, str] | None = None,
    ) -> bool:
        from botocore.exceptions import ClientError

        marker = {
            "identity_hash": f"stripe_event#{event_id}",
            "record_type": "stripe_event",
            "tenant_identity_hash": identity_hash,
            "expires_at": int(time.time()) + 400 * 86400,
        }
        update: dict[str, Any] = {
            "TableName": self.table.name,
            # table.meta.client inherits the DynamoDB resource parameter
            # transformer and accepts native Python values. Pre-serializing
            # these values turns numbers into nested maps and breaks numeric
            # update expressions.
            "Key": {"identity_hash": identity_hash},
            "UpdateExpression": update_expression,
            "ConditionExpression": "attribute_exists(identity_hash)",
            "ExpressionAttributeValues": values,
        }
        if names:
            update["ExpressionAttributeNames"] = names
        try:
            self.table.meta.client.transact_write_items(
                TransactItems=[
                    {
                        "Put": {
                            "TableName": self.table.name,
                            "Item": marker,
                            "ConditionExpression": "attribute_not_exists(identity_hash)",
                        }
                    },
                    {"Update": update},
                ]
            )
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
                raise
            marker_exists = self.table.get_item(
                Key={"identity_hash": marker["identity_hash"]}, ConsistentRead=True
            ).get("Item")
            if marker_exists:
                return False
            raise

    def grant_purchased_credit(
        self, identity_hash: str, event_id: str, customer: str, amount_cents: int
    ) -> bool:
        if amount_cents % 100 or amount_cents // 100 not in CREDIT_PRICE_ENV:
            raise ValueError("credit purchase amount is not an allowed pack")
        return self._event_transaction(
            identity_hash,
            event_id,
            (
                "SET stripe_customer_id=:customer, "
                "billing_purchased_microusd=if_not_exists(billing_purchased_microusd,:zero)+:credit, "
                "billing_version=if_not_exists(billing_version,:zero)+:one"
            ),
            {
                ":customer": customer,
                ":credit": amount_cents * MICRO_USD_PER_CENT,
                ":zero": 0,
                ":one": 1,
            },
        )

    def apply_subscription(
        self,
        identity_hash: str,
        event_id: str,
        customer: str,
        subscription: str,
        requested_plan: str,
        status: str,
        *,
        grant_monthly_credit: bool,
        period: str | None = None,
    ) -> bool:
        selected = plan(requested_plan)
        if selected.name == "free":
            raise ValueError("free does not have a Stripe subscription")
        effective = selected.name if status in ACTIVE_SUBSCRIPTION_STATUSES else "free"
        included = (
            selected.included_credit_cents * MICRO_USD_PER_CENT
            if grant_monthly_credit and effective != "free"
            else 0
        )
        expression = (
            "SET stripe_customer_id=:customer, stripe_subscription_id=:subscription, "
            "billing_plan=:plan, billing_subscription_status=:status, "
            "billing_version=if_not_exists(billing_version,:zero)+:one"
        )
        values: dict[str, Any] = {
            ":customer": customer,
            ":subscription": subscription,
            ":plan": effective,
            ":status": status,
            ":zero": 0,
            ":one": 1,
        }
        if grant_monthly_credit:
            expression += ", billing_included_microusd=:credit, billing_credit_period=:period"
            values[":credit"] = included
            values[":period"] = period or _month()
        elif effective == "free":
            expression += ", billing_included_microusd=:credit"
            values[":credit"] = 0
        return self._event_transaction(identity_hash, event_id, expression, values)


def hourly_rate_microusd(*, cpu: int = 1, memory_gib: int = 2, gpu_type: str | None = None) -> int:
    if gpu_type:
        defaults = {
            "l4-3gb": 350_000,
            "t4-16gb": 650_000,
            "l4-24gb": 1_000_000,
            "a10g-24gb": 1_250_000,
            "blackwell-32gb": 2_000_000,
            "blackwell-96gb": 4_000_000,
        }
        key = "GVISOR_APP_GPU_RATE_" + gpu_type.upper().replace("-", "_")
        return int(os.getenv(key, str(defaults[gpu_type])))
    size = max(cpu, math.ceil(memory_gib / 2))
    return size * int(os.getenv("GVISOR_APP_CPU_SMALL_RATE_MICROUSD_HOUR", "80000"))


def stripe_client_module():
    if not billing_enabled():
        raise RuntimeError("billing is not enabled")
    secret = os.environ.get("STRIPE_SECRET_KEY")
    if not secret:
        raise RuntimeError("STRIPE_SECRET_KEY is not configured")
    import stripe

    stripe.api_key = secret
    return stripe


def subscription_price_id(selected: PlanName) -> str:
    if selected == "free":
        raise ValueError("free does not require checkout")
    return os.environ[SUBSCRIPTION_PRICE_ENV[selected]]


def subscription_plan(subscription: Any) -> PlanName:
    items = list((subscription.get("items") or {}).get("data") or [])
    if len(items) != 1:
        raise ValueError("sandbox subscription must contain exactly one plan price")
    price_id = str(items[0]["price"]["id"])
    matches = [
        selected
        for selected, env_name in SUBSCRIPTION_PRICE_ENV.items()
        if selected != "free" and os.getenv(env_name) == price_id
    ]
    if len(matches) != 1:
        raise ValueError("sandbox subscription contains an unrecognized plan price")
    return matches[0]


def credit_price_id(amount_usd: int) -> str:
    try:
        return os.environ[CREDIT_PRICE_ENV[amount_usd]]
    except KeyError as exc:
        raise ValueError("compute credits are sold in $5, $10, or $25 packs") from exc


def process_stripe_event(store: BillingStore, event: Any) -> bool:
    """Apply one verified Stripe event. Returns False for ignored/duplicate events."""

    event_type = str(event["type"])
    event_id = str(event["id"])
    obj = event["data"]["object"]
    if event_type in {
        "checkout.session.completed",
        "checkout.session.async_payment_succeeded",
    } and obj.get("mode") == "payment":
        if obj.get("payment_status") != "paid":
            return False
        metadata = dict(obj.get("metadata") or {})
        if metadata.get("kind") != "compute_credit":
            return False
        amount_cents = int(metadata["credit_cents"])
        if int(obj.get("amount_total") or -1) != amount_cents:
            raise ValueError("Stripe credit checkout total does not match its signed credit grant")
        return store.grant_purchased_credit(
            # A delayed payment can produce both completed and
            # async_payment_succeeded events. Fulfill the Checkout Session,
            # rather than an individual delivery, exactly once.
            metadata["identity_hash"],
            f"checkout-{obj['id']}",
            str(obj["customer"]),
            amount_cents,
        )

    if event_type == "invoice.paid":
        parent = obj.get("parent") or {}
        details = parent.get("subscription_details") or obj.get("subscription_details") or {}
        metadata = dict(details.get("metadata") or {})
        subscription_id = details.get("subscription") or obj.get("subscription")
        if not subscription_id or metadata.get("service") != "sandbox":
            return False
        stripe = stripe_client_module()
        subscription = stripe.Subscription.retrieve(str(subscription_id))
        current_metadata = dict(subscription.get("metadata") or {})
        requested_plan = subscription_plan(subscription)
        identity_hash = current_metadata.get("identity_hash")
        if not identity_hash:
            raise ValueError("sandbox subscription is missing authoritative metadata")
        period_start = obj.get("period_start")
        period = (
            datetime.fromtimestamp(int(period_start), timezone.utc).strftime("%Y-%m")
            if period_start
            else _month()
        )
        grant = obj.get("billing_reason") in {"subscription_create", "subscription_cycle"}
        return store.apply_subscription(
            identity_hash,
            event_id,
            str(subscription["customer"]),
            str(subscription["id"]),
            requested_plan,
            str(subscription["status"]),
            grant_monthly_credit=grant,
            period=period,
        )

    if event_type in {
        "customer.subscription.created",
        "customer.subscription.updated",
        "customer.subscription.deleted",
    }:
        stripe = stripe_client_module()
        subscription = stripe.Subscription.retrieve(str(obj["id"]))
        metadata = dict(subscription.get("metadata") or {})
        if metadata.get("service") != "sandbox":
            return False
        return store.apply_subscription(
            metadata["identity_hash"],
            event_id,
            str(subscription["customer"]),
            str(subscription["id"]),
            subscription_plan(subscription),
            str(subscription["status"]),
            grant_monthly_credit=False,
        )
    return False
