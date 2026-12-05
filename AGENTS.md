# Repository Guide

This file is the Codex-facing source of truth for this repository.

## What This Repo Is

- Static site for `sydney.emom.me`
- Built with Eleventy and ES modules
- Main source lives in `src/`
- Generated output goes to `_site/`
- Includes a Flask-based `backend` app for form writes and tokenized workflow steps

## Build

- Local build: `npx @11ty/eleventy`
- Local dev server: `npx @11ty/eleventy --serve`
- Eleventy config: `.eleventy.js`

## Data Architecture

Relational site data comes from Postgres through:

- `src/_data/emom.js`
- `lib/data/loadEmomData.js`

Functional separation between `src/` and `lib/` matters:

- `src/_data/` is Eleventy-facing adapter code only
  - files there are loaded by Eleventy's data cascade and may re-export or call reusable helpers
  - keep these files thin unless the code is truly specific to Eleventy global data
- `lib/` contains reusable application/domain code
  - `lib/data/` owns Postgres reads and normalized data shaping
  - `lib/media/` owns media manifest loading, media URL normalization, and media-server thumbnail URL derivation
  - `lib/render/` owns shared HTML rendering helpers used by generated routes
- normal application code should import reusable helpers from `lib/`, not from `src/_data/`
- if a helper is needed by both templates/data files and route generators, put the implementation in `lib/` and expose a tiny `src/_data/` adapter only when Eleventy needs it

Postgres connections come through a local SSH tunnel. You can use the npm `pg` package to query the remote db by loading credentials from the `.pgenv` file at the root of the repo. Any writes needed to the db should be output as SQL commands for your human to run manually after reviewing.

Write-side form and workflow actions go through:

- `backend/app.py`
- `backend/db.py`
- `backend/performer_workflow.py`

## Current Schema

Canonical schema is in `db/schema.sql`.

Current relational tables:

- `profiles`
- `profile_roles`
- `profile_images`
- `profile_social_profiles`
- `events`
- `event_types`
- `performances`
- `social_platforms`
- `profile_submission_drafts`
- `profile_submission_social_profiles`
- `requested_dates`
- `action_tokens`
- `moderation_actions`
- `event_performer_selections`
- `app_settings`
- `lineup_selection_locks`
- `staff_sessions`
- `volunteer_roles`
- `event_volunteer_role_overrides`
- `profile_submission_volunteer_claims`
- `profile_submission_volunteer_general_claims`
- `event_volunteer_role_claims`
- `volunteer_general_role_claims`
- `newsletter_subscribe_requests`

Important model details:

- `profiles` is the base entity for both people and groups
- `profiles.profile_type` is `person` or `group`
- `profile_roles.role` is currently either `artist` or `volunteer` although the latter is not applicable to profiles of type `group`
- `profiles` now also stores moderation, visibility, and staff flags:
  - `contact_phone`
  - `is_profile_approved`
  - `is_moderator`
  - `is_admin`
  - `profile_visible_from`
  - `profile_expires_on`
- role-specific bio fields live on `profile_roles`:
  - `bio`
  - `is_bio_public`
- shared privacy/contact fields live on `profiles`:
  - `email`
  - `is_email_public`
  - `is_name_public`
  - `suburb` (optional)
  - `is_location_public` (defaults to false; artist pages show the suburb only when true)
- `events.event_date` is the canonical date field
- performer registration is for Open Mic events only, currently `events.type_id = 1`
- `requested_dates` stores performer requests plus availability reminder tracking
- `event_performer_selections` stores pre-event lineup state such as `selected`, `standby`, `reserve`, and `cancelled`
- `event_performer_selections` is for pre-show management state only; it must not become the source of show order
- `performances.sort_order` is the canonical order of performers in the live show and should be used by stage-manager and now-playing features
- stage-manager roll-call records venue arrival in `performances.checked_in_at`; checking in a selected performer promotes them into `performances` and appends them to the live show order
- checking in a performer through stage-manager also grants the `artist` role and makes their profile approved and publicly visible for the next Eleventy build, so the live QR code has a public artist page to target
- saving the ordered performer list for a type 2 showcase writes `performances` directly, grants the `artist` role, and makes listed profiles approved and index-visible for the next Eleventy build without stage-manager check-in
- `action_tokens` powers all one-time emailed workflow links
- `app_settings` stores configurable workflow values in `jsonb`
- gallery identity comes from `events.gallery_url`
- optional per-event gallery video is stored on `events.youtube_embed_url`

### Performer publication flow

The intended publication flow is:

1. A performer submits a draft profile and selects one or more available event dates.
2. An administrator runs lineup selection. A candidate set to `selected` is approved, receives the `artist` role, and is included in the next Eleventy build's individual `/artists/<slug>/` page input. Selection deliberately leaves `is_profile_index_visible = false`, so the profile page is generated but is not linked from the main artist index.
3. On the event night, stage-manager roll-call checking a selected performer in creates or updates their `performances` record and sets `is_profile_index_visible = true`. The next Eleventy build can then list the artist, subject to the normal visibility and performance-year rules.
4. After the event, an administrator manually adds the event's gallery slug to `events.gallery_url`. This publishes the event gallery and lets recorded performance links point to it; adding the gallery slug is not the mechanism that initially publishes the artist profile.

Keep these concerns separate: `event_performer_selections` represents the planned Open Mic lineup; `performances` stores actual Open Mic performers and the directly curated type 2 showcase list, with `sort_order` as show order; `events.gallery_url` identifies an event gallery.

The Open Mic admin lineup table uses row selection and batch Actions. Status
changes save immediately through the lineup API with `notify: false`; reviewed
emails are sent separately through per-request endpoints. The table also
supports adding an approved artist with a draft to the event's requests.
Type 2 showcase performer lists use the separate event-performers API.

## Where Relational Data Is Used

Primary relational usage is concentrated in a few places:

- `src/artists/index.njk`
  - artist listing page
- `src/artists/artist.11ty.js`
  - artist detail pages
- `src/crew/index.njk`
  - crew listing page
- `src/crew/profile.11ty.js`
  - crew detail pages
- `src/gallery/gallery.11ty.js`
  - gallery pages use relational event/profile metadata plus media-server manifest listings
  - root event gallery pages may render an embedded YouTube video sourced from `events.youtube_embed_url`
- `src/perform.njk`
  - performer registration start + token-backed submission page

The rest of the site is mostly static Nunjucks templates.

## Normalized Data Shape

`lib/data/loadEmomData.js` returns Eleventy-facing normalized data that currently includes:

- `artistPages`
- `artistPagesSorted`
- `volunteerPages`
- `volunteerPagesSorted`
- `eventsByGalleryUrl`
- `galleries`
- `currentYear`

Compatibility notes:

- artist detail/index templates use `artistPage.artist` as an alias for `artistPage.profile`
- volunteer pages use `volunteerPage.profile`
- role cross-links are already attached in the loader:
  - artist pages may have `volunteerProfile`
  - volunteer pages may have `artistProfile`
- gallery event metadata includes optional `YouTubeEmbedURL` on `eventsByGalleryUrl` entries
  - accepted DB inputs include watch/share/embed/shorts/live URLs, raw 11-char IDs, or pasted iframe HTML
  - rendering normalizes valid values to `https://www.youtube-nocookie.com/embed/<VIDEO_ID>`
  - if normalization fails, gallery pages render an `Open event video` fallback link
- public artist pages are filtered to approved, currently visible, non-expired profiles
- normalized artist profiles include optional `suburb` and `isLocationPublic`; the public location line requires both a suburb and public consent

## Shared Rendering Code

Shared profile-page rendering helpers live in:

- `lib/render/profilePage.js`

That module currently handles:

- HTML escaping
- profile image rendering using media-server thumbnail URLs
- public bio rendering
- social link rendering
- contact line rendering
- public artist location rendering when `isLocationPublic` is true and `suburb` is present

Route generators should stay thin and keep only section-specific layout/content.

## Media And Gallery Manifest

The gallery system is hybrid:

- relational metadata comes from Postgres
- media inventory comes from a gallery manifest at build time
  - default URL is `${MEDIA_BASEURL}/.well-known/gallery-manifest.json`
  - optional local fallback file path via `MEDIA_MANIFEST_PATH`
  - URLs are built from `MEDIA_BASEURL` (default `https://media.emom.me:909`)
- thumbnails are generated and hosted by the media server, not by the Eleventy build
  - thumbnail paths live under `/thumbs/`
  - `/thumbs/` mirrors the path structure under `/gallery/`
  - thumbnail filenames use size suffixes before `.jpg`: `.sm.jpg`, `.md.jpg`, `.lg.jpg`
  - gallery and profile pages use small thumbnails via `getThumbnailUrl("sm", imageUrl)`
  - gallery thumbnail display size is controlled by CSS and remains 150px in the current design
  - profile thumbnail display size is controlled by CSS and remains 250px in the current design

Relevant files:

- `lib/media/mediaserverfiles.js`
- `lib/media/thumbnailUrls.js`
- `lib/media/mediaBaseUrl.js`
- `src/_data/mediaserverfiles.js`
- `src/_data/media_baseurl.js`
- `src/gallery/gallery.11ty.js`

The `src/_data/` media files are Eleventy adapters. Keep shared media behavior in `lib/media/`; do not move media manifest parsing or thumbnail URL derivation into `src/_data/`.

## Current Site Sections

- `/`
  - home page in `src/index.njk`
- `/artists/`
  - artist list and artist detail pages
- `/crew/`
  - crew list and crew detail pages
- `/volunteer/`
  - simple contact prompt for prospective volunteers, separate from the `/crew/` profile section
- `/perform/`
  - performer registration page backed by `backend`
- `/gallery/`
  - gallery pages backed by media manifest + Postgres

## Backend And Workflows

The repo includes a Flask backend for the versioned API, staff area, writes,
and tokenized email workflows.

Primary files:

- `backend/app.py`
- `backend/db.py`
- `backend/performer_workflow.py`
- `backend/keila_workflow.py`
- `backend/contact_us_workflow.py`
- `backend/admin.py`
- `backend/jobs/`
- `assets/scripts/performer_registration_form.js`
- `src/perform.njk`

Current performer workflow capabilities:

- `POST /api/v1/artists/registration/start`
  - sends a 24-hour one-time registration link
- `GET /api/v1/artists/registration/session?token=...`
  - loads existing profile context, social platforms, and eligible Open Mic dates
- `POST /api/v1/artists/registration/submissions`
  - stores a moderated draft, social links, and requested dates
- `GET /api/v1/profiles/submissions/moderation/approve?token=...`
- `GET|POST /api/v1/profiles/submissions/moderation/deny?token=...`
- `GET /api/v1/events/performer-requests/availability/confirm?token=...`
- `GET /api/v1/events/performer-requests/availability/cancel?token=...`
- `GET|POST /api/v1/events/performer-selections/admin?token=...`
- `GET|POST /api/v1/events/performer-selections/backup?token=...`

Current workflow notes:

- performer registration is email-link driven
- staff links create a 12-hour database-backed admin session
- administrators have full access; moderators have moderation and standby access
- existing profiles are matched by email first, then exact case-insensitive stage name as a fallback
- session prefill prefers the latest relevant submission for that email, including approved drafts when needed
- moderator emails include both the existing live profile snapshot and the submitted draft
- staff login and public action links are single-use
- availability, moderation, and lineup-selection notifications are sent by standalone backend jobs
- SMTP delivery is relayed to `mail.f8.com.au` via backend environment variables, not local `sendmail`
- `event_performer_selections` is the pre-event Open Mic lineup source of truth; `performances` holds checked-in Open Mic performers and ordered type 2 showcase lists

## Migrations

Database migrations currently live in `db/migrations/`.

Notable migrations in the repo:

- `2026-03-23-profiles-refactor.sql`
- `2026-03-23-profile-privacy-columns.sql`
- `2026-03-23-profile-bios.sql`
- `2026-04-01-performer-workflow.sql`
- `2026-04-01-backfill-existing-artist-approvals.sql`
- `2026-04-01-performer-workflow-grants.sql`
- `2026-04-01-standard-role-grants.sql`
- `2026-04-02-profile-id-defaults.sql`
- `2026-04-04-availability-reminder-tracking.sql`
- `2026-04-04-admin-selection-workflow.sql`
- `2026-04-05-cooldown-backup-status.sql`
- `2026-04-15-standby-reserve-status.sql`
- `2026-04-16-profile-submission-additional-info.sql`
- `2026-04-16-social-platform-input-metadata.sql`
- `2026-04-17-admin-selection-locks.sql`
- `2026-04-17-events-youtube-embed.sql`
- `2026-04-20-action-tokens-drop-type-check.sql`
- `2026-04-20-newsletter-action-tokens.sql`
- `2026-04-21-prod-catchup.sql`
- `2026-04-22-newsletter-subscribe-grants.sql`
- `2026-04-25-volunteer-workflow.sql`
- `2026-04-26-volunteer-general-roles.sql`
- `2026-05-01-sync-identity-sequences.sql`
- `2026-07-29-backend-api-v1-and-admin.sql`
- `2026-11-20-profiles-add-suburb.sql`

Despite its filename, `2026-03-23-profile-bios.sql` currently moves bio fields onto `profile_roles` and drops the old `profiles.bio` / `profiles.is_bio_public` columns.

The 2026-04 migrations add the performer workflow schema, grants, reminder tracking, the original lineup-selection flow, and identity/default improvements for older integer-key tables.

## Roles And DB Access

The standard DB roles currently expected by the repo are:

- `emom_site_reader`
- `emom_site_admin`
- `emom_forms_writer`

`DB_SETUP.md` is the current source for:

- role creation
- grants on current tables
- default privileges for future tables/sequences
- local SSH tunnel usage

The backend should use `emom_forms_writer`.

## Operational Docs

For performer-workflow continuity and diagrams, check:

- `PERFORMER_WORKFLOW_FLOW.md`
- `BACKEND.md`
- `API.md`
- `DB_SETUP.md`

## Docs Drift

The older memory-bank and Copilot docs are partly stale. In particular:

- they may describe CSV-era assumptions that no longer apply
- they may not reflect the `profiles` / `profile_roles` model
- they may not mention the `/crew/` section or the shared profile-page renderer

When updating documentation, verify against:

- `db/schema.sql`
- `lib/data/loadEmomData.js`
- `lib/media/`
- `lib/render/profilePage.js`
- `backend/performer_workflow.py`
- `backend/keila_workflow.py`
- `backend/contact_us_workflow.py`
- `API.md`
- `src/_data/`
- `src/artists/`
- `src/crew/`
- `src/gallery/`
- `src/perform.njk`

## Notes For Future Agents

- Keep the site statically generated unless there is an explicit architectural change
- Prefer extending the normalized loader and shared render helpers over duplicating section logic
- Preserve the `src/_data` versus `lib` boundary: `src/_data` should stay as Eleventy glue, while reusable data, media, and rendering behavior should live under `lib`
- Do not assume public artist visibility is unconditional; loader output is now approval/visibility filtered
- For Open Mic events, use `event_performer_selections` for planned lineups and `performances` for checked-in performers; type 2 showcase lists are written directly to `performances`
- The performer workflow is in active development; check `REGO_STATUS.md` and `PERFORMER_WORKFLOW_FLOW.md` before changing it
- Treat `/volunteer/` and `/crew/` as different things:
  - `/volunteer/` is the prospective-volunteer contact page
  - `/crew/` is the public volunteer profile section
