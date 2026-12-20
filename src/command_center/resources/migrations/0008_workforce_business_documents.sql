-- NDAs, quotations, invoices and MoUs share the register of issued letters. They belong to a client or
-- partner, not to an intern, so the intern is now optional.

ALTER TABLE wf_issued_documents ALTER COLUMN employee_id DROP NOT NULL;
