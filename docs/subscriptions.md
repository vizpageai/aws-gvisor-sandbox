# Consumer subscriptions and compute credits

The ChatGPT sandbox service has four non-enterprise plans. Stripe Checkout
collects subscription and credit-pack payments; the DynamoDB tenant registry is
the runtime authority for entitlements and prepaid balances.

| Plan | Monthly price | Included compute | Concurrent sandboxes | Maximum run |
| --- | ---: | ---: | ---: | ---: |
| Free | $0 | 10 Small CPU hours ($0.80) | 1 | 1 hour |
| Personal | $10 | $7 | 3 | 12 hours |
| Builder | $25 | $20 | 10 | 24 hours |
| Advanced | $40 | $35 | 20 | Unlimited |

Free users can create only the standard durable CPU lifecycle. It is scheduled
on Spot-preferred capacity with the platform's On-Demand fallback, but it has
an ephemeral workspace and no EBS claim. Its Deployment is recreated after a
node loss; local files are not. Free users must put durable files in their
tenant-scoped S3 home.

"Unlimited" on Advanced means no forced session-duration stop. It does not
mean unlimited compute: the per-minute meter continues consuming prepaid
credit and stops the sandbox when its balance reaches zero.

## Customer operations

The public MCP exposes this account-status tool:

- `get_billing_account` exposes the authenticated user's current entitlement
  and remaining usage credit.

Subscription plans, checkout, credit purchases, and billing-portal actions are
available on the ATL website dashboard. They are deliberately excluded from
the public MCP profile because public plugins may not initiate or promote sales
of digital services. A private developer deployment can restore the legacy MCP
billing tools by setting `GVISOR_APP_MCP_PUBLICATION_MODE=false`.

Credits are sold in $5, $10, and $25 packs. Purchased credit does not expire.
Monthly included credit is replaced, rather than accumulated, after each
successful subscription invoice. Overage is disabled: an exhausted account is
stopped instead of receiving an open-ended bill.

Plan upgrades are invoiced immediately. The paid upgrade adds only the
difference between the old and new plan's monthly compute allowances; it does
not restore credit that was already consumed. A per-period allocation
high-water mark prevents a downgrade followed by another upgrade from granting
the same credit twice. Plan decreases are scheduled for the next billing
period. Neither upgraded entitlements nor their credit are activated before a
signed `invoice.paid` event is processed.

## Security and fulfillment

Checkout URLs are created server-side for the authenticated tenant. A client
cannot submit a tenant ID, price ID, credit quantity, plan price, success URL,
or balance. The service fulfills purchases only from Stripe events with a valid
`Stripe-Signature` at:

```text
POST /billing/v1/stripe/webhook
```

Every fulfilled Stripe event and its account update are committed in one
DynamoDB transaction. A conditional event marker makes webhook retries
idempotent. Subscription events are re-read from Stripe rather than trusting
delivery order. Stripe credentials are mounted only into the trusted MCP
control-plane container; they are never included in a sandbox specification.

The metering loop lists only managed, billable Pods. It charges integer
micro-dollar balances in one-minute intervals through optimistic DynamoDB
updates. If DynamoDB or the tenant index is temporarily unavailable, the meter
leaves the workload running and retries rather than destroying it on an
ambiguous error. Confirmed exhaustion scales durable compute to zero and
deletes disposable compute.

## Configuration

Set `GVISOR_APP_BILLING_ENABLED=true` only after all configuration is present:

```text
STRIPE_SECRET_KEY
STRIPE_WEBHOOK_SECRET
GVISOR_APP_STRIPE_PERSONAL_PRICE_ID
GVISOR_APP_STRIPE_BUILDER_PRICE_ID
GVISOR_APP_STRIPE_ADVANCED_PRICE_ID
GVISOR_APP_STRIPE_CREDIT_5_PRICE_ID
GVISOR_APP_STRIPE_CREDIT_10_PRICE_ID
GVISOR_APP_STRIPE_CREDIT_25_PRICE_ID
GVISOR_APP_STRIPE_PORTAL_CONFIGURATION_ID
GVISOR_APP_BILLING_SUCCESS_URL
GVISOR_APP_BILLING_CANCEL_URL
GVISOR_APP_BILLING_PORTAL_RETURN_URL
```

The checked-in Kubernetes example contains the live Sandbox price and portal
IDs but no Stripe secret. Rotate both secret values and every catalog ID as one
release when changing Stripe accounts or modes. Never combine a live secret
key with test price IDs or a test webhook signing secret. Reset test-only
customer and subscription IDs during a test-to-live cutover because Stripe
objects cannot be reused across modes or accounts.

Do not use the Stripe CLI's expiring authentication key as a permanent
credential. After validating a new live deployment, replace it with a
production restricted key that grants only the customer, Checkout Session,
Subscription-read, and customer-portal operations used by the application,
then establish a documented rotation procedure.

Before accepting live payments, configure the Stripe customer portal, tax
treatment, refund/chargeback operations, customer-facing terms, receipts, and
monitoring for failed or delayed webhooks. Run Stripe's complete test-card and
subscription lifecycle suite, including renewals, failed payments,
cancellations, duplicate delivery, and out-of-order delivery.
