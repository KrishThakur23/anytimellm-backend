# Order alerts

A WhatsApp customer confirms an order summary once. The order and its alert are committed together. Preview, cancelled drafts, bookings and historical orders do not enqueue alerts. Historical pending orders still appear in the dashboard.

## Configuration

Install backend requirements. Run the following from backend with the environment's Python and an existing META_TOKEN_KEY. Use the operator's contact URL or email. Keep a separate key pair for each environment.

    python setup_order_push.py https://anytimellm.in

Restart the API to create the two tables and load the keys. The database owner needs permission to enable RLS. Keep keys private and stable. Rotating VAPID requires subscribing browsers again. The service worker needs HTTPS on the dashboard origin and /order-sw.js must serve JavaScript.

Open the bell, enable browser push and accept the browser permission on each device. Sound requires a click per dashboard session. Logging out unsubscribes the browser. Expired endpoints are removed on provider rejection. On shared devices disable push before switching accounts.

The pending count covers the whole workspace. The bell shows up to 20 recent pending orders, with unread state local to the browser. Polling runs every ten seconds while visible. Push is attempted at the next worker pass, again after five minutes, then after fifteen minutes if still pending. The phone must be running for timely delivery. Delayed jobs skip obsolete reminders. An alert already handed to a provider can arrive after an order changes.

## Optional escalation email

Set ORDER_SMTP_HOST, ORDER_SMTP_PORT (587 STARTTLS or 465 TLS), ORDER_SMTP_USER, ORDER_SMTP_PASSWORD and ORDER_SMTP_FROM. Add only independently verified owner addresses to ORDER_EMAIL_RECIPIENTS, separated by commas. Restart the API. Only matching workspace owners get the 15-minute email. This configuration is separate from operational incident monitoring.

## Staging checks

Run python -m unittest discover -s tests from backend in an isolated test environment. For a device test, use a test workspace and test sender. Check the price and quantity shown in the proposal before replying with the confirmation command. Check the bell and browser notification, then leave it pending through the reminders. Confirm the order and move it through preparing, ready and completed. Check the customer transcript after each action. Use a separate request to check rejection. Do not use a real customer's number.

A worker lease protects concurrent dispatch. A crash after provider acceptance may repeat an alert. Browser notifications share a tag per order. A single failed destination gets up to two retries. Partial failures across multiple destinations are logged without replaying successful sends.
