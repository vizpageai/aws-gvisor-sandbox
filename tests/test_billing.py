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
        self.assertTrue(kwargs.kwargs["grant_monthly_credit"])


if __name__ == "__main__":
    unittest.main()
