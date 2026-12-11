"""OAuth (web-flow) helpers and refresh-token persistence."""

from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import requests

from .errors import AuthError, ReauthenticationRequired
from .logging import log

# Spotify expires third-party refresh tokens six months after the user
# authorizes the app. Refreshing an access token does not extend this.
REFRESH_TOKEN_LIFETIME_DAYS = 180
REFRESH_TOKEN_WARNING_DAYS = 14


def get_auth_url(ctx, client_id, redirect_uri, csrf_state):
    params = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": "user-follow-read playlist-modify-public playlist-modify-private",
        "state": csrf_state,
        "show_dialog": "false",
    }
    return f"{ctx.spotify_auth_url}?{urlencode(params)}"


def _oauth_error(response):
    """Return ``(error_code, description)`` from a Spotify OAuth error.

    Spotify's token endpoint normally returns
    ``{"error": "invalid_grant", "error_description": "..."}``, but some
    proxies wrap the error in an object. Handle both shapes.
    """
    try:
        payload = response.json()
    except ValueError:
        return None, None
    if not isinstance(payload, dict):
        return None, None

    error = payload.get("error")
    if isinstance(error, dict):
        error = error.get("code") or error.get("type") or error.get("status")
    description = payload.get("error_description") or payload.get("message")
    return error, description


def exchange_code_for_token(ctx, client_id, client_secret, code, redirect_uri):
    resp = requests.post(ctx.spotify_token_url, data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "client_secret": client_secret,
    }, timeout=(5, 30))
    try:
        resp.raise_for_status()
    except requests.HTTPError as e:
        raise AuthError(str(e)) from e
    return resp.json()  # contains access_token + refresh_token


def get_access_token(ctx, client_id, client_secret, refresh_token):
    resp = requests.post(ctx.spotify_token_url, data={
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
        "client_secret": client_secret,
    }, timeout=(5, 30))

    if resp.status_code >= 400:
        error, _description = _oauth_error(resp)
        if error == "invalid_grant":
            clear_refresh_token(ctx)
            # Log a fixed message: never echo the token endpoint's error body.
            message = (
                "Spotify authorization expired or was revoked. "
                "Reconnect your Spotify account to continue."
            )
            log(message)
            try:
                from .notifications import notify_token_expired
                notify_token_expired(ctx, reason=message)
            except Exception as e:
                log(f"Notification dispatch failed: {e}")
            raise ReauthenticationRequired(message)
        try:
            resp.raise_for_status()
        except requests.HTTPError as e:
            raise AuthError(str(e)) from e

    try:
        return resp.json()["access_token"]
    except (KeyError, ValueError) as e:
        raise AuthError("Spotify token response did not include an access token") from e


def save_refresh_token(ctx, refresh_token):
    ctx.store.save_refresh_token(refresh_token)
    try:
        from .notifications import clear_reauth_notification
        clear_reauth_notification(ctx)
    except Exception as e:
        log(f"Could not clear re-auth notification state: {e}")


def clear_refresh_token(ctx):
    """Delete the stored refresh token without touching other state."""
    ctx.store.clear_refresh_token()


def disconnect(ctx):
    """Remove the Spotify connection; callers may also clear user data."""
    clear_refresh_token(ctx)


def load_refresh_token(ctx):
    return ctx.store.load_refresh_token()


def refresh_token_expires_at(ctx):
    """Return the approximate expiry time of the stored refresh token.

    Spotify does not return an issuance timestamp, so this is based on the
    time the app saved the token. Returns ``None`` when the token was seeded
    from the environment or the timestamp is unavailable.
    """
    saved_at = ctx.store.load_refresh_token_saved_at()
    if saved_at is None:
        return None
    if saved_at.tzinfo is None:
        saved_at = saved_at.replace(tzinfo=timezone.utc)
    return saved_at + timedelta(days=REFRESH_TOKEN_LIFETIME_DAYS)


def refresh_token_expiring_soon(ctx, now=None, warning_days=REFRESH_TOKEN_WARNING_DAYS):
    """True when the stored refresh token is inside the reauthorization window."""
    expires_at = refresh_token_expires_at(ctx)
    if expires_at is None:
        return False
    now = now if now is not None else datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return expires_at <= now + timedelta(days=warning_days)


def is_connected(ctx):
    return load_refresh_token(ctx) is not None
