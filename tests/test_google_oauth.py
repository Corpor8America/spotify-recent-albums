import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

from spotify_core import google_oauth


class GoogleOAuthTests(unittest.TestCase):
    def test_authorization_url_requests_offline_gmail_access(self):
        url = google_oauth.build_google_oauth_authorization_url(
            "client-id", "https://app.example.com/oauth/google/callback", "state-token"
        )

        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "accounts.google.com")
        self.assertEqual(parsed.path, "/o/oauth2/v2/auth")
        self.assertEqual(query["client_id"], ["client-id"])
        self.assertEqual(query["redirect_uri"], ["https://app.example.com/oauth/google/callback"])
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(query["state"], ["state-token"])
        self.assertEqual(query["access_type"], ["offline"])
        self.assertEqual(query["prompt"], ["consent"])
        scopes = query["scope"][0].split()
        self.assertIn("openid", scopes)
        self.assertIn("email", scopes)
        self.assertIn("https://mail.google.com/", scopes)

    def test_exchange_google_oauth_code_posts_authorization_code(self):
        response = MagicMock()
        response.json.return_value = {"access_token": "access", "refresh_token": "refresh"}
        config = {"google_oauth_client_id": "client-id", "google_oauth_client_secret": "client-secret"}

        with patch("spotify_core.google_oauth.requests.post", return_value=response) as post:
            result = google_oauth.exchange_google_oauth_code(
                config, "auth-code", "https://app.example.com/oauth/google/callback"
            )

        self.assertEqual(result["refresh_token"], "refresh")
        response.raise_for_status.assert_called_once_with()
        post.assert_called_once_with(
            google_oauth.GOOGLE_OAUTH_TOKEN_URL,
            data={
                "client_id": "client-id",
                "client_secret": "client-secret",
                "code": "auth-code",
                "redirect_uri": "https://app.example.com/oauth/google/callback",
                "grant_type": "authorization_code",
            },
            timeout=google_oauth.GOOGLE_OAUTH_TIMEOUT_SECONDS,
        )

    def test_get_google_oauth_email_uses_bearer_access_token(self):
        response = MagicMock()
        response.json.return_value = {"email": "gmail@example.com"}

        with patch("spotify_core.google_oauth.requests.get", return_value=response) as get:
            email = google_oauth.get_google_oauth_email("access-token")

        self.assertEqual(email, "gmail@example.com")
        get.assert_called_once_with(
            google_oauth.GOOGLE_OAUTH_USERINFO_URL,
            headers={"Authorization": "Bearer access-token"},
            timeout=google_oauth.GOOGLE_OAUTH_TIMEOUT_SECONDS,
        )

    def test_refresh_google_oauth_access_token_uses_refresh_token(self):
        response = MagicMock()
        response.json.return_value = {"access_token": "fresh-access-token", "expires_in": 3600}
        config = {
            "google_oauth_client_id": "client-id",
            "google_oauth_client_secret": "client-secret",
            "google_oauth_refresh_token": "refresh-token",
        }

        with patch("spotify_core.google_oauth.requests.post", return_value=response) as post:
            access_token = google_oauth.refresh_google_oauth_access_token(config)

        self.assertEqual(access_token, "fresh-access-token")
        post.assert_called_once_with(
            google_oauth.GOOGLE_OAUTH_TOKEN_URL,
            data={
                "client_id": "client-id",
                "client_secret": "client-secret",
                "refresh_token": "refresh-token",
                "grant_type": "refresh_token",
            },
            timeout=google_oauth.GOOGLE_OAUTH_TIMEOUT_SECONDS,
        )


if __name__ == "__main__":
    unittest.main()
