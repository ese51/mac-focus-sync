"""Tests for WebhookClient."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
import requests

from hivefocus.webhook_client import WebhookClient, SyncResult


WEBHOOK_URL = "http://localhost:8000/hooks/focus"


def _make_client(**kwargs) -> WebhookClient:
    defaults = dict(
        url=WEBHOOK_URL,
        headers={"X-Api-Key": "test-secret"},
        retry_attempts=3,
        retry_backoff_seconds=0,  # instant in tests
        timeout_seconds=5,
    )
    defaults.update(kwargs)
    return WebhookClient(**defaults)


def _mock_response(status_code: int, json_body: dict | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_body or {"status": "ok"}
    return resp


SAMPLE_PAYLOAD = {
    "enabled": True,
    "focus_name": "Work",
    "source": "hivefocus",
    "timestamp": "2026-03-28T14:00:00Z",
}


# ---------------------------------------------------------------------------
# Successful send
# ---------------------------------------------------------------------------

class TestSendSuccess:
    def test_send_posts_payload_as_json(self):
        client = _make_client()
        with patch.object(client._session, "post", return_value=_mock_response(200)) as mock_post:
            result = client.send(SAMPLE_PAYLOAD)

        assert result.success is True
        assert result.status_code == 200
        assert result.attempts == 1

        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        assert kwargs["json"] == SAMPLE_PAYLOAD

    def test_posts_to_configured_url(self):
        client = _make_client(url="https://example.com/webhook")
        with patch.object(client._session, "post", return_value=_mock_response(200)) as mock_post:
            client.send(SAMPLE_PAYLOAD)

        url = mock_post.call_args[0][0]
        assert url == "https://example.com/webhook"

    def test_custom_headers_set_on_session(self):
        client = _make_client(headers={"Authorization": "Bearer token123", "X-Custom": "value"})
        assert client._session.headers["Authorization"] == "Bearer token123"
        assert client._session.headers["X-Custom"] == "value"

    def test_no_extra_headers_when_none_provided(self):
        client = _make_client(headers=None)
        assert "X-Api-Key" not in client._session.headers
        assert "Authorization" not in client._session.headers

    def test_empty_headers_dict_sets_nothing(self):
        client = _make_client(headers={})
        # Session still has default requests headers but no custom ones
        assert "X-Api-Key" not in client._session.headers

    def test_returns_response_body(self):
        client = _make_client()
        body = {"status": "ok", "message": "accepted"}
        with patch.object(client._session, "post", return_value=_mock_response(200, body)):
            result = client.send(SAMPLE_PAYLOAD)

        assert result.response_body == body


# ---------------------------------------------------------------------------
# Retry behaviour
# ---------------------------------------------------------------------------

class TestRetryBehaviour:
    def test_retries_on_connection_error(self):
        client = _make_client(retry_attempts=3, retry_backoff_seconds=0)
        responses = [
            requests.exceptions.ConnectionError("refused"),
            requests.exceptions.ConnectionError("refused"),
            _mock_response(200),
        ]
        with patch.object(client._session, "post", side_effect=responses):
            result = client.send(SAMPLE_PAYLOAD)

        assert result.success is True
        assert result.attempts == 3

    def test_retries_on_timeout(self):
        client = _make_client(retry_attempts=2, retry_backoff_seconds=0)
        responses = [requests.exceptions.Timeout(), _mock_response(200)]
        with patch.object(client._session, "post", side_effect=responses):
            result = client.send(SAMPLE_PAYLOAD)

        assert result.success is True
        assert result.attempts == 2

    def test_fails_after_max_attempts(self):
        client = _make_client(retry_attempts=3, retry_backoff_seconds=0)
        with patch.object(
            client._session, "post",
            side_effect=requests.exceptions.ConnectionError("refused"),
        ):
            result = client.send(SAMPLE_PAYLOAD)

        assert result.success is False
        assert result.attempts == 3
        assert "3" in result.error

    def test_no_retry_on_403(self):
        client = _make_client(retry_attempts=3, retry_backoff_seconds=0)
        with patch.object(client._session, "post", return_value=_mock_response(403)) as mock_post:
            result = client.send(SAMPLE_PAYLOAD)

        assert result.success is False
        assert result.attempts == 1
        assert mock_post.call_count == 1

    def test_no_retry_on_401(self):
        client = _make_client(retry_attempts=3, retry_backoff_seconds=0)
        with patch.object(client._session, "post", return_value=_mock_response(401)) as mock_post:
            result = client.send(SAMPLE_PAYLOAD)

        assert result.success is False
        assert mock_post.call_count == 1

    def test_retries_on_500(self):
        client = _make_client(retry_attempts=2, retry_backoff_seconds=0)
        responses = [_mock_response(500), _mock_response(200)]
        with patch.object(client._session, "post", side_effect=responses):
            result = client.send(SAMPLE_PAYLOAD)

        assert result.success is True
        assert result.attempts == 2
