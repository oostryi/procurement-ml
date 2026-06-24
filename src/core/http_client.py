import random
import time

import requests


class FetchError(Exception):
    pass


class ApiClient:
    def __init__(
        self,
        base: str,
        min_interval: float = 0.2,
        max_retries: int = 6,
        timeout: tuple[int, int] = (5, 30),
    ):
        self.base = base.rstrip("/")
        self.min_interval = min_interval
        self.max_retries = max_retries
        self.timeout = timeout
        self._session = requests.Session()
        self._last_request = 0.0

    def get_json(self, path: str, params: dict | None = None) -> dict:
        url = self.base + path
        for attempt in range(self.max_retries):
            self._throttle()
            try:
                resp = self._session.get(url, params=params, timeout=self.timeout)
                if resp.status_code == 429:
                    retry_after = float(resp.headers.get("Retry-After", 2**attempt))
                    time.sleep(retry_after + random.uniform(0, 1))
                    continue
                if resp.status_code >= 500:
                    time.sleep(min(60, 2**attempt) + random.uniform(0, 1))
                    continue
                if resp.status_code >= 400:
                    raise FetchError(f"GET {url} returned {resp.status_code} (not retried)")
                return resp.json()
            except requests.RequestException as exc:
                if attempt == self.max_retries - 1:
                    raise FetchError(f"GET {url} failed after {self.max_retries} attempts") from exc
                time.sleep(min(60, 2**attempt) + random.uniform(0, 1))
        raise FetchError(f"GET {url} exhausted retries")

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_request
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_request = time.monotonic()
