# Running Rosapenna Booking in Production

This guide starts the backend (FastAPI) and the website (Next.js) with production settings.

Production mode takes real Prommt payments, writes real OPERA and BRS bookings, and sends
guest emails. Use the health endpoints and CORS check below for deployment smoke tests.

## Ubuntu VPS

Clone the repository under `/var/www` and create a root-only production environment file.

```bash
sudo git clone https://github.com/macworldgithub/rosapenna-backend.git /var/www/rosapenna-backend
sudo install -d -m 0700 /etc/rosapenna-backend
sudo touch /etc/rosapenna-backend/production.env
sudo chmod 0600 /etc/rosapenna-backend/production.env
sudoedit /etc/rosapenna-backend/production.env
```

Use one `KEY=value` assignment per line. Put comments on their own lines. Use the
production credentials and integration settings listed below and in `.env.example`.
The backend and Vercel must share the same `BOOKING_API_KEY`. Allow the VPS to connect
to the production MongoDB deployment. For this deployment, use these settings.

```dotenv
BOOKING_ENVIRONMENT=production
SECURITY_BYPASS_IN_DEV=false
BOOKING_DOCS_ENABLED=false
BOOKING_ENABLE_VNC=false
BOOKING_USE_VIRTUAL_DISPLAY=true
BOOKING_CORS_ORIGINS=https://rospaenna-frontend.vercel.app
FRONTEND_BASE_URL=https://rospaenna-frontend.vercel.app
```

Deploy the latest `main` commit. Repeat these commands on subsequent deployments.

```bash
cd /var/www/rosapenna-backend
sudo git pull --ff-only
sudo ./deploy.sh
```

The script reuses installed system commands, creates an isolated Python environment from
`uv.lock` for each release, and checks headed and headless Chromium. It runs one Uvicorn
worker as an unprivileged service user because the tee-sheet cache, browser sessions, and
rate limiter are process-local. The app binds to loopback on port `4040`, and systemd
captures logs and restarts the service after a crash. The script switches back to the
previous release if the new API fails readiness. If you changed production credentials as
part of a deploy, restore the previous values before retrying a rollback that depends on them.

Add these DNS records in `omnisuiteai.com` and keep inbound TCP ports 80 and 443 open.

| Type | Host | Value |
|---|---|---|
| A | `brs-backend` | `31.97.190.36` |
| A | `www.brs-backend` | `31.97.190.36` |

Until DNS resolves, the HTTP virtual host serves only `/health` and the ACME challenge
path. When both records resolve to the VPS, rerun `sudo ./deploy.sh` to issue the HTTPS
certificate for both names. On a fresh Certbot installation, supply a registration email
with `sudo CERTBOT_EMAIL=admin@example.com ./deploy.sh`. Certbot reloads Nginx on renewal.

Set `BOOKING_BACKEND_URL=https://brs-backend.omnisuiteai.com` in the Vercel Production
environment and redeploy the frontend after TLS is up. Keep the API key in server-side
Vercel environment variables. If Prommt is configured to send webhooks, point the deposit
and balance callbacks to `/packages/prommt/webhook` and `/payments/prommt/events`, respectively.

```bash
systemctl status rosapenna-backend
sudo journalctl -u rosapenna-backend -n 100 --no-pager
curl -fsS http://127.0.0.1:4040/ready
curl -fsS https://brs-backend.omnisuiteai.com/ready
curl -i -X OPTIONS https://brs-backend.omnisuiteai.com/ready \
  -H 'Origin: https://rospaenna-frontend.vercel.app' \
  -H 'Access-Control-Request-Method: GET'
```

To roll back to a specific Git commit, run `sudo DEPLOY_REF=<commit-sha> ./deploy.sh`.

## Local production run (Windows)

### 1. Prerequisites

- Python 3.13 and `uv` (backend).
- Node.js 20+ and npm (website).
- Network access to OPERA Cloud (OHIP), BRS, Prommt, SMTP and MongoDB Atlas.

Install dependencies once:

```powershell
cd rosapenna-backend;  uv sync
cd ..\rospaenna-frontend;  npm ci
```

### 2. Environment files

Env files are git-ignored. Copy `.env.example` to create them on a new machine.

| Repo | File | Used by | Purpose |
|---|---|---|---|
| backend | `.env.production` | `scripts/start-production.ps1` | Production settings. The only file read in production. |
| backend | `.env.local` | local dev runs | Safe overrides: payments disabled, no live calls. Never copy to a server. |
| frontend | `.env.production` | `npm run build` / `npm start` | Production website settings. |
| frontend | `.env.development.local` | `npm run dev` only | Safe dev overrides. Next.js never loads it for `npm start`. |

Do not create a frontend `.env.local`. Next.js loads `.env.local` in production too, and
it would override `.env.production`.

#### Backend `.env.production` required values

| Key | Production value |
|---|---|
| `BOOKING_ENVIRONMENT` | `production` |
| `BOOKING_PAYMENT_MODE` | `prommt_live` |
| `BOOKING_BALANCE_PAYMENT_MODE` | `live` |
| `PROMMT_MODE` | `LIVE` |
| `PROMMT_ALLOW_LIVE_CALLS` | `true` (also set as a process variable by the start script) |
| `OPERA_ALLOW_LIVE_WRITES`, `BRS_ALLOW_LIVE_WRITES`, `EMAIL_ALLOW_LIVE_SEND` | `true` |
| `MONGODB_URI` | Production Atlas connection string |
| `MONGODB_DATABASE` | `rosapenna-new` |
| `BOOKING_CORS_ORIGINS` | The real website origin (`http://localhost:3030` when run on one machine) |
| `BOOKING_API_KEY` | Must match `BOOKING_API_KEY` in the frontend `.env.production` |

#### Frontend `.env.production` required values

| Key | Production value |
|---|---|
| `PORT` | `3030` |
| `BOOKING_BACKEND_URL` | Backend address, for example `http://127.0.0.1:4040` |
| `BOOKING_API_KEY` | Same value as the backend |
| `BOOKING_PROMMT_LIVE` | `1` (shows the live payment step) |
| `BOOKING_PRE_ARRIVAL_LIVE` | `1` |
| `BOOKING_LOCAL_PROMMT_TEST` | `0` |

### 3. Pre-flight checks (no live writes)

Run from `rosapenna-backend`:

```powershell
# Production config loads
$env:BOOKING_ENV_FILE=".env.production"; $env:PROMMT_ALLOW_LIVE_CALLS="true"
.venv\Scripts\python.exe -c "import app; print('app import OK')"

# MongoDB is reachable
.venv\Scripts\python.exe -c "from rosapenna_backend.database import connect_database; c,db=connect_database(); print(db.name)"
```

Expected output: `app import OK`, then `rosapenna-new`.

Run tests and the website build:

```powershell
cd rosapenna-backend;  .venv\Scripts\python.exe -m pytest -q
cd ..\rospaenna-frontend;  npm run lint;  npm run build
```

### 4. Start

Open two terminals.

**Backend** (port 4040):

```powershell
cd rosapenna-backend
powershell -File scripts\start-production.ps1
```

The script sets `BOOKING_ENV_FILE=.env.production` and `PROMMT_ALLOW_LIVE_CALLS=true`, so
`.env.local` is ignored. Wait for `Application startup complete`.

**Website** (port 3030):

```powershell
cd rospaenna-frontend
npm run build
npm start
```

Rebuild after any change to `.env.production`.

### 5. Verify

1. Open `http://localhost:3030`.
2. Open Stay & Play. Choose dates inside the priced season, for example 12–14 May 2027.
3. The Rooms step shows priced rooms. The cheapest room has a "Best value" tag.
4. The payment step shows the Prommt button (not "payments disabled").
5. Staff console: `http://localhost:3030/staff`.

### 6. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Payment step says disabled | Backend started without the script, so `.env.local` won | Stop it. Start with `scripts\start-production.ps1`. |
| Payment step still disabled | A frontend `.env.local` exists, or the build is old | Remove frontend `.env.local`. Run `npm run build` again. |
| `Live Prommt deposits require PROMMT_ALLOW_LIVE_CALLS=true` | Process variable missing | Use the start script. |
| "Online rates are not open for these dates yet" | OPERA has only €0 plans (COMP, HOUSE, FIX ME) and no `RBBR` rate for those dates | Not a code issue. The hotel must load the `RBBR` rate in OPERA. |
| Port 3030 or 4040 busy | Old process still running | `netstat -ano \| findstr :4040`, then stop only that PID. |
| CORS error in the browser | Website origin not in `BOOKING_CORS_ORIGINS` | Add the exact origin and restart the backend. |

### 7. Room availability and the season

The website shows only rooms with a public `RBBR` (bed and breakfast) price. As of
29 November 2026, OPERA has `RBBR` prices from about 21–24 March 2027 to about October 2027.
December 2026 to mid-March 2027, and late October/November 2027, have only €0 internal plans,
so no rooms show for those dates. Rooms appear automatically once the hotel loads `RBBR`.
