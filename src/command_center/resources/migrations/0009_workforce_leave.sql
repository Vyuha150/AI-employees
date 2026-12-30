-- Leave asked for by interns from My Work and decided by their team lead, an executive or the founder.

CREATE TABLE wf_leave_requests (
  id              uuid PRIMARY KEY,
  organization_id uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  employee_id     uuid NOT NULL REFERENCES wf_employees(id) ON DELETE CASCADE,
  status          text NOT NULL CHECK (status IN ('PENDING','APPROVED','REJECTED','CANCELLED')),
  start_date      date NOT NULL,
  end_date        date NOT NULL CHECK (end_date >= start_date),
  record          jsonb NOT NULL,
  version         integer NOT NULL DEFAULT 0,
  created_at      timestamptz NOT NULL,
  updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX wf_leave_requests_emp ON wf_leave_requests (organization_id, employee_id, start_date);

CREATE TRIGGER wf_leave_requests_touch BEFORE UPDATE ON wf_leave_requests FOR EACH ROW EXECUTE FUNCTION cc_touch_updated_at();
