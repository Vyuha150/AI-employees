-- Offer letters and internship certificates. The record keeps the text as it was issued, so a reprint
-- always matches the original. Numbers are unique per organization and never reused, even when cancelled.

CREATE TABLE wf_issued_documents (
  id              uuid PRIMARY KEY,
  organization_id uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  employee_id     uuid NOT NULL,
  number          text NOT NULL,
  record          jsonb NOT NULL,
  version         integer NOT NULL DEFAULT 0,
  created_at      timestamptz NOT NULL,
  updated_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (organization_id, number)
);
CREATE INDEX wf_issued_documents_employee ON wf_issued_documents (organization_id, employee_id, created_at);

CREATE TRIGGER wf_issued_documents_touch BEFORE UPDATE ON wf_issued_documents FOR EACH ROW EXECUTE FUNCTION cc_touch_updated_at();
