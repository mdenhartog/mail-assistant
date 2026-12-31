---
id: SIG-001
source: alert
severity: critical
release: v0.4.0
intent: INT-001
date: 2026-12-31
kind: bug
status: pr-open
attempts: 2
first_seen: 2026-12-30
occurrences: 344
---

# One unreadable mail stops all new mail

## What was observed

The agent log repeated `processing failed ... kind=HttpError` and `step pipeline failed kind=NoResultFound` in every cycle, for one and the same mail. The last mail was recorded on 2026-12-30 at 11:49 UTC; the failing mail had no row in `mail_item`.

The pipeline reads a mail before it claims it. `record_failure` only updated an existing row, so for a mail that could not be read it raised `NoResultFound`. That ended the run, the Gmail position stayed where it was, and the next run met the same mail first. The use-case tests did not show it because their fake store counts failures without a row.

The first fix confirmed the trigger: the mail was deleted after it was listed (404).

## Impact

No new mail was filed and no alert was sent. No mail was lost: it stays in the inbox and is processed once the position moves on, as long as Gmail still has the stored position.

## Decision

Bug within the contract (AC-27). The owner asked for the fix, the merge and the update of the local stack on 2026-12-31. Fixed test-first in [U-mail-triage-20](../plans/mail-triage/U-mail-triage-20.md).

## After the first fix

The first fix (#208) ran on the local stack on 2026-12-31. The mails behind the blocker were filed, but the position did not move for 25 minutes. Every run read the whole list again, met Gmail's rate limit, and failed on a few other mails. Those failures counted, so healthy mails were on their way to being given up on. The agent was paused before that happened. Fixed test-first in [U-mail-triage-21](../plans/mail-triage/U-mail-triage-21.md).
