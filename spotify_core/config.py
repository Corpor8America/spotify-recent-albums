"""Configuration file handling and version lookup."""

import os
import secrets


CHECK_INTERVAL_DAYS = int(os.environ.get("INTERVAL_DAYS", "3"))
DEFAULT_DAYS_LOOKBACK = int(os.environ.get("DAYS_LOOKBACK", "365"))


def default_config():
    return {
        "spotify_client_id": "",
        "spotify_client_secret": "",
        "spotify_playlist_id": "",
        "interval_days": CHECK_INTERVAL_DAYS,
        "min_request_interval": float(os.environ.get("MIN_REQUEST_INTERVAL", "10")),
        "days_lookback": DEFAULT_DAYS_LOOKBACK,
        "cron_schedule": os.environ.get("CRON_SCHEDULE", "0 6 * * *"),
        "public_base_url": os.environ.get("PUBLIC_BASE_URL", "").rstrip("/"),
        "flask_secret_key": "",
        "verbose_logging": os.environ.get("VERBOSE_LOGGING", "false").lower() == "true",
        # Email notifications (Gmail by default). Used to alert when Spotify
        # re-authentication is required.
        "notification_email": os.environ.get("NOTIFICATION_EMAIL", ""),
        "smtp_host": os.environ.get("SMTP_HOST", "smtp.gmail.com"),
        "smtp_port": int(os.environ.get("SMTP_PORT", "587") or 587),
        "smtp_username": os.environ.get("SMTP_USERNAME", ""),
        "smtp_password": os.environ.get("SMTP_PASSWORD", ""),
        "smtp_from": os.environ.get("SMTP_FROM", ""),
        "smtp_use_tls": os.environ.get("SMTP_USE_TLS", "true").lower() == "true",
        "smtp_auth_method": os.environ.get("SMTP_AUTH_METHOD", "password"),
        "google_oauth_client_id": os.environ.get("GOOGLE_OAUTH_CLIENT_ID", ""),
        "google_oauth_client_secret": os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", ""),
        "google_oauth_refresh_token": os.environ.get("GOOGLE_OAUTH_REFRESH_TOKEN", ""),
        "google_oauth_email": os.environ.get("GOOGLE_OAUTH_EMAIL", ""),
    }


def load_config(ctx):
    config = default_config()
    saved = ctx.store.load_config()
    if saved:
        config.update(saved)
    if not config["flask_secret_key"]:
        config["flask_secret_key"] = secrets.token_hex(32)
        save_config(ctx, config)
    return config


def save_config(ctx, config):
    ctx.store.save_config(config)


def is_configured(ctx):
    cfg = load_config(ctx)
    return bool(cfg.get("spotify_client_id")) and bool(cfg.get("spotify_client_secret"))


def get_version(ctx):
    try:
        return ctx.version_file.read_text().strip()
    except OSError:
        return "unknown"
