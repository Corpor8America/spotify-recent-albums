import json
import time
import unittest
from unittest.mock import patch

import spotify_core as core
from spotify_core.api import RateLimiter, blocked_until, endpoint_category
from spotify_core.models import State
from tests.support import ContextTestCase


class FakeResponse:
    def __init__(self, status_code, payload, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.text = json.dumps(payload)

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"{self.status_code} error")


class EndpointCategoryTests(ContextTestCase):
    def test_normalizes_ids(self):
        url = f"{self.ctx.spotify_api_base}/artists/abc123def456ghi/albums"
        cat = core.endpoint_category("GET", url)
        self.assertIn("{id}", cat)
        self.assertNotIn("abc123def456ghi", cat)

    def test_strips_api_base(self):
        url = f"{self.ctx.spotify_api_base}/me/following"
        cat = core.endpoint_category("GET", url)
        self.assertEqual(cat, "GET /me/following")


class RateLimiterTests(unittest.TestCase):
    def test_no_delay_when_under_limit(self):
        limiter = RateLimiter(120, min_interval_seconds=0)
        import time as _time
        start = _time.monotonic()
        limiter.wait_if_needed()
        elapsed = _time.monotonic() - start
        self.assertLess(elapsed, 1)

    def test_respects_min_interval(self):
        limiter = RateLimiter(120, min_interval_seconds=2)
        limiter.last_request_time = time.time() - 0.5
        import time as _time
        start = _time.monotonic()
        limiter.wait_if_needed()
        elapsed = _time.monotonic() - start
        self.assertGreaterEqual(elapsed, 1.0)


class BlockedUntilTests(unittest.TestCase):
    def test_returns_future_only(self):
        future = int(time.time()) + 3600
        past = int(time.time()) - 3600
        state = State(rate_limits={"GET /artists/{id}/albums": future})
        self.assertEqual(blocked_until(state, "GET /artists/{id}/albums"), future)
        state = State(rate_limits={"GET /artists/{id}/albums": past})
        self.assertIsNone(blocked_until(state, "GET /artists/{id}/albums"))
        self.assertIsNone(blocked_until(State(), "GET /artists/{id}/albums"))


class QuotaResponseTests(ContextTestCase):
    @patch("spotify_core.api.requests.request")
    def test_quota_exceeded_blocks_category_without_retrying(self, mock_request):
        mock_request.return_value = FakeResponse(
            429,
            {"reason": "QUOTA_EXCEEDED",
             "error": {"status": 429, "message": "API rate limit exceeded"}},
            {"Retry-After": "60"},
        )
        state = State()
        url = f"{self.ctx.spotify_api_base}/me"

        with self.assertRaises(core.QuotaExceededError) as raised:
            core.spotify_get("token", url, state)

        self.assertEqual(raised.exception.category, "GET /me")
        self.assertEqual(raised.exception.reason, "QUOTA_EXCEEDED")
        self.assertEqual(mock_request.call_count, 1)
        self.assertIn("GET /me", state.rate_limits)
        self.assertGreater(state.rate_limits["GET /me"], int(time.time()))

    @patch("spotify_core.api.requests.request")
    def test_quota_without_retry_after_uses_fallback_block(self, mock_request):
        mock_request.return_value = FakeResponse(
            429,
            {"reason": "QUOTA_EXCEEDED"},
            {},
        )
        state = State()
        url = f"{self.ctx.spotify_api_base}/me"

        with self.assertRaises(core.QuotaExceededError):
            core.spotify_get("token", url, state)

        self.assertEqual(mock_request.call_count, 1)
        self.assertGreaterEqual(
            state.rate_limits["GET /me"],
            int(time.time()) + 3500,
        )


if __name__ == "__main__":
    unittest.main()
