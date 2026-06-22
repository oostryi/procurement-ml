from unittest.mock import MagicMock, patch

import pytest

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
    with patch.object(client._session, "get", side_effect=Exception("connection refused")):
        with pytest.raises(FetchError):
            client.get_json("/api/test")
