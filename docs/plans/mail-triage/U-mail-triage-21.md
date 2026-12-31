---
intent: INT-001
feature: mail-triage
---

# U-mail-triage-21: A backlog under Gmail's rate limit comes to an end

- Layer: agent
- Component: mail-triage
- Contract: while the position waits, a mail that needs nothing more is not read again in the same process. A rate limit (429, or 403 with a rate reason) ends the run, keeps the position and counts for no mail.
- Files: `agents/mail-triage/app/adapters/gmail_read.py`, `agents/mail-triage/app/usecases/triage.py`
- Depends on: U-20
- Parallel: no
- Guardrails: guardrail-python, guardrail-gmail, guardrail-pytest
- Signal: [SIG-001](../../signals/SIG-001-deleted-mail-blocks-triage.md)
- Criteria:
  1. Given one mail to retry among settled ones, When the next run starts, Then only that mail is read (error; AC-12, AC-27).
  2. Given the position moved on, When the next run starts, Then the memory of settled mails is empty (edge; AC-12).
  3. Given Gmail limits the rate, When a run meets it, Then the run stops, no mail gets a failure or a notice, and a later run files the rest (error; AC-12, AC-27).
  4. Given another refusal or a server error for one mail, When a run meets it, Then it counts for that mail and the others continue (error; AC-27).
