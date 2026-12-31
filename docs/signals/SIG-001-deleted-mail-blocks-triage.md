---
id: SIG-001
source: alert
severity: critical
release: v0.4.0
intent: INT-001
date: 2026-12-31
kind: bug
status: pr-open
attempts: 1
first_seen: 2026-12-30
occurrences: 344
---

# One unreadable mail stops all new mail

## What was observed

The agent log repeated `processing failed ... kind=HttpError` and `step pipeline failed kind=NoResultFound` in every cycle, for one and the same mail. The last mail was recorded on 2026-12-30 at 11:49 UTC; the failing mail had no row in `mail_item`.

The pipeline reads a mail before it claims it. `record_failure` only updated an existing row, so for a mail that could not be read it raised `NoResultFound`. That ended the run, the Gmail position stayed where it was, and the next run met the same mail first. The use-case tests did not show it because their fake store counts failures without a row.

The HTTP status was not logged. A mail that was deleted after it was listed (404) is the likely trigger, not a confirmed one.

## Impact

No new mail was filed and no alert was sent. No mail was lost: it stays in the inbox and is processed once the position moves on, as long as Gmail still has the stored position.

## Decision

Bug within the contract (AC-27). The owner asked for the fix, the merge and the update of the local stack on 2026-12-31. Fixed test-first in [U-mail-triage-20](../plans/mail-triage/U-mail-triage-20.md).
