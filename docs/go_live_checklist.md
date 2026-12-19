# Go-live checklist (Command Center + AI Employees)

Two services run on the server, each behind HTTPS:

| Service | Repo | Runs | Talks to |
|---|---|---|---|
| Command Center (website) | pixel-perfect-replica | `node .output/server/index.mjs` | its PostgreSQL database, AI Employees (server-side only) |
| AI Employees (backend) | AI-employees | `ai-command-center serve`, `worker`, `scheduler` | its PostgreSQL database, Gemini, Plivo, email |

Only add our own things on a shared server: a new system user, new databases, new subdomains and
new nginx site files. Do not edit other sites' configs or restart shared services beyond `nginx -s reload`.

## 1. Before the server

- [ ] Gemini API key (billing enabled for web research in Product Lab; the free tier works without it)
- [ ] Subdomains, e.g. `command.<domain>` (website) and `ai.<domain>` (backend), pointed at the server
- [ ] SMTP mailbox for password resets and report emails
- [ ] Optional now, needed for real calls: Plivo account with KYC, an Indian number
- [ ] Company letterhead details and logo (entered later in the app)

## 2. Databases

```bash
sudo -u postgres createuser --pwprompt command_center
sudo -u postgres createdb -O command_center command_center
sudo -u postgres createuser --pwprompt ai_employees
sudo -u postgres createdb -O ai_employees ai_employees
```

The Command Center creates its tables on start-up. AI Employees is migrated explicitly (step 3).

## 3. AI Employees

```bash
git clone <repo> /opt/ai-employees && cd /opt/ai-employees
python3.13 -m venv .venv && .venv/bin/pip install -e .
cp .env.example .env && nano .env        # fill in; chmod 600 .env
```

- Generate `CC_AUTH_JWT_SECRET` and `CC_WEBHOOK_SECRET` (32+ random characters each) and a UUID for
  `CC_SERVICE_USER_ID` (`python -c "import uuid; print(uuid.uuid4())"`).
- Copy `src/command_center/resources/config` to a reviewed config folder and set `CC_CONFIG_DIR`, then
  fill in `workforce.yaml` (director, telecaller, call hours, report times, pitch).
- Apply the database migrations: `set -a; . ./.env; set +a; .venv/bin/ai-command-center migrate`.
- Run `ai-command-center serve --host 127.0.0.1 --port 8090`, one `worker` and one `scheduler` as
  systemd services (each with `EnvironmentFile=/opt/ai-employees/.env`).
- Check: `curl http://127.0.0.1:8090/health/ready` returns ready.

## 4. Command Center

```bash
git clone <repo> /opt/command-center && cd /opt/command-center
npm ci && npm run build
cp .env.example .env.local && nano .env.local
```

- `DATABASE_URL`, `AUTH_MODE=local`, `FOUNDER_EMAIL` (sir's email), `ALLOW_SIGNUP=false`, `APP_URL`,
  `COOKIE_SECURE=true`, `CRON_SECRET`, SMTP settings.
- `AI_EMPLOYEES_URL=http://127.0.0.1:8090`, and `AI_EMPLOYEES_ISSUER`, `AI_EMPLOYEES_JWT_SECRET`,
  `AI_EMPLOYEES_SERVICE_USER_ID` equal to the AI Employees values above.
- Run `node .output/server/index.mjs` as a systemd service (e.g. port 3100, localhost only).
- Cron every 5 minutes: `curl -fsS -X POST -H "Authorization: Bearer $CRON_SECRET" https://command.<domain>/api/scheduler/tick`.

## 5. nginx + HTTPS

One new site file per subdomain proxying to the local port, then `certbot --nginx -d <subdomain>`.
`client_max_body_size 16m` on the Command Center site (call recordings for the client risk review).

## 6. First run

- [ ] Sir signs up with `FOUNDER_EMAIL` (becomes Founder); then set `ALLOW_SIGNUP=false` if not already
- [ ] Client Risk Review → Letterhead: logo, name, address, GSTIN, signatory
- [ ] Intern Progress → Import filled sheet; download the logins CSV and share each privately.
      Interns must set their own password at first sign-in
- [ ] AI Workforce: check the lineup (Sales covers lead generation and marketing; five agents off)
- [ ] Try one product study and one client review; print both
- [ ] Without Plivo keys calls stay simulated; add the keys and restart AI Employees to go live

## 7. After adding any key (Plivo, email, Meta)

```bash
/opt/ai-employees/run.sh golive
```

It signs in to each service and lists what works, what is still to do and what was refused. It places no
call and sends no email. Restart both `ai-employees` processes once it looks right.

## 8. Smoke test after each deploy

- `/health/ready` on AI Employees; sign in on the website
- Intern Progress loads; My Work loads for an intern account
- A typed client review finishes (Gemini reachable)
