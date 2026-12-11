import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import spotify_core as core
from tests.support import ContextTestCase


class FakeTokenResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"{self.status_code} error")


class GetAuthUrlTests(ContextTestCase):
    def test_url_contains_required_params(self):
        url = core.get_auth_url("my-client-id", "http://localhost:8080/callback", "csrf123")
        self.assertIn("client_id=my-client-id", url)
        self.assertIn("redirect_uri=http", url)
        self.assertIn("response_type=code", url)
        self.assertIn("state=csrf123", url)
        self.assertIn("scope=", url)
        self.assertIn("user-follow-read", url)
        self.assertIn("playlist-modify", url)

    def test_url_starts_with_auth_endpoint(self):
        url = core.get_auth_url("cid", "http://x/callback", "s")
        self.assertTrue(url.startswith(core.get_context().spotify_auth_url))


class TokenFileTests(ContextTestCase):
    def test_save_and_load(self):
        core.save_refresh_token("test_token_123")
        loaded = core.load_refresh_token()
        self.assertEqual(loaded, "test_token_123")

    def test_load_returns_none_when_missing(self):
        import os
        os.environ.pop("SPOTIFY_REFRESH_TOKEN", None)
        self.assertIsNone(core.load_refresh_token())

    def test_env_refresh_token_is_ignored(self):
        import os
        os.environ["SPOTIFY_REFRESH_TOKEN"] = "env-seeded-token"
        try:
            self.assertIsNone(core.load_refresh_token())
            self.assertFalse(core.is_connected())
        finally:
            os.environ.pop("SPOTIFY_REFRESH_TOKEN", None)

    def test_is_connected_false_when_no_token(self):
        import os
        os.environ.pop("SPOTIFY_REFRESH_TOKEN", None)
        self.assertFalse(core.is_connected())

    def test_is_connected_true_with_token(self):
        core.save_refresh_token("token")
        self.assertTrue(core.is_connected())

    def test_disconnect_removes_token(self):
        core.save_refresh_token("token")
        core.disconnect()
        self.assertFalse(core.is_connected())
        self.assertFalse(self.ctx.store.token_file.exists())

    def test_refresh_token_expiry_uses_saved_at(self):
        saved_at = datetime.now(timezone.utc) - timedelta(days=100)
        self.ctx.store.token_file.write_text(json.dumps({
            "refresh_token": "token",
            "saved_at": saved_at.isoformat(),
        }))
        expires_at = core.refresh_token_expires_at()
        self.assertIsNotNone(expires_at)
        self.assertAlmostEqual((expires_at - saved_at).days,
                               core.REFRESH_TOKEN_LIFETIME_DAYS)

    def test_refresh_token_expiry_unknown_without_saved_at(self):
        self.ctx.store.token_file.write_text(json.dumps({"refresh_token": "token"}))
        self.assertIsNone(core.refresh_token_expires_at())


class RefreshTokenErrorTests(ContextTestCase):
    @patch("spotify_core.auth.requests.post")
    def test_invalid_grant_clears_token_and_requires_reauth(self, mock_post):
        self.write_token("expired-token")
        mock_post.return_value = FakeTokenResponse(400, {
            "error": "invalid_grant",
            "error_description": "Refresh token expired",
        })

        with self.assertRaises(core.ReauthenticationRequired) as raised:
            core.get_access_token("client-id", "client-secret", "expired-token")

        self.assertIn("Reconnect", str(raised.exception))
        self.assertNotIn("Refresh token expired", str(raised.exception))
        self.assertNotIn("Refresh token expired", "\n".join(core.get_recent_logs()))
        self.assertFalse(self.ctx.store.token_file.exists())
        self.assertFalse(core.is_connected())

    @patch("spotify_core.auth.requests.post")
    def test_other_token_errors_do_not_clear_token(self, mock_post):
        self.write_token("valid-token")
        mock_post.return_value = FakeTokenResponse(500, {"error": "server_error"})

        with self.assertRaises(core.AuthError):
            core.get_access_token("client-id", "client-secret", "valid-token")

        self.assertTrue(self.ctx.store.token_file.exists())


if __name__ == "__main__":
    unittest.main()
