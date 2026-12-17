# Connector contract fixtures (M0)

Sanitized fixtures captured on 2026-12-17 from the live Nous Portal connector gateway
(`https://connector-gateway.nousresearch.com`) using the `eng` Hermes profile and Hermes's
`tools.connectors.gateway.client.ConnectorClient`. They are for offline unit tests and for the
contract described in `docs/connector-contract.md`.

## Shape convention

Except for `schemas.json` and `errors_gateway_exceptions.json`, every fixture is **wrapper-level**:
the top-level JSON value is the exact shape returned by
`ConnectorClient.execute([PlannedCall(...)])` after sanitization — a one-element array with an entry
having `data`, `error` and (on success) `files` / `data_use`.

* Success entry: `[0].data == {"successful": true, "data": <vendor payload>}` and `[0].error == null`.
  Most actions put the vendor payload at `[0].data.data`. `GOOGLECALENDAR_CREATE_EVENT` and
  `GOOGLECALENDAR_DELETE_EVENT` wrap it one level deeper at `[0].data.data.response_data`.
* Per-call failure entry: `[0].data == null` and `[0].error` is
  `{code, message, family, connector, hint, status, request_id, ...}` (plus `connect_url` and
  `connection_id` for `CONNECTION_REQUIRED`).
* `errors_gateway_exceptions.json` records exceptions raised by the client itself (no wrapper).
* `schemas.json` holds the gateway/portal metadata and the full verbatim schema for all 113 actions
  (63 Gmail, 50 Google Calendar), keyed by vendor slug.

## Sanitization

Strict sanitization was applied while preserving field names, types, nesting and representative
array lengths:

* All real email addresses were replaced with `example.com` placeholders, including example addresses inside
  the vendor schema descriptions in `schemas.json` (sanitized during the M5 audit). Calendar ids that were
  account emails or opaque calendar ids were replaced with `calendar-N@group.calendar.google.com`;
  the public US holiday calendar keeps its generic id.
* Subjects, snippets, previews, message bodies, calendar summaries/descriptions/locations,
  organizer/creator/attendee display names and header values are generic placeholders. Message
  bodies remain base64url-encoded in `payload.parts[].body.data` (the decoded text is a placeholder).
* Message, thread, event, calendar, request and connection ids are plausible fake ids
  (`1a2b3c4d5e6f7a8b`, `probe1a2b3c4d5e6f7g8h9j0`, `00000000-0000-4000-8000-...`,
  `ca_EXAMPLE_CONNECTION`). Etags, history ids, iCalUIDs, page/sync tokens and Meet links are fake.
* HTML/display links point at example paths (for example
  `https://www.google.com/calendar/event?eid=EXAMPLE_PROBE`), not real event links.
* `connect_url` in `error_connection_required.json` is a placeholder
  (`https://portal.nousresearch.com/connect/EXAMPLE_CONNECT_LINK`); a real one is a short-lived
  owner action link and must never be logged or committed.
* No tokens, cookies, credentials, authorization headers, signatures or local paths with secrets are
  present. The calendar probe event was created solely for M0 (`Proactive Hermes connector probe`),
  had no attendees/Meet, and was deleted immediately after read-back; its synthetic fields are kept
  as evidence of the safe recipe.

## Fixtures

| File | Captured from | What it shows |
|---|---|---|
| `gmail_labels.json` | `GMAIL_LIST_LABELS` with `{}` | 24 labels: 15 system labels (`INBOX`, `SENT`, `DRAFT`, `SPAM`, `TRASH`, `UNREAD`, `STARRED`, `IMPORTANT`, categories, `CHAT`, `YELLOW_STAR`) plus 9 sanitized user labels. Label keys: `id`, `name`, `type` (`system`/`user`), and where present `labelListVisibility`, `messageListVisibility`. Some system labels (`SENT`, `DRAFT`, `CHAT`, `UNREAD`) omit visibility keys. |
| `gmail_fetch_emails.json` | `GMAIL_FETCH_EMAILS` with `{"query":"in:inbox","max_results":2,"verbose":false,"include_payload":false}` | List shape: `messages[]` with `messageId`, `threadId`, `sender`, `to`, `subject`, `messageTimestamp` (RFC3339 UTC), `labelIds`, `preview{body,subject}`, `messageText` (empty in fast mode), `attachmentList`, `display_url`; `nextPageToken` and `resultSizeEstimate`. No `internalDate` or `payload.headers` in list mode. |
| `gmail_fetch_emails_ids_only.json` | `GMAIL_FETCH_EMAILS` with `{"query":"in:inbox","max_results":2,"ids_only":true}` | Fastest listing: messages contain only `display_url`, `messageId`, `threadId`, plus page metadata. |
| `gmail_message_by_id_metadata.json` | `GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID` with `{"message_id":"<id>","format":"metadata"}` | Single-message metadata: same core fields plus `payload.headers[]` (32 headers, `{name,value}` entries, including `From`/`To`/`Subject`/`Date`/etc.) and `payload.mimeType`; no body parts. `labelIds` still contains `UNREAD` after reading. |
| `gmail_message_by_id_full.json` | `GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID` with `{"message_id":"<id>","format":"full"}` | Full MIME structure: `messageText` (plain text extracted), `payload` with `body`, `filename`, `partId`, `mimeType`, `headers`, and `parts[]` (`text/plain`, `text/html` each with base64url `body.data` and `body.size`). |
| `gmail_thread_by_id.json` | `GMAIL_FETCH_MESSAGE_BY_THREAD_ID` with `{"thread_id":"<id>"}` | Thread shape: `threadId`, `historyId`, `display_url`, `messages[]` (full message objects including payload parts). Reading it did not change `UNREAD`. |
| `gmail_list_threads.json` | `GMAIL_LIST_THREADS` with `{"max_results":2}` | Thread list rows `{historyId, id, snippet}` with `nextPageToken`, `resultSizeEstimate`. |
| `gmail_profile.json` | `GMAIL_GET_PROFILE` | `{emailAddress, messagesTotal, threadsTotal, historyId, display_url}`. |
| `gmail_who_am_i.json` | `GMAIL_WHO_AM_I` | `{display_name, data:{email, hosted_domain, name, sub}}` identity fields. |
| `calendar_calendars_list.json` | `GOOGLECALENDAR_LIST_CALENDARS` | 8 calendars: primary (`user@example.com`) plus hidden/secondary calendars and the US holiday calendar. Keys include `id`, `summary`, `accessRole`, `timeZone`, `primary` (primary only), `selected`, `colorId`, `defaultReminders`, `conferenceProperties`, `notificationSettings`, `dataOwner`, `etag`, `display_url`, `next_sync_token`. |
| `calendar_current_user.json` | `GOOGLECALENDAR_GET_CURRENT_USER` | `{account_id, display_name, email, primary_calendar_id, time_zone}`. |
| `calendar_events_list.json` | `GOOGLECALENDAR_EVENTS_LIST` with `calendarId=primary`, `timeMin`/`timeMax`, `singleEvents=true`, `orderBy=startTime`, `maxResults=5` | Top-level `{kind, summary, timeZone, updated, accessRole, defaultReminders, description, etag, items, nextPageToken}`. Five event items show: timed and all-day `start`/`end` (`dateTime`+`timeZone` or `date`), `visibility`, `transparency`, `eventType`, `status`, `creator`, `organizer`, `attendees[]` (`email`, `responseStatus`, optional `self`), `conferenceData` (`conferenceId`, `conferenceSolution`, `createRequest`, `entryPoints`), `hangoutLink`, `reminders`, `recurringEventId`, `originalStartTime`, `htmlLink`, `iCalUID`, `etag`, `created`, `updated`, `sequence`, `kind`, and provider-added `display_url`. |
| `calendar_event_get_recurring.json` | `GOOGLECALENDAR_EVENTS_GET` on a recurring instance | Single event shape including `recurringEventId`, `originalStartTime`, `reminders{useDefault}`, `organizer`, `creator`, `display_url`; no `attendees`. |
| `calendar_create_event.json` | `GOOGLECALENDAR_CREATE_EVENT` with the safe recipe (see contract) | `response_data` holds the created event: `visibility: "private"`, `extendedProperties.private` marker, popup reminder override, `status: "confirmed"`; **no** `attendees`, **no** `hangoutLink`, **no** `conferenceData`. `composio_execution_message` and `warning` are null. |
| `calendar_event_get_probe.json` | `GOOGLECALENDAR_EVENTS_GET` on the created probe event | Read-back confirms the safe fields persisted: `visibility: "private"`, private extended properties, `reminders {useDefault:false, overrides:[{method:"popup", minutes:10}]}`, and absence of `attendees`/`hangoutLink`/`conferenceData`. `transparency` is omitted when left at the default. |
| `calendar_events_list_owned_filter.json` | `GOOGLECALENDAR_EVENTS_LIST` with `privateExtendedProperty: "proactive_hermes_owner=m0-probe"` | Filtered result containing exactly the one probe event, proving private extended-property filtering works through the connector. |
| `calendar_patch_event.json` | `GOOGLECALENDAR_PATCH_EVENT` (`calendar_id`, `event_id`, `description`, `send_updates: "none"`) | Patch response is the bare event object (no `response_data` wrapper); description changed, visibility/extended properties/reminders preserved, still no attendees/Meet. |
| `calendar_delete_event.json` | `GOOGLECALENDAR_DELETE_EVENT` with `send_updates: "none"` | `[0].data.data.response_data == {"status": "success"}`. |
| `calendar_event_get_after_delete.json` | `GOOGLECALENDAR_EVENTS_GET` on the deleted event id | The event still resolves with `status: "cancelled"` and `sequence: 1`; deletion through the connector is Google's cancel/delete semantics, not a 404. Treat `status == "cancelled"` as gone. |
| `error_connection_required.json` | `GMAIL`-style call on the disconnected `notion` connector (`NOTION_SEARCH_NOTION_PAGE`) | `data: null`, `error: {code:"CONNECTION_REQUIRED", message:"Connect this app to continue.", family:"product", connector:"notion", connect_url:"<placeholder>", connection_id:"<placeholder>", hint:"Ask the user to open the link, then retry the call.", status:409, request_id}`. |
| `error_invalid_arguments.json` | `GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID` with `{}` | `error.code == "INVALID_ARGUMENTS"`, `status: 422`, message names missing field `message_id`. |
| `error_tool_not_found.json` | `ConnectorClient.execute` with tool `LIST_LABELS` (short slug) instead of `GMAIL_LIST_LABELS` | `error.code == "TOOL_NOT_FOUND"`, `status: 404`, message `"This tool does not exist."`. Proves the gateway requires the full vendor slug. |
| `error_provider_error.json` | `GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID` with a nonexistent message id | `error.code == "PROVIDER_ERROR"`, `status: 502`, `family: "backend"`; `message` is a stringified vendor error JSON (`404 Requested entity was not found.`). |
| `errors_gateway_exceptions.json` | Client-level failures (constructed/observed): no gateway origin, no portal token, invalid bearer token, refused local port | Raised exception records with `type`, `code`, `status`, `message`, `request_id`: `GatewayUnavailable/NO_ORIGIN`, `GatewayAuthError/NO_TOKEN`, `GatewayAuthError/AUTH_ERROR` (401), `ToolGatewayError/TRANSPORT_ERROR`. |
| `schemas.json` | `ConnectorClient.schemas()` in batches of 25 + portal `/api/v1/connectors/{gmail,googlecalendar}/tools` | Full `connectors` metadata (`toolkitVersion`, per-tool `slug`, `name`, `description`, `facet`, `hints`, `categories`, `noAuth`, `deprecated`) and full gateway `schemas[slug]` (`connector`, `tool`, `description`, `input_schema`) for all 63 Gmail and 50 Google Calendar actions. No personal data. |

## Regenerating / verifying

Fixtures are static snapshots; no live calls are made by unit tests. Validate JSON with:

```bash
python3 - <<'PY'
import glob, json
for path in glob.glob("tests/fixtures/connectors/*.json"):
    json.load(open(path))
print("ok")
PY
```
