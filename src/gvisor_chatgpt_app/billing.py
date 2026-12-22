from __future__ import annotations

import functools
import math
import os
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Literal

PlanName = Literal["free", "personal", "builder", "advanced"]
CreditAction = Literal["none", "reset", "upgrade"]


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
# Custom credit purchases: any amount from $1.00 to $10,000.00, to the cent.
CREDIT_MIN_CENTS = 100
CREDIT_MAX_CENTS = 1_000_000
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
                    "billing_period_consumed_microusd=:zero, "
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
        allocation = int(
            item.get(
                "billing_plan_credit_allocation_microusd",
                selected.included_credit_cents * MICRO_USD_PER_CENT,
            )
        )
        consumed = int(
            item.get(
                "billing_period_consumed_microusd",
                max(0, allocation - included),
            )
        )
        return {
            "plan": selected.public(),
            "subscription_status": str(item.get("billing_subscription_status", "none")),
            "included_credit_usd": round(included / 1_000_000, 6),
            "purchased_credit_usd": round(purchased / 1_000_000, 6),
            "available_credit_usd": round((included + purchased) / 1_000_000, 6),
            "remaining_credit_usd": round((included + purchased) / 1_000_000, 6),
            "used_credit_usd": round(consumed / 1_000_000, 6),
            "included_credit_remaining_usd": round(included / 1_000_000, 6),
            "purchased_credit_remaining_usd": round(purchased / 1_000_000, 6),
            "credit_period": item.get("billing_credit_period"),
            "can_manage_subscription": bool(item.get("stripe_customer_id")),
            "has_active_subscription": str(
                item.get("billing_subscription_status", "none")
            )
            in ACTIVE_SUBSCRIPTION_STATUSES,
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

        # The index also holds tenant-neutral quota slots, which carry the
        # tenant_id but no credit. Taking the first match could read one as a
        # zero-balance account and stop a funded sandbox, so skip them.
        kwargs: dict[str, Any] = {
            "IndexName": "tenant-id-index",
            "KeyConditionExpression": Key("tenant_id").eq(tenant_id),
        }
        while True:
            response = self.table.query(**kwargs)
            for item in response.get("Items", []):
                if "record_type" not in item and not str(item.get("identity_hash", "")).startswith("neutral-slot#"):
                    return item
            if "LastEvaluatedKey" not in response:
                raise KeyError("billing tenant does not exist")
            kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]

    def require_credit(self, tenant: dict[str, str]) -> dict[str, Any]:
        account = self.ensure_account(tenant)
        available = int(account.get("billing_included_microusd", 0)) + int(
            account.get("billing_purchased_microusd", 0)
        )
        if available <= 0:
            raise PermissionError("this account has no compute credit left, so new compute cannot start")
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
        from botocore.exceptions import ClientError

        try:
            identity_hash = self.tenant_account(tenant_id)["identity_hash"]
        except KeyError:
            raise KeyError("billing tenant is not indexed yet") from None
        for _ in range(5):
            item = self.table.get_item(Key={"identity_hash": identity_hash}, ConsistentRead=True).get("Item", {})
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
                        "billing_period_consumed_microusd="
                        "if_not_exists(billing_period_consumed_microusd,:zero)+:charged, "
                        "billing_version=:next, billing_metered_through.#sandbox=:through"
                    ),
                    ConditionExpression="attribute_not_exists(billing_version) OR billing_version=:version",
                    ExpressionAttributeNames={"#sandbox": sandbox},
                    ExpressionAttributeValues={
                        ":included": new_included,
                        ":purchased": new_purchased,
                        ":zero": 0,
                        ":charged": charged,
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
        condition_expression: str = "attribute_exists(identity_hash)",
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
            "ConditionExpression": condition_expression,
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
        if isinstance(amount_cents, bool) or not CREDIT_MIN_CENTS <= amount_cents <= CREDIT_MAX_CENTS:
            raise ValueError("credit purchase amount is outside the allowed range")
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
        credit_action: CreditAction = "none",
        period: str | None = None,
    ) -> bool:
        selected = plan(requested_plan)
        if selected.name == "free":
            raise ValueError("free does not have a Stripe subscription")
        effective = selected.name if status in ACTIVE_SUBSCRIPTION_STATUSES else "free"
        if credit_action not in {"none", "reset", "upgrade"}:
            raise ValueError("unknown subscription credit action")
        if effective == "free":
            credit_action = "none"
        if credit_action == "upgrade":
            return self._apply_paid_upgrade(
                identity_hash,
                event_id,
                customer,
                subscription,
                selected,
                status,
                period or _month(),
            )

        included = selected.included_credit_cents * MICRO_USD_PER_CENT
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
        if credit_action == "reset":
            expression += (
                ", billing_included_microusd=:credit, billing_credit_period=:period, "
                "billing_plan_credit_allocation_microusd=:credit, "
                "billing_period_consumed_microusd=:zero"
            )
            values[":credit"] = included
            values[":period"] = period or _month()
        elif effective == "free":
            expression += (
                ", billing_included_microusd=:credit, "
                "billing_plan_credit_allocation_microusd=:credit"
            )
            values[":credit"] = 0
        return self._event_transaction(identity_hash, event_id, expression, values)

    def _apply_paid_upgrade(
        self,
        identity_hash: str,
        event_id: str,
        customer: str,
        subscription: str,
        selected: Plan,
        status: str,
        period: str,
    ) -> bool:
        """Top up only a paid plan's allowance difference for the current period.

        The allocation is a high-water mark. A downgrade followed by another
        upgrade in one billing period therefore cannot mint the same credit
        twice, and metering can continue updating the remaining balance without
        racing this additive grant.
        """

        from botocore.exceptions import ClientError

        target = selected.included_credit_cents * MICRO_USD_PER_CENT
        for _ in range(5):
            account = self.table.get_item(
                Key={"identity_hash": identity_hash}, ConsistentRead=True
            ).get("Item", {})
            if not account:
                raise KeyError("billing tenant does not exist")
            stored_allocation = account.get("billing_plan_credit_allocation_microusd")
            if stored_allocation is None:
                current_name = str(account.get("billing_plan", "free"))
                try:
                    current = plan(current_name)
                except ValueError:
                    current = PLANS["free"]
                previous = (
                    current.included_credit_cents * MICRO_USD_PER_CENT
                    if account.get("billing_credit_period") == period
                    else 0
                )
                allocation_condition = "attribute_not_exists(#allocation)"
            else:
                previous = int(stored_allocation)
                allocation_condition = "#allocation=:previous_allocation"
            allocation = max(previous, target)
            delta = allocation - previous
            values: dict[str, Any] = {
                ":customer": customer,
                ":subscription": subscription,
                ":plan": selected.name,
                ":status": status,
                ":zero": 0,
                ":one": 1,
                ":delta": delta,
                ":allocation": allocation,
                ":period": period,
            }
            if stored_allocation is not None:
                values[":previous_allocation"] = previous
            try:
                return self._event_transaction(
                    identity_hash,
                    event_id,
                    (
                        "SET stripe_customer_id=:customer, stripe_subscription_id=:subscription, "
                        "billing_plan=:plan, billing_subscription_status=:status, "
                        "billing_included_microusd=if_not_exists(billing_included_microusd,:zero)+:delta, "
                        "billing_plan_credit_allocation_microusd=:allocation, "
                        "billing_credit_period=:period, "
                        "billing_version=if_not_exists(billing_version,:zero)+:one"
                    ),
                    values,
                    names={"#allocation": "billing_plan_credit_allocation_microusd"},
                    condition_expression=(
                        f"attribute_exists(identity_hash) AND ({allocation_condition})"
                    ),
                )
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
                    raise
                marker = self.table.get_item(
                    Key={"identity_hash": f"stripe_event#{event_id}"}, ConsistentRead=True
                ).get("Item")
                if marker:
                    return False
        raise RuntimeError("subscription credit allocation changed too frequently; retry webhook")


def max_sandbox_cpu(plan: Plan) -> int:
    """Largest vCPU reservation one CPU sandbox may request on this plan."""

    default = "64" if plan.name == "advanced" else "16"
    value = int(os.getenv(f"GVISOR_APP_{plan.name.upper()}_MAX_SANDBOX_CPU", default))
    if not 1 <= value <= 64:
        raise ValueError("maximum sandbox vCPU must be between 1 and 64")
    return value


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


def credit_cents(amount_usd: object) -> int:
    """Validate a requested credit amount in dollars and return whole cents.

    Accepts $1.00 to $10,000.00 with at most two decimal places.
    """

    from decimal import Decimal, InvalidOperation

    if isinstance(amount_usd, bool) or not isinstance(amount_usd, (int, float, str, Decimal)):
        raise ValueError("amount_usd must be a number")
    try:
        value = Decimal(str(amount_usd).strip())
    except InvalidOperation:
        raise ValueError("amount_usd must be a number") from None
    if not value.is_finite():
        raise ValueError("amount_usd must be a number")
    cents = value * 100
    if cents != cents.to_integral_value():
        raise ValueError("amount_usd can have at most two decimal places")
    result = int(cents)
    if not CREDIT_MIN_CENTS <= result <= CREDIT_MAX_CENTS:
        raise ValueError("amount_usd must be between $1 and $10,000")
    return result


def credit_price_id(amount_usd: int) -> str:
    try:
        return os.environ[CREDIT_PRICE_ENV[amount_usd]]
    except KeyError as exc:
        raise ValueError("compute credits are sold in $5, $10, or $25 packs") from exc


@functools.lru_cache(maxsize=1)
def credit_product_id() -> str:
    """The Stripe product custom credit amounts are sold under.

    GVISOR_APP_STRIPE_CREDIT_PRODUCT_ID wins; otherwise the product of the $5
    pack price is used, so custom amounts appear as the same item.
    """

    configured = os.getenv("GVISOR_APP_STRIPE_CREDIT_PRODUCT_ID", "").strip()
    if configured:
        return configured
    price = stripe_client_module().Price.retrieve(credit_price_id(5))
    product = price["product"]
    return str(product["id"] if isinstance(product, dict) else product)


def credit_line_item(amount_cents: int) -> dict[str, Any]:
    """A Checkout line item: the fixed pack price when one exists, else an inline price."""

    dollars, remainder = divmod(amount_cents, 100)
    if not remainder and dollars in CREDIT_PRICE_ENV and os.getenv(CREDIT_PRICE_ENV[dollars]):
        return {"price": credit_price_id(dollars), "quantity": 1}
    return {
        "price_data": {"currency": "usd", "unit_amount": amount_cents, "product": credit_product_id()},
        "quantity": 1,
    }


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
        billing_reason = str(obj.get("billing_reason") or "")
        credit_action: CreditAction = "none"
        if billing_reason in {"subscription_create", "subscription_cycle"}:
            credit_action = "reset"
        elif billing_reason == "subscription_update":
            credit_action = "upgrade"
        return store.apply_subscription(
            identity_hash,
            event_id,
            str(subscription["customer"]),
            str(subscription["id"]),
            requested_plan,
            str(subscription["status"]),
            credit_action=credit_action,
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
        # An active subscription update can precede payment of its upgrade
        # invoice. Entitlements and included credit are changed only by the
        # corresponding signed invoice.paid event. Inactive states are applied
        # immediately so canceled or unpaid accounts cannot retain access.
        if str(subscription["status"]) in ACTIVE_SUBSCRIPTION_STATUSES:
            return False
        return store.apply_subscription(
            metadata["identity_hash"],
            event_id,
            str(subscription["customer"]),
            str(subscription["id"]),
            subscription_plan(subscription),
            str(subscription["status"]),
            credit_action="none",
        )
    return False
