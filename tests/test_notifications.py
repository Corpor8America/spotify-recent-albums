import json
import unittest
from unittest.mock import MagicMock, patch

import spotify_core as core
from spotify_core import notifications
from tests.support import ContextTestCase


class NotificationConfigTests(unittest.TestCase):
    def test_is_notification_configured_false_when_missing(self):
        self.assertFalse(notifications.is_notification_configured({}))
        self.assertFalse(notifications.is_notification_configured({
            "notification_email": "me@example.com",
            "smtp_username": "me@example.com",
        }))

    def test_is_notification_configured_true(self):
        self.assertTrue(notifications.is_notification_configured({
            "notification_email": "me@example.com",
            "smtp_host": "smtp.gmail.com",
            "smtp_username": "me@example.com",
            "smtp_password": "app-password",
        }))

    def test_is_notification_configured_oauth2_without_smtp_password(self):
        self.assertTrue(notifications.is_notification_configured({
            "notification_email": "me@example.com",
            "smtp_host": "smtp.gmail.com",
            "smtp_username": "me@example.com",
            "smtp_auth_method": "oauth2",
            "google_oauth_client_id": "client-id",
            "google_oauth_client_secret": "client-secret",
            "google_oauth_refresh_token": "refresh-token",
        }))


class NotifyTokenExpiredTests(ContextTestCase):
    def _configured(self):
        self.ctx.store.save_config({
            "notification_email": "me@example.com",
            "smtp_host": "smtp.gmail.com",
            "smtp_port": 587,
            "smtp_username": "bot@gmail.com",
            "smtp_password": "app-password",
            "smtp_from": "",
            "smtp_use_tls": True,
        })

    def test_skips_when_not_configured(self):
        self.ctx.store.save_config({"notification_email": ""})
        with patch("spotify_core.notifications.send_email") as send_email:
            sent = notifications.notify_token_expired(self.ctx, reason="expired")
        self.assertFalse(sent)
        send_email.assert_not_called()

    def test_sends_once_then_skips_duplicate(self):
        self._configured()
        with patch("spotify_core.notifications.send_email") as send_email:
            first = notifications.notify_token_expired(self.ctx, reason="expired")
            second = notifications.notify_token_expired(self.ctx, reason="expired again")

        self.assertTrue(first)
        self.assertFalse(second)
        send_email.assert_called_once()
        args = send_email.call_args.args
        self.assertEqual(args[1], "Spotify Recently Released Albums: re-authentication required")
        self.assertIn("expired", args[2])
        self.assertIn("Action needed", args[2])

    def test_clear_allows_new_notification(self):
        self._configured()
        with patch("spotify_core.notifications.send_email") as send_email:
            self.assertTrue(notifications.notify_token_expired(self.ctx, reason="expired"))
            notifications.clear_reauth_notification(self.ctx)
            self.assertTrue(notifications.notify_token_expired(self.ctx, reason="expired again"))

        self.assertEqual(send_email.call_count, 2)

    def test_failed_send_does_not_mark_notified(self):
        self._configured()
        with patch("spotify_core.notifications.send_email", side_effect=RuntimeError("smtp down")):
            sent = notifications.notify_token_expired(self.ctx, reason="expired")
        self.assertFalse(sent)

        state_path = self.tmp_path / "notification-state.json"
        self.assertFalse(state_path.exists())

        with patch("spotify_core.notifications.send_email") as send_email:
            sent = notifications.notify_token_expired(self.ctx, reason="expired")
        self.assertTrue(sent)
        send_email.assert_called_once()


class SendEmailTests(unittest.TestCase):
    def test_send_email_uses_starttls_for_587(self):
        config = {
            "notification_email": "me@example.com",
            "smtp_host": "smtp.gmail.com",
            "smtp_port": 587,
            "smtp_username": "bot@gmail.com",
            "smtp_password": "app-password",
            "smtp_from": "bot@gmail.com",
            "smtp_use_tls": True,
        }
        smtp = MagicMock()
        with patch("spotify_core.notifications.smtplib.SMTP", return_value=smtp) as smtp_cls:
            smtp.__enter__.return_value = smtp
            notifications.send_email(config, "Subject", "Body")

        smtp_cls.assert_called_once_with("smtp.gmail.com", 587, timeout=30)
        smtp.starttls.assert_called_once()
        smtp.login.assert_called_once_with("bot@gmail.com", "app-password")
        smtp.send_message.assert_called_once()
        msg = smtp.send_message.call_args.args[0]
        self.assertEqual(msg["To"], "me@example.com")
        self.assertEqual(msg["From"], "bot@gmail.com")
        self.assertEqual(msg["Subject"], "Subject")

    def test_send_email_uses_ssl_for_465(self):
        config = {
            "notification_email": "me@example.com",
            "smtp_host": "smtp.gmail.com",
            "smtp_port": 465,
            "smtp_username": "bot@gmail.com",
            "smtp_password": "app-password",
            "smtp_use_tls": False,
        }
        smtp = MagicMock()
        with patch("spotify_core.notifications.smtplib.SMTP_SSL", return_value=smtp) as smtp_cls:
            smtp.__enter__.return_value = smtp
            notifications.send_email(config, "Subject", "Body")

        smtp_cls.assert_called_once_with("smtp.gmail.com", 465, timeout=30)
        smtp.login.assert_called_once_with("bot@gmail.com", "app-password")
        smtp.send_message.assert_called_once()

    def test_send_email_uses_google_oauth2_xoauth2(self):
        config = {
            "notification_email": "me@example.com",
            "smtp_host": "smtp.gmail.com",
            "smtp_port": 587,
            "smtp_username": "bot@gmail.com",
            "smtp_from": "bot@gmail.com",
            "smtp_auth_method": "oauth2",
            "google_oauth_client_id": "client-id",
            "google_oauth_client_secret": "client-secret",
            "google_oauth_refresh_token": "refresh-token",
            "smtp_use_tls": True,
        }
        smtp = MagicMock()
        with patch("spotify_core.notifications.smtplib.SMTP", return_value=smtp) as smtp_cls:
            smtp.__enter__.return_value = smtp
            with patch("spotify_core.notifications.refresh_google_oauth_access_token", return_value="access-token"):
                notifications.send_email(config, "Subject", "Body")

        smtp_cls.assert_called_once_with("smtp.gmail.com", 587, timeout=30)
        smtp.starttls.assert_called_once()
        smtp.login.assert_not_called()
        mechanism, authobject = smtp.auth.call_args.args
        self.assertEqual(mechanism, "XOAUTH2")
        self.assertEqual(
            authobject(None),
            "user=bot@gmail.com\x01auth=Bearer access-token\x01\x01",
        )
        self.assertEqual(authobject(b'{"status":"400"}'), "")
        smtp.send_message.assert_called_once()
        msg = smtp.send_message.call_args.args[0]
        self.assertEqual(msg["From"], "bot@gmail.com")
        self.assertEqual(msg["To"], "me@example.com")


class AuthNotificationIntegrationTests(ContextTestCase):
    def test_get_access_token_invalid_grant_notifies_and_raises(self):
        self.ctx.store.save_config({
            "notification_email": "me@example.com",
            "smtp_host": "smtp.gmail.com",
            "smtp_port": 587,
            "smtp_username": "bot@gmail.com",
            "smtp_password": "app-password",
            "smtp_use_tls": True,
        })

        resp = MagicMock()
        resp.status_code = 400
        resp.json.return_value = {"error": "invalid_grant", "error_description": "Refresh token revoked"}
        resp.text = '{"error":"invalid_grant","error_description":"Refresh token revoked"}'

        with patch("spotify_core.auth.requests.post", return_value=resp):
            with patch("spotify_core.notifications.send_email") as send_email:
                with self.assertRaises(core.ReauthenticationRequired) as raised:
                    core.get_access_token("cid", "secret", "refresh")

        self.assertIn("Reconnect your Spotify account", str(raised.exception))
        send_email.assert_called_once()

    def test_get_access_token_other_error_does_not_notify(self):
        import requests

        self.ctx.store.save_config({
            "notification_email": "me@example.com",
            "smtp_host": "smtp.gmail.com",
            "smtp_port": 587,
            "smtp_username": "bot@gmail.com",
            "smtp_password": "app-password",
            "smtp_use_tls": True,
        })

        resp = MagicMock()
        resp.status_code = 500
        resp.json.return_value = {"error": "server_error"}
        resp.text = "server error"
        resp.raise_for_status.side_effect = requests.HTTPError("500 Server Error")

        with patch("spotify_core.auth.requests.post", return_value=resp):
            with patch("spotify_core.notifications.send_email") as send_email:
                with self.assertRaises(core.AuthError):
                    core.get_access_token("cid", "secret", "refresh")

        send_email.assert_not_called()

    def test_save_refresh_token_clears_notification_state(self):
        (self.tmp_path / "notification-state.json").write_text(
            json.dumps({"reauth_notified_at": "2026-01-01T00:00:00+00:00", "reauth_reason": "expired"})
        )
        core.save_refresh_token("new-token")
        self.assertEqual(core.load_refresh_token(), "new-token")
        state = json.loads((self.tmp_path / "notification-state.json").read_text())
        self.assertNotIn("reauth_notified_at", state)


if __name__ == "__main__":
    unittest.main()
