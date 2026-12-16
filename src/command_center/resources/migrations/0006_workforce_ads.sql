-- Meta Ads reviews by the Sales, Lead Generation & Marketing agent. Same layout as 0004 and 0005:
-- organization-scoped rows, the record as JSONB, a version column and a few indexed columns.

CREATE TABLE wf_ad_reviews (
  id              uuid PRIMARY KEY,
  organization_id uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  status          text NOT NULL CHECK (status IN ('QUEUED','DONE','FAILED')),
  record          jsonb NOT NULL,
  version         integer NOT NULL DEFAULT 0,
  created_at      timestamptz NOT NULL,
  updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX wf_ad_reviews_org ON wf_ad_reviews (organization_id, created_at);

CREATE TRIGGER wf_ad_reviews_touch BEFORE UPDATE ON wf_ad_reviews FOR EACH ROW EXECUTE FUNCTION cc_touch_updated_at();
