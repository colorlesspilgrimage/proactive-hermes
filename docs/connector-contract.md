# Connector contract — Gmail + Google Calendar via Nous Portal connectors (M0)

**Status:** M0 discovery spike complete. Captured 2026-12-17 from the live Nous Portal connector
gateway with the `eng` Hermes profile (`HERMES_HOME=/home/samh/.hermes/profiles/eng`), Hermes
install at `/home/samh/.hermes/hermes-agent`, Python 3.14.9, connector gateway
`https://connector-gateway.nousresearch.com`, portal `https://portal.nousresearch.com`.

**Fixtures:** all sanitized sample responses and the full verbatim schemas are in
`tests/fixtures/connectors/` (see its `README.md` for per-file capture details). The reproducible
read-only probe is `scripts/connector_probe.py`.

**Scope:** this document is the contract for the upcoming connector backend (`google.backend:
"connector"`). It records only observed behavior and explicit schema evidence; anything not
confirmed is flagged in "Unsupported / unconfirmed".

---

## 1. Proven call path

### Minimal working snippet

```python
import sys

sys.path.append("/home/samh/.hermes/hermes-agent")  # or str(phconf.agent_root())

from tools.connectors.gateway.client import ConnectorClient
from tools.connectors.gateway.merge import PlannedCall

client = ConnectorClient()
result = client.execute([
    PlannedCall(
        position=0,
        name="connectors__gmail__LIST_LABELS",  # model-facing name (logging/observability only)
        connector="gmail",
        tool="GMAIL_LIST_LABELS",               # MUST be the full vendor slug
        arguments={},
    )
])
# result == [{"data": {"successful": True, "data": {...vendor payload...}},
#             "error": None, "files": [], "data_use": ["no_training"]}]
```

Requirements verified: a plain `python3` process needs only (a) the Hermes install on `sys.path`
(derived from `phconf.agent_root()`), and (b) the **active profile's `HERMES_HOME`** so Hermes can
read the profile's Nous access token through its own managed-gateway auth path. The plugin does not
read/write `google_token.json`, OAuth client secrets or app passwords, and needs no plugin config to
make these calls.

### Tool slug rules

* `ConnectorClient.execute()` sends `PlannedCall.connector`, `PlannedCall.tool` and
  `PlannedCall.arguments` to the gateway. **`tool` must be the exact schema key from
  `client.schemas()` / the portal tool listing** (e.g. `GMAIL_LIST_LABELS`,
  `GOOGLECALENDAR_EVENTS_LIST`).
* Passing a short slug (`LIST_LABELS`) returns the per-call error `TOOL_NOT_FOUND` (HTTP 404,
  `"This tool does not exist."`) — see `error_tool_not_found.json`.
* Model-facing names exposed to agent turns are `connectors__<connector>__<slug-without-CONNECTOR_PREFIX>`,
  e.g. `connectors__gmail__GMAIL_FETCH_EMAILS` is composed/stripped by Hermes's `names.py`
  (`format_connector_name("gmail", "GMAIL_FETCH_EMAILS") == "connectors__gmail__FETCH_EMAILS"`).
  Hermes's bridge resolves those back with `vendor_slug_candidates(connector, tool) =
  (GMAIL_<TOOL>, <TOOL>)`, so the direct backend bridge should pass the full slug whenever it has
  the schema key.

### Result envelope

`ConnectorClient.execute()` returns one entry per `PlannedCall`, in request order:

* **Success** (observed): `{"data": {"successful": true, "data": <vendor payload>}, "error": null,
  "files": [...], "data_use": ["no_training"]}`. `files` was `[]` for all observed text/JSON calls.
  The vendor payload is normally `entry["data"]["data"]`.
  * `GOOGLECALENDAR_CREATE_EVENT` and `GOOGLECALENDAR_DELETE_EVENT` wrap the object one level deeper:
    `entry["data"]["data"]["response_data"]` (Create: event object; Delete:
    `{"status": "success"}`).
  * `GOOGLECALENDAR_PATCH_EVENT` returns the bare event object (no `response_data` wrapper).
  * `GOOGLECALENDAR_EVENTS_GET` returns the bare event object.
* **Per-call failure** (observed): `{"data": null, "error": {code, message, family, connector,
  hint, status, request_id, ...}}`; `CONNECTION_REQUIRED` adds `connect_url` and `connection_id`.
  These are result entries, **not** raised exceptions.
* **Client/transport failure** (raised): `GatewayUnavailable`, `GatewayAuthError`,
  `ToolGatewayError`, `RateLimited`, `IdempotencyConflict` (see §7).

`files` and `data_use` appeared on successful execute results in this gateway version; consumers
should tolerate them being absent. Note `data_use` was `["no_training"]` on Gmail/Calendar calls.

### Runtime limits and timeouts (from `tools/connectors/gateway/client.py`)

* Timeouts: schemas 10 s, search 30 s, execute 60 s, default 30 s; gateway `/v1/connectors/schemas`
  accepts **at most 50 tool slugs per request** (51 returned HTTP 400 `Invalid request body`; 45/50
  succeeded).
* `execute()` makes one HTTP single-call request **per PlannedCall sequentially** (not one batched
  HTTP request), carrying an idempotency key per dispatch. Retries: once on 502/503/504, and once
  on 429 only when `Retry-After` ≤ 10 s, under the same idempotency key. `connections` is never
  retried.
* `client.search()` accepted one query per request; a 13-query body was rejected with HTTP 400
  `Invalid request body`, exact cap not determined. The portal `/api/v1/connectors/{slug}/tools`
  endpoint (via `PortalConnectorClient().tools(slug)`) lists every tool for a connector and was
  used to build the complete inventory.

### Observed latency

Measured from standalone `python3` in the `eng` profile (wall-clock, includes TLS/network):

| Operation | Observed |
|---|---|
| `client.schemas([...])` | ~0.18 s |
| `client.search([...])` | 0.55–2.35 s per query (median ~1 s) |
| `GMAIL_LIST_LABELS` ×4 | 0.993, 0.777, 1.029, 0.732 s (median 0.885 s) |
| `GMAIL_FETCH_EMAILS` (ids_only, max_results=1) ×4 | 1.074, 1.179, 0.781, 0.975 s (median 1.025 s) |
| `GOOGLECALENDAR_EVENTS_LIST` (maxResults=1) ×4 | 1.045, 1.042, 1.102, 1.256 s (median 1.074 s) |
| `GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID` / thread get / patch / delete | 0.69–1.35 s |
| `GOOGLECALENDAR_CREATE_EVENT` (round-trip) | 1.17 s |
| `client.list_connectors()` (61 items) | ~1.2 s |

No 429/rate-limit responses were observed across ~50 calls at ~1 s spacing. Vendor descriptions
warn about Google `rateLimitExceeded` / `userRateLimitExceeded` for bulk calendar operations
(advise capping concurrency at 5–10 and exponential backoff); the gateway exposes
`PROVIDER_RATE_LIMITED` (429) and `PROVIDER_TIMEOUT` (504).

---

## 2. Complete action inventory

Discoveries: **63 Gmail** actions and **50 Google Calendar** actions. All 113 gateway schemas plus
portal metadata (`facet`, `hints`, `categories`, `noAuth`, `deprecated`, `toolkitVersion`) are in
`tests/fixtures/connectors/schemas.json`. The complete per-action table (facet, required fields,
parameters/defaults/enums) is in Appendix A. Key actions are detailed below.

### 2.1 Gmail

#### `GMAIL_FETCH_EMAILS` — list/search messages

Schema parameters (`required: []`):

| Parameter | Type | Default | Notes |
|---|---|---|---|
| `query` | string | omitted | Gmail advanced search syntax. Documented operators: `from:`, `to:`, `subject:`, `label:`, `has:`, `is:`, `in:`, `category:`, `after:YYYY/MM/DD`, `before:YYYY/MM/DD`, `AND`/`OR`/`NOT`, quoted phrases. `is:` for states (`is:unread`, `is:read`, `is:snoozed`, `is:starred`, `is:important`); `label:` only for user labels. `after:`/`before:` evaluate whole UTC calendar days and `before:` is exclusive. **`newer_than:` is not listed in the schema** (may work as pass-through Gmail syntax; not tested — treat as unconfirmed). `in:sent` is schema-supported via `in:`, not live-tested. |
| `user_id` | string | `"me"` | Email address or `me`; non-`me` requires domain-level delegation. |
| `verbose` | boolean | `true` | `false` uses optimized concurrent metadata fetch (~75% faster); only subject/sender/recipient/time/labels guaranteed; body/attachments require `verbose=true`. |
| `ids_only` | boolean | `false` | Only list API ids/thread ids (fastest). |
| `label_ids` | array[string] | omitted | AND logic; must be label **IDs** (system IDs or `Label_N`), not names. |
| `page_token` | string | omitted | Opaque token from previous `nextPageToken`; loop until absent. `resultSizeEstimate` is approximate. |
| `max_results` | integer | **`1`** | Min 1, max 500 per page. Default of 1 is a trap — set explicitly. |
| `include_payload` | boolean | `true` | `false` = metadata only; payload may still be null even when true. |
| `include_spam_trash` | boolean | `false` | Include SPAM/TRASH. |

Observed response (`verbose=false, include_payload=false, max_results=2`; fixture
`gmail_fetch_emails.json`):

```text
entry.data.data = {
  "messages": [{
    "attachmentList": [],
    "display_url": "https://mail.google.com/mail/u/0/#inbox/<messageId>",
    "labelIds": ["CATEGORY_PROMOTIONS", "UNREAD", "INBOX"],
    "messageId": "1a2b3c4d5e6f7a8b",
    "messageText": "",
    "messageTimestamp": "2026-12-17T18:40:15Z",
    "preview": {"body": "...", "subject": "..."},
    "sender": "Example Sender <sender@example.com>",
    "subject": "...",
    "threadId": "1a2b3c4d5e6f7a8b",
    "to": "user@example.com"
  }],
  "nextPageToken": "...",
  "resultSizeEstimate": 201
}
```

Findings:

* **No `internalDate` field.** Time is `messageTimestamp` (RFC3339 UTC, e.g.
  `2026-12-17T18:40:15Z`). For `after:`/`before:`/`newer_than` cursor semantics, use
  `messageTimestamp` (parse to UTC) or Gmail query operators.
* List mode returns `sender` (From string), `to` string (not a recipients array), `subject`,
  `labelIds` (IDs only, not label names), `threadId`, `messageId`, `preview` object
  `{body, subject}` (snippet is `preview.body`), `attachmentList`, `display_url`. No
  `payload.headers` array in list mode; `messageText` is empty unless detail/full fetch is done.
* `ids_only=true` returns only `display_url`, `messageId`, `threadId` per message
  (`gmail_fetch_emails_ids_only.json`).
* Pagination: `page_token` in / `nextPageToken` out; `resultSizeEstimate` approximate (do not use as
  stopping condition). Individual detail fetches returning 404/429/503 are skipped, so a page can
  contain fewer messages than the list result (schema description).
* Empty-result shape (no `messages` key vs empty list) was not tested — flag.

#### Message body retrieval

Two actions exist; both are read-only in testing:

* **`GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID`** — required `message_id`; `format` default `"full"`
  (`minimal` | `metadata` | `full` | `raw` examples); `user_id` default `me`.
  * `format="metadata"` (`gmail_message_by_id_metadata.json`): message core fields plus
    `payload: {headers: [{name, value}, ...], mimeType}` (32 headers observed, including
    `From`/`To`/`Subject`/`Date`), no body parts.
  * `format="full"` (`gmail_message_by_id_full.json`): `messageText` (extracted plain text),
    `payload: {body, filename, headers, mimeType, partId, parts[]}` where `parts[]` includes
    `text/plain` and `text/html`, each with `body.data` (base64url; replace `-`/`_` and pad before
    decoding) and `body.size`.
* **`GMAIL_FETCH_MESSAGE_BY_THREAD_ID`** — required `thread_id`; `page_token` default `""`;
  `user_id` default `me`. Returns `{threadId, historyId, display_url, messages: [<full message
  objects>]}` (`gmail_thread_by_id.json`). Message order is not guaranteed; use `messageTimestamp`
  and `labelIds` to filter drafts. Prefixed ids like `msg-f:`/`thread-f:` are auto-stripped; legacy
  web UI ids are not supported.
* **`GMAIL_LIST_THREADS`** — `query` default `""`, `verbose` default `false`, `max_results` default
  10 (max 500); rows `{historyId, id, snippet}` (`gmail_list_threads.json`).
* **Read-state safety: verified read-only.** Reading via `GMAIL_FETCH_EMAILS`,
  `GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID` (metadata and full), and
  `GMAIL_FETCH_MESSAGE_BY_THREAD_ID` left the message's `labelIds` unchanged, including `UNREAD`
  before and after. No `messages.modify` call is made by these actions.
* Also present: `GMAIL_GET_ATTACHMENT`, `GMAIL_GET_PROFILE` (`gmail_profile.json`),
  `GMAIL_WHO_AM_I` (`gmail_who_am_i.json`), `GMAIL_LIST_HISTORY`, `GMAIL_GET_PEOPLE`,
  `GMAIL_SEARCH_PEOPLE`; `GMAIL_LIST_MESSAGES` is marked DEPRECATED (use `GMAIL_FETCH_EMAILS`).

#### `GMAIL_LIST_LABELS`

Parameters: `user_id` default `me`; `include_details` default `false` (`true` adds
`messagesTotal`, `messagesUnread`, `threadsTotal`, `threadsUnread`; counts eventually consistent).
Response is unpaginated: `{display_url, labels: [{id, name, type, labelListVisibility?,
messageListVisibility?}]}`. Observed 24 labels: 15 system (`INBOX`, `SENT`, `DRAFT`, `SPAM`,
`TRASH`, `UNREAD`, `STARRED`, `IMPORTANT`, `CHAT`, `YELLOW_STAR`, plus six `CATEGORY_*`) and 9 user
labels with IDs like `Label_<number>`. `SENT`, `DRAFT`, `CHAT`, `UNREAD` omit visibility keys.
Use returned `id` values everywhere; labels cannot be referenced by display name.
Fixture: `gmail_labels.json`.

#### Send / draft / reply / label modification (schema-only; not executed live)

These mutating actions were deliberately **not** called live (safety rules); their schemas were
recorded verbatim in `schemas.json`. Important facts:

* **`GMAIL_SEND_EMAIL`** — schema `required: []` (gateway does not mark recipient required).
  Fields: `recipient_email` (also `to` alias per description), `extra_recipients` default `[]`,
  `cc`/`bcc` default `[]`, `subject`, `body`, `is_html` default `false`, `from_email`,
  `attachment` (file-uploadable descriptor `{s3key, mimetype, name}` or list),
  `include_signature` default `true`, `user_id` default `me`. Description: at least one of
  recipient/cc/bcc and either subject or body required. **No `thread_id` field** — for replies use
  `GMAIL_REPLY_TO_THREAD`.
* **`GMAIL_REPLY_TO_THREAD`** — required `thread_id`; fields `recipient_email`, `cc`, `bcc`
  (default `[]`), `message_body` default `""`, `is_html` default `false`, `timezone`,
  `extra_recipients` default `[]`, `attachment`, `include_signature` default `true`, `user_id`.
  Description: uses `Re:` subject and quotes latest delivered message; requires at least one
  recipient; ignores drafts.
* **`GMAIL_CREATE_EMAIL_DRAFT`** — schema `required: []`; same recipient/body/attachment fields
  plus `thread_id`, `timezone`, `subject`, `is_html`. Threading: when a requested thread cannot be
  fetched the draft is created without threading (a provided subject is used instead); with
  `thread_id`, leaving `subject` empty keeps the reply in-thread while setting a subject creates a
  **new** thread (per schema description).
* **`GMAIL_BATCH_MODIFY_MESSAGES`** — required `messageIds` (1–1000), `userId` default `me`,
  `addLabelIds`, `removeLabelIds`. IDs only (not display names); add and remove cannot overlap; at
  least one of add/remove required. Schema description: `SENT`, `DRAFT`, `CHAT` are immutable and
  cannot be added/removed; `DRAFT` cannot be removed (use `GMAIL_DELETE_DRAFT`); removing `UNREAD`
  marks read, removing `INBOX` archives. `INBOX`/`SPAM`/`TRASH` appear in schema examples for
  removal; no explicit restriction on them was documented, and actual vendor restrictions were
  **not live-tested** — flag for M2 tests.
* Single-message and thread helpers also exist: `GMAIL_ADD_LABEL_TO_EMAIL` (required `message_id`;
  `add_label_ids`/`remove_label_ids` default `[]`), `GMAIL_MODIFY_THREAD_LABELS` (required
  `thread_id`), `GMAIL_MOVE_TO_TRASH`/`GMAIL_UNTRASH_MESSAGE`/`GMAIL_MOVE_THREAD_TO_TRASH`
  (required ids), `GMAIL_DELETE_MESSAGE`/`GMAIL_BATCH_DELETE_MESSAGES` (destructive).

### 2.2 Google Calendar

#### `GOOGLECALENDAR_EVENTS_LIST` — list events

Schema parameters (`required: []`):

| Parameter | Type | Default | Notes |
|---|---|---|---|
| `calendarId` | string | `"primary"` | Empty string treated as primary; use `LIST_CALENDARS` for valid ids. |
| `timeMin` | string | omitted | Lower bound (exclusive) on event **end** time; RFC3339 with mandatory offset, e.g. `2026-12-17T00:00:00-06:00` or `Z`. UTC window can shift local dates (schema warning). Natural language not supported. |
| `timeMax` | string | omitted | Upper bound (exclusive) on event **start** time; RFC3339 with offset; must be > `timeMin`. |
| `singleEvents` | boolean | `false` | Expand recurring events into instances. |
| `orderBy` | string | omitted | `startTime` or `updated`. `startTime` requires `singleEvents`; action auto-sets `singleEvents=true`. |
| `maxResults` | integer | vendor default 250 | 1–2500 per page (schema description says default 250). |
| `pageToken` | string | omitted | Continue pagination; page `nextPageToken` present while more. |
| `syncToken` | string | omitted | Incremental sync after completed full sync; cannot combine with most filters (schema description truncated; verify before use). |
| `query` | string | omitted | Free-text search. |
| `showDeleted` | boolean | omitted | Include cancelled events. |
| `showHiddenInvitations` | boolean | omitted | Include hidden invitations. |
| `eventTypes` | array[string] | omitted | e.g. `default`, `focusTime`, `outOfOffice`, `workingLocation`, `birthday`. |
| `privateExtendedProperty` | string \| array[string] | omitted | `"propertyName=value"` constraints; matches private extended properties; repeat/array for AND. **Verified live.** |
| `sharedExtendedProperty` | string \| array[string] | omitted | Same for shared extended properties. |
| `timeZone`, `updatedMin`, `iCalUID`, `fields`, `maxAttendees`, `alwaysIncludeEmail` | — | omitted | See Appendix A / `schemas.json`. |

Observed response (`calendar_events_list.json`): top-level
`{kind, summary, timeZone, updated, accessRole, defaultReminders, description, etag, items,
nextPageToken}` (and `nextSyncToken` on filtered/full list). Each item can contain:

* `id`, `iCalUID`, `etag`, `kind` (`calendar#event`), `htmlLink`, `display_url` (provider-added),
  `created`, `updated`, `sequence`, `status` (`confirmed`/`tentative`/`cancelled`), `eventType`
* `summary`, `description`, `location`
* `start` / `end`: `{"dateTime": "2026-12-16T13:30:00-06:00", "timeZone": "America/Chicago"}` for
  timed events, or `{"date": "2026-12-18"}` for all-day events (`end.date` exclusive)
* `visibility` (`default`/`public`/`private`/`confidential`), `transparency`
  (`opaque`/`transparent`; omitted from response when default opaque in our probe)
* `creator`, `organizer` (objects with `email`, optional `displayName`, optional `self`)
* `attendees[]` (`email`, `responseStatus`, optional `displayName`, `self`, etc.)
* `conferenceData` (`conferenceId`, `conferenceSolution`, `createRequest`, `entryPoints`),
  `hangoutLink` (present when a Meet link exists)
* `reminders` (`{useDefault: true}` and/or `{useDefault: false, overrides: [{method, minutes}]}`)
* `extendedProperties` (`{private: {...}, shared: {...}}`) when set
* recurrence fields: `recurringEventId`, `originalStartTime` (on expanded instances)

Note: `transparency` is omitted when default; `sendUpdates` is never echoed in event responses.

#### Calendar get / update / patch / delete — all exist

The open question in the plan is resolved: **all required actions exist**.

| Action | Required | Key optional params | Observed behavior |
|---|---|---|---|
| `GOOGLECALENDAR_EVENTS_GET` | `event_id` | `calendar_id` (default `primary`), `time_zone`, `max_attendees` | Returns bare event object (`calendar_event_get_recurring.json`, `calendar_event_get_probe.json`). |
| `GOOGLECALENDAR_PATCH_EVENT` | `calendar_id`, `event_id` | `summary`, `description`, `start_time`, `end_time`, `timezone`, `location`, `status` (`confirmed`/`tentative`/`cancelled`), `visibility`, `transparency`, `attendees` (array of email **strings**, replaced wholesale; `[]` clears), `extended_properties` (`{private:{...}, shared:{...}}`), `reminders`, `recurrence`, `conference_data`, `send_updates` (`all`/`externalOnly`/`none`), `color_id`, `sequence`, `rsvp_response`, `attendees_omitted`, `guests_can_*`, `max_attendees`, `supports_attachments`, etc. | Partial update; returns bare event object, no `response_data` wrapper (`calendar_patch_event.json`). Preserved visibility/extendedProperties/reminders in probe. |
| `GOOGLECALENDAR_UPDATE_EVENT` | `start_datetime`, `event_id` | `end_datetime`, `event_duration_hour` (default 0), `event_duration_minutes` (default 30, max 59), `calendar_id` (default `primary`), `summary`, `description`, `location`, `timezone`, `attendees` (strings/objects), `visibility` (default `default`), `transparency` (default `opaque`), `send_updates`, `extended_properties`, `reminders`? (not listed — use patch for reminders/fields), `create_meeting_room` (default `true`), `recurrence`, `eventType`, `guestsCanModify`, etc. | Full replacement semantics; omitted fields can be cleared; existing conference data preserved by default. Not executed live. |
| `GOOGLECALENDAR_DELETE_EVENT` | `event_id` | `calendar_id` (default `primary`), `send_updates` (`all`/`externalOnly`/`none`), `send_notifications` boolean | Response `entry.data.data.response_data == {"status": "success"}` (`calendar_delete_event.json`). **Read-back still returns the event with `status: "cancelled"`** (`calendar_event_get_after_delete.json`); deletion is Google's cancel semantics. `EVENTS_LIST` with default `showDeleted=false` excludes it. Treat `cancelled` (or 404) as gone; do not require a 404. |

Related actions available: `GOOGLECALENDAR_FIND_EVENT`, `GOOGLECALENDAR_EVENTS_INSTANCES`,
`GOOGLECALENDAR_EVENTS_LIST_ALL_CALENDARS`, `GOOGLECALENDAR_BATCH_EVENTS` (up to 1000
create/patch/delete operations), `GOOGLECALENDAR_EVENTS_MOVE`, `GOOGLECALENDAR_QUICK_ADD`,
`GOOGLECALENDAR_LIST_CALENDARS` (`calendar_calendars_list.json`),
`GOOGLECALENDAR_GET_CALENDAR`, `GOOGLECALENDAR_CALENDAR_LIST_GET`,
`GOOGLECALENDAR_GET_CURRENT_USER` (`calendar_current_user.json`),
`GOOGLECALENDAR_GET_CURRENT_DATE_TIME`, `GOOGLECALENDAR_FREE_BUSY_QUERY`,
`GOOGLECALENDAR_FIND_FREE_SLOTS`, `GOOGLECALENDAR_CREATE_CALENDAR`,
`GOOGLECALENDAR_CLEAR_CALENDAR` (destructive), ACL/settings/channels actions (complete list in
Appendix A).

#### `GOOGLECALENDAR_CREATE_EVENT` — defaults and safe recipe

Schema `required: []`. Fields (28): `summary`, `description`, `location`, `start_datetime`,
`end_datetime`, `start_date`, `end_date`, `timezone`, `calendar_id` (default `primary`),
`event_duration_hour` (default 0), `event_duration_minutes` (default 30, max 59),
`attendees` (array of email strings **or** objects `{email, optional, displayName, comment,
additionalGuests, resource}`), `visibility` (enum default/public/private/confidential, default
`"default"`), `transparency` (enum opaque/transparent, default `"opaque"`), `eventType` (default
`"default"`), `reminders` (`{useDefault: bool required, overrides?: [{method: email|popup, minutes:
int >= 0}]}`, max 5 overrides), `recurrence` (array of RRULE strings), `extended_properties`
(`{private?: {string: string}, shared?: {string: string}}`), `send_updates` (enum
`all`/`externalOnly`/`none`), `create_meeting_room` (default **`true`**), `exclude_organizer`
(default **`false`**), `guestsCanModify`, `guestsCanInviteOthers`, `guestsCanSeeOtherGuests`,
`birthdayProperties`, `focusTimeProperties`, `outOfOfficeProperties`, `workingLocationProperties`.

**Unsafe gateway defaults (from schema description; not exercised live for safety):**
`send_updates` defaults to `"all"` (emails all attendees), the organizer is added as an attendee
unless `exclude_organizer=true`, and `create_meeting_room=true` creates a Google Meet link by
default for eligible event types. `visibility` defaults to `"default"`.

**Safe recipe (verified live; fixture `calendar_create_event.json` / read-back
`calendar_event_get_probe.json`):**

```json
{
  "calendar_id": "primary",
  "summary": "Proactive Hermes block title",
  "description": "optional note + human-visible marker",
  "start_datetime": "2026-12-17T20:00:00Z",
  "end_datetime": "2026-12-17T20:30:00Z",
  "visibility": "private",
  "transparency": "opaque",
  "send_updates": "none",
  "create_meeting_room": false,
  "exclude_organizer": true,
  "reminders": {
    "useDefault": false,
    "overrides": [{"method": "popup", "minutes": 10}]
  },
  "extended_properties": {
    "private": {
      "proactive_hermes_owner": "<profile/owner marker>",
      "proactive_hermes_key": "<block/alert key>"
    }
  }
}
```

* Omit `attendees` entirely (do not pass any emails). Omit `conferenceData`.
* Always pass `visibility`, `send_updates`, `create_meeting_room`, `exclude_organizer` explicitly on
  create (and on patch/update where the action has them: `PATCH_EVENT` has `send_updates` but no
  `create_meeting_room`; do not touch conference data).
* **Verified live:** response `response_data` and subsequent `EVENTS_GET` read-back showed
  `visibility: "private"`, `extendedProperties.private` intact, `reminders` exactly
  `{overrides:[{method:"popup", minutes:10}], useDefault:false}`, and **no** `attendees` key, **no**
  `hangoutLink`, **no** `conferenceData`. `creator`/`organizer` still identify the calendar owner
  with `self: true` (normal metadata, not an attendee; `exclude_organizer: true` keeps the organizer
  out of attendees). `send_updates: "none"` and no attendees mean no invitations/emails are sent.
* Notes: `transparency` was sent as `"opaque"` but the response omitted it (Google treats omitted as
  default opaque). `start_datetime`/`end_datetime` passed in `Z` came back as local-offset RFC3339
  with `timeZone: "UTC"` (`2026-12-17T14:00:00-06:00`); parse offsets when normalizing.
* `PATCH_EVENT` with `send_updates:"none"` preserved all safe fields; `DELETE_EVENT` with
  `send_updates:"none"` returned `{"status":"success"}` and read-back was `status:"cancelled"`.

#### Calendar ownership-marker conclusion

**Extended properties are supported and work end-to-end through the connector.**

* `CREATE_EVENT`, `PATCH_EVENT`, and `UPDATE_EVENT` accept
  `extended_properties: {"private": {...}, "shared": {...}}` (string→string maps).
* Events return `extendedProperties.private` / `shared` on get/list.
* `GOOGLECALENDAR_EVENTS_LIST` accepts `privateExtendedProperty` as a `"propertyName=value"` string
  or an array of such strings. **Verified live:** creating an event with
  `extended_properties.private.proactive_hermes_owner = "m0-probe"` and listing with
  `privateExtendedProperty: "proactive_hermes_owner=m0-probe"` returned exactly that one event
  (`calendar_events_list_owned_filter.json`).

**Recommendation:** use **private extended properties as the primary ownership marker** (e.g.
`proactive_hermes_owner`, `proactive_hermes_kind` (`block`/`alert`), `proactive_hermes_key`) plus a
local state ledger of created event ids/keys as defense-in-depth, and an optional human-visible
description marker. On cleanup: list with `privateExtendedProperty` for the owner key, then require
**both** (a) the returned event's `extendedProperties.private` matches the owner marker/key and
(b) the event id/key is in the local ledger before patching/deleting. Never delete or modify an
event without the marker; treat `status == "cancelled"` as already deleted. Do not rely on
description text alone now that extended properties are confirmed. Filtering also means the plugin
does not need to scan the whole calendar to find its own blocks.

---

## 3. Error taxonomy (exact shapes)

Client code: `tools/connectors/gateway/client.py`, `gateway/errors.py`, `gateway/wire.py`.
Fixtures: `error_connection_required.json`, `error_invalid_arguments.json`,
`error_tool_not_found.json`, `error_provider_error.json`, `errors_gateway_exceptions.json`.

### Per-call errors (result entry, not raised)

`entry == {"data": null, "error": {...}}`. Observed fields: `code`, `message`, `family`
(`"product"`/`"backend"`), `connector`, `hint`, `status` (HTTP status), `request_id`; optional
`connect_url`, `connection_id`, `details`.

| code | HTTP | family | Observed/known | Plugin interpretation |
|---|---|---|---|---|
| `CONNECTION_REQUIRED` | 409 | product | **observed** (`notion` disconnected): `message: "Connect this app to continue."`, `hint: "Ask the user to open the link, then retry the call."`, includes `connect_url` and `connection_id` | **Owner-actionable:** "reconnect Google connector" / show connect link. Do not log `connect_url` (short-lived action link). |
| `CONNECTION_EXPIRED` | 409 | product | defined in `wire.EXECUTE_ERROR_CODES`; not triggered (would disturb connected account) | Owner-actionable: "reconnect Google connector" (expired). |
| `NO_TOKEN` | 401 | — (raised) | **observed** `GatewayAuthError`: `"no portal access token available"` | Owner-actionable: Hermes profile not signed in / no Nous token. Fail closed. |
| `AUTH_ERROR` | 401 | — (raised/route) | **observed** invalid bearer: `GatewayAuthError`, message `"Unauthorized"` | Owner-actionable: sign in / reconnect profile's Nous Portal session. |
| `INVALID_ARGUMENTS` | 422 | product | **observed**: `"Invalid request data provided\n- Following fields are missing: {'message_id'}"` with `hint: "Check the tool's input schema and retry with corrected arguments."` | Plugin/desk defect: log, fix request; not owner wording. |
| `TOOL_NOT_FOUND` | 404 | product | **observed**: `"This tool does not exist."` (short slug) | Plugin defect / wrong slug. |
| `TOOL_NOT_ALLOWED` | 403 | product | defined in wire table | Connector policy entitlement; owner-actionable (portal policy/connection), fail closed. |
| `ALIAS_REQUIRED` / `ALIAS_UNKNOWN` | 422 | product | defined; may include `details: {kind:"account_choice", accounts:[...]}` | Multiple/unknown connector accounts; config issue (desk/owner setup). |
| `PROVIDER_ERROR` | 502 | backend | **observed** fake Gmail message id: `message` is a stringified vendor error JSON (`404 Requested entity was not found.`); `status: 502` | Backend/vendor fault. For get-one-message a vendor 404 can mean not found; otherwise desk/gateway fault — fail closed, do not return empty results. |
| `PROVIDER_RATE_LIMITED` | 429 | backend | defined in wire table | Backend throttled; retry with backoff honoring `retryAfterMs`/`Retry-After`; fail closed. |
| `PROVIDER_TIMEOUT` | 504 | backend | defined | Backend timeout; desk fault; retry later. |
| `POLICY_UNAVAILABLE` | 503 | backend | defined | Gateway policy lookup unavailable; desk fault. |
| `GATEWAY_ERROR` | 500 | backend | defined | Gateway fault; desk fault. |

### Raised client/transport exceptions

Observed in `errors_gateway_exceptions.json`:

| Exception | code | status | Message (observed) | Meaning |
|---|---|---|---|---|
| `GatewayUnavailable` | `NO_ORIGIN` | none | `no tool gateway origin resolves` | No connector gateway origin configured/resolvable → desk fault (fail closed). |
| `GatewayAuthError` | `NO_TOKEN` | 401 | `no portal access token available` | No portal bearer for this profile → owner sign-in/reconnect. |
| `GatewayAuthError` | `AUTH_ERROR` | 401 | `Unauthorized` | Gateway rejected bearer (expired/invalid) → owner reconnect/sign-in. |
| `ToolGatewayError` | `TRANSPORT_ERROR` | none | `transport failure: ... Connection refused ...` | Network/gateway unreachable; `retryable=True`; after one retry with same key → desk fault. |

Other route-level errors parsed by `parse_gateway_error()`: HTTP 401/403 → `GatewayAuthError`;
404 → `GatewayUnavailable` (note `query` missing route); 409 → `IdempotencyConflict`; 429 →
`RateLimited(retry_after)` (from `Retry-After` header or flat `{code,message,requestId,retryAfterMs}`
body); 5xx → `ToolGatewayError(retryable=True)`. Error envelope shapes tolerated:
`{error:{code,message}}`, `{error:"<code>"}`, flat `{code,message}`. A per-call failure returned as
a non-2xx single-call execute response is converted back into `{"data": null, "error": {...}}`
using `EXECUTE_ERROR_CODES` (or payload `family`).

### Wording policy for the plugin

* `CONNECTION_REQUIRED` / `CONNECTION_EXPIRED` → **"reconnect Google connector"** (owner action;
  optionally surface `connect_url`/`connection_id` once, never log it).
* `NO_TOKEN` / `AUTH_ERROR` → owner-actionable "sign in to Nous / reconnect the Google connector
  for this profile"; fail closed, never fall back to stale `google_token.json`.
* `INVALID_ARGUMENTS` / `TOOL_NOT_FOUND` / `TOOL_NOT_ALLOWED` / `ALIAS_*` → desk/plugin fault (log
  detail, fail closed, fix config/slug/arguments).
* `PROVIDER_ERROR`, `PROVIDER_RATE_LIMITED`, `PROVIDER_TIMEOUT`, `POLICY_UNAVAILABLE`,
  `GATEWAY_ERROR`, `NO_ORIGIN`, `TRANSPORT_ERROR` → **desk/gateway fault** ("connector gateway
  unavailable/failed"), fail closed; retry with backoff; never silently return empty mail/calendar.
  (Optionally treat an embedded vendor 404 on `GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID` as "message not
  found", not a gateway outage.)

---

## 4. Runtime and profile behavior

* **Standalone process:** verified from a plain `python3` process in the worktree, with
  `sys.path.append(str(phconf.agent_root()))` and `HERMES_HOME=/home/samh/.hermes/profiles/eng`.
  No plugin runtime, Hermes CLI, or Google credentials required; calls are direct HTTPS requests to
  `https://connector-gateway.nousresearch.com` authenticated by the profile's Nous bearer token
  obtained through Hermes's `managed_gateway_auth`/profile auth store.
* **Active profile (`eng`):** `client.list_connectors()` returned 61 connectors; `gmail` and
  `googlecalendar` are `connected: true`, `connectionStatus: "active"`, `enabled: true`. All
  observed calls succeeded.
* **Secondary profile (`design`, read-only):** with
  `HERMES_HOME=/home/samh/.hermes/profiles/design`, `list_connectors()` returned the same 61
  connectors with `gmail`/`googlecalendar` `connected: true`, `connectionStatus: "active"`, and
  `GMAIL_LIST_LABELS` succeeded (24 labels). No profile files were edited. `design` has no
  `auth.json` of its own (`auth.lock` only); Hermes resolves the shared root
  `/home/samh/.hermes/auth.json`, and connector connection state/accounts are tied to the Nous
  portal account/identity rather than local profile config. Profile-specific config/plugins differ,
  but connector availability matched. **Note:** Hermes auth code can refresh an expiring token
  through its normal auth path even on a read-only probe; the probe script only passes
  `HERMES_HOME` and makes read calls, never writes profile config/skills.
* **Local Hermes process:** a local Hermes `gateway run` process was running during the spike
  (active session); we did **not** stop it. The client code path reads the profile token and calls
  the remote connector gateway directly — it does not use the local gateway socket — but
  "local Hermes stopped" was not empirically tested. Recommend a disposable-profile check in M5.
* **Auth scope:** the plugin does not manage OAuth scopes; Google consent/scope is owned by the
  Nous Portal connector authorization. Observed access includes Gmail messages/threads/labels and
  Google Calendar primary + secondary calendars, events, free/busy, calendar list. `user_id="me"`
  targets the connected account; non-`me` delegated addresses require domain delegation.
* **Token lifetime:** Hermes reads the Nous access token fresh on every call (comments say access
  tokens expire within the hour; refresh happens through Hermes's auth store). No secrets are
  printed by the probe; `ConnectorClient` logs only route/status/code/request_id.

---

## 5. Unsupported / unconfirmed

Explicit flags for implementation and later milestones:

1. **`newer_than:` query operator** is not mentioned in the `GMAIL_FETCH_EMAILS` schema operator
   list; `after:`/`before:` (UTC whole-day, `before:` exclusive) are documented. Prefer epoch/date
   cursor from `messageTimestamp` or `after:`; test `newer_than`/`in:sent` if used.
2. **Gmail mutating actions** (`SEND_EMAIL`, `REPLY_TO_THREAD`, `CREATE_EMAIL_DRAFT`,
   `BATCH_MODIFY_MESSAGES`, `ADD_LABEL_TO_EMAIL`, `MODIFY_THREAD_LABELS`, trash/delete) were not
   executed live. Their schemas are recorded, but exact required-recipient enforcement, draft
   threading fallback, and label modification restrictions for `INBOX`/`SPAM`/`TRASH` need M2 tests
   (schema says `SENT`/`DRAFT`/`CHAT` immutable and `DRAFT` cannot be removed via batch modify).
3. **Empty-result shapes** for `GMAIL_FETCH_EMAILS` and `EVENTS_LIST` (whether keys are absent or
   empty arrays) were not captured.
4. **Calendar `DELETE_EVENT`** returned success and read-back showed `status:"cancelled"`; permanent
   purge/404 behavior was not tested. Treat cancelled as gone; do not assume HTTP 204 from the
   connector wrapper.
5. **Calendar `UPDATE_EVENT` / `CREATE_EVENT` reminders nuance**: `PATCH_EVENT` schema has
   `reminders`; `UPDATE_EVENT` schema list did not show a `reminders` field in our inspection — use
   `PATCH_EVENT` for reminder/description/ownership updates (verified). `CREATE_EVENT` has
   `exclude_organizer`; `UPDATE_EVENT` schema did not list it.
6. **Unsafe CREATE_EVENT defaults** (`send_updates:"all"`, organizer attendee, `create_meeting_room:
   true`) were not exercised live; they come from the gateway schema description. All creates must
   pass the safe recipe explicitly.
7. **Event transparency** was sent as `"opaque"` on create but omitted from the read-back; do not
   depend on it being echoed.
8. **File attachments**: `GET_ATTACHMENT` and the file-uploadable attachment descriptor
   (`{s3key, mimetype, name}` from the gateway storage stage flow) exist but were not exercised.
9. **Calendar notifications/channels, ACLs, settings, batch events, free/busy** are present in the
   inventory but not exercised beyond list/get-user/events.
10. **Local Hermes stopped** standalone test not run (see §4); schema batch cap >50 and search
    multi-query cap exact values not fully mapped (50 schemas known; 51 → 400).
11. **Gmail sender identity** (`GMAIL_WHO_AM_I`) returned `data` with `sub`/`name`
    (Sanitized fixture); whether `sub` is a stable Google subject id vs email is not relied upon.
12. **`send_notifications` vs `send_updates`** both exist on calendar delete/ACL actions; we used
    `send_updates:"none"` and verified delete succeeded, but did not compare notification behavior.

---

## Appendix A — Complete action inventory (113 actions)

Full verbatim `input_schema` for every action is in `tests/fixtures/connectors/schemas.json`.
Table columns: gateway facet, required fields, and all properties with defaults/enums.

### Gmail actions (63)

| Action slug | Facet | Required | Parameters (defaults/enums in parentheses) |
|---|---|---|---|
| `GMAIL_ADD_LABEL_TO_EMAIL` | write | `message_id` | user_id (default="me"), message_id (REQUIRED), add_label_ids (default=[]), remove_label_ids (default=[]) |
| `GMAIL_BATCH_DELETE_MESSAGES` | destructive | `messageIds` | userId (default="me"), messageIds (REQUIRED) |
| `GMAIL_BATCH_MODIFY_MESSAGES` | write | `messageIds` | userId (default="me"), messageIds (REQUIRED), addLabelIds, removeLabelIds |
| `GMAIL_CREATE_EMAIL_DRAFT` | write | — | cc (default=[]), bcc (default=[]), body, is_html (default=false), subject, user_id (default="me"), timezone, thread_id, attachment, recipient_email, extra_recipients (default=[]), include_signature (default=true) |
| `GMAIL_CREATE_FILTER` | write | `criteria`, `action` | action (REQUIRED), user_id (default="me"), criteria (REQUIRED) |
| `GMAIL_CREATE_LABEL` | write | `label_name` | user_id (default="me"), label_name (REQUIRED), text_color (enum=102 values), background_color (enum=102 values), label_list_visibility (default="labelShow"; enum=labelShow,labelShowIfUnread,labelHide), message_list_visibility (default="show"; enum=show,hide) |
| `GMAIL_DELETE_DRAFT` | destructive | `draft_id` | user_id (default="me"), draft_id (REQUIRED) |
| `GMAIL_DELETE_FILTER` | destructive | `filter_id` | user_id (default="me"), filter_id (REQUIRED) |
| `GMAIL_DELETE_LABEL` | destructive | `label_id` | user_id (default="me"), label_id (REQUIRED) |
| `GMAIL_DELETE_MESSAGE` | destructive | `message_id` | user_id (default="me"), message_id (REQUIRED) |
| `GMAIL_DELETE_THREAD` | destructive | `id` | id (REQUIRED), user_id (default="me") |
| `GMAIL_FETCH_EMAILS` | read | — | query, user_id (default="me"), verbose (default=true), ids_only (default=false), label_ids, page_token, max_results (default=1; 1..500), include_payload (default=true), include_spam_trash (default=false) |
| `GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID` | read | `message_id` | format (default="full"), user_id (default="me"), message_id (REQUIRED) |
| `GMAIL_FETCH_MESSAGE_BY_THREAD_ID` | read | `thread_id` | user_id (default="me"), thread_id (REQUIRED), page_token (default="") |
| `GMAIL_FORWARD_MESSAGE` | write | `message_id`, `recipients` | cc, bcc, user_id (default="me"), message_id (REQUIRED), recipients (REQUIRED), additional_text, include_signature (default=true) |
| `GMAIL_GET_ATTACHMENT` | read | `message_id`, `attachment_id`, `file_name` | user_id (default="me"), file_name (REQUIRED), message_id (REQUIRED), attachment_id (REQUIRED) |
| `GMAIL_GET_AUTO_FORWARDING` | read | — | user_id (default="me") |
| `GMAIL_GET_CONTACTS` | read | — | page_token (default=""), person_fields (default="emailAddresses,names,birthdays,genders"), resource_name (default="people/me"), include_other_contacts (default=true) |
| `GMAIL_GET_DRAFT` | read | `draft_id` | format (default="full"), user_id (default="me"), draft_id (REQUIRED) |
| `GMAIL_GET_FILTER` | read | `id` | id (REQUIRED), user_id (default="me") |
| `GMAIL_GET_LABEL` | read | `id` | id (REQUIRED), user_id (default="me") |
| `GMAIL_GET_LANGUAGE_SETTINGS` | read | — | user_id (default="me") |
| `GMAIL_GET_PEOPLE` | read | — | sources, page_size (default=10; 1..1000), page_token (default=""), sync_token (default=""), person_fields (default="emailAddresses,names,birthdays,genders"), resource_name (default="people/me"), other_contacts (default=false) |
| `GMAIL_GET_PROFILE` | read | — | user_id (default="me") |
| `GMAIL_GET_VACATION_SETTINGS` | read | — | user_id (default="me") |
| `GMAIL_IMPORT_MESSAGE` | write | `raw` | raw (REQUIRED), deleted, user_id (default="me"), never_mark_spam, internal_date_source (enum=receivedTime,dateHeader), process_for_calendar |
| `GMAIL_INSERT_MESSAGE` | write | `raw` | raw (REQUIRED), deleted, user_id (default="me"), internalDateSource (enum=receivedTime,dateHeader) |
| `GMAIL_LIST_CSE_IDENTITIES` | read | — | user_id (default="me"), page_size (1..), page_token |
| `GMAIL_LIST_CSE_KEYPAIRS` | read | — | user_id (default="me"), page_size (1..), page_token |
| `GMAIL_LIST_DRAFTS` | read | — | user_id (default="me"), verbose (default=false), page_token (default=""), max_results (default=1; 1..500) |
| `GMAIL_LIST_FILTERS` | read | — | user_id (default="me") |
| `GMAIL_LIST_FORWARDING_ADDRESSES` | read | — | user_id (default="me") |
| `GMAIL_LIST_HISTORY` | read | `start_history_id` | user_id (default="me"), label_id, page_token, max_results (default=100; 1..500), history_types, start_history_id (REQUIRED) |
| `GMAIL_LIST_LABELS` | read | — | user_id (default="me"), include_details (default=false) |
| `GMAIL_LIST_MESSAGES` | read | — | q, user_id (default="me"), label_ids, page_token, max_results (1..500), include_spam_trash |
| `GMAIL_LIST_SEND_AS` | read | — | user_id (default="me") |
| `GMAIL_LIST_SMIME_INFO` | read | `send_as_email` | user_id (default="me"), send_as_email (REQUIRED) |
| `GMAIL_LIST_THREADS` | read | — | query (default=""), user_id (default="me"), verbose (default=false), page_token (default=""), max_results (default=10; 1..500) |
| `GMAIL_MODIFY_THREAD_LABELS` | write | `thread_id` | user_id (default="me"), thread_id (REQUIRED), add_label_ids, remove_label_ids |
| `GMAIL_MOVE_THREAD_TO_TRASH` | destructive | `thread_id` | user_id (default="me"), thread_id (REQUIRED) |
| `GMAIL_MOVE_TO_TRASH` | destructive | `message_id` | user_id (default="me"), message_id (REQUIRED) |
| `GMAIL_PATCH_LABEL` | write | `userId`, `id` | id (REQUIRED), name, color, userId (REQUIRED), labelListVisibility (enum=labelShow,labelShowIfUnread,labelHide), messageListVisibility (enum=show,hide) |
| `GMAIL_PATCH_SEND_AS` | write | `send_as_email` | user_id (default="me"), smtp_msa, signature, is_default, display_name, send_as_email (REQUIRED), treat_as_alias, reply_to_address |
| `GMAIL_REMOVE_LABEL` | destructive | `label_id` | user_id (default="me"), label_id (REQUIRED) |
| `GMAIL_REPLY_TO_THREAD` | write | `thread_id` | cc (default=[]), bcc (default=[]), is_html (default=false), user_id (default="me"), timezone, thread_id (REQUIRED), attachment, message_body (default=""), recipient_email, extra_recipients (default=[]), include_signature (default=true) |
| `GMAIL_SEARCH_PEOPLE` | read | `query` | query (REQUIRED), page_size (default=10; 0..30), person_fields, other_contacts (default=true) |
| `GMAIL_SEND_DRAFT` | write | `draft_id` | user_id (default="me"), draft_id (REQUIRED) |
| `GMAIL_SEND_EMAIL` | write | — | cc (default=[]), bcc (default=[]), body, is_html (default=false), subject, user_id (default="me"), attachment, from_email, recipient_email, extra_recipients (default=[]), include_signature (default=true) |
| `GMAIL_SETTINGS_GET_IMAP` | read | — | user_id (default="me") |
| `GMAIL_SETTINGS_GET_POP` | read | — | user_id (default="me") |
| `GMAIL_SETTINGS_SEND_AS_GET` | read | `send_as_email` | user_id (default="me"), send_as_email (REQUIRED) |
| `GMAIL_STOP_WATCH` | destructive | — | user_id (default="me") |
| `GMAIL_UNTRASH_MESSAGE` | write | `message_id` | user_id (default="me"), message_id (REQUIRED) |
| `GMAIL_UNTRASH_THREAD` | write | `thread_id` | user_id (default="me"), thread_id (REQUIRED) |
| `GMAIL_UPDATE_CONTACT` | write | `resource_name`, `update_person_fields`, `person` | person (REQUIRED), sources, person_fields, resource_name (REQUIRED), update_person_fields (REQUIRED) |
| `GMAIL_UPDATE_DRAFT` | write | `draft_id` | cc (default=[]), bcc (default=[]), body, is_html (default=false), subject, user_id (default="me"), draft_id (REQUIRED), thread_id, attachment, recipient_email, extra_recipients (default=[]), include_signature (default=true) |
| `GMAIL_UPDATE_IMAP_SETTINGS` | write | — | enabled, user_id (default="me"), autoExpunge, maxFolderSize, expungeBehavior (enum=expungeBehaviorUnspecified,archive,trash,deleteForever) |
| `GMAIL_UPDATE_LABEL` | write | `id` | id (REQUIRED), name, color, userId (default="me"), labelListVisibility (enum=labelShow,labelShowIfUnread,labelHide), messageListVisibility (enum=show,hide) |
| `GMAIL_UPDATE_LANGUAGE_SETTINGS` | write | `display_language` | user_id (default="me"), display_language (REQUIRED) |
| `GMAIL_UPDATE_POP_SETTINGS` | write | — | user_id (default="me"), disposition (enum=dispositionUnspecified,leaveInInbox,archive,trash,markRead), access_window (enum=accessWindowUnspecified,disabled,fromNowOn,allMail) |
| `GMAIL_UPDATE_SEND_AS` | write | `send_as_email` | user_id (default="me"), smtp_msa, signature, is_default, display_name, send_as_email (REQUIRED), treat_as_alias, reply_to_address |
| `GMAIL_UPDATE_VACATION_SETTINGS` | write | — | userId (default="me"), endTime, startTime, enableAutoReply, responseSubject, responseBodyHtml, restrictToDomain, restrictToContacts, responseBodyPlainText |
| `GMAIL_WHO_AM_I` | read | — | — |

### Google Calendar actions (50)

| Action slug | Facet | Required | Parameters (defaults/enums in parentheses) |
|---|---|---|---|
| `GOOGLECALENDAR_ACL_DELETE` | write | `calendar_id`, `rule_id` | rule_id (REQUIRED), calendar_id (REQUIRED) |
| `GOOGLECALENDAR_ACL_GET` | read | `calendar_id`, `rule_id` | rule_id (REQUIRED), calendar_id (REQUIRED) |
| `GOOGLECALENDAR_ACL_INSERT` | write | `calendar_id`, `role`, `scope` | role (REQUIRED; enum=none,freeBusyReader,reader,writer,owner), scope (REQUIRED), calendar_id (REQUIRED), send_notifications |
| `GOOGLECALENDAR_ACL_LIST` | read | `calendarId` | pageToken, syncToken, calendarId (REQUIRED), maxResults, showDeleted |
| `GOOGLECALENDAR_ACL_PATCH` | write | `calendar_id`, `rule_id` | role, scope, rule_id (REQUIRED), calendar_id (REQUIRED), send_notifications |
| `GOOGLECALENDAR_ACL_UPDATE` | write | `calendar_id`, `rule_id`, `role` | role (REQUIRED), rule_id (REQUIRED), calendar_id (REQUIRED), send_notifications (default=true) |
| `GOOGLECALENDAR_ACL_WATCH` | write | `calendarId`, `id`, `address` | id (REQUIRED), type (default="web_hook"), token, params, address (REQUIRED), calendarId (REQUIRED) |
| `GOOGLECALENDAR_BATCH_EVENTS` | destructive | `operations` | fail_fast (default=false), operations (REQUIRED) |
| `GOOGLECALENDAR_CALENDARS_DELETE` | destructive | `calendar_id` | calendar_id (REQUIRED) |
| `GOOGLECALENDAR_CALENDARS_UPDATE` | write | `calendarId`, `summary` | summary (REQUIRED), location, timeZone, calendarId (REQUIRED), description |
| `GOOGLECALENDAR_CALENDAR_LIST_DELETE` | write | `calendar_id` | calendar_id (REQUIRED) |
| `GOOGLECALENDAR_CALENDAR_LIST_GET` | read | `calendarId` | calendarId (REQUIRED) |
| `GOOGLECALENDAR_CALENDAR_LIST_INSERT` | write | `id` | id (REQUIRED), hidden, colorId, selected, backgroundColor, foregroundColor, summaryOverride, color_rgb_format, defaultReminders, notificationSettings |
| `GOOGLECALENDAR_CALENDAR_LIST_PATCH` | write | `calendar_id` | hidden, colorId, selected, calendar_id (REQUIRED), colorRgbFormat, backgroundColor, foregroundColor, summaryOverride, defaultReminders, notificationSettings |
| `GOOGLECALENDAR_CALENDAR_LIST_UPDATE` | write | `calendar_id` | hidden, colorId, selected, calendar_id (REQUIRED), colorRgbFormat, backgroundColor, foregroundColor, summaryOverride, defaultReminders, notificationSettings |
| `GOOGLECALENDAR_CALENDAR_LIST_WATCH` | write | `id`, `type`, `address` | id (REQUIRED), type (REQUIRED), token, params, address (REQUIRED), expiration |
| `GOOGLECALENDAR_CHANNELS_STOP` | destructive | `id`, `resourceId` | id (REQUIRED), token, resourceId (REQUIRED) |
| `GOOGLECALENDAR_CLEAR_CALENDAR` | destructive | `calendar_id` | calendar_id (REQUIRED) |
| `GOOGLECALENDAR_COLORS_GET` | read | — | — |
| `GOOGLECALENDAR_CREATE_CALENDAR` | write | `summary` | summary (REQUIRED), location, timezone, description |
| `GOOGLECALENDAR_CREATE_EVENT` | write | — | summary, end_date, location, timezone, attendees, eventType (default="default"; enum=birthday,default,focusTime,outOfOffice,workingLocation), reminders, recurrence, start_date, visibility (default="default"; enum=default,public,private,confidential), calendar_id (default="primary"), description, end_datetime, send_updates (enum=all,externalOnly,none), transparency (default="opaque"; enum=opaque,transparent), start_datetime, guestsCanModify, exclude_organizer (default=false), birthdayProperties, create_meeting_room (default=true), event_duration_hour (default=0; 0..), extended_properties, focusTimeProperties, guestsCanInviteOthers, outOfOfficeProperties, event_duration_minutes (default=30; 0..59), guestsCanSeeOtherGuests, workingLocationProperties |
| `GOOGLECALENDAR_DELETE_EVENT` | destructive | `event_id` | event_id (REQUIRED), calendar_id (default="primary"), send_updates (enum=all,externalOnly,none), send_notifications |
| `GOOGLECALENDAR_DUPLICATE_CALENDAR` | write | `summary` | summary (REQUIRED) |
| `GOOGLECALENDAR_EVENTS_GET` | read | `event_id` | event_id (REQUIRED), time_zone, calendar_id (default="primary"), max_attendees (1..) |
| `GOOGLECALENDAR_EVENTS_IMPORT` | write | `iCalUID`, `start`, `end` | end (REQUIRED), start (REQUIRED), source, status, colorId, iCalUID (REQUIRED), summary, location, sequence, attendees, reminders, recurrence, visibility, attachments, calendar_id (default="primary"), description, transparency, guestsCanModify, extendedProperties, supportsAttachments, conferenceDataVersion, guestsCanInviteOthers, guestsCanSeeOtherGuests |
| `GOOGLECALENDAR_EVENTS_INSTANCES` | read | `calendarId`, `eventId` | eventId (REQUIRED), timeMax, timeMin, timeZone, pageToken, calendarId (REQUIRED), maxResults (1..2500), showDeleted, maxAttendees, originalStart |
| `GOOGLECALENDAR_EVENTS_LIST` | read | — | query, fields, iCalUID, orderBy (enum=startTime,updated), timeMax, timeMin, timeZone, pageToken, syncToken, calendarId (default="primary"), eventTypes, maxResults (1..2500), updatedMin, showDeleted, maxAttendees (1..), singleEvents, alwaysIncludeEmail, showHiddenInvitations, sharedExtendedProperty, privateExtendedProperty |
| `GOOGLECALENDAR_EVENTS_LIST_ALL_CALENDARS` | read | `time_min`, `time_max` | q, time_max (REQUIRED), time_min (REQUIRED), event_types, calendar_ids, show_deleted (default=false), single_events (default=true), response_detail (default="minimal"; enum=minimal,full), max_results_per_calendar |
| `GOOGLECALENDAR_EVENTS_MOVE` | write | `calendar_id`, `event_id`, `destination` | event_id (REQUIRED), calendar_id (REQUIRED), destination (REQUIRED), send_updates (enum=all,externalOnly,none) |
| `GOOGLECALENDAR_EVENTS_WATCH` | write | `calendarId`, `id`, `address` | id (REQUIRED), type (default="web_hook"), token, params, address (REQUIRED), payload, calendarId (REQUIRED) |
| `GOOGLECALENDAR_FIND_EVENT` | read | — | query, order_by, time_max, time_min, page_token, calendar_id (default="primary"), event_types, max_results (default=10), updated_min, show_deleted, single_events (default=true) |
| `GOOGLECALENDAR_FIND_FREE_SLOTS` | read | — | items (default=["primary"]), time_max, time_min, timezone (default="UTC"), group_expansion_max (default=100; 1..100), calendar_expansion_max (default=50; 1..50) |
| `GOOGLECALENDAR_FREE_BUSY_QUERY` | read | `timeMin`, `timeMax`, `items` | items (REQUIRED), timeMax (REQUIRED), timeMin (REQUIRED), timeZone, groupExpansionMax, calendarExpansionMax |
| `GOOGLECALENDAR_GET_CALENDAR` | read | — | calendar_id (default="primary") |
| `GOOGLECALENDAR_GET_CALENDAR_PROFILE` | read | — | — |
| `GOOGLECALENDAR_GET_CURRENT_DATE_TIME` | read | — | timezone (default=0) |
| `GOOGLECALENDAR_GET_CURRENT_USER` | read | — | — |
| `GOOGLECALENDAR_LIST_BUILDINGS` | read | — | customer (default="my_customer"), pageToken, maxResults (default=25; 1..) |
| `GOOGLECALENDAR_LIST_CALENDARS` | read | — | page_token, sync_token, max_results (default=100; 1..250), show_hidden (default=false), show_deleted (default=false), min_access_role (enum=freeBusyReader,reader,writerWithoutPrivateAccess,writer,owner) |
| `GOOGLECALENDAR_LIST_CALENDAR_RESOURCES` | read | — | query, orderBy, customer (default="my_customer"), pageToken, maxResults (default=25; 1..500) |
| `GOOGLECALENDAR_LIST_SETTINGS` | read | — | pageToken, maxResults (1..) |
| `GOOGLECALENDAR_PATCH_CALENDAR` | write | `calendar_id` | summary, location, timezone, calendar_id (REQUIRED), description |
| `GOOGLECALENDAR_PATCH_EVENT` | write | `calendar_id`, `event_id` | source, status (enum=confirmed,tentative,cancelled), summary, color_id, end_time, event_id (REQUIRED), location, sequence (0..), timezone, attendees, reminders, recurrence, start_time, visibility (enum=default,public,private,confidential), attachments, calendar_id (REQUIRED), description, send_updates (enum=all,externalOnly,none), transparency (enum=opaque,transparent), max_attendees, rsvp_response (enum=needsAction,declined,tentative,accepted), conference_data, attendees_omitted, guests_can_modify, anyone_can_add_self, extended_properties, supports_attachments, focus_time_properties, conference_data_version (0..1), guests_can_invite_others, out_of_office_properties, guests_can_see_other_guests, working_location_properties |
| `GOOGLECALENDAR_QUICK_ADD` | write | `text` | text (REQUIRED), calendar_id (default="primary"), send_updates (default="none"; enum=all,externalOnly,none) |
| `GOOGLECALENDAR_REMOVE_ATTENDEE` | write | `event_id`, `attendee_email` | event_id (REQUIRED), calendar_id (default="primary"), attendee_email (REQUIRED) |
| `GOOGLECALENDAR_SETTINGS_GET` | read | `setting` | setting (REQUIRED) |
| `GOOGLECALENDAR_SETTINGS_LIST` | read | — | pageToken, syncToken, maxResults (1..250) |
| `GOOGLECALENDAR_SETTINGS_WATCH` | write | `id`, `type`, `address` | id (REQUIRED), type (REQUIRED), token, params, address (REQUIRED), expiration |
| `GOOGLECALENDAR_SYNC_EVENTS` | read | — | page_token, sync_token, calendar_id (default="primary"), event_types, max_results, single_events |
| `GOOGLECALENDAR_UPDATE_EVENT` | write | `start_datetime`, `event_id` | summary, event_id (REQUIRED), location, timezone, attendees, eventType (default="default"; enum=birthday,default,focusTime,outOfOffice,workingLocation), recurrence, visibility (default="default"; enum=default,public,private,confidential), calendar_id (default="primary"), description, end_datetime, send_updates (enum=all,externalOnly,none), transparency (default="opaque"; enum=opaque,transparent), start_datetime (REQUIRED), guestsCanModify, birthdayProperties, create_meeting_room (default=true), event_duration_hour (default=0; 0..), extended_properties, focusTimeProperties, guestsCanInviteOthers, outOfOfficeProperties, event_duration_minutes (default=30; 0..59), guestsCanSeeOtherGuests, workingLocationProperties |

## Appendix B — Probe script

`scripts/connector_probe.py` is a read-only proof (schemas summary + sanitized `LIST_LABELS` and
`EVENTS_LIST` summaries). It never sends mail, creates drafts, modifies labels/messages, or writes
calendar events. Example:

```bash
HERMES_HOME=/home/samh/.hermes/profiles/eng python3 scripts/connector_probe.py
# optional read-only secondary profile:
python3 scripts/connector_probe.py --profile design
```

Use it as a live smoke check after a connector reconnect; unit tests should use the fixtures, not
the network.

---

## M5 verification notes

Verified in M5 with a disposable profile (`HERMES_HOME=/home/samh/.hermes/profiles/zz-connector-smoke`,
no `auth.json` so Hermes used the shared root identity; profile removed after the run). Only read calls and
one throwaway secondary calendar were used.

* **Confirmed via shared auth in a disposable profile:** `GMAIL_LIST_LABELS` (24 labels: 15 system, 9
  user), `GMAIL_FETCH_EMAILS` with `in:inbox after:YYYY/MM/DD` (read-only, no label/flag changes),
  `GOOGLECALENDAR_LIST_CALENDARS` (response array key is `calendars`), `GOOGLECALENDAR_EVENTS_LIST`,
  `GOOGLECALENDAR_EVENTS_GET`, `GOOGLECALENDAR_CREATE_EVENT`, `GOOGLECALENDAR_DELETE_EVENT`,
  `GOOGLECALENDAR_CREATE_CALENDAR` and `GOOGLECALENDAR_CALENDARS_DELETE`.
* **Safe recipe read-back confirmed live:** a block created through `ea_calendar_block.py` read back with
  `visibility: private`, popup reminder override, no `attendees`, no `hangoutLink`, no `conferenceData`, and
  the private extended-property markers (`proactive_hermes_key`, `created_by=proactive-hermes`). Delete
  returned success and read-back showed `status: cancelled`; `mine` returned no block afterwards. The
  throwaway secondary calendar was deleted and disappeared from `LIST_CALENDARS`.
* **Disposable-profile checks:** `ea_mail_gate.py` exit 0 with one JSON line, cursor written with
  `accounts.gmail.last_seen`, `folders.INBOX.seen_ids`/`floor_ts` and `checked_at`; a second run woke
  nothing and kept one `recent` entry. `cli.py setup --dry-run --preset juan --answers ...` exit 0 (config
  `google.backend: connector`, `mail.gmail_api: true`); `cli.py status` exit 0; `runtime/ph_doctor.py`
  exit 0 with `checks.mail = {ok: true, note: "Google connector"}` (gateway/bot_chat/say_job/mobile/
  decisions/runtime are false in a disposable profile without cron/gateway state, as expected).
* **Not exercised live:** Gmail mutating actions, calendar `UPDATE_EVENT`/attachments/free-busy/ACL/
  channels/batch, permanent event purge (cancel semantics only), and mail sent-check query `in:sent` are
  covered by offline tests against the fixtures, not live. `gcal_full.py` normalizes attendees/organizer/
  links and omits `visibility`/`reminders`; the M5 smoke verified those via a raw connector `EVENTS_GET`
  read-back.
* **Audit:** no Google credential files (`google_token.json`, client secrets, credentials) or mail app
  passwords are read in connector mode; vendor example email addresses inside `schemas.json` schema
  descriptions were sanitized to `example.com` placeholders during the M5 audit.
