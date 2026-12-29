# Deploying the QR linking release

Back up PostgreSQL before upgrading. Deploy the API and gateway from anytimellm-backend and the matching frontend from anytimellm-frontend. Exclude .env files and gateway login data.

For a single EC2 host running both processes directly, use HOST=127.0.0.1 in the gateway, BACKEND_URL=http://127.0.0.1:8000 and WHATSAPP_GATEWAY_URL=http://127.0.0.1:3100 in the API. Adjust the API port to match Uvicorn. Keep port 3100 closed externally and set DATA_DIR to a private, persistent directory outside the checkout. The separate-host network settings below apply only when the services need to communicate across a private network.

1. Configure the backend from backend/.env.example. Set APP_ENV=production, the existing production DATABASE_URL and JWT_SECRET_KEY, and ALLOWED_ORIGINS to the comma-separated frontend origins (scheme and hostname, no trailing slash). Keep the existing AI and storage credentials. Set WHATSAPP_GATEWAY_URL to the gateway's private origin including its port.
2. Generate one secret with openssl rand -hex 32 and set WHATSAPP_GATEWAY_TOKEN on both services. Keep this secret out of the frontend.
3. Deploy one whatsapp-gateway instance with Node 22.9+ and npm ci followed by npm start. Set BACKEND_URL to the API origin, HOST=0.0.0.0 on a private network, PORT=3100 and DATA_DIR=/data on a persistent writable volume. Restrict access to the API service.
4. Start the API with one worker and one replica because each process runs scheduled jobs. Check startup logs for successful database initialization and scheduler startup. Verify GET / returns 200.
5. Set NEXT_PUBLIC_BACKEND_URL to the public HTTPS API origin before building the frontend. Deploy the build and check login from the production domain.
6. Link a test WhatsApp account by QR. Verify an inbound message receives one reply, a manual reply pauses automation, and the link survives a gateway restart. Existing Meta credentials do not transfer the login. Retain old deployment settings for rollback until the switch is verified.

## Optional WhatsApp Business app Coexistence

Use [the Meta rollout guide](META_COEXISTENCE.md) to enable Embedded Signup alongside QR. Deploy the new gateway before enabling signup.
