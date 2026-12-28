# Prepaid checkout staging

Use an isolated database and Razorpay test account. Leave production disabled. Populate plan_entitlements for STARTER and GROWTH with reviewed limits. Set CHECKOUT_ENABLED=true, RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET and a distinct RAZORPAY_WEBHOOK_SECRET in the test API. Configure payment.captured to POST /api/billing/webhook/razorpay over HTTPS. Enable automatic capture in the test account. Build the test frontend with NEXT_PUBLIC_CHECKOUT_ENABLED=true.

Verify owner checkout at /pricing, dismissal, declined payment, delayed delivery, replay, wrong currency, expiry and plan limits. Confirm the signed webhook sets the correct business plan even when the browser closes. Only signed capture activates a prepaid term. No automatic renewal. Investigate billing_webhook_events marked review or ignored and reconcile against Razorpay before retrying any payment.

Before live mode resolve Starter free access, approved limits, taxes, refund and dispute handling, duplicate purchases across tabs, provider reconciliation and alert routing. Confirm final amounts in INR and plan terms.
