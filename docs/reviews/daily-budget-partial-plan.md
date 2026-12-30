---
intent: INT-011
spec: docs/specs/daily-budget-partial-plan.md
plan: docs/plans/daily-budget-partial-plan/index.md
pr: the one pull request of `feat/INT-011/daily-budget-partial-plan`
release: not released
---

# Review record: a higher daily model budget and a plan in parts

The agent may make 500 model calls a day, counted in the database, and "Sort everything again" is done in parts that the user can review and apply day by day. It is built in 13 units. The user documentation is the section "When the work takes several days" of the [user guide](../user-guide/label-structure.md).

## Gates

| Phase | Result | Evidence |
| --- | --- | --- |
| 1 Spec | Intent INT-011 confirmed; spec revision 1 and 2 approved by the user, 2026-11-26 | `docs/specs/daily-budget-partial-plan.md` |
| 2 Threat model | T-01 to T-16; AR-A to AR-C accepted | `docs/security/daily-budget-partial-plan-stride.md` |
| 3 Design | ADR-0062 (ledger and pace) and ADR-0063 (parts); the pace is the user's choice | `docs/memory/decisions/` |
| 4 Plan | 13 units | `docs/plans/daily-budget-partial-plan/index.md` |
| 5 Build, test first | 13 units landed in the feature branch | `git log`, trailers `Unit:` |
| 6 Challenge | Red team and code review on the whole diff; no Critical; repairs in units 10, 11 and 12 | "Challenge" below |
| 7 Verify | Locally only the tests that a change touches; the full suites run in CI | The checks of the pull request |
| 8 Finish | User guide, architecture, threat model, ADRs and this record | `node scripts/docs.mjs check`, `node scripts/architecture.mjs check` |
| 9 Release | Not started | "Deploy" below |

## Challenge

Red team (RED) and code review (REV) judged the diff independently. They agreed on every open question, so one round was enough. The reviewer found a proving test for each of the acceptance criteria 1 to 23.

| Finding | What | Decision |
| --- | --- | --- |
| RED-001, REV-001 | After the migration an old finished plan was announced as "part 1 is ready" | Fixed: plans from before have no closing time |
| RED-002 | Cancel on part 1 leaves a part 2 that is already scheduled | SAC-15 kept: part 2 has its own message with Cancel. The answer to a late Cancel now says so, and no part after it starts |
| RED-003 | The pace does not look at what new mail used, so on busy days some new mail is not judged: it goes to "Other" with a "needs attention" alert | Not changed: it is decision D10. Recorded in ADR-0062; the user decides |
| RED-004, REV-002 | The text for `expired` named one cause of two | Fixed: "because it was open for 14 days" is true for both. The limit of 14 days itself is unchanged |
| RED-005, REV-003 | A part that was still being built never expired, so the button stayed refused | Fixed: the age is checked before each build |
| REV-004 | An empty part hid Move back of the part before it | Fixed: a plan that nobody was shown is not the last plan |
| REV-005 | A lost position blocked the button for up to 14 days | Fixed: the series ends by itself. Changes D13 |
| REV-006 | A late notice left the user less time to cancel than it said | Fixed: the wait counts from the notice. Changes AC-42 of `mail-categories` |
| REV-007 | "The newest N mails" counted one part | Fixed: the total of the series |
| REV-008 | A part that closes because the budget is used has room for at most one tip | Accepted: a tip is a help and never part of the plan |
| REV-009 | Ending a series that was already done still sent "has ended" | Fixed |
| REV-010 | Unused events in the series rules | Fixed: removed |
| Review of empty parts | A review without items, or with every mail kept, could not be finished | Fixed: an empty review closes by itself; a review where all is kept has "Finish this review" |

## Known limits

- **Large mailboxes.** At about 225 mails a day a series reaches about 3 150 mails in 14 days, below the maximum of 5 000. The rest needs a new press of the button, which starts at the newest mail again.
- **A model outage.** A mail on which the model fails in three runs is recorded as unclear, also when the cause is an outage.
- **A restart during a build** can wait up to 5 minutes for the lease of the old process.
- **A part that expires** stays open for review until the retention removes it; the system never approves it and no later part starts.
- **Messages.** The notice of mail that moves on its own comes next to the one message a day.
- **A review replaced for another reason.** When a review ends together with its series, the page can name a changed list as the cause.
- **No screenshots** in the user guide for this feature.

## Architecture

No new component and no new external system. New are the ledger `categories.model_budget_ledger` with its spend function, the part columns of `categories.plan` with column grants for the web role, `categories.notice_day`, and the functions that end a series (migrations 0032 and 0033). ADR-0021, ADR-0046 and ADR-0056 are extended by ADR-0062 and ADR-0063.

## Approvals

| Date | Decision |
| --- | --- |
| 2026-11-26 | Spec revision 2 and the pace (option A) approved by the user |
| 2026-12-30 | D13 and AC-42 changed on the agreement of both reviewers, under the user's instruction to let agents settle questions; reported to the user |
| Not given | RED-003, the 14-day limit for large mailboxes, and the release to production |

## Deploy

Not deployed. Raising the budget on the user's own stack needs the user's explicit approval.
