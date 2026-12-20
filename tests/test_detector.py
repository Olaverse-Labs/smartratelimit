"""Tests for rate limit detection."""

from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from smartratelimit.detector import RateLimitDetector


class TestRateLimitDetector:
    """Test RateLimitDetector."""

    def test_detect_standard_headers(self):
        """Test detection of standard rate limit headers."""
        detector = RateLimitDetector()

        response = Mock()
        response.url = "https://api.example.com/test"
        response.headers = {
            "X-RateLimit-Limit": "100",
            "X-RateLimit-Remaining": "50",
            "X-RateLimit-Reset": "1640995200",  # Unix timestamp
        }

        result = detector.detect_from_response(response)
        assert result is not None
        assert result["limit"] == 100
        assert result["remaining"] == 50
        assert isinstance(result["reset_time"], datetime)

    def test_detect_github_headers(self):
        """Test detection of GitHub-style headers."""
        detector = RateLimitDetector()

        response = Mock()
        response.url = "https://api.github.com/users"
        response.status_code = 200
        response.headers = {
            "X-RateLimit-Limit": "5000",
            "X-RateLimit-Remaining": "4999",
            "X-RateLimit-Reset": "1640995200",
        }

        result = detector.detect_from_response(response)
        assert result is not None
        assert result["limit"] == 5000
        assert result["remaining"] == 4999

    def test_detect_429_with_retry_after(self):
        """Test detection from 429 response with Retry-After."""
        detector = RateLimitDetector()

        response = Mock()
        response.url = "https://api.example.com/test"
        response.status_code = 429
        response.headers = {
            "Retry-After": "60",
        }

        result = detector.detect_from_response(response)
        assert result is not None
        assert result["remaining"] == 0
        assert isinstance(result["reset_time"], datetime)

    def test_detect_custom_headers(self):
        """Test detection with custom header mapping."""
        detector = RateLimitDetector(
            custom_headers_map={
                "limit": "X-My-API-Limit",
                "remaining": "X-My-API-Remaining",
                "reset": "X-My-API-Reset",
            }
        )

        response = Mock()
        response.url = "https://api.example.com/test"
        response.headers = {
            "X-My-API-Limit": "200",
            "X-My-API-Remaining": "150",
            "X-My-API-Reset": "1640995200",
        }

        result = detector.detect_from_response(response)
        assert result is not None
        assert result["limit"] == 200
        assert result["remaining"] == 150

    def test_no_detection(self):
        """Test when no rate limit headers are present."""
        detector = RateLimitDetector()

        response = Mock()
        response.url = "https://api.example.com/test"
        response.status_code = 200
        response.headers = {}

        result = detector.detect_from_response(response)
        assert result is None

    def test_parse_reset_time_unix(self):
        """Test parsing Unix timestamp reset time."""
        detector = RateLimitDetector()

        reset_time, window = detector._parse_reset_time("1640995200", "api.example.com")
        assert isinstance(reset_time, datetime)
        assert isinstance(window, timedelta)

    def test_parse_reset_time_relative(self):
        """Test parsing relative seconds reset time."""
        detector = RateLimitDetector()

        # Use a value that's clearly a relative time (not a Unix timestamp)
        # Unix timestamps are typically > 1000000000 (year 2001+)
        # So use a small number that's clearly relative seconds
        reset_time, window = detector._parse_reset_time("30", "api.example.com")
        assert isinstance(reset_time, datetime)
        assert isinstance(window, timedelta)
        # Allow some tolerance for timing
        assert 25 < window.total_seconds() < 35



class TestZeroLimit:
    """Zero means "no limit known", not "closed" — and says so out loud."""

    HEADERS = {"RateLimit-Limit": "0", "RateLimit-Reset": "30"}

    def test_a_zero_limit_is_discarded(self):
        # A capacity-zero bucket refills at 0/window, so it could never be
        # satisfied; nothing is stored and the request goes out unpaced.
        detector = RateLimitDetector()

        assert detector.detect("https://es.example.com/q", 200, self.HEADERS) is None

    def test_a_zero_limit_is_discarded_even_with_remaining(self):
        detector = RateLimitDetector()
        headers = dict(self.HEADERS, **{"RateLimit-Remaining": "0"})

        assert detector.detect("https://es.example.com/q", 200, headers) is None

    def test_it_warns_rather_than_dropping_the_header_in_silence(self, caplog):
        """Unpaced requests with no trace of why is the worst of both."""
        detector = RateLimitDetector()

        with caplog.at_level("WARNING", logger="smartratelimit.detector"):
            detector.detect("https://es.example.com/q", 200, self.HEADERS)

        assert len(caplog.records) == 1
        message = caplog.records[0].getMessage()
        assert "es.example.com" in message
        assert "RateLimit-Limit" in message
        # The message has to say what to send instead, not merely complain.
        assert "remaining" in message and "Retry-After" in message

    def test_a_positive_limit_warns_about_nothing(self, caplog):
        detector = RateLimitDetector()
        headers = {"RateLimit-Limit": "5", "RateLimit-Remaining": "0",
                   "RateLimit-Reset": "30"}

        with caplog.at_level("WARNING", logger="smartratelimit.detector"):
            result = detector.detect("https://es.example.com/q", 200, headers)

        assert result is not None
        assert caplog.records == []


class TestOneSlotBucket:
    """The pattern docs/detection.md gives servers with no fixed window.

    A dynamic admission controller has no N-per-window to advertise, so the docs
    tell it to advertise a single slot. If that stopped working, the advice would
    be wrong in public.
    """

    def test_remaining_zero_reports_the_wait(self):
        detector = RateLimitDetector()

        result = detector.detect(
            "https://es.example.com/q", 200,
            {"RateLimit-Limit": "1", "RateLimit-Remaining": "0",
             "RateLimit-Reset": "30"},
        )

        assert result["limit"] == 1
        assert result["remaining"] == 0
        assert result["confidence"] == "confirmed"
        assert 25 < result["window"].total_seconds() < 35

    def test_it_actually_holds_the_next_request_back(self):
        """The claim that matters: the client waits, rather than sailing on."""
        from smartratelimit import RateLimiter

        limiter = RateLimiter(storage="memory")
        limiter._record_response(
            "https://es.example.com/q", 200,
            {"RateLimit-Limit": "1", "RateLimit-Remaining": "0",
             "RateLimit-Reset": "30"},
        )
        specs = limiter._acquire_specs(
            limiter._resolve_limit("https://es.example.com/q"), 1
        )
        allowed, wait = limiter._storage.acquire_many(specs)

        assert allowed is False
        assert 25 < wait < 35

    def test_a_free_slot_goes_straight_through(self):
        from smartratelimit import RateLimiter

        limiter = RateLimiter(storage="memory")
        limiter._record_response(
            "https://es.example.com/q", 200,
            {"RateLimit-Limit": "1", "RateLimit-Remaining": "1",
             "RateLimit-Reset": "30"},
        )
        specs = limiter._acquire_specs(
            limiter._resolve_limit("https://es.example.com/q"), 1
        )

        assert limiter._storage.acquire_many(specs)[0] is True
