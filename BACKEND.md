# Backend Guide

The Eleventy site remains static. Runtime APIs, staff pages, Postgres writes,
email actions, Keila integration, and scheduled workflow jobs live in
`backend/`.

## Structure

- `backend/app.py` creates the Flask application.
- `backend/admin.py` owns staff authentication, browser pages, authorization,
  and `/api/v1/admin` routes.
- `backend/performer_workflow.py` owns current profile-submission and event
  lineup domain behavior.
- `backend/keila_workflow.py` owns newsletter and Keila behavior.
- `backend/contact_us_workflow.py` owns contact-message delivery.
- `backend/profile_qr.py` owns public artist-profile QR downloads and scan tracking.
- `backend/calendar.py` owns the public iCalendar feed at `/calendar.ics`.
- `backend/jobs/` contains standalone scheduled commands.
- `backend/templates/admin/` contains the server-rendered staff shell.

The admin lineup page is served at `/admin/events/<event_id>/lineup/` and is
client-rendered by `assets/scripts/admin.js`. For Open Mic events, it shows
performer contact and social links, request and play counts, status, and the
last availability reminder. Administrators select one or more rows, then use
Actions to set a status, send an email, or remove requests. Status changes save
immediately through the lineup API, which validates selected slots and records
direct admin availability overrides. Emails are separate actions, sent only
after an administrator reviews or edits the message. The Add performer search
can add an approved artist with a draft to the event's requests.
`event_performer_selections` remains separate from actual `performances`.

For curated showcase events (type 2), the same page edits an ordered performer
list. Saving it writes `performances`, grants the artist role, and makes each
listed profile approved and index-visible on the next Eleventy build. This
publication does not wait for stage-manager check-in.

Reusable site read behavior remains under `lib/`; Eleventy adapters remain
thin under `src/_data/`.

## Local Run

Install dependencies:

```bash
python -m pip install -r backend/requirements.txt
```

Run:

```bash
python -m flask --app backend.app run --host 127.0.0.1 --port 5001
```

The nginx production contract proxies `/api/v1/`, `/admin/`,
`/perform/availability/`, and `/newsletter/confirm/` to this process.

## Required Environment

- Postgres: `DATABASE_URL` or standard `PG*` variables
- `PUBLIC_SITE_BASE_URL`
- `API_ALLOWED_ORIGINS`
- `EMAIL_FROM`
- `SMTP_HOST`
- `SMTP_PORT`
- `STAFF_LOGIN_TOKEN_TTL_MINUTES` (default `15`)
- `STAFF_SESSION_TTL_HOURS` (default `12`)
- `PASSKEY_RP_ID` (default `emom.me`)
- `PASSKEY_ORIGINS` (comma-separated HTTPS origins; defaults to `PUBLIC_SITE_BASE_URL`)
- `LINEUP_SELECTION_LOCK_MINUTES` (default `30`)
- `app_settings.qr_tracking_retention_days` controls QR event retention (default `90` days)
- Keila variables documented in `deploy/etc/emom/backend.env.example`

## Staff Security

Staff request a one-time email link. A valid 15-minute `staff_login` token is
consumed to create a revocable, database-backed 12-hour session. The opaque
session cookie is Secure, HttpOnly, and SameSite=Lax. Mutations also require a
session-bound CSRF token.

Staff eligibility is checked on every request. Administrators receive all
capabilities; moderators receive profile-moderation and standby-promotion
capabilities. Staff must retain a person profile and volunteer role.

Staff can register one or more WebAuthn passkeys from the admin header and use
them for routine login. Email links remain available for recovery. Passkey
challenges are single-use and expire after five minutes.

Profile moderation decisions can include an edited approval or denial message
and a subset of requested dates. Social links and previous performance titles
are shown on the moderation page. Unselected dates are withdrawn, while the
remaining dates are included in the approval workflow.

Event deletion is available to administrators only for future events through
the admin interface. Past events are treated as historical records and cannot
be deleted there. An exceptional historical deletion—particularly one with
galleries or performances—requires deliberate database-level intervention
after reviewing its dependent records.

## Deployment

Apply `db/migrations/2026-07-29-backend-api-v1-and-admin.sql` before starting
the new service. The migration is intentionally one-way and removes obsolete
workflow tokens.

Apply `db/migrations/2026-08-12-profile-qr-tracking.sql` before deploying QR
tracking, then schedule `python -m backend.jobs.purge_profile_qr_events` daily.

Apply `db/migrations/2026-11-20-profiles-add-suburb.sql` before deploying the
suburb-enabled registration form and backend. It adds `suburb` and
`is_location_public` to `profiles` and `profile_submission_drafts`; location
visibility defaults to false.

Install:

- `deploy/systemd/emom-backend.service`
- `deploy/nginx/emom-backend.conf`
- an environment file based on `deploy/etc/emom/backend.env.example`

Validate nginx, reload it, and restart `emom-backend`. There is no
legacy compatibility layer.

## WSL/Debian notes

Some parts of Python are not installed on Debian by default, so you need to do the following before
you do anything else:

```bash
apt-get install python3 python3-dev python3-pip python-is-python3
python3 -m venv venv/local
```

This will create a virtual environment which is where all python packages will be created.

Now add the following to your `.bashrc`:

```bash
export VIRTUAL_ENV_DISABLE_PROMPT=1
source ~/venv/local/bin/activate
```
