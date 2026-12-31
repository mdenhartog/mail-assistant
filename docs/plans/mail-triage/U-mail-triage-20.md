---
intent: INT-001
feature: mail-triage
---

# U-mail-triage-20: A mail that cannot be read does not block the rest

- Layer: agent
- Component: mail-triage
- Contract: `GmailReader.fetch` raises `MailGone` when Gmail answers 404; the pipeline skips that mail. `record_failure` counts a failure of a mail without a row, so AC-27 also holds before the claim.
- Files: `agents/mail-triage/app/adapters/gmail_read.py`, `gmail_apply.py`, `gmail_build.py`, `agents/mail-triage/app/db/pg_store.py`, `agents/mail-triage/app/usecases/triage.py`
- Depends on: U-10
- Parallel: no
- Guardrails: guardrail-python, guardrail-gmail, guardrail-sqlalchemy-alembic, guardrail-pytest
- Signal: [SIG-001](../../signals/SIG-001-deleted-mail-blocks-triage.md)
- Criteria:
  1. Given a listed mail that was deleted, When the pipeline runs, Then it is skipped without a failure or a notice, the other mails are filed and the position moves on (error; AC-27).
  2. Given a mail that was never claimed, When reading it fails, Then the failures are counted and it is given up on at the limit (error; AC-27).
  3. Given a failure before the claim, When a later try claims the mail, Then it is processed and its thread is stored (edge; AC-12).
  4. Given Gmail refuses a mail with another status, When it is read, Then the error is not `MailGone` (error; AC-27).
