# Production monitoring

The EC2 timer runs once a minute as ubuntu. The release script installs the unit and timer. Manual release checks still use `bash ops/check` and never send email. A failed check appears immediately in the journal. Email requires an explicit opt-in and a configured sender.

## Enable on the production host

After deploying the backend and updated service files, create a private systemd environment file once. Keep credentials out of Git, shell history, and the backend .env.

```bash
cd ~/anytimellm-backend
sudo test -e /etc/anytimellm-monitor.env || sudo install -m 600 -o root -g root ops/monitor.env.example /etc/anytimellm-monitor.env
sudoedit /etc/anytimellm-monitor.env
```

Check MONITOR_TO and MONITOR_PUBLIC_URL. Set SMTP_HOST, SMTP_FROM, SMTP_USER and SMTP_PASSWORD using the sending provider's credentials. Port 587 requires STARTTLS, and 465 uses TLS from the start. Set MONITOR_EMAIL_ENABLED=true when ready. The recipient does not have to be the sender. Systemd reads the file on each invocation. Quoted values follow systemd EnvironmentFile syntax.

```bash
sudo systemctl start anytimellm-check.service
systemctl is-active anytimellm-check.timer
sudo journalctl -u anytimellm-check.service -n 30 --no-pager
```

A healthy check sends nothing and does not test SMTP credentials. Verify delivery separately with an authorized staging mailbox. Use a staging instance with a separate state directory and a deliberately unavailable staging health URL. Wait for three failed checks, restore the URL, and wait for two good checks. Do not interrupt production to test notifications.

## Incident policy

Three failed samples trigger one email per incident. Failures detected together share an email. Two healthy samples send a recovery only for previously notified issues. No periodic reminders. SMTP failures are retried on the next check while the issue persists. State survives service restarts in /var/lib/anytimellm-monitor/incidents.json.

- API health checks require a valid healthy response on localhost and the configured public HTTPS URL.
- A database worker runs SELECT 1 and checks WhatsApp configuration and queue age when Meta is enabled. A worker timeout is itself a failure. A queue event older than 10 minutes triggers the backlog check.
- Disk usage of 90% is logged. At 95% the email threshold applies.
- Ten or more HTTP 5xx responses in the preceding five minutes trigger the error check. The service needs read access to the system journal. A missing error counter is logged locally.

Emails use fixed descriptions and UTC timestamps. Inspect the service journal for diagnosis. No customer messages, credentials or request URLs are copied into the email. This monitor runs on EC2. An independent external check is still needed for host outages, timer failure, or total loss of network access.
