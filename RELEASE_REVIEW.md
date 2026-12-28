# AnytimeLLM release review, 28 December 2026

The backend review starts at 9cdbe16 and the frontend review starts at 14724f3. Changes are local to fixes/reliability-dec28 in each separate repository. The combined repository is outside this release.

## Before production

1. Restrict Google sign-in, simulated upgrades and billing webhooks on any older installation until it is patched. Review sign-in records, workspace membership, subscription changes and payments against provider records. The code review did not establish that anyone misused the old behavior.
2. Back up PostgreSQL and verify a restore. Plan an invalidation of existing sessions by rotating JWT_SECRET_KEY during a maintenance window. This will sign everyone out. Treat historical access logs containing stream query parameters as sensitive. Restrict access and apply your retention policy.
3. Configure GOOGLE_CLIENT_ID on the API and the matching NEXT_PUBLIC_GOOGLE_CLIENT_ID at frontend build time. Missing configuration disables Google sign-in. Verify Google registration and existing-user login with a test account. Verify password sign-in, refresh and logout over HTTPS. Backend and frontend origins must match the credentialed CORS configuration.
4. Configure RAZORPAY_WEBHOOK_SECRET only for a verified Razorpay integration. Without it, the webhook returns 503. Self-service paid upgrades are disabled. Reconcile payment and subscription identifiers against server-owned records before enabling automatic paid entitlements. Confirm pricing, trial, refund and support terms with the product owner. The existing terms mention a 14-day trial and the backend provisions active Starter accounts.
5. Deploy the backend first and deploy the matching frontend immediately afterward. The old chat stream client will fall back to polling. The backend creates revoked_tokens on startup. Keep one API worker and one gateway instance. Scheduler ownership, in-memory notifications and per-process rate limits need coordination before horizontal scaling.
6. Keep the gateway private and its session directory outside the repository. Test QR linking with a spare number, an inbound reply, takeover, manual resume, unlink and restart. Preserve the warning about unofficial WhatsApp automation. Verify reverse proxy streaming with buffering disabled. Verify the API only trusts forwarded addresses from the reverse proxy.
7. Run staging checks on production-like data. Check long chats, uploads, calendar sync, lead alerts and order creation with test integrations. Confirm that analytics displays only confirmed order amounts from recorded item prices, in INR. The playground calls the real agent and can create orders. Use a dedicated test workspace.
8. Compare request latency, 429/5xx responses, database pool wait, memory and queue depth before increasing traffic. Roll back the release pair together if necessary. Keep restrictions on older authentication and billing routes during rollback.

## Client changes

- Web chat accepts content and an optional session_token in the POST body. Return the most recent response's session_token on the next message to continue. Start without a token to get a separate web identity. A session expires after 24 hours without a successful renewal. Never log the token. A phone number alone no longer retrieves history.
- Chat streams use an Authorization bearer header. Chat list entries contain the latest 30 messages and has_older. GET /api/businesses/{business_id}/chats/{conversation_id}/history?before={oldest_message_id} retrieves the next older batch.
- The API caps list page sizes at 100 where previously unbounded. Per-address limits per minute are 6 registrations, 15 password logins, 15 Google sign-ins and 30 web chat turns. Verify proxy address handling before rollout.
- Website imports accept at most 5 MiB of uncompressed data. A site forcing compression can fail to import. Use outbound network restrictions for untrusted URL imports and calendar fetches. DNS prechecks alone cannot guarantee destination isolation.

## Local verification

Use a disposable database only. From backend/ run python -m unittest discover -s tests -t . for isolated SQLite. Set TEST_DATABASE_URL to a disposable PostgreSQL connection for PostgreSQL tests. Run python -m tests.load_chats on that disposable database. MESSAGES_PER_CHAT=200 exercises longer histories. The test creates data. It uses the in-process ASGI test client and excludes EC2, TLS, proxies and external model latency. Run npm test from whatsapp-gateway/ and npm run build from the separate frontend checkout's frontend/ directory.

The public site review used ordinary GET requests to linked public pages. No authenticated production actions, production load tests or live payment tests were performed.

## Results

The final run passed 75 backend tests on each of SQLite and PostgreSQL 16, three startup checks on a database created from the pre-change schema, 30 gateway tests and the Next.js production build. The API load fixture used 50 chats and ten chats per page.

| Messages per chat | Requests | Concurrency | Requests/s | Median | p95 |
|---|---:|---:|---:|---:|---:|
| 20 | 120 | 12 | 27.7 | 394 ms | 644 ms |
| 200 | 120 | 12 | 29.9 | 368 ms | 513 ms |

The smaller fixture ran alongside the regression suite. An earlier overlapping build/test run reached 1.23 s p95. These short local runs do not predict production capacity. No load was directed at customer infrastructure.

All 12 distinct same-site page paths linked from the homepage returned HTTP 200 on public GETs. Locally, the built homepage, pricing, security, login, registration and documentation pages returned 200 with one main heading and the new response headers. A local Chromium check covered draft isolation, older messages, return to latest and delayed QR linking with simulated requests.

## EC2 checks

After deploying the backend as ubuntu in ~/anytimellm-backend, run from the repository root

```bash
bash ops/check &&
sudo install -m 644 ops/anytimellm-check.{service,timer} /etc/systemd/system/ &&
sudo systemctl daemon-reload &&
sudo systemctl enable --now anytimellm-check.timer
sudo journalctl -u anytimellm-check.service -n 20
```

These checks record local failures in journald. Configure external uptime checks and alarm delivery separately. The timer cannot report a stopped host. Disable with `sudo systemctl disable --now anytimellm-check.timer`.
