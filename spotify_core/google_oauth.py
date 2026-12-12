"""Google OAuth2 helpers for Gmail XOAUTH2 SMTP authentication."""

import os
from urllib.parse import urlencode

import requests

GOOGLE_OAUTH_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_OAUTH_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
GMAIL_SCOPE = "https://mail.google.com/"
GOOGLE_OAUTH_SCOPES = ("openid", "email", GMAIL_SCOPE)
GOOGLE_OAUTH_TIMEOUT_SECONDS = 30


def google_oauth_client_id(config):
    return ((config or {}).get("google_oauth_client_id") or os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "")).strip()


def google_oauth_client_secret(config):
    return (config or {}).get("google_oauth_client_secret") or os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "")


def build_google_oauth_authorization_url(client_id, redirect_uri, state):
    """Return the Google authorization URL for offline Gmail SMTP access."""
    query = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(GOOGLE_OAUTH_SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
        }
    )
    return f"{GOOGLE_OAUTH_AUTH_URL}?{query}"


def exchange_google_oauth_code(config, code, redirect_uri):
    """Exchange an authorization code for Google OAuth tokens."""
    response = requests.post(
        GOOGLE_OAUTH_TOKEN_URL,
        data={
            "client_id": google_oauth_client_id(config),
            "client_secret": google_oauth_client_secret(config),
            "code": code,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=GOOGLE_OAUTH_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


def get_google_oauth_email(access_token):
    """Return the verified Google account email for an access token."""
    response = requests.get(
        GOOGLE_OAUTH_USERINFO_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=GOOGLE_OAUTH_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    email = (response.json().get("email") or "").strip()
    if not email:
        raise ValueError("Google did not return an account email")
    return email


def refresh_google_oauth_access_token(config):
    """Return a fresh Google access token for SMTP XOAUTH2."""
    config = config or {}
    refresh_token = config.get("google_oauth_refresh_token") or os.environ.get("GOOGLE_OAUTH_REFRESH_TOKEN", "")
    response = requests.post(
        GOOGLE_OAUTH_TOKEN_URL,
        data={
            "client_id": google_oauth_client_id(config),
            "client_secret": google_oauth_client_secret(config),
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=GOOGLE_OAUTH_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    access_token = (response.json().get("access_token") or "").strip()
    if not access_token:
        raise ValueError("Google did not return an access token")
    return access_token
