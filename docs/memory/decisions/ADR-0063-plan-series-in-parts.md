---
id: ADR-0063
title: "Resort plan as a series of parts with a watermark cursor and a bounded notice"
status: accepted
area: architecture
tags: [daily-budget-partial-plan, mail-triage, plan, api, web, security]
date: 2026-11-26
guardrails: [guardrail-python, guardrail-fastapi, guardrail-sqlalchemy-alembic, guardrail-gmail, guardrail-telegram]
---

## Context

A plan becomes reviewable only when every mail is checked, so a paused build blocks the user (INT-011). ADR-0056 gives one request, two plans (`auto`, `review`) and one non-terminal plan per mailbox and kind. The request is insert-only, and the cursor is a Gmail message id that restarts at the top when the mail is gone (threats T-03, T-07 to T-14).

## Decision

1. **Parts.** When the budget (or the pace) stops a build with at least one mail checked, the checked mails close as one part: an ordinary `auto` and `review` pair with `part_no` and `start_cursor`. With nothing checked the build keeps waiting. Unique (request, kind, part).
2. **Series.** The parts of one request are a series. The request stays insert-only and carries no cursor. `start_cursor` of part N+1 is copied from the end of part N by a BEFORE INSERT trigger; the cursor only moves forward. The next part starts on the next budget day and only when the previous part has no non-terminal plan. The 5 000-mail cap counts the whole series. A build lease and a cursor compare-and-set keep two instances from judging the same mail.
3. **Cursor form.** The position is an internalDate plus message id watermark. When the position cannot be found the mails checked so far close as a part with the reason `cursor_lost` and the series ends (`ended`) by itself, so a new request is possible at once; with nothing checked the part is dropped. It never restarts at the top by itself. A mail on which the model fails 3 times is recorded as unclear and the series goes on past it.
4. **Series end.** A series ends on Cancel, Undo or Lock of any part, a web lock, a list change, the cap, a lost position, a part open for 14 days (`expired`), or a series older than 14 days (`expired`, also while a part is still being built: that part is dropped). The system never approves a part of an ended series. `POST /api/resort-requests` answers 409 while a series is unfinished.
5. **Notice.** The existing "plan ready" message is the one message: part number, counts, and that the rest continues. One per UTC day (a database record), but the notice of an `auto` part with items is never suppressed, and such a part cannot become `applying` while `announced_at` is empty. Nonces are tied to plan and chat. Counts and fixed words only. As built (unit 10): the record and the send are one transaction, so a failed send is tried again and two instances send once; a part that closes after the message of its day is not announced later; the end of a series is its own message. Cancel and Undo also stop a part that is `applying`, before the next mail (what moved stays); between the start time and the start they are refused, as AC-42 of `mail-categories` says. A part with nothing to review is replaced when it closes, also the last one, because nobody could finish it. The wait before a move counts from the notice: a late notice moves the start (`app/db/pg_plan_times.py`). Cancel stops the part of its own message and the series; a part that has its own message is cancelled there, and the answer says so. The end is told only when it cut something off, and plans from before the migration are never announced.
6. **Plan view.** The view adds part, series totals and `pause_reason` from a fixed set (`budget`, `pace`, `waiting_for_part`, `cursor_lost`, `expired`, `ended`) with a CHECK and a `Literal`. The web role gets column-level SELECT on `categories.plan` without the cursor columns. Logs and audit hold integers, fixed values and plan uuids.

## Consequences

- Migration: part and cursor columns, `announced_at`, a notice record, the trigger, the grants and the CHECK. Contract change of the plan view: rebuild, no flag.
- Extends ADR-0056 and ADR-0046 (build); ADR-0047 gets the column grants.
- Accepted risk AR-C: within the series age of 14 days the threshold of day 1 approves later parts.

## Alternatives

- One growing plan that the user releases item by item: rejected in ADR-0056 (one frozen plan per approval source).
- A cursor on the request: breaks insert-only. Rejected.
- Restart at the top and skip checked mails by a lookup: pays again when the lookup misses. Rejected.
