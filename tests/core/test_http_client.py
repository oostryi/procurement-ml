from unittest.mock import MagicMock, call, patch

import pytest
import requests

from procurement_ml.core.http_client import ApiClient, FetchError


def test_get_json_success():
    client = ApiClient("https://example.com")
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"data": []}
    with patch.object(client._session, "get", return_value=mock_resp):
        result = client.get_json("/api/test")
    assert result == {"data": []}


def test_get_json_raises_after_exhausted_retries():
    client = ApiClient("https://example.com", max_retries=2)
    with patch.object(client._session, "get", side_effect=requests.ConnectionError("refused")):
        with pytest.raises(FetchError):
            client.get_json("/api/test")


def test_get_json_retries_on_429(monkeypatch):
    client = ApiClient("https://example.com", max_retries=3)

    ok_resp = MagicMock()
    ok_resp.status_code = 200
    ok_resp.json.return_value = {"ok": True}

    rate_resp = MagicMock()
    rate_resp.status_code = 429
    rate_resp.headers = {"Retry-After": "0"}

    call_count = 0

    def fake_get(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return rate_resp if call_count == 1 else ok_resp

    monkeypatch.setattr(client, "_throttle", lambda: None)
    with patch.object(client._session, "get", side_effect=fake_get):
        result = client.get_json("/api/test")

    assert result == {"ok": True}
    assert call_count == 2


def test_get_json_does_not_retry_on_404(monkeypatch):
    client = ApiClient("https://example.com", max_retries=3)

    not_found = MagicMock()
    not_found.status_code = 404

    call_count = 0

    def fake_get(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return not_found

    monkeypatch.setattr(client, "_throttle", lambda: None)
    with patch.object(client._session, "get", side_effect=fake_get):
        with pytest.raises(FetchError):
            client.get_json("/api/missing")

    assert call_count == 1  # must not retry


def test_get_json_retries_on_5xx(monkeypatch):
    client = ApiClient("https://example.com", max_retries=3)

    ok_resp = MagicMock()
    ok_resp.status_code = 200
    ok_resp.json.return_value = {"ok": True}

    err_resp = MagicMock()
    err_resp.status_code = 503
    err_resp.headers = {"Retry-After": "0"}

    monkeypatch.setattr(client, "_throttle", lambda: None)
    with patch.object(client._session, "get", side_effect=[err_resp, ok_resp]):
        result = client.get_json("/api/test")

    assert result == {"ok": True}


def test_get_json_raises_on_timeout(monkeypatch):
    """A connection timeout is a RequestException → retried, then FetchError."""
    client = ApiClient("https://example.com", max_retries=2)
    monkeypatch.setattr("procurement_ml.core.http_client.time.sleep", lambda s: None)
    monkeypatch.setattr(client, "_throttle", lambda: None)
    with patch.object(client._session, "get", side_effect=requests.Timeout("timed out")):
        with pytest.raises(FetchError):
            client.get_json("/api/slow")


def test_retry_after_header_is_honored(monkeypatch):
    """On 429 the backoff sleeps for the server-supplied Retry-After seconds."""
    client = ApiClient("https://example.com", max_retries=3)
    slept = []
    monkeypatch.setattr("procurement_ml.core.http_client.time.sleep", lambda s: slept.append(s))
    monkeypatch.setattr("procurement_ml.core.http_client.random.uniform", lambda a, b: 0.0)
    monkeypatch.setattr(client, "_throttle", lambda: None)

    rate_resp = MagicMock()
    rate_resp.status_code = 429
    rate_resp.headers = {"Retry-After": "7"}
    ok_resp = MagicMock()
    ok_resp.status_code = 200
    ok_resp.json.return_value = {"ok": True}

    with patch.object(client._session, "get", side_effect=[rate_resp, ok_resp]):
        client.get_json("/api/test")

    assert 7.0 in slept


def test_throttle_enforces_min_interval(monkeypatch):
    """_throttle sleeps the remaining gap when called within min_interval of the last request."""
    client = ApiClient("https://example.com", min_interval=0.5)
    slept = []
    monkeypatch.setattr("procurement_ml.core.http_client.time.sleep", lambda s: slept.append(s))
    monkeypatch.setattr("procurement_ml.core.http_client.time.monotonic", lambda: 100.0)
    client._last_request = 100.0  # "just made a request"

    client._throttle()

    assert slept == [0.5]
