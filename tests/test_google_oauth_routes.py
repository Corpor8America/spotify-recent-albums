import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from app import create_app
from tests.support import ContextTestCase


class GoogleOAuthRouteTests(ContextTestCase):
    def setUp(self):
        super().setUp()
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def test_google_oauth_start_redirects_to_google_and_stores_state(self):
        self.write_config(
            {
                "google_oauth_client_id": "client-id",
                "google_oauth_client_secret": "client-secret",
                "public_base_url": "https://app.example.com",
            }
        )

        response = self.client.get("/oauth/google")

        self.assertEqual(response.status_code, 302)
        location = response.headers["Location"]
        query = parse_qs(urlparse(location).query)
        self.assertTrue(location.startswith("https://accounts.google.com/o/oauth2/v2/auth?"))
        self.assertEqual(query["client_id"], ["client-id"])
        self.assertEqual(query["redirect_uri"], ["https://app.example.com/oauth/google/callback"])
        self.assertEqual(query["access_type"], ["offline"])
        self.assertIn("https://mail.google.com/", query["scope"][0])
        with self.client.session_transaction() as flask_session:
            state = flask_session["google_oauth_state"]
        self.assertEqual(query["state"], [state])

    def test_google_oauth_start_requires_client_configuration(self):
        self.write_config({"google_oauth_client_id": "", "google_oauth_client_secret": ""})
        response = self.client.get("/oauth/google")
        self.assertEqual(response.status_code, 400)

    def test_google_oauth_callback_saves_gmail_xoauth2_connection(self):
        self.write_config(
            {
                "google_oauth_client_id": "client-id",
                "google_oauth_client_secret": "client-secret",
                "public_base_url": "https://app.example.com",
                "flask_secret_key": "preserve-me",
            }
        )
        with self.client.session_transaction() as flask_session:
            flask_session["google_oauth_state"] = "expected-state"

        with (
            patch(
                "app.google_oauth.exchange_google_oauth_code",
                return_value={"access_token": "access-token", "refresh_token": "refresh-token"},
            ) as exchange,
            patch("app.google_oauth.get_google_oauth_email", return_value="gmail@example.com") as get_email,
        ):
            response = self.client.get(
                "/oauth/google/callback?code=auth-code&state=expected-state",
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/settings"))
        exchange.assert_called_once()
        self.assertEqual(exchange.call_args.args[1:], ("auth-code", "https://app.example.com/oauth/google/callback"))
        get_email.assert_called_once_with("access-token")

        config = self.ctx.store.load_config()
        self.assertEqual(config["smtp_auth_method"], "oauth2")
        self.assertEqual(config["smtp_host"], "smtp.gmail.com")
        self.assertEqual(config["smtp_port"], 587)
        self.assertEqual(config["smtp_use_tls"], True)
        self.assertEqual(config["smtp_username"], "gmail@example.com")
        self.assertEqual(config["smtp_from"], "gmail@example.com")
        self.assertEqual(config["notification_email"], "gmail@example.com")
        self.assertEqual(config["google_oauth_refresh_token"], "refresh-token")
        self.assertEqual(config["google_oauth_email"], "gmail@example.com")
        self.assertEqual(config["google_oauth_client_id"], "client-id")
        self.assertEqual(config["google_oauth_client_secret"], "client-secret")
        self.assertEqual(config["flask_secret_key"], "preserve-me")

    def test_google_oauth_callback_rejects_state_mismatch(self):
        self.write_config({"google_oauth_client_id": "client-id", "google_oauth_client_secret": "client-secret"})
        with self.client.session_transaction() as flask_session:
            flask_session["google_oauth_state"] = "expected-state"

        with patch("app.google_oauth.exchange_google_oauth_code") as exchange:
            response = self.client.get("/oauth/google/callback?code=auth-code&state=wrong-state")

        self.assertEqual(response.status_code, 400)
        exchange.assert_not_called()

    def test_google_oauth_disconnect_clears_refresh_token_and_uses_smtp_password(self):
        self.write_config(
            {
                "smtp_auth_method": "oauth2",
                "google_oauth_refresh_token": "refresh-token",
                "google_oauth_email": "gmail@example.com",
                "google_oauth_client_id": "client-id",
            }
        )

        response = self.client.post("/oauth/google/disconnect", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        config = self.ctx.store.load_config()
        self.assertEqual(config["smtp_auth_method"], "password")
        self.assertEqual(config["google_oauth_refresh_token"], "")
        self.assertEqual(config["google_oauth_email"], "")
        self.assertEqual(config["google_oauth_client_id"], "client-id")

    def test_settings_preserves_google_oauth_secrets_and_connection(self):
        self.write_config(
            {
                "smtp_auth_method": "oauth2",
                "smtp_username": "gmail@example.com",
                "google_oauth_client_id": "client-id",
                "google_oauth_client_secret": "client-secret",
                "google_oauth_refresh_token": "refresh-token",
                "google_oauth_email": "gmail@example.com",
                "flask_secret_key": "preserve-me",
            }
        )

        response = self.client.post(
            "/settings",
            data={
                "spotify_client_id": "spotify-id",
                "spotify_client_secret": "spotify-secret",
                "spotify_playlist_id": "",
                "interval_days": "3",
                "min_request_interval": "10",
                "days_lookback": "365",
                "cron_schedule": "0 6 * * *",
                "public_base_url": "https://app.example.com",
                "smtp_auth_method": "oauth2",
                "smtp_host": "smtp.gmail.com",
                "smtp_port": "587",
                "smtp_username": "gmail@example.com",
                "smtp_from": "gmail@example.com",
                "smtp_use_tls": "true",
                "notification_email": "gmail@example.com",
            },
        )

        self.assertEqual(response.status_code, 302)
        config = self.ctx.store.load_config()
        self.assertEqual(config["google_oauth_refresh_token"], "refresh-token")
        self.assertEqual(config["google_oauth_email"], "gmail@example.com")
        self.assertEqual(config["flask_secret_key"], "preserve-me")
        self.assertEqual(config["google_oauth_client_id"], "client-id")
        self.assertEqual(config["google_oauth_client_secret"], "client-secret")


if __name__ == "__main__":
    unittest.main()
