# Huzaifa Bytes Cloud POS API

This service is the cloud-mode API for the desktop and mobile clients. Supabase Auth verifies user sessions; PostgreSQL stores business data. The service role key is used only by the backend for Auth user administration and must never be added to an installer, desktop build, or mobile app.

## Deploy

1. Create or select the centrally managed Supabase project. In its SQL editor, run [`migrations/001_cloud_pos.sql`](./migrations/001_cloud_pos.sql), then [`migrations/002_cloud_pos_workflows.sql`](./migrations/002_cloud_pos_workflows.sql), in order. Apply these to a new project first; do not use them against production until they have been tested on a disposable project.
2. Deploy this folder to Vercel as a FastAPI project. Set the Vercel project root directory to `Backend`; Vercel discovers the FastAPI `app` in `app/main.py`. Python 3.14 is supported by Vercel's current Python runtime.
3. Configure these Vercel environment variables for Preview and Production:
   - `DATABASE_URL`: copy Supabase's shared **Transaction pooler** connection string from the project’s **Connect** dialog (normally port `6543`); replace the password and keep SSL enabled. Do not use the direct connection string on Vercel. The database role must be able to `SET LOCAL ROLE authenticated`; the backend disables prepared statements for transaction-pooler compatibility.
   - `SUPABASE_URL`: the URL of the same Supabase project.
   - `SUPABASE_ANON_KEY`: that project's publishable/anon key.
   - `SUPABASE_SERVICE_ROLE_KEY`: that project's server-only service role key.
   - `ALLOWED_ORIGINS`: comma-separated browser origins that call the API directly. The desktop app's local proxy and native mobile builds do not need browser CORS access; leave empty if no browser client calls the API.
   - `POS_LICENSE_VERIFY_PUBLIC_KEY_FILE`: normally leave as `license-verification-public.pem`; the included public key verifies the existing Huzaifa Bytes license entitlements.
4. Deploy and confirm `https://<vercel-domain>/health` returns `{"status":"ok"`. Configure Supabase Auth email verification and password policies as required by the existing license onboarding.

Copy `.env.example` to `.env` only for local development. Never put the service role key in source control or client configuration.

## Install and first administrator

Choose **Both Client and Server → Cloud database (Supabase)** in the Windows installer and enter the deployed API's HTTPS origin (for example, `https://pos-api.example.com`, without `/api`). The desktop app stores that public URL in its installer resources and proxies business requests to the hosted service.

The first business is provisioned only after the existing Supabase license owner signs in and presents a signed, active entitlement. There is no unauthenticated tenant-creation endpoint. Subsequent POS employees are created by an administrator; their Supabase Auth accounts and tenant memberships are created together.

The cloud database stores business data only in Supabase PostgreSQL. The desktop still keeps a local SQLite file for device identity and its local license cache; it is not the cloud-mode POS data store.

## Mobile app

Build the Expo app with `EXPO_PUBLIC_API_URL=https://<vercel-domain>/api`. The mobile app authenticates through `/auth/login`, stores access and refresh tokens in Expo SecureStore, and refreshes sessions through `/auth/refresh`. Never configure the Supabase service role key in Expo. A direct-install Android release should be an APK; a Google Play release should be an AAB. Build only after the final Vercel URL has been configured, then place the signed artifact in the Android release folder.

## Current API coverage and release status

The cloud API includes Supabase Auth/license onboarding, tenant-scoped catalog and sales, sale history/payments/returns, customer aggregates and purchase history, suppliers/purchases, user administration, expenses, shop settings/logo, dashboard metrics, and pending-order creation, status changes, advance payments/refunds, and stock reservations. Pending-order fulfillment and delivery-challan workflows are not implemented. Stock counts, cash shifts, closing/report workflows, return-to-vendor, and SQLite-to-cloud data migration are also not implemented.

This is not yet a production-ready replacement for the local SQLite API. The migrations have not been applied to a live or disposable Supabase project, RLS/Auth/license behavior has not had an end-to-end integration test, the installer has not been compiled here, and the remaining desktop workflows listed below are not implemented. Existing SQLite test data does not need migration. Complete the remaining workflows, validate both migrations and API behavior in a non-production Supabase project, and rehearse backups/restores before using real business data.
