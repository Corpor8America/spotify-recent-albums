"""Email notifications for important app events.

Currently used to alert when Spotify re-authentication is required.
Uses stdlib SMTP so no extra dependency is needed.
"""

import json
import os
import smtplib
import threading
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

from .google_oauth import refresh_google_oauth_access_token
from .logging import log

_NOTIFICATION_STATE_FILE = "notification-state.json"
_lock = threading.Lock()


def _state_path(ctx):
    return Path(ctx.data_dir) / _NOTIFICATION_STATE_FILE


def _load_notification_state(ctx):
    path = _state_path(ctx)
    if path.exists():
        try:
            with open(path) as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def _save_notification_state(ctx, state):
    path = _state_path(ctx)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, path)


def notification_config(config):
    """Return the normalized notification config with defaults."""
    config = config or {}
    return {
        "notification_email": (config.get("notification_email") or os.environ.get("NOTIFICATION_EMAIL", "")).strip(),
        "smtp_host": (config.get("smtp_host") or os.environ.get("SMTP_HOST", "smtp.gmail.com")).strip(),
        "smtp_port": int(config.get("smtp_port") or os.environ.get("SMTP_PORT", "587") or 587),
        "smtp_username": (config.get("smtp_username") or os.environ.get("SMTP_USERNAME", "")).strip(),
        "smtp_password": (config.get("smtp_password") or os.environ.get("SMTP_PASSWORD", "")),
        "smtp_from": (config.get("smtp_from") or os.environ.get("SMTP_FROM", "")).strip(),
        "smtp_use_tls": _as_bool(config.get("smtp_use_tls", os.environ.get("SMTP_USE_TLS", "true"))),
        "smtp_auth_method": (
            (config.get("smtp_auth_method") or os.environ.get("SMTP_AUTH_METHOD", "password")).strip().lower()
        ),
        "google_oauth_client_id": (
            config.get("google_oauth_client_id") or os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "")
        ).strip(),
        "google_oauth_client_secret": (
            config.get("google_oauth_client_secret") or os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "")
        ),
        "google_oauth_refresh_token": (
            config.get("google_oauth_refresh_token") or os.environ.get("GOOGLE_OAUTH_REFRESH_TOKEN", "")
        ),
        "google_oauth_email": (config.get("google_oauth_email") or os.environ.get("GOOGLE_OAUTH_EMAIL", "")).strip(),
    }


def _as_bool(value):
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def xoauth2_sasl_response(username, access_token):
    """Return the unencoded XOAUTH2 SASL response; smtplib applies base64."""
    return f"user={username}\x01auth=Bearer {access_token}\x01\x01"


def _authenticate_smtp(smtp, config):
    """Authenticate an SMTP connection using password or Google XOAUTH2."""
    username = config["smtp_username"] or config["google_oauth_email"]
    if config["smtp_auth_method"] != "oauth2":
        smtp.login(username, config["smtp_password"])
        return

    access_token = refresh_google_oauth_access_token(config)

    def authobject(challenge=None):
        if challenge is not None:
            # Google sends a JSON error challenge before its final rejection.
            return ""
        return xoauth2_sasl_response(username, access_token)

    smtp.auth("XOAUTH2", authobject)


def is_notification_configured(config):
    n = notification_config(config)
    if not (n["notification_email"] and n["smtp_host"]):
        return False

    username = n["smtp_username"] or n["google_oauth_email"]
    if n["smtp_auth_method"] == "oauth2":
        return bool(
            username
            and n["google_oauth_client_id"]
            and n["google_oauth_client_secret"]
            and n["google_oauth_refresh_token"]
        )
    return bool(username and n["smtp_password"])


def clear_reauth_notification(ctx):
    """Clear the 'already notified' marker so a future expiry can notify again."""
    with _lock:
        state = _load_notification_state(ctx)
        if state.pop("reauth_notified_at", None) is not None:
            state.pop("reauth_reason", None)
            _save_notification_state(ctx, state)


def _already_notified(ctx):
    state = _load_notification_state(ctx)
    return bool(state.get("reauth_notified_at"))


def _mark_notified(ctx, reason):
    state = _load_notification_state(ctx)
    state["reauth_notified_at"] = datetime.now(timezone.utc).isoformat()
    state["reauth_reason"] = reason
    _save_notification_state(ctx, state)


def send_email(config, subject, body):
    """Send a plain-text email using the configured SMTP settings.

    Raises on failure so callers can decide how to handle errors.
    """
    n = notification_config(config)
    if not is_notification_configured(config):
        raise ValueError("Email notification is not configured")

    msg = EmailMessage()
    msg["Subject"] = subject
    username = n["smtp_username"] or n["google_oauth_email"]
    from_addr = n["smtp_from"] or username
    msg["From"] = from_addr
    msg["To"] = n["notification_email"]
    msg.set_content(body)

    host = n["smtp_host"]
    port = int(n["smtp_port"])
    use_tls = n["smtp_use_tls"]

    timeout = 30
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=timeout) as smtp:
            smtp.ehlo()
            _authenticate_smtp(smtp, n)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=timeout) as smtp:
            smtp.ehlo()
            if use_tls:
                smtp.starttls()
                smtp.ehlo()
            _authenticate_smtp(smtp, n)
            smtp.send_message(msg)


def notify_token_expired(ctx, reason="Spotify refresh token is invalid or expired."):
    """Send a re-auth notification email once per incident.

    Returns True if an email was sent, False if skipped/failed.
    """
    with _lock:
        try:
            config = (ctx.store.load_config() or {})
        except Exception as e:
            log(f"Notification: could not load config ({e})")
            return False

        if not is_notification_configured(config):
            log("Notification: Spotify token needs re-authentication, but email notifications are not configured.")
            return False

        if _already_notified(ctx):
            log("Notification: re-auth email already sent; skipping duplicate.")
            return False

        subject = "Spotify Recently Released Albums: re-authentication required"
        body = (
            "Spotify Recently Released Albums needs your attention.\n\n"
            f"{reason}\n\n"
            "Action needed:\n"
            "1. Open the app dashboard.\n"
            "2. Go to /login (or click Connect Spotify account) and sign in again to re-authorize.\n\n"
            "This message is sent once until the app successfully reconnects."
        )

        try:
            send_email(config, subject, body)
        except Exception as e:
            log(f"Notification: failed to send re-auth email: {e}")
            return False

        _mark_notified(ctx, reason)
        log(f"Notification: re-auth email sent to {notification_config(config)['notification_email']}.")
        return True
