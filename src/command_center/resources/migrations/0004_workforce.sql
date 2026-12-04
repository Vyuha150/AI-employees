-- Operational AI employees: client caller (campaigns, contacts, calls) and employee daily reports,
-- plus every message sent or received on their behalf.

CREATE TABLE wf_campaigns (
  id              uuid PRIMARY KEY,
  organization_id uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  status          text NOT NULL CHECK (status IN ('DRAFT','RUNNING','PAUSED','COMPLETED','CANCELLED')),
  record          jsonb NOT NULL,
  version         integer NOT NULL DEFAULT 0,
  created_at      timestamptz NOT NULL,
  updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX wf_campaigns_org ON wf_campaigns (organization_id, created_at);

CREATE TABLE wf_contacts (
  id              uuid PRIMARY KEY,
  organization_id uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  campaign_id     uuid NOT NULL REFERENCES wf_campaigns(id) ON DELETE CASCADE,
  phone           text NOT NULL,
  status          text NOT NULL CHECK (status IN ('PENDING','IN_CALL','RETRY','DONE','INVALID','DO_NOT_CALL')),
  next_attempt_at timestamptz,
  record          jsonb NOT NULL,
  version         integer NOT NULL DEFAULT 0,
  created_at      timestamptz NOT NULL,
  updated_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (campaign_id, phone)
);
CREATE INDEX wf_contacts_due ON wf_contacts (organization_id, status, next_attempt_at);
CREATE INDEX wf_contacts_phone ON wf_contacts (organization_id, phone);

CREATE TABLE wf_calls (
  id              uuid PRIMARY KEY,
  organization_id uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  contact_id      uuid NOT NULL REFERENCES wf_contacts(id) ON DELETE CASCADE,
  status          text NOT NULL CHECK (status IN ('PLACED','IN_PROGRESS','COMPLETED','NO_ANSWER','BUSY','FAILED')),
  record          jsonb NOT NULL,
  version         integer NOT NULL DEFAULT 0,
  created_at      timestamptz NOT NULL,
  updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX wf_calls_org ON wf_calls (organization_id, status, created_at);
CREATE INDEX wf_calls_contact ON wf_calls (contact_id);

CREATE TABLE wf_employees (
  id              uuid PRIMARY KEY,
  organization_id uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  team            text NOT NULL,
  phone           text,
  email           text,
  record          jsonb NOT NULL,
  version         integer NOT NULL DEFAULT 0,
  created_at      timestamptz NOT NULL,
  updated_at      timestamptz NOT NULL DEFAULT now(),
  CHECK (phone IS NOT NULL OR email IS NOT NULL)
);
CREATE INDEX wf_employees_org ON wf_employees (organization_id, team);
CREATE UNIQUE INDEX wf_employees_phone ON wf_employees (organization_id, phone) WHERE phone IS NOT NULL;
CREATE UNIQUE INDEX wf_employees_email ON wf_employees (organization_id, lower(email)) WHERE email IS NOT NULL;

CREATE TABLE wf_daily_reports (
  id              uuid PRIMARY KEY,
  organization_id uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  employee_id     uuid NOT NULL REFERENCES wf_employees(id) ON DELETE CASCADE,
  report_date     date NOT NULL,
  status          text NOT NULL CHECK (status IN ('REQUESTED','SUBMITTED','LATE','MISSING','EXCUSED')),
  record          jsonb NOT NULL,
  version         integer NOT NULL DEFAULT 0,
  created_at      timestamptz NOT NULL,
  updated_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (employee_id, report_date)                    -- one report per employee per day
);
CREATE INDEX wf_daily_reports_day ON wf_daily_reports (organization_id, report_date, status);

CREATE TABLE wf_outbound_messages (
  id              uuid PRIMARY KEY,
  organization_id uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  channel         text NOT NULL CHECK (channel IN ('WHATSAPP','EMAIL')),
  purpose         text NOT NULL,
  record          jsonb NOT NULL,
  version         integer NOT NULL DEFAULT 0,
  created_at      timestamptz NOT NULL,
  updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX wf_outbound_org ON wf_outbound_messages (organization_id, created_at);

CREATE TABLE wf_inbound_messages (
  id              uuid PRIMARY KEY,
  organization_id uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  channel         text NOT NULL CHECK (channel IN ('WHATSAPP','EMAIL')),
  sender          text NOT NULL,
  record          jsonb NOT NULL,
  version         integer NOT NULL DEFAULT 0,
  created_at      timestamptz NOT NULL,
  updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX wf_inbound_org ON wf_inbound_messages (organization_id, created_at);

CREATE TRIGGER wf_campaigns_touch BEFORE UPDATE ON wf_campaigns FOR EACH ROW EXECUTE FUNCTION cc_touch_updated_at();
CREATE TRIGGER wf_contacts_touch BEFORE UPDATE ON wf_contacts FOR EACH ROW EXECUTE FUNCTION cc_touch_updated_at();
CREATE TRIGGER wf_calls_touch BEFORE UPDATE ON wf_calls FOR EACH ROW EXECUTE FUNCTION cc_touch_updated_at();
CREATE TRIGGER wf_employees_touch BEFORE UPDATE ON wf_employees FOR EACH ROW EXECUTE FUNCTION cc_touch_updated_at();
CREATE TRIGGER wf_daily_reports_touch BEFORE UPDATE ON wf_daily_reports FOR EACH ROW EXECUTE FUNCTION cc_touch_updated_at();
