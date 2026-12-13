"""Flask web app for the Spotify Recently Released Albums service.

Importing this module has no side effects: the Flask app and the
APScheduler background thread are only created by ``create_app()``
(called from ``wsgi.py`` under gunicorn, or the ``__main__`` guard below).
"""

import html
import os
import re
import secrets
from datetime import datetime, timezone

from flask import Flask, Response, jsonify, redirect, render_template, request, session, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

import spotify_core as core
from services import PlaylistService, ScanService
from spotify_core import google_oauth


def cfg():
    return core.load_config()


def public_base_url():
    explicit = (cfg().get("public_base_url") or "").strip().rstrip("/")
    if explicit:
        return explicit
    return request.host_url.rstrip("/")


def redirect_uri():
    return f"{public_base_url()}/callback"


def _get_creds():
    c = cfg()
    return c["spotify_client_id"], c["spotify_client_secret"]


def _validate_cron_schedule(cron_schedule):
    """Return the 5 cron fields if the schedule is valid, else raise ValueError."""
    from apscheduler.triggers.cron import CronTrigger

    parts = cron_schedule.split()
    if len(parts) != 5:
        raise ValueError("cron_schedule must have 5 fields (minute hour day month day-of-week)")
    try:
        CronTrigger(minute=parts[0], hour=parts[1], day=parts[2], month=parts[3], day_of_week=parts[4])
    except Exception as e:
        # Log the parser detail but never surface it to callers: exception
        # messages can leak implementation details into HTTP responses.
        core.log(f"Invalid cron_schedule {cron_schedule!r}: {e}")
        raise ValueError("cron_schedule must be a valid 5-field cron expression") from None
    return parts


def _parse_int_field(form, key, default, min_value):
    """Return ``(value, error)`` for an integer form field."""
    raw = form.get(key)
    if raw in (None, ""):
        value = default
    else:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None, f"{key} must be an integer"
    if value < min_value:
        return None, f"{key} must be >= {min_value}"
    return value, None


def _parse_float_field(form, key, default, min_value):
    """Return ``(value, error)`` for a numeric form field."""
    raw = form.get(key)
    if raw in (None, ""):
        value = default
    else:
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None, f"{key} must be a number"
    if value < min_value:
        return None, f"{key} must be >= {min_value}"
    return value, None


def format_rate_limit_until(ts):
    now = datetime.now().astimezone()
    until = datetime.fromtimestamp(ts).astimezone()
    remaining = max(0, int(ts - now.timestamp()))
    if remaining >= 3600:
        relative = f"about {(remaining + 3599) // 3600}h"
    elif remaining >= 60:
        relative = f"about {(remaining + 59) // 60}m"
    else:
        relative = f"{remaining}s"
    return f"{until.strftime('%Y-%m-%d %I:%M:%S %p')} ({relative})"


def _json_attachment(body: str, filename: str):
    """A JSON download response with attachment disposition + no-store."""
    return Response(
        body,
        mimetype="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _zip_attachment(body: bytes, filename: str):
    """A ZIP download response with attachment disposition + no-store."""
    return Response(
        body,
        mimetype="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _read_backup_upload():
    """Return ``(raw_bytes, error)`` for an uploaded backup file field."""
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return None, "choose a JSON backup file to upload"
    try:
        raw = upload.read()
    except OSError as e:
        core.log(f"Could not read uploaded backup: {e}")
        return None, "could not read the uploaded file"
    if not raw:
        return None, "uploaded file is empty"
    return raw, None


def _invalid_backup(message, status=400):
    return f"Invalid backup: {message}", status


# Keep exception details server-side; never expose parser internals (CWE-209).
_BACKUP_VALIDATION_FAILED_MESSAGE = "backup failed validation; check server logs for details"


def _format_last_checked(iso_str):
    try:
        dt = datetime.fromisoformat(iso_str)
    except (TypeError, ValueError):
        return iso_str or "-"
    now = datetime.now(timezone.utc)
    delta = now - dt
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        m = seconds // 60
        return f"{m} minute{'s' if m != 1 else ''} ago"
    if seconds < 86400:
        h = seconds // 3600
        return f"{h} hour{'s' if h != 1 else ''} ago"
    days = seconds // 86400
    if days < 30:
        return f"{days} day{'s' if days != 1 else ''} ago"
    return dt.strftime("%Y-%m-%d")


def create_app():
    """Application factory: builds the Flask app and starts the scheduler."""
    core.configure_logging()
    app = Flask(__name__)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    app.secret_key = cfg()["flask_secret_key"]

    scans = ScanService()
    playlists = PlaylistService()

    # --- Settings / first-run setup ------------------------------------------

    @app.route("/settings", methods=["GET", "POST"])
    def settings():
        if request.method == "POST":
            existing = cfg()
            c = existing.copy()
            c.update({
                "spotify_client_id": (request.form.get("spotify_client_id") or existing["spotify_client_id"]).strip(),
                "spotify_client_secret": (request.form.get("spotify_client_secret") or existing["spotify_client_secret"]).strip(),
                "spotify_playlist_id": request.form.get("spotify_playlist_id", "").strip(),
                "cron_schedule": request.form.get("cron_schedule", existing["cron_schedule"]).strip(),
                "public_base_url": request.form.get("public_base_url", existing["public_base_url"]).rstrip("/"),
                "verbose_logging": request.form.get("verbose_logging") == "true",
                "notification_email": (request.form.get("notification_email") or "").strip(),
                "smtp_host": (request.form.get("smtp_host") or existing.get("smtp_host", "smtp.gmail.com")).strip(),
                "smtp_username": (request.form.get("smtp_username") or "").strip(),
                "smtp_password": request.form.get("smtp_password") or existing.get("smtp_password", ""),
                "smtp_from": (request.form.get("smtp_from") or "").strip(),
                "smtp_use_tls": request.form.get("smtp_use_tls") == "true",
                "smtp_auth_method": request.form.get(
                    "smtp_auth_method", existing.get("smtp_auth_method", "password")
                ),
                "google_oauth_client_id": request.form.get(
                    "google_oauth_client_id", existing.get("google_oauth_client_id", "")
                ).strip(),
                "google_oauth_client_secret": request.form.get(
                    "google_oauth_client_secret", existing.get("google_oauth_client_secret", "")
                ),
            })
            c["smtp_auth_method"] = (c.get("smtp_auth_method") or "password").strip().lower()

            # Validate without reusing exception text in the response. Exception
            # messages can carry implementation details (CWE-209).
            error = None
            if c["smtp_auth_method"] not in {"password", "oauth2"}:
                error = "smtp_auth_method must be password or oauth2"
            if error is None:
                c["interval_days"], error = _parse_int_field(
                    request.form, "interval_days", existing["interval_days"], min_value=1)
            if error is None:
                c["min_request_interval"], error = _parse_float_field(
                    request.form, "min_request_interval",
                    existing["min_request_interval"], min_value=0)
            if error is None:
                c["days_lookback"], error = _parse_int_field(
                    request.form, "days_lookback", existing["days_lookback"],
                    min_value=0)
            if error is None:
                c["smtp_port"], error = _parse_int_field(
                    request.form, "smtp_port", existing.get("smtp_port", 587), min_value=1)
            if error is None and c["smtp_port"] > 65535:
                error = "smtp_port must be <= 65535"
            if error is None:
                try:
                    _validate_cron_schedule(c["cron_schedule"])
                except ValueError:
                    error = "cron_schedule must be a valid 5-field cron expression"
            if (error is None and c["spotify_playlist_id"]
                    and not re.fullmatch(r"[A-Za-z0-9]{15,}", c["spotify_playlist_id"])):
                error = "spotify_playlist_id must be alphanumeric (or empty)"
            if error is None and c["notification_email"] and "@" not in c["notification_email"]:
                error = "notification_email must be a valid email address"
            if error is None and c["smtp_from"] and "@" not in c["smtp_from"]:
                error = "smtp_from must be a valid email address"
            if error is not None:
                core.log(f"Invalid settings: {error}")
                return f"Invalid settings: {error}", 400
            core.save_config(c)
            core.log("Settings saved.")
            return redirect(url_for("dashboard"))
        return render_template("settings.html", config=cfg(), version=core.get_version(),
                               effective_public_base_url=public_base_url(),
                               connected=core.is_connected())

    @app.route("/create_playlist", methods=["POST"])
    def create_playlist():
        name = (request.form.get("playlist_name") or "Recently Released Albums").strip()
        ok, error = playlists.create(name)
        if not ok:
            status = 400 if error == "Not connected to Spotify" else 500
            return error, status
        return redirect(url_for("settings"))

    # --- Backup & restore ------------------------------------------------------

    @app.route("/settings/backup/download")
    def backup_download():
        """Download one combined ZIP backup of state + settings."""
        payload = core.backup.zip_backup(core.load_state(), cfg())
        return _zip_attachment(payload, "spotify-recently-released-albums-backup.zip")

    @app.route("/settings/backup/upload", methods=["POST"])
    def backup_upload():
        """Restore a combined ZIP backup containing state + settings."""
        raw, error = _read_backup_upload()
        if error is not None:
            return _invalid_backup(error)

        try:
            restored_state, uploaded_config = core.backup.parse_zip_backup(raw)
        except core.backup.BackupValidationError as e:
            core.log(f"Combined backup restore rejected: {e}")
            return _invalid_backup(_BACKUP_VALIDATION_FAILED_MESSAGE)

        # A running scan holds its own in-memory snapshot and would
        # re-save it over whatever we restore; refuse instead of
        # restoring into a contested file.
        if not core.run_lock.acquire(blocking=False):
            return (
                "A scan is running -- cancel it or try again once it finishes.",
                409,
            )
        try:
            current = cfg()
            previous_config = current.copy()
            previous_state = core.load_state()
            restored_config = current.copy()
            restored_config.update(uploaded_config)

            try:
                core.save_state(restored_state)
                core.save_config(restored_config)
            except OSError as e:
                core.log(f"Combined backup restore failed to write: {e}")
                # Best effort rollback so a failed restore does not
                # silently leave half of the backup applied.
                try:
                    core.save_state(previous_state)
                    core.save_config(previous_config)
                except OSError as rollback_error:
                    core.log(f"Combined backup restore rollback failed: {rollback_error}")
                return "Could not restore backup. Check the server logs for details.", 500
        finally:
            core.run_lock.release()

        # Pick up a restored session secret immediately. (A restored
        # cron schedule applies on restart; per-scan settings are read
        # fresh for each run.)
        if restored_config.get("flask_secret_key"):
            app.secret_key = restored_config["flask_secret_key"]

        core.log("Combined state + settings backup restored.")
        return redirect(url_for("settings"))

    @app.route("/settings/state/download")
    def state_download():
        """Download a backup of the persisted scan/album state file."""
        payload = core.backup.state_backup(core.load_state())
        return _json_attachment(payload, "spotify-state.json")

    @app.route("/settings/state/upload", methods=["POST"])
    def state_upload():
        """Restore persisted scan/album state from an uploaded backup."""
        raw, error = _read_backup_upload()
        if error is not None:
            return _invalid_backup(error)

        try:
            restored = core.backup.parse_state_backup(raw)
        except core.backup.BackupValidationError as e:
            core.log(f"State restore rejected: {e}")
            return _invalid_backup(_BACKUP_VALIDATION_FAILED_MESSAGE)

        # A running scan holds its own in-memory snapshot and would
        # re-save it over (or read from) whatever we restore; refuse
        # instead of restoring into a contested file.
        if not core.run_lock.acquire(blocking=False):
            return (
                "A scan is running -- cancel it or try again once it finishes.",
                409,
            )
        try:
            core.save_state(restored)
        except OSError as e:
            core.log(f"State restore failed to write: {e}")
            return "Could not restore backup. Check the server logs for details.", 500
        finally:
            core.run_lock.release()

        core.log("State backup restored.")
        return redirect(url_for("settings"))

    @app.route("/settings/config/download")
    def config_download():
        """Download a backup of the full settings (app-config) file."""
        return _json_attachment(core.backup.config_backup(cfg()), "app-config.json")

    @app.route("/settings/config/upload", methods=["POST"])
    def config_upload():
        """Restore settings from an uploaded backup (merged over current)."""
        raw, error = _read_backup_upload()
        if error is not None:
            return _invalid_backup(error)

        try:
            uploaded = core.backup.parse_config_backup(raw)
        except core.backup.BackupValidationError as e:
            core.log(f"Configuration restore rejected: {e}")
            return _invalid_backup(_BACKUP_VALIDATION_FAILED_MESSAGE)

        current = cfg()
        current.update(uploaded)
        try:
            core.save_config(current)
        except OSError as e:
            core.log(f"Configuration restore failed to write: {e}")
            return "Could not restore backup. Check the server logs for details.", 500

        # Pick up a restored session secret immediately. (A restored
        # cron schedule applies on restart; per-scan settings are read
        # fresh for each run.)
        if current.get("flask_secret_key"):
            app.secret_key = current["flask_secret_key"]

        core.log("Settings backup restored.")
        return redirect(url_for("settings"))

    # --- Dashboard ---------------------------------------------------------------

    @app.route("/")
    def dashboard():
        if not core.is_configured():
            return redirect(url_for("settings"))

        state = core.load_state()
        if core.clear_expired_rate_limits(state):
            core.save_state(state)
        c = cfg()
        now = datetime.now(timezone.utc)
        refresh_token_expires_at = core.refresh_token_expires_at()
        reauth_warning = None
        if refresh_token_expires_at is not None:
            days_left = (refresh_token_expires_at - now).days
            if days_left <= core.REFRESH_TOKEN_WARNING_DAYS:
                if days_left < 0:
                    reauth_warning = (
                        "Spotify authorization has expired. "
                        "Reconnect your Spotify account to resume scans."
                    )
                else:
                    reauth_warning = (
                        f"Spotify authorization expires around "
                        f"{refresh_token_expires_at.astimezone().date().isoformat()} "
                        f"({days_left} day(s) left). Reconnect to avoid an interruption."
                    )
        return render_template(
            "dashboard.html",
            connected=core.is_connected(),
            reauth_warning=reauth_warning,
            playlist_id=c["spotify_playlist_id"],
            report_albums=core.get_report_albums(state, c["days_lookback"]),
            excluded_albums=core.get_excluded_albums(state, c["days_lookback"]),
            expired_albums=core.get_expired_albums(state, c["days_lookback"]),
            in_progress=state.in_progress,
            rate_limits={
                cat: format_rate_limit_until(ts)
                for cat, ts in state.rate_limits.items()
            },
            artists_tracked=len(state.artists),
            known_albums_count=len(state.known_albums),

            scan_running=core.run_lock.locked(),
            reorder_running=core.reorder_lock.locked(),
            promote_statuses=playlists.promote_statuses(),
            now=now,
            version=core.get_version(),
        )

    # --- Activity -----------------------------------------------------------------

    @app.route("/activity")
    def activity():
        if not core.is_configured():
            return redirect(url_for("settings"))
        return render_template("activity.html", logs=core.get_recent_logs()[-80:], version=core.get_version())

    @app.route("/activity/download")
    def activity_download():
        if not core.is_configured():
            return redirect(url_for("settings"))
        # Prefer the on-disk log: it survives restarts and includes records
        # from before this process started. Fall back to the in-memory ring
        # buffer when file logging is disabled or unreadable.
        body = core.get_persisted_logs()
        if body is None:
            body = "\n".join(core.get_recent_logs())
        if body and not body.endswith("\n"):
            body += "\n"
        return Response(
            body,
            mimetype="text/plain",
            headers={
                "Content-Disposition": 'attachment; filename="spotify-recent-albums-detailed.log"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    # --- Past logs ---------------------------------------------------------------

    @app.route("/activity/logs")
    def activity_logs():
        if not core.is_configured():
            return redirect(url_for("settings"))
        return render_template(
            "activity_logs.html",
            files=core.list_log_files(),
            retention_days=core.get_log_retention_days(),
            file_logging_enabled=core.get_log_file_path() is not None,
            version=core.get_version(),
        )

    @app.route("/activity/logs/<name>")
    def activity_logs_view(name):
        if not core.is_configured():
            return redirect(url_for("settings"))
        content = core.read_log_file(name)
        if content is None:
            return "Log file not found", 404
        return render_template(
            "activity_log.html",
            name=name,
            content=content,
            version=core.get_version(),
        )

    @app.route("/activity/logs/<name>/download")
    def activity_logs_download(name):
        if not core.is_configured():
            return redirect(url_for("settings"))
        content = core.read_log_file(name)
        if content is None:
            return "Log file not found", 404
        if content and not content.endswith("\n"):
            content += "\n"
        return Response(
            content,
            mimetype="text/plain",
            headers={
                "Content-Disposition": f'attachment; filename="{name}"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    # --- OAuth -------------------------------------------------------------------

    @app.route("/login")
    def login():
        client_id, _ = _get_creds()
        if not client_id:
            return "Spotify Client ID not configured. Go to /settings first.", 500
        csrf_state = secrets.token_urlsafe(16)
        session["oauth_state"] = csrf_state
        return redirect(core.get_auth_url(client_id, redirect_uri(), csrf_state))

    @app.route("/callback")
    def callback():
        error = request.args.get("error")
        if error:
            return f"Spotify authorization failed: {html.escape(error)}", 400

        if request.args.get("state") != session.get("oauth_state"):
            return "State mismatch -- possible CSRF, please try /login again.", 400

        code = request.args.get("code")
        if not code:
            return "Missing authorization code.", 400

        client_id, client_secret = _get_creds()
        token_data = core.exchange_code_for_token(client_id, client_secret, code, redirect_uri())
        core.save_refresh_token(token_data["refresh_token"])
        core.log("Connected to Spotify via OAuth.")
        return redirect(url_for("dashboard"))

    # --- Google OAuth2 / Gmail XOAUTH2 ------------------------------------------

    def google_oauth_redirect_uri():
        return f"{public_base_url()}/oauth/google/callback"

    @app.route("/oauth/google")
    def google_oauth_start():
        config = cfg()
        client_id = google_oauth.google_oauth_client_id(config)
        if not client_id:
            return "Google OAuth2 client ID is not configured. Go to /settings first.", 400
        if not google_oauth.google_oauth_client_secret(config):
            return "Google OAuth2 client secret is not configured. Go to /settings first.", 400

        state = secrets.token_urlsafe(32)
        session["google_oauth_state"] = state
        authorization_url = google_oauth.build_google_oauth_authorization_url(
            client_id, google_oauth_redirect_uri(), state
        )
        return redirect(authorization_url)

    @app.route("/oauth/google/callback")
    def google_oauth_callback():
        if request.args.get("error"):
            return "Google authorization failed.", 400

        expected_state = session.pop("google_oauth_state", None)
        provided_state = request.args.get("state", "")
        if not expected_state or not secrets.compare_digest(expected_state, provided_state):
            return "State mismatch -- possible CSRF, please try Sign in with Google again.", 400

        code = request.args.get("code")
        if not code:
            return "Missing authorization code.", 400

        try:
            token_data = google_oauth.exchange_google_oauth_code(cfg(), code, google_oauth_redirect_uri())
            refresh_token = token_data.get("refresh_token")
            access_token = token_data.get("access_token")
            if not refresh_token:
                raise ValueError("Google did not return a refresh token")
            if not access_token:
                raise ValueError("Google did not return an access token")
            email = google_oauth.get_google_oauth_email(access_token)
        except (AttributeError, KeyError, OSError, TypeError, ValueError) as e:
            core.log(f"Google OAuth2 authorization failed: {e}")
            return "Google authorization failed. Check OAuth client configuration and redirect URI, then try again.", 400

        config = cfg()
        config.update({
            "smtp_auth_method": "oauth2",
            "smtp_host": "smtp.gmail.com",
            "smtp_port": 587,
            "smtp_use_tls": True,
            "smtp_username": email,
            "google_oauth_refresh_token": refresh_token,
            "google_oauth_email": email,
        })
        if not config.get("smtp_from"):
            config["smtp_from"] = email
        if not config.get("notification_email"):
            config["notification_email"] = email
        core.save_config(config)
        core.log("Connected Gmail notifications via Google OAuth2 / XOAUTH2.")
        return redirect(url_for("settings"))

    @app.route("/oauth/google/disconnect", methods=["POST"])
    def google_oauth_disconnect():
        config = cfg()
        config.update({
            "smtp_auth_method": "password",
            "google_oauth_refresh_token": "",
            "google_oauth_email": "",
        })
        core.save_config(config)
        core.log("Disconnected Google OAuth2 / XOAUTH2 for Gmail notifications.")
        return redirect(url_for("settings"))

    @app.route("/disconnect", methods=["POST"])
    def disconnect_spotify():
        """Remove the Spotify connection and delete locally stored Spotify data.

        Disconnecting must not delete the user's Spotify playlist; it only
        clears the app's copy of the connection, scan state, and playlist
        target so a reconnect starts clean.
        """
        core.cancel_scan()
        core.disconnect()
        core.save_state(core.State())
        c = cfg()
        c["spotify_playlist_id"] = ""
        core.save_config(c)
        core.log("Disconnected Spotify and deleted locally stored Spotify data.")
        return redirect(url_for("dashboard"))

    # --- Scan actions ------------------------------------------------------------

    @app.route("/run", methods=["POST"])
    def run_now():
        scans.trigger_now(cfg())
        return redirect(url_for("dashboard"))

    @app.route("/cancel", methods=["POST"])
    def cancel_scan():
        scans.cancel()
        return redirect(url_for("dashboard"))

    @app.route("/reorder", methods=["POST"])
    def reorder_playlist():
        playlists.reorder_async()
        return redirect(url_for("dashboard"))

    # --- Album overrides ---------------------------------------------------------

    @app.route("/albums/<album_id>/override", methods=["POST"])
    def set_override(album_id):
        value = request.form.get("value")
        known = playlists.apply_override(album_id, value)
        if not known:
            return "Unknown album", 404
        return redirect(url_for("dashboard"))

    @app.route("/musicbrainz/<release_group_id>/override", methods=["POST"])
    def set_musicbrainz_override(release_group_id):
        value = request.form.get("value")
        if value not in ("true", "false"):
            return "Invalid MusicBrainz override value", 400
        known = core.apply_musicbrainz_override(release_group_id, value)
        if not known:
            return "Unknown MusicBrainz release", 404
        return redirect(url_for("dashboard"))

    @app.route("/albums/<album_id>/promote", methods=["POST"])
    def promote_expired_album(album_id):
        # The dashboard uses AJAX so the page stays in place while the
        # background worker performs the playlist mutation. Keep the plain
        # form submission synchronous as a non-JavaScript fallback.
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            status, result = playlists.promote_expired_async(album_id)
            return jsonify(result), status

        status, error = playlists.promote_expired(album_id)
        if status is not None:
            return error, status
        return redirect(url_for("dashboard"))

    @app.route("/albums/<album_id>/promote/status")
    def promote_expired_album_status(album_id):
        status = playlists.promote_status(album_id)
        if status is None:
            return jsonify({"status": "unknown"}), 404
        return jsonify(status)

    @app.route("/albums/<album_id>/expire", methods=["POST"])
    def return_album_to_expired(album_id):
        status, error = playlists.return_to_expired(album_id)
        if status is not None:
            return error, status
        return redirect(url_for("dashboard"))

    # --- Followed Artists --------------------------------------------------------

    @app.route("/artists")
    def artists_list():
        if not core.is_configured():
            return redirect(url_for("settings"))
        state = core.load_state()
        due_ids = set(state.in_progress.due_ids) if state.in_progress else set()
        artists = sorted(
            [
                {
                    "id": aid,
                    "name": info.name or aid,
                    "last_checked": info.last_checked,
                    "last_checked_display": _format_last_checked(info.last_checked),
                    "scanned_with": info.scanned_with,
                    "is_due": aid in due_ids,
                    "is_processed": state.in_progress is not None and aid not in due_ids,
                    "musicbrainz_id": info.musicbrainz_id,
                    "mb_active": info.mb_active,
                }
                for aid, info in state.artists.items()
            ],
            key=lambda a: a["name"].lower(),
        )
        return render_template("artists.html", artists=artists, version=core.get_version(),
                               scan_running=core.run_lock.locked(),
                               scan_in_progress=state.in_progress is not None)

    @app.route("/artists/<artist_id>/toggle-active", methods=["POST"])
    def toggle_active(artist_id):
        if not core.is_configured():
            return redirect(url_for("settings"))
        state = core.load_state()
        artist = state.artists.get(artist_id)
        if not artist:
            return "Unknown artist", 404
        artist.mb_active = not artist.mb_active
        artist.mb_active_checked = ""  # Force re-check on next scan
        core.save_state(state)
        core.log(f"Toggled active status for {artist.name}: {'active' if artist.mb_active else 'inactive'}")
        return redirect(url_for("artists_list"))

    # --- Debug / Artist Inspector ------------------------------------------------

    @app.route("/debug/artist", methods=["GET", "POST"])
    def debug_artist():
        if not core.is_configured():
            return redirect(url_for("settings"))

        result = None
        error = None
        artist_input = ""

        if request.method == "POST":
            artist_input = (request.form.get("artist_input") or "").strip()

            match = re.search(r"open\.spotify\.com/artist/([A-Za-z0-9]+)", artist_input)
            if match:
                artist_id = match.group(1)
            elif re.fullmatch(r"[A-Za-z0-9]{22}", artist_input):
                artist_id = artist_input
            else:
                error = "Enter a Spotify artist ID (22-char alphanumeric) or a full Spotify artist URL."
                return render_template("debug_artist.html", artist_input=artist_input, result=result, error=error, version=core.get_version())

            try:
                client_id, client_secret = _get_creds()
                refresh_token = core.load_refresh_token()
                token = core.get_access_token(client_id, client_secret, refresh_token)
                state = core.load_state()

                artist_name = artist_id
                try:
                    artist_data = core.spotify_get(token, f"{core.get_context().spotify_api_base}/artists/{artist_id}", state)
                    artist_name = artist_data.get("name", artist_id)
                except Exception:
                    pass

                albums = core.get_artist_albums(token, artist_id, state)
                parsed = []
                for a in albums:
                    rd = core.parse_release_date(a.get("release_date", ""))
                    now_date = datetime.now().date()
                    is_future = rd is not None and rd.date() > now_date
                    known = state.known_albums.get(a["id"])
                    parsed.append({
                        "id": a["id"],
                        "name": a.get("name"),
                        "album_type": a.get("album_type"),
                        "release_date": a.get("release_date"),
                        "parsed_date": rd.strftime("%Y-%m-%d") if rd else "N/A",
                        "total_tracks": a.get("total_tracks"),
                        "is_future": is_future,
                        "in_state": known is not None,
                        "url": a.get("external_urls", {}).get("spotify", ""),
                        "artists": ", ".join(ar.get("name", "?") for ar in a.get("artists", [])),
                        "raw": {k: a[k] for k in ("id", "name", "album_type", "release_date", "total_tracks") if k in a},
                    })

                mb_info = None
                try:
                    mbid = core.resolve_spotify_to_mb(artist_id)
                    if mbid:
                        ctx = core.get_context()
                        # One paginated call gets both status and release-groups;
                        # separate get_artist_active + get_artist_release_groups +
                        # get_albums_with_future_dates meant three round trips,
                        # two of them to the same endpoint re-fetching the same
                        # pages -- all of it against the 1/sec IP budget.
                        mb_active, mb_release_groups = (
                            core.get_artist_status_and_release_groups(ctx, mbid)
                        )
                        today = datetime.now().strftime("%Y-%m-%d")
                        mb_upcoming = [
                            rg for rg in mb_release_groups
                            if rg.get("first-release-date", "") > today
                        ]
                        upcoming_ids = {u.get("id") for u in mb_upcoming}
                        mb_albums = []
                        for rg in mb_release_groups:
                            mb_albums.append({
                                "id": rg.get("id"),
                                "name": rg.get("title"),
                                "primary_type": rg.get("primary-type"),
                                "release_date": rg.get("first-release-date", ""),
                                "is_upcoming": rg.get("id", "") in upcoming_ids,
                                "url": f"https://musicbrainz.org/release-group/{rg.get('id')}",
                            })
                        mb_info = {
                            "mbid": mbid,
                            "active": mb_active,
                            "album_count": len(mb_albums),
                            "upcoming_count": len(mb_upcoming),
                            "albums": mb_albums,
                            "url": f"https://musicbrainz.org/artist/{mbid}",
                        }
                except Exception as mb_err:
                    mb_info = {"error": str(mb_err)}

                result = {
                    "artist_name": artist_name,
                    "artist_id": artist_id,
                    "album_count": len(parsed),
                    "albums": parsed,
                    "musicbrainz": mb_info,
                }
            except Exception as e:
                error = f"API error: {e}"

        return render_template("debug_artist.html", artist_input=artist_input, result=result, error=error, version=core.get_version())

    # --- Status / health API -----------------------------------------------------

    @app.route("/status")
    def status():
        state = core.load_state()
        if core.clear_expired_rate_limits(state):
            core.save_state(state)
        return jsonify({
            "connected": core.is_connected(),
            "scan_running": core.run_lock.locked(),
            "reorder_running": core.reorder_lock.locked(),
            "in_progress": state.in_progress.to_dict() if state.in_progress else None,
            "rate_limits": dict(state.rate_limits),
            "known_albums_count": len(state.known_albums),
            "logs": core.get_recent_logs()[-40:],
        })

    @app.route("/healthz")
    def healthz():
        """Lightweight liveness probe."""
        return jsonify({"ok": True}), 200

    @app.route("/readyz")
    def readyz():
        """Readiness probe: ready once Spotify credentials are configured."""
        ready = bool(cfg().get("spotify_client_id"))
        return jsonify({"ready": ready}), (200 if ready else 503)

    _start_scheduler()
    return app


# --- Scheduler ---------------------------------------------------------------

# MusicBrainz asks applications not to wake up at the same instant every day:
# deployments that all fire at the top of the hour pile onto the same second and
# overload the service, which is grounds for blocking. The cron expression is
# still the user's, but each run is delayed by a random amount up to this many
# seconds so instances spread out instead of marching in step.
SCHEDULE_JITTER_SECONDS = int(os.environ.get("SCHEDULE_JITTER_SECONDS", "900"))


def _start_scheduler():
    if os.environ.get("RUN_SCHEDULER", "1") != "1":
        return
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.triggers.cron import CronTrigger

    c = cfg()
    cron_expr = c["cron_schedule"]
    try:
        minute, hour, day, month, dow = _validate_cron_schedule(cron_expr)
    except ValueError:
        core.log(f"Invalid cron schedule {cron_expr!r}; using default 0 6 * * *")
        minute, hour, day, month, dow = "0", "6", "*", "*", "*"

    jitter = max(0, SCHEDULE_JITTER_SECONDS)
    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(
        lambda: core.run_scan(
            days=cfg()["days_lookback"],
            interval_days=cfg()["interval_days"],
            min_request_interval=cfg()["min_request_interval"],
        ),
        trigger=CronTrigger(
            minute=minute,
            hour=hour,
            day=day,
            month=month,
            day_of_week=dow,
            jitter=jitter,
        ),
        replace_existing=True,
    )
    scheduler.start()
    core.log(f"Scheduler started (cron: {cron_expr} UTC"
             f"{f', jitter up to {jitter}s' if jitter else ''})")


if __name__ == "__main__":
    application = create_app()
    application.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), debug=False)
