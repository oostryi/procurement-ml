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
