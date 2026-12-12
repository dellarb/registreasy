# Telemetry, privacy and feedback

Registreasy can send **optional** technical statistics about an installation, and lets signed-in users
send feedback from inside the app. Both use [QuollCall](https://github.com/dellarb/quollcall), a small
open-source collector operated by HGO Labs at **`https://telemetry.hgolabs.com`** (product
`registreasy`).

Telemetry tells us how many installations exist, which versions and platforms they run, roughly how
much registry data they hold and how much deleting and maintenance they do, and how often the registry
or the data directory is unavailable. It describes the **installation**, not the people or images in
it. It is **pseudonymous installation telemetry**, not anonymous: see
[Installation identity](#installation-identity).

## Consent

Telemetry is **off until a push-account user turns it on** (the pull account sees the settings read-only and no banner). The installation is in one of four states:

| State | Behaviour |
| --- | --- |
| Undecided (new install, or an upgrade from a version without telemetry) | Nothing is sent. A banner offers the choice. |
| Count my install (level 1) | Only the common fields and the envelope are sent: no `metrics`, no `errors`. |
| Share usage metadata (level 2) | Reports are sent as described below. |
| Don’t share data / Disable telemetry | Nothing is sent automatically. The banner does not return. |

A stored choice whose level is unknown, or which was given under an older consent policy version,
reads as undecided: nothing is sent until it is asked again.

Who decides:

- Only the **push account** (full control) can change the choice, in the banner or in **Settings →
  Privacy & Telemetry**. The **pull account** (read-only view) sees the current state and
  the previews, but not the banner or the consent buttons, and a consent POST from it is refused with `403`.
- The choice needs the same protection as any other change: the browser session plus its CSRF token.
  A password authenticated by other means cannot read or change it.
- The banner offers **Count my install**, **Share usage metadata** and **Don’t share data**. **Don’t share
  data** saves the choice to keep automatic reporting off. **View collected data** opens the Privacy &
  Telemetry tab, where both options can be reviewed and, for the push account, the choice changed.
- The decision is stored in `/data/.registreasy-telemetry.json`, not in the database or the browser, so it
  survives restarts, browser changes and ordinary upgrades. A decline is never asked again.
- The banner is not shown while `DO_NOT_TRACK` is set (see below). The settings tab still shows the
  status and the choice.
- If a release **materially expands** what is collected, it raises the consent policy version (currently
  `1`). Consent given under an older policy then stops reporting and the banner asks again. Ordinary
  releases do not ask again.
- Before consent there is **no** request to QuollCall, no identity, no proof of work and no metric
  provider run. The in-memory process counters (below) still count from server start, though, so the
  first report after enabling can include activity from before consent.
- At startup, stored consent is honoured only if `/data` is writable. If it is not, a later withdrawal
  could not be saved either, so reporting is held off and the settings tab says so.
- Reporting also stays off when the QuollCall SDK cannot start (for example, `/data` missing or an
  unexpected client error). The registry itself runs normally in every one of these cases.

### Withdrawing consent

Choose **Disable telemetry** on the Privacy & Telemetry tab. The choice is applied immediately: reporting
stops before the new decision is written, so a disk that refuses the write can never keep a withdrawn
installation reporting. Any report in progress is cancelled where possible. A report the collector has
already received cannot be recalled, and Registreasy has no remote-deletion control. Previously
submitted data expires under the collector’s retention policy, described below.

If the decision **cannot be saved**, the settings tab shows the error and the choice stays applied for
this process; after a restart the stored choice is whatever was last saved successfully. Choosing
**Count my install** or **Share usage metadata** on a read-only data directory fails visibly for the same
reason, and reporting does not start.

### `DO_NOT_TRACK`

Setting `DO_NOT_TRACK=1` or `DO_NOT_TRACK=true` in the server environment **forces automatic reporting
off**, whatever the stored choice, and hides the consent banner. The settings tab explains when the
override is active. Explicit feedback still works.

## What an automatic report contains

The first report is sent when telemetry is enabled. After that, reports are sent every **24 hours**
(plus up to an hour of random jitter), plus one when the application version changes. The container logs
show when QuollCall accepts a report or when delivery could not be confirmed. These messages contain no
report contents or installation identifier.

The consent banner
and the Privacy & Telemetry tab show a **live preview of each option**: the exact data object **Count
my install** and **Share usage metadata** would send, side by side and independent of the current
choice, so either can be reviewed before it is granted or widened. The preview is built with the SDK’s
`PreviewTelemetry`. Building it does not contact the collector, create an identity or compute a proof of
work; its session identifier is shown as zeros.

### Data object

| Field | Meaning |
| --- | --- |
| `consent_level` | `1` (install count only) or `2` (usage metadata) |
| `consent_version` | The consent policy version this choice covers (currently `1`) |
| `session_id` | Random identifier for this server process. It changes on every restart. |
| `environment` | `self-hosted` |
| `deployment` | Deployment method: the Docker image sets `docker` |
| `platform` | Operating system and CPU architecture, e.g. `linux/amd64` |
| `uptime_seconds` | Seconds since the server process started |
| `metrics`, `errors` | The installation metrics below (level 2 only) |

### Envelope (added only when a report is actually transmitted)

| Field | Meaning |
| --- | --- |
| `product` | `registreasy` |
| `version` | The release version (e.g. `1.0.0`) for release images, taken from the release tag; `dev` for images built locally, normalised |
| `public_key` | The **persistent pseudonymous installation identifier** (see below) |
| `timestamp`, `submission_id` | Send time and a random per-submission identifier |
| `proof` | Proof of work, used as an anti-abuse measure |
| signature header | Ed25519 signature over the request |

The collector also sees the server’s IP address when it connects. QuollCall uses IP addresses in memory
for abuse controls and does not store them.

### Installation metrics

All values are **installation-wide totals**: there is no per-user, per-repository, per-image or per-tag
breakdown, and no request logs, image names or digests ever leave the server. Gauges are read at report
time; counters live in memory and reset when the process restarts.

| Field | Type | Meaning and counting boundary |
| --- | --- | --- |
| `repositories_total` | gauge | Repositories in the registry, from the last inventory load (omitted until one succeeds) |
| `tags_total` | gauge | Tags across all repositories, from the last inventory load |
| `registry_size_mib` | gauge | Last measured on-disk registry size in MiB (omitted if never measured) |
| `pull_auth_required` | gauge | Whether pulls require sign-in |
| `gc_schedule_enabled` | gauge | Whether scheduled garbage collection is on |
| `gc_last_run_succeeded` | gauge | Whether the last garbage collection run completed (omitted if none has run) |
| `storage_writable` | gauge | Whether the data directory is writable at report time |
| `storage_free_percent` | gauge | Free space on the data volume, as a percentage |
| `inventory_loads_total` | counter | Inventory loads since the process started |
| `sign_ins_total` | counter | Successful sign-ins since the process started |
| `delete_previews_total` | counter | Delete previews since the process started |
| `delete_requests_total` | counter | Confirmed delete requests since the process started |
| `tags_deleted_total` | counter | Tags deleted since the process started |
| `feedback_sent_total` | counter | Feedback submissions since the process started |
| `registry_unavailable` | error | Requests that failed because the registry was unreachable |
| `tags_unavailable` | error | Repositories whose tag list could not be read |
| `inventory_limit_exceeded` | error | Inventory loads that hit the size limit |
| `delete_refused` | error | Deletes the registry refused |
| `delete_conflict` | error | Deletes rejected because the registry changed after the preview |
| `storage_unwritable` | error | Health checks that found the data directory unwritable |
| `sign_in_throttled` | error | Sign-in attempts that were rate limited |

Counting semantics:

- **Gauges** describe the whole installation, not a page view. They come from the inventory cache and
  the maintenance state file, plus one `statvfs` call: reporting never walks the registry, never lists
  tags and never talks to the registry. A gauge that cannot be read is **omitted** rather than reported
  as zero.
- **Counters** are process counters: they start at zero with the server, live in memory only, and are a
  couple of increments per event. Recording one neither writes nor reads anything about the image, tag
  or user involved. Use `session_id` to tell sessions apart.
- Counters count **whatever the consent state**: they start with the process, not with consent, so the
  first report after enabling can include aggregate activity from before it was enabled. Nothing is
  transmitted before consent.
- `delete_previews_total` and `delete_requests_total` count *requests*, not tags: one confirmed delete of
  five tags adds 1 to `delete_requests_total` and 5 to `tags_deleted_total`.
- Error categories count events, not requests: `tags_unavailable` counts repositories whose tag list
  could not be read, and `storage_unwritable` counts health checks that found `/data` unwritable. Only
  non-zero error counters are sent, and error series use counter-delta rules in the collector.
- A report carries at most **50 metrics and 50 errors**; a larger report is rejected whole by the
  collector, so a very large or long-running registry can lose individual reports rather than a field.

### Never collected

Repository, image and tag names, digests, manifest contents, layer data, usernames, passwords or
password hashes, session tokens or cookies, IP addresses, hostnames, URLs, file paths, user agents,
browser data, email addresses or other personal information from feedback forms, raw error text, stack
traces, registry responses, request logs, and per-user or per-image activity.

## Installation identity

On the **first permitted transmission** (an enabled report or a feedback submission), the QuollCall SDK
creates an Ed25519 key pair and stores it with its proof and scheduling state under
`/data/quollcall/registreasy/` (mode `0600`). The public key is the installation identifier. It lets the
collector count installations and link one installation’s reports over time. It is **pseudonymous, not
anonymous**. It is not derived from hardware, hostname or other system details.

Keep that directory across upgrades and moves (it is inside the data volume). To reset the identity
deliberately, stop Registreasy and delete the directory: the next permitted transmission creates a new
one, and data the collector already holds under the old key is not removed. The directory needs a
filesystem that supports hard links; without one, telemetry and feedback stay unavailable and the
registry runs normally.

## Feedback

The **Feedback** button in the header opens a dialog with email (`registreasy@hgolabs.com`), GitHub, and a
**Submit feedback** form. Any signed-in user, including the read-only pull account, can use it:

- Category: General feedback, Feature request or Bug report (`general`, `feature_request`, `bug`)
- Optional subject (up to 200 characters)
- Message (required, up to 5,000 characters)
- Optional reply email. It is never pre-filled from your account.

The form is sent to this Registreasy server (`POST /api/feedback`, signed-in session plus CSRF token),
which relays it with the SDK’s `send_feedback`. Your browser never contacts the collector. Feedback is a
separate explicit action: it works whether telemetry is enabled or disabled, **does not enable
telemetry**, runs no metric provider and attaches no statistics. Submissions are limited to 5 per user
per hour and a few in flight at once. A successful send replaces the form with a confirmation. If
delivery cannot be confirmed, for example because the connection drops, the form keeps your message and
warns that it may already have been received before you send it again. Messages and reply addresses are
never logged.

## Retention

QuollCall keeps telemetry snapshots and feedback for **365 days** by default. An inactive identity
expires once it has no retained snapshots. See the
[QuollCall privacy policy](https://github.com/dellarb/quollcall/blob/main/docs/privacy.md) for details,
including backups and abuse-control records.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `DO_NOT_TRACK` | unset | `1` or `true` forces automatic reporting off and hides the banner |
| `REGISTREASY_TELEMETRY_DEPLOYMENT` | `docker` | Optional deployment label (lowercase letters, digits, `-`, `_`; an invalid label is omitted) |
| `REGISTREASY_VERSION` (build arg) | `dev` | Version reported to the collector; release images set it from the release tag |

The collector URL is fixed in the application. Telemetry and feedback are never on the request path: if
the collector is unreachable or the client cannot start, the registry serves pulls and pushes, deletes,
maintenance and health checks normally. The SDK is vendored in `quollcall/` (see
`quollcall/VENDORED.txt`).

## Local state

| Path | Contents |
| --- | --- |
| `/data/.registreasy-telemetry.json` | The consent decision and the policy version it covers |
| `/data/quollcall/registreasy/` | SDK identity, proof and scheduling state, created on first permitted transmission |

Both are inside the data volume, so they survive container recreation. Neither is included in a backup
of the registry storage that does not copy the whole `/data` directory.
