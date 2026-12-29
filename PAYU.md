# PayU India hosted checkout

Only workspace owners can buy prepaid terms from /pricing. Starter costs ₹999 monthly or ₹9,588 yearly. Growth costs ₹2,999 monthly or ₹28,788 yearly. Agency requires contacting sales. A verified purchase replaces the remaining trial immediately. Paid users renew manually after expiry. A failed same-plan renewal within 24 hours of expiry can trigger a single 24-hour grace period.

## Staging

Use an isolated database. Sandbox confirmations grant real entitlements in the configured database. Set these backend values using the test merchant key and salt from PayU. Replace both example origins with public HTTPS origins without trailing slashes. Keep the salt off the frontend.

```dotenv
APP_ENV=staging
PAYU_ENABLED=true
PAYU_ENV=test
PAYU_KEY=
PAYU_SALT=
PAYU_API_ORIGIN=https://api.staging.example.com
PAYU_WEB_ORIGIN=https://staging.example.com
```

1. Restart the backend and confirm startup created payu_orders. Deploy the matching frontend pointing to the staging API.
2. Configure successful and failed payment webhooks in PayU to POST form data to PAYU_API_ORIGIN/api/billing/webhook/payu. Allow public POST requests there and at /api/billing/payu/return. Avoid logging request bodies.
3. As an eligible owner, try both term lengths, a declined payment and closing the browser before return. Check the payment status on /pricing, the subscription dates and a single history entry per successful transaction. Confirm a second workspace cannot read that payment.
4. Compare each transaction with the PayU dashboard. Test webhook redelivery and confirm the term does not extend twice.

## Operations

After staging passes, use APP_ENV=production, PAYU_ENV=live, production origins and live credentials with the production webhook. Leave PAYU_ENABLED=false until ready. Disabling also stops callbacks and scheduled verification, so reconcile outstanding transactions before switching environments.

Investigate pending and review orders by txnid against the merchant dashboard. Unsubmitted orders can expire after 30 minutes. Late captures and mismatched transactions can require manual review. Resolve charges before asking a customer to pay again. Refunds and disputes require manual handling.

See [hosted checkout](https://docs.payu.in/docs/payu-hosted-checkout-quick-start) and [payment verification](https://docs.payu.in/reference/verify_payment_api).
