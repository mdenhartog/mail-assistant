# API guide

This guide explains what the generated [API reference](reference.md) cannot: how a caller is authenticated and authorised, what the category file routes expect and return, and the error format. The reference and `openapi.json` are generated from the code; do not edit them by hand (`node scripts/docs.mjs api`).

The API belongs to the web app of this project. It is meant for that app and for scripts of the one user who signs in; it is not a public integration API.

## Base URL and format

- Routes of the web app are under `/api`; the sign-in routes are under `/auth`; the probes are `/healthz` and `/readyz`.
- Requests and responses are JSON unless a route says otherwise. The category file routes send and receive YAML (`application/yaml`).
- Errors use RFC 9457 `application/problem+json`: an object with `type`, `title` and `status`. The text is a fixed sentence and never repeats a value that the caller sent. A refused category file adds `problems` (see below).

## Authentication and authorisation

There are no OAuth scopes or roles. The API has one kind of caller, the signed-in user of the single mailbox:

1. The caller signs in with `POST /auth/request-code` and `POST /auth/verify-code` (username plus a one-time code sent by e-mail). The response sets the session cookie `__Host-session`.
2. `GET /api/session` returns the masked address, the CSRF token and the expiry of the session. The token is only returned to a same-origin request.
3. Every route that changes state (`POST` and `PUT`) must also carry the header `X-CSRF-Token` with that token, an `Origin` header equal to the public origin of the app and no cross-site Fetch Metadata. A missing or wrong token or origin is always the same `403`.

A route without a live session answers `401`. A locked web sign-in also answers `401`.

The generated reference lists every operation as "Public (no authentication)" because the OpenAPI document declares no security scheme yet. That is a gap of the document, not of the code: only the two sign-in routes and the probes are public, and a test of the route inventory (`backend/tests/test_route_inventory.py`) fails when a route declares neither the session nor the public marker, or when a `POST` or `PUT` lacks the CSRF check.

Every route is also rate-limited (the limit is counted before the session is looked up); a flood answers `429` with `Retry-After`.

## Category routes

These routes keep the category list of the user. All of them need a live session; those that change state need the CSRF token and `Origin`. The list itself is read and saved with `GET` and `PUT /api/categories` (see the reference).

| Operation | Needs | Request | Success | Errors |
| --- | --- | --- | --- | --- |
| `POST /api/categories/upload` | session, CSRF token, `Origin` | The file as the body, `Content-Type: application/yaml` (or `text/yaml`, `text/plain`), at most 256 KiB of file (the route accepts 320 KiB of body) | `200` preview | `401`, `403`, `409`, `413`, `415`, `422` with `problems`, `429`, `500` |
| `POST /api/categories/upload/{preview_id}/confirm` | session of the upload, CSRF token, `Origin` | JSON `{"file_hash": "<64 hex characters>"}` | `200` the stored list | `401`, `403`, `409`, `415`, `422`, `429`, `500` |
| `POST /api/categories/restore-previous` | session, CSRF token, `Origin` | JSON `{"version": <the version the caller sees as current>}` | `200` the stored list | `401`, `403`, `409`, `415`, `422`, `429`, `500` |
| `GET /api/categories/export` | session | none | `200` `mail-categories.yaml` as an attachment | `401`, `409` (no list yet), `429` |
| `GET /api/categories/template?file=template` or `file=example` | session | `file`: `template` (default) or `example` | `200` the commented template or the worked example as an attachment | `401`, `422` (unknown `file`), `429` |

### Upload, preview and confirm

1. `POST /api/categories/upload` checks the file and stores only a preview, bound to the session, the hash of the file and the version of the list it was made against. The preview lives 15 minutes.
2. The `200` body has `preview_id`, `file_hash`, `base_version`, `expires_at`, the counts `added`, `changed` and `removed`, `removed_categories` (names) and `instructions_changed`. Nothing of the file is returned beyond those names.
3. `POST /api/categories/upload/{preview_id}/confirm` replaces the whole list as one new version when every binding still holds: the same session, the same file hash, a preview that has not expired or been used, and a list that has not changed since. Otherwise it answers `409` and stores nothing. A double submit makes one version.
4. `POST /api/categories/restore-previous` stores a new version equal to the one before the version the caller names; `409` when that is no longer the current version or there is no earlier version.

The file format is `schema: 1`; the field list is in the [user guide](../user-guide/label-structure.md#what-the-fields-mean) and the commented template is the file served by `GET /api/categories/template`.

A refused file answers `422` with `application/problem+json` and a `problems` array; every problem has `rule`, `line`, `field` and a fixed `message`, for example line 12, field `categories[0].senders[3]`. Nothing is stored.

Limits: at most 256 KiB of file; a session may store as many previews per hour as the hourly limit for list saves (10 by default), then `429` with `Retry-After`.

### Download headers

The export and the template are sent with `Content-Disposition: attachment`, `X-Content-Type-Options: nosniff` and `Cache-Control: no-store`. The export file name is `mail-categories.yaml`.

## Archive label

`GET /api/categories` returns `archiveLabel` (a string, `Archive` until it is changed) and `otherLabel` (a string, `Other` until it is changed, the Gmail label for mail that fits no category) next to the categories and the general instructions. `PUT /api/categories` takes `archiveLabel` and `otherLabel` as required fields of the whole list: the name is saved with the list as one version, together with the audit record and the Telegram change notice. A name that breaks the rules is a `422` problem with the rule and the field `archive_label`; a name for the "Other" label that breaks the rules is a `422` with the field `other_label`. The rules are in the [user guide](../user-guide/label-prefix-removal.md#names-for-other-and-the-archive-label); a name cannot be a Gmail system label, start with the old `Assistant/` prefix or clash with a category of the list, and has at most 255 characters. The same field is part of the YAML file: `archiveLabel` in an upload and in the export. A file without the field keeps the stored name, so the upload preview and the stored list use the stored name. The upload preview has `archiveLabelChanged` (a boolean, `true` when the file gives another name than the stored one).

## Sort everything again

| Operation | Needs | Request | Success | Errors |
| --- | --- | --- | --- | --- |
| `POST /api/resort-requests` | session, CSRF token, `Origin` | JSON `{"threshold": 50}`, a JSON integer from 50 to 100 | `201` `{"requestId": "<uuid>", "threshold": 50}` | `401`, `403`, `409`, `415`, `422`, `429`, `500` |
| `GET /api/resort-requests/latest` | session | none | `200` `{"threshold": 50}`: the threshold of the latest request, 50 when there is none | `401`, `429` |

- The threshold must be a JSON integer. A string, a decimal, `true` or a number outside 50 to 100 is a `422`; nothing is stored. Extra fields are refused.
- The request stores a row and returns at once; the agent builds the plans later and tells the user in Telegram. The api never moves mail and never approves anything of the plan that moves on its own.
- `409`: the latest request is unfinished: it has no plan yet, a part of it is open (building, ready, scheduled or applying), or a next part still comes. Nothing is stored, so a double post stores one request.
- `429`: a session may ask as often per hour as it may save the list (10 by default), with `Retry-After`.

## The review plan

The routes of the review plan (`GET /api/plan`, `GET /api/plan/items`, `POST /api/plan/items/search`, `POST /api/plan/approve`, `POST /api/plan/decisions`, `POST /api/plan/{plan_id}/move-back`) need the session (and for `POST` the CSRF token and `Origin`); a locked web sign-in answers `401`. They only read and decide the plan of kind `review`: the plan that the agent approves on its own is never offered for a decision. Additive fields since the sort-again feature:

- On the plan (`PlanView`): `threshold` (the threshold the plan copied from its request, 50 to 100, or `null`) and `auto`, a summary of the sibling plan that moves on its own: `moved`, `scheduled` and `skipped`, all `0` when there is none. Mail that failed is not counted in `auto`.
- On the plan (`PlanView`), about the series of parts of the latest sort-again request, also between two parts while `state` is `null`: `part` (the number of the latest part, or `null`), `seriesChecked` (mails checked over every part), `seriesEstimate` (about how many mails in all, or `null`) and `pauseReason` (`budget`, `pace`, `waiting_for_part`, `cursor_lost`, `expired`, `ended` or `null`). `progress` stays the open part alone. The position in the mailbox is never in the answer.
- On an item (`PlanItem`): `oldTopic`, `oldExtra`, `newTopic` and `newExtra` (the full nested names, `null` when the mail has no such label), `confidencePct` (0 to 100 or `null`) and `tip`.
- `tip` is plain text exactly as stored. It is a suggestion, never used in any write, and a client must show it as text only. It is `null` for an item without a tip.

The existing contracts of approve, decisions and move-back do not change. Their status codes are in the [reference](reference.md).

## Label rename and label cleanup

The rename of the old `Assistant/` labels is a one-time plan (ADR-0061). The agent builds the plan; the api only shows it and stores the confirmation. The api never calls Gmail. All routes need a live session; the two `POST` routes also need the CSRF token and `Origin`. Label names appear only in the two read responses, never in an error.

| Operation | Needs | Request | Success | Errors |
| --- | --- | --- | --- | --- |
| `GET /api/label-rename` | session | none | `200` the plan | `401`, `429` |
| `POST /api/label-rename/confirmation` | session, CSRF token, `Origin` | JSON `{"planHash": "<64 hex characters>", "skippedIds": ["<label id>", ...]}` | `200` `{"confirmationId": "<uuid>"}` | `401`, `403`, `409`, `415`, `422`, `429`, `500` |
| `POST /api/label-rename/restore` | session, CSRF token, `Origin` | none | `200` `{"requestId": "<uuid>"}` | `401`, `403`, `409`, `429`, `500` |
| `GET /api/label-rename/deleted` | session | none | `200` `{"retentionDays": 30, "items": [{"name": "...", "deletedAt": "..."}]}` | `401`, `429` |

- The plan has `state` (`none`, `pending`, `confirmed` or `done`), `planHash`, `items` and `summary` (`labels`, `mails`). An item has `id`, `oldName`, `newName`, `mailCount`, `action` (`rename` or `merge`) and `itemState` (`planned`, `skipped`, `done` or `kept`). Items are ordered with the largest label first. `state` is `none` and `planHash` is `null` when the mailbox has no migration.
- The confirmation binds the hash of the plan the caller saw (it covers each label's id, old name and new name) and the ids to skip. `409`: the hash is wrong, stale or replayed, or the plan is not `pending`. `422`: the body has the wrong shape or a skipped id is not in the plan. Nothing is stored on an error. The same hash and skip set again returns the same `confirmationId`.
- The restore stores one request for the agent, which gives the renamed labels their old names by id; it does not undo a merge. `409`: no label was renamed yet. A repeat while a request is open returns the same `requestId`.
- `deleted` lists the labels the agent deleted within the retention period, newest first, read-only.

## Settings

`GET /api/settings` and `PUT /api/settings` carry the label cleanup numbers next to the schedule, in `values`: `waitingMinutes`, `protectionDays` and `retentionDays` (JSON integers). `GET` also returns `ranges`, with `min`, `max` and `default` for each of the three, so a client shows the limits without a copy of its own: waiting time 5 to 720 minutes (default 720), protection 1 to 30 days (default 7), retention 7 to 90 days (default 30). A value outside its range is a `422` problem and nothing is stored. The version check of the other settings applies as before. The names of the "Other" label and the archive label are part of the category list (`GET` and `PUT /api/categories`), see [Archive label](#archive-label).

## Other operations

The sign-in, settings, places and probe routes are listed in the [reference](reference.md).

## Versioning

There is no version in the path. The contract is checked against the OpenAPI document in CI; a change to a route changes `openapi.json`, and the web app is built against it.
