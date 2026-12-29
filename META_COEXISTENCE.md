# WhatsApp Business app Coexistence

This option lets a workspace owner connect an eligible number through Meta Embedded Signup. The phone stays registered in the Business app. The server never calls /register or migrates the number. Connecting starts automation for new messages. Do the first test with a number you control.

## Before enabling signup

1. In Meta's app dashboard, check that your Facebook Login for Business configuration supports WhatsApp Embedded Signup for existing Business app users. Allow your HTTPS frontend domain and SDK login. Verify the app's access to WhatsApp management and messaging permissions for your intended customers. Resolve any restrictions or asset ownership conflicts with Meta. A SIM alone does not establish portfolio permissions.
2. Back up Postgres and the gateway data directory. Deploy the updated private gateway first. Keep a single gateway with persistent DATA_DIR including cloud.json. It enforces number exclusivity across QR and Meta. The Cloud API sends messages directly through Meta.
3. Install backend requirements and deploy the updated backend with signup disabled. Startup creates meta_connections and meta_inbox with PostgreSQL row-level security. The server DB role must own the tables or have appropriate access. Do not add public access policies. Deploy the matching frontend.
4. In backend/.env keep META_APP_ID, META_APP_SECRET, META_CONFIG_ID and META_WEBHOOK_VERIFY_TOKEN. Use the Graph version supported by your app (default v27.0) and set META_SIGNUP_VERSION=v4 or v5 to match your launch configuration. META_WA_PHONE_NUMBER_ID and META_WA_ACCESS_TOKEN are unused. Each connection gets its own encrypted token.
5. Generate the encryption key once from the backend directory. Back up this key securely outside the database. Replacing it makes saved tokens unreadable.

```bash
chmod 600 .env
venv/bin/python - <<'PY'
from cryptography.fernet import Fernet
from dotenv import dotenv_values, set_key
if not dotenv_values(".env").get("META_TOKEN_KEY"):
    set_key(".env", "META_TOKEN_KEY", Fernet.generate_key().decode(), quote_mode="never")
PY
```

6. Configure the reverse proxy to forward GET and POST on /api/webhooks/meta unchanged. Exclude query strings from access logs because verification includes a secret. Set META_COEXISTENCE_ENABLED=true and restart the backend. In Meta configure the WhatsApp callback at https://YOUR-BACKEND/api/webhooks/meta with the same verification token. Subscribe to messages and smb_message_echoes. Confirm verification before inviting users. The backend subscribes the selected account during signup.

## Test and recovery

Open onboarding or WhatsApp settings as the workspace owner. Only unlinked workspaces show Connect with Meta. Unlinking QR interrupts automation, so plan a cutover first. Choose the intended portfolio and existing WhatsApp Business app number. Stop if offered deletion, migration or a portfolio you cannot administer.

Send a new text from a separate phone. Verify one automated reply, then reply from the Business app in that chat and verify that automation pauses. Test a manual response from Live Chats and check the link after restarting both services. The app supports text and document sends, incoming text and captions, and phone reply echoes for known chats. It does not import history or contacts or send approved templates outside the service window.

Unlink removes the local credential, queued work and number reservation. It leaves the mobile registration and Meta-side app permissions intact. Review Meta permissions separately if retiring a connection. Disabling the feature stops Meta processing without switching numbers to QR. Keep the gateway data and database consistent when restoring backups.
