import hashlib
import json
import os
import secrets
import base64
from datetime import datetime, timedelta, timezone
from functools import wraps
from urllib.parse import quote

from flask import Response, g, jsonify, make_response, redirect, render_template, request, stream_with_context

import backend.performer_workflow as workflow
from backend.db import connect
from backend.mailer import send_mail
from webauthn import generate_authentication_options, generate_registration_options
from webauthn import verify_authentication_response, verify_registration_response
from webauthn.helpers import options_to_json
from webauthn.helpers.parse_authentication_credential_json import parse_authentication_credential_json
from webauthn.helpers.parse_registration_credential_json import parse_registration_credential_json
from webauthn.helpers.structs import AuthenticatorSelectionCriteria, ResidentKeyRequirement, UserVerificationRequirement

STAFF_LOGIN_ACTION = "staff_login"
SESSION_COOKIE = "emom_staff_session"
CSRF_COOKIE = "emom_staff_csrf"
PASSKEY_CHALLENGE_COOKIE = "emom_staff_passkey_challenge"

# TODO Split into multiple files. This one is way too big.
# TODO Move database queries into their own library files.

def now_utc():
    return datetime.now(timezone.utc)


def hash_secret(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def api_data(data, status=200):
    return jsonify({"data": data}), status


def api_error(code, message, status=400):
    return jsonify({"error": {"code": code, "message": message}}), status
def parse_admin_event_datetime(value, event_timezone):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("Start/end time could not be read; use the date/time picker or the YYYY-MM-DD HH:MM format.")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=event_timezone)
    return parsed
def validate_admin_event_times(starts_at, ends_at):
    if not starts_at or not ends_at:
        return
    if ends_at <= starts_at:
        raise ValueError("End time must be after the start time.")
    if ends_at - starts_at > timedelta(days=1):
        raise ValueError("End time must be within 24 hours of the start time.")


def normalize_next_path(value, default="/admin/"):
    value = (value or "").strip()
    if not (value.startswith("/admin/") or value == "/live/stagemanager") or value.startswith("//"):
        return default
    return value


def get_staff_login_ttl_minutes():
    return positive_int_env("STAFF_LOGIN_TOKEN_TTL_MINUTES", 15)


def get_staff_session_ttl_hours():
    return positive_int_env("STAFF_SESSION_TTL_HOURS", 12)


def positive_int_env(name, default):
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer.") from exc
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer.")
    return value


def get_passkey_rp_id():
    return (os.getenv("PASSKEY_RP_ID") or "emom.me").strip()


def get_passkey_origins():
    configured = os.getenv("PASSKEY_ORIGINS") or os.getenv("PUBLIC_SITE_BASE_URL") or "https://sydney.emom.me"
    return [origin.strip().rstrip("/") for origin in configured.split(",") if origin.strip()]


def b64url(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def raw_b64url(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def create_staff_session(cursor, profile_id):
    raw_session = secrets.token_urlsafe(32)
    raw_csrf = secrets.token_urlsafe(32)
    expires_at = now_utc() + timedelta(hours=get_staff_session_ttl_hours())
    cursor.execute(
        """INSERT INTO staff_sessions
           (session_token_hash, csrf_token_hash, profile_id, expires_at)
           VALUES (%s, %s, %s, %s)""",
        (hash_secret(raw_session), hash_secret(raw_csrf), profile_id, expires_at),
    )
    return raw_session, raw_csrf, expires_at


def session_response(raw_session, raw_csrf, expires_at, next_path):
    response = make_response(redirect(next_path))
    max_age = max(1, int((expires_at - now_utc()).total_seconds()))
    response.set_cookie(SESSION_COOKIE, raw_session, max_age=max_age, secure=True, httponly=True, samesite="Lax", path="/")
    response.set_cookie(CSRF_COOKIE, raw_csrf, max_age=max_age, secure=True, httponly=False, samesite="Lax", path="/")
    return response


def store_passkey_challenge(cursor, challenge, purpose, profile_id=None):
    value = b64url(challenge)
    cursor.execute(
        "INSERT INTO staff_passkey_challenges (challenge, purpose, profile_id, expires_at) VALUES (%s, %s, %s, %s)",
        (value, purpose, profile_id, now_utc() + timedelta(minutes=5)),
    )
    return value


def consume_passkey_challenge(cursor, value, purpose):
    cursor.execute(
        """UPDATE staff_passkey_challenges SET used_at = now()
           WHERE challenge = %s AND purpose = %s AND used_at IS NULL AND expires_at > now()
           RETURNING profile_id""",
        (value, purpose),
    )
    row = cursor.fetchone()
    if not row:
        raise ValueError("This passkey challenge is invalid, expired, or already used.")
    return row[0]


def find_staff_by_email(cursor, email):
    cursor.execute(
        """
        SELECT p.id, p.email, p.display_name, p.is_admin, p.is_moderator
        FROM profiles p
        WHERE lower(p.email) = lower(%s)
          AND p.profile_type = 'person'
          AND (p.is_admin = true OR p.is_moderator = true)
          AND EXISTS (
            SELECT 1 FROM profile_roles pr
            WHERE pr.profile_id = p.id AND pr.role = 'volunteer'
          )
        ORDER BY p.id
        """,
        (email,),
    )
    rows = cursor.fetchall()
    if len(rows) > 1:
        raise ValueError("Multiple staff profiles use that email address.")
    if not rows:
        return None
    row = rows[0]
    return {
        "profile_id": row[0],
        "email": row[1],
        "display_name": row[2],
        "is_admin": bool(row[3]),
        "is_moderator": bool(row[4]),
    }


def create_staff_login_token(
    cursor,
    staff,
    *,
    next_path="/admin/",
    draft_id=None,
    event_id=None,
):
    raw_token = secrets.token_urlsafe(32)
    expires_at = now_utc() + timedelta(minutes=get_staff_login_ttl_minutes())
    cursor.execute(
        """
        INSERT INTO action_tokens
          (token_hash, action_type, email, profile_id, draft_id, event_id, expires_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            hash_secret(raw_token),
            STAFF_LOGIN_ACTION,
            staff["email"],
            staff["profile_id"],
            draft_id,
            event_id,
            expires_at,
        ),
    )
    return raw_token, expires_at, normalize_next_path(next_path)


def build_staff_login_url(raw_token, next_path="/admin/"):
    base_url = (os.getenv("PUBLIC_SITE_BASE_URL") or "").rstrip("/")
    if not base_url:
        raise ValueError("PUBLIC_SITE_BASE_URL must be configured.")
    return (
        f"{base_url}/admin/login/verify/?token={quote(raw_token, safe='')}"
        f"&next={quote(normalize_next_path(next_path), safe='/')}"
    )


def send_staff_login_email(staff, raw_token, expires_at, next_path="/admin/"):
    url = build_staff_login_url(raw_token, next_path)
    send_mail(
        staff["email"],
        "sydney.emom | staff access link",
        (
            "Use this one-time link to sign in to the sydney.emom admin area:\n\n"
            f"{url}\n\n"
            f"This link expires at {expires_at.astimezone().strftime('%H:%M:%S on %d/%m/%y')}.\n"
        ),
    )


def load_staff_session():
    raw_session = request.cookies.get(SESSION_COOKIE)
    if not raw_session:
        return None
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT
                  s.id, s.profile_id, s.csrf_token_hash, s.expires_at,
                  p.email, p.display_name, p.is_admin, p.is_moderator
                FROM staff_sessions s
                JOIN profiles p ON p.id = s.profile_id
                WHERE s.session_token_hash = %s
                  AND s.revoked_at IS NULL
                  AND s.expires_at > now()
                  AND p.profile_type = 'person'
                  AND (p.is_admin = true OR p.is_moderator = true)
                  AND EXISTS (
                    SELECT 1 FROM profile_roles pr
                    WHERE pr.profile_id = p.id AND pr.role = 'volunteer'
                  )
                """,
                (hash_secret(raw_session),),
            )
            row = cursor.fetchone()
            if not row:
                return None
            cursor.execute(
                "UPDATE staff_sessions SET last_seen_at = now() WHERE id = %s",
                (row[0],),
            )
    return {
        "session_id": row[0],
        "profile_id": row[1],
        "csrf_token_hash": row[2],
        "expires_at": row[3],
        "email": row[4],
        "display_name": row[5],
        "is_admin": bool(row[6]),
        "is_moderator": bool(row[7]),
    }


def require_staff(*, admin=False, moderator=False, api=True):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            staff = load_staff_session()
            if not staff:
                if api:
                    return api_error("authentication_required", "Staff authentication is required.", 401)
                next_path = quote(request.full_path.rstrip("?"), safe="/?=&")
                return redirect(f"/admin/login/?next={next_path}")
            if admin and not staff["is_admin"]:
                if api:
                    return api_error("admin_required", "Administrator access is required.", 403)
                return render_template("admin/error.html", staff=staff, message="Administrator access is required."), 403
            if moderator and not (staff["is_admin"] or staff["is_moderator"]):
                if api:
                    return api_error("moderator_required", "Moderator access is required.", 403)
                return render_template("admin/error.html", staff=staff, message="Moderator access is required."), 403
            g.staff = staff
            return view(*args, **kwargs)

        return wrapped

    return decorator


def require_csrf():
    raw_csrf = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token")
    cookie_csrf = request.cookies.get(CSRF_COOKIE)
    if not raw_csrf or not cookie_csrf or not secrets.compare_digest(raw_csrf, cookie_csrf):
        return api_error("csrf_failed", "The security token is missing or invalid.", 403)
    if not secrets.compare_digest(hash_secret(raw_csrf), g.staff["csrf_token_hash"]):
        return api_error("csrf_failed", "The security token is missing or invalid.", 403)
    return None


def register_admin_routes(app):
    @app.post("/api/v1/admin/passkeys/login/options")
    def passkey_login_options():
        payload = request.get_json(silent=True) or {}
        next_path = normalize_next_path(payload.get("next"))
        options = generate_authentication_options(
            rp_id=get_passkey_rp_id(),
            user_verification=UserVerificationRequirement.PREFERRED,
        )
        challenge = b64url(options.challenge)
        with connect() as connection:
            with connection.cursor() as cursor:
                store_passkey_challenge(cursor, options.challenge, "authentication")
        response = make_response(jsonify({"data": json.loads(options_to_json(options))}), 200)
        response.delete_cookie(PASSKEY_CHALLENGE_COOKIE, path="/admin/")
        response.set_cookie(PASSKEY_CHALLENGE_COOKIE, challenge, max_age=300, secure=True, httponly=True, samesite="Lax", path="/")
        response.headers["X-Admin-Next"] = next_path
        return response

    @app.post("/api/v1/admin/passkeys/login/verify")
    def passkey_login_verify():
        payload = request.get_json(silent=True) or {}
        challenge = request.cookies.get(PASSKEY_CHALLENGE_COOKIE)
        next_path = normalize_next_path(payload.get("next"))
        if not challenge or not payload.get("credential"):
            return api_error("invalid_passkey_request", "A passkey challenge and credential are required.")
        try:
            with connect() as connection:
                with connection.cursor() as cursor:
                    consume_passkey_challenge(cursor, challenge, "authentication")
                    credential = parse_authentication_credential_json(payload["credential"])
                    cursor.execute(
                        """SELECT id, profile_id, public_key, sign_count FROM staff_passkey_credentials
                           WHERE credential_id = %s AND revoked_at IS NULL""",
                        (b64url(credential.raw_id),),
                    )
                    row = cursor.fetchone()
                    if not row:
                        raise ValueError("This passkey is not registered.")
                    verification = verify_authentication_response(
                        credential=credential,
                        expected_challenge=raw_b64url(challenge),
                        expected_rp_id=get_passkey_rp_id(),
                        expected_origin=get_passkey_origins(),
                        credential_public_key=raw_b64url(row[2]),
                        credential_current_sign_count=row[3],
                        require_user_verification=False,
                    )
                    cursor.execute(
                        "UPDATE staff_passkey_credentials SET sign_count = %s, last_used_at = now() WHERE id = %s",
                        (verification.new_sign_count, row[0]),
                    )
                    raw_session, raw_csrf, expires_at = create_staff_session(cursor, row[1])
            response = session_response(raw_session, raw_csrf, expires_at, next_path)
            response.delete_cookie(PASSKEY_CHALLENGE_COOKIE, path="/")
            return response
        except ValueError as exc:
            return api_error("passkey_verification_failed", str(exc), 400)
        except Exception:
            app.logger.exception("Passkey authentication failed")
            return api_error("passkey_verification_failed", "The passkey could not be verified.", 400)

    @app.post("/api/v1/admin/passkeys/registration/options")
    @require_staff()
    def passkey_registration_options():
        options = generate_registration_options(
            rp_id=get_passkey_rp_id(),
            rp_name="sydney.emom",
            user_id=str(g.staff["profile_id"]).encode("utf-8"),
            user_name=g.staff["email"],
            user_display_name=g.staff["display_name"],
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED,
                user_verification=UserVerificationRequirement.PREFERRED,
            ),
        )
        challenge = b64url(options.challenge)
        with connect() as connection:
            with connection.cursor() as cursor:
                store_passkey_challenge(cursor, options.challenge, "registration", g.staff["profile_id"])
        response = make_response(jsonify({"data": json.loads(options_to_json(options))}), 200)
        response.delete_cookie(PASSKEY_CHALLENGE_COOKIE, path="/admin/")
        response.set_cookie(PASSKEY_CHALLENGE_COOKIE, challenge, max_age=300, secure=True, httponly=True, samesite="Lax", path="/")
        return response

    @app.post("/api/v1/admin/passkeys/registration/verify")
    @require_staff()
    def passkey_registration_verify():
        payload = request.get_json(silent=True) or {}
        challenge = request.cookies.get(PASSKEY_CHALLENGE_COOKIE)
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        try:
            credential = parse_registration_credential_json(payload["credential"])
            with connect() as connection:
                with connection.cursor() as cursor:
                    profile_id = consume_passkey_challenge(cursor, challenge, "registration")
                    if profile_id != g.staff["profile_id"]:
                        raise ValueError("This passkey challenge belongs to another staff session.")
                    verification = verify_registration_response(
                        credential=credential,
                        expected_challenge=raw_b64url(challenge),
                        expected_rp_id=get_passkey_rp_id(),
                        expected_origin=get_passkey_origins(),
                        require_user_verification=False,
                    )
                    cursor.execute(
                        """INSERT INTO staff_passkey_credentials
                           (profile_id, credential_id, public_key, sign_count, transports, label)
                           VALUES (%s, %s, %s, %s, %s, %s)""",
                        (g.staff["profile_id"], b64url(verification.credential_id), b64url(verification.credential_public_key), verification.sign_count, json.dumps(payload.get("transports") or []), str(payload.get("label") or "Passkey")[:100]),
                    )
            response = make_response(jsonify({"data": {"message": "Passkey registered."}}), 201)
            response.delete_cookie(PASSKEY_CHALLENGE_COOKIE, path="/")
            return response
        except (KeyError, TypeError, ValueError) as exc:
            return api_error("passkey_registration_failed", str(exc), 400)

    @app.get("/api/v1/admin/passkeys")
    @require_staff()
    def list_passkeys():
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT id, label, created_at, last_used_at FROM staff_passkey_credentials WHERE profile_id = %s AND revoked_at IS NULL ORDER BY created_at", (g.staff["profile_id"],))
                return api_data([{"id": row[0], "label": row[1], "created_at": row[2].isoformat(), "last_used_at": row[3].isoformat() if row[3] else None} for row in cursor.fetchall()])

    @app.delete("/api/v1/admin/passkeys/<int:credential_id>")
    @require_staff()
    def revoke_passkey(credential_id):
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        with connect() as connection:
            with connection.cursor() as cursor:
                if g.staff["is_admin"]:
                    cursor.execute("UPDATE staff_passkey_credentials SET revoked_at = now() WHERE id = %s AND revoked_at IS NULL", (credential_id,))
                else:
                    cursor.execute("UPDATE staff_passkey_credentials SET revoked_at = now() WHERE id = %s AND profile_id = %s AND revoked_at IS NULL", (credential_id, g.staff["profile_id"]))
                if cursor.rowcount != 1:
                    return api_error("passkey_not_found", "Passkey not found.", 404)
        return "", 204

    @app.get("/admin/login/")
    def admin_login_page():
        return render_template(
            "admin/login.html",
            next_path=normalize_next_path(request.args.get("next")),
        )

    @app.get("/admin/login/verify/")
    def admin_login_verify():
        raw_token = (request.args.get("token") or "").strip()
        next_path = normalize_next_path(request.args.get("next"))
        if not raw_token:
            return render_template("admin/error.html", message="The staff login link is missing."), 400
        try:
            with connect() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """
                        SELECT id, profile_id, expires_at, used_at
                        FROM action_tokens
                        WHERE token_hash = %s AND action_type = %s
                        """,
                        (hash_secret(raw_token), STAFF_LOGIN_ACTION),
                    )
                    token_row = cursor.fetchone()
                    if not token_row or token_row[3] is not None or token_row[2] <= now_utc():
                        raise ValueError("This staff login link is invalid, expired, or already used.")
                    cursor.execute(
                        """
                        SELECT id, email, display_name, is_admin, is_moderator
                        FROM profiles
                        WHERE id = %s
                          AND profile_type = 'person'
                          AND (is_admin = true OR is_moderator = true)
                          AND EXISTS (
                            SELECT 1 FROM profile_roles pr
                            WHERE pr.profile_id = profiles.id AND pr.role = 'volunteer'
                          )
                        """,
                        (token_row[1],),
                    )
                    staff_row = cursor.fetchone()
                    if not staff_row:
                        raise ValueError("This profile no longer has staff access.")
                    raw_session = secrets.token_urlsafe(32)
                    raw_csrf = secrets.token_urlsafe(32)
                    expires_at = now_utc() + timedelta(hours=get_staff_session_ttl_hours())
                    cursor.execute("UPDATE action_tokens SET used_at = now() WHERE id = %s", (token_row[0],))
                    cursor.execute(
                        """
                        INSERT INTO staff_sessions
                          (session_token_hash, csrf_token_hash, profile_id, expires_at)
                        VALUES (%s, %s, %s, %s)
                        """,
                        (hash_secret(raw_session), hash_secret(raw_csrf), staff_row[0], expires_at),
                    )
            response = make_response(redirect(next_path))
            max_age = get_staff_session_ttl_hours() * 60 * 60
            response.set_cookie(
                SESSION_COOKIE,
                raw_session,
                max_age=max_age,
                secure=True,
                httponly=True,
                samesite="Lax",
                path="/",
            )
            response.set_cookie(
                CSRF_COOKIE,
                raw_csrf,
                max_age=max_age,
                secure=True,
                httponly=False,
                samesite="Lax",
                path="/",
            )
            return response
        except ValueError as exc:
            return render_template("admin/error.html", message=str(exc)), 400

    @app.post("/api/v1/admin/login-links")
    def request_admin_login_link():
        payload = request.get_json(silent=True) or {}
        email = str(payload.get("email") or "").strip().lower()
        next_path = normalize_next_path(payload.get("next"))
        if not email or "@" not in email:
            return api_error("invalid_email", "A valid email address is required.")
        with connect() as connection:
            with connection.cursor() as cursor:
                staff = find_staff_by_email(cursor, email)
                if staff:
                    raw_token, expires_at, next_path = create_staff_login_token(
                        cursor, staff, next_path=next_path
                    )
            if staff:
                send_staff_login_email(staff, raw_token, expires_at, next_path)
        return api_data(
            {"message": "If that email belongs to a staff profile, a login link has been sent."},
            202,
        )

    @app.get("/api/v1/admin/session")
    @require_staff()
    def get_admin_session():
        return api_data(
            {
                "profile_id": g.staff["profile_id"],
                "display_name": g.staff["display_name"],
                "email": g.staff["email"],
                "is_admin": g.staff["is_admin"],
                "is_moderator": g.staff["is_moderator"],
                "expires_at": g.staff["expires_at"].isoformat(),
            }
        )

    @app.delete("/api/v1/admin/session")
    @require_staff()
    def delete_admin_session():
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE staff_sessions SET revoked_at = now() WHERE id = %s",
                    (g.staff["session_id"],),
                )
        response = make_response("", 204)
        response.delete_cookie(SESSION_COOKIE, path="/")
        response.delete_cookie(CSRF_COOKIE, path="/")
        return response

    @app.get("/admin/")
    @require_staff(api=False)
    def admin_dashboard_page():
        return render_template("admin/dashboard.html", staff=g.staff, active_tab="dashboard")

    @app.get("/admin/events/")
    @require_staff(moderator=True, api=False)
    def admin_events_page():
        return render_template("admin/events.html", staff=g.staff, active_tab="events")

    @app.get("/admin/locations/")
    @require_staff(admin=True, api=False)
    def admin_locations_page():
        return render_template("admin/locations.html", staff=g.staff, active_tab="events")

    @app.get("/admin/events/<int:event_id>/lineup/")
    @require_staff(admin=True, api=False)
    def admin_lineup_page(event_id):
        return render_template(
            "admin/lineup.html",
            staff=g.staff,
            active_tab="events",
            event_id=event_id,
        )

    @app.get("/admin/events/<int:event_id>/edit/")
    @require_staff(admin=True, api=False)
    def admin_event_edit_page(event_id):
        return render_template(
            "admin/event_edit.html",
            staff=g.staff,
            active_tab="events",
            event_id=event_id,
        )

    @app.get("/admin/events/new/")
    @require_staff(admin=True, api=False)
    def admin_new_event_page():
        return render_template(
            "admin/event_edit.html",
            staff=g.staff,
            active_tab="events",
            event_id=None,
        )

    @app.get("/admin/events/<int:event_id>/standby/")
    @require_staff(moderator=True, api=False)
    def admin_standby_page(event_id):
        return render_template(
            "admin/standby.html",
            staff=g.staff,
            active_tab="events",
            event_id=event_id,
        )

    @app.get("/admin/profiles/")
    @require_staff(moderator=True, api=False)
    def admin_profiles_page():
        return render_template("admin/profiles.html", staff=g.staff, active_tab="profiles")

    @app.get("/admin/profiles/submissions/<int:draft_id>/")
    @require_staff(moderator=True, api=False)
    def admin_profile_submission_page(draft_id):
        return render_template(
            "admin/submission.html",
            staff=g.staff,
            active_tab="profiles",
            draft_id=draft_id,
        )

    register_admin_api_routes(app)


def register_admin_api_routes(app):
    @app.get("/api/v1/admin/dashboard")
    @require_staff(moderator=True)
    def admin_dashboard():
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT COUNT(*) FROM profile_submission_drafts WHERE status = 'pending'")
                pending_profiles = cursor.fetchone()[0]
                cursor.execute(
                    """
                    SELECT et.id, et.description, COUNT(e.id)
                    FROM event_types et
                    LEFT JOIN events e
                      ON e.type_id = et.id
                     AND e.event_date >= CURRENT_DATE
                    GROUP BY et.id, et.description
                    ORDER BY et.id
                    """
                )
                event_counts = [
                    {"type_id": row[0], "type_description": row[1], "count": row[2]}
                    for row in cursor.fetchall()
                ]
        return api_data({
            "pending_profile_submissions": pending_profiles,
            "event_counts": event_counts,
            "upcoming_events": sum(item["count"] for item in event_counts),
        })

    @app.get("/api/v1/admin/events")
    @require_staff(moderator=True)
    def admin_events():
        with connect() as connection:
            with connection.cursor() as cursor:
                events = workflow.get_upcoming_events(cursor)
        return api_data({"events": events})

    @app.get("/api/v1/admin/events/<int:event_id>")
    @require_staff(admin=True)
    def get_admin_event(event_id):
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT e.id, e.event_date, e.type_id, e.event_name, e.event_description, e.performance_slots,
                           e.starts_at, e.ends_at, e.timezone, e.location_id, l.name, l.address,
                           et.description
                    FROM events e
                    JOIN event_types et ON et.id = e.type_id
                    LEFT JOIN locations l ON l.id = e.location_id
                    WHERE e.id = %s
                    """,
                    (event_id,),
                )
                row = cursor.fetchone()
                if row:
                    cursor.execute(
                        """
                        SELECT p.id, COALESCE(p.display_name, perf.performer_display_name), p.email, p.contact_phone
                        FROM performances perf
                        LEFT JOIN profiles p ON p.id = perf.profile_id
                        WHERE perf.event_id = %s
                        ORDER BY perf.sort_order, perf.id
                        """,
                        (event_id,),
                    )
                    performers = [
                        {"profile_id": item[0], "display_name": item[1], "email": item[2], "contact_phone": item[3]}
                        for item in cursor.fetchall()
                    ]
                else:
                    performers = []
        if not row:
            return api_error("not_found", "Event not found.", 404)
        return api_data({
            "event_id": row[0],
            "event_date": row[1].isoformat(),
            "type_id": row[2],
            "event_name": row[3],
            "event_description": row[4] or "",
            "performance_slots": row[5],
            "starts_at": row[6].isoformat() if row[6] else None,
            "ends_at": row[7].isoformat() if row[7] else None,
            "timezone": row[8],
            "location_id": row[9],
            "location_name": row[10] or "",
            "location_address": row[11] or "",
            "type_description": row[12],
            "performers": performers,
        })

    @app.get("/api/v1/admin/event-types")
    @require_staff(admin=True)
    def admin_event_types():
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT id, description FROM event_types ORDER BY id")
                types = [{"id": row[0], "description": row[1]} for row in cursor.fetchall()]
        return api_data({"event_types": types})

    @app.get("/api/v1/admin/locations")
    @require_staff(admin=True)
    def admin_locations():
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT id, name, address FROM locations ORDER BY name, address, id")
                locations = [
                    {"id": row[0], "name": row[1], "address": row[2] or ""}
                    for row in cursor.fetchall()
                ]
        return api_data({"locations": locations})

    @app.post("/api/v1/admin/locations")
    @require_staff(admin=True)
    def create_admin_location():
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        payload = request.get_json(silent=True) or {}
        name = str(payload.get("name") or "").strip()
        address = str(payload.get("address") or "").strip() or None
        if not name:
            return api_error("invalid_location", "Location name is required.")
        with connect() as connection:
            with connection.cursor() as cursor:
                try:
                    cursor.execute(
                        "INSERT INTO locations (name, address) VALUES (%s, %s) RETURNING id",
                        (name, address),
                    )
                    location_id = cursor.fetchone()[0]
                except Exception as exc:
                    if "locations_name_address_key" in str(exc):
                        return api_error("duplicate_location", "That location already exists.", 409)
                    raise
        return api_data({"location_id": location_id, "message": "Location saved."}, 201)

    @app.put("/api/v1/admin/locations/<int:location_id>")
    @require_staff(admin=True)
    def update_admin_location(location_id):
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        payload = request.get_json(silent=True) or {}
        name = str(payload.get("name") or "").strip()
        address = str(payload.get("address") or "").strip() or None
        if not name:
            return api_error("invalid_location", "Location name is required.")
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE locations SET name = %s, address = %s WHERE id = %s RETURNING id",
                    (name, address, location_id),
                )
                if not cursor.fetchone():
                    return api_error("not_found", "Location not found.", 404)
        return api_data({"message": "Location saved."})

    @app.delete("/api/v1/admin/locations/<int:location_id>")
    @require_staff(admin=True)
    def delete_admin_location(location_id):
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT COUNT(*) FROM events WHERE location_id = %s", (location_id,))
                if cursor.fetchone()[0]:
                    return api_error("location_in_use", "This location is still assigned to one or more events.", 409)
                cursor.execute("DELETE FROM locations WHERE id = %s RETURNING id", (location_id,))
                if not cursor.fetchone():
                    return api_error("not_found", "Location not found.", 404)
        return make_response("", 204)

    @app.get("/api/v1/admin/profiles/search")
    @require_staff(admin=True)
    def search_admin_profiles():
        query = str(request.args.get("q") or "").strip()
        if len(query) < 2:
            return api_data({"profiles": []})
        artist_only = request.args.get("artist_only") == "1"
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT id, display_name, email, contact_phone
                    FROM profiles
                    WHERE (display_name ILIKE %s OR email ILIKE %s)
                      {'AND EXISTS (SELECT 1 FROM profile_roles ar WHERE ar.profile_id = profiles.id AND ar.role = \'artist\')' if artist_only else ''}
                    ORDER BY display_name, id
                    LIMIT 10
                    """,
                    (f"%{query}%", f"%{query}%"),
                )
                profiles = [
                    {"profile_id": item[0], "display_name": item[1], "email": item[2], "contact_phone": item[3]}
                    for item in cursor.fetchall()
                ]
        return api_data({"profiles": profiles})

    @app.get("/api/v1/admin/profiles/<int:profile_id>")
    @require_staff(admin=True)
    def get_admin_performer_profile(profile_id):
        with connect() as connection:
            with connection.cursor() as cursor:
                profile = workflow.get_manual_performer_profile(cursor, profile_id)
                if not profile:
                    return api_error("not_found", "Artist profile not found.", 404)
                cursor.execute(
                    """
                    SELECT id, event_name, event_date
                    FROM events
                    WHERE type_id = %s AND event_date > CURRENT_DATE
                    ORDER BY event_date, id
                    """,
                    (workflow.OPEN_MIC_EVENT_TYPE_ID,),
                )
                events = [
                    {"id": row[0], "event_name": row[1], "event_date": row[2].isoformat()}
                    for row in cursor.fetchall()
                ]
        profile["additional_info"] = None
        return api_data({"profile": workflow.serialize_profile(profile), "events": events, "image_url": profile["image_url"]})

    @app.get("/api/v1/admin/profiles/options")
    @require_staff(admin=True)
    def get_admin_performer_profile_options():
        with connect() as connection:
            with connection.cursor() as cursor:
                platforms = workflow.get_social_platforms(cursor)
                cursor.execute(
                    """
                    SELECT id, event_name, event_date
                    FROM events
                    WHERE type_id = %s AND event_date > CURRENT_DATE
                    ORDER BY event_date, id
                    """,
                    (workflow.OPEN_MIC_EVENT_TYPE_ID,),
                )
                events = [
                    {"id": row[0], "event_name": row[1], "event_date": row[2].isoformat()}
                    for row in cursor.fetchall()
                ]
        return api_data({"social_platforms": platforms, "events": events})

    def save_admin_performer_profile(profile_id=None):
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        try:
            payload = workflow.normalize_manual_profile_payload(request.get_json(silent=True) or {})
            with connect() as connection:
                with connection.cursor() as cursor:
                    profile = workflow.save_manual_performer_profile(
                        cursor,
                        payload=payload,
                        staff_profile_id=g.staff["profile_id"],
                        profile_id=profile_id,
                    )
            return api_data({"profile": workflow.serialize_profile(profile)}, 201 if profile_id is None else 200)
        except ValueError as exc:
            return api_error("profile_save_failed", str(exc))

    @app.post("/api/v1/admin/profiles")
    @require_staff(admin=True)
    def create_admin_performer_profile():
        return save_admin_performer_profile()

    @app.put("/api/v1/admin/profiles/<int:profile_id>")
    @require_staff(admin=True)
    def update_admin_performer_profile(profile_id):
        return save_admin_performer_profile(profile_id)

    @app.post("/api/v1/admin/events/<int:event_id>/lineup/performers")
    @require_staff(admin=True)
    def add_admin_lineup_performer(event_id):
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        payload = request.get_json(silent=True) or {}
        try:
            profile_id = int(payload.get("profile_id"))
        except (TypeError, ValueError):
            return api_error("invalid_performer", "A valid performer is required.")
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT type_id FROM events WHERE id = %s", (event_id,))
                event = cursor.fetchone()
                if not event:
                    return api_error("not_found", "Event not found.", 404)
                if event[0] != 1:
                    return api_error("invalid_event", "Lineup additions are only available for Open Mic events.")
                cursor.execute(
                    """
                    SELECT p.display_name, d.id
                    FROM profiles p
                    JOIN profile_roles pr ON pr.profile_id = p.id AND pr.role = 'artist'
                    JOIN LATERAL (
                      SELECT id FROM profile_submission_drafts
                      WHERE profile_id = p.id AND status IN ('pending', 'approved')
                      ORDER BY submitted_at DESC, id DESC LIMIT 1
                    ) d ON true
                    WHERE p.id = %s AND p.is_profile_approved
                    """,
                    (profile_id,),
                )
                performer = cursor.fetchone()
                if not performer:
                    return api_error("invalid_performer", "That performer cannot be added to the lineup.")
                cursor.execute(
                    """
                    INSERT INTO requested_dates (draft_id, event_id, status, availability_responded_at)
                    VALUES (%s, %s, 'availability_confirmed', now())
                    ON CONFLICT (draft_id, event_id) DO UPDATE
                      SET status = CASE WHEN requested_dates.status = 'availability_cancelled'
                                        THEN 'availability_confirmed' ELSE requested_dates.status END,
                          availability_responded_at = COALESCE(requested_dates.availability_responded_at, now())
                    RETURNING id
                    """,
                    (performer[1], event_id),
                )
                requested_date_id = cursor.fetchone()[0]
        return api_data({"display_name": performer[0], "requested_date_id": requested_date_id}, 201)

    @app.put("/api/v1/admin/events/<int:event_id>/performers")
    @require_staff(admin=True)
    def update_admin_event_performers(event_id):
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        payload = request.get_json(silent=True) or {}
        profile_ids = payload.get("profile_ids")
        if not isinstance(profile_ids, list):
            return api_error("invalid_performers", "A profile_ids list is required.")
        try:
            profile_ids = [int(profile_id) for profile_id in profile_ids]
        except (TypeError, ValueError):
            return api_error("invalid_performers", "Profile IDs must be integers.")
        if len(profile_ids) != len(set(profile_ids)):
            return api_error("invalid_performers", "A performer cannot be listed twice.")
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT type_id FROM events WHERE id = %s", (event_id,))
                event = cursor.fetchone()
                if not event:
                    return api_error("not_found", "Event not found.", 404)
                if event[0] != 2:
                    return api_error("invalid_event", "Performer lists are only available for type 2 events.")
                if profile_ids:
                    cursor.execute("SELECT id FROM profiles WHERE id = ANY(%s)", (profile_ids,))
                    found = {row[0] for row in cursor.fetchall()}
                    if found != set(profile_ids):
                        return api_error("invalid_performers", "One or more performers were not found.")
                cursor.execute("DELETE FROM performances WHERE event_id = %s AND profile_id IS NOT NULL", (event_id,))
                staff_profile_id = g.staff["profile_id"]
                for sort_order, profile_id in enumerate(profile_ids):
                    cursor.execute(
                        """INSERT INTO performances (event_id, profile_id, performer_display_name, sort_order)
                           SELECT %s, id, display_name, %s FROM profiles WHERE id = %s""",
                        (event_id, sort_order, profile_id),
                    )
                    # Showcase lineups (type 2) are curated, so an act goes live on
                    # the artist index as soon as they are added to the lineup,
                    # without waiting for event-day stage-manager check-in.
                    cursor.execute(
                        """INSERT INTO profile_roles (profile_id, role)
                           VALUES (%s, 'artist')
                           ON CONFLICT (profile_id, role) DO NOTHING""",
                        (profile_id,),
                    )
                    cursor.execute(
                        """UPDATE profiles
                           SET is_profile_approved = true,
                               is_profile_index_visible = true,
                               profile_visible_from = CASE
                                 WHEN profile_visible_from IS NULL OR profile_visible_from > CURRENT_DATE
                                   THEN CURRENT_DATE
                                 ELSE profile_visible_from
                               END,
                               profile_expires_on = GREATEST(profile_expires_on, CURRENT_DATE),
                               approved_at = COALESCE(approved_at, now()),
                               approved_by_profile_id = COALESCE(approved_by_profile_id, %s)
                           WHERE id = %s""",
                        (staff_profile_id, profile_id),
                    )
        return api_data({"message": "Performers saved."})

    @app.delete("/api/v1/admin/events/<int:event_id>")
    @require_staff(admin=True)
    def delete_admin_event(event_id):
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT event_date FROM events WHERE id = %s", (event_id,))
                event = cursor.fetchone()
                if not event:
                    return api_error("not_found", "Event not found.", 404)
                if event[0] <= datetime.now(timezone.utc).date():
                    return api_error(
                        "past_event_delete_forbidden",
                        "Past events cannot be deleted from the admin interface.",
                        409,
                    )
                cursor.execute("DELETE FROM events WHERE id = %s", (event_id,))
        return make_response("", 204)

    @app.put("/api/v1/admin/events/<int:event_id>")
    @require_staff(admin=True)
    def update_admin_event(event_id):
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        payload = request.get_json(silent=True) or {}
        event_date = str(payload.get("event_date") or "").strip()
        event_name = str(payload.get("event_name") or "").strip()
        event_description = str(payload.get("event_description") or "").strip()
        starts_at = str(payload.get("starts_at") or "").strip() or None
        ends_at = str(payload.get("ends_at") or "").strip() or None
        timezone_name = str(payload.get("timezone") or "Australia/Sydney").strip()
        location_id = payload.get("location_id") or None
        performance_slots = payload.get("performance_slots")
        try:
            from datetime import date
            date.fromisoformat(event_date)
            from zoneinfo import ZoneInfo
            event_timezone = ZoneInfo(timezone_name)
            starts_at = parse_admin_event_datetime(starts_at, event_timezone)
            ends_at = parse_admin_event_datetime(ends_at, event_timezone)
            validate_admin_event_times(starts_at, ends_at)
            type_id = int(payload.get("type_id"))
            performance_slots = int(performance_slots)
            if type_id not in (1, 2) or performance_slots <= 0:
                raise ValueError
        except ValueError as value_error:
            return api_error("invalid_event", str(value_error) or "Date, event type, and a positive number of performance slots are required.")
        except (TypeError, KeyError):
            return api_error("invalid_event", "Date, event type, and a positive number of performance slots are required.")
        if not event_name:
            return api_error("invalid_event", "Event name is required.")
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT COUNT(*)
                    FROM event_performer_selections
                    WHERE event_id = %s AND status = %s
                    """,
                    (event_id, workflow.LINEUP_STATUS_SELECTED),
                )
                if cursor.fetchone()[0] > performance_slots:
                    return api_error(
                        "invalid_event",
                        "Performance slots cannot be lower than the current number of selected performers.",
                    )
                cursor.execute(
                    """
                    UPDATE events
                    SET event_date = %s, type_id = %s, event_name = %s,
                        event_description = %s, performance_slots = %s,
                        starts_at = %s, ends_at = %s, timezone = %s, location_id = %s
                    WHERE id = %s
                    RETURNING id
                    """,
                    (event_date, type_id, event_name, event_description, performance_slots,
                     starts_at, ends_at, timezone_name, location_id, event_id),
                )
                if not cursor.fetchone():
                    return api_error("not_found", "Event not found.", 404)
        return api_data({"message": "Event saved."})

    @app.post("/api/v1/admin/events")
    @require_staff(admin=True)
    def create_admin_event():
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        payload = request.get_json(silent=True) or {}
        event_date = str(payload.get("event_date") or "").strip()
        event_name = str(payload.get("event_name") or "").strip()
        event_description = str(payload.get("event_description") or "").strip()
        starts_at = str(payload.get("starts_at") or "").strip() or None
        ends_at = str(payload.get("ends_at") or "").strip() or None
        timezone_name = str(payload.get("timezone") or "Australia/Sydney").strip()
        location_id = payload.get("location_id") or None
        performance_slots = payload.get("performance_slots")
        try:
            from datetime import date
            date.fromisoformat(event_date)
            from zoneinfo import ZoneInfo
            event_timezone = ZoneInfo(timezone_name)
            starts_at = parse_admin_event_datetime(starts_at, event_timezone)
            ends_at = parse_admin_event_datetime(ends_at, event_timezone)
            validate_admin_event_times(starts_at, ends_at)
            type_id = int(payload.get("type_id"))
            performance_slots = int(performance_slots)
            if type_id not in (1, 2) or performance_slots <= 0:
                raise ValueError
        except ValueError as value_error:
            return api_error("invalid_event", str(value_error) or "Date, event type, and a positive number of performance slots are required.")
        except (TypeError, KeyError):
            return api_error("invalid_event", "Date, event type, and a positive number of performance slots are required.")
        if not event_name:
            return api_error("invalid_event", "Event name is required.")
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO events (event_date, type_id, event_name, event_description, performance_slots,
                                        starts_at, ends_at, timezone, location_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (event_date, type_id, event_name, event_description, performance_slots,
                     starts_at, ends_at, timezone_name, location_id),
                )
                event_id = cursor.fetchone()[0]
        return api_data({"event_id": event_id, "message": "Event saved."}, 201)

    @app.get("/api/v1/admin/events/<int:event_id>/lineup")
    @require_staff(admin=True)
    def admin_event_lineup(event_id):
        with connect() as connection:
            with connection.cursor() as cursor:
                event = workflow.get_event_selection_context(cursor, event_id)
                candidates = workflow.get_lineup_selection_candidates(cursor, event_id)
        return api_data({"event": event, "candidates": candidates})

    @app.put("/api/v1/admin/events/<int:event_id>/lineup")
    @require_staff(admin=True)
    def save_admin_event_lineup(event_id):
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        payload = request.get_json(silent=True) or {}
        statuses = payload.get("statuses")
        if not isinstance(statuses, dict):
            return api_error("invalid_lineup", "A statuses object is required.")
        try:
            parsed_statuses = {int(key): str(value) for key, value in statuses.items()}
            allowed_statuses = {
                workflow.LINEUP_STATUS_REQUESTED,
                workflow.LINEUP_STATUS_AVAILABILITY_CONFIRMED,
                workflow.LINEUP_STATUS_SELECTED,
                workflow.LINEUP_STATUS_STANDBY,
                workflow.LINEUP_STATUS_RESERVE,
                workflow.LINEUP_STATUS_CANCELLED,
                workflow.LINEUP_STATUS_DECLINED,
            }
            if any(value not in allowed_statuses for value in parsed_statuses.values()):
                raise ValueError("One or more lineup statuses are invalid.")
            with connect() as connection:
                with connection.cursor() as cursor:
                    lock = workflow.acquire_lineup_selection_lock(
                        cursor,
                        event_id=event_id,
                        profile_id=g.staff["profile_id"],
                        lock_minutes=workflow.get_lineup_selection_lock_minutes(),
                    )
                    if not lock["acquired"]:
                        return api_error(
                            "lineup_locked",
                            "Another administrator is editing this lineup.",
                            409,
                        )
                    event = workflow.get_event_selection_context(cursor, event_id)
                    candidates = workflow.get_lineup_selection_candidates(cursor, event_id)
                    newly_selected = [
                        item["requested_date_id"]
                        for item in candidates
                        if parsed_statuses.get(item["requested_date_id"]) == workflow.LINEUP_STATUS_SELECTED
                        and not workflow.lineup_status_notification_sent(
                            cursor,
                            event_id=event_id,
                            candidate=item,
                            status=workflow.LINEUP_STATUS_SELECTED,
                        )
                    ]
                    workflow.save_lineup_selection(
                        cursor,
                        event_id=event_id,
                        admin_profile_id=g.staff["profile_id"],
                        candidates=candidates,
                        candidate_statuses=parsed_statuses,
                        performance_slots=event["performance_slots"],
                    )
                    workflow.release_lineup_selection_lock(
                        cursor,
                        event_id=event_id,
                        profile_id=g.staff["profile_id"],
                    )
            if payload.get("notify", True) is False:
                return api_data({"message": "Lineup saved without notifying performers."})

            if payload.get("progress") is True:
                selected_request_ids = set(newly_selected)

                @stream_with_context
                def notification_progress():
                    for candidate in candidates:
                        if candidate["requested_date_id"] not in selected_request_ids:
                            continue
                        try:
                            workflow.send_selected_performer_email(event, candidate)
                            with connect() as notification_connection:
                                with notification_connection.cursor() as notification_cursor:
                                    workflow.record_moderation_action(
                                        notification_cursor,
                                        draft_id=candidate["draft_id"],
                                        moderator_profile_id=g.staff["profile_id"],
                                        action=workflow.LINEUP_STATUS_SELECTED,
                                        reason="Automatic lineup notification",
                                        event_id=event_id,
                                        requested_date_id=candidate["requested_date_id"],
                                        notification_sent=True,
                                    )
                        except Exception:
                            app.logger.exception("Selected performer notification failed")
                            yield json.dumps({"type": "error", "email": candidate["email"]}) + "\n"
                            return
                        yield json.dumps({"type": "sent", "email": candidate["email"]}) + "\n"
                    yield json.dumps({"type": "complete", "message": "Lineup saved."}) + "\n"

                return Response(
                    notification_progress(),
                    mimetype="application/x-ndjson",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                )

            workflow.send_selected_performer_emails(event, candidates, newly_selected, g.staff["profile_id"])
            return api_data({"message": "Lineup saved."})
        except (TypeError, ValueError) as exc:
            return api_error("invalid_lineup", str(exc))

    @app.post("/api/v1/admin/events/<int:event_id>/lineup/preview")
    @require_staff(admin=True)
    def preview_admin_event_lineup(event_id):
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        payload = request.get_json(silent=True) or {}
        statuses = payload.get("statuses")
        if not isinstance(statuses, dict):
            return api_error("invalid_lineup", "A statuses object is required.")
        try:
            parsed_statuses = {int(key): str(value) for key, value in statuses.items()}
            if any(value not in {
                workflow.LINEUP_STATUS_REQUESTED,
                workflow.LINEUP_STATUS_AVAILABILITY_CONFIRMED,
                workflow.LINEUP_STATUS_SELECTED,
                workflow.LINEUP_STATUS_STANDBY,
                workflow.LINEUP_STATUS_RESERVE,
                workflow.LINEUP_STATUS_CANCELLED,
                workflow.LINEUP_STATUS_DECLINED,
            } for value in parsed_statuses.values()):
                raise ValueError("One or more lineup statuses are invalid.")
        except (TypeError, ValueError) as exc:
            return api_error("invalid_lineup", str(exc))
        with connect() as connection:
            with connection.cursor() as cursor:
                candidates = workflow.get_lineup_selection_candidates(cursor, event_id)
                recipients = [
                    {"display_name": item["display_name"], "email": item["email"]}
                    for item in candidates
                    if parsed_statuses.get(item["requested_date_id"]) == workflow.LINEUP_STATUS_SELECTED
                    and workflow.is_lineup_selection_candidate_eligible(item)
                    and not workflow.lineup_status_notification_sent(
                        cursor, event_id=event_id, candidate=item, status=workflow.LINEUP_STATUS_SELECTED
                    )
                ]
        unselected_emails = [
            item["email"]
            for item in candidates
            if item.get("email")
            and parsed_statuses.get(item["requested_date_id"]) != workflow.LINEUP_STATUS_SELECTED
        ]
        return api_data({"recipients": recipients, "unselected_emails": unselected_emails})

    @app.post("/api/v1/admin/events/<int:event_id>/lineup/lock")
    @require_staff(admin=True)
    def acquire_lineup_lock(event_id):
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        with connect() as connection:
            with connection.cursor() as cursor:
                lock = workflow.acquire_lineup_selection_lock(
                    cursor,
                    event_id=event_id,
                    profile_id=g.staff["profile_id"],
                    lock_minutes=workflow.get_lineup_selection_lock_minutes(),
                )
        if not lock["acquired"]:
            return api_error("lineup_locked", "Another administrator is editing this lineup.", 409)
        return api_data({"locked_by": lock["locked_by_name"], "expires_at": lock["lock_expires_at"].isoformat()})

    @app.delete("/api/v1/admin/events/<int:event_id>/lineup/lock")
    @require_staff(admin=True)
    def release_lineup_lock(event_id):
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        with connect() as connection:
            with connection.cursor() as cursor:
                workflow.release_lineup_selection_lock(
                    cursor, event_id=event_id, profile_id=g.staff["profile_id"]
                )
        return "", 204

    @app.post(
        "/api/v1/admin/events/<int:event_id>/performer-requests/"
        "<int:requested_date_id>/availability-reminders"
    )
    @require_staff(admin=True)
    def resend_availability(event_id, requested_date_id):
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        try:
            payload = request.get_json(silent=True) or {}
            message = workflow.normalize_text(payload.get("message"))
            with connect() as connection:
                with connection.cursor() as cursor:
                    sent = workflow.send_availability_confirmation_for_requested_date(
                        app, cursor, requested_date_id=requested_date_id, event_id=event_id, message=message
                    )
            return api_data(
                {
                    "message": f"Availability reminder sent to {sent['display_name']}.",
                    "availability_email_sent_at_epoch": sent["availability_email_sent_at_epoch"],
                },
                201,
            )
        except ValueError as exc:
            return api_error("availability_reminder_failed", str(exc))

    @app.post(
        "/api/v1/admin/events/<int:event_id>/performer-requests/"
        "<int:requested_date_id>/lineup-status-notifications"
    )
    @require_staff(admin=True)
    def send_lineup_status_notification(event_id, requested_date_id):
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        try:
            payload = request.get_json(silent=True) or {}
            status = payload.get("status")
            message = workflow.normalize_text(payload.get("message"))
            with connect() as connection:
                with connection.cursor() as cursor:
                    event = workflow.get_event_selection_context(cursor, event_id)
                    candidates = workflow.get_lineup_selection_candidates(cursor, event_id)
                    candidate = next(
                        (item for item in candidates if item["requested_date_id"] == requested_date_id),
                        None,
                    )
                    if not candidate:
                        raise ValueError("That performer request is not available for this event.")
                    sent = workflow.send_lineup_status_notification(
                        event,
                        candidate,
                        status=status,
                        message=message,
                    )
                    workflow.record_moderation_action(
                        cursor,
                        draft_id=candidate["draft_id"],
                        moderator_profile_id=g.staff["profile_id"],
                        action=status,
                        reason="Manual lineup status notification",
                        event_id=event_id,
                        requested_date_id=requested_date_id,
                        notification_sent=True,
                    )
            return api_data({"message": f"Lineup status sent to {sent['display_name']}."}, 201)
        except ValueError as exc:
            return api_error("lineup_status_notification_failed", str(exc))

    @app.delete(
        "/api/v1/admin/events/<int:event_id>/performer-requests/<int:requested_date_id>"
    )
    @require_staff(admin=True)
    def remove_lineup_performer(event_id, requested_date_id):
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        try:
            with connect() as connection:
                with connection.cursor() as cursor:
                    candidates = workflow.get_lineup_selection_candidates(cursor, event_id)
                    candidate = next(
                        (item for item in candidates if item["requested_date_id"] == requested_date_id),
                        None,
                    )
                    workflow.remove_lineup_candidate(
                        cursor,
                        event_id=event_id,
                        requested_date_id=requested_date_id,
                        profile_id=candidate.get("profile_id") if candidate else None,
                    )
            display_name = candidate.get("display_name") if candidate else "Performer"
            return api_data({"message": f"{display_name} removed from the lineup."})
        except ValueError as exc:
            return api_error("performer_request_removal_failed", str(exc))

    @app.get("/api/v1/admin/events/<int:event_id>/standby")
    @require_staff(moderator=True)
    def admin_event_standby(event_id):
        with connect() as connection:
            with connection.cursor() as cursor:
                event = workflow.get_event_selection_context(cursor, event_id)
                current = workflow.get_current_selected_lineup(cursor, event_id)
                candidates = workflow.get_backup_candidates(cursor, event_id)
        return api_data({"event": event, "current_lineup": current, "candidates": candidates})

    @app.post("/api/v1/admin/events/<int:event_id>/lineup/promotions")
    @require_staff(moderator=True)
    def promote_standby(event_id):
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        payload = request.get_json(silent=True) or {}
        try:
            requested_date_id = int(payload.get("requested_date_id"))
            with connect() as connection:
                with connection.cursor() as cursor:
                    event = workflow.get_event_selection_context(cursor, event_id)
                    promoted = workflow.promote_backup_selection(
                        cursor,
                        event_id=event_id,
                        requested_date_id=requested_date_id,
                        admin_profile_id=g.staff["profile_id"],
                    )
                    links = workflow.create_availability_action_links(
                        app=app,
                        cursor=cursor,
                        requested_date_id=requested_date_id,
                        event_id=event_id,
                        ttl_hours=workflow.get_workflow_settings(cursor)["action_token_ttl_hours"],
                    )
                workflow.send_backup_promoted_email(event, promoted, links)
            return api_data({"promoted": promoted}, 201)
        except (TypeError, ValueError) as exc:
            return api_error("promotion_failed", str(exc))

    @app.get("/api/v1/admin/events/<int:event_id>/performer/<int:position>/name")
    # @require_staff(admin=True) # Should probably require this at some point
    def get_perfomer_subtitle_name(event_id, position):
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT e.id, e.event_date, e.type_id, e.event_name, e.event_description,
                        et.description
                    FROM events e
                    JOIN event_types et ON et.id = e.type_id
                    WHERE e.id = %s
                    """,
                    (event_id,),
                )
                row = cursor.fetchone()
                if row:
                    _ = cursor.execute(
                        """
                        SELECT COALESCE(profiles.display_name, performances.performer_display_name), profile_social_profiles.profile_name,
                            REPLACE(social_platforms.url_format, '{profileName}', profile_social_profiles.profile_name) AS social_link
                        FROM performances
                        LEFT JOIN profiles ON profiles.id = performances.profile_id
                        LEFT JOIN profile_social_profiles ON profiles.id = profile_social_profiles.profile_id
                        LEFT JOIN social_platforms ON profile_social_profiles.social_platform_id = social_platforms.id
                        WHERE performances.event_id = %s AND performances.id = %s
                        -- LIMIT 2 -- should limit it but this doesn't let us pick which two
                        """,
                        (event_id, position),
                    )
                    performer = cursor.fetchall();
                    if not performer:
                        return None
                    return render_template(
                        "admin/subtitle-performer.html",
                        name=performer[0][0],
                        social1=performer[0][2],
                        social2=performer[1][2]
                    )
                else:
                    return api_error("not_found", "Event not found.", 404)

    @app.get("/api/v1/admin/profiles/submissions")
    @require_staff(moderator=True)
    def admin_profile_submissions():
        status = request.args.get("status", "pending")
        if status not in {"pending", "approved", "denied", "superseded"}:
            return api_error("invalid_status", "Unknown submission status.")
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT id, display_name, email, submitted_at, status
                    FROM profile_submission_drafts
                    WHERE status = %s
                    ORDER BY submitted_at DESC, id DESC
                    """,
                    (status,),
                )
                submissions = [
                    {
                        "id": row[0],
                        "display_name": row[1],
                        "email": row[2],
                        "submitted_at": row[3].isoformat(),
                        "status": row[4],
                    }
                    for row in cursor.fetchall()
                ]
        return api_data({"submissions": submissions})

    @app.get("/api/v1/admin/profiles/submissions/<int:draft_id>")
    @require_staff(moderator=True)
    def admin_profile_submission(draft_id):
        try:
            with connect() as connection:
                with connection.cursor() as cursor:
                    draft = workflow.get_profile_submission_draft(
                        cursor,
                        draft_id,
                        include_date_summary=True,
                    )
            return api_data({"submission": draft})
        except ValueError as exc:
            return api_error("submission_not_found", str(exc), 404)

    @app.post("/api/v1/admin/profiles/submissions/<int:draft_id>/decisions")
    @require_staff(moderator=True)
    def decide_profile_submission(draft_id):
        csrf_error = require_csrf()
        if csrf_error:
            return csrf_error
        payload = request.get_json(silent=True) or {}
        decision = payload.get("decision")
        reason = str(payload.get("message") or payload.get("reason") or "").strip() or None
        if decision not in {"approved", "denied"}:
            return api_error("invalid_decision", "Decision must be approved or denied.")
        if not reason:
            return api_error("message_required", "An include message is required.")
        try:
            edit_link = None
            with connect() as connection:
                with connection.cursor() as cursor:
                    draft = workflow.get_profile_submission_draft(cursor, draft_id)
                    if draft["status"] != workflow.WORKFLOW_STATUS_PENDING:
                        raise ValueError("This submission has already been reviewed.")
                    requested_date_ids = payload.get("requested_date_ids", draft.get("requested_date_ids", []))
                    if not isinstance(requested_date_ids, list) or any(not isinstance(value, int) for value in requested_date_ids):
                        raise ValueError("Requested dates are invalid.")
                    requested_date_ids = set(requested_date_ids)
                    all_requested_date_ids = {item["requested_date_id"] for item in draft["requested_events"]}
                    if not requested_date_ids.issubset(all_requested_date_ids):
                        raise ValueError("Requested dates are invalid.")
                    cursor.execute(
                        "UPDATE requested_dates SET status = 'withdrawn' WHERE draft_id = %s AND id <> ALL(%s)",
                        (draft_id, list(requested_date_ids)),
                    )
                    draft["requested_events"] = [item for item in draft["requested_events"] if item["requested_date_id"] in requested_date_ids]
                    draft["requested_event_ids"] = [item["event_id"] for item in draft["requested_events"]]
                    if decision == "approved":
                        profile_id = workflow.apply_approved_draft(cursor, draft, g.staff["profile_id"])
                        workflow.attach_profile_to_draft(cursor, draft_id=draft_id, profile_id=profile_id)
                    elif payload.get("include_edit_link", True):
                        edit_link = workflow.create_profile_submission_access_link(
                            cursor=cursor,
                            app=app,
                            email=draft["email"],
                            ttl_hours=workflow.get_workflow_settings(cursor)["action_token_ttl_hours"],
                        )
                    workflow.record_moderation_action(
                        cursor,
                        draft_id=draft_id,
                        moderator_profile_id=g.staff["profile_id"],
                        action=decision,
                        reason=reason,
                    )
                    workflow.finalize_draft_status(
                        cursor,
                        draft_id=draft_id,
                        status=decision,
                        reviewer_profile_id=g.staff["profile_id"],
                        denial_reason=reason,
                    )
                    settings = workflow.get_workflow_settings(cursor)
                if decision == "approved":
                    workflow.send_profile_approved_email(
                        app,
                        draft["email"],
                        requested_events=draft["requested_events"],
                        message=reason,
                        availability_confirmation_lead_days=settings["availability_confirmation_lead_days"],
                        lineup_selection_lead_days=settings["lineup_selection_lead_days"],
                    )
                else:
                    workflow.send_profile_denied_email(app, draft["email"], reason, edit_link=edit_link)
            return api_data({"decision": decision}, 201)
        except ValueError as exc:
            return api_error("decision_failed", str(exc))
