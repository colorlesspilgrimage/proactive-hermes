# Proactive Hermes — connector backend fork plan

**Fork:** `colorlesspilgrimage/proactive-hermes`
**Upstream:** `jjdmev2/proactive-hermes`
**Pinned upstream base:** `8b9cf5514ab7bfa85be6e8db0b13ab753c00af27`
**Status:** implemented on `feat/connector-backend` (M0–M5 complete; not merged to `main` yet). Local Hermes install has `proactive-hermes` disabled while this is developed.

## Goal

Run Proactive Hermes's Google integration (Gmail + Google Calendar) through **Hermes's hosted Nous Portal connectors** instead of the `google-workspace` skill's own OAuth token.

That removes the Google Cloud project, OAuth consent flow, and app-password setup, and works with Google Advanced Protection enabled because the existing Nous connector authorization is already approved for the account.

## Non-goals

- Do not reimplement or store Google OAuth credentials in the plugin.
- Do not change the approval/authority model, phone bridge, Slack, or Linear code.
- Do not remove the existing `google-workspace` / `himalaya` backends; keep them working so the fork remains mergeable with upstream.
- Instant mail push (IMAP IDLE via app passwords) is out of scope for the connector backend. Mail checking stays at the normal 15-minute radar cadence.

## What is verified today

- The Hermes Nous connectors are connected for `gmail` and `googlecalendar`, and the existing bots already use them successfully.
- Hosted connector tools are exposed to agent turns as:
  - `connectors__gmail__FETCH_EMAILS`
  - `connectors__gmail__FETCH_MESSAGE_BY_THREAD_ID`
  - `connectors__gmail__LIST_LABELS`
  - `connectors__gmail__CREATE_EMAIL_DRAFT`
  - `connectors__gmail__SEND_EMAIL`
  - `connectors__gmail__BATCH_MODIFY_MESSAGES`
  - `connectors__googlecalendar__EVENTS_LIST`
  - `connectors__googlecalendar__CREATE_EVENT`
- Other Gmail/Calendar actions may exist in the live connector schemas; verify during the M0 spike. Calendar delete/update/get actions and extended-property support are **not yet confirmed**.
- Hermes's connector client lives in `hermes-agent/tools/connectors/gateway/client.py` (`ConnectorClient`), with dispatch helpers in `tools/connectors/dispatch.py`.
- The plugin runtime scripts run as standalone `python3` processes from cron/agent jobs. `phconf.agent_root()` already locates the Hermes install so scripts can import Hermes modules; this is how the connector bridge should find the client.

## Current Google touchpoints in upstream

| File | Current behavior | Change needed |
|---|---|---|
| `runtime/phconf.py` `google_api()` | Returns path to `skills/productivity/google-workspace/scripts/google_api.py`; many call sites assume it exists. | Add backend selection; in connector mode return the connector adapter/CLI, not the skill path. |
| `runtime/ea_mail_gate.py` | **Only scans `mail.himalaya_accounts`** via `himalaya envelope list`. There is currently no Gmail API envelope source in the mail radar pre-gate. | Add a Gmail-connector source (headers, cursor, pagination, noise/triage handling) so mail radar can wake on new Gmail without himalaya. |
| `runtime/radar_context.py` | Sent-check and "already replied" enrichment only use `himalaya` Sent folders. | Add connector Gmail sent-check (search `in:sent`/labels) for connector accounts. |
| `runtime/ea_lookahead.py` | `_google()` shells out to `google_api.py calendar list` and `gmail search`; personal mail optionally via himalaya. | Route `_google()` through backend; normalize connector responses; preserve `gmail:<account>:<id>` source IDs. |
| `runtime/ea_resolve.py` `search_gmail()` | Shells out to `google_api.py gmail search`; expects `labels` list to detect `SENT` messages. | Route through backend; verify connector gives label IDs/names; adapt sent detection if needed. |
| `runtime/ea_calendar_block.py` | Imports `google_api.build_service("calendar", "v3")` and uses raw Google API `events().list/insert/patch/get/delete`, `privateExtendedProperty`, reminders, organizer. | Replace with backend methods; decide ownership-tag mechanism if connector cannot set/filter private extended properties. |
| `runtime/gcal_full.py` | Imports `google_api` directly to read full events with attendees/organizer/links. | Add `calendar_events_full()` backend method; map connector event fields. |
| `runtime/ea_health.py` `check_google()` | Runs `ea_calendar_block.py mine` and reports "reconnect Google" on auth errors. | Keep functionality; map connector failures to "reconnect Google connector" wording; add connector checks. |
| `runtime/ph_doctor.py` | `mail` check is `phconf.google_api().exists()`. | In connector mode check that `gmail`/`googlecalendar` connectors are connected (or gateway is reachable and connector tools are present). |
| `cli.py` setup | `mail.gmail_api` detection checks `phconf.google_api().exists()`. | Detect connected Google connector instead; ask connector vs skill backend. |
| `jobs.py` `tools()` | Agent prompts tell the model to run `python3 …/google_api.py gmail search …` / `calendar list …`; include `gcal_full.py`. | In connector mode point prompts at connector tools directly, or at the drop-in connector CLI. Update `MAIL_TOOLS`/`CALENDAR_TOOLS` strings. |
| `presets/juan.json` | `mail.gmail_api: true`. | Keep semantic "Google connected"; add explicit `google.backend: "connector"` in fork preset or setup. |
| `runtime/mail_idle.py` | IMAP IDLE push uses app-password mailbox slots; doctor reports "Gmail API" row. | Leave push out of connector mode; rename/annotate the connector row ("Google connector — 15 min checks"). |
| `runtime/ph_jobs.py` | `has_calendar()` / `enabled()` keys off `mail.gmail_api` / `calendar.enabled`. | Ensure connector mode sets the same flags so job gating still works. |

## Proposed architecture

### 1. Backend abstraction

Add `runtime/google_backend.py` with a small provider interface, used by all runtime scripts:

- `gmail_search(query, max_results) -> list[dict]`
- `gmail_get(message_id) -> dict` (headers/body/snippet as needed by prompts and lookahead)
- `gmail_labels() -> list[dict]`
- `gmail_send(...)`, `gmail_reply(...)`, `gmail_draft(...)`, `gmail_modify_labels(...)` as needed by agent-facing commands
- `calendar_list(calendar_id, start, end, max_results) -> list[dict]`
- `calendar_get(calendar_id, event_id) -> dict`
- `calendar_create(calendar_id, body) -> dict`
- `calendar_patch(calendar_id, event_id, body) -> dict`
- `calendar_delete(calendar_id, event_id) -> dict`
- `calendar_events_full(calendar_id, start, end, max_results) -> list[dict]` (attendees, organizer, links)

Providers:

1. **`skill`** — existing `google-workspace` behavior (`google_api.py` CLI + raw service for calendar blocks). Default on upstream; must keep passing all existing tests.
2. **`connector`** — new Nous Portal connector implementation.

Config:

```yaml
google:
  backend: connector   # or "skill"
```

Keep `mail.gmail_api` as the "Gmail connected" feature gate for compatibility; add `mail.google_backend`/`google.backend` as the transport selector during setup. Default in the fork preset: `connector`.

### 2. Connector bridge

Add `runtime/connector_bridge.py` that invokes hosted connector actions using Hermes's own connector client:

- Ensure Hermes's agent root is importable (`phconf.agent_root()`), following the existing pattern in `desk_say.py`.
- Use the profile's Hermes auth/scope, not credentials owned by the plugin. **Never read or write `google_token.json`, OAuth client secrets, or app passwords in connector mode.**
- Call the connector client (spike first: confirm the smallest stable call path between `tools.connectors.dispatch.dispatch_connector_call`, `tools.connectors.gateway.client.ConnectorClient`, or a small local bridge helper; avoid depending on private internals if a stable Hermes CLI hook can be added).
- Normalize connector responses (`response_data` wrappers, field names, date formats, label IDs vs names) into the shapes the existing runtime expects.
- Fail closed with clear error text: connector disconnected → owner-actionable "reconnect Google connector"; gateway unreachable → desk fault; never silently return empty mail/calendar.
- Run under the Hermes-managed Python environment or add `runtime/google_connector.py` as a CLI that resolves the right interpreter; document the runtime requirement in `after-install.md`/README.

### 3. Drop-in CLI for prompts/scripts

Prefer a `runtime/google_connector.py` CLI that mirrors the existing `google_api.py` command surface (`gmail search`, `gmail get`, `gmail send`, `gmail reply`, `gmail labels`, `gmail modify`, `calendar list`, `calendar get`, `calendar create`, `calendar patch`, `calendar delete`). Then most agent prompts in `jobs.py` and `runtime/ea_lookahead.py` can keep the same command shape, while the backend chooses connector transport. Direct API users (`ea_calendar_block.py`, `gcal_full.py`) move to backend functions instead of `build_service()`.

## Work plan

### M0 — Spike / contract discovery (blocking, ~0.5–1 day)

- [x] Inspect live schemas and sample responses for all Gmail and Google Calendar connector actions needed above.
- [x] Confirm whether `FETCH_EMAILS` returns headers, `internalDate`/date, `threadId`, `labelIds`, and whether message body fetch is available (via `FETCH_MESSAGE_BY_THREAD_ID` or another action).
- [x] Confirm calendar actions for update/delete/get and whether `privateExtendedProperty` or arbitrary extended properties can be set/filtered. If not, pick an ownership marker strategy that survives read-back and is only used to delete Proactive-created events (e.g., a description marker plus local state ledger).
- [x] Confirm `CREATE_EVENT` defaults: `sendUpdates` defaults to `"all"`, organizer may be added, Meet link may be requested. Requirement: Proactive blocks/alerts must be private, send **no** invitations/emails, and create no Meet link.
- [x] Confirm calling connectors from a standalone cron-side Python process in the default profile (and at least one secondary profile if the plugin is installed there): auth scope, guest identity, timeouts, error codes.
- [x] Record sanitized connector fixtures under `tests/fixtures/connectors/` for offline tests.

**Exit:** a documented connector contract and a working one-call proof (e.g. `FETCH_EMAILS` + `EVENTS_LIST`) from the runtime environment.

### M1 — Backend interface + connector bridge

- [x] Add `runtime/google_backend.py`, `runtime/connector_bridge.py`, and CLI adapter.
- [x] Move existing skill behavior behind the `skill` backend with no behavior changes.
- [x] Add unit tests that run the existing suite with the skill backend to prove no regression.
- [x] Add fake connector client for tests; no live network in unit tests.

### M2 — Gmail support (mail radar, lookahead, resolve)

- [x] Add connector Gmail source to `ea_mail_gate.py`: query new mail (e.g. `newer_than`/epoch cursor), cursor by message ID/internal date, pagination, per-folder floors where applicable, preserve noise filtering and Decisions triage preview limits.
- [x] Add connector sent-check to `radar_context.py`.
- [x] Route `ea_lookahead.py` Gmail search/get through backend; preserve `gmail:<account>:<id>` source format and dedupe behavior.
- [x] Route `ea_resolve.py search_gmail()` through backend; adapt `SENT` label detection to connector label shape; keep `already_done` semantics.
- [x] Update `jobs.py` `MAIL_TOOLS`, prompts, and `ph_doctor` health checks.
- [x] Ensure `ea_health.check_cursor_accounts` works for connector accounts (does it currently enumerate only `mail.himalaya_accounts`? extend to connector accounts).

### M3 — Calendar support

- [x] Refactor `ea_calendar_block.py` to use backend methods for `mine/free/create/alert/delete`; preserve authority checks, daily cap, read-back verification, and event tagging.
- [x] Refactor `gcal_full.py` to use `calendar_events_full()`; preserve attendees/organizer/links fields needed by `meeting_prep_gate.py`.
- [x] Route `ea_lookahead.py` calendar list through backend; preserve date parsing and trip/calendar matching.
- [x] Make `ea_health.check_google()` distinguish connector auth vs transient failure.
- [x] Test: create block → read back → delete only own block; alert event has popup reminder; no attendees/Meet/invitation emails; daily cap enforced.

### M4 — Setup, doctor, config, docs

- [x] `cli.py`: detect connected Gmail/Google Calendar connectors; ask/set `google.backend = connector`; do not require `google_api.py`.
- [x] `phconf.py`: config defaults/schema and backend helpers; keep existing config compatibility.
- [x] `ph_doctor.py`: check connector connectivity instead of `google_api().exists()`; update fix messages and mail_push labels.
- [x] `presets/juan.json` and `after-install.md`/README: connector setup path.
- [x] `mail_idle.py`: in connector mode, keep 15-minute checks; do not require app passwords. Keep IMAP IDLE support untouched for users who configure it independently.

### M5 — Verification and hardening

- [x] Full existing test suite passes with `google.backend: skill`.
- [x] New connector-mode tests pass with fake connector fixtures (mail gate, lookahead, resolve, calendar blocks, meeting prep, doctor, setup).
- [x] One live smoke test in a disposable profile: authorize connectors, run `hermes proactive doctor`, setup dry-run/status, mail gate scan against a test mailbox, calendar create/list/delete on a test calendar.
- [x] Security audit: no credentials written by plugin; untrusted text stays unchanged (never argv); connector errors do not leak bodies/subjects; authority refusal exit codes unchanged.
- [x] Update README/PLAN with final connector schema notes and any unsupported features.

## Connector call mapping (verify in M0)

| Backend operation | Connector tool | Notes |
|---|---|---|
| `gmail_search` | `connectors__gmail__FETCH_EMAILS` | Normalize headers, dates, IDs, labels; handle skipped detail fetches. |
| `gmail_get` | TBD (`FETCH_MESSAGE_BY_THREAD_ID` / dedicated get action) | Need full body/preview; preserve unread state (read-only). |
| `gmail_labels` | `connectors__gmail__LIST_LABELS` | Use returned label IDs; system labels are case-sensitive. |
| `gmail_send` | `connectors__gmail__SEND_EMAIL` | Preserve thread/reply behavior where supported. |
| `gmail_draft` | `connectors__gmail__CREATE_EMAIL_DRAFT` | Verify threading fallback behavior. |
| `gmail_modify_labels` | `connectors__gmail__BATCH_MODIFY_MESSAGES` | Verify INBOX/UNREAD/SPAM/TRASH restrictions. |
| `calendar_list` | `connectors__googlecalendar__EVENTS_LIST` | Expand recurring events; pass timeMin/timeMax/singleEvents. |
| `calendar_create` | `connectors__googlecalendar__CREATE_EVENT` | **Must disable sendUpdates/attendees/Meet defaults**; verify read-back. |
| `calendar_get/patch/delete` | TBD (list other calendar actions) | Required for block update/cleanup; if absent, raise with actionable message or use alternative local ledger. |

## Acceptance criteria

A user who has only the Nous Portal `gmail` and `googlecalendar` connectors connected can:

1. Install/enable the fork and select connector backend without creating Google Cloud credentials or app passwords.
2. Run setup and pass `hermes proactive doctor` (gateway, Bot Chat, Google connector, calendar, authority checks green).
3. Receive mail-radar wakeups for new Gmail messages, with noise/triage filtering and correct sent-check behavior.
4. Run look-ahead and resolve flows against Gmail and Google Calendar via connectors.
5. Create and clean up Proactive-only calendar blocks/alerts without inviting attendees, sending email, or creating Meet links.
6. Run entirely without `~/.hermes/google_token.json`, Google Cloud client secrets, or `himalaya` installed.
7. Keep upstream skill-backend behavior intact when `google.backend: skill`.

## Open questions / risks

- **Tool coverage:** exact create/update/delete/get operations for Google Calendar; Gmail full-message retrieval; labels and thread fields in list responses. Resolve in M0 before refactoring.
- **Calendar ownership metadata:** if connector cannot set/filter extended properties, ownership must use a safe marker + local ledger. Must never delete events the plugin did not create.
- **Connector call performance/limits:** hosted tool gateway latency and per-batch/rate limits; gates run frequently. Cache where safe, never cache auth tokens.
- **Auth context:** connector clients depend on Hermes profile/scope and portal guest identity under multiplexed gateway; verify cron-side script environment and profile switching. Keep failure explicit rather than falling back to stale tokens.
- **No instant push:** connectors don't provide IMAP IDLE; mail radar cadence is 15 minutes unless the user separately configures app-password push (legacy path).
- **Upstream drift:** fork should keep connector support modular and ideally upstreamable. Rebase on `upstream/main` periodically; track pinned base SHA above.

## Suggested delivery

Branch from `main`: `feat/connector-backend`. Keep M0 findings in a short `docs/connector-contract.md` or append to this plan; one commit per milestone. Open a PR against `main` of the fork when M1–M3 are green, and optionally an upstream PR once proven.

## Delivery waves (working note)

Work lands on the integration branch `feat/connector-backend` one wave at a time. Every stream runs in its own
git worktree/branch cut from the freshly merged integration branch; a merger resolves conflicts, runs the full
gate and pushes before the next wave is cut. Each stream edits only the files it owns.

| Wave | Stream | Milestones | Owned files |
|---|---|---|---|
| 0 | M0 spike | M0 | `docs/connector-contract.md`, `tests/fixtures/connectors/`, `scripts/connector_probe.py` |
| 1 | M1 backend | M1 | `runtime/google_backend.py`, `runtime/connector_bridge.py`, `runtime/google_connector.py`, `runtime/phconf.py`, `tests/test_google_backend.py`, `tests/test_connector_bridge.py` |
| 2 | A gmail | M2 | `runtime/ea_mail_gate.py`, `runtime/radar_context.py`, `runtime/ea_resolve.py`, `tests/test_radar_gate.py`, `tests/test_resolve*.py`, `tests/test_gmail_connector.py` |
| 2 | B calendar | M3 (data path) | `runtime/ea_calendar_block.py`, `runtime/gcal_full.py`, `tests/test_meeting_prep.py`, `tests/test_calendar_connector.py` |
| 2 | C glue | M2/M3 prompts + M4 | `runtime/ea_lookahead.py`, `runtime/ea_health.py`, `runtime/ph_doctor.py`, `runtime/mail_idle.py`, `cli.py`, `jobs.py`, `presets/juan.json`, `after-install.md`, `README.md`, `tests/test_lookahead.py`, `tests/test_doctor.py`, `tests/test_mail_idle.py`, `tests/test_setup*.py`, `tests/test_glue_connector.py` |
| 3 | M5 verify | M5 | connector-mode integration/security tests, `README.md`, `PLAN.md` final status |

Acceptance gates for every wave: `python3 -m unittest discover -s tests -t .` green, existing skill-backend
behavior unchanged when `google.backend: skill`, no network in unit tests.

## Final status

**Status:** M0–M5 implemented and verified on `feat/connector-backend` plus the M5 branch `feat/m5-verify`
(this commit); **not merged to `main` yet**. Next step: merge `feat/connector-backend` into `main`.

### Merge history and streams

| Wave | Stream | Milestones | Branch commit(s) | Integration merge |
|---|---|---|---|---|
| 0 | M0 spike | M0 | `16403ba` | `dcb2e1f` |
| 1 | M1 backend | M1 | `a834c52` | `d112a78` |
| 2 | A gmail | M2 | `a998314` | `8a8462f` |
| 2 | B calendar | M3 data path | `cf286ff` | `f7999aa` |
| 2 | C glue | M2/M3 prompts + M4 | `d41787e` | `02ed39e` |
| 3 | M5 verify | M5 | this commit on `feat/m5-verify` | pending merge |

### Verification closed in M5

- **New hermetic tests:** `tests/test_connector_integration.py` (14 tests) drives the whole connector flow
  through one fake connector client/factory and the sanitized fixtures: setup detection + answers/config
  selection, doctor mail check (green, owner-actionable and gateway-fault variants), mail gate scan/wake/
  cursor dedupe + sent-check, resolve search with `SENT` label and `already_done`, lookahead connector CLI
  parsing and `gmail:<account>:<id>` source IDs, calendar create/read-back/mine/delete-own-block, alert
  popup, authority refusal exit 5 with zero backend calls, daily cap, `gcal_full` + `meeting_prep_gate`
  fields/scan, and `ea_health` `check_google` wording/cursor accounts. Request arguments reaching the
  fake connector are asserted, including the safe `CREATE_EVENT` recipe (`visibility: private`,
  `send_updates: none`, `create_meeting_room: false`, `exclude_organizer: true`, no attendees).
- **New security tests:** `tests/test_connector_security.py` (6 tests): credential-file guard with no
  reads/writes of `google_token.json`/client secrets/credentials or mail app passwords during connector
  runs, AST scan of connector-path code, safe connector error strings/repr/logs/files with no detail or
  `connect_url` leak, untrusted-text file-flag flow and literal data handling, exit-5 authority refusals,
  and committed-content scan.
- **Full suite:** `python3 -m unittest discover -s tests -t .` -> **887 tests, OK (skipped=3)** (867
  baseline + 20 new); skill-backend behavior unchanged.
- **Security audit verdict: PASS** with one fixture finding fixed. (i) Connector mode never reads/writes
  Google token/client-secret files or mail app passwords; static scan and guarded runtime flows confirm.
  (ii) Untrusted text stays in `--<name>-file` inputs and connector responses are literal data; connector
  prompts render no inline text options, and scheduled connector commands are read-only searches/lists.
  (iii) Connector errors/logs never include raw gateway detail, mail bodies/subjects, tokens or
  `connect_url`; `connect_url` exists only as an exception attribute in `connector_bridge.py`.
  (iv) Authority refusal behavior/exit codes are unchanged (create/alert/delete exit 5, logged
  `calendar_not_allowed`, no backend call or change). (v) No secrets or real user addresses in connector
  fixtures/docs; **fixed:** vendor example email addresses inside `schemas.json` schema descriptions
  (8 occurrences) were sanitized to `example.com` placeholders and the fixtures README notes it.
- **Live smoke (disposable profile):** created and removed
  `/home/samh/.hermes/profiles/zz-connector-smoke` (no `auth.json`, shared root identity; profile
  deletion confirmed). Sanitized evidence:
  - `scripts/connector_probe.py` exit 0: `gmail` and `googlecalendar` connected/active/enabled; 13/13
    schemas; 24 labels (15 system, 9 user); events list summary only. Read-only.
  - `runtime/ea_mail_gate.py` run 1 exit 0, one JSON line, `wakeAgent: true`, 1 new non-noise message,
    no gaps; cursor written with `accounts.gmail.last_seen`, `folders.INBOX.seen_ids`/`floor_ts` and
    `checked_at`. Run 2 exit 0, one JSON line, `wakeAgent: false`, `recent` stayed 1 unique entry and
    `seen_ids` unchanged (3). No label/flag changes.
  - Created disposable secondary calendar `Proactive Hermes Smoke` via
    `GOOGLECALENDAR_CREATE_CALENDAR` and confirmed in `LIST_CALENDARS` (9 calendars, id matched).
    `ea_calendar_block.py create --key ea:smoke-<ts> --title 'Proactive Hermes smoke block' ... --alert 5`
    exit 0, status `created`, visibility `private`, read-back verified; `mine --days 2` exit 0 listed the
    block; `gcal_full.py` exit 0 showed `attendees: []` and empty `hangoutLink`; raw connector
    `EVENTS_GET` read-back showed `visibility: private`, popup reminder 5, `useDefault: false`, 0
    attendees, no `hangoutLink`/`conferenceData`, matching private extended-property markers. `delete`
    exit 0 `deleted`; `mine` then empty; second delete `not_found` exit 0; `EVENTS_GET` showed
    `status: cancelled`. Disposable calendar deleted via `GOOGLECALENDAR_CALENDARS_DELETE`; list count
    returned to 8 and `still_listed: false`. No email/invitation sent (`send_updates: none`).
  - `cli.py setup --dry-run --preset juan --answers <answers.json>` exit 0 (config
    `google.backend: connector`, `mail.gmail_api: true`, 10 jobs `would create`); `cli.py status` exit 0;
    `runtime/ph_doctor.py` exit 0 with `checks.mail: {ok: true, note: "Google connector"}`; in the
    disposable profile gateway/bot_chat/say_job/mobile/decisions/runtime are false and `ready: false`
    as expected with no cron/gateway state. `hermes proactive doctor` itself was not run (no installed
    plugin/cron state in the disposable profile); `runtime/ph_doctor.py` is the same report function.
  - Cleanup confirmed: smoke event/calendar deleted, disposable profile directory removed (`ls` shows no
    `zz-connector-smoke`), temporary scripts removed. Unverified live: mutating Gmail actions, calendar
    `UPDATE_EVENT`/attachments/free-busy/ACL/channels/batch, permanent event purge, `in:sent` sent-check
    (offline-tested only), and a stopped-local-Hermes scenario.

### Known unsupported / unconfirmed items

From `docs/connector-contract.md` §5: Gmail mutating action behavior was not live-executed (schema-only);
empty-result shapes for some actions were not captured; calendar permanent purge/404 not observed (cancel
semantics only); `UPDATE_EVENT` reminders nuance; event transparency not echoed; attachments, free/busy,
ACL/settings/channels/batch not exercised; exact schema/search batch caps beyond 50 tools; `GMAIL_WHO_AM_I`
identity fields not relied upon; `send_notifications` vs `send_updates` not compared. New M5 notes:
`gcal_full.py` intentionally keeps its normalized meeting-prep fields and omits `visibility`/`reminders`
(verified via connector `EVENTS_GET` read-back); `newer_than:`/`in:sent` are Gmail query pass-through
covered offline, not in the live smoke; connector mode has no instant mail push (15-minute radar cadence).
