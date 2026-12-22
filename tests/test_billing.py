from __future__ import annotations

import os
import unittest
from unittest.mock import MagicMock, patch

from gvisor_chatgpt_app import billing, server


class BillingPlanTests(unittest.TestCase):
    def test_consumer_plan_catalog(self) -> None:
        self.assertEqual(list(billing.PLANS), ["free", "personal", "builder", "advanced"])
        self.assertEqual(billing.PLANS["free"].ebs_gib, 0)
        self.assertFalse(billing.PLANS["free"].instant)
        self.assertEqual(billing.PLANS["free"].max_run_seconds, 3600)
        self.assertEqual(billing.PLANS["personal"].monthly_price_cents, 1000)
        self.assertEqual(billing.PLANS["builder"].included_credit_cents, 2000)
        self.assertIsNone(billing.PLANS["advanced"].max_run_seconds)

    def test_compute_rates_use_integer_microdollars(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(billing.hourly_rate_microusd(memory_gib=2), 80_000)
            self.assertEqual(billing.hourly_rate_microusd(memory_gib=4), 160_000)
            self.assertEqual(billing.hourly_rate_microusd(gpu_type="l4-3gb"), 350_000)

    def test_billing_rollout_is_explicit_opt_in(self) -> None:
        store = billing.BillingStore(MagicMock())
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(store.effective_plan({"identity_hash": "x"}).name, "advanced")

    def test_free_credit_is_refreshed_once_per_month(self) -> None:
        table = MagicMock()
        before = {
            "identity_hash": "identity",
            "tenant_id": "tenant",
            "billing_plan": "free",
            "billing_credit_period": "old",
        }
        after = {
            **before,
            "billing_credit_period": "2026-09",
            "billing_included_microusd": 800_000,
        }
        table.get_item.side_effect = [{"Item": before}, {"Item": after}]
        with patch.object(billing, "_month", return_value="2026-09"):
            account = billing.BillingStore(table).ensure_account(before)

        self.assertEqual(account["billing_included_microusd"], 800_000)
        table.update_item.assert_called_once()
        self.assertIn(
            "billing_period_consumed_microusd=:zero",
            table.update_item.call_args.kwargs["UpdateExpression"],
        )

    def test_public_account_reports_period_usage_and_remaining_credit(self) -> None:
        table = MagicMock()
        item = {
            "identity_hash": "identity",
            "billing_plan": "personal",
            "billing_subscription_status": "active",
            "billing_credit_period": "2026-09",
            "billing_included_microusd": 4_000_000,
            "billing_purchased_microusd": 2_000_000,
            "billing_plan_credit_allocation_microusd": 7_000_000,
            "billing_period_consumed_microusd": 3_000_000,
            "stripe_customer_id": "cus_live",
        }
        table.get_item.return_value = {"Item": item}

        account = billing.BillingStore(table).public_account(item)

        self.assertEqual(account["used_credit_usd"], 3.0)
        self.assertEqual(account["remaining_credit_usd"], 6.0)
        self.assertEqual(account["included_credit_remaining_usd"], 4.0)
        self.assertEqual(account["purchased_credit_remaining_usd"], 2.0)
        self.assertTrue(account["can_manage_subscription"])
        self.assertTrue(account["has_active_subscription"])

    def test_free_plan_rejects_instant_and_gpu_sandboxes(self) -> None:
        record = {"identity_hash": "identity", "tenant_id": "tenant"}
        store = MagicMock()
        store.effective_plan.return_value = billing.PLANS["free"]
        with (
            patch.dict(os.environ, {"GVISOR_APP_BILLING_ENABLED": "true"}, clear=True),
            patch.object(server, "_billing_store", return_value=store),
            patch.object(server, "_active_sandbox_count", return_value=0),
        ):
            with self.assertRaisesRegex(PermissionError, "instant"):
                server._authorize_sandbox_creation(record, "demo", instant=True, gpu=False)
            with self.assertRaisesRegex(PermissionError, "GPU"):
                server._authorize_sandbox_creation(record, "demo", instant=False, gpu=True)

        self.assertEqual(store.require_credit.call_count, 2)

    def test_event_transaction_passes_native_values_to_resource_client(self) -> None:
        table = MagicMock()
        table.name = "tenants"
        applied = billing.BillingStore(table)._event_transaction(
            "identity",
            "evt_test",
            "SET billing_version=:version",
            {":version": 2},
        )

        self.assertTrue(applied)
        transaction = table.meta.client.transact_write_items.call_args.kwargs[
            "TransactItems"
        ]
        self.assertEqual(transaction[0]["Put"]["Item"]["identity_hash"], "stripe_event#evt_test")
        self.assertEqual(transaction[1]["Update"]["Key"], {"identity_hash": "identity"})
        self.assertEqual(
            transaction[1]["Update"]["ExpressionAttributeValues"][":version"],
            2,
        )

    def test_advanced_plan_removes_run_ttl(self) -> None:
        self.assertIsNone(server._plan_ttl(billing.PLANS["advanced"], 3600))
        self.assertEqual(server._plan_ttl(billing.PLANS["personal"], 86400), 43200)

    def test_paid_upgrade_only_adds_plan_allowance_difference(self) -> None:
        table = MagicMock()
        table.name = "tenants"
        table.get_item.return_value = {
            "Item": {
                "identity_hash": "identity",
                "billing_plan": "personal",
                "billing_credit_period": "2026-09",
                "billing_included_microusd": 0,
            }
        }

        applied = billing.BillingStore(table).apply_subscription(
            "identity",
            "evt_upgrade",
            "cus_test",
            "sub_test",
            "advanced",
            "active",
            credit_action="upgrade",
            period="2026-09",
        )

        self.assertTrue(applied)
        update = table.meta.client.transact_write_items.call_args.kwargs[
            "TransactItems"
        ][1]["Update"]
        values = update["ExpressionAttributeValues"]
        self.assertEqual(values[":delta"], 28_000_000)
        self.assertEqual(values[":allocation"], 35_000_000)
        self.assertIn("attribute_not_exists(#allocation)", update["ConditionExpression"])

    def test_plan_credit_high_water_mark_prevents_duplicate_top_up(self) -> None:
        table = MagicMock()
        table.name = "tenants"
        table.get_item.return_value = {
            "Item": {
                "identity_hash": "identity",
                "billing_plan": "builder",
                "billing_credit_period": "2026-09",
                "billing_included_microusd": 0,
                "billing_plan_credit_allocation_microusd": 35_000_000,
            }
        }

        billing.BillingStore(table).apply_subscription(
            "identity",
            "evt_repeat",
            "cus_test",
            "sub_test",
            "advanced",
            "active",
            credit_action="upgrade",
            period="2026-09",
        )

        update = table.meta.client.transact_write_items.call_args.kwargs[
            "TransactItems"
        ][1]["Update"]
        self.assertEqual(update["ExpressionAttributeValues"][":delta"], 0)

    def test_meter_is_idempotent_and_reports_exhaustion(self) -> None:
        table = MagicMock()
        table.query.return_value = {"Items": [{"identity_hash": "identity"}]}
        table.get_item.side_effect = [
            {
                "Item": {
                    "identity_hash": "identity",
                    "billing_version": 0,
                    "billing_included_microusd": 1000,
                    "billing_purchased_microusd": 0,
                }
            },
            {
                "Item": {
                    "identity_hash": "identity",
                    "billing_version": 0,
                    "billing_included_microusd": 1000,
                    "billing_purchased_microusd": 0,
                    "billing_metered_through": {},
                }
            },
        ]

        funded = billing.BillingStore(table).consume(
            "tenant", "sandbox", 1000, 1060, 80_000
        )

        self.assertFalse(funded)
        self.assertEqual(table.update_item.call_count, 2)
        charged = table.update_item.call_args.kwargs["ExpressionAttributeValues"]
        self.assertEqual(charged[":included"], 0)
        self.assertEqual(charged[":purchased"], 0)
        self.assertEqual(charged[":through"], 1060)
        self.assertEqual(charged[":charged"], 1000)
        self.assertIn(
            "billing_period_consumed_microusd",
            table.update_item.call_args.kwargs["UpdateExpression"],
        )


    def test_consume_skips_neutral_quota_slots_sharing_the_tenant_index(self) -> None:
        table = MagicMock()
        slot = {
            "identity_hash": "neutral-slot#tenant#0",
            "record_type": "neutral_sandbox_slot",
            "tenant_id": "tenant",
        }
        account = {
            "identity_hash": "identity",
            "tenant_id": "tenant",
            "billing_version": 0,
            "billing_included_microusd": 1_000_000,
            "billing_purchased_microusd": 0,
            "billing_metered_through": {},
        }
        table.query.side_effect = [
            {"Items": [slot], "LastEvaluatedKey": {"identity_hash": slot["identity_hash"]}},
            {"Items": [account]},
        ]
        table.get_item.return_value = {"Item": account}

        funded = billing.BillingStore(table).consume("tenant", "sandbox", 1000, 1060, 80_000)

        self.assertTrue(funded)
        table.get_item.assert_called_once_with(Key={"identity_hash": "identity"}, ConsistentRead=True)
        self.assertEqual(
            table.query.call_args_list[1].kwargs["ExclusiveStartKey"],
            {"identity_hash": "neutral-slot#tenant#0"},
        )

    def test_tenant_account_never_returns_a_quota_slot(self) -> None:
        table = MagicMock()
        table.query.return_value = {
            "Items": [{"identity_hash": "neutral-slot#tenant#0", "record_type": "neutral_sandbox_slot"}]
        }

        with self.assertRaises(KeyError):
            billing.BillingStore(table).tenant_account("tenant")


class StripeEventTests(unittest.TestCase):
    def test_paid_credit_checkout_is_fulfilled_once_by_store(self) -> None:
        store = MagicMock()
        store.grant_purchased_credit.return_value = True
        event = {
            "id": "evt_credit",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_credit",
                    "mode": "payment",
                    "payment_status": "paid",
                    "amount_total": 500,
                    "customer": "cus_test",
                    "metadata": {
                        "kind": "compute_credit",
                        "identity_hash": "identity",
                        "credit_cents": "500",
                    },
                }
            },
        }

        self.assertTrue(billing.process_stripe_event(store, event))
        store.grant_purchased_credit.assert_called_once_with(
            "identity", "checkout-cs_credit", "cus_test", 500
        )

    def test_credit_checkout_rejects_amount_mismatch(self) -> None:
        store = MagicMock()
        event = {
            "id": "evt_bad",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_bad",
                    "mode": "payment",
                    "payment_status": "paid",
                    "amount_total": 100,
                    "customer": "cus_test",
                    "metadata": {
                        "kind": "compute_credit",
                        "identity_hash": "identity",
                        "credit_cents": "500",
                    },
                }
            },
        }

        with self.assertRaises(ValueError):
            billing.process_stripe_event(store, event)

    def test_invoice_uses_current_subscription_as_authority(self) -> None:
        store = MagicMock()
        store.apply_subscription.return_value = True
        stripe = MagicMock()
        stripe.Subscription.retrieve.return_value = {
            "id": "sub_test",
            "customer": "cus_test",
            "status": "active",
            "current_period_end": 1_788_739_200,
            "metadata": {
                "service": "sandbox",
                "identity_hash": "identity",
            },
            "items": {"data": [{"price": {"id": "price_personal"}}]},
        }
        event = {
            "id": "evt_invoice",
            "type": "invoice.paid",
            "data": {
                "object": {
                    "billing_reason": "subscription_cycle",
                    "parent": {
                        "type": "subscription_details",
                        "subscription_details": {
                            "subscription": "sub_test",
                            "metadata": {"service": "sandbox"},
                        },
                    },
                }
            },
        }
        with (
            patch.dict(
                os.environ,
                {"GVISOR_APP_STRIPE_PERSONAL_PRICE_ID": "price_personal"},
                clear=True,
            ),
            patch.object(billing, "stripe_client_module", return_value=stripe),
        ):
            self.assertTrue(billing.process_stripe_event(store, event))

        kwargs = store.apply_subscription.call_args
        self.assertEqual(kwargs.args[:6], ("identity", "evt_invoice", "cus_test", "sub_test", "personal", "active"))
        self.assertEqual(kwargs.kwargs["credit_action"], "reset")

    def test_paid_upgrade_invoice_grants_upgrade_difference(self) -> None:
        store = MagicMock()
        store.apply_subscription.return_value = True
        stripe = MagicMock()
        stripe.Subscription.retrieve.return_value = {
            "id": "sub_test",
            "customer": "cus_test",
            "status": "active",
            "metadata": {"service": "sandbox", "identity_hash": "identity"},
            "items": {"data": [{"price": {"id": "price_advanced"}}]},
        }
        event = {
            "id": "evt_upgrade_invoice",
            "type": "invoice.paid",
            "data": {
                "object": {
                    "billing_reason": "subscription_update",
                    "period_start": 1_789_000_000,
                    "parent": {
                        "subscription_details": {
                            "subscription": "sub_test",
                            "metadata": {"service": "sandbox"},
                        }
                    },
                }
            },
        }
        with (
            patch.dict(
                os.environ,
                {"GVISOR_APP_STRIPE_ADVANCED_PRICE_ID": "price_advanced"},
                clear=True,
            ),
            patch.object(billing, "stripe_client_module", return_value=stripe),
        ):
            self.assertTrue(billing.process_stripe_event(store, event))

        self.assertEqual(
            store.apply_subscription.call_args.kwargs["credit_action"], "upgrade"
        )

    def test_active_subscription_update_waits_for_paid_invoice(self) -> None:
        store = MagicMock()
        stripe = MagicMock()
        stripe.Subscription.retrieve.return_value = {
            "id": "sub_test",
            "customer": "cus_test",
            "status": "active",
            "metadata": {"service": "sandbox", "identity_hash": "identity"},
            "items": {"data": [{"price": {"id": "price_advanced"}}]},
        }
        event = {
            "id": "evt_subscription_update",
            "type": "customer.subscription.updated",
            "data": {"object": {"id": "sub_test"}},
        }
        with patch.object(billing, "stripe_client_module", return_value=stripe):
            self.assertFalse(billing.process_stripe_event(store, event))

        store.apply_subscription.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class CustomCreditAmountTests(unittest.TestCase):
    def test_amounts_from_one_to_one_thousand_dollars_to_the_cent(self) -> None:
        self.assertEqual(billing.credit_cents(1), 100)
        self.assertEqual(billing.credit_cents(42.5), 4250)
        self.assertEqual(billing.credit_cents("19.99"), 1999)
        self.assertEqual(billing.credit_cents(1000), 100_000)
        for bad in (0.99, 1000.01, 10000, 12.345, True, None, "abc", float("nan"), float("inf"), -5):
            with self.assertRaises(ValueError, msg=repr(bad)):
                billing.credit_cents(bad)

    def test_packs_keep_their_price_and_other_amounts_are_priced_inline(self) -> None:
        billing.credit_product_id.cache_clear()
        env = {"GVISOR_APP_STRIPE_CREDIT_25_PRICE_ID": "price_25", "GVISOR_APP_STRIPE_CREDIT_PRODUCT_ID": "prod_c"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(billing.credit_line_item(2500), {"price": "price_25", "quantity": 1})
            self.assertEqual(
                billing.credit_line_item(1000)["price_data"],
                {"currency": "usd", "unit_amount": 1000, "product": "prod_c"},
            )
        billing.credit_product_id.cache_clear()

    def test_webhook_grants_any_allowed_amount_and_nothing_outside_it(self) -> None:
        store = billing.BillingStore(MagicMock())
        with patch.object(store, "_event_transaction", return_value=True) as transaction:
            self.assertTrue(store.grant_purchased_credit("identity", "evt_1", "cus_1", 4250))
            transaction.assert_called_once()
            for cents in (99, 100_001, True):
                with self.assertRaises(ValueError):
                    store.grant_purchased_credit("identity", "evt_2", "cus_1", cents)


class AnnualBillingTests(unittest.TestCase):
    PRICES = {
        "GVISOR_APP_STRIPE_PERSONAL_PRICE_ID": "price_personal_month",
        "GVISOR_APP_STRIPE_PERSONAL_YEARLY_PRICE_ID": "price_personal_year",
        "GVISOR_APP_STRIPE_ADVANCED_PRICE_ID": "price_advanced_month",
        "GVISOR_APP_STRIPE_ADVANCED_YEARLY_PRICE_ID": "price_advanced_year",
    }

    def test_yearly_price_is_ten_months(self) -> None:
        self.assertEqual(billing.PLANS["personal"].yearly_price_cents, 10_000)
        self.assertEqual(billing.PLANS["advanced"].public()["yearly_price_usd"], 400)

    def test_subscription_price_and_interval_come_only_from_configured_prices(self) -> None:
        sub = {"items": {"data": [{"price": {"id": "price_advanced_year"}, "current_period_end": 1_900_000_000}]}}
        with patch.dict(os.environ, self.PRICES, clear=True):
            self.assertEqual(billing.subscription_plan(sub), "advanced")
            self.assertEqual(billing.subscription_interval(sub), "year")
            self.assertEqual(billing.subscription_paid_through(sub), 1_900_000_000)
            self.assertEqual(billing.subscription_price_id("personal", "year"), "price_personal_year")
            with self.assertRaises(ValueError):
                billing.subscription_price_id("builder", "year")
            with self.assertRaises(ValueError):
                billing.subscription_price_id("personal", "week")  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                billing.subscription_plan({"items": {"data": [{"price": {"id": "price_other_app"}}]}})

    def test_yearly_invoice_records_interval_and_paid_through(self) -> None:
        store = MagicMock()
        store.apply_subscription.return_value = True
        stripe = MagicMock()
        stripe.Subscription.retrieve.return_value = {
            "id": "sub_year",
            "customer": "cus_test",
            "status": "active",
            "metadata": {"service": "sandbox", "identity_hash": "identity"},
            "items": {"data": [{"price": {"id": "price_personal_year"}, "current_period_end": 1_900_000_000}]},
        }
        event = {
            "id": "evt_year",
            "type": "invoice.paid",
            "data": {"object": {
                "billing_reason": "subscription_create",
                "parent": {"subscription_details": {"subscription": "sub_year", "metadata": {"service": "sandbox"}}},
            }},
        }
        with (
            patch.dict(os.environ, self.PRICES, clear=True),
            patch.object(billing, "stripe_client_module", return_value=stripe),
        ):
            self.assertTrue(billing.process_stripe_event(store, event))
        call = store.apply_subscription.call_args
        self.assertEqual(call.args[4], "personal")
        self.assertEqual(call.kwargs["credit_action"], "reset")
        self.assertEqual(call.kwargs["interval"], "year")
        self.assertEqual(call.kwargs["paid_through"], 1_900_000_000)

    def _annual(self, **changes):
        item = {
            "identity_hash": "identity",
            "billing_plan": "builder",
            "billing_interval": "year",
            "billing_subscription_status": "active",
            "billing_paid_through": 2_000_000_000,
            "billing_credit_period": "2027-01",
        }
        item.update(changes)
        return item

    def test_annual_credit_refills_once_per_month_while_paid(self) -> None:
        table = MagicMock()
        item = self._annual()
        table.get_item.return_value = {"Item": item}
        with patch.object(billing, "_month", return_value="2027-02"), patch.object(billing.time, "time", return_value=1_800_000_000):
            billing.BillingStore(table)._refill_annual_credit(item)
        kwargs = table.update_item.call_args.kwargs
        self.assertEqual(kwargs["ExpressionAttributeValues"][":credit"], 2000 * billing.MICRO_USD_PER_CENT)
        self.assertEqual(kwargs["ExpressionAttributeValues"][":period"], "2027-02")
        # The condition makes a second, concurrent refill in the same month a no-op.
        self.assertIn("billing_credit_period<>:period", kwargs["ConditionExpression"])
        self.assertIn("billing_paid_through>:now", kwargs["ConditionExpression"])

    def test_annual_credit_does_not_refill_when_not_due(self) -> None:
        cases = [
            self._annual(billing_credit_period="2027-02"),  # already granted this month
            self._annual(billing_paid_through=1_700_000_000),  # paid period over
            self._annual(billing_subscription_status="canceled"),
            self._annual(billing_interval="month"),  # monthly plans refill via invoices
            self._annual(billing_plan="free"),
        ]
        for item in cases:
            table = MagicMock()
            with patch.object(billing, "_month", return_value="2027-02"), patch.object(billing.time, "time", return_value=1_800_000_000):
                billing.BillingStore(table)._refill_annual_credit(item)
            table.update_item.assert_not_called()


class LaunchOfferTests(unittest.TestCase):
    ENV = {
        "GVISOR_APP_LAUNCH_OFFER_ENDS_AT": "1799136000",
        "GVISOR_APP_LAUNCH_OFFER_MONTHLY_COUPON_ID": "launch-monthly",
        "GVISOR_APP_LAUNCH_OFFER_YEARLY_COUPON_ID": "launch-yearly",
    }

    def test_coupon_per_interval_until_deadline(self) -> None:
        with patch.dict(os.environ, self.ENV, clear=True):
            self.assertEqual(billing.launch_offer_coupon("month", now=1_799_135_999), "launch-monthly")
            self.assertEqual(billing.launch_offer_coupon("year", now=1_799_135_999), "launch-yearly")
            self.assertIsNone(billing.launch_offer_coupon("month", now=1_799_136_000))
            self.assertIsNone(billing.launch_offer_public(now=1_799_136_000))

    def test_offer_is_off_unless_fully_configured(self) -> None:
        with patch.dict(os.environ, {**self.ENV, "GVISOR_APP_LAUNCH_OFFER_YEARLY_COUPON_ID": ""}, clear=True):
            self.assertIsNone(billing.launch_offer_coupon("month", now=0))
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(billing.launch_offer_coupon("year", now=0))

    def test_offer_prices_match_the_campaign(self) -> None:
        with patch.dict(os.environ, self.ENV, clear=True):
            prices = billing.launch_offer_public(now=0)["prices"]
        self.assertEqual(prices["personal"], {"monthly_usd": 7.5, "first_year_usd": 72})
        self.assertEqual(prices["builder"], {"monthly_usd": 18.75, "first_year_usd": 180})
        self.assertEqual(prices["advanced"], {"monthly_usd": 30, "first_year_usd": 288})
