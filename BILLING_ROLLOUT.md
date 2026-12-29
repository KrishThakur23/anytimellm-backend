# Subscription enforcement rollout

The enforcement code is separate from the two draft checkout PRs. Online upgrades remain disabled. Do not start a production trial rollout until support has a tested way to apply verified renewals. The clock starts for existing eligible accounts as soon as the new backend checks eligibility.

## Before rollout

- Back up the database and restore to a disposable project. Review active accounts with no end date. Correct legitimate paid terms from payment records before enabling enforcement. Do not assume that an active Starter row is proof of payment.
- Check the Starter and Growth rows in plan_entitlements. Limits are monthly customer allowances. Annual terms pool twelve monthly allowances. A trial uses the Starter allowance once for seven days.
- Check historical trial records. The new ledger only trusts numbers verified by Meta. It does not import numbers previously supplied by users in trial_claims. If earlier verified claims exist, reconcile them before rollout.
- Start the backend against the test copy first. Startup adds subscriptions.payment_failed_at, whatsapp_trials and cycle_customers. Verify RLS on the new tables. Preserve both when moving regions. The number digest is pseudonymous and must be treated as sensitive.
- Confirm that Meta verification, expiry, reconnecting the same number, a transferred number, concurrent admissions and operator replies work in staging. Test manual renewal before asking customers to pay.

## Rules for the checkout integration

- Successful verification starts an eligible workspace's trial. The claim survives unlinking and account deletion. Relinking the same number to the original workspace preserves the original deadline.
- Apply payment only after verifying the captured transaction against a server-created order. Lock the subscription, prevent replay, write the new term start and end in UTC and clear payment_failed_at. A distinct start time identifies the new usage cycle. Preserve previous usage records.
- A verified failed renewal should set past_due and record payment_failed_at once. Duplicate notifications must not move the deadline. A failed first purchase must never grant access. Expiry without a failed payment has no grace period.
- Never set a plan from browser claims or provider notes alone. Renewals are customer initiated. No background job charges a card.
- Verify the dashboard still shows earlier orders and messages after expiry. A linked operator can reply manually. Expiry blocks new automated customer replies.
