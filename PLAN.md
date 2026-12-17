# Proactive Hermes — connector backend fork plan

**Fork:** `colorlesspilgrimage/proactive-hermes`
**Upstream:** `jjdmev2/proactive-hermes`
**Pinned upstream base:** `8b9cf5514ab7bfa85be6e8db0b13ab753c00af27`
**Status:** proposed — local Hermes install has `proactive-hermes` disabled while this is developed.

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

- [ ] Inspect live schemas and sample responses for all Gmail and Google Calendar connector actions needed above.
- [ ] Confirm whether `FETCH_EMAILS` returns headers, `internalDate`/date, `threadId`, `labelIds`, and whether message body fetch is available (via `FETCH_MESSAGE_BY_THREAD_ID` or another action).
- [ ] Confirm calendar actions for update/delete/get and whether `privateExtendedProperty` or arbitrary extended properties can be set/filtered. If not, pick an ownership marker strategy that survives read-back and is only used to delete Proactive-created events (e.g., a description marker plus local state ledger).
- [ ] Confirm `CREATE_EVENT` defaults: `sendUpdates` defaults to `"all"`, organizer may be added, Meet link may be requested. Requirement: Proactive blocks/alerts must be private, send **no** invitations/emails, and create no Meet link.
- [ ] Confirm calling connectors from a standalone cron-side Python process in the default profile (and at least one secondary profile if the plugin is installed there): auth scope, guest identity, timeouts, error codes.
- [ ] Record sanitized connector fixtures under `tests/fixtures/connectors/` for offline tests.

**Exit:** a documented connector contract and a working one-call proof (e.g. `FETCH_EMAILS` + `EVENTS_LIST`) from the runtime environment.

### M1 — Backend interface + connector bridge

- [ ] Add `runtime/google_backend.py`, `runtime/connector_bridge.py`, and CLI adapter.
- [ ] Move existing skill behavior behind the `skill` backend with no behavior changes.
- [ ] Add unit tests that run the existing suite with the skill backend to prove no regression.
- [ ] Add fake connector client for tests; no live network in unit tests.

### M2 — Gmail support (mail radar, lookahead, resolve)

- [ ] Add connector Gmail source to `ea_mail_gate.py`: query new mail (e.g. `newer_than`/epoch cursor), cursor by message ID/internal date, pagination, per-folder floors where applicable, preserve noise filtering and Decisions triage preview limits.
- [ ] Add connector sent-check to `radar_context.py`.
- [ ] Route `ea_lookahead.py` Gmail search/get through backend; preserve `gmail:<account>:<id>` source format and dedupe behavior.
- [ ] Route `ea_resolve.py search_gmail()` through backend; adapt `SENT` label detection to connector label shape; keep `already_done` semantics.
- [ ] Update `jobs.py` `MAIL_TOOLS`, prompts, and `ph_doctor` health checks.
- [ ] Ensure `ea_health.check_cursor_accounts` works for connector accounts (does it currently enumerate only `mail.himalaya_accounts`? extend to connector accounts).

### M3 — Calendar support

- [ ] Refactor `ea_calendar_block.py` to use backend methods for `mine/free/create/alert/delete`; preserve authority checks, daily cap, read-back verification, and event tagging.
- [ ] Refactor `gcal_full.py` to use `calendar_events_full()`; preserve attendees/organizer/links fields needed by `meeting_prep_gate.py`.
- [ ] Route `ea_lookahead.py` calendar list through backend; preserve date parsing and trip/calendar matching.
- [ ] Make `ea_health.check_google()` distinguish connector auth vs transient failure.
- [ ] Test: create block → read back → delete only own block; alert event has popup reminder; no attendees/Meet/invitation emails; daily cap enforced.

### M4 — Setup, doctor, config, docs

- [ ] `cli.py`: detect connected Gmail/Google Calendar connectors; ask/set `google.backend = connector`; do not require `google_api.py`.
- [ ] `phconf.py`: config defaults/schema and backend helpers; keep existing config compatibility.
- [ ] `ph_doctor.py`: check connector connectivity instead of `google_api().exists()`; update fix messages and mail_push labels.
- [ ] `presets/juan.json` and `after-install.md`/README: connector setup path.
- [ ] `mail_idle.py`: in connector mode, keep 15-minute checks; do not require app passwords. Keep IMAP IDLE support untouched for users who configure it independently.

### M5 — Verification and hardening

- [ ] Full existing test suite passes with `google.backend: skill`.
- [ ] New connector-mode tests pass with fake connector fixtures (mail gate, lookahead, resolve, calendar blocks, meeting prep, doctor, setup).
- [ ] One live smoke test in a disposable profile: authorize connectors, run `hermes proactive doctor`, setup dry-run/status, mail gate scan against a test mailbox, calendar create/list/delete on a test calendar.
- [ ] Security audit: no credentials written by plugin; untrusted text stays unchanged (never argv); connector errors do not leak bodies/subjects; authority refusal exit codes unchanged.
- [ ] Update README/PLAN with final connector schema notes and any unsupported features.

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
