# AI Employees: setup and daily use

Two AI employees run inside the Command Center:

- **AI Calls (client caller):** calls every client on an uploaded list, explains the offer, finds out who is
  interested (asked for the price, wants a demo, or asked to be called back) and hands those clients to the
  telecaller. The director gets a summary each evening.
- **Daily Reports:** asks each employee for a work report every working day, reminds anyone who hasn't
  sent one, reads the replies, and tells team leads and the director who is missing. Blockers raised in
  reports show up as alerts.

## 1. Information to fill in (`workforce.yaml`)

| Setting | What it is |
|---|---|
| `outreach.pitch` | Two or three sentences on what we offer. The AI uses this on every call |
| `contacts.telecaller` | Name, WhatsApp number and email of the person who follows up interested clients |
| `contacts.director` | Name, WhatsApp number and email for the evening call summary and missing-report digest |
| `reports.teams` | Team names (currently IT, Sales, CSR, Influencer Board, College Club) |
| `reports.request_time`, `deadline`, `reminder_times`, `escalate_time` | Report timings (currently 17:30, 19:00, 19:30 and 21:00, then 09:00 the next working day) |
| `outreach.call_hours`, `daily_call_limit` | Calling window (10:00–19:00) and the daily cap on calls (60) |
| `whatsapp_templates` | Names of the approved WhatsApp message templates, once Meta approves them |

Until these are filled in, the pages show a "Not fully set up yet" note. Nothing breaks: messages that
can't be delivered are recorded with the reason.

## 2. Spreadsheets

Templates are in `docs/samples/`:

- `client_list_template.xlsx`: Name and Phone are required. Company, Email and any other columns are optional.
- `employee_list_template.xlsx`: Name, Team, and a WhatsApp number or an email. Set Team Lead to Yes for leads.
- `intern_details_form.xlsx`: the sheet interns fill in (name, email used for login, WhatsApp, team, role,
  team lead, reporting to, college, course, start and end dates). The founder imports the filled sheet from
  **Intern Progress → Import filled sheet** in the Command Center: interns are added to the report roster and
  each one with an email gets a login (team leads get Department head access to their team).

Existing sheets usually work as they are. Headers like "Mobile No.", "Contact number" or "College" are
recognised, and title rows above the header are skipped. Any row that can't be used is listed with the
reason after upload.

## 3. Accounts and keys (server environment only)

| Service | Used for | Variables |
|---|---|---|
| Gemini | Live voice on calls; reading call results and reports | `GEMINI_API_KEY` |
| Plivo | Phone calls (India numbers) | `PLIVO_AUTH_ID`, `PLIVO_AUTH_TOKEN`, `PLIVO_FROM_NUMBER` |
| Meta WhatsApp Cloud API | Report requests, reminders, follow-ups, replies | `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN` |
| Email (SMTP/IMAP) | Sending requests and reading report replies | `SMTP_*`, `IMAP_*` |

Plivo needs the business KYC for Indian calling. Promotional calls in India must come from the
TRAI-assigned 140-series numbers. WhatsApp needs a verified Meta business account and approved
templates. Without these keys each channel runs in simulated mode: everything is recorded but nothing
is sent. You can test the whole flow from the pages with **Process as a call**.

Estimated running cost at about 60 calls a day: **₹2,850–3,600 a month** (Plivo ₹0.38/min plus
Gemini Live audio). The calling software itself is self-hosted and costs nothing extra.

## 4. Connecting the Command Center

On the AI Employees server:

```
CC_AUTH_ISSUER_URL=command-center
CC_AUTH_JWT_SECRET=<a random string, at least 32 characters>
CC_SERVICE_USER_ID=<a random UUID>
CC_PUBLIC_BASE_URL=https://<api address>
CC_WEBHOOK_SECRET=<another random string>
```

On the Command Center server, use the same values:

```
AI_EMPLOYEES_URL=https://<api address>
AI_EMPLOYEES_ISSUER=command-center
AI_EMPLOYEES_JWT_SECRET=<same secret>
AI_EMPLOYEES_SERVICE_USER_ID=<same UUID>
```

Who can do what in the Command Center:
- **Founder:** everything, including approving a client list, which starts real calls.
- **Founder and executives:** upload lists, pause or cancel campaigns, send report requests now.
- **Department heads and auditors:** view only.

Every action is recorded with the person's name.

## 5. Webhooks to register

- Plivo: nothing to register. Each call carries its own signed answer and hangup addresses.
- Meta WhatsApp: callback URL `https://<api address>/webhooks/whatsapp`, using the `WHATSAPP_VERIFY_TOKEN`.
- The reverse proxy must allow WebSockets on `/voice/plivo/ws` (see `deployment.md`).

## 6. A normal day

| Time | What happens |
|---|---|
| 10:00–19:00 | Approved client lists are called. Unanswered or busy numbers are retried after 24 hours, up to 3 times |
| On each interested client | The telecaller gets the client's name, number and what they asked for |
| 17:30 | Every active employee is asked for their report |
| 19:00 | Deadline. Reports after this are marked late |
| 19:30, 21:00 | Reminders to anyone who hasn't reported |
| 19:30 | Call summary to the director |
| 09:00 next working day | Missing reports go to team leads, then the director. A missing-report alert is raised |

## 7. Intern progress, product research and client risk review

| Page (Command Center) | Who | What it does |
|---|---|---|
| My Work | each intern | Their tasks with due dates (status and a note can be updated) and the daily report form (done, next, blockers). Reports sent here count the same as WhatsApp or email replies |
| Intern Progress | founder, executives, team leads (own team) | A score out of 100 per intern from tasks done on time (40%), reports on time (35%) and plans followed through in the next reports (25%), with overdue tasks, slipped plans and blockers. Assign tasks and run an AI review (Gemini, or a rules-based summary without a key). Interns never see these evaluations |
| Product Lab | managers | Researches one of our products with Gemini and web search: viability score (six criteria), where to improve, feedback, add-ons, KPIs and success criteria. Printable report |
| Client Risk Review | managers; AI call founder only | A new client's requirements arrive as typed text, an uploaded recording or transcript (audio is transcribed by Gemini), or an AI requirement call. The agent lists legal issues under Indian law, scores risk factors, suggests improvements and prints a review on the letterhead. It is a first review, not legal advice |

Set the letterhead (logo, name, address, GSTIN, signatory) once from **Client Risk Review → Letterhead**.

Intern Progress also has **Print summary** (a one-page summary on the letterhead, weakest first; save as PDF from
the print dialog) and **Excel** (the same rows as a spreadsheet). Interns created from the sheet must set their
own password at first sign-in.

The Gemini free tier is enough for all of this except web search in Product Lab
(it then researches without live sources). Busy models are retried, then the fast model is used instead.

Going live step by step: `docs/go_live_checklist.md`; settings template: `.env.example`.

Agent lineup: Sales, Lead Generation and Marketing work as one agent. CFO, Procurement, Data Analyst,
Customer Success and People are switched off; each can be switched back on from its page in AI Workforce
(Command Center) or by editing `CC_DISABLED_AGENTS` (this service).
