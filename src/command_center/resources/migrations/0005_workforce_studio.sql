-- Intern tasks and AI progress reviews, product research studies, new-client legal intakes and the
-- organization's letterhead. Same layout as 0004: organization-scoped rows, the record as JSONB,
-- a version column for optimistic updates and a few indexed columns.

CREATE TABLE wf_intern_tasks (
  id              uuid PRIMARY KEY,
  organization_id uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  employee_id     uuid NOT NULL REFERENCES wf_employees(id) ON DELETE CASCADE,
  status          text NOT NULL CHECK (status IN ('TODO','IN_PROGRESS','DONE','CANCELLED')),
  due_date        date NOT NULL,
  record          jsonb NOT NULL,
  version         integer NOT NULL DEFAULT 0,
  created_at      timestamptz NOT NULL,
  updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX wf_intern_tasks_emp ON wf_intern_tasks (organization_id, employee_id, due_date);

CREATE TABLE wf_intern_reviews (
  id              uuid PRIMARY KEY,
  organization_id uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  employee_id     uuid NOT NULL REFERENCES wf_employees(id) ON DELETE CASCADE,
  record          jsonb NOT NULL,
  version         integer NOT NULL DEFAULT 0,
  created_at      timestamptz NOT NULL,
  updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX wf_intern_reviews_emp ON wf_intern_reviews (organization_id, employee_id, created_at);

CREATE TABLE wf_product_studies (
  id              uuid PRIMARY KEY,
  organization_id uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  status          text NOT NULL CHECK (status IN ('QUEUED','DONE','FAILED')),
  record          jsonb NOT NULL,
  version         integer NOT NULL DEFAULT 0,
  created_at      timestamptz NOT NULL,
  updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX wf_product_studies_org ON wf_product_studies (organization_id, created_at);

CREATE TABLE wf_client_intakes (
  id              uuid PRIMARY KEY,
  organization_id uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  status          text NOT NULL CHECK (status IN ('AWAITING_CALL','REVIEWING','ANALYSED','FAILED')),
  record          jsonb NOT NULL,
  version         integer NOT NULL DEFAULT 0,
  created_at      timestamptz NOT NULL,
  updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX wf_client_intakes_org ON wf_client_intakes (organization_id, created_at);

CREATE TABLE wf_org_profile (
  id              uuid PRIMARY KEY,
  organization_id uuid NOT NULL UNIQUE REFERENCES organizations(id) ON DELETE CASCADE,
  record          jsonb NOT NULL,
  version         integer NOT NULL DEFAULT 0,
  created_at      timestamptz NOT NULL,
  updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TRIGGER wf_intern_tasks_touch BEFORE UPDATE ON wf_intern_tasks FOR EACH ROW EXECUTE FUNCTION cc_touch_updated_at();
CREATE TRIGGER wf_intern_reviews_touch BEFORE UPDATE ON wf_intern_reviews FOR EACH ROW EXECUTE FUNCTION cc_touch_updated_at();
CREATE TRIGGER wf_product_studies_touch BEFORE UPDATE ON wf_product_studies FOR EACH ROW EXECUTE FUNCTION cc_touch_updated_at();
CREATE TRIGGER wf_client_intakes_touch BEFORE UPDATE ON wf_client_intakes FOR EACH ROW EXECUTE FUNCTION cc_touch_updated_at();
CREATE TRIGGER wf_org_profile_touch BEFORE UPDATE ON wf_org_profile FOR EACH ROW EXECUTE FUNCTION cc_touch_updated_at();
