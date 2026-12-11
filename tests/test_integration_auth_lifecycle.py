"""Integration tests for Spotify authorization lifecycle and quota handling."""

import os
import tempfile
import time
import unittest
from pathlib import Path

import spotify_core as core
from app import create_app
from tests.mock_spotify_server import MockSpotifyServer
from tests.support import make_context, write_config


class AuthLifecycleIntegrationTests(unittest.TestCase):
    """Exercise the real HTTP path between spotify_core and a mock Spotify."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.ctx = make_context(Path(cls._tmp.name))
        core.set_context(cls.ctx)
        cls.server = MockSpotifyServer(num_artists=1)
        cls.server.start()
        cls._orig_api_base = cls.ctx.spotify_api_base
        cls._orig_token_url = cls.ctx.spotify_token_url
        cls.ctx.spotify_api_base = cls.server.base_url + "/v1"
        cls.ctx.spotify_token_url = cls.server.base_url + "/token"

    @classmethod
    def tearDownClass(cls):
        cls.ctx.spotify_api_base = cls._orig_api_base
        cls.ctx.spotify_token_url = cls._orig_token_url
        core.set_context(None)
        cls.server.stop()
        cls._tmp.cleanup()

    def setUp(self):
        os.environ.pop("SPOTIFY_REFRESH_TOKEN", None)
        self.server.configure(token_invalid_grant=False, daily_quota=None)
        self.server.reset_quota()
        if self.ctx.store.state_file.exists():
            self.ctx.store.state_file.unlink()
        if self.ctx.store.token_file.exists():
            self.ctx.store.token_file.unlink()
        write_config(self.ctx)
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        self.server.configure(token_invalid_grant=False, daily_quota=None)
        self.server.reset_quota()
        if self.ctx.store.state_file.exists():
            self.ctx.store.state_file.unlink()
        if self.ctx.store.token_file.exists():
            self.ctx.store.token_file.unlink()

    def test_invalid_grant_clears_token_and_shows_disconnected_ui(self):
        core.save_refresh_token("expired-token")
        self.server.configure(token_invalid_grant=True)

        with self.assertRaises(core.ReauthenticationRequired):
            core.get_access_token(
                "test_client_id", "test_client_secret", "expired-token")

        self.assertFalse(self.ctx.store.token_file.exists())
        self.assertFalse(core.is_connected())
        response = self.client.get("/")
        self.assertIn(b"Not connected", response.data)

    def test_scan_stops_cleanly_when_refresh_token_is_invalid(self):
        core.save_refresh_token("expired-token")
        self.server.configure(token_invalid_grant=True)

        result = core.run_scan(days=365, interval_days=7, min_request_interval=0)

        self.assertEqual(result["status"], "not_connected")
        self.assertFalse(self.ctx.store.token_file.exists())
        logs = "\n".join(core.get_recent_logs()).lower()
        self.assertIn("reconnect", logs)
        self.assertIn("/login", logs)

    def test_user_can_reauthorize_after_invalid_grant(self):
        core.save_refresh_token("expired-token")
        self.server.configure(token_invalid_grant=True)
        with self.assertRaises(core.ReauthenticationRequired):
            core.get_access_token(
                "test_client_id", "test_client_secret", "expired-token")

        # Simulate the user returning through the authorization-code flow.
        with self.client.session_transaction() as session:
            session["oauth_state"] = "reauth-state"
        response = self.client.get(
            "/callback?code=fresh-code&state=reauth-state",
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(core.is_connected())
        self.assertEqual(core.load_refresh_token(), "mock-refresh-token-auth")

        # The new authorization can refresh normally.
        self.server.configure(token_invalid_grant=False)
        token = core.get_access_token(
            "test_client_id", "test_client_secret", "mock-refresh-token-auth")
        self.assertEqual(token, "mock-access-token")

    def test_quota_exceeded_blocks_endpoint_without_retrying(self):
        self.server.reset_quota()
        self.server.configure(daily_quota=1)
        state = core.State()
        url = f"{self.ctx.spotify_api_base}/me"

        me = core.spotify_get("mock-access-token", url, state)
        self.assertEqual(me["id"], "mock-user")

        with self.assertRaises(core.QuotaExceededError) as raised:
            core.spotify_get("mock-access-token", url, state)

        self.assertEqual(raised.exception.category, "GET /me")
        self.assertIn("GET /me", state.rate_limits)
        self.assertGreater(state.rate_limits["GET /me"], int(time.time()))

        # The quota response must not be retried like a short rate limit.
        requests = [
            entry for entry in self.server.state.request_log
            if entry == ("GET", "/v1/me")
        ]
        self.assertEqual(len(requests), 2)


if __name__ == "__main__":
    unittest.main()
