# Deploying AnytimeLLM

Back up PostgreSQL and verify recovery before upgrading. Use the [Meta setup guide](META_COEXISTENCE.md) for WhatsApp Business onboarding.

1. Configure the backend from backend/.env.example. Set APP_ENV=production, the existing production DATABASE_URL and JWT_SECRET_KEY, and ALLOWED_ORIGINS to the comma-separated frontend origins (scheme and hostname, no trailing slash). Keep the existing AI and storage credentials.
2. Start the API with one worker and one replica because each process runs scheduled jobs. Check startup logs for successful database initialization and scheduler startup. Verify GET / returns 200.
3. Set NEXT_PUBLIC_BACKEND_URL to the public HTTPS API origin before building the frontend. Deploy the build and check login from the production domain.
